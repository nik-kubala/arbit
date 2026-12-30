"""Offline testy zjednoteného dashboardu: skladanie prúdov jednej stávkovky (resolve), rodiny pre arbitráž,
producenti a ich dostupnosť (Fleet), úplnosť a HTTP príjem /ingest/v1. Dávky vznikajú v DevSource a idú cez
`wire.respond` – rovnaký JSON, aký posiela publisher. Server beží len na náhodnom porte localhostu."""
from __future__ import annotations

import gc
import gzip
import http.client
import json
import os
import shutil
import stat
import tempfile
import threading
import time
import weakref
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from ..ingestion import bridge, wire
from ..ingestion.contract import DELTA, SNAPSHOT, Batch, Coverage, Health, Market, Selection, Semantics
from ..ingestion.store import APPLIED, OddsStore
from ..models import SnapshotMarkets
from .arb import ArbSearch
from .devsource import DevSource, _totals, _x12
from .fleet import FORGET_STREAM_SEC, STALE_SEC, Fleet
from .hub import Hub, coverage_scope
from .ingest import make_ingest_server
from .producers import ProducersFile
from .resolve import Stream, export, resolve, resolve_fixture
from .tests import START, _Clock, _fx

_TMP: list[str] = []
_HUBS: list[Hub] = []


def _tmpdir() -> str:
    d = tempfile.mkdtemp(prefix="dashboard-test-")
    _TMP.append(d)
    return d


# ---------------------------------------------------------------------------- resolve (čisté funkcie)

def _st(sid: str, fixtures=(), available=True, priority=0, deadline=None) -> Stream:
    view = SimpleNamespace(source=sid, deadline=deadline, fixtures=list(fixtures))
    return Stream(view, available, () if available else ("nedostupný",), priority)


def _mids(fx) -> list[str]:
    return [m.id for m in fx.markets]


def test_resolve_union_and_precedence() -> None:
    t = 1_000_000.0
    a = _fx("e1", [_x12(2.0, 3.0, 4.0), _totals(2.5, 1.9, 1.9)], t, complete=False)
    b = _fx("e1", [_x12(2.1, 3.1, 4.1), _totals(3.5, 2.2, 1.6)], t + 5, complete=False)
    sa, sb = _st("srvA/main/pre", [a]), _st("srvB/main/pre", [b])
    r = resolve_fixture("e1", [(sa, a), (sb, b)])
    # doplnkové trhy oboch serverov ostanú; spoločný trh celý z novšieho prúdu (výbery sa nemiešajú)
    assert sorted(_mids(r.fixture)) == ["1x2", "ou2.5", "ou3.5"] and r.header == sb.id
    by = {m.id: m for m in r.fixture.markets}
    assert [s.price for s in by["1x2"].selections] == [2.1, 3.1, 4.1]
    assert r.origin == {"ou2.5": (sa.id, None)} and r.markets["1x2"]["copies"] == [sa.id, sb.id]
    # trh z iného prúdu si nesie potvrdenie svojho zápasu (nie hlavičky)
    assert by["ou2.5"].confirmed_at == t and by["ou2.5"].max_age == a.max_age
    # deterministické: poradie vstupu nemení výsledok
    r2 = resolve_fixture("e1", [(sb, b), (sa, a)])
    assert _mids(r2.fixture) == _mids(r.fixture) and r2.origin == r.origin
    # pamäť: rovnaké vstupy = ten istý výsledok (objekt pre cache mosta), deadline sa obnoví; zmena = prepočet
    memo: dict = {}
    r1 = resolve_fixture("e1", [(sa, a), (sb, b)], memo)
    sa2 = _st("srvA/main/pre", [a], deadline=t + 99)
    r2 = resolve_fixture("e1", [(sa2, a), (sb, b)], memo)
    assert r2 is r1 and r2.fixture is r1.fixture and r2.origin == {"ou2.5": (sa.id, t + 99)}
    a3 = replace(a, markets=a.markets[:1])
    r3 = resolve_fixture("e1", [(sa2, a3), (sb, b)], memo)
    assert r3 is not r1 and "ou2.5" not in _mids(r3.fixture)
    assert resolve_fixture("e1", [(_st("srvA/main/pre", [a3], available=False), a3), (sb, b)], memo).fixture is b

    # čerstvosť má prednosť pred prioritou; pri rovnakom čase rozhodne priorita, potom ID prúdu
    hi = _st("srvA/main/pre", [a], priority=10)
    assert resolve_fixture("e1", [(hi, a), (sb, b)]).markets["1x2"]["stream"] == sb.id
    a2 = replace(a, confirmed_at=t + 5)
    assert resolve_fixture("e1", [(hi, a2), (sb, b)]).markets["1x2"]["stream"] == hi.id
    assert resolve_fixture("e1", [(sa, a2), (sb, b)]).markets["1x2"]["stream"] == sa.id   # menšie ID

    # nedostupný prúd nič nedoplní ani neprebije
    r = resolve_fixture("e1", [(_st("srvA/main/pre", [a], available=False), a), (sb, b)])
    assert _mids(r.fixture) == _mids(b) and r.fixture is b
    r = resolve_fixture("e1", [(_st("srvA/main/pre", [a], available=False), a)])
    assert r.fixture is None and r.reason == "no_available_stream"


def test_export_reuses_market_meaning_only_within_one_export() -> None:
    now = 1_000_000.0
    a = _fx("a", [_x12(2.0, 3.0, 4.0), _totals(2.5, 1.8, 2.0)], now)
    b = _fx("b", [_x12(2.2, 3.1, 4.1, mid="other"), _totals(2.5, 1.9, 1.9)], now - 5)
    hockey = replace(_fx("c", [_x12(2.3, 3.2, 4.2)], now), sport="icehockey")
    rows = resolve([_st("main", [a, b, hockey])])
    # Tri rôzne (šport, význam) napriek piatim trhom. Ceny ani identitu nezdieľame.
    with patch.object(bridge, "engine_market", wraps=bridge.engine_market) as classify:
        (one, two, three), report = export(rows, "BookA", False, now)
        assert classify.call_count == 3, classify.call_count
        assert list(one.markets) == list(two.markets) == ["h2h", "totals_2.5"]
        assert list(three.markets) == ["h2h_regtime"]
        assert (report.markets_exported, report.quotes) == (5, 13)
        q = two.markets["h2h"]["home"][0]
        assert (q.ref, q.trace, q.price, q.updated, q.expires) == ("b", "main|other|other-1", 2.2, now - 5, now + 25)
        q.price = 9.0
        assert one.markets["h2h"]["home"][0].price == 2.0
        b.markets[0].selections[0].extra["min_multiple"] = 2
        (_, again, _), report = export(rows, "BookA", False, now)
        assert classify.call_count == 6, classify.call_count
        assert list(again.markets["h2h"]) == ["draw", "away"] and report.quotes == 12


