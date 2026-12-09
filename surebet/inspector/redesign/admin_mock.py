"""Syntetické admin dáta pre preview (mock režim).

Tvary odpovedí zodpovedajú skutočnému Inspectorovi (/api/books, /api/ops,
/api/host, /api/servers, /api/quality/history, /api/bandwidth), hodnoty sú
vymyslené a deterministicky sa vyvíjajú podľa času (šum + pomalý trend).
Nejde o kópie produkčných hodnôt: hostname, cesty, porty aj čísla sú ukážkové.
Tipos je zastavený (0 zápasov), SYNOTtip obmedzený (degraded), Tipsport čerstvý len zľahka.
Rovnaké `now` dáva rovnakú odpoveď (testy).
"""
from __future__ import annotations

import hashlib
import math
import time
from typing import Any, Callable

BOOK_ORDER = ["fortuna", "nike", "tipos", "synottip", "stake", "tipsport"]

# Ukážkové profily jednotlivých stávkoviek (vymyslené hodnoty, nie produkcia).
PROFILES: dict[str, dict[str, Any]] = {
    "fortuna": dict(bookmaker="FortunaSK", source="prematch", mode="prematch", kind="pull",
                    native="prematch", endpoint="http://127.0.0.1:8890", fixtures=2050,
                    markets=148_000, p50=112, p95=215, expired=4.5, obs=9.0, cur=12.5,
                    changes=520, complete=100.0, overdue=6, body_bps=820_000,
                    method="socket-read", transport="native", sports=35),
    "nike": dict(bookmaker="NikeSK", source="prematch", mode="prematch", kind="pull",
                 native="prematch", endpoint="http://127.0.0.1:8892", fixtures=1850,
                 markets=94_000, p50=175, p95=430, expired=17.0, obs=4.6, cur=5.0,
                 changes=860, complete=93.0, overdue=260, body_bps=175_000,
                 method="cdp-network", transport="gateway", sports=29),
    "tipos": dict(bookmaker="Tipos", source="prematch", mode="prematch", kind="pull",
                  native="prematch", endpoint="http://127.0.0.1:8891", fixtures=0,
                  markets=0, p50=None, p95=None, expired=None, obs=None, cur=None,
                  changes=None, complete=None, overdue=None, body_bps=0,
                  method="socket-read", transport="native", sports=0),
    "synottip": dict(bookmaker="Synottip", source="prematch", mode="prematch", kind="pull",
                     native="prematch", endpoint="http://127.0.0.1:8892", fixtures=1980,
                     markets=131_000, p50=None, p95=None, expired=None, obs=None, cur=None,
                     changes=None, complete=None, overdue=None, body_bps=0,
                     method="cdp-network", transport="gateway", sports=31),
    "stake": dict(bookmaker="Stake", source="prematch", mode="prematch", kind="pull",
                  native="prematch", endpoint="http://127.0.0.1:8892", fixtures=980,
                  markets=25_200, p50=38, p95=98, expired=1.2, obs=3.7, cur=5.0,
                  changes=430, complete=99.0, overdue=0, body_bps=610_000,
                  method="cdp-network", transport="gateway", sports=24),
    "tipsport": dict(bookmaker="TipsportSK", source="prematch-cdp", mode="prematch", kind="pull",
                     native="prematch-cdp", endpoint="http://127.0.0.1:8892", fixtures=1760,
                     markets=29_100, p50=470, p95=2300, expired=86.0, obs=0.09, cur=0.13,
                     changes=4, complete=62.0, overdue=None, body_bps=225_000,
                     method="cdp-network", transport="gateway", sports=27),
}

STOPPED = {"tipos", "synottip"}
REASONS: dict[str, list[str]] = {
    "fortuna": [],
    "nike": [],
    "tipos": ["Trvalý STOP: prístup presmerovaný na offline stránku (ukážka)"],
    "synottip": ["Zdroj zastavený: zberač hlási redirect (ukážka)"],
    "stake": [],
    "tipsport": [],
}
EPOCHS = {k: hashlib.sha256(f"mock-epoch:{k}".encode()).hexdigest()[:12] for k in BOOK_ORDER}


def _u(seed: str, bucket: int) -> float:
    """Deterministický šum 0..1 podľa seedu a časového vedra."""
    h = hashlib.sha256(f"{seed}:{bucket}".encode()).digest()
    return int.from_bytes(h[:8], "big") / 2**64


def _wave(t: float, period: float, phase: float) -> float:
    return 0.5 + 0.5 * math.sin(2 * math.pi * t / period + phase)


