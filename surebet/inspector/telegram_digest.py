"""Plánovaný ranný a večerný pasívny prevádzkový prehľad pre Telegram (Smart Telegram v2).

Čisto stdlib modul (Python 3.11+ kompatibilný, bez top-level `requests`), bez akéhokoľvek
prístupu k `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` alebo prihlasovacím údajom BetTrackera.
Odosielanie deleguje na existujúci transport (`TelegramAlerter.send_message` alebo mock).

Kľúčové záruky:
- Konfigurovateľné časy odosielania (predvolene `08:05` a `21:55` `Europe/Bratislava`),
  deterministicky DST-safe pre jarný skok aj jesenný návrat času.
- Striktne idempotentná perzistencia slotov (`YYYY-MM-DD:morning|evening`) v atomicky
  zapisovanom JSON súbore (`0o600`, `mkstemp` + `fsync` + `os.replace`) — reštart
  Inspectora nikdy neodošle ten istý slot dvakrát.
- Pasívna telemetria (`telemetry_snapshot()`) pre `/api/ops` (`last_digest_at`): len čítanie
  z pamäte pod zámkom, žiadne I/O, žiadne `arb.state()`, žiadne tajomstvá.
- Zdieľaný čisto read-only pomocník `read_bettracker_daily_status()` (fail-closed pre
  zamknutý BetTracker, vracia výlučne agregátne počty/sumy bez hesiel/tokenov/aliasov).
"""
from __future__ import annotations

import html
import json
import logging
import math
import os
import re
import sqlite3
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

log = logging.getLogger("surebet.inspector.telegram_digest")

ARB_URL = "http://127.0.0.1:18790/#/arb"
OPS_URL = "http://127.0.0.1:18790/#/ops"
BETTRACKER_URL = "http://127.0.0.1:18790/operator/bettracker/"

DEFAULT_TIMEZONE = "Europe/Bratislava"
DEFAULT_MORNING_TIME = "08:05"
DEFAULT_EVENING_TIME = "21:55"
DEFAULT_CATCHUP_WINDOW_SEC = 3600.0
DEFAULT_POLL_SEC = 30.0
FAIL_RETRY_COOLDOWN_SEC = 60.0
STATE_VERSION = 1
STATE_RETENTION_DAYS = 90
DEFAULT_WINDOW_SEC = 12 * 3600.0
MIN_WINDOW_SEC = 3600.0
MAX_WINDOW_SEC = 24 * 3600.0
MAX_MESSAGE_CHARS = 4000

_HM_RE = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
_SECRET_KEY_TOKENS = (
    "token",
    "chat_id",
    "chatid",
    "password",
    "passwd",
    "secret",
    "bearer",
    "api_key",
    "apikey",
    "credential",
    "cookie",
    "authorization",
    "private_key",
    "privatekey",
    "auth_key",
    "authkey",
    "auth_file",
    "authfile",
)


def _is_secret_key(key: str) -> bool:
    norm = re.sub(r"[^a-z0-9]+", "_", key.lower()).strip("_")
    compact = norm.replace("_", "")
    return any(tok in norm or tok in compact for tok in _SECRET_KEY_TOKENS)
_DIGEST_SHORT_TO_CANON = {
    "enabled": "digest_enabled",
    "morning_enabled": "digest_morning_enabled",
    "morning_time": "digest_morning_time",
    "evening_enabled": "digest_evening_enabled",
    "evening_time": "digest_evening_time",
    "timezone": "timezone",
    "catchup_window_sec": "catchup_window_sec",
}
_DIGEST_CANON_KEYS = frozenset({
    "digest_enabled",
    "digest_morning_enabled",
    "digest_morning_time",
    "digest_evening_enabled",
    "digest_evening_time",
    "timezone",
    "catchup_window_sec",
})

DEFAULT_DIGEST_CONFIG: dict[str, Any] = {
    "digest_enabled": True,
    "digest_morning_enabled": True,
    "digest_morning_time": DEFAULT_MORNING_TIME,
    "digest_evening_enabled": True,
    "digest_evening_time": DEFAULT_EVENING_TIME,
    "timezone": DEFAULT_TIMEZONE,
    "catchup_window_sec": DEFAULT_CATCHUP_WINDOW_SEC,
}

_SLOT_ORDER = ("morning", "evening")


# ------------------------------------------------------------------ Config validation


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if math.isfinite(f) else None


