"""Samostatný server redizajnu (Arbitráž | BetTracker | Administrácia).

Režimy: `mock` (ukážkové dáta), `tracker` (osobný ledger + lokálny Scanner súbor),
`upstream` (read-only prepojenie s pôvodným Inspectorom) a explicitný `production`
(upstream len GET + lokálny ledger + lokálny bounded Scanner súbor).
Produkčný režim je opt-in; nikdy sa neodvodzuje z prítomnosti upstreamu.
Osobné zápisy idú výhradne do lokálneho SQLite ledgeru; nič sa nepreposiela
na produkčný Inspector okrem allowlistovaných GET.
"""
from __future__ import annotations

import json
import os
import math
import re
import threading
import time
import http.client
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse

from ..archive_browse import END_KINDS, MAX_SEARCH_LEN, PHASES, STATES
from . import admin_mock, arb_mock
from .bettracker_api import BetTrackerAPI, resolve_current, tracker_path
from .bettracker_store import BetStore, seed_demo
from .event_projection import project_event_read

STATIC = Path(__file__).resolve().parent / "static"
LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]")
MAX_POST = 2 * 1024 * 1024
VERSION = "redesign-preview/2"
CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png",
                 ".ttf": "font/ttf", ".woff2": "font/woff2"}
# Jediné cesty, ktoré sa smú preposlať na produkčný Inspector (čisté GET bez vedľajších účinkov).
UPSTREAM_GET = ("/api/books", "/api/ops", "/api/host", "/api/servers", "/api/quality/history", "/api/bandwidth")
LIVE_GET = frozenset(("/api/books", "/api/ops", "/api/host", "/api/servers", "/api/arb/history?limit=20",
                      "/api/arb/pending",
                      "/api/review/queue",
                      *(f"/api/tree?bk={b}" for b in ("FortunaSK", "NikeSK", "Tipos", "Synottip", "Stake", "TipsportSK")),
                      *(f"/api/quality/history?minutes={n}" for n in (15, 60, 360, 1440)),
                      *(f"/api/bandwidth?range={r}" for r in ("1h", "6h", "24h", "7d", "30d")),
                      *(f"/api/odds?bk={b}&limit=50" for b in ("FortunaSK", "NikeSK", "Tipos", "Synottip", "Stake", "TipsportSK"))))
SCENARIOS = ("normal", "empty", "slow", "error")


def _archive_read(target: str) -> str | None:
    path, _, query = target.partition("?")
    fields = {
        "/api/arb/history/browse": {"sports", "exclude_books", "min_profit", "max_profit", "state", "sort", "q",
                                    "live", "end_kind", "bookmaker"},
        "/api/arb/history/recent": set(),
        "/api/arb/history/group": {"group_key", "stable"},
        "/api/arb/history/episode": {"id", "before_cursor"},
    }
    if path not in fields or len(target) > 4096:
        return None
    try:
        pairs = parse_qsl(query, strict_parsing=True, keep_blank_values=True, max_num_fields=12, errors="strict")
        q = dict(pairs)
        if len(q) != len(pairs) or q.keys() - (fields[path] | {"cursor", "limit"}):
            return None
        if any(not v or not v.isprintable() or len(v) > 1024 for v in q.values()):
            return None
        if len(q.get("q", "")) > MAX_SEARCH_LEN:
            return None
        page_max = 1000 if path.endswith(("/episode", "/recent")) else 100
        if not 1 <= int(q.get("limit", 20)) <= page_max:
            return None
        if path.endswith("/episode") and not re.fullmatch(r"[1-9][0-9]{0,17}", q.get("id", "")):
            return None
        if path.endswith("/group"):
            if not q.get("group_key") or q.get("stable", "1") != "1":
                return None
            if "stable" not in q:
                cursor = json.loads(q.get("cursor", "null"))
                if not (isinstance(cursor, list) and len(cursor) == 3 and cursor[0] == "gep"
                        and all(type(n) is int and n > 0 for n in cursor[1:])):
                    return None
        if q.get("state", "all") not in STATES or q.get("sort", "roi") not in ("roi", "newest", "longest", "shortest", "start"):
            return None
        if q.get("live", "all") not in PHASES or q.get("end_kind", "all") not in END_KINDS:
            return None
        if "bookmaker" in q and not re.fullmatch(r"[\w.-]{1,64}", q["bookmaker"]):
            return None
        for k in ("sports", "exclude_books"):
            if k in q and not re.fullmatch(r"[\w.-]{1,64}(?:,[\w.-]{1,64}){0,31}", q[k]):
                return None
        if any(not math.isfinite(float(q[k])) for k in ("min_profit", "max_profit") if k in q):
            return None
    except (ValueError, RecursionError):
        return None
    return path + ("?" + urlencode(sorted(q.items())) if q else "")


