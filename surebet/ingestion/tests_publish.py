"""Offline testy publishera (surebet-ingest/1): skutočný HTTP príjem dashboardu na náhodnom porte localhostu,
export /odds/v1 z DevSource bez siete. Overuje kurzory dashboardu ako pravdu, neistý výsledok doručenia,
reštart exportu, dashboardu aj publishera, bye a natrvalo odmietnuté prúdy."""
from __future__ import annotations

import os
import shutil
import tempfile
import threading

import requests

from ..inspector.devsource import DevSource, _x12
from ..inspector.fleet import STALE_SEC, Fleet
from ..inspector.hub import Hub
from ..inspector.ingest import make_ingest_server
from ..inspector.producers import ProducersFile
from ..inspector.tests import _HTTP, _Clock, _fx
from .publish import ExportFeed, HttpSink, Publisher, SinkError

EXPORT = "http://export.test"


class _Dashboard:
    def __init__(self, clock, pf: ProducersFile, d: str, max_body: int | None = None):
        self.hub = Hub([], {}, clock=clock, history_dir=os.path.join(d, "hist"), min_free_mb=0)
        self.fleet = Fleet(self.hub, pf, clock=clock)
        self.srv = make_ingest_server(self.fleet, port=0, **({"max_body": max_body} if max_body else {}))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def view(self, bk="BookA"):
        ln = self.hub.lane(bk, create=False)
        return {v.source: v for v in ln.store.sources(bk)} if ln else {}

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.hub.close()


class _Lossy(HttpSink):
    """Dávka dorazí, odpoveď sa stratí (timeout po zápise) – výsledok doručenia je neznámy."""
    lose = False

    def send(self, envelope):
        out = super().send(envelope)
        if self.lose and envelope["batches"]:
            self.lose = False
            raise requests.ConnectionError("odpoveď stratená")
        return out


def _head(dev) -> tuple[str, int]:
    """Kurzor, ktorý by export práve vydal (epocha a revízia store exportu)."""
    b = ExportFeed(EXPORT, http=_HTTP({EXPORT: dev})).changes("BookA", "pre", None)
    return b["epoch"], b["seq"]


def _pub(dev, url, token, clock, cls=HttpSink, **kw) -> Publisher:
    feed = ExportFeed(EXPORT, http=_HTTP({EXPORT: dev}))
    return Publisher(feed, cls(url, token), clock=clock, sleep=lambda s: None, **kw)


