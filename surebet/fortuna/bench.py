"""Benchmark stratégií PRE-MATCH enginu a kapacitný model (len 127.0.0.1).

Príkazy:
    run       spustí benchmock v samostatnom procese, poženie engine podľa stratégie
              a zmeria priebeh (objavovanie, pokrytie, zastaranosť, prenos, CPU, pamäť)
    model     analytický kapacitný model pre ~2500 zápasov (veľkosti, parse, limity)
    compare   zlúči výsledné JSONy do jednej markdown tabuľky
    selftest  overí konzistenciu mocku (detail vs. overview vs. pravda kurzov)

Spustenie:
    python -m surebet.fortuna.bench run --strategy s4-hybrid --scenario strict --out out.json
    python -m surebet.fortuna.bench model
    python -m surebet.fortuna.bench selftest

Stratégie sa filtrujú podľa `dataclasses.fields(PrematchConfig)` a `inspect.signature(
FortunaHTTP)`, takže ten istý bench funguje aj proti staršiemu enginu - stratégia, ktorá
potrebuje neexistujúce pole, sa ohlási ako `unsupported` (a zapíše sa to do JSONu).

Merané: čas do objavenia celého zoznamu, čas do prvej úplnej snímky (trhy aj detail),
pokrytie v čase, požiadavky podľa endpointov, req/s, MB/s (surové aj na drôte, počíta
server), 429/5xx, CPU a RSS klienta (resource.getrusage), voliteľne tracemalloc,
zastaranosť kurzov proti deterministickej pravde (všetky výsledky, hlavné trhy = tie,
ktoré vracia overview, zápasy <1 h; vážené na výsledok aj na zápas), vek snímok
p50/p95/p99 (všetky, hlavné trhy, podľa pásma času do štartu).
"""
from __future__ import annotations

import argparse
import gzip
import inspect
import json
import os
import resource
import sys
import threading
import time
import tracemalloc
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Sequence

from . import benchmock
from .api import FortunaHTTP
from .parse import parse_markets
from .prematch import PrematchConfig, PrematchEngine

_MISSING = object()

# ------------------------------------------------------------------ scenáre


@dataclass(frozen=True)
class Scenario:
    """Serverový rate limit + klientský min_interval danej situácie."""
    name: str
    server_rate: float | None      # req/s na serveri (None = bez limitu)
    interval: float                # default min_interval klienta
    burst: float


SCENARIOS: dict[str, Scenario] = {
    "fast": Scenario("fast", 20.0, 0.05, 20.0),
    "strict": Scenario("strict", 2.0, 0.5, 4.0),
    "harsh": Scenario("harsh", 1.0, 1.0, 2.0),
}

# ------------------------------------------------------------------ stratégie


@dataclass(frozen=True)
class Strategy:
    """Zloženie jednej stratégie (engine kwargs, http kwargs, required polia)."""
    name: str
    engine: dict
    http: dict
    interval: float | None = None          # None = min_interval zo scénára
    required: dict = field(default_factory=dict)   # pole -> hodnota, ktorá musí existovať


STRATEGIES: dict[str, Strategy] = {
    s.name: s for s in (
        Strategy("legacy", {"mode": "balanced", "workers": 4, "overview_batch": 1}, {}),
        Strategy("legacy-default", {"mode": "balanced", "workers": 4, "overview_batch": 1}, {},
                 interval=0.5),
        Strategy("s1-sequential",
                 {"mode": "max", "workers": 1, "overview_refresh": False, "adaptive": False},
                 {"max_in_flight": 1}),
        Strategy("s2-concurrent",
                 {"mode": "max", "workers": 8, "overview_refresh": False, "adaptive": False},
                 {"max_in_flight": 8}),
        Strategy("s3-concurrent-overview",
                 {"mode": "balanced", "workers": 8, "overview_refresh": True,
                  "overview_batch": 10, "adaptive": False},
                 {"max_in_flight": 8}, required={"overview_refresh": True}),
        Strategy("s4-hybrid",
                 {"mode": "balanced", "workers": 8, "overview_refresh": True,
                  "overview_batch": 10, "adaptive": True},
                 {"max_in_flight": 8}, required={"overview_refresh": True}),
        Strategy("s4b-hybrid-noadaptive",
                 {"mode": "balanced", "workers": 8, "overview_refresh": True,
                  "overview_batch": 10, "adaptive": False},
                 {"max_in_flight": 8}, required={"overview_refresh": True}),
        # produkčné defaulty po zmene (.env.example): min. odstup 0,5 s, 4 súbežné, dávka overview 2
        Strategy("new-default",
                 {"mode": "balanced", "workers": 4, "overview_refresh": True,
                  "overview_batch": 2, "adaptive": False},
                 {"max_in_flight": 4}, interval=0.5, required={"overview_refresh": True}),
        # ablácia kanála prehľadu: rovnaké pásma a súbežnosť, len bez dávkového overview
        Strategy("s2b-balanced",
                 {"mode": "balanced", "workers": 8, "overview_refresh": False, "adaptive": False},
                 {"max_in_flight": 8}),
        Strategy("new-default-noov",
                 {"mode": "balanced", "workers": 4, "overview_refresh": False, "adaptive": False},
                 {"max_in_flight": 4}, interval=0.5),
    )
}

# správanie starého enginu/api, ktoré sa dá akceptovať namiesto chýbajúceho poľa
LEGACY_ENGINE_ABSENT: dict[str, Any] = {
    "overview_refresh": False, "adaptive": False, "overview_tiers": None,
    "hot_sec": None, "hot_interval": None, "max_detail_age": None,
}
LEGACY_HTTP_ABSENT: dict[str, Any] = {
    "max_in_flight": None, "max_bytes": None, "max_interval": None, "adaptive": None,
}

# pásma (hodiny do štartu, sekundy) a podiely zápasov - zhodné s benchmock.MockConfig
TIER_INTERVALS = ((1.0, 120.0), (6.0, 300.0), (24.0, 900.0), (None, 3600.0))
OVERVIEW_INTERVALS = ((1.0, 30.0), (6.0, 60.0), (24.0, 180.0), (None, 600.0))
START_SHARES = ((1.0, 0.05), (6.0, 0.15), (24.0, 0.40), (None, 0.40))
OVERVIEW_FIXTURE_KB = 3.7          # merané reálne (plán): overview 1 zápas ~3,7 KB


@dataclass
class Support:
    ok: bool
    notes: list[str]


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, float) or isinstance(b, float):
        try:
            return abs(float(a) - float(b)) < 1e-9
        except (TypeError, ValueError):
            return False
    return a == b


