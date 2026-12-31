"""HTTP server inšpektora: statické súbory, JSON API a SSE kanál zmien.

Štandardný ThreadingHTTPServer (vlákno na spojenie) – SSE spojenie drží vlastné vlákno a nič sa nebufferuje.
Počúva len na localhoste; Host hlavička musí byť localhost (ochrana pred DNS rebindingom), POST navyše
vyžaduje rovnaký Origin.
"""
from __future__ import annotations

import html
import logging
import json
import os
from .. import execution_policy
from ..bookmaker_registry import DISPLAY_NAMES
from ..ingestion import registry
from .arb_analytics import analytics
from . import analytics_overview
from .bookmaker_scorecard import (
    ScorecardCache,
    _is_explicitly_unlocked as _bt_explicitly_unlocked,
    scorecard as bookmaker_scorecard_view,
)
from .market_prioritizer import prioritize_unclassified_markets
from .shadow_report import load_shadow_report, resolve_default_report_path
import re
import sqlite3
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading
from typing import Any
from urllib.parse import parse_qs, urlparse, urlsplit
from .. import match_profiles
from . import bandwidth
from .arb import ArbSearch, ManualRevalidation
from .freshness_ux import apply_latency_thresholds
from .archive_browse import ArchiveBrowse, BrowseCapacity, CursorExpired
from .archive_writer import ArchiveMutationBlocked
from .hub import Hub
from .arb_feedback import ArbFeedback, FeedbackError, FeedbackValidationError, parse_feedback_body, resolve_snapshot
from . import prefill_support
from .prefill_telemetry import (
    MAX_POST_BYTES as MAX_TELEMETRY_POST_BYTES,
    PrefillTelemetryStore,
    TelemetryError,
    TelemetryValidationError,
    _clean_string as _clean_telemetry_str,
    _finite_number as _finite_telemetry_num,
    _SAFE_CODE_RE as _SAFE_TELEMETRY_CODE_RE,
    telemetry_path_for,
)

log = logging.getLogger("surebet.inspector")
STATIC = Path(__file__).with_name("static")
_DEFAULT_STATIC = STATIC
CLASSIC_PATH = "/classic"
FILES = {"/app.js": ("app.js", "text/javascript; charset=utf-8"),
         **{f"/{name}.js": (f"{name}.js", "text/javascript; charset=utf-8")
            for name in ("freshness", "execution", "assisted", "analytics", "prep_panel")},
         "/bandwidth.js": ("bandwidth.js", "text/javascript; charset=utf-8"),
         "/review.js": ("review.js", "text/javascript; charset=utf-8"),
         "/proxy.js": ("proxy.js", "text/javascript; charset=utf-8"),
         "/app.css": ("app.css", "text/css; charset=utf-8")}
LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]")
_LOCAL_NAMES = frozenset(h.strip("[]") for h in LOCAL_HOSTS)
def validate_operator_origin(value: str) -> str:
    """Kanonický lokálny pôvod alebo ValueError.

    Iba existujúce lokálne hostname (`LOCAL_HOSTS` bez zátvoriek), schéma http/https.
    Kanonický tvar `schéma://host[:port]`: bez cesty/query/fragmentu/userinfo a bez
    explicitného predvoleného portu. Pôvod sa nikdy neodvodzuje z Host/Origin/query.
    """
    p = urlparse(value) if isinstance(value, str) else None
    if p is None or p.scheme not in ("http", "https") or p.hostname not in _LOCAL_NAMES \
            or p.username or p.password or p.path or p.query or p.fragment:
        raise ValueError(f"neplatný operator pôvod: {value!r}")
    try:
        port = p.port
    except ValueError:
        raise ValueError(f"neplatný operator pôvod: {value!r}") from None
    if port is not None and not 1 <= port <= 65535:
        raise ValueError(f"neplatný operator pôvod: {value!r}")
    if port == (80 if p.scheme == "http" else 443):
        raise ValueError(f"explicitný predvolený port nie je kanonický pôvod: {value!r}")
    host_part = f"[{p.hostname}]" if ":" in p.hostname else p.hostname
    canonical = f"{p.scheme}://{host_part}" + (f":{port}" if port is not None else "")
    if canonical != value:
        raise ValueError(f"operator pôvod nie je kanonický: {value!r} (očakávané {canonical!r})")
    return value


GUEST_ORIGIN = "http://127.0.0.1:18791"


REDESIGN_STATIC = Path(__file__).with_name("redesign") / "static"
REDESIGN_PATH = "/operator/redesign/"
LEGACY_PATH = "/operator/legacy/"
REDESIGN_ASSET = re.compile(
    r"(?:[a-z][a-z0-9_]*\.(?:js|css)|logos/[a-z][a-z0-9_-]*\.svg|ref/logos/[a-z][a-z0-9_-]*\.png)"
)
REDESIGN_SHARED_STATIC = {
    "shared/execution.js": "execution.js",
    "shared/assisted.js": "assisted.js",
    "shared/freshness.js": "freshness.js",
    "shared/proxy.js": "proxy.js",
}
REDESIGN_TYPES = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
                  ".png": "image/png", ".svg": "image/svg+xml"}
OPERATOR_CSP = {"Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"}
OBSIDIAN_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; connect-src 'self'; object-src 'none'; "
    "base-uri 'self'; frame-ancestors 'none'; form-action 'self'"
)
OBSIDIAN_DOC_HEADERS = {
    "Content-Security-Policy": OBSIDIAN_CSP,
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}
# review.js/proxy.js sa načítajú z pôvodných ciest (/api/review/ui.js, /proxy.js) –
# žiadne aliasy pod /operator/*.
OPERATOR_FILES = {
    "/operator/operator.js": (STATIC / "operator.js", "text/javascript; charset=utf-8"),
    "/operator/arb_controls.js": (REDESIGN_STATIC / "arb_controls.js", "text/javascript; charset=utf-8"),
    "/operator/operator_stream.js": (REDESIGN_STATIC / "operator_stream.js", "text/javascript; charset=utf-8"),
    "/operator/core.js": (REDESIGN_STATIC / "core.js", "text/javascript; charset=utf-8"),
    "/operator/icons.js": (REDESIGN_STATIC / "icons.js", "text/javascript; charset=utf-8"),
}
OPERATOR_PAGE = """<!doctype html>
<html lang="sk">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="dark">
<title>Operátor – Inšpektor kurzov</title>
<link rel="stylesheet" href="/app.css">
</head>
<body data-operator-origin="__OPERATOR_ORIGIN__">
<header class="top">
  <span class="brand">Inšpektor kurzov – operátor</span>
  <a href="/classic#/proxy">Správa proxy</a>
</header>
<main>
  <section aria-label="Ovládanie hľadania"><div id="operator-arb"></div></section>
  <section aria-label="Výpadky"><div id="operator-outage"></div></section>
  <section aria-label="Identita a Review Queue"><div id="operator-review"></div></section>
  <section><label>Živý kanál zmien <select id="operator-stream-book"><option value="">Bez odberu</option>__STREAM_BOOKS__</select></label><div id="operator-stream"></div></section>
</main>
<script src="/api/review/ui.js"></script>
<script src="/proxy.js"></script>
<script type="module" src="/operator/operator.js"></script>
</body>
</html>
"""
SSE_WAIT_SEC = 15.0
SSE_BATCH = 500
SSE_CATCHUP = 2000


def _num(q: dict, key: str, default=None, cast=int):
    try:
        return cast(q[key]) if q.get(key) not in (None, "") else default
    except ValueError:
        return default


def _strict_pos_int(q: dict, key: str, default: int, *, low: int = 1, high: int = 10000) -> int:
    raw = q.get(key)
    if raw in (None, ""):
        return default
    try:
        val = int(raw)
    except (TypeError, ValueError):
        raise ValueError(key) from None
    if val < low or val > high:
        raise ValueError(key)
    return val


def _analytics_query(raw_query: str, allowed: frozenset[str]) -> dict[str, str]:
    params = parse_qs(raw_query, keep_blank_values=True, max_num_fields=12)
    if set(params) - allowed:
        raise ValueError("parameters")
    if any(len(values) != 1 for values in params.values()):
        raise ValueError("parameters")
    return {k: v[0] for k, v in params.items()}

