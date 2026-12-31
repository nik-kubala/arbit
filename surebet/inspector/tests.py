"""Offline testy inšpektora kurzov: objavenie stávkoviek, kanál zmien, životný cyklus trhov, reštart/medzera
zdroja, oddelené a trvalé histórie stávkoviek, ručná arbitráž a HTTP server (API, SSE). Export /odds/v1 sa volá
priamo cez `wire.respond` (bez siete); server sa testuje na náhodnom porte localhostu."""
from __future__ import annotations

import http.client
import io
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import requests
from requests.structures import CaseInsensitiveDict

from .. import config
from ..ingestion import registry, wire
from ..ingestion.contract import (DELTA, SNAPSHOT, SUSPENDED, Batch, Fixture, Health, Market, Semantics,
                                  from_json, to_json)
from ..ingestion.store import APPLIED
from .arb import ArbSearch
from .devsource import A, B, Demo, DevSource, _totals, _x12, pump
from .history import History
from .hub import PULL_FORGET_SEC, Endpoint, Hub, _endpoint_for, endpoints_from_config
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


class _VectorHandler:
    """Atrapa BaseHTTPRequestHandler: `wire.respond_http`/`vectors.send` píšu do pamäte, nie do socketu."""

    def __init__(self, headers: dict):
        self.headers = headers
        self.wfile = io.BytesIO()
        self.response_headers: dict[str, str] = {}
        self.status = 0
        self.close_connection = False

    def send_response(self, code) -> None:
        self.status = code

    def send_header(self, name, value) -> None:
        self.response_headers[name] = value

    def end_headers(self) -> None:
        pass


class _VectorHTTP(requests.Session):
    """requests.Session atrapa bez siete: /odds/v1 obslúži skutočný `wire.respond_http` nad store producenta
    vrátane vektorového kódovania (serverové sloty drží ako skutočný `wire.serve`). Na rozdiel od `_HTTP`
    je to Session, takže Hub číta reálnou cestou `wire.read_changes` -> `vectors.decode` s cache `ep.vectors`.
    Zlyhania /sources a /changes aj useknutú odpoveď zapína podľa producenta."""

    def __init__(self, devs: dict[str, DevSource]):
        super().__init__()
        self.devs = devs
        self.slots = {base: {} for base in devs}     # serverové sloty vektorov per producent (trvalé)
        self.fail_sources: set[str] = set()
        self.fail_changes: set[str] = set()
        self.truncate_changes: set[str] = set()      # odpoveď /changes príde bez ukončenia null\n
        self.requests: list[tuple[str, str, dict]] = []

    def get(self, url, params=None, headers=None, timeout=None, stream=None, **kw):
        base = next((b for b in self.devs if url.startswith(b + "/")), None)
        if base is None:
            raise requests.ConnectionError(f"{url}: connection refused")
        path = url[len(base):]
        params = {k: str(v) for k, v in (params or {}).items()}
        self.requests.append((base, path, dict(params)))
        if path == "/odds/v1/sources" and base in self.fail_sources:
            raise requests.ConnectionError(f"{base}: /sources nedostupné")
        if path == "/odds/v1/changes" and base in self.fail_changes:
            raise requests.ConnectionError(f"{base}: /changes nedostupné")
        handler = _VectorHandler(dict(headers or {}))
        code = wire.respond_http(handler, self.devs[base].store, path, params, vector_slots=self.slots[base])
        body = handler.wfile.getvalue()
        if path == "/odds/v1/changes" and base in self.truncate_changes:
            assert body.endswith(b"null\n"), "vektorový prenos musí končiť null\\n"
            body = body[:-5]                          # neúplná dávka: decode skončí ContractError
        r = requests.Response()
        r.status_code = code
        r.headers = CaseInsensitiveDict(handler.response_headers)
        r._content, r._content_consumed, r.url = body, True, url
        return r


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


def test_removed_odds_do_not_keep_previous_state() -> None:
    clock = _Clock()
    dev = DevSource(clock)
    hub, ep = _hub(clock, dev)
    initial = _x12(2.0, 3.0, 4.0)
    repriced = _x12(2.2, 3.0, 4.0)

    def publish(*markets):
        clock.t += 1
        dev.publish("BookA", "prematch", [_fx("a1", markets, clock())])
        hub.poll(ep)
        return hub.event("BookA", "prematch", "a1")["markets"]

    publish(initial)
    assert publish(repriced)[0]["selections"][0]["move"][:2] == [2.0, 2.2]
    publish(replace(repriced, selections=repriced.selections[1:]))
    assert publish(repriced)[0]["selections"][0]["move"] is None
    publish(replace(repriced, status=SUSPENDED))
    reopened = publish(initial)[0]
    assert reopened["status_change"]["from"] == "suspended"
    assert reopened["selections"][0]["move"][:2] == [2.2, 2.0]
    publish()
    returned = publish(repriced)[0]
    assert returned["status_change"] is None and returned["selections"][0]["move"] is None
    assert {"sel_removed", "market_removed", "price_up", "price_down"} <= set(_kinds(hub))


def test_long_pull_outage_reclaims_only_stale_prematch() -> None:
    clock = _Clock()
    dev = DevSource(clock)
    healthy = DevSource(clock)
    healthy_ep = Endpoint("http://healthy.test", "test")
    ep = Endpoint(DEV, "test")
    http = _HTTP({DEV: dev, healthy_ep.url: healthy})
    hub = _mkhub([ep, healthy_ep], {}, clock=clock, http=http)

    def publish(dev, book, source, fid, price):
        dev.publish(book, source, [_fx(fid, [_x12(price, 3.0, 4.0)], clock(), live=source == "live")])

    publish(dev, "BookA", "prematch", "a1", 2.0)
    publish(dev, "BookB", "live", "b1", 2.0)
    publish(dev, "BookB", "prematch-cdp", "b2", 2.0)
    publish(healthy, "BookC", "prematch", "c1", 2.0)
    hub.poll(ep)
    hub.poll(healthy_ep)
    clock.t += 1
    publish(dev, "BookA", "prematch", "a1", 2.2)
    hub.poll(ep)
    del http.devs[DEV]
    hub.poll(ep)
    clock.t += 60
    hub._expire_pull()
    assert hub.event("BookA", "prematch", "a1") is not None
    assert not hub.export("BookA", False, clock())[0]

    clock.t += 3601
    publish(healthy, "BookC", "prematch", "c1", 2.2)
    hub.poll(healthy_ep)
    hub._expire_pull()
    assert hub.event("BookA", "prematch", "a1") is None
    assert {"price_up", "src_forgotten"} <= set(_kinds(hub))
    assert hub.event("BookB", "live", "b1") is not None
    assert hub.event("BookB", "prematch-cdp", "b2") is None
    assert hub.export("BookC", False, clock())[0]

    # Obnovený export má tú istú epochu: bez novej celej snímky by krátka delta zápas nevrátila.
    http.devs[DEV] = dev
    hub.poll(ep)
    assert hub.event("BookA", "prematch", "a1") is not None
    assert hub.event("BookB", "prematch-cdp", "b2") is not None
    assert _kinds(hub)[-1] == "src_snapshot"
    publish(dev, "BookA", "prematch", "a1", 2.4)
    hub.poll(ep)
    (ev,) = hub.export("BookA", False, clock())[0]
    assert ev.markets["h2h"]["home"][0].price == 2.4


