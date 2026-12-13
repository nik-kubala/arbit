"""HTTP hranica BetTrackera v2 (§11/§13): routing, autentifikácia, tvar chýb.

Jediný zapisujúci endpoint je POST /api/bettracker/v2/command. Finančný prístup
vyžaduje presný operátorský Host, jeden Bearer kľúč vlastníka (v porte len jeho
SHA-256 odtlačok, načítaný pri každom overení) a bez CORS. Do logov patria iba
čas, kategória, kód a ID príkazu — nikdy telo, hlavičky ani kľúč.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import stat
from pathlib import Path
from typing import Any, Callable

from .redesign.bettracker_store import BetError
from .server import validate_operator_origin

log = logging.getLogger("surebet.inspector.bettracker")

PREFIX = "/api/bettracker/v2"
_GUEST_ORIGIN = "http://127.0.0.1:18790"
MAX_BODY = 64 * 1024
_RESOURCES = ("overview", "operations", "tickets", "report", "audit", "command")
_KEY_RE = re.compile(r"[0-9a-f]{64}")
_HASH_RE = re.compile(r"([0-9a-f]{64})\n")
_RID_RE = re.compile(r"[0-9a-f-]{36}")
_FORWARDED = ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto")
_ENVELOPE = {"request_id", "action", "confirmed", "expected", "data"}


def _reply(error: BetError) -> tuple[int, dict]:
    """§11: pri 403 iba kód; inak kód + štruktúrované extra polia (napr. reasons)."""
    if error.status == 403:
        return 403, {"error": error.code}
    body = {"error": error.code}
    body.update(error.extra)
    return error.status, body


def _forbidden() -> BetError:
    return BetError("forbidden", 403, "Finančný prístup odmietnutý.")


def _load_hash(auth_file: Path) -> str | None:
    """Odtlačok kľúča z regulárneho súboru 0600 vlastneného procesom; inak None."""
    try:
        fd = os.open(auth_file, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            st = os.fstat(fd)
            if (not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o600
                    or st.st_uid != os.geteuid()):
                return None
            raw = os.read(fd, 66).decode("ascii")
        finally:
            os.close(fd)
    except (OSError, ValueError):
        return None
    m = _HASH_RE.fullmatch(raw)
    return m.group(1) if m else None


def _authorized(headers, netloc: str, origin: str, auth_file: Path, *, post: bool) -> bool:
    """Presný Host, práve jeden Bearer kľúč, Origin podľa pravidiel §13."""
    try:
        if headers.get_all("Host") != [netloc]:
            return False
        origins = headers.get_all("Origin", [])
        if post:
            if origins != [origin]:
                return False
        elif origins not in ([], [origin]):
            return False
        auth = headers.get_all("Authorization", [])
        if len(auth) != 1 or not auth[0].startswith("Bearer "):
            return False
        candidate = auth[0][len("Bearer "):]
        if not _KEY_RE.fullmatch(candidate):
            return False
        expected = _load_hash(auth_file)
        if expected is None:
            return False
        digest = hashlib.sha256(candidate.encode("ascii")).hexdigest()
        return hmac.compare_digest(digest, expected)
    except Exception:
        return False


def _no_forwarded(headers) -> bool:
    return all(not headers.get_all(name) for name in _FORWARDED)


def _rid(command: Any) -> str:
    rid = command.get("request_id") if isinstance(command, dict) else None
    return rid if isinstance(rid, str) and _RID_RE.fullmatch(rid) else "-"


def _dup_free(pairs):
    obj = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError("duplicate key")
        obj[k] = v
    return obj


def _parse(raw: bytes) -> dict:
    """Striktný JSON príkazu: bez duplicitných kľúčov, NaN/Infinity a cudzích polí."""
    def bad(_s):
        raise ValueError("non-finite constant")
    command = json.loads(raw.decode("utf-8"), object_pairs_hook=_dup_free,
                         parse_constant=bad)
    if not isinstance(command, dict) or set(command) != _ENVELOPE:
        raise ValueError("envelope")
    if not isinstance(command["request_id"], str) or not command["request_id"] \
            or len(command["request_id"]) > 128:
        raise ValueError("request_id")
    if not isinstance(command["action"], str) or not command["action"]:
        raise ValueError("action")
    if command["confirmed"] is not True:
        raise ValueError("confirmed")
    if not isinstance(command["expected"], dict) or not isinstance(command["data"], dict):
        raise ValueError("expected/data")
    return command


def register_bettracker_routes(routes, coordinator, operator_origin: str,
                               auth_file: str | os.PathLike) -> None:
    """Registruje v2 trasy na existujúci RouteRegistry (žiadny nový HTTP server)."""
    if coordinator is None:
        raise ValueError("BetTracker koordinátor je povinný")
    origin = validate_operator_origin(operator_origin)
    netloc = origin.split("://", 1)[1]
    auth_path = Path(auth_file)

    def authorize_for(headers) -> Callable[[], None]:
        def authorize() -> None:
            if not _authorized(headers, netloc, origin, auth_path, post=True):
                log.warning("bettracker auth denied")
                raise _forbidden()
        return authorize

    def make_get(resource: str):
        def get(query, headers):
            if not _authorized(headers, netloc, origin, auth_path, post=False):
                log.warning("bettracker GET denied")
                return 403, {"error": "forbidden"}
            try:
                filters = dict(query)
                for name in ("limit", "as_of_seq", "credit_pending"):
                    if name in filters:
                        if not re.fullmatch(r"[0-9]{1,19}", filters[name]):
                            return 400, {"error": "invalid_request"}
                        filters[name] = int(filters[name])
                if (not 1 <= filters.get("limit", 50) <= 200
                        or filters.get("as_of_seq", 0) >= 2**63
                        or filters.get("credit_pending", 0) not in (0, 1)):
                    return 400, {"error": "invalid_request"}
                return 200, coordinator.read(resource, filters)
            except BetError as e:
                log.warning("bettracker GET error %s", e.code)
                return _reply(e)
            except Exception as e:
                log.error("bettracker GET failed %s", type(e).__name__)
                return 503, {"error": "unavailable"}
        return get

    def preflight(query, headers):
        if query or not _no_forwarded(headers) \
                or len(headers.get_all("Content-Type", [])) != 1 \
                or headers.get_content_type() != "application/json" \
                or headers.get("Transfer-Encoding") is not None \
                or len(headers.get_all("Content-Length", [])) != 1:
            return 400, {"error": "invalid_request"}
        if not _authorized(headers, netloc, origin, auth_path, post=True):
            log.warning("bettracker POST denied")
            return 403, {"error": "forbidden"}
        return None

    def post(raw: bytes, query, headers):
        if query:
            return 400, {"error": "invalid_request"}
        try:
            command = _parse(bytes(raw or b""))
        except (ValueError, RecursionError):
            log.warning("bettracker POST invalid body")
            return 400, {"error": "invalid_request"}
        if (command["action"] == "prepare" and command["data"].get("method") == "guest"
                and origin != _GUEST_ORIGIN):
            return 403, {"error": "forbidden"}
        try:
            # Opakované overenie bezprostredne pred zápisom (aj po pomalej revalidácii
            # v koordinátorovi): odvolaný kľúč medzi preflight a zápisom nesmie prejsť.
            authorize_for(headers)()
            result = coordinator.command(command, authorize=authorize_for(headers))
        except BetError as e:
            log.warning("bettracker command %s error %s", _rid(command), e.code)
            return _reply(e)
        except Exception as e:
            log.error("bettracker command %s failed %s", _rid(command), type(e).__name__)
            return 503, {"error": "unavailable"}
        if not isinstance(result, dict):
            log.error("bettracker command %s bad reply", _rid(command))
            return 503, {"error": "unavailable"}
        log.info("bettracker command %s ok", _rid(command))
        return 200, result

    for resource in _RESOURCES:
        routes.add_get(f"{PREFIX}/{resource}", make_get(resource))
    routes.add_post(f"{PREFIX}/command", post, raw_body=True,
                    max_bytes=MAX_BODY, preflight=preflight)
