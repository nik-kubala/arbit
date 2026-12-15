"""Bezpečný lokálny telemetrický log pokusov o predvyplnenie (Idea 5.4).

Prísny zoznam povolených polí (allowlist), nulové úniky tajomstiev a striktné
oddelenie surových pokusov `/attempt` od overenej prípravy tiketu (`prep_verified`):
- Nikdy neukladá cookies, tokeny, hlavičky Authorization, heslá, proxy údaje,
  surové URL ani telá odpovedí. Neznáme polia alebo podozrivé tajné hodnoty sa
  odmietnu (`TelemetryValidationError`, fail-closed).
- Udalosti `event_kind == "attempt"` (ani `prefill`, `hud`, `hud_pair`,
  `prep_aborted`) sa NIKDY nepočítajú ako overené dokončenie prípravy ani ako
  vzorka času prípravy (`counts_as_verified_prep = False`).
- Lokálne append-only JSONL s právami `0600` a ohraničenou veľkosťou; bez
  diskovej cesty funguje ako ohraničený pamäťový kruhový buffer.
"""
from __future__ import annotations

from collections import deque
import json
import math
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Mapping
import uuid

from .prefill_support import normalize_market_family, normalize_sport

SCHEMA_VERSION = "surebet-prefill-telemetry/1"
MAX_POST_BYTES = 8 * 1024
DEFAULT_LIMIT = 50
MAX_LIMIT = 500
MAX_STORED_ENTRIES = 2000
MAX_FILE_BYTES = 2 * 1024 * 1024

ALLOWED_EVENT_KINDS: frozenset[str] = frozenset(
    ("attempt", "prefill", "hud", "hud_pair", "prep_verified", "prep_aborted")
)

ALLOWED_OUTCOMES: frozenset[str] = frozenset(
    (
        "ok",
        "added",
        "opened",
        "page_only",
        "odds_changed",
        "denied",
        "timeout",
        "unsupported",
        "busy",
        "unreachable",
        "failed",
        "aborted",
    )
)

FAILURE_OUTCOMES: frozenset[str] = frozenset(
    ("denied", "timeout", "unsupported", "busy", "unreachable", "failed", "aborted")
)

ALLOWED_SUPPORT_LEVELS: frozenset[str] = frozenset(
    ("full", "partial", "open_only", "unsupported", "unknown")
)

ALLOWED_INPUT_FIELDS: frozenset[str] = frozenset(
    (
        "event_kind",
        "bookmaker",
        "sport",
        "market_family",
        "market_key",
        "opportunity_key",
        "group_key",
        "episode_since",
        "duration_ms",
        "expected_odds",
        "observed_odds",
        "odds_changed",
        "outcome",
        "failure_reason",
        "helper_version",
        "matrix_version",
        "support_level",
    )
)

_BOOKMAKER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$")
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,31}$")
_SAFE_CODE_RE = re.compile(r"^\w[\w .:,/\-()]{0,95}$", re.UNICODE)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

# Defense-in-depth proti tajomstvám v ľubovoľnej reťazcovej hodnote.
_SENSITIVE_VALUE_RE = re.compile(
    r"(?i)"
    r"(?:https?|socks[45]?|ftp)://"
    r"|://[^\s]+"
    r"|\b(?:bearer|basic)\s+[a-z0-9._~+/=-]{4,}"
    r"|\b(?:cookie|set-cookie|authorization|proxy-authorization|x-api-key)\s*[:=]"
    r"|\b(?:password|passwd|pwd|secret|token|access_token|refresh_token|sessionid|jsessionid|phpsessid|csrf|xsrf|api_key|apikey)\s*[:=]"
    r"|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
    r"|[^\s:@/]+:[^\s:@/]+@[^\s@]+"
)


class TelemetryError(Exception):
    """Štruktúrovaná chyba telemetrického endpointu."""

    def __init__(self, code: str, status: int = 400):
        super().__init__(code)
        self.code = code
        self.status = status


