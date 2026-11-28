"""Native-phase probe pre Tipos a Fortunu: koľko stojí zber a normalizácia bez siete a bez stávkovky.

Opakovatelné meranie nad zaznamenanými odpoveďami – vhodné na porovnanie vetiev/commitov:

    python tools/native_phase_probe.py                # obe stávkovky, textový výstup
    python tools/native_phase_probe.py tipos --scale 6
    python tools/native_phase_probe.py fortuna --fixtures 2000 --json

Porovnanie baseline vs. optimalizovaná vetva tým istým skriptom – `surebet` sa importuje z `PYTHONPATH`
(alebo `--checkout`), fixtures sa berú z toho istého checkoutu, takže skript nikdy nemieša implementácie:

    PYTHONPATH=/cesta/baseline python tools/native_phase_probe.py both --json > baseline.json
    python tools/native_phase_probe.py both --json > new.json
    python tools/native_phase_probe.py tipos --checkout /cesta/baseline --json

`--scale` znásobí nahratý výrez ponuky Tipos (20 zápasov na šport) na veľkosť blízku plnej ponuke
(~1800 zápasov pri 12), `--page` nastaví stránkovanie. Merané fázy:
  decode      protobuf -> slovník (skutočné telá odpovedí, nie kópia)
  cycle       jeden prechod ponukou (dekódovanie stránok + porovnanie obsahu + uloženie stavu); pri scale > 1
              stránky nahradí `deepcopy` výrezu, `decode_ms` preto meria skutočné dekódovanie zvlášť
  collect     srdcový tep adaptéra (snapshot = normalizácia všetkých zápasov, potom len potvrdenia)
  mem         tracemalloc: ustálený stav a špička počas ďalšieho prechodu (graf držaný adaptérom)
  raw/norm    hĺbková veľkosť surového grafu v Item.token vs hotového kontraktu (Fixture) na zápas
  stop        Fortuna: čas `PrematchEngine.close()` -> návrat čakajúceho `run_cycle`

Bez siete, bez PulseScore, bez zápisu; hodiny sú injektované. `stop_ok=false` (baseline bez opravy close())
vypíše výsledky aj JSON, ale skončí exit kódom 1 – to je zámerný detektor regresie stop cesty.
"""
from __future__ import annotations

import argparse
import copy
import gc
import gzip
import json
import os
import statistics
import sys
import threading
import time
import tracemalloc

ROOT = ""                    # checkout, z ktorého sa importuje surebet; určí `_select_checkout()` v main
TIPOS_SPORTS = ("28", "31", "2", "5", "41", "43", "54", "42")


def _select_checkout(path: str | None = None) -> str:
    """Koreň checkoutu podľa importovaného `surebet` (PYTHONPATH / `--checkout` / tento skript).

    Fixtures aj kód tak patria tomu istému checkoutu – inak by baseline beh ticho importoval optimalizovanú
    implementáciu z tohto stromu."""
    global ROOT
    if path:
        sys.path.insert(0, os.path.abspath(path))
        import surebet                              # zlyhanie nech je vidieť: ticho merať iný strom je horšie
        if not os.path.abspath(surebet.__file__).startswith(os.path.abspath(path) + os.sep):
            raise SystemExit(f"--checkout {path}: surebet sa importoval z {surebet.__file__}")
    else:
        try:
            import surebet
        except ModuleNotFoundError:                 # spustené mimo checkoutu: použi strom tohto skriptu
            sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            import surebet
    ROOT = os.path.dirname(os.path.dirname(os.path.abspath(surebet.__file__)))
    return ROOT


def _deep_size(obj, seen=None) -> int:
    """Približná veľkosť objektu v pamäti (dict/list/slots rekurzívne, zdieľané objekty raz)."""
    if seen is None:
        seen = set()
    if isinstance(obj, (str, bytes, int, float, bool, type(None))):
        return sys.getsizeof(obj, 0)
    key = id(obj)
    if key in seen:
        return 0
    seen.add(key)
    size = sys.getsizeof(obj, 0)
    if isinstance(obj, dict):
        for k, v in obj.items():
            size += _deep_size(k, seen) + _deep_size(v, seen)
    elif isinstance(obj, (list, tuple, set, frozenset)):
        for v in obj:
            size += _deep_size(v, seen)
    elif hasattr(obj, "__dict__"):
        size += _deep_size(obj.__dict__, seen)
    else:
        for slot in getattr(type(obj), "__slots__", ()) or ():
            if isinstance(slot, str):
                size += _deep_size(getattr(obj, slot, None), seen)
    return size


