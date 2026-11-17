"""End-to-end overenie Fortuna PRE-MATCH aj LIVE runtime proti lokálnemu mocku (devmock.py) – nikdy proti Fortune.

    python -m surebet.fortuna.e2e

Skutočné vlákna, HTTP (127.0.0.1) a WebSocket (SockJS + STOMP) s nahranými dátami z HAR. Zber beží v adaptéri
zbernej vrstvy (`surebet/bookmakers/fortuna/adapter.py`), do scannera ide cez `runtime.Runner` + `IngestProvider`:
1. PRE-MATCH: discovery hokeja (9 turnajov, 59 zápasov), PRE-MATCH detail 404 -> fallback na overview, Event pre scanner.
2. PRE-MATCH s fungujúcim detailom: plné trhy z detail endpointu.
3. LIVE: REST snímka 1xn-0bo + replay WS (UPDATE/DELETE/nové trhy) -> 41 trhov / 135 výsledkov / 19 SUSPENDED.
4. LIVE reconnect: server zavrie session uprostred replaya -> nové spojenie, nový SUBSCRIBE a snímka, rovnaký výsledok.
"""
from __future__ import annotations

import logging
import os
import sys
import tempfile
import time
from pathlib import Path

from ..bookmakers.fortuna.adapter import FortunaAdapter
from ..ingestion import runtime as ingest_runtime
from ..ingestion.runtime import IngestProvider, Runner
from ..ingestion.store import OddsStore
from .api import FortunaHTTP
from .devmock import LIVE_FID, MockData, MockHTTP, MockWS

FINAL = {"ufo:mkt:1xn-0bo-00w": {"0": 4.15, "1": 1.4, "2": 6.8},
         "ufo:mkt:1xn-0bo-00p": {"1": 1.2, "2": 3.6},
         "ufo:mkt:1xn-0bo-002": {"10": 1.05, "02": 2.55, "12": 1.18},
         "ufo:mkt:1xn-0bo-013": {"Menej ako 6.5": 1.9, "Viac ako 6.5": 1.74}}
# Zápasy z HAR majú pevné časy štartu (prvý 1_794_495_600); PRE-MATCH beží na hodinách posunutých pred ne,
# lebo začaté zápasy PRE-MATCH obnova vynecháva a výsledok nesmie závisieť od dátumu spustenia.
HAR_NOW = 1_794_400_000.0


def _har_clock():
    offset = time.time() - HAR_NOW
    return lambda: time.time() - offset


def _http(base: str, lane: str, clock=time.time) -> FortunaHTTP:
    return FortunaHTTP(base, min_interval=0.0, lane=f"e2e-{lane}", timeout=5, rate_wait=lambda k, i: None,
                       clock=clock)


def _wait(cond, timeout: float, step: float = 0.05) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(step)
    return cond()


class _IdleEngine:
    """PRE-MATCH engine pre LIVE časť e2e: nič nezbiera (beží len LIVE runtime zberu)."""

    cfg, http = None, None

    def views(self):
        return []

    def status(self, now=None):
        return {"state": "OK", "complete": False, "coverage": {}, "sports": {}, "tournaments": {},
                "fixtures": {}, "markets": {}}

    def refresh_interval(self, fixture, now, endpoint=None, hot=True):
        return 3600.0

    def refresh_fixture(self, fixture_id):
        return False

    def boost(self, fixture_ids):
        pass

    def close(self):
        pass