class TelemetryValidationError(TelemetryError):
    def __init__(self, code: str = "parameters"):
        super().__init__(code, 400)


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    return num if math.isfinite(num) else None


def _clean_string(
    value: Any,
    *,
    field: str,
    max_len: int,
    required: bool = False,
    pattern: re.Pattern[str] | None = None,
) -> str | None:
    if value is None:
        if required:
            raise TelemetryValidationError(f"missing_{field}")
        return None
    if not isinstance(value, str):
        raise TelemetryValidationError(f"invalid_{field}")
    if _CONTROL_RE.search(value):
        raise TelemetryValidationError("sensitive_value_rejected")
    cleaned = value.strip()
    if not cleaned:
        if required:
            raise TelemetryValidationError(f"missing_{field}")
        return None
    if len(cleaned) > max_len:
        raise TelemetryValidationError(f"invalid_{field}")
    if _SENSITIVE_VALUE_RE.search(cleaned):
        raise TelemetryValidationError("sensitive_value_rejected")
    if pattern is not None and not pattern.fullmatch(cleaned):
        raise TelemetryValidationError(f"invalid_{field}")
    return cleaned


def validate_telemetry_payload(
    payload: Any,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Striktná allowlist validácia jedného telemetrického záznamu (fail-closed)."""
    if not isinstance(payload, Mapping):
        raise TelemetryValidationError("invalid_body")
    disallowed = set(payload.keys()) - ALLOWED_INPUT_FIELDS
    if disallowed:
        raise TelemetryValidationError("disallowed_field")

    event_kind = _clean_string(payload.get("event_kind"), field="event_kind", max_len=32, required=True)
    if event_kind not in ALLOWED_EVENT_KINDS:
        raise TelemetryValidationError("invalid_event_kind")

    bookmaker = _clean_string(
        payload.get("bookmaker"),
        field="bookmaker",
        max_len=40,
        required=True,
        pattern=_BOOKMAKER_RE,
    )

    raw_sport = _clean_string(payload.get("sport"), field="sport", max_len=32)
    sport = normalize_sport(raw_sport) if raw_sport is not None else None
    if sport == "*":
        sport = None

    raw_family = _clean_string(payload.get("market_family"), field="market_family", max_len=48)
    raw_mkey = _clean_string(payload.get("market_key"), field="market_key", max_len=64)
    market_family: str | None = None
    if raw_family is not None:
        market_family = normalize_market_family(raw_family)
    elif raw_mkey is not None:
        market_family = normalize_market_family(raw_mkey)

    opportunity_key = _clean_string(payload.get("opportunity_key"), field="opportunity_key", max_len=256)
    group_key = _clean_string(payload.get("group_key"), field="group_key", max_len=256)

    episode_since_raw = payload.get("episode_since")
    episode_since: float | None = None
    if episode_since_raw is not None:
        num = _finite_number(episode_since_raw)
        if num is None or num <= 0:
            raise TelemetryValidationError("invalid_episode_since")
        episode_since = num

    duration_raw = payload.get("duration_ms")
    duration_ms: float | None = None
    if duration_raw is not None:
        num = _finite_number(duration_raw)
        if num is None or num < 0 or num > 600_000:
            raise TelemetryValidationError("invalid_duration_ms")
        duration_ms = round(num, 2)

    expected_odds_raw = payload.get("expected_odds")
    expected_odds: float | None = None
    if expected_odds_raw is not None:
        num = _finite_number(expected_odds_raw)
        if num is None or num <= 1.0 or num > 10_000.0:
            raise TelemetryValidationError("invalid_expected_odds")
        expected_odds = round(num, 4)

    observed_odds_raw = payload.get("observed_odds")
    observed_odds: float | None = None
    if observed_odds_raw is not None:
        num = _finite_number(observed_odds_raw)
        if num is None or num <= 1.0 or num > 10_000.0:
            raise TelemetryValidationError("invalid_observed_odds")
        observed_odds = round(num, 4)

    odds_changed_raw = payload.get("odds_changed")
    odds_changed: bool | None = None
    if odds_changed_raw is not None:
        if not isinstance(odds_changed_raw, bool):
            raise TelemetryValidationError("invalid_odds_changed")
        odds_changed = odds_changed_raw
    elif expected_odds is not None and observed_odds is not None:
        odds_changed = abs(expected_odds - observed_odds) > 1e-6

    outcome = _clean_string(payload.get("outcome"), field="outcome", max_len=32)
    if outcome is not None and outcome not in ALLOWED_OUTCOMES:
        raise TelemetryValidationError("invalid_outcome")

    failure_reason = _clean_string(
        payload.get("failure_reason"),
        field="failure_reason",
        max_len=96,
        pattern=_SAFE_CODE_RE,
    )

    helper_version = _clean_string(
        payload.get("helper_version"),
        field="helper_version",
        max_len=32,
        pattern=_VERSION_RE,
    )
    matrix_version = _clean_string(
        payload.get("matrix_version"),
        field="matrix_version",
        max_len=32,
        pattern=_VERSION_RE,
    )

    support_level = _clean_string(payload.get("support_level"), field="support_level", max_len=24)
    if support_level is not None and support_level not in ALLOWED_SUPPORT_LEVELS:
        raise TelemetryValidationError("invalid_support_level")

    # HARD INVARIANT: /attempt (ani iný neoverený pokus) sa NIKDY nepočíta ako overená príprava.
    counts_as_verified_prep = (
        event_kind == "prep_verified"
        and outcome in (None, "ok", "added")
        and failure_reason is None
    )

    ts = float(now) if now is not None else time.time()
    return {
        "id": uuid.uuid4().hex[:16],
        "ts": round(ts, 3),
        "event_kind": event_kind,
        "counts_as_verified_prep": counts_as_verified_prep,
        "bookmaker": bookmaker,
        "sport": sport,
        "market_family": market_family,
        "opportunity_key": opportunity_key,
        "group_key": group_key,
        "episode_since": episode_since,
        "duration_ms": duration_ms,
        "expected_odds": expected_odds,
        "observed_odds": observed_odds,
        "odds_changed": odds_changed,
        "outcome": outcome,
        "failure_reason": failure_reason,
        "helper_version": helper_version,
        "matrix_version": matrix_version,
        "support_level": support_level,
    }


def telemetry_path_for(history_path: str) -> str:
    """Telemetrický JSONL log vedľa `arb_history.sqlite3`."""
    return os.path.join(os.path.dirname(os.path.abspath(history_path)), "prefill_telemetry.jsonl")


class PrefillTelemetryStore:
    """Vláknovo bezpečný lokálny append-only JSONL sklad (alebo pamäťový kruhový buffer)."""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        max_entries: int = MAX_STORED_ENTRIES,
        max_file_bytes: int = MAX_FILE_BYTES,
    ) -> None:
        self._path = Path(path) if path is not None else None
        self._max_entries = max(1, int(max_entries))
        self._max_file_bytes = max(4096, int(max_file_bytes))
        self._lock = threading.Lock()
        self._entries: deque[dict[str, Any]] = deque(maxlen=self._max_entries)
        if self._path is not None:
            self._load_existing()

    @property
    def path(self) -> Path | None:
        return self._path

    def _load_existing(self) -> None:
        assert self._path is not None
        if not self._path.exists():
            return
        try:
            with self._path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    raw = line.strip()
                    if not raw:
                        continue
                    try:
                        obj = json.loads(raw)
                    except ValueError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    # Re-check hard invariant on load so tampered/legacy attempt rows never count.
                    if obj.get("event_kind") not in ALLOWED_EVENT_KINDS:
                        continue
                    if obj.get("event_kind") != "prep_verified":
                        obj["counts_as_verified_prep"] = False
                    self._entries.append(obj)
        except OSError:
            return

    def _write_line(self, entry: dict[str, Any]) -> None:
        assert self._path is not None
        self._path.parent.mkdir(parents=True, exist_ok=True)
        line = (json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        flags = os.O_CREAT | os.O_WRONLY | os.O_APPEND
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(str(self._path), flags, 0o600)
        try:
            os.write(fd, line)
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            size = os.fstat(fd).st_size
        finally:
            os.close(fd)
        if size > self._max_file_bytes:
            self._compact_locked()

    def _compact_locked(self) -> None:
        assert self._path is not None
        keep = list(self._entries)[-max(1, self._max_entries // 2) :]
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        flags = os.O_CREAT | os.O_WRONLY | os.O_TRUNC
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(str(tmp), flags, 0o600)
        try:
            for item in keep:
                raw = (json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
                os.write(fd, raw)
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        finally:
            os.close(fd)
        os.replace(tmp, self._path)

    def record(self, payload: Mapping[str, Any], *, now: float | None = None) -> dict[str, Any]:
        """Validuje, uloží a vráti sanitizovaný záznam."""
        entry = validate_telemetry_payload(payload, now=now)
        with self._lock:
            self._entries.append(entry)
            if self._path is not None:
                self._write_line(entry)
        return dict(entry)

    def query(
        self,
        *,
        limit: int = DEFAULT_LIMIT,
        bookmaker: str | None = None,
        event_kind: str | None = None,
        sport: str | None = None,
        market_family: str | None = None,
    ) -> dict[str, Any]:
        """Vráti najnovšie záznamy (od najnovšieho) a súhrn s oddeleným `attempt_count` vs `verified_prep_count`."""
        lim = max(1, min(int(limit), MAX_LIMIT))
        bk = bookmaker.strip() if isinstance(bookmaker, str) and bookmaker.strip() else None
        ek = event_kind.strip() if isinstance(event_kind, str) and event_kind.strip() else None
        sp = normalize_sport(sport) if isinstance(sport, str) and sport.strip() else None
        if sp == "*":
            sp = None
        mf = (
            normalize_market_family(market_family)
            if isinstance(market_family, str) and market_family.strip()
            else None
        )

        with self._lock:
            snapshot = list(self._entries)

        matched: list[dict[str, Any]] = []
        for item in snapshot:
            if bk and item.get("bookmaker") != bk:
                continue
            if ek and item.get("event_kind") != ek:
                continue
            if sp and item.get("sport") != sp:
                continue
            if mf and item.get("market_family") != mf:
                continue
            matched.append(dict(item))

        summary = _summarize(matched)
        newest_first = list(reversed(matched))[:lim]
        return {
            "ok": True,
            "schema": SCHEMA_VERSION,
            "entries": newest_first,
            "summary": summary,
        }


def _summarize(entries: list[dict[str, Any]]) -> dict[str, Any]:
    attempt_count = 0
    verified_prep_count = 0
    odds_changed_count = 0
    failure_count = 0
    by_bookmaker: dict[str, dict[str, int]] = {}

    for item in entries:
        bk = str(item.get("bookmaker") or "unknown")
        bucket = by_bookmaker.setdefault(
            bk,
            {"total": 0, "attempt": 0, "verified_prep": 0, "odds_changed": 0, "failures": 0},
        )
        bucket["total"] += 1

        kind = item.get("event_kind")
        if kind == "attempt":
            attempt_count += 1
            bucket["attempt"] += 1

        # Strictly never count attempt events as verified prep.
        if kind == "prep_verified" and item.get("counts_as_verified_prep") is True:
            verified_prep_count += 1
            bucket["verified_prep"] += 1

        if item.get("odds_changed") is True:
            odds_changed_count += 1
            bucket["odds_changed"] += 1

        if item.get("failure_reason") or item.get("outcome") in FAILURE_OUTCOMES:
            failure_count += 1
            bucket["failures"] += 1

    return {
        "total": len(entries),
        "attempt_count": attempt_count,
        "verified_prep_count": verified_prep_count,
        "odds_changed_count": odds_changed_count,
        "failure_count": failure_count,
        "by_bookmaker": by_bookmaker,
    }