def _feed_read(target: str) -> str | None:
    path, _, query = target.partition("?")
    if path != "/api/feed" or len(target) > 2048:
        return None
    try:
        pairs = parse_qsl(query, strict_parsing=True, keep_blank_values=True, max_num_fields=8, errors="strict")
        q = dict(pairs)
        if len(q) != len(pairs) or q.keys() - {"bk", "limit", "before", "src", "sp", "fid", "kinds", "live"}:
            return None
        if q.get("bk") not in ("FortunaSK", "NikeSK", "Tipos", "Synottip", "Stake", "TipsportSK"):
            return None
        if not re.fullmatch(r"[1-9][0-9]{0,2}", q.get("limit", "")) or int(q["limit"]) > 200:
            return None
        if "before" in q and not re.fullmatch(r"[1-9][0-9]{0,17}", q["before"]):
            return None
        if q.get("live", "0") not in ("0", "1") or any(not v or not v.isprintable() or len(v) > 256 for v in q.values()):
            return None
    except ValueError:
        return None
    return path + "?" + urlencode(sorted(q.items()))


def _event_read(target: str) -> str | None:
    path, _, query = target.partition("?")
    keys = {"/api/event": {"bk", "src", "fid"}, "/api/resolution": {"bk", "fid"}, "/api/diag": {"bk"}}.get(path)
    if keys is None or len(target) > 2048:
        return None
    try:
        pairs = parse_qsl(query, strict_parsing=True, keep_blank_values=True, max_num_fields=len(keys), errors="strict")
    except ValueError:
        return None
    q = dict(pairs)
    if q.keys() != keys or q["bk"] not in ("FortunaSK", "NikeSK", "Tipos", "Synottip", "Stake", "TipsportSK"):
        return None
    if any(not v or not v.isprintable() or len(v) > 256 for v in q.values()):
        return None
    return path + "?" + urlencode(sorted(q.items()))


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
        u = urlparse(base)
        if u.scheme != "http" or u.hostname != "127.0.0.1" or not u.port or u.username or u.password or u.path not in ("", "/") or u.query or u.fragment:
            raise ValueError("Upstream musí byť lokálny SSH tunel na 127.0.0.1.")
        self.port, self.ttl = u.port, ttl
        self.cache: dict[str, tuple[float, int, bytes]] = {}
        self.lock = threading.Lock()

    def get(self, path_qs: str) -> tuple[int, bytes]:
        archive = _archive_read(path_qs)
        event = _event_read(path_qs)
        dynamic = archive or event or _feed_read(path_qs)
        if dynamic is None and path_qs not in LIVE_GET:
            return 403, b'{"error":"unsupported_read"}'
        path_qs = dynamic or path_qs
        with self.lock:
            now = time.monotonic()
            hit = self.cache.get(path_qs)
            if hit and now - hit[0] < self.ttl:
                return hit[1], hit[2]
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=6)
            try:
                conn.request("GET", path_qs)
                res = conn.getresponse()
                allowed_status = (200, 400, 404, 410, 413, 503) if archive else (200, 404) if event else (200,)
                if res.status not in allowed_status or res.getheader("Content-Type", "").split(";")[0] != "application/json":
                    raise ValueError("unexpected upstream response")
                body = res.read(4_194_305)
                if len(body) > 4_194_304:
                    raise ValueError("oversized payload")
                data = json.loads(body)
                if not isinstance(data, dict):
                    raise ValueError("invalid payload")
                code = res.status
                if event:
                    if code == 404:
                        if data.get("error") != "unknown_event":
                            raise ValueError("unexpected event error")
                        body = b'{"error":"unknown_event"}'
                    else:
                        path, _, query = event.partition("?")
                        if path == "/api/event":
                            key = dict(parse_qsl(query))
                            if (data.get("bookmaker"), data.get("source"), data.get("id")) != (key["bk"], key["src"], key["fid"]):
                                raise ValueError("unexpected event identity")
                        body = json.dumps(project_event_read(path, data), allow_nan=False).encode()
            except (OSError, ValueError, http.client.HTTPException):
                code, body = 502, b'{"error":"upstream_unavailable"}'
            finally:
                conn.close()
            if not dynamic and not path_qs.startswith("/api/tree?"):
                self.cache[path_qs] = (time.monotonic(), code, body)
            return code, body


