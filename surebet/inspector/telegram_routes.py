"""Loopback HTTP API pre konfiguráciu Smart Telegram v2 (`/api/telegram/config`).

Registruje sa cez `RouteRegistry` bez zásahu do `server.py`.
Bezpečnostné invarianty:
- Žiadne tajomstvá (bot token, chat ID, heslá BetTrackera) sa nikdy neprijímajú,
  neukladajú, nelogujú ani nevracajú v HTTP odpovediach.
- GET je 100 % pasívny (žiadne sieťové volania, žiadne zápisy, žiadne `arb.state()`).
- POST vyžaduje rovnaký Origin (a presný `operator_origin`, ak je nastavený),
  odmieta `X-Forwarded-*` hlavičky, chunked transfer aj neznáme/tajné kľúče,
  validuje striktný JSON <= 8 KiB, zapisuje atómovo cez `TelegramConfigStore`
  a okamžite hot-reloaduje `alerter` a `digest` bez odoslania akejkoľvek správy.
"""
from __future__ import annotations

import copy
import json
import logging
import re
import threading
from typing import Any
from urllib.parse import urlparse

log = logging.getLogger("surebet.inspector.telegram_routes")

CONFIG_ROUTE = "/api/telegram/config"
MAX_CONFIG_POST_BYTES = 8 * 1024

_LOCAL_NAMES = frozenset(("127.0.0.1", "localhost", "::1"))
_FORWARDED_HEADERS = ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "Forwarded")
_SECRET_KEY_EXACT = frozenset((
    "token",
    "bot_token",
    "telegram_token",
    "telegram_bot_token",
    "chat_id",
    "telegram_chat_id",
    "password",
    "passwd",
    "secret",
    "bearer",
    "authorization",
    "api_key",
    "apikey",
    "cookie",
    "auth_key",
    "private_key",
))
_SECRET_KEY_RE = re.compile(
    r"(?:token|chat_?id|password|passwd|secret|bearer|authorization|api_?key|cookie|private_?key|auth_?key)",
    re.IGNORECASE,
)


def _validate_operator_origin(value: str) -> str:
    """Kanonický lokálny pôvod (zhodná logika s `server.validate_operator_origin`, bez importu `requests`)."""
    p = urlparse(value) if isinstance(value, str) else None
    if (
        p is None
        or p.scheme not in ("http", "https")
        or p.hostname not in _LOCAL_NAMES
        or p.username
        or p.password
        or p.path
        or p.query
        or p.fragment
    ):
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


def _header_values(headers: Any, name: str) -> list[str]:
    """Všetky hodnoty hlavičky (case-insensitive) pre `HTTPMessage` aj obyčajný `dict`."""
    if headers is None:
        return []
    get_all = getattr(headers, "get_all", None)
    if callable(get_all):
        vals = get_all(name)
        return [str(v) for v in vals] if vals else []
    target = name.lower()
    out: list[str] = []
    if isinstance(headers, dict):
        for k, v in headers.items():
            if str(k).lower() == target and v is not None:
                if isinstance(v, (list, tuple)):
                    out.extend(str(item) for item in v)
                else:
                    out.append(str(v))
    return out


def _has_forwarded_headers(headers: Any) -> bool:
    return any(bool(_header_values(headers, name)) for name in _FORWARDED_HEADERS)


def _is_loopback_host_header(host: str) -> bool:
    """Overí `host[:port]` proti povoleným loopback adresám bez akceptácie path/userinfo."""
    if not isinstance(host, str) or not host or any(c.isspace() for c in host):
        return False
    try:
        parsed = urlparse(f"http://{host}")
    except ValueError:
        return False
    if parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
        return False
    if parsed.hostname not in _LOCAL_NAMES:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port is not None and not 1 <= port <= 65535:
        return False
    return parsed.netloc == host


