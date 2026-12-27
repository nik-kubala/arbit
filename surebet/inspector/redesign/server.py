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

from ...bookmaker_registry import SESSION_BOOKS
from ..analytics_overview import window_from_query
from ...ingestion.deeplink import DEFAULT_CAPABILITIES, validate_bookmaker_url
from ..archive_browse import END_KINDS, MAX_SEARCH_LEN, PHASES, STATES
from . import admin_mock, arb_mock
from .bettracker_api import BETS, BetTrackerAPI, resolve_current, resolve_snapshot, tracker_path
from .bettracker_store import BetStore, seed_demo
from .event_projection import project_event_read

STATIC = Path(__file__).resolve().parent / "static"
INSPECTOR_STATIC = Path(__file__).resolve().parents[1] / "static"
SHARED_STATIC = {
    "/static/shared/proxy.js": INSPECTOR_STATIC / "proxy.js",
    "/static/shared/execution.js": INSPECTOR_STATIC / "execution.js",
    "/static/shared/assisted.js": INSPECTOR_STATIC / "assisted.js",
}
FRESHNESS_SHARED_PATH = "/static/shared/freshness.js"
FRESHNESS_STUB = b"/* SurebetFreshness loaded when merged */\n"
DEFAULT_HELPER_URL = "http://127.0.0.1:18791"
HELPER_ORIGIN = "http://127.0.0.1:18790"
HELPER_POST_PATHS = frozenset(("/hud", "/hud-pair", "/prefill", "/attempt", "/profile"))
HELPER_MAX_POST = 16 * 1024
LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]")
MAX_POST = 2 * 1024 * 1024
VERSION = "redesign-preview/2"
CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png",
                 ".ttf": "font/ttf", ".woff2": "font/woff2"}
LIVE_BOOKS = SESSION_BOOKS
# Jediné cesty, ktoré sa smú preposlať na produkčný Inspector (čisté GET bez vedľajších účinkov).
UPSTREAM_GET = ("/api/books", "/api/ops", "/api/host", "/api/servers", "/api/quality/history", "/api/bandwidth")
LIVE_GET = frozenset(("/api/books", "/api/ops", "/api/host", "/api/servers", "/api/arb/history?limit=20",
                      "/api/arb/pending",
                      "/api/review/queue",
                      *(f"/api/tree?bk={b}" for b in LIVE_BOOKS),
                      *(f"/api/quality/history?minutes={n}" for n in (15, 60, 360, 1440)),
                      *(f"/api/bandwidth?range={r}" for r in ("1h", "6h", "24h", "7d", "30d")),
                      *(f"/api/odds?bk={b}&limit=50" for b in LIVE_BOOKS)))
PREVIEW_UPSTREAM_POST_LIMITS = {
    **{f"/api/proxies/{op}": 8192 for op in ("save", "test", "resume")},
    "/api/arb/start": 64 * 1024,
    "/api/arb/revalidate": 16 * 1024,
    "/api/prefill/telemetry": 8 * 1024,
    "/api/arb/prep/start": 16 * 1024,
    "/api/arb/prep/finish": 16 * 1024,
}
BETTRACKER_V2_PREFIX = "/api/bettracker/v2/"
BETTRACKER_V2_GET = frozenset((
    "overview", "daily", "readiness", "bankroll", "actions",
    "attribution", "operations", "tickets", "report", "audit", "command",
))
BETTRACKER_V2_POST_LIMITS = {
    "command": 64 * 1024,
    "statements/preview": 5 * 1024 * 1024,
    "statements/confirm": 5 * 1024 * 1024 + 512 * 1024,
}
PILOT_PREFIX = "/api/pilot/"
PILOT_MAX_POST = 8 * 1024
PILOT_MAX_JSON_BYTES = 8 * 1024 * 1024
PILOT_MAX_PNG_BYTES = 8 * 1024 * 1024
PILOT_AUDITS_QUERY_KEYS = frozenset(("limit", "offset", "status", "mode", "date"))
PILOT_ATTEMPTS_QUERY_KEYS = frozenset({"limit", "offset", "category", "bookmaker", "hours"})
PILOT_SESSION_ACTIONS = frozenset(("login-start", "login-stop", "check", "logout"))
_PILOT_BOOKMAKER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_PILOT_ATTEMPT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,127}$")
_PILOT_PNG_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}\.png$")
PREVIEW_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; connect-src 'self'; object-src 'none'; "
    "base-uri 'self'; frame-ancestors 'none'; form-action 'self'"
)
PREVIEW_DOC_HEADERS = (
    ("Content-Security-Policy", PREVIEW_CSP),
    ("X-Frame-Options", "DENY"),
)
_PROXY_JSON_STATUSES = frozenset((200, 201, 400, 401, 403, 404, 409, 413, 422, 429, 503))
_PILOT_JSON_STATUSES = _PROXY_JSON_STATUSES | frozenset((502,))
SCENARIOS = ("normal", "empty", "slow", "error")


