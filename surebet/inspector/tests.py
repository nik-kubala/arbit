"""Offline testy inšpektora kurzov: objavenie stávkoviek, kanál zmien, životný cyklus trhov, reštart/medzera
zdroja, oddelené a trvalé histórie stávkoviek, ručná arbitráž a HTTP server (API, SSE). Export /odds/v1 sa volá
priamo cez `wire.respond` (bez siete); server sa testuje na náhodnom porte localhostu."""
from __future__ import annotations

import http.client
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
from dataclasses import replace

import requests

from .. import config
from ..ingestion import registry, wire
from ..ingestion.contract import DELTA, SNAPSHOT, SUSPENDED, Batch, Fixture, Health, Semantics, from_json, to_json
from .arb import ArbSearch
from .devsource import A, B, Demo, DevSource, _totals, _x12, pump
from .history import History
from .hub import Endpoint, Hub, _endpoint_for, endpoints_from_config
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


_HUBS: list[Hub] = []


def _mkhub(*a, **kw) -> Hub:
    kw.setdefault("min_free_mb", 0)     # výsledok testu nesmie závisieť od voľného miesta stroja
    hub = Hub(*a, **kw)
    _HUBS.append(hub)                   # run() ich zavrie a zmaže dočasné histórie
    return hub


def _rows(hub: Hub, after: int = 0, bk: str = "BookA") -> list[dict]:
    return [json.loads(j) for j in hub.lane(bk).tracker.since(after, 10_000)[0]]


def _kinds(hub: Hub, after: int = 0, bk: str = "BookA") -> list[str]:
    return [e["k"] for e in _rows(hub, after, bk)]


def _seq(hub: Hub, bk: str = "BookA") -> int:
    return hub.lane(bk).tracker.seq


def _hub(clock, dev: DevSource, enabled=None, **kw) -> tuple[Hub, Endpoint]:
    ep = Endpoint(DEV, "test")
    return _mkhub([ep], enabled or {}, clock=clock, http=_HTTP({DEV: dev}), **kw), ep


def test_books_discovery() -> None:
    # žiadna stávkovka: prázdne záložky
    assert _mkhub([], {}, http=_HTTP({})).books()["books"] == []
    # zapnutá stávkovka s nedostupným exportom je viditeľná ako „nedostupná“, nie ako vypnutá
    info = registry.infos()["fortuna"]
    ep = Endpoint(_endpoint_for(info), "test")
    hub = _mkhub([ep], {info.bookmaker: info}, http=_HTTP({}))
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
    seq = _seq(hub)

    clock.t += 5
    pub(_x12(2.2, 3.0, 3.8), _totals(2.5, 1.9, 1.9))
    hub.poll(ep)
    rows = _rows(hub, seq)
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
    seq = _seq(hub)
    clock.t += 5
    pub(replace(_x12(2.2, 3.0, 3.8), status=SUSPENDED), _totals(2.5, 1.9, 1.9))
    hub.poll(ep)
    assert "market_suspended" in _kinds(hub, seq)
    mk = {m["id"]: m for m in hub.event("BookA", "prematch", "a1")["markets"]}
    assert mk["1x2"]["status"] == "suspended" and mk["1x2"]["key"] is None and mk["1x2"]["why"] == "market_suspended"
    clock.t += 5
    seq = _seq(hub)
    pub(_x12(2.2, 3.0, 3.8), _totals(2.5, 1.9, 1.9))
    hub.poll(ep)
    assert "market_reopened" in _kinds(hub, seq)
    mk = {m["id"]: m for m in hub.event("BookA", "prematch", "a1")["markets"]}
    assert mk["1x2"]["status_change"]["from"] == "suspended"

    # odstránený trh ostane v nedávnej histórii ako odstránený, nie ako aktívny kurz
    seq = _seq(hub)
    clock.t += 5
    pub(_x12(2.2, 3.0, 3.8))
    hub.poll(ep)
    assert "market_removed" in _kinds(hub, seq)
    ev = hub.event("BookA", "prematch", "a1")
    assert [m["id"] for m in ev["markets"]] == ["1x2"] and [g["id"] for g in ev["gone"]] == ["ou2.5"]
    assert ev["gone"][0]["removed_at"] == clock.t

    # odstránené ID sa vráti s inou čiarou = nový trh; potom zmena významu pod tým istým ID = redefinícia,
    # v oboch prípadoch bez porovnania cien (2.5 → 3.5 nie je pohyb kurzu)
    seq = _seq(hub)
    clock.t += 5
    pub(_x12(2.2, 3.0, 3.8), replace(_totals(3.5, 2.6, 1.5), id="ou2.5"))
    hub.poll(ep)
    k = _kinds(hub, seq)
    assert "market_new" in k and "price_up" not in k and "price_down" not in k, k
    clock.t += 5
    seq = _seq(hub)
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
    seq = _seq(hub)
    hub.poll(ep)
    rows = _rows(hub, seq)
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
    seq = _seq(hub)
    ln = hub.lane("BookA")
    st = hub._apply(ln, bad, 0)
    assert st.resync and _kinds(hub, seq) == ["src_gap"]
    assert hub.books()["books"][0]["state"] != "ok"
    ep.cursor[("BookA", "prematch")] = None                     # ako hub po resync: ďalšie čítanie = snímka
    clock.t += 1
    hub.poll(ep)
    assert hub.books()["books"][0]["state"] == "ok"
    # nedostupný export: prechod sa zapíše raz, nie pri každom pokuse
    hub._http = _HTTP({})
    seq = _seq(hub)
    hub.poll(ep)
    hub.poll(ep)
    assert _kinds(hub, seq) == ["src_unreachable"]