def _check_access(
    headers: Any,
    *,
    operator_origin: str | None,
    operator_netloc: str | None,
    require_origin: bool,
) -> tuple[int, dict[str, Any]] | None:
    """Fail-closed kontrola Host, Origin a zákazu X-Forwarded-* hlavičiek."""
    if _has_forwarded_headers(headers):
        return 403, {"error": "forwarded_headers_disallowed"}
    hosts = _header_values(headers, "Host")
    origins = _header_values(headers, "Origin")
    if operator_origin is not None:
        if hosts != [operator_netloc]:
            return 403, {"error": "operator_origin"}
        if require_origin:
            if origins != [operator_origin]:
                return 403, {"error": "operator_origin"}
        elif origins not in ([], [operator_origin]):
            return 403, {"error": "operator_origin"}
        return None
    if len(hosts) != 1 or not _is_loopback_host_header(hosts[0]):
        return 403, {"error": "host"}
    allowed_origins = (f"http://{hosts[0]}", f"https://{hosts[0]}")
    if require_origin:
        if len(origins) != 1 or origins[0] not in allowed_origins:
            return 403, {"error": "origin"}
    elif origins and (len(origins) != 1 or origins[0] not in allowed_origins):
        return 403, {"error": "origin"}
    return None


def _strict_json_object(raw: bytes) -> dict[str, Any]:
    """Striktný JSON objekt: UTF-8, bez duplicitných kľúčov a bez NaN/Infinity."""
    if not isinstance(raw, (bytes, bytearray)) or not raw.strip():
        raise ValueError("empty_json")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("invalid_utf8") from None

    def _no_dupes(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ValueError("duplicate_key")
            out[k] = v
        return out

    def _bad_constant(const: str):
        raise ValueError(f"invalid_constant:{const}")

    parsed = json.loads(text, object_pairs_hook=_no_dupes, parse_constant=_bad_constant)
    if not isinstance(parsed, dict):
        raise ValueError("json_object_required")
    return parsed


def _is_secret_key(key: str) -> bool:
    low = str(key).strip().lower()
    return low in _SECRET_KEY_EXACT or bool(_SECRET_KEY_RE.search(low))


def _contains_secret_key(obj: Any) -> bool:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if _is_secret_key(str(k)) or _contains_secret_key(v):
                return True
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            if _contains_secret_key(item):
                return True
    return False


def _sanitize_public_dict(obj: Any) -> Any:
    """Defense-in-depth: zo štruktúr pre HTTP odpoveď odstráni akýkoľvek tajný kľúč."""
    if isinstance(obj, dict):
        return {k: _sanitize_public_dict(v) for k, v in obj.items() if not _is_secret_key(str(k))}
    if isinstance(obj, list):
        return [_sanitize_public_dict(v) for v in obj]
    return obj


def _load_defaults(store: Any) -> dict[str, Any]:
    store_defaults = getattr(store, "defaults", None)
    if callable(store_defaults):
        raw = store_defaults()
        if isinstance(raw, dict):
            return copy.deepcopy(raw)
    if isinstance(store_defaults, dict):
        return copy.deepcopy(store_defaults)
    try:
        from .telegram_policy import DEFAULT_TELEGRAM_CONFIG
        return copy.deepcopy(DEFAULT_TELEGRAM_CONFIG)
    except Exception:
        return {}


def register_telegram_routes(
    routes: Any,
    store: Any,
    *,
    alerter: Any = None,
    digest: Any = None,
    operator_origin: str | None = None,
) -> None:
    """Registruje `GET/POST /api/telegram/config` do zdieľaného `RouteRegistry`."""
    validated_origin = _validate_operator_origin(operator_origin) if operator_origin is not None else None
    operator_netloc = urlparse(validated_origin).netloc if validated_origin is not None else None
    update_lock = threading.Lock()

    def _is_configured() -> bool:
        return bool(alerter is not None and getattr(alerter, "enabled", False))

    def _telemetry_snapshot() -> dict[str, Any]:
        alerts_snap = None
        if _is_configured():
            stats_fn = getattr(alerter, "stats_snapshot", None)
            if callable(stats_fn):
                try:
                    raw_alerts = stats_fn()
                    if isinstance(raw_alerts, dict):
                        alerts_snap = _sanitize_public_dict(raw_alerts)
                except Exception as exc:
                    log.warning("Telegram alerts telemetry zlyhala: %s", type(exc).__name__)
        digest_snap = None
        if digest is not None:
            dig_fn = getattr(digest, "telemetry_snapshot", None)
            if callable(dig_fn):
                try:
                    raw_dig = dig_fn()
                    if isinstance(raw_dig, dict):
                        digest_snap = _sanitize_public_dict(raw_dig)
                except Exception as exc:
                    log.warning("Telegram digest telemetry zlyhala: %s", type(exc).__name__)
        return {"alerts": alerts_snap, "digest": digest_snap}

    def _get_config(q: dict[str, str], headers: Any) -> tuple[int, dict[str, Any]]:
        failure = _check_access(
            headers,
            operator_origin=validated_origin,
            operator_netloc=operator_netloc,
            require_origin=False,
        )
        if failure is not None:
            return failure
        if q:
            return 400, {"error": "parameters"}
        try:
            cfg = _sanitize_public_dict(store.get())
        except (OSError, ValueError) as exc:
            log.warning("Čítanie Telegram konfigurácie zlyhalo: %s", type(exc).__name__)
            return 503, {"error": "config_unavailable", "detail": "Konfiguráciu sa nepodarilo načítať."}
        return 200, {
            "configured": _is_configured(),
            "config": cfg,
            "defaults": _sanitize_public_dict(_load_defaults(store)),
            "telemetry": _telemetry_snapshot(),
        }

    def _post_preflight(q: dict[str, str], headers: Any) -> tuple[int, dict[str, Any]] | None:
        failure = _check_access(
            headers,
            operator_origin=validated_origin,
            operator_netloc=operator_netloc,
            require_origin=True,
        )
        if failure is not None:
            return failure
        if q:
            return 400, {"error": "parameters"}
        if _header_values(headers, "Transfer-Encoding"):
            return 400, {"error": "transfer_encoding"}
        cl = _header_values(headers, "Content-Length")
        if len(cl) != 1:
            return 400, {"error": "size"}
        try:
            cl_val = int(cl[0].strip())
        except ValueError:
            return 400, {"error": "size"}
        if cl_val < 0:
            return 400, {"error": "size"}
        if cl_val > MAX_CONFIG_POST_BYTES:
            return 413, {"error": "size"}
        cts = _header_values(headers, "Content-Type")
        if len(cts) != 1 or cts[0].split(";", 1)[0].strip().lower() != "application/json":
            return 400, {"error": "content_type"}
        return None

    def _post_config(raw_bytes: bytes, q: dict[str, str], headers: Any) -> tuple[int, dict[str, Any]]:
        if len(raw_bytes) > MAX_CONFIG_POST_BYTES:
            return 413, {"error": "size"}
        try:
            patch = _strict_json_object(raw_bytes)
        except ValueError as exc:
            return 400, {"error": "json", "detail": str(exc)}
        if _contains_secret_key(patch):
            return 400, {
                "error": "secret_field_disallowed",
                "detail": "Citlivé polia (token/chat_id/heslo) nie sú cez API povolené.",
            }
        with update_lock:
            try:
                cfg = store.update(patch)
            except (ValueError, TypeError) as exc:
                return 400, {"error": "invalid_config", "detail": str(exc)}
            except OSError as exc:
                log.warning("Uloženie Telegram konfigurácie zlyhalo: %s", type(exc).__name__)
                return 503, {"error": "config_unavailable", "detail": "Konfiguráciu sa nepodarilo uložiť."}
            clean_cfg = _sanitize_public_dict(cfg)
            # Hot-reload živých inštancií pod rovnakým zámkom (nikdy neposiela správu).
            if alerter is not None:
                upd_a = getattr(alerter, "update_config", None)
                if callable(upd_a):
                    try:
                        upd_a(copy.deepcopy(clean_cfg))
                    except Exception as exc:
                        log.warning("Hot-reload TelegramAlerter zlyhal: %s", type(exc).__name__)
            if digest is not None:
                upd_d = getattr(digest, "update_config", None)
                if callable(upd_d):
                    try:
                        upd_d(copy.deepcopy(clean_cfg))
                    except Exception as exc:
                        log.warning("Hot-reload TelegramDigestScheduler zlyhal: %s", type(exc).__name__)
        return 200, {
            "ok": True,
            "configured": _is_configured(),
            "config": clean_cfg,
            "defaults": _sanitize_public_dict(_load_defaults(store)),
            "telemetry": _telemetry_snapshot(),
        }

    routes.add_get(CONFIG_ROUTE, _get_config)
    routes.add_post(
        CONFIG_ROUTE,
        _post_config,
        raw_body=True,
        max_bytes=MAX_CONFIG_POST_BYTES,
        preflight=_post_preflight,
    )