MAX_PLUGIN_POST_BYTES = 16 * 1024 * 1024
MAX_FEEDBACK_POST_BYTES = 16 * 1024
MAX_FEEDBACK_BATCH = 100

_PREP_ATTEMPT_SOURCES = frozenset(("attempt", "/attempt", "prefill_attempt", "prefill"))
_PREP_FINISH_STATUSES = frozenset(("prepared", "accepted", "aborted", "expired", "odds_changed", "cancelled"))
_PREP_START_FIELDS = frozenset(
    ("key", "episode_since", "group_key", "episode_id", "prep_id", "sport", "market_family", "books", "source")
)
_PREP_FINISH_FIELDS = frozenset(
    (
        "key",
        "episode_since",
        "group_key",
        "episode_id",
        "prep_id",
        "status",
        "verified_prep",
        "source",
        "duration_ms",
        "failure_reason",
        "sport",
        "market_family",
        "books",
    )
)


def _clean_prep_books(raw) -> list[str] | None:
    if raw is None:
        return None
    if not isinstance(raw, list) or len(raw) > 8:
        raise TelemetryValidationError("invalid_books")
    out: list[str] = []
    for item in raw:
        val = _clean_telemetry_str(item, field="books", max_len=40, required=True)
        assert val is not None
        out.append(val)
    return out


def _clean_prep_common(payload: dict) -> dict[str, Any]:
    episode_since = None
    if payload.get("episode_since") is not None:
        num = _finite_telemetry_num(payload["episode_since"])
        if num is None or num <= 0:
            raise TelemetryValidationError("invalid_episode_since")
        episode_since = num
    episode_id = None
    if payload.get("episode_id") is not None:
        raw_eid = payload["episode_id"]
        if isinstance(raw_eid, bool) or not isinstance(raw_eid, int) or raw_eid <= 0:
            raise TelemetryValidationError("invalid_episode_id")
        episode_id = raw_eid
    return {
        "episode_since": episode_since,
        "episode_id": episode_id,
        "group_key": _clean_telemetry_str(payload.get("group_key"), field="group_key", max_len=512),
        "prep_id": _clean_telemetry_str(payload.get("prep_id"), field="prep_id", max_len=128),
        "sport": _clean_telemetry_str(payload.get("sport"), field="sport", max_len=32),
        "market_family": _clean_telemetry_str(payload.get("market_family"), field="market_family", max_len=48),
        "books": _clean_prep_books(payload.get("books")),
    }