def _parse_loopback_http(base: str, label: str = "Upstream") -> int:
    u = urlparse(base)
    if (u.scheme != "http" or u.hostname != "127.0.0.1" or not u.port
            or u.username or u.password or u.path not in ("", "/") or u.query or u.fragment):
        raise ValueError(f"{label} musí byť lokálny HTTP endpoint na 127.0.0.1.")
    return u.port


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
        if q.get("bk") not in LIVE_BOOKS:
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
    keys = {"/api/event": {"bk", "src", "fid"}, "/api/resolution": {"bk", "fid"}, "/api/diag": {"bk"},
            "/api/arb/leg": {"bookmaker", "source", "fixture"}}.get(path)
    if keys is None or len(target) > 2048:
        return None
    try:
        pairs = parse_qsl(query, strict_parsing=True, keep_blank_values=True, max_num_fields=len(keys), errors="strict")
    except ValueError:
        return None
    q = dict(pairs)
    if len(q) != len(pairs) or q.keys() != keys:
        return None
    if path == "/api/arb/leg" and q.get("source") not in ("prematch", "prematch-cdp"):
        return None
    book = q.get("bk") or q.get("bookmaker")
    if book not in LIVE_BOOKS:
        return None
    if any(not v or not v.isprintable() or len(v) > 256 for v in q.values()):
        return None
    return path + "?" + urlencode(sorted(q.items()))


def _preview_upstream_get_spec(target: str) -> tuple[str, float, bool] | None:
    """Validuje R16-R20 GET trasy povolené iba v režime preview_tracker.

    Vráti ``(normalized_target, cache_ttl, allow_auth)`` alebo ``None`` pre inú cestu.
    Pri neplatných query parametroch vyhodí ``ValueError``.
    """
    path, _, query = target.partition("?")
    if len(target) > 2048:
        raise ValueError("query_too_long")
    if path == "/api/resources":
        if target != path:
            raise ValueError("unexpected_query")
        return path, 0.0, False
    if path in ("/api/proxies", "/api/arb", "/api/execution-policy/presets", "/api/arb-analytics"):
        if query:
            raise ValueError("unexpected_query")
        ttl = 60.0 if path == "/api/execution-policy/presets" else 45.0 if path == "/api/arb-analytics" else 0.0
        return path, ttl, False
    if path == "/api/analytics/overview":
        return path + "?window=" + window_from_query(query), 0.0, False
    if path == "/api/analytics/scorecard":
        if not query:
            return path, 0.0, True
        pairs = parse_qsl(query, strict_parsing=True, keep_blank_values=True, max_num_fields=4, errors="strict")
        q = dict(pairs)
        if len(q) != len(pairs) or q.keys() - {"low_sample_n"}:
            raise ValueError("invalid_query")
        raw_n = q["low_sample_n"]
        if not re.fullmatch(r"[1-9][0-9]{0,4}", raw_n) or not 1 <= int(raw_n) <= 10000:
            raise ValueError("low_sample_n")
        return path + "?" + urlencode(sorted(q.items())), 0.0, True
    if path == "/api/prefill/support-matrix":
        allowed = {"bookmaker", "sport", "market_family", "market_key"}
        if not query:
            return path, 60.0, False
        pairs = parse_qsl(query, strict_parsing=True, keep_blank_values=True, max_num_fields=8, errors="strict")
        q = dict(pairs)
        if len(q) != len(pairs) or q.keys() - allowed:
            raise ValueError("invalid_query")
        if any(not v or not v.isprintable() or len(v) > 128 for v in q.values()):
            raise ValueError("invalid_query")
        return path + "?" + urlencode(sorted(q.items())), 60.0, False
    if path == "/api/prefill/telemetry":
        allowed = {"limit", "bookmaker", "event_kind", "sport", "market_family"}
        if not query:
            return path, 0.0, False
        pairs = parse_qsl(query, strict_parsing=True, keep_blank_values=True, max_num_fields=8, errors="strict")
        q = dict(pairs)
        if len(q) != len(pairs) or q.keys() - allowed:
            raise ValueError("invalid_query")
        if any(not v or not v.isprintable() or len(v) > 128 for v in q.values()):
            raise ValueError("invalid_query")
        if "limit" in q and (not re.fullmatch(r"[1-9][0-9]{0,3}", q["limit"]) or not 1 <= int(q["limit"]) <= 1000):
            raise ValueError("limit")
        return path + "?" + urlencode(sorted(q.items())), 0.0, False
    if path == "/api/arb/prep/stats":
        allowed = {"bookmaker", "sport", "market_family", "books"}
        if not query:
            return path, 0.0, False
        pairs = parse_qsl(query, strict_parsing=True, keep_blank_values=True, max_num_fields=8, errors="strict")
        q = dict(pairs)
        if len(q) != len(pairs) or q.keys() - allowed:
            raise ValueError("invalid_query")
        if any(not v or not v.isprintable() or len(v) > 256 for v in q.values()):
            raise ValueError("invalid_query")
        return path + "?" + urlencode(sorted(q.items())), 0.0, False
    return None