def test_export_distinguishes_settlement_and_keeps_rejections_per_fixture() -> None:
    now = 1_000_000.0
    goals = _totals(2.5, 1.8, 2.0)
    home = replace(goals, id="home", semantics=replace(goals.semantics, side="home"))
    half = replace(goals, id="half", semantics=replace(goals.semantics, period="half1"))
    unknown = replace(goals, id="unknown", semantics=None, name="Native")
    a = _fx("a", [goals, home, half, _totals(3.5, 1.7, 2.1), unknown], now)
    b = _fx("b", [goals, replace(goals, id="copy"), replace(unknown, name="Other"), home], now)
    rows = resolve([_st("main", [a, b])])
    with patch.object(bridge, "engine_market", wraps=bridge.engine_market) as classify:
        (one, two), report = export(rows, "BookA", False, now)
        assert classify.call_count == 4, classify.call_count
    assert list(one.markets) == ["totals_2.5", "home_totals_2.5", "1h_totals_2.5", "totals_3.5"]
    assert list(two.markets) == ["home_totals_2.5"]
    assert list(report.market_rejections.items()) == [("unclassified", 2), ("duplicate_key", 2)]
    assert list(report.unclassified.items()) == [("OU | Native", 1), ("OU | Other", 1)]


def test_export_market_key_limit_still_classifies_overflow() -> None:
    now = 1_000_000.0
    markets = [replace(_totals(i / 4, 1.8, 2.0),
                       semantics=Semantics("totals", 2, scope="overtime", unit="points", line=i / 4))
               for i in range(1, 1027)]
    full = replace(_fx("a", markets, now), sport="basketball")
    # Zopakuj prvý, posledný uložený a oba významy nad limitom v tom istom exporte.
    tail = replace(full, id="b", markets=(markets[0], *markets[-3:]))
    with patch.object(bridge, "engine_market", wraps=bridge.engine_market) as classify:
        (one, two), report = export(resolve([_st("main", [full, tail])]), "BookA", False, now)
        assert classify.call_count == 1026 + 2
        assert [c.args[1].line for c in classify.call_args_list[1026:]] == [256.25, 256.5]
    assert len(one.markets) == 1026
    assert list(two.markets) == ["pts_totals_0.25", "pts_totals_256.0", "pts_totals_256.25", "pts_totals_256.5"]
    assert (report.markets_exported, report.quotes) == (1030, 2060)


def test_export_unhashable_meaning_preserves_later_reuse() -> None:
    class Unhashable(Semantics):
        __hash__ = None

    now = 1_000_000.0
    unusual = replace(_x12(2.0, 3.0, 4.0), semantics=Unhashable("winner", 3))
    a = _fx("a", [_totals(2.5, 1.9, 1.9), unusual, _totals(3.5, 2.1, 1.7)], now)
    b = _fx("b", [_totals(2.5, 1.7, 2.1), _totals(3.5, 2.2, 1.6)], now)
    with patch.object(bridge, "engine_market", wraps=bridge.engine_market) as classify:
        (one, two), report = export(resolve([_st("main", [a, b])]), "BookA", False, now)
        assert classify.call_count == 3
    assert list(one.markets) == ["totals_2.5", "h2h", "totals_3.5"]
    assert two.markets["totals_3.5"]["over"][0].price == 2.2
    assert report.quotes == 11 and not report.market_rejections


def test_export_rechecks_unsupported_meanings_and_bypasses_cache_in_play() -> None:
    now = 1_000_000.0
    unsupported = replace(_x12(2.0, 3.0, 4.0), semantics=Semantics("winner", 3, scope="overtime"))
    for live in (False, True):
        rows = resolve([_st("main", [_fx(fid, [unsupported, _totals(2.5, 1.8, 2.0)], now, live=live)
                                     for fid in ("a", "b")])])
        with patch.object(bridge, "engine_market", wraps=bridge.engine_market) as classify:
            events, report = export(rows, "BookA", live, now)
            families = [c.args[1].family for c in classify.call_args_list]
            assert families.count("winner") == 2
            assert families.count("totals") == (2 if live else 1)
        assert [list(e.markets) for e in events] == [["totals_2.5"], ["totals_2.5"]]
        assert dict(report.market_rejections) == {"engine_unsupported": 2}
        assert dict(report.unsupported) == {"soccer: winner/3 match overtime scanner neporovnáva": 2}
        assert (report.markets, report.markets_exported, report.quotes) == (4, 2, 4)


def test_export_distinguishes_scope_unit_and_way() -> None:
    now = 1_000_000.0
    goals = _totals(2.5, 1.9, 1.9)
    corners = replace(goals, id="corners", semantics=replace(goals.semantics, unit="corners"))
    ot = replace(goals, id="ot", semantics=replace(goals.semantics, scope="overtime"))
    eh = replace(_x12(2.0, 3.0, 4.0), semantics=Semantics("handicap", 3, unit="goals", line=-1.0))
    ah = replace(eh, id="ah", selections=eh.selections[::2], semantics=replace(eh.semantics, way=2))
    soccer = _fx("a", [goals, corners, ah, eh], now)
    hockey = replace(_fx("b", [goals, ot], now), sport="icehockey")
    events, report = export(resolve([_st("main", [soccer, hockey])]), "BookA", False, now)
    assert len(events) == 2 and not report.market_rejections
    one, two = events
    assert list(one.markets) == ["totals_2.5", "corners_totals_2.5", "ah_-1.0", "eh_-1.0"]
    assert list(two.markets) == ["rt_totals_2.5", "totals_2.5"]
    assert report.quotes == 13


def test_export_reuses_interval_key_but_distinguishes_combo_parts() -> None:
    now = 1_000_000.0
    interval = Semantics("range", 1, unit="goals")
    low = Market("low", "Rozsah", (Selection("s", "1–2", 1.8, role="1:2"),), semantics=interval)
    high = replace(low, id="high", selections=(replace(low.selections[0], price=2.1),))
    combos = [Market(mid, "Výsledok a počet", (Selection("v", "1 a viac", 3.0, role="home+over"),),
                     semantics=Semantics("combo", 6, parts=(Semantics("winner", 3),
                                                            Semantics("totals", 2, unit="goals", line=line))))
              for mid, line in (("x", 2.5), ("y", 3.5))]
    rows = resolve([_st("main", [_fx("a", [low, high, *combos], now)])])
    with patch.object(bridge, "engine_market", wraps=bridge.engine_market) as classify:
        (event,), report = export(rows, "BookA", False, now)
        assert classify.call_count == 3
    assert list(event.markets) == ["range", "x:h2h&totals_2.5", "x:h2h&totals_3.5"]
    (best,) = event.markets["range"]["1:2"]
    assert (best.price, best.trace) == (2.1, "main|high|s")
    assert (report.markets_exported, report.quotes) == (4, 3)


