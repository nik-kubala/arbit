"""Meranie výkonu zjednoteného dashboardu – všetko v jednom procese na 127.0.0.1, bez stávkovky a PulseScore.

    python tools/dashboard_load.py                          # 2 servery × 2000 zápasov × 20 trhov
    python tools/dashboard_load.py --fixtures 5000 --markets 30 --rounds 20

Dva „servery“ (srvA, srvB) posielajú tú istú stávkovku LoadBk cez skutočný HTTP príjem /ingest/v1 (HttpSink,
gzip): srvA všetky trhy, srvB polovicu rovnakých + rovnaký počet vlastných (doplnkové pokrytie). Meria sa:
snapshot (veľkosť, čas odoslania + aplikácie), delty (10 % zápasov zmení kurz), zjednotenie (resolve),
export pre arbitráž a pohľady /api/books, /api/odds, /api/resolution (volania Hubu, bez HTTP)."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from surebet.ingestion import wire  # noqa: E402
from surebet.ingestion.publish import HttpSink  # noqa: E402
from surebet.inspector.devsource import DevSource, _totals, _x12  # noqa: E402
from surebet.inspector.fleet import Fleet  # noqa: E402
from surebet.inspector.hub import Hub  # noqa: E402
from surebet.inspector.ingest import make_ingest_server  # noqa: E402
from surebet.inspector.producers import ProducersFile  # noqa: E402
from surebet.inspector.tests import _fx  # noqa: E402

BK = "LoadBk"


def _fixtures(n: int, m: int, now: float, server: str, tick: int, changed: set[int]) -> list:
    out = []
    for i in range(n):
        bump = 0.01 * tick if i in changed else 0.0
        if server == "srvA":
            markets = [_x12(2.0 + bump, 3.2, 3.6)] + [_totals(k + 0.5, 1.9 + bump, 1.9) for k in range(m - 1)]
        else:   # polovica rovnakých čiar ako srvA + vlastné vyššie čiary
            half = (m - 1) // 2
            markets = [_totals(k + 0.5, 1.91 + bump, 1.89) for k in range(half)]
            markets += [_totals(k + 0.5, 1.95, 1.85) for k in range(m - 1, m - 1 + half)]
        out.append(_fx(f"e{i}", markets, now))
    return out


def _batch(dev: DevSource, cursor) -> dict:
    epoch, after = cursor or ("", "")
    code, body = wire.respond(dev.store, "/odds/v1/changes",
                              {"bookmaker": BK, "source": "pre", "epoch": epoch, "after": str(after)})
    assert code == 200, body
    return body


def _env(run: str, batch: dict) -> dict:
    return {"protocol": "surebet-ingest/1", "instance": "main", "run": run, "sent_at": time.time(),
            "batches": [batch]}


def _ms(f, reps: int = 5) -> tuple[float, float]:
    """-> (prvé volanie, medián ďalších) v ms."""
    t = time.perf_counter()
    f()
    first = (time.perf_counter() - t) * 1000
    rest = []
    for _ in range(reps):
        t = time.perf_counter()
        f()
        rest.append((time.perf_counter() - t) * 1000)
    return first, statistics.median(rest)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fixtures", type=int, default=2000)
    ap.add_argument("--markets", type=int, default=20)
    ap.add_argument("--rounds", type=int, default=10)
    a = ap.parse_args(argv)
    d = tempfile.mkdtemp(prefix="dashboard-load-")
    try:
        pf = ProducersFile(os.path.join(d, "producers.json"))
        tokens = {s: pf.add(s, [BK]) for s in ("srvA", "srvB")}
        hub = Hub([], {}, history_dir=os.path.join(d, "hist"), min_free_mb=0, families={BK: BK})
        fleet = Fleet(hub, pf, state_path=os.path.join(d, "hist", "servers.json"))
        srv = make_ingest_server(fleet, port=0, max_body=256 << 20)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        devs = {s: DevSource() for s in tokens}
        sinks = {s: HttpSink(url, tokens[s]) for s in tokens}
        out: dict = {"fixtures": a.fixtures, "markets": a.markets}

        def send(s: str):
            cur = hub.lane(BK).store.cursor(BK, f"{s}/main/pre")
            b = _batch(devs[s], cur)
            size = len(json.dumps(b, separators=(",", ":")).encode())
            t = time.perf_counter()
            r = sinks[s].send(_env("r1", b))
            dt = time.perf_counter() - t
            assert r["results"][0]["status"] == "applied", r["results"]
            return size, dt

        base = {s: _fixtures(a.fixtures, a.markets, time.time(), s, 0, set()) for s in devs}
        for s in devs:
            devs[s].publish(BK, "pre", base[s])
            size, dt = send(s)
            out[f"snapshot_{s}"] = {"json_mb": round(size / 1048576, 2), "send_apply_s": round(dt, 3),
                                    "fixtures_per_s": round(a.fixtures / dt)}
        lat, sizes, beats = [], [], []
        for tick in range(1, a.rounds + 1):
            changed = set(range(tick % 10, a.fixtures, 10))          # 10 % zápasov
            devs["srvA"].publish(BK, "pre", _fixtures(a.fixtures, a.markets, time.time(), "srvA", tick, changed))
            size, dt = send("srvA")
            lat.append(dt * 1000)
            sizes.append(size)
            devs["srvB"].publish(BK, "pre", base["srvB"])    # zberač srvB žije, kurzy bez zmeny
            beats.append(send("srvB")[1] * 1000)   # heartbeat ako skutočný publisher, inak by srvB po STALE_SEC prestal platiť
        out["delta_10pct"] = {"kb_median": round(statistics.median(sizes) / 1024), "ms_median": round(
            statistics.median(lat), 1), "ms_max": round(max(lat), 1),
                             "heartbeat_srvB_ms_max": round(max(beats), 1)}
        h = hub.lane(BK).history
        out["history"] = {"pending_rows": len(h._pending), "dropped_rows": h.dropped}
        res = hub.resolved(BK)
        assert len(res) == a.fixtures and all(len(r.entries) == 2 for r in res.values())
        sample = res["e0"].fixture
        assert all(s.available for s, _ in res["e0"].entries), [(s.id, s.why) for s, _ in res["e0"].entries]
        assert len(sample.markets) == a.markets + (a.markets - 1) // 2, len(sample.markets)   # zjednotenie
        now = time.time()
        for name, f in (("resolve", lambda: hub.resolved(BK)),
                        ("export_arb", lambda: hub.export(BK, False, now)),
                        ("api_books", hub.books),
                        ("api_odds_500", lambda: hub.odds(BK)),
                        ("api_resolution", lambda: hub.resolution(BK, "e1"))):
            first, med = _ms(f)
            out[f"{name}_ms"] = {"first": round(first, 1), "median": round(med, 1)}
        events, rep = hub.export(BK, False, now)
        out["export"] = {"events": len(events), "quotes": rep.quotes}
        print(json.dumps(out, ensure_ascii=False, indent=1))
        srv.shutdown()
        hub.close()
        return 0
    finally:
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