def test_history() -> None:
    d = tempfile.mkdtemp(prefix="inspector-test-")
    path = os.path.join(d, "BookA.sqlite")
    clock = _Clock()
    try:
        tr = Tracker(History(path, clock=clock, min_free_mb=0), clock, recent=3)
        for i in range(8):
            tr.source_event("BookA", "s", "src_error", f"e{i}")
        q = lambda rows: [json.loads(r)["q"] for r in rows]                      # noqa: E731
        # pamäť drží len 3 záznamy, staršie sa dočítajú z disku – nič sa nestratí
        rows, lost, upto = tr.since(0)
        assert not lost and q(rows) == list(range(1, 9)) and upto == 8
        tr.history.flush()
        rows, lost, upto = tr.since(2, limit=3)
        assert not lost and q(rows) == [3, 4, 5] and upto == 5
        assert q(tr.page(8, 2)) == [7, 6]                                          # stránkovanie od najnovších
        assert tr.since(8) == ([], False, 8)
        epoch = tr.epoch
        tr.history.close()
        # reštart inšpektora: rovnaká epocha, seq pokračuje, stará história je čitateľná
        h = History(path, retain_days=1, clock=clock, min_free_mb=0)
        tr = Tracker(h, clock, recent=3)
        assert (tr.epoch, tr.seq, h.restored) == (epoch, 8, 8)
        clock.t += 2 * 86400
        tr.source_event("BookA", "s", "src_error", "po reštarte")
        assert tr.seq == 9
        h.flush()
        # retencia podľa času zmaže staré záznamy a čitateľ sa o strate dozvie (nie tichá medzera)
        h.prune()
        rows, lost, upto = tr.since(0)
        assert lost and q(rows) == [9] and upto == 9 and h.oldest() == 9
        h.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _ev(h: History, q: int, t: float = 1_000_000.0) -> str:
    j = json.dumps({"q": q, "t": t, "k": "price_up", "b": "BookA", "s": "live", "f": f"fx{q % 7}",
                    "e": f"Zápas {q % 7} Domáci – Hostia", "m": "1x2", "mn": "Výsledok zápasu", "o": 2.0, "n": 2.1},
                   ensure_ascii=False, separators=(",", ":"))
    h.add((q, t, "price_up", "live", f"fx{q % 7}", "soccer", 1, j))
    return j


def test_history_storage() -> None:
    """Kompresia so slovníkom a čítanie starého formátu; rezerva disku a diery; chyba zápisu nič nestratí."""
    from . import history as hmod
    d = tempfile.mkdtemp(prefix="inspector-test-")
    path = os.path.join(d, "BookA.sqlite")
    every = hmod.DICT_EVERY
    try:
        # súbor zo staršej verzie: JSON ako text, bez stĺpca z
        con = sqlite3.connect(path)
        con.executescript("CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);"
                          "INSERT INTO meta VALUES ('epoch', 'oldepoch');"
                          "CREATE TABLE entries (q INTEGER PRIMARY KEY, t REAL NOT NULL, k TEXT NOT NULL, s TEXT, "
                          "f TEXT, sp TEXT, l INTEGER, j TEXT NOT NULL);")
        old = '{"q":1,"t":1000000.0,"k":"src_snapshot","b":"BookA","s":"live"}'
        con.execute("INSERT INTO entries VALUES (1, 1000000.0, 'src_snapshot', 'live', NULL, NULL, NULL, ?)", (old,))
        con.commit()
        con.close()
        hmod.DICT_EVERY = 300                       # viac slovníkov na malej vzorke
        h = History(path, min_free_mb=0)
        assert (h.epoch, h.last_q) == ("oldepoch", 1)
        want = {1: old}
        for q in range(2, 1202):
            want[q] = _ev(h, q)
            if q % 200 == 0:
                h.flush()
        h.flush()
        assert h.since(0, 5000) == sorted(want.items())
        assert [q for q, _ in h.page(None, 3, fixture="fx3")] == [1200, 1193, 1186]
        s = h.stats()
        assert s["json_ratio"] > 1.5 and s["rows"] == 1201, s
        assert h._w.execute("SELECT count(*) FROM dicts").fetchone()[0] >= 3
        h.close()
        # reštart: slovníky z disku; retencia veľkosťou zmaže aj nepoužívané slovníky, zvyšok ostane čitateľný
        h = History(path, retain_days=0, retain_mb=0.2, min_free_mb=0)
        assert h.since(0, 5000) == sorted(want.items())
        h.prune()
        rest = h.since(0, 5000)
        assert rest and rest == [(q, want[q]) for q, _ in rest] and rest[-1][0] == 1201 and rest[0][0] > 1, len(rest)
        live = {r[0] for r in h._w.execute("SELECT DISTINCT z FROM entries")}
        assert {r[0] for r in h._w.execute("SELECT id FROM dicts")} == live
        h.close()

        # rezerva disku: zápis stojí, nič sa nemaže, fronta má strop, chýbajúci úsek je diera (nie tichá súvislosť)
        free = [10 ** 12]
        h = History(os.path.join(d, "Disk.sqlite"), min_free_mb=1000, pending_max=5, disk_free=lambda: free[0])
        tr = Tracker(h, _Clock(), recent=2)
        for q in range(1, 4):
            _ev(h, q)
        assert h.flush() == 3
        free[0] = 500 * 1024 * 1024
        assert h.flush() == 0 and h.paused == "disk"
        for q in range(4, 13):
            _ev(h, q)
        assert h.room(timeout=0) and h.stats()["pending"] == 5 and h.dropped == 4    # 4..8 vo fronte, 9..12 diera
        assert h._w.execute("SELECT count(*) FROM entries").fetchone()[0] == 3      # pozastavenie nič nemaže
        free[0] = 10 ** 12
        assert h.flush() == 5 and h.paused is None
        for q in range(13, 15):
            _ev(h, q)
        h.flush()
        tr._seq = 14
        rows, lost, upto = tr.since(0)
        assert not lost and upto == 8 and len(rows) == 8
        rows, lost, upto = tr.since(8)
        assert lost and upto == 14 and [json.loads(r)["q"] for r in rows] == [13, 14]
        st = h.stats()
        assert (st["holes"], st["missing"], st["rows"]) == (1, 4, 10), st
        h.close()
        h = History(os.path.join(d, "Disk.sqlite"), min_free_mb=0)
        assert h.last_q == 14 and h.stats()["holes"] == 1                 # diera a seq prežijú reštart
        h.close()

        # chyba SQLite uprostred zápisu: transakcia sa vráti, záznamy ostanú vo fronte a ďalší zápis prejde
        h = History(os.path.join(d, "Err.sqlite"), min_free_mb=0)
        real = h._w

        class Failing:
            def __getattr__(self, name):
                return getattr(real, name)

            def executemany(self, sql, rows):
                raise sqlite3.OperationalError("database or disk is full")
        h._w = Failing()
        for q in range(1, 6):
            _ev(h, q)
        try:
            h.flush()
            raise AssertionError("chyba zápisu sa stratila")
        except sqlite3.OperationalError:
            pass
        h._w = real
        assert not real.in_transaction and h.flush() == 5 and [q for q, _ in h.since(0, 10)] == [1, 2, 3, 4, 5]
        h.close()
    finally:
        hmod.DICT_EVERY = every
        shutil.rmtree(d, ignore_errors=True)