def test_export_indexed_price_and_structural_deltas() -> None:
    clock = _Clock()
    store = OddsStore(clock, identity_index=True)
    memo, static = {}, {}

    def cycle(seq, line, price):
        fixtures = tuple(_fx(fid, [_totals(line, price, 1.9, mid="total")], clock()) for fid in ("a", "b"))
        batch = Batch("BookA", "main", "epoch", seq, SNAPSHOT if seq == 1 else DELTA, clock(),
                      Health(True, "connected", ttl=15), after=None if seq == 1 else seq - 1, fixtures=fixtures)
        assert store.apply(batch).status == APPLIED
        (view,) = store.sources("BookA")
        rows = resolve([Stream(view, view.usable, ())], memo)
        events, report = export(rows, "BookA", False, clock(), static=static)
        assert all(isinstance(ev.markets, SnapshotMarkets) for ev in events)
        assert (report.events, report.markets_exported, report.quotes) == (2, 2, 4)
        return events

    with patch.object(bridge, "engine_market", wraps=bridge.engine_market) as classify:
        first = cycle(1, 2.5, 1.8)
        assert classify.call_count == 1
        clock.t += 1
        repriced = cycle(2, 2.5, 2.0)
        assert classify.call_count == 1  # nezmenený význam už pozná static
        clock.t += 1
        changed = cycle(3, 3.5, 2.2)
        assert classify.call_count == 2  # nová čiara sa klasifikuje raz pre oba zápasy
    assert [list(ev.markets) for ev in changed] == [["totals_3.5"], ["totals_3.5"]]
    for events, key, price, at in ((first, "totals_2.5", 1.8, 1_000_000.0),
                                   (repriced, "totals_2.5", 2.0, 1_000_001.0),
                                   (changed, "totals_3.5", 2.2, 1_000_002.0)):
        quotes = [ev.markets[key]["over"][0] for ev in events]
        assert [q.ref for q in quotes] == ["a", "b"]
        assert all((q.price, q.updated, q.expires, q.trace) == (price, at, at + 15, "main|total|total-o")
                   for q in quotes)


def test_resolve_conflicts() -> None:
    t = 1_000_000.0
    base = _x12(2.0, 3.0, 4.0)
    a = _fx("e1", [base], t, complete=False)
    sa, sb = _st("A/i/s", [a]), _st("B/i/s", [])
    # rovnaké ID trhu, iný význam -> trh vyradený (nehádame, ktorý platí)
    other = replace(base, semantics=Semantics("winner", 3, period="half1"))
    r = resolve_fixture("e1", [(sa, a), (sb, _fx("e1", [other], t + 1, complete=False))])
    assert r.fixture.markets == () and r.markets["1x2"]["reason"] == "semantics_conflict"
    # rovnaké ID výberu s inou rolou
    swapped = replace(base, selections=(replace(base.selections[0], role="away"),) + base.selections[1:])
    r = resolve_fixture("e1", [(sa, a), (sb, _fx("e1", [swapped], t + 1, complete=False))])
    assert r.markets["1x2"]["reason"] == "selection_conflict"
    # chýbajúci trh v novšom ani ÚPLNOM zápase iného prúdu nič nedokazuje (zbiera len svoj rozsah) -> zjednotenie
    ou = _totals(2.5, 1.9, 1.9)
    a = _fx("e1", [base, ou], t, complete=False)
    r = resolve_fixture("e1", [(sa, a), (sb, _fx("e1", [base], t + 1, complete=True))])
    assert "ou2.5" in _mids(r.fixture) and r.markets["ou2.5"]["reason"] is None
    # dôkaz stiahnutia: B trh zmazal dávkou PO potvrdení kópie v A -> vyradený; staršie stiahnutie nie
    newer = lambda sid, fid: {"ou2.5": (ou, t + 2)} if sid == "B/i/s" else None  # noqa: E731
    r = resolve_fixture("e1", [(sa, a), (sb, _fx("e1", [base], t + 1))], gone=newer)
    assert "ou2.5" not in _mids(r.fixture) and r.markets["ou2.5"]["reason"] == "withdrawn_in_newer"
    older = lambda sid, fid: {"ou2.5": (ou, t - 1)} if sid == "B/i/s" else None  # noqa: E731
    assert "ou2.5" in _mids(resolve_fixture("e1", [(sa, a), (sb, _fx("e1", [base], t + 1))], gone=older).fixture)
    # to isté ID, iný zápas -> celý zápas vyradený; rôzne ID sa nikdy nezlučujú
    clash = replace(_fx("e1", [base], t + 1), home="Iný tím")
    r = resolve_fixture("e1", [(sa, a), (sb, clash)])
    assert r.fixture is None and r.reason == "identity_conflict"
    res = resolve([_st("A/i/s", [a]), _st("B/i/s", [_fx("e2", [base], t)])])
    assert sorted(res) == ["e1", "e2"] and all(len(x.entries) == 1 for x in res.values())
    # LIVE je nevratný: živý stav kdekoľvek -> prematch kópie sa nepoužijú
    live = _fx("e1", [base], t, live=True)
    r = resolve_fixture("e1", [(_st("A/i/live", [live], available=False), live), (sb, a)])
    assert r.fixture is None and r.reason == "live_elsewhere"
    r = resolve_fixture("e1", [(_st("A/i/live", [live]), live), (sb, replace(a, confirmed_at=t + 9))])
    assert r.fixture is live and r.header == "A/i/live"


# ---------------------------------------------------------------------------- hub + fleet (push)

def _dash(clock, families=None, bookmakers=("BookA", "BookB")):
    d = _tmpdir()
    pf = ProducersFile(os.path.join(d, "producers.json"))
    tokens = {"srvA": pf.add("srvA", list(bookmakers)), "srvB": pf.add("srvB", list(bookmakers), priority=5)}
    hub = Hub([], {}, clock=clock, history_dir=os.path.join(d, "hist"), min_free_mb=0, families=families)
    _HUBS.append(hub)
    fleet = Fleet(hub, pf, clock=clock, state_path=os.path.join(d, "hist", "servers.json"))
    return hub, fleet, pf, tokens


