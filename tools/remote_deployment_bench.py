"""Offline: rovnaký skript s PYTHONPATH na baseline alebo optimalizovaný checkout.

    PYTHONHASHSEED=0 PYTHONPATH=/path/to/checkout python /path/to/tools/remote_deployment_bench.py --profile tipos

Lokálny HTTP producent je samostatný proces. `tipos` a `fortuna` zväčšujú zachytené
normalizované PREMATCH dáta; `combined` pridáva menšie záznamy CDP a explicitnú
syntetickú skupinu rovnakých zápasov. Nič sa nečíta zo siete okrem loopbacku.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import multiprocessing
import os
import resource
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import replace
from importlib.util import find_spec
from itertools import product
from pathlib import Path

import requests

from surebet.arbitrage import find_surebets
from surebet.ingestion import bridge, registry, wire
from surebet.ingestion.contract import DELTA, SNAPSHOT, Batch, Health, from_json
from surebet.ingestion.store import APPLIED, OddsStore
from surebet.inspector.devsource import _x12
from surebet.inspector.hub import Endpoint, Hub
from surebet.inspector.tests import _fx
from surebet.matcher import merge_sources

NOW = 1_795_620_000.0
SOURCE = "prematch"
BOOKS = ("tipos", "fortuna", "nike", "doxxbet", "stake", "synottip")


def rss_mib(pid):
    return round(int(subprocess.check_output(["ps", "-o", "rss=", "-p", str(pid)])) / 1024, 2)


def peak_mib():
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (2**20 if sys.platform == "darwin" else 1024), 2)


def normalize(key):
    from importlib import import_module
    test = import_module(f"surebet.bookmakers.{key}.tests")
    fixtures = {}
    for _, rows in test.recorded():
        for fx in rows:
            if not fx.live and (fx.id not in fixtures or len(fixtures[fx.id].markets) < len(fx.markets)):
                fixtures[fx.id] = fx
    assert fixtures, key
    return tuple(fixtures.values())


def workload(profile, small):
    books = BOOKS if profile == "combined" else (profile,)
    for key in books:
        t, c = time.perf_counter(), time.process_time()
        recorded = normalize(key)
        normalization = {"seconds": round(time.perf_counter() - t, 4),
                         "cpu_seconds": round(time.process_time() - c, 4), "recorded_fixtures": len(recorded),
                         "recorded_markets": sum(len(f.markets) for f in recorded)}
        counts = {"tipos": (1713, 146886), "fortuna": (1486, 139964)}
        if profile == "combined" or small:
            target, market_target = min(len(recorded), 90), 0
        else:
            target, market_target = counts[key]
        rows = []
        for i in range(target):
            fx = recorded[i % len(recorded)]
            # Transport berie natívne ceny a časy bez zmeny. Pri škálovaní nevznikajú zdieľané objekty
            # jedného trhu medzi zápasmi (umelo by znížili RSS).
            if market_target:
                source = fx.markets or next(f.markets for f in recorded if f.markets)
                size = market_target // target + (i < market_target % target)
                markets = tuple(replace(source[j % len(source)], id=f"{source[j % len(source)].id}-{j}",
                                        selections=tuple(replace(s) for s in source[j % len(source)].selections))
                                for j in range(size))
                fx = replace(fx, markets=markets, declared_markets=max(len(markets), fx.declared_markets or 0))
            rows.append(replace(fx, id=f"{fx.id}-{i}") if market_target else fx)
        if profile == "combined":
            # Reprodukovateľný spoločný kontrolný vstup; nie je dôkazom z reálneho behu.
            for i in range(30):
                market = _x12(2.0, 3.0, 3.8)
                if i == 0:
                    market = _x12(2.35 if key == "tipos" else 1.9, 3.8 if key == "fortuna" else 3.0,
                                  4.2 if key == "doxxbet" else 3.5)
                rows.append(replace(_fx(f"control-{i}", [market], NOW), home=f"Kontrolný domáci {i}",
                                    away=f"Kontrolný hosť {i}", start=NOW + (i + 1) * 5400))
        yield registry.infos()[key].bookmaker, tuple(rows), normalization


def producer(conn, profile, small):
    clock = [NOW]
    store = OddsStore(clock=lambda: clock[0])
    rows, normalization = {}, {}
    for book, fixtures, metrics in workload(profile, small):
        rows[book], normalization[book] = fixtures, metrics
        assert store.apply(Batch(book, SOURCE, "input", 1, SNAPSHOT, NOW,
                                 Health(True, "connected", ttl=120), fixtures=fixtures)).status == APPLIED
    server = wire.serve(store, port=0)
    conn.send((server.server_address[1], normalization))
    try:
        while True:
            cmd = conn.recv()
            if cmd == "metrics":
                conn.send({"cpu": time.process_time(), "rss_mib": rss_mib(os.getpid()), "peak_mib": peak_mib()})
            elif cmd == "stop":
                break
            else:
                clock[0] = NOW + cmd
                for book, fixtures in rows.items():
                    fx = next(f for f in fixtures if f.id == "control-0") if profile == "combined" else next(
                        f for f in fixtures if f.markets and f.markets[0].selections)
                    m = fx.markets[0]
                    selection = next((s for s in m.selections if s.offered), None)
                    if selection is not None:
                        m = replace(m, selections=tuple(replace(s, price=s.price + cmd / 1000)
                                                        if s is selection else s for s in m.selections))
                    updated = replace(fx, markets=(m, *fx.markets[1:]), confirmed_at=NOW + cmd)
                    assert store.apply(Batch(book, SOURCE, "input", cmd + 1, DELTA, NOW + cmd,
                                             Health(True, "connected", ttl=120), fixtures=(updated,), after=cmd)).status == APPLIED
                conn.send(None)
    finally:
        server.shutdown()
        server.server_close()
        conn.close()


def summary(header, fixtures, count):
    # Store epoch is random by design. All domain fields and cursor sequence must match.
    digest = hashlib.sha256()
    encoder = json.JSONEncoder(ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest.update(encoder.encode({**header, "epoch": "comparison", "fixtures": count}).encode() + b"\n")
    for row in fixtures:
        digest.update(encoder.encode(row).encode() + b"\n")
    return digest.hexdigest()


def ms(op):
    t = time.perf_counter()
    result = op()
    return round(1000 * (time.perf_counter() - t), 3), result


def inspector_api(hub, bookmaker):
    from surebet.inspector.server import make_server

    server = make_server(hub, arb=None, port=0)
    with server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        url = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            result = {}
            for route in ("books", "tree", "odds"):
                samples = []
                for _ in range(3):
                    elapsed, response = ms(lambda: requests.get(
                        f"{url}/api/{route}", params={"bk": bookmaker, "limit": 100}, timeout=60))
                    response.raise_for_status()
                    samples.append(elapsed)
                result[route] = {"ms": statistics.median(samples), "bytes": len(response.content)}
            return result
        finally:
            server.shutdown()
            worker.join()


def combined_funnel(hub, books, at, sources):
    # Známy kontrolný trh: priamo prejdeme kartézsky súčin čerstvých HOME/DRAW/AWAY.
    from surebet.arbitrage import book_family

    best = {}
    for i in range(30):
        rows = [ev.markets["h2h"] for book in sources for ev in book if ev.id.endswith(f":control-{i}")]
        assert len(rows) == len(books)
        total_inverse = min(sum(1 / q.price for q in combo)
                            for combo in product(*([q for row in rows for q in row[role]]
                                                   for role in ("home", "draw", "away")))
                            if len({book_family(q.bookmaker) for q in combo}) >= 2)
        best[i] = round(100 * (1 / total_inverse - 1), 6)
    result = {"independent": {i: pct for i, pct in best.items() if pct >= 1}}
    assert result["independent"].keys() == {0}, result
    if find_spec("surebet.engine_funnel") is not None:
        from surebet.engine_funnel import funnel
        rows = {book: [(v.source, v.fixtures) for v in hub.lane(book).store.sources()] for book in books}
        result["funnel"] = funnel(rows, at)
    return result


def bench(url, conn, profile, rounds, normalization):
    def metrics():
        conn.send("metrics")
        return conn.recv()

    out = {"profile": profile, "python": sys.version.split()[0], "normalization": normalization}
    start = metrics()
    t = time.perf_counter()
    clock = [NOW]
    ep = Endpoint(url, "benchmark")
    with tempfile.TemporaryDirectory(prefix="surebet-opt-") as tmp, requests.Session() as http:
        hub = Hub([ep], {}, clock=lambda: clock[0], history_dir=tmp, min_free_mb=0, timeout=180)
        try:
            books = [row["bookmaker"] for row in http.get(url + wire.PREFIX + "sources", timeout=10).json()]
            cursors = {}
            def cycle(full=False):
                times, correctness = [], {}
                for book in books:
                    params = {"bookmaker": book, "source": SOURCE}
                    if not full:
                        params.update(zip(("epoch", "after"), cursors[book]))
                    ln = hub.lane(book)
                    url_path = url + wire.PREFIX + "changes"
                    if hasattr(wire, "read_changes"):
                        from surebet.ingestion.contract import _batch_out, _fixture_out
                        read, (batch, size) = ms(lambda: wire.read_changes(http, url_path, params, {}, 180))
                        header, fixtures = _batch_out(batch), (_fixture_out(f) for f in batch.fixtures)
                        timing = [read, None, None]
                    else:
                        wall, response = ms(lambda: http.get(url_path, params=params, timeout=180))
                        response.raise_for_status()
                        parse, data = ms(lambda: json.loads(response.content))
                        convert, batch = ms(lambda: hub._parse(ln, SOURCE, data)
                                            if hasattr(hub, "_parse") else from_json(data))
                        size = len(response.content)
                        timing = [round(wall + parse + convert, 3), wall, round(parse + convert, 3)]
                        header, fixtures = data, data["fixtures"]
                    assert batch.kind == (SNAPSHOT if full else DELTA)
                    cursors[book] = batch.epoch, batch.seq
                    apply, result = ms(lambda: hub._apply(ln, batch, size))
                    assert result.status == APPLIED, result
                    correctness[book] = [summary(header, fixtures, len(batch.fixtures)), len(batch.fixtures),
                                         sum(len(f.markets) for f in batch.fixtures),
                                         sum(len(m.selections) for f in batch.fixtures for m in f.markets)]
                    times.append([*timing, apply, size])
                return [round(sum(v), 3) if None not in v else None for v in zip(*times)], correctness

            names = ("read_ms", "http_ms", "decode_ms", "apply_ms", "bytes")
            vals, out["snapshot_content"] = cycle(full=True)
            out["snapshot"] = dict(zip(names, vals))
            stage = metrics()
            out["producer_snapshot"] = {"cpu_ms": round((stage["cpu"] - start["cpu"]) * 1000, 2),
                                        "rss_before_mib": start["rss_mib"], "rss_after_mib": stage["rss_mib"],
                                        "peak_mib": stage["peak_mib"]}
            out["reader_snapshot"] = {"rss_mib": rss_mib(os.getpid()), "peak_mib": peak_mib()}
            deltas, out["delta_content"] = [], []
            for i in range(1, rounds + 1):
                clock[0] = NOW + i
                conn.send(i)
                assert conn.recv() is None
                row, proof = cycle()
                deltas.append(row)
                out["delta_content"].append(proof)
            out["delta_median"] = dict(zip(names, (statistics.median(v) if None not in v else None
                                                   for v in zip(*deltas))))
            row, proof = cycle()
            out["heartbeat"], out["heartbeat_content"] = dict(zip(names, row)), proof
            out["books_ms"], _ = ms(hub.books)
            before = time.process_time()
            out["bridge_ms"], exports = ms(lambda: [bridge.export(hub.lane(book).store, book, False, clock[0])
                                                     for book in books])
            sources = [rows for rows, _ in exports]
            out["merge_ms"], merged = ms(lambda: merge_sources(sources))
            from unittest.mock import patch
            with patch("time.time", return_value=clock[0]):
                out["arbitrage_ms"], found = ms(lambda: find_surebets(merged))
            out["scanner_cpu_ms"] = round(1000 * (time.process_time() - before), 3)
            out["scanner"] = {"books": {book: {"events": report.events, "quotes": report.quotes,
                                               "fixture_rejections": dict(report.fixture_rejections),
                                               "market_rejections": dict(report.market_rejections)}
                                        for book, (_, report) in zip(books, exports)},
                              "merged": len(merged),
                              "surebets": [{"key": sb.key, "profit": sb.profit_pct, "class": sb.klass,
                                            "settlement": sb.settlement, "basis": sb.basis, "reasons": sb.reasons,
                                            "legs": [[leg.outcome, leg.bookmaker, leg.price, leg.stake, leg.updated]
                                                     for leg in sb.legs]} for sb in found]}
            stage = metrics()
            out["producer_final"] = {"cpu_ms": round((stage["cpu"] - start["cpu"]) * 1000, 2),
                                     "rss_mib": stage["rss_mib"], "peak_mib": stage["peak_mib"]}
            out["reader_rss_mib"], out["reader_peak_mib"] = rss_mib(os.getpid()), peak_mib()
            out["wall_seconds"] = round(time.perf_counter() - t, 3)
            out["inspector_api"] = inspector_api(hub, books[0])
            if profile == "combined":
                out["combined_check"] = combined_funnel(hub, books, clock[0], sources)
                assert len(found) == len(out["combined_check"]["independent"])
        finally:
            hub.close()
    return out


def nike_list_bench(rounds):
    from surebet.bookmakers.nike.cdp_source import CaptureSource
    from surebet.bookmakers.nike.tests import AT, upload_items
    from surebet.ingestion.contract import to_json

    src = CaptureSource(clock=lambda: AT)
    started = time.process_time()
    for i, item in enumerate(x for x in upload_items() if "search/portal" in x["url"]):
        data = item["data"]
        for j in range(200):
            mapping = {str(e["sportEventId"]): str(100000 + 200 * i + j) for e in data["sportEvents"]}
            assert src.accept({**item, "data": {**data,
                "sportEvents": [{**e, "sportEventId": mapping[str(e["sportEventId"])]}
                                for e in data["sportEvents"]],
                "bets": [{**b, "sportEventId": mapping[str(b["sportEventId"])]} for b in data["bets"]],
            }}) is None
    accepted = time.process_time()
    (snapshot,) = src.collect()
    projected = time.process_time()
    for _ in range(rounds):
        (heartbeat,) = src.collect()
        assert not (heartbeat.fixtures or heartbeat.confirmed or heartbeat.removed)
    heartbeat_end = time.process_time()
    for _ in range(rounds):
        status = src.status()
    status_end = time.process_time()
    peak, rss = peak_mib(), rss_mib(os.getpid())
    data = to_json(snapshot)
    return {"profile": "nike-list", "python": sys.version.split()[0],
            "accept_cpu_ms": round(1000 * (accepted - started), 3),
            "first_collect_cpu_ms": round(1000 * (projected - accepted), 3),
            "heartbeat_mean_cpu_ms": round(1000 * (heartbeat_end - projected) / rounds, 3),
            "status_mean_cpu_ms": round(1000 * (status_end - heartbeat_end) / rounds, 3),
            "peak_mib": peak, "rss_mib": rss,
            "snapshot_content": summary(data, data["fixtures"], len(snapshot.fixtures)),
            "status": status}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compare", nargs=2, metavar=("BASELINE", "OPTIMIZED"), type=Path,
                        help="overí zhodu pokrytia, zápasov, časov, postupnosti a výstupu scannera")
    parser.add_argument("--profile", choices=("tipos", "fortuna", "combined", "nike-list"), default="combined")
    parser.add_argument("--rounds", type=int, default=6)
    parser.add_argument("--small", action="store_true", help="bez škálovania na živý objem")
    args = parser.parse_args()
    if args.compare:
        before, after = (json.loads(f.read_text()) for f in args.compare)
        for key in ("profile", "snapshot_content", "delta_content", "heartbeat_content", "scanner", "status"):
            assert before.get(key) == after.get(key), f"Nezhoda: {key}"
        assert before.get("combined_check", {}).get("independent") == after.get("combined_check", {}).get("independent")
        print(f"{after['profile']}: rovnaké dáta, stav a výstup scannera")
        return
    if args.rounds < 1:
        parser.error("--rounds musí byť aspoň 1")
    if args.profile == "nike-list":
        print(json.dumps(nike_list_bench(args.rounds), ensure_ascii=False, indent=2, sort_keys=True))
        return
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    proc = ctx.Process(target=producer, args=(child, args.profile, args.small))
    proc.start()
    child.close()
    try:
        port, normalization = parent.recv()
        result = bench(f"http://127.0.0.1:{port}", parent, args.profile, args.rounds, normalization)
        parent.send("stop")
        proc.join(10)
        assert proc.exitcode == 0, proc.exitcode
        print(json.dumps(result, ensure_ascii=False, indent=2))
    finally:
        parent.close()
        if proc.is_alive():
            proc.terminate()
            proc.join()


if __name__ == "__main__":
    main()
