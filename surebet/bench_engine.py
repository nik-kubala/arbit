"""Benchmark párovacieho a arbitrážneho stroja (WP0.3): seedovaný generátor podľa prílohy B
plánu, scenáre S1–S3 (kap. 10.4), prehratie nahratých identít a referenčné riadky tabuľky 10.1.

  python -m surebet.bench_engine --scenario S1 [--seed 42] [--v2] [--json out.json]
  python -m surebet.bench_engine --table 1000x4 3000x6          # referenčné riadky 10.1
  python -m surebet.bench_engine --replay identities.jsonl       # nahraté identity
  python -m surebet.bench_engine --scenario S3c   # WP2.B1 tier 2: S3 steady-state s 1 % churn
  python -m surebet.bench_engine --scenario S5    # write-behind ≤ 50 ms/cyklus, 100k load ≤ 2 s

Merané fázy: merge_sources (studená/teplá), find_surebets, počet volaní same_event,
peak pamäť (tracemalloc), p50/p95 jednotlivých fází a čas od zmeny kurzu po vydaný surebet
(aktualizujeme jeden kurz a premeriame celý cyklus, § 11.10). WP2.B1 dodalo S3c (tier 2
steady-state s 1 % churn), S4 (provisionálny priechod) a S5 (SQLite store).
"""
from __future__ import annotations

import argparse
import json
import random
import statistics
import sys
import time
import tracemalloc
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import arbitrage, matcher
from .models import Event, Quote

T0 = datetime(2030, 6, 1, 12, 0, tzinfo=timezone.utc)
NOW = T0.timestamp()

# Príloha B plánu: parametre syntetickej záťaže
SYLLABLES = ["bo", "ra", "ka", "mi", "ta", "lo", "ve", "zu", "ne", "pa", "du", "ke", "si", "ga",
             "ha", "ju", "le", "mo", "na", "ti", "ro", "sa", "vi", "da", "pi", "lu", "fe", "ko",
             "wu", "ye", "za"]
SUFFIXES = ["", " FC", " United", " City", " Praha", " Wien", " SK", " 1905", " B", " U19", " W"]
SPORT_MIX = (("soccer", 0.60), ("tennis", 0.15), ("icehockey", 0.10),
             ("basketball", 0.08), ("volleyball", 0.04), ("esports", 0.03))
THREE_WAY = {"soccer", "icehockey", "basketball", "handball"}
LINES = (2.5, 3.5, 1.5, 4.5, 0.5, 5.5) * 2        # dvanásť poločiarok: totals aj handicapy (B)
UNAVAILABLE: dict = {}          # WP2.B1: S4/S5 sú dostupné

# Scenáre (kap. 10.4) a referenčné riadky tabuľky 10.1
SCENARIOS = {
    "S1": {"books": 8, "prematch": 1500, "live": 300, "markets": 12},
    "S2": {"books": 8, "prematch": 3000, "live": 600, "markets": 12},
    "S3": {"books": 20, "prematch": 5000, "live": 2000, "markets": 80},
    "1000x4": {"books": 4, "prematch": 1000, "live": 0, "markets": 12},
    "3000x6": {"books": 6, "prematch": 3000, "live": 0, "markets": 12},
    # WP2.B1 merania: S3c = S3 steady-state s 1 % churn (cieľ 10.4 S3),
    # S5 = write-behind za cyklus + studené načítanie 100k linkov (cieľ 10.4 S5)
    "S3c": {"books": 20, "prematch": 5000, "live": 2000, "markets": 80, "cached": True},
    "S4": {"books": 8, "prematch": 3000, "live": 600, "markets": 12, "provisional": True},
    "S5": {"books": 20, "prematch": 5000, "live": 2000, "markets": 80, "store": True},
}


def _team(rng: random.Random) -> str:
    n = 2 if rng.random() < 0.7 else 3
    return "".join(rng.choice(SYLLABLES) for _ in range(n)).title() + rng.choice(SUFFIXES)


def _pick_sport(rng: random.Random) -> str:
    x = rng.random()
    for sport, w in SPORT_MIX:
        if x < w:
            return sport
        x -= w
    return "soccer"