def _batch(dev: DevSource, bk: str, src: str, cursor=None) -> dict:
    epoch, after = cursor or ("", "")
    code, body = wire.respond(dev.store, "/odds/v1/changes",
                              {"bookmaker": bk, "source": src, "epoch": epoch, "after": str(after)})
    assert code == 200, body
    return body


def _env(run="r1", batches=(), instance="main", bye=False, **kw) -> dict:
    return {"protocol": "surebet-ingest/1", "instance": instance, "run": run, "sent_at": time.time(),
            "batches": list(batches), "bye": bye, **kw}


def test_quality_window_after_silent_producer() -> None:
    clock = _Clock()
    hub, fleet, _pf, _tok = _dash(clock)
    dev = DevSource(clock)
    fixture = _fx("e1", [_x12(2, 3, 4)], clock())
    dev.publish("BookA", "pre", [fixture])
    initial = _batch(dev, "BookA", "pre")
    initial["health"]["ttl"] = 300
    assert fleet.receive("srvA", _env(batches=[initial]))[0] == 200
    hub._quality_sample = hub.ops_view()
    hub._started = True
    assert hub.ops_view()["modes"]["BookA/srvA/main/pre"]["ingesting"]
    clock.t += STALE_SEC + 1
    assert not hub.ops_view()["modes"]["BookA/srvA/main/pre"]["ingesting"]
    dev.publish("BookA", "pre", [_fx("e1", [_x12(2.2, 3, 4)], clock())])
    following = _batch(dev, "BookA", "pre", (dev.store.id, 1))
    following["health"]["ttl"] = 300
    assert fleet.receive("srvA", _env(batches=[following]))[1]["results"][0]["status"] == "applied"
    assert hub.ops_view()["modes"]["BookA/srvA/main/pre"]["last_batch"] == clock()
    tracker = hub.lane("BookA").tracker
    assert tracker.quality_view("BookA", "srvA/main/pre", False, clock())[0]["1"] is None
    assert tracker.quality_view("BookA", "srvA/main/pre", False, clock())[1][1].get("price", 0) == 0