def _median(values: list[float]) -> float:
    return statistics.median(values) if values else 0.0


# ---------------------------------------------------------------------------------------- Tipos

def _tipos_load(name: str) -> dict:
    with gzip.open(os.path.join(ROOT, "surebet", "bookmakers", "tipos", "fixtures", f"{name}.json.gz")) as fh:
        return json.loads(fh.read())


def _tree(rows) -> dict:
    """[(cesta, zápas)] -> strom kategórií v tvare odpovede GetWebStandardEvents."""
    sports = []
    for path, event in rows:
        node = {"Base": dict({k: v for k, v in path[-1].items() if k != "Events"}, Events=[event])}
        for base in reversed(path[:-1]):
            node = {"Base": {k: v for k, v in base.items() if k != "Events"}, "Categories": [node]}
        sports.append(node)
    return {"Categories": sports}


class _TiposClient:
    """Stránkovaný klient nad výrezom ponuky; každé volanie vráti nové objekty (ako protobuf dekódovanie)."""

    def __init__(self, rows: dict, categories: list, scale: int, page: int):
        self.rows = {sid: self._scale(list(rows[sid]), scale) for sid in rows}
        self.cats = [c for c in categories
                     if c.get("IsVirtual") or str(c["Base"]["Id"]) in rows]
        self.page, self.t, self.calls = page, 1794920764.98, 0

    @staticmethod
    def _scale(rows: list, scale: int) -> list:
        out = list(rows)
        for k in range(1, scale):
            out += [(path, {**copy.deepcopy(event), "Id": int(event["Id"]) * 1000 + k}) for path, event in rows]
        return out

    def categories(self):
        return copy.deepcopy(self.cats), self.t

    def events(self, category: str, games, top: int, skip: int):
        self.calls += 1
        rows = self.rows[category]
        page = rows[:1] if games is None else copy.deepcopy(rows[skip:skip + top])
        return {"EventTree": _tree(page), "AvailableGames": [], "UnpaginatedEventCount": len(rows)}, self.t

    def live(self):
        return [], self.t

    @staticmethod
    def stats() -> dict:
        return {}

    @staticmethod
    def live_token() -> str:
        return "probe"


def _tipos_adapter(client, page: int):
    from surebet.bookmakers.tipos.adapter import TiposAdapter

    return TiposAdapter(client, clock=lambda: client.t, threads=False, page=page, live_sec=0)


def tipos(scale: int, page: int, repeat: int) -> dict:
    from surebet.bookmakers.tipos import api

    res: dict = {"bookmaker": "tipos", "scale": scale, "page": page, "repeat": repeat}
    bodies, rows, cats = {}, {}, None
    for sport in TIPOS_SPORTS:
        rec = _tipos_load(f"events_{sport}")
        bodies[sport] = rec["response"]
        rows[sport] = list(api.walk(api.decode(rec["response"], "Events")["EventTree"]))
    cats = api.decode(_tipos_load("categories")["response"], "Cats")["Categories"]["Categories"]
    best = float("inf")
    for _ in range(3):
        started = time.perf_counter()
        for body in bodies.values():
            api.decode(body, "Events")
        best = min(best, time.perf_counter() - started)
    res["decode_ms"] = round(best * 1000, 2)
    res["fixtures"] = sum(len(v) for v in rows.values())

    client = _TiposClient(rows, cats, scale, page)
    adapter = _tipos_adapter(client, page)
    started = time.perf_counter()
    adapter.cycle()
    res["cycle_first_ms"] = round((time.perf_counter() - started) * 1000, 2)
    res["items"] = len(adapter._items["prematch"])
    assert res["items"] == res["fixtures"] * scale, (res["items"], res["fixtures"], scale)

    tokens = {fid: id(it.token) for fid, it in adapter._items["prematch"].items()}
    cycles = []
    for _ in range(repeat):
        client.t += 180
        started = time.perf_counter()
        adapter.cycle()
        cycles.append((time.perf_counter() - started) * 1000)
    res["cycle_ms"] = round(_median(cycles), 2)
    res["tokens_reused"] = sum(1 for fid, it in adapter._items["prematch"].items() if tokens.get(fid) == id(it.token))
    calls = client.calls

    started = time.perf_counter()
    snapshot = adapter.collect()[0]
    res["collect_snapshot_ms"] = round((time.perf_counter() - started) * 1000, 2)
    res["snapshot_fixtures"] = len(snapshot.fixtures)
    collects = []
    for _ in range(repeat):
        client.t += 180
        adapter.cycle()
        started = time.perf_counter()
        adapter.collect()
        collects.append((time.perf_counter() - started) * 1000)
    res["collect_ms"] = round(_median(collects), 2)
    res["requests_total"] = calls
    assert res["tokens_reused"] == res["items"], res["tokens_reused"]

    # pamäť: nový adaptér, aby bol ustálený stav meraný od nuly (klientove šablóny sú mimo tracemalloc)
    adapter = _tipos_adapter(client, page)
    gc.collect()
    tracemalloc.start()
    base = tracemalloc.get_traced_memory()[0]
    adapter.cycle()
    steady = tracemalloc.get_traced_memory()[0] - base
    tracemalloc.reset_peak()
    adapter.cycle()
    peak = tracemalloc.get_traced_memory()[1] - base
    tracemalloc.stop()
    items = list(adapter._items["prematch"].values())
    res["retained_raw_mb"] = round(sum(_deep_size(it.token[2]) for it in items) / 1e6, 1)
    res["normalized_mb"] = round(sum(_deep_size(it.make()) for it in items) / 1e6, 1)
    res["traced_steady_mb"] = round(steady / 1e6, 1)
    res["traced_peak_mb"] = round(peak / 1e6, 1)
    res["peak_over_steady"] = round(peak / steady, 2) if steady else None
    return res