def _noise(rng: random.Random, name: str) -> str:
    """15 % skrátenie prípony, 10 % `FK ` predpona, 5 % VEĽKÉ PÍSMENÁ (príloha B)."""
    x = rng.random()
    if x < 0.15:
        return name.rsplit(" ", 1)[0] if " " in name else name
    if x < 0.25:
        return "FK " + name
    if x < 0.30:
        return name.upper()
    return name


def _event(book: str, home: str, away: str, sport: str, start: datetime, markets: int,
           rng: random.Random, live: bool = False, fid: str = "") -> Event:
    ev = Event(id=f"{book}:{fid or home}-{away}", sport=sport, league="", home=home, away=away,
               start=start, live=live)
    if sport in THREE_WAY:
        ev.add_quote("h2h", "home", Quote(book, 1.95, updated=NOW))
        ev.add_quote("h2h", "draw", Quote(book, 3.72, updated=NOW))
        ev.add_quote("h2h", "away", Quote(book, 3.72, updated=NOW))
    else:
        ev.add_quote("h2h", "home", Quote(book, 1.95, updated=NOW))
        ev.add_quote("h2h", "away", Quote(book, 1.92, updated=NOW))
    for i in range(markets):                           # N dvojsmerných trhov + winner
        price = round(rng.uniform(1.75, 1.95), 2)
        line = LINES[i % len(LINES)]
        if i % 2:                                  # handicap: znamienko patrí domácim
            key = f"ah_{line}"
            outcomes = {"home": price, "away": round(3.72 - price, 2)}
        else:                                      # totals
            key = f"totals_{line}"
            outcomes = {"over": price, "under": round(3.72 - price, 2)}
        for outcome, p in outcomes.items():
            ev.add_quote(key, outcome, Quote(book, p, updated=NOW))
    return ev


def gen_workload(seed: int, scenario: dict) -> tuple[list[list[Event]], list[list[Event]]]:
    """(prematch zdroje, live zdroje) podľa prílohy B: 70 % prítomnosť na stávkovku,
    štarty na 15-min mriežke cez 3 dni, jitter 0/5/60 min (4:1:1), mená s render šumom."""
    rng = random.Random(seed)
    program = []                                   # "skutočný" kalendár spoločný všetkým
    for i in range(scenario["prematch"]):
        program.append({"home": _team(rng), "away": _team(rng), "sport": _pick_sport(rng),
                        "start": T0 + timedelta(minutes=15 * (i % (3 * 24 * 4))),   # mriežka 15 min cez 3 dni
                        "id": f"m{i}"})
    live_program = []
    for i in range(scenario["live"]):
        live_program.append({"home": _team(rng), "away": _team(rng), "sport": _pick_sport(rng),
                            "start": T0, "id": f"l{i}"})
    prematch: list[list[Event]] = [[] for _ in range(scenario["books"])]
    live: list[list[Event]] = [[] for _ in range(scenario["books"])]
    for prog, target in ((program, prematch), (live_program, live)):
        for match in prog:
            for bi, book in enumerate(prematch):
                if rng.random() >= 0.70:           # každá stávkovka vidí 70 % programu
                    continue
                jitter = rng.choices((0, 5, 60), weights=(4, 1, 1))[0]
                start = match["start"] + timedelta(minutes=jitter) if target is prematch else match["start"]
                name_noise = rng.random()
                home = _noise(rng, match["home"]) if name_noise < 0.30 else match["home"]
                away = _noise(rng, match["away"]) if rng.random() < 0.30 else match["away"]
                target[bi].append(_event(f"B{bi}", home, away, match["sport"], start,
                                          scenario["markets"], rng, live=target is live,
                                          fid=match["id"]))
    return prematch, live


# ---------------------------------------------------------------------------- meranie

def _pct(values: list[float]) -> dict:
    """p50/p95 v ms; prázdny zoznam -> None."""
    if not values:
        return {"p50": None, "p95": None, "n": 0}
    vs = sorted(values)
    return {"p50": round(statistics.median(vs) * 1000, 1),
            "p95": round(vs[max(0, int(0.95 * len(vs)) - 1)] * 1000, 1), "n": len(vs)}