def test_fleet_union_availability_and_recovery() -> None:
    clock = _Clock()
    hub, fleet, pf, _tok = _dash(clock, families={"BookA": "BookA", "BookB": "BookB"})
    da, db = DevSource(clock), DevSource(clock)
    da.publish("BookA", "pre", [_fx("e1", [_x12(2.0, 3.0, 4.0), _totals(2.5, 1.9, 1.9)], clock(), complete=False)])
    db.publish("BookA", "pre", [_fx("e1", [_totals(3.5, 2.2, 1.6)], clock(), complete=False)])
    initial = _batch(da, "BookA", "pre")
    code, out = fleet.receive("srvA", _env(batches=[initial]))
    assert code == 200 and out["results"][0]["status"] == "applied", out
    ack, = out["cursors"]
    assert not ack["resync"] and (ack["bookmaker"], ack["source"], ack["epoch"], ack["seq"]) == (
        "BookA", "pre", initial["epoch"], initial["seq"])
    assert fleet.receive("srvB", _env(batches=[_batch(db, "BookA", "pre")]))[0] == 200
    # dva servery tej istej stávkovky: oddelené prúdy (inšpekcia), zjednotený zápas = zjednotenie trhov
    ids = sorted(v.source for v in hub.lane("BookA").store.sources("BookA"))
    assert ids == ["srvA/main/pre", "srvB/main/pre"]
    lane = hub.lane("BookA")
    assert sorted(s for _, s, _ in hub.identity_candidates("soccer", False, START, (), clock())) == ids
    active_index = lane._ident_cache[ids[0]]
    (r,) = hub.resolved("BookA").values()
    assert sorted(_mids(r.fixture)) == ["1x2", "ou2.5", "ou3.5"]
    row = next(b for b in hub.books()["books"] if b["bookmaker"] == "BookA")
    assert [(s["server"], s["instance"], s["native"], s["kind"]) for s in row["sources"]] == [
        ("srvA", "main", "pre", "push"), ("srvB", "main", "pre", "push")]
    assert row["offering"]["state"] == "not_verified" and row["coverage"]["multi_stream"] == 1
    # dva prúdy jednej stávkovky sú pre arbitráž jedna stávkovka
    assert hub.arb_books()[0] == {"BookA": ["BookA"]}
    events, _rep = hub.export("BookA", False, clock())
    assert {q.bookmaker for ev in events for qs in ev.markets.values() for ql in qs.values() for q in ql} == {"BookA"}
    traces = {q.trace.split("|")[0] for ev in events for qs in ev.markets.values() for ql in qs.values() for q in ql}
    assert traces == {"srvA/main/pre", "srvB/main/pre"}          # pôvod každého kurzu
    # srvB trh ou2.5 prevezme (novší) a potom ho dávkou stiahne -> staršia kópia srvA sa nepoužije, kým ju
    # srvA znova nepotvrdí po stiahnutí
    cur = lambda srv: hub.lane("BookA").store.cursor("BookA", f"{srv}/main/pre")  # noqa: E731
    for mks in ([_totals(3.5, 2.2, 1.6), _totals(2.5, 1.8, 2.0)], [_totals(3.5, 2.2, 1.6)]):
        clock.t += 1
        db.publish("BookA", "pre", [_fx("e1", mks, clock(), complete=False)])
        code, out = fleet.receive("srvB", _env(batches=[_batch(db, "BookA", "pre", cur("srvB"))]))
        assert out["results"][0]["status"] == "applied", out
    (r,) = hub.resolved("BookA").values()
    assert "ou2.5" not in _mids(r.fixture) and r.markets["ou2.5"]["reason"] == "withdrawn_in_newer", r.markets
    clock.t += 1
    da.publish("BookA", "pre", [_fx("e1", [_x12(2.0, 3.0, 4.0), _totals(2.5, 1.9, 1.9)], clock(), complete=False)])
    assert fleet.receive("srvA", _env(batches=[_batch(da, "BookA", "pre", cur("srvA"))]))[0] == 200
    assert sorted(_mids(next(iter(hub.resolved("BookA").values())).fixture)) == ["1x2", "ou2.5", "ou3.5"]

    # bye: prúd nedostupný hneď, dáta a kurzor ostanú (žiadna umelá dávka)
    cur = hub.lane("BookA").store.cursor("BookA", "srvB/main/pre")
    assert fleet.receive("srvB", _env(bye=True))[0] == 200
    why = {s.id: s.why for s in hub.streams("BookA")}
    assert "producer_bye" in why["srvB/main/pre"] and hub.lane("BookA").store.cursor("BookA", "srvB/main/pre") == cur
    assert sorted(_mids(next(iter(hub.resolved("BookA").values())).fixture)) == ["1x2", "ou2.5"]
    # ďalšia obálka toho istého behu (už bez bye) prúd vráti bez nových dát
    assert fleet.receive("srvB", _env())[0] == 200
    assert all(s.available for s in hub.streams("BookA"))

    # ticho producenta > STALE_SEC: nedostupný. Prázdna obálka drží spojenie, nie platnosť kurzov (tú drží ttl
    # natívnych dávok zdroja), preto srvA bez dávky stráca platnosť dát, ale nie spojenie.
    clock.t += STALE_SEC + 1
    assert fleet.receive("srvA", _env())[0] == 200
    why = {s.id: s.why for s in hub.streams("BookA")}
    assert any(w.startswith("producer_silent") for w in why["srvB/main/pre"])
    assert not any(w.startswith("producer") for w in why["srvA/main/pre"]) and why["srvA/main/pre"]
    # nový beh tej istej inštancie: počas STALE_SEC konflikt, po bye/tichu prevezme; prúd do prvej dávky nedostupný
    code, out = fleet.receive("srvA", _env(run="r2"))
    assert code == 409 and out["error"] == "instance_conflict"
    clock.t += STALE_SEC + 1
    code, out = fleet.receive("srvA", _env(run="r2"))
    assert code == 200 and "previous_run" in {s.id: s.why for s in hub.streams("BookA")}["srvA/main/pre"]
    da.publish("BookA", "pre", [_fx("e1", [_x12(2.0, 3.0, 4.0), _totals(2.5, 1.9, 1.9)], clock(), complete=False)])
    cur = (out["cursors"][0]["epoch"], out["cursors"][0]["seq"])
    code, out = fleet.receive("srvA", _env(run="r2", batches=[_batch(da, "BookA", "pre", cur)]))
    assert out["results"][0]["status"] == "applied" and not out["cursors"][0]["resync"]
    assert {s.id: s.available for s in hub.streams("BookA")}["srvA/main/pre"]

    # stratená dávka: ďalšia nenadväzuje (after) -> odmietnutá, kurzor žiada snímku; nečitateľná dávka rovnako
    seq = out["cursors"][0]["seq"]
    for p in (2.2, 2.3):
        da.publish("BookA", "pre", [_fx("e1", [_x12(p, 3.0, 4.0)], clock(), complete=False)])
    bad = _batch(da, "BookA", "pre", (da.store.id, seq + 1))     # dávka seq+1 sa „stratila“
    code, out = fleet.receive("srvA", _env(run="r2", batches=[bad]))
    assert out["results"][0]["status"] == "gap" and out["results"][0]["resync"] and out["cursors"][0]["resync"]
    code, out = fleet.receive("srvA", _env(run="r2", batches=[{"bookmaker": "BookA", "source": "pre", "x": 1}]))
    assert out["results"][0]["status"] == "rejected" and not out["results"][0]["permanent"]
    code, out = fleet.receive("srvA", _env(run="r2", batches=[_batch(da, "BookA", "pre")]))
    assert out["results"][0]["status"] == "applied" and not out["cursors"][0]["resync"]

    # povolenia: nepovolená stávkovka natrvalo odmietnutá; odobratý producent = prúdy nedostupné
    code, out = fleet.receive("srvA", _env(run="r2", batches=[{**_batch(da, "BookA", "pre"), "bookmaker": "BookZ"}]))
    assert out["results"][0]["status"] == "rejected" and out["results"][0]["permanent"]
    pf.remove("srvB")
    assert "producer_removed" in {s.id: s.why for s in hub.streams("BookA")}["srvB/main/pre"]
    # dlho nedostupný a mlčiaci prúd sa zabudne (store aj tracker), ostatné ostanú
    clock.t += FORGET_STREAM_SEC + 1
    da.publish("BookA", "pre", [_fx("e1", [_x12(2.4, 3.0, 4.0)], clock(), complete=False)])
    assert fleet.receive("srvA", _env(run="r2", batches=[_batch(da, "BookA", "pre")]))[0] == 200
    fleet.maintain()
    assert [v.source for v in hub.lane("BookA").store.sources("BookA")] == ["srvA/main/pre"]
    assert lane._ident_cache == {ids[0]: active_index} and lane.last_at == {ids[0]: clock()}
    (_, source, fx), = hub.identity_candidates("soccer", False, START, (), clock())
    assert source == ids[0] and fx.markets[0].selections[0].price == 2.4
    (event,), _ = hub.export("BookA", False, clock())
    assert list(event.markets) == ["h2h"] and event.markets["h2h"]["home"][0].price == 2.4
    # servers.json: po reštarte dashboardu sú známe servery offline (kurzory sa neobnovujú)
    fleet2 = Fleet(hub, pf, clock=clock, state_path=fleet.state_path)
    assert {r["server"]: r["state"] for r in fleet2.view()["servers"]}["srvA"] == "offline"


def test_heartbeat_skips_history_backpressure() -> None:
    """Plná fronta histórie (záplava srvA) nesmie zdržať prázdny heartbeat srvB – inak by srvB falošne zastaral."""
    hub, fleet, _pf, _tok = _dash(time.time, bookmakers=("BookA",))
    dev = DevSource()
    dev.publish("BookA", "pre", [_fx("e1", [_x12(2.0, 3.0, 4.0)], time.time())])
    assert fleet.receive("srvB", _env(batches=[_batch(dev, "BookA", "pre")]))[1]["results"][0]["status"] == "applied"
    hub.lane("BookA").history.pending_max = 0          # zapisovač „nestíha“: dávka s obsahom by čakala
    cur = hub.lane("BookA").store.cursor("BookA", "srvB/main/pre")
    t = time.perf_counter()
    out = fleet.receive("srvB", _env(batches=[_batch(dev, "BookA", "pre", cur)]))[1]
    assert out["results"][0]["status"] == "applied" and time.perf_counter() - t < 1.0