# ---------------------------------------------------------------------------------------- Fortuna

def _fortuna_case(fixtures_count: int):
    from surebet.fortuna import model as fm
    from surebet.fortuna.parse import parse_markets
    from surebet.fortuna.prematch import FixtureView
    from surebet.bookmakers.fortuna.adapter import FortunaAdapter

    with open(os.path.join(ROOT, "surebet", "fortuna", "fixtures", "detail_1xn-027.json"), encoding="utf-8") as fh:
        raw = json.load(fh)
    markets, _issues = parse_markets(raw, fm.REST, "detail", 1_700_000_000.0)
    native = fm.Fixture(id="f0", sport_id="ufo:sprt:0w", category_id="ufo:ctgr:1", tournament_id="ufo:tour:1",
                        kind="PREMATCH", name="A - B", participants=(), start_ms=1_800_000_000_000,
                        status="ACTIVE", has_markets=True, total_market_count=len(markets),
                        sport_seo="hokej", category_seo="c", tournament_seo="t", seo="f0")
    # FixtureView je nemenný: každý zápas potrebuje vlastné id vo Fixture, inak by ho builder zlial do jedného
    views = [FixtureView(_native_fixture(native, i), "Probe", tuple(markets), 1_700_000_000.0, "detail",
                         1_700_000_000.0, 1_700_000_000.0) for i in range(fixtures_count)]

    class _Engine:
        cfg = None

        def __init__(self):
            from types import SimpleNamespace
            self.cfg = SimpleNamespace(mode="detail", markets="detail", sports=(), tournaments=())
            self.views_list = views
            self.closed = 0

        def views(self):
            return list(self.views_list)

        @staticmethod
        def refresh_interval(fixture, now, endpoint=None, hot=True, scale=None):
            return 120.0

        @staticmethod
        def status(now=None):
            return {"state": "ok", "coverage": {"first_complete_sec": 0},
                    "fixtures": {"prematch": len(views), "prematch_sports": 1, "prematch_tournaments": 1},
                    "tournaments": {}, "markets": {}, "complete": True}

        def close(self):
            self.closed += 1

    engine = _Engine()
    adapter = FortunaAdapter(engine, None, clock=lambda: 1_700_000_100.0, threads=False)
    adapter.start()
    return engine, adapter, markets, native


def _native_fixture(base, i: int):
    from dataclasses import replace

    return replace(base, id=f"f{i}")


def fortuna(fixtures_count: int, repeat: int) -> dict:
    from surebet.bookmakers.fortuna.mapping import fixture as map_fixture

    engine, adapter, markets, native = _fortuna_case(fixtures_count)
    started = time.perf_counter()
    snapshot = adapter.collect()[0]
    first_ms = (time.perf_counter() - started) * 1000
    assert snapshot.kind == "snapshot" and len(snapshot.fixtures) == fixtures_count
    collects = []
    for _ in range(repeat):
        started = time.perf_counter()
        adapter.collect()
        collects.append((time.perf_counter() - started) * 1000)
    res = {"bookmaker": "fortuna", "fixtures": fixtures_count, "repeat": repeat,
           "markets_per_fixture": len(markets),
           "collect_snapshot_ms": round(first_ms, 2), "collect_ms": round(_median(collects), 2),
           "heartbeat_fixtures": len(adapter.collect()[0].fixtures)}
    # hĺbková veľkosť po zápasoch: spoločná n-tica trhov sa počíta za každý zápas (v engine má každý zápas vlastné objekty)
    res["native_mb"] = round(sum(_deep_size(v.fixture) + _deep_size(v.markets) for v in engine.views()) / 1e6, 1)
    res["normalized_mb"] = round(sum(_deep_size(fx) for fx in snapshot.fixtures) / 1e6, 1)
    one_ms, mapped = _time_call(lambda: map_fixture(
        native, "Probe", markets, live=False, confirmed_at=1_700_000_000.0, max_age=240.0, complete=True))
    res["normalize_one_ms"] = round(one_ms * 1000, 2)
    assert mapped.markets and res["native_mb"] > 0 and res["normalized_mb"] > 0

    # stop path: čakajúce kolo (until_idle=False) musí close() ukončiť hneď, nie až po deadline
    res.update(_fortuna_stop())
    return res