def test_history_queue_cap_with_flush_in_flight() -> None:
    """Strop nezapísanej fronty platí aj na práve zapisovanú dávku: inak sa počas zápisu fronta naplní znova
    a po rollbacku sa obe časti zlúčia nad strop (RAM bez limitu). Zahodené seq sú diera, poradie ostáva."""
    d = tempfile.mkdtemp(prefix="inspector-test-")
    try:
        h = History(os.path.join(d, "Q.sqlite"), min_free_mb=0, pending_max=10)

        def fill(n):
            for _ in range(n):
                _ev(h, h.last_q + 1)

        fill(30)
        assert h.stats()["pending"] == 20 and h.dropped == 10       # tvrdý strop = 2× pending_max
        real = h._encode

        def fail(rows):
            fill(30)                            # príjem beží ďalej, kým zapisovač drží oddelenú dávku
            assert h.stats()["pending"] == 20, h.stats()["pending"]
            raise sqlite3.OperationalError("simulated write failure")

        h._encode = fail
        for _ in range(3):
            try:
                h.flush()
                raise AssertionError("chyba zápisu sa stratila")
            except sqlite3.OperationalError:
                pass
            assert h.stats()["pending"] == 20, h.stats()["pending"]
        h._encode = real
        assert h.flush() == 20
        assert [q for q, _ in h.since(0, 100)] == list(range(1, 21))     # poradie, najstaršie záznamy
        st = h.stats()
        assert (st["holes"], st["missing"], st["rows"], st["last_q"]) == (1, 100, 20, 120), st
        h.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _churn(dev: DevSource, clock: _Clock, heavy: int, light_every: int, rounds: int, hub: Hub, ep: Endpoint) -> None:
    """Heavy = veľa LIVE zmien v každom kole (ako TIPOS), Light = občasná zmena PREMATCH (ako Fortuna)."""
    for r in range(rounds):
        clock.t += 1
        p = 2.0 + (r % 2) / 10
        dev.publish("Heavy", "live", [_fx(f"h{i}", [_x12(p, 3.0 + i / 100, 4.0 - (r % 2) / 10)], clock(), live=True)
                                      for i in range(heavy)])
        lp = 2.0 + (r // light_every % 2) / 10
        dev.publish("Light", "prematch", [_fx("l1", [_x12(lp, 3.0, 4.0)], clock())])
        hub.poll(ep)


def test_lane_isolation() -> None:
    clock = _Clock()
    dev = DevSource(clock)
    hub, ep = _hub(clock, dev, retain_mb=0.25)
    _churn(dev, clock, heavy=40, light_every=10, rounds=60, hub=hub, ep=ep)
    heavy, light = hub.lane("Heavy"), hub.lane("Light")
    light_before = _rows(hub, 0, "Light")
    assert heavy.tracker.seq > 4000 and len(light_before) == light.tracker.seq == 6, (heavy.tracker.seq, light_before)
    hub.flush()
    for ln in hub.lanes():
        ln.history.prune()
    # rozpočet disku dosiahla len Heavy – maže sa v jej súbore, história Light ostáva celá
    assert heavy.history.oldest() > 1 and heavy.history.size() < 2 * 0.25 * 1024 * 1024
    rows, lost, _ = light.tracker.since(0, 10_000)
    assert not lost and [json.loads(r) for r in rows] == light_before
    assert all(e["b"] == "Light" for e in light_before)
    # číslovanie a epochy sú vlastné každej stávkovke
    assert heavy.tracker.epoch != light.tracker.epoch
    # výpadok exportu jednej stávkovky nezmení stav ani históriu druhej
    dev_b = DevSource(clock)
    dev_b.publish("Other", "live", [_fx("o1", [_x12(2.0, 3.0, 4.0)], clock(), live=True)])
    ep_a, ep_b = Endpoint(DEV, "test"), Endpoint("http://other.test", "test")
    hub2 = _mkhub([ep_a, ep_b], {}, clock=clock, http=_HTTP({DEV: dev, "http://other.test": dev_b}))
    hub2.poll(ep_a)
    hub2.poll(ep_b)
    seq_light = _seq(hub2, "Light")
    hub2._http = _HTTP({DEV: dev})                                      # druhý export zomrie
    clock.t += 1
    hub2.poll(ep_a)
    hub2.poll(ep_b)
    rows = {r["bookmaker"]: r["state"] for r in hub2.books()["books"]}
    assert rows["Light"] == "ok" and rows["Heavy"] == "ok", rows
    assert _seq(hub2, "Light") == seq_light and _kinds(hub2, 0, "Other")[-1] == "src_unreachable"


def test_persistent_restart() -> None:
    d = tempfile.mkdtemp(prefix="inspector-test-")
    try:
        clock = _Clock()
        dev = DevSource(clock)
        dev.publish("BookA", "prematch", [_fx("a1", [_x12(2.0, 3.0, 4.0)], clock())])
        hub, ep = _hub(clock, dev, history_dir=d)
        hub.poll(ep)
        clock.t += 1
        dev.publish("BookA", "prematch", [_fx("a1", [_x12(2.2, 3.0, 4.0)], clock())])
        hub.poll(ep)
        before = _rows(hub)
        epoch = hub.lane("BookA").tracker.epoch
        hub.close()
        # nový proces inšpektora nad tým istým adresárom: história ostáva, seq pokračuje
        clock.t += 60
        dev.publish("BookA", "prematch", [_fx("a1", [_x12(2.4, 3.0, 4.0)], clock())])
        hub, ep = _hub(clock, dev, history_dir=d)
        assert hub.lane("BookA").tracker.epoch == epoch
        assert [e for e in _rows(hub)] == before
        hub.poll(ep)
        after = _rows(hub, before[-1]["q"])
        # stav pred reštartom sa neporovnáva: 2.2 → 2.4 počas vypnutia nie je zaznamenaný pohyb, len poctivá snímka
        assert [e["k"] for e in after] == ["src_snapshot"] and "predošlého behu" in after[0]["x"], after
        price = hub.feed("BookA", None, 10, kinds={"price_up"})
        assert [(e["o"], e["n"]) for e in price] == [(2.0, 2.2)]
        hub.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)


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

    from pathlib import Path
    from unittest.mock import patch
    from ..identity import exact_name
    from ..match_store import MatchStore
    with tempfile.TemporaryDirectory() as directory:
        path = str(Path(directory) / "registry.sqlite3")
        store = MatchStore(path)
        try:
            for book in (A, B):
                store.record_verified_binding("competition", book, "prematch", "soccer",
                                              "demo-liga", "demo-league",
                                              provenance="Offline demo fixture", author="test")
                for name in ("Alfa FC", "Beta United", "Gama", "Delta"):
                    native = exact_name(name)
                    store.record_verified_binding("participant", book, "prematch", "soccer",
                                                  native, native, provenance="Offline demo fixture", author="test")
        finally:
            store.close()
        with patch.object(config, "MATCH_STORE_FILE", path):
            _arbitrage_demo()