def test_lane_capacity_released_after_forget() -> None:
    """Strop dráh platí na AKTÍVNE stávkovky: zabudnutý prúd miesto uvoľní (história ostane čitateľná)
    a znovu prijatá dráha začína snímkou, nie starým kurzorom."""
    clock = _Clock()
    hub, fleet, _pf, _tok = _dash(clock, bookmakers=("BookA", "BookB", "BookC"))
    devs = {bk: DevSource(clock) for bk in ("BookA", "BookB", "BookC")}
    publishers = {"BookA": "srvA", "BookB": "srvB", "BookC": "srvA"}

    def send(bk, cursor=None):
        code, out = fleet.receive(publishers[bk], _env(batches=[_batch(devs[bk], bk, "pre", cursor)]))
        assert code == 200, out
        return out

    def want_cursor(bk):
        batch = _batch(devs[bk], bk, "pre")
        return {"bookmaker": bk, "source": "pre", "epoch": batch["epoch"], "seq": batch["seq"], "resync": False}

    for bk, dev in devs.items():
        dev.publish(bk, "pre", [_fx("e1", [_x12(2.0, 3.0, 4.0)], clock(), complete=False)])
    fleet.max_lanes = 2                 # `--max-books 2`
    assert [send(bk)["results"][0]["status"] for bk in ("BookA", "BookB")] == ["applied", "applied"]
    full = send("BookC")["results"][0]
    assert full["status"] == "rejected" and full["permanent"] and "2 aktívnych" in full["detail"], full
    # prúdy zmlčia: údržba ich zabudne (store aj tracker), dráhy s históriou ostávajú
    clock.t += FORGET_STREAM_SEC + STALE_SEC + 1
    fleet.maintain()
    assert hub.sources() == [] and len(hub.lanes()) == 2
    assert hub.feed("BookA", None, 10)
    # miesto sa uvoľnilo: nová stávkovka prejde; vrátený starý kurzor neplatí -> gap, potom snímka
    assert send("BookC")["results"][0]["status"] == "applied"
    previous = want_cursor("BookA")
    back = send("BookA", (previous["epoch"], previous["seq"]))
    assert back["results"][0]["status"] == "gap" and back["results"][0]["resync"], back
    assert {c["bookmaker"]: c for c in back["cursors"]}["BookA"] == {
        **want_cursor("BookA"), "epoch": None, "seq": None, "resync": True}
    assert {c["bookmaker"]: c for c in send("BookA")["cursors"]}["BookA"] == want_cursor("BookA")


def test_forgotten_push_snapshot_cannot_repopulate_lane() -> None:
    """Čitateľ dokončí starú snímku aj po návrate rovnakého mena prúdu a ID zápasu."""
    class MarketName(str):
        pass  # Market nemá weakref slot.

    book, stream = "BookA", "srvA/main/pre"
    clock = _Clock()
    hub, fleet, _, _ = _dash(clock)

    def publish(price):
        dev = DevSource(clock)
        dev.publish(book, "pre", [_fx(fid, [_x12(price, 3.0, 4.0)], clock(), live=live)
                                  for fid, live in (("p", False), ("l", True))])
        batch = _batch(dev, book, "pre")
        name = MarketName("Winner")
        batch["fixtures"][0]["markets"][0]["name"] = name
        assert fleet.receive("srvA", _env(batches=[batch]))[1]["results"][0]["status"] == APPLIED
        return weakref.ref(name)

    def check(snap, price):
        for fid, live in (("p", False), ("l", True)):
            (_, sid, fx), = snap.candidates("soccer", live, START, (), ((book, fid),))
            assert (sid, fx.id) == (stream, fid)
            assert hub.resolved(book)[fid].fixture is fx
            (ev,), report = hub.export(book, live, snap.now)
            q = ev.markets["h2h"]["home"][0]
            assert (report.quotes, q.ref, q.trace, q.price, q.updated, q.expires) == (
                3, fid, stream + "|1x2|1x2-1", price, snap.now, snap.now + 10)

    market = publish(2.0)
    lane = hub.lane(book)
    with hub.snapshot() as old:
        check(old, 2.0)
    assert market() is not None and lane.memo and lane.static[True] and lane.static[False]
    clock.t += FORGET_STREAM_SEC
    fleet.maintain()
    assert stream in lane.last_at and stream in lane._ident_cache
    clock.t += 1
    fleet.maintain()
    assert not lane.memo and not lane.static and not lane._ident_cache and not lane.last_at
    assert not hub.sources() and hub.feed(book, None, 10)
    with hub.snapshot(reuse=old):
        check(old, 2.0)
    assert not lane.memo and not lane.static and not lane._ident_cache
    publish(2.75)
    with hub.snapshot() as fresh:
        check(fresh, 2.75)
    with hub.snapshot(reuse=old):
        check(old, 2.0)
    del old
    gc.collect()
    assert market() is None, "dobiehajúci čitateľ ponechal v dráhe vyradený trh"
    with hub.snapshot() as latest:
        check(latest, 2.75)


def test_forget_during_direct_export() -> None:
    """Aj pri čítaní bez Snapshot môže medzi načítaním prúdov a exportom prebehnúť údržba."""
    clock = _Clock()
    hub, fleet, _, _ = _dash(clock)
    dev = DevSource(clock)
    dev.publish("BookA", "pre", [_fx("a", [_x12(2.0, 3.0, 4.0)], clock())])
    assert fleet.receive("srvA", _env(batches=[_batch(dev, "BookA", "pre")]))[1]["results"][0]["status"] == APPLIED
    read = hub.streams

    def late_read(*args):
        streams = read(*args)
        clock.t += FORGET_STREAM_SEC + 1
        fleet.maintain()
        return streams

    with patch.object(hub, "streams", late_read):
        (ev,), _ = hub.export("BookA", False, clock())
        assert ev.markets["h2h"]["home"][0].price == 2.0
    lane = hub.lane("BookA")
    assert not lane.memo and not lane.static