def _bettracker_v2_get_target(path: str, query: str) -> str | None:
    """Validuje povolené GET podtrasy `/api/bettracker/v2/<subpath>` a ich query reťazec."""
    sub = path[len(BETTRACKER_V2_PREFIX):]
    if sub not in BETTRACKER_V2_GET:
        return None
    if not query:
        return path
    if len(query) > 2048:
        raise ValueError("query_too_long")
    pairs = parse_qsl(query, strict_parsing=True, keep_blank_values=True, max_num_fields=16, errors="strict")
    q = dict(pairs)
    if len(q) != len(pairs):
        raise ValueError("duplicate_query")
    for k, v in pairs:
        if not re.fullmatch(r"[A-Za-z0-9_]{1,64}", k) or not v.isprintable() or len(v) > 256:
            raise ValueError("invalid_query")
    return path + "?" + urlencode(pairs)


def _pilot_get_target(raw_target: str) -> tuple[str | None, bool]:
    """Validuje povolené GET trasy `/api/pilot/*` podľa zamknutej zmluvy v1.

    Vráti ``(normalized_target, is_screenshot)``, ``(None, False)`` pre neznámu podcestu,
    alebo vyhodí ``ValueError`` pri neplatných segmentoch, traversal vzoroch alebo query.
    """
    if len(raw_target) > 2048 or "#" in raw_target:
        raise ValueError("invalid_target")
    raw_path, sep, raw_query = raw_target.partition("?")
    if not raw_path.startswith(PILOT_PREFIX):
        raise ValueError("invalid_prefix")
    if "%" in raw_path or "\\" in raw_path or ";" in raw_path:
        raise ValueError("invalid_path_chars")
    rel = raw_path[len(PILOT_PREFIX):]
    if not rel or rel.endswith("/"):
        raise ValueError("empty_segment")
    segments = rel.split("/")
    if any(not seg or ".." in seg or seg == "." for seg in segments):
        raise ValueError("invalid_segment")
    if segments == ["analytics"]:
        return raw_path + "?window=" + window_from_query(raw_query), False
    if segments in (["status"], ["chrome-proxy"]):
        if sep or raw_query:
            raise ValueError("unexpected_query")
        return raw_path, False
    if segments in (["audits"], ["attempts"], ["history"]):
        if not sep:
            return raw_path, False
        if not raw_query:
            raise ValueError("invalid_query")
        pairs = parse_qsl(raw_query, strict_parsing=True, keep_blank_values=True, max_num_fields=8, errors="strict")
        q = dict(pairs)
        allowed = PILOT_AUDITS_QUERY_KEYS if segments == ["audits"] else PILOT_ATTEMPTS_QUERY_KEYS
        if segments == ['history']:
            allowed = {'offset','match','status','reason','bookmaker'}
        if len(q) != len(pairs) or q.keys() - allowed:
            raise ValueError("invalid_query")
        if any(not v or not v.strip() or not v.isprintable() or len(v) > 128 for _, v in pairs):
            raise ValueError("invalid_query")
        return raw_path + "?" + urlencode(pairs), False
    if len(segments) == 2 and segments[0] == "audits":
        if not _PILOT_ATTEMPT_ID_RE.fullmatch(segments[1]):
            raise ValueError("invalid_attempt_id")
        if sep or raw_query:
            raise ValueError("unexpected_query")
        return raw_path, False
    if len(segments) >= 3 and segments[0] == "audits" and segments[2] == "screenshot":
        if (len(segments) != 4
                or not _PILOT_ATTEMPT_ID_RE.fullmatch(segments[1])
                or not _PILOT_PNG_NAME_RE.fullmatch(segments[3])):
            raise ValueError("invalid_screenshot_path")
        if sep or raw_query:
            raise ValueError("unexpected_query")
        return raw_path, True
    return None, False