def _arbitrage_demo() -> None:

    # demo: jediný skutočný surebet (1X2), pasce (iná čiara, predĺženie, pozastavený, starý, bez významu) nie
    dev = DevSource()
    demo = Demo(port=0, events=20)
    pump(dev, [demo], now=demo.t0)
    hub, ep = _hub(time.time, dev)
    hub.poll(ep)
    # rodina neznáma registru ani konfigurácii: arbitráž stávkovky vyradí (fail closed), nič nehádá
    elig = ArbSearch(hub).eligibility()
    assert not elig["ok"] and {e["bookmaker"] for e in elig["excluded"]} == {A, B}, elig
    hub, ep = _hub(time.time, dev, families={A: A, B: B})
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
    assert opps[0]["identity_verified"] and opps[0]["equivalence"]["verified"]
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
        assert call("GET", "/api/feed?bk=Nikto")[1]["entries"] == []
        code, ops = call("GET", "/api/ops")
        assert code == 200 and ops["modes"]["BookA/prematch"]["ingesting"] is True, ops
        assert call("GET", "/api/ops")[1]["host"] == {"configured": False, "host": None, "error": None}
        assert call("GET", "/api/host")[1]["configured"] is False

        # SSE: dobehnutie od kurzora, nové záznamy prúdom, obnova cez Last-Event-ID bez duplicít
        def sse(path, **headers):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request("GET", path, headers={"Host": f"127.0.0.1:{port}", **headers})
            r = c.getresponse()

            def events(n):
                out, ev = [], {}
                while len(out) < n:
                    line = r.fp.readline().decode().rstrip("\n")
                    if not line:
                        if ev:
                            out.append(ev)
                            ev = {}
                    elif not line.startswith(":"):
                        k, _, v = line.partition(": ")
                        ev[k] = v
                return out
            return c, events

        epoch = hub.lane("BookA").tracker.epoch
        c, events = sse(f"/api/stream?bk=BookA&epoch={epoch}&after=0")
        hello, first = events(2)
        assert json.loads(hello["data"])["after"] == 0 and first["event"] == "entries"
        assert [e["k"] for e in json.loads(first["data"])] == ["src_snapshot"]
        clock.t += 1
        dev.publish("BookA", "prematch", [_fx("a1", [_x12(2.3, 3.0, 4.0)], clock())])
        hub.poll(ep)
        (nxt,) = events(1)
        assert [e["k"] for e in json.loads(nxt["data"])] == ["price_up"] and int(nxt["id"]) == _seq(hub)
        c.close()
        clock.t += 1
        dev.publish("BookA", "prematch", [_fx("a1", [_x12(2.1, 3.0, 4.0)], clock())])
        hub.poll(ep)                                         # zmena počas odpojenia klienta
        c, events = sse(f"/api/stream?bk=BookA&epoch={epoch}", **{"Last-Event-ID": nxt["id"]})
        hello, caught = events(2)
        assert [(e["k"], e["o"], e["n"]) for e in json.loads(caught["data"])] == [("price_down", 2.3, 2.1)]
        c.close()
        # iná epocha (iný adresár histórie) = klient začne od teraz, nie od cudzích čísel
        c, events = sse("/api/stream?bk=BookA&epoch=iny&after=0")
        assert json.loads(events(1)[0]["data"])["after"] == _seq(hub)
        c.close()
        # filtrované stránkovanie histórie
        code, feed = call("GET", f"/api/feed?bk=BookA&kinds=price_up,price_down&limit=1&before={_seq(hub)}")
        assert [e["k"] for e in feed["entries"]] == ["price_up"] and feed["seq"] == _seq(hub)
        # cudzí Origin nesmie spustiť hľadanie; s jednou stávkovkou je štart odmietnutý
        assert call("POST", "/api/arb/start", {}, Origin="http://evil.example")[0] == 403
        code, res = call("POST", "/api/arb/start", {}, Origin=f"http://127.0.0.1:{port}")
        assert code == 409 and not res["ok"] and not arb.running
    finally:
        srv.shutdown()
        srv.server_close()


def test_remote_split() -> None:
    """INGEST_REMOTE jednej stávkovky s viacerými producentmi ("|") = viac exportov; `_endpoint_for` berie prvý
    (rovnaké pravidlo ako scanner, aby `books()` nemiešal adresy)."""
    from unittest.mock import patch
    info = registry.infos()["fortuna"]
    with patch.object(config, "INGEST_REMOTE", {info.key: "http://a.test|http://b.test/"}), \
            patch.object(config, "BOOKMAKERS", [info.key]):
        eps = endpoints_from_config()
        assert [e.url for e in eps] == ["http://a.test", "http://b.test"], [e.url for e in eps]
        assert {e.origin for e in eps} == {f"INGEST_REMOTE {info.key}"}
        assert _endpoint_for(info) == "http://a.test"
    # prázdna hodnota = žiadny vzdialený export, ostáva lokálny port scannera
    with patch.object(config, "INGEST_REMOTE", {info.key: " | "}), patch.object(config, "BOOKMAKERS", [info.key]):
        local = f"http://127.0.0.1:{config.INGEST_PORT}"
        assert [e.url for e in endpoints_from_config()] == [local]
        assert _endpoint_for(info) == local