def test_publisher() -> None:
    d = tempfile.mkdtemp(prefix="publish-test-")
    clock = _Clock()
    pf = ProducersFile(os.path.join(d, "p.json"))
    token = pf.add("srvA", ["BookA"])
    dash = _Dashboard(clock, pf, d)
    try:
        dev = DevSource(clock)
        dev.publish("BookA", "pre", [_fx("e1", [_x12(2.0, 3.0, 4.0)], clock())])
        dev.publish("BookZ", "pre", [_fx("z1", [_x12(2.0, 3.0, 4.0)], clock())])
        pub = _pub(dev, dash.url, token, clock, cls=_Lossy)
        assert pub.step() == 2 and not pub.unsure
        v = dash.view()["srvA/main/pre"]
        assert (v.epoch, v.seq) == _head(dev) and v.usable
        assert pub.streams[("BookA", "pre")].cursor == (v.epoch, v.seq)
        # nepovolená stávkovka: natrvalo odmietnutá -> stlmená, nič sa neopakuje
        assert pub.streams[("BookZ", "pre")].muted_until > clock()
        assert pub.step() == 0                          # bez zmeny a pred heartbeatom sa neposiela nič
        clock.t += 1.0
        assert pub.step() == 1                          # heartbeat = natívna prázdna delta (rovnaký seq)
        v = dash.view()["srvA/main/pre"]
        assert v.counters["deltas"] == 1 and v.seq == _head(dev)[1]

        # neistý výsledok: dávka prišla, odpoveď nie -> synchronizácia kurzorov, nič sa nezapíše dvakrát
        dev.publish("BookA", "pre", [_fx("e1", [_x12(2.5, 3.0, 4.0)], clock())])
        pub.sink.lose = True
        try:
            pub.step()
            raise AssertionError("strata odpovede sa musí prejaviť")
        except requests.ConnectionError:
            pub.unsure = True                           # ako run_forever
        assert pub.step() == 0 and not pub.unsure       # kurzor dashboardu už dávku obsahuje
        v = dash.view()["srvA/main/pre"]
        assert v.seq == _head(dev)[1] and v.counters["snapshots"] == 1
        assert not v.counters.get("duplicates") and not v.counters.get("gaps")
        assert [m.selections[0].price for m in v.fixtures[0].markets] == [2.5]

        # reštart exportu (nová epocha) -> snímka bez zásahu
        dev.restart()
        dev.publish("BookA", "pre", [_fx("e1", [_x12(2.6, 3.0, 4.0)], clock())])
        assert pub.step() == 1
        v = dash.view()["srvA/main/pre"]
        assert v.epoch == dev.store.id and v.counters["snapshots"] == 2

        # bye a nový beh publishera: žiadny konflikt, prúd pokračuje deltou (bez novej snímky)
        pub.stop()
        assert "producer_bye" in {s.id: s.why for s in dash.hub.streams("BookA")}["srvA/main/pre"]
        pub2 = _pub(dev, dash.url, token, clock)
        assert pub2.step() == 1 and pub2.run != pub.run
        v = dash.view()["srvA/main/pre"]
        assert v.counters["snapshots"] == 2 and all(s.available for s in dash.hub.streams("BookA"))

        # beh bez bye (pád): kým starý beh nemlčí STALE_SEC, nový dostane 409; potom prevezme
        pub3 = _pub(dev, dash.url, token, clock)
        try:
            pub3.step()
            raise AssertionError("súbežný beh tej istej inštancie musí dostať 409")
        except SinkError as e:
            assert e.status == 409 and e.code == "instance_conflict"
        clock.t += STALE_SEC + 1
        assert pub3.step() == 1
        # Po odmlke už export nepredĺži platnosť starého kurzu: pred skúškou medzery zosúlaď živý stav.
        dev.publish("BookA", "pre", [_fx("e1", [_x12(2.6, 3.0, 4.0)], clock())])
        pub3.step()
        assert pub3.streams[("BookA", "pre")].cursor == _head(dev) and dash.view()["srvA/main/pre"].usable

        # reštart dashboardu (prázdna pamäť): publisher pošle deltu, dostane medzeru, potom snímku
        dash.close()
        dash = _Dashboard(clock, pf, d)
        pub3.sink.url = dash.url + "/ingest/v1/batches"
        dev.publish("BookA", "pre", [_fx("e1", [_x12(2.7, 3.0, 4.0)], clock())])
        pub3.step()
        assert pub3.streams[("BookA", "pre")].cursor is None
        assert pub3.step() == 1
        v = dash.view()["srvA/main/pre"]
        assert (v.epoch, v.seq) == _head(dev) and v.usable

        # export nedostupný: obálky ďalej (spojenie), problém hlásený, dáta po ttl zastarajú samé
        pub3.feed = ExportFeed(EXPORT, http=_HTTP({}))
        clock.t += 1.0
        assert pub3.step() == 0 and pub3.problems
        srv = {r["server"]: r for r in dash.fleet.view()["servers"]}["srvA"]
        assert srv["problems"] and srv["state"] in ("online", "degraded")
        clock.t += 30
        assert not dash.view()["srvA/main/pre"].usable
    finally:
        dash.close()
        shutil.rmtree(d, ignore_errors=True)


def test_oversized_batch_mutes_only_its_stream() -> None:
    """Snímku nemožno deliť: ak je nad limitom dashboardu, stojí len jej prúd (s problémom), ostatné idú."""
    d = tempfile.mkdtemp(prefix="publish-test-")
    clock = _Clock()
    pf = ProducersFile(os.path.join(d, "p.json"))
    token = pf.add("srvA", ["BookA"])
    dash = _Dashboard(clock, pf, d, max_body=20_000)
    try:
        dev = DevSource(clock)
        dev.publish("BookA", "big", [_fx(f"e{i}", [_x12(2.0, 3.0, 4.0)], clock()) for i in range(60)])
        dev.publish("BookA", "pre", [_fx("e1", [_x12(2.0, 3.0, 4.0)], clock())])
        pub = _pub(dev, dash.url, token, clock)
        assert pub.step() == 1                          # obálka s oboma -> 413 -> po jednej: prejde len "pre"
        assert set(dash.view()) == {"srvA/main/pre"}
        big = pub.streams[("BookA", "big")]
        assert big.muted_until > clock() and big.counters["too_large"] == 1 and "nad limitom" in big.mute_why
        clock.t += 1.0
        pub.step()
        assert any("nad limitom" in p for p in pub.problems)   # problém ide v obálke na dashboard
        assert dash.fleet.view(clock())["servers"][0]["problems"]
    finally:
        dash.close()
        shutil.rmtree(d, ignore_errors=True)


def test_sink_rules() -> None:
    for url in ("http://10.0.0.5:8791", "ftp://127.0.0.1", "nic"):
        try:
            HttpSink(url, "t")
            raise AssertionError(url)
        except ValueError:
            pass
    try:
        HttpSink("http://127.0.0.1:8791", "")
        raise AssertionError("bez tokenu")
    except ValueError:
        pass
    assert HttpSink("https://dash.example:8791", "t").url == "https://dash.example:8791/ingest/v1/batches"


def run() -> None:
    test_sink_rules()
    test_publisher()
    test_oversized_batch_mutes_only_its_stream()
    print("publish: OK")


if __name__ == "__main__":
    run()