def test_vector_basis_follows_cursor_expiry_and_recovery() -> None:
    """Základ vektorov (basis v ep.vectors) je viazaný na kurzor: pri zabudnutí zdroja po výpadku
    (> PULL_FORGET_SEC) sa musí uvoľniť spolu s kurzorom – inak drží tisíce Market/Selection objektov
    aj po src_forgotten (produkčný nález: výpadok /sources prvý; pri /changes prvom základ vyberie
    už read_changes). Tombstone (removed) maže základ zápasu, živý zdroj a páry iného exportu ostanú
    nedotknuté a obnovenie číta plnú snímku. Reálna cesta read_changes/vectors.decode, bez siete."""
    clock = _Clock()
    dev = DevSource(clock)
    healthy = DevSource(clock)
    ep = Endpoint(DEV, "test")
    healthy_ep = Endpoint("http://healthy.test", "test")
    http = _VectorHTTP({DEV: dev, healthy_ep.url: healthy})
    hub = _mkhub([ep, healthy_ep], {}, clock=clock, http=http)

    def publish(dev, book, source, fid, price):
        dev.publish(book, source, [_fx(fid, [_x12(price, 3.0, 4.0)], clock(), live=source == "live")])

    pair_a, pair_live, pair_cdp = ("BookA", "prematch"), ("BookB", "live"), ("BookB", "prematch-cdp")
    pair_c = ("BookC", "prematch")
    publish(dev, "BookA", "prematch", "a1", 2.0)
    publish(dev, "BookB", "live", "b1", 2.0)
    publish(dev, "BookB", "prematch-cdp", "b2", 2.0)
    publish(healthy, "BookC", "prematch", "c1", 2.0)
    hub.poll(ep)
    hub.poll(healthy_ep)
    for pair in (pair_a, pair_live, pair_cdp):           # cache entry: (url, epoch, seq, token, basis)
        basis = ep.vectors[pair][4]
        assert basis and all(isinstance(m, Market) for markets in basis.values() for m in markets), pair
    assert pair_c in healthy_ep.vectors

    # tombstone: odstránený zápas sa zo základu vymaže a po návrate sa zakóduje celý (existujúca cesta)
    dev.publish("BookA", "prematch", [])
    hub.poll(ep)
    assert "a1" not in ep.vectors[pair_a][4]
    publish(dev, "BookA", "prematch", "a1", 2.1)
    hub.poll(ep)
    assert "a1" in ep.vectors[pair_a][4]
    lane = hub.lane("BookA")
    with hub.snapshot() as old:
        assert hub.export("BookA", False, clock())[0]
        assert list(old.candidates("soccer", False, START, (), (("BookA", "a1"),)))
    assert lane.memo and lane.static[False] and "prematch" in lane._ident_cache

    # výpadok /sources prvý: čítania sa zastavia a základ v ep.vectors dovtedy prežíva (únik pred opravou)
    http.fail_sources.add(DEV)
    hub.poll(ep)
    assert ep.reachable is False and pair_a in ep.vectors and pair_a in ep.cursor
    clock.t += 3601
    hub._expire_pull()
    assert "src_forgotten" in _kinds(hub)
    assert pair_a not in ep.cursor and pair_a not in ep.vectors      # oprava: základ sa uvoľnil s kurzorom
    assert pair_cdp not in ep.cursor and pair_cdp not in ep.vectors
    assert hub.event("BookA", "prematch", "a1") is None
    assert not lane.last_at and not lane.memo and not lane.static and not lane._ident_cache
    with hub.snapshot(reuse=old):
        assert hub.export("BookA", False, old.now)[0]
        assert list(old.candidates("soccer", False, START, (), (("BookA", "a1"),)))
    assert not lane.memo and not lane.static and not lane._ident_cache
    # živý zdroj sa pri expiry nemaže (LIVE bezpečnosť sa neuvoľňuje): kurzor aj základ ostanú na nadviazanie
    assert pair_live in ep.cursor and pair_live in ep.vectors
    assert hub.event("BookB", "live", "b1") is not None
    # cudzí export a jeho páry sú nedotknuté
    assert pair_c in healthy_ep.cursor and pair_c in healthy_ep.vectors
    assert hub.event("BookC", "prematch", "c1") is not None

    # obnovenie: zabudnutý pár žiada plnú snímku (prázdny kurzor), živý nadviaže na zachovaný kurzor
    http.fail_sources.discard(DEV)
    http.requests.clear()
    seq = _seq(hub)
    hub.poll(ep)
    asked = {(p[2].get("bookmaker"), p[2].get("source")): (p[2].get("epoch"), p[2].get("after"))
             for p in http.requests if p[1] == "/odds/v1/changes"}
    assert asked[pair_a] == ("", "") and asked[pair_cdp] == ("", "")
    assert asked[pair_live][0] not in ("", None)
    assert hub.event("BookA", "prematch", "a1") is not None
    assert hub.event("BookB", "prematch-cdp", "b2") is not None
    assert "src_snapshot" in _kinds(hub, seq)
    assert pair_a in ep.vectors and "a1" in ep.vectors[pair_a][4]    # základ sa naplnil nanovo
    # delta čítanie po obnovení funguje ďalej (vektorová cesta sa znovu zapojí)
    publish(dev, "BookA", "prematch", "a1", 2.4)
    hub.poll(ep)
    (ev,) = hub.export("BookA", False, clock())[0]
    assert ev.markets["h2h"]["home"][0].price == 2.4


def test_vector_basis_freed_on_read_error_and_resync() -> None:
    """Základ vektorov sa uvoľní aj pri invalidácii kurzora čítaním: výpadok /changes prvý, neplatná
    (useknutá) dávka aj resync po medzere – ďalšie čítanie potom musí začať plnou snímkou. Reálna cesta
    read_changes/vectors.decode cez atrapu Session, bez siete."""
    clock = _Clock()
    dev = DevSource(clock)
    ep = Endpoint(DEV, "test")
    http = _VectorHTTP({DEV: dev})
    hub = _mkhub([ep], {}, clock=clock, http=http)
    pair = ("BookA", "prematch")
    dev.publish("BookA", "prematch", [_fx("a1", [_x12(2.0, 3.0, 4.0)], clock())])
    hub.poll(ep)
    assert pair in ep.vectors and ep.cursor[pair] is not None

    # výpadok /changes prvý (/sources odpovedá): _source_error zahodí kurzor aj základ vektorov
    http.fail_changes.add(DEV)
    hub.poll(ep)
    assert ep.cursor[pair] is None and pair not in ep.vectors
    assert "src_error" in _kinds(hub)
    http.fail_changes.discard(DEV)
    http.requests.clear()
    hub.poll(ep)
    asked = [p[2] for p in http.requests if p[1] == "/odds/v1/changes"]
    assert asked and all(p.get("epoch") == "" and p.get("after") == "" for p in asked)   # plná snímka
    assert pair in ep.vectors and hub.event("BookA", "prematch", "a1") is not None

    # neplatná dávka: useknutý prenos -> ContractError z vectors.decode invaliduje kurzor aj základ
    http.truncate_changes.add(DEV)
    hub.poll(ep)
    assert ep.cursor[pair] is None and pair not in ep.vectors
    http.truncate_changes.discard(DEV)
    http.requests.clear()
    hub.poll(ep)
    asked = [p[2] for p in http.requests if p[1] == "/odds/v1/changes"]
    assert asked and all(p.get("epoch") == "" for p in asked)
    assert pair in ep.vectors and hub.event("BookA", "prematch", "a1") is not None

    # resync: store prijal novšiu dávku, než je kurzor (duplicitné doručenie) – ďalšia delta skončí
    # medzerou (GAP) a _pull_locked zahodí kurzor aj základ vektorov
    ln = hub.lane("BookA")
    epoch, after = ep.cursor[pair]
    clock.t += 1
    ahead = Batch("BookA", "prematch", epoch, after + 1, DELTA, clock(), Health(True, "connected", (), ttl=10),
                 after=after, fixtures=(_fx("a1", [_x12(2.1, 3.0, 4.0)], clock()),))
    assert hub._apply(ln, ahead, 0).status == APPLIED
    assert ep.cursor[pair] == (epoch, after)          # kurzor sa priamym apply nepohol
    dev.publish("BookA", "prematch", [_fx("a1", [_x12(2.2, 3.0, 4.0)], clock())])
    dev.publish("BookA", "prematch", [_fx("a1", [_x12(2.3, 3.0, 4.0)], clock())])
    seq = _seq(hub)
    hub.poll(ep)
    assert "src_gap" in _kinds(hub, seq)
    assert ep.cursor[pair] is None and pair not in ep.vectors      # oprava: resync uvoľnil oboje
    # ďalšie čítanie začne plnou snímkou a prinesie správny stav
    http.requests.clear()
    hub.poll(ep)
    asked = [p[2] for p in http.requests if p[1] == "/odds/v1/changes"]
    assert asked and all(p.get("epoch") == "" and p.get("after") == "" for p in asked)
    assert pair in ep.vectors and ep.cursor[pair] is not None
    (ev,) = hub.export("BookA", False, clock())[0]
    assert ev.markets["h2h"]["home"][0].price == 2.3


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


def test_journal_before_snapshot() -> None:
    now = [time.time()]
    dev = DevSource()
    pump(dev, [Demo(port=0, events=20)], now=now[0])
    hub, ep = _hub(lambda: now[0], dev, families={A: A, B: B})
    hub.poll(ep)
    arb = ArbSearch(hub, clock=lambda: now[0])
    def drain():
        now[0] += 20.624
    arb._im_drain_pending = drain
    arb.run_once()
    assert arb.lanes["A"].last_input["at"] == now[0]


def test_owner_stake_restart() -> None:
    from pathlib import Path
    from unittest.mock import patch
    import os
    import json
    dev = DevSource()
    pump(dev, [Demo(port=0, events=20)], now=time.time())
    hub, ep = _hub(time.time, dev, families={A: A, B: B})
    hub.poll(ep)
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'stake.json'
        path.write_text('{"total_stake":50}')
        with patch.dict(os.environ, SUREBET_OWNER_STAKE_FILE=str(path)):
            first = ArbSearch(hub)
            assert first.start(stake=65)[0]
            first.stop()
            assert json.loads(path.read_text()) == {'total_stake': 65}
            second = ArbSearch(hub)
            assert second.start()[0]
            try:
                assert second.state()['params']['stake'] == second.revalidator._total_stake == 65
                assert second._input().phases[False].options['total_stake'] == 65
            finally:
                second.stop()
            path.write_text('{"total_stake":false}')
            third = ArbSearch(hub)
            assert not third.start()[0]
            assert not third.start(stake=0.01)[0]
            assert third.start(stake=50)[0]
            third.stop()
            assert json.loads(path.read_text()) == {'total_stake': 50}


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


@contextmanager
def _manual_arb_run(arb: ArbSearch, *, min_profit: float = 0.5, stake: float | None = None):
    """Test riadi run_once() sám. Štart použije aktuálne vlákno, aby nad dráhou A nebežal aj _loop."""
    try:
        with patch.object(arb, "_thread", threading.current_thread()):
            ok, why = arb.start(min_profit=min_profit, stake=stake)
            assert ok, why
            assert arb.running
            yield ok, why
    finally:
        stopped = arb.stop()
        assert stopped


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
    with closing(arb.revalidator), _manual_arb_run(arb):
        arb.run_once()
        opps = arb.state()["opportunities"]
        assert [(o["market"], o["state"]) for o in opps] == [("h2h", "active")], opps
        legs = {(leg["bookmaker"], leg["outcome"]): leg["price"] for leg in opps[0]["legs"]}
        assert legs == {(A, "home"): 2.10, (B, "draw"): 3.70, (B, "away"): 4.60}, legs
        assert opps[0]["identity_verified"] and opps[0]["equivalence"]["verified"]
        assert opps[0]["match_confidence"]["score"] == 100
        # zmena kurzu zruší príležitosť a povie prečo
        pump(dev, [demo], now=demo.t0 + 30)
        hub.poll(ep)
        arb.run_once()
        (o,) = arb.state()["opportunities"]
        assert o["state"] == "invalid" and "2.1" in (o["reason"] or "") and "1.85" in o["reason"], o["reason"]
    # zastavenie ponechá výsledky
    assert not arb.state()["running"] and len(arb.state()["opportunities"]) == 1