def test_producer_conflicts() -> None:
    """Dva exporty s ten istým (stávkovka, zdroj): číta prvý, druhý hlási duplicate_producer; dva rôzne
    použiteľné zdroje tej istej stávkovky s rovnakým režimom hlásia multiple_producers."""
    clock = _Clock()
    dev1, dev2 = DevSource(clock), DevSource(clock)
    dev1.publish("BookA", "prematch", [_fx("a1", [_x12(2.0, 3.0, 4.0)], clock())],
                 health=Health(True, "connected", (), ttl=10))
    dev2.publish("BookA", "prematch", [_fx("a1", [_x12(2.0, 3.0, 4.0)], clock())],
                 health=Health(True, "connected", (), ttl=10))
    dev2.publish("BookA", "prematch-live", [_fx("a1", [_x12(2.0, 3.0, 4.0)], clock())],
                  health=Health(True, "connected", (), ttl=10))
    ep1, ep2 = Endpoint("http://one.test", "test1"), Endpoint("http://two.test", "test2")
    hub = _mkhub([ep1, ep2], {}, clock=clock, http=_HTTP({"http://one.test": dev1, "http://two.test": dev2}))
    hub.poll(ep1)
    hub.poll(ep2)
    conf = hub.conflicts()
    assert any(c["kind"] == "duplicate_producer" and c["bookmaker"] == "BookA" and c["source"] == "prematch"
               and c["duplicate_export"] == ep2.url and c["owner_export"] == ep1.url for c in conf), conf
    assert not [c for c in conf if c["kind"] == "multiple_producers" and c["bookmaker"] != "BookA"], conf
    # duplicitný zdroj je pre dashboard nepoužiteľný: dve epochy toho istého zdroja sa nesmú striedať
    prem = next(s for s in hub.streams("BookA") if s.id == "prematch")
    assert not prem.available and any("duplicate_producer" in w for w in prem.why), prem.why
    assert next(s for s in hub.streams("BookA") if s.id == "prematch-live").available
    # zápas, ktorý nesie LEN duplicitný zdroj, sa do arbitráže nedostane (fail closed)
    dev1.publish("BookA", "prematch", [_fx("a1", [_x12(2.0, 3.0, 4.0)], clock()),
                                       _fx("a9", [_x12(2.0, 3.0, 4.0)], clock())],
                 health=Health(True, "connected", (), ttl=10))
    hub.poll(ep1)
    events, rep = hub.export("BookA", False, clock())
    assert "a9" not in [e.id.split(":", 1)[1] for e in events], [(e.id, rep.fixture_rejections)]
    res = hub.resolved("BookA")["a9"]
    assert res.fixture is None and res.reason == "no_available_stream", (res.reason, res.detail)
    # prematch + prematch-live obe s prematch zápasmi = rovnaký režim -> multiple_producers
    dev2.publish("BookA", "prematch-live", [_fx("a2", [_x12(2.0, 3.0, 4.0)], clock())],
                 health=Health(True, "connected", (), ttl=10))
    ep3 = Endpoint("http://three.test", "test3")
    dev3 = DevSource(clock)
    dev3.publish("BookA", "prematch-cdp", [_fx("a3", [_x12(2.0, 3.0, 4.0)], clock())],
                 health=Health(True, "connected", (), ttl=10))
    hub.endpoints.append(ep3)
    hub._http = _HTTP({"http://one.test": dev1, "http://two.test": dev2, "http://three.test": dev3})
    hub.poll(ep3)
    conf = hub.conflicts()
    multi = next(c for c in conf if c["kind"] == "multiple_producers" and c["bookmaker"] == "BookA"
                 and c["mode"] == "prematch")
    # identita producenta = export, nie vetva zdroja; duplicitný zdroj sa neráta vôbec
    assert multi["producers"] == sorted([ep2.url, ep3.url]), multi
    assert multi["sources"] == ["prematch-cdp", "prematch-live"], multi
    # po vypadnutí zdroja z ponuky duplicitná flag zmizne (dupes sa prepisujú, nie len pridávajú)
    dev2.restart()
    hub.poll(ep2)
    conf = hub.conflicts()
    assert not [c for c in conf if c["kind"] == "duplicate_producer"], conf


def test_producer_identity() -> None:
    """multiple_producers počíta producentov, nie zdroje: dve vetvy jedného exportu ani jednej inštancie
    (push prúdy `server/inštancia/zdroj`) nie sú dva producenti."""
    clock = _Clock()
    dev = DevSource(clock)
    dev.publish("BookA", "prematch", [_fx("a1", [_x12(2.0, 3.0, 4.0)], clock())],
                health=Health(True, "connected", (), ttl=10))
    dev.publish("BookA", "capture-x", [_fx("a2", [_x12(2.0, 3.0, 4.0)], clock())],
                health=Health(True, "connected", (), ttl=10))
    hub, ep = _hub(clock, dev)
    hub.poll(ep)
    assert not [c for c in hub.conflicts() if c["kind"] == "multiple_producers"], hub.conflicts()
    # push: dve vetvy jednej inštancie = ten istý producent
    def batch(source: str, fid: str, live: bool = False):
        from ..ingestion.adapter import BatchBuilder, Item
        from ..ingestion.contract import to_json
        builder = BatchBuilder("BookC", source, clock)
        fx = _fx(fid, [_x12(2.0, 3.0, 4.0)], clock(), live=live)
        return to_json(builder.build([Item.of(fx)], Health(True, "connected", (), ttl=10)))
    hub.push("BookC", "srvA/main/prematch", batch("srvA/main/prematch", "c1"))
    hub.push("BookC", "srvA/main/capture", batch("srvA/main/capture", "c2"))
    assert not [c for c in hub.conflicts() if c["kind"] == "multiple_producers"], hub.conflicts()
    # druhá inštancia (iný server) s tým istým režimom = skutočný konflikt producentov
    hub.push("BookC", "srvB/main/prematch", batch("srvB/main/prematch", "c3"))
    multi = next(c for c in hub.conflicts() if c["kind"] == "multiple_producers" and c["bookmaker"] == "BookC")
    assert multi["producers"] == ["srvA/main", "srvB/main"], multi