def check_support(strategy: Strategy, engine_fields: set[str], http_params: set[str]) -> Support:
    """Overí, či cieľový engine/api zvládne stratégiu (inak `unsupported`)."""
    notes: list[str] = []
    ok = True
    for key, value in strategy.required.items():
        if key in engine_fields:
            if not _same(strategy.engine.get(key), value):
                ok = False
                notes.append(f"required {key}={value!r}, ale stratégia žiada "
                             f"{strategy.engine.get(key)!r}")
            continue
        if key in http_params:
            continue
        ok = False
        notes.append(f"chýba {key} (engine ani FortunaHTTP) - stratégia sa nedá spustiť")
    for key, value in strategy.engine.items():
        if key in engine_fields or key in strategy.required:
            continue
        legacy = LEGACY_ENGINE_ABSENT.get(key, _MISSING)
        if legacy is not _MISSING and _same(legacy, value):
            notes.append(f"engine bez poľa {key} - staré správanie zodpovedá {value!r}")
        else:
            ok = False
            notes.append(f"engine nepodporuje {key}={value!r} - nepodporovaná")
    for key, value in strategy.http.items():
        if key in http_params:
            continue
        legacy = LEGACY_HTTP_ABSENT.get(key, _MISSING)
        if legacy is not _MISSING:
            notes.append(f"FortunaHTTP bez parametra {key} - limit drží worker/limiter ({value!r})")
        else:
            ok = False
            notes.append(f"FortunaHTTP nepodporuje {key}={value!r} - nepodporovaná")
    return Support(ok, notes)


def engine_kwargs(strategy: Strategy, time_scale: float, engine_fields: set[str]) -> dict:
    """Engine kwargs so škálovaním pásiem podľa `time_scale` (aby beh trval minúty)."""
    out = dict(strategy.engine)
    scale = max(1e-6, float(time_scale))
    scaled = {
        "tiers": tuple((limit, secs / scale) for limit, secs in TIER_INTERVALS),
        "overview_tiers": tuple((limit, secs / scale) for limit, secs in OVERVIEW_INTERVALS),
        "hot_sec": 900.0 / scale,
        "hot_interval": 30.0 / scale,
        "max_detail_age": 7200.0 / scale,
    }
    for key, value in scaled.items():
        if key in engine_fields:
            out[key] = value
    return {key: value for key, value in out.items() if key in engine_fields}


def http_kwargs(strategy: Strategy, params: set[str]) -> dict:
    return {key: value for key, value in strategy.http.items() if key in params}


# ------------------------------------------------------------------ pomôcky


def _pct(values: Sequence[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round(q * (len(ordered) - 1)))))
    return round(ordered[idx], 3)


def _mean(values: Sequence[float]) -> float:
    return round(sum(values) / len(values), 4) if values else 0.0


def _rss_mb() -> float:
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(rss / 2 ** 20 if sys.platform == "darwin" else rss / 1024.0, 1)


def _cpu_sec() -> float:
    usage = resource.getrusage(resource.RUSAGE_SELF)
    return round(usage.ru_utime + usage.ru_stime, 3)


def _frac(hit: int, total: int) -> float:
    return round(hit / total, 4) if total else 0.0


def _table(headers: Sequence[str], rows: Sequence[Sequence[Any]], aligns: Sequence[str] | None = None) -> str:
    """Jednoduchá textová tabuľka."""
    cells = [[str(c) for c in row] for row in rows]
    widths = [len(str(h)) for h in headers]
    for row in cells:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    aligns = list(aligns or ["l"] * len(headers))

    def line(chars: str) -> str:
        return "+" + "+".join(chars * (w + 2) for w in widths) + "+"

    def fmt(row: Sequence[str]) -> str:
        parts = []
        for i, cell in enumerate(row):
            parts.append(f" {cell:<{widths[i]}} " if aligns[i] == "l" else f" {cell:>{widths[i]}} ")
        return "|" + "|".join(parts) + "|"

    out = [line("-"), fmt(headers), line("=")]
    out += [fmt(row) for row in cells]
    out.append(line("-"))
    return "\n".join(out)


def _write_json(path: str | None, payload: dict) -> None:
    if not path:
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")


# ------------------------------------------------------------------ beh stratégie


@dataclass
class RunArgs:
    """Zmergované argumenty príkazu `run` (drží sa mimo argparse kvôli testom)."""
    strategy: str = "legacy"
    scenario: str = "strict"
    fixtures: int = 600
    duration: float = 150.0
    cycle_sec: float = 0.25
    sample_sec: float = 5.0
    time_scale: float = 20.0
    seed: int = 20261112
    latency_ms: float = 60.0
    rate_limit: float | None = None
    steady_frac: float = 0.5
    tracemalloc_on: bool = False
    no_gzip: bool = False
    out: str | None = None
    label: str = ""


def _sample(engine: PrematchEngine, handle: benchmock.MockHandle, fixtures_meta: dict,
            t0: float, now: float) -> dict:
    """Jedna vzorka: pokrytie, zastaranosť proti pravde, vek snímok, stav enginu."""
    views = engine.views()
    seen = {view.fixture.id: view for view in views}
    with_markets = with_detail = with_overview = with_detail_at = 0
    markets_n = outcomes_n = 0
    ages_all: list[float] = []
    ages_ov: list[float] = []
    ages_tier: dict[str, list[float]] = {}
    stale = {name: [0, 0] for name in ("all", "overview", "1h")}
    fixture_fracs: list[float] = []
    for fid, view in seen.items():
        info = fixtures_meta.get(fid) or {}
        overview_types = set(info.get("overview_types") or ())
        start_s = float(info.get("start_ms") or 0.0) / 1000.0
        hours = (start_s - now) / 3600.0
        near = hours <= 1.0
        tier = "1h" if hours <= 1.0 else "6h" if hours <= 6.0 else "24h" if hours <= 24.0 else "rest"
        if view.markets:
            with_markets += 1
        if getattr(view, "detail_at", None):
            with_detail_at += 1
        if view.markets_endpoint == "detail":
            with_detail += 1
        elif view.markets_endpoint == "overview":
            with_overview += 1
        stale_in_fixture = 0
        fixture_outcomes = 0
        tier_ages = ages_tier.setdefault(tier, [])
        for market in view.markets:
            markets_n += 1
            age = max(0.0, now - (market.received_at or 0.0)) * 1000.0
            ages_all.append(age)
            tier_ages.append(age)
            is_ov = bool(overview_types) and market.market_type_id in overview_types
            if is_ov:
                ages_ov.append(age)
            for outcome in market.outcomes:
                outcomes_n += 1
                fixture_outcomes += 1
                odds, display = handle.truth_at(fid, market.id, outcome.id, now, cache=False)
                snap_odds = outcome.odds if outcome.odds is not None else 0.0
                is_stale = abs(snap_odds - odds) > 1e-9 or (outcome.display_type or "") != display
                if is_stale:
                    stale_in_fixture += 1
                    stale["all"][0] += 1
                stale["all"][1] += 1
                if is_ov:
                    if is_stale:
                        stale["overview"][0] += 1
                    stale["overview"][1] += 1
                if near:
                    if is_stale:
                        stale["1h"][0] += 1
                    stale["1h"][1] += 1
        if fixture_outcomes:
            fixture_fracs.append(stale_in_fixture / fixture_outcomes)
        elif view.markets:
            fixture_fracs.append(0.0)
    status = engine.status(now)
    coverage = status.get("coverage") or {}
    future = sum(1 for info in fixtures_meta.values()
                 if float(info.get("start_ms") or 0.0) / 1000.0 > now)
    return {
        "t": round(now - t0, 3),
        "fixtures": len(seen),
        "future": future,
        "with_markets": with_markets,
        "with_detail": with_detail,
        "with_detail_at": with_detail_at,
        "with_overview": with_overview,
        "markets": markets_n,
        "outcomes": outcomes_n,
        "stale_all": _frac(*stale["all"]),
        "stale_overview": _frac(*stale["overview"]),
        "stale_1h": _frac(*stale["1h"]),
        "stale_fixture_mean": _mean(fixture_fracs),
        "age_ms_p50": _pct(ages_all, 0.50),
        "age_ms_p95": _pct(ages_all, 0.95),
        "age_ms_p99": _pct(ages_all, 0.99),
        "age_ms_p50_overview": _pct(ages_ov, 0.50),
        "age_ms_p95_overview": _pct(ages_ov, 0.95),
        "age_ms_p50_tier": {name: _pct(values, 0.50) for name, values in ages_tier.items()},
        "age_ms_p95_tier": {name: _pct(values, 0.95) for name, values in ages_tier.items()},
        "complete": bool(status.get("complete")),
        "state": status.get("state"),
        "covered": int(coverage.get("covered") or 0),
        "eligible": int(coverage.get("eligible") or 0),
        "demand_rps": float((status.get("schedule") or {}).get("demand_rps") or 0.0),
    }