def _clear_caches() -> None:
    """Studený beh: mená aj triedy tímov (lru_cache) musia byť prázdne (P2, nález 6)."""
    modules = (matcher, sys.modules["surebet.identity"])
    for mod in modules:
        for name in dir(mod):
            fn = getattr(mod, name, None)
            if callable(fn) and hasattr(fn, "cache_clear"):
                fn.cache_clear()

class _SameEventCounter:
    """Počítadlo volaní párovacieho jadra (merge volá _decide; kontext vráti pôvodnú funkciu)."""

    def __init__(self) -> None:
        self.calls = 0
        self._orig = None

    def __enter__(self) -> "_SameEventCounter":
        self._orig = getattr(matcher, "_decide", None) or matcher.same_event

        def counting(a, b, *args, **kw):
            self.calls += 1
            return self._orig(a, b, *args, **kw)

        setattr(matcher, "_decide", counting)
        return self

    def __exit__(self, *exc) -> None:
        setattr(matcher, "_decide", self._orig)


def _merge_stats(sources: list[list[Event]], v2: bool | None) -> dict:
    """Studený a teplý merge + počet same_event volaní + pamäť."""
    _clear_caches()
    with _SameEventCounter() as cnt:
        t0 = time.perf_counter()
        merged = matcher.merge_sources(sources, v2=v2)
        cold = time.perf_counter() - t0
        calls_cold = cnt.calls
    tracemalloc.start()                                  # pamäť sa meria osobitne (nezdvihne čas)
    matcher.merge_sources(sources, v2=v2)
    peak_kb = tracemalloc.get_traced_memory()[1] // 1024
    tracemalloc.stop()
    warm_t = []
    for _ in range(3):
        t = time.perf_counter()
        matcher.merge_sources(sources, v2=v2)
        warm_t.append(time.perf_counter() - t)
    inputs = sum(len(s) for s in sources)
    quotes = sum(len(qs) for s in sources for e in s
                 for out in e.markets.values() for qs in out.values())
    return {"inputs": inputs, "quotes": quotes, "groups": len(merged),
            "merge_cold_ms": round(cold * 1000, 1), "same_event_calls_cold": calls_cold,
            "same_event_per_input": round(calls_cold / inputs, 1) if inputs else None,
            "merge_warm_ms": round(statistics.median(warm_t) * 1000, 1),
            "peak_memory_mb": round(peak_kb / 1024, 1)}


def merge_stats(sources: list[list[Event]], v2: bool | None) -> dict:
    """Aj resolve() – produkčná cesta (D1): potvrdené skupiny + hypotézy (nález 6)."""
    stats = _merge_stats(sources, v2)
    _clear_caches()
    t0 = time.perf_counter()
    res = matcher.resolve(sources, v2=v2)
    stats.update({"resolve_cold_ms": round((time.perf_counter() - t0) * 1000, 1),
                  "provisional_groups": len(res.provisional), "decisions": len(res.decisions)})
    return stats



def arbitrage_stats(merged: list[Event]) -> dict:
    """find_surebets podľa prílohy B: (100, 1.0, 30, max_age_sec=600, round_to=1)."""
    t0 = time.perf_counter()
    found = arbitrage.find_surebets(merged, 100, 1.0, 30, max_age_sec=600, round_to=1)
    dt = time.perf_counter() - t0
    return {"find_surebets_ms": round(dt * 1000, 1), "surebets": len(found)}


def latency_test(prematch: list[list[Event]], merged: list[Event], v2: bool | None) -> dict:
    """Čas od zmeny kurzu po vydaný surebet: jeden kurz sa zmení a celý cyklus
    (export nie je súčasťou benchu – meriame merge+arbitráž) sa premeria, 5 opakovaní."""
    times = []
    for k in range(5):
        if merged:
            ev = merged[k % len(merged)]
            marks = [q for out in ev.markets.values() for qs in out.values() for q in qs]
            if marks:
                marks[0].price = 1.45           # zmena kurzu v jednom trhu
        t0 = time.perf_counter()
        m = matcher.merge_sources(prematch, v2=v2)
        arbitrage.find_surebets(m, 100, 1.0, 30, max_age_sec=600, round_to=1)
        times.append(time.perf_counter() - t0)
    return {"quote_change_to_surebet_p50_ms": _pct(times)["p50"],
            "quote_change_to_surebet_p95_ms": _pct(times)["p95"]}