def _pilot_post_target(raw_target: str) -> str | None:
    """Validuje povolené POST trasy `/api/pilot/*` podľa zamknutej zmluvy v1.

    Vráti normalizovanú cestu, ``None`` pre neznámu podcestu, alebo vyhodí ``ValueError``
    pri query reťazci alebo neplatných segmentoch.
    """
    if len(raw_target) > 2048 or "#" in raw_target:
        raise ValueError("invalid_target")
    raw_path, sep, raw_query = raw_target.partition("?")
    if not raw_path.startswith(PILOT_PREFIX):
        raise ValueError("invalid_prefix")
    if "%" in raw_path or "\\" in raw_path or ";" in raw_path:
        raise ValueError("invalid_path_chars")
    if sep or raw_query:
        raise ValueError("unexpected_query")
    rel = raw_path[len(PILOT_PREFIX):]
    if not rel or rel.endswith("/"):
        raise ValueError("empty_segment")
    segments = rel.split("/")
    if any(not seg or ".." in seg or seg == "." for seg in segments):
        raise ValueError("invalid_segment")
    if segments in (["config"], ["sync-accounts"], ["chrome-proxy"], ["live-policy"], ["emergency-stop"], ["sessions", "keepalive"]):
        return raw_path
    if len(segments) == 3 and segments[0] == "session" and segments[2] in PILOT_SESSION_ACTIONS:
        if not _PILOT_BOOKMAKER_RE.fullmatch(segments[1]):
            raise ValueError("invalid_bookmaker_segment")
        return raw_path
    return None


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
        self.port = _parse_loopback_http(base, "Upstream")
        self.netloc = f"127.0.0.1:{self.port}"
        self.origin = f"http://{self.netloc}"
        self.ttl = ttl
        self.cache: dict[str, tuple[float, int, bytes]] = {}
        self.lock = threading.Lock()
        self._pilot_available_until: float = 0.0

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
                        if path == "/api/arb/leg":
                            book = dict(parse_qsl(query))["bookmaker"]
                            caps_in = data.get("capabilities")
                            url = data.get("event_url")
                            if isinstance(caps_in, dict) and caps_in.get("event_link") is not True:
                                url = None
                            elif url is not None and not validate_bookmaker_url(url, DEFAULT_CAPABILITIES[book].allowed_domains)[0]:
                                raise ValueError("unexpected event URL")
                            body = json.dumps({"event_url": url}).encode()
                        else:
                            body = json.dumps(project_event_read(path, data), allow_nan=False).encode()
            except (OSError, ValueError, http.client.HTTPException):
                code, body = 502, b'{"error":"upstream_unavailable"}'
            finally:
                conn.close()
            if not dynamic and not path_qs.startswith("/api/tree?"):
                self.cache[path_qs] = (time.monotonic(), code, body)
            return code, body

    def fetch_script(self, path: str, *, timeout: float = 2.5) -> bytes | None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            conn.request("GET", path, headers={"Host": self.netloc})
            res = conn.getresponse()
            ctype = res.getheader("Content-Type", "").split(";")[0].strip().lower()
            if res.status != 200 or ctype not in ("text/javascript", "application/javascript"):
                return None
            body = res.read(512 * 1024 + 1)
            if not body or len(body) > 512 * 1024:
                return None
            return body
        except (OSError, http.client.HTTPException):
            return None
        finally:
            conn.close()

    def preview_get(self, path_qs: str, *, cache_ttl: float = 0.0, auth: str | None = None,
                    send_origin: bool = False, timeout: float = 15.0,
                    max_bytes: int = 8 * 1024 * 1024) -> tuple[int, bytes]:
        # Autorizované odpovede sa NIKDY neukladajú do cache ani nelogujú.
        if cache_ttl > 0 and auth is None:
            with self.lock:
                hit = self.cache.get(path_qs)
                if hit and time.monotonic() - hit[0] < cache_ttl:
                    return hit[1], hit[2]
        headers = {"Host": self.netloc}
        if send_origin:
            headers["Origin"] = self.origin
        if auth is not None:
            headers["Authorization"] = auth
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            conn.request("GET", path_qs, headers=headers)
            res = conn.getresponse()
            ctype = res.getheader("Content-Type", "").split(";")[0].strip().lower()
            if res.status not in _PROXY_JSON_STATUSES or ctype != "application/json":
                raise ValueError("unexpected upstream response")
            body = res.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise ValueError("oversized payload")
            if not isinstance(json.loads(body), dict):
                raise ValueError("invalid payload")
            code = res.status
        except (OSError, ValueError, http.client.HTTPException):
            code, body = 502, b'{"error":"upstream_unavailable"}'
        finally:
            conn.close()
        if cache_ttl > 0 and auth is None and code == 200:
            with self.lock:
                self.cache[path_qs] = (time.monotonic(), code, body)
        return code, body

    def preview_post(self, path: str, raw_body: bytes, *, auth: str | None = None,
                     timeout: float = 30.0, max_bytes: int = 16 * 1024 * 1024) -> tuple[int, bytes]:
        headers = {
            "Host": self.netloc,
            "Origin": self.origin,
            "Content-Type": "application/json",
            "Content-Length": str(len(raw_body)),
        }
        if auth is not None:
            headers["Authorization"] = auth
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            conn.request("POST", path, body=raw_body, headers=headers)
            res = conn.getresponse()
            ctype = res.getheader("Content-Type", "").split(";")[0].strip().lower()
            if res.status not in _PROXY_JSON_STATUSES or ctype != "application/json":
                raise ValueError("unexpected upstream response")
            body = res.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise ValueError("oversized payload")
            if not isinstance(json.loads(body), dict):
                raise ValueError("invalid payload")
            return res.status, body
        except (OSError, ValueError, http.client.HTTPException):
            return 502, b'{"error":"upstream_unavailable"}'
        finally:
            conn.close()

    def pilot_available(self, *, timeout: float = 1.5) -> bool:
        """Ľahká sonda, či upstream vystavuje `/api/pilot/status` (200/401/403 => True; inak False).

        Pozitívny výsledok sa krátko kešuje (5 s); `False` sa nikdy nekešuje, aby sa
        pri neskoršom štarte upstreamu sekcia okamžite sprístupnila.
        """
        with self.lock:
            if time.monotonic() < self._pilot_available_until:
                return True
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            conn.request("GET", "/api/pilot/status", headers={
                "Host": self.netloc,
                "Origin": self.origin,
                "Accept": "application/json",
            })
            res = conn.getresponse()
            res.read(64 * 1024)
            if res.status in (200, 401, 403):
                with self.lock:
                    self._pilot_available_until = time.monotonic() + 5.0
                return True
            return False
        except (OSError, http.client.HTTPException):
            return False
        finally:
            conn.close()

    def pilot_json(
        self,
        method: str,
        path_qs: str,
        raw_body: bytes | None = None,
        *,
        auth: str | None = None,
        timeout: float = 30.0,
        max_bytes: int = PILOT_MAX_JSON_BYTES,
    ) -> tuple[int, bytes]:
        """Neukladaný JSON passthrough pre `/api/pilot/*` (len Bearer Authorization; bez Cookie/X-Forwarded-*)."""
        headers = {
            "Host": self.netloc,
            "Origin": self.origin,
            "Accept": "application/json",
        }
        if raw_body is not None:
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(raw_body))
        if auth is not None:
            headers["Authorization"] = auth
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            conn.request(method, path_qs, body=raw_body, headers=headers)
            res = conn.getresponse()
            ctype = res.getheader("Content-Type", "").split(";")[0].strip().lower()
            if res.status not in _PILOT_JSON_STATUSES or ctype != "application/json":
                raise ValueError("unexpected upstream response")
            body = res.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise ValueError("oversized payload")
            if not isinstance(json.loads(body), (dict, list)):
                raise ValueError("invalid payload")
            return res.status, body
        except (OSError, ValueError, http.client.HTTPException):
            return 502, b'{"error":"upstream_unavailable"}'
        finally:
            conn.close()

    def pilot_binary(
        self,
        path_qs: str,
        *,
        auth: str | None = None,
        timeout: float = 15.0,
        max_bytes: int = PILOT_MAX_PNG_BYTES,
    ) -> tuple[int, bytes, str]:
        """Neukladaný binárny PNG passthrough pre `/api/pilot/audits/{id}/screenshot/{file}` (<= 8 MiB)."""
        headers = {
            "Host": self.netloc,
            "Origin": self.origin,
            "Accept": "image/png, application/json",
        }
        if auth is not None:
            headers["Authorization"] = auth
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            conn.request("GET", path_qs, headers=headers)
            res = conn.getresponse()
            ctype = res.getheader("Content-Type", "").split(";")[0].strip().lower()
            if res.status == 200 and ctype == "image/png":
                cl_raw = res.getheader("Content-Length")
                if cl_raw is not None:
                    try:
                        declared_len = int(cl_raw)
                    except ValueError:
                        raise ValueError("invalid content length")
                    if declared_len < 8 or declared_len > max_bytes:
                        raise ValueError("invalid png content length")
                sig = res.read(8)
                if sig != b"\x89PNG\r\n\x1a\n":
                    raise ValueError("invalid png signature")
                rest_limit = max_bytes - len(sig)
                rest = res.read(rest_limit + 1)
                if len(rest) > rest_limit:
                    raise ValueError("oversized png payload")
                return 200, sig + rest, "image/png"
            if res.status in _PILOT_JSON_STATUSES and res.status != 200 and ctype == "application/json":
                cap = min(max_bytes, PILOT_MAX_JSON_BYTES)
                cl_raw = res.getheader("Content-Length")
                if cl_raw is not None:
                    try:
                        declared_len = int(cl_raw)
                    except ValueError:
                        raise ValueError("invalid content length")
                    if declared_len < 2 or declared_len > cap:
                        raise ValueError("invalid json content length")
                body = res.read(cap + 1)
                if len(body) > cap or not isinstance(json.loads(body), (dict, list)):
                    raise ValueError("invalid json error payload")
                return res.status, body, "application/json; charset=utf-8"
            raise ValueError("unexpected upstream response")
        except (OSError, ValueError, http.client.HTTPException):
            return 502, b'{"error":"upstream_unavailable"}', "application/json; charset=utf-8"
        finally:
            conn.close()