def _exact_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _check_hm(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _HM_RE.fullmatch(value):
        raise ValueError(f"{field}: očakávaný čas HH:MM (00:00–23:59)")
    return value


def validate_digest_config(
    raw: Mapping[str, Any] | None,
    *,
    base: Mapping[str, Any] | None = None,
    strict: bool = True,
) -> dict[str, Any]:
    """Fail-closed validácia konfigurácie prehľadu (podporuje ploché aj krátke kľúče)."""
    if raw is not None and not isinstance(raw, Mapping):
        raise ValueError("Konfigurácia prehľadu musí byť objekt")
    merged = dict(DEFAULT_DIGEST_CONFIG)
    if base is not None:
        if not isinstance(base, Mapping):
            raise ValueError("Základná konfigurácia musí byť objekt")
        for k, v in base.items():
            ck = _DIGEST_SHORT_TO_CANON.get(str(k), str(k))
            if ck in _DIGEST_CANON_KEYS:
                merged[ck] = v
    if raw is not None:
        seen_canon: dict[str, Any] = {}
        for k, v in raw.items():
            ks = str(k)
            if _is_secret_key(ks):
                raise ValueError(f"Zakázaný tajný kľúč: {ks}")
            ck = _DIGEST_SHORT_TO_CANON.get(ks, ks)
            if ck not in _DIGEST_CANON_KEYS:
                if strict:
                    raise ValueError(f"Neznámy kľúč konfigurácie prehľadu: {ks}")
                continue
            if ck in seen_canon and seen_canon[ck] != v:
                raise ValueError(f"Konfliktné aliasy pre {ck}")
            seen_canon[ck] = v
            merged[ck] = v

    for bkey in ("digest_enabled", "digest_morning_enabled", "digest_evening_enabled"):
        if type(merged[bkey]) is not bool:
            raise ValueError(f"{bkey}: očakávaná logická hodnota (bool)")

    morning_hm = _check_hm(merged["digest_morning_time"], "digest_morning_time")
    evening_hm = _check_hm(merged["digest_evening_time"], "digest_evening_time")
    if merged["digest_morning_enabled"] and merged["digest_evening_enabled"] and morning_hm == evening_hm:
        raise ValueError("Čas ranného a večerného prehľadu musí byť rozdielny")

    tz_name = merged["timezone"]
    if not isinstance(tz_name, str) or not tz_name.strip():
        raise ValueError("timezone: povinný názov časového pásma IANA")
    tz_name = tz_name.strip()
    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        raise ValueError(f"timezone: neznáme časové pásmo {tz_name!r}") from exc

    catchup = _finite_float(merged["catchup_window_sec"])
    if catchup is None or not (60.0 <= catchup <= 43200.0):
        raise ValueError("catchup_window_sec: očakávaná hodnota v rozsahu 60..43200 s")

    return {
        "digest_enabled": merged["digest_enabled"],
        "digest_morning_enabled": merged["digest_morning_enabled"],
        "digest_morning_time": morning_hm,
        "digest_evening_enabled": merged["digest_evening_enabled"],
        "digest_evening_time": evening_hm,
        "timezone": tz_name,
        "catchup_window_sec": float(catchup),
    }


def extract_digest_config(
    cfg: Mapping[str, Any] | None,
    *,
    base: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Extrahuje a zvaliduje polia prehľadu zo zdieľanej konfigurácie (`TelegramConfigStore`)."""
    if cfg is None:
        return validate_digest_config(None, base=base, strict=False)
    if not isinstance(cfg, Mapping):
        raise ValueError("Konfigurácia musí byť objekt")
    for k in cfg:
        ks = str(k)
        if _is_secret_key(ks):
            raise ValueError(f"Zakázaný tajný kľúč: {ks}")
    nested = cfg.get("digest")
    if isinstance(nested, Mapping) and not any(k in cfg for k in _DIGEST_CANON_KEYS):
        return validate_digest_config(nested, base=base, strict=False)
    return validate_digest_config(cfg, base=base, strict=False)


# ------------------------------------------------------------------ DST-safe scheduling


def resolve_slot_timestamp(local_date: date, hm: str, tz_name: str = DEFAULT_TIMEZONE) -> float:
    """Deterministicky prevedie lokálny čas (YYYY-MM-DD, HH:MM) v IANA zóne na UTC epoch (s).

    - Jesenný návrat (nejednoznačný čas, napr. 02:30 CEST vs 02:30 CET): `fold=0` vždy vyberie
      prvý výskyt (CEST); keďže kľúč slotu neobsahuje fold (`YYYY-MM-DD:morning`), druhý výskyt
      je už zapísaný v `sent_slots` a nikdy sa neodošle dvakrát.
    - Jarný skok (neexistujúci čas v medzere, napr. 02:30 pri skoku 02:00 -> 03:00): detekuje
      sa cez round-trip cez UTC a deterministicky sa zarovná na presný prvý platný okamih po
      skoku (03:00 CEST), takže prehľad sa odošle hneď po prechode času, nikdy pred ním.
    """
    hour_s, min_s = hm.split(":", 1)
    hour, minute = int(hour_s), int(min_s)
    tz = ZoneInfo(tz_name)
    dt0 = datetime(local_date.year, local_date.month, local_date.day, hour, minute, tzinfo=tz, fold=0)
    utc0 = dt0.astimezone(timezone.utc)
    rt0 = utc0.astimezone(tz)
    if (rt0.date(), rt0.hour, rt0.minute) == (local_date, hour, minute):
        return float(utc0.timestamp())

    # Neexistujúci jarný čas (gap): nájdi prvú platnú minútu s novým offsetom po skoku.
    dt1 = dt0.replace(fold=1)
    off_before = dt0.utcoffset()
    off_after = dt1.utcoffset()
    t_hi = int(utc0.timestamp())
    t_lo = int(dt1.astimezone(timezone.utc).timestamp())
    if off_before is not None and off_after is not None and t_lo < t_hi:
        lo, hi = t_lo, t_hi
        while lo < hi:
            mid = (lo + hi) // 2
            mid_off = datetime.fromtimestamp(mid, tz).utcoffset()
            if mid_off == off_after:
                hi = mid
            else:
                lo = mid + 1
        return float(lo)
    return float(utc0.timestamp())


def _enabled_slots(cfg: Mapping[str, Any]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    if cfg.get("digest_morning_enabled"):
        out.append(("morning", str(cfg["digest_morning_time"])))
    if cfg.get("digest_evening_enabled"):
        out.append(("evening", str(cfg["digest_evening_time"])))
    return out


def slot_key_for(local_date: date, slot_name: str) -> str:
    return f"{local_date.isoformat()}:{slot_name}"


def due_slots(
    now_ts: float,
    cfg: Mapping[str, Any],
    sent_slots: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Vráti zoradený zoznam splatných a ešte neodoslaných slotov v rámci catch-up okna."""
    if not cfg.get("digest_enabled"):
        return []
    slots = _enabled_slots(cfg)
    if not slots:
        return []
    tz_name = str(cfg.get("timezone") or DEFAULT_TIMEZONE)
    tz = ZoneInfo(tz_name)
    catchup = float(cfg.get("catchup_window_sec") or DEFAULT_CATCHUP_WINDOW_SEC)
    today = datetime.fromtimestamp(now_ts, tz).date()
    due: list[dict[str, Any]] = []
    for delta_days in (-1, 0, 1):
        d = today + timedelta(days=delta_days)
        for slot_name, hm in slots:
            sched_ts = resolve_slot_timestamp(d, hm, tz_name)
            if sched_ts <= now_ts and (now_ts - sched_ts) <= catchup:
                skey = slot_key_for(d, slot_name)
                if skey not in sent_slots:
                    due.append({
                        "slot_key": skey,
                        "slot": slot_name,
                        "date": d.isoformat(),
                        "hm": hm,
                        "scheduled_at": sched_ts,
                    })
    due.sort(key=lambda item: (item["scheduled_at"], 0 if item["slot"] == "morning" else 1))
    return due


def next_scheduled_slot(
    now_ts: float,
    cfg: Mapping[str, Any],
    sent_slots: Mapping[str, Any],
) -> tuple[str | None, float | None]:
    """Najbližší neodoslaný slot (vrátane práve splatného v catch-up okne); čisto in-memory."""
    if not cfg.get("digest_enabled"):
        return None, None
    slots = _enabled_slots(cfg)
    if not slots:
        return None, None
    tz_name = str(cfg.get("timezone") or DEFAULT_TIMEZONE)
    tz = ZoneInfo(tz_name)
    catchup = float(cfg.get("catchup_window_sec") or DEFAULT_CATCHUP_WINDOW_SEC)
    today = datetime.fromtimestamp(now_ts, tz).date()
    candidates: list[tuple[float, int, str]] = []
    for delta_days in (-1, 0, 1, 2):
        d = today + timedelta(days=delta_days)
        for slot_name, hm in slots:
            skey = slot_key_for(d, slot_name)
            if skey in sent_slots:
                continue
            sched_ts = resolve_slot_timestamp(d, hm, tz_name)
            if sched_ts > now_ts or (now_ts - sched_ts) <= catchup:
                candidates.append((sched_ts, 0 if slot_name == "morning" else 1, skey))
    if not candidates:
        return None, None
    candidates.sort()
    sched_ts, _ord, skey = candidates[0]
    return skey, sched_ts


def compute_window_start(
    now_ts: float,
    sched_ts: float,
    cfg: Mapping[str, Any],
    last_digest_at: float | None,
) -> float:
    """Začiatok prehľadového okna [window_start, now_ts) bez medzier a prekrytov."""
    last = _finite_float(last_digest_at)
    if last is not None and 0.0 < (now_ts - last) <= MAX_WINDOW_SEC:
        return last
    tz_name = str(cfg.get("timezone") or DEFAULT_TIMEZONE)
    tz = ZoneInfo(tz_name)
    slots = _enabled_slots(cfg)
    if slots:
        ref_date = datetime.fromtimestamp(sched_ts, tz).date()
        prev_ts: list[float] = []
        for delta_days in (-2, -1, 0):
            d = ref_date + timedelta(days=delta_days)
            for _slot_name, hm in slots:
                ts = resolve_slot_timestamp(d, hm, tz_name)
                if ts < sched_ts - 60.0:
                    prev_ts.append(ts)
        if prev_ts:
            cand = max(prev_ts)
            span = now_ts - cand
            if MIN_WINDOW_SEC <= span <= MAX_WINDOW_SEC:
                return cand
    return now_ts - DEFAULT_WINDOW_SEC


# ------------------------------------------------------------------ Strictly read-only SQLite helper


def _open_readonly_sqlite(path: str | os.PathLike[str] | None) -> sqlite3.Connection | None:
    """Otvorí existujúci SQLite súbor prísne len na čítanie bez vytvárania WAL/SHM súborov."""
    if not path:
        return None
    try:
        fs_path = os.fspath(path)
    except TypeError:
        return None
    if not isinstance(fs_path, str) or not fs_path or fs_path == ":memory:" or not os.path.isfile(fs_path):
        return None
    abs_path = os.path.abspath(fs_path)
    quoted = urllib.parse.quote(abs_path, safe="/")
    has_sidecars = os.path.exists(abs_path + "-wal") or os.path.exists(abs_path + "-shm")
    uri = f"file:{quoted}?mode=ro" if has_sidecars else f"file:{quoted}?mode=ro&immutable=1"
    try:
        con = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5.0)
    except sqlite3.Error:
        return None
    try:
        con.execute("PRAGMA query_only = ON")
        return con
    except sqlite3.Error:
        con.close()
        return None


# ------------------------------------------------------------------ Shared BetTracker read-only helpers


def _is_explicitly_locked(obj: Any) -> bool:
    if isinstance(obj, Mapping):
        if obj.get("status") == "locked" or obj.get("locked") is True or obj.get("unlocked") is False:
            return True
        return False
    for attr, locked_val in (("unlocked", False), ("is_unlocked", False), ("is_locked", True)):
        val = getattr(obj, attr, None)
        if isinstance(val, bool) and val is locked_val:
            return True
        if callable(val):
            try:
                res = val()
            except Exception:
                return True
            if isinstance(res, bool) and res is locked_val:
                return True
    locked_attr = getattr(obj, "locked", None)
    if isinstance(locked_attr, bool) and locked_attr is True:
        return True
    return False


def _is_explicitly_unlocked(obj: Any) -> bool:
    """Fail-closed kontrola odomknutia BetTrackera (zhodne s bookmaker_scorecard.py)."""
    if obj is None or _is_explicitly_locked(obj):
        return False
    if isinstance(obj, Mapping):
        return obj.get("status") == "unlocked" or obj.get("unlocked") is True or obj.get("locked") is False
    if getattr(obj, "unlocked", None) is True or getattr(obj, "locked", None) is False:
        return True
    is_un = getattr(obj, "is_unlocked", None)
    if is_un is True:
        return True
    if callable(is_un):
        try:
            if is_un() is True:
                return True
        except Exception:
            return False
    is_lk = getattr(obj, "is_locked", None)
    if is_lk is False:
        return True
    if callable(is_lk):
        try:
            if is_lk() is False:
                return True
        except Exception:
            return False
    return False


def _load_policy_limits(policy_provider: Callable[[], Mapping[str, Any] | None] | None) -> tuple[int | None, float | None]:
    raw: Mapping[str, Any] | None = None
    if callable(policy_provider):
        try:
            cand = policy_provider()
            if isinstance(cand, Mapping):
                raw = cand
        except Exception:
            raw = None
    elif os.environ.get("SUREBET_OWNER_STAKE_FILE"):
        try:
            from .. import execution_policy
            cand = execution_policy.policy()
            if isinstance(cand, Mapping):
                raw = cand
        except Exception:
            raw = None
    if not raw:
        return None, None
    lim = _exact_int(raw.get("daily_limit"))
    daily_limit = lim if lim is not None and lim > 0 else None
    cap = _finite_float(raw.get("daily_cap"))
    daily_cap_eur = round(cap, 2) if cap is not None and cap > 0 else None
    return daily_limit, daily_cap_eur


def _base_daily_status(
    status: str,
    today_str: str,
    *,
    tz_name: str = DEFAULT_TIMEZONE,
    daily_limit: int | None = None,
    daily_cap_eur: float | None = None,
) -> dict[str, Any]:
    return {
        "status": status,
        "date": today_str,
        "timezone": tz_name,
        "tickets_placed": None,
        "daily_limit": daily_limit,
        "daily_remaining": None,
        "daily_limit_reached": None,
        "turnover_eur": None,
        "daily_cap_eur": daily_cap_eur,
        "daily_cap_reached": None,
        "daily_pnl_eur": None,
        "open_tickets": None,
    }


def _finalize_unlocked_daily(
    *,
    today_str: str,
    tz_name: str,
    tickets_placed: int,
    daily_limit: int | None,
    turnover_eur: float | None,
    daily_cap_eur: float | None,
    daily_pnl_eur: float | None,
    open_tickets: int | None,
) -> dict[str, Any]:
    placed = max(0, int(tickets_placed))
    lim = daily_limit if (isinstance(daily_limit, int) and not isinstance(daily_limit, bool) and daily_limit > 0) else None
    rem = max(0, lim - placed) if lim is not None else None
    limit_reached = bool(placed >= lim) if lim is not None else False
    cap = round(float(daily_cap_eur), 2) if (daily_cap_eur is not None and daily_cap_eur > 0) else None
    turn = round(float(turnover_eur), 2) if turnover_eur is not None else None
    cap_reached = (
        bool(round(turn * 100) >= round(cap * 100))
        if (cap is not None and turn is not None)
        else (False if cap is None else None)
    )
    pnl = round(float(daily_pnl_eur), 2) if daily_pnl_eur is not None else None
    return {
        "status": "unlocked",
        "date": today_str,
        "timezone": tz_name,
        "tickets_placed": placed,
        "daily_limit": lim,
        "daily_remaining": rem,
        "daily_limit_reached": limit_reached,
        "turnover_eur": turn,
        "daily_cap_eur": cap,
        "daily_cap_reached": cap_reached,
        "daily_pnl_eur": pnl,
        "open_tickets": max(0, int(open_tickets)) if open_tickets is not None else None,
    }


def _parse_unlocked_daily_dict(
    data: Mapping[str, Any],
    *,
    today_str: str,
    tz_name: str,
    policy_daily_limit: int | None,
    policy_daily_cap_eur: float | None,
) -> dict[str, Any]:
    """Extrahuje len agregátne čísla z `daily_summary()` alebo pre-extrahovaného dictu."""
    pvl = data.get("placed_vs_limit") if isinstance(data.get("placed_vs_limit"), Mapping) else None
    if pvl is not None:
        placed = _exact_int(pvl.get("count"))
        if placed is None:
            return _base_daily_status("unavailable", today_str, tz_name=tz_name,
                                      daily_limit=policy_daily_limit, daily_cap_eur=policy_daily_cap_eur)
        lim = _exact_int(pvl.get("limit"))
        if lim is None or lim <= 0:
            lim = policy_daily_limit
        turn_cents = _exact_int(pvl.get("turnover_cents"))
        cap_cents = _exact_int(pvl.get("daily_cap_cents"))
        turnover_eur = round(turn_cents / 100.0, 2) if turn_cents is not None else None
        cap_eur = round(cap_cents / 100.0, 2) if (cap_cents is not None and cap_cents > 0) else policy_daily_cap_eur

        pnl_eur: float | None = None
        open_tickets: int | None = None
        totals = data.get("totals_by_currency")
        if isinstance(totals, list):
            eur_pnl = 0.0
            has_eur = False
            open_sum = 0
            has_open = False
            for row in totals:
                if not isinstance(row, Mapping):
                    continue
                oc = _exact_int(row.get("open_count"))
                if oc is not None:
                    open_sum += oc
                    has_open = True
                if str(row.get("currency") or "").upper() == "EUR":
                    scale = _exact_int(row.get("scale"))
                    div = float(10 ** max(0, 2 if scale is None else scale))
                    raw_pnl = row.get("pnl_minor", row.get("pnl"))
                    pnl_num = _finite_float(raw_pnl)
                    if pnl_num is not None:
                        eur_pnl += pnl_num / div
                        has_eur = True
                    if turnover_eur is None:
                        raw_turn = row.get("turnover_minor", row.get("turnover"))
                        t_num = _finite_float(raw_turn)
                        if t_num is not None:
                            turnover_eur = round(t_num / div, 2)
            if has_eur:
                pnl_eur = round(eur_pnl, 2)
            if has_open:
                open_tickets = open_sum
        return _finalize_unlocked_daily(
            today_str=str(data.get("date") or today_str),
            tz_name=tz_name,
            tickets_placed=placed,
            daily_limit=lim,
            turnover_eur=turnover_eur,
            daily_cap_eur=cap_eur,
            daily_pnl_eur=pnl_eur,
            open_tickets=open_tickets,
        )

    placed = _exact_int(data.get("tickets_placed"))
    if placed is None:
        return _base_daily_status("locked", today_str, tz_name=tz_name,
                                  daily_limit=policy_daily_limit, daily_cap_eur=policy_daily_cap_eur)
    lim = _exact_int(data.get("daily_limit"))
    if lim is None or lim <= 0:
        lim = policy_daily_limit
    cap_eur = _finite_float(data.get("daily_cap_eur"))
    if cap_eur is None or cap_eur <= 0:
        cap_eur = policy_daily_cap_eur
    return _finalize_unlocked_daily(
        today_str=str(data.get("date") or today_str),
        tz_name=tz_name,
        tickets_placed=placed,
        daily_limit=lim,
        turnover_eur=_finite_float(data.get("turnover_eur")),
        daily_cap_eur=cap_eur,
        daily_pnl_eur=_finite_float(data.get("daily_pnl_eur")),
        open_tickets=_exact_int(data.get("open_tickets")),
    )


def _read_daily_from_con(
    con: sqlite3.Connection,
    now_us: int,
    *,
    today_str: str,
    tz_name: str,
    policy_daily_limit: int | None,
    policy_daily_cap_eur: float | None,
) -> dict[str, Any]:
    prev_factory = con.row_factory
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if {"accounts", "tickets", "events", "entries"}.issubset(tables):
            con.row_factory = sqlite3.Row
            from .redesign import bettracker_policy as bt_policy
            from .redesign import bettracker_reports as bt_reports

            day_s, _day_e = bt_reports.boundaries(now_us, "day")
            d = bt_reports._local_date(day_s)
            rep_filters = {"period": "day", "from": d.isoformat(), "to": (d + timedelta(days=1)).isoformat()}
            rep = bt_reports.report(con, rep_filters, now_us)
            pin = int(rep.get("as_of_seq") or 0)
            events, by_seq = bt_reports._active_events(con, pin)
            placed, turnover_cents, _last = bt_policy._placed_and_turnover(con, now_us, ledger=(events, by_seq))

            by_ticket: dict[tuple[Any, Any], int] = {}
            for entries in by_seq.values():
                for en in entries:
                    if en["ticket"] and en["open_cost"]:
                        tk = (en["account"], en["ticket"])
                        by_ticket[tk] = by_ticket.get(tk, 0) + int(en["open_cost"])
            open_tickets = sum(1 for oc in by_ticket.values() if oc > 0)

            eur_pnl = 0.0
            has_eur = False
            for row in rep.get("totals_by_currency") or ():
                if str(row.get("currency") or "").upper() == "EUR":
                    scale = int(row.get("scale") if row.get("scale") is not None else 2)
                    div = float(10 ** max(0, scale))
                    eur_pnl += float(row.get("pnl") or 0) / div
                    has_eur = True
            if not has_eur:
                has_eur_acc = con.execute(
                    "SELECT 1 FROM accounts WHERE UPPER(currency) = 'EUR' LIMIT 1"
                ).fetchone() is not None
                if has_eur_acc:
                    has_eur = True

            return _finalize_unlocked_daily(
                today_str=d.isoformat(),
                tz_name=tz_name,
                tickets_placed=placed,
                daily_limit=policy_daily_limit,
                turnover_eur=round(turnover_cents / 100.0, 2),
                daily_cap_eur=policy_daily_cap_eur,
                daily_pnl_eur=round(eur_pnl, 2) if has_eur else None,
                open_tickets=open_tickets,
            )

        if "bets" in tables:
            tz = ZoneInfo(tz_name)
            d_today = datetime.fromtimestamp(now_us / 1_000_000.0, tz).date()
            placed = 0
            open_cnt = 0
            turnover = 0.0
            pnl = 0.0
            for (raw,) in con.execute("SELECT data FROM bets").fetchall():
                try:
                    bet = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if not isinstance(bet, dict):
                    continue
                status = bet.get("status")
                if status == "pending":
                    open_cnt += len(bet.get("legs") or ())
                ts = _finite_float(bet.get("created_ts") or bet.get("ts"))
                if ts is None or datetime.fromtimestamp(ts, tz).date() != d_today:
                    continue
                for leg in bet.get("legs") or ():
                    if not isinstance(leg, dict):
                        continue
                    stake = _finite_float(leg.get("stake_eur")) or 0.0
                    if status in ("pending", "settled"):
                        placed += 1
                        turnover += stake
                    if status == "settled":
                        actual = _finite_float(leg.get("actual_payout_eur"))
                        if actual is not None:
                            pnl += actual - stake
            return _finalize_unlocked_daily(
                today_str=d_today.isoformat(),
                tz_name=tz_name,
                tickets_placed=placed,
                daily_limit=policy_daily_limit,
                turnover_eur=round(turnover, 2),
                daily_cap_eur=policy_daily_cap_eur,
                daily_pnl_eur=round(pnl, 2),
                open_tickets=open_cnt,
            )

        return _base_daily_status("unavailable", today_str, tz_name=tz_name,
                                  daily_limit=policy_daily_limit, daily_cap_eur=policy_daily_cap_eur)
    except Exception:
        return _base_daily_status("unavailable", today_str, tz_name=tz_name,
                                  daily_limit=policy_daily_limit, daily_cap_eur=policy_daily_cap_eur)
    finally:
        con.row_factory = prev_factory


def read_bettracker_daily_status(
    bettracker_reader: Any,
    *,
    now: float | None = None,
    policy_provider: Callable[[], Mapping[str, Any] | None] | None = None,
    tz_name: str = DEFAULT_TIMEZONE,
) -> dict[str, Any]:
    """Čisto read-only agregátny stav BetTrackera za dnešný deň (zdieľané pre digest aj policy-fmt).

    Fail-closed: bez explicitného dôkazu o odomknutí vracia `status="locked"` a všetky
    finančné polia ako `None`. Nikdy nevracia účty, aliasy, heslá, tokeny ani cesty.
    """
    now_ts = time.time() if now is None else float(now)
    now_us = int(round(now_ts * 1_000_000))
    today_str = datetime.fromtimestamp(now_ts, ZoneInfo(tz_name)).date().isoformat()
    policy_limit, policy_cap = _load_policy_limits(policy_provider)

    if bettracker_reader is None:
        return _base_daily_status("unavailable", today_str, tz_name=tz_name,
                                  daily_limit=policy_limit, daily_cap_eur=policy_cap)

    target = bettracker_reader
    if callable(target):
        try:
            target = target()
        except Exception as exc:
            status_code = getattr(exc, "status", None)
            code = str(getattr(exc, "code", "") or "").lower()
            st = "locked" if (status_code in (401, 403) or code in ("forbidden", "locked", "unauthorized")) else "unavailable"
            return _base_daily_status(st, today_str, tz_name=tz_name,
                                      daily_limit=policy_limit, daily_cap_eur=policy_cap)
        if target is None:
            return _base_daily_status("locked", today_str, tz_name=tz_name,
                                      daily_limit=policy_limit, daily_cap_eur=policy_cap)

    if isinstance(target, Mapping):
        if _is_explicitly_locked(target):
            return _base_daily_status("locked", today_str, tz_name=tz_name,
                                      daily_limit=policy_limit, daily_cap_eur=policy_cap)
        if target.get("status") == "unavailable":
            return _base_daily_status("unavailable", today_str, tz_name=tz_name,
                                      daily_limit=policy_limit, daily_cap_eur=policy_cap)
        if _is_explicitly_unlocked(target) or ("placed_vs_limit" in target and "totals_by_currency" in target):
            return _parse_unlocked_daily_dict(
                target,
                today_str=today_str,
                tz_name=tz_name,
                policy_daily_limit=policy_limit,
                policy_daily_cap_eur=policy_cap,
            )
        return _base_daily_status("locked", today_str, tz_name=tz_name,
                                  daily_limit=policy_limit, daily_cap_eur=policy_cap)

    if _is_explicitly_locked(target):
        return _base_daily_status("locked", today_str, tz_name=tz_name,
                                  daily_limit=policy_limit, daily_cap_eur=policy_cap)

    if isinstance(target, sqlite3.Connection):
        return _read_daily_from_con(
            target, now_us, today_str=today_str, tz_name=tz_name,
            policy_daily_limit=policy_limit, policy_daily_cap_eur=policy_cap,
        )

    if isinstance(target, (str, os.PathLike)):
        try:
            fs_path = os.fspath(target)
        except TypeError:
            return _base_daily_status("unavailable", today_str, tz_name=tz_name,
                                      daily_limit=policy_limit, daily_cap_eur=policy_cap)
        if not fs_path or not os.path.isfile(fs_path):
            return _base_daily_status("unavailable", today_str, tz_name=tz_name,
                                      daily_limit=policy_limit, daily_cap_eur=policy_cap)
        if not os.access(fs_path, os.R_OK):
            return _base_daily_status("locked", today_str, tz_name=tz_name,
                                      daily_limit=policy_limit, daily_cap_eur=policy_cap)
        con = _open_readonly_sqlite(fs_path)
        if con is None:
            return _base_daily_status("unavailable", today_str, tz_name=tz_name,
                                      daily_limit=policy_limit, daily_cap_eur=policy_cap)
        try:
            con.execute("BEGIN")
            res = _read_daily_from_con(
                con, now_us, today_str=today_str, tz_name=tz_name,
                policy_daily_limit=policy_limit, policy_daily_cap_eur=policy_cap,
            )
            con.execute("ROLLBACK")
            return res
        except sqlite3.Error:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            return _base_daily_status("unavailable", today_str, tz_name=tz_name,
                                      daily_limit=policy_limit, daily_cap_eur=policy_cap)
        finally:
            con.close()

    # Wrapper / Coordinator / Ledger objekty MUSIA explicitne potvrdiť odomknutie.
    if not _is_explicitly_unlocked(target):
        return _base_daily_status("locked", today_str, tz_name=tz_name,
                                  daily_limit=policy_limit, daily_cap_eur=policy_cap)

    store = getattr(target, "store", None)
    if store is not None:
        if _is_explicitly_locked(store):
            return _base_daily_status("locked", today_str, tz_name=tz_name,
                                      daily_limit=policy_limit, daily_cap_eur=policy_cap)
        for attr in ("path", "_path"):
            backing = getattr(store, attr, None)
            if isinstance(backing, (str, os.PathLike)):
                res = read_bettracker_daily_status(
                    backing, now=now_ts, policy_provider=policy_provider, tz_name=tz_name,
                )
                if res["status"] in ("unlocked", "locked"):
                    return res

    for attr in ("path", "_path"):
        backing = getattr(target, attr, None)
        if isinstance(backing, (str, os.PathLike)):
            res = read_bettracker_daily_status(
                backing, now=now_ts, policy_provider=policy_provider, tz_name=tz_name,
            )
            if res["status"] in ("unlocked", "locked"):
                return res

    reader = getattr(target, "read", None)
    if callable(reader):
        try:
            daily = reader("daily", {})
        except Exception as exc:
            status_code = getattr(exc, "status", None)
            code = str(getattr(exc, "code", "") or "").lower()
            st = "locked" if (status_code in (401, 403) or code in ("forbidden", "locked", "unauthorized")) else "unavailable"
            return _base_daily_status(st, today_str, tz_name=tz_name,
                                      daily_limit=policy_limit, daily_cap_eur=policy_cap)
        if isinstance(daily, Mapping):
            return _parse_unlocked_daily_dict(
                daily,
                today_str=today_str,
                tz_name=tz_name,
                policy_daily_limit=policy_limit,
                policy_daily_cap_eur=policy_cap,
            )

    return _base_daily_status("unavailable", today_str, tz_name=tz_name,
                              daily_limit=policy_limit, daily_cap_eur=policy_cap)


def read_bettracker_backup_status(
    bettracker: Any = None,
    *,
    backup_dir: str | os.PathLike[str] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Čisto read-only stav záloh BetTrackera (`MANUAL_BACKUP_VERIFIED` + vek poslednej zálohy).

    Nikdy neoslabuje `Ledger.backed_up(now_us)` a nikdy nevracia celé cesty súborového systému.
    """
    now_ts = time.time() if now is None else float(now)
    now_us = int(round(now_ts * 1_000_000))

    if callable(bettracker):
        try:
            bettracker = bettracker()
        except Exception:
            bettracker = None

    if isinstance(bettracker, Mapping):
        raw_fn = bettracker.get("latest_filename") or bettracker.get("filename")
        age = _exact_int(bettracker.get("age_seconds"))
        verified = bool(bettracker.get("verified"))
        configured = bool(bettracker.get("configured", verified or bool(raw_fn)))
        mode_label = str(
            bettracker.get("mode_label")
            or ("MANUAL_BACKUP_VERIFIED" if verified else ("MANUAL_FACTS_ONLY" if configured else "UNCONFIGURED"))
        )
        return {
            "configured": configured,
            "verified": verified,
            "mode_label": mode_label,
            "verify_status": str(bettracker.get("verify_status") or ("ok" if verified else "not_configured")),
            "age_seconds": age if (age is not None and age >= 0) else None,
            "latest_filename": Path(str(raw_fn)).name if raw_fn else None,
        }

    store = getattr(bettracker, "store", bettracker) if bettracker is not None else None
    bdir = backup_dir if backup_dir is not None else getattr(store, "backup_dir", None)
    active_backup = getattr(store, "_backup", None) if store is not None else None
    db_path = getattr(store, "path", None) if store is not None else None

    if bdir is None and store is None:
        return {
            "configured": False,
            "verified": False,
            "mode_label": "UNCONFIGURED",
            "verify_status": "not_configured",
            "age_seconds": None,
            "latest_filename": None,
        }

    has_ledger_check = store is not None and callable(getattr(store, "backed_up", None))
    if has_ledger_check:
        try:
            ledger_backed_up = bool(store.backed_up(now_us))
        except Exception:
            ledger_backed_up = False
        try:
            from .redesign.bettracker_readiness import backup_metadata
            bmeta = backup_metadata(
                bdir,
                now_us=now_us,
                backed_up=ledger_backed_up,
                active_backup=active_backup,
                db_path=db_path,
            )
        except Exception:
            return {
                "configured": bdir is not None,
                "verified": False,
                "mode_label": "MANUAL_FACTS_ONLY",
                "verify_status": "error",
                "age_seconds": None,
                "latest_filename": None,
            }
        effective_verified = bool(ledger_backed_up and bmeta.get("verified"))
        mode_label = "MANUAL_BACKUP_VERIFIED" if effective_verified else "MANUAL_FACTS_ONLY"
        raw_fn = bmeta.get("latest_filename")
        age = _exact_int(bmeta.get("age_seconds"))
        return {
            "configured": bool(bmeta.get("configured")),
            "verified": effective_verified,
            "mode_label": mode_label,
            "verify_status": str(bmeta.get("verify_status") or ("ok" if effective_verified else "unverified")),
            "age_seconds": age if (age is not None and age >= 0) else None,
            "latest_filename": Path(str(raw_fn)).name if raw_fn else None,
        }

    # Bez aktívnej inštancie Ledger: priama read-only inšpekcia adresára záloh
    if bdir is None:
        return {
            "configured": False,
            "verified": False,
            "mode_label": "MANUAL_FACTS_ONLY",
            "verify_status": "not_configured",
            "age_seconds": None,
            "latest_filename": None,
        }
    try:
        from .redesign.bettracker_backup import inspect_backup_readiness
        raw = inspect_backup_readiness(Path(bdir), now_us=now_us, db_path=db_path)
        verified = bool(raw.get("ready") and raw.get("verified"))
        mode_label = str(raw.get("mode_label") or ("MANUAL_BACKUP_VERIFIED" if verified else "MANUAL_FACTS_ONLY"))
        raw_fn = raw.get("latest_filename") or raw.get("latest_verified_backup")
        age = _exact_int(raw.get("age_seconds"))
        return {
            "configured": bool(raw.get("configured", True)),
            "verified": verified,
            "mode_label": mode_label,
            "verify_status": str(raw.get("verify_status") or raw.get("status") or "unknown"),
            "age_seconds": age if (age is not None and age >= 0) else None,
            "latest_filename": Path(str(raw_fn)).name if raw_fn else None,
        }
    except Exception:
        return {
            "configured": True,
            "verified": False,
            "mode_label": "MANUAL_FACTS_ONLY",
            "verify_status": "error",
            "age_seconds": None,
            "latest_filename": None,
        }


# ------------------------------------------------------------------ Digest collectors


def _quote_counts_by_book(ops: Mapping[str, Any]) -> dict[str, dict[str, int]]:
    """Max pokrytie na stávkovku cez prekrývajúce sa zdroje (zhodne s hub.bandwidth_view)."""
    out: dict[str, dict[str, int]] = {}
    modes = ops.get("modes") if isinstance(ops.get("modes"), Mapping) else {}
    for row in modes.values():
        if not isinstance(row, Mapping) or not row.get("source"):
            continue
        bk = str(row.get("bookmaker") or "").strip()
        if not bk:
            continue
        cur = out.setdefault(bk, {"selections": 0, "markets": 0, "fixtures": 0})
        for field in ("selections", "markets", "fixtures"):
            val = _exact_int(row.get(field))
            if val is not None and val > cur[field]:
                cur[field] = val

    per_src = (ops.get("ingestion") or {}).get("per_source") if isinstance(ops.get("ingestion"), Mapping) else {}
    if isinstance(per_src, Mapping):
        for row in per_src.values():
            if not isinstance(row, Mapping):
                continue
            bk = str(row.get("bookmaker") or "").strip()
            if not bk:
                continue
            cur = out.setdefault(bk, {"selections": 0, "markets": 0, "fixtures": 0})
            for field in ("selections", "markets", "fixtures"):
                val = _exact_int(row.get(field))
                if val is not None and val > cur[field]:
                    cur[field] = val
    return out


def collect_bookmaker_health(hub: Any, *, ops: Mapping[str, Any] | None = None, now: float | None = None) -> dict[str, Any]:
    """Pasívny prehľad zdravia povolených stávkoviek (dynamické X/Y) a počtov kurzov."""
    if ops is None and hub is not None and callable(getattr(hub, "ops_view", None)):
        try:
            ops = hub.ops_view(now)
        except Exception:
            ops = {}
    ops = ops if isinstance(ops, Mapping) else {}
    quotes = _quote_counts_by_book(ops)

    book_rows: list[dict[str, Any]] = []
    states = ops.get("bookmaker_states") if isinstance(ops.get("bookmaker_states"), Mapping) else {}
    if states:
        for key, st in sorted(states.items()):
            if not isinstance(st, Mapping) or st.get("enabled") is not True:
                continue
            bk = str(st.get("bookmaker") or key)
            state = str(st.get("state") or "unavailable")
            q = quotes.get(bk, {"selections": 0, "markets": 0, "fixtures": 0})
            book_rows.append({
                "key": str(key),
                "bookmaker": bk,
                "state": state,
                "healthy": state == "healthy",
                "access_state": st.get("access_state"),
                "selections": q["selections"],
                "markets": q["markets"],
                "fixtures": q["fixtures"],
            })
    else:
        books_payload = None
        if hub is not None and callable(getattr(hub, "books", None)):
            try:
                books_payload = hub.books()
            except Exception:
                books_payload = None
        raw_books = books_payload.get("books") if isinstance(books_payload, Mapping) else None
        if isinstance(raw_books, list) and raw_books:
            for row in raw_books:
                if not isinstance(row, Mapping):
                    continue
                if row.get("enabled") is False:
                    continue
                bk = str(row.get("bookmaker") or row.get("name") or "")
                if not bk:
                    continue
                state = str(row.get("state") or "unavailable")
                healthy = bool(row.get("usable")) or state == "ok"
                q = quotes.get(bk, {"selections": 0, "markets": 0, "fixtures": _exact_int(row.get("fixtures")) or 0})
                book_rows.append({
                    "key": str(row.get("key") or bk.lower()),
                    "bookmaker": bk,
                    "state": "healthy" if healthy else state,
                    "healthy": healthy,
                    "access_state": None,
                    "selections": q["selections"],
                    "markets": q["markets"],
                    "fixtures": q["fixtures"],
                })
        else:
            # Čisto z `ops["modes"]` ak hub nie je odovzdaný
            modes = ops.get("modes") if isinstance(ops.get("modes"), Mapping) else {}
            seen_bks: dict[str, bool] = {}
            for row in modes.values():
                if not isinstance(row, Mapping):
                    continue
                bk = str(row.get("bookmaker") or "").strip()
                if not bk:
                    continue
                seen_bks[bk] = seen_bks.get(bk, False) or bool(row.get("ingesting") or row.get("usable"))
            for bk in sorted(seen_bks):
                q = quotes.get(bk, {"selections": 0, "markets": 0, "fixtures": 0})
                healthy = seen_bks[bk]
                book_rows.append({
                    "key": bk.lower(),
                    "bookmaker": bk,
                    "state": "healthy" if healthy else "unavailable",
                    "healthy": healthy,
                    "access_state": None,
                    "selections": q["selections"],
                    "markets": q["markets"],
                    "fixtures": q["fixtures"],
                })

    book_rows.sort(key=lambda r: r["bookmaker"])
    healthy_count = sum(1 for r in book_rows if r["healthy"])
    total_count = len(book_rows)
    return {
        "healthy_count": healthy_count,
        "total_count": total_count,
        "total_selections": sum(r["selections"] for r in book_rows),
        "total_markets": sum(r["markets"] for r in book_rows),
        "total_fixtures": sum(r["fixtures"] for r in book_rows),
        "bookmakers": book_rows,
        "degraded": [r for r in book_rows if not r["healthy"]],
    }


def collect_gateway_health(ops: Mapping[str, Any] | None) -> dict[str, Any]:
    """Extrahuje stav Gateway (dostupnosť, BrokenPipe počítadlo, RSS, reštarty) z `ops_view`."""
    ops = ops if isinstance(ops, Mapping) else {}
    reachable: bool | None = None
    broken_pipe: int | None = None
    bp_total = 0
    bp_seen = False

    ops_rows = ops.get("ops") if isinstance(ops.get("ops"), list) else []
    for row in ops_rows:
        if not isinstance(row, Mapping):
            continue
        summ = row.get("summary") if isinstance(row.get("summary"), Mapping) else {}
        is_gw = (
            summ.get("schema") == "surebet-collector-status/1"
            or summ.get("role") == "cdp-gateway"
            or str(row.get("name") or "").lower() == "gateway"
        )
        if not is_gw:
            continue
        r_flag = row.get("reachable")
        if isinstance(r_flag, bool):
            reachable = r_flag if reachable is None else (reachable and r_flag)
        bp = _exact_int(summ.get("broken_pipe"))
        if bp is None:
            raw = summ.get("raw") if isinstance(summ.get("raw"), Mapping) else {}
            bp = _exact_int(raw.get("broken_pipe"))
            if bp is None:
                bp = _exact_int(raw.get("refresh_disconnects"))
        if bp is not None and bp >= 0:
            bp_total += bp
            bp_seen = True
    if bp_seen:
        broken_pipe = bp_total

    rss_mb: float | None = None
    rss_source: str | None = None
    memory_mb: float | None = None
    restarts: int | None = None
    unit_active: str | None = None
    alerts_count = 0

    host_wrap = ops.get("host") if isinstance(ops.get("host"), Mapping) else {}
    host_body = host_wrap.get("host") if isinstance(host_wrap.get("host"), Mapping) else None
    if host_body is not None:
        alerts = host_body.get("alerts")
        if isinstance(alerts, list):
            alerts_count = len(alerts)
        units = host_body.get("units") if isinstance(host_body.get("units"), Mapping) else {}
        gw_unit = units.get("surebet-server-gateway.service")
        if isinstance(gw_unit, Mapping):
            unit_active = str(gw_unit.get("active") or "") or None
            restarts = _exact_int(gw_unit.get("restarts"))
            memory_mb = _finite_float(gw_unit.get("memory_mb"))
        mem_block = host_body.get("memory") if isinstance(host_body.get("memory"), Mapping) else {}
        procs = mem_block.get("processes") if isinstance(mem_block.get("processes"), list) else []
        proc_rss = [
            float(p["rss_mb"])
            for p in procs
            if isinstance(p, Mapping)
            and p.get("unit") == "surebet-server-gateway.service"
            and _finite_float(p.get("rss_mb")) is not None
        ]
        if proc_rss:
            rss_mb = round(sum(proc_rss), 1)
            rss_source = "proc_rss_mb"

    if memory_mb is None or unit_active is None:
        q = ops.get("quality") if isinstance(ops.get("quality"), Mapping) else {}
        res = q.get("resources") if isinstance(q.get("resources"), Mapping) else {}
        q_units = res.get("units") if isinstance(res.get("units"), list) else []
        for u in q_units:
            if not isinstance(u, Mapping):
                continue
            if u.get("name") == "surebet-server-gateway.service" or u.get("label") == "gateway":
                if unit_active is None and u.get("active"):
                    unit_active = str(u["active"])
                if restarts is None:
                    restarts = _exact_int(u.get("restarts"))
                if memory_mb is None:
                    memory_mb = _finite_float(u.get("memory_mb"))
                break

    if rss_mb is None and memory_mb is not None:
        rss_mb = round(memory_mb, 1)
        rss_source = "cgroup_memory_mb"

    return {
        "reachable": reachable,
        "broken_pipe": broken_pipe,
        "rss_mb": rss_mb,
        "rss_source": rss_source,
        "memory_mb": round(memory_mb, 1) if memory_mb is not None else None,
        "restarts": restarts,
        "unit_active": unit_active,
        "host_alerts_count": alerts_count,
    }


def collect_window_opportunities(
    history_path: str | os.PathLike[str] | None,
    *,
    window_start: float,
    window_end: float,
    top_n: int = 3,
) -> dict[str, Any]:
    """Read-only SQLite agregát produkčných PREMATCH príležitostí za okno [window_start, window_end)."""
    empty: dict[str, Any] = {
        "available": False,
        "window_start": float(window_start),
        "window_end": float(window_end),
        "detected": 0,
        "unique": 0,
        "verified": 0,
        "avg_roi_pct": None,
        "avg_roi_n": 0,
        "verified_avg_roi_pct": None,
        "verified_avg_roi_n": 0,
        "top_pairs": [],
    }
    con = _open_readonly_sqlite(history_path)
    if con is None:
        return empty
    try:
        con.execute("BEGIN")
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if "episodes" not in tables:
            con.execute("ROLLBACK")
            return empty
        cols = {r[1] for r in con.execute("PRAGMA table_info(episodes)")}
        if not {"id", "lane", "since", "books", "profit"}.issubset(cols):
            con.execute("ROLLBACK")
            return empty

        ts_expr = "COALESCE(e.detected_at, e.since)" if "detected_at" in cols else "e.since"
        live_pred = " AND (e.live IS NULL OR e.live = 0)" if "live" in cols else ""
        base_where = f"(e.lane = 'A' OR e.lane = 'scanner'){live_pred} AND {ts_expr} >= ? AND {ts_expr} < ?"
        args = (float(window_start), float(window_end))

        unique_expr = "COUNT(DISTINCT e.group_key)" if "group_key" in cols else "COUNT(*)"
        detected, unique_n, roi_n, avg_roi = con.execute(
            f"SELECT COUNT(*), {unique_expr}, COUNT(e.profit), AVG(e.profit) "
            f"FROM episodes e WHERE {base_where}",
            args,
        ).fetchone()

        has_transitions = False
        if "transitions" in tables:
            tcols = {r[1] for r in con.execute("PRAGMA table_info(transitions)")}
            has_transitions = {"episode_id", "reval_status", "reval_profit", "at"}.issubset(tcols)

        verified = 0
        ver_roi_n = 0
        ver_avg_roi = None
        if has_transitions:
            if "was_verified" in cols:
                ver_cond = (
                    "(COALESCE(e.was_verified, 0) = 1 OR EXISTS ("
                    "SELECT 1 FROM transitions t WHERE t.episode_id = e.id AND t.reval_status = 'confirmed'))"
                )
            else:
                ver_cond = (
                    "EXISTS (SELECT 1 FROM transitions t WHERE t.episode_id = e.id AND t.reval_status = 'confirmed')"
                )
            verified = int(con.execute(
                f"SELECT COUNT(*) FROM episodes e WHERE {base_where} AND {ver_cond}",
                args,
            ).fetchone()[0] or 0)

            ranked = (
                "SELECT t.episode_id, t.reval_status, t.reval_profit FROM ("
                "  SELECT t2.episode_id, t2.reval_status, t2.reval_profit, "
                "         ROW_NUMBER() OVER (PARTITION BY t2.episode_id ORDER BY t2.at DESC, t2.id DESC) AS rn "
                "  FROM transitions t2 JOIN episodes e ON e.id = t2.episode_id "
                f"  WHERE {base_where} AND t2.reval_status != 'detected'"
                ") t WHERE t.rn = 1"
            )
            ver_roi_n, ver_avg_roi = con.execute(
                f"SELECT COUNT(reval_profit), AVG(reval_profit) FROM ({ranked}) "
                "WHERE reval_status = 'confirmed'",
                args,
            ).fetchone()
        elif "was_verified" in cols:
            verified = int(con.execute(
                f"SELECT COALESCE(SUM(CASE WHEN COALESCE(e.was_verified, 0) = 1 THEN 1 ELSE 0 END), 0) "
                f"FROM episodes e WHERE {base_where}",
                args,
            ).fetchone()[0] or 0)

        pair_rows = con.execute(
            "SELECT replace(substr(e.books, 2, length(e.books) - 2), '|', ' × ') AS pair, "
            "       COUNT(*) AS episodes, COUNT(e.profit) AS n, AVG(e.profit) AS avg_roi_pct "
            f"FROM episodes e WHERE {base_where} "
            "  AND e.books IS NOT NULL AND e.books != '' AND e.books != '||' "
            "  AND length(e.books) - length(replace(e.books, '|', '')) = 3 "
            "GROUP BY e.books ORDER BY episodes DESC, avg_roi_pct DESC, e.books LIMIT ?",
            (*args, max(1, int(top_n))),
        ).fetchall()
        top_pairs = [
            {
                "pair": str(pair),
                "episodes": int(eps),
                "n": int(n),
                "avg_roi_pct": round(float(avg), 2) if avg is not None else None,
            }
            for pair, eps, n, avg in pair_rows
        ]
        con.execute("ROLLBACK")
        return {
            "available": True,
            "window_start": float(window_start),
            "window_end": float(window_end),
            "detected": int(detected or 0),
            "unique": int(unique_n or 0),
            "verified": int(verified or 0),
            "avg_roi_pct": round(float(avg_roi), 2) if avg_roi is not None else None,
            "avg_roi_n": int(roi_n or 0),
            "verified_avg_roi_pct": round(float(ver_avg_roi), 2) if ver_avg_roi is not None else None,
            "verified_avg_roi_n": int(ver_roi_n or 0),
            "top_pairs": top_pairs,
        }
    except sqlite3.Error:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        return empty
    finally:
        con.close()


# ------------------------------------------------------------------ HTML formatter


def _fmt_int(value: int) -> str:
    return f"{int(value):,}".replace(",", " ")


def _fmt_duration(seconds: float | int | None) -> str:
    if seconds is None:
        return "N/A"
    total = max(0, int(round(float(seconds))))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {mins:02d}m"
    if mins > 0:
        return f"{mins}m"
    return f"{total}s"


def _fmt_signed_eur(amount: float | None) -> str:
    if amount is None:
        return "N/A"
    sign = "+" if amount > 0 else ""
    return f"{sign}{amount:.2f} €"


def _fmt_signed_pct(pct: float | None) -> str:
    if pct is None:
        return "N/A"
    sign = "+" if pct > 0 else ""
    return f"{sign}{pct:.2f} %"


def format_digest(snapshot: Mapping[str, Any], *, slot: str = "morning") -> str:
    """Sformátuje stručný, čitateľný HTML prehľad v slovenčine bez akýchkoľvek tajomstiev."""
    e = html.escape
    tz_name = str(snapshot.get("timezone") or DEFAULT_TIMEZONE)
    tz = ZoneInfo(tz_name)
    now_ts = float(snapshot.get("generated_at") or time.time())
    now_dt = datetime.fromtimestamp(now_ts, tz)
    win_start = _finite_float(snapshot.get("window_start"))
    win_end = _finite_float(snapshot.get("window_end")) or now_ts

    icon = "☀️" if slot == "morning" else "🌙"
    title = "Ranný prehľad Inspectora" if slot == "morning" else "Večerný prehľad Inspectora"
    header = f"{icon} <b>{title}</b> · {now_dt.strftime('%d. %m. %Y %H:%M %Z')}"

    lines = [header]
    if win_start is not None and win_end > win_start:
        start_hm = datetime.fromtimestamp(win_start, tz).strftime("%H:%M")
        end_hm = datetime.fromtimestamp(win_end, tz).strftime("%H:%M")
        lines.append(f"<i>Okno: posledných {_fmt_duration(win_end - win_start)} ({start_hm} → {end_hm})</i>")
    lines.append("")

    # 1. Bookmakers & quotes
    bm = snapshot.get("bookmakers") if isinstance(snapshot.get("bookmakers"), Mapping) else {}
    h_cnt = int(bm.get("healthy_count") or 0)
    t_cnt = int(bm.get("total_count") or 0)
    tot_sel = int(bm.get("total_selections") or 0)
    tot_fix = int(bm.get("total_fixtures") or 0)
    lines.append(
        f"📡 <b>Stávkovky:</b> {h_cnt}/{t_cnt} zdravých · "
        f"{_fmt_int(tot_sel)} kurzov ({_fmt_int(tot_fix)} zápasov)"
    )
    degraded = bm.get("degraded") if isinstance(bm.get("degraded"), list) else []
    if degraded:
        deg_bits = []
        for row in degraded[:7]:
            if not isinstance(row, Mapping):
                continue
            st = str(row.get("state") or "unavailable")
            acc = row.get("access_state")
            label = f"{st}/{acc}" if acc and acc != st else st
            deg_bits.append(f"{e(str(row.get('bookmaker') or '?'))} ({e(label)})")
        if deg_bits:
            lines.append("• Problémové: " + ", ".join(deg_bits))
    all_bms = bm.get("bookmakers") if isinstance(bm.get("bookmakers"), list) else []
    quote_bits = [
        f"{e(str(row.get('bookmaker') or '?'))} {_fmt_int(int(row.get('selections') or 0))}"
        for row in all_bms[:10]
        if isinstance(row, Mapping) and row.get("healthy")
    ]
    if quote_bits:
        lines.append("• " + " · ".join(quote_bits))
    lines.append("")

    # 2. Gateway BrokenPipe / RSS + BetTracker backup verification
    gw = snapshot.get("gateway") if isinstance(snapshot.get("gateway"), Mapping) else {}
    bk = snapshot.get("backup") if isinstance(snapshot.get("backup"), Mapping) else {}
    gw_reach = gw.get("reachable")
    gw_state_txt = "OK" if gw_reach is True else ("nedostupná" if gw_reach is False else "N/A")
    bp_val = gw.get("broken_pipe")
    bp_txt = str(bp_val) if isinstance(bp_val, int) and not isinstance(bp_val, bool) else "N/A"
    rss_val = _finite_float(gw.get("rss_mb"))
    rss_txt = f"{rss_val:.1f} MB" if rss_val is not None else "N/A"
    restarts_val = _exact_int(gw.get("restarts"))
    restarts_bit = f" · Reštarty: {restarts_val}" if (restarts_val is not None and restarts_val > 0) else ""

    lines.append("🖥️ <b>Gateway &amp; Zálohy:</b>")
    lines.append(f"• Gateway: {e(gw_state_txt)} · BrokenPipe: {e(bp_txt)} · RSS: {e(rss_txt)}{restarts_bit}")

    mode_label = str(bk.get("mode_label") or "UNCONFIGURED")
    bk_verified = bool(bk.get("verified"))
    bk_age = _exact_int(bk.get("age_seconds"))
    bk_vstat = str(bk.get("verify_status") or "not_configured")
    if bk_verified:
        age_part = f" (vek: {_fmt_duration(bk_age)})" if bk_age is not None else ""
        lines.append(f"• BetTracker záloha: ✅ <code>{e(mode_label)}</code>{age_part}")
    elif not bk.get("configured"):
        lines.append(f"• BetTracker záloha: ⚠️ <code>{e(mode_label)}</code> (zálohy nenastavené)")
    else:
        detail = f"stav: {e(bk_vstat)}"
        if bk_age is not None:
            detail += f", vek: {_fmt_duration(bk_age)}"
        lines.append(f"• BetTracker záloha: ⚠️ <code>{e(mode_label)}</code> ({detail})")
    lines.append("")

    # 3. Opportunities in last window
    opps = snapshot.get("opportunities") if isinstance(snapshot.get("opportunities"), Mapping) else {}
    lines.append("📊 <b>Príležitosti (okno):</b>")
    if not opps.get("available"):
        lines.append("• História príležitostí nedostupná")
    else:
        det = int(opps.get("detected") or 0)
        uniq = int(opps.get("unique") or 0)
        ver = int(opps.get("verified") or 0)
        lines.append(f"• Detekované: <b>{_fmt_int(det)}</b> ({_fmt_int(uniq)} unikátnych) · Overené: <b>{_fmt_int(ver)}</b>")
        avg_roi = _finite_float(opps.get("avg_roi_pct"))
        avg_n = int(opps.get("avg_roi_n") or 0)
        ver_roi = _finite_float(opps.get("verified_avg_roi_pct"))
        ver_n = int(opps.get("verified_avg_roi_n") or 0)
        roi_line = f"• Priem. ROI: <b>{_fmt_signed_pct(avg_roi)}</b> (n={avg_n})"
        if ver_n > 0 and ver_roi is not None:
            roi_line += f" · Overené ROI: <b>{_fmt_signed_pct(ver_roi)}</b> (n={ver_n})"
        lines.append(roi_line)
        top_pairs = opps.get("top_pairs") if isinstance(opps.get("top_pairs"), list) else []
        if top_pairs:
            lines.append("• Top páry:")
            for idx, pair_row in enumerate(top_pairs[:3], 1):
                if not isinstance(pair_row, Mapping):
                    continue
                pname = e(str(pair_row.get("pair") or "?"))
                peps = int(pair_row.get("episodes") or 0)
                proi = _finite_float(pair_row.get("avg_roi_pct"))
                roi_bit = f" (avg {_fmt_signed_pct(proi)})" if proi is not None else ""
                lines.append(f"  {idx}. {pname}: {peps}×{roi_bit}")
    lines.append("")

    # 4. BetTracker daily P/L & tickets vs daily limit
    bt = snapshot.get("bettracker") if isinstance(snapshot.get("bettracker"), Mapping) else {}
    bt_date = e(str(bt.get("date") or now_dt.date().isoformat()))
    bt_status = str(bt.get("status") or "locked")
    lines.append(f"💼 <b>BetTracker (dnes {bt_date}):</b>")
    if bt_status == "unlocked":
        pnl = _finite_float(bt.get("daily_pnl_eur"))
        turn = _finite_float(bt.get("turnover_eur"))
        cap = _finite_float(bt.get("daily_cap_eur"))
        placed = _exact_int(bt.get("tickets_placed")) or 0
        lim = _exact_int(bt.get("daily_limit"))
        rem = _exact_int(bt.get("daily_remaining"))
        open_t = _exact_int(bt.get("open_tickets"))

        if turn is not None and cap is not None and cap > 0:
            turn_txt = f"<code>{turn:.2f}</code> / <code>{cap:.2f}</code> €"
        elif turn is not None:
            turn_txt = f"<code>{turn:.2f}</code> €"
        else:
            turn_txt = "N/A"
        lines.append(f"• Denné P/L: <b>{_fmt_signed_eur(pnl)}</b> · Obrat: {turn_txt}")

        if lim is not None and lim > 0:
            if bt.get("daily_limit_reached"):
                lim_note = "denný limit dosiahnutý"
            else:
                lim_note = f"zostáva {rem if rem is not None else max(0, lim - placed)}"
            t_line = f"• Tikety dnes: <b>{placed} / {lim}</b> ({lim_note})"
        else:
            t_line = f"• Tikety dnes: <b>{placed}</b>"
        if open_t is not None:
            t_line += f" · Otvorené: {open_t}"
        lines.append(t_line)
    elif bt_status == "unavailable":
        lines.append("• BetTracker nedostupný / nenastavený")
    else:
        lines.append("• 🔒 <b>BetTracker zamknutý</b> (denné P/L a počty tiketov nedostupné)")

    lines.append("")
    lines.append(
        f'<a href="{OPS_URL}">Prevádzka</a> · '
        f'<a href="{ARB_URL}">Arbitráže</a> · '
        f'<a href="{BETTRACKER_URL}">BetTracker</a>'
    )
    text = "\n".join(lines)
    return text[:MAX_MESSAGE_CHARS]


# ------------------------------------------------------------------ Atomic state persistence


def _prune_sent_slots(sent_slots: Mapping[str, Any], now_ts: float, tz_name: str) -> dict[str, dict[str, Any]]:
    cutoff_date = (datetime.fromtimestamp(now_ts, ZoneInfo(tz_name)).date() - timedelta(days=STATE_RETENTION_DAYS)).isoformat()
    out: dict[str, dict[str, Any]] = {}
    for skey, meta in sent_slots.items():
        if not isinstance(skey, str) or not isinstance(meta, Mapping):
            continue
        sdate = str(meta.get("date") or skey.split(":", 1)[0])
        if sdate >= cutoff_date:
            out[skey] = dict(meta)
    return out


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        try:
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


# ------------------------------------------------------------------ Scheduler


class TelegramDigestScheduler:
    """Crash-idempotentný plánovač ranného/večerného prevádzkového prehľadu.

    Nikdy nečíta token ani chat ID; posiela výlučne cez `sender` (`TelegramAlerter` s
    metódou `.send_message(text)` alebo callable v testoch).
    """

    def __init__(
        self,
        *,
        sender: Any,
        hub: Any = None,
        arb: Any = None,
        state_path: str | os.PathLike[str] | None = None,
        config: Mapping[str, Any] | None = None,
        bettracker_reader: Any = None,
        backup_source: Any = None,
        backup_dir: str | os.PathLike[str] | None = None,
        history_path: str | os.PathLike[str] | None = None,
        policy_provider: Callable[[], Mapping[str, Any] | None] | None = None,
        clock: Callable[[], float] = time.time,
        poll_sec: float = DEFAULT_POLL_SEC,
    ) -> None:
        self._sender = sender
        self._hub = hub
        self._arb = arb
        self.state_path = Path(state_path) if state_path is not None else None
        self._bettracker_reader = bettracker_reader
        self._backup_source = backup_source
        self._backup_dir = Path(backup_dir) if backup_dir is not None else None
        self._history_path_override = Path(history_path) if history_path is not None else None
        self._policy_provider = policy_provider
        self._clock = clock
        self._poll_sec = max(1.0, float(poll_sec))

        self._lock = threading.Lock()
        self._config = extract_digest_config(config)
        self._sent_slots: dict[str, dict[str, Any]] = {}
        self._failed_slots: dict[str, float] = {}
        self._inflight_slot: str | None = None
        self._last_digest_at: float | None = None
        self._last_digest_slot: str | None = None
        self._sent_count = 0
        self._failed_count = 0
        self._last_error: str | None = None

        self._stop_ev = threading.Event()
        self._thread: threading.Thread | None = None
        self._load_state()

    def _sender_ready(self) -> bool:
        if self._sender is None:
            return False
        enabled_attr = getattr(self._sender, "enabled", None)
        if isinstance(enabled_attr, bool):
            return enabled_attr
        return callable(getattr(self._sender, "send_message", None)) or callable(self._sender)

    def _send_html(self, text: str) -> tuple[bool, str | None]:
        """Odošle HTML cez existujúci transport bez úniku URL/tokenu do chýb."""
        if not self._sender_ready():
            return False, "sender_disabled"
        try:
            send_fn = getattr(self._sender, "send_message", None)
            if callable(send_fn):
                res = send_fn(text)
            elif callable(self._sender):
                res = self._sender(text)
            else:
                return False, "sender_invalid"
        except Exception as exc:
            err_name = type(exc).__name__
            log.warning("Telegram prehľad zlyhal: %s", err_name)
            return False, err_name

        if isinstance(res, tuple) and len(res) >= 2:
            kind, ok = str(res[0]), bool(res[1])
            return ok, None if ok else (kind or "send_failed")
        ok = bool(res)
        return ok, None if ok else "send_failed"

    def _load_state(self) -> None:
        if self.state_path is None or not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("Telegram digest stav nečitateľný (%s) — pokračujem s prázdnym stavom", type(exc).__name__)
            return
        if not isinstance(raw, dict):
            return
        slots = raw.get("sent_slots")
        if isinstance(slots, dict):
            self._sent_slots = {
                str(k): dict(v) for k, v in slots.items()
                if isinstance(k, str) and isinstance(v, dict)
            }
        self._last_digest_at = _finite_float(raw.get("last_digest_at"))
        lds = raw.get("last_digest_slot")
        self._last_digest_slot = str(lds) if isinstance(lds, str) and lds else None
        sc = _exact_int(raw.get("sent_count"))
        fc = _exact_int(raw.get("failed_count"))
        self._sent_count = sc if (sc is not None and sc >= 0) else len(self._sent_slots)
        self._failed_count = fc if (fc is not None and fc >= 0) else 0

    def _save_state_payload(self, now_ts: float) -> dict[str, Any]:
        self._sent_slots = _prune_sent_slots(self._sent_slots, now_ts, self._config["timezone"])
        return {
            "version": STATE_VERSION,
            "last_digest_at": self._last_digest_at,
            "last_digest_slot": self._last_digest_slot,
            "sent_count": self._sent_count,
            "failed_count": self._failed_count,
            "sent_slots": self._sent_slots,
        }

    def _resolve_history_path(self) -> str | None:
        if self._history_path_override is not None:
            return str(self._history_path_override)
        hist = getattr(self._arb, "history", None) if self._arb is not None else None
        hp = getattr(hist, "path", None) if hist is not None else None
        if not hp or str(hp) == ":memory:":
            return None
        return str(hp)

    def config_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._config)

    def update_config(self, cfg: Mapping[str, Any]) -> dict[str, Any]:
        """Thread-safe aktualizácia konfigurácie bez vymazania už odoslaných slotov."""
        with self._lock:
            updated = extract_digest_config(cfg, base=self._config)
            self._config = updated
            return dict(updated)

    def telemetry_snapshot(self) -> dict[str, Any]:
        """100% pasívny snapshot z pamäte pod zámkom pre `/api/ops` (žiadne I/O, žiadne tajomstvá)."""
        now_ts = float(self._clock())
        with self._lock:
            cfg = dict(self._config)
            next_slot, next_at = next_scheduled_slot(now_ts, cfg, self._sent_slots)
            return {
                "enabled": bool(cfg["digest_enabled"]),
                "schedule": {
                    "morning": cfg["digest_morning_time"],
                    "evening": cfg["digest_evening_time"],
                    "morning_enabled": bool(cfg["digest_morning_enabled"]),
                    "evening_enabled": bool(cfg["digest_evening_enabled"]),
                    "timezone": cfg["timezone"],
                },
                "last_digest_at": self._last_digest_at,
                "last_digest_slot": self._last_digest_slot,
                "next_digest_at": next_at,
                "next_digest_slot": next_slot,
                "sent_count": self._sent_count,
                "failed_count": self._failed_count,
                "last_error": self._last_error,
            }

    def build_snapshot(
        self,
        *,
        now: float | None = None,
        window_start: float | None = None,
    ) -> dict[str, Any]:
        """Čisto read-only zostavenie dátového snapshotu pre všetky sekcie prehľadu."""
        now_ts = float(self._clock()) if now is None else float(now)
        with self._lock:
            cfg = dict(self._config)
            last_at = self._last_digest_at
        tz_name = cfg["timezone"]
        win_start = (
            float(window_start)
            if window_start is not None
            else compute_window_start(now_ts, now_ts, cfg, last_at)
        )

        ops: Mapping[str, Any] = {}
        if self._hub is not None and callable(getattr(self._hub, "ops_view", None)):
            try:
                ops = self._hub.ops_view(now_ts) or {}
            except Exception:
                ops = {}

        bookmakers = collect_bookmaker_health(self._hub, ops=ops, now=now_ts)
        gateway = collect_gateway_health(ops)
        backup = read_bettracker_backup_status(
            self._backup_source, backup_dir=self._backup_dir, now=now_ts,
        )
        opps = collect_window_opportunities(
            self._resolve_history_path(),
            window_start=win_start,
            window_end=now_ts,
        )
        bettracker = read_bettracker_daily_status(
            self._bettracker_reader,
            now=now_ts,
            policy_provider=self._policy_provider,
            tz_name=tz_name,
        )
        return {
            "generated_at": now_ts,
            "timezone": tz_name,
            "window_start": win_start,
            "window_end": now_ts,
            "bookmakers": bookmakers,
            "gateway": gateway,
            "backup": backup,
            "opportunities": opps,
            "bettracker": bettracker,
        }

    def tick(self, now: float | None = None) -> dict[str, Any] | None:
        """Jedno deterministické vyhodnotenie plánu (vhodné aj pre synchrónne offline testy).

        Odošle najviac jeden splatný slot na volanie; pri reštarte/opakovanom volaní
        v tom istom slote vráti `None` bez duplicitného odoslania.
        """
        now_ts = float(self._clock()) if now is None else float(now)
        if not self._sender_ready():
            return None

        with self._lock:
            if self._inflight_slot is not None:
                return None
            cfg = dict(self._config)
            candidates = due_slots(now_ts, cfg, self._sent_slots)
            chosen = None
            for item in candidates:
                skey = item["slot_key"]
                failed_at = self._failed_slots.get(skey)
                if failed_at is not None and (now_ts - failed_at) < FAIL_RETRY_COOLDOWN_SEC:
                    continue
                chosen = item
                break
            if chosen is None:
                return None
            skey = chosen["slot_key"]
            self._inflight_slot = skey
            last_at = self._last_digest_at

        # Zostavenie, odoslanie aj atómový zápis mimo zámku (pasívny /api/ops neblokuje);
        # _inflight_slot ostáva obsadený až po skončení _atomic_write_json, aby súbežný tick()
        # nemohol prepísať novší stav na disku starším os.replace.
        sent_ok = False
        err_code: str | None = None
        snapshot: dict[str, Any] | None = None
        message = ""
        win_start = compute_window_start(now_ts, chosen["scheduled_at"], cfg, last_at)
        try:
            try:
                snapshot = self.build_snapshot(now=now_ts, window_start=win_start)
                message = format_digest(snapshot, slot=chosen["slot"])
                sent_ok, err_code = self._send_html(message)
            except Exception as exc:
                err_code = type(exc).__name__
                log.warning("Telegram digest zlyhal (%s)", err_code)
                sent_ok = False
            persist_payload: dict[str, Any] | None = None
            with self._lock:
                if sent_ok:
                    self._sent_slots[skey] = {
                        "slot": chosen["slot"],
                        "date": chosen["date"],
                        "scheduled_at": chosen["scheduled_at"],
                        "sent_at": now_ts,
                        "window_start": win_start,
                        "window_end": now_ts,
                    }
                    self._failed_slots.pop(skey, None)
                    self._last_digest_at = now_ts
                    self._last_digest_slot = skey
                    self._sent_count += 1
                    self._last_error = None
                    if self.state_path is not None:
                        persist_payload = self._save_state_payload(now_ts)
                else:
                    self._failed_slots[skey] = now_ts
                    self._failed_count += 1
                    self._last_error = err_code or "send_failed"
            if persist_payload is not None and self.state_path is not None:
                try:
                    _atomic_write_json(self.state_path, persist_payload)
                except OSError as exc:
                    log.warning("Telegram digest stav sa nepodarilo zapísať (%s)", type(exc).__name__)
                    with self._lock:
                        self._last_error = f"state_write:{type(exc).__name__}"
        finally:
            with self._lock:
                self._inflight_slot = None

        if not sent_ok:
            return None
        return {
            "slot_key": skey,
            "slot": chosen["slot"],
            "date": chosen["date"],
            "scheduled_at": chosen["scheduled_at"],
            "sent_at": now_ts,
            "window_start": win_start,
            "window_end": now_ts,
            "text": message,
            "snapshot": snapshot,
        }

    def _loop(self) -> None:
        while not self._stop_ev.is_set():
            try:
                self.tick()
            except Exception as exc:
                log.warning("Telegram digest vlákno zlyhalo (%s)", type(exc).__name__)
            self._stop_ev.wait(self._poll_sec)

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_ev.clear()
            self._thread = threading.Thread(
                target=self._loop, daemon=True, name="inspector-tg-digest",
            )
            self._thread.start()

    def stop(self, *, wait: bool = True, timeout: float = 5.0) -> None:
        self._stop_ev.set()
        with self._lock:
            t = self._thread
        if wait and t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=max(0.0, float(timeout)))
        with self._lock:
            if self._thread is t and (t is None or not t.is_alive()):
                self._thread = None


__all__ = [
    "ARB_URL",
    "BETTRACKER_URL",
    "DEFAULT_CATCHUP_WINDOW_SEC",
    "DEFAULT_DIGEST_CONFIG",
    "DEFAULT_EVENING_TIME",
    "DEFAULT_MORNING_TIME",
    "DEFAULT_TIMEZONE",
    "OPS_URL",
    "TelegramDigestScheduler",
    "collect_bookmaker_health",
    "collect_gateway_health",
    "collect_window_opportunities",
    "compute_window_start",
    "due_slots",
    "extract_digest_config",
    "format_digest",
    "next_scheduled_slot",
    "read_bettracker_backup_status",
    "read_bettracker_daily_status",
    "resolve_slot_timestamp",
    "slot_key_for",
    "validate_digest_config",
]