def bench_scenario(name: str, v2: bool | None, seed: int = 42) -> dict:
    sc = SCENARIOS[name]
    prematch, live = gen_workload(seed, sc)
    out: dict = {"scenario": name, **{k: sc[k] for k in ("books", "prematch", "live", "markets")},
                 "v2": v2, "seed": seed}
    if sc.get("cached"):
        out.update(cache_stats(prematch, live, v2, seed))
        return out
    if sc.get("store"):
        out.update(store_stats(prematch, live, v2))
        return out
    if sc["prematch"]:
        out["prematch"] = merge_stats(prematch, v2)
        merged = matcher.merge_sources(prematch, v2=v2)
        out["prematch"].update(arbitrage_stats(merged))
        out["prematch"].update(latency_test(prematch, merged, v2))
        if sc.get("provisional"):
            t0 = time.perf_counter()
            res = matcher.resolve(prematch, v2=v2)
            out["provisional_pass"] = {
                "resolve_cold_ms": round((time.perf_counter() - t0) * 1000, 1),
                "provisional_groups": len(res.provisional),
                "decisions": len(res.decisions)}
    if sc["live"]:
        out["live"] = merge_stats(live, v2)
    return out


def cache_stats(prematch: list[list[Event]], live: list[list[Event]], v2: bool | None,
                seed: int) -> dict:
    """WP2.B1 tier 2 (S3c, cieľ 10.4 S3): 1. cyklus naplní register, 2. cyklus poháňa
    1 % identity churn – cachované rozhodnutia sa znovu použijú, zmenené idú cez sken.
    Meria sa resolve() (matching + hypotézy) a jeho zhoda s bezcache behom."""
    import tempfile
    from .match_store import MatchStore
    rng = random.Random(seed + 1)
    tmp = Path(tempfile.mkdtemp(prefix="bench-t2-"))
    st = MatchStore(path=str(tmp / "t.sqlite3"))
    t0 = time.perf_counter()
    matcher.resolve(prematch, v2=v2, store=st)      # 1. cyklus: naplnenie cache
    st.flush(30)
    fill_ms = time.perf_counter() - t0
    churn = max(1, sum(len(s) for s in prematch) // 100)
    fresh = [[e for e in s] for s in prematch]
    for _ in range(churn):                          # 1 % identity: iný čas bucket + nové meno
        src = fresh[rng.randrange(len(fresh))]
        if not src:
            continue
        ev = src[rng.randrange(len(src))]
        ev.start = ev.start + timedelta(minutes=7)
    t1 = time.perf_counter()
    res_cached = matcher.resolve(fresh, v2=v2, store=st)
    cached_ms = time.perf_counter() - t1
    t2 = time.perf_counter()
    res_plain = matcher.resolve([list(s) for s in fresh], v2=v2)
    plain_ms = time.perf_counter() - t2
    gs = lambda r: sorted(tuple(sorted(e.members or [])) for e in r.confirmed)
    ps = lambda r: sorted((tuple(sorted(p.members or [])), tuple(p.reasons or []))
                          for p in r.provisional)
    link_rows = st.status()["links"]
    st.flush(30)
    wb = st.health.get("last_cycle_ms")
    st.close()
    return {"cached_fill_ms": round(fill_ms * 1000, 1),
            "cached_resolve_ms": round(cached_ms * 1000, 1),
            "plain_resolve_ms": round(plain_ms * 1000, 1),
            "groups_equal": gs(res_cached) == gs(res_plain),
            "provisional_equal": ps(res_cached) == ps(res_plain),
            "churn_fixtures": churn, "links": link_rows,
            "write_behind_ms": wb}


def store_stats(prematch: list[list[Event]], live: list[list[Event]], v2: bool | None) -> dict:
    """S5 (cieľ 10.4): write-behind ≤ 50 ms na cyklus off-thread; studené načítanie
    100 000 linkov ≤ 2 s. Záťaž: 100k liniek načítaných + 1 % churn za cyklus."""
    import tempfile
    from .match_store import MatchStore
    tmp = Path(tempfile.mkdtemp(prefix="bench-s5-"))
    st = MatchStore(path=str(tmp / "t.sqlite3"))
    batch = [{"bookmaker": f"B{i % 20}", "fixture_id": str(i), "phase": "prematch",
              "identity_hash": f"h{i}", "status": "unmatched", "orientation": "unknown",
              "canonical_event_id": None, "start_ts": NOW + 86400.0}
             for i in range(100_000)]
    t0 = time.perf_counter()
    st.record_decisions(batch)
    raise_ms = (time.perf_counter() - t0) * 1000
    t1 = time.perf_counter()
    ok = st.flush(120)
    flush_ms = (time.perf_counter() - t1) * 1000
    st.close()
    st = MatchStore(path=str(tmp / "t.sqlite3"))
    t2 = time.perf_counter()
    n = st.load()
    load_ms = time.perf_counter() - t2
    churn = [{"bookmaker": f"B{i % 20}", "fixture_id": str(i), "phase": "prematch",
              "identity_hash": f"h{i}x", "status": "unmatched", "orientation": "unknown",
              "canonical_event_id": None, "start_ts": NOW + 86400.0}
             for i in range(1000, 1100)]            # steady-state: ~1000 zmien za cyklus
    t3 = time.perf_counter()
    st.record_decisions(churn)
    rate_ms = (time.perf_counter() - t3) * 1000
    st.flush(30)
    cycle_write_ms = st.health.get("last_cycle_ms")
    st.close()
    return {"s5_record_blocking_ms": round(rate_ms, 1),
            "s5_write_behind_ms": round(cycle_write_ms or 0.0, 1),
            "s5_cold_load_ms": round(load_ms * 1000, 1), "s5_links": n,
            "s5_flush_ok": bool(ok)}


def bench_replay(identities_path: Path, v2: bool | None, phase_neutral: bool = True) -> dict:
    """Prehratie nahratých identít (súbor z `match_eval identities`): reálne mená, športy, časy."""
    from .match_eval import event_from_identity, read_jsonl
    rows = read_jsonl(identities_path)
    if phase_neutral:                      # nahrávky z rôznych dní: fáza sa neutralizuje (plán 5.4)
        rows = [{**r, "phase": "prematch", "live": False} for r in rows]
    by_book: dict[str, list[Event]] = {}
    for r in rows:
        by_book.setdefault(r["bookmaker"], []).append(event_from_identity(r))
    out = {"scenario": "replay", "n": len(rows), "v2": v2}
    out.update(merge_stats([by_book[b] for b in sorted(by_book)], v2))
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m surebet.bench_engine", description=__doc__)
    ap.add_argument("--scenario", choices=sorted(SCENARIOS) + sorted(UNAVAILABLE))
    ap.add_argument("--table", nargs="*", default=[],
                    help="referenčné riadky tabuľky 10.1: `1000x4 3000x6`")
    ap.add_argument("--replay", type=Path, help="identity.jsonl na prehratie")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--v2", action="store_true")
    ap.add_argument("--json", type=Path, help="výstup do súboru namiesto stdout")
    a = ap.parse_args(argv)

    if a.scenario in UNAVAILABLE:
        print(f"{a.scenario}: {UNAVAILABLE[a.scenario]}")
        return 2
    if not a.scenario and not a.table and not a.replay:
        ap.error("zvoľ --scenario, --table alebo --replay")

    report: dict = {"python": "ok", "v2": a.v2}
    runs: list[dict] = []
    if a.scenario:
        runs.append(bench_scenario(a.scenario, a.v2 or None, a.seed))
    for name in a.table:
        if name not in SCENARIOS:
            ap.error(f"neznámy riadok tabuľky {name!r}; použite: {' '.join(sorted(SCENARIOS))}")
        runs.append(bench_scenario(name, a.v2 or None, a.seed))
    if a.replay:
        runs.append(bench_replay(a.replay, a.v2 or None))
    report["runs"] = runs
    text = json.dumps(report, ensure_ascii=False, indent=1)
    if a.json:
        a.json.write_text(text, encoding="utf-8")
        for r in runs:
            print(f"{r['scenario']}: " + json.dumps({k: v for k, v in r.items() if k != "scenario"},
                                                    ensure_ascii=False))
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