def test_ops_monitor() -> None:
    """--ops s bránou (surebet-collector-status/1) + generický JSON + --host-status; ingesting len s platným kurzom."""

    import tempfile
    from .ops import OpsMonitor, parse_ops, read_host, summarize
    clock = _Clock()
    gateway = {"schema": "surebet-collector-status/1", "role": "cdp-gateway", "at": clock.t,
               "started_at": clock.t - 100,
               "automats": {"prematch": {"last_contact_at": clock.t - 2, "last_upload_at": clock.t - 3,
                                        "uploads": 10, "items": 500, "heartbeat": {}, "version": "cdp-1"}},
               "sites": {"nike": {"bookmaker": "NikeSK", "state": "enabled", "reason": None, "since": None,
                                  "accepted": 42, "rejected": {}, "last_accept_at": clock.t - 3,
                                  "collector_state": {"fixtures": 2}, "collector_state_at": clock.t - 3,
                                  "source": {"name": "prematch", "usable": True, "state": "ok", "reasons": [],
                                             "age": 1.0, "fixtures": 2, "markets": 6, "selections": 18},
                                  "package": {}}},
               "telemetry": {}, "unrouted": {}}
    generic = {"status": "ok", "uptime": 123}

    def fake_get(url, timeout):
        if "gateway" in url:
            return gateway
        if "other" in url:
            return generic
        raise RuntimeError("connection refused")

    host_file = tempfile.mktemp(prefix="host-status-", suffix=".json")
    with open(host_file, "w") as f:
        json.dump({"schema": "surebet-host-status/1", "at": clock.t,
                   "host": {"hostname": "srv", "cpu_count": 4, "load": [0.5, 0.3, 0.2],
                            "mem_total_mb": 4096, "mem_available_mb": 2048, "swap_used_mb": 0,
                            "disks": [{"path": "/var/lib/surebet-server", "total_mb": 100000,
                                       "free_mb": 50000, "used_pct": 50.0}]},
                   "units": {"surebet-server-gateway.service": {"active": "active", "sub": "running", "main_pid": 1,
                    "since": clock.t - 100, "restarts": 0, "memory_mb": 128, "memory_peak_mb": None,
                    "memory_max_mb": None, "cpu_pct": 12.5, "cpu_seconds": 10.0, "tasks": 5}},
                   "alerts": []}, f)
    assert parse_ops(["a=http://x"]) == [("a", "http://x")]
    ops = OpsMonitor(parse_ops(["gateway=http://gateway/api/status", "other=http://other/status",
                                "down=http://down/status"]), host_status=host_file, clock=clock,
                     http_get=fake_get)
    ops.poll_once()
    rows = {r["name"]: r for r in ops.snapshot()}
    assert rows["gateway"]["reachable"] and rows["gateway"]["summary"]["schema"] == "surebet-collector-status/1"
    assert rows["gateway"]["summary"]["sites"]["nike"]["accepted"] == 42
    assert rows["other"]["summary"]["raw"] == generic
    assert rows["down"]["reachable"] is False and "connection refused" in rows["down"]["error"]
    h = read_host(host_file)
    assert h["host"]["host"]["hostname"] == "srv" and h["host"]["units"]["surebet-server-gateway.service"]["cpu_pct"] == 12.5
    assert read_host(None)["configured"] is False
    assert read_host("/nonexistent/host.json")["error"] is not None
    # hub: ingesting len s použiteľným zdrojom a čerstvými zápasmi
    dev = DevSource(clock)
    dev.publish("BookA", "prematch", [_fx("a1", [_x12(2.0, 3.0, 4.0)], clock())],
                health=Health(True, "connected", (), ttl=10))
    hub, ep = _hub(clock, dev)
    hub.ops = ops
    hub.poll(ep)
    view = hub.ops_view()
    assert view["host"]["host"]["host"]["hostname"] == "srv"
    assert view["modes"]["BookA/prematch"]["ingesting"] is True
    assert view["modes"]["BookA/prematch"]["fixtures"] == 1
    assert view["ingestion"]["per_source"]["BookA/prematch"]["markets"] == 1
    # bez zápasov len heartbeat -> ingesting False
    dev.restart()
    dev.publish("BookA", "prematch", [], health=Health(True, "connected", (), ttl=10))
    hub.poll(ep)
    view = hub.ops_view()
    assert view["modes"].get("BookA/prematch", {}).get("fixtures", 0) == 0
    import os
    os.unlink(host_file)


def test_ingesting_and_last_batch() -> None:
    """`ingesting` = použiteľný zdroj a aspoň jeden práve platný kurz (nie len prijaté zápasy/heartbeat);
    `last_batch` je čas poslednej dávky práve toho zdroja, nie celej stávkovky."""
    from ..ingestion.adapter import BatchBuilder, Item
    from ..ingestion.contract import to_json
    clock = _Clock()
    dev = DevSource(clock)
    t0 = clock.t

    def odds(now: float):
        return [_fx("a1", [replace(_x12(2.0, 3.0, 4.0), confirmed_at=t0)], now)]

    dev.publish("BookA", "prematch", odds(t0), health=Health(True, "connected", (), ttl=10))
    hub, ep = _hub(clock, dev)
    hub.poll(ep)
    view = hub.ops_view()
    mode = view["modes"]["BookA/prematch"]
    assert mode["ingesting"] is True and (mode["available"], mode["fixtures"], mode["eligible"]) == (True, 1, 1), mode
    assert mode["last_batch"] == t0 and view["ingestion"]["per_source"]["BookA/prematch"]["last_batch"] == t0
    # heartbeat po max_age: zdroj aj zápas sú čerstvé, ale trh nie -> kurz sa nesmie použiť, ingesting False
    clock.t = t0 + 31
    dev.publish("BookA", "prematch", odds(clock.t), health=Health(True, "connected", (), ttl=10))
    hub.poll(ep)
    mode = hub.ops_view()["modes"]["BookA/prematch"]
    assert (mode["available"], mode["fixtures"], mode["ingesting"]) == (True, 1, False), mode
    assert mode["last_batch"] == clock.t
    events, _rep = hub.export("BookA", False, clock.t)
    assert events == [], [e.id for e in events]                    # starý kurz sa neponúkne ani do arbitráže
    # pozastavený trh tiež nie je príjem kurzov
    clock.t += 1
    dev.publish("BookA", "prematch", [_fx("a1", [replace(_x12(2.0, 3.0, 4.0), status=SUSPENDED)], clock.t)],
                health=Health(True, "connected", (), ttl=10))
    hub.poll(ep)
    assert hub.ops_view()["modes"]["BookA/prematch"]["ingesting"] is False
    # neklasifikovaný trh s platnou cenou = príjem kurzov (collect all), ale arbitráž ho nepoužije
    clock.t += 1
    raw = _x12(2.0, 3.0, 4.0)
    raw = replace(raw, semantics=None, selections=tuple(replace(s, role=None) for s in raw.selections))
    dev.publish("BookA", "prematch", [_fx("a1", [raw], clock.t)], health=Health(True, "connected", (), ttl=10))
    hub.poll(ep)
    mode = hub.ops_view()["modes"]["BookA/prematch"]
    assert (mode["ingesting"], mode["eligible"]) == (True, 0), mode
    # druhý zdroj s vlastným časom dávky: last_batch sa nemieša medzi zdrojmi tej istej stávkovky
    pushed = clock.t + 7
    clock.t = pushed
    fx = _fx("c1", [_x12(2.0, 3.0, 4.0)], pushed)
    data = to_json(BatchBuilder("BookA", "srvA/main/capture", clock).build(
        [Item.of(fx)], Health(True, "connected", (), ttl=10)))
    hub.push("BookA", "srvA/main/capture", data)
    view = hub.ops_view()
    assert view["modes"]["BookA/srvA/main/capture"]["last_batch"] == pushed, view["modes"]
    assert view["modes"]["BookA/prematch"]["last_batch"] < pushed, view["modes"]
    assert view["ingestion"]["per_source"]["BookA/srvA/main/capture"]["last_batch"] == pushed
    assert view["ingestion"]["per_source"]["BookA/prematch"]["last_batch"] < pushed