def test_diagnostic_arbitrage() -> None:
    from pathlib import Path
    from unittest.mock import patch
    from ..match_store import MatchStore

    clock = _Clock()
    dev = DevSource(clock)
    left = replace(_fx("left", [_x12(2.10, 3.20, 3.40)], clock()),
                   home="Alfa FC", away="Beta United", url="https://a.example/left")
    right = replace(_fx("right", [_x12(4.60, 3.70, 1.85)], clock()),
                    home=left.away, away=left.home, url="https://b.example/right")
    dev.publish(A, "prematch", [left])
    dev.publish(B, "prematch", [right])
    hub, ep = _hub(clock, dev, families={A: A, B: B})
    hub.poll(ep)
    with tempfile.TemporaryDirectory() as directory:
        path = str(Path(directory) / "registry.sqlite3")
        store = MatchStore(path)
        try:
            with patch.object(config, "MATCH_STORE_FILE", path):
                arb = ArbSearch(hub, clock)
                arb.run_once()
                (row,) = arb.state()["opportunities"]
                assert row["state"] == "active" and row["identity_provisional"]
                assert not row["actionable"] and not row["identity_verified"]
                rating = row["match_confidence"]
                assert 80 <= rating["score"] < 100 and rating["pairs"][0]["orientation"] == "swapped"
                assert row["stake"] is None and all(leg["stake"] is None and leg["link"] is None for leg in row["legs"])
                assert {(leg["fixture"], leg["selection_id"], leg["outcome"]) for leg in row["legs"]} == {
                    ("left", "1x2-1", "home"), ("right", "1x2-X", "draw"), ("right", "1x2-1", "away")}
                assert {leg["event_link"] for leg in row["legs"]} == {left.url, right.url}
                arb.run_once()
                assert arb.state()["opportunities"][0]["match_confidence"] == rating
                # Konečný epoch čas môže byť mimo datetime; neodstaví nesúvisiaci aktuálny zápas.
                unusable_time = replace(_fx("invalid-date", [], clock()), start=10**12, status="suspended")
                contradictory_time = replace(_fx("invalid-alt-date", [], clock()), identity_conflict=True,
                                             identity_extra_headers=(("soccer", 10**12, "Other", "Teams", "Liga"),))
                dev.publish(A, "prematch", [left, unusable_time, contradictory_time])
                hub.poll(ep)
                arb.run_once()
                assert [(r["state"], r["match_confidence"]) for r in arb.state()["opportunities"]] == [("active", rating)]
                # Nový nesúvisiaci zápas medzi behmi riadok nezneplatní (v produkcii to vyradilo každý
                # diagnostický riadok); zmena hlavičky člena áno.
                other = replace(_fx("other", [_x12(1.5, 4.0, 6.0)], clock()), home="Gama", away="Delta")
                dev.publish(B, "prematch", [right, other])
                hub.poll(ep)
                assert arb.state()["opportunities"][0]["state"] == "active"
                dev.publish(B, "prematch", [replace(right, competition="Iná liga"), other])
                hub.poll(ep)
                assert arb.state()["opportunities"][0]["state"] == "invalid"
                dev.publish(B, "prematch", [right, other])
                hub.poll(ep)
                arb.run_once()
                assert arb.state()["opportunities"][0]["state"] == "active"
                # Jedna aktívna príležitosť nesmie pripútať kurzy celej fázy až do ďalšieho výpočtu.
                ((sb, _, native),) = arb.lanes["A"]._active.values()
                assert set(native) == set(sb.event.members) == {f"{A}:left", f"{B}:right"}
                # Zmena registra medzi cyklami zneplatní aj nezmenené kurzy.
                store.record_verified_binding("competition", A, "prematch", "soccer", "liga", "liga",
                                              provenance="Offline fixture", author="test")
                assert arb.state()["opportunities"][0]["state"] == "invalid"
                arb.run_once()
                assert arb.state()["opportunities"][0]["state"] == "active"
                clock.t += 31
                assert arb.state()["opportunities"][0]["state"] == "invalid"
        finally:
            store.close()



def test_catalogue_event_link_authority() -> None:
    clock = _Clock()
    dev = DevSource(clock)
    urls = {
        "exact": "https://www.ifortuna.sk/stavkovanie/futbal/zapas-42",
        "foreign": "https://elsewhere.invalid/match-42",
        "credential": "https://www.ifortuna.sk/stavkovanie/futbal/zapas-42?token=synthetic",
        "malformed": "https://[",
        "missing": None,
    }
    dev.publish("FortunaSK", "prematch", [
        _fx(fid, [_x12(2.0, 3.0, 4.0)], clock(), url=url) for fid, url in urls.items()
    ])
    dev.publish("FortunaSK", "mirror", [
        _fx("exact", [_x12(2.0, 3.0, 4.0)], clock(), url=urls["foreign"]),
    ])
    native = {"TipsportSK": "https://www.tipsport.sk/zapas/42",
              "Synottip": "https://sport.synottip.sk/live/42"}
    for book, url in native.items():
        dev.publish(book, "native", [
            _fx("exact", [_x12(2.0, 3.0, 4.0)], clock(), url=url),
            _fx("other", [_x12(2.0, 3.0, 4.0)], clock(), url=urls["exact"]),
            _fx("unsafe", [_x12(2.0, 3.0, 4.0)], clock(), url=url + "?token=test"),
        ])
    hub, ep = _hub(clock, dev)
    hub.poll(ep)
    assert hub.event("FortunaSK", "prematch", "exact")["event_url"] == urls["exact"]
    for fid in ("foreign", "credential", "malformed", "missing"):
        assert hub.event("FortunaSK", "prematch", fid)["event_url"] is None
    assert hub.event("FortunaSK", "mirror", "exact")["event_url"] is None
    for book, url in native.items():
        assert hub.event(book, "native", "exact")["event_url"] == url
        assert hub.event(book, "native", "other")["event_url"] is None
        assert hub.event(book, "native", "unsafe")["event_url"] is None