def prematch(prematch_detail: bool) -> None:
    from .prematch import PrematchConfig, PrematchEngine
    data = MockData(prematch_detail=prematch_detail)
    srv = MockHTTP(data)
    try:
        clock = _har_clock()
        engine = PrematchEngine(_http(srv.base, "pre", clock), PrematchConfig(mode="max", workers=2), clock=clock)
        adapter = FortunaAdapter(engine, cycle_sec=60.0, clock=clock)
        runner = Runner(adapter, OddsStore(clock=clock))
        try:
            runner.pump()                                # spustí zber (vlastné vlákno adaptéra)
            deadline = time.monotonic() + 120
            while not adapter.ready(False) and time.monotonic() < deadline:
                time.sleep(0.05)
                runner.pump()
            assert adapter.ready(False), "prvý úplný prechod zberu nedobehol"
            # priebežný plánovač v režime max môže medzitým spustiť ďalšie kolo obnovy (interval ~7 s),
            # preto je strop voľnejší – stráži len to, že prvý prechod server nezasype požiadavkami
            assert len(data.requests) <= 300, f"prvý prechod poslal {len(data.requests)} požiadaviek"
            provider = IngestProvider(runner, live=False, clock=clock)   # jednorazový sken: zber už je pripravený
            events = provider.fetch()
            views = engine.views()
            ids = {v.fixture.id for v in views}
            assert len(ids) == 59, len(ids)
            assert all(v.markets for v in views), "zápas bez trhov"
            endpoints = {v.markets_endpoint for v in views}
            detail_calls = sum(1 for p in data.requests if p.startswith("/markets/api/v1_0/fixture/"))
            overview_calls = sum(1 for p in data.requests if p == "/markets/api/v1_0/fixtures/markets/overview")
            report = runner.reports[False]
            status = runner.status(clock())
            # 59 zápasov: h2h_regtime 59, dc 59, h2h 56 (z review) -> každý zápas je Event pre scanner
            assert len(events) == 59, len(events)
            assert all(e.sport == "icehockey" and e.id.startswith("FortunaSK:ufo:mtch:") for e in events)
            trinec = next(e for e in events if e.id == "FortunaSK:ufo:mtch:1xo-01h")
            assert (trinec.home, trinec.away) == ("Třinec", "Liberec"), (trinec.home, trinec.away)
            q = trinec.markets["h2h_regtime"]["home"][0]
            assert q.bookmaker == "FortunaSK" and q.updated and q.ref == "ufo:mtch:1xo-01h"
            assert q.expires == q.updated + 2 * 60.0, (q.updated, q.expires)          # móda max: interval zápasu
            assert q.link and q.link.startswith("https://www.ifortuna.sk/stavkovanie/hokej/"), q.link
            assert report.events == 59 and report.markets_exported >= 59
            if prematch_detail:
                assert "detail" in endpoints, endpoints
            else:
                # detail vracia 404 -> po neúspešných pokusoch fallback na overview, detail sa nebombarduje
                assert endpoints == {"overview"}, endpoints
                assert detail_calls <= 59, detail_calls
            coverage = status["coverage"][0]
            assert coverage["usable"] and coverage["collected"]["fixtures"] == 59
            assert coverage["collected"]["markets"] == report.markets, coverage["collected"]
            print(f"  PRE-MATCH detail={'áno' if prematch_detail else '404'}: {len(ids)} zápasov, {len(events)} Event, "
                  f"requesty: detail {detail_calls}, overview {overview_calls}, celkom {len(data.requests)}; "
                  f"trhov {report.markets}/{report.markets_exported} exportovaných, "
                  f"stav {status['adapter']['prematch'].get('state')}")
            runner.stop()                                # prvý engine už nesmie zasahovať do ďalšieho merania
            # priebežný režim (balanced): plánovač beží celé svoje okno a skončí až na jeho konci
            engine2 = PrematchEngine(_http(srv.base, "pre2", clock), PrematchConfig(workers=2), clock=clock)
            adapter2 = FortunaAdapter(engine2, cycle_sec=6.0, clock=clock)
            runner2 = Runner(adapter2, OddsStore(clock=clock))
            provider2 = IngestProvider(runner2, live=False, ready_timeout=60.0, clock=clock)
            before = len(data.requests)
            events2 = provider2.fetch()
            assert len(events2) == 59 and len(data.requests) - before <= 300, (len(events2), len(data.requests) - before)
            last = engine2.status().get("last_cycle")
            assert last is None or last["stopped"] in ("deadline", "paused"), last
            print(f"  PRE-MATCH priebežne: {len(events2)} Event, {len(data.requests) - before} požiadaviek, "
                  f"posledné kolo {last['stopped'] if last else 'beží'}")
        finally:
            runner.stop()
    finally:
        srv.stop()