def _server_delta(before: dict, after: dict) -> dict:
    """Rozdiel serverových počítadiel počas behu (kontrolné endpointy nie sú v súčtoch)."""
    def num(mapping: dict | None, key: str, default: float = 0.0) -> float:
        value = (mapping or {}).get(key)
        return default if value is None else float(value)

    endpoints: dict[str, dict] = {}
    for name, entry in (after.get("by_endpoint") or {}).items():
        old = (before.get("by_endpoint") or {}).get(name) or {}
        old_status = old.get("status") or {}
        status = {key: value - old_status.get(key, 0) for key, value in (entry.get("status") or {}).items()}
        endpoints[name] = {
            "count": num(entry, "count") - num(old, "count"),
            "raw": num(entry, "raw") - num(old, "raw"),
            "wire": num(entry, "wire") - num(old, "wire"),
            "status": {key: value for key, value in status.items() if value},
            "first_at": entry.get("first_at"),
            "last_at": entry.get("last_at"),
        }
    statuses = {}
    for code, count in (after.get("by_status") or {}).items():
        delta = count - (before.get("by_status") or {}).get(code, 0)
        if delta:
            statuses[code] = delta
    counters = {}
    for name, value in (after.get("counters") or {}).items():
        delta = value - (before.get("counters") or {}).get(name, 0)
        if delta:
            counters[name] = delta
    return {
        "requests": num(after, "requests") - num(before, "requests"),
        "raw_bytes": num(after, "raw_bytes") - num(before, "raw_bytes"),
        "wire_bytes": num(after, "wire_bytes") - num(before, "wire_bytes"),
        "gzip_responses": num(after, "gzip_responses") - num(before, "gzip_responses"),
        "throttled_429": num(after, "throttled_429") - num(before, "throttled_429"),
        "rejected_503": num(after, "rejected_503") - num(before, "rejected_503"),
        "cpu_sec": round(num(after, "cpu_sec") - num(before, "cpu_sec"), 3),
        "by_endpoint": endpoints,
        "by_status": statuses,
        "counters": counters,
    }


def _client_report(http: Any) -> dict:
    """Metriky klienta: nový api má metrics(), starý len stats()."""
    out: dict[str, Any] = {"total": int(getattr(http, "total", 0) or 0),
                           "interval": float(getattr(http, "interval", 0.0) or 0.0)}
    metrics = getattr(http, "metrics", None)
    if callable(metrics):
        try:
            out["metrics"] = metrics()
        except Exception as exc:  # noqa: BLE001 - meranie nesmie zhodiť beh
            out["metrics_error"] = f"{type(exc).__name__}: {exc}"
    stats = getattr(http, "stats", None)
    if callable(stats):
        try:
            out["stats"] = stats()
        except Exception as exc:  # noqa: BLE001
            out["stats_error"] = f"{type(exc).__name__}: {exc}"
    counts: dict[str, Any] = {}
    for endpoint, entry in ((out.get("stats") or {}).get("by_endpoint") or {}).items():
        if not isinstance(entry, dict):
            counts[endpoint] = {"total": 0, "errors": {}}
        elif isinstance(entry.get("count"), int):
            counts[endpoint] = {"total": entry["count"], "errors": {}}
        else:
            errors = {key: value for key, value in entry.items()
                      if key != "ok" and isinstance(value, int)}
            counts[endpoint] = {"total": sum(v for v in entry.values() if isinstance(v, int)),
                                "errors": errors}
    out["by_endpoint_counts"] = counts
    return out


