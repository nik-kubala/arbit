"""Offline testy inšpektora kurzov: objavenie stávkoviek, kanál zmien, životný cyklus trhov, reštart/medzera
zdroja, ručná arbitráž a prístup k HTTP serveru. Export /odds/v1 sa volá priamo cez `wire.respond`
(bez siete); server sa testuje na náhodnom porte localhostu."""
from __future__ import annotations

import http.client
import json
import threading
import time
from dataclasses import replace

import requests

from ..ingestion import registry, wire
from ..ingestion.contract import SUSPENDED, Fixture, Semantics, from_json
from .arb import ArbSearch
from .devsource import A, B, Demo, DevSource, _totals, _x12, pump
from .hub import Endpoint, Hub, _endpoint_for
from .server import make_server
from .tracker import Tracker

DEV = "http://dev.test"
START = time.time() + 86400          # pevný začiatok: zmena času začiatku by bola samostatná udalosť


class _Clock:
    def __init__(self, t: float = 1_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


class _HTTP:
    """requests-like klient: známe adresy obslúži `wire.respond` nad store devsource, ostatné sú nedostupné."""

    def __init__(self, devs: dict[str, DevSource]):
        self.devs = devs

    def get(self, url, params=None, headers=None, timeout=None):
        for base, dev in self.devs.items():
            if url.startswith(base + "/"):
                code, body = wire.respond(dev.store, url[len(base):], {k: str(v) for k, v in (params or {}).items()})
                r = requests.Response()
                r.status_code, r._content, r.url = code, json.dumps(body).encode(), url
                return r
        raise requests.ConnectionError(f"{url}: connection refused")


def _fx(fid: str, markets, now: float, **kw) -> Fixture:
    return Fixture(fid, f"{fid} Domáci – {fid} Hostia", "soccer", now, 30.0, tuple(markets), sport="soccer",
                   competition="Liga", competition_id="liga", home=f"{fid} Domáci", away=f"{fid} Hostia",
                   start=START, **kw)


def _kinds(hub: Hub, after: int = 0) -> list[str]:
    return [e["k"] for e in hub.tracker.since(after, None, 10_000)[0]]


def _hub(clock, dev: DevSource, enabled=None) -> tuple[Hub, Endpoint]:
    ep = Endpoint(DEV, "test")
    return Hub([ep], enabled or {}, clock=clock, http=_HTTP({DEV: dev})), ep


def test_books_discovery() -> None:
    # žiadna stávkovka: prázdne záložky
    assert Hub([], {}, http=_HTTP({})).books()["books"] == []
    # zapnutá stávkovka s nedostupným exportom je viditeľná ako „nedostupná“, nie ako vypnutá
    info = registry.infos()["fortuna"]
    ep = Endpoint(_endpoint_for(info), "test")
    hub = Hub([ep], {info.bookmaker: info}, http=_HTTP({}))
    hub.poll(ep)
    (row,) = hub.books()["books"]
    assert (row["bookmaker"], row["enabled"], row["state"]) == (info.bookmaker, True, "unreachable"), row
    assert row["site"] == info.site
    # viac stávkoviek z jedného exportu, oddelené dáta
    clock = _Clock()
    dev = DevSource(clock)
    dev.publish("BookA", "prematch", [_fx("a1", [_x12(2.0, 3.0, 4.0)], clock())])
    dev.publish("BookB", "live", [_fx("b1", [_x12(1.9, 3.1, 4.1)], clock(), live=True)])
    hub, ep = _hub(clock, dev)
    hub.poll(ep)
    rows = {r["bookmaker"]: r for r in hub.books()["books"]}
    assert set(rows) == {"BookA", "BookB"} and all(r["state"] == "ok" and not r["enabled"] for r in rows.values())
    assert [e["id"] for e in hub.tree("BookA")["events"]] == ["a1"]
    assert [e["id"] for e in hub.tree("BookB")["events"]] == ["b1"]
    assert hub.event("BookA", "prematch", "b1") is None
    # zdroj, ktorý export prestal ponúkať (a nie je v BOOKMAKERS), záložka zmizne
    dev.restart()
    dev.publish("BookA", "prematch", [_fx("a1", [_x12(2.0, 3.0, 4.0)], clock())])
    clock.t += 1
    hub.poll(ep)
    assert [r["bookmaker"] for r in hub.books()["books"]] == ["BookA"]


def test_changes_and_lifecycle() -> None:
    clock = _Clock()
    dev = DevSource(clock)
    hub, ep = _hub(clock, dev)
    pub = lambda *m: dev.publish("BookA", "prematch", [_fx("a1", m, clock())])   # noqa: E731
    pub(_x12(2.0, 3.0, 4.0))
    hub.poll(ep)
    # úvodná snímka = jeden súhrnný záznam, nie záplava „nových“ trhov; trhy zo snímky nie sú „nové“
    assert _kinds(hub) == ["src_snapshot"], _kinds(hub)
    ev = hub.event("BookA", "prematch", "a1")
    assert ev["markets"][0]["new_at"] is None and ev["link"]["kind"] is None
    seq = hub.tracker.seq

    clock.t += 5
    pub(_x12(2.2, 3.0, 3.8), _totals(2.5, 1.9, 1.9))
    hub.poll(ep)
    rows = hub.tracker.since(seq, None, 100)[0]
    up = next(e for e in rows if e["k"] == "price_up")
    down = next(e for e in rows if e["k"] == "price_down")
    assert (up["si"], up["o"], up["n"]) == ("1x2-1", 2.0, 2.2) and (down["o"], down["n"]) == (4.0, 3.8)
    assert any(e["k"] == "market_new" and e["m"] == "ou2.5" for e in rows)
    ev = hub.event("BookA", "prematch", "a1")
    mk = {m["id"]: m for m in ev["markets"]}
    assert mk["ou2.5"]["new_at"] == clock.t                      # „Nové“ sa počíta od skutočného pozorovania
    home = next(s for s in mk["1x2"]["selections"] if s["id"] == "1x2-1")
    assert home["move"] == [2.0, 2.2, clock.t]
    draw = next(s for s in mk["1x2"]["selections"] if s["id"] == "1x2-X")
    assert draw["move"] is None                                 # bez zmeny sa história nevymýšľa
    assert mk["1x2"]["key"] == "h2h" and mk["ou2.5"]["key"] == "totals_2.5"

    # pozastavenie: zdrojom potvrdený stav, trh mimo arbitráže
    seq = hub.tracker.seq
    clock.t += 5
    pub(replace(_x12(2.2, 3.0, 3.8), status=SUSPENDED), _totals(2.5, 1.9, 1.9))
    hub.poll(ep)
    assert "market_suspended" in _kinds(hub, seq)
    mk = {m["id"]: m for m in hub.event("BookA", "prematch", "a1")["markets"]}
    assert mk["1x2"]["status"] == "suspended" and mk["1x2"]["key"] is None and mk["1x2"]["why"] == "market_suspended"
    clock.t += 5
    seq = hub.tracker.seq
    pub(_x12(2.2, 3.0, 3.8), _totals(2.5, 1.9, 1.9))
    hub.poll(ep)
    assert "market_reopened" in _kinds(hub, seq)
    mk = {m["id"]: m for m in hub.event("BookA", "prematch", "a1")["markets"]}
    assert mk["1x2"]["status_change"]["from"] == "suspended"

    # odstránený trh ostane v nedávnej histórii ako odstránený, nie ako aktívny kurz
    seq = hub.tracker.seq
    clock.t += 5
    pub(_x12(2.2, 3.0, 3.8))
    hub.poll(ep)
    assert "market_removed" in _kinds(hub, seq)
    ev = hub.event("BookA", "prematch", "a1")
    assert [m["id"] for m in ev["markets"]] == ["1x2"] and [g["id"] for g in ev["gone"]] == ["ou2.5"]
    assert ev["gone"][0]["removed_at"] == clock.t

    # odstránené ID sa vráti s inou čiarou = nový trh; potom zmena významu pod tým istým ID = redefinícia,
    # v oboch prípadoch bez porovnania cien (2.5 → 3.5 nie je pohyb kurzu)
    seq = hub.tracker.seq
    clock.t += 5
    pub(_x12(2.2, 3.0, 3.8), replace(_totals(3.5, 2.6, 1.5), id="ou2.5"))
    hub.poll(ep)
    k = _kinds(hub, seq)
    assert "market_new" in k and "price_up" not in k and "price_down" not in k, k
    clock.t += 5
    seq = hub.tracker.seq
    pub(_x12(2.2, 3.0, 3.8), replace(_totals(3.5, 2.7, 1.5), id="ou2.5", semantics=Semantics("totals", 2, unit="goals",
                                                                                           line=4.5)))
    hub.poll(ep)
    k = _kinds(hub, seq)
    assert "market_redefined" in k and "price_up" not in k, k


def test_restart_and_gap() -> None:
    clock = _Clock()
    dev = DevSource(clock)
    hub, ep = _hub(clock, dev)
    dev.publish("BookA", "prematch", [_fx("a1", [_x12(2.0, 3.0, 4.0)], clock()), _fx("a2", [_x12(2.0, 3.0, 4.0)], clock())])
    hub.poll(ep)
    # reštart zberača: nová epocha → snímka, viditeľná resynchronizácia a rozdiel voči poslednému stavu
    dev.restart()
    clock.t += 2
    dev.publish("BookA", "prematch", [_fx("a1", [_x12(2.1, 3.0, 4.0)], clock())])
    seq = hub.tracker.seq
    hub.poll(ep)
    rows = hub.tracker.since(seq, None, 100)[0]
    assert rows[0]["k"] == "src_resync", rows
    assert any(e["k"] == "price_up" and e.get("rs") for e in rows)
    assert any(e["k"] == "event_removed" and e["f"] == "a2" for e in rows)
    assert hub.event("BookA", "prematch", "a2")["removed_at"] == clock.t
    # medzera v deltách: zdroj nepoužiteľný, záznam o medzere, ďalšia snímka ho obnoví
    clock.t += 1
    dev.publish("BookA", "prematch", [_fx("a1", [_x12(2.2, 3.0, 4.0)], clock())])
    epoch, after = ep.cursor[("BookA", "prematch")]
    bad = from_json(wire.respond(dev.store, "/odds/v1/changes", {"bookmaker": "BookA", "source": "prematch",
                                                                 "epoch": epoch, "after": str(after)})[1])
    bad = replace(bad, after=after - 1)
    seq = hub.tracker.seq
    with hub.tracker.lock:
        st = hub.store.apply(bad)
        hub.tracker.ingest(bad, st.status)
    assert st.resync and _kinds(hub, seq) == ["src_gap"]
    assert hub.books()["books"][0]["state"] != "ok"
    ep.cursor[("BookA", "prematch")] = None                     # ako hub po resync: ďalšie čítanie = snímka
    clock.t += 1
    hub.poll(ep)
    assert hub.books()["books"][0]["state"] == "ok"
    # nedostupný export: prechod sa zapíše raz, nie pri každom pokuse
    hub._http = _HTTP({})
    seq = hub.tracker.seq
    hub.poll(ep)
    hub.poll(ep)
    assert _kinds(hub, seq) == ["src_unreachable"]


def test_feed_ring() -> None:
    tr = Tracker(_Clock(), feed_max=5)
    for i in range(8):
        tr.source_event("BookA", "s", "src_error", f"e{i}")
    rows, lost, upto = tr.since(0)
    assert lost and [r["q"] for r in rows] == [4, 5, 6, 7, 8] and upto == 8   # strata je ohlásená, nie tichá
    rows, lost, upto = tr.since(6)
    assert not lost and [r["q"] for r in rows] == [7, 8]
    assert [r["q"] for r in tr.page("BookA", 8, 2)] == [7, 6]                 # stránkovanie od najnovších
    assert tr.since(8) == ([], False, 8)


def test_arbitrage() -> None:
    # dve technické identity tej istej rodiny nie sú dve nezávislé stávkovky
    dev = DevSource()
    for bk in ("TipsportSK", "TipsportCZ"):
        dev.publish(bk, "prematch", [_fx(bk, [_x12(2.0, 3.0, 4.0)], time.time())])
    hub, ep = _hub(time.time, dev)
    hub.poll(ep)
    arb = ArbSearch(hub)
    assert not arb.eligibility()["ok"]
    assert arb.start() == (False, arb.eligibility()["reason"]) and not arb.running

    # demo: jediný skutočný surebet (1X2), pasce (iná čiara, predĺženie, pozastavený, starý, bez významu) nie
    dev = DevSource()
    demo = Demo(port=0, events=20)
    pump(dev, [demo], now=demo.t0)
    hub, ep = _hub(time.time, dev)
    hub.poll(ep)
    arb = ArbSearch(hub)
    assert arb.eligibility()["ok"]
    assert arb.state()["opportunities"] == [] and not arb.running   # otvorenie nič nespustí
    ok, _ = arb.start(min_profit=0.5)
    assert ok
    arb.run_once()
    opps = arb.state()["opportunities"]
    assert [(o["market"], o["state"]) for o in opps] == [("h2h", "active")], opps
    legs = {(leg["bookmaker"], leg["outcome"]): leg["price"] for leg in opps[0]["legs"]}
    assert legs == {(A, "home"): 2.10, (B, "draw"): 3.70, (B, "away"): 4.60}, legs
    assert opps[0]["equivalence"]["verified"]
    # zmena kurzu zruší príležitosť a povie prečo
    pump(dev, [demo], now=demo.t0 + 30)
    hub.poll(ep)
    arb.run_once()
    (o,) = arb.state()["opportunities"]
    assert o["state"] == "invalid" and "2.1" in (o["reason"] or "") and "1.85" in o["reason"], o["reason"]
    # nepoužiteľný zdroj: bez príležitostí, zastavenie ponechá výsledky
    arb.stop()
    assert not arb.state()["running"] and len(arb.state()["opportunities"]) == 1


def test_server_access() -> None:
    clock = _Clock()
    dev = DevSource(clock)
    dev.publish("BookA", "prematch", [_fx("a1", [_x12(2.0, 3.0, 4.0)], clock())])
    hub, ep = _hub(clock, dev)
    hub.poll(ep)
    arb = ArbSearch(hub, clock=clock)
    srv = make_server(hub, arb, port=0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]

    def call(method, path, body=None, **headers):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request(method, path, body=json.dumps(body) if body is not None else None,
                  headers={"Host": f"127.0.0.1:{port}", **headers})
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, (json.loads(data) if r.getheader("Content-Type", "").startswith("application/json") else data)

    try:
        assert call("GET", "/api/books", Host="evil.example")[0] == 403          # DNS rebinding
        code, books = call("GET", "/api/books")
        assert code == 200 and [b["bookmaker"] for b in books["books"]] == ["BookA"]
        code, page = call("GET", "/")
        assert code == 200 and b"app.js" in page
        code, ev = call("GET", "/api/event?bk=BookA&src=prematch&fid=a1")
        assert code == 200 and ev["markets"][0]["key"] == "h2h"
        assert call("GET", "/api/event?bk=BookA&src=prematch&fid=nie")[0] == 404
        code, feed = call("GET", "/api/feed?bk=BookA&limit=10")
        assert code == 200 and feed["entries"][0]["k"] == "src_snapshot"
        # cudzí Origin nesmie spustiť hľadanie; s jednou stávkovkou je štart odmietnutý
        assert call("POST", "/api/arb/start", {}, Origin="http://evil.example")[0] == 403
        code, res = call("POST", "/api/arb/start", {}, Origin=f"http://127.0.0.1:{port}")
        assert code == 409 and not res["ok"] and not arb.running
    finally:
        srv.shutdown()
        srv.server_close()


def run() -> None:
    test_books_discovery()
    test_changes_and_lifecycle()
    test_restart_and_gap()
    test_feed_ring()
    test_arbitrage()
    test_server_access()
    print("inspector: OK")


if __name__ == "__main__":
    run()