class HelperProxy:
    """Same-origin loopback proxy na lokálny prefill helper (127.0.0.1:18791)."""

    def __init__(self, base: str = DEFAULT_HELPER_URL):
        self.port = _parse_loopback_http(base, "Helper URL")
        self.netloc = f"127.0.0.1:{self.port}"

    def status(self) -> tuple[int, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2.5)
        try:
            conn.request("GET", "/status", headers={
                "Host": self.netloc,
                "Origin": HELPER_ORIGIN,
            })
            res = conn.getresponse()
            ctype = res.getheader("Content-Type", "").split(";")[0].strip().lower()
            body = res.read(256 * 1024 + 1)
            if res.status == 200 and ctype == "application/json" and len(body) <= 256 * 1024 and isinstance(json.loads(body), dict):
                return 200, body
        except (OSError, ValueError, http.client.HTTPException):
            pass
        finally:
            conn.close()
        return 200, b'{"ok":false,"reachable":false,"status":"offline"}'

    def post(self, subpath: str, raw_body: bytes) -> tuple[int, bytes]:
        if subpath not in HELPER_POST_PATHS:
            return 403, b'{"error":"read_only"}'
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30.0)
        try:
            conn.request("POST", subpath, body=raw_body, headers={
                "Host": self.netloc,
                "Origin": HELPER_ORIGIN,
                "Content-Type": "application/json",
                "Content-Length": str(len(raw_body)),
            })
            res = conn.getresponse()
            ctype = res.getheader("Content-Type", "").split(";")[0].strip().lower()
            body = res.read(1024 * 1024 + 1)
            if ctype == "application/json" and len(body) <= 1024 * 1024 and isinstance(json.loads(body), dict):
                return res.status, body
            return 502, b'{"ok":false,"error":"helper_bad_response"}'
        except (OSError, http.client.HTTPException):
            return 503, b'{"ok":false,"reachable":false,"error":"helper_unreachable"}'
        except ValueError:
            return 502, b'{"ok":false,"error":"helper_bad_response"}'
        finally:
            conn.close()