class AppState:
    def __init__(self, data_dir: Path, upstream: str | None, seed: bool, *, scanner_state_path: Path | None = None,
                 legacy_path: Path | None = None, production: bool = False):
        self.production = production
        self.scanner_state_path = scanner_state_path
        data_dir = Path(data_dir)
        if production:
            if upstream is None or scanner_state_path is None or seed:
                raise ValueError("Produkčný režim vyžaduje upstream, scanner_state_path a seed=False.")
            package = Path(__file__).resolve().parent
            if data_dir.resolve().is_relative_to(package):
                raise ValueError("Produkčný --data-dir nesmie byť vnútri balíka redesignu.")
            if scanner_state_path.resolve().is_relative_to(data_dir.resolve()):
                raise ValueError("Scanner súbor nesmie byť vnútri --data-dir.")
            if legacy_path is not None and not Path(legacy_path).resolve().is_relative_to(data_dir.resolve()):
                raise ValueError("Legacy tracker.json musí byť vnútri --data-dir.")
        elif upstream is not None and scanner_state_path is not None:
            raise ValueError("Spojenie upstream + scanner_state_path vyžaduje explicitný production=True.")
        self.upstream = Upstream(upstream) if upstream else None
        self.mock = self.upstream is None and scanner_state_path is None and not production
        self.tracker = None
        self.scenario = "normal"
        self.logos = sorted(p.stem for p in (STATIC / "logos").glob("*.*")) if (STATIC / "logos").is_dir() else []
        if self.upstream is not None and not production:
            return
        if self.mock:
            data_dir.mkdir(parents=True, exist_ok=True)
            self.review = ReviewQueue(data_dir / "review.json")
            self.admin = admin_mock.routes()
            self.t0 = time.time()
            self.base = arb_mock.build(self.t0)
        resolve = self._resolve_demo if self.mock else partial(resolve_current, scanner_state_path)
        db_name = "tracker-demo.sqlite3" if self.mock else "tracker.sqlite3"
        store = BetStore(data_dir / db_name, resolve=resolve, legacy_path=legacy_path, demo=self.mock)
        if self.mock and seed:
            seed_demo(store)
        self.tracker = BetTrackerAPI(store, scanner_state_path=scanner_state_path)

    @property
    def mode(self) -> str:
        if self.production:
            return "production"
        if self.upstream is not None:
            return "upstream"
        return "mock" if self.mock else "tracker"

    def _resolve_demo(self, key, first_seen, now):
        if self.scenario in ("empty", "error"):
            return None
        return next((row for row in self.opportunities(now)
                     if row["key"] == key and row["first_seen"] == first_seen
                     and row["actionable"] and row["expires_at"] > now), None)

    def opportunities(self, now: float) -> list[dict]:
        """Ceny sú pevné; vek kurzov sa simuluje (každých ~45 s sa kurz znovu potvrdí, okrem zámerne zastaraného riadku)."""
        hidden = self.review.keys()
        out = []
        for row in self.base:
            if row["key"] in hidden:
                continue
            stale = row["legs"][0]["quote_age_sec"] > 100
            deadline = min(row["event"]["start"], now + 90) if row["actionable"] else now
            legs = []
            for leg in row["legs"]:
                age = leg["quote_age_sec"] + (now - self.t0) if stale else (leg["quote_age_sec"] + (now - self.t0)) % 45
                trace = "|".join(leg[name] for name in ("source", "market_id", "selection_id"))
                legs.append({**leg, "trace": trace, "expires": deadline, "quote_age_sec": round(age, 1),
                             "quote_updated_at": now - age, "updated": now - age})
            out.append({**row, "legs": legs, "canonical_market": row["market"], "expires_at": deadline,
                        "actionable_until": deadline if row["actionable"] else None,
                        "last_seen": now, "last_check": now - min(l["quote_age_sec"] for l in legs),
                        "checks": row["checks"] + int((now - self.t0) / 9)})
        return out