def test_ops_redaction() -> None:
    """Token v URL `--ops` sa nesmie dostať do API ani do logov (URL sa rediguje aj v texte výnimky)."""
    from .ops import OpsMonitor, parse_ops, redact_url
    clock = _Clock()
    assert redact_url("http://user:pass@h.test:8781/api/status?token=tajne#x") == "http://h.test:8781/api/status"
    assert redact_url("http://[::1") == "?"

    secret = "http://user:pass@h.test:8781/api/status?token=tajne"
    ops = OpsMonitor(parse_ops([f"a={secret}"]), clock=clock, http_get=lambda url, timeout: {"status": "ok"})
    ops.poll_once()
    row = ops.snapshot()[0]
    assert row["reachable"] and row["url"] == "http://h.test:8781/api/status", row
    assert "tajne" not in json.dumps(row) and "pass@" not in json.dumps(row)
    # ešte nečítaný riadok je tiež bez tajomstva
    fresh = OpsMonitor(parse_ops(["b=http://tok:secret@h.test/x?k=1"]), clock=clock)
    assert fresh.snapshot()[0]["url"] == "http://h.test/x"
    # knižnica zopakuje celú URL v texte výnimky – nahradí sa redigovanou podobou
    def bad_get(url, timeout):
        raise RuntimeError(f"connection refused {url}")

    bad = OpsMonitor(parse_ops([f"c={secret}"]), clock=clock, http_get=bad_get)
    bad.poll_once()
    row = bad.snapshot()[0]
    assert row["reachable"] is False and "connection refused" in row["error"], row
    assert "tajne" not in row["error"] and "pass@" not in row["error"], row["error"]


def test_fixture_identity_from_export_and_push() -> None:
    from ..identity import SquadClass

    clock = _Clock()
    dev = DevSource(clock)
    fx = _fx("fixture", [_x12(2.1, 3.3, 3.7)], clock(), refs={"sportradar": "1001"},
             squad=SquadClass(gender="women", age="u19"))
    dev.publish("BookA", "prematch", [fx])
    hub, ep = _hub(clock, dev)
    hub.poll(ep)
    pulled = hub.track(("BookA", "prematch", fx.id)).fx
    assert pulled.squad == fx.squad and pulled.refs == fx.refs

    data = to_json(Batch("BookA", "native", "push-epoch", 1, SNAPSHOT, clock(),
                         Health(True, "connected"), fixtures=(fx,)))
    assert hub.push("BookA", "test/main/native", data).status == "applied"
    pushed = hub.track(("BookA", "test/main/native", fx.id)).fx
    assert pushed.squad == fx.squad and pushed.refs == fx.refs


def test_rejected_duplicate_in_snapshot_is_not_visible_in_history() -> None:
    clock = _Clock()
    hub, _ = _hub(clock, DevSource(clock))
    fx = _fx("duplicate", [_x12(2.1, 3.3, 3.7)], clock())
    batch = Batch("BookA", "native", "push-epoch", 1, SNAPSHOT, clock(), Health(True, "connected"),
                  fixtures=(fx, replace(fx, status="bad-status")))
    assert hub.push("BookA", "test/main/native", to_json(batch)).status == "applied"
    assert not hub.lane("BookA").store.sources()[0].fixtures
    assert hub.track(("BookA", "test/main/native", fx.id)) is None


def test_malformed_delta_leaves_previous_snapshot_intact() -> None:
    clock = _Clock()
    hub, _ = _hub(clock, DevSource(clock))
    stream = "test/main/native"
    fx = _fx("original", [_x12(2.1, 3.3, 3.7)], clock())
    batch = Batch("BookA", stream, "push-epoch", 1, SNAPSHOT, clock(), Health(True, "connected"), fixtures=(fx,))
    assert hub.push("BookA", stream, to_json(batch)).status == "applied"
    data = to_json(replace(batch, kind=DELTA, after=1, seq=2, removed=(fx.id,),
                           fixtures=(replace(fx, id="new"), replace(fx, id="invalid"))))
    data["fixtures"][1]["markets"][0]["id"] = []
    assert hub.push("BookA", stream, data).resync
    source = hub.lane("BookA").store.sources()[0]
    assert source.seq == 1 and not source.usable and [f.id for f in source.fixtures] == [fx.id]



