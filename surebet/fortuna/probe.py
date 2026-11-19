"""Kontrolované overenie Fortuny na reálnom webe – spúšťa ČLOVEK až po schválení, nie testy.

Každý krok má tvrdý limit požiadaviek, pri 403/429/5xx (a v rampách aj pri timeoute) okamžite končí
(žiadne obchádzanie) a zapíše JSON report. Bez sieťových príkazov: `har` analyzuje nový HAR offline
(inventár typov trhov). Rozhodovacie funkcie (verdikty, odporúčania, plán krokov) sú čisté a testované
offline (`surebet/fortuna/tests_live.py`) – sem sa nič nedopĺňa odhadom.

    python -m surebet.fortuna.probe r1 --out /tmp/fortuna-r1.json                 # objavovanie (≈ 1 + 5 + 5 req)
    python -m surebet.fortuna.probe r2 --out /tmp/fortuna-r2.json                 # dávky prehľadu 2/10/20 (+50)
    python -m surebet.fortuna.probe r3 --out /tmp/fortuna-r3.json                 # PRE-MATCH detail (≈ 4 req / šport)
    python -m surebet.fortuna.probe r5 --minutes 10 --out /tmp/fortuna-r5.json    # LIVE runtime (REST + 1 WS)
    python -m surebet.fortuna.probe r9 --out /tmp/fortuna-r9.json                 # rampa REST kapacity (súbežnosť)
    python -m surebet.fortuna.probe r10 --hold 60 --out /tmp/fortuna-r10.json     # rampa odberov WS (1 spojenie)
    python -m surebet.fortuna.probe har assets/novy.har --out /tmp/typy.json      # offline, bez siete

R2 (dávky prehľadu): veľkosť 2 je kontrola; 10 a 20 sa púšťajú vždy, 50 len s `--max-batch 50`.
Každá dávka sa porovná so samostatnými odpoveďami pre tie isté id (množiny id trhov a výsledkov);
zmeny kurzov sa rátajú zvlášť (kurzy sa môžu pohnúť aj medzi požiadavkami). Odporúčanie:
`FORTUNA_OVERVIEW_BATCH` = najväčšia veľkosť s verdiktom ok (a bez chýb).

R9 (REST kapacita): kroky (súbežnosť, min. odstup) 1/0.5, 2/0.25, 4/0.125, 8/0.0625; v každom kroku M
detailov PRE-MATCH zápasov. Zastaví sa pri prvej 429/403/5xx/timeoute alebo keď p95 latencia presiahne
2× p95 prvého kroku. Odporúčanie (bezpečnostná rezerva, dokumentovaná v reporte): polovičná súbežnosť
a dvojnásobný odstup oproti poslednému čistému kroku – `FORTUNA_WORKERS` / `FORTUNA_MIN_INTERVAL`.

R10 (WS odbery): JEDNO spojenie, kroky 10/25/50/100/200/... (orezané dostupnými LIVE zápasmi a
`--max-subs`), v každom kroku sa drží `--hold` sekúnd. Sleduje ERROR rámce, odpojenie, prijaté rámce
a počty správ na topic. Zastaví sa pri ERROR/odpojení/tichom kroku (žiadne nové spojenia).
Odporúčanie: `FORTUNA_LIVE_MAX_FIXTURES` = posledný čistý krok.

Postup a vyhodnotenie: surebet/fortuna/README.md.
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import threading
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any, Callable, Sequence

from ..ingestion.transport import stomp
from ..ingestion.transport.http import Result
from .api import BASE, FortunaHTTP
from .live import _default_ws_factory, latency_stats
from .parse import parse_markets

try:                                       # websocket-client je voliteľný (injektovaný ws_factory ho nepotrebuje)
    import websocket as _websocket
    _RECV_TIMEOUTS: tuple = (TimeoutError, _websocket.WebSocketTimeoutException)
except ImportError:                        # pragma: no cover
    _websocket = None
    _RECV_TIMEOUTS = (TimeoutError,)

STOP_ERRORS = {"blocked", "rate_limited"}
R2_SIZES = (2, 10, 20)                   # veľkosti dávky prehľadu; 50 len s --max-batch 50
R9_STEPS = ((1, 0.5), (2, 0.25), (4, 0.125), (8, 0.0625))
R10_STEPS = (10, 25, 50, 100, 200, 400, 800)


class Stop(Exception):
    """403/429/5xx alebo vyčerpaný limit – koniec merania."""


def stop_reason(result: Result, timeouts: bool = False) -> str | None:
    """Prečo musí meranie skončiť (403/429/5xx, voliteľne timeout) alebo None."""
    if result.error in STOP_ERRORS or result.error == "paused":
        return f"{result.error} (HTTP {result.status})"
    if result.status is not None and result.status >= 500:
        return f"server_error (HTTP {result.status})"
    if result.error == "server_error":
        return "server_error"
    if timeouts and result.error == "timeout":
        return "timeout"
    return None


def body_bytes(data: Any) -> int:
    """Veľkosť tela odpovede v bajtoch (JSON UTF-8) – odhad, keď Result neuvádza bytes_body."""
    try:
        return len(json.dumps(data, ensure_ascii=False).encode("utf-8"))
    except (TypeError, ValueError):
        return 0


def result_bytes(result: Result) -> int:
    """Zmeraná veľkosť tela (keď ju klient uvádza), inak odhad z JSON."""
    return int(getattr(result, "bytes_body", 0) or 0) or body_bytes(result.data)


class Probe:
    def __init__(self, http: FortunaHTTP, max_requests: int, stop_on_timeout: bool = False):
        self.http, self.max_requests = http, max_requests
        self.stop_on_timeout = stop_on_timeout
        self.log: list[dict] = []
        self._lock = threading.Lock()      # get() môže volať viac vlákien (rampy)

    def get(self, path: str, params: Any = None, endpoint: str = "probe") -> Result:
        with self._lock:
            if len(self.log) >= self.max_requests:
                raise Stop(f"limit {self.max_requests} požiadaviek")
        result = self.http.get(path, params, endpoint)
        with self._lock:
            self.log.append({"path": path, "params": params, "status": result.status, "error": result.error,
                             "elapsed": round(result.elapsed, 3)})
        reason = stop_reason(result, timeouts=self.stop_on_timeout)
        if reason:
            raise Stop(f"{path}: {reason} – meranie zastavené")
        return result


def _sports(p: Probe, wanted: list[str], top: int) -> list[dict]:
    r = p.get("/structure/api/v1_0/sports", {"timeFilter": "all"}, "sports")
    sports = r.data if r.ok and isinstance(r.data, list) else []
    if wanted:
        return [s for s in sports if s.get("id") in wanted]
    with_matches = [s for s in sports if "MATCHES" in (s.get("features") or []) and s.get("fixturesCount")]
    return sorted(with_matches, key=lambda s: -s["fixturesCount"])[:top]


def _tournaments(p: Probe, sport_id: str) -> dict:
    r = p.get(f"/structure/api/v1_0/sport/{sport_id}/tournaments", {"categories": "true", "timeFilter": "all"},
              "tournaments")
    return r.data if r.ok and isinstance(r.data, dict) else {}


def _matches(p: Probe, tid: str) -> dict:
    r = p.get(f"/structure/api/v1_0/tournament/{tid}/matches", {"timeFilter": "all"}, "matches")
    return r.data if r.ok and isinstance(r.data, dict) else {}


def _first_prematch(p: Probe, sport: dict) -> tuple[dict | None, dict]:
    tours = _tournaments(p, sport["id"])
    for t in tours.get("tournaments", []):
        if t.get("fixturesCount") and "MATCHES" in (t.get("features") or []):
            m = _matches(p, t["id"])
            fx = next((f for f in m.get("fixtures", []) if f.get("kind") == "PREMATCH"), None)
            return fx, {"tournament": t["id"], "declared": t.get("fixturesCount"), "received": len(m.get("fixtures", []))}
    return None, {}


def r1(p: Probe, sports: list[str], top: int, matches: int) -> dict:
    """Objavovanie: počty turnajov a zápasov oproti deklarovaným (porovnať s webom)."""
    out = []
    for s in _sports(p, sports, top):
        data = _tournaments(p, s["id"])
        tours = data.get("tournaments", [])
        checks = []
        for t in [t for t in tours if t.get("fixturesCount") and "MATCHES" in (t.get("features") or [])][:matches]:
            m = _matches(p, t["id"])
            checks.append({"tournament": t["id"], "name": t.get("name"), "declared": t.get("fixturesCount"),
                           "received": len(m.get("fixtures", [])), "outrights_feature": "OUTRIGHTS" in (t.get("features") or []),
                           "kinds": dict(Counter(f.get("kind") for f in m.get("fixtures", [])))})
        out.append({"sport": s["id"], "name": s.get("name"), "sport_count": s.get("fixturesCount"),
                    "tournaments": len(tours), "sum_tournament_counts": sum(t.get("fixturesCount") or 0 for t in tours),
                    "non_match_tournaments": sum(1 for t in tours if "MATCHES" not in (t.get("features") or [])),
                    "match_checks": checks})
    return {"sports": out}


def _prematch_ids(p: Probe, sports: list[str], wanted: int) -> list[str]:
    """ID PRE-MATCH zápasov z objavovania (najviac `wanted`, v rámci limitu požiadaviek)."""
    ids: list[str] = []
    for sport in _sports(p, sports, 3):
        for tournament in _tournaments(p, sport["id"]).get("tournaments", []):
            if len(ids) >= wanted or not tournament.get("fixturesCount"):
                continue
            for item in _matches(p, tournament["id"]).get("fixtures", []):
                if item.get("kind") == "PREMATCH" and isinstance(item.get("id"), str) and item["id"] not in ids:
                    ids.append(item["id"])
                    if len(ids) >= wanted:
                        break
        if len(ids) >= wanted:
            break
    return ids[:wanted]


def _live_fixture_ids(p: Probe, sports: list[str], wanted: int) -> list[str]:
    """ID LIVE zápasov z objavovania (najviac `wanted`); použité pri rampe odberov WS."""
    result = p.get("/structure/api/v1_0/live/sports", {"timeFilter": "live"}, "live-sports")
    raw = result.data if result.ok and isinstance(result.data, list) else []
    found = [sport for sport in raw if not sports or sport.get("id") in sports]
    ids: list[str] = []
    for sport in sorted(found, key=lambda s: -(s.get("fixturesCount") or 0)):
        if len(ids) >= wanted:
            break
        listed = p.get(f"/structure/api/v1_0/live/sport/{sport['id']}/tournaments",
                       {"categories": "true", "timeFilter": "live"}, "live-tournaments")
        tournaments = (listed.data or {}).get("tournaments", []) if listed.ok else []
        for tournament in tournaments:
            if len(ids) >= wanted:
                break
            if not tournament.get("fixturesCount"):
                continue
            matches = p.get(f"/structure/api/v1_0/live/tournament/{tournament['id']}/matches",
                            {"timeFilter": "live"}, "live-matches")
            for item in (matches.data or {}).get("fixtures", []) if matches.ok else []:
                fid = item.get("id")
                if isinstance(fid, str) and fid not in ids:
                    ids.append(fid)
    return ids[:wanted]


def _overview_index(data: Any) -> dict[str, dict[str, dict[str, float | None]]]:
    """{fixtureId: {marketId: {outcomeId: odds}}} z odpovede prehľadu (odolné voči tvarom)."""
    out: dict[str, dict[str, dict[str, float | None]]] = {}
    if not isinstance(data, dict):
        return out
    for fid, markets in data.items():
        if not isinstance(fid, str) or not isinstance(markets, list):
            continue
        fixture: dict[str, dict[str, float | None]] = {}
        for market in markets:
            if not isinstance(market, dict) or not isinstance(market.get("id"), str):
                continue
            outcomes: dict[str, float | None] = {}
            for outcome in market.get("outcomes") or []:
                if not isinstance(outcome, dict) or not isinstance(outcome.get("id"), str):
                    continue
                odds = outcome.get("odds")
                outcomes[outcome["id"]] = float(odds) if isinstance(odds, (int, float)) else None
            fixture[market["id"]] = outcomes
        out[fid] = fixture
    return out


def overview_diff(single: dict, batch: dict) -> dict:
    """Porovná dávku so samostatnými odpoveďami: sadzby id trhov/výsledkov, zmeny kurzov zvlášť."""
    diff: dict[str, Any] = {"fixtures_missing": [], "fixtures_extra": [], "markets_missing": 0,
                            "markets_extra": 0, "outcomes_missing": 0, "outcomes_extra": 0,
                            "odds_changed": 0, "examples": []}
    def note(text: str) -> None:
        if len(diff["examples"]) < 5:
            diff["examples"].append(text)
    for fid, want in single.items():
        got = batch.get(fid)
        if got is None:
            diff["fixtures_missing"].append(fid)
            note(f"{fid}: zápas v dávke chýba")
            continue
        for mid, want_outcomes in want.items():
            if mid not in got:
                diff["markets_missing"] += 1
                note(f"{fid}/{mid}: trh chýba")
                continue
            for oid, want_odds in want_outcomes.items():
                if oid not in got[mid]:
                    diff["outcomes_missing"] += 1
                    note(f"{fid}/{mid}/{oid}: výsledok chýba")
                elif want_odds is not None and got[mid][oid] is not None and got[mid][oid] != want_odds:
                    diff["odds_changed"] += 1
                    note(f"{fid}/{mid}/{oid}: {want_odds} -> {got[mid][oid]}")
            diff["outcomes_extra"] += len(set(got[mid]) - set(want_outcomes))
        diff["markets_extra"] += len(set(got) - set(want))
    diff["fixtures_extra"] = sorted(set(batch) - set(single))
    diff["fixtures_missing"] = sorted(diff["fixtures_missing"])
    diff["ok"] = not (diff["fixtures_missing"] or diff["fixtures_extra"] or diff["markets_missing"]
                       or diff["markets_extra"] or diff["outcomes_missing"] or diff["outcomes_extra"])
    return diff


def r2(p: Probe, fixture_ids: list[str], n: int, max_batch: int = 20) -> dict:
    """Dávkovanie prehľadu: veľkosti 2 (kontrola), 10, 20 (50 len s --max-batch 50) proti samostatným
    odpoveďami pre tie isté id. Verdikt stojí na množinách id trhov a výsledkov; zmeny kurzov sa rátajú
    zvlášť (kurzy sa medzi požiadavkami môžu pohnúť). `FORTUNA_OVERVIEW_BATCH` = najväčšia veľkosť s ok."""
    sizes = [size for size in R2_SIZES if size <= max_batch]
    if max_batch >= 50:
        sizes.append(50)
    ids = list(fixture_ids[:n]) if fixture_ids else _prematch_ids(p, [], n)
    report: dict[str, Any] = {"fixtures": ids, "sizes": {}, "single_latency_ms": None, "single_bytes": 0}
    if not ids:
        report["error"] = "žiadne PRE-MATCH id (--fixtures alebo objavovanie)"
        return report
    single: dict[str, dict] = {}
    single_latencies: list[float] = []
    try:
        for fid in ids:
            result = p.get("/markets/api/v1_0/fixtures/markets/overview", {"fixtureIds": fid}, "overview")
            single.update(_overview_index(result.data))
            single_latencies.append(result.elapsed * 1000.0)
            report["single_bytes"] += result_bytes(result)
        report["single_latency_ms"] = latency_stats(single_latencies)
        for size in sizes:
            chunks = [ids[i:i + size] for i in range(0, len(ids), size)]
            if not chunks:
                continue
            steps = []
            for chunk in chunks:
                result = p.get("/markets/api/v1_0/fixtures/markets/overview",
                               {"fixtureIds": ",".join(chunk)}, "overview")
                batch = _overview_index(result.data) if result.ok else {}
                diff = overview_diff({fid: single.get(fid, {}) for fid in chunk},
                                     {fid: batch.get(fid, {}) for fid in chunk})
                steps.append({"fixtures": len(chunk), "status": result.status, "error": result.error,
                              "elapsed_ms": round(result.elapsed * 1000.0, 1), "bytes": result_bytes(result),
                              **diff})
            errors = [step["error"] for step in steps if step["error"] is not None]
            latencies = [step["elapsed_ms"] for step in steps if step["error"] is None]
            verdict = "error" if errors else ("ok" if all(step["ok"] for step in steps) else "mismatch")
            report["sizes"][size] = {
                "verdict": verdict, "steps": steps, "errors": errors,
                "latency_ms": latency_stats(latencies), "bytes": sum(step["bytes"] for step in steps),
                "odds_changed": sum(step["odds_changed"] for step in steps),
                "fixtures": sum(step["fixtures"] for step in steps)}
    except Stop as exc:                    # 403/429/5xx: report nesie, čo sa stihlo
        report["stopped"] = str(exc)
    clean = [size for size, data in report["sizes"].items() if data["verdict"] == "ok"]
    report["recommendation"] = {"overview_batch": max(clean) if clean else None,
                                 "note": "dávka je bezpečná len pre veľkosti s verdiktom ok"}
    return report


def _inventory(markets: list) -> list[dict]:
    seen: dict[str, dict] = {}
    for m in markets:
        row = seen.setdefault(m.market_type_id or "?", {"market_type": m.market_type_id, "name": m.market_type_name,
                                                        "group": m.synthetic_group_key, "markets": 0, "outcome_names": set(),
                                                        "example": m.name})
        row["markets"] += 1
        row["outcome_names"].update(o.name for o in m.outcomes)
    return [dict(r, outcome_names=sorted(r["outcome_names"])[:12]) for r in seen.values()]


def r3(p: Probe, sports: list[str], top: int) -> dict:
    """PRE-MATCH detail: funguje /fixture/{id}/markets aj pre PRE-MATCH? Je prehľad podmnožinou detailu?"""
    out = []
    for s in _sports(p, sports, top):
        fx, info = _first_prematch(p, s)
        if not fx:
            out.append({"sport": s["id"], "error": "žiadny PRE-MATCH zápas"})
            continue
        d = p.get(f"/markets/api/v1_0/fixture/{fx['id']}/markets", None, "detail")
        o = p.get("/markets/api/v1_0/fixtures/markets/overview", {"fixtureIds": fx["id"]}, "overview")
        dm, d_issues = parse_markets(d.data, "REST", "detail", d.finished_at) if d.ok else ([], None)
        om, _ = parse_markets((o.data or {}).get(fx["id"], []), "REST", "overview", o.finished_at) if o.ok else ([], None)
        out.append({"sport": s["id"], "name": s.get("name"), "fixture": fx["id"], "fixture_name": fx.get("name"), **info,
                    "detail_status": d.status, "detail_error": d.error, "detail_markets": len(dm),
                    "detail_outcomes": sum(len(m.outcomes) for m in dm),
                    "detail_issues": d_issues.as_dict() if d_issues else None,
                    "overview_markets": len(om),
                    "overview_subset_of_detail": {m.id for m in om} <= {m.id for m in dm} if dm else None,
                    "market_types": _inventory(dm or om)})
    return {"sports": out}


def r5(http: FortunaHTTP, ws_base: str, minutes: float, sports: tuple[str, ...], max_fixtures: int) -> dict:
    """LIVE: spustí runtime (REST objavovanie + snímky + 1 WebSocket) na obmedzený čas a zbiera stav."""
    from .live import FortunaLive, LiveSync
    sync = LiveSync(sports=sports)
    rt = FortunaLive(http, sync, ws_base=ws_base, info_url=None, sports=sports, max_fixtures=max_fixtures)
    samples = []
    rt.start()
    try:
        end = time.time() + minutes * 60
        while time.time() < end:
            time.sleep(10)
            st = rt.status()
            samples.append({"t": round(time.time(), 1), "status": st, "usable": len(rt.views())})
            if http.paused():
                break
    finally:
        rt.stop()
    return {"samples": samples, "final": samples[-1] if samples else None}


def http_for_step(base: str, in_flight: int, interval: float, timeout: float = 15.0) -> FortunaHTTP:
    """Klient pre jeden krok rampy; `max_in_flight` použije, len ak ho verzia klienta pozná."""
    kwargs: dict[str, Any] = {"lane": f"probe-r9-{in_flight}", "timeout": timeout, "block_pause": 3600}
    try:
        return FortunaHTTP(base, interval, max_in_flight=in_flight, **kwargs)
    except TypeError:                      # starší klient bez semaforu – kroky riadi len odstup
        return FortunaHTTP(base, interval, **kwargs)


def ramp_verdict(step: dict, baseline_p95_ms: float | None, factor: float = 2.0) -> str:
    """Verdikt jedného kroku rampy: stopped / error / degraded / ok."""
    if step.get("stopped"):
        return "stopped"
    if step.get("errors"):
        return "error"
    p95 = step.get("p95_ms")
    if baseline_p95_ms is not None and p95 is not None and p95 > factor * baseline_p95_ms:
        return "degraded"
    return "ok"


def ramp_recommendation(steps: Sequence[dict]) -> dict:
    """Posledný čistý krok + odporúčanie s bezpečnostnou rezervou (polovica súbežnosti, 2× odstup)."""
    clean = [step for step in steps if step.get("verdict") == "ok"]
    if not clean:
        return {"last_clean": None, "workers": None, "min_interval": None, "capped": False,
                "reason": "žiadny čistý krok – kapacitu nezvyšovať"}
    last = clean[-1]
    capped = last is steps[-1]
    return {"last_clean": {"in_flight": last["in_flight"], "min_interval": last["min_interval"]},
            "workers": max(1, int(last["in_flight"]) // 2),
            "min_interval": round(float(last["min_interval"]) * 2.0, 4), "capped": capped,
            "reason": ("posledný čistý krok = strop rampy; pred zvýšením zváž vyšší strop" if capped
                       else f"zastavené na kroku {last['in_flight']}/{last['min_interval']}"),
            "note": "odporúčanie = polovica súbežnosti a dvojnásobný odstup posledného čistého kroku"}


def _ramp_step(http: Any, ids: Sequence[str], count: int, in_flight: int, interval: float,
               clock: Callable[[], float]) -> dict:
    """Jeden krok rampy: `count` detailov pri danej súbežnosti; meria latencie, telá a chyby."""
    results: list[Result] = []
    stopped: str | None = None
    with ThreadPoolExecutor(max_workers=max(1, in_flight)) as pool:
        submitted = min(count, max(1, in_flight))
        pending = {pool.submit(http.get, f"/markets/api/v1_0/fixture/{ids[i % len(ids)]}/markets",
                               None, "detail") for i in range(submitted)}
        while pending:
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                result = future.result()
                results.append(result)
                if stopped is None:
                    stopped = stop_reason(result, timeouts=True) or (result.error if not result.ok else None)
            if stopped:
                continue                 # dobehnú len už rozbehnuté požiadavky, frontu nedopĺňame
            for _ in range(min(len(done), count - submitted)):
                pending.add(pool.submit(http.get,
                                        f"/markets/api/v1_0/fixture/{ids[submitted % len(ids)]}/markets",
                                        None, "detail"))
                submitted += 1
    latencies = [r.elapsed * 1000.0 for r in results if r.ok]
    stats = latency_stats(latencies)
    return {"in_flight": in_flight, "min_interval": interval, "requests": len(results),
            "ok": len(latencies), "errors": dict(Counter(r.error for r in results if not r.ok)),
            "stopped": stopped, "bytes_body": sum(result_bytes(r) for r in results),
            "p50_ms": stats["p50"], "p95_ms": stats["p95"], "max_ms": stats["max"],
            "at": round(clock(), 3)}


def run_ramp(fixture_ids: Sequence[str], per_step: int = 6,
             steps: Sequence[tuple[int, float]] = R9_STEPS, max_requests: int = 60,
             http_factory: Callable[[int, float], Any] | None = None,
             clock: Callable[[], float] = time.time) -> dict:
    """Rampová miera kapacity REST detailov: kroky (súbežnosť, odstup) nad vzorkou PRE-MATCH zápasov.

    Končí pri prvej 429/403/5xx/timeoute, pri p95 > 2× p95 prvého kroku alebo pri tvrdom strope
    požiadaviek. `http_factory(in_flight, interval)` je injektovateľná (testy bežia offline).
    """
    ids = [fid for fid in fixture_ids if fid]
    rounded = [(int(n), float(iv)) for n, iv in steps]
    out: dict[str, Any] = {"fixtures": ids, "per_step": int(per_step), "steps": [],
                           "max_requests": int(max_requests), "requests": 0,
                           "plan": [{"in_flight": n, "min_interval": iv} for n, iv in rounded]}
    if not ids:
        out["error"] = "žiadne PRE-MATCH id (--fixtures alebo objavovanie)"
        out["recommendation"] = ramp_recommendation([])
        return out
    baseline: float | None = None
    for in_flight, interval in rounded:
        if out["requests"] >= max_requests:
            out["stopped"] = f"limit {max_requests} požiadaviek"
            break
        budget = min(int(per_step), max_requests - out["requests"])
        if budget <= 0:
            out["stopped"] = f"limit {max_requests} požiadaviek"
            break
        http = http_factory(in_flight, interval) if http_factory else http_for_step("", in_flight, interval)
        step = _ramp_step(http, ids, budget, in_flight, interval, clock)
        out["requests"] += step["requests"]
        step["verdict"] = ramp_verdict(step, baseline)
        if baseline is None and step["ok"]:
            baseline = step["p95_ms"]
        out["steps"].append(step)
        if step["verdict"] != "ok":
            out["stopped"] = step["stopped"] or ("p95 > 2x prvý krok" if step["verdict"] == "degraded"
                                                  else str(step["errors"]))
            break
    out["baseline_p95_ms"] = baseline
    out["recommendation"] = ramp_recommendation(out["steps"])
    return out


def r9(p: Probe, fixture_ids: list[str], per_step: int, max_requests: int, timeout: float = 15.0,
       steps: Sequence[tuple[int, float]] = R9_STEPS,
       http_factory: Callable[[int, float], Any] | None = None) -> dict:
    """Rampa REST kapacity na PRE-MATCH detailoch (vlastný klient na krok = vlastný odstup a súbežnosť)."""
    ids = list(fixture_ids[:max(per_step, 8)]) if fixture_ids else _prematch_ids(p, [], 8)
    base = getattr(p.http, "base", "")
    factory = http_factory or (lambda n, iv: http_for_step(base, n, iv, timeout))
    budget = max(1, min(int(max_requests), p.max_requests - len(p.log)))
    return {"prematch_fixtures": ids, "budget": budget,
            **run_ramp(ids, per_step, steps, budget, factory)}


def ws_step_plan(available: int, max_subs: int) -> list[int]:
    """Kroky odberov WS: 10, 25, 50, ... orezené dostupnými LIVE zápasmi a `--max-subs`."""
    limit = max(0, min(int(available), int(max_subs)))
    if not limit:
        return []
    plan = [n for n in R10_STEPS if n <= limit]
    if not plan or plan[-1] != limit:
        plan.append(limit)
    return plan


def ws_verdict(steps: Sequence[dict]) -> dict:
    """Posledný čistý krok odberov a odporúčanie pre FORTUNA_LIVE_MAX_FIXTURES."""
    clean = [step for step in steps if step.get("verdict") == "ok"]
    stopped = next((step for step in steps if step.get("verdict") != "ok"), None)
    if not clean:
        return {"last_clean": None, "max_fixtures": None, "capped": False, "stop_reason": None,
                "reason": "žiadny čistý krok – odbery nezvyšovať"}
    last = clean[-1]
    capped = last is steps[-1]
    return {"last_clean": last["subscriptions"], "max_fixtures": last["subscriptions"],
            "capped": capped,
            "stop_reason": None if stopped is None else stopped.get("stop_reason"),
            "reason": ("posledný čistý krok = strop rampy; pred zvýšením zváž vyšší --max-subs"
                       if capped else f"zastavené pri {stopped['subscriptions'] if stopped else '?'} odberoch")}


def ws_step_result(subscriptions: int, hold: float, frames: int, messages: int, errors: int,
                   disconnected: str | None, hold_sec: float = 15.0) -> dict:
    """Verdikt jedného kroku: ok / error / disconnect / silent (ticho pri dosť dlhom kroku)."""
    if disconnected:
        verdict, reason = "disconnect", disconnected
    elif errors:
        verdict, reason = "error", f"{errors} ERROR rámov"
    elif frames == 0 and hold >= hold_sec:
        verdict, reason = "silent", f"žiadny rám za {hold:.0f} s"
    else:
        verdict, reason = "ok", None
    return {"subscriptions": int(subscriptions), "hold": hold, "frames": frames, "messages": messages,
            "errors": errors, "disconnected": disconnected, "verdict": verdict, "stop_reason": reason}


def ws_capacity(fixture_ids: Sequence[str], ws_url: str, steps: Sequence[int], hold: float,
                ws_factory: Callable[[str], Any], clock: Callable[[], float] = time.time,
                sleep: Callable[[float], None] = time.sleep, connect_timeout: float = 10.0,
                poll: float = 0.2) -> dict:
    """Rampa odberov na JEDNOM SockJS/STOMP spojení: pridáva odbery po krokoch a meria správanie.

    Nikdy neotvára ďalšie spojenie. Končí pri ERROR ráme, odpojení alebo tichom kroku."""
    topics = ["/topic/offer/sk/market." + fid for fid in fixture_ids]
    plan = [int(n) for n in steps if int(n) <= len(topics)]
    report: dict[str, Any] = {"url": ws_url, "available": len(topics), "plan": plan, "steps": []}
    if not plan:
        report["error"] = "žiadne topicy na odber"
        return report
    conn = ws_factory(ws_url)
    subscribed: dict[str, str] = {}
    per_topic: Counter = Counter()
    frame_count = 0
    try:
        try:
            conn.settimeout(1.0)
        except Exception:                 # fake spojenia to nemusia podporovať
            pass
        deadline = clock() + connect_timeout
        opened = False
        while clock() < deadline:
            try:
                raw = conn.recv()
            except _RECV_TIMEOUTS:
                sleep(poll)
                continue
            frame_count += 1
            kind, _payload = stomp.decode_sockjs(raw)
            if kind == "o":
                opened = True
                break
        if not opened:
            report["error"] = "SockJS spojenie sa neotvorilo"
            return report
        beat = 10000
        conn.send(stomp.sockjs_message([stomp.encode_frame(
            "CONNECT", {"accept-version": "1.2", "heart-beat": f"{beat},{beat}"})]))
        connected = False
        deadline = clock() + connect_timeout
        while clock() < deadline and not connected:
            try:
                raw = conn.recv()
            except _RECV_TIMEOUTS:
                sleep(poll)
                continue
            frame_count += 1
            for frame in _stomp_frames(raw):
                if frame.command == "CONNECTED":
                    connected = True
                elif frame.command == "ERROR":
                    report["error"] = frame.headers.get("message") or "STOMP ERROR"
                    return report
        if not connected:
            report["error"] = "CONNECTED neprišlo"
            return report
        for step in plan:
            errors = 0
            messages = 0
            disconnected: str | None = None
            step_frames = 0
            for index, topic in enumerate(topics[:step]):
                if topic in subscribed:
                    continue
                sub_id = f"probe-{step}-{index}"
                conn.send(stomp.sockjs_message([stomp.encode_frame(
                    "SUBSCRIBE", {"id": sub_id, "destination": topic})]))
                subscribed[topic] = sub_id
            end = clock() + hold
            while clock() < end:
                try:
                    raw = conn.recv()
                except _RECV_TIMEOUTS:
                    sleep(poll)
                    continue
                except Exception as exc:      # odpojenie/prerušenie = koniec merania
                    disconnected = f"{type(exc).__name__}: {exc}"
                    break
                frame_count += 1
                step_frames += 1
                kind, payload = stomp.decode_sockjs(raw)
                if kind == "c":
                    disconnected = f"close {payload}"
                    break
                if kind != "a":
                    continue
                for item in payload:
                    try:
                        frames = stomp.parse_stomp(item)
                    except ValueError as exc:
                        errors += 1
                        if len(report.setdefault("bad_frames", [])) < 20:
                            report["bad_frames"].append(str(exc))
                        continue
                    for frame in frames:
                        if frame.command == "MESSAGE":
                            messages += 1
                            destination = frame.headers.get("destination")
                            if destination:
                                per_topic[destination] += 1
                        elif frame.command == "ERROR":
                            errors += 1
            result = ws_step_result(step, hold, step_frames, messages, errors, disconnected)
            result["topics_with_messages"] = sum(1 for topic in subscribed if per_topic.get(topic))
            result["silent_topics_sample"] = sorted(t for t in subscribed if not per_topic.get(t))[:10]
            report["steps"].append(result)
            if result["verdict"] != "ok":
                break
    finally:
        try:
            conn.close()
        except Exception:                 # pragma: no cover
            pass
    report["frames"] = frame_count
    report["messages_per_topic"] = dict(per_topic.most_common(25))
    report["subscriptions"] = len(subscribed)
    report["recommendation"] = ws_verdict(report["steps"])
    return report


def _stomp_frames(raw: Any) -> list:
    """STOMP rámce zo SockJS správy (neznámy tvar = prázdny zoznam)."""
    kind, payload = stomp.decode_sockjs(raw)
    if kind != "a":
        return []
    out: list = []
    for item in payload:
        try:
            out.extend(stomp.parse_stomp(item))
        except ValueError:
            continue
    return out


def r10(p: Probe, sports: list[str], max_subs: int, hold: float, ws_base: str,
        ws_factory: Callable[[str], Any] | None = None, clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep) -> dict:
    """LIVE odbery: JEDNO spojenie, kroky 10/25/50/...; ERROR alebo odpojenie = koniec merania."""
    ids = _live_fixture_ids(p, sports, max_subs)
    steps = ws_step_plan(len(ids), max_subs)
    report: dict[str, Any] = {"live_fixtures": ids, "plan": steps}
    if not steps:
        report["error"] = "žiadne LIVE zápasy na odber"
        report["recommendation"] = ws_verdict([])
        return report
    url = (ws_base.rstrip("/") + f"/{random.randint(100, 999)}/"
           + "".join(random.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(8)) + "/websocket")
    report.update(ws_capacity(ids, url, steps, hold, ws_factory or _default_ws_factory, clock, sleep))
    return report


def har(path: Path) -> dict:
    """Offline: inventár typov trhov z nového HAR (pre doplnenie pravidiel normalizácie)."""
    entries = json.loads(path.read_text(encoding="utf-8"))["log"]["entries"]
    markets = []
    for e in entries:
        url = e["request"]["url"]
        text = e["response"]["content"].get("text")
        if e["response"]["status"] != 200 or not text or "/markets/api/" not in url:
            continue
        try:
            body = json.loads(text)
        except ValueError:
            continue
        items = body if isinstance(body, list) else [m for v in body.values() if isinstance(v, list) for m in v] \
            if isinstance(body, dict) else []
        markets += parse_markets(items, "REST", "har", 0.0)[0]
    by_sport: dict[str, list] = {}
    for m in markets:
        by_sport.setdefault((m.market_type_id or "?").split(":")[-1].split("-")[0], []).append(m)
    return {"markets": len(markets), "by_sport_prefix": {k: _inventory(v) for k, v in sorted(by_sport.items())}}


def _ramp_steps(text: str) -> tuple[tuple[int, float], ...]:
    """--ramp "1:0.5,2:0.25" -> ((1, 0.5), (2, 0.25)); prázdne = R9_STEPS."""
    if not text.strip():
        return R9_STEPS
    out: list[tuple[int, float]] = []
    for part in text.split(","):
        count, _, interval = part.partition(":")
        out.append((int(count), float(interval or "0.5")))
    return tuple(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Kontrolované overenie Fortuny (spúšťa človek)")
    ap.add_argument("step", choices=["r1", "r2", "r3", "r5", "r9", "r10", "har"])
    ap.add_argument("har_file", nargs="?", type=Path)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--base", default=BASE)
    ap.add_argument("--ws-base", default="wss://ws-offer.ifortuna.sk/stomp")
    ap.add_argument("--sports", default="", help="ID športov čiarkou (prázdne = najväčšie)")
    ap.add_argument("--top", type=int, default=5)
    ap.add_argument("--matches", type=int, default=1, help="r1: koľko turnajov na šport overiť")
    ap.add_argument("--fixtures", default="", help="r2/r9: ID zápasov čiarkou")
    ap.add_argument("--n", type=int, default=20, help="r2: koľko PRE-MATCH zápasov vzorkovať")
    ap.add_argument("--max-batch", type=int, default=20, help="r2: najväčšia dávka (50 len výslovne)")
    ap.add_argument("--per-step", type=int, default=6, help="r9: detailov v každom kroku rampy")
    ap.add_argument("--ramp", default="", help="r9: kroky 'súbežnosť:odstup,..' (prázdne = predvolené)")
    ap.add_argument("--hold", type=float, default=60.0, help="r10: koľko sekúnd držať každý krok")
    ap.add_argument("--max-subs", type=int, default=200, help="r10: strop odberov")
    ap.add_argument("--timeout", type=float, default=15.0, help="r9: timeout detailu (s)")
    ap.add_argument("--minutes", type=float, default=10)
    ap.add_argument("--max-fixtures", type=int, default=20)
    ap.add_argument("--max-requests", type=int, default=120, help="tvrdý strop požiadaviek")
    ap.add_argument("--interval", type=float, default=1.0, help="min. odstup requestov (s)")
    args = ap.parse_args(argv)
    sports = [s for s in args.sports.split(",") if s]
    fixtures = [f for f in args.fixtures.split(",") if f]
    report: dict = {"step": args.step, "started": time.time()}
    code = 0
    if args.step == "har":
        if not args.har_file:
            ap.error("har potrebuje cestu k súboru")
        report.update(har(args.har_file))
    else:
        http = FortunaHTTP(args.base, args.interval, lane="probe", block_pause=3600)
        p = Probe(http, args.max_requests, stop_on_timeout=args.step == "r9")
        try:
            if args.step == "r1":
                report.update(r1(p, sports, args.top, args.matches))
            elif args.step == "r2":
                report.update(r2(p, fixtures, args.n, args.max_batch))
            elif args.step == "r3":
                report.update(r3(p, sports, args.top))
            elif args.step == "r9":
                report.update(r9(p, fixtures, args.per_step, args.max_requests, args.timeout,
                                 _ramp_steps(args.ramp)))
            elif args.step == "r10":
                report.update(r10(p, sports, args.max_subs, args.hold, args.ws_base))
            else:
                report.update(r5(http, args.ws_base, args.minutes, tuple(sports), args.max_fixtures))
        except Stop as e:
            report["stopped"] = str(e)
            code = 2
        if report.get("stopped"):
            code = 2
        report["requests"] = p.log
        report["http"] = http.stats()
    report["finished"] = time.time()
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=1, default=sorted), encoding="utf-8")
    print(f"report: {args.out}" + (f" (ZASTAVENÉ: {report['stopped']})" if report.get("stopped") else ""))
    return code


if __name__ == "__main__":
    sys.exit(main())