def test_backpressure_does_not_block_other_bookmaker() -> None:
    """Spätný tlak histórie jednej stávkovky (pomalý zápis) nesmie zdržať dávku inej v tej istej obálke:
    inak jej heartbeat čaká v rade a vyjde ako zastaraný. Poradie v rámci prúdu ostáva."""
    clock = _Clock()
    hub, fleet, _pf, _tok = _dash(clock, bookmakers=("BookA", "BookB"))
    da, db = DevSource(clock), DevSource(clock)
    da.publish("BookA", "pre", [_fx("e1", [_x12(2.0, 3.0, 4.0)], clock(), complete=False)])
    db.publish("BookB", "pre", [_fx("e2", [_x12(2.0, 3.0, 4.0)], clock(), complete=False)])
    assert fleet.receive("srvA", _env(batches=[_batch(da, "BookA", "pre"), _batch(db, "BookB", "pre")]))[0] == 200
    cur = {bk: hub.lane(bk).store.cursor(bk, "srvA/main/pre") for bk in ("BookA", "BookB")}
    blocked, release = threading.Event(), threading.Event()
    orig_room = hub.lane("BookA").history.room

    def slow_room(timeout=30.0):
        blocked.set()
        release.wait(5)                     # kým test nepustí, A „čaká na zápis histórie“
        return True

    hub.lane("BookA").history.room = slow_room
    clock.t += 1
    da.publish("BookA", "pre", [_fx("e1", [_x12(2.1, 3.0, 4.0)], clock(), complete=False)])
    db.publish("BookB", "pre", [_fx("e2", [_x12(2.1, 3.0, 4.0)], clock(), complete=False)])
    env = _env(batches=[_batch(da, "BookA", "pre", cur["BookA"]), _batch(db, "BookB", "pre", cur["BookB"])])
    reply: dict = {}
    runner = threading.Thread(target=lambda: reply.update(out=fleet.receive("srvA", env)))
    try:
        runner.start()
        assert blocked.wait(2.0), "A nečaká v spätnom tlaku histórie"
        want = (cur["BookB"][0], cur["BookB"][1] + 1)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and hub.lane("BookB").store.cursor("BookB", "srvA/main/pre") != want:
            time.sleep(0.01)
        assert hub.lane("BookB").store.cursor("BookB", "srvA/main/pre") == want, "B čaká za A"
    finally:
        release.set()
        runner.join(5)
        hub.lane("BookA").history.room = orig_room
    code, out = reply["out"]
    assert code == 200 and [r["status"] for r in out["results"]] == ["applied", "applied"], out
    assert hub.lane("BookA").store.cursor("BookA", "srvA/main/pre") == (cur["BookA"][0], cur["BookA"][1] + 1)


def test_push_queue_time_is_not_clock_skew() -> None:
    """Čakanie obálky vo fronte (spätný tlak histórie, iné inštancie) nie je rozídenie hodín producenta a nesmie
    dávke predĺžiť platnosť: rozhoduje čas prijatia, nie čas zápisu. Skutočný rozdiel hodín sa hlási ďalej."""
    clock = _Clock()
    hub, fleet, _pf, _tok = _dash(clock, bookmakers=("BookA",))
    dev = DevSource(clock)
    dev.publish("BookA", "pre", [_fx("e1", [_x12(2.0, 3.0, 4.0)], clock(), complete=False)])
    orig_push = hub.push

    def slow_push(bk, stream, data, size=0, **kw):
        clock.t += 10.0                     # obálka čakala vo fronte pred zápisom
        return orig_push(bk, stream, data, size, **kw)

    hub.push = slow_push
    batch = _batch(dev, "BookA", "pre")
    batch["health"] = {**batch["health"], "ttl": 3.0}
    batch["at"] = clock()
    try:
        code, out = fleet.receive("srvA", _env(batches=[batch]))
    finally:
        hub.push = orig_push
    assert code == 200 and out["results"][0]["status"] == "applied", out
    clock.t += 0.5
    view = hub.lane("BookA").store.sources("BookA")[0]
    assert not any(r.startswith("clock_skew") for r in view.reasons), view.reasons
    # čakanie vo fronte nesmie posunúť platnosť: deadline = čas dávky + ttl, nikdy čas zápisu + ttl
    assert view.deadline is not None and view.deadline <= batch["at"] + 3.0, (view.deadline, batch["at"])
    assert not view.usable, view.reasons
    # skutočný rozdiel hodín producenta sa hlási naďalej (kontrola sa neoslabila)
    late = _batch(dev, "BookA", "pre")
    late["at"] = clock() - 10.0
    assert fleet.receive("srvA", _env(batches=[late]))[0] == 200
    assert "clock_skew: +10.0s" in hub.lane("BookA").store.sources("BookA")[0].reasons


def test_envelope_validation() -> None:
    clock = _Clock()
    _hub, fleet, _pf, _tok = _dash(clock)
    assert fleet.receive("srvA", {"protocol": "x"})[1]["error"] == "unsupported_protocol"
    assert fleet.receive("srvA", _env(run="bad run"))[1]["error"] == "invalid_envelope"
    assert fleet.receive("srvA", _env(batches=[{}] * 513))[1]["error"] == "invalid_envelope"
    assert fleet.receive("srvA", _env(problems=["x" * 301]))[0] == 400
    assert fleet.receive("srvA", _env(server="srvB"))[0] == 403          # cudzie meno servera


def test_families_fail_closed() -> None:
    clock = _Clock()
    hub, fleet, pf, _tok = _dash(clock, families={"BookA": "BookA", "TipsportCZ": "Iná"},
                                 bookmakers=("BookA", "BookB", "TipsportCZ"))
    dev = DevSource(clock)
    for bk in ("BookA", "BookB", "TipsportCZ"):
        dev.publish(bk, "pre", [_fx(bk, [_x12(2.0, 3.0, 4.0)], clock())])
    fleet.receive("srvA", _env(batches=[_batch(dev, bk, "pre") for bk in ("BookA", "BookB", "TipsportCZ")],
                               families={"BookB": "BookA"}))
    assert hub.family("BookA")["family"] == "BookA"
    # producentom deklarovaná rodina je neoverená: zobrazí sa, arbitráž ju nepoužije
    fb = hub.family("BookB")
    assert fb["family"] is None and fb["problem"] == "unknown" and fb["declared"] == {"srvA/main": "BookA"}
    # rozpor autoritatívnych zdrojov (register vs. --family) = vyradenie, nie výber jednej strany
    ft = hub.family("TipsportCZ")
    assert ft["problem"] == "conflict" and ft["claims"] == {"registry": "Tipsport", "cli": "Iná"}
    fams, excluded = hub.arb_books()
    assert fams == {"BookA": ["BookA"]}
    assert {e["bookmaker"]: e["reason"] for e in excluded} == {"BookB": "family_unknown",
                                                               "TipsportCZ": "family_conflict"}
    assert not ArbSearch(hub, clock=clock).eligibility()["ok"]
    pf.set_family("BookB", "BookB")                      # autoritatívne zo súboru producentov
    assert hub.family("BookB")["family"] == "BookB" and hub.family("BookB")["declared_mismatch"] == ["srvA/main"]
    assert ArbSearch(hub, clock=clock).eligibility()["ok"]