def make_server(app: AppState, host: str = "127.0.0.1", port: int = 18795) -> ThreadingHTTPServer:
    if not app.mock and host != "127.0.0.1":
        raise ValueError("Osobný, produkčný a read-only režim vyžadujú loopback.")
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
            if not 0 <= n <= MAX_POST or self.headers.get("Transfer-Encoding"):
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
                return self._json(200, {"mode": app.mode, "upstream": bool(app.upstream),
                                        "production": app.production, "logos": app.logos,
                                        "now": now, "version": VERSION,
                                        "scenario": None if app.production else app.scenario})
            if app.production:
                if path == "/__preview/scenario":
                    return self._json(403, {"error": "read_only"})
                if path == "/api/app/current" and self.command == "GET":
                    if self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
                        return self._json(403, {"error": "origin"})
                    response = app.tracker.dispatch("GET", path, q, None)
                    return self._json(*response) if response is not None else self._json(404, {"error": "not_found"})
                if tracker_path(path):
                    response = app.tracker.dispatch(self.command, path, q, None)
                    return self._json(*response) if response is not None else self._json(404, {"error": "not_found"})
                code, body = app.upstream.get(self.path)
                return self._send(code, body)
            if app.upstream:
                if tracker_path(path):
                    return self._json(403, {"error": "read_only"})
                if self.path == "/api/app/current" and self.command == "GET":
                    if self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
                        return self._json(403, {"error": "origin"})
                    from .current import snapshot
                    from .snapshot_reader import read_current
                    data = read_current()
                    return self._json(200, snapshot(data, time.time()))
                code, body = app.upstream.get(self.path)
                return self._send(code, body)
            if path == "/api/app/current" and self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
                return self._json(403, {"error": "origin"})
            if app.tracker is not None:
                response = app.tracker.dispatch("GET", path, q, None)
                if response is not None:
                    return self._json(*response)
            if not app.mock:
                return self._json(404, {"error": "not_found"})
            if path == "/api/app/arb":
                if self._scenario_gate(path):
                    return
                rows = [] if app.scenario == "empty" else app.opportunities(now)
                return self._json(200, {"mode": "mock", "now": now, "running": True, "opportunities": rows,
                                        "reported": len(app.review.keys())})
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
                fn = app.admin.get(path)
                return self._json(200, fn(q)) if fn else self._json(404, {"error": "not_found"})
            return self._json(404, {"error": "not_found"})

        # ------------------------------------------------------------------ POST / PUT
        def _mutating(self, path: str):
            self.close_connection = True
            if app.production and not (tracker_path(path) and self.command in ("PUT", "POST")):
                self._json(403, {"error": "read_only"})
                return None
            if app.upstream and not app.production:
                self._json(403, {"error": "read_only"})
                return None
            if not self._host_ok():
                self._json(403, {"error": "host"})
                return None
            if not self._origin_ok():
                self._json(403, {"error": "origin", "message": "Chýba alebo nesedí Origin"})
                return None
            body = self._body()
            if body is None:
                self._json(400, {"error": "invalid_json"})
            return body

        def do_PUT(self):
            path = urlparse(self.path).path
            body = self._mutating(path)
            if body is None:
                return
            return self._json(*(app.tracker.dispatch("PUT", path, {}, body) or (404, {"error": "not_found"})))

        def do_POST(self):
            path = urlparse(self.path).path
            body = self._mutating(path)
            if body is None:
                return
            response = app.tracker.dispatch("POST", path, {}, body)
            if response is not None:
                return self._json(*response)
            if app.mock and path == "/api/app/review/incorrect":
                key = str(body.get("key") or "")
                if not key or not any(r["key"] == key for r in app.base):
                    return self._json(404, {"error": "opportunity_not_found"})
                item = app.review.add(key, {"reason": str(body.get("reason") or "").strip()[:500] or "operator_incorrect_match",
                                            "episode": body.get("episode"), "snapshot": body.get("snapshot")})
                return self._json(200, {"ok": True, "item": item})
            if app.mock and path == "/__preview/reset-reports":
                app.review.clear()
                return self._json(200, {"ok": True})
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