def test_current_fixture_market_authority() -> None:
    """Bodová kontrola prijme len víťaznú kópiu trhu: hlavička zápasu a trh z doplnkového prúdu majú
    vlastného nosiča, takže noha z prúdu, ktorý trh nevyhral, sa neoverí – aj keď je to hlavička zápasu."""
    clock = _Clock()
    dev = DevSource(clock)
    dev.publish("BookA", "prematch", [_fx("a1", [_x12(2.0, 3.0, 4.0)], clock())])
    clock.t += 1
    carrier = replace(_fx("a1", [_x12(2.1, 3.1, 4.1), _totals(3.5, 2.2, 1.6)], clock()),
                      competition_id="carrier-competition")
    dev.publish("BookA", "prematch-live", [carrier])
    clock.t += 1
    dev.publish("BookA", "prematch", [_fx("a1", [_x12(2.0, 3.0, 4.0)], clock())])   # najnovší zápas = hlavička
    hub, ep = _hub(clock, dev)
    hub.poll(ep)
    now = clock.t + 1
    (r,) = hub.resolved("BookA").values()
    assert r.header == "prematch" and r.origin["ou3.5"][0] == "prematch-live", (r.header, r.origin)
    # trh ou3.5 nesie len doplnkový prúd: hlavička ho nemá, bodová kontrola ho prijme od jeho nosiča
    assert hub.current_fixture("BookA", "prematch", "a1", now, market_id="ou3.5") is None
    hit = hub.current_fixture("BookA", "prematch-live", "a1", now, market_id="ou3.5")
    assert hit and next(m for m in hit[0].markets if m.id == "ou3.5").selections[0].price == 2.2
    assert hit[0].competition_id == "carrier-competition"  # hlavička nesmie prepožičať identitu nosičovi
    # zápas ako celok (bez market_id) patrí hlavičke
    assert hub.current_fixture("BookA", "prematch-live", "a1", now) is None
    assert hub.current_fixture("BookA", "prematch", "a1", now)[0].id == "a1"


def test_current_fixture_rejects_stale_duplicate_and_vanished() -> None:
    """Staršia kópia trhu (aj po stiahnutí novším prúdom), duplicitný zdroj a zdroj, ktorý zmizol z ponuky
    všetkých exportov, nie sú autorita – bodová kontrola ich neprijme."""
    clock = _Clock()
    dev = DevSource(clock)
    dev.publish("BookA", "prematch", [_fx("a1", [_x12(2.0, 3.0, 4.0), _totals(2.5, 1.9, 1.9)], clock())])
    clock.t += 1
    dev.publish("BookA", "prematch-live", [_fx("a1", [_x12(2.2, 3.2, 4.2), _totals(2.5, 1.8, 2.0)], clock())])
    hub, ep = _hub(clock, dev)
    hub.poll(ep)
    now = clock.t + 1
    assert hub.current_fixture("BookA", "prematch", "a1", now, market_id="1x2") is None   # novšia kópia inde
    assert hub.current_fixture("BookA", "prematch-live", "a1", now, market_id="1x2") is not None
    # prematch-live stiahne ou2.5 novšou dávkou: staršia kópia z prematch sa nesmie použiť
    clock.t += 1
    dev.publish("BookA", "prematch-live", [_fx("a1", [_x12(2.2, 3.2, 4.2)], clock(),
                                              participant_ids=("new-home", "new-away"))])
    hub.poll(ep)
    now = clock.t + 1
    (r,) = hub.resolved("BookA").values()
    assert r.markets["ou2.5"]["reason"] == "withdrawn_in_newer", r.markets
    assert hub.current_fixture("BookA", "prematch", "a1", now, market_id="ou2.5") is None
    # zdroj, ktorý prestal byť v ponuke exportu, nikto nepotvrdzuje
    dev.restart()
    hub.poll(ep)
    assert hub.current_fixture("BookA", "prematch-live", "a1", now, market_id="1x2") is None
    # dva exporty ponúkajú ten istý (stávkovka, zdroj): dve epochy toho istého zdroja sa nesmú striedať
    clock = _Clock()
    dev1, dev2 = DevSource(clock), DevSource(clock)
    for dev_ in (dev1, dev2):
        dev_.publish("BookA", "prematch", [_fx("a1", [_x12(2.0, 3.0, 4.0)], clock())])
    ep1, ep2 = Endpoint("http://one.test", "t1"), Endpoint("http://two.test", "t2")
    dup = _mkhub([ep1, ep2], {}, clock=clock, http=_HTTP({"http://one.test": dev1, "http://two.test": dev2}))
    dup.poll(ep1)
    dup.poll(ep2)
    assert dup.current_fixture("BookA", "prematch", "a1", clock.t, market_id="1x2") is None


def test_snapshot_is_one_instant_across_lanes_and_catalog() -> None:
    """Snímka drží jeden okamih pre celý výpočet: dávka prijatá počas nej bodovú kontrolu nezmení,
    vnorená snímka je tá istá a po skončení snímky tá istá otázka vidí novší stav."""
    clock = _Clock()
    dev = DevSource(clock)
    dev.publish("BookA", "prematch", [_fx("a1", [_x12(2.0, 3.0, 4.0)], clock())])
    hub, ep = _hub(clock, dev)
    hub.poll(ep)
    now = clock.t + 1
    assert hub.current_fixture("BookA", "prematch", "a1", now, market_id="1x2") is not None
    with hub.snapshot(now) as snap:
        inside = hub.current_fixture("BookA", "prematch", "a1", now, market_id="1x2")
        clock.t += 1
        dev.publish("BookA", "prematch-live", [_fx("a1", [_x12(2.5, 3.0, 4.0)], clock())])
        hub.poll(ep)                                   # novšia dávka: zápas aj trh teraz patrí inému prúdu
        assert hub.current_fixture("BookA", "prematch", "a1", now, market_id="1x2") == inside
        with hub.snapshot(clock.t) as same:
            assert same is snap
    assert inside is not None
    assert hub.current_fixture("BookA", "prematch", "a1", now, market_id="1x2") is None
    assert hub.current_fixture("BookA", "prematch-live", "a1", now, market_id="1x2") is not None


def run() -> None:
    try:
        test_books_discovery()
        test_changes_and_lifecycle()
        test_restart_and_gap()
        test_history()
        test_history_storage()
        test_history_queue_cap_with_flush_in_flight()
        test_lane_isolation()
        test_persistent_restart()
        test_arbitrage()
        test_server_access()
        test_remote_split()
        test_producer_conflicts()
        test_producer_identity()
        test_ops_monitor()
        test_ingesting_and_last_batch()
        test_ops_redaction()
        test_fixture_identity_from_export_and_push()
        test_current_fixture_market_authority()
        test_current_fixture_rejects_stale_duplicate_and_vanished()
        test_snapshot_is_one_instant_across_lanes_and_catalog()
        test_rejected_duplicate_in_snapshot_is_not_visible_in_history()
        test_malformed_delta_leaves_previous_snapshot_intact()
    finally:
        for hub in _HUBS:
            hub.close()
        _HUBS.clear()
    print("inspector: OK")


if __name__ == "__main__":
    run()