class AppState:
    def __init__(self, data_dir: Path, upstream: str | None, seed: bool, *, scanner_state_path: Path | None = None,
                 legacy_path: Path | None = None, production: bool = False, preview_tracker: bool = False,
                 helper_url: str | None = None):
        if preview_tracker and (not upstream or production or scanner_state_path or seed or legacy_path):
            raise ValueError("Lokálny náhľad vyžaduje iba upstream, bez importu a ukážkových dát.")
        self.preview_tracker = preview_tracker
        self.helper = HelperProxy(helper_url or DEFAULT_HELPER_URL) if (preview_tracker or helper_url is not None) else None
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
            if preview_tracker:
                from .snapshot_reader import SnapshotReader
                self.reader = SnapshotReader(ttl=0)
                self.request_data = threading.local()
                store = BetStore(data_dir / "tracker-preview.sqlite3", resolve=self._resolve_preview)
                self.tracker = BetTrackerAPI(store)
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

    def _resolve_preview(self, key, first_seen, now):
        return resolve_snapshot(self.request_data.snapshot, key, first_seen, now)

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
        def _send(
            self,
            code: int,
            body: bytes,
            ctype: str = "application/json; charset=utf-8",
            extra_headers: tuple[tuple[str, str], ...] = (),
        ) -> None:
            self.send_response(code)
            if code != 204:
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            for hdr_name, hdr_val in extra_headers:
                self.send_header(hdr_name, hdr_val)
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            if code != 204 and body and self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, code: int, data: object) -> None:
            self._send(code, json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str).encode())

        def _host_ok(self) -> bool:
            hosts = self.headers.get_all("Host", [])
            return len(hosts) == 1 and hosts[0].rsplit(":", 1)[0] in LOCAL_HOSTS

        def _origin_ok(self) -> bool:
            hosts = self.headers.get_all("Host", [])
            origins = self.headers.get_all("Origin", [])
            if len(hosts) != 1 or len(origins) != 1:
                return False
            u = urlparse(origins[0])
            return u.scheme == "http" and u.netloc == hosts[0] and u.path == "" and not u.query and not u.fragment

        def _single_auth(self) -> tuple[bool, str | None]:
            auths = self.headers.get_all("Authorization", [])
            if not auths:
                return True, None
            if len(auths) != 1:
                return False, None
            return True, auths[0]

        def _pilot_bearer_auth(self) -> str | None:
            """Vyžaduje práve jednu dobre formátovanú `Authorization: Bearer <token>` hlavičku."""
            auths = self.headers.get_all("Authorization", [])
            if len(auths) != 1:
                return None
            val = auths[0]
            if not val.startswith("Bearer "):
                return None
            token = val[len("Bearer "):]
            if not token or any(ch.isspace() or not ch.isprintable() for ch in token):
                return None
            return val

        def _get_origin_ok(self) -> bool:
            """Pre GET povoľuje chýbajúci Origin alebo presný same-origin Origin."""
            if self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
                return False
            origins = self.headers.get_all("Origin", [])
            if not origins:
                return True
            return self._origin_ok()

        def _read_proxy_json_body(self, max_bytes: int, *, require_cl: bool = False) -> tuple[bytes | None, int, dict | None]:
            if self.headers.get("Transfer-Encoding") is not None:
                return None, 400, {"error": "invalid_request"}
            lengths = self.headers.get_all("Content-Length", [])
            if require_cl and len(lengths) != 1:
                return None, 400, {"error": "invalid_request"}
            if len(lengths) > 1:
                return None, 400, {"error": "invalid_request"}
            try:
                n = int(lengths[0]) if lengths else 0
            except ValueError:
                return None, 400, {"error": "size"}
            if n < 0:
                return None, 400, {"error": "size"}
            if n > max_bytes:
                return None, 413, {"error": "size"}
            raw = self.rfile.read(n) if n else b""
            if len(raw) != n:
                return None, 400, {"error": "invalid_json"}
            if not raw:
                if require_cl:
                    return None, 400, {"error": "invalid_request"}
                raw = b"{}"
            try:
                parsed = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                return None, 400, {"error": "invalid_json"}
            if not isinstance(parsed, dict):
                return None, 400, {"error": "invalid_json"}
            return raw, 200, None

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
                page = "preview.html" if app.preview_tracker else "index.html"
                extra = PREVIEW_DOC_HEADERS if app.preview_tracker else ()
                return self._send(200, (STATIC / page).read_bytes(), CONTENT_TYPES[".html"], extra)
            if path == "/favicon.ico":
                return self._send(204, b"")
            if path in SHARED_STATIC:
                f = SHARED_STATIC[path]
                if not f.is_file():
                    return self._json(404, {"error": "not_found"})
                return self._send(200, f.read_bytes(), CONTENT_TYPES[".js"])
            if path == FRESHNESS_SHARED_PATH:
                local_freshness = INSPECTOR_STATIC / "freshness.js"
                if local_freshness.is_file():
                    return self._send(200, local_freshness.read_bytes(), CONTENT_TYPES[".js"])
                if app.preview_tracker and app.upstream:
                    proxied = app.upstream.fetch_script("/freshness.js")
                    if proxied is not None:
                        return self._send(200, proxied, CONTENT_TYPES[".js"])
                return self._send(200, FRESHNESS_STUB, CONTENT_TYPES[".js"])
            if path.startswith("/static/"):
                rel = Path(path[len("/static/"):])
                f = (STATIC / rel).resolve()
                if STATIC.resolve() not in f.parents or not f.is_file() or f.suffix not in CONTENT_TYPES:
                    return self._json(404, {"error": "not_found"})
                extra = PREVIEW_DOC_HEADERS if (app.preview_tracker and f.name == "preview.html") else ()
                return self._send(200, f.read_bytes(), CONTENT_TYPES[f.suffix], extra)
            if path == "/api/app/meta":
                return self._json(200, {"mode": app.mode, "upstream": bool(app.upstream),
                                        "production": app.production, "logos": app.logos,
                                        "preview_tracker": app.preview_tracker,
                                        "resources": bool(app.preview_tracker and app.upstream),
                                        "bettracker_v2": bool(app.preview_tracker and app.upstream is not None),
                                        "helper_proxy": bool(app.preview_tracker),
                                        "pilot_available": bool(
                                            app.preview_tracker and app.upstream is not None
                                            and app.upstream.pilot_available()
                                        ),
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
                if path.startswith(PILOT_PREFIX) or path == PILOT_PREFIX[:-1]:
                    return self._json(403, {"error": "forbidden"})
                code, body = app.upstream.get(self.path)
                return self._send(code, body)
            if app.upstream:
                if tracker_path(path):
                    if app.preview_tracker and self.command == "GET":
                        return self._json(*app.tracker.dispatch("GET", path, q, None))
                    return self._json(403, {"error": "read_only"})
                if self.path == "/api/app/current" and self.command == "GET":
                    if self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
                        return self._json(403, {"error": "origin"})
                    from .current import snapshot
                    from .snapshot_reader import read_current
                    data = read_current()
                    return self._json(200, snapshot(data, time.time()))
                if app.preview_tracker and self.command == "GET":
                    if path == "/api/helper/status":
                        if self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
                            return self._json(403, {"error": "origin"})
                        if url.query:
                            return self._json(400, {"error": "invalid_query"})
                        code, body = app.helper.status()
                        return self._send(code, body)
                    if path.startswith(BETTRACKER_V2_PREFIX):
                        if self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
                            return self._json(403, {"error": "origin"})
                        try:
                            target = _bettracker_v2_get_target(path, url.query)
                        except ValueError:
                            return self._json(400, {"error": "invalid_request"})
                        if target is None:
                            return self._json(403, {"error": "unsupported_read"})
                        ok_auth, auth = self._single_auth()
                        if not ok_auth:
                            return self._json(403, {"error": "forbidden"})
                        code, body = app.upstream.preview_get(target, cache_ttl=0.0, auth=auth, send_origin=True)
                        return self._send(code, body)
                    if path.startswith(PILOT_PREFIX) or path == PILOT_PREFIX[:-1]:
                        if not self._get_origin_ok():
                            return self._json(403, {"error": "origin"})
                        auth = self._pilot_bearer_auth()
                        if auth is None:
                            return self._json(403, {"error": "forbidden"})
                        try:
                            target, is_screenshot = _pilot_get_target(self.path)
                        except ValueError:
                            return self._json(400, {"error": "invalid_request"})
                        if target is None:
                            return self._json(403, {"error": "unsupported_read"})
                        if is_screenshot:
                            code, body, ctype = app.upstream.pilot_binary(target, auth=auth)
                            return self._send(code, body, ctype)
                        code, body = app.upstream.pilot_json("GET", target, auth=auth, timeout=20.0)
                        return self._send(code, body)
                    try:
                        spec = _preview_upstream_get_spec(self.path)
                    except ValueError:
                        return self._json(400, {"error": "invalid_query"})
                    if spec is not None:
                        if path == "/api/resources" and not self._get_origin_ok():
                            return self._json(403, {"error": "origin"})
                        if self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
                            return self._json(403, {"error": "origin"})
                        target, cache_ttl, allow_auth = spec
                        auth = None
                        if allow_auth:
                            ok_auth, auth = self._single_auth()
                            if not ok_auth:
                                return self._json(403, {"error": "forbidden"})
                        code, body = app.upstream.preview_get(target, cache_ttl=cache_ttl, auth=auth)
                        return self._send(code, body)
                if path.startswith(PILOT_PREFIX) or path == PILOT_PREFIX[:-1]:
                    return self._json(403, {"error": "forbidden"})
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
            if app.upstream and not (app.tracker and tracker_path(path) and self.command in ("PUT", "POST")):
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

        def _preview_proxy_post(self, url) -> bool:
            """Obslúži povolené POST proxy trasy výhradne v režime preview_tracker."""
            path = url.path
            if not app.preview_tracker:
                return False
            if path.startswith("/api/helper/"):
                sub = path[len("/api/helper"):]
                if sub not in HELPER_POST_PATHS:
                    return False
                self.close_connection = True
                if not self._host_ok():
                    self._json(403, {"error": "host"})
                    return True
                if not self._origin_ok():
                    self._json(403, {"error": "origin", "message": "Chýba alebo nesedí Origin"})
                    return True
                if url.query:
                    self._json(400, {"error": "invalid_request"})
                    return True
                raw, err_code, err_body = self._read_proxy_json_body(HELPER_MAX_POST)
                if raw is None:
                    self._json(err_code, err_body)
                    return True
                code, body = app.helper.post(sub, raw)
                self._send(code, body)
                return True
            if app.upstream is None:
                return False
            if path.startswith(BETTRACKER_V2_PREFIX):
                sub = path[len(BETTRACKER_V2_PREFIX):]
                max_bytes = BETTRACKER_V2_POST_LIMITS.get(sub)
                if max_bytes is None:
                    return False
                self.close_connection = True
                if not self._host_ok():
                    self._json(403, {"error": "host"})
                    return True
                if not self._origin_ok():
                    self._json(403, {"error": "origin", "message": "Chýba alebo nesedí Origin"})
                    return True
                if url.query:
                    self._json(400, {"error": "invalid_request"})
                    return True
                ok_auth, auth = self._single_auth()
                if not ok_auth:
                    self._json(403, {"error": "forbidden"})
                    return True
                raw, err_code, err_body = self._read_proxy_json_body(max_bytes, require_cl=True)
                if raw is None:
                    self._json(err_code, err_body)
                    return True
                code, body = app.upstream.preview_post(path, raw, auth=auth)
                self._send(code, body)
                return True
            max_bytes = PREVIEW_UPSTREAM_POST_LIMITS.get(path)
            if max_bytes is not None:
                self.close_connection = True
                if not self._host_ok():
                    self._json(403, {"error": "host"})
                    return True
                if not self._origin_ok():
                    self._json(403, {"error": "origin", "message": "Chýba alebo nesedí Origin"})
                    return True
                if url.query:
                    self._json(400, {"error": "invalid_request"})
                    return True
                raw, err_code, err_body = self._read_proxy_json_body(max_bytes)
                if raw is None:
                    self._json(err_code, err_body)
                    return True
                code, body = app.upstream.preview_post(path, raw)
                self._send(code, body)
                return True
            return False

        def _preview_proxy_pilot_post(self, url) -> bool:
            """Obslúži povolené POST `/api/pilot/*` trasy výhradne v režime preview_tracker."""
            path = url.path
            if not (path.startswith(PILOT_PREFIX) or path == PILOT_PREFIX[:-1]):
                return False
            if not (app.preview_tracker and app.upstream is not None):
                if app.upstream is not None:
                    self.close_connection = True
                    self._json(403, {"error": "forbidden"})
                    return True
                return False
            self.close_connection = True
            if not self._host_ok():
                self._json(403, {"error": "host"})
                return True
            if not self._origin_ok():
                self._json(403, {"error": "origin", "message": "Chýba alebo nesedí Origin"})
                return True
            auth = self._pilot_bearer_auth()
            if auth is None:
                self._json(403, {"error": "forbidden"})
                return True
            try:
                target = _pilot_post_target(self.path)
            except ValueError:
                self._json(400, {"error": "invalid_request"})
                return True
            if target is None:
                self._json(403, {"error": "read_only"})
                return True
            raw, err_code, err_body = self._read_proxy_json_body(PILOT_MAX_POST, require_cl=False)
            if raw is None:
                self._json(err_code, err_body)
                return True
            timeout = 290.0 if target == "/api/pilot/chrome-proxy" else (60.0 if target == "/api/pilot/sessions/keepalive" else 45.0)
            code, body = app.upstream.pilot_json("POST", target, raw, auth=auth, timeout=timeout)
            self._send(code, body)
            return True

        def do_PUT(self):
            path = urlparse(self.path).path
            body = self._mutating(path)
            if body is None:
                return
            return self._json(*(app.tracker.dispatch("PUT", path, {}, body) or (404, {"error": "not_found"})))

        def do_POST(self):
            url = urlparse(self.path)
            path = url.path
            if self._preview_proxy_pilot_post(url):
                return
            if self._preview_proxy_post(url):
                return
            body = self._mutating(path)
            if body is None:
                return
            if app.preview_tracker and path == BETS:
                # SSH pred SQLite transakciou; každé vlákno má len vlastnú snímku.
                app.request_data.snapshot = app.reader.read_current()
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