def live(close_after: int | None) -> None:
    from .live import FortunaLive, LiveSync
    data = MockData()
    srv = MockHTTP(data)
    ws = MockWS(data, close_after=close_after)
    total = len(data.market_bodies)
    runtime_live = FortunaLive(_http(srv.base, "live"), LiveSync(stale_after=25, reconcile_sec=3600),
                               ws_base=f"ws://127.0.0.1:{ws.port}/stomp",
                               info_url=srv.base.replace("/offer", "") + "/stomp/info",
                               discovery_sec=3600, max_fixtures=50, heartbeat_sec=1)
    # PRE-MATCH engine túto časť nespúšťa (`threads=False`): zber LIVE riadi LIVE runtime
    adapter = FortunaAdapter(_IdleEngine(), runtime_live, clock=time.time, live_stale_sec=25.0, threads=False)
    runner = Runner(adapter, OddsStore(clock=time.time))
    provider = IngestProvider(runner, live=True, ready_timeout=20.0, clock=time.time, sports=("icehockey",))
    try:
        first = provider.fetch()                     # --live-once: počká na objav + SUBSCRIBE + snímku
        assert runtime_live.ready() and any(e.id == f"FortunaSK:{LIVE_FID}" for e in first), \
            "po wait_ready chýba LIVE Event"

        def done() -> bool:
            sess = ws.sessions[-1] if ws.sessions else None
            if not sess or (close_after is not None and len(ws.sessions) < 2):
                return False
            view = next((v for v in runtime_live.views() if v.fixture.id == LIVE_FID), None)
            if view is None:
                return False
            m = {x.id: x for x in view.markets}
            return all(mid in m and {o.name: o.odds for o in m[mid].outcomes} == want for mid, want in FINAL.items()) \
                and "ufo:mkt:1xn-0bo-00u" not in m and "ufo:mkt:1xn-0bo-001" in m

        ok = _wait(done, 30)
        view = next((v for v in runtime_live.views() if v.fixture.id == LIVE_FID), None)
        assert ok and view, f"LIVE nedosiahol konečný stav (relácie {len(ws.sessions)}, view {view is not None})"
        markets = {x.id: x for x in view.markets}
        outcomes = [o for m in markets.values() for o in m.outcomes]
        suspended = sum(o.display_type == "SUSPENDED" for o in outcomes)
        assert (len(markets), len(outcomes), suspended) == (41, 135, 19), \
            (len(markets), len(outcomes), suspended, runtime_live.status()["sync"]["markets"])
        assert "ufo:mkt:1xn-0bo-00s" not in markets and "ufo:mkt:1xn-0bo-00i" in markets
        for sess in ws.sessions[-1:]:
            assert f"/topic/offer/sk/market.{LIVE_FID}" in sess["subscribed"], sess["subscribed"]
            assert sess["subscribed"].count(f"/topic/offer/sk/market.{LIVE_FID}") == 1, "duplicitný SUBSCRIBE"
        events = provider.fetch()
        ev = next((e for e in events if e.id == f"FortunaSK:{LIVE_FID}"), None)
        assert ev is not None and ev.live, "LIVE Event chýba"
        q = ev.markets["h2h"]["home"][0]                 # -00p víťaz do rozhodnutia {1: 1.2, 2: 3.6}
        reg = ev.markets["h2h_regtime"]["home"][0]       # -00w výsledok zápasu {1: 1.4, 0: 4.15, 2: 6.8}
        assert (q.price, ev.markets["h2h"]["away"][0].price, reg.price) == (1.2, 3.6, 1.4), (q, reg)
        assert ev.markets["h2h_regtime"]["draw"][0].price == 4.15
        assert q.updated and time.time() - q.updated < 30, q
        assert q.expires == q.updated + 25.0, (q.updated, q.expires)
        status = runtime_live.status()["ws"]
        if close_after is not None:
            assert len(ws.sessions) >= 2 and ws.sessions[0]["closed_by_server"]
            snaps = sum(1 for p in data.requests if p == f"/markets/api/v1_0/fixture/{LIVE_FID}/markets")
            assert snaps >= 2, f"po reconnecte chýba nová snímka ({snaps})"
        print(f"  LIVE{' reconnect' if close_after is not None else ''}: {len(markets)} trhov, {len(outcomes)} výsledkov, "
              f"{suspended} SUSPENDED, relácie {len(ws.sessions)}, replay {total} správ, "
              f"Event h2h home {q.price}; stav {status.get('state')}")
    finally:
        runner.stop()
        ws.stop()
        srv.stop()


def main() -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    # stav zberu sa nezapisuje do pracovného adresára (beží v skutočnom scaneri, nie v testovacom behu)
    ingest_runtime.STATUS_FILE = Path(tempfile.gettempdir()) / f"fortuna-e2e-{os.getpid()}-ingest-status.json"
    print("Fortuna e2e proti lokálnemu mocku (127.0.0.1):")
    prematch(prematch_detail=False)
    prematch(prematch_detail=True)
    live(close_after=None)
    live(close_after=30)
    print("Fortuna e2e: všetko OK ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