def _parse_prep_start(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise TelemetryValidationError("invalid_body")
    if set(payload) - _PREP_START_FIELDS:
        raise TelemetryValidationError("disallowed_field")
    source = _clean_telemetry_str(payload.get("source"), field="source", max_len=32) or "prep_panel"
    if source.lower() in _PREP_ATTEMPT_SOURCES:
        raise TelemetryValidationError("attempt_not_allowed_in_prep_lifecycle")
    key = _clean_telemetry_str(payload.get("key"), field="key", max_len=512, required=True)
    common = _clean_prep_common(payload)
    return {"key": key, "source": source, **common}


def _parse_prep_finish(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise TelemetryValidationError("invalid_body")
    if set(payload) - _PREP_FINISH_FIELDS:
        raise TelemetryValidationError("disallowed_field")
    source = _clean_telemetry_str(payload.get("source"), field="source", max_len=32) or "prep_panel"
    if source.lower() in _PREP_ATTEMPT_SOURCES:
        raise TelemetryValidationError("attempt_not_verified_prep")
    status = _clean_telemetry_str(payload.get("status"), field="status", max_len=32) or "prepared"
    if status not in _PREP_FINISH_STATUSES:
        raise TelemetryValidationError("invalid_status")
    verified_raw = payload.get("verified_prep", False)
    if not isinstance(verified_raw, bool):
        raise TelemetryValidationError("invalid_verified_prep")
    duration_ms = None
    if payload.get("duration_ms") is not None:
        num = _finite_telemetry_num(payload["duration_ms"])
        if num is None or num < 0 or num > 600_000:
            raise TelemetryValidationError("invalid_duration_ms")
        duration_ms = num
    failure_reason = _clean_telemetry_str(
        payload.get("failure_reason"),
        field="failure_reason",
        max_len=96,
        pattern=_SAFE_TELEMETRY_CODE_RE,
    )
    key = _clean_telemetry_str(payload.get("key"), field="key", max_len=512)
    common = _clean_prep_common(payload)
    if not (common["prep_id"] or key or common["episode_id"]):
        raise TelemetryValidationError("missing_identity")
    return {
        "key": key,
        "status": status,
        "verified_prep": verified_raw,
        "source": source,
        "duration_ms": duration_ms,
        "failure_reason": failure_reason,
        **common,
    }


def _strict_json_object(raw: bytes):
    """Objekt JSON bez duplicitných kľúčov a NaN/Infinity (fail closed)."""
    def _object(pairs):
        out = {}
        for k, v in pairs:
            if k in out:
                raise ValueError("duplicate_key")
            out[k] = v
        return out
    def _bad_constant(c):
        raise ValueError(c)
    return json.loads(raw, object_pairs_hook=_object, parse_constant=_bad_constant)


class RouteRegistry:
    """Zdieľaný register prídavných HTTP ciest Inšpektora (napr. Review Queue, XLSX export/import).

    Všetky registrované cesty automaticky dedia `_host_ok()` a pri POST aj kontrolu `Origin`.
    Handler vracia buď `(status_code, json_obj)` alebo `(status_code, raw_bytes, content_type, extra_headers)`.
    """

    def __init__(self) -> None:
        self._get: dict[str, Any] = {}
        self._post: dict[str, tuple[Any, bool, int, Any]] = {}
        self._get_prefixes: list[tuple[str, Any]] = []
        self._post_prefixes: list[tuple[str, Any, bool, int, Any]] = []

    def add_get(self, path: str, handler) -> None:
        if not path.startswith("/api/"):
            raise ValueError(f"cesta musí začínať na /api/: {path!r}")
        self._get[path] = handler

    def add_get_prefix(self, prefix: str, handler) -> None:
        if not prefix.startswith("/api/") or not prefix.endswith("/"):
            raise ValueError(f"prefix musí začínať na /api/ a končiť na /: {prefix!r}")
        self._get_prefixes = [(p, h) for p, h in self._get_prefixes if p != prefix]
        self._get_prefixes.append((prefix, handler))

    def add_post(self, path: str, handler, *, raw_body: bool = False,
                 max_bytes: int = MAX_PLUGIN_POST_BYTES, preflight=None) -> None:
        if not path.startswith("/api/"):
            raise ValueError(f"cesta musí začínať na /api/: {path!r}")
        self._post[path] = (handler, bool(raw_body), max_bytes, preflight)

    def add_post_prefix(self, prefix: str, handler, *, raw_body: bool = False,
                        max_bytes: int = MAX_PLUGIN_POST_BYTES, preflight=None) -> None:
        if not prefix.startswith("/api/") or not prefix.endswith("/"):
            raise ValueError(f"prefix musí začínať na /api/ a končiť na /: {prefix!r}")
        self._post_prefixes = [item for item in self._post_prefixes if item[0] != prefix]
        self._post_prefixes.append((prefix, handler, bool(raw_body), max_bytes, preflight))

    def get_handler(self, path: str, *, raw_query: str = ""):
        fn = self._get.get(path)
        if fn is not None:
            return fn
        for prefix, handler in self._get_prefixes:
            if path.startswith(prefix):
                return lambda q, headers, _h=handler, _p=path, _rq=raw_query: _h(_p, _rq, q, headers)
        return None

    def post_handler(self, path: str, *, raw_query: str = ""):
        entry = self._post.get(path)
        if entry is not None:
            return entry
        for prefix, handler, is_raw, max_bytes, preflight in self._post_prefixes:
            if path.startswith(prefix):
                wrapped_fn = (
                    lambda body, q, headers, _h=handler, _p=path, _rq=raw_query: _h(_p, _rq, body, q, headers)
                )
                wrapped_pre = (
                    (lambda q, headers, _pf=preflight, _p=path, _rq=raw_query: _pf(_p, _rq, q, headers))
                    if preflight is not None
                    else None
                )
                return (wrapped_fn, is_raw, max_bytes, wrapped_pre)
        return None

    def paths(self) -> dict[str, list[str]]:
        return {
            "GET": sorted([*self._get, *(f"{p}*" for p, _ in self._get_prefixes)]),
            "POST": sorted([*self._post, *(f"{p}*" for p, *_ in self._post_prefixes)]),
        }


def make_server(hub: Hub, arb: ArbSearch, host: str = "127.0.0.1", port: int = 8790,
                routes: RouteRegistry | None = None, operator_origin: str | None = None,
                bettracker_enabled: bool = False,
                telemetry_store: PrefillTelemetryStore | None = None,
                shadow_report_path: str | Path | None = None,
                bettracker_reader: Any = None, resources=None) -> ThreadingHTTPServer:
    operator_origin = validate_operator_origin(operator_origin) if operator_origin is not None else None
    operator_netloc = urlparse(operator_origin).netloc if operator_origin else None
    browse = ArchiveBrowse()
    _scorecard_cache = ScorecardCache()

    def _history_path() -> str | None:
        hist = getattr(arb, "history", None) if arb is not None else None
        hp = getattr(hist, "path", None) if hist is not None else None
        if not hp or hp == ":memory:":
            return None
        return str(hp)

    def _bettracker_scorecard_kwargs(headers=None) -> dict[str, Any]:
        if bettracker_reader is not None:
            if isinstance(bettracker_reader, dict):
                return {"bettracker_metrics": bettracker_reader}
            if callable(bettracker_reader):
                try:
                    resolved = bettracker_reader(headers)
                except Exception:
                    return {"bettracker_db": {"status": "locked"}}
                if resolved is None:
                    return {"bettracker_db": {"status": "locked"}}
                if isinstance(resolved, dict):
                    return {"bettracker_metrics": resolved}
                if isinstance(resolved, (str, os.PathLike, sqlite3.Connection)) or _bt_explicitly_unlocked(resolved):
                    return {"bettracker_db": resolved}
                return {"bettracker_db": {"status": "locked"}}
            if isinstance(bettracker_reader, (str, os.PathLike, sqlite3.Connection)) or _bt_explicitly_unlocked(bettracker_reader):
                return {"bettracker_db": bettracker_reader}
            return {"bettracker_db": {"status": "locked"}}
        if bettracker_enabled:
            return {"bettracker_db": {"status": "locked"}}
        return {}
    # Owner feedback: lazy append store vedľa arb_history.sqlite3 (žiadne
    # nové konfigurácie). Bez histórie/zlyhaný init → endpointy fail closed.
    _feedback_cache: dict = {}
    _feedback_lock = threading.Lock()

    def _feedback_store():
        hist = getattr(arb, "history", None)
        hist_path = getattr(hist, "path", None) if hist is not None else None
        if not hist_path or hist_path == ":memory:":
            return None
        with _feedback_lock:
            if "store" not in _feedback_cache:
                try:
                    from .arb_feedback import feedback_path_for
                    _feedback_cache["store"] = ArbFeedback(feedback_path_for(str(hist_path)))
                except Exception:
                    _feedback_cache["store"] = None
            return _feedback_cache["store"]

    _telemetry_cache: dict[str, PrefillTelemetryStore] = {}
    _telemetry_lock = threading.Lock()
    if telemetry_store is not None:
        _telemetry_cache["store"] = telemetry_store

    def _telemetry_store() -> PrefillTelemetryStore:
        with _telemetry_lock:
            if "store" not in _telemetry_cache:
                env_path = os.environ.get("SUREBET_PREFILL_TELEMETRY_FILE")
                if env_path:
                    tpath: str | None = env_path
                else:
                    hist = getattr(arb, "history", None)
                    hist_path = getattr(hist, "path", None) if hist is not None else None
                    tpath = telemetry_path_for(str(hist_path)) if hist_path and hist_path != ":memory:" else None
                try:
                    _telemetry_cache["store"] = PrefillTelemetryStore(tpath)
                except OSError:
                    _telemetry_cache["store"] = PrefillTelemetryStore(None)
            return _telemetry_cache["store"]
    # Trasa je zapnutá len súčasne s registraciou v2 (`bettracker_enabled` z CLI);
    # CSP pre nový dokument (§13) sa nesmie zdieľať s OPERATOR_CSP.
    bettracker_csp = {"Content-Security-Policy":
                      "default-src 'none'; script-src 'self'; style-src 'self'; "
                      "connect-src 'self' " + GUEST_ORIGIN + "; base-uri 'none'; "
                      "frame-ancestors 'none'; form-action 'none'",
                      "Referrer-Policy": "no-referrer"}
    bettracker_page = (STATIC / "bettracker.html") if bettracker_enabled else None
    bettracker_files = {"/operator/bettracker/bettracker.js": (STATIC / "bettracker.js",
                           "text/javascript; charset=utf-8"),
                        "/operator/bettracker/bettracker.css": (STATIC / "bettracker.css",
                           "text/css; charset=utf-8")} if bettracker_enabled else {}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _host_ok(self) -> bool:
            name = (self.headers.get("Host") or "").rsplit(":", 1)[0]
            return name in LOCAL_HOSTS

        def _operator_ok(self) -> bool:
            # Presná zhoda s dôveryhodne nakonfigurovaným pôvodom: Host==netloc
            # pôvodu (host+port vrátane vynechania predvoleného portu) a Origin,
            # ak je prítomný, == pôvod. Hlavičky X-Forwarded-* sa nikdy nečítajú.
            if operator_origin is None:
                return False
            if (self.headers.get("Host") or "") != operator_netloc:
                return False
            origin = self.headers.get("Origin")
            return origin is None or origin == operator_origin


        def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8",
                  cache: str = "no-store", extra_headers: dict[str, str] | None = None) -> None:
            self.send_response(code)
            if code != 204:
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if code != 204 and body:
                self.wfile.write(body)

        def _render_obsidian_page(self, base_href: str, *, operator_meta: bool = False,
                                  bettracker_meta: bool = False,
                                  classic_url: str | None = None) -> bytes | None:
            fpath = REDESIGN_STATIC / "preview.html"
            if not fpath.is_file():
                return None
            body = fpath.read_bytes()
            if base_href != "/":
                body = body.replace(b'<base href="/">', f'<base href="{base_href}">'.encode("ascii"), 1)
            tags = b""
            if operator_meta:
                tags += b'<meta name="surebet-operator" content="enabled">\n'
            if bettracker_meta:
                tags += b'<meta name="surebet-bettracker" content="enabled">\n'
            if classic_url is not None:
                tags += f'<meta name="surebet-classic-url" content="{html.escape(classic_url, quote=True)}">\n'.encode("ascii")
                redirect_tag = b'<script src="static/classic_redirect.js"></script>\n'
                if b'<base href="/">' in body:
                    body = body.replace(
                        b'<base href="/">',
                        b'<base href="/">\n  ' + redirect_tag.rstrip(),
                        1,
                    )
                else:
                    body = body.replace(
                        b'<script type="module" src="static/preview.js"></script>',
                        redirect_tag + b'  <script type="module" src="static/preview.js"></script>',
                        1,
                    )
            if tags:
                body = body.replace(b"</head>", tags + b"</head>", 1)
            return body

        def _serve_classic_page(self) -> None:
            fpath = STATIC / "index.html"
            if not fpath.is_file():
                return self._json(404, {"error": "not_found"})
            body = fpath.read_bytes()
            if bettracker_enabled and self._operator_ok():
                body = body.replace(
                    b"</head>",
                    b'<meta name="surebet-bettracker" content="enabled">\n</head>',
                    1,
                )
            return self._send(200, body, "text/html; charset=utf-8")

        def _serve_redesign_asset(self, name: str) -> None:
            shared_name = REDESIGN_SHARED_STATIC.get(name)
            if shared_name is not None:
                fpath = STATIC / shared_name
                if fpath.is_file():
                    return self._send(200, fpath.read_bytes(), "text/javascript; charset=utf-8")
                return self._json(404, {"error": "not_found"})
            if REDESIGN_ASSET.fullmatch(name):
                asset = (REDESIGN_STATIC / name).resolve()
                if REDESIGN_STATIC.resolve() in asset.parents and asset.is_file():
                    return self._send(200, asset.read_bytes(), REDESIGN_TYPES[asset.suffix])
            return self._json(404, {"error": "not_found"})

        def _arb_response(self, status=200, payload=None):
            try:
                state = arb.state()
                if isinstance(payload, ManualRevalidation):
                    payload.reconcile(state)
                if self._operator_ok() and os.environ.get("SUREBET_OWNER_STAKE_FILE"):
                    exec_pol = execution_policy.policy()
                    updates: dict[str, Any] = {"execution": exec_pol}
                    opps = state.get("opportunities")
                    if isinstance(opps, list) and opps:
                        updates["opportunities"] = [apply_latency_thresholds(o, exec_pol) for o in opps]
                    lanes = state.get("lanes")
                    if isinstance(lanes, dict) and isinstance((lanes.get("B") or {}).get("opportunities"), list):
                        updates["lanes"] = {
                            **lanes,
                            "B": {
                                **lanes["B"],
                                "opportunities": [
                                    apply_latency_thresholds(o, exec_pol) for o in lanes["B"]["opportunities"]
                                ],
                            },
                        }
                    state = dict(state, **updates)
            except (ValueError, OSError):
                return self._json(503, {"error": "Neplatné pravidlá vlastníka"})
            return self._json(status, state if payload is None else {**payload, "state": state})

        def _json(self, code: int, data) -> None:
            self._send(code, json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str).encode())

        def _reply_plugin(self, out) -> None:
            if isinstance(out, tuple) and len(out) == 4:
                code, raw, ctype, hdrs = out
                return self._send(int(code), bytes(raw), str(ctype), extra_headers=dict(hdrs or {}))
            code, data = out
            return self._json(int(code), data)
        def do_GET(self):
            if not self._host_ok():
                return self._json(403, {"error": "host"})
            url = urlsplit(self.path)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            path = url.path
            if path == "/favicon.ico":
                return self._send(204, b"")
            if path == CLASSIC_PATH + "/":
                return self._send(308, b"", extra_headers={"Location": CLASSIC_PATH})
            if path == CLASSIC_PATH:
                return self._serve_classic_page()
            if path == "/":
                if STATIC != _DEFAULT_STATIC and (STATIC / "index.html").is_file():
                    return self._serve_classic_page()
                body = self._render_obsidian_page(
                    "/",
                    operator_meta=False,
                    bettracker_meta=bool(bettracker_enabled and self._operator_ok()),
                    classic_url=CLASSIC_PATH,
                )
                if body is None:
                    return self._json(404, {"error": "not_found"})
                return self._send(200, body, "text/html; charset=utf-8", extra_headers=OBSIDIAN_DOC_HEADERS)
            if path == "/static/preview.html":
                body = self._render_obsidian_page("/", operator_meta=False, bettracker_meta=False)
                if body is None:
                    return self._json(404, {"error": "not_found"})
                return self._send(200, body, "text/html; charset=utf-8", extra_headers=OBSIDIAN_DOC_HEADERS)
            if path.startswith("/static/"):
                return self._serve_redesign_asset(path.removeprefix("/static/"))
            if path in FILES:
                name, ctype = FILES[path]
                fpath = STATIC / name
                if not fpath.is_file():
                    return self._json(404, {"error": "not_found"})
                return self._send(200, fpath.read_bytes(), ctype)
            if path == "/operator" or path.startswith("/operator/"):
                if operator_origin is None:
                    return self._json(404, {"error": "not_found"})
                if not self._operator_ok():
                    return self._json(403, {"error": "operator_origin"})
                if path == "/operator":
                    options = "".join(
                        f'<option value="{html.escape(info.bookmaker, quote=True)}">'
                        f'{html.escape(DISPLAY_NAMES.get(info.bookmaker, info.bookmaker))}</option>'
                        for info in registry.infos().values()
                    )
                    page = OPERATOR_PAGE.replace("__STREAM_BOOKS__", options).replace(
                        "__OPERATOR_ORIGIN__", html.escape(operator_origin, quote=True))
                    return self._send(200, page.encode(), "text/html; charset=utf-8", extra_headers=OPERATOR_CSP)
                if path in ("/operator/classic", "/operator/classic/"):
                    return self._send(308, b"", extra_headers={"Location": CLASSIC_PATH})
                if path == REDESIGN_PATH[:-1]:
                    return self._send(308, b"", extra_headers={"Location": REDESIGN_PATH})
                if path in (REDESIGN_PATH, REDESIGN_PATH + "static/preview.html"):
                    body = self._render_obsidian_page(
                        REDESIGN_PATH,
                        operator_meta=True,
                        bettracker_meta=bool(bettracker_enabled),
                    )
                    if body is None:
                        return self._json(404, {"error": "not_found"})
                    return self._send(200, body, "text/html; charset=utf-8", extra_headers=OBSIDIAN_DOC_HEADERS)
                if path.startswith(REDESIGN_PATH + "static/"):
                    return self._serve_redesign_asset(path.removeprefix(REDESIGN_PATH + "static/"))
                if path == LEGACY_PATH[:-1]:
                    return self._send(308, b"", extra_headers={"Location": LEGACY_PATH})
                if path == LEGACY_PATH:
                    page = (REDESIGN_STATIC / "index.html").read_bytes().replace(
                        b"</head>", b'<meta name="surebet-operator" content="enabled">\n</head>', 1)
                    return self._send(200, page, "text/html; charset=utf-8", extra_headers=OPERATOR_CSP)
                if path.startswith(LEGACY_PATH + "static/"):
                    return self._serve_redesign_asset(path.removeprefix(LEGACY_PATH + "static/"))
                if bettracker_page is not None and path == "/operator/bettracker":
                    return self._send(308, b"", extra_headers={"Location": "/operator/bettracker/"})
                if bettracker_page is not None and path == "/operator/bettracker/":
                    return self._send(200, bettracker_page.read_bytes(),
                                      "text/html; charset=utf-8", extra_headers=bettracker_csp)
                if path in bettracker_files:
                    fpath, ctype = bettracker_files[path]
                    return self._send(200, fpath.read_bytes(), ctype)
                entry = OPERATOR_FILES.get(path)
                if entry is None:
                    return self._json(404, {"error": "not_found"})
                fpath, ctype = entry
                return self._send(200, fpath.read_bytes(), ctype)
            if path == "/api/resources":
                if (not self._operator_ok() or len(self.headers.get_all("Host", [])) != 1
                        or len(self.headers.get_all("Origin", [])) > 1
                        or self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none")):
                    return self._json(403, {"error": "operator_origin"})
                if self.path != path:
                    return self._json(400, {"error": "invalid_query"})
                if resources is None:
                    return self._json(503, {"error": "unavailable"})
                return self._json(200, resources.snapshot())
            if path == "/api/app/meta":
                operator = operator_origin is not None
                if operator and not self._operator_ok():
                    return self._json(403, {"error": "operator_origin"})
                logos = sorted(p.stem for p in (REDESIGN_STATIC / "logos").glob("*.svg"))
                pilot_available = operator and routes is not None and routes.get_handler("/api/pilot/status") is not None
                return self._json(200, {
                    "mode": "operator" if operator else "read_only",
                    "upstream": operator,
                    "production": False,
                    "preview_tracker": operator,
                    "resources": operator and resources is not None,
                    "bettracker_v2": operator and bool(bettracker_enabled),
                    "helper_proxy": False,
                    "pilot_available": pilot_available,
                    "now": time.time(),
                    "logos": logos,
                })
            if path == "/api/books":
                return self._json(200, hub.books())
            if path == "/api/tree":
                bk = q.get("bk", "")
                if _num(q, "version") == hub.version(bk):
                    return self._json(200, {"same": True, "version": hub.version(bk)})
                return self._json(200, hub.tree(bk))
            if path in ("/api/event", "/api/raw"):
                fn = hub.event if path == "/api/event" else hub.raw
                data = fn(q.get("bk", ""), q.get("src", ""), q.get("fid", ""))
                return self._json(200, data) if data is not None else self._json(404, {"error": "unknown_event"})
            if path == "/api/feed":
                ln = hub.lane(q.get("bk", ""), create=False)
                if ln is None:
                    return self._json(200, {"epoch": None, "seq": 0, "entries": []})
                live = {"1": True, "0": False}.get(q.get("live", ""))
                # Stránku aj následné SSE ohraničí ten istý zverejnený kurzor.
                # Počas čítania SQLite nemusíme držať zámok príjmu.
                tr = ln.tracker
                seq = tr.seq
                before = min(_num(q, "before", seq + 1), seq + 1)
                rows = tr.page(before, max(1, min(_num(q, "limit", 200), 2000)),
                               kinds=set(q["kinds"].split(",")) if q.get("kinds") else None,
                               fixture=q.get("fid") or None, sport=q.get("sp") or None, live=live,
                               source=q.get("src") or None)
                head = json.dumps({"epoch": tr.epoch, "seq": seq})[:-1]
                return self._send(200, (head + ',"entries":[' + ",".join(rows) + "]}").encode())
            if path == "/api/diag":
                return self._json(200, hub.diag(q.get("bk", "")))
            if path == "/api/servers":
                if hub.fleet is None:
                    return self._json(200, {"now": None, "servers": [], "ingest": False})
                return self._json(200, {**hub.fleet.view(), "ingest": True})
            if path == "/api/odds":
                limit = max(1, min(_num(q, "limit", 500), 5000))
                return self._json(200, hub.odds(q.get("bk", ""), q.get("q", ""), limit))
            if path == "/api/resolution":
                data = hub.resolution(q.get("bk", ""), q.get("fid", ""))
                return self._json(200, data) if data is not None else self._json(404, {"error": "unknown_event"})
            if path == "/api/arb":
                return self._arb_response()
            if path == "/api/analytics/overview":
                if not self._operator_ok():
                    return self._json(403, {"error": "operator_origin"})
                try:
                    window = analytics_overview.window_from_query(url.query)
                except ValueError:
                    return self._json(400, {"error": "invalid_window"})
                return self._json(200, analytics_overview.overview(_history_path(), hub, window, time.time()))
            if path == "/api/arb-analytics":
                if not self._operator_ok():
                    return self._json(403, {"error": "operator_origin"})
                hp = _history_path()
                return self._json(200, analytics(hp) if hp else {"available": False})
            if path == "/api/analytics/scorecard":
                if not self._operator_ok():
                    return self._json(403, {"error": "operator_origin"})
                try:
                    aq = _analytics_query(url.query, frozenset({"low_sample_n"}))
                    low_n = _strict_pos_int(aq, "low_sample_n", 20, low=1, high=10000)
                except ValueError as exc:
                    return self._json(400, {"error": str(exc)})
                return self._send(200, _scorecard_cache.get_json_bytes(
                    _history_path(),
                    low_sample_threshold=low_n,
                    history_obj=getattr(arb, "history", None) if arb is not None else None,
                    **_bettracker_scorecard_kwargs(self.headers),
                ))
            if path == "/api/analytics/market-prioritizer":
                if not self._operator_ok():
                    return self._json(403, {"error": "operator_origin"})
                try:
                    aq = _analytics_query(url.query, frozenset({"limit", "low_sample_n"}))
                    limit = _strict_pos_int(aq, "limit", 50, low=1, high=200)
                    low_n = _strict_pos_int(aq, "low_sample_n", 10, low=1, high=10000)
                except ValueError as exc:
                    return self._json(400, {"error": str(exc)})
                return self._json(200, prioritize_unclassified_markets(
                    hub,
                    arb=arb,
                    limit=limit,
                    low_sample_threshold=low_n,
                ))
            if path == "/api/execution-policy/presets":
                if not self._operator_ok():
                    return self._json(403, {"error": "operator_origin"})
                try:
                    _analytics_query(url.query, frozenset())
                except ValueError as exc:
                    return self._json(400, {"error": str(exc)})
                return self._json(200, execution_policy.presets_payload())
            if path == "/api/analytics/shadow-report":
                if not self._operator_ok():
                    return self._json(403, {"error": "operator_origin"})
                try:
                    aq = _analytics_query(url.query, frozenset({"source", "low_sample_n"}))
                    source = aq.get("source") or "auto"
                    if source not in ("auto", "file", "snapshot"):
                        raise ValueError("source")
                    low_n = _strict_pos_int(aq, "low_sample_n", 20, low=1, high=10000)
                except ValueError as exc:
                    return self._json(400, {"error": str(exc)})
                if source == "snapshot":
                    payload = load_shadow_report(
                        None,
                        snapshot_db_path=_history_path(),
                        allow_snapshot_replay=True,
                        low_sample_threshold=low_n,
                    )
                else:
                    resolved = (
                        Path(shadow_report_path)
                        if shadow_report_path is not None
                        else resolve_default_report_path()
                    )
                    payload = load_shadow_report(
                        resolved,
                        snapshot_db_path=None,
                        allow_snapshot_replay=False,
                        low_sample_threshold=low_n,
                    )
                return self._json(200, payload)
            if path == "/api/arb/leg":
                return self._json(200, arb.leg_view(*(q.get(k, "") for k in
                    ("bookmaker", "source", "fixture", "market_id", "selection_id"))))
            if path == "/api/arb/pending":           # read-only: bez revalidácie a zápisu (GET /api/arb nie je)
                return self._json(200, arb.pending_view())
            if path == "/api/arb/history/browse":
                if arb.history is None:
                    return self._json(200, {"enabled": False, "rows": [], "total": 0, "next_cursor": None})
                try:
                    params = parse_qs(url.query, keep_blank_values=True, max_num_fields=12)
                    if any(len(values) != 1 for values in params.values()):
                        raise ValueError("duplicate_parameter")
                    result = browse.page(arb.history, {k: v[0] for k, v in params.items()})
                except CursorExpired:
                    return self._json(410, {"error": "expired_cursor"})
                except BrowseCapacity:
                    return self._json(413, {"error": "snapshot_too_large"})
                except sqlite3.Error:
                    return self._json(503, {"error": "archive_unavailable"})
                except ValueError as exc:
                    return self._json(400, {"error": str(exc)})
                return self._json(200, result)
            if path == "/api/arb/history":
                if arb.history is None:
                    return self._json(200, {"enabled": False, "rows": [], "total": 0,
                                            "next_cursor": None, "next_before": None,
                                            "rev_cursor": None, "removed": [], "reset": True})
                # Jediný tvar (bez fallbackov): skupinové episodes() + filtre + cursor.
                try:
                    res = arb.history.episodes(
                        producer=q.get("producer") or None,
                        lane=q.get("lane") or None,
                        state=q.get("state") or None,
                        q=q.get("q") or None,
                        sport=q.get("sport") or None,
                        bookmaker=q.get("bookmaker") or None,
                        run=q.get("run") or None,
                        group_key=q.get("group_key") or None,
                        before=_num(q, "before", None, float),
                        cursor=q.get("cursor") or None,
                        limit=_num(q, "limit", 200),
                        min_profit=_num(q, "min_profit", None, float),
                        live=q.get("live") or None,
                        end_kind=(q.get("end_kind") or None) if (q.get("end_kind") or "all") != "all" else None,
                        rev_cursor=(q.get("rev_cursor") or None),
                        compact=(q.get("compact") or "") in ("1", "true"),
                        episodes_limit=_num(q, "episodes_limit", 20),
                    )
                except ValueError as e:
                    return self._json(400, {"error": str(e)})
                return self._json(200, {"enabled": True, **res})
            if path == "/api/arb/history/episode":
                if arb.history is None:
                    return self._json(200, {"enabled": False})
                try:
                    epid = int(q.get("id") or 0)
                except ValueError:
                    return self._json(400, {"error": "id"})
                if not epid:
                    return self._json(400, {"error": "id"})
                try:
                    ep = arb.history.episode(
                        epid,
                        limit=_num(q, "limit", 200),
                        before_cursor=q.get("before_cursor") or q.get("cursor") or None,
                    )
                except ValueError as e:
                    return self._json(400, {"error": str(e)})
                return self._json(200, ep) if ep is not None else self._json(404, {"error": "unknown_episode"})
            if path == "/api/arb/history/group":
                if arb.history is None:
                    return self._json(200, {"enabled": False, "episodes": [], "total": 0, "next_cursor": None})
                gk = q.get("group_key") or ""
                if not gk:
                    return self._json(400, {"error": "group_key"})
                try:
                    res = arb.history.group_episodes(
                        gk,
                        cursor=q.get("cursor") or None,
                        limit=_num(q, "limit", 20),
                        producer=q.get("producer") or None,
                        lane=q.get("lane") or None,
                        state=q.get("state") or None,
                        end_kind=(q.get("end_kind") or None) if (q.get("end_kind") or "all") != "all" else None,
                        q=q.get("q") or None,
                        sport=q.get("sport") or None,
                        bookmaker=q.get("bookmaker") or None,
                        run=q.get("run") or None,
                        live=q.get("live") or None,
                        min_profit=_num(q, "min_profit", None, float),
                        stable=(q.get("stable") or "") in ("1", "true"),
                    )
                except ValueError as e:
                    return self._json(400, {"error": str(e)})
                return self._json(200, {"enabled": True, **res})
            if path == "/api/arb/history/recent":
                if arb.history is None:
                    return self._json(200, {"enabled": False, "rows": [], "total": 0, "next_cursor": None})
                try:
                    res = arb.history.recent_episodes(
                        cursor=q.get("cursor") or None,
                        limit=_num(q, "limit", 20),
                        producer=q.get("producer") or None,
                        lane=q.get("lane") or None,
                        q=q.get("q") or None,
                        sport=q.get("sport") or None,
                        bookmaker=q.get("bookmaker") or None,
                        run=q.get("run") or None,
                        group_key=q.get("group_key") or None,
                        live=q.get("live") or None,
                        min_profit=_num(q, "min_profit", None, float),
                    )
                except ValueError as e:
                    return self._json(400, {"error": str(e)})
                return self._json(200, {"enabled": True, **res})
            if path == "/api/arb/runs":
                runs = arb.history.runs(_num(q, "limit", 20)) if arb.history is not None else []
                return self._json(200, {"enabled": arb.history is not None, "runs": runs})
            if path == "/api/arb/feedback":
                store = _feedback_store()
                if store is None:
                    return self._json(200, {"enabled": False, "feedback": []})
                params = parse_qs(url.query, keep_blank_values=True, max_num_fields=4096)
                keys, sinces, episode_ids = params.get("key", []), params.get("since", []), params.get("episode_id", [])
                allowed = set(params) - {"key", "since", "episode_id"}
                if allowed or len(keys) != len(sinces) or (not keys and not episode_ids) \
                        or len(keys) + len(episode_ids) > MAX_FEEDBACK_BATCH:
                    return self._json(400, {"error": "parameters"})
                identities = []
                try:
                    hist = getattr(arb, "history", None)
                    for raw_key, raw_since in zip(keys, sinces):
                        from .arb_feedback import clean_key, clean_since
                        identities.append({"key": clean_key(raw_key),
                                           "episode_since": clean_since(float(raw_since)),
                                           "episode_id": None})
                    for raw_id in episode_ids:
                        from .arb_feedback import clean_episode_id
                        eid = clean_episode_id(int(raw_id))
                        ident = {"key": None, "episode_since": None, "episode_id": eid,
                                 "_history": hist}
                        # Len metadáta (key/since/lane) bez BLOB dekódu;
                        # lane B nikdy neutečie do odpovede.
                        meta = hist.episode_meta(eid) if hist is not None and callable(getattr(hist, "episode_meta", None)) else None
                        if meta is not None and str(meta[2]) == "B":
                            continue
                        if meta is not None:
                            ident["key"] = str(meta[0]); ident["episode_since"] = float(meta[1])
                        identities.append(ident)
                    rows = store.latest(identities)
                    rows = [r for r in rows if r["rules"] is not None or r["match"] is not None]
                except (FeedbackError, ValueError, TypeError, OverflowError):
                    return self._json(400, {"error": "parameters"})
                except sqlite3.Error:
                    return self._json(503, {"error": "feedback_unavailable"})
                return self._json(200, {"enabled": True, "feedback": rows})
            if path == "/api/arb/explain":
                kind = q.get("kind")
                key = (q.get("a", ""), q.get("b", "")) if kind == "match" else q.get("sig", "")
                if kind not in ("match", "opp") or not all(key):
                    return self._json(400, {"error": "parametre"})
                with arb._stats_lock:
                    data = arb.compare.explain(kind, key)
                return self._json(200, data) if data is not None else self._json(404, {"error": "bez_porovnania"})
            if path == "/api/arb/promote":
                return self._json(200, arb.promote_check())
            if path == "/api/ops":
                # arb.state() môže spustiť revalidáciu aj zápis histórie.
                alerter = getattr(arb, "telegram_alerter", None)
                return self._json(200, {**hub.ops_view(), "telegram": (
                    alerter.stats_snapshot() if alerter is not None else None)})
            if path == "/api/quality/history":
                minutes = _num(q, "minutes", 60)
                if minutes not in (15, 60, 360, 1440):
                    return self._json(400, {"error": "minutes"})
                return self._json(200, hub.quality_history(minutes))
            if path == "/api/bandwidth":
                rng = q.get("range", "24h")
                if rng not in bandwidth.RANGES:
                    return self._json(400, {"error": "range"})
                return self._json(200, hub.bandwidth_view(rng))
            if path == "/api/host":
                return self._json(200, hub.host_view())
            if path == "/api/prefill/support-matrix":
                return self._json(200, prefill_support.export_matrix(
                    bookmaker=q.get("bookmaker") or None,
                    sport=q.get("sport") or None,
                    market_family=q.get("market_family") or None,
                    market_key=q.get("market_key") or None,
                ))
            if path == "/api/prefill/telemetry":
                limit = _num(q, "limit", None) if q.get("limit") not in (None, "") else 50
                if limit is None or limit < 1:
                    return self._json(400, {"ok": False, "error": "limit"})
                return self._json(200, _telemetry_store().query(
                    limit=limit,
                    bookmaker=q.get("bookmaker") or None,
                    event_kind=q.get("event_kind") or None,
                    sport=q.get("sport") or None,
                    market_family=q.get("market_family") or None,
                ))
            if path == "/api/arb/prep/stats":
                hist = getattr(arb, "history", None)
                fn = getattr(hist, "prep_time_stats", None) if hist is not None else None
                if not callable(fn):
                    return self._json(200, {
                        "ok": True,
                        "enabled": False,
                        "sample_count": 0,
                        "min_samples_required": 5,
                        "insufficient_samples": True,
                        "median_prep_sec": None,
                        "p75_prep_sec": None,
                        "min_prep_sec": None,
                        "max_prep_sec": None,
                        "label_sk": "Nedostatok meraní",
                        "filters": {},
                    })
                books_raw = q.get("books") or ""
                books_list = [b.strip() for b in books_raw.split(",") if b.strip()] if books_raw else None
                try:
                    stats = fn(
                        bookmaker=q.get("bookmaker") or None,
                        sport=q.get("sport") or None,
                        market_family=q.get("market_family") or None,
                        books=books_list,
                    )
                except ValueError as e:
                    return self._json(400, {"ok": False, "error": str(e)})
                except sqlite3.Error:
                    return self._json(503, {"ok": False, "error": "prep_stats_unavailable"})
                return self._json(200, {"ok": True, "enabled": True, **stats})
            if path == "/api/stream":
                return self._stream(q)
            if routes is not None:
                fn = routes.get_handler(path, raw_query=url.query)
                if fn is not None:
                    return self._reply_plugin(fn(q, self.headers))
            return self._json(404, {"error": "not_found"})

        def do_POST(self):
            origin = self.headers.get("Origin")
            host = self.headers.get("Host") or ""
            if not self._host_ok() or (origin is not None and urlparse(origin).netloc != host):
                self.close_connection = True
                return self._json(403, {"error": "origin"})
            url = urlsplit(self.path)
            path = url.path
            if path == "/api/bettracker/v2/command" and url.query:
                self.close_connection = True
                return self._json(400, {"error": "invalid_request"})
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            cl_headers = self.headers.get_all("Content-Length", [])
            cl_invalid = False
            if len(cl_headers) > 1:
                cl_invalid = True
                length = 0
            elif len(cl_headers) == 1:
                raw_cl = cl_headers[0].strip()
                if not re.fullmatch(r"[0-9]{1,12}", raw_cl):
                    cl_invalid = True
                    length = 0
                else:
                    length = int(raw_cl)
            else:
                length = 0
            if path in ("/api/prefill/telemetry", "/api/arb/prep/start", "/api/arb/prep/finish"):
                # Povinný rovnaký Origin, žiadne query parametre, strop 8 KiB a striktný JSON.
                if origin is None or urlparse(origin).netloc != host:
                    self.close_connection = True
                    return self._json(403, {"ok": False, "error": "origin"})
                if url.query:
                    self.close_connection = True
                    return self._json(400, {"ok": False, "error": "parameters"})
                if cl_invalid:
                    self.close_connection = True
                    return self._json(400, {"ok": False, "error": "size"})
                if length < 0 or length > MAX_TELEMETRY_POST_BYTES:
                    self.close_connection = True
                    return self._json(413, {"ok": False, "error": "size"})
                try:
                    payload = _strict_json_object(self.rfile.read(length) if length else b"")
                except ValueError:
                    return self._json(400, {"ok": False, "error": "json"})
                if path == "/api/prefill/telemetry":
                    try:
                        entry = _telemetry_store().record(payload)
                    except TelemetryValidationError as e:
                        return self._json(400, {"ok": False, "error": e.code})
                    except TelemetryError as e:
                        return self._json(e.status, {"ok": False, "error": e.code})
                    except OSError:
                        return self._json(503, {"ok": False, "error": "telemetry_unavailable"})
                    return self._json(200, {"ok": True, "entry": entry})
                hist = getattr(arb, "history", None)
                if path == "/api/arb/prep/start":
                    try:
                        req = _parse_prep_start(payload)
                    except TelemetryValidationError as e:
                        return self._json(400, {"ok": False, "error": e.code})
                    fn = getattr(hist, "record_prep_start", None) if hist is not None else None
                    if not callable(fn):
                        return self._json(503, {"ok": False, "error": "prep_history_unavailable"})
                    try:
                        out = fn(**req)
                    except ValueError as e:
                        return self._json(400, {"ok": False, "error": str(e)})
                    except KeyError as e:
                        return self._json(404, {"ok": False, "error": str(e.args[0]) if e.args else "not_found"})
                    except sqlite3.Error:
                        return self._json(503, {"ok": False, "error": "prep_history_unavailable"})
                    return self._json(200, {"ok": True, **out} if isinstance(out, dict) else {"ok": True})
                try:
                    req = _parse_prep_finish(payload)
                except TelemetryValidationError as e:
                    return self._json(400, {"ok": False, "error": e.code})
                fn = getattr(hist, "record_prep_finish", None) if hist is not None else None
                if not callable(fn):
                    return self._json(503, {"ok": False, "error": "prep_history_unavailable"})
                try:
                    out = fn(**req)
                except ValueError as e:
                    return self._json(400, {"ok": False, "error": str(e)})
                except KeyError as e:
                    return self._json(404, {"ok": False, "error": str(e.args[0]) if e.args else "not_found"})
                except sqlite3.Error:
                    return self._json(503, {"ok": False, "error": "prep_history_unavailable"})
                return self._json(200, {"ok": True, **out} if isinstance(out, dict) else {"ok": True})
            if path == "/api/arb/feedback":
                # Vlastná vetva pred generickým telom: povinný Origin,
                # strop 16 KiB a striktný JSON (čítanie tela presne raz).
                if origin is None or urlparse(origin).netloc != host:
                    self.close_connection = True
                    return self._json(403, {"error": "origin"})
                if url.query:
                    self.close_connection = True
                    return self._json(400, {"error": "parameters"})
                if cl_invalid:
                    self.close_connection = True
                    return self._json(400, {"error": "size"})
                if length < 0 or length > MAX_FEEDBACK_POST_BYTES:
                    self.close_connection = True
                    return self._json(413, {"error": "size"})
                try:
                    payload = _strict_json_object(self.rfile.read(length) if length else b"")
                except ValueError:
                    return self._json(400, {"error": "json"})
                store = _feedback_store()
                if store is None:
                    return self._json(503, {"error": "feedback_unavailable"})
                try:
                    req = parse_feedback_body(payload)
                    snap = resolve_snapshot(arb, key=req["key"],
                                            episode_since=req["episode_since"],
                                            episode_id=req["episode_id"])
                    row = store.append({"key": snap["key"], "episode_since": snap["episode_since"],
                                        "episode_id": snap["episode_id"],
                                        "dimension": req["dimension"], "decision": req["decision"],
                                        "note": req["note"], "snapshot": snap})
                except FeedbackValidationError as e:
                    return self._json(400, {"error": e.code})
                except FeedbackError as e:
                    return self._json(e.status, {"error": e.code})
                except sqlite3.Error:
                    return self._json(503, {"error": "feedback_unavailable"})
                return self._json(200, {"ok": True, "feedback": row})
            if routes is not None:
                entry = routes.post_handler(path, raw_query=url.query)
                if entry is not None:
                    fn, is_raw, max_bytes, preflight = entry
                    if preflight is not None and (failure := preflight(q, self.headers)) is not None:
                        self.close_connection = True
                        return self._reply_plugin(failure)
                    if cl_invalid:
                        self.close_connection = True
                        return self._json(400, {"error": "size"})
                    if length < 0 or length > max_bytes:
                        self.close_connection = True
                        return self._json(413, {"error": "size"})
                    raw_bytes = self.rfile.read(length) if length else b""
                    if is_raw:
                        return self._reply_plugin(fn(raw_bytes, q, self.headers))
                    try:
                        payload = json.loads(raw_bytes or b"{}")
                    except ValueError:
                        return self._json(400, {"error": "json"})
                    return self._reply_plugin(fn(payload, q, self.headers))
            if cl_invalid:
                self.close_connection = True
                return self._json(400, {"error": "size"})
            try:
                body = json.loads(self.rfile.read(length) or b"{}") if length else {}
            except ValueError:
                return self._json(400, {"error": "json"})
            if path == "/api/arb/start":
                try:
                    mp = None if body.get("min_profit") in (None, "") else float(body["min_profit"])
                    stake = None if body.get("stake") in (None, "") else float(body["stake"])
                except (TypeError, ValueError):
                    return self._json(400, {"error": "parametre"})
                if stake is not None and not 1 <= stake <= 1e6:
                    return self._json(400, {"error": "vklad"})
                if "execution" in body:
                    if not self._operator_ok() or self.headers.get("Origin") != operator_origin:
                        return self._json(403, {"error": "operator_origin"})
                    if stake is None or not os.environ.get("SUREBET_OWNER_STAKE_FILE"):
                        return self._json(400, {"error": "Chýba spoločný vklad"})
                    try:
                        rules = execution_policy.validate(body["execution"])
                    except ValueError as exc:
                        return self._json(400, {"error": str(exc)})
                    ok, msg = arb.start(mp, stake, execution=rules)
                else:
                    ok, msg = arb.start(mp, stake)
                return self._arb_response(200 if ok else 409, {"ok": ok, "message": msg})
            if path == "/api/arb/stop":
                ok = arb.stop()
                msg = "Zastavené." if ok else "Ukončenie behu ešte nie je potvrdené."
                return self._arb_response(200 if ok else 409, {"ok": ok, "message": msg})
            if not isinstance(body, dict):
                return self._json(400, {"error": "json"})
            try:
                if path == "/api/arb/profile":
                    lane, preset = body.get("lane"), body.get("preset") or None
                    if lane not in ("A", "B") or (preset is not None and preset not in match_profiles.PRESETS):
                        return self._json(400, {"error": "parametre"})
                    if body.get("params") is not None and not isinstance(body["params"], dict):
                        return self._json(400, {"error": "parametre"})
                    arb.set_profile(lane, body.get("name") or "", body.get("params"), preset)
                    return self._arb_response(200, {"ok": True})
                if path == "/api/arb/compare":
                    enabled, share = body.get("enabled"), body.get("max_cpu_share")
                    if enabled is not None and not isinstance(enabled, bool):
                        return self._json(400, {"error": "parametre"})
                    arb.set_compare(enabled, None if share in (None, "") else float(share))
                    return self._arb_response(200, {"ok": True})
                if path == "/api/arb/promote":
                    ok, check = arb.promote()
                    return self._arb_response(200 if ok else 409, {"ok": ok, "check": check})
                if path == "/api/arb/rollback":
                    arb.rollback()
                    return self._arb_response(200, {"ok": True})
                if path == "/api/arb/history/clear":
                    lanes = body.get("lanes")
                    if not isinstance(lanes, list) or not lanes or not set(lanes) <= {"A", "B"}:
                        return self._json(400, {"error": "lanes"})
                    n = arb.clear_history(sorted(set(lanes)))
                    return self._arb_response(200, {"ok": True, "deleted": n})
                if path == "/api/arb/revalidate":
                    opp_key = str(body.get("key") or "").strip()
                    if not opp_key:
                        return self._json(400, {"error": "key_required"})
                    force = bool(body.get("force", True))
                    out = arb.revalidate_opportunity(opp_key, force=force)
                    return self._arb_response(200, out)
                if path == "/api/arb/incorrect-match":
                    opp_key = str(body.get("key") or "").strip()
                    if not opp_key:
                        return self._json(400, {"ok": False, "error": "key_required"})
                    reason = str(body.get("reason") or "")
                    author = str(body.get("author") or "operator")
                    report_id = (str(body.get("report_id") or "").strip() or None)
                    attempt_id = (str(body.get("attempt_id") or "").strip() or None)
                    episode_since = body["episode_since"] if "episode_since" in body else None
                    if episode_since is not None:
                        # Provided must be a finite positive number (JSON bool is
                        # an int subclass — reject it; never degrade to naked key).
                        if isinstance(episode_since, bool) or not isinstance(episode_since, (int, float)):
                            return self._json(400, {"ok": False, "error": "episode_since"})
                        episode_since = float(episode_since)
                        if not (episode_since > 0) or episode_since != episode_since or episode_since in (float("inf"), float("-inf")):
                            return self._json(400, {"ok": False, "error": "episode_since"})
                    # Bez arb.state(): správny tvar odpovede nesmie byť side-effectom
                    # GET revalidácie aktívnych riadkov. Odpoveď na POST vzniká len
                    # z report_incorrect_match() — retry aj po prune Lane rovnako
                    # prejde journal replayom v arb.py, nie z čítania stavu.
                    # episode_since + attempt_id viažu request na presnú epizódu:
                    # retry bez report_id nikdy nesmie vytvoriť nový report pre
                    # nástupcu (attempt_id lookup nájde pôvodný journal riadok).
                    try:
                        out = arb.report_incorrect_match(opp_key, author=author, reason=reason,
                                                         report_id=report_id, episode_since=episode_since,
                                                         attempt_id=attempt_id)
                    except ArchiveMutationBlocked as e:
                        return self._json(409, {"ok": False, "error": str(e) or "archive_blocked",
                                                "status": "partial", "retryable": True})
                    except sqlite3.Error as e:
                        return self._json(503, {"ok": False, "status": "partial", "retryable": True,
                                                "error": f"{type(e).__name__}: {e}"})
                    except Exception as e:
                        name, retryable = type(e).__name__, getattr(e, "retryable", None)
                        if name == "IncorrectMatchJournalError" or retryable is True:
                            return self._json(503, {"ok": False, "status": "partial",
                                                    "retryable": True, "error": str(e) or name})
                        raise
                    if not isinstance(out, dict):
                        return self._json(502, {"ok": False, "status": "partial",
                                                "retryable": False, "error": "invalid_report_result"})
                    # Štruktúrovaná lokálna sémantika: 200 len pri úplnom úspechu.
                    # Partial (journal persistentný, ale časť efektov čaká/zlyhala)
                    # → 503 ak je retryable, inak 502.
                    if out.get("ok") is True and out.get("status", "complete") == "complete":
                        return self._json(200, {**out, "error": None})
                    partial = {"status": "partial", "retryable": bool(out.get("retryable"))}
                    return self._json(503 if partial["retryable"] else 502,
                                      {**out, **partial, "ok": False})
            except ArchiveMutationBlocked as e:
                return self._arb_response(409, {"ok": False, "error": str(e)})
            except KeyError as e:
                return self._json(404, {"error": str(e.args[0]) if e.args else "not_found"})
            except (TypeError, ValueError) as e:
                return self._json(400, {"error": str(e)})
            except OSError as e:
                return self._json(500, {"error": f"súbor profilov sa nezapísal: {e}"})
            return self._json(404, {"error": "not_found"})

        def _stream(self, q: dict) -> None:
            """SSE jednej stávkovky: `hello` (epocha + seq), `entries` (dávky záznamov, id = posledné seq), `gap`
            (časť záznamov klient nedostane prúdom – dočíta ich cez /api/feed), komentár ako ping.
            Obnova cez Last-Event-ID: čistý reštart zachová epochu, po páde sa kurzor obnoví z hello."""
            bk = q.get("bk", "")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            try:
                waited = 0.0
                while (ln := hub.lane(bk, create=False)) is None:   # stávkovka sa ešte neobjavila v exporte
                    time.sleep(1.0)
                    waited += 1.0
                    if waited >= SSE_WAIT_SEC:
                        waited = 0.0
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                tr = ln.tracker
                seq = tr.seq

                def send_gap(after, oldest, *, delivering):
                    gap = {"after": after, "oldest": oldest}
                    # Pri preskoku ešte nedoručujeme riadok `oldest`. Hranicu tesne
                    # pred ním ohlási až jeho dávka, inak by prišla dvakrát.
                    end = oldest if delivering else oldest - 1
                    if any(after <= q < end for q in tr.history.breaks):
                        gap["reason"] = "unclean_restart"
                    self._event("gap", json.dumps(gap), None)

                last = self.headers.get("Last-Event-ID") or q.get("after")
                try:
                    after = int(last) if last not in (None, "") else seq
                except ValueError:
                    after = seq
                if q.get("epoch") != tr.epoch or after > seq:
                    after = seq                   # iná história (napr. zmazaný adresár): začne od teraz
                self._event("hello", json.dumps({"epoch": tr.epoch, "seq": seq, "after": after}), None)
                if seq - after > SSE_CATCHUP:     # dlhý výpadok: prúdom len koniec, staršie stránkovaním
                    send_gap(after, seq - SSE_CATCHUP + 1, delivering=False)
                    after = seq - SSE_CATCHUP
                while True:
                    rows, lost, upto = tr.since(after, SSE_BATCH)
                    if lost:
                        send_gap(after, upto - len(rows) + 1, delivering=bool(rows))
                    after = upto
                    if rows:
                        self._event("entries", "[" + ",".join(rows) + "]", after)
                        continue
                    if not tr.wait(after, SSE_WAIT_SEC):
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
                return

        def _event(self, name: str, data: str, eid) -> None:
            head = f"event: {name}\n" + (f"id: {eid}\n" if eid is not None else "")
            self.wfile.write((head + "data: " + data + "\n\n").encode())
            self.wfile.flush()

    if host not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit("Inšpektor počúva len na localhoste (bez prihlasovania).")

    class _InspectorHTTPServer(ThreadingHTTPServer):
        daemon_threads = True
        request_queue_size = 128

        def server_close(self) -> None:
            try:
                super().server_close()
            finally:
                # A late daemon worker must not reopen the lazy store during shutdown.
                with _feedback_lock:
                    store = _feedback_cache.get("store")
                    _feedback_cache["store"] = None
                try:
                    if store is not None:
                        store.close()
                finally:
                    _scorecard_cache.close()

    server = _InspectorHTTPServer((host, port), Handler)
    server._scorecard_cache = _scorecard_cache  # type: ignore[attr-defined]
    return server