def test_coverage_scope() -> None:
    def view(cov, n=2, usable=True):
        return SimpleNamespace(coverage=cov, fixtures=[None] * n, usable=usable)
    assert coverage_scope(view(None))["state"] == "unknown"
    assert coverage_scope(view(Coverage({"fixtures": 2}, {}, None)))["state"] == "unknown"
    assert coverage_scope(view(Coverage({"fixtures": 3}, {}, True)))["state"] == "incomplete"
    assert coverage_scope(view(Coverage({"fixtures": 2}, {"sports": 1}, True)))["state"] == "incomplete"
    assert coverage_scope(view(Coverage({}, {}, True)))["state"] == "unverified"
    assert coverage_scope(view(Coverage({"fixtures": 2}, {}, True), usable=False))["state"] == "unverified"
    assert coverage_scope(view(Coverage({"fixtures": 2}, {}, True)))["state"] == "matches_declared"


def test_producers_file() -> None:
    d = _tmpdir()
    path = os.path.join(d, "p.json")
    pf = ProducersFile(path)
    tok = pf.add("srvA", ["BookA"], 3)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600 and tok not in open(path).read()
    assert pf.auth(tok) == "srvA" and pf.auth("x" * 43) is None and pf.auth("") is None
    assert pf.allowed("srvA", "BookA") and not pf.allowed("srvA", "BookB") and pf.priority("srvA") == 3
    new = pf.rotate("srvA")
    assert pf.auth(tok) is None and pf.auth(new) == "srvA"
    # iný proces (CLI) zmení súbor -> dashboard ho načíta bez reštartu; poškodený súbor ponechá posledný platný
    other = ProducersFile(path)
    other.update("srvA", ["*"])
    os.utime(path, (time.time() + 5, time.time() + 5))
    assert pf.allowed("srvA", "BookZ")
    with open(path, "w") as f:
        f.write("{")
    os.utime(path, (time.time() + 10, time.time() + 10))
    assert pf.auth(new) == "srvA" and pf.error
    pf2 = ProducersFile(os.path.join(d, "q.json"))
    pf2.add("srvB", ["BookA"])
    pf2.remove("srvB")
    assert pf2.producers() == {}


def test_ingest_http() -> None:
    clock = time.time
    hub, fleet, _pf, tok = _dash(clock)
    srv = make_ingest_server(fleet, port=0, max_body=200_000)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]

    def call(method, path, body=b"", **headers):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request(method, path, body=body, headers=headers)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, (json.loads(data) if data else None), r

    auth = {"Authorization": f"Bearer {tok['srvA']}"}
    js = {**auth, "Content-Type": "application/json"}
    try:
        assert call("GET", "/ingest/v1/hello")[0] == 401
        code, hello, _ = call("GET", "/ingest/v1/hello", **auth)
        assert code == 200 and hello["server"] == "srvA" and hello["protocol"] == "surebet-ingest/1"
        assert call("POST", "/ingest/v1/batches", b"{}", Authorization="Bearer zly")[0] == 401
        assert call("POST", "/ingest/v1/batches", b"{}", **auth)[0] == 415
        assert call("POST", "/ingest/v1/batches", b"{", **js)[1]["error"] == "invalid_json"
        # Na hranici server prečíta celé telo. Nad limitom odmieta už hlavičku:
        # súbežné odosielanie tela by pretekalo so zatvorením spojenia po 413.
        code, out, _ = call("POST", "/ingest/v1/batches", b"x" * 200_000, **js)
        assert code == 400 and out["error"] == "invalid_json"
        code, out, r = call("POST", "/ingest/v1/batches", **js, **{"Content-Length": "200001"})
        assert code == 413 and out["error"] == "too_large" and r.getheader("Connection") == "close"
        bomb = gzip.compress(b" " * 5_000_000)                     # malé telo, obrovské po rozbalení
        assert call("POST", "/ingest/v1/batches", bomb, **js, **{"Content-Encoding": "gzip"})[0] == 413
        assert call("GET", "/nic", **auth)[0] == 404
        dev = DevSource()
        dev.publish("BookA", "pre", [_fx("e1", [_x12(2.0, 3.0, 4.0)], time.time())])
        body = gzip.compress(json.dumps(_env(batches=[_batch(dev, "BookA", "pre")])).encode())
        code, out, _ = call("POST", "/ingest/v1/batches", body, **js, **{"Content-Encoding": "gzip"})
        assert code == 200 and out["results"][0]["status"] == "applied"
        assert [s.available for s in hub.streams("BookA")] == [True]
        code, out, r = call("POST", "/ingest/v1/batches", json.dumps(_env(run="iny")).encode(), **js)
        assert code == 409 and r.getheader("Retry-After")
    finally:
        srv.shutdown()
        srv.server_close()
    full = make_ingest_server(fleet, port=0, max_conn=0)     # žiadny voľný slot -> 503 + Retry-After
    threading.Thread(target=full.serve_forever, daemon=True).start()
    port = full.server_address[1]
    try:
        code, out, r = call("POST", "/ingest/v1/batches", b"{}", **js)
        assert code == 503 and r.getheader("Retry-After") == "1"
    finally:
        full.shutdown()
        full.server_close()
    try:
        make_ingest_server(fleet, host="0.0.0.0", port=0)
        raise AssertionError("príjem mimo loopbacku bez TLS musí zlyhať")
    except SystemExit:
        pass


def run() -> None:
    try:
        test_resolve_union_and_precedence()
        test_export_reuses_market_meaning_only_within_one_export()
        test_export_distinguishes_settlement_and_keeps_rejections_per_fixture()
        test_export_market_key_limit_still_classifies_overflow()
        test_export_unhashable_meaning_preserves_later_reuse()
        test_export_rechecks_unsupported_meanings_and_bypasses_cache_in_play()
        test_export_distinguishes_scope_unit_and_way()
        test_export_reuses_interval_key_but_distinguishes_combo_parts()
        test_export_indexed_price_and_structural_deltas()
        test_resolve_conflicts()
        test_fleet_union_availability_and_recovery()
        test_quality_window_after_silent_producer()
        test_lane_capacity_released_after_forget()
        test_forgotten_push_snapshot_cannot_repopulate_lane()
        test_forget_during_direct_export()
        test_backpressure_does_not_block_other_bookmaker()
        test_push_queue_time_is_not_clock_skew()
        test_heartbeat_skips_history_backpressure()
        test_envelope_validation()
        test_families_fail_closed()
        test_coverage_scope()
        test_producers_file()
        test_ingest_http()
    finally:
        for hub in _HUBS:
            hub.close()
        for d in _TMP:
            shutil.rmtree(d, ignore_errors=True)
    print("inspector ingest: OK")


if __name__ == "__main__":
    run()