def _summarize(args, support: Support, meta: dict, samples: list[dict], t0: float, t1: float,
               http: Any, server_before: dict, server_after: dict,
               client_cpu: float, rss_mb: float, sampler_cpu: float,
               tracemalloc_peak: float | None, engine_status: dict, until_idle: bool) -> dict:
    """Zhrnie vzorky a počítadlá do výsledku behu."""
    fixtures_meta = meta.get("fixture") or {}
    window = max(1e-6, t1 - t0)

    def _first(key: str) -> float | None:
        for sample in samples:
            if sample[key] >= max(1, sample["future"]):
                return sample["t"]
        return None

    discovery = _first("fixtures")
    first_markets = _first("with_markets")
    first_detail = _first("with_detail")
    first_detail_at = _first("with_detail_at")
    engine_complete = next((s["t"] for s in samples if s["complete"]), None)

    def coverage_of(sample: dict) -> tuple[float, float, float, float]:
        future = max(1, sample["future"])
        return (_frac(sample["with_detail"], future), _frac(sample.get("with_detail_at", 0), future),
                _frac(sample["with_overview"], future), _frac(sample["with_markets"], future))

    last = samples[-1] if samples else {"future": 0, "with_detail": 0, "with_detail_at": 0,
                                         "with_overview": 0,
                                         "with_markets": 0, "markets": 0, "outcomes": 0,
                                         "fixtures": 0, "eligible": 0, "covered": 0}
    detail_frac, detail_at_frac, overview_frac, any_frac = coverage_of(last)
    steady_from = max(args.duration * args.steady_frac, (discovery or 0.0) + 5.0)
    steady = [s for s in samples if s["t"] >= steady_from] or samples[-1:]
    tiers = sorted({tier for s in steady for tier in (s.get("age_ms_p50_tier") or {})})
    server = _server_delta(server_before, server_after)
    offer = {name: entry for name, entry in server["by_endpoint"].items() if name != "control"}
    client = _client_report(http)
    client_errors: dict[str, int] = {}
    for entry in client["by_endpoint_counts"].values():
        for name, count in (entry.get("errors") or {}).items():
            client_errors[name] = client_errors.get(name, 0) + count
    return {
        "wall_sec": round(window, 3),
        "supported": support.ok,
        "timeline": {
            "discovery_complete_sec": discovery,
            "first_markets_snapshot_sec": first_markets,
            "first_detail_snapshot_sec": first_detail,
            "first_detail_at_sec": first_detail_at,
            "engine_complete_sec": engine_complete,
            "coverage_end": {"detail_frac": detail_frac, "detail_at_frac": detail_at_frac,
                             "overview_frac": overview_frac, "any_frac": any_frac},
            "coverage": [[s["t"], *coverage_of(s)] for s in samples],
            "fixtures_seen": last["fixtures"],
            "markets_seen": last["markets"],
            "outcomes_seen": last["outcomes"],
            "eligible_now": last["eligible"],
            "covered_now": last["covered"],
        },
        "rates": {
            "requests": int(server["requests"]),
            "req_per_sec": round(server["requests"] / window, 3),
            "raw_mb_per_sec": round(server["raw_bytes"] / window / 2 ** 20, 4),
            "wire_mb_per_sec": round(server["wire_bytes"] / window / 2 ** 20, 4),
            "raw_mb_total": round(server["raw_bytes"] / 2 ** 20, 3),
            "wire_mb_total": round(server["wire_bytes"] / 2 ** 20, 3),
            "wire_saving": round(1.0 - (server["wire_bytes"] / server["raw_bytes"]), 4)
            if server["raw_bytes"] else 0.0,
            "by_endpoint": {name: {"count": entry["count"], "raw_kb": round(entry["raw"] / 1024, 1),
                                    "wire_kb": round(entry["wire"] / 1024, 1)}
                            for name, entry in sorted(offer.items())},
            "throttled_429": int(server["throttled_429"]),
            "rejected_503": int(server["rejected_503"]),
            "by_status": server["by_status"],
            "client_errors": client_errors,
            "client_total": client["total"],
            "client_interval_end": client["interval"],
            "cycles": None,
        },
        "freshness": {
            "steady_from_sec": round(steady_from, 1),
            "steady_samples": len(steady),
            "stale_all": _mean([s["stale_all"] for s in steady]),
            "stale_overview": _mean([s["stale_overview"] for s in steady]),
            "stale_1h": _mean([s["stale_1h"] for s in steady]),
            "stale_fixture_mean": _mean([s["stale_fixture_mean"] for s in steady]),
            "age_ms": {
                "all": {"p50": _mean([s["age_ms_p50"] for s in steady]),
                        "p95": _mean([s["age_ms_p95"] for s in steady]),
                        "p99": _mean([s["age_ms_p99"] for s in steady])},
                "overview": {"p50": _mean([s["age_ms_p50_overview"] for s in steady]),
                             "p95": _mean([s["age_ms_p95_overview"] for s in steady])},
                "by_tier_p50": {tier: _mean([(s.get("age_ms_p50_tier") or {}).get(tier, 0.0)
                                             for s in steady]) for tier in tiers},
                "by_tier_p95": {tier: _mean([(s.get("age_ms_p95_tier") or {}).get(tier, 0.0)
                                             for s in steady]) for tier in tiers},
            },
            "demand_rps_end": last.get("demand_rps", 0.0),
        },
        "resources": {
            "client_cpu_sec": client_cpu,
            "client_rss_mb": rss_mb,
            "sampler_cpu_sec": round(sampler_cpu, 3),
            "tracemalloc_peak_mb": tracemalloc_peak,
            "server_cpu_sec": server["cpu_sec"],
            "server_rss_mb": server_after.get("rss_mb"),
            "server_build_sec": server_after.get("build_sec"),
            "mock_counters": server["counters"],
        },
        "engine_status": engine_status,
        "http_client": client,
        "server_end": server_after,
        "samples": samples,
        "until_idle": until_idle,
    }