def _now(params: dict) -> float:
    try:
        v = float(params.get("now"))  # type: ignore[arg-type]
        if math.isfinite(v) and v > 0:
            return v
    except (TypeError, ValueError):
        pass
    return time.time()


def _int_param(params: dict, key: str, default: int) -> int:
    try:
        return int(float(params.get(key)))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _phase(key: str) -> float:
    return sum(ord(c) for c in key) * 0.7


def quality_row(key: str, t: float) -> dict[str, Any]:
    """Jeden riadok histórie kvality v čase t (tvar produkčného /api/quality/history)."""
    p = PROFILES[key]
    base = {"bookmaker": p["bookmaker"], "source": p["source"], "mode": p["mode"],
            "observed_rps": None, "current_rps": None, "p50": None, "p95": None,
            "expired_pct": None, "complete_pct": None, "changes": None, "overdue": None}
    if key in STOPPED:
        return base
    b = int(t // 60)
    w = 0.80 + 0.38 * _wave(t, 3.7 * 3600, _phase(key))
    n = 0.87 + 0.26 * _u(f"q:{key}", b)
    f = w * n
    p50 = max(2, round(p["p50"] * f))
    p95 = max(p50 + 5, round(p["p95"] * (0.82 + 0.36 * _wave(t, 5.1 * 3600, _phase(key) + 1.3))
                             * (0.88 + 0.24 * _u(f"q95:{key}", b))))
    expired = _clamp(p["expired"] * (0.72 + 0.55 * _wave(t, 6.3 * 3600, _phase(key) + 2.1))
                     * (0.85 + 0.3 * _u(f"e:{key}", b)), 0.0, 100.0)
    obs = round(p["obs"] * (0.82 + 0.36 * _u(f"o:{key}", b)) * (0.9 + 0.2 * _wave(t, 2.9 * 3600, _phase(key))), 3)
    cur = round(max(obs, p["cur"] * (0.9 + 0.2 * _u(f"c:{key}", b))), 3)
    changes = int(p["changes"] * (0.72 + 0.55 * _u(f"ch:{key}", b)) * (0.88 + 0.24 * _wave(t, 4.3 * 3600, _phase(key) + 0.5)))
    overdue = None if p["overdue"] is None else int(p["overdue"] * (0.6 + 0.9 * _u(f"ov:{key}", b)) + 2)
    complete = _clamp(p["complete"] + (_u(f"cp:{key}", b) - 0.5) * 3.0, 0.0, 100.0)
    return {**base, "observed_rps": obs, "current_rps": cur, "p50": int(p50), "p95": int(p95),
            "expired_pct": round(expired, 2), "complete_pct": round(complete, 1),
            "changes": float(changes), "overdue": overdue}


def _fixtures_at(key: str, t: float) -> int:
    base = PROFILES[key]["fixtures"]
    if base == 0:
        return 0
    return int(base * (0.97 + 0.05 * _u(f"fx:{key}", int(t // 300))))


def _markets_at(key: str, t: float) -> int:
    fx = _fixtures_at(key, t)
    per = PROFILES[key]["markets"] // max(1, PROFILES[key]["fixtures"])
    return fx * per


def _seq(key: str, t: int) -> int:
    return 1_000_000 + int(_u(f"seq:{key}", t // 60) * 28_000_000) + (t // 60) % 997


def _since(t: float, ago_sec: float) -> str:
    lt = time.localtime(t - ago_sec)
    return time.strftime("%a %Y-%m-%d %H:%M:%S", lt) + " " + (time.tzname[lt.tm_isdst])


def resources_at(t: float) -> dict[str, Any]:
    b = int(t // 60)
    cpu = _clamp(46 + 17 * _wave(t, 2.4 * 3600, 0.4) + (_u("rcpu", b) - 0.5) * 10, 3.0, 97.0)
    mem = 17800 + 1400 * _wave(t, 5.5 * 3600, 1.1) + _u("rmem", b) * 500
    return {"cpu_pct": round(cpu, 1), "memory_mb": round(mem, 1)}


def _books(params: dict) -> dict[str, Any]:
    now = _now(params)
    b60 = int(now // 60)
    books = []
    for key in BOOK_ORDER:
        p = PROFILES[key]
        fx = _fixtures_at(key, now)
        mk = _markets_at(key, now)
        usable = key not in STOPPED
        state = "ok" if usable else ("stopped" if key == "tipos" else "degraded")
        reasons = REASONS[key]
        offering = {"state": "incomplete",
                    "declared": {"sports": p["sports"], "fixtures": fx, "markets": mk},
                    "pending": {"fixtures": 0 if usable else fx}, "gaps": []}
        if key == "fortuna":
            offering["gaps"] = ["LIVE zápasy sa nezbierajú (ukážka)"]
        coverage = ({} if fx == 0 else
                    {"fixtures": fx, "multi_stream": 0, "prematch": fx, "markets": mk,
                     "markets_excluded": 0, "markets_from_other_streams": 0})
        if key == "synottip":
            coverage = {"fixtures": fx, "multi_stream": 0, "excluded_fixtures": fx}
        books.append({
            "bookmaker": p["bookmaker"], "key": key, "family": p["bookmaker"].rstrip("SK"),
            "family_info": {"family": p["bookmaker"].rstrip("SK"), "claims": {"registry": p["bookmaker"]},
                            "problem": None, "declared": {}, "declared_mismatch": []},
            "site": key, "enabled": True, "state": state,
            "sources": [{
                "source": p["source"], "kind": p["kind"], "server": None, "instance": None,
                "native": p["native"], "usable": usable, "available": usable,
                "state": "ok" if usable else "unusable", "reasons": reasons, "priority": 0,
                "age": round(_u(f"age:{key}", b60) * 0.9, 3), "fixtures": fx,
                "live": 0, "prematch": fx, "epoch": EPOCHS[key], "seq": _seq(key, b60),
                "endpoint": p["endpoint"], "reachable": usable or key == "synottip",
                "listed": True, "offering": offering,
            }],
            "endpoint": p["endpoint"], "endpoint_error": None, "fixtures": fx,
            "usable": usable, "coverage": coverage, "offering": {"state": "not_verified"},
            "feed": {"epoch": EPOCHS[key], "seq": _seq(key, b60)}, "name": p["bookmaker"],
        })
    endpoints = [
        {"url": "http://127.0.0.1:8890", "origin": "--export", "reachable": True, "error": None,
         "last_ok": now - 1.2, "sources": ["FortunaSK/prematch"], "mirrored": []},
        {"url": "http://127.0.0.1:8891", "origin": "--export", "reachable": True, "error": None,
         "last_ok": now - 1.6, "sources": ["Tipos/prematch"], "mirrored": []},
        {"url": "http://127.0.0.1:8892", "origin": "--export", "reachable": True, "error": None,
         "last_ok": now - 0.8, "sources": ["NikeSK/prematch", "Stake/prematch", "TipsportSK/prematch-cdp"],
         "mirrored": []},
        {"url": "http://127.0.0.1:8893", "origin": "--export", "reachable": False,
         "error": "ConnectionError (ukážka): pripojenie odmietnuté", "last_ok": None,
         "sources": [], "mirrored": []},
    ]
    return {"now": now, "books": books, "endpoints": endpoints, "configured": list(BOOK_ORDER),
            "history_dir": "mock/history", "ingest": True}


DOXXBET_ROW = {"bookmaker": "DOXXbet", "source": "doxxbet", "mode": "unknown", "observed_rps": None,
               "current_rps": None, "p50": None, "p95": None, "expired_pct": None,
               "complete_pct": None, "changes": None, "overdue": None}


def _quality(params: dict) -> dict[str, Any]:
    now = _now(params)
    minutes = _int_param(params, "minutes", 60)
    minutes = max(5, min(minutes, 1440))
    step = 60 if minutes <= 30 else (180 if minutes <= 360 else 300)
    count = int(minutes * 60 / step) + 1
    start = int(now) - minutes * 60
    points = []
    for i in range(count):
        t = float(start + i * step)
        rows = [quality_row(k, t) for k in BOOK_ORDER] + [dict(DOXXBET_ROW)]
        points.append({"at": t, "rows": rows, "resources": resources_at(t)})
    return {"started_at": int(now - 7 * 86400), "points": points, "sample_sec": 60,
            "step_sec": step, "samples": count, "expected": count}


def _rich_row(key: str, now: float) -> dict[str, Any]:
    p = PROFILES[key]
    r = quality_row(key, now)
    fx = _fixtures_at(key, now)
    mk = _markets_at(key, now)
    sel = mk * 2 + fx * 11
    stopped = key in STOPPED
    expired_n = 0 if r["expired_pct"] is None else int(mk * r["expired_pct"] / 100)
    fresh = {"p50": r["p50"], "p90": None if r["p95"] is None else int(r["p95"] * 0.82),
             "p95": r["p95"], "p99": None if r["p95"] is None else int(r["p95"] * 1.4),
             "max": None if r["p95"] is None else float(int(r["p95"] * 1.6)),
             "fresh": mk - expired_n, "expired": expired_n, "unknown": 0,
             "fresh_pct": None if r["expired_pct"] is None else round(100 - r["expired_pct"], 2),
             "expired_pct": r["expired_pct"],
             "bands": {"age_lt_30": int(mk * 0.05), "age_lt_120": int(mk * 0.5),
                       "age_lt_600": int(mk * 0.42), "age_gte_600": expired_n}}
    return {
        "bookmaker": p["bookmaker"], "source": p["source"], "mode": p["mode"],
        "state": "blocked" if stopped else "ok", "stale": stopped,
        "reason": (REASONS[key][0] if stopped else None),
        "coverage": {"received": fx, "complete": fx, "partial": 0, "unknown": 0,
                     "sports": p["sports"], "competitions": fx // 5, "markets": mk,
                     "selections": sel, "discovered": fx, "first_pending": 0,
                     "refresh_pending": None, "overdue": r["overdue"] or 0,
                     "overdue_unit": "fixtures", "discovery_complete": not stopped,
                     "discovery_done": fx // 5, "discovery_total": fx // 5,
                     "catalogue_at": None, "cycle_at": None, "complete_pct": r["complete_pct"]},
        "freshness": {"fixture": fresh, "market": fresh, "selection": fresh},
        "rate": None if stopped else {"observed_rps": r["observed_rps"], "current_rps": r["current_rps"],
                                      "success_rate": 0.999, "error_rate": 0.001},
        "throughput": {k: {"price": r["changes"] or 0.0, "unchanged": (r["changes"] or 0) * 70.0,
                            "event_new": 0.0, "market_new": 12.0, "selection_new": 30.0,
                            "market_removed": 900.0, "market_suspended": 0.0,
                            "selection_removed": 2600.0, "selection_suspended": 0.0,
                            "refreshed": 480.0, "confirmed_selections": (r["changes"] or 0) * 160.0}
                       for k in ("1", "5", "60")},
        "efficiency": None,
    }


def _rate_entry(key: str, now: float) -> dict[str, Any]:
    p = PROFILES[key]
    r = quality_row(key, now)
    stopped = key in STOPPED
    return {
        "mode": "passive" if key == "synottip" else "adaptive",
        "observed_at": now - 24, "age": 24.0, "stale": False,
        "initial_rps": 1.0 if stopped else round((p["cur"] or 1.0) * 0.8, 3),
        "current_rps": r["current_rps"], "adaptive_ceiling_rps": r["current_rps"],
        "hard_max_rps": 20.0, "observed_rps": r["observed_rps"],
        "utilization": 0.0 if stopped else 0.7,
        "success_rate": 0.0 if stopped else 0.999,
        "error_rate": 1.0 if stopped else 0.001,
        "latency_ms": {"p50": None if stopped else 175.0, "p95": None if stopped else 175.0},
        "request_latency_ms": {"p50": None if stopped else 175.0, "p95": None if stopped else 175.0,
                               "count": 0 if stopped else 2600},
        "queue_wait_ms": {"p50": None if stopped else 500.0, "p95": None if stopped else 750.0,
                          "count": 0 if stopped else 2600},
        "allocation": {"discovery": 1 if stopped else 39, "refresh": 0 if stopped else 2560},
        "workload": {"pending": 0, "overdue": r["overdue"] or 0,
                     "demand": 0 if stopped else 2600, "requests": 1 if stopped else 2600,
                     "demand_ratio": 0.0 if stopped else 1.0},
        "backoff_until": None,
        "last_adjustment": {"at": now - 3600, "from": 1.0, "to": r["current_rps"],
                            "ceiling": r["current_rps"], "reason": "ukážka"},
        "adjustments": [], "sample_count": 0 if stopped else 2600, "sample_sec": 290.0,
        "bookmaker": p["bookmaker"], "producer": key, "transport": p["transport"],
        "path": "prematch.http" if p["transport"] == "native" else None, "source": p["source"],
    }


def _collector_state(key: str, now: float) -> dict[str, Any]:
    p = PROFILES[key]
    r = quality_row(key, now)
    return {"site": key, "tab": "automat", "born": 1400 + int(_u(f"born:{key}", 3) * 2000),
            "collect": key not in STOPPED, "rps": r["current_rps"], "hidden": False,
            "leader": True, "lock_other_age": -1,
            "adaptive_rate": {"sample_count": 1200, "sample_sec": 290.0,
                              "observed_rps": r["observed_rps"], "utilization": 0.8,
                              "success_rate": 1.0 if key not in STOPPED else 0.0, "error_rate": 0.0,
                              "latency_ms": {"p50": 25, "p95": 50},
                              "request_latency_ms": {"p50": 25, "p95": 50, "count": 1200},
                              "queue_wait_ms": {"p50": 0, "p95": 25, "count": 1200}}}


def _ops(params: dict) -> dict[str, Any]:
    now = _now(params)
    b60 = int(now // 60)
    uploads = 24_000 + int(_u("up", b60) * 3000)
    items = uploads * 2 + 17_000
    sites: dict[str, Any] = {}
    for key in ["nike", "stake", "synottip", "tipsport"]:
        p = PROFILES[key]
        stopped = key in STOPPED
        sites[key] = {"bookmaker": p["bookmaker"],
                      "state": "disabled" if stopped else "enabled",
                      "reason": REASONS[key][0] if stopped else None,
                      "since": None if not stopped else now - 3600,
                      "by": None, "generation": 11 if not stopped else 4,
                      "lifecycle": None, "disabled_contacts": 0 if not stopped else 3,
                      "disabled_contact_at": now - 3600 if stopped else None,
                      "collector_state": _collector_state(key, now)}
    gateway_summary = {
        "schema": "surebet-collector-status/1", "role": "cdp-gateway", "at": now - 3,
        "started_at": now - 21_600,
        "automats": {"prematch": {"last_contact_at": now - 3, "last_upload_at": now - 3,
                                  "uploads": uploads, "items": items,
                                  "heartbeat": None, "version": None}},
        "sites": sites, "aux": {}, "telemetry": {}, "unrouted": [],
    }
    collectors: list[dict[str, Any]] = [
        {"name": "gateway", "url": "http://127.0.0.1:8892/api/status", "automat": "prematch",
         "reachable": True, "error": None, "last_ok": now - 3, "role": "cdp-gateway",
         "last_contact_at": now - 3, "last_upload_at": now - 3, "uploads": uploads,
         "items": items, "heartbeat": {}, "version": None},
    ]
    for key in ["nike", "stake", "synottip", "tipsport"]:
        p = PROFILES[key]
        fx = _fixtures_at(key, now)
        mk = _markets_at(key, now)
        stopped = key in STOPPED
        collectors.append({
            "name": "gateway", "url": "http://127.0.0.1:8892/api/status", "site": key,
            "bookmaker": p["bookmaker"], "state": "disabled" if stopped else "enabled",
            "reason": REASONS[key][0] if stopped else None,
            "since": None if not stopped else now - 3600,
            "accepted": None if stopped else 15_000 + int(_u(f"acc:{key}", b60) * 4000),
            "rejected": {} if not stopped else {"blocked": 1},
            "last_accept_at": None if stopped else now - 4,
            "collector_state": _collector_state(key, now), "lifecycle": None,
            "collector_state_at": now - 4, "package": {},
            "source": {"name": p["source"], "usable": not stopped,
                       "state": "unusable" if stopped else "ok",
                       "reasons": REASONS[key], "age": round(_u(f"age:{key}", b60), 3),
                       "fixtures": fx, "markets": mk, "selections": mk * 2},
            "reachable": True, "error": None, "last_ok": now - 3,
        })
    collectors.append({"name": "fortuna", "url": "http://127.0.0.1:8890/api/status",
                       "reachable": True, "error": None, "last_ok": now - 5, "role": "native",
                       "last_contact_at": now - 5, "last_upload_at": now - 5,
                       "uploads": 9000, "items": 210_000, "heartbeat": {}, "version": None})
    collectors.append({"name": "tipos", "url": "http://127.0.0.1:8891/api/status",
                       "reachable": True, "error": None, "last_ok": now - 6, "role": "native",
                       "last_contact_at": now - 6, "last_upload_at": None,
                       "uploads": 0, "items": 0, "heartbeat": {}, "version": None})

    modes: dict[str, Any] = {}
    per_source: dict[str, Any] = {}
    for key in BOOK_ORDER:
        p = PROFILES[key]
        fx = _fixtures_at(key, now)
        mk = _markets_at(key, now)
        sel = mk * 2 + fx * 11
        r = quality_row(key, now)
        usable = key not in STOPPED
        expired_n = mk if r["expired_pct"] is None and key == "synottip" else (
            0 if not mk else int(mk * (r["expired_pct"] or 0) / 100))
        freshness = {"age_lt_30": int((mk - expired_n) * 0.08), "age_lt_120": int((mk - expired_n) * 0.52),
                     "age_lt_600": int((mk - expired_n) * 0.40), "age_gte_600": expired_n,
                     "expired": expired_n, "unknown": 0}
        modes[f"{p['bookmaker']}/{p['source']}"] = {
            "bookmaker": p["bookmaker"], "source": p["source"], "mode": "prematch",
            "usable": usable, "available": usable,
            "state": "ok" if usable else "unusable", "reasons": REASONS[key],
            "age": round(_u(f"age:{key}", b60), 3), "fixtures": fx, "prematch": fx, "live": 0,
            "markets": mk, "selections": sel, "odds_freshness": freshness,
            "ingesting": usable, "eligible": int(fx * 0.7) if usable else 0,
            "last_batch": now - 2,
        }
        modes[f"{p['bookmaker']}/live"] = {"bookmaker": p["bookmaker"], "mode": "live",
                                           "ingesting": False}
        per_source[f"{p['bookmaker']}/{p['source']}"] = {
            "bookmaker": p["bookmaker"], "source": p["source"], "last_batch": now - 2,
            "fixtures": fx, "markets": mk, "selections": sel,
            "sports": ["soccer", "tennis", "icehockey", "basketball"] if fx else [],
            "rejected_batches": 0, "rejected_fixtures": 0, "rejected_markets": 0,
        }

    host_now = _host({"now": now})
    ops_list = [
        {"name": "gateway", "url": "http://127.0.0.1:8892/api/status", "reachable": True,
         "error": None, "last_ok": now - 3, "last_fetch_at": now - 3, "summary": gateway_summary},
        {"name": "fortuna", "url": "http://127.0.0.1:8890/api/status", "reachable": True,
         "error": None, "last_ok": now - 5, "last_fetch_at": now - 5,
         "summary": {"schema": "surebet-collector-status/1", "rates": [_rate_entry("fortuna", now)]}},
        {"name": "tipos", "url": "http://127.0.0.1:8891/api/status", "reachable": True,
         "error": None, "last_ok": now - 6, "last_fetch_at": now - 6,
         "summary": {"schema": "surebet-collector-status/1", "rates": [_rate_entry("tipos", now)],
                     "access": {"state": "blocked", "reason": REASONS["tipos"][0]}}},
    ]
    rates = {"now": now, "entries": [_rate_entry(k, now) for k in BOOK_ORDER], "truncated": 0,
             "freshness": {"stale_after": 120.0, "total": 6, "fresh": 5, "stale": 0, "unknown": 1,
                           "buckets": [{"lt": 30.0, "n": 3}, {"lt": 120.0, "n": 2},
                                       {"lt": 600.0, "n": 0}, {"gte": 600.0, "n": 0}]}}
    return {
        "now": now, "ops": ops_list,
        "host": {"configured": True, "path": "mock/monitor/status.json",
                 "host": host_now["host"], "error": None},
        "collectors": collectors,
        "bookmaker_states": {
            "fortuna": {"bookmaker": "FortunaSK", "enabled": True, "state": "healthy", "access_state": None},
            "nike": {"bookmaker": "NikeSK", "enabled": True, "state": "healthy", "access_state": None},
            "stake": {"bookmaker": "Stake", "enabled": True, "state": "healthy", "access_state": None},
            "synottip": {"bookmaker": "Synottip", "enabled": True, "state": "blocked", "access_state": "denied"},
            "tipos": {"bookmaker": "Tipos", "enabled": True, "state": "blocked", "access_state": "denied"},
            "tipsport": {"bookmaker": "TipsportSK", "enabled": True, "state": "healthy", "access_state": None},
        },
        "bookmakers": [PROFILES[k]["bookmaker"] for k in BOOK_ORDER],
        "modes": modes, "conflicts": [],
        "ingestion": {"now": now, "per_source": per_source},
        "rates": rates,
        "quality": {"at": now, "rows": [_rich_row(k, now) for k in BOOK_ORDER],
                    "resources": resources_at(now)},
    }


def _unit(active: str, sub: str, now: float, ago: float, seed: str,
          restarts: int = 0, mem: float = 120.0, cpu: float = 5.0) -> dict[str, Any]:
    b = int(now // 60)
    mem_now = round(mem * (0.85 + 0.3 * _u(f"mem:{seed}", b)), 1)
    return {"active": active, "sub": sub,
            "main_pid": 20_000 + int(_u(f"pid:{seed}", 7) * 900_000),
            "since": _since(now, ago), "restarts": restarts,
            "memory_mb": mem_now, "memory_peak_mb": round(mem_now * 1.3, 1),
            "memory_max_mb": None, "cpu_pct": round(cpu * (0.7 + 0.6 * _u(f"cpu:{seed}", b)), 1),
            "cpu_seconds": round(ago * cpu / 100 * (0.8 + 0.4 * _u(f"cs:{seed}", b)), 1),
            "tasks": 3 + int(_u(f"tk:{seed}", b) * 12)}


def _host(params: dict) -> dict[str, Any]:
    now = _now(params)
    b = int(now // 60)
    load1 = round(2.6 + 1.5 * _wave(now, 2.2 * 3600, 0.9) + (_u("load", b) - 0.5) * 0.7, 2)
    load5 = round(load1 * (0.9 + 0.15 * _u("load5", b)), 2)
    load15 = round(load5 * (0.92 + 0.12 * _u("load15", b)), 2)
    mem_total = 32_768
    mem_avail = int(mem_total * (0.38 + 0.08 * _u("mavail", b)))
    units = {
        "surebet-server-gateway.service": _unit("active", "running", now, 21_000, "gw", mem=410.0, cpu=18.0),
        "surebet-server-scanner.service": _unit("active", "running", now, 19_800, "sc", mem=640.0, cpu=42.0),
        "surebet-server-inspector.service": _unit("active", "running", now, 20_400, "in", mem=520.0, cpu=26.0),
        "surebet-server-automat@prematch.service": _unit("active", "running", now, 7_200, "au", mem=280.0, cpu=9.0),
        "surebet-server-browser@prematch.service": _unit("active", "running", now, 7_200, "br", mem=940.0, cpu=13.0),
        "surebet-server-fortuna.service": _unit("active", "running", now, 20_100, "fo", mem=210.0, cpu=11.0),
        "surebet-server-tipos.service": _unit("failed", "failed", now, 10_800, "ti", restarts=3, mem=0.0, cpu=0.0),
        "surebet-server-monitor.service": _unit("active", "running", now, 21_300, "mo", mem=18.0, cpu=0.4),
        "surebet-server-collection-guard.service": _unit("active", "running", now, 21_300, "cg", mem=6.0, cpu=0.1),
        "surebet-server-housekeeping.timer": _unit("active", "waiting", now, 21_300, "hk", mem=0.0, cpu=0.0),
        "surebet-server-xvfb@prematch.service": _unit("active", "running", now, 7_200, "xv", mem=24.0, cpu=0.2),
    }
    alerts = ["surebet-server-tipos.service: jednotka failed (sub=failed)"]
    host = {"schema": "surebet-host-status/1", "at": now - 8,
            "host": {"hostname": "mock-host", "cpu_count": 6, "load": [load1, load5, load15],
                     "mem_total_mb": mem_total, "mem_available_mb": mem_avail,
                     "swap_used_mb": 0,
                     "disks": [{"path": "/var/lib/surebet-mock", "total_mb": 204_800.0,
                                "free_mb": round(204_800 * (0.9 + 0.04 * _u("disk", b)), 1),
                                "used_pct": round(7.2 + _u("diskp", b), 1)}]},
            "units": units, "alerts": alerts}
    return {"configured": True, "path": "mock/monitor/status.json", "host": host, "error": None}


def _servers(params: dict) -> dict[str, Any]:
    return {"now": _now(params), "servers": [], "producers_file": "dashboard_producers.json",
            "producers_error": None, "ingest": True}


def _bw_point(key: str, t: float, dur: int) -> dict[str, Any]:
    p = PROFILES[key]
    if key in STOPPED or p["body_bps"] == 0:
        return {"net": 0.0, "body": 0.0, "tx": 0.0, "requests": 0.0, "failed": 0.0,
                "internal": 0.0, "flags": 0, "st": 2, "cov": 1.0}
    b = int(t // max(60, dur))
    f = (0.78 + 0.44 * _wave(t, 4.1 * 3600, _phase(key))) * (0.88 + 0.24 * _u(f"bw:{key}", b))
    body = p["body_bps"] * dur * f
    r = quality_row(key, t)
    failed = 1.0 if _u(f"bwf:{key}", b) > 0.985 else 0.0
    return {"net": round(body * 0.09, 1), "body": round(body, 1), "tx": round(body * 0.02, 1),
            "requests": round((r["observed_rps"] or 0.0) * dur * (0.9 + 0.2 * _u(f"bwr:{key}", b)), 1),
            "failed": failed, "internal": round(body * 0.07, 1), "flags": 0, "st": 0, "cov": 1.0}


def _bandwidth(params: dict) -> dict[str, Any]:
    now = _now(params)
    rng = str(params.get("range") or "6h")
    if rng not in ("1h", "6h", "24h"):
        rng = "6h"
    span = {"1h": 3600, "6h": 21_600, "24h": 86_400}[rng]
    step = 60 if rng == "1h" else 300
    count = span // step
    start = int(now) - span
    series = []
    totals: dict[str, dict[str, float]] = {k: {"net": 0.0, "body": 0.0, "tx": 0.0, "requests": 0.0,
                                              "failed": 0.0, "internal": 0.0} for k in BOOK_ORDER}
    for i in range(count):
        t = float(start + i * step)
        books: dict[str, Any] = {}
        for key in BOOK_ORDER:
            pt = _bw_point(key, t, step)
            books[PROFILES[key]["bookmaker"]] = pt
            for f in totals[key]:
                totals[key][f] += pt[f]
        series.append({"t": t, "dur": step, "books": books})
    books_out = []
    sources_out = []
    for key in BOOK_ORDER:
        p = PROFILES[key]
        tot = totals[key]
        fx = _fixtures_at(key, now)
        mk = _markets_at(key, now)
        stopped = key in STOPPED
        kind = "native" if p["transport"] == "native" else "browser"
        src_id = f"mock:{key}:{p['source']}"
        books_out.append({
            "bookmaker": p["bookmaker"], "sources": [src_id],
            "totals": {"rx": round(tot["net"], 1), "tx": round(tot["tx"], 1),
                       "body_wire": round(tot["body"], 1), "body": round(tot["body"], 1),
                       "requests": round(tot["requests"], 1), "failed": tot["failed"],
                       "failed_rx": 0.0, "unread": 0.0, "unmeasured": 0.0,
                       "ws_rx": 0.0, "ws_tx": 0.0, "ws_frames": 0.0,
                       "page_rx": 0.0, "page_requests": 0.0, "cached": 0.0,
                       "internal_items": round(tot["requests"] * 0.4, 1),
                       "internal_bytes": round(tot["internal"], 1),
                       "internal_wire": round(tot["internal"] * 0.3, 1)},
            "rate": 0.0 if stopped else round(p["body_bps"] * 0.09 * (0.85 + 0.3 * _u(f"bwr8:{key}", int(now // 60))), 1),
            "states": ["stopped" if stopped else "active"], "methods": [p["method"]],
            "coverage": 1.0 if not stopped else 0.0, "markets": mk,
            "selections": mk * 2 + fx * 11, "fixtures": fx,
        })
        sources_out.append({
            "id": src_id, "bookmaker": p["bookmaker"], "site": key, "kind": kind,
            "method": p["method"], "state": "stopped" if stopped else "active",
            "first": now - 6 * 86400, "last_at": now - (3 * 3600 if stopped else 6),
            "rate": 0.0 if stopped else round(p["body_bps"] * 0.09, 1),
            "totals": {"sec": float(span), "flags": 1, "st": 0, "rx": round(tot["net"], 1),
                       "tx": round(tot["tx"], 1), "body_wire": round(tot["body"], 1),
                       "body": round(tot["body"], 1), "requests": round(tot["requests"], 1),
                       "failed": tot["failed"], "failed_rx": 0.0, "unread": 0.0, "unmeasured": 0.0,
                       "ws_rx": 0.0, "ws_tx": 0.0, "ws_frames": 0.0, "page_rx": 0.0,
                       "page_requests": 0.0, "cached": 0.0,
                       "internal_items": round(tot["requests"] * 0.4, 1),
                       "internal_bytes": round(tot["internal"], 1),
                       "internal_wire": round(tot["internal"] * 0.3, 1)},
            "coverage": 1.0 if not stopped else 0.0, "epoch_since": now - 7200,
            "since_epoch": {"rx": round(tot["net"] * 0.3, 1), "tx": round(tot["tx"] * 0.3, 1)},
            "endpoints": [p["endpoint"]],
        })
    return {"range": rng, "now": now, "start": float(start), "step": step, "span": span,
            "monitoring_since": now - 6 * 86400,
            "methods": {"socket-read": "bajty HTTP odpovedí čítané zo socketu (ukážka)",
                        "cdp-network": "sieťová prevádzka prehliadača (ukážka)"},
            "flags": {"reset": 1, "spread": 2},
            "states": {"active": 0, "paused": 1, "stopped": 2},
            "sources": sources_out, "books": books_out, "series": series,
            "cost": {"ms": round(10 + 6 * _u("cost", int(now // 300)), 1), "cpu_ms": 1.4, "sources": 6}}


def routes() -> dict[str, Callable[[dict], dict]]:
    """Mapovanie admin ciest na mock handlery. Handler prijíma query parametre
    ako dict; voliteľný numerický `now` (epoch sekúnd) slúži na deterministické testy."""
    return {
        "/api/books": _books,
        "/api/ops": _ops,
        "/api/host": _host,
        "/api/servers": _servers,
        "/api/quality/history": _quality,
        "/api/bandwidth": _bandwidth,
    }