def _time_call(fn, n: int = 5) -> tuple[float, object]:
    best, out = float("inf"), None
    for _ in range(n):
        started = time.perf_counter()
        out = fn()
        best = min(best, time.perf_counter() - started)
    return best, out


def _fortuna_stop() -> dict:
    from surebet.fortuna.prematch import PrematchConfig
    from surebet.fortuna.tests_prematch import (FakeFortuna, HOCKEY, T0, Clock, _fixture, _market, _matches_payload,
                                                _sports_only_hockey, _tournaments_payload, engine_for)

    tid, fid = "ufo:tour:probe", "ufo:mtch:probe"
    clock = Clock(T0)
    fake = FakeFortuna(sports=_sports_only_hockey(1),
                       tournaments={HOCKEY: _tournaments_payload([(tid, "Probe", 1, ("MATCHES",), HOCKEY)])},
                       matches={tid: _matches_payload(tid, [_fixture(fid, "A - B", "A", "B",
                                                                     int((T0 + 48 * 3600) * 1000), tid)])},
                       overview={fid: [_market(f"ufo:mkt:{fid}-01", fid)]})
    fake.clock, fake.tick = clock, 1.0
    engine = engine_for(fake, clock, PrematchConfig(markets="overview", workers=1, overview_batch=1))
    assert engine.run_cycle(clock.t + 5_000)["stopped"] == "idle"
    calls = len(fake.paths())
    out: dict = {}

    def cycle():
        out["report"] = engine.run_cycle(clock.t + 5_000, until_idle=False)

    thread = threading.Thread(target=cycle, daemon=True)
    thread.start()
    time.sleep(0.1)                                # kolo čaká na najbližšiu splatnosť obnovy
    started = time.monotonic()
    engine.close()
    thread.join(timeout=2.0)
    res = {"stop_close_ms": round((time.monotonic() - started) * 1000, 2),
           "stop_cycle_alive": thread.is_alive(),
           "stop_cycle_report": (out.get("report") or {}).get("stopped"),
           "stop_requests": len(fake.paths()) - calls}
    res["stop_ok"] = (not res["stop_cycle_alive"] and res["stop_cycle_report"] == "closed"
                      and res["stop_requests"] == 0)
    return res


# ---------------------------------------------------------------------------------------- výstup

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Native-phase probe (offline, bez siete)")
    parser.add_argument("bookmaker", nargs="?", choices=("tipos", "fortuna", "both"), default="both")
    parser.add_argument("--scale", type=int, default=12, help="násobok výrezu ponuky Tipos (predvolene 12)")
    parser.add_argument("--page", type=int, default=100, help="stránkovanie Tipos (predvolene 100)")
    parser.add_argument("--fixtures", type=int, default=2000, help="počet zápasov Fortuny (predvolene 2000)")
    parser.add_argument("--repeat", type=int, default=5, help="počet opakovaní merania (predvolene 5)")
    parser.add_argument("--checkout", help="koreň checkoutu, z ktorého sa importuje surebet (baseline)")
    parser.add_argument("--json", action="store_true", help="výstup ako JSON")
    args = parser.parse_args(argv)
    _select_checkout(args.checkout)
    out = {}
    if args.bookmaker in ("tipos", "both"):
        out["tipos"] = tipos(max(1, args.scale), max(1, args.page), max(1, args.repeat))
    if args.bookmaker in ("fortuna", "both"):
        out["fortuna"] = fortuna(max(1, args.fixtures), max(1, args.repeat))
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        for name, row in out.items():
            print(f"[{name}]")
            for key, value in row.items():
                print(f"  {key:22} {value}")
    return 0 if all(row.get("stop_ok", True) for row in out.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