def _print_report(result: dict, args: RunArgs, meta: dict) -> None:
    run = result["run"]
    timeline = result["timeline"]
    rates = result["rates"]
    fresh = result["freshness"]
    res = result["resources"]
    print("")
    print(f"== {run['strategy']} / {run['scenario']}  ({run['fixtures_dataset']} zápasov, "
          f"{meta['markets']} trhov, {meta['outcomes']} výsledkov, {result['wall_sec']:.0f} s)")
    def fmt(value: Any, unit: str = "", digits: int = 1) -> str:
        if value is None:
            return "-"
        if isinstance(value, float):
            return f"{value:.{digits}f}{unit}"
        return f"{value}{unit}"

    print(_table(
        ["metrika", "hodnota"],
        [["objavenie celého zoznamu", fmt(timeline["discovery_complete_sec"], " s")],
         ["prvá úplná snímka trhov", fmt(timeline["first_markets_snapshot_sec"], " s")],
         ["prvá úplná snímka detailu", fmt(timeline["first_detail_snapshot_sec"], " s")],
         ["engine complete", fmt(timeline["engine_complete_sec"], " s")],
         ["pokrytie na konci (detail teraz / detail niekedy / overview / trhy)",
          f"{timeline['coverage_end']['detail_frac']:.0%} / "
          f"{timeline['coverage_end'].get('detail_at_frac', 0):.0%} / "
          f"{timeline['coverage_end']['overview_frac']:.0%} / "
          f"{timeline['coverage_end']['any_frac']:.0%}"],
         ["pokryté (eligible teraz)",
          f"{timeline['covered_now']}/{timeline['eligible_now']}"
          if timeline["eligible_now"] else "n/a (engine bez coverage)"],
         ["požiadavky spolu", f"{rates['requests']}"],
         ["req/s", f"{rates['req_per_sec']:.2f}"],
         ["MB/s surové / na drôte", f"{rates['raw_mb_per_sec']:.3f} / {rates['wire_mb_per_sec']:.3f}"],
         ["MB spolu surové / na drôte", f"{rates['raw_mb_total']:.1f} / {rates['wire_mb_total']:.1f}"],
         ["429 / 503 / 5xx", f"{rates['throttled_429']} / {rates['rejected_503']} / "
                              f"{sum(v for k, v in rates['by_status'].items() if k.startswith('5'))}"],
         ["chyby klienta", str(rates["client_errors"] or {})],
         ["zastarané výsledky (všetky / hlavné / <1 h)",
          f"{fresh['stale_all']:.1%} / {fresh['stale_overview']:.1%} / {fresh['stale_1h']:.1%}"],
         ["zastarané vážené na zápas", f"{fresh['stale_fixture_mean']:.1%}"],
         ["vek snímky p50/p95/p99 (všetky)",
          f"{fmt(fresh['age_ms']['all']['p50'], '', 0)} / {fmt(fresh['age_ms']['all']['p95'], '', 0)} / "
          f"{fmt(fresh['age_ms']['all']['p99'], '', 0)} ms"],
         ["vek snímky p50/p95 (hlavné trhy)",
          f"{fmt(fresh['age_ms']['overview']['p50'], '', 0)} / "
          f"{fmt(fresh['age_ms']['overview']['p95'], '', 0)} ms"],
         ["vek p50 podľa pásma", str({k: int(v) for k, v in fresh['age_ms']['by_tier_p50'].items()})],
         ["CPU klienta (vzorkovanie v tom)", f"{res['client_cpu_sec']:.1f} s / {res['sampler_cpu_sec']:.1f} s"],
         ["RSS klienta (peak)", f"{res['client_rss_mb']:.0f} MB"],
         ["CPU servera / RSS", f"{fmt(res['server_cpu_sec'], ' s')} / {fmt(res['server_rss_mb'], ' MB', 0)}"],
         ["tracemalloc peak", fmt(res['tracemalloc_peak_mb'], " MB")],
         ["mock počítadlá", str(res["mock_counters"])],
         ["steady režim od", f"{fresh['steady_from_sec']:.0f} s ({fresh['steady_samples']} vzoriek)"]],
    ))
    endpoints = result["rates"]["by_endpoint"]
    if endpoints:
        print(_table(["endpoint", "počet", "surové KB", "na drôte KB"],
                     [[name, e["count"], e["raw_kb"], e["wire_kb"]] for name, e in endpoints.items()],
                     ["l", "r", "r", "r"]))
    cov = result["timeline"]["coverage"]
    if cov:
        step = max(1, len(cov) // 12)
        print(_table(["t s", "detail teraz %", "detail niekedy %", "overview %", "trhy %"],
                     [[f"{row[0]:.0f}", f"{row[1]:.0%}", f"{row[2]:.0%}", f"{row[3]:.0%}",
                       f"{row[4]:.0%}"] for row in cov[::step]],
                     ["r", "r", "r", "r", "r"]))


def run_command(args: argparse.Namespace) -> int:
    """Spustí mock + engine podľa stratégie a zmeria beh."""
    strategy = STRATEGIES.get(args.strategy)
    if strategy is None:
        print(f"neznáma stratégia {args.strategy!r}; dostupné: {', '.join(sorted(STRATEGIES))}")
        return 2
    scenario = SCENARIOS.get(args.scenario)
    if scenario is None:
        print(f"neznámy scénár {args.scenario!r}; dostupné: {', '.join(sorted(SCENARIOS))}")
        return 2
    mock_cfg = benchmock.MockConfig(
        fixtures=args.fixtures, seed=args.seed, time_scale=args.time_scale,
        fixtures_dir=args.fixtures_dir or "",
        latency_base_ms=args.latency_ms, gzip=not args.no_gzip, rate_burst=scenario.burst,
        rate_limit=scenario.server_rate if args.rate_limit is None else args.rate_limit)
    timeout = max(180.0, 0.25 * args.fixtures)
    base_url, handle = benchmock.start_server(mock_cfg, timeout=timeout)
    try:
        return _run_bench(args, strategy, scenario, mock_cfg, base_url, handle)
    finally:
        handle.stop()


def _run_bench(args: argparse.Namespace, strategy: Strategy, scenario: Scenario,
               mock_cfg: benchmock.MockConfig, base_url: str,
               handle: benchmock.MockHandle) -> int:
    engine_fields = {f.name for f in fields(PrematchConfig)}
    http_params = set(inspect.signature(FortunaHTTP.__init__).parameters) - {"self"}
    support = check_support(strategy, engine_fields, http_params)
    meta = handle.meta()
    fixtures_meta = meta.get("fixture") or {}
    print(f"# benchmock: {base_url} - {meta['fixtures']} zápasov, {meta['markets']} trhov, "
          f"{meta['outcomes']} výsledkov, build {handle.build_sec:.1f} s, zmes {meta['class_counts']}")
    for line in meta.get("assumptions") or []:
        print(f"#   - {line}")
    for line in meta.get("warnings") or []:
        print(f"# POZOR: {line}")
    if meta.get("missing_templates"):
        print(f"# POZOR: chýbajú šablóny detailu {meta['missing_templates']} (iné triedy veľkostí)")
    ekw = engine_kwargs(strategy, args.time_scale, engine_fields)
    hkw = http_kwargs(strategy, http_params)
    interval = strategy.interval if strategy.interval is not None else scenario.interval
    result: dict = {
        "run": {"strategy": strategy.name, "scenario": scenario.name, "label": args.label,
                "fixtures_requested": args.fixtures, "fixtures_dataset": meta["fixtures"],
                "duration": args.duration, "cycle_sec": args.cycle_sec,
                "sample_sec": args.sample_sec, "time_scale": args.time_scale,
                "supported": support.ok, "notes": support.notes, "engine_kwargs": ekw,
                "http_kwargs": hkw, "min_interval": interval,
                "server_rate": mock_cfg.rate_limit,
                "latency_base_ms": mock_cfg.latency_base_ms,
                "latency_per_kb_ms": mock_cfg.latency_per_kb_ms},
        "mock": {"base_url": base_url, "build_sec": handle.build_sec, "fixtures": meta["fixtures"],
                 "markets": meta["markets"], "outcomes": meta["outcomes"],
                 "class_counts": meta["class_counts"], "assumptions": meta["assumptions"],
                 "time_scale": meta["time_scale"],
                 "size_mix": dict(benchmock.MockConfig().mix)},
    }
    if not support.ok:
        print("# STRATÉGIA NEPODPOROVANÁ týmto stromom:")
        for line in support.notes:
            print(f"#   - {line}")
        result["unsupported"] = True
        _write_json(args.out, result)
        return 0
    for line in support.notes:
        print(f"# poznámka: {line}")
    print(f"# engine kwargs: {ekw}")
    print(f"# http kwargs: {hkw} (min_interval {interval:g})")
    http = FortunaHTTP(base=base_url, min_interval=interval, **hkw)
    engine = PrematchEngine(http, PrematchConfig(**ekw))
    until_idle = "until_idle" in inspect.signature(engine.run_cycle).parameters
    if not until_idle:
        print("# poznámka: engine nemá until_idle=False - run_cycle sa volá bez neho (idle = krátky sleep)")
    driver_state: dict = {"cycles": 0, "errors": [], "idle_sleeps": 0}
    samples: list[dict] = []
    sampler_cpu = 0.0
    stop = threading.Event()
    server_before = handle.stats()
    client_cpu0 = _cpu_sec()
    if args.tracemalloc:
        tracemalloc.start()
    t0 = time.time()
    run_end = t0 + args.duration

    def driver() -> None:
        while not stop.is_set() and time.time() < run_end:
            deadline = min(time.time() + args.cycle_sec, run_end)
            try:
                if until_idle:
                    engine.run_cycle(deadline=deadline, until_idle=False)
                else:
                    report = engine.run_cycle(deadline=deadline)
                    if report.get("stopped") == "idle":
                        driver_state["idle_sleeps"] += 1
                        if stop.wait(0.05):
                            return
            except Exception as exc:  # noqa: BLE001 - chyba enginu sa reportuje, nezastaví beh
                driver_state["errors"].append(f"{type(exc).__name__}: {exc}")
                if stop.wait(0.5):
                    return
            driver_state["cycles"] += 1

    def sampler() -> None:
        nonlocal sampler_cpu
        mark = time.thread_time()
        while True:
            samples.append(_sample(engine, handle, fixtures_meta, t0, time.time()))
            sampler_cpu += time.thread_time() - mark
            mark = time.thread_time()
            if stop.wait(args.sample_sec):
                return

    threads = [threading.Thread(target=driver, name="bench-driver", daemon=True),
               threading.Thread(target=sampler, name="bench-sampler", daemon=True)]
    for thread in threads:
        thread.start()
    while True:
        remaining = run_end - time.time()
        if remaining <= 0:
            break
        time.sleep(min(0.5, remaining))
    stop.set()
    for thread in threads:
        thread.join(timeout=15.0)
    t1 = time.time()
    samples.append(_sample(engine, handle, fixtures_meta, t0, t1))
    server_after = handle.stats()
    client_cpu = round(_cpu_sec() - client_cpu0, 3)
    peak = None
    if args.tracemalloc:
        _current, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        peak = round(peak_bytes / 2 ** 20, 1)
    close = getattr(engine, "close", None)
    if callable(close):
        try:
            close()
        except Exception as exc:  # noqa: BLE001
            driver_state["errors"].append(f"close: {type(exc).__name__}: {exc}")
    engine_status = engine.status()
    summary = _summarize(args, support, meta, samples, t0, t1, http, server_before, server_after,
                         client_cpu, _rss_mb(), sampler_cpu, peak, engine_status, until_idle)
    summary["rates"]["cycles"] = driver_state["cycles"]
    summary["rates"]["idle_sleeps"] = driver_state["idle_sleeps"]
    summary["rates"]["driver_errors"] = driver_state["errors"]
    result.update(summary)
    _print_report(result, args, meta)
    _write_json(args.out, result)
    if args.out:
        print(f"# výsledok zapísaný do {args.out}")
    return 0


def _measure_templates() -> dict[str, dict]:
    """Zmeria veľkosti, čas parse a pamäť parse reálnych šablón detailu."""
    templates = benchmock.load_template_bodies()
    out: dict[str, dict] = {}
    for key, body in templates.items():
        raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        packed = gzip.compress(raw, 1)
        best = None
        markets: list = []
        issues = None
        for _ in range(3):
            started = time.perf_counter()
            markets, issues = parse_markets(body, "REST", "detail", 0.0, fixture_id="bench")
            elapsed = time.perf_counter() - started
            best = elapsed if best is None else min(best, elapsed)
        tracemalloc.start()
        markets, issues = parse_markets(body, "REST", "detail", 0.0, fixture_id="bench")
        _current, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        invalid = getattr(issues, "invalid_markets", 0) + getattr(issues, "invalid_outcomes", 0)
        out[key] = {
            "cls": benchmock.TEMPLATE_CLASS[key],
            "markets": len(markets),
            "outcomes": sum(len(m.outcomes) for m in markets),
            "raw_kb": round(len(raw) / 1024, 1),
            "gzip_kb": round(len(packed) / 1024, 1),
            "parse_ms": round(best * 1000, 2),
            "mem_mb": round(peak / 2 ** 20, 3),
            "invalid": invalid,
        }
    return out


def model_command(args: argparse.Namespace) -> int:
    """Analytický kapacitný model pre veľký dataset (merania + vzorce)."""
    import math

    measures = _measure_templates()
    mix = dict(benchmock.MockConfig().mix)
    by_class: dict[str, list[dict]] = {}
    for measure in measures.values():
        by_class.setdefault(measure["cls"], []).append(measure)
    fields_of = ("markets", "outcomes", "raw_kb", "gzip_kb", "parse_ms", "mem_mb")
    class_avg = {cls: {f: sum(m[f] for m in items) / len(items) for f in fields_of}
                 for cls, items in by_class.items()}
    total_weight = sum(mix[cls] for cls in class_avg) or 1.0
    avg = {f: sum(mix[cls] / total_weight * class_avg[cls][f] for cls in class_avg) for f in fields_of}
    n = args.fixtures
    latency = args.latency_ms / 1000.0
    parse_bound = 1.0 / max(1e-6, avg["parse_ms"] / 1000.0)
    print(f"# bench model: {n} zápasov, zmes {mix}, latencia {args.latency_ms:g} ms (reálny čas)")
    print("# merania pochádzajú z reálnych HAR šablón (parse cez surebet.fortuna.parse.parse_markets)")
    print("")
    print(_table(["šablóna", "trieda", "trhy", "výsledky", "surové KB", "gzip KB", "parse ms", "pamäť MB"],
                 [[key, m["cls"], m["markets"], m["outcomes"], m["raw_kb"], m["gzip_kb"],
                   m["parse_ms"], m["mem_mb"]] for key, m in sorted(measures.items())],
                 ["l", "l", "r", "r", "r", "r", "r", "r"]))
    print("")
    print(f"# vážený priemer na zápas (zmes {mix}): {avg['markets']:.0f} trhov, {avg['outcomes']:.0f} výsledkov, "
          f"{avg['raw_kb']:.1f} KB surové, {avg['gzip_kb']:.1f} KB gzip, {avg['parse_ms']:.1f} ms parse, "
          f"{avg['mem_mb']:.2f} MB pamäť")
    print(f"# parse bound jedným jadrom: {parse_bound:.0f} req/s (GIL: json.loads nedrží GIL)")
    print(f"# dataset: surové {n * avg['raw_kb'] / 1024:.0f} MB, na drôte (gzip) {n * avg['gzip_kb'] / 1024:.0f} MB, "
          f"parse CPU na jeden plný priechod {n * avg['parse_ms'] / 1000:.1f} s, "
          f"pamäť klientskych objektov {n * avg['mem_mb']:.0f} MB")
    print("")
    rows = []
    for conc in (1, 2, 4, 8, 16):
        for cap in (1.0, 2.0, 5.0, 10.0, 20.0, 40.0):
            throughput = min(cap, conc / latency, parse_bound)
            rows.append([conc, f"{cap:g}", round(throughput, 1), round(n / throughput, 0),
                         round(throughput * avg["raw_kb"] / 1024, 2),
                         round(throughput * avg["gzip_kb"] / 1024, 3)])
    print("# kapacita = min(rate cap, súbežnosť/latencia, parse bound); plný detail cyklus = N požiadaviek")
    print(_table(["súbežnosť", "rate cap /s", "req/s", "plný cyklus s", "MB/s surové", "MB/s drôt"], rows,
                 ["r", "r", "r", "r", "r", "r"]))
    print("")
    overview_rows = []
    for batch in (1, 2, 10, 20):
        requests = math.ceil(n / batch)
        raw_mb = n * OVERVIEW_FIXTURE_KB / 1024
        rows_batch = [batch, requests, round(raw_mb, 1)]
        for conc, cap in ((8, 20.0), (8, 2.0), (1, 1.0)):
            throughput = min(cap, conc / latency)
            rows_batch.append(round(requests / throughput, 1))
        overview_rows.append(rows_batch)
    print("# overview priechod (hlavné trhy všetkých zápasov; ~3,7 KB/zápas z merania v pláne)")
    print(_table(["dávka", "požiadavky", "surové MB", "čas s (20/s, 8)", "čas s (2/s, 8)", "čas s (1/s, 1)"],
                 overview_rows, ["r", "r", "r", "r", "r", "r"]))
    print("")
    # produkčná pásmová politika v reálnom čase; pri preťažení x sa každému zápasu interval
    # predĺži zhruba x-krát (normalizované meškanie), nikto nehladuje
    detail_demand = sum(share * n / secs for (_h, secs), (_h2, share) in zip(TIER_INTERVALS, START_SHARES))
    overview_full = sum(share * n / secs for (_h, secs), (_h2, share) in zip(OVERVIEW_INTERVALS, START_SHARES))
    caps = (40.0, 20.0, 10.0, 5.0, 2.0, 1.0)
    demand_rows = []
    for batch in (None, 1, 2, 10, 20):
        overview_demand = 0.0 if batch is None else overview_full / batch
        total = detail_demand + overview_demand
        demand_rows.append(["vyp." if batch is None else batch, round(detail_demand, 2),
                            round(overview_demand, 2), round(total, 2)]
                           + [round(total / min(cap, 8 / latency, parse_bound), 2) for cap in caps])
    print("# dopyt produkčnej politiky v reálnom čase (balanced; podiely štartov 5/15/40/40 %) a preťaženie x")
    print("# pri strope req/s (súbežnosť 8); x > 1 = intervaly sa predĺžia ~x-krát, požadovanú čerstvosť nemožno dosiahnuť")
    print(_table(["dávka overview", "detail req/s", "overview req/s", "spolu req/s"]
                 + [f"x @{cap:g}/s" for cap in caps],
                 demand_rows, ["r"] * (4 + len(caps))))
    print("")
    print("# predpoklady:")
    for line in benchmock.MockConfig().assumptions():
        print(f"#   - {line}")
    print(f"#   - latencia klienta {args.latency_ms:g} ms (plán: server 56-112 ms)")
    print(f"#   - overview {OVERVIEW_FIXTURE_KB:g} KB/zápas (meranie v pláne), gzip podľa šablón")
    print(f"#   - parse bound = 1/parse_ms jedným jadrom (GIL); reálne meranie ukáže `run`")
    if args.out:
        _write_json(args.out, {"measures": measures, "average": avg, "fixtures": n,
                               "latency_ms": args.latency_ms, "parse_bound_rps": parse_bound,
                               "mix": mix})
        print(f"# model zapísaný do {args.out}")
    return 0


def compare_command(args: argparse.Namespace) -> int:
    """Zlúči výsledné JSONy z `run` do jednej markdown tabuľky."""
    header = ["stratégia", "scénár", "N", "podp", "objav s", "trhy s", "detail teraz %", "detail niekedy %", "overview %",
              "req/s", "MB/s drôt", "429", "5xx", "stale %", "stale hlavné %", "stale <1h %",
              "p50 ms", "p95 ms", "CPU s", "RSS MB"]
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    for path in args.files:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        run = data.get("run") or {}
        timeline = data.get("timeline") or {}
        rates = data.get("rates") or {}
        fresh = data.get("freshness") or {}
        resources = data.get("resources") or {}
        coverage = timeline.get("coverage_end") or {}
        ages = ((fresh.get("age_ms") or {}).get("all") or {})
        statuses = rates.get("by_status") or {}
        fivexx = sum(v for k, v in statuses.items() if str(k).startswith("5"))
        def num(value: Any, digits: int = 1, percent: bool = False) -> str:
            if value is None:
                return "-"
            if percent:
                return f"{value:.1%}"
            return f"{value:.{digits}f}" if isinstance(value, (int, float)) else str(value)
        lines.append("| " + " | ".join([
            str(run.get("strategy")), str(run.get("scenario")), str(run.get("fixtures_dataset")),
            "áno" if run.get("supported") else "NIE",
            num(timeline.get("discovery_complete_sec")), num(timeline.get("first_markets_snapshot_sec")),
            num(coverage.get("detail_frac"), percent=True),
            num(coverage.get("detail_at_frac"), percent=True),
            num(coverage.get("overview_frac"), percent=True),
            num(rates.get("req_per_sec"), 2), num(rates.get("wire_mb_per_sec"), 3),
            str(rates.get("throttled_429")), str(fivexx),
            num(fresh.get("stale_all"), percent=True), num(fresh.get("stale_overview"), percent=True),
            num(fresh.get("stale_1h"), percent=True), num(ages.get("p50"), 0), num(ages.get("p95"), 0),
            num(resources.get("client_cpu_sec"), 1), num(resources.get("client_rss_mb"), 0),
        ]) + " |")
    print("\n".join(lines))
    return 0


def selftest_command(args: argparse.Namespace) -> int:
    """Overí konzistenciu mocku: detail vs. overview vs. deterministická pravda."""
    import requests

    cfg = benchmock.MockConfig(fixtures=args.fixtures, time_scale=args.time_scale,
                               seed=args.seed, fixtures_dir=args.fixtures_dir or "")
    base_url, handle = benchmock.start_server(cfg, timeout=120.0)
    failures: list[str] = []
    checks = 0

    def check(condition: bool, message: str) -> None:
        nonlocal checks
        checks += 1
        if not condition:
            failures.append(message)

    try:
        # 1) priama regresia prepisu slotov: dĺžky sa menia (OPEN<->SUSPENDED, 9.99->10.5)
        sample = '{"id":"x","outcomes":[{"id":"o0","odds":1.86,"displayType":"OPEN"}]}'
        o_start = sample.index("1.86")
        d_start = sample.index('"OPEN"')
        body = benchmock._MarketBody("x", "ufo:mtyp:0w-00", ["o0"], sample,
                                     [[o_start, len("1.86"), d_start, len('"OPEN"')]])
        slot_ok = True
        for odds, display in ((9.99, "OPEN"), (10.5, "SUSPENDED"), (1.02, "OPEN"),
                              (123.45, "SUSPENDED"), (1.86, "OPEN")):
            body.patch(0, odds, display)
            try:
                parsed = json.loads(body.text)
            except ValueError:
                slot_ok = False
                break
            outcome = parsed["outcomes"][0]
            if outcome["odds"] != odds or outcome["displayType"] != display:
                slot_ok = False
                break
        check(slot_ok, f"prepis slotov trhu rozbije JSON/dlzky: {body.text}")

        # 2) stres: veľa zmien a suspendov musí vygenerovať stále platný JSON
        stress = benchmock.MockConfig(fixtures=args.fixtures, seed=args.seed, time_scale=20.0,
                                      fixtures_dir=cfg.fixtures_dir, rates=((None, 120.0),),
                                      odds_amp=0.25, suspend_prob=0.5, latency_base_ms=0.0,
                                      latency_jitter_ms=0.0, gzip=False)
        stress_url, stress_handle = benchmock.start_server(stress, timeout=120.0)
        try:
            stress_meta = stress_handle.meta()
            small = min(stress_meta["fixture"], key=lambda f: stress_meta["fixture"][f]["markets"])
            time.sleep(2.0)
            ok_json = True
            suspended = 0
            for _round in range(3):
                response = requests.get(stress_url + benchmock.DETAIL_PATH.format(fid=small),
                                        timeout=30)
                try:
                    payload = response.json()
                except ValueError:
                    ok_json = False
                    break
                for market in payload:
                    for outcome in market["outcomes"]:
                        if not isinstance(outcome["odds"], (int, float)):
                            ok_json = False
                        if outcome["displayType"] == "SUSPENDED":
                            suspended += 1
                time.sleep(0.7)
            check(ok_json, "stresovy detail nie je platny JSON")
            check(suspended > 0, "stres nevygeneroval ziadny SUSPENDED stav")
        finally:
            stress_handle.stop()

        meta = handle.meta()
        fixtures_meta = meta.get("fixture") or {}
        fids = list(fixtures_meta)
        check(bool(fids), "dataset nemá zápasy")
        fid = fids[0]
        info = fixtures_meta[fid]
        send = time.time()
        response = requests.get(base_url + benchmock.DETAIL_PATH.format(fid=fid), timeout=30)
        recv = time.time()
        check(response.status_code == 200, f"detail {fid} vrátil {response.status_code}")
        markets = response.json()
        check(len(markets) == info["markets"],
              f"detail má {len(markets)} trhov, meta {info['markets']}")
        check(all(m["kind"] == "PREMATCH" for m in markets), "detail obsahuje LIVE trhy")
        check(all(m["fixtureId"] == fid for m in markets), "fixtureId v trhoch nesedí")
        bad_truth = 0
        for market in markets:
            for outcome in market["outcomes"]:
                low, _low_dt = handle.truth_at(fid, market["id"], outcome["id"], send)
                high, _high_dt = handle.truth_at(fid, market["id"], outcome["id"], recv)
                odds = outcome["odds"]
                if not isinstance(odds, (int, float)):
                    bad_truth += 1
                elif not (abs(float(odds) - low) < 1e-9 or abs(float(odds) - high) < 1e-9):
                    bad_truth += 1
        check(bad_truth == 0, f"{bad_truth} kurzov nesedí s pravdou v okne odpovede")
        # determinizmus: prepočet po vyčistení cache musí dať rovnaký výsledok
        market = markets[0]
        outcome = market["outcomes"][0]
        t_probe = recv + 3600.0
        first = handle.truth_at(fid, market["id"], outcome["id"], t_probe)
        handle.clear_truth_cache()
        second = handle.truth_at(fid, market["id"], outcome["id"], t_probe)
        check(first == second, f"pravda nie je deterministická: {first} != {second}")
        server_truth = requests.get(handle.root + "/__truth",
                                    params={"fixture": fid, "market": market["id"],
                                            "outcome": outcome["id"], "t": t_probe},
                                    timeout=30).json()
        check(abs(server_truth["odds"] - first[0]) < 1e-9 and server_truth["display"] == first[1],
              f"klientská pravda {first} != serverová {server_truth}")
        # overview: rovnaké trhy, typy podľa športu
        send2 = time.time()
        overview = requests.get(base_url + benchmock.OVERVIEW_PATH,
                                params={"fixtureIds": fid}, timeout=30).json()
        recv2 = time.time()
        check(fid in overview, "overview nevrátil kľúč pre existujúci zápas")
        items = overview.get(fid) or []
        check(len(items) == info["overview_markets"],
              f"overview má {len(items)} trhov, meta {info['overview_markets']}")
        check({m["marketTypeId"] for m in items} == set(info["overview_types"]),
              "overview typy nesedia s metom")
        detail_by_id = {m["id"]: m for m in markets}
        structure_ok = True
        odds_ok = True
        for item in items:
            original = detail_by_id.get(item["id"])
            if original is None:
                structure_ok = False
                continue
            if ([o["id"] for o in item["outcomes"]] != [o["id"] for o in original["outcomes"]]
                    or item["name"] != original["name"] or item["marketTypeId"] != original["marketTypeId"]):
                structure_ok = False
            for outcome, original_outcome in zip(item["outcomes"], original["outcomes"]):
                low, _ = handle.truth_at(fid, item["id"], outcome["id"], send2)
                high, _ = handle.truth_at(fid, item["id"], outcome["id"], recv2)
                value = float(outcome["odds"])
                if not (abs(value - low) < 1e-9 or abs(value - high) < 1e-9):
                    odds_ok = False
        check(structure_ok, "overview trhy nemajú rovnakú štruktúru ako detail")
        check(odds_ok, "overview kurzy nesedia s pravdou")
        # dávkovanie: tri zápisy parametra musia dať tie isté zápasy
        ids = fids[:2]
        variants = [
            {"fixtureIds": ",".join(ids)},
            {"fixtureIds": ids},
            {"fixtureIds[]": ids},
        ]
        keys = []
        for params in variants:
            payload = requests.get(base_url + benchmock.OVERVIEW_PATH, params=params, timeout=30).json()
            keys.append(sorted(payload))
            for one in ids:
                check(one in payload, f"dávka {params} neobsahuje {one}")
        check(keys[0] == keys[1] == keys[2], f"varianty dávky dávajú iné kľúče: {keys}")
        # neznáme ID
        unknown = "ufo:mtch:b99999"
        missing = requests.get(base_url + benchmock.DETAIL_PATH.format(fid=unknown), timeout=30)
        check(missing.status_code == 404, f"neznámy detail vrátil {missing.status_code}")
        overview_unknown = requests.get(base_url + benchmock.OVERVIEW_PATH,
                                        params={"fixtureIds": unknown}, timeout=30).json()
        check(unknown not in overview_unknown, "neznámy zápas je v overview")
        stats = handle.stats()
        check(stats["requests"] > 0, "server nepočíta požiadavky")
        check(stats["raw_bytes"] > 0 and stats["wire_bytes"] > 0, "server nepočíta bajty")
        handle.stop()
        check(not handle.alive(), "proces mocku sa neukončil")
    finally:
        if handle.alive():
            handle.stop()
    for line in failures:
        print(f"FAIL {line}")
    print(f"selftest: {checks - len(failures)}/{checks} kontrol OK")
    return 1 if failures else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m surebet.fortuna.bench",
                                     description="Benchmark PRE-MATCH enginu Fortuny (localhost mock).")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="zmeraj jednu stratégiu proti benchmocku")
    run.add_argument("--strategy", default="legacy", choices=sorted(STRATEGIES))
    run.add_argument("--scenario", default="strict", choices=sorted(SCENARIOS))
    run.add_argument("--fixtures", type=int, default=600)
    run.add_argument("--duration", type=float, default=150.0)
    run.add_argument("--cycle-sec", type=float, default=0.25)
    run.add_argument("--sample-sec", type=float, default=5.0)
    run.add_argument("--time-scale", type=float, default=20.0)
    run.add_argument("--seed", type=int, default=20261112)
    run.add_argument("--latency-ms", type=float, default=60.0)
    run.add_argument("--rate-limit", type=float, default=None)
    run.add_argument("--steady-frac", type=float, default=0.5)
    run.add_argument("--tracemalloc", action="store_true")
    run.add_argument("--no-gzip", action="store_true")
    run.add_argument("--label", default="")
    run.add_argument("--fixtures-dir", default=None, help="adresár fixtures (default: vedľa benchmock.py / env FORTUNA_BENCH_FIXTURES)")
    run.add_argument("--out", default=None)

    model = sub.add_parser("model", help="analytický kapacitný model")
    model.add_argument("--fixtures", type=int, default=2500)
    model.add_argument("--latency-ms", type=float, default=100.0)
    model.add_argument("--out", default=None)

    compare = sub.add_parser("compare", help="zlúč výsledné JSONy do markdown tabuľky")
    compare.add_argument("files", nargs="+")

    selftest = sub.add_parser("selftest", help="overí konzistenciu mocku")
    selftest.add_argument("--fixtures", type=int, default=50)
    selftest.add_argument("--time-scale", type=float, default=20.0)
    selftest.add_argument("--seed", type=int, default=20261112)
    selftest.add_argument("--fixtures-dir", default=None)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    # mock beží len na 127.0.0.1; proxy zo systému nesmie presmerovať lokálne požiadavky
    for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        os.environ.pop(name, None)
    os.environ["NO_PROXY"] = "127.0.0.1,localhost"
    os.environ["no_proxy"] = "127.0.0.1,localhost"
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    if args.command == "run":
        return run_command(args)
    if args.command == "model":
        return model_command(args)
    if args.command == "compare":
        return compare_command(args)
    if args.command == "selftest":
        return selftest_command(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