def test_server_access() -> None:
    clock = _Clock()
    dev = DevSource(clock)
    no_prices = _totals(4.5, 2.1, 1.8)
    extra_markets = [replace(_totals(2.5, 1.9, 1.95), confirmed_at=clock() - 200),
                     _totals(3.5, 2.1, 1.8, status=SUSPENDED),
                     replace(no_prices, selections=tuple(replace(s, status=SUSPENDED) for s in no_prices.selections))]
    dev.publish("BookA", "prematch", [_fx("a1", [_x12(2.0, 3.0, 4.0), *extra_markets], clock())])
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
        assert code == 200 and b"static/preview.js" in page and b"static/obsidian.css" in page
        code, ev = call("GET", "/api/event?bk=BookA&src=prematch&fid=a1")
        assert code == 200 and ev["markets"][0]["key"] == "h2h"
        assert call("GET", "/api/event?bk=BookA&src=prematch&fid=nie")[0] == 404
        code, feed = call("GET", "/api/feed?bk=BookA&limit=10")
        assert code == 200 and feed["entries"][0]["k"] == "src_snapshot"
        assert call("GET", "/api/feed?bk=Nikto")[1]["entries"] == []
        code, ops = call("GET", "/api/ops")
        assert code == 200 and ops["modes"]["BookA/prematch"]["ingesting"] is True, ops
        assert ops["rates"]["entries"] == [] and ops["rates"]["freshness"]["total"] == 0, ops["rates"]
        assert ops["modes"]["BookA/prematch"]["odds_freshness"] == {
            "age_lt_30": 1, "age_lt_120": 0, "age_lt_600": 1, "age_gte_600": 0, "expired": 1, "unknown": 0,
        }, ops["modes"]
        assert call("GET", "/api/ops")[1]["host"] == {"configured": False, "host": None, "error": None}
        assert ops["telegram"] is None
        from .telegram_alerts import TelegramAlerter
        from unittest.mock import patch
        alerts = TelegramAlerter("private-token", "private-chat", background=False)
        alerts._record_attempt("successes")
        alerts._record_cooldown("inflight")
        with patch.object(arb, "telegram_alerter", alerts), \
                patch.object(arb, "state", side_effect=AssertionError("active arb read")):
            for _ in range(2):
                code, status = call("GET", "/api/ops")
                assert code == 200 and status["telegram"] == {
                    "attempted": 1, "successes": 1, "http_errors": 0, "errors": 0,
                    "cooldown": 1, "gate_rejections": {"inflight": 1},
                    "last_digest_at": None,
                }
                assert "private-token" not in json.dumps(status) and "private-chat" not in json.dumps(status)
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
        dev.publish("BookA", "prematch", [_fx("a1", [_x12(2.3, 3.0, 4.0), *extra_markets], clock())])
        hub.poll(ep)
        (nxt,) = events(1)
        assert [e["k"] for e in json.loads(nxt["data"])] == ["price_up"] and int(nxt["id"]) == _seq(hub)
        c.close()
        clock.t += 1
        dev.publish("BookA", "prematch", [_fx("a1", [_x12(2.1, 3.0, 4.0), *extra_markets], clock())])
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
        from unittest.mock import patch
        import sqlite3
        arb.running = True
        with patch.object(arb, "_end_run", side_effect=sqlite3.OperationalError("finalization locked")):
            code, res = call("POST", "/api/arb/stop", {}, Origin=f"http://127.0.0.1:{port}")
        assert code == 409 and res["ok"] is False and "finalization locked" in res["state"]["error"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_redesign_operator_shell() -> None:
    from . import server as srv_mod
    from .server import RouteRegistry

    origin = "http://127.0.0.1:18791"
    prefix = "/operator/redesign/"
    legacy = "/operator/legacy/"
    marker = b'<meta name="surebet-operator" content="enabled">'
    for configured, with_pilot, bt_on in ((None, False, False), (origin, False, False), (origin, True, True)):
        routes = RouteRegistry()
        if with_pilot:
            routes.add_get("/api/pilot/status", lambda _q, _h: (200, {"ok": True}))
        with make_server(None, None, port=0, routes=routes, operator_origin=configured,
                         bettracker_enabled=bt_on) as srv:
            worker = threading.Thread(target=srv.serve_forever)
            worker.start()
            try:
                def get(path, **headers):
                    with closing(http.client.HTTPConnection(*srv.server_address, timeout=5)) as c:
                        c.request("GET", path, headers={"Host": "127.0.0.1:18791", **headers})
                        response = c.getresponse()
                        hdrs = {k.lower(): v for k, v in response.getheaders()}
                        return response.status, response.read(), hdrs

                code, root_page, root_hdrs = get("/")
                assert code == 200
                assert b"static/preview.js" in root_page and b"static/obsidian.css" in root_page
                assert b'<base href="/">' in root_page
                assert b'<meta name="surebet-classic-url" content="/classic">' in root_page
                assert b'src="static/classic_redirect.js"' in root_page
                assert marker not in root_page
                assert "base-uri 'self'" in root_hdrs["content-security-policy"]
                assert "img-src 'self' data: blob:" in root_hdrs["content-security-policy"]
                assert root_hdrs["x-frame-options"] == "DENY"
                assert get("/favicon.ico")[0] == 204
                code, classic_page, _ = get("/classic")
                assert code == 200 and b"/app.js" in classic_page
                code, _, hdrs = get("/classic/")
                assert code == 308 and hdrs["location"] == "/classic"
                for ok_asset in (
                    "/static/obsidian.css", "/static/obsidian.js", "/static/analytics.js",
                    "/static/session_books.js", "/static/operator_proxy.js", "/static/preview_pilot.js",
                    "/static/classic_redirect.js",
                    "/static/shared/execution.js", "/static/shared/assisted.js",
                    "/static/shared/freshness.js", "/static/ref/logos/fortuna.png", "/static/preview.html",
                ):
                    assert get(ok_asset)[0] == 200, ok_asset
                for bad_asset in (
                    "/static/../index.html", "/static/%2e%2e/index.html",
                    "/static/index.html", "/static/archive_model.test.mjs", "/static/shared/app.js",
                ):
                    assert get(bad_asset)[0] == 404, bad_asset

                if configured is None:
                    assert get(prefix)[0] == get(prefix + "static/app.js")[0] == 404
                    assert get(legacy)[0] == get(legacy + "static/app.js")[0] == 404
                    assert get("/operator/classic/")[0] == 404
                    code, payload, _ = get("/api/app/meta")
                    meta = json.loads(payload)
                    assert code == 200 and meta["mode"] == "read_only"
                    assert isinstance(meta["logos"], list) and meta["now"] > 0
                    assert all(meta[key] is False for key in (
                        "upstream", "production", "preview_tracker", "bettracker_v2", "helper_proxy", "pilot_available"))
                    assert get("/operator")[0] == get("/operator/bettracker/")[0] == 404
                    assert get("/api/app/meta", Host="invalid.example")[0] == 403
                    continue

                code, operator_page, _ = get("/operator")
                assert code == 200
                picker = operator_page.decode().split('<select id="operator-stream-book">', 1)[1].split("</select>", 1)[0]
                assert picker.startswith('<option value="">Bez odberu</option>')
                assert '<option value="MonacoBetSK">' in picker
                for info in registry.infos().values():
                    assert picker.count(f'<option value="{info.bookmaker}">') == 1

                for guarded in (prefix, legacy, "/operator/classic/", "/api/app/meta"):
                    assert get(guarded, Origin="http://127.0.0.1:18792")[0] == 403, guarded
                    assert get(guarded, Host="localhost:18791")[0] == 403, guarded
                code, payload, _ = get("/api/app/meta")
                meta = json.loads(payload)
                assert code == 200 and meta["mode"] == "operator" and meta["upstream"] is True
                assert meta["production"] is False and meta["preview_tracker"] is True
                assert meta["bettracker_v2"] is bt_on and meta["helper_proxy"] is False
                assert meta["pilot_available"] is with_pilot

                code, _, hdrs = get("/operator/classic")
                assert code == 308 and hdrs["location"] == "/classic"
                code, _, hdrs = get("/operator/classic/")
                assert code == 308 and hdrs["location"] == "/classic"

                code, _, hdrs = get(prefix[:-1])
                assert code == 308 and hdrs["location"] == prefix
                code, page, hdrs = get(prefix)
                assert code == 200 and marker in page
                assert b"static/preview.js" in page and b"static/obsidian.css" in page
                assert b'<base href="/operator/redesign/">' in page
                assert b"./static/app.js" not in page
                assert "base-uri 'self'" in hdrs["content-security-policy"]
                assert "img-src 'self' data: blob:" in hdrs["content-security-policy"]
                assert hdrs["x-frame-options"] == "DENY"
                assert get(prefix + "static/obsidian.css")[0] == 200
                assert get(prefix + "static/shared/execution.js")[0] == 200
                assert get(prefix + "static/ref/logos/fortuna.png")[0] == 200
                assert get(prefix + "static/preview.html")[0] == 200
                assert get(prefix + "static/../index.html")[0] == 404
                assert get(prefix + "static/%2e%2e/index.html")[0] == 404
                assert get(prefix + "static/index.html")[0] == 404
                assert get(prefix + "static/archive_model.test.mjs")[0] == 404

                code, _, hdrs = get(legacy[:-1])
                assert code == 308 and hdrs["location"] == legacy
                code, leg_page, leg_hdrs = get(legacy)
                assert code == 200 and marker in leg_page and b"./static/app.js" in leg_page
                assert "base-uri 'none'" in leg_hdrs["content-security-policy"]
                assert get(legacy + "static/app.js")[0] == 200
                assert get(legacy + "static/../index.html")[0] == 404
                assert get(legacy + "static/%2e%2e/index.html")[0] == 404
                assert get(legacy + "static/archive_model.test.mjs")[0] == 404
            finally:
                srv.shutdown()
                worker.join()

    # Custom STATIC override (e.g. tools/odds_lab.py replay watermark) stays on /.
    old_static = srv_mod.STATIC
    with tempfile.TemporaryDirectory() as td:
        custom = Path(td)
        (custom / "index.html").write_text("<html><head></head><body>OFFLINE REPLAY – NIE AKTUÁLNE KURZY</body></html>",
                                           encoding="utf-8")
        srv_mod.STATIC = custom
        try:
            with make_server(None, None, port=0) as srv:
                worker = threading.Thread(target=srv.serve_forever)
                worker.start()
                try:
                    with closing(http.client.HTTPConnection(*srv.server_address, timeout=5)) as c:
                        c.request("GET", "/", headers={"Host": f"127.0.0.1:{srv.server_address[1]}"})
                        resp = c.getresponse()
                        body = resp.read()
                        assert resp.status == 200 and "OFFLINE REPLAY – NIE AKTUÁLNE KURZY".encode() in body
                finally:
                    srv.shutdown()
                    worker.join()
        finally:
            srv_mod.STATIC = old_static


def test_redesign_read_only_archive_query() -> None:
    from .redesign.server import _archive_read

    assert _archive_read("/api/arb/history/browse?q=%C5%BEilina&limit=5") == \
        "/api/arb/history/browse?limit=5&q=%C5%BEilina"
    assert _archive_read("/api/arb/history/browse?q=" + "a" * 161) is None
    assert _archive_read("/api/arb/history/recent?q=abc") is None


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


def _two_exports():
    clock = _Clock()
    a, b = Endpoint(DEV, "test"), Endpoint("http://two.test", "test")
    http = _VectorHTTP({a.url: DevSource(clock), b.url: DevSource(clock)})
    hub = _mkhub([a, b], {}, clock=clock, http=http)
    pair = ("BookA", "prematch")
    for ep, fid in ((a, "a1"), (b, "a2")):
        http.devs[ep.url].publish(*pair, [_fx(fid, [_x12(2.0, 3.0, 4.0)], clock())])
        hub.poll(ep)
    assert pair in a.vectors and pair in b.dupes and not b.cursor
    assert [c["owner_export"] for c in hub.conflicts()] == [a.url]
    return hub, clock, http, pair, a, b


def test_producer_handoff() -> None:
    hub, clock, http, pair, a, b = _two_exports()
    first = http.devs[a.url]
    http.devs[a.url] = DevSource(clock)  # úspešný prázdny katalóg
    hub.poll(a)
    assert not hub.conflicts() and pair in b.listed and pair not in b.dupes
    assert pair not in a.cursor and pair not in a.vectors
    # Až snímka nástupcu smie potvrdiť jeho ponuku, aj pri výpadku /changes.
    http.fail_changes.add(b.url)
    hub.poll(b)
    assert not hub.streams("BookA")[0].available
    with hub.snapshot(clock()):
        assert not hub.export("BookA", False, clock())[0]
        assert hub.current_fixture(*pair, "a1", clock()) is None
    http.fail_changes.clear()
    hub.poll(b)
    assert set(hub.resolved("BookA")) == {"a2"}
    assert hub.current_fixture(*pair, "a2", clock()) is not None
    http.devs[a.url] = first
    hub.poll(a)
    assert pair in a.dupes and [c["owner_export"] for c in hub.conflicts()] == [b.url]
    assert not hub.streams("BookA")[0].available
    http.devs[b.url].store.drop_source(*pair)
    hub.poll(b)
    hub.poll(a)
    # Návrat tej istej epochy musí začínať plnou snímkou, nie starou deltou.
    assert http.requests[-1][2]["after"] == ""
    assert set(hub.resolved("BookA")) == {"a1"} and "src_gap" not in _kinds(hub)
    first.store.drop_source(*pair)
    hub.poll(a)
    assert pair not in hub._owner and not hub.conflicts()
    clock.t += 3601
    hub._expire_pull()
    assert not hub.streams("BookA") and _kinds(hub)[-1] == "src_forgotten"


def test_producer_forget_and_expiry() -> None:
    hub, clock, http, pair, a, b = _two_exports()
    http.fail_sources.add(a.url)
    hub.poll(a)
    clock.t += 60
    hub._expire_pull()
    assert pair in b.dupes and pair in a.vectors  # krátky výpadok nie je odobratie
    clock.t += 3601
    hub.poll(b)  # B stále ponúka pár
    hub._expire_pull()
    assert not hub.conflicts() and not hub.streams("BookA")
    assert pair not in a.listed and pair not in a.cursor and pair not in a.vectors
    assert hub._owner[pair] is b and pair in b.listed
    http.devs[b.url].publish(*pair, [_fx("a2", [_x12(2.4, 3.0, 4.0)], clock())])
    hub.poll(b)
    assert hub.current_fixture(*pair, "a2", clock()) is not None
    http.fail_sources.clear()
    hub.poll(a)
    assert pair in a.dupes and [c["owner_export"] for c in hub.conflicts()] == [b.url]
    assert hub.current_fixture(*pair, "a2", clock()) is None
    hub.forget(*pair, "test")
    assert not hub.streams("BookA") and not hub.conflicts()
    hub.poll(a)
    assert set(hub.resolved("BookA")) == {"a1"} and http.requests[-1][2]["after"] == ""
    assert pair not in b.listed and pair not in b.cursor and pair not in b.vectors
    # Neskorá údržba bývalého vlastníka nesmie zmazať nový, stále ponúkaný prúd.
    clock.t += 3601
    hub._expire_pull()
    assert hub.event(*pair, "a1") is not None


def test_producer_recovery_after_shared_outage() -> None:
    hub, clock, http, pair, a, b = _two_exports()
    http.fail_sources.update((a.url, b.url))
    http.fail_changes.update((a.url, b.url))
    hub.poll(a)
    hub.poll(b)
    clock.t += 3601
    hub._expire_pull()
    assert not hub.streams("BookA") and "src_forgotten" in _kinds(hub)
    assert pair not in hub._owner and pair not in b.dupes

    # A sa vráti s tou istou epochou. B ostáva nedostupný aj počas ďalších štyroch hodín.
    http.fail_sources.remove(a.url)
    http.fail_changes.remove(a.url)
    for i in range(5):
        if i:
            clock.t += 3600
        fid = f"fresh{i}"
        http.devs[a.url].publish(*pair, [_fx(fid, [_x12(2.2, 3.0, 4.0)], clock())])
        hub.poll(b)
        hub.poll(a)
        hub._expire_pull()
        assert hub.current_fixture(*pair, fid, clock()) is not None
        assert hub._owner[pair] is a and not hub.conflicts()
        params = http.requests[-1][2]
        if i == 0:
            assert (params["epoch"], params["after"]) == ("", "")
        else:
            assert params["epoch"] and params["after"]
    assert set(hub.resolved("BookA")) == {"fresh4"} and "src_gap" not in _kinds(hub)

    # Až úspešný katalóg B znovu potvrdí duplicitu a zablokuje aj čerstvé ceny A.
    http.fail_sources.clear()
    http.fail_changes.clear()
    hub.poll(b)
    assert [c["owner_export"] for c in hub.conflicts()] == [a.url]
    assert hub.current_fixture(*pair, "fresh4", clock()) is None
    http.devs[b.url].store.drop_source(*pair)
    hub.poll(b)
    assert not hub.conflicts() and hub.current_fixture(*pair, "fresh4", clock()) is not None


def _handoff_before_snapshot():
    hub, clock, http, pair, a, b = _two_exports()
    http.fail_sources.add(a.url)
    hub.poll(a)
    clock.t += PULL_FORGET_SEC + 1
    hub.poll(b)  # B je dostupný, kým ako duplikát ešte nečíta dávky.
    hub._expire_pull()
    assert hub._owner[pair] is b and b.reachable and pair in b.listed
    assert pair[1] not in hub.lane(pair[0]).last_at and not hub.streams(pair[0])
    assert not a.cursor and not a.vectors and not b.cursor and not b.vectors
    http.fail_sources.remove(a.url)
    http.requests.clear()
    return hub, clock, http, pair, a, b


def test_offline_handoff_before_snapshot() -> None:
    for outage in (48 * 3600, PULL_FORGET_SEC):
        hub, clock, http, pair, a, b = _handoff_before_snapshot()
        http.fail_sources.add(b.url)
        hub.poll(b)
        clock.t += PULL_FORGET_SEC - 1
        hub.poll(a)
        hub._expire_pull()
        assert hub._owner[pair] is b and pair in a.dupes and not b.reachable

        clock.t += outage - (PULL_FORGET_SEC - 1)
        http.devs[a.url].publish(*pair, [_fx("fresh", [_x12(2.2, 3.0, 4.0)], clock())])
        hub.poll(b)  # ďalšia chyba nesmie obnoviť čas posledného úspechu
        hub.poll(a)
        hub._expire_pull()
        hub.poll(a)
        assert hub._owner[pair] is a and not hub.conflicts(), outage
        assert pair not in b.listed and pair not in b.dupes and b.removals[pair] == 1
        assert hub.current_fixture(*pair, "fresh", clock()) is not None
        assert hub.lane(pair[0]).tracker.sources[pair].reachable
        hub.poll(a)
        reads = [p for base, path, p in http.requests if base == a.url and path == "/odds/v1/changes"]
        first, delta = reads
        assert (first["epoch"], first["after"]) == ("", "") and delta["epoch"] and delta["after"]
        assert pair in a.vectors and "src_gap" not in _kinds(hub)


def test_reachable_handoff_before_snapshot() -> None:
    hub, clock, http, pair, a, b = _handoff_before_snapshot()
    clock.t += 48 * 3600
    hub.poll(a)
    hub._expire_pull()
    assert hub._owner[pair] is b and pair in a.dupes and not a.cursor
    http.devs[b.url].publish(*pair, [_fx("new", [_x12(2.2, 3.0, 4.0)], clock())])
    hub.poll(b)
    assert hub.current_fixture(*pair, "new", clock()) is None  # potvrdená duplicita
    http.devs[a.url].store.drop_source(*pair)
    hub.poll(a)
    assert hub.current_fixture(*pair, "new", clock()) is not None and not hub.conflicts()


def test_removed_export_cannot_reclaim_source() -> None:
    hub, clock, http, pair, a, b = _two_exports()
    http.fail_sources.add(a.url)
    hub.poll(a)
    assert _kinds(hub)[-1] == "src_unreachable"
    hub.endpoints.remove(a)
    assert hub.current_fixture(*pair, "a1", clock()) is None
    hub.poll(b)
    http.fail_sources.clear()
    hub.poll(a)  # dobeh starej slučky
    assert not hub.conflicts() and pair not in a.listed
    assert hub.current_fixture(*pair, "a2", clock()) is not None
    assert hub.lane("BookA").tracker.sources[pair].reachable


def test_shutdown_during_producer_handoff() -> None:
    for request in ("catalogue", "catalogue_error", "changes_error"):
        hub, _, http, pair, a, b = _two_exports()
        cursor = a.cursor[pair]

        def finish_after_close(*args, **kwargs):
            hub.close()
            if request == "catalogue":
                return [], 2
            raise requests.Timeout()

        if request == "changes_error":
            with patch.object(http, "get", finish_after_close):
                assert hub._read_source(a, pair) == (False, None)
        else:
            with patch.object(hub, "_get", finish_after_close):
                assert hub._list(a) is None
        assert not hub.lanes() and hub._owner[pair] is a and pair in b.dupes
        assert a.cursor[pair] == cursor and a.reachable


def test_late_catalogue_error_cannot_mark_successor_unreachable() -> None:
    hub, clock, http, pair, a, b = _two_exports()
    http.fail_sources.add(a.url)
    paused, resume = threading.Event(), threading.Event()
    lane = hub.lane

    def delayed_lane(*args, **kwargs):
        ln = lane(*args, **kwargs)
        if not paused.is_set():
            paused.set()
            assert resume.wait(5)
        return ln

    with patch.object(hub, "lane", delayed_lane), ThreadPoolExecutor(1) as pool:
        late = pool.submit(hub.poll, a)
        try:
            assert paused.wait(5)
            hub.forget(*pair, "test")
            hub.poll(b)
            seq = _seq(hub)
        finally:
            resume.set()
        late.result(timeout=5)
    assert _seq(hub) == seq and lane("BookA").tracker.sources[pair].reachable
    assert hub.current_fixture(*pair, "a2", clock()) is not None


def test_late_forget_cannot_drop_successor() -> None:
    _late_forget(reclaim=False)
    _late_forget(reclaim=True)


def _late_forget(*, reclaim: bool) -> None:
    hub, clock, http, pair, a, b = _two_exports()
    lane = hub.lane("BookA")
    tracker = lane.tracker
    lock, entered = tracker.lock, threading.Event()

    @contextmanager
    def entering():
        entered.set()
        with lock:
            yield

    # Zabudnutie začalo na A, na dráhu sa však dostane až po prevzatí B.
    with ThreadPoolExecutor(1) as pool:
        with lock:
            with patch.object(tracker, "lock", entering()):
                late = pool.submit(hub.forget, *pair, "test")
                assert entered.wait(5)
            first = http.devs[a.url]
            http.devs[a.url] = DevSource(clock)
            hub.poll(a)
            hub.poll(b)
            if reclaim:  # už aj A je späť, ale s novou generáciou
                http.devs[a.url] = first
                hub.poll(a)
                http.devs[b.url].store.drop_source(*pair)
                hub.poll(b)
                hub.poll(a)
            owner, fid = (a, "a1") if reclaim else (b, "a2")
            assert hub._owner[pair] is owner and hub.current_fixture(*pair, fid, clock()) is not None
            epoch = lane._cache_epoch
            seq = _seq(hub)
        late.result(timeout=5)
    assert hub.current_fixture(*pair, fid, clock()) is not None
    assert _seq(hub) == seq and owner.cursor[pair] == lane.store.cursor(*pair)
    assert lane._cache_epoch == epoch and pair in owner.vectors


def test_late_pull_after_handoff() -> None:
    """Pozastav skutočný vektorový prenos v HTTP alebo po dekódovaní pred zápisom."""
    for interruption in ("http", "error", "before_apply", "return", "forget"):
        hub, clock, http, pair, a, b = _two_exports()
        lane = hub.lane("BookA")
        first = http.devs[a.url]
        if interruption == "http":
            first.restart()  # oneskorená snímka inej epochy by prepísala aj celý stav B
        first.publish(*pair, [_fx("late", [_x12(2.2, 3.0, 4.0)], clock())])
        paused, resume = threading.Event(), threading.Event()
        target, method = ((http, "get") if interruption in ("http", "error") else (lane.history, "room"))
        original = getattr(target, method)

        def delayed(*args, **kwargs):
            result = original(*args, **kwargs)
            if not paused.is_set():
                paused.set()
                assert resume.wait(5)
                if interruption == "error":
                    raise requests.Timeout()
            return result

        with patch.object(target, method, delayed), ThreadPoolExecutor(1) as pool:
            late = pool.submit(hub._read_source, a, pair)
            try:
                assert paused.wait(5)
                if interruption == "forget":
                    hub.forget(*pair, "test")
                else:
                    http.devs[a.url] = DevSource(clock)
                    hub.poll(a)
                hub.poll(b)
                if interruption == "return":
                    # A → B → A ešte pred dobehnutím pôvodnej požiadavky A.
                    http.devs[a.url] = first
                    hub._list(a)
                    http.devs[b.url].store.drop_source(*pair)
                    hub.poll(b)
                    hub._list(a)
                    assert pair in a.listed
                before = lane.batches, _seq(hub), lane.last_batch, lane.store.cursor(*pair)
                clock.t += 1
            finally:
                resume.set()
            assert late.result(timeout=5) == (False, None), interruption
        assert (lane.batches, _seq(hub), lane.last_batch, lane.store.cursor(*pair)) == before, interruption
        assert pair not in a.cursor and pair not in a.vectors, interruption
        assert set(hub.resolved("BookA")) == {"a2"} and "src_gap" not in _kinds(hub), interruption
        if interruption == "return":
            hub.poll(a)
            assert http.requests[-1][2]["after"] == ""
            assert hub.current_fixture(*pair, "late", clock()) is not None
        else:
            assert hub.current_fixture(*pair, "a2", clock()) is not None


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
    # Zdroj pred prvým dátovým priechodom: meraná nula zápasov nie je meranie počtu trhov.
    sparse = summarize({**gateway, "sites": {"stake": {"source": {"fixtures": 0}}}})["sites"]["stake"]["source"]
    assert sparse["fixtures"] == 0 and sparse["markets"] is None and sparse["selections"] is None, sparse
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


def test_central_bookmaker_states():
    from .ops import OpsMonitor

    clock = _Clock()
    with tempfile.TemporaryDirectory() as tmp:
        cfg, host, sites = (Path(tmp) / name for name in ("config.json", "host.json", "sites.json"))
        cfg.write_text(json.dumps({"schema": "surebet-bookmakers-config/1", "bookmakers": {
            key: {"enabled": on} for key, on in
            (("fortuna", True), ("nike", True), ("tipos", True), ("synottip", True), ("stake", False))
        }}))
        host.write_text(json.dumps({"schema": "surebet-host-status/1", "at": clock(),
                                    "units": {"surebet-server-fortuna.service": {"active": "inactive"}}}))
        sites.write_text(json.dumps({"version": 1, "sites": {"synottip": {"state": "auth_required"},
                                                            "stake": {"state": "enabled"}}}))
        dev = DevSource(clock)
        for book in ("NikeSK", "Tipos", "Stake"):
            dev.publish(book, "prematch", [_fx("a1", [_x12(2.0, 3.0, 4.0)], clock())])
        ep = Endpoint(DEV, "test")
        with patch.dict(os.environ, {"SUREBET_BOOKMAKERS_CONFIG": str(cfg),
                                     "SUREBET_SITE_STATES_FILE": str(sites)}):
            hub = _mkhub([ep], {}, clock=clock, http=_HTTP({DEV: dev}))
        hub.ops = OpsMonitor([], str(host), clock)
        hub.poll(ep)
        rows = hub.ops_view()["bookmaker_states"]
        assert {k: v["state"] for k, v in rows.items() if k in
                ("fortuna", "nike", "tipos", "synottip", "stake")} == {
            "fortuna": "stopped", "nike": "healthy", "tipos": "healthy",
            "synottip": "blocked", "stake": "disabled"}
        assert all(book != "Stake" for book, _ in ep.listed)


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


def test_rate_metrics() -> None:
    """`/api/ops` tempo zberu: adaptívne hlásenie, pasívny režim (N/A, nie nuly), pomocný kanál Chance
    nesmie byť samostatná stávkovka, natívne `adaptive_rate` zanorené v stave producenta, stale/neznámy čas
    a obmedzená distribúcia čerstvosti. Surové telo stavu sa do metrík nekopíruje."""
    from .ops import OpsMonitor, parse_ops
    from . import rates as rate_metrics
    clock = _Clock()
    t = clock.t
    snapshot = {"initial_rps": 1, "current_rps": 2, "adaptive_ceiling_rps": 3, "hard_max_rps": 4,
                "observed_rps": 1.5, "utilization": 0.75, "success_rate": 0.98, "error_rate": 0.02,
                "latency_ms": {"p50": 40, "p95": 120}, "allocation": {"discovery": 10, "refresh": 5},
                "request_latency_ms": {"p50": 35, "p95": 110, "count": 100},
                "queue_wait_ms": {"p50": 450, "p95": 900, "count": 100},
                "workload": {"pending": 7, "overdue": 2}, "backoff_until": t + 60,
                "last_adjustment": {"at": t - 20, "from": 2.2, "to": 2, "ceiling": 3,
                                    "reason": "freshness_pressure"},
                "adjustments": [{"at": t - 60, "from": 2.5, "to": 2.2, "ceiling": 3, "reason": "healthy_recovery"},
                                {"at": t - 20, "from": 2.2, "to": 2, "ceiling": 3, "reason": "freshness_pressure"}],
                "sample_count": 100, "sample_sec": 900}
    gateway = {"schema": "surebet-collector-status/1", "role": "cdp-gateway", "at": t, "started_at": t - 100,
               "automats": {}, "telemetry": {}, "unrouted": {},
               "sites": {
                   "nike": {"bookmaker": "NikeSK", "state": "enabled", "collector_state": {
                       "rps": 2, "adaptive_rate": snapshot}, "collector_state_at": t - 5},
                   "synottip": {"bookmaker": "SynottipSK", "state": "enabled",
                                "collector_state": {"rps": 1.0, "wanted": 3}, "collector_state_at": t - 30},
                   "tipsport": {"bookmaker": "TipsportSK", "state": "enabled", "collector_state": {
                       "rps": 1, "adaptive_rate": {**snapshot, "workload": None, "adjustments": []}},
                       "collector_state_at": t - 300},
                   "bookx": {"bookmaker": "BookX", "state": "enabled",
                             "collector_state": {"rps": 1, "note": "token=TAJNE"}, "collector_state_at": t}},
               "aux": {"chance": {"parent": "tipsport", "state": "enabled", "items": 5, "rejected": {},
                                  "collector_state": {"rps": 1 / 3, "adaptive_rate": {**snapshot, "workload": None}},
                                  "collector_state_at": t - 1}}}
    native = {"bookmaker": "FortunaSK", "updated": t - 10,
              "prematch": {"http": {"requests": 5, "adaptive_rate": {**snapshot, "workload": None,
                                                                     "backoff_until": None}}},
              "live": {"http": {"adaptive_rate": {**snapshot, "workload": None}}}}

    def fake_get(url, timeout):
        return gateway if "gateway" in url else native

    ops = OpsMonitor(parse_ops(["gateway=http://gateway/api/status", "fortuna=http://fortuna/status"]),
                     clock=clock, http_get=fake_get)
    ops.poll_once()
    dev = DevSource(clock)
    dev.publish("BookA", "prematch", [_fx("a1", [_x12(2.0, 3.0, 4.0)], clock())],
                health=Health(True, "connected", (), ttl=10))
    hub, ep = _hub(clock, dev)
    hub.ops = ops
    hub.poll(ep)
    view = hub.ops_view()
    entries = {(e["bookmaker"], e["producer"], e["path"]): e for e in view["rates"]["entries"]}

    nike = entries[("NikeSK", "nike", None)]
    assert (nike["mode"], nike["stale"], nike["age"], nike["observed_at"]) == ("adaptive", False, 5, t - 5), nike
    assert (nike["initial_rps"], nike["current_rps"], nike["adaptive_ceiling_rps"], nike["hard_max_rps"]) == \
        (1, 2, 3, 4) and nike["observed_rps"] == 1.5, nike
    assert (nike["utilization"], nike["success_rate"], nike["error_rate"]) == (0.75, 0.98, 0.02), nike
    assert nike["latency_ms"] == {"p50": 40, "p95": 120}, nike
    assert nike["request_latency_ms"] == {"p50": 35, "p95": 110, "count": 100}, nike
    assert nike["queue_wait_ms"] == {"p50": 450, "p95": 900, "count": 100}, nike
    assert nike["allocation"] == {"discovery": 10, "refresh": 5}
    assert nike["workload"] == {"pending": 7, "overdue": 2, "demand": None, "requests": None,
                                "demand_ratio": None}, nike
    assert nike["backoff_until"] == t + 60 and nike["last_adjustment"]["reason"] == "freshness_pressure", nike
    assert [a["reason"] for a in nike["adjustments"]] == ["healthy_recovery", "freshness_pressure"], nike
    assert (nike["sample_count"], nike["sample_sec"]) == (100, 900) and nike["transport"] == "browser", nike
    # pasívny zberač: nominálne tempo známe, adaptívne polia N/A (nie nuly)
    syn = entries[("SynottipSK", "synottip", None)]
    assert syn["mode"] == "passive" and syn["current_rps"] == 1.0 and not syn["stale"], syn
    assert all(syn[k] is None for k in ("initial_rps", "adaptive_ceiling_rps", "hard_max_rps", "observed_rps",
                                        "utilization", "success_rate", "error_rate", "allocation", "workload",
                                        "backoff_until", "last_adjustment", "adjustments")), syn
    assert syn["latency_ms"] == {"p50": None, "p95": None}, syn
    assert syn["request_latency_ms"] == {"p50": None, "p95": None, "count": None}, syn
    assert syn["queue_wait_ms"] == {"p50": None, "p95": None, "count": None}, syn
    # stale hlásenie je označené, nie vynulované
    tip = entries[("TipsportSK", "tipsport", None)]
    assert tip["stale"] is True and tip["age"] == 300 and tip["current_rps"] == 2, tip
    # pomocný kanál: stávkovka z rodičovskej stránky, nikdy vlastná identita "Chance"
    aux = entries[("TipsportSK", "chance", None)]
    assert aux["auxiliary"] is True and aux["parent"] == "tipsport" and aux["mode"] == "adaptive", aux
    assert not [e for e in view["rates"]["entries"] if (e.get("bookmaker") or "").casefold() == "chance"]
    # natívne `adaptive_rate` zanorené v stave producenta: dve dráhy, stávkovka z tela
    prem = entries[("FortunaSK", "fortuna", "prematch.http")]
    live = entries[("FortunaSK", "fortuna", "live.http")]
    assert prem["transport"] == "native" and prem["mode"] == "adaptive" and prem["stale"] is False, prem
    assert prem["observed_at"] == t - 10 and live["path"] == "live.http", (prem, live)
    # surové telo stavu (token) sa do metrík nekopíruje
    dumped = json.dumps(view["rates"])
    assert "TAJNE" not in dumped and "token" not in dumped, dumped
    # distribúcia čerstvosti je obmedzená a spočítateľná
    fr = view["rates"]["freshness"]
    assert fr["total"] == len(view["rates"]["entries"]) and fr["stale_after"] == 120.0
    assert sum(b["n"] for b in fr["buckets"]) + fr["unknown"] == fr["total"], fr
    assert (fr["fresh"], fr["stale"], fr["unknown"]) == (6, 1, 0), fr
    assert [b for b in fr["buckets"] if b.get("lt") == 30.0][0]["n"] == 5 and fr["buckets"][-1].get("gte") == 600.0, fr

    # neznámy čas pozorovania = stale + unknown, nie nula; príliš hlboké zanorenie sa neskenuje
    def native_row(name, last_ok, body):
        return {"name": name, "last_ok": last_ok, "summary": {"schema": None, "raw": body}}
    fortuna_body = {"bookmakers": {"x": {"bookmaker": "FortunaSK",
                                         "adapter": {"http": {"adaptive_rate": snapshot}}}}}
    got = rate_metrics.collect([native_row("p1", None, fortuna_body),
                                native_row("p2", t - 1, fortuna_body),
                                native_row("deep", t, {"a": {"b": {"c": {"d": {"e": {"f": {"g": {"h": {
                                    "i": {"adaptive_rate": snapshot}}}}}}}}}})], t, ("FortunaSK",))
    assert got["freshness"]["unknown"] == 1 and got["freshness"]["total"] == 2, got["freshness"]
    unknown = next(e for e in got["entries"] if e["producer"] == "p1")
    assert unknown["stale"] is True and unknown["age"] is None and unknown["observed_at"] is None, unknown
    fort = next(e for e in got["entries"] if e["producer"] == "p2")
    assert fort["bookmaker"] == "FortunaSK" and fort["path"] == "http", fort
    assert not [e for e in got["entries"] if e["producer"] == "deep"], "hĺbka nad strop sa nesmie skenovať"
    # ten istý producent hlásený dvoma endpointmi = jeden záznam s čerstvejším časom pozorovania
    dup = rate_metrics.collect([native_row("dup", None, fortuna_body),
                                native_row("dup", t - 3, fortuna_body)], t, ("FortunaSK",))
    assert len(dup["entries"]) == 1 and dup["entries"][0]["observed_at"] == t - 3, dup["entries"]

    # nečíselné/nekončené hodnoty a neznáme dôvody sa nesmú dostať do metrík
    bad = {**snapshot, "current_rps": float("nan"), "hard_max_rps": float("inf"),
           "backoff_until": float("inf"), "sample_count": 10**400,
           "last_adjustment": {"at": t, "from": 1, "to": 2, "ceiling": 3, "reason": "TAJNE-dovod"},
           "adjustments": [{"at": t, "from": 1, "to": 2, "ceiling": 3, "reason": "TAJNE-dovod"},
                           {"at": t - 1, "from": 1, "to": 2, "ceiling": 3, "reason": "latency"}]}
    clean = rate_metrics.collect([native_row("n", t + 20, {"bookmaker": "BookN",
                                                           "http": {"adaptive_rate": bad}})], t)["entries"][0]
    assert clean["current_rps"] is None and clean["hard_max_rps"] is None and clean["backoff_until"] is None, clean
    assert clean["sample_count"] is None and clean["stale"] and clean["age"] is None, clean
    assert clean["last_adjustment"]["reason"] == "latency", clean
    assert [a["reason"] for a in clean["adjustments"]] == ["latency"], clean
    assert "TAJNE" not in json.dumps(clean), clean

    # --ops-file: lokálny ingest_status.json -> len sanitizovaný snapshot, čas zo súboru, žiadne surové kľúče
    import tempfile
    from . import ops as ops_mod
    assert ops_mod.parse_ops_files(["f=/tmp/x.json"]) == [("f", "/tmp/x.json")]
    with tempfile.TemporaryDirectory() as tmp:
        fpath = os.path.join(tmp, "ingest_status.json")
        file_body = {"updated": t - 7,
                     "bookmakers": {"fortuna": {"bookmaker": "FortunaSK",
                                                "adapter": {"prematch": {"http": {"adaptive_rate": snapshot}}},
                                                "secret_note": "TAJNE"}},
                     "last_cycle": {"http": {"adaptive_rate": {**snapshot, "current_rps": 1}}}}
        with open(fpath, "w") as f:
            json.dump(file_body, f)
        fops = ops_mod.OpsMonitor([], clock=clock, ops_files=ops_mod.parse_ops_files([f"fortuna={fpath}"]))
        fops.poll_once()
        frow = fops.snapshot()[0]
        assert frow["reachable"] is True and set(frow["summary"]) == {"rates", "truncated"}, frow
        assert frow["summary"]["truncated"] is False, frow
        fent = {(e["bookmaker"], e["path"]): e for e in frow["summary"]["rates"]}
        assert fent[("FortunaSK", "prematch.http")]["observed_at"] == t - 7, fent
        assert fent[("FortunaSK", "prematch.http")]["current_rps"] == 2, fent
        assert ("FortunaSK", "http") in fent, fent       # last_cycle.http: zaradené, ale kľúč cesty sa nepremieta
        dumped = json.dumps(frow)
        assert "TAJNE" not in dumped and "secret_note" not in dumped and "last_cycle" not in dumped, dumped
        # bez času v súbore = čas zápisu súboru, nie čas čítania panelu; chýbajúce ID = kanonické z registra
        with open(fpath, "w") as f:
            json.dump({"bookmakers": {"fortuna": {"http": {"adaptive_rate": snapshot}}}}, f)
        os.utime(fpath, (t - 50, t - 50))
        fops.poll_once()
        rate0 = fops.snapshot()[0]["summary"]["rates"][0]
        assert abs(rate0["observed_at"] - (t - 50)) < 0.01, rate0
        assert rate0["bookmaker"] == "FortunaSK" and rate0["path"] == "http", rate0
        # príliš veľký a chýbajúci súbor = čitateľná chyba, nie pád ani čítanie bez stropu
        old_max = ops_mod.MAX_STATUS_BYTES
        ops_mod.MAX_STATUS_BYTES = 64
        try:
            with open(fpath, "w") as f:
                f.write('{"x": "' + "a" * 200 + '"}')
            fops.poll_once()
            assert fops.snapshot()[0]["reachable"] is False and "väčší" in fops.snapshot()[0]["error"]
        finally:
            ops_mod.MAX_STATUS_BYTES = old_max
        missing = ops_mod.OpsMonitor([], clock=clock,
                                     ops_files=ops_mod.parse_ops_files([f"x={os.path.join(tmp, 'nie.json')}"]))
        warns, orig_warning = [], ops_mod.log.warning
        ops_mod.log.warning = lambda *a, **k: warns.append(a)
        try:
            missing.poll_once()
            missing.poll_once()
        finally:
            ops_mod.log.warning = orig_warning
        assert missing.snapshot()[0]["reachable"] is False and "FileNotFoundError" in missing.snapshot()[0]["error"]
        assert warns == [], warns          # zámerne chýbajúci súbor sa neopakuje vo varovaniach
        bad_path = os.path.join(tmp, "bad.json")
        with open(bad_path, "w") as f:
            f.write("{")
        bad = ops_mod.OpsMonitor([], clock=clock, ops_files=ops_mod.parse_ops_files([f"b={bad_path}"]))
        ops_mod.log.warning = lambda *a, **k: warns.append(a)
        try:
            bad.poll_once()
        finally:
            ops_mod.log.warning = orig_warning
        assert warns and "ops-file" in warns[0][0], warns   # skutočná chyba sa stále hlási

    # vek hlásenia sa prepočíta v čase API, nie zamrzne na čase posledného čítania súboru
    with tempfile.TemporaryDirectory() as tmp:
        aged_path = os.path.join(tmp, "status.json")
        with open(aged_path, "w") as f:
            json.dump({"updated": t - 7, "bookmakers": {"x": {"bookmaker": "BookX",
                      "http": {"adaptive_rate": snapshot}}}}, f)
        aged = ops_mod.OpsMonitor([], clock=clock, ops_files=ops_mod.parse_ops_files([f"p={aged_path}"]))
        aged.poll_once()
        later = rate_metrics.collect(aged.snapshot(), t + 300)
        assert later["entries"][0]["age"] == 307 and later["entries"][0]["stale"] is True, later["entries"]
        assert (later["freshness"]["fresh"], later["freshness"]["stale"]) == (0, 1), later["freshness"]

    # --ops-file sa polluje vlastným vláknom: visiaci HTTP status neposúva čerstvosť súboru
    blocked, release = threading.Event(), threading.Event()

    def stall(url, timeout):
        blocked.set()
        release.wait(5)
        raise RuntimeError("visiaci status")
    with tempfile.TemporaryDirectory() as tmp:
        slow_path = os.path.join(tmp, "status.json")
        with open(slow_path, "w") as f:
            json.dump({"updated": t, "bookmakers": {"x": {"bookmaker": "BookY",
                      "http": {"adaptive_rate": snapshot}}}}, f)
        slow = ops_mod.OpsMonitor([("gw", "http://gw/status")], clock=clock, poll_sec=0.01,
                                  http_get=stall, ops_files=ops_mod.parse_ops_files([f"p={slow_path}"]))
        slow.start()
        try:
            assert blocked.wait(2), "HTTP status sa nezačal čítať"
            deadline = time.time() + 2
            while time.time() < deadline and not slow.snapshot()[1]["reachable"]:
                time.sleep(0.01)
            assert slow.snapshot()[1]["reachable"] is True, slow.snapshot()
        finally:
            release.set()
            slow.stop()

    # rovnaká stránka na dvoch nakonfigurovaných --ops endpointoch = dva záznamy rozlíšené `source`
    def gateway_at(site_seen: float, cur: float, bookmaker: str = "NikeSK") -> dict:
        return {"schema": "surebet-collector-status/1", "at": t,
                "sites": {"nike": {"bookmaker": bookmaker, "state": "enabled",
                                   "collector_state": {"rps": 1,
                                                       "adaptive_rate": {**snapshot, "current_rps": cur}},
                                   "collector_state_at": site_seen}}}
    two = rate_metrics.collect([{"name": "g1", "last_ok": t, "summary": ops_mod.summarize(gateway_at(t - 3, 2))},
                                {"name": "g1", "last_ok": t, "summary": ops_mod.summarize(gateway_at(t - 1, 2))},
                                {"name": "g2", "last_ok": t, "summary": ops_mod.summarize(gateway_at(t - 2, 1))}], t)
    assert {(e["source"], e["observed_at"]) for e in two["entries"]} == {("g1", t - 1), ("g2", t - 2)}, two
    assert len(two["entries"]) == 2 and {e["producer"] for e in two["entries"]} == {"nike"}, two

    # natívne cesty sa sanitizujú vždy: ľubovoľný kľúč stavu sa do `path` nepremietne
    weird = {"tajny_kluc": {"http": {"adaptive_rate": snapshot}}}
    assert rate_metrics.collect([native_row("w", t, weird)], t)["entries"][0]["path"] == "http"

    # strop nálezov producenta sa hlási (nie ticho oreže) – pri HTTP aj --ops-file
    many = {"rates": [{"http": {"adaptive_rate": snapshot}} for _ in range(70)]}
    assert rate_metrics.collect([native_row("m", t, many)], t)["truncated"] is True
    assert rate_metrics.collect([native_row("m", t, fortuna_body)], t)["truncated"] is False
    with tempfile.TemporaryDirectory() as tmp:
        many_path = os.path.join(tmp, "many.json")
        with open(many_path, "w") as f:
            json.dump(many, f)
        capped = ops_mod.OpsMonitor([], clock=clock, ops_files=ops_mod.parse_ops_files([f"m={many_path}"]))
        capped.poll_once()
        crow = capped.snapshot()[0]
        assert crow["summary"]["truncated"] is True and rate_metrics.collect([crow], t)["truncated"] is True, crow

    # pasívni zberatelia z hubu: (stávkovka, zdroj, čas) -> bežný pasívny záznam, N/A adaptívne polia
    ps = rate_metrics.collect([], t, passive_sources=[("Bet365", "extension", t - 10),
                                                      ("TipsportSK", "extension", None), ("zly",)])
    bye = {(e["bookmaker"], e["producer"]): e for e in ps["entries"]}
    ext = bye[("Bet365", "extension")]
    assert (ext["mode"], ext["transport"], ext["path"]) == ("passive", "passive", None), ext
    assert ext["current_rps"] is None and ext["initial_rps"] is None and ext["age"] == 10, ext
    assert ext["stale"] is False and bye[("TipsportSK", "extension")]["stale"] is True, bye
    assert len(ps["entries"]) == 2 and all(e["producer"] != "zly" for e in ps["entries"]), ps
    dup_ps = rate_metrics.collect([], t, passive_sources=[("B", "s", t - 5), ("B", "s", t - 1)])
    assert len(dup_ps["entries"]) == 1 and dup_ps["entries"][0]["observed_at"] == t - 1, dup_ps


def test_passive_rate_rows_from_exports() -> None:
    clock = _Clock()
    dev = DevSource(clock)
    for book, source in [("Bet365", "capture-0123456789ab-1:prematch"),
                         ("TipsportSK", "live"), ("TipsportSK", "prematch-cdp")]:
        dev.publish(book, source, [_fx("a1", [_x12(2.0, 3.0, 4.0)], clock())])
    hub, ep = _hub(clock, dev)
    hub.poll(ep)
    rows = hub.ops_view()["rates"]["entries"]
    assert {(r["bookmaker"], r["producer"]) for r in rows} == {
        ("Bet365", "capture-0123456789ab-1:prematch"), ("TipsportSK", "live")}
    assert all(r["mode"] == "passive" and r["hard_max_rps"] is None for r in rows)


def run() -> None:
    try:
        test_books_discovery()
        test_changes_and_lifecycle()
        test_removed_odds_do_not_keep_previous_state()
        test_long_pull_outage_reclaims_only_stale_prematch()
        test_vector_basis_follows_cursor_expiry_and_recovery()
        test_vector_basis_freed_on_read_error_and_resync()
        test_restart_and_gap()
        test_history()
        test_history_storage()
        test_history_queue_cap_with_flush_in_flight()
        from . import tests_history_lifecycle
        tests_history_lifecycle.run()
        test_lane_isolation()
        test_persistent_restart()
        test_owner_stake_restart()
        test_journal_before_snapshot()
        test_arbitrage()
        test_diagnostic_arbitrage()
        from .tests_confidence import run as run_confidence
        run_confidence()
        from .tests_compare import run as run_compare
        run_compare()                   # porovnanie A/B profilov párovania
        from .tests_arb_history import run as run_arb_history
        run_arb_history()              # trvalá história arbitráže: epizódy, prechody, recovery, import
        from . import tests_archive_browse, tests_history_paging, tests_history_recent, tests_lifecycle_reasons
        tests_archive_browse.run()
        tests_history_paging.run()
        tests_history_recent.run()
        tests_lifecycle_reasons.run()
        from . import (tests_history_atomic, tests_history_economic, tests_history_migration,
                       tests_history_migration_interrupted)
        tests_history_atomic.run()
        from .tests_archive_writer import run as run_archive_writer
        run_archive_writer()              # trvalý outbox archívu: poradie, replay, karanténa, RAM pri dvojitej chybe
        from .tests_archive_mutations import run as run_archive_mutations
        run_archive_mutations()         # RAM admission mutácií archívu (profile/compare/promote/rollback/incorrect-match)
        tests_history_economic.run()
        from .tests_pending_active import run as run_pending_active
        run_pending_active()            # Aktívne: kandidáti Scannera čakajúci na overenie; História = ukončené
        tests_history_migration.run()
        tests_history_migration_interrupted.run()
        from .tests_history_read_concurrency import run as run_read_concurrency
        run_read_concurrency()          # offline: same-instance reader/writer, statement budget
        from .tests_history_aggregate import run as run_history_aggregate
        run_history_aggregate()         # offline: compact strana = jeden agregát, zhoda s referenciou
        from .tests_bandwidth import run as run_bandwidth
        run_bandwidth()                 # prenos dát zberačov
        from .tests_arbview import run as run_arbview
        run_arbview()                   # karta Arbitráž: LIVE bez Overiť, alokácia, história
        from .tests_telegram_alerts import run as run_telegram_alerts
        run_telegram_alerts()
        from .tests_telegram_roi_jump import run as run_telegram_jump
        run_telegram_jump()
        from .tests_arb_feedback import run as run_arb_feedback
        run_arb_feedback()               # owner feedback: append audit, rules/match dimenzie, striktný POST/GET
        from .tests_end_reasons import run as run_end_reasons
        run_end_reasons()                # R8: scan-absent backfill, read-cause, interrupted reason
        test_catalogue_event_link_authority()
        test_server_access()
        test_redesign_operator_shell()
        test_redesign_read_only_archive_query()
        test_passive_rate_rows_from_exports()
        test_remote_split()
        test_producer_conflicts()
        test_producer_handoff()
        test_producer_forget_and_expiry()
        test_producer_recovery_after_shared_outage()
        test_offline_handoff_before_snapshot()
        test_reachable_handoff_before_snapshot()
        test_removed_export_cannot_reclaim_source()
        test_shutdown_during_producer_handoff()
        test_late_catalogue_error_cannot_mark_successor_unreachable()
        test_late_forget_cannot_drop_successor()
        test_late_pull_after_handoff()
        test_producer_identity()
        test_ops_monitor()
        test_central_bookmaker_states()
        test_rate_metrics()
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
    # Pomocné sady importujú tento modul menom; `_HUBS` musí byť ten istý zoznam.
    from surebet.inspector.tests import run as _run
    _run()
