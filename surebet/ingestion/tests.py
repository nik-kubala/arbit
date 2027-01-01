"""Offline testy spoločnej ingestion vrstvy: kontrakt, store (kontinuita), bridge (dôvody vyradenia),
prenos medzi procesmi a správnosť arbitráže nad dátami z adaptérov (aj falošné príležitosti).

Spustenie: python -m surebet.ingestion.tests
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import types
from dataclasses import replace
from pathlib import Path

import requests
from requests.structures import CaseInsensitiveDict

from ..arbitrage import find_surebets
from ..matcher import merge_sources
from . import bridge, coverage, runtime, wire
from .adapter import Adapter, BatchBuilder, BookmakerInfo, Item, Same, market_times
from .contract import (BTTS, CLOSED, DELTA, DOUBLE_CHANCE, DRAW_NO_BET, HANDICAP, MARGIN, NOT_APPLICABLE, ODD_EVEN,
                       OPEN, OVERTIME, RANGE,
                       REGULATION, SCHEMA, SNAPSHOT, SUSPENDED, TOTALS, WINNER, Batch, ContractError, Coverage,
                       Fixture, Health, Market, Selection, Semantics, bad_markets, batch_problems, compatible,
                       fixture_problems, from_json, iter_json, market_problems, to_json)
from ..identity import SquadClass
from .semantics import engine_market
from .store import APPLIED, DUPLICATE, GAP, REJECTED, OddsStore

OK = Health(True, "ok", (), 30.0)
W3 = Semantics(WINNER, 3)
W2 = Semantics(WINNER, 2, scope=NOT_APPLICABLE)
vectors = wire.vectors       # voliteľné kódovanie trhov patrí k drôtu; testy ho volajú priamo


class Clock:
    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t


def sel(sid: str, price, role=None, status=OPEN) -> Selection:
    return Selection(sid, sid, price, status, role)


def winner3(mid: str, home, draw, away, sem: Semantics = W3, **kw) -> Market:
    return Market(mid, "Výsledok zápasu", (sel(mid + "-1", home, "home"), sel(mid + "-x", draw, "draw"),
                                           sel(mid + "-2", away, "away")), semantics=sem, **kw)


def two(mid: str, sem: Semantics, a, b, **kw) -> Market:
    ra, rb = sem.roles()
    return Market(mid, mid, (sel(mid + "-a", a, ra), sel(mid + "-b", b, rb)), semantics=sem, **kw)


def fix(fid: str, markets, at: float, home="Slovan Bratislava", away="Spartak Trnava", sport="soccer", **kw) -> Fixture:
    base = dict(id=fid, name=f"{home} - {away}", sport_raw=sport, confirmed_at=at, max_age=60.0,
                markets=tuple(markets), sport=sport, competition="Liga", home=home, away=away, start=at + 3600)
    base.update(kw)
    return Fixture(**base)


def snap(fixtures, at: float, seq: int = 1, book="BookA", source="prematch", epoch="e1", health=OK, **kw) -> Batch:
    return Batch(book, source, epoch, seq, SNAPSHOT, at, health, fixtures=tuple(fixtures), **kw)


def delta(at: float, seq: int, after: int, fixtures=(), book="BookA", source="prematch", epoch="e1", health=OK,
          **kw) -> Batch:
    return Batch(book, source, epoch, seq, DELTA, at, health, after=after, fixtures=tuple(fixtures), **kw)


class FakeAdapter(Adapter):
    """Adaptér nad pamäťou testu: stav = slovník zápasov, dávky stavia skutočný BatchBuilder."""

    def __init__(self, bookmaker: str, clock, source: str = "prematch", family: str | None = None):
        self.info = BookmakerInfo(bookmaker.lower(), bookmaker, family or bookmaker, "https://example.invalid")
        self.state: dict[str, Fixture] = {}
        self.health, self.coverage = OK, None
        self.builder = BatchBuilder(bookmaker, source, clock)
        self.resyncs = self.refreshes = 0
        self.lose_next = self.fail = False
        self.fresh: dict[str, Fixture | None] = {}
        self.boosted: list[str] = []

    def put(self, *fixtures: Fixture) -> None:
        self.state.update({f.id: f for f in fixtures})

    def collect(self):
        if self.fail:
            raise RuntimeError("zdroj spadol")
        b = self.builder.build([Item.of(f) for f in self.state.values()], self.health, self.coverage)
        if self.lose_next:
            self.lose_next = False
            return []
        return [b]

    def resync(self, source: str) -> None:
        self.resyncs += 1
        self.builder.reset()

    def refresh(self, fixture_id: str) -> bool:
        self.refreshes += 1
        if fixture_id not in self.fresh:
            return False
        fx = self.fresh[fixture_id]
        if fx is None:
            self.state.pop(fixture_id, None)
        else:
            self.state[fixture_id] = fx
        return True

    def boost(self, fixture_ids) -> None:
        self.boosted += list(fixture_ids)


class NativeFakeAdapter(FakeAdapter):
    """Detail zdroja s časmi výberov dodáva test. Doklad aj zápis overuje skutočný Runner."""

    def __init__(self, info: BookmakerInfo, clock):
        assert info.collector_mode == "native"
        super().__init__(info.bookmaker, clock)
        self.info = info
        self.receipts = True

    def refresh(self, fixture_id, *, capture, **kwargs):
        ok = super().refresh(fixture_id)
        if ok and self.receipts and (fx := self.fresh[fixture_id]) is not None:
            capture(fx, fx.confirmed_at)
        return ok


def native_producer(info: BookmakerInfo, store: OddsStore, fx: Fixture) -> runtime.Runner:
    adapter = NativeFakeAdapter(info, store.now)
    adapter.health = Health(True, "ok", (), 60.0)
    adapter.put(fx)
    runner = runtime.Runner(adapter, store)
    runner.pump()
    return runner


def scan(now: float, *adapters: FakeAdapter, live: bool = False, store: OddsStore | None = None):
    """Celá cesta ako v scanneri: adaptér -> store -> bridge -> matcher -> arbitráž."""
    store = store or OddsStore(clock=lambda: now)
    sources, reports = [], {}
    for a in adapters:
        r = runtime.Runner(a, store)
        sources.append(runtime.IngestProvider(r, live, clock=lambda: now).fetch())
        reports[a.info.bookmaker] = r.reports[live]
    return find_surebets(merge_sources(sources), min_profit=0.5), sources, reports


# ---------------------------------------------------------------------------------------------- kontrakt
def test_contract_validation() -> None:
    assert market_problems(winner3("m", 2.1, 3.4, 3.6)) == []
    # roly musia patriť významu trhu a byť jedinečné; podmnožina je v poriadku (výber zmizol z ponuky)
    assert market_problems(Market("m", "x", (sel("a", 2.0, "home"),), semantics=W3)) == []
    assert market_problems(Market("m", "x", (sel("a", 2.0, "over"),), semantics=W3))
    assert market_problems(Market("m", "x", (sel("a", 2.0, "home"), sel("b", 2.0, "home")), semantics=W3))
    assert market_problems(Market("m", "x", (sel("a", 2.0, "home"),)))                 # rola bez významu
    assert market_problems(Market("m", "x", (sel("a", 2.0), sel("a", 3.0))))           # duplicitné ID výberu
    assert market_problems(Market("m", "x", (sel("a", 1.0),)))                         # cena 1.0 nie je kurz
    assert market_problems(Market("m", "x", (sel("a", float("nan")),)))
    assert market_problems(Market("m", "x", (sel("a", None),))) == []                  # bez ceny = neponúkané
    assert market_problems(Market("m", "x", (sel("a", 2.0, status="open?"),)))
    # význam: čiara len pri totals/handicape, neznáma rodina/rozsah/perióda sa odmietne
    assert Semantics(TOTALS, 2, unit="goals", line=2.5).problems() == []
    assert Semantics(TOTALS, 2, unit="goals").problems()
    assert Semantics(WINNER, 3, line=1.5).problems()
    assert Semantics(WINNER, 4).problems() and Semantics("winnerish", 2).problems()
    assert Semantics(WINNER, 3, period="1. polčas").problems() and Semantics(WINNER, 3, scope="ot?").problems()
    assert Semantics(WINNER, 3, period="half1").problems() == []
    f = fix("f1", [winner3("m", 2.1, 3.4, 3.6), winner3("m", 2.0, 3.0, 4.0)], 1000.0)
    assert fixture_problems(f) == [] and list(bad_markets(f)) == ["m"]
    assert fixture_problems(replace(f, confirmed_at=0.0)) and fixture_problems(replace(f, max_age=0.0))
    assert fixture_problems(replace(f, status="live"))
    # obálka dávky
    assert batch_problems(snap([f], 1000.0)) == []
    assert batch_problems(snap([f], 1000.0, removed=("x",)))
    assert batch_problems(delta(1000.0, 2, None)) and batch_problems(delta(1000.0, 2, 3))
    assert batch_problems(delta(1000.0, 2, 2, [f]))            # heartbeat nesmie niesť zmeny
    assert batch_problems(delta(1000.0, 2, 2)) == []
    assert batch_problems(replace(snap([f], 1000.0), schema="surebet-odds/2"))


def test_contract_json() -> None:
    sem = Semantics(TOTALS, 2, scope=OVERTIME, unit="goals", line=5.5)
    f = fix("f1", [winner3("m1", 2.1, 3.4, 3.6, type_id="t1", confirmed_at=990.0, max_age=30.0),
                   two("m2", sem, 1.9, 1.9, status=SUSPENDED),
                   Market("m3", "Presný výsledok", (sel("a", 7.5), sel("b", None, status=SUSPENDED)),
                          type_id="t9", note="neoverený typ", extra={"group": "cs"})],
            1000.0, sport="icehockey", live=True, score="1-0", clock="2. tretina", url="https://x/y",
            declared_markets=40, complete=False, competition_id="c1", extra={"sr": "sr:1"},
            refs={"sportradar": "72909460"}, squad=SquadClass("women", "u19"))
    b = delta(1001.0, 5, 4, [f], removed=("gone",), confirmed=(("f2", 1000.5),),
              coverage=Coverage({"fixtures": 10}, {"fixtures": 2}, False, ("FORTUNA_SPORTS=icehockey",)))
    wire_form = json.loads(json.dumps(to_json(b)))
    assert from_json(wire_form) == b
    # dopredná kompatibilita: neznáme polia novšej minor verzie sa ignorujú, iný major sa nečíta
    wire_form["future"] = 1
    wire_form["fixtures"][0]["future"] = {"x": 1}
    wire_form["fixtures"][0]["markets"][0]["selections"][0]["future"] = 1
    assert from_json(wire_form) == b
    assert compatible(SCHEMA) and not compatible("surebet-odds/2") and not compatible("other/1")
    assert batch_problems(from_json({**wire_form, "kind": "patch"}))      # obsah obálky posudzuje store
    for bad in ({**wire_form, "schema": "surebet-odds/2"}, {k: v for k, v in wire_form.items() if k != "seq"},
                [], {**wire_form, "fixtures": {}}):
        try:
            from_json(bad)
        except ContractError:
            continue
        raise AssertionError(f"neplatná dávka prešla: {str(bad)[:80]}")


def test_contract_identity_fields() -> None:
    """WP2.0: refs (menný priestor -> ID tretej strany) a squad (trieda účastníka) sú
    voliteľné polia zápasu; dávka bez nich sa číta s defaultmi (kompatibilita oboma smermi)."""
    m = [winner3("m1", 2.1, 3.4, 3.6, type_id="t1", confirmed_at=990.0, max_age=30.0)]
    new = fix("f1", m, 1000.0, competition_id="c1", refs={"sportradar": "72909460"},
              squad=SquadClass("women"))
    b = snap([new], 1000.0)
    wire_form = json.loads(json.dumps(to_json(b)))
    assert from_json(wire_form) == b                    # dopredu a späť bez straty
    assert wire_form["fixtures"][0]["refs"] == {"sportradar": "72909460"}
    assert wire_form["fixtures"][0]["squad"] == {"gender": "women", "age": "unknown", "reserve": "unknown"}
    # starý adaptér: dávka bez nových polí -> Fixture s defaultmi {} / None
    old_wire = dict(wire_form)
    old_wire["fixtures"] = [{k: v for k, v in wire_form["fixtures"][0].items() if k not in ("refs", "squad")}]
    restored = from_json(old_wire)
    assert restored.fixtures[0].refs == {} and restored.fixtures[0].squad is None
    assert restored.fixtures[0].markets == new.markets
    # dávka, ktorá polia nikdy nemala: round-trip zostáva identický
    legacy = fix("f1", m, 1000.0, competition_id="c1")
    # odpad na drôte: refs/squad v nekompatibilnom tvare odmietne kontrakt (ContractError),
    # nie AttributeError – chyba adaptéra sa nesmie tváriť ako naše padnutie
    for bad in ({"fixtures": [{**wire_form["fixtures"][0], "refs": "x"}]},
                {"fixtures": [{**wire_form["fixtures"][0], "squad": 7}]}):
        full = {k: v for k, v in wire_form.items() if k != "fixtures"}
        full["fixtures"] = bad["fixtures"]
        try:
            from_json(full)
        except ContractError:
            continue
        raise AssertionError("surové refs/squad prešlo kontraktom")

def test_wire_does_not_invent_anchor_for_json_null():
    from .. import matcher
    from ..match_store import EvidenceSnapshot
    evidence = EvidenceSnapshot(1000., True, (), frozenset())
    for missing in (None, True, [], {}):
        sources = []
        for book, source in (("FortunaSK", "browser-prematch"), ("Tipos", "prematch")):
            fx = fix("1", [winner3("m", 2.5, 3.4, 3.5)], 1000.)
            raw = to_json(snap([fx], 1000., book=book, source=source))
            raw["fixtures"][0]["refs"] = {"sportradar": missing}
            store = OddsStore(Clock(1000.))
            assert store.apply(from_json(raw)).status == APPLIED
            events = bridge.export(store, book, False, 1000.)[0]
            assert events and events[0].markets  # chybná kotva nezahodí surovú ponuku
            sources.append(events)
        assert not any(len(g.members) > 1 for g in matcher.resolve_verified(sources, evidence=evidence).confirmed)
    for invalid in ({"competition_id": {}}, {"refs": {"sportradar": []}}, {"refs": []}, {"refs": None},
                    {"participant_ids": [[], 5]}):
        fx = fix("bad", [winner3("m", 2.5, 3.4, 3.5)], 1000., **invalid)
        for item in (fx, from_json(to_json(snap([fx], 1000.))).fixtures[0]):
            assert item.markets and item.identity_conflict
            assert matcher.resolve_verified([[bridge.native_event(item, "Tipos", "prematch")]],
                                            evidence=evidence).confirmed[0].identity_proof is None


def test_fortuna_native_participant_roles_survive_wire():
    from ..bookmakers.fortuna.tests import listed_fixture, contract_fixture
    native = listed_fixture("ufo:mtch:1xo-01h")
    fx = contract_fixture(native.id, [], 1000., fixture=native)
    carried, = from_json(to_json(snap([fx], 1000.))).fixtures
    header = bridge.native_event(carried, "FortunaSK", "prematch")
    assert (header.home, header.away) == ("Třinec", "Liberec")
    assert header.participant_ids == ("ufo:team:0w-00dg", "ufo:team:0w-00dp")
    partial = replace(native, participants=tuple(replace(p, id=None) if p.type == "AWAY" else p
                                                for p in native.participants))
    assert contract_fixture(native.id, [], 1000., fixture=partial).participant_ids == ("ufo:team:0w-00dg", None)


def test_semantics_keys() -> None:
    goals = dict(unit="goals", line=5.5)
    cases = [
        ("soccer", W3, "h2h"), ("soccer", Semantics(WINNER, 3, period="half1"), "1h_h2h"),
        ("soccer", Semantics(DOUBLE_CHANCE, 3), "dc"), ("soccer", Semantics(DRAW_NO_BET, 2), "dnb"),
        ("soccer", Semantics(BTTS, 2), "btts"),
        ("soccer", Semantics(TOTALS, 2, unit="goals", line=2.5), "totals_2.5"),
        ("soccer", Semantics(TOTALS, 2, unit="goals", line=1.5, side="home"), "home_totals_1.5"),
        ("soccer", Semantics(TOTALS, 2, period="half1", unit="goals", line=0.5), "1h_totals_0.5"),
        ("soccer", Semantics(HANDICAP, 2, unit="goals", line=-1.5), "ah_-1.5"),
        ("icehockey", W3, "h2h_regtime"), ("icehockey", Semantics(WINNER, 2, scope=OVERTIME), "h2h"),
        ("icehockey", Semantics(TOTALS, 2, scope=OVERTIME, **goals), "totals_5.5"),
        ("icehockey", Semantics(TOTALS, 2, scope=REGULATION, **goals), "rt_totals_5.5"),
        ("icehockey", Semantics(HANDICAP, 2, scope=REGULATION, unit="goals", line=1.5), "rt_ah_+1.5"),
        ("basketball", W3, "h2h_regtime"), ("basketball", Semantics(WINNER, 2, scope=OVERTIME), "h2h"),
        ("tennis", W2, "h2h"), ("tennis", Semantics(WINNER, 2, period="set1", scope=NOT_APPLICABLE), "set1_h2h"),
        ("volleyball", Semantics(TOTALS, 2, scope=NOT_APPLICABLE, unit="sets", line=3.5), "sets_totals_3.5"),
        ("volleyball", Semantics(TOTALS, 2, scope=NOT_APPLICABLE, unit="points", line=181.5), "pts_totals_181.5"),
        # všeobecné kľúče: každé pole významu je v kľúči (úsek, rozsah, jednotka, tím, čiara)
        ("soccer", Semantics(TOTALS, 2, unit="goals", line=2.0), "totals_2.0"),             # celá čiara (push)
        ("soccer", Semantics(TOTALS, 2, unit="goals", line=2.25), "totals_2.25"),           # ázijská štvrťčiara
        ("soccer", Semantics(TOTALS, 2, unit="goals", line=12.5), "totals_12.5"),
        ("soccer", Semantics(TOTALS, 2, period="half2", unit="goals", line=0.5), "2h_totals_0.5"),
        ("soccer", Semantics(TOTALS, 2, period="half1", unit="goals", line=0.5, side="away"), "away_1h_totals_0.5"),
        ("soccer", Semantics(HANDICAP, 3, unit="goals", line=-1.0), "eh_-1.0"),             # európsky 1X2 handicap
        ("soccer", Semantics(WINNER, 3, period="half2"), "2h_h2h"),
        ("icehockey", Semantics(TOTALS, 2, period="period1", unit="goals", line=1.5), "p1_totals_1.5"),
        ("icehockey", Semantics(WINNER, 3, period="period2"), "p2_h2h"),
        ("icehockey", Semantics(TOTALS, 2, scope=OVERTIME, unit="goals", line=2.5, side="home"), "home_totals_2.5"),
        ("icehockey", Semantics(TOTALS, 2, unit="goals", line=2.5, side="home"), "home_rt_totals_2.5"),
        ("icehockey", Semantics(HANDICAP, 3, unit="goals", line=1.0), "rt_eh_+1.0"),
        ("basketball", Semantics(TOTALS, 2, scope=OVERTIME, unit="points", line=180.5), "pts_totals_180.5"),
        ("basketball", Semantics(HANDICAP, 2, period="quarter3", unit="points", line=-2.5), "q3_pts_ah_-2.5"),
        ("basketball", Semantics(WINNER, 3, period="half1"), "1h_h2h"),
        ("handball", Semantics(TOTALS, 2, period="half1", unit="goals", line=28.5), "1h_totals_28.5"),
        ("tennis", Semantics(TOTALS, 2, scope=NOT_APPLICABLE, unit="games", line=22.5), "games_totals_22.5"),
        ("tennis", Semantics(HANDICAP, 2, period="set1", scope=NOT_APPLICABLE, unit="games", line=-2.5),
         "set1_games_ah_-2.5"),
        ("tennis", Semantics(WINNER, 2, period="set2", scope=NOT_APPLICABLE), "set2_h2h"),
        ("volleyball", Semantics(TOTALS, 2, period="set1", scope=NOT_APPLICABLE, unit="points", line=45.5),
         "set1_pts_totals_45.5"),
        # dvojtip/DNB: riadny čas úseku v každom športe s remízou; intervalové trhy (presný počet, víťazný rozdiel)
        ("soccer", Semantics(DOUBLE_CHANCE, 3, period="half1"), "1h_dc"),
        ("icehockey", Semantics(DRAW_NO_BET, 2), "dnb"),
        ("icehockey", Semantics(DRAW_NO_BET, 2, period="period1"), "p1_dnb"),
        ("handball", Semantics(DOUBLE_CHANCE, 3), "dc"),
        ("soccer", Semantics(RANGE, 1, unit="goals"), "range"),
        ("soccer", Semantics(RANGE, 1, period="half1", unit="goals", side="home"), "home_1h_range"),
        ("soccer", Semantics(MARGIN, 1, unit="goals"), "margin"),
        ("icehockey", Semantics(MARGIN, 1, unit="goals"), "rt_margin"),
        ("basketball", Semantics(MARGIN, 1, scope=OVERTIME, unit="points"), "pts_margin"),
        # esporty mapy, pár/nepár a futbalové rohy (R19)
        ("esports", Semantics(TOTALS, 2, scope=NOT_APPLICABLE, unit="maps", line=2.5), "maps_totals_2.5"),
        ("esports", Semantics(HANDICAP, 2, scope=NOT_APPLICABLE, unit="maps", line=-1.5), "maps_ah_-1.5"),
        ("esports", Semantics(WINNER, 2, period="map1", scope=NOT_APPLICABLE), "map1_h2h"),
        ("soccer", Semantics(ODD_EVEN, 2, unit="goals"), "oddeven"),
        ("soccer", Semantics(ODD_EVEN, 2, period="half1", unit="goals"), "1h_oddeven"),
        ("soccer", Semantics(TOTALS, 2, unit="corners", line=9.5), "corners_totals_9.5"),
        ("soccer", Semantics(HANDICAP, 2, unit="corners", line=-1.5), "corners_ah_-1.5"),
        ("soccer", Semantics(ODD_EVEN, 2, unit="corners"), "corners_oddeven"),
    ]
    for sport, sem, key in cases:
        assert sem.problems() == [], (sport, sem, sem.problems())
        assert engine_market(sport, sem) == (key, None), (sport, sem, engine_market(sport, sem))
    # čo scanner nepozná, to sa neuhaduje: vždy None + dôvod
    for sport, sem in [
        ("soccer", Semantics(WINNER, 2, scope=NOT_APPLICABLE)),                # „víťaz“ bez remízy pri futbale
        ("soccer", Semantics(WINNER, 3, scope=OVERTIME)),                      # postup vrátane predĺženia
        ("soccer", Semantics(TOTALS, 2, unit="goals", line=2.1)),              # nie je násobok 0.25
        ("soccer", Semantics(TOTALS, 2, unit="goals", line=0.0)),
        ("soccer", Semantics(TOTALS, 2, unit="goals", line=150.5)),            # mimo rozsahu jednotky
        ("soccer", Semantics(HANDICAP, 3, unit="goals", line=-1.5)),           # trojcestný handicap len na celé číslo
        ("soccer", Semantics(TOTALS, 2, period="period1", unit="goals", line=0.5)),   # futbal nemá tretiny
        ("soccer", Semantics(TOTALS, 2, unit="points", line=0.5)),             # jednotka iná ako góly
        ("soccer", Semantics(MARGIN, 1, unit="goals", side="home")),          # víťazný rozdiel nemá tím
        ("soccer", Semantics(RANGE, 1, unit="goals", line=2.5)),              # interval je vo výsledku, nie čiara
        ("icehockey", Semantics(TOTALS, 2, period="period1", scope=OVERTIME, unit="goals", line=1.5)),
        ("icehockey", Semantics(WINNER, 2, period="period1", scope=OVERTIME)),
        ("icehockey", Semantics(DRAW_NO_BET, 2, scope=OVERTIME)),             # s predĺžením niet remízy
        ("icehockey", Semantics(MARGIN, 1, scope=OVERTIME, unit="goals")),    # rozdiel s predĺžením len basketbal
        ("icehockey", Semantics(HANDICAP, 3, scope=OVERTIME, unit="goals", line=1.0)),   # s predĺžením niet remízy
        ("basketball", Semantics(WINNER, 2, period="half1")),                  # polčas môže skončiť remízou
        ("tennis", Semantics(RANGE, 1, scope=NOT_APPLICABLE, unit="sets")),   # sety: len súčty (sets_)
        ("tennis", Semantics(TOTALS, 2, period="set1", scope=NOT_APPLICABLE, unit="sets", line=1.5)),
        ("tennis", Semantics(TOTALS, 2, scope=NOT_APPLICABLE, unit="sets", line=2.5, side="home")),
        ("tennis", Semantics(TOTALS, 2, scope=REGULATION, unit="games", line=22.5)),
        ("esports", Semantics(TOTALS, 2, period="map1", scope=NOT_APPLICABLE, unit="maps", line=1.5)),
        ("esports", Semantics(TOTALS, 2, scope=NOT_APPLICABLE, unit="maps", line=1.5, side="home")),
        ("esports", Semantics(RANGE, 1, scope=NOT_APPLICABLE, unit="maps")),
        ("esports", Semantics(MARGIN, 1, scope=NOT_APPLICABLE, unit="maps")),
        ("icehockey", Semantics(TOTALS, 2, unit="corners", line=9.5)),
        ("soccer", Semantics(TOTALS, 2, unit="corners", line=40.5)),
        ("darts", W2), (None, W3),
    ]:
        key, why = engine_market(sport, sem)
        assert key is None and why, (sport, sem, key)


# ---------------------------------------------------------------------------------------------- store
def test_store_continuity() -> None:
    clock = Clock(1000.0)
    store = OddsStore(clock)
    f1, f2 = fix("f1", [winner3("m", 2.1, 3.4, 3.6)], 1000.0), fix("f2", [winner3("m", 1.5, 4.0, 6.0)], 1000.0)
    view = lambda: store.sources("BookA")[0]                                                    # noqa: E731
    # delta pred prvou snímkou nič neplatí
    assert store.apply(delta(1000.0, 2, 1, [f1])).status == GAP and not view().usable
    assert view().reasons == ("no_snapshot", "no_data") and view().fixtures == ()
    assert store.apply(snap([f1, f2], 1000.0)).status == APPLIED and view().usable
    assert {f.id for f in view().fixtures} == {"f1", "f2"}
    # nadväzujúca delta: zmena, zrušenie, potvrdenie
    f1b = replace(f1, markets=(winner3("m", 2.3, 3.3, 3.2),), confirmed_at=1005.0)
    clock.t = 1005.0
    assert store.apply(delta(1005.0, 2, 1, [f1b], removed=("f2",))).status == APPLIED
    assert [f.markets[0].selections[0].price for f in view().fixtures] == [2.3]
    assert store.apply(delta(1010.0, 3, 2, confirmed=(("f1", 1010.0), ("nikto", 1010.0)))).status == APPLIED
    assert view().fixtures[0].confirmed_at == 1010.0 and view().counters["confirmed_unknown"] == 1
    assert view().fixtures[0].markets is f1b.markets            # potvrdenie nemení obsah (ani identitu trhov)
    # duplicita a staršia správa mimo poradia sa ignorujú bez poškodenia stavu
    assert store.apply(delta(1005.0, 2, 1, [f1], removed=())).status == DUPLICATE
    assert store.apply(delta(1010.0, 3, 2, [f1])).status == DUPLICATE
    assert store.apply(snap([f2], 1000.0, seq=1)).status == DUPLICATE
    assert view().fixtures[0].markets[0].selections[0].price == 2.3 and view().usable
    # heartbeat (after == seq) drží zdroj nažive, stratený heartbeat nie je medzera
    clock.t = 1030.0
    assert store.apply(delta(1030.0, 3, 3)).status == APPLIED and view().usable
    # stratená obsahová delta = medzera: zdroj je nepoužiteľný, ďalšie delty sa zahadzujú až do snímky
    res = store.apply(delta(1031.0, 5, 4, [f2]))
    assert res.status == GAP and res.resync and not view().usable and view().state == "gap"
    assert "seq_gap" in view().reasons[0] and store.needs_snapshot("BookA", "prematch")
    assert store.apply(delta(1032.0, 6, 5, [f2])).status == GAP and view().counters["dropped_in_gap"] == 2
    assert store.apply(delta(1032.0, 5, 5)).status == GAP                 # ani heartbeat medzeru nezruší
    assert {f.id for f in view().fixtures} == {"f1"}                      # neúplný stav sa nezmenil
    # snímka spred straty (nižšie seq než už videná delta 6) kontinuitu neobnoví – opisuje starší stav
    assert store.apply(snap([f1, f2], 1032.5, seq=4)).status == GAP and not view().usable
    assert view().counters["stale_snapshots"] == 1 and {f.id for f in view().fixtures} == {"f1"}
    assert store.apply(snap([f2], 1033.0, seq=7)).status == APPLIED and view().usable
    assert {f.id for f in view().fixtures} == {"f2"}                      # snímka nahrádza celý stav zdroja
    # nová epocha (reštart adaptéra) bez snímky je tiež medzera
    assert store.apply(delta(1034.0, 2, 1, [f1], epoch="e2")).status == GAP
    assert store.apply(snap([f1], 1034.0, seq=1, epoch="e2")).status == APPLIED and view().usable
    # ticho dlhšie než ttl = zdroj prestane platiť sám, bez akejkoľvek správy
    clock.t = 1034.0 + 31
    assert not view().usable and view().reasons[0].startswith("silent")
    # zdroj hlási vlastnú nepoužiteľnosť (napr. spadnutá session)
    assert store.apply(delta(clock.t, 1, 1, epoch="e2", health=Health(False, "stale", ("ws_down",)))).status == APPLIED
    assert not view().usable and view().reasons == ("ws_down",)


def test_store_read_lock_and_shared_lock() -> None:
    """`read_lock()` drží reentrantný RLock: viac čítaní v jednom `with` je konzistentný obraz."""
    lock = threading.RLock()
    s1, s2 = OddsStore(Clock(1000.0), lock=lock), OddsStore(Clock(1000.0), lock=lock)
    assert s1.read_lock() is lock and s2.read_lock() is lock
    f1 = fix("f1", [winner3("m", 2.1, 3.4, 3.6)], 1000.0)
    assert s1.apply(snap([f1], 1000.0)).status == APPLIED
    with s1.read_lock():                    # vnorené `fixture()` by sa s obyčajným Lock zablokovalo
        view = s1.sources("BookA")
        hit = s1.fixture("BookA", "prematch", "f1", 1000.0)
    assert view[0].usable and hit is not None
    assert s2.sources() == []


def test_store_authoritative_fixture() -> None:
    """Bodová autorita pre scanner = presne `bridge._chosen`: novšia kópia zápasu vyhrá, LIVE blokuje
    prematch aj z nepoužiteľného prúdu; `fixture()` ostáva surová kópia pre Inspector."""
    now = 1010.0
    store = OddsStore(lambda: now, identity_index=True)
    old = fix("f1", [winner3("m", 2.1, 3.4, 3.6)], 1000.0)
    newer = fix("f1", [winner3("m", 2.1, 3.4, 3.6, status=SUSPENDED)], 1005.0)
    assert store.apply(snap([old], 1000.0, source="cdp")).status == APPLIED
    assert store.apply(snap([newer], 1005.0, source="ws")).status == APPLIED
    raw = store.fixture("BookA", "cdp", "f1", now)
    assert raw is not None and raw[0].markets[0].status == OPEN          # surová stará kópia (Inspector)
    assert store.authoritative_fixture("BookA", "cdp", "f1", now) is None
    auth = store.authoritative_fixture("BookA", "ws", "f1", now)
    assert auth is not None and auth[0].markets[0].status == SUSPENDED   # export by vybral novšiu
    assert auth[2] == store.fixture("BookA", "ws", "f1", now)[2]         # token víťazného prúdu
    # LIVE kópia v nepoužiteľnom prúde zruší prematch stav (live_elsewhere)
    live = fix("f1", [winner3("m", 2.1, 3.4, 3.6)], 1005.0, live=True)
    assert store.apply(snap([live], 1005.0, source="live")).status == APPLIED
    assert store.apply(delta(1006.0, 9, 8, source="live")).status == GAP   # prúd stratil kontinuitu, kópia ostáva
    assert store.authoritative_fixture("BookA", "cdp", "f1", now) is None


def test_store_identity_candidates_include_stale_header() -> None:
    """Vypršaná hlavička nesmie skryť čerstvý trh pred kontrolou rozporov."""
    now = 1000.0
    store = OddsStore(lambda: now, identity_index=True)
    market = replace(winner3("m", 2.1, 3.4, 3.6), confirmed_at=now, max_age=30.0)
    stale = fix("f1", [market], now - 100, max_age=10.0)                 # hlavička vypršala pred 90 s
    assert store.apply(snap([stale], now)).status == APPLIED
    assert stale.start is not None
    found = store.identity_candidates("soccer", False, stale.start, (), now)
    assert [(b, s, fx.id) for b, s, fx in found] == [("BookA", "prematch", "f1")]


def test_participant_shortlist_keeps_mirrors_anchors_and_doubles():
    now = 1000.0
    store = OddsStore(lambda: now, identity_index=True)
    base = replace(fix("wanted", [], now), sport="tennis", home="García / Vlk", away="Acosta / Klein")
    mirror = replace(base, id="mirror", home="Other", away="Teams", start=base.start + 30)
    clash = replace(mirror, id="clash", refs={"feed": "conflicting-id"})
    other = replace(mirror, id="irrelevant", start=base.start)
    assert store.apply(snap([base, mirror, clash, other], now)).status == APPLIED
    def ids():
        return {fx.id for _, _, fx in store.identity_candidates(base.sport, False, base.start,
                {"conflicting-id"}, now, native_ids={("BookA", "mirror")},
                names={("participant", "garcía"), ("participant", "garcia")})}
    assert ids() == {"wanted", "clash", "mirror"}
    # Nové meno / prehodené strany aj pri rovnakom ID a čase zmenia shortlist.
    updated = replace(other, away="Garcia / Wall")
    assert store.apply(delta(now, 2, 1, [updated, replace(base, home="Other / Vlk")])).status == APPLIED
    assert ids() == {"irrelevant", "clash", "mirror"}


def test_football_shortlist_preserves_club_in_both_headers():
    now = 1000.0
    store = OddsStore(lambda: now, identity_index=True)
    club = replace(fix("club", [], now), home="Bodø/Glimt", away="Lens")
    other = replace(club, id="other", home="Lille", away="Metz",
                    identity_extra_headers=(("soccer", club.start, "Lens", "Bodø/Glimt", ""),))
    assert store.apply(snap([club, other], now)).status == APPLIED
    def candidates(name):
        return {fx.id for _, _, fx in store.identity_candidates("soccer", False, club.start, (), now,
                                                                 names={("participant", name)})}
    assert candidates("bodø/glimt") == {"club", "other"}
    assert not candidates("glimt")


def test_store_export_readd_breaks_continuity() -> None:
    """Odstránenie a opätovné pridanie medzi dvoma odbermi musí čitateľovi vynútiť nový token;
    rovnako resync snímka po medzere v tom istom exporte."""
    clock = Clock(1000.0)
    far, near = OddsStore(clock, identity_index=True), OddsStore(clock, identity_index=True)
    f1 = fix("f1", [winner3("m", 2.1, 3.4, 3.6)], 1000.0)
    assert far.apply(snap([f1], 1000.0)).status == APPLIED
    b = far.changes("BookA", "prematch")
    assert near.apply(b).status == APPLIED and near.fixture("BookA", "prematch", "f1", 1000.0) is not None
    token = near.fixture("BookA", "prematch", "f1", 1000.0)[2]
    assert far.apply(delta(1001.0, 2, 1, removed=("f1",))).status == APPLIED
    clock.t = 1002.0
    assert far.apply(delta(1002.0, 3, 2, [replace(f1, confirmed_at=1002.0)])).status == APPLIED
    d = far.changes("BookA", "prematch", b.epoch, b.seq)
    assert d.kind == DELTA and "f1" in d.removed and [fx.id for fx in d.fixtures] == ["f1"]
    assert near.apply(d).status == APPLIED
    assert near.fixture("BookA", "prematch", "f1", 1002.0)[2] != token
    # medzera + resync snímka medzi dvoma odbermi: platný kurzor dostane removed + zápas
    token = near.fixture("BookA", "prematch", "f1", 1002.0)[2]
    assert far.apply(delta(1003.0, 9, 8)).status == GAP
    clock.t = 1003.0
    assert far.apply(snap([replace(f1, confirmed_at=1003.0)], 1003.0, seq=10)).status == APPLIED
    e = far.changes("BookA", "prematch", d.epoch, d.seq)
    assert e.kind == DELTA and "f1" in e.removed and [fx.id for fx in e.fixtures] == ["f1"]
    assert near.apply(e).status == APPLIED
    assert near.fixture("BookA", "prematch", "f1", 1003.0)[2] != token


def test_store_kickoff_change_breaks_continuity_unchanged_preserves_it() -> None:
    """Výkop je súčasťou kontinuity zápasu: ten istý výkop s bit-identickými kúrzmi a čerstvým
    potvrdením token zachová, jednoznačné preloženie (+1800 s) vynúti nový token a čitateľ
    dostane `removed` aj zápas. Nesúvisiaci zápas v tom istom zdroji sa nesmie pohnúť."""
    clock = Clock(1000.0)
    producer, consumer = OddsStore(clock), OddsStore(clock, identity_index=True)
    start = 4600.0
    f1 = fix("f1", [winner3("m", 2.1, 3.4, 3.6)], 1000.0, start=start)
    f2 = fix("f2", [winner3("om", 1.8, 3.9, 4.2)], 1000.0, start=start)
    assert producer.apply(snap([f1, f2], 1000.0)).status == APPLIED
    first = producer.changes("BookA", "prematch")
    assert consumer.apply(first).status == APPLIED
    token = consumer.fixture("BookA", "prematch", "f1", clock())[2]
    scope_token = consumer.fixture("BookA", "prematch", "f2", clock())[2]

    clock.t = 1002.0
    assert producer.apply(delta(clock(), 2, 1, [replace(f1, confirmed_at=clock())])).status == APPLIED
    same = producer.changes("BookA", "prematch", first.epoch, first.seq)
    assert same.kind == DELTA and same.removed == () and [fx.id for fx in same.fixtures] == ["f1"]
    assert consumer.apply(same).status == APPLIED
    assert consumer.fixture("BookA", "prematch", "f1", clock())[2] == token

    clock.t = 1003.0
    moved = replace(f1, start=start + 1800.0, confirmed_at=clock())
    assert producer.apply(delta(clock(), 3, 2, [moved])).status == APPLIED
    rescheduled = producer.changes("BookA", "prematch", same.epoch, same.seq)
    assert rescheduled.kind == DELTA and "f1" in rescheduled.removed, rescheduled.removed
    assert [fx.id for fx in rescheduled.fixtures] == ["f1"]
    assert consumer.apply(rescheduled).status == APPLIED
    fx, _, moved_token = consumer.fixture("BookA", "prematch", "f1", clock())
    assert moved_token != token and fx.start == start + 1800.0
    assert [(m.id, [s.price for s in m.selections]) for m in fx.markets] == [("m", [2.1, 3.4, 3.6])]

    kept, _, kept_token = consumer.fixture("BookA", "prematch", "f2", clock())
    assert kept_token == scope_token and "f2" not in rescheduled.removed
    assert [(m.id, [s.price for s in m.selections]) for m in kept.markets] == [("om", [1.8, 3.9, 4.2])]


def test_wire_coalesced_loss_does_not_restore_old_authority():
    for mode in ("identity", "source", "expired_fixture"):
        clock = Clock(1000.)
        far, near = OddsStore(clock), OddsStore(clock, identity_index=True)
        fx = fix("f1", [], clock(), participant_ids=("alpha", "beta"), max_age=4.)
        assert far.apply(snap([fx], clock())).status == APPLIED
        initial = far.changes("BookA", "prematch")
        near.apply(initial)
        old = near.fixture("BookA", "prematch", "f1", clock())[2]
        if mode == "expired_fixture":
            clock.t += 5
            far.apply(delta(clock(), 2, 1, confirmed=(("f1", clock()),)))
        elif mode == "identity":
            far.apply(delta(clock(), 2, 1, [replace(fx, participant_ids=("other", "beta"))]))
            far.apply(delta(clock(), 3, 2, [fx]))
        else:
            far.apply(delta(clock(), 2, 1, health=Health(False, "offline")))
            far.apply(delta(clock(), 3, 2))
        update = far.changes("BookA", "prematch", initial.epoch, initial.seq)
        assert near.apply(update).status == APPLIED
        assert near.fixture("BookA", "prematch", "f1", clock())[2] != old, mode


def test_fresh_market_preserves_wire_continuity() -> None:
    clock = Clock(1000.)
    producer, consumer = OddsStore(clock), OddsStore(clock, identity_index=True)
    health = Health(True, "ok", ttl=600.)
    active = winner3("winner", 2.1, 3.4, 3.6, confirmed_at=1000.)
    stale = two("goals", Semantics(TOTALS, 2, unit="goals", line=2.5), 1.9, 1.9, confirmed_at=1000.)
    fallback = two("btts", Semantics(BTTS, 2), 1.9, 1.9)
    fx = fix("f1", [active, stale, fallback], clock())
    assert producer.apply(snap([fx], clock(), health=health)).status == APPLIED
    before = producer.changes("BookA", "prematch")
    assert consumer.apply(before).status == APPLIED
    events, _ = bridge.export(consumer, "BookA", False, clock())
    token = events[0].markets["h2h"]["home"][0].continuity

    # Zoznam najprv potvrdí hlavný trh, potom zmení jeho cenu po vypršaní času detailu.
    clock.t = 1059.
    fx = replace(fx, markets=(replace(active, confirmed_at=clock()), stale, fallback))
    assert producer.apply(delta(clock(), 2, 1, [fx], health=health)).status == APPLIED
    first = producer.changes("BookA", "prematch", before.epoch, before.seq)
    assert consumer.apply(first).status == APPLIED
    clock.t = 1062.
    fx = replace(fx, markets=(winner3("winner", 2.3, 3.4, 3.6, confirmed_at=clock()), stale, fallback))
    assert producer.apply(delta(clock(), 3, 2, [fx], health=health)).status == APPLIED
    update = producer.changes("BookA", "prematch", first.epoch, first.seq)
    assert update.kind == DELTA and update.removed == ()
    assert consumer.apply(update).status == APPLIED
    events, _ = bridge.export(consumer, "BookA", False, clock())
    assert set(events[0].markets) == {"h2h"}
    quote = events[0].markets["h2h"]["home"][0]
    assert (quote.price, quote.continuity) == (2.3, token)

    # Po obnovení detailu je explicitne starý trh ďalej starý a spojitosť ostáva.
    clock.t = 1063.
    assert producer.apply(delta(clock(), 4, 3, confirmed=(("f1", clock()),), health=health)).status == APPLIED
    confirmed = producer.changes("BookA", "prematch", update.epoch, update.seq)
    assert confirmed.removed == ()
    assert consumer.apply(confirmed).status == APPLIED
    events, report = bridge.export(consumer, "BookA", False, clock())
    assert report.market_rejections["stale"] == 1
    assert events[0].markets["h2h"]["home"][0].continuity == token


def test_market_cannot_mask_genuine_continuity_loss() -> None:
    for mode in ("short_ttl", "suspended", "no_price", "future", "identity", "fixture_suspended"):
        clock = Clock(1059.)
        store = OddsStore(clock, identity_index=True)
        market = winner3("winner", 2.1, 3.4, 3.6, confirmed_at=clock())
        if mode == "short_ttl":
            market = replace(market, max_age=2.)
        elif mode == "suspended":
            market = replace(market, status=SUSPENDED)
        elif mode == "no_price":
            market = replace(market, selections=(sel("winner-1", None, "home", SUSPENDED),))
        elif mode == "future":
            market = replace(market, confirmed_at=1200.)
        fx = fix("f1", [market], 1000., participant_ids=("alpha", "beta"))
        assert store.apply(snap([fx], clock())).status == APPLIED
        before = store.changes("BookA", "prematch")
        clock.t = 1062.
        refreshed = replace(fx, confirmed_at=clock())
        if mode == "identity":
            refreshed = replace(refreshed, participant_ids=("other", "beta"))
        elif mode == "fixture_suspended":
            refreshed = replace(refreshed, status=SUSPENDED)
        assert store.apply(delta(clock(), 2, 1, [refreshed])).status == APPLIED
        assert store.changes("BookA", "prematch", before.epoch, before.seq).removed == ("f1",), mode


def test_store_rejections() -> None:
    store = OddsStore(Clock(1000.0))
    good = winner3("m1", 2.1, 3.4, 3.6)
    wrong_roles = Market("m2", "x", (sel("a", 1.9, "over"), sel("b", 1.9, "under")), semantics=W3)
    f1 = fix("f1", [good, wrong_roles, Market("m3", "bez významu", (sel("a", 5.0),))], 1000.0)
    assert store.apply(snap([f1, fix("f2", [good], 0.0)], 1000.0)).status == APPLIED
    v = store.sources("BookA")[0]
    # chybný trh vypadne sám (zápas s tisíckami trhov sa kvôli nemu nestratí), chybný zápas celý; oboje je vidno
    assert [f.id for f in v.fixtures] == ["f1"] and [m.id for m in v.fixtures[0].markets] == ["m1", "m3"]
    assert v.counters["rejected_markets"] == 1 and v.counters["rejected_fixtures"] == 1
    assert {what for _, what, _ in v.rejects} == {"market f1/m2", "fixture 'f2'"}
    # zápas, ktorý prestane byť platný, nesmie prežiť v starom stave
    assert store.apply(delta(1001.0, 2, 1, [replace(f1, max_age=-1.0)])).status == APPLIED
    assert store.sources("BookA")[0].fixtures == ()
    # neplatná obálka = stratená dávka
    res = store.apply(replace(delta(1002.0, 3, 2), schema="surebet-odds/9"))
    assert res.status == REJECTED and res.resync and not store.sources("BookA")[0].usable
    assert store.apply(Batch("", "s", "e", 1, SNAPSHOT, 1.0, OK)).status == REJECTED and len(store.sources()) == 1


def test_batch_builder() -> None:
    clock = Clock(1000.0)
    bb = BatchBuilder("BookA", "live", clock)
    store = OddsStore(clock)
    f1, f2 = fix("f1", [winner3("m", 2.1, 3.4, 3.6)], 1000.0), fix("f2", [winner3("m", 1.5, 4.0, 6.0)], 1000.0)
    b = bb.build([Item.of(f1), Item.of(f2)], OK)
    assert b.kind == SNAPSHOT and b.seq == 1 and len(b.fixtures) == 2 and store.apply(b).status == APPLIED
    # nič nové = heartbeat bez posunu seq; len novšie potvrdenie = `confirmed`, nie celý zápas
    b = bb.build([Item.of(f1), Item.of(f2)], OK)
    assert (b.kind, b.seq, b.after, b.fixtures, b.confirmed) == (DELTA, 1, 1, (), ())
    b = bb.build([Item.of(replace(f1, confirmed_at=1010.0)), Item.of(f2)], OK)
    assert (b.seq, b.after, b.fixtures, b.confirmed, b.removed) == (2, 1, (), (("f1", 1010.0),), ())
    assert store.apply(b).status == APPLIED
    # zmena obsahu = celý zápas; zmiznutie = removed; lenivý `make` sa pre nezmenené zápasy nevolá
    made = []
    lazy = Item("f2", Same((f2.markets,)), f2.confirmed_at, lambda: made.append(1) or f2)
    f1c = replace(f1, markets=(winner3("m", 2.4, 3.4, 3.1),), confirmed_at=1010.0)
    b = bb.build([Item.of(f1c), lazy], OK)
    assert [f.id for f in b.fixtures] == ["f1", "f2"] and made == [1]        # token f2 sa zmenil (iný typ tokenu)
    assert store.apply(b).status == APPLIED
    b = bb.build([Item("f2", Same((f2.markets,)), f2.confirmed_at, lambda: made.append(1) or f2)], OK)
    assert (b.fixtures, b.removed, made) == ((), ("f1",), [1]) and store.apply(b).status == APPLIED
    assert [f.id for f in store.sources("BookA")[0].fixtures] == ["f2"]
    # reset = ďalšia dávka je snímka so všetkým
    bb.reset()
    b = bb.build([Item.of(f2)], OK)
    assert b.kind == SNAPSHOT and b.seq == 5 and [f.id for f in b.fixtures] == ["f2"]
    assert Same((f1,), 1) == Same((f1,), 1) and Same((f1,), 1) != Same((replace(f1),), 1) != Same((f1,), 2)


def test_market_confirmed() -> None:
    """Potvrdenie jedného trhu bez celého zápasu (`market_confirmed`): builder ho pošle len adaptéru, ktorého
    token časy trhov nezahŕňa; store posunie iba ten trh, starší alebo neznámy nič nemení; čitateľ s `mc=1`
    dostane trojicu, starý čitateľ celý zápas; po prestávke zápas stráca spojitosť ako pri `confirmed`."""
    clock = Clock(1000.0)
    bb, gw = BatchBuilder("BookA", "prematch", clock), OddsStore(clock)

    def fx(t1: float, t2: float, price: float = 2.1) -> Fixture:
        return fix("f1", [winner3("m1", price, 3.4, 3.6, confirmed_at=t1, max_age=300.0),
                          winner3("m2", 1.5, 4.0, 6.0, confirmed_at=t2, max_age=300.0)], max(t1, t2), max_age=300.0,
                   start=4600.0)

    def item(f: Fixture, markets=None) -> Item:     # token bez časov trhov (ako Tipsport CDP)
        token = replace(f, confirmed_at=0.0, markets=tuple(replace(m, confirmed_at=0.0) for m in f.markets))
        return Item(f.id, token, f.confirmed_at, lambda: f, markets or market_times(f))

    cursors: dict[int, tuple[str, str]] = {}

    def pull(reader: OddsStore, mc: bool) -> Batch:
        epoch, after = cursors.get(id(reader), ("", ""))
        query = {"bookmaker": "BookA", "source": "prematch", "epoch": epoch, "after": after, **({"mc": "1"} if mc else {})}
        code, data = wire.respond(gw, wire.PREFIX + "changes", query)
        b = from_json(json.loads(json.dumps(data)))
        assert code == 200 and not batch_problems(b) and reader.apply(b).status == APPLIED, (code, data)
        cursors[id(reader)] = (b.epoch, str(b.seq))
        return b

    def times(store: OddsStore) -> dict:
        [f] = store.sources("BookA")[0].fixtures
        return {m.id: m.confirmed_at for m in f.markets}

    assert gw.apply(bb.build([item(fx(1000.0, 1000.0))], OK)).status == APPLIED
    new, old = OddsStore(clock), OddsStore(clock)
    assert pull(new, True).kind == pull(old, False).kind == SNAPSHOT
    clock.t = 1020.0
    b = bb.build([item(fx(1020.0, 1000.0))], OK)
    assert (b.fixtures, b.confirmed, b.market_confirmed) == ((), (("f1", 1020.0),), (("f1", "m1", 1020.0),))
    assert not batch_problems(b) and gw.apply(b).status == APPLIED and times(gw) == {"m1": 1020.0, "m2": 1000.0}
    got = pull(new, True)
    assert (got.fixtures, got.market_confirmed) == ((), (("f1", "m1", 1020.0),)) and times(new) == times(gw)
    got = pull(old, False)
    assert [f.id for f in got.fixtures] == ["f1"] and not got.market_confirmed and times(old) == times(gw)
    # Oneskorený starší čas ani nič nové: žiadna zmena, seq stojí.
    b = bb.build([item(fx(1010.0, 1000.0))], OK)
    assert (b.fixtures, b.confirmed, b.market_confirmed, b.after) == ((), (), (), b.seq)
    # Trh, ktorý čitateľ nepozná (rovnaký token, iné ID v časoch): radšej celý zápas než hádanie.
    b = bb.build([item(fx(1020.0, 1000.0), (("m1", 1030.0), ("m9", 1030.0)))], OK)
    assert [f.id for f in b.fixtures] == ["f1"] and not b.market_confirmed and gw.apply(b).status == APPLIED
    # Zmena ceny = celý zápas aj pre nového čitateľa; staré trojice sa už neposielajú.
    clock.t = 1030.0
    b = bb.build([item(fx(1030.0, 1000.0, price=2.2))], OK)
    assert [f.id for f in b.fixtures] == ["f1"] and not b.market_confirmed and gw.apply(b).status == APPLIED
    got = pull(new, True)
    assert [f.id for f in got.fixtures] == ["f1"] and not got.market_confirmed and times(new) == times(gw)
    # Store priamo: starší a neznámy trh/zápas sa len spočítajú; validovaný stav ide do histórie Inspectora.
    store, long = OddsStore(clock), Health(True, "ok", (), 1000.0)    # zdroj zostáva živý aj po prestávke kurzov
    assert store.apply(snap([fx(1000.0, 1000.0)], 1000.0, health=long)).status == APPLIED
    validated: dict = {}
    b = delta(1030.0, 2, 1, health=long, market_confirmed=(("f1", "m1", 990.0), ("f1", "zz", 1030.0),
                                                           ("f9", "m1", 1030.0), ("f1", "m2", 1030.0)))
    assert store.apply(b, validated=validated).status == APPLIED and times(store) == {"m1": 1000.0, "m2": 1030.0}
    counters = store.sources("BookA")[0].counters
    assert (counters["market_confirmed"], counters["market_confirmed_stale"], counters["market_confirmed_unknown"]) \
        == (1, 1, 2)
    assert [m.confirmed_at for m in validated["f1"].markets] == [1000.0, 1030.0]
    # Po prestávke (zápas aj trhy po max_age) potvrdenie trhu vráti zápas, ale ako nový vstup (removed + celý).
    cursor = store.changes("BookA", "prematch").seq
    clock.t = 1400.0
    assert store.apply(delta(1400.0, 3, 2, health=long, market_confirmed=(("f1", "m1", 1400.0),))).status == APPLIED
    got = store.changes("BookA", "prematch", store.id, cursor, market_level=True)
    assert got.removed == ("f1",) and [f.id for f in got.fixtures] == ["f1"] and not got.market_confirmed
    # Obálka: snímka ani prázdna delta (after == seq) ho nesmú niesť; čas musí byť konečný a kladný.
    for bad in (snap([], 1.0, market_confirmed=(("f1", "m1", 1.0),)), delta(1.0, 1, 1, market_confirmed=(("f1", "m1", 1.0),)),
                delta(1.0, 2, 1, market_confirmed=(("f1", "m1", float("nan")),)),
                delta(1.0, 2, 1, market_confirmed=(("f1", 1.0),))):              # zlá arita = problém, nie výnimka
        assert batch_problems(bad), bad


# ---------------------------------------------------------------------------------------------- bridge
def test_bridge_event_refresh() -> None:
    clock = Clock(1000.)
    store = OddsStore(clock, identity_index=True)
    m = winner3("w", 2., 3., 4., confirmed_at=1000.)
    other = two("b", Semantics(BTTS, 2), 1.8, 1.9, confirmed_at=1000., max_age=5.)
    fx = fix("f", [m, other], clock())

    def export(at, batch=None):
        clock.t = at
        if batch:
            assert store.apply(batch).status == APPLIED
        events, report = bridge.export(store, "BookA", False, at)
        assert report.quotes == sum(len(qs) for ev in events for outs in ev.markets.values() for qs in outs.values())
        return events

    def home(ev):
        return ev.markets["h2h"]["home"][0]

    [a] = export(1000., snap([fx], 1000.))
    [same] = export(1001.)
    assert a == same
    [b] = export(1002., delta(1002., 2, 1))
    assert home(a).updated == home(b).updated == 1000.
    assert home(a).expires == 1030. and home(b).expires == 1032.
    [c] = export(1005., delta(1005., 3, 2, market_confirmed=(("f", "w", 1005.),)))
    assert home(c).updated == 1005. and home(b).updated == 1000. and len(c.markets) == 2
    [d] = export(1005.1)
    assert set(d.markets) == {"h2h"} and len(c.markets) == 2
    [e] = export(1006., delta(1006., 4, 3, [replace(fx, home="Iný tím")]))
    assert e.home == "Iný tím" and d.home == a.home
    assert not export(1007., delta(1007., 5, 4, removed=("f",)))
    [f] = export(1008., delta(1008., 6, 5, [fx]))
    assert home(f).continuity != home(a).continuity
    [g] = export(1009., snap([fx], 1009., seq=7))
    assert home(g).continuity != home(f).continuity
    assert not export(1040.)


def test_bridge_empty_roles() -> None:
    m = winner3("w", 2., 3., 4., confirmed_at=1000.)
    b = two("b", Semantics(BTTS, 2), 1.8, 1.9, confirmed_at=1000.)
    no_roles = replace(b, selections=tuple(replace(s, role=None) for s in b.selections))
    fx = fix("f", [m, no_roles], 1000.)
    report = bridge.Report("BookA", False, 1000.)
    ev = bridge._event(fx, "prematch", "BookA", 1000., report)
    assert set(ev.markets) == {"h2h"} and report.market_rejections == {"no_offered_selection": 1}

    # Krátky trh pri posune deadline zanikne, dlhý si zachová vlastný vek.
    clock = Clock(1000.)
    store = OddsStore(clock, identity_index=True)
    mixed = replace(fx, markets=(m, replace(b, max_age=1.)))
    assert store.apply(snap([mixed], clock())).status == APPLIED
    [original], _ = bridge.export(store, 'BookA', False, clock())
    clock.t = 1002.
    assert store.apply(delta(clock(), 2, 1)).status == APPLIED
    [new], _ = bridge.export(store, 'BookA', False, clock())
    assert 'btts' not in new.markets and 'btts' in original.markets
    assert new.markets['h2h']['home'][0].expires == 1032.
    assert original.markets['h2h']['home'][0].expires == 1030.


def test_bridge_rejected_market_expiry() -> None:
    winner = winner3("w", 2., 3., 4., confirmed_at=1000.)
    b = two("b", Semantics(BTTS, 2), 1.8, 1.9, confirmed_at=1006., max_age=2.)
    for rejected, reason in (
        (replace(b, selections=tuple(replace(s, status=SUSPENDED) for s in b.selections)), "no_offered_selection"),
        (replace(b, selections=tuple(replace(s, extra={"min_multiple": 2}) for s in b.selections)), "combo_only"),
        (replace(b, extra={"min_multiple": 2}), "combo_only"),
    ):
        store = OddsStore(Clock(1000.), identity_index=True)
        assert store.apply(snap([fix("f", [winner, rejected], 1000.)], 1000.)).status == APPLIED

        def export(at, why):
            [ev], report = bridge.export(store, "BookA", False, at)
            assert report.market_rejections == {why: 1}
            assert report.quotes == 3 and set(ev.markets) == {"h2h"}
            assert ev.markets["h2h"]["home"][0].expires == 1030.
            return ev.markets

        original = export(1001., reason)
        assert export(1008., reason) is original
        # Zákaz na úrovni trhu predchádza kontrole času, na úrovni výberu až po nej.
        if rejected.extra:
            assert export(1009., reason) is original
        else:
            export(1008.01, "stale")
            export(1008., reason)
            future = export(1000., "clock_ahead")
            assert export(1000.5, "clock_ahead") is not future
            export(1001., reason)


def test_bridge_clock_and_price() -> None:
    now = 1000.
    store = OddsStore(Clock(now), identity_index=True)
    m = winner3("w", 2., 3., 4., confirmed_at=now)
    future = two("b", Semantics(BTTS, 2), 1.8, 1.9, confirmed_at=now + bridge.CLOCK_AHEAD_SEC + 1.)
    fx = fix("f", [m, future], now)
    assert store.apply(snap([fx], now)).status == APPLIED
    [a], report = bridge.export(store, "BookA", False, now)
    assert report.market_rejections == {"clock_ahead": 1}
    [b], report = bridge.export(store, "BookA", False, now + 1.)
    assert not report.market_rejections and len(b.markets) == 2
    [rewound], report = bridge.export(store, "BookA", False, now)
    assert rewound == a and report.market_rejections == {"clock_ahead": 1}
    changed = winner3("w", 2.3, 3., 4., confirmed_at=now)
    assert store.apply(delta(now, 2, 1, [replace(fx, markets=(changed, future))])).status == APPLIED
    [c], _ = bridge.export(store, "BookA", False, now)
    assert c.markets["h2h"]["home"][0].price == 2.3 and a.markets["h2h"]["home"][0].price == 2.


def test_bridge_incremental_market_updates() -> None:
    """Rovnaký význam trhu ešte neznamená rovnaké ceny, obmedzenia, zdroj ani platnosť."""
    at = 1000.0
    clock = Clock(at)
    store = OddsStore(clock)
    m = winner3("w", 2.0, 3.5, 4.0, confirmed_at=at, max_age=5.0)
    fx = fix("f", [m, Market("x", "Typ A", ())], at)
    assert store.apply(snap([fx], at)).status == APPLIED
    [original], _ = bridge.export(store, "BookA", False, at)
    clock.t += 7
    assert store.apply(delta(clock.t, 2, 1, market_confirmed=(("f", "w", clock.t),))).status == APPLIED
    [renewed], _ = bridge.export(store, "BookA", False, clock.t)
    assert renewed.markets["h2h"]["home"][0].expires == clock.t + 5
    assert original.markets["h2h"]["home"][0].expires == at + 5
    home, draw, away = m.selections
    changed = replace(m, confirmed_at=clock.t, selections=(
        replace(home, extra={"min_multiple": 2}), replace(draw, price=3.8), replace(away, status=SUSPENDED)))
    assert store.apply(delta(clock.t, 3, 2, [replace(fx, markets=(changed, fx.markets[1]))])).status == APPLIED
    [updated], report = bridge.export(store, "BookA", False, clock.t)
    assert set(updated.markets["h2h"]) == {"draw"} and report.quotes == 1
    assert updated.markets["h2h"]["draw"][0].price == 3.8
    assert renewed.markets["h2h"]["draw"][0].price == 3.5
    renamed = replace(fx.markets[1], name="Typ B", note="neoverený", type_id="12")
    assert store.apply(delta(clock.t, 4, 3, [replace(fx, markets=(changed, renamed))])).status == APPLIED
    _, report = bridge.export(store, "BookA", False, clock.t)
    assert report.unclassified == {"12 | Typ B | neoverený": 1}
    duplicate = replace(changed, id="w2")
    assert store.apply(delta(clock.t, 5, 4, [replace(fx, markets=(changed, duplicate))])).status == APPLIED
    events, report = bridge.export(store, "BookA", False, clock.t)
    assert not events and report.market_rejections == {"duplicate_key": 2}


def test_bridge_rejections() -> None:
    now = 1000.0
    store = OddsStore(Clock(now))
    hockey_totals = Semantics(TOTALS, 2, scope=OVERTIME, unit="goals", line=5.5)
    full = fix("ok", [
        winner3("w", 2.1, 3.4, 3.6),
        Market("cs", "Presný výsledok", (sel("a", 7.5), sel("b", 9.0)), type_id="t-cs", note="neoverený typ"),
        two("ah", Semantics(HANDICAP, 2, unit="goals", line=-1.1), 1.9, 1.9),                  # čiara nie je násobok 0.25
        two("t1", Semantics(TOTALS, 2, unit="goals", line=2.5), 1.9, 1.9),
        two("t2", Semantics(TOTALS, 2, unit="goals", line=2.5), 1.8, 2.0),                     # ten istý význam 2×
        two("bt", Semantics(BTTS, 2), 1.8, 2.0, status=SUSPENDED),
        two("dn", Semantics(DRAW_NO_BET, 2), 1.8, 2.0, confirmed_at=900.0, max_age=30.0),      # vlastná čerstvosť
        Market("dc", "Dvojitá šanca", (sel("a", None, "1X"), sel("b", 1.4, "X2", SUSPENDED)),
               semantics=Semantics(DOUBLE_CHANCE, 3)),
        two("fu", Semantics(TOTALS, 2, unit="goals", line=1.5), 1.9, 1.9, confirmed_at=now + 60),
    ], now, url="https://book/ok")
    others = [
        fix("closed", [winner3("w", 2.1, 3.4, 3.6)], now, status=CLOSED),
        fix("nosport", [winner3("w", 2.1, 3.4, 3.6)], now, sport=None, sport_raw="Šípky"),
        fix("noteam", [winner3("w", 2.1, 3.4, 3.6)], now, away=None),
        fix("nostart", [winner3("w", 2.1, 3.4, 3.6)], now, start=None),
        fix("started", [winner3("w", 2.1, 3.4, 3.6)], now, start=now - 1),
        fix("old", [winner3("w", 2.1, 3.4, 3.6)], now - 61),
        fix("hockey", [two("t", hockey_totals, 1.9, 1.9)], now, sport="icehockey"),
        fix("livefx", [winner3("w", 2.1, 3.4, 3.6)], now, live=True, start=now - 600),
    ]
    assert store.apply(snap([full, *others], now)).status == APPLIED
    events, rep = bridge.export(store, "BookA", False, now)
    assert sorted(e.id for e in events) == ["BookA:hockey", "BookA:ok"]
    ev = next(e for e in events if e.id == "BookA:ok")
    assert set(ev.markets) == {"h2h"} and set(ev.markets["h2h"]) == {"home", "draw", "away"}
    q = ev.markets["h2h"]["home"][0]
    assert (q.bookmaker, q.price, q.link, q.updated, q.ref, q.expires, q.trace) == \
        ("BookA", 2.1, "https://book/ok", now, "ok", now + 30.0, "prematch|w|w-1")     # strop = lehota zdroja (ttl 30)
    # nič nezmizne potichu: každý vyradený zápas aj trh má dôvod
    assert rep.fixtures == 8 and rep.events == 2
    assert dict(rep.fixture_rejections) == {"fixture_closed": 1, "sport_unmapped": 1, "no_participants": 1,
                                            "no_start": 1, "started": 1, "no_engine_markets": 1}
    assert dict(rep.unmapped_sports) == {"Šípky": 1}
    assert dict(rep.market_rejections) == {"unclassified": 1, "engine_unsupported": 1, "duplicate_key": 2,
                                           "market_suspended": 1, "stale": 2, "no_offered_selection": 1,
                                           "clock_ahead": 1}
    assert dict(rep.unclassified) == {"t-cs | Presný výsledok | neoverený typ": 1}
    assert len(rep.unsupported) == 1 and "násobok 0.25" in next(iter(rep.unsupported))
    assert rep.markets == sum(len(f.markets) for f in (full, *others[:-1]))
    # LIVE a PREMATCH sú oddelené exporty; filter športov sa vykazuje a zber neobmedzuje
    live, lrep = bridge.export(store, "BookA", True, now)
    assert [e.id for e in live] == ["BookA:livefx"] and live[0].live and lrep.fixtures == 1
    only, frep = bridge.export(store, "BookA", False, now, frozenset({"icehockey"}))
    assert [e.id for e in only] == ["BookA:hockey"] and frep.fixture_rejections["sport_filtered"] == 6
    assert frep.fixture_rejections["sport_unmapped"] == 1          # neznámy šport ostáva viditeľný aj pri filtri
    # ladenie jedného zápasu
    why = bridge.explain(store, "BookA", "ok", now)
    assert {m["id"]: m["rejection"] for m in why["markets"]}["cs"] == "unclassified"
    assert bridge.explain(store, "BookA", "missing", now) is None
    assert bridge.one(store, "BookA", "ok", False, now).id == "BookA:ok"
    assert bridge.one(store, "BookA", "livefx", False, now) is None    # prematch dotaz na už LIVE zápas


def test_bridge_interval_merge() -> None:
    """Multigóly + presný počet gólov s jedným kľúčom sa zlúčia; spoločný interval nesie vyšší kurz
    (ten istý význam u tej istej stávkovky). Iné rodiny s jedným kľúčom ostávajú `duplicate_key`."""
    now = 1000.0
    store = OddsStore(Clock(now))
    goals = Semantics(RANGE, 1, unit="goals")
    multi = Market("mg", "Multigóly", (sel("a", 9.0, "0:0"), sel("b", 1.9, "1:3"), sel("c", 3.0, "4:")),
                   semantics=goals)
    exact = Market("ex", "Presne gólov", (sel("d", 9.5, "0:0"), sel("e", 4.0, "1:1")), semantics=goals)
    assert store.apply(snap([fix("ok", [multi, exact], now)], now)).status == APPLIED
    (ev,), rep = bridge.export(store, "BookA", False, now)
    out = ev.markets["range"]
    assert {o: [q.price for q in qs] for o, qs in out.items()} == {"0:0": [9.5], "1:3": [1.9], "4:": [3.0],
                                                                  "1:1": [4.0]}, out
    assert out["0:0"][0].trace.endswith("|ex|d") and rep.quotes == 4 and not rep.market_rejections, rep


def test_bridge_refs() -> None:
    """WP2.A: most nesmie zahodiť ani jedno ID tretej strany (refs) – párovanie
    podľa kotiev (anchors) z nich žije. Bez refs zostáva Event.refs prázdny."""
    store = OddsStore(Clock(1000.0))
    store.apply(snap([fix("f1", [winner3("w", 2.1, 3.4, 3.6)], 1000.0, refs={"sportradar": "72909460"}),
                      fix("f2", [winner3("w", 1.4, 4.4, 7.0)], 999.0)], 1000.0))   # f2 zámerne bez refs
    events, _ = bridge.export(store, "BookA", False, 1000.0)
    assert {e.id: e.refs for e in events} == {"BookA:f1": {"sportradar": "72909460"}, "BookA:f2": {}}
    # trieda účastníka ide cez most rovnako: SquadClass z kontraktu -> Event.squad (WP2.0)
    store.apply(snap([fix("f3", [winner3("w", 1.9, 3.5, 4.0)], 1000.0, squad=SquadClass("women"))], 1000.0))
    events, _ = bridge.export(store, "BookA", False, 1000.0)
    assert [(e.id, e.squad) for e in events if e.id == "BookA:f3"] == [("BookA:f3", SquadClass("women"))]


def test_bridge_sources() -> None:
    clock = Clock(1000.0)
    store = OddsStore(clock)
    pre = fix("f1", [winner3("w", 2.1, 3.4, 3.6)], 1000.0)
    liv = fix("f1", [winner3("w", 1.4, 4.4, 7.0)], 999.0, live=True, start=900.0)
    store.apply(snap([pre, fix("f2", [winner3("w", 2.0, 3.0, 4.0)], 1000.0)], 1000.0))
    store.apply(snap([liv], 1000.0, source="live"))
    # zápas, ktorý už beží, nesmie ďalej platiť ako PREMATCH, hoci ho prematch zdroj ešte drží
    events, rep = bridge.export(store, "BookA", False, 1000.0)
    assert [e.id for e in events] == ["BookA:f2"] and rep.fixture_rejections["shadowed"] == 1
    events, _ = bridge.export(store, "BookA", True, 1000.0)
    assert [(e.id, e.markets["h2h"]["home"][0].price, e.markets["h2h"]["home"][0].trace) for e in events] == \
        [("BookA:f1", 1.4, "live|w|w-1")]
    # nepoužiteľný zdroj nedodá nič a je to vidno; druhý zdroj funguje ďalej
    store.apply(delta(1001.0, 3, 2, source="live"))
    events, rep = bridge.export(store, "BookA", True, 1001.0)
    assert events == [] and rep.fixture_rejections["source_unusable"] == 1
    assert [s["usable"] for s in rep.sources] == [True, False]
    # prechod do LIVE je nevratný: výpadok LIVE zdroja neoživí prematch kurzy toho istého zápasu
    events, rep = bridge.export(store, "BookA", False, 1001.0)
    assert [e.id for e in events] == ["BookA:f2"] and rep.fixture_rejections["live_elsewhere"] == 1
    assert bridge.one(store, "BookA", "f1", False, 1001.0) is None



def test_bridge_identity_fields() -> None:
    """WP1.2/1.4: most nesmie zahodiť ID súťaže ani skutočnosť, že začiatok je reálny.
    Adaptéry držia reálny čas (contract.py: Fixture.start), takže cez most vyexportované
    zápasy majú vždy start_real=True – LIVE časové okno párovača dostáva platné brány.
    Legacy zdroje cez most nejdú a zostávajú na defaulte False (fabrikovaný čas)."""
    store = OddsStore(Clock(1000.0))
    store.apply(snap([fix("f1", [winner3("w", 2.1, 3.4, 3.6)], 1000.0, competition_id="liga-47")], 1000.0))
    store.apply(snap([fix("f2", [winner3("w", 1.4, 4.4, 7.0)], 999.0, live=True, start=900.0,
                           competition_id="liga-47")], 1000.0, source="live"))
    events, _ = bridge.export(store, "BookA", False, 1000.0)
    assert [(e.id, e.competition_id, e.start_real) for e in events] == [("BookA:f1", "liga-47", True)]
    live, _ = bridge.export(store, "BookA", True, 1000.0)
    assert [(e.id, e.competition_id, e.start_real) for e in live] == [("BookA:f2", "liga-47", True)]

# ---------------------------------------------------------------------------------------------- arbitráž
def test_arbitrage_valid() -> None:
    now = time.time()
    a, b = FakeAdapter("BookA", lambda: now), FakeAdapter("BookB", lambda: now)
    # futbal 1X2: najlepšie kurzy 2.70 (A) / 3.75 (B) / 3.20 (B); žiadna stávkovka sama nie je pod 100 %
    a.put(fix("a1", [winner3("w", 2.70, 3.10, 2.75)], now))
    b.put(fix("b1", [winner3("w", 2.35, 3.75, 3.20)], now, home="ŠK Slovan Bratislava", away="FC Spartak Trnava"))
    # tenis, druhá stávkovka má hráčov v opačnom poradí: kurzy musia sedieť na hráča, nie na pozíciu
    a.put(fix("a2", [two("w", W2, 2.10, 1.80)], now, home="Novak Djokovic", away="Carlos Alcaraz", sport="tennis"))
    b.put(fix("b2", [two("w", W2, 2.05, 1.85)], now, home="Carlos Alcaraz", away="Novak Djokovic", sport="tennis"))
    # hokej: totals vrátane predĺženia na oboch stranách, rovnaká čiara
    ot = Semantics(TOTALS, 2, scope=OVERTIME, unit="goals", line=5.5)
    a.put(fix("a3", [two("t", ot, 2.15, 1.75)], now, home="HC Košice", away="HK Poprad", sport="icehockey"))
    b.put(fix("b3", [two("t", ot, 1.70, 2.20)], now, home="HC Košice", away="HK Poprad", sport="icehockey"))
    found, sources, reports = scan(now, a, b)
    got = {(s.event.sport, s.market): {l.outcome: (l.bookmaker, l.price) for l in s.legs} for s in found}
    assert got == {
        ("soccer", "h2h"): {"home": ("BookA", 2.70), "draw": ("BookB", 3.75), "away": ("BookB", 3.20)},
        ("tennis", "h2h"): {"home": ("BookA", 2.10), "away": ("BookB", 2.05)},
        ("icehockey", "totals_5.5"): {"over": ("BookA", 2.15), "under": ("BookB", 2.20)},
    }, got
    tennis = next(s for s in found if s.event.sport == "tennis")
    assert tennis.event.home == "Novak Djokovic" and all(l.updated == now for l in tennis.legs)
    assert all(r.events == 3 and not r.market_rejections for r in reports.values())


def test_arbitrage_false_positives() -> None:
    """Každý prípad by pri porovnaní „podobných názvov“ dal zisk; správne nesmie dať nič."""
    now = time.time()
    hockey = dict(home="HC Košice", away="HK Poprad", sport="icehockey")
    goals = dict(unit="goals", line=5.5)
    cases = {
        # hokej: víťaz v riadnom čase (s remízou) proti víťazovi vrátane predĺženia
        "regulation_vs_overtime_winner": (
            fix("a", [winner3("w", 2.60, 4.20, 2.60)], now, **hockey),
            fix("b", [two("w", Semantics(WINNER, 2, scope=OVERTIME), 2.10, 2.10)], now, **hockey)),
        # hokej: góly v riadnom čase proti gólom vrátane predĺženia, rovnaká čiara
        "regulation_vs_overtime_totals": (
            fix("a", [two("t", Semantics(TOTALS, 2, scope=REGULATION, **goals), 2.30, 1.60)], now, **hockey),
            fix("b", [two("t", Semantics(TOTALS, 2, scope=OVERTIME, **goals), 1.60, 2.30)], now, **hockey)),
        # rôzne čiary totals: Menej 2.5 + Viac 3.5 by „dalo“ 39 %, ale pri 3 góloch prehrajú obe stávky
        # (krytie Viac 2.5 + Menej 3.5 je skutočná arbitráž – tu ho ceny nedávajú; test_line_pairs)
        "different_total_lines": (
            fix("a", [two("t", Semantics(TOTALS, 2, unit="goals", line=2.5), 1.60, 2.30)], now),
            fix("b", [two("t", Semantics(TOTALS, 2, unit="goals", line=3.5), 3.50, 1.20)], now)),
        # handicap domácich -1.5 proti +1.5 (opačné znamienko)
        "handicap_sign": (
            fix("a", [two("h", Semantics(HANDICAP, 2, unit="goals", line=-1.5), 2.40, 1.50)], now),
            fix("b", [two("h", Semantics(HANDICAP, 2, unit="goals", line=1.5), 1.20, 2.40)], now)),
        # 1. polčas proti celému zápasu
        "half_vs_match": (
            fix("a", [winner3("w", 3.60, 2.40, 4.20, Semantics(WINNER, 3, period="half1"))], now),
            fix("b", [winner3("w", 2.05, 3.90, 3.80)], now)),
        # futbal: dvojcestný „víťaz/postup“ proti 1X2
        "two_way_vs_three_way": (
            fix("a", [two("w", Semantics(WINNER, 2, scope=OVERTIME), 2.20, 2.20)], now),
            fix("b", [winner3("w", 2.90, 3.90, 2.90)], now)),
        # basketbal: víťaz vrátane predĺženia proti 1X2 v riadnom čase
        "basketball_ot_vs_regulation": (
            fix("a", [two("w", Semantics(WINNER, 2, scope=OVERTIME), 2.15, 1.80)], now, sport="basketball"),
            fix("b", [winner3("w", 1.90, 15.0, 2.30)], now, sport="basketball")),
        # volejbal: počet setov proti počtu bodov
        "sets_vs_points": (
            fix("a", [two("t", Semantics(TOTALS, 2, scope=NOT_APPLICABLE, unit="sets", line=3.5), 2.4, 1.5)], now,
                sport="volleyball"),
            fix("b", [two("t", Semantics(TOTALS, 2, scope=NOT_APPLICABLE, unit="points", line=181.5), 1.5, 2.4)],
                now, sport="volleyball")),
        # pozastavený výber, ktorý by uzavrel príležitosť
        "suspended_selection": (
            fix("a", [winner3("w", 2.70, 3.10, 2.75)], now),
            fix("b", [Market("w", "1X2", (sel("1", 2.5, "home"), sel("x", 3.9, "draw", SUSPENDED),
                                          sel("2", 3.4, "away", SUSPENDED)), semantics=W3)], now)),
        # pozastavený celý trh
        "suspended_market": (
            fix("a", [winner3("w", 2.70, 3.10, 2.75)], now),
            fix("b", [winner3("w", 2.35, 3.75, 3.20, status=SUSPENDED)], now)),
        # stiahnutý kurz (bez ceny) pri otvorenom výbere
        "withdrawn_price": (
            fix("a", [two("w", W2, 2.10, 1.80)], now, sport="tennis"),
            fix("b", [Market("w", "w", (sel("1", 1.85, "home"), sel("2", None, "away")), semantics=W2)], now,
                sport="tennis")),
        # starý kurz: potvrdenie staršie než povolený vek
        "stale_confirmation": (
            fix("a", [winner3("w", 2.70, 3.10, 2.75)], now),
            fix("b", [winner3("w", 2.35, 3.75, 3.20)], now - 61)),
        # LIVE zápas proti PREMATCH ponuke toho istého zápasu
        "live_vs_prematch": (
            fix("a", [winner3("w", 2.70, 3.10, 2.75)], now),
            fix("b", [winner3("w", 2.35, 3.75, 3.20)], now, live=True, start=now - 600)),
        # iný šport s rovnakými názvami tímov
        "different_sport": (
            fix("a", [two("w", W2, 2.10, 1.80)], now, sport="tabletennis"),
            fix("b", [two("w", W2, 1.85, 2.05)], now, sport="tennis")),
        # iný zápas tých istých tímov (o deň neskôr)
        "different_day": (
            fix("a", [winner3("w", 2.70, 3.10, 2.75)], now),
            fix("b", [winner3("w", 2.35, 3.75, 3.20)], now, start=now + 3600 + 86400)),
        # trh bez overeného významu, hoci sa volá rovnako
        "unclassified_same_name": (
            fix("a", [winner3("w", 2.70, 3.10, 2.75)], now),
            fix("b", [Market("w", "Výsledok zápasu", (sel("1", 2.5), sel("x", 3.9), sel("2", 3.4)))], now)),
        # adaptér tvrdí význam, ktorému roly výberov nezodpovedajú (store taký trh odmietne)
        "wrong_roles": (
            fix("a", [winner3("w", 2.70, 3.10, 2.75)], now),
            fix("b", [Market("w", "x", (sel("1", 2.5, "home"), sel("x", 3.9, "over"), sel("2", 3.4, "away")),
                             semantics=W3)], now)),
    }
    for name, (fa, fb) in cases.items():
        for live in (False, True):
            a, b = FakeAdapter("BookA", lambda: now), FakeAdapter("BookB", lambda: now)
            a.put(fa)
            b.put(fb)
            found, _, reports = scan(now, a, b, live=live)
            assert found == [], (name, live, [(s.market, s.profit_pct) for s in found])
            assert all(s["usable"] for r in reports.values() for s in r.sources), name      # nie „nič, lebo zdroj spadol“
    # kontrola testu samotného: bez chyby v dátach tie isté ceny príležitosť dajú
    a, b = FakeAdapter("BookA", lambda: now), FakeAdapter("BookB", lambda: now)
    a.put(fix("a", [winner3("w", 2.70, 3.10, 2.75)], now))
    b.put(fix("b", [winner3("w", 2.35, 3.75, 3.20)], now))
    assert len(scan(now, a, b)[0]) == 1
    # tá istá stávkovka pod dvoma identitami (rodina) sa proti sebe nestavia
    a, b = FakeAdapter("TipsportSK", lambda: now), FakeAdapter("TipsportCZ", lambda: now)
    a.put(fix("a", [winner3("w", 2.70, 3.10, 2.75)], now))
    b.put(fix("b", [winner3("w", 2.35, 3.75, 3.20)], now))
    assert scan(now, a, b)[0] == []


def test_arbitrage_stale_and_lost() -> None:
    now = time.time()
    clock = Clock(now)
    store = OddsStore(clock)
    a, b = FakeAdapter("BookA", clock), FakeAdapter("BookB", clock)
    a.put(fix("a", [winner3("w", 2.70, 3.10, 2.75)], now))
    b.put(fix("b", [winner3("w", 2.35, 3.75, 3.20)], now))
    ra, rb = runtime.Runner(a, store), runtime.Runner(b, store)
    pa, pb = runtime.IngestProvider(ra, False, clock=clock), runtime.IngestProvider(rb, False, clock=clock)
    cached = [pa.fetch(), pb.fetch()]
    assert len(find_surebets(merge_sources(cached), min_profit=0.5)) == 1
    # zoznam udalostí prežíva v cache scannera: po vypršaní platnosti kurzu ho arbitráž sama zahodí,
    # aj keď je vekový filter scannera vypnutý (max_age_sec=None)
    for src in cached:
        for ev in src:
            for outs in ev.markets.values():
                for quotes in outs.values():
                    quotes[:] = [replace(q, expires=now - 1) for q in quotes]
    assert find_surebets(merge_sources(cached), min_profit=0.5) == []
    # stratená delta: zmena kurzu B nedorazí -> zdroj B je nepoužiteľný (nie „stále starý kurz“),
    # runner si vyžiada snímku a ďalší zber stav opraví
    b.put(fix("b", [winner3("w", 2.35, 3.2, 3.0)], now))
    b.lose_next = True
    assert pb.fetch() and b.resyncs == 0                     # strata sa ešte nedá zistiť, platí posledný stav
    b.put(fix("b", [winner3("w", 2.35, 3.2, 2.9)], now))
    got = pb.fetch()                                         # nenadväzujúca delta -> medzera -> hneď snímka
    assert b.resyncs == 1 and store.sources("BookB")[0].counters["gaps"] == 1
    assert store.sources("BookB")[0].usable and got[0].markets["h2h"]["away"][0].price == 2.9
    assert find_surebets(merge_sources([pa.fetch(), pb.fetch()]), min_profit=0.5) == []
    # kým snímka nepríde, zdroj nedodá nič (a nie stav spred straty)
    b.put(fix("b", [winner3("w", 2.35, 3.2, 2.8)], now))
    b.lose_next = True
    pb.fetch()
    b.put(fix("b", [winner3("w", 2.35, 3.2, 2.7)], now))
    held, b.resync = b.resync, lambda source: None           # adaptér snímku nedodá
    assert pb.fetch() == [] and rb.reports[False].fixture_rejections["source_unusable"] == 1
    b.resync = held
    assert pb.fetch()[0].markets["h2h"]["away"][0].price == 2.7
    # collect() padá: chyba sa počíta a po ttl zdroj stíchne
    b.fail = True
    assert len(pb.fetch()) == 1 and rb.errors == 1
    clock.t = now + 31
    a.put(fix("a", [winner3("w", 2.70, 3.10, 2.75)], clock.t))
    assert pb.fetch() == [] and "silent" in rb.reports[False].sources[0]["reasons"][0]
    assert len(pa.fetch()) == 1


def test_verify_refresh() -> None:
    now = time.time()
    clock = Clock(now)
    store = OddsStore(clock)
    a = FakeAdapter("BookA", clock)
    a.put(fix("a", [winner3("w", 2.70, 3.10, 2.75)], now))
    r = runtime.Runner(a, store)
    r.pump()
    assert r.refreshed("a") == (False, None) and a.refreshes == 1          # adaptér overenie nevie
    a.fresh["a"] = fix("a", [winner3("w", 2.2, 3.6, 3.0)], now)
    ok, ev = r.refreshed("a")
    assert ok and ev.markets["h2h"]["home"][0].price == 2.2
    a.fresh["a"] = None                                                         # zápas medzitým z ponuky zmizol
    assert r.refreshed("a") == (True, None)


# ---------------------------------------------------------------------------------------------- prenos
class Loopback:
    """Namiesto `requests`: volá wire.respond priamo (bez siete), vie simulovať výpadok."""

    def __init__(self, store: OddsStore):
        self.store, self.down, self.calls = store, False, []

    def get(self, url, params=None, headers=None, timeout=None):
        import requests
        if self.down:
            raise requests.ConnectionError("spojenie odmietnuté")
        path = "/" + url.split("/", 3)[3]
        self.calls.append((path, dict(params or {})))
        status, data = wire.respond(self.store, path, {k: str(v) for k, v in (params or {}).items()})
        body = json.loads(json.dumps(data))

        class R:
            def raise_for_status(self):
                if status >= 400:
                    raise requests.HTTPError(str(status))

            def json(self):
                return body
        return R()


def test_wire_remote() -> None:
    clock = Clock(1000.0)
    far = OddsStore(clock)                       # proces/stroj so zberom
    near = OddsStore(clock)                      # scanner
    a = FakeAdapter("BookA", clock)
    a.coverage = Coverage({"fixtures": 2}, {}, True)
    collector = runtime.Runner(a, far)
    http = Loopback(far)
    info = BookmakerInfo("booka", "BookA", "BookA", "https://example.invalid")
    remote = runtime.Runner(wire.RemoteAdapter(info, "http://collector:8770", clock=clock, http=http), near)
    f1, f2 = fix("f1", [winner3("w", 2.1, 3.4, 3.6)], 1000.0), fix("f2", [winner3("w", 1.5, 4.0, 6.0)], 1000.0)
    a.put(f1, f2)
    collector.pump()
    remote.pump()
    view = lambda: near.sources("BookA")[0]                                                     # noqa: E731
    assert view().usable and {f.id for f in view().fixtures} == {"f1", "f2"} and view().coverage == a.coverage
    assert view().counters == {"snapshots": 1}
    # ďalej už len zmeny: jeden zmenený zápas, jedno zrušenie, jedno potvrdenie
    a.state.pop("f2")
    a.put(replace(f1, markets=(winner3("w", 2.4, 3.4, 3.1),)), fix("f3", [winner3("w", 3.0, 3.0, 3.0)], 1000.0))
    collector.pump()
    remote.pump()
    assert {f.id for f in view().fixtures} == {"f1", "f3"} and view().counters == {"snapshots": 1, "deltas": 1}
    a.put(replace(a.state["f3"], confirmed_at=1004.0))
    clock.t = 1004.0
    collector.pump()
    http.calls.clear()
    remote.pump()
    assert {f.id: f.confirmed_at for f in view().fixtures}["f3"] == 1004.0
    assert http.calls[1][1]["after"] and view().counters["deltas"] == 2
    events, _ = bridge.export(near, "BookA", False, 1004.0)
    assert {e.id: e.markets["h2h"]["home"][0].price for e in events} == {"BookA:f1": 2.4, "BookA:f3": 3.0}
    # čitateľ dostane len ZVYŠOK lehoty zdroja: zberač mlčí od 1004 (ttl 30), stiahnutie v 1020 ho nepredĺži
    clock.t = 1020.0
    remote.pump()
    assert view().usable and abs(view().deadline - 1034.0) < 1e-6
    clock.t = 1035.0
    assert not view().usable and not far.sources("BookA")[0].usable
    # Výpadok spojenia: po TTL nie sú kurzy použiteľné; obnova ich znova doloží z aktuálneho zdroja.
    http.down = True
    clock.t = 1040.0
    remote.pump()
    assert not view().usable and bridge.export(near, "BookA", False, clock.t)[0] == []
    http.down = False
    a.put(replace(a.state["f1"], confirmed_at=1040.0), replace(a.state["f3"], confirmed_at=1040.0))
    collector.pump()
    remote.pump()
    assert view().usable and {e.id for e in bridge.export(near, "BookA", False, clock.t)[0]} == {"BookA:f1", "BookA:f3"}
    # nepoužiteľnosť zdroja u zberača sa prenesie (aj s dôvodom)
    a.health = Health(False, "stale", ("ws_down",), 30.0)
    collector.pump()
    remote.pump()
    assert not view().usable and view().reasons == ("ws_down",)
    a.health = OK
    # reštart zberača (nová epocha store) = čitateľ dostane snímku, nie nenadväzujúcu deltu
    far2 = OddsStore(clock)
    runtime.Runner(a, far2)
    a.builder.reset()
    a.state.pop("f3")
    far2.apply(a.collect()[0])
    http.store = far2
    remote.pump()
    assert view().usable and {f.id for f in view().fixtures} == {"f1"}
    assert view().counters.get("gaps", 0) == 0
    # rozídené hodiny strojov: dáta sa nepoužijú
    clock.t += 3600
    far2.apply(a.collect()[0])
    near_clock = Clock(clock.t - 60)
    skewed = wire.RemoteAdapter(info, "http://collector:8770", clock=near_clock, http=http)
    b = skewed.collect()[0]
    assert not b.health.usable and b.health.state == "clock_skew"
    # pomalý prenos veľkej snímky (at v okne požiadavky) nie je rozídenie hodín; budúce at mimo okna áno
    assert wire.clock_skew(1000.0, 990.0, 1034.0) == 0.0
    assert wire.clock_skew(980.0, 990.0, 1034.0) == 10.0 and wire.clock_skew(1040.0, 990.0, 1034.0) == -6.0
    slow = Clock(clock.t)

    class SlowHttp:
        def get(self, url, params=None, headers=None, timeout=None):
            r = http.get(url, params=params, headers=headers, timeout=timeout)
            if url.endswith("/changes"):
                slow.t += 30.0                              # snímka prišla o 30 s neskôr
            return r
    b = wire.RemoteAdapter(info, "http://collector:8770", clock=slow, http=SlowHttp()).collect()[0]
    assert b.health.usable, b.health
    # server: neznámy zdroj / zlá cesta / zlý kurzor
    assert wire.respond(far2, "/odds/v1/changes", {"bookmaker": "X", "source": "y"})[0] == 404
    assert wire.respond(far2, "/odds/v1/nope", {})[0] == 404
    assert wire.respond(far2, "/odds/v1/changes", {"bookmaker": "BookA", "source": "prematch", "after": "x"})[0] == 400
    assert wire.respond(far2, "/odds/v1/sources", {}) == (200, [{"bookmaker": "BookA", "source": "prematch"}])
    # Úspešný katalóg zdroj stiahol. Nesmieme čakať na TTL ani obnoviť starý kurz po návrate.
    assert far2.drop_source("BookA", "prematch")
    remote.pump()
    assert not view().usable and view().fixtures == ()
    a.builder.reset()
    far2.apply(a.collect()[0])
    remote.pump()
    assert view().usable and {f.id for f in view().fixtures} == {"f1"}


def test_wire_multi_producer() -> None:
    """Viac producentov jednej stávkovky ("a|b"): rôzne zdroje sa sčítajú, výpadok jedného nezastaví
    druhý a ten istý zdroj od dvoch producentov je nepoužiteľný (duplicate_producer)."""
    clock = Clock(1000.0)
    live_store, cdp_store = OddsStore(clock), OddsStore(clock)
    live_store.apply(snap([fix("lv", [winner3("w", 2.0, 3.0, 4.0)], 1000.0, live=True)], 1000.0, source="live"))
    cdp_store.apply(snap([fix("pm", [winner3("w", 2.1, 3.4, 3.6)], 1000.0)], 1000.0, source="prematch-cdp"))
    routes = {"receiver": Loopback(live_store), "gateway": Loopback(cdp_store)}

    class Router:
        def get(self, url, **kw):
            return routes[url.split("/")[2].split(":")[0]].get(url, **kw)
    info = BookmakerInfo("booka", "BookA", "BookA", "https://example.invalid")
    near = OddsStore(clock)
    remote = runtime.Runner(wire.RemoteAdapter(info, "http://receiver:8765|http://gateway:8780", clock=clock,
                                               http=Router()), near)
    remote.pump()
    views = {v.source: v for v in near.sources("BookA")}
    assert set(views) == {"live", "prematch-cdp"} and all(v.usable for v in views.values())
    # brána padla: LIVE z receivera tečie ďalej, chyba je v stave adaptéra
    routes["gateway"].down = True
    live_store.apply(snap([fix("lv", [winner3("w", 2.2, 3.0, 4.0)], 1001.0, live=True)], 1001.0, seq=2,
                          source="live"))
    clock.t = 1001.0
    remote.pump()
    assert near.sources("BookA")
    assert {v.source: v for v in near.sources("BookA")}["live"].fixtures[0].markets[0].selections[0].price == 2.2
    assert "gateway:8780" in remote.adapter.status()["error"]
    # chybná konfigurácia: aj brána vyrába "live" -> zdroj sa nepoužije, kým duplicita trvá
    routes["gateway"].down = False
    cdp_store.apply(snap([fix("lv", [winner3("w", 9.0, 9.0, 9.0)], 1001.0, live=True)], 1001.0, source="live"))
    remote.pump()
    dup = {v.source: v for v in near.sources("BookA")}["live"]
    assert not dup.usable and any("duplicate_producer" in r for r in dup.reasons)
    assert dup.fixtures[0].markets[0].selections[0].price == 2.2      # číta sa len prvý producent
    assert bridge.export(near, "BookA", True, clock.t)[0] == []
    # duplicita oprávnená, LIVE znova použiteľný; potom duplicita + prvý producent na /changes neodpovedá:
    # stará použiteľná dávka nesmie prežiť do ttl, zdroj sa hneď vyprázdni a po náprave príde snímka
    import requests
    clean = OddsStore(clock)
    clean.apply(snap([fix("pm", [winner3("w", 2.1, 3.4, 3.6)], 1001.0)], 1001.0, source="prematch-cdp"))
    routes["gateway"] = Loopback(clean)
    remote.pump()
    assert {v.source: v for v in near.sources("BookA")}["live"].usable
    receiver = routes["receiver"]

    class Flaky(Loopback):
        def get(self, url, **kw):
            if url.endswith("/changes"):
                raise requests.ReadTimeout("pomalý receiver")
            return super().get(url, **kw)
    routes["receiver"], routes["gateway"] = Flaky(live_store), Loopback(cdp_store)
    remote.pump()
    dup = {v.source: v for v in near.sources("BookA")}["live"]
    assert not dup.usable and not dup.fixtures and any("duplicate_producer" in r for r in dup.reasons), dup
    routes["receiver"], routes["gateway"] = receiver, Loopback(clean)
    remote.pump()
    live = {v.source: v for v in near.sources("BookA")}["live"]
    assert live.usable and live.fixtures[0].markets[0].selections[0].price == 2.2, live


def test_wire_duplicate_survives_source_error() -> None:
    """Duplicita zdroja sa nesmie vytratiť výpadkom `/sources` jedného z producentov: vlastníctvo drží
    posledná úspešná odpoveď, takže kurzy druhého producenta nejdú do arbitráže, kým ju nevyvráti."""
    import requests
    clock = Clock(1000.0)
    live_store, cdp_store = OddsStore(clock), OddsStore(clock)
    live_store.apply(snap([fix("lv", [winner3("w", 2.0, 3.0, 4.0)], 1000.0, live=True)], 1000.0, source="live"))
    cdp_store.apply(snap([fix("lv", [winner3("w", 9.0, 9.0, 9.0)], 1000.0, live=True)], 1000.0, source="live"))
    routes = {"receiver": Loopback(live_store), "gateway": Loopback(cdp_store)}

    class Router:
        def get(self, url, **kw):
            return routes[url.split("/")[2].split(":")[0]].get(url, **kw)

    class NoSources(Loopback):
        def get(self, url, **kw):
            if url.endswith("/odds/v1/sources"):
                raise requests.ReadTimeout("pomalý receiver")
            return super().get(url, **kw)

    info = BookmakerInfo("booka", "BookA", "BookA", "https://example.invalid")
    near = OddsStore(clock)
    remote = runtime.Runner(wire.RemoteAdapter(info, "http://receiver:8765|http://gateway:8780", clock=clock,
                                               http=Router()), near)
    view = lambda: {v.source: v for v in near.sources("BookA")}["live"]      # noqa: E731
    remote.pump()
    assert not view().usable and any("duplicate_producer" in r for r in view().reasons), view().reasons
    routes["receiver"] = NoSources(live_store)      # /sources jedného producenta raz nevypovie
    remote.pump()
    assert not view().usable and any("duplicate_producer" in r for r in view().reasons), view().reasons
    assert bridge.export(near, "BookA", True, clock.t)[0] == []
    assert view().fixtures[0].markets[0].selections[0].price == 2.0      # číta sa len prvý vlastník
    routes["receiver"] = Loopback(live_store)
    remote.pump()
    assert not view().usable, "duplicita platí, kým ju úspešná odpoveď nevyvráti"
    clean = OddsStore(clock)                        # brána už "live" nevyrába
    clean.apply(snap([fix("pm", [winner3("w", 2.1, 3.4, 3.6)], 1000.0)], 1000.0, source="prematch-cdp"))
    routes["gateway"] = Loopback(clean)
    remote.pump()
    assert view().usable and view().fixtures[0].markets[0].selections[0].price == 2.0, view()
    assert [e.id for e in bridge.export(near, "BookA", True, clock.t)[0]] == ["BookA:lv"]


def test_wire_remote_rejects_different_source_identity() -> None:
    clock = Clock(1000.0)
    far, near = OddsStore(clock), OddsStore(clock)
    fx = fix("f1", [winner3("w", 2.1, 3.4, 3.6)], clock.t)
    far.apply(snap([fx], clock.t))
    far.apply(snap([replace(fx, id="other", live=True)], clock.t, book="BookB", source="live"))

    class Swapped(Loopback):
        swap = False

        def get(self, url, params=None, **kw):
            if self.swap and url.endswith("/changes"):
                params = {"bookmaker": "BookB", "source": "live"}
            return super().get(url, params=params, **kw)

    http = Swapped(far)
    info = BookmakerInfo("booka", "BookA", "BookA", "https://example.invalid")
    remote = runtime.Runner(wire.RemoteAdapter(info, "http://collector:8770", clock=clock, http=http), near)
    remote.pump()
    assert near.sources("BookA")[0].usable
    http.swap = True
    remote.pump()
    assert not near.sources("BookB")
    view = near.sources("BookA")[0]
    assert not view.usable and view.state == "source_mismatch" and not view.fixtures
    http.swap = False
    remote.pump()
    assert http.calls[-1][1]["after"] == ""
    view = near.sources("BookA")[0]
    assert view.usable and view.fixtures == (fx,)


def test_producer_lock() -> None:
    """Druhý proces s tou istou stávkovkou a režimom sa nespustí; iný režim/stávkovka áno."""
    import subprocess
    import sys
    from . import locks
    probe = ("import sys; from surebet.ingestion import locks\n"
             "try:\n    locks.hold(sys.argv[2], sys.argv[3], sys.argv[1])\nexcept SystemExit as e:\n"
             "    print(e); sys.exit(3)\n")
    root = Path(__file__).resolve().parents[2]
    with tempfile.TemporaryDirectory() as tmp:
        assert locks.hold("BookA", "prematch", "") is None                  # bez adresára = bez zámku
        try:
            path = locks.hold("BookA", "prematch", tmp)
            assert path is not None and path.read_text() == str(os.getpid())
            run_probe = lambda *a: subprocess.run([sys.executable, "-c", probe, tmp, *a], cwd=root,  # noqa: E731
                                                  capture_output=True, text=True, timeout=30)
            busy = run_probe("BookA", "prematch")
            assert busy.returncode == 3 and str(os.getpid()) in busy.stdout, busy
            assert run_probe("BookA", "live").returncode == 0
            assert run_probe("BookB", "prematch").returncode == 0
            try:
                locks.hold("BookA", "both", tmp)
            except ValueError:
                pass
            else:
                raise AssertionError("neznámy režim musí zlyhať")
        finally:
            locks.release_all()
        assert run_probe("BookA", "prematch").returncode == 0                # po uvoľnení voľné


def test_runner_locks_only_producers() -> None:
    """Scanner ako čitateľ exportu nedrží zámok producenta (inak by zhodil bránu/receiver tej stávkovky);
    s INGEST_REQUIRE_REMOTE sa natívny adaptér bez INGEST_REMOTE v scanneri vôbec nespustí. Zámky berie
    z režimov postaveného adaptéra (konfigurácia): FORTUNA_LIVE=0 / TIPOS_LIVE_SEC=0 nesmie držať LIVE
    zámok, ten patrí LIVE receiveru tej istej stávkovky (zámky kľúčované stávkovkou – Tipos, FortunaSK)."""
    from .. import config
    from . import locks
    saved = (config.INGEST_LOCK_DIR, config.INGEST_REMOTE, config.INGEST_REQUIRE_REMOTE, config.FORTUNA_LIVE,
             config.TIPOS_LIVE_SEC, dict(runtime._RUNNERS))
    real_hold = locks.hold
    with tempfile.TemporaryDirectory() as tmp:
        try:
            config.INGEST_LOCK_DIR, config.INGEST_REMOTE, config.INGEST_REQUIRE_REMOTE = tmp, {}, True
            runtime._RUNNERS.clear()
            r = runtime.runner("nike")                       # build() = RemoteAdapter na CDP bránu
            assert isinstance(r.adapter, wire.RemoteAdapter) and not list(Path(tmp).glob("*.lock"))
            try:
                runtime.runner("fortuna")                    # natívny producent by bežal v scanneri
            except SystemExit as e:
                assert "INGEST_REQUIRE_REMOTE" in str(e)
            else:
                raise AssertionError("INGEST_REQUIRE_REMOTE=1 musí odmietnuť adaptér v procese")
            assert "fortuna" not in runtime._RUNNERS and not list(Path(tmp).glob("*.lock"))
            config.INGEST_REQUIRE_REMOTE = False
            requested = []
            locks.hold = lambda bm, mode, d=None: requested.append((bm, mode))    # len zámky, ktoré si runner vypýta
            config.FORTUNA_LIVE = False
            runtime.runner("fortuna")
            assert runtime.registry.infos()["fortuna"].live                       # statické INFO LIVE hlási
            assert requested == [("FortunaSK", "prematch")], requested            # adaptér LIVE nevyrába
            config.TIPOS_LIVE_SEC = 0.0
            runtime.runner("tipos")
            assert requested == [("FortunaSK", "prematch"), ("Tipos", "prematch")], requested
            config.TIPOS_LIVE_SEC = 3.0
            runtime._RUNNERS.clear()
            requested.clear()
            runtime.runner("tipos")
            assert requested == [("Tipos", "prematch"), ("Tipos", "live")], requested
        finally:
            locks.hold = real_hold
            locks.release_all()
            config.INGEST_LOCK_DIR, config.INGEST_REMOTE, config.INGEST_REQUIRE_REMOTE = saved[:3]
            config.FORTUNA_LIVE, config.TIPOS_LIVE_SEC = saved[3], saved[4]
            runtime._RUNNERS.clear()
            runtime._RUNNERS.update(saved[5])


def test_wire_http() -> None:
    """Skutočný HTTP server na localhoste (náhodný port) vrátane tokenu."""
    import requests
    now = time.time()
    far = OddsStore()
    far.apply(snap([fix("f1", [winner3("w", 2.1, 3.4, 3.6)], now)], now))
    server = wire.serve(far, port=0, token="s3cret")
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}"
        assert requests.get(url + "/odds/v1/sources", timeout=5).status_code == 403
        assert requests.get(url + "/healthz", timeout=5).json() == {"ok": True}    # bez tokenu, bez kurzov
        info = BookmakerInfo("booka", "BookA", "BookA", "https://example.invalid")
        near = OddsStore()
        runtime.Runner(wire.RemoteAdapter(info, url, token="s3cret"), near).pump()
        assert [f.id for f in near.sources("BookA")[0].fixtures] == ["f1"] and near.sources("BookA")[0].usable
        bad = OddsStore()
        runtime.Runner(wire.RemoteAdapter(info, url, token="wrong"), bad).pump()
        assert bad.sources("BookA") == []
    finally:
        server.shutdown()
        server.server_close()
    try:
        wire.serve(far, host="0.0.0.0", port=0)
    except SystemExit:
        pass
    else:
        raise AssertionError("export mimo localhost bez tokenu musí byť odmietnutý")


def test_wire_boost_feedback() -> None:
    """Spätná väzba scanner -> producent (POST /odds/v1/boost): s tokenom, ohraničená, na pozadí; producent bez nej
    (brána, receiver), visiaci ani nedostupný producent sken ani ďalších producentov nezdržia (visiaci je prvý:
    postupné doručovanie by čakalo jeho 2 s timeout), pomalé ani hlboko vnorené telo nedrží vlákno servera
    a stop() adaptéra ukončí jeho boost vlákna; boost po stop() nič nespustí až do ďalšieho start()."""
    import socket
    import threading
    import requests
    got = []
    server = wire.serve(OddsStore(), port=0, token="s3cret", boost=lambda book, ids: got.append((book, ids)))
    plain = wire.serve(OddsStore(), port=0, boost=lambda book, ids: got.append((book, ids)))
    hang = socket.create_server(("127.0.0.1", 0))           # spojenie prijme (backlog), nikdy neodpovie

    def until(cond) -> bool:
        deadline = time.monotonic() + 5
        while not cond() and time.monotonic() < deadline:
            time.sleep(0.01)
        return cond()

    read_sec = wire.BOOST_READ_SEC
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}"
        no_token_url = f"http://127.0.0.1:{plain.server_address[1]}/odds/v1"
        assert requests.get(no_token_url + "/sources", timeout=5).status_code == 200
        anonymous = requests.post(no_token_url + "/boost", json={"bookmaker": "BookA", "fixtures": ["f0"]},
                                  timeout=5)
        assert anonymous.status_code == 403 and not got, anonymous.text
        info = BookmakerInfo("booka", "BookA", "BookA", "https://example.invalid")
        adapters = []

        def remote(u, token="s3cret"):
            adapters.append(wire.RemoteAdapter(info, u, token=token))
            return adapters[-1]

        slow = f"http://127.0.0.1:{hang.getsockname()[1]}"
        both = f"{slow}|{url}|http://127.0.0.1:{plain.server_address[1]}|http://127.0.0.1:9"
        started = time.monotonic()
        remote(both).boost({"f2", "f1"})
        assert time.monotonic() - started < 0.5                 # sken nečaká na visiaceho producenta
        assert until(lambda: got) and got == [("BookA", ["f1", "f2"])], got
        assert time.monotonic() - started < 1.5                 # druhý producent nečaká na prvého
        remote(url, token="wrong").boost({"f3"})
        remote(url).boost([f"f{i:04d}" for i in range(500)])
        assert until(lambda: len(got) == 2) and len(got[1][1]) == wire.MAX_BOOST_IDS, [len(g[1]) for g in got]
        bad = requests.post(url + "/odds/v1/boost", data=b'{"bookmaker": "BookA", "fixtures": [1]}',
                            headers={wire.TOKEN_HEADER: "s3cret"}, timeout=5)
        assert bad.status_code == 400 and len(got) == 2
        deep = requests.post(url + "/odds/v1/boost", data=b"[" * 30_000 + b"]" * 30_000,   # pod MAX_BOOST_BODY
                             headers={wire.TOKEN_HEADER: "s3cret"}, timeout=5)
        assert deep.status_code == 400 and len(got) == 2
        wire.BOOST_READ_SEC = 0.3
        with socket.create_connection(server.server_address, timeout=5) as conn:   # telo nikdy nedorazí celé
            conn.sendall(b"POST /odds/v1/boost HTTP/1.1\r\nHost: x\r\nX-Odds-Token: s3cret\r\n"
                         b"Content-Length: 100\r\n\r\n{\"bookmaker\"")
            started = time.monotonic()
            reply = conn.recv(200)
        assert reply.startswith(b"HTTP/1.0 400") and time.monotonic() - started < 3, reply
        assert len(got) == 2
        for adapter in adapters:
            adapter.stop()
        boosting = lambda: [t.name for t in threading.enumerate() if t.name == "boost-booka"]
        assert until(lambda: not boosting()), boosting()  # visiaci POST dobehne po BOOST_TIMEOUT a vlákno skončí
        last = adapters[-1]
        last.boost({"f9"})                                  # po stop() nič neodíde ani sa nespustí vlákno
        assert not boosting()
        last.start()
        last.boost({"f10"})
        assert until(lambda: len(got) == 3) and got[2] == ("BookA", ["f10"]), got
        last.stop()
        assert until(lambda: not boosting()), boosting()
    finally:
        wire.BOOST_READ_SEC = read_sec
        hang.close()
        for s in (server, plain):
            s.shutdown()
            s.server_close()


def test_wire_large_vector_line() -> None:
    """Veľký detail ostáva jedným riadkom aj pri zmiešanej delte a širokom Unicode."""
    import tracemalloc

    markets = tuple(winner3(str(i), 2., 3., 4., extra={"text": "Žilina 🏒", "nested": [None, "]}\n"]})
                    for i in range(513))
    f = fix("f", markets, 100.)
    batch = snap([f], 100.)
    sent, received = {}, {}
    trace = not tracemalloc.is_tracing()
    if trace:
        tracemalloc.start()
    try:
        header, line = wire.vectors.encode(batch, sent)
        if trace:
            # Aj s indexom a výslednými bajtmi musí byť špička pod cenou samotného
            # štvorbajtového Unicode reťazca celého detailu a jeho UTF-8 kópie.
            _, peak = tracemalloc.get_traced_memory()
            assert peak < 4 * len(line), (peak, len(line))
    finally:
        if trace:
            tracemalloc.stop()

    assert line.endswith(b"\n") and line.count(b"\n") == 1
    decoded = wire.vectors.decode(json.loads(header), [json.loads(line)], received)
    assert to_json(decoded) == to_json(batch)

    changed = winner3("256", 2.5, 3., 4.)
    updated = replace(f, markets=(*reversed(markets[257:]), changed, *reversed(markets[:256])))
    update = delta(101., 2, 1, [updated])
    header, line = wire.vectors.encode(update, sent)
    row = json.loads(line)
    assert [m[0] if isinstance(m, list) else m["id"] for m in row["markets"]] == [
        *range(512, 256, -1), "256", *range(255, -1, -1)]
    decoded = wire.vectors.decode(json.loads(header), [row], received)
    assert to_json(decoded) == to_json(update)

    # Chyba v poslednom bloku nesmie prepustiť ani začiatok riadka.
    invalid = replace(markets[-1], extra={"price": float("nan")})
    stream = wire.vectors.encode(snap([fix("f", (*markets[:-1], invalid), 100.)], 100.), {})
    next(stream)  # hlavička dávky
    try:
        next(stream)
    except ValueError:
        pass
    else:
        raise AssertionError("Neplatný detail sa začal odosielať")


def test_wire_vector_finishes_each_fixture_once() -> None:
    """Výstupom je inicializovaný zápas z riadka, bez ďalšej kópie všetkých polí."""
    from unittest.mock import patch

    a = winner3("a", 2., 3., 4., confirmed_at=100., extra={"nested": [True]})
    b = replace(a, id="b")
    f = fix("f", (a, b), 100., refs={"match": "001"}, participant_ids=("home", "away"))
    changed = winner3("c", 2.5, 3., 4.)
    moved = replace(a, confirmed_at=101., observed_at=101., transport="rest")
    updated = replace(f, markets=(b, moved, changed), confirmed_at=101.)
    sent, basis = {}, {}

    def read(batch):
        response = requests.Response()
        response.headers["Content-Type"] = wire.vectors.MEDIA
        response._content = b"".join(wire.vectors.encode(batch, sent)) + b"null\n"
        response._content_consumed = True
        initialized = []
        init = Fixture.__post_init__

        def track(fx):
            init(fx)
            initialized.append(id(fx))

        with patch.object(Fixture, "__post_init__", track):
            decoded, size = wire.decode_changes(response, basis=basis)
        assert size == len(response.content)
        assert b"".join(iter_json(decoded)) == b"".join(iter_json(batch))
        assert initialized == [id(fx) for fx in decoded.fixtures]
        assert all(basis[fx.id] is fx.markets for fx in decoded.fixtures)
        return decoded.fixtures[0]

    before = read(snap([f, fix("empty", (), 100.)], 100.))
    after = read(delta(101., 2, 1, [updated]))
    assert before is not after and before.markets[0].confirmed_at == 100.
    assert after.markets[0] is before.markets[1]
    assert after.markets[1] is not before.markets[0]
    assert after.markets[1].selections is before.markets[0].selections
    assert after.markets[1].extra is before.markets[0].extra


def test_wire_vector_roundtrip_fixed_seed() -> None:
    """Fixný seed: snímka, delty s hitom aj zmenený trh musia po dekódovaní dať tie isté bajty.
    Základ odosielateľa drží len 16-bajtové odtlačky, základ príjemcu samotné trhy."""
    import random

    rng = random.Random(20261230)
    sent, received = {}, {}

    def market(i: int) -> Market:
        at = 5000.0 + rng.choice((0., .5, 1., 3.))
        extra = ({"note": rng.choice(("Žilina 🏒", "Áno", "x")),
                  "nested": [rng.choice((0, 1.5, True, None)), 2 ** 70 + i]} if rng.random() < .4 else None)
        kw = dict(observed_at=at, confirmed_at=None if rng.random() < .3 else at,
                  transport=rng.choice(("wire", "rest", "ws")), status=rng.choice((OPEN, CLOSED, SUSPENDED)),
                  **({"extra": extra} if extra is not None else {}))
        if rng.random() < .5:
            return winner3(f"m{i}", rng.uniform(1.01, 12.), rng.uniform(1.01, 12.), rng.uniform(1.01, 12.),
                           type_id=rng.choice(("", "1x2")), **kw)
        return two(f"m{i}", Semantics(TOTALS, 2, unit="goals", line=rng.choice((1, 1., -0., 0, 2.5))),
                   rng.uniform(1.01, 12.), rng.uniform(1.01, 12.), **kw)

    def transfer(batch: Batch) -> None:
        chunks = list(vectors.encode(batch, sent))
        header, *rows = [json.loads(chunk) for chunk in chunks]
        assert all(chunk.endswith(b"\n") and chunk.count(b"\n") == 1 for chunk in chunks[1:]), "riadok na zápas"
        assert all(type(k) is bytes and len(k) == 16 and type(v) is int
                   for index in sent.values() for k, v in index.items()), "odtlačok 16 B -> index"
        decoded = vectors.decode(header, rows, received)
        assert to_json(decoded) == to_json(batch)
        assert b"".join(iter_json(decoded, framed=True)) == b"".join(iter_json(batch, framed=True))
        assert all(type(m) is Market for ms in received.values() for m in ms), "základ príjemcu = trhy"

    fixtures = {f"f{i}": fix(f"f{i}", (), 5000., refs={"match": f"{i:03d}"}) for i in range(3)}
    for round_ in range(8):
        for fid, fx in fixtures.items():
            fixtures[fid] = replace(fx, confirmed_at=5000. + round_,
                                    markets=tuple(market(i) for i in range(rng.randrange(0, 5))))
        transfer(snap(list(fixtures.values()), 5000. + round_) if round_ == 0 else
                 delta(5000. + round_, round_ + 1, round_, list(fixtures.values())))
    assert set(received) == {"f0", "f1", "f2"} and any(received.values())

    # zmenený trh ide celý, nezmenený ostáva referenciou – deterministicky, bez ohľadu na seed
    fixed = fix("fz", [winner3("z0", 2., 3., 4.), winner3("z1", 2.1, 3.1, 4.1)], 5000.)
    transfer(snap([fixed], 5000.))
    touched = replace(fixed.markets[1], status=CLOSED, observed_at=5100.)
    changed = delta(5100., 99, 98, [replace(fixed, markets=(fixed.markets[0], touched), confirmed_at=5100.)])
    chunks = [json.loads(chunk) for chunk in vectors.encode(changed, sent)]
    assert [type(m) for m in chunks[1]["markets"]] == [list, dict], chunks[1]["markets"]
    assert to_json(vectors.decode(chunks[0], chunks[1:], received)) == to_json(changed)

    # obojstranná strata základu: ďalší upsert ide celý; referencia bez základu sa nesmie aplikovať
    sent.clear()
    received.clear()
    whole = delta(5200., 5, 4, [replace(fixed, markets=(market(0), market(1)), confirmed_at=5200.)])
    assert [type(m) for m in [json.loads(chunk) for chunk in vectors.encode(whole, {})][1]["markets"]] == [dict, dict]
    transfer(whole)
    kept = winner3("k", 2., 3., 4.)
    transfer(snap([fix("fk", [kept], 5300.)], 5300.))
    referenced = [json.loads(chunk) for chunk in vectors.encode(
        delta(5301., 2, 1, [fix("fk", [kept], 5301.)]), sent)]
    assert type(referenced[1]["markets"][0]) is list
    try:
        vectors.decode(referenced[0], referenced[1:], {})
    except ContractError:
        pass
    else:
        raise AssertionError("referencia bez základu sa aplikovala")


def test_wire_delta_before_projection() -> None:
    """Čas ani transport nevstupujú do verzie pri odkaze, a to aj v druhom bloku."""
    import marshal
    from unittest.mock import patch
    from . import contract as c

    markets = tuple(winner3(f"reuse-{i}", 2., 3., 4., extra={"evidence": [i]}) for i in range(65))
    basis = {}
    list(vectors.encode(snap([fix("f", markets, 100.)], 100.), basis))
    touched = tuple(replace(m, observed_at=101., confirmed_at=100.5, transport="ws") for m in markets)
    batch = delta(101., 2, 1, [fix("f", touched, 101.)])
    project, dumps = c._market_out, marshal.dumps
    projected = []

    def track(market, compact):
        projected.append(market.id)
        return project(market, compact)

    def content_only(value, *args):
        assert value != (101., 100.5, "ws"), "full fragment version on a reference"
        return dumps(value, *args)

    with patch.object(c, "_market_out", track), patch.object(marshal, "dumps", content_only):
        _, line = vectors.encode(batch, basis)
        assert json.loads(line)["markets"] == [[i, 101., 100.5, "ws"] for i in range(65)]
        assert not projected
        touched[-1].extra["evidence"].append(False)
        _, changed = vectors.encode(replace(batch, after=2, seq=3), basis)
        assert projected == ["reuse-64"]
        rows = json.loads(changed)["markets"]
        assert rows[:-1] == json.loads(line)["markets"][:-1]
        assert rows[-1]["extra"] == {"evidence": [64, False]}


def test_wire_alternating_formats_do_not_retain_bodies() -> None:
    """Tri formáty po sebe nesmú v procese nechať tri kópie údajov."""
    import tracemalloc

    markets = tuple(winner3(str(i), 2., 3., 4., extra={"text": "x" * 2048}) for i in range(1024))
    batch = snap([fix(str(i), markets[i:i + 32], 100.) for i in range(0, len(markets), 32)], 100.)
    trace = not tracemalloc.is_tracing()
    if trace:
        tracemalloc.start()
    try:
        for _ in range(2):
            for stream in (iter_json(batch), iter_json(batch, framed=True), vectors.encode(batch, {})):
                assert sum(map(len, stream)) > 2 << 20
        if trace:
            retained, _ = tracemalloc.get_traced_memory()
            assert retained < 2 << 20, retained
    finally:
        if trace:
            tracemalloc.stop()


def test_wire_wide_json_projection_is_bounded() -> None:
    """Široký riadok nesmie držať naraz všetky projekcie trhov a ich kópie."""
    import tracemalloc

    markets = tuple(winner3(str(i), 2., 3., 4.) for i in range(2048))
    batch = snap([fix("f", markets, 100.)], 100.)
    want = json.dumps(to_json(batch), ensure_ascii=False, separators=(",", ":")).encode()
    trace = not tracemalloc.is_tracing()
    if trace:
        tracemalloc.start()
    try:
        chunks = list(iter_json(batch))
        if trace:
            _, peak = tracemalloc.get_traced_memory()
            assert peak < 3 * len(want), (peak, len(want))
        assert len(chunks) == 3 and b"".join(chunks) == want
    finally:
        if trace:
            tracemalloc.stop()


def test_wire_number_and_mapping_boundaries() -> None:
    """Presné bajty JSON vrátane čísel mimo spoločného rozsahu a zmeny vnoreného slovníka."""
    from . import contract as c

    market = winner3("bounded", 2., 3., 4., extra={"v": [0]})
    batch = snap([fix("f", (market,), 100.)], 100.)
    for value in (True, 1, 1., -0., 0., 1e-4, 1e-5, -1e-6, 1e16, 2 ** 80, {3: "x"}, "x" * 80000,
                  {"nested": (True, "Ž\n😀", 1.2345678901234567)}):
        market.extra["v"][0] = value
        want = json.dumps(to_json(batch), ensure_ascii=False, separators=(",", ":")).encode()
        assert b"".join(iter_json(batch)) == want
        row = c._fixture_out(batch.fixtures[0], compact=True)
        assert list(iter_json(batch, framed=True))[1] == (
            json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        vectors._reorder_market_row(row["markets"][0])
        assert list(vectors.encode(batch, {}))[1] == (
            json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    for value in (float("nan"), float("inf"), -float("inf")):
        market.extra["v"][0] = value
        for stream in (iter_json(batch), iter_json(batch, framed=True), vectors.encode(batch, {})):
            next(stream)
            try:
                next(stream)
            except ValueError:
                pass
            else:
                raise AssertionError("neplatný trh sa dostal na drôt")
    for extra in ({}, types.MappingProxyType({})):
        f = fix("f", (replace(market, extra=extra),), 100.)
        _, row, _ = iter_json(snap([f], 100.), framed=True)
        assert ("extra" in json.loads(row)["markets"][0]) == (type(extra) is not dict)

    basis = {}
    for now in (100., 101.):
        tagged = replace(market.selections[0], extra=c._Stamp(now))
        m = replace(market, selections=(tagged, *market.selections[1:]), extra={})
        update = snap([fix("f", (m,), now)], now)
        for line in (list(iter_json(update, framed=True))[1], list(vectors.encode(update, basis))[1]):
            assert json.loads(line)["markets"][0]["selections"][0]["extra"] == {"confirmed_at": now}


def test_wire_market_changed_while_encoding() -> None:
    """Zmena cudzieho trhu v tom istom bloku nesmie uložiť základ ani dokončiť riadok."""
    from unittest.mock import patch
    from . import contract as c

    original = c._market_out
    market = winner3("race", 2., 3., 4., extra={"nested": [0]})
    other = winner3("other", 2., 3., 4.)
    batch = snap([fix("f", (market, other), 100.)], 100.)

    def concurrent_update(m, compact):
        if m is trigger:
            market.extra["nested"][0] += 1
        return original(m, compact)

    for trigger in (market, other):
        basis = {}
        with patch.object(c, "_market_out", concurrent_update):
            stream = vectors.encode(batch, basis)
            next(stream)
            try:
                next(stream)
            except ValueError:
                pass
            else:
                raise AssertionError("zmena počas projekcie vytvorila neplatný základ")
            assert not basis


def test_wire_json_checked_values_are_private() -> None:
    """Po kontrole dát nesmie neskorý zápis zaviesť do enkodéra NaN (orjson ho mení na null)."""
    from unittest.mock import patch
    from . import fragments

    if fragments.orjson is None:
        return
    encode = fragments.orjson.dumps
    evidence = {"nested": [{"proof": 1.5}]}
    market = winner3("proof", 2., 3., 4., extra=evidence)
    batch = snap([fix("f", (market,), 100.)], 100.)

    def concurrent_write(row):
        evidence["nested"][0]["proof"] = float("nan")
        return encode(row)

    for framed in (False, True):
        evidence["nested"][0]["proof"] = 1.5
        with patch.object(fragments.orjson, "dumps", concurrent_write):
            _, line, _ = iter_json(batch, framed=framed)
            assert json.loads(line)["markets"][0]["extra"]["nested"][0]["proof"] == 1.5


def test_wire_market_fragments_match_uncached_stream() -> None:
    """Porovnanie s pôvodnou projekciou celých riadkov vrátane stavu dvoch čitateľov."""
    from . import contract as c

    encode = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode

    def reference(batch, mode, basis):
        head = encode(c._batch_out(batch))
        yield (head[:-1] + ',"fixtures":[' if mode == "json" else head + "\n").encode()
        for fid in batch.removed:
            basis.pop(fid, None)
        for n, f in enumerate(batch.fixtures):
            row = c._fixture_out(f, compact=mode != "json")
            if mode == "vector":
                prev, current = basis.get(f.id, {}), {}
                for i, m in enumerate(f.markets):
                    key = vectors._market_key(m)
                    pos = prev.get(key)
                    row["markets"][i] = ([pos, m.observed_at, m.confirmed_at, m.transport] if pos is not None
                                         else vectors._reorder_market_row(row["markets"][i]))
                    current[key] = i
                basis[f.id] = current
            yield (("," if n and mode == "json" else "") + encode(row) + ("" if mode == "json" else "\n")).encode()
        if mode != "vector":
            yield b"]}" if mode == "json" else b"null\n"

    for book in ("BookA", "BookB"):
        bases = {reader: ({}, {}) for reader in ("fast", "slow")}
        a = winner3("a", 2., 3., 4., extra={"book": book, "nested": [{"x": 0., "y": True}]})
        b = two("b", Semantics(TOTALS, 2, unit="goals", line=-0.), 1.8, 2.1, transport="ws")
        proof = b.selections[0].extra
        proof["evidence"] = [1]
        f = fix("f", (a, b), 100., extra={"header": "Ž\n😀"})

        def check(batch):
            for mode in ("json", "ndjson", "full", "fast", "slow"):
                if mode == "slow" and batch.seq % 2 == 0:
                    continue
                expected, sent = bases.get(mode, ({}, {}))
                if batch.kind == SNAPSHOT:
                    expected.clear()
                    sent.clear()
                if mode in ("json", "ndjson"):
                    want = list(reference(batch, mode, {}))
                    got = list(iter_json(batch, framed=mode == "ndjson"))
                else:
                    update = (replace(batch, after=batch.seq - 2)
                              if mode == "slow" and batch.kind == DELTA else batch)
                    want = list(reference(update, "vector", expected))
                    got = list(vectors.encode(update, sent))
                    assert sent == expected
                assert got == want, (book, batch.seq, mode)
                assert hashlib.sha256(b"".join(got)).digest() == hashlib.sha256(b"".join(want)).digest()

        check(snap([f, fix("empty", (), 100.)], 100., book=book))
        nested = a.extra["nested"][0]
        nested["x"] = -0.
        check(delta(101., 2, 1, [f], book=book))
        nested["x"] = nested.pop("x")  # zmena poradia bez zmeny rovnosti dict
        proof["evidence"][0] = True
        check(delta(102., 3, 2, [f], book=book))
        proof["evidence"][0] = 1.
        moved = replace(f, markets=(b, a), confirmed_at=103.)
        check(delta(103., 4, 3, [moved], book=book))
        timed = replace(a, observed_at=104., confirmed_at=104., transport="rest")
        check(delta(104., 5, 4, [replace(f, markets=(timed,))], book=book))
        changed = replace(b, source_ts=105., max_age=1., selections=b.selections[::-1],
                          semantics=replace(b.semantics, line=0.))
        check(delta(105., 6, 5, [replace(f, markets=(changed, timed))], book=book))
        check(delta(106., 7, 6, removed=("f",), book=book))
        check(delta(107., 8, 7, [f], removed=("f",), book=book))
        check(snap([moved], 108., book=book, epoch="new"))


def test_wire_vector_reference_boundaries() -> None:
    """Hranice referenčného riadka `[pos, observed_at, confirmed_at, transport]` a bloku trhov:
    dokumentované neplatné vstupy sú `ContractError`, platné hranice sa dekódujú presne."""
    a = winner3("m0", 2., 3., 4., observed_at=100., confirmed_at=100., transport="wire")
    b = two("m1", Semantics(TOTALS, 2, unit="goals", line=2.5), 1.9, 1.9, observed_at=100., transport="rest")
    f = fix("f", (a, b), 100.)
    full = to_json(snap([f], 100.))
    header, row = {k: v for k, v in full.items() if k != "fixtures"}, full["fixtures"][0]

    def decode(row_markets):
        return vectors.decode(header, [{**row, "markets": row_markets}], {"f": f.markets})

    for label, bad in {
        "krátky riadok": [0, 100., 100.],
        "dlhý riadok": [0, 100., 100., "wire", 0],
        "bool namiesto indexu": [True, 100., 100., "wire"],
        "float namiesto indexu": [0., 100., 100., "wire"],
        "záporný index": [-1, 100., 100., "wire"],
        "index za koncom": [2, 100., 100., "wire"],
        "nan observed_at": [0, float("nan"), 100., "wire"],
        "inf confirmed_at": [0, 100., float("inf"), "wire"],
        "bool observed_at": [0, True, 100., "wire"],
        "transport nie je reťazec": [0, 100., 100., 1],
    }.items():
        try:
            decode([bad])
        except ContractError as e:
            assert str(e) == "Neplatný odkaz na trh", (label, e)
        else:
            raise AssertionError(f"prijatý neplatný riadok: {label}")

    for label, bad in {"chýba markets": {k: v for k, v in row.items() if k != "markets"},
                       "markets nie je zoznam": {**row, "markets": {"0": 0}},
                       "riadok nie je objekt": ["0"]}.items():
        try:
            vectors.decode(header, [bad], {"f": f.markets})
        except ContractError as e:
            assert str(e) == "Chýba vektor trhov", (label, e)
        else:
            raise AssertionError(f"prijatý neplatný riadok: {label}")

    # platné hranice: prvý aj posledný trh; nezmenený trh sa znovupoužije, zmenený sa vytvorí znova
    for pos in (0, len(f.markets) - 1):
        m = f.markets[pos]
        assert decode([[pos, m.observed_at, m.confirmed_at, m.transport]]).fixtures[0].markets[0] is m
        moved = decode([[pos, m.observed_at + .5, m.confirmed_at, m.transport]]).fixtures[0].markets[0]
        assert moved is not m and moved.observed_at == m.observed_at + .5

    # hranica bloku 64/65 trhov: stále jeden riadok, hit v druhom bloku má index >= 64
    for count in (vectors._MARKETS_PER_BLOCK, vectors._MARKETS_PER_BLOCK + 1):
        markets = [winner3(f"b{i}", 2., 3., 4.) for i in range(count)]
        big = fix("big", markets, 100.)
        sent, received = {}, {}
        chunks = list(vectors.encode(snap([big], 100.), sent))
        assert len(chunks) == 2 and chunks[1].count(b"\n") == 1 and len(json.loads(chunks[1])["markets"]) == count
        assert to_json(vectors.decode(json.loads(chunks[0]), [json.loads(chunks[1])], received)) == to_json(snap([big], 100.))
        changed = [replace(markets[-1], status=CLOSED, observed_at=101.)] + list(markets[:-1])
        d = delta(101., 2, 1, [fix("big", changed, 101.)])
        rows = list(vectors.encode(d, sent))
        marks = json.loads(rows[1])["markets"]
        assert type(marks[0]) is dict and sum(type(m) is list for m in marks) == count - 1, count
        assert to_json(vectors.decode(json.loads(rows[0]), [json.loads(rows[1])], received)) == to_json(d)


def test_wire_read_changes_vector_base_boundaries() -> None:
    """`read_changes` prijme vektor len s platným základom a kurzorom: chýbajúci či zdeformovaný
    token, cudzí základ, snímka s vlastným základom, cudzia identita aj nadväznosť mimo kurzora
    sú `ContractError`; platný prenos uloží nový token a základ viazaný na kurzor."""
    f = fix("f", [winner3("m0", 2., 3., 4.), winner3("m1", 2.1, 3.1, 4.1)], 100.)
    sent = {}
    body = b"".join(vectors.encode(snap([f], 100.), sent)) + b"null\n"
    token = "a" * 32

    class Http:
        """`requests.get` bez siete: telo a hlavičky pripraví test, hlavičky požiadavky sa zaznamenajú."""

        def __init__(self, media, headers, payload):
            self.media, self.headers, self.payload, self.seen = media, headers, payload, []

        def get(self, url, params=None, headers=None, timeout=None, stream=False):
            self.seen.append(dict(headers or {}))
            r = requests.Response()
            r.status_code = 200
            r.headers["Content-Type"] = self.media
            r.headers.update(self.headers)
            r._content, r._content_consumed = self.payload, True
            return r

    url, params = "http://collector/odds/v1/changes", {"bookmaker": "BookA", "source": "prematch",
                                                       "epoch": "", "after": ""}

    def read(media=vectors.MEDIA, headers=None, payload=body, params=params, cache=None):
        return wire.read_changes(Http(media, headers or {}, payload), url, dict(params), {}, 5,
                                 reader="scanner", cache={} if cache is None else cache)

    for label, headers in {"chýba token": {}, "krátky token": {vectors.HEADER: "-:abc"},
                           "31 znakov": {vectors.HEADER: "-:" + "a" * 31},
                           "token nie je hex": {vectors.HEADER: "-:" + "g" * 32}}.items():
        try:
            read(headers=headers)
        except ContractError as e:
            assert str(e) == "Chýba základ vektora trhov", (label, e)
        else:
            raise AssertionError(f"prijatý vektor bez základu: {label}")

    # základ, ktorý drží čitateľ, sa musí zhodovať s tým, na ktorý producent nadväzuje
    try:
        read(headers={vectors.HEADER: "f" * 32 + ":" + token},
             cache={("BookA", "prematch"): (url, "", "", "e" * 32, {})})
    except ContractError as e:
        assert str(e) == "Chýba základ vektora trhov", e
    else:
        raise AssertionError("cudzí základ sa použil")

    # snímka s vlastným základom: čitateľ žiadal prvý prenos, producent poslal nadväznosť
    try:
        read(headers={vectors.HEADER: "e" * 32 + ":" + token},
             cache={("BookA", "prematch"): (url, "", "", "e" * 32, {})})
    except ContractError as e:
        assert str(e) == "Nesúhlasí kurzor vektora trhov", e
    else:
        raise AssertionError("snímka sa prijala ako delta")

    # platný prenos: token sa uloží k základu; nadväznosť pošle práve ten token a kurzor
    cache = {}
    got, size = read(headers={vectors.HEADER: "-:" + token}, cache=cache)
    assert got.kind == SNAPSHOT and got.fixtures[0].id == "f" and size == len(body)
    stored = cache[("BookA", "prematch")]
    assert stored[:3] == (url, "e1", 1) and stored[3] == token and stored[4]["f"] == got.fixtures[0].markets
    db = b"".join(vectors.encode(delta(101., 2, 1, [f]), sent)) + b"null\n"
    http = Http(vectors.MEDIA, {vectors.HEADER: token + ":" + "b" * 32}, db)
    again, _ = wire.read_changes(http, url, {"bookmaker": "BookA", "source": "prematch", "epoch": "e1",
                                             "after": 1}, {}, 5, reader="scanner", cache=cache)
    assert http.seen[0][vectors.HEADER] == "scanner:" + token
    assert again.kind == DELTA and cache[("BookA", "prematch")][3] == "b" * 32
    assert cache[("BookA", "prematch")][4] is stored[4]      # základ patrí kurzoru, nie odpovedi

    # nadväznosť mimo kurzora: delta s `after`, ktorý čitateľ nežiadal
    sent2 = {}
    list(vectors.encode(snap([f], 100.), sent2))
    db7 = b"".join(vectors.encode(delta(101., 2, 7, [f]), sent2)) + b"null\n"
    try:
        read(headers={vectors.HEADER: token + ":" + "b" * 32}, payload=db7,
             params={"bookmaker": "BookA", "source": "prematch", "epoch": "e1", "after": 1},
             cache={("BookA", "prematch"): (url, "e1", 1, token, {"f": f.markets})})
    except ContractError as e:
        assert str(e) == "Nesúhlasí kurzor vektora trhov", e
    else:
        raise AssertionError("delta mimo kurzora sa prijala")

    # cudzia identita v hlavičke dávky
    other = Batch("BookB", "prematch", "e1", 1, SNAPSHOT, 100., OK, fixtures=(f,))
    try:
        read(headers={vectors.HEADER: "-:" + token}, payload=b"".join(vectors.encode(other, {})) + b"null\n")
    except ContractError as e:
        assert str(e) == "Nesúhlasí kurzor vektora trhov", e
    else:
        raise AssertionError("cudzia identita sa prijala")

    # vektor bez základu sa nesmie čítať ani priamym dekódovaním
    r = requests.Response()
    r.status_code, r._content, r._content_consumed = 200, body, True
    r.headers["Content-Type"] = vectors.MEDIA
    try:
        wire.decode_changes(r)
    except ContractError as e:
        assert str(e) == "Neočakávaný vektor trhov", e
    else:
        raise AssertionError("vektor sa dekódoval bez základu")


def test_wire_market_vector() -> None:
    """Oba čítače majú vlastný kurzor. Potvrdenie v store nesmie posunúť základ drôtu."""
    far = OddsStore(lambda: 100.)
    a = replace(winner3("a", 2., 3., 4.), confirmed_at=100., extra={"nested": [True]})
    b = replace(a, id="b")
    f = fix("f", [a, b], 100.)
    try:
        wire.vectors.decode(wire.to_json(snap([f], 100.)), (), {})
    except ContractError:
        pass
    else:
        raise AssertionError("Vektor zahodil zápasy z hlavičky snímky")
    assert far.apply(snap([f], 100.)).status == APPLIED
    server = wire.serve(far, port=0)
    url = f"http://127.0.0.1:{server.server_port}/odds/v1/changes"
    cursors = {}
    caches = {"scanner": {}, "inspector": {}}

    def pull(reader):
        epoch, after = cursors.get(reader, ("", ""))
        params = dict(bookmaker="BookA", source="prematch", epoch=epoch, after=after, mc="1")
        result, size = wire.read_changes(requests, url, params, {}, 5, reader=reader, cache=caches[reader])
        expected, full = wire.read_changes(requests, url, params, {}, 5)
        assert list(iter_json(result, framed=True)) == list(iter_json(expected, framed=True))
        if expected.market_confirmed:
            assert result.market_confirmed == (("f", "a", 101.),)
        cursors[reader] = result.epoch, result.seq
        return full - size

    try:
        pull("scanner")
        pull("inspector")
        assert far.apply(delta(101., 2, 1, market_confirmed=(("f", "a", 101.),))).status == APPLIED
        pull("scanner")
        changed = replace(b, extra={"nested": [1]})
        moved = replace(a, observed_at=102., confirmed_at=102., transport="rest")
        assert far.apply(delta(102., 3, 2, [replace(f, markets=(changed, moved))])).status == APPLIED
        for reader in caches:
            assert pull(reader) > 0
        s = replace(moved.selections[0], extra={"long_name": "zmena"})
        updated = replace(moved, selections=(s, *moved.selections[1:]))
        assert far.apply(delta(103., 4, 3, [replace(f, markets=(updated,))])).status == APPLIED
        pull("scanner")
        assert far.apply(delta(104., 5, 4, removed=("f",))).status == APPLIED
        assert far.apply(delta(105., 6, 5, [f])).status == APPLIED
        for reader in caches:
            assert pull(reader) <= 0
    finally:
        server.shutdown()
        server.server_close()


def test_wire_remote_adapter_vector_invalidation() -> None:
    """Scanner RemoteAdapter: základ vektorov (_vectors) je viazaný na kurzor – pri resync(), neplatnej
    dávke, cudzej identite aj odstránení/zmene producenta sa zahodí spolu s ním; platná duplicita
    a cudzie zdroje ostanú čítané. Reálna cesta read_changes -> vectors.decode cez atrapu Session nad
    wire.respond_http (serverové sloty ako wire.serve), bez siete."""

    class Handler:                       # atrapa BaseHTTPRequestHandler pre respond_http/vectors.send
        def __init__(self, headers):
            self.headers = headers
            self.wfile = io.BytesIO()
            self.response_headers = {}
            self.status = 0
            self.close_connection = False

        def send_response(self, code):
            self.status = code

        def send_header(self, name, value):
            self.response_headers[name] = value

        def end_headers(self):
            pass

    class FakeSession(requests.Session):
        """/odds/v1 obslúži skutočný wire.respond_http nad store producenta; truncate usekne odpoveď
        /changes (neplatná dávka), swap podstrčí iný source (cudzia identita)."""

        def __init__(self, stores):
            super().__init__()
            self.stores = stores
            self.slots = {base: {} for base in stores}     # serverové sloty vektorov (trvalé)
            self.truncate: set[str] = set()
            self.swap: dict[str, dict[str, str]] = {}
            self.requests: list[tuple[str, str, dict]] = []

        def get(self, url, params=None, headers=None, timeout=None, stream=None, **kw):
            base = next((b for b in self.stores if url.startswith(b + "/")), None)
            if base is None:
                raise requests.ConnectionError(url)
            path = url[len(base):]
            params = {k: str(v) for k, v in (params or {}).items()}
            self.requests.append((base, path, dict(params)))
            if path == "/odds/v1/changes":
                swap = self.swap.get(base, {})
                if params.get("source") in swap:
                    params["source"] = swap[params["source"]]
            handler = Handler(dict(headers or {}))
            code = wire.respond_http(handler, self.stores[base], path, params, vector_slots=self.slots[base])
            body = handler.wfile.getvalue()
            if path == "/odds/v1/changes" and base in self.truncate:
                assert body.endswith(b"null\n"), "vektorový prenos musí končiť null\\n"
                body = body[:-5]                          # neúplná dávka: decode skončí ContractError
            r = requests.Response()
            r.status_code = code
            r.headers = CaseInsensitiveDict(handler.response_headers)
            r._content, r._content_consumed, r.url = body, True, url
            return r

    now = [1000.0]
    p1, p2 = "http://p1.test", "http://p2.test"
    far1, far2 = OddsStore(lambda: now[0]), OddsStore(lambda: now[0])
    http = FakeSession({p1: far1, p2: far2})
    info = BookmakerInfo("booka", "BookA", "BookA", "https://example.invalid")
    adapter = wire.RemoteAdapter(info, f"{p1}|{p2}", http=http, clock=lambda: now[0])
    pair, other = ("BookA", "prematch"), ("BookA", "other")
    f = fix("f", [winner3("a", 2., 3., 4.)], now[0])
    g = fix("g", [winner3("b", 2., 3., 4.)], now[0])

    far1.apply(snap([f], now[0]))
    batches = list(adapter.stream())
    assert batches and pair in adapter._vectors and adapter._cursor.get("prematch") is not None
    assert "f" in adapter._vectors[pair][4]          # cache entry: (url, epoch, seq, token, basis)

    # resync(): kurzor aj základ sa zahodia – ďalší stream žiada plnú snímku a základ sa naplní nanovo
    adapter.resync("prematch")
    assert adapter._cursor["prematch"] is None and pair not in adapter._vectors
    http.requests.clear()
    now[0] += 1
    batches = list(adapter.stream())
    asked = [p[2] for p in http.requests
             if p[1] == "/odds/v1/changes" and p[2].get("source") == "prematch"]
    assert asked and all(p.get("epoch") == "" and p.get("after") == "" for p in asked)
    assert pair in adapter._vectors and "f" in adapter._vectors[pair][4]

    # druhý zdroj toho istého producenta: číta sa tiež a má vlastný základ
    far1.apply(snap([g], now[0], source="other"))
    now[0] += 1
    batches = list(adapter.stream())
    assert other in adapter._vectors and pair in adapter._vectors

    # cudzia identita: producent podstrčí iný zdroj -> ContractError; postihnutý pár sa vyčistí, cudzí nie
    http.swap[p1] = {"prematch": "other"}
    now[0] += 1
    batches = list(adapter.stream())
    assert adapter._cursor["prematch"] is None and pair not in adapter._vectors
    assert other in adapter._vectors and adapter._cursor.get("other") is not None
    del http.swap[p1]
    now[0] += 1
    batches = list(adapter.stream())
    assert pair in adapter._vectors

    # neplatná (useknutá) dávka: ContractError z decode vyčistí kurzor aj základ oboch zdrojov
    http.truncate.add(p1)
    now[0] += 1
    batches = list(adapter.stream())
    assert pair not in adapter._vectors and other not in adapter._vectors
    assert adapter._cursor["prematch"] is None and adapter._cursor["other"] is None
    http.truncate.discard(p1)
    now[0] += 1
    batches = list(adapter.stream())
    assert pair in adapter._vectors and other in adapter._vectors

    # duplicitný producent: ten istý zdroj na dvoch exportoch -> duplicate_producer; čítanie prvého
    # vlastníka pokračuje (kurzor aj základ sa vedú ďalej) – platná duplicita sa nesmie pokaziť
    far2.apply(snap([f], now[0]))
    now[0] += 1
    batches = list(adapter.stream())
    assert any(b.health.state == "duplicate_producer" for b in batches)
    assert pair in adapter._vectors and adapter._cursor.get("prematch") is not None
    assert other in adapter._vectors

    # odstránenie zdroja producentmi: zmena vlastníctva zahodí kurzor aj základ, ostatné zdroje ostanú
    far1.drop_source("BookA", "prematch")
    far2.drop_source("BookA", "prematch")
    now[0] += 1
    batches = list(adapter.stream())
    assert any(b.health.state == "source_removed" for b in batches)
    assert pair not in adapter._vectors and adapter._cursor.get("prematch") is None
    assert other in adapter._vectors and adapter._cursor.get("other") is not None


def test_wire_streams_snapshot_before_later_fixture_is_encoded() -> None:
    """Pomalý zápas nesmie zdržať doručenie už dostupného začiatku snímky."""
    import threading
    from collections.abc import Mapping
    from dataclasses import replace
    from http.client import HTTPConnection

    ready = threading.Event()

    class SlowExtra(Mapping):
        def __iter__(self):
            assert ready.wait(10)
            return iter(("note",))

        def __len__(self):
            return 1

        def __getitem__(self, key):
            assert key == "note"
            return "pôvodné údaje"

    now = 4000.0
    far = OddsStore(clock=lambda: now)
    first = fix("f1", [winner3("w", 2.1, 3.4, 3.6)], now)
    second = replace(first, id="f2", extra=SlowExtra())
    assert far.apply(snap([first, second], now)).status == APPLIED
    server = wire.serve(far, port=0)
    client = HTTPConnection(*server.server_address, timeout=2)
    try:
        client.request("GET", "/odds/v1/changes?bookmaker=BookA&source=prematch")
        response = client.getresponse()
        assert response.status == 200
        before = response.read(200)
        ready.set()
        data = json.loads(before + response.read())
        code, expected = wire.respond(far, "/odds/v1/changes", {"bookmaker": "BookA", "source": "prematch"})
        assert code == 200 and data == expected and data["fixtures"][1]["extra"]["note"] == "pôvodné údaje"
    finally:
        ready.set()
        client.close()
        server.shutdown()
        server.server_close()


def test_wire_compact_stream_preserves_native_data() -> None:
    """Úspora na opakovaných poliach nesmie meniť pozastavenie, čas, rolu ani natívne extra."""
    offered = tuple(sel(str(i), 2.15) for i in range(40))
    absent = Selection("x", "Nedostupný", None, SUSPENDED, extra={"rate": 0, "locked": False})
    markets = [Market("a", "Skóre", (*offered, absent), extra={"unconfirmed": True}),
               winner3("b", 2.1, 3.4, 3.6, status=CLOSED, confirmed_at=990.0, max_age=15.0,
                       note="", source_ts=0.0, type_id="0", transport="rest")]
    b = snap([fix("f", markets, 1000.0)], 1000.0)
    legacy = b"".join(iter_json(b))
    header, row, end = b"".join(iter_json(b, framed=True)).splitlines()
    assert end == b"null"
    restored = from_json(json.loads(header), fixture_stream=[json.loads(row)])
    # extra má compare=False, samotná rovnosť dávok by jeho stratu neodhalila.
    assert to_json(restored) == json.loads(legacy) == to_json(b)
    assert len(header) + len(row) + len(end) + 3 < len(legacy) * 0.85


def test_wire_nested_semantics_and_native_extras() -> None:
    """Kompaktný prúd nezmení čas, presnosť, význam častí ani pôvodné údaje výberov."""
    line = Semantics(TOTALS, 2, period="half1", scope=OVERTIME, unit="goals", line=0.5, side="away")
    combo = Semantics("combo", 6, parts=(W3, replace(line, side=None)))
    at = 1797160100.1234567
    extra = {"label": "Víťaz zápasu", "nested": [2**80 + 17, False, None, -0.0]}
    a = Selection("0001", "Áno", 1.0000000000000002, role="yes", extra=extra)
    b = Selection("0002", "Nie", None, CLOSED, extra={"label": extra["label"], "raw": 0})
    markets = [winner3(str(i), 2.0, 3.0, 4.0) for i in range(24)]
    markets.extend([Market("c", "Spolu", (a, b), semantics=combo, observed_at=at, confirmed_at=at,
                           source_ts=at - 0.01, max_age=13.75, extra=extra), two("d", line, 2.35, 3.6)])
    batch = snap([fix("f", markets, at)], at)
    plain = b"".join(iter_json(batch))
    head, row, end = iter_json(batch, framed=True)
    restored = from_json(json.loads(head), fixture_stream=[json.loads(row)])
    assert b"".join(iter_json(restored)) == plain
    assert to_json(restored) == to_json(batch)
    assert len(head + row + end) < len(plain) * 0.65


def test_wire_distinguishes_numeric_lines() -> None:
    # Rovnosť Pythonu nerozlišuje 1 od 1.0 ani zápornú nulu od kladnej.
    markets = [two(str(i), Semantics(TOTALS, 2, unit="goals", line=line), 2., 2.)
               for i, line in enumerate((1, 1., 0., -0., 1.0000000000000002, -1.))]
    batch = snap([fix("f", markets, 1000.)], 1000.)
    assert b"".join(iter_json(from_json(to_json(batch)))) == b"".join(iter_json(batch))


def test_wire_exact_native_numbers() -> None:
    """Široké natívne ID nie je float; hraničné ceny ani časy sa nesmú zaokrúhliť."""
    now = 1797160100.1234567
    m = winner3("w", 1.0000000000000002, 3.4, 4.5, confirmed_at=now)
    rows = [fix("a", [m], now, extra={"raw": [-0.0, 5e-324, None, 10**18 - 1, -(10**18 - 1)]}),
            fix("b", [m], now, extra={"raw": -(2**63) - 1}),
            fix("c", [m], now, extra={"raw": [2**64, 2**80 + 17, False]})]
    b = snap(rows, now)
    response = requests.Response()
    response.headers["Content-Type"] = wire.STREAM_MEDIA
    response._content = b"".join(iter_json(b, framed=True))
    response._content_consumed = True
    restored, size = wire.decode_changes(response)
    assert size == len(response.content)
    assert b"".join(iter_json(restored)) == b"".join(iter_json(b))

    changes = delta(now, 2, 1, market_confirmed=(("a", "m", now), ("a", "n", now - 1)))
    header = json.loads(next(iter(iter_json(changes, framed=True))))
    original = json.dumps(header)
    assert from_json(header, fixture_stream=()).market_confirmed == changes.market_confirmed
    assert json.dumps(header) == original
    response.headers["Content-Type"] = "application/json"
    response._content = original.encode()
    assert wire.decode_changes(response)[0].market_confirmed == changes.market_confirmed
    response.headers["Content-Type"] = wire.STREAM_MEDIA
    response._content = original.encode() + b"\nnull\n"
    assert wire.decode_changes(response)[0].market_confirmed == changes.market_confirmed
    header["market_confirmed"][-1].pop()
    response._content = json.dumps(header).encode() + b"\nnull\n"
    try:
        wire.decode_changes(response)
    except ContractError:
        pass
    else:
        raise AssertionError("neúplná trojica po platnom potvrdení")


def test_wire_negotiated_snapshot_and_incomplete_body() -> None:
    """Starý klient číta pôvodný JSON; nový smie použiť len kompletnú snímku."""
    import requests

    media = "application/vnd.surebet.odds-stream+ndjson"
    now = 4000.0
    far = OddsStore(clock=lambda: now)
    snapshot = snap([fix("f1", [winner3("w", 2.1, 3.4, 3.6)], now),
                     fix("f2", [winner3("w", 2.4, 3.2, 3.6)], now)], now)
    assert far.apply(snapshot).status == APPLIED
    server = wire.serve(far, port=0)
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/odds/v1/changes"
        params = {"bookmaker": "BookA", "source": "prematch"}
        legacy = requests.get(url, params=params, timeout=5)
        streamed = requests.get(url, params=params, headers={"Accept": media}, timeout=5)
        assert streamed.headers["Content-Type"].split(";", 1)[0] == media
        assert wire.decode_changes(streamed)[0] == from_json(legacy.json())
        # Výpadok za hlavičkou, uprostred zápasu aj po poslednom zápase, ale pred koncom.
        body = streamed.content
        embedded = (legacy.text + "\nnull\n").encode()
        for broken in (body.splitlines(keepends=True)[0], body[:len(body) // 2],
                       body.removesuffix(b"null\n"), embedded):
            streamed._content = broken
            try:
                wire.decode_changes(streamed)
            except (ContractError, ValueError):
                pass
            else:
                raise AssertionError("Neúplná alebo rozporná snímka sa nesmie aplikovať")
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------------------------- pokrytie
def test_coverage_report() -> None:
    now = 1000.0
    clock = Clock(now)
    store = OddsStore(clock)
    a = FakeAdapter("BookA", clock)
    a.put(fix("f1", [winner3("w", 2.1, 3.4, 3.6), Market("cs", "Presný výsledok", (sel("a", 7.5),))], now,
              declared_markets=40, complete=False),
          fix("f2", [winner3("w", 2.1, 3.4, 3.6)], now - 100, sport="icehockey", competition="Extraliga"))
    r = runtime.Runner(a, store)
    r.pump()
    m = coverage.measure(store.sources("BookA")[0], now)
    assert m["collected"] == {"sports": 2, "competitions": 2, "fixtures": 2, "live": 0, "markets": 3,
                              "selections": 7, "offered": 7}, m["collected"]
    assert m["classified_markets"] == 2 and m["partial_fixtures"] == 1 and m["expired"] == 1
    assert m["market_shortfall"] == [{"fixture": "f1", "declared": 40, "collected": 2}]
    text = " | ".join(m["problems"])
    # bez deklarovaného rozsahu sa úplnosť nedá tvrdiť – a je to napísané
    assert "úplnosť sa nedá overiť" in text and "spolu chýba 38" in text and "čiastočný" in text
    a.coverage = Coverage({"sports": 3, "competitions": 2, "fixtures": 5, "markets": 90}, {"fixtures": 3}, False,
                          ("FORTUNA_SPORTS=soccer,icehockey",))
    r.pump()
    m = coverage.measure(store.sources("BookA")[0], now)
    text = " | ".join(m["problems"])
    assert m["declared"]["fixtures"] == 5 and m["discovery_complete"] is False
    assert "úplnosť sa nedá overiť" not in text and "FORTUNA_SPORTS" in text and "fixtures" in text
    # úplný a čerstvý zber nemá čo vyčítať
    a.state = {"f3": fix("f3", [winner3("w", 2.1, 3.4, 3.6)], now, declared_markets=1)}
    a.coverage = Coverage({"sports": 1, "competitions": 1, "fixtures": 1, "markets": 1}, {}, True)
    r.pump()
    assert coverage.measure(store.sources("BookA")[0], now)["problems"] == []
    # stavový súbor: atómový zápis, JSON čitateľný panelom
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "ingest_status.json"
        old = dict(runtime._RUNNERS)
        runtime._RUNNERS.clear()
        runtime._RUNNERS["booka"] = r
        try:
            runtime.IngestProvider(r, False, clock=clock)
            r.reports[False] = bridge.export(store, "BookA", False, now)[1]
            runtime.write_status(now, path, force=True)
            data = json.loads(path.read_text(encoding="utf-8"))
            assert runtime.find("BookA") is r and runtime.find("Nikto") is None
        finally:
            runtime._RUNNERS.clear()
            runtime._RUNNERS.update(old)
        assert data["bookmakers"]["booka"]["export"]["prematch"]["events"] == 1
        assert data["bookmakers"]["booka"]["coverage"][0]["collected"]["fixtures"] == 1
        assert not list(Path(tmp).glob("*.tmp"))
        # WP3.4/K6: súhrn UNMAPPED legacy providerov ide do stavového súboru a nič nepadne
        # (každému zdroju naseť počítadlo a po zápise ho v dvojkroku vráť – nie len porovnanie
        # s tou istou funkciou, čo by prehliadlo vynechaný modul)
        import surebet.providers.pulsescore as _ps
        import surebet.providers.stake as _st
        import surebet.providers.the_odds_api as _toa
        import surebet.providers.oddspapi as _oa
        import surebet.providers.live as _lv
        from collections import Counter
        seeded = {"ps:parita": [(_ps.UNMAPPED, "parita_ps")], "stake:parita": [(_st.UNMAPPED, "parita_st")],
                  "toa:parita": [(_toa.UNMAPPED, "parita_toa")], "oa:parita": [(_oa.OddsPapi.UNMAPPED, "parita_oa")],
                  "lv:parita": [(_lv.BOOK_UNMAPPED, "parita_lv")]}
        try:
            for holders in seeded.values():
                for ctr, key in holders:
                    ctr[key] = ctr.get(key, 0) + 1
            runtime.write_status(now, path, force=True)
            data2 = json.loads(path.read_text(encoding="utf-8"))
            assert data2["legacy_unmapped"]["parita_ps"] >= 1 and data2["legacy_unmapped"]["parita_st"] >= 1
            assert data2["legacy_unmapped"]["parita_toa"] >= 1 and data2["legacy_unmapped"]["parita_oa"] >= 1
            assert data2["legacy_unmapped"]["parita_lv"] >= 1, data2.get("legacy_unmapped")
            assert isinstance(data2["legacy_unmapped"], dict)
        finally:
            for holders in seeded.values():
                for ctr, key in holders:
                    if ctr.get(key) == 1:
                        del ctr[key]
                    else:
                        ctr[key] -= 1


# ---------------------------------------------------------------------------------------------- škálovanie
def _until(pred, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


class StreamHttp(requests.Session):
    """Čítačka exportu nad pamäťovým store (bez siete). `hook(prúd)` sa volá po zostavení dávky –
    simuluje meškanie alebo visenie jedného prúdu, dávky ostatných tým netrpia."""

    def __init__(self, store: OddsStore, hook=None):
        super().__init__()
        self.store, self._hook = store, hook

    def get(self, url, params=None, headers=None, timeout=None, stream=False):
        params = dict(params or {})
        r = requests.Response()
        if url.endswith("/odds/v1/sources"):
            r.status_code, body = wire.respond(self.store, wire.PREFIX + "sources", {})
            r._content = json.dumps(body).encode()
            r.headers["Content-Type"] = "application/json"
            return r
        after = params.get("after")
        b = self.store.changes(params["bookmaker"], params["source"], params.get("epoch") or None,
                               None if after in (None, "") else int(after))
        assert b is not None, params
        r.status_code = 200
        r.headers["Content-Type"] = wire.STREAM_MEDIA
        r._content = b"".join(iter_json(b, framed=True))
        r._content_consumed = True
        if self._hook:
            self._hook(params["source"])
        return r


def _two_streams(clock: Clock, hook):
    """Producent s dvoma prúdmi (`prematch`, `later`) a čitateľ nad ním."""
    far, near = OddsStore(clock), OddsStore(clock)
    assert far.apply(snap([fix("pm", [winner3("w", 2.1, 3.4, 3.6)], clock.t)], clock.t)).status == APPLIED
    assert far.apply(snap([fix("lv", [winner3("w", 2.0, 3.0, 4.0)], clock.t, live=True)], clock.t,
                          source="later")).status == APPLIED
    info = BookmakerInfo("booka", "BookA", "BookA", "https://example.invalid")
    return near, runtime.Runner(wire.RemoteAdapter(info, "http://collector:8770", clock=clock,
                                                    http=StreamHttp(far, hook)), near)


def test_wire_delayed_stream_does_not_extend_lease() -> None:
    """Prúd, ktorý sa aplikuje o 5 s neskôr, nesmie predĺžiť platnosť skôr prijatej dávky: čitateľ
    dostane len zvyšok lehoty, ktorú udelil producent (predtým sa `received` bral z času aplikácie,
    takže pomalý súrodenec pridal +5 s a stale kurz sa exportoval ako čerstvý)."""
    clock = Clock(1000.0)
    fast = threading.Event()

    def hook(source: str) -> None:
        if source == "prematch":
            fast.set()              # zdravý prúd odpovedal
        else:
            assert fast.wait(10)
            clock.t += 5            # druhý prúd dorazí o 5 s neskôr
    near, runner = _two_streams(clock, hook)
    runner.pump()
    views = {v.source: v for v in near.sources("BookA")}
    assert set(views) == {"prematch", "later"}
    assert clock.t == 1005.0
    for source, view in views.items():           # producent udelil ttl 30 od 1000
        assert abs(view.deadline - 1030.0) < 1e-6, (source, view.deadline)
        assert view.age == 5.0, (source, view.age)      # dávka má 5 s, aj keď sa aplikovala až teraz
    quote = next(iter(bridge.export(near, "BookA", False, clock.t)[0][0].markets.values()))["home"][0]
    assert quote.expires == 1030.0, quote.expires


def test_wire_line_assembly_is_linear() -> None:
    """Jeden viac-MiB riadok (zápas s veľkým `extra`) sa nesmie skladať kvadraticky: čas na 4× väčší
    riadok smie rásť približne lineárne (predtým `pending + chunk` v `iter_lines`: 16×)."""
    now = 1000.0
    base = fix("big", [winner3("w", 2.1, 3.4, 3.6)], now)

    def decode(mib: int):
        b = snap([replace(base, extra={"text": "x" * (mib * 2 ** 20)})], now)
        r = requests.Response()
        r.status_code = 200
        r.headers["Content-Type"] = wire.STREAM_MEDIA
        r._content = b"".join(iter_json(b, framed=True))
        r._content_consumed = True
        started = time.process_time()
        batch, size = wire.decode_changes(r)
        return batch, size, time.process_time() - started

    small, big = decode(4), decode(16)
    assert small[0].fixtures[0].extra["text"] == "x" * (4 * 2 ** 20)
    assert big[0].fixtures[0].extra["text"] == "x" * (16 * 2 ** 20)
    assert big[1] > small[1] > 0
    t4 = min(decode(4)[2] for _ in range(3))
    t16 = min(decode(16)[2] for _ in range(3))
    assert t16 < t4 * 8 + 0.05, f"riadok sa skladá kvadraticky: 4 MiB {t4 * 1000:.0f} ms, 16 MiB {t16 * 1000:.0f} ms"


def test_wire_hung_stream_does_not_delay_process_exit() -> None:
    """Visiaci prúd (čítanie čaká až do timeoutu) nesmie zdržať ukončenie procesu – Inspector/scanner pri
    SIGTERM alebo `--once` končí hneď, nie po 60–120 s timeoutu čítania (systemd by ho inak zabil)."""
    import subprocess
    import sys
    code = ("import time; from surebet.ingestion import wire; "
            "f = wire._spawn([(time.sleep, (30,)), (int, ('7',))], 8); assert f[1].result() == 7")
    root = str(Path(__file__).resolve().parents[2])
    started = time.monotonic()
    subprocess.run([sys.executable, "-c", code], check=True, timeout=25, cwd=root,
                   env={**os.environ, "PYTHONPATH": root})
    assert time.monotonic() - started < 10, "proces čakal na visiaci prúd"


def test_wire_catalogue_without_fixtures() -> None:
    """Katalóg `/sources` nesmie pod zámkom skladať zápasy všetkých zdrojov (O(B²·E) na kolo);
    odpoveď musí zostať rovnaká."""
    now = 1000.0
    store = OddsStore(lambda: now)
    for i in range(4):
        assert store.apply(snap([fix(f"f{i}-{j}", [winner3("w", 2.0, 3.0, 4.0)], now) for j in range(3)],
                                now, book=f"B{i}")).status == APPLIED
    expected = (200, [{"bookmaker": f"B{i}", "source": "prematch"} for i in range(4)])
    assert wire.respond(store, "/odds/v1/sources", {}) == expected
    store.sources = lambda *a, **kw: (_ for _ in ()).throw(AssertionError("katalóg nesmie skladať zápasy"))
    assert wire.respond(store, "/odds/v1/sources", {}) == expected

    other = OddsStore(lambda: now)       # export s rozhraním len sources()/changes() (brána skillu bookmaker-integration)
    assert other.apply(snap([fix("g", [winner3("w", 2.0, 3.0, 4.0)], now)], now, book="B9")).status == APPLIED
    exported = types.SimpleNamespace(sources=other.sources, changes=other.changes)
    assert wire.respond(exported, "/odds/v1/sources", {}) == (200, [{"bookmaker": "B9", "source": "prematch"}])


def test_store_recreated_source_rejects_old_cursor() -> None:
    """Zdroj po `drop_source` je nová inkarnácia: starý kurzor musí dostať snímku, inak čitateľovi
    ostane zápas, ktorý v novom zdroji už neexistuje (delta ho neuvádza ako zrušený)."""
    now = 1000.0
    far, near = OddsStore(lambda: now), OddsStore(lambda: now)
    f1, f2 = fix("f1", [winner3("w", 2.1, 3.4, 3.6)], now), fix("f2", [winner3("w", 1.5, 4.0, 6.0)], now)
    assert far.apply(snap([f1, f2], now)).status == APPLIED
    b = far.changes("BookA", "prematch")
    assert near.apply(b).status == APPLIED and len(near.sources("BookA")[0].fixtures) == 2
    coverage.measure(near.sources("BookA")[0], now)
    assert ("BookA", "prematch") in coverage._STATS
    assert far.drop_source("BookA", "prematch") and not far.drop_source("BookA", "prematch")
    assert ("BookA", "prematch") not in coverage._STATS, "drop_source musí uvolniť pokrytie"
    assert far.apply(snap([f1], now, epoch="new-vendor-epoch")).status == APPLIED
    d = far.changes("BookA", "prematch", b.epoch, b.seq)
    assert d.kind == SNAPSHOT, "starý kurzor po drop+recreate musí dostať snímku"
    assert near.apply(d).status == APPLIED
    assert {f.id for f in near.sources("BookA")[0].fixtures} == {"f1"}
    assert far.changes("BookA", "prematch", d.epoch, d.seq).kind == DELTA     # nový kurzor už deltu dostane


def test_wire_stalled_stream_does_not_block_healthy_apply() -> None:
    """Visiaci prúd nesmie zdržať aplikáciu zdravého prúdu (R1: sčítané timeouts jednej skupiny)."""
    clock = Clock(1000.0)
    gate = threading.Event()

    def hook(source: str) -> None:
        if source == "later":
            assert gate.wait(30)
    near, runner = _two_streams(clock, hook)
    worker = threading.Thread(target=runner.pump, daemon=True)
    worker.start()
    assert _until(lambda: {f.id for v in near.sources("BookA") if v.source == "prematch" for f in v.fixtures}
                  == {"pm"}), "zdravý prúd sa neaplikoval, kým visiaci visí"
    assert not [v for v in near.sources("BookA") if v.source == "later"]
    gate.set()
    assert _until(lambda: {v.source for v in near.sources("BookA")} == {"prematch", "later"})
    worker.join(10)
    assert not worker.is_alive()


def test_ingest_fetch_does_not_wait_for_stalled_stream() -> None:
    """`fetch()` (LIVE sken) nesmie čakať na visiaci prúd: zber vzdialeného adaptéra beží na pozadí
    a sken exportuje, čo je v store (staré kurzy vypršia podľa `expires`)."""
    clock = Clock(1000.0)
    gate = threading.Event()

    def hook(source: str) -> None:
        if source == "later":
            assert gate.wait(30)
    from unittest.mock import patch
    near, runner = _two_streams(clock, hook)
    provider = runtime.IngestProvider(runner, live=True)
    with patch.object(runtime, "LIVE_SETTLE_SEC", 0.05):
        started = time.monotonic()
        provider.fetch()                                # visiaci prúd beží na pozadí
        assert time.monotonic() - started < 2.0, "fetch() čakal na visiaci prúd"
    assert _until(lambda: {f.id for v in near.sources("BookA") if v.source == "prematch" for f in v.fixtures}
                  == {"pm"}), "zdravý prúd sa neaplikoval popri visiacom"
    gate.set()
    assert _until(lambda: {v.source for v in near.sources("BookA")} == {"prematch", "later"})
    assert _until(lambda: runner._worker is None)


def test_prematch_fetch_waits_for_healthy_round() -> None:
    """PREMATCH sken počká na zdravé kolo, ktoré trvá dlhšie než LIVE limit: inak by exportoval dáta
    z kola pred INTERVAL_SEC s už vypršanou lehotou zdroja (HEALTH_TTL 30 s) a stávkovka by chýbala."""
    clock = Clock(1000.0)

    def hook(source: str) -> None:
        if source == "later":
            time.sleep(runtime.LIVE_SETTLE_SEC + 0.05)  # pomalší, ale zdravý prúd (napr. veľká snímka)
    from unittest.mock import patch
    near, runner = _two_streams(clock, hook)
    with patch.object(runtime, "LIVE_SETTLE_SEC", 0.05):
        runtime.IngestProvider(runner, live=False).fetch()
    assert {v.source for v in near.sources("BookA")} == {"prematch", "later"}, "PREMATCH sken nepočkal na kolo"
    assert _until(lambda: runner._worker is None)


class _Resp:
    """Minimálna odpoveď pre injektovanú session (bez streamovania -> `PoliteHTTP` použije `.json()`)."""

    def __init__(self, status: int = 200, data=None, headers: dict | None = None, bad_json: bool = False):
        self.status_code, self.data, self.headers, self.bad_json = status, data, headers or {}, bad_json

    def json(self):
        if self.bad_json:
            raise ValueError("nie JSON")
        return [] if self.data is None else self.data


class _Seq:
    """Session so skriptom odpovedí; `latency` posúva injektované hodiny (latencia odpovede)."""

    headers: dict = {}

    def __init__(self, clock: "Clock", script=None, latency: float = 0.0):
        self.clock, self.script, self.latency, self.calls = clock, list(script or ()), latency, 0

    def get(self, *args, **kwargs):
        self.calls += 1
        self.clock.t += self.latency
        return self.script.pop(0) if self.script else _Resp()


def _paced(http, clock: "Clock", session: _Seq, count: int, step: float, demand: bool = True) -> None:
    """Požiadavky štartujú `step` sekúnd od seba, takže pozorované rps sedí s tempom pruhu."""
    http.set_demand(demand)
    for _ in range(count):
        clock.t += step - session.latency
        r = http.get("/d", endpoint="detail")
        assert r.ok or r.error in ("server_error", "rate_limited"), r


def test_http_adaptive_default_envelope() -> None:
    """Bez explicitnej konfigurácie sa envelope nemení: štart = strop = 4 rps, rast nie je povolený."""
    clock = Clock(1000.0)
    session = _Seq(clock, [_Resp(503)])
    from .transport.http import PoliteHTTP
    h = PoliteHTTP("http://test", {}, "test", min_interval=0.25, session=session, clock=clock,
                   rate_wait=lambda *_: None, max_interval=8)
    rate = h.stats()["adaptive_rate"]
    assert (rate["initial_rps"], rate["current_rps"], rate["adaptive_ceiling_rps"], rate["hard_max_rps"]) == \
        (4.0, 4.0, 4.0, 4.0), rate
    assert {"observed_rps", "utilization", "success_rate", "error_rate", "latency_ms", "allocation",
            "backoff_until", "last_adjustment", "adjustments", "workload"} <= set(rate)
    assert h.get("/d").error == "rate_limited"
    clock.t += 120
    assert h.interval == 0.5 and abs(h.stats()["adaptive_rate"]["current_rps"] - 2.0) < 1e-9
    session.script.extend(_Resp() for _ in range(20))
    for _ in range(20):
        assert h.get("/d").ok
    assert abs(h.interval - 0.4) < 1e-9                  # pôvodná obnova 0,8×, nie skok
    session.script.extend(_Resp() for _ in range(80))
    for _ in range(80):
        assert h.get("/d").ok
    assert h.interval == 0.25 and h.stats()["adaptive_rate"]["current_rps"] == 4.0
    reasons = [a["reason"] for a in h.stats()["adaptive_rate"]["adjustments"]]
    assert reasons[0] == "transient_errors" and "healthy_recovery" in reasons, reasons
    # aj so skutočným tlakom a zdravými oknami tempo nad nominál nerastie
    _paced(h, clock, session, 400, 0.25)
    assert h.stats()["adaptive_rate"]["current_rps"] == 4.0


def test_http_adaptive_growth_is_bounded_and_demand_aware() -> None:
    """Dve zdravé tlakové okná povolia rast max +15 % / +0,5 rps; bez tlaku alebo využitia nerastie."""
    from .transport.http import PoliteHTTP

    def make(**kw):
        clock = Clock(1000.0)
        session = _Seq(clock)
        h = PoliteHTTP("http://test", {}, "test", min_interval=0.5, session=session, clock=clock,
                       rate_wait=lambda *_: None, rate_initial_rps=2, rate_adaptive_ceiling_rps=4,
                       rate_hard_max_rps=4, rate_window_sec=60, **kw)
        return h, clock, session

    h, clock, session = make()
    _paced(h, clock, session, 120, 0.5)                  # prvé zdravé okno = základňa latencie
    assert h.stats()["adaptive_rate"]["current_rps"] == 2.0
    _paced(h, clock, session, 120, 0.5)
    rate = h.stats()["adaptive_rate"]
    assert abs(rate["current_rps"] - 2.3) < 1e-9, rate     # +15 % (0,5/s by bolo viac)
    assert rate["last_adjustment"]["reason"] == "freshness_pressure"
    assert abs(rate["last_adjustment"]["to"] - 2.3) < 1e-9
    for _ in range(10):
        _paced(h, clock, session, 120, 0.5)
    rate = h.stats()["adaptive_rate"]
    assert rate["current_rps"] <= rate["hard_max_rps"] == 4.0
    assert all(a["to"] <= 4.0 for a in rate["adjustments"])

    h, clock, session = make()
    for _ in range(4):                                    # žiadny tlak na čerstvosť
        _paced(h, clock, session, 120, 0.5, demand=False)
    assert h.stats()["adaptive_rate"]["current_rps"] == 2.0

    h, clock, session = make()
    for _ in range(4):                                    # príliš nízke využitie (0,5/s pri 2/s)
        _paced(h, clock, session, 30, 2.0)
    assert h.stats()["adaptive_rate"]["current_rps"] == 2.0

    h, clock, session = make()
    for _ in range(120):
        session.script.append(_Resp(500) if _ in (10, 30, 50, 70, 90, 110) else _Resp())
    _paced(h, clock, session, 120, 0.5)
    rate = h.stats()["adaptive_rate"]
    assert abs(rate["current_rps"] - 1.5) < 1e-9 and rate["last_adjustment"]["reason"] == "transient_errors", rate


def test_http_adaptive_brake_persists_per_source_and_lane() -> None:
    """Tri prechodné chyby za sebou znížia tempo o 25 % a backoff prežije reštart v stavovom súbore."""
    from .transport.http import PoliteHTTP

    with tempfile.TemporaryDirectory() as tmp:
        state = Path(tmp) / "rates.json"
        clock = Clock(1000.0)
        session = _Seq(clock, [_Resp(500), _Resp(500), _Resp(500)])
        kwargs = dict(min_interval=0.5, session=session, clock=clock, rate_wait=lambda *_: None,
                      rate_initial_rps=2, rate_adaptive_ceiling_rps=3, rate_hard_max_rps=3,
                      rate_window_sec=60, rate_state=state)
        h = PoliteHTTP("http://test", {}, "test", **kwargs)
        assert [h.get("/d").error for _ in range(3)] == ["server_error"] * 3
        rate = h.stats()["adaptive_rate"]
        assert abs(rate["current_rps"] - 1.5) < 1e-9 and rate["backoff_until"] is not None, rate
        assert abs(1.0 / h.interval - rate["current_rps"]) < 1e-9      # telemetria = skutočný odstup
        saved = json.loads(state.read_text(encoding="utf-8"))
        entry = saved["rates"]["test"]["prematch"]
        assert saved["schema"] == "surebet-native-rates/1" and abs(entry["current"] - 1.5) < 1e-9
        assert entry["backoff"] > clock.t and entry["adjustments"][-1]["reason"] == "transient_errors"

        session2 = _Seq(clock)
        h2 = PoliteHTTP("http://test", {}, "test", **{**kwargs, "session": session2})
        assert abs(h2.stats()["adaptive_rate"]["current_rps"] - 1.5) < 1e-9 and h2.paused()
        assert abs(1.0 / h2.interval - h2.stats()["adaptive_rate"]["current_rps"]) < 1e-9
        assert h2.get("/d").error == "paused" and session2.calls == 0
        clock.t += 10
        assert h2.get("/d").ok


def test_http_adaptive_latency_brake() -> None:
    """Skok p95 latencie proti zdravej základni zníži tempo (relatívne aj absolútne)."""
    from .transport.http import PoliteHTTP

    clock = Clock(1000.0)
    session = _Seq(clock, latency=0.001)
    h = PoliteHTTP("http://test", {}, "test", min_interval=0.5, session=session, clock=clock,
                   rate_wait=lambda *_: None, rate_initial_rps=2, rate_adaptive_ceiling_rps=3,
                   rate_hard_max_rps=3, rate_window_sec=60)
    _paced(h, clock, session, 120, 0.5)
    assert abs(h.stats()["adaptive_rate"]["latency_ms"]["p95"] - 1) < .001
    session.latency = 0.2
    _paced(h, clock, session, 120, 0.5)
    rate = h.stats()["adaptive_rate"]
    assert abs(rate["current_rps"] - 1.5) < 1e-9 and rate["last_adjustment"]["reason"] == "latency", rate


def test_http_access_fails_closed_without_stop_marker() -> None:
    """401/403 a explicitná výzva sú terminálne aj bez nasadeného STOP súboru; 429 zostáva prechodné."""
    from unittest.mock import patch

    from .transport.http import PoliteHTTP

    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("SUREBET_NATIVE_STOP_FILE", None)
        clock = Clock(1000.0)
        for status in (401, 407):
            session = _Seq(clock, [_Resp(status), _Resp()])
            h = PoliteHTTP("http://test", {}, "test", session=session, clock=clock, rate_wait=lambda *_: None)
            assert h.get("/d").error == "blocked" and h.stats()["terminal"] is True
            assert h.get("/d").error == "blocked" and session.calls == 1
            assert h.stats()["pause_reason"] == f"HTTP {status} – zastavené"

        session = _Seq(clock, [_Resp(200, headers={"CF-Mitigated": "Challenge"})])
        h = PoliteHTTP("http://test", {}, "test", session=session, clock=clock, rate_wait=lambda *_: None)
        r = h.get("/d")
        assert r.error == "blocked" and r.challenge and r.data is None and not r.ok
        assert h.stats()["terminal"] is True and h.stats()["last_error"] == "challenge"
        assert "challenge" in h.stats()["pause_reason"]

        session = _Seq(clock, [_Resp(429, headers={"Retry-After": "120"}), _Resp()])
        h = PoliteHTTP("http://test", {}, "test", session=session, clock=clock, rate_wait=lambda *_: None)
        assert h.get("/d").error == "rate_limited" and h.stats()["terminal"] is False and h.paused()
        clock.t += 121
        assert h.get("/d").ok

    with tempfile.TemporaryDirectory() as tmp:
        marker = Path(tmp) / "ACCESS-STOP"
        with patch.dict(os.environ, {"SUREBET_NATIVE_STOP_FILE": str(marker)}):
            for resp, label in ((_Resp(401), "HTTP 401"), (_Resp(429), "HTTP 429"),
                                (_Resp(200, headers={"cf-mitigated": "challenge"}), "challenge")):
                if marker.exists():
                    marker.unlink()
                session = _Seq(Clock(1000.0), [resp])
                h = PoliteHTTP("http://test", {}, "test", session=session, clock=session.clock,
                               rate_wait=lambda *_: None)
                assert h.get("/d").error == "blocked" and h.stats()["terminal"] is True
                assert marker.read_text(encoding="utf-8").strip() == label


def test_http_adaptive_snapshot_schema_and_workload() -> None:
    """`stats()['adaptive_rate']` má rovnaké kľúče ako JS regulátor vrátane rozdelenia a tlaku."""
    from .transport.http import PoliteHTTP

    clock = Clock(1000.0)
    session = _Seq(clock)
    h = PoliteHTTP("http://test", {}, "test", min_interval=0.5, session=session, clock=clock,
                   rate_wait=lambda *_: None, rate_initial_rps=2, rate_hard_max_rps=2)
    h.set_demand(True)
    assert h.get("/categories", endpoint="categories").ok
    assert h.get("/d", endpoint="detail").ok
    rate = h.stats()["adaptive_rate"]
    assert set(rate) == {"sample_count", "sample_sec", "observed_rps", "utilization", "success_rate",
                         "error_rate", "latency_ms", "request_latency_ms", "queue_wait_ms", "allocation",
                         "initial_rps", "current_rps",
                         "adaptive_ceiling_rps", "hard_max_rps", "backoff_until", "last_adjustment",
                         "adjustments", "workload"}, rate
    assert rate["allocation"] == {"discovery": 1, "refresh": 1} and rate["workload"]["demand"] == 2
    assert (rate["workload"]["pending"], rate["workload"]["overdue"]) == (0, 0)
    assert set(rate["latency_ms"]) == {"p50", "p95"}
    assert set(rate["request_latency_ms"]) == {"p50", "p95", "count"}
    assert set(rate["queue_wait_ms"]) == {"p50", "p95", "count"}


def test_http_transport_timing_separates_queue_wait_from_ttfb() -> None:
    """Zhodná hranica s browser regulátorom: latenčný signál adaptívneho tempa je dispatch→prijatie hlavičiek
    (TTFB) bez fronty čakania na rozpočet/slot aj bez prenosu tela a parsovania JSON. Čas vo fronte ide
    zvlášť do `queue_wait_ms` a nikdy nezafarbí latenciu."""
    from .transport.http import PoliteHTTP

    clock = Clock(1000.0)
    session = _Seq(clock, latency=0.01)

    def budget_wait(_key, interval):
        clock.t += interval          # skutočné čakanie na rozpočet (rate limiter)

    h = PoliteHTTP("http://test", {}, "test", min_interval=0.5, session=session, clock=clock,
                   rate_wait=budget_wait, rate_initial_rps=2, rate_adaptive_ceiling_rps=3,
                   rate_hard_max_rps=3, rate_window_sec=60)
    _paced(h, clock, session, 120, 0.5)
    rate = h.stats()["adaptive_rate"]
    assert abs(rate["latency_ms"]["p95"] - 10) < .001, rate["latency_ms"]
    assert rate["latency_ms"]["p95"] == rate["request_latency_ms"]["p95"]
    assert rate["request_latency_ms"]["count"] == rate["sample_count"]
    assert rate["queue_wait_ms"]["p50"] == 500 and rate["queue_wait_ms"]["count"] >= 20, rate["queue_wait_ms"]
    # čas čakania vo fronte nesmie brzdiť tempo ako latencia zdroja (500 ms ≫ zdravá základňa z TTFB)
    assert rate["backoff_until"] is None and rate["last_adjustment"] is None, rate["last_adjustment"]
    # skutočný skok TTFB brzdu spustí: test_http_adaptive_latency_brake (integračne) a
    # test_http_adaptive_timing_gate_without_samples (regulátor s transportovými vzorkami)


def test_http_transport_timing_body_transfer_and_errors() -> None:
    """Proti reálnemu loopback serveru: prenos streamovaného tela TTFB nepredlžuje; meraná je len odozva
    hlavičiek. Do latenčného učenia patria len úspešné 2xx bez presmerovania (zmluva s CDP): chybové statusy
    a presmerovaný reťazec majú plnú diagnostiku (`ttfb_ms`/`latency_ms` v metrics aj stavové `observe`),
    ale netrénujú latenciu ani frontu."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from .transport.http import PoliteHTTP

    payload = b"x" * 50000

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _respond(self, status: int) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            for i in range(0, len(payload), 4096):
                self.wfile.write(payload[i:i + 4096])
                self.wfile.flush()

        def do_GET(self):
            if self.path.startswith("/redir"):
                self.send_response(302)
                self.send_header("Location", "/big2")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._respond(500 if self.path.startswith("/err") else 200)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.handle_error = lambda *a: None       # klient telo chybovej odpovede nečíta celé (broken pipe je očakávaný)
    clock = Clock(1000.0)
    h = PoliteHTTP(f"http://127.0.0.1:{server.server_port}", {}, "ttfb", min_interval=0, clock=clock,
                   rate_wait=lambda *_: None, rate_initial_rps=2, rate_hard_max_rps=2)
    before_body = []

    # Čas posúvajú skutočné udalosti na strane klienta, nezávisle od plánovania vlákien servera.
    def on_headers(response, **_):
        clock.t += 0.1
        if response.status_code != 200:
            return
        iter_content = response.iter_content

        def timed_body(*args, **kwargs):
            before_body.append(h.rate.stats())
            clock.t += 0.4
            yield from iter_content(*args, **kwargs)

        response.iter_content = timed_body

    h.session.hooks["response"].append(on_headers)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        r = h.get("/big", endpoint="detail")
        assert r.error == "invalid_json" and r.bytes_body == len(payload), (r.error, r.bytes_body)
        metrics = h.stats()["metrics"]
        assert metrics["ttfb_ms"]["p50"] == 100, metrics["ttfb_ms"]
        assert metrics["latency_ms"]["p50"] == 500, metrics["latency_ms"]
        assert metrics["queue_wait_ms"]["p50"] == 0, metrics["queue_wait_ms"]
        assert len(before_body) == 1
        for rate in (before_body[0], h.stats()["adaptive_rate"]):
            assert rate["request_latency_ms"]["count"] == 1, rate["request_latency_ms"]
            assert abs(rate["request_latency_ms"]["p50"] - 100) < .001, rate["request_latency_ms"]
            assert rate["queue_wait_ms"]["count"] == 1, rate["queue_wait_ms"]
        # chybový status: TTFB a latencia v metrikách + stavová spätná väzba, ale bez tréningu učenia
        error = h.get("/err", endpoint="detail")
        assert error.status == 500 and error.error == "server_error", (error.status, error.error)
        trained = h.stats()["adaptive_rate"]
        assert trained["request_latency_ms"]["count"] == 1 and trained["queue_wait_ms"]["count"] == 1, trained
        assert trained["sample_count"] == 2, trained                      # chyba sa počíta do odozvy aj brzd
        # V posledných 50 ms je len chyba; staršia 200 by zakryla chýbajúcu diagnostiku 500.
        failed = h.metrics(window=0.05)
        assert failed["status"] == {"500": 1}, failed["status"]
        assert failed["ttfb_ms"]["p50"] == failed["latency_ms"]["p50"] == 100, failed
        m2 = h.stats()["metrics"]
        assert m2["ttfb_ms"]["p50"] == 100, m2["ttfb_ms"]
        assert (m2["ttfb_ms"]["p95"] or 0) < (m2["latency_ms"]["p95"] or 0), (m2["ttfb_ms"], m2["latency_ms"])
        # presmerovaný reťazec ukončený 2xx sa z učenia vynecháva (nejednoznačné priradenie, ako v CDP)
        redirected = h.get("/redir", endpoint="detail")
        assert redirected.status == 200 and redirected.error == "invalid_json", (redirected.status, redirected.error)
        assert redirected.bytes_body == len(payload), redirected.bytes_body
        trained = h.stats()["adaptive_rate"]
        assert trained["request_latency_ms"]["count"] == 1 and trained["queue_wait_ms"]["count"] == 1, trained
        assert trained["sample_count"] == 3, trained
        m3 = h.stats()["metrics"]
        assert m3["ttfb_ms"]["p95"] == 200 and m3["latency_ms"]["p95"] == 600, m3
    finally:
        h.session.close()
        server.shutdown()
        server.server_close()
    # spojenie odmietnuté: žiadne hlavičky -> žiadna vzorka latencie ani čakania vo fronte
    clock = Clock(1000.0)

    class DeadSession:
        headers: dict = {}

        def get(self, *args, **kwargs):
            raise requests.ConnectionError("odmietnuté")

    dead = PoliteHTTP("http://test", {}, "dead", min_interval=0.5, session=DeadSession(), clock=clock,
                      rate_wait=lambda *_: None, rate_initial_rps=2, rate_hard_max_rps=2)
    assert dead.get("/x").error == "connection"
    rate = dead.stats()["adaptive_rate"]
    assert rate["request_latency_ms"]["count"] == 0 and rate["request_latency_ms"]["p50"] is None
    assert rate["queue_wait_ms"]["count"] == 0 and rate["queue_wait_ms"]["p50"] is None


def _json_digest(value) -> str:
    """SHA256 reserializovaných bajtov: typy, hodnoty aj poradie kľúčov v jednom porovnaní."""
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()


def _nest_shape(value) -> tuple[int, str, object]:
    """Iteratívne (bez rekurzie a bez `json.dumps`): hĺbka rebríka a koncová hodnota."""
    depth, node = 0, value
    while isinstance(node, (list, dict)) and node:
        depth += 1
        node = node[0] if isinstance(node, list) else node["a"]
    return depth, type(node).__name__, None if isinstance(node, (list, dict)) else node


class _BodyStream:
    """Streamovaná odpoveď s telom: núti `PoliteHTTP` do reálnej cesty `_read_body` + `_ok`."""

    status_code, headers, history = 200, {}, ()

    def __init__(self, body: bytes):
        self.body = body

    def iter_content(self, chunk: int = 65536):
        for i in range(0, len(self.body), chunk):
            yield self.body[i:i + chunk]

    def close(self):
        pass


class _BodySession:
    headers: dict = {}

    def __init__(self, bodies):
        self.bodies, self.calls = list(bodies), 0

    def get(self, *args, **kwargs):
        self.calls += 1
        return _BodyStream(self.bodies.pop(0))

    def close(self):
        pass


def _decode_bodies(bodies) -> list[tuple[object, str | None]]:
    """Každé telo prejde produkčnou cestou `PoliteHTTP._ok` -> (dáta, error). `RecursionError` letí von."""
    from .transport.http import PoliteHTTP

    session = _BodySession(bodies)
    h = PoliteHTTP("http://test", {}, "decode", min_interval=0.5, session=session, clock=Clock(1000.0),
                   rate_wait=lambda *_: None)
    out = []
    for _ in bodies:
        r = h.get("/d", endpoint="detail")
        out.append((r.data, r.error))
    return out


def test_http_json_decode_matches_stdlib() -> None:
    """Telo dekódované cez `_ok` je so `json.loads` zhodné: rovnaké typy a hodnoty, rovnaké reserializované
    bajty (SHA256) a rovnaké prijatie/odmietnutie. Kryje pasce orjsonu: celé čísla mimo 64 bitov,
    NaN/Infinity/1e999, UTF-16/32 BOM, osamotené surrogáty a hĺbku vnorenia >1024."""
    fixture = (Path(__file__).parents[1] / "fortuna" / "fixtures" / "overview_prematch.json").read_bytes()
    bodies = [b'{"a":1,"b":[true,null,1.25,"x"]}', b'{"a":1,"a":2}', b"  []  ", b"null", b"<html>login</html>",
              b'{"id":9223372036854775808}', b'{"id":18446744073709551616}', b'{"n":' + b"1" * 70 + b"}",
              b'["' + b"9" * 30 + b'"]', b'{"a":NaN}', b"[-Infinity,Infinity,1e999]", b'{"a":1e-999}',
              b"\xef\xbb\xbf" + b'{"a":1}', b"\xff\xfe" + '{"a":"\u017e"}'.encode("utf-16-le"),
              b'{"a":"\\ud800"}', b"[" * 1200 + b"]" * 1200, b'{"a":"\xff"}', b"", b'{"a":"x\\u0000y"}',
              b'{"a":"t\\u00edm\\u010d"}', fixture, bytearray(fixture[:4096])]
    for body in bodies:
        try:
            expected = ("data", json.loads(bytes(body)))
        except ValueError:
            expected = ("invalid", None)
        except RecursionError:
            expected = ("recursion", None)
        try:
            data, error = _decode_bodies([body])[0]
        except RecursionError:
            got = ("recursion", None)
        else:
            got = ("data", data) if error is None else ("invalid", None)
        assert got[0] == expected[0], (body[:40], got[0], expected[0])
        if got[0] == "data":
            assert _json_digest(got[1]) == _json_digest(expected[1]), body[:60]


def test_http_json_decode_guard_limits_fast_path() -> None:
    """`orjson_ok` pustí len bezpečnú triedu: runtime s doloženou paritou, telá do `ORJSON_MAX` bez 19+
    číslic za sebou a len `bytes`/`bytearray`; všetko ostatné dekóduje stdlib."""
    from .transport import http

    huge = b'{"a":"' + b"x" * (http.ORJSON_MAX + 1) + b'"}'
    at_cap = b'{"a":"' + b"x" * (http.ORJSON_MAX - 20) + b'"}'
    real, gate = http.orjson, http._ORJSON_GATE
    try:
        http.orjson, http._ORJSON_GATE = object(), True
        assert http.orjson_ok(b'{"a":1}')
        assert http.orjson_ok(bytearray(b'{"a":1}'))
        assert not http.orjson_ok(b'{"id":18446744073709551616}')            # 20 číslic -> float
        assert not http.orjson_ok(b'{"id":"' + b"9" * 19 + b'"}')            # 19 číslic aj v texte
        assert not http.orjson_ok(huge)                                      # nad stropom
        assert http.orjson_ok(at_cap)                                        # na strope
        assert not http.orjson_ok('{"a":1}') and not http.orjson_ok(memoryview(b"{}"))
        http._ORJSON_GATE = False                                            # runtime bez parity
        assert not http.orjson_ok(b'{"a":1}')
        http._ORJSON_GATE, http.orjson = True, None                          # bez orjsonu
        assert not http.orjson_ok(b'{"a":1}')
    finally:
        http.orjson, http._ORJSON_GATE = real, gate


def test_http_json_decode_depth_parity_at_default_limit() -> None:
    """Hĺbka vnorenia pri **default** recursion limite a bez dvíhania limitu: `_ok` nesmie vrátiť dáta pre
    telo, ktoré `json.loads` odmieta `RecursionError` (na 3.11 je to okno ~995-1024, lebo orjson prijme
    do 1024). `_ok` volá `json.loads` vo svojom rámci, preto je hranica transportu ≤ hranica baseline.
    Test si obe hranice zmeria z bežiaceho interpretra – platí na 3.11 aj 3.13."""
    from .transport import http

    def body_at(depth: int) -> bytes:
        return b"[" * depth + b"]" * depth

    def stdlib_accepts(depth: int) -> bool:
        try:
            json.loads(body_at(depth))
        except RecursionError:
            return False
        return True

    def transport_accepts(depth: int) -> bool:
        try:
            return _decode_bodies([body_at(depth)])[0][1] is None
        except RecursionError:
            return False

    def cliff(accepts) -> int:
        lo, hi = 1, 12000
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if accepts(mid):
                lo = mid
            else:
                hi = mid - 1
        return lo

    deepest_stdlib, deepest_transport = cliff(stdlib_accepts), cliff(transport_accepts)
    assert deepest_stdlib >= 500, deepest_stdlib
    assert deepest_transport <= deepest_stdlib, (deepest_transport, deepest_stdlib)
    for depth in (100, 500):                                    # bezpečná oblasť: rovnaké dáta
        data, error = _decode_bodies([body_at(depth)])[0]
        assert error is None and _json_digest(data) == _json_digest(json.loads(body_at(depth)))

    seen = []
    real = http.orjson

    class _Spy:
        JSONDecodeError = ValueError

        def loads(self, body):
            seen.append(len(body))
            if real is None:
                raise ValueError("orjson nie je nainštalovaný")
            return real.loads(body)

    try:
        http.orjson = _Spy()
        _decode_bodies([body_at(300)])
        assert bool(seen) == http._ORJSON_GATE, (seen, http._ORJSON_GATE)   # bez gate sa orjson nesmie použiť
    finally:
        http.orjson = real


def test_http_json_decode_runtime_gate() -> None:
    """Fast path je len na runtime s doloženou paritou (`ORJSON_DEPTH_PARITY`); 3.11 je vylúčený, lebo
    jeho stdlib zvládne vnorenie len po ~995, kým orjson prijme 1024."""
    from .transport import http

    assert (3, 11) not in http.ORJSON_DEPTH_PARITY, http.ORJSON_DEPTH_PARITY
    assert http._ORJSON_GATE == (sys.version_info[:2] in http.ORJSON_DEPTH_PARITY), sys.version_info
    gate = http._ORJSON_GATE
    try:
        http._ORJSON_GATE = False
        data, error = _decode_bodies([b'{"a":[1,2]}'])[0]                 # stdlib vetva, rovnaký výsledok
        assert error is None and data == {"a": [1, 2]}
    finally:
        http._ORJSON_GATE = gate


def test_http_response_body_decoding_through_transport() -> None:
    """Cez `PoliteHTTP` sa transportná politika nemení: platné telo vráti dáta (aj NaN alebo celé číslo
    mimo 64 bitov) a neplatné telo `invalid_json` s počtom bajtov; telo nad `ORJSON_MAX` ide ďalej."""
    from .transport.http import ORJSON_MAX

    good = '{"id":18446744073709551616,"o":[1.5,2.5],"n":"tím"}'.encode()
    nan_body = b'{"a":NaN}'
    big = b'["' + b"x" * (ORJSON_MAX + 1) + b'"]'
    bad = b"<html>login</html>"
    session = _BodySession([good, bad, nan_body, big])
    from .transport.http import PoliteHTTP
    h = PoliteHTTP("http://test", {}, "decode", min_interval=0.5, session=session, clock=Clock(1000.0),
                   rate_wait=lambda *_: None)
    results = [h.get("/d", endpoint="detail") for _ in range(4)]
    assert [r.error for r in results] == [None, "invalid_json", None, None], [r.error for r in results]
    assert results[0].ok and results[0].data["id"] == 18446744073709551616, results[0].data   # int, nie float
    assert results[0].data["o"] == [1.5, 2.5] and results[0].bytes_body == len(good)
    assert results[1].status == 200 and results[1].bytes_body == len(bad)
    nan_value = results[2].data["a"]
    assert isinstance(nan_value, float) and nan_value != nan_value           # NaN sa prijíma ako doteraz
    assert len(results[3].data[0]) == ORJSON_MAX + 1                         # nad stropom dekóduje stdlib
    assert session.calls == 4


def test_http_adaptive_timing_gate_without_samples() -> None:
    """Transportovo časovaný regulátor bez dostatku vzoriek latencie nebrzdí ani nerastie na `latency`
    základe (zrkadlo JS `timingReady`); po doplnení vzoriek reaguje na skutočný skok TTFB."""
    from .transport.rate import AdaptiveRate

    clock = Clock(1000.0)
    rate = AdaptiveRate("gated", "prematch", 2.0, initial_rps=2, adaptive_ceiling_rps=4, hard_max_rps=4,
                        window_sec=60, clock=clock)
    rate.use_transport_timing()
    rate.baseline = 25                                    # naučená zdravá základňa z predošlých okien
    for _ in range(120):                                  # odpovede počítané, ale bez merania transportu
        started = clock.t
        clock.t += 1.0
        rate.observe(started, "ok", "refresh", True)
    snap = rate.snapshot()
    assert snap["request_latency_ms"]["count"] == 0 and snap["latency_ms"]["p95"] is None
    assert snap["current_rps"] == 2.0, snap               # žiadny rast ani brzda bez meraných vzoriek
    for _ in range(60):                                   # jedno celé pomalé okno; počas pauzy sa neposiela
        started = clock.t
        clock.t += 1.0
        rate.record_transport_timing(0.0, 1200.0)
        rate.observe(started, "ok", "refresh", True)
    snap = rate.snapshot()
    assert snap["current_rps"] < 2.0 and snap["last_adjustment"]["reason"] == "latency", snap
    assert snap["adjustments"][0]["reason"] == "latency" and snap["backoff_until"] is not None, snap


def test_http_adaptive_legacy_latency_fallback_without_transport() -> None:
    """Spätná kompatibilita: regulátor použitý bez transportu meria latenciu `observe` z `started_at`
    ako doteraz (hist čakania zostáva prázdny, brzda latencie funguje hneď)."""
    from .transport.rate import AdaptiveRate

    clock = Clock(1000.0)
    rate = AdaptiveRate("legacy", "prematch", 2.0, initial_rps=2, hard_max_rps=3, window_sec=60, clock=clock)
    for _ in range(120):                                 # dve zdravé okná: základňa ~1 ms
        started = clock.t
        clock.t += 0.001                                 # latencia odpovede (fallback: observe - started)
        rate.observe(started, "ok", "refresh", True)
        clock.t += 1.0                                   # medzera do ďalšej požiadavky
    snap = rate.snapshot()
    assert abs(snap["latency_ms"]["p50"] - 1) < .001 and snap["latency_ms"] == {k: snap["request_latency_ms"][k] for k in ("p50", "p95")}
    assert snap["request_latency_ms"]["count"] >= 20, snap["request_latency_ms"]
    assert snap["queue_wait_ms"]["count"] == 0 and snap["queue_wait_ms"]["p50"] is None
    for _ in range(120):                                 # skok latencie bez transportu = brzda ako doteraz
        started = clock.t
        clock.t += 0.5                                   # odozva zdroja sa spomalila na ~500 ms
        rate.observe(started, "ok", "refresh", True)
        clock.t += 0.5
    snap = rate.snapshot()
    assert snap["current_rps"] < 2.0 and snap["last_adjustment"]["reason"] == "latency", snap


def test_http_adaptive_store_rejects_malformed_and_hard_bound() -> None:
    """Poškodený stavový súbor sa ignoruje (žiadne NaN/inf) a prvý request nikdy neprekročí hard strop."""
    from .transport.http import PoliteHTTP

    with tempfile.TemporaryDirectory() as tmp:
        state = Path(tmp) / "rates.json"
        for payload in ({"schema": "surebet-native-rates/1", "rates": []},
                        {"schema": "surebet-native-rates/1", "rates": {"test": []}},
                        {"schema": "surebet-native-rates/1",
                         "rates": {"test": {"prematch": {"current": 10**400, "backoff": float("inf"),
                                                         "ceiling": "x",
                                                         "adjustments": [{"at": 1, "from": 0, "to": 1,
                                                                          "ceiling": 1, "reason": []},
                                                                         {"reason": "nope"}]}}}}):
            state.write_text(json.dumps(payload), encoding="utf-8")
            h = PoliteHTTP("http://test", {}, "test", min_interval=0.5, rate_state=state)
            assert h.stats()["adaptive_rate"]["current_rps"] == 2.0 and not h.paused()
        from .transport.rate import MAX_STATE_BYTES
        state.write_bytes(b"x" * (MAX_STATE_BYTES + 1))
        h = PoliteHTTP("http://test", {}, "test", min_interval=0.5, rate_state=state)
        assert h.stats()["adaptive_rate"]["current_rps"] == 2.0
        # explicitne nízky hard strop: odstup musí byť aspoň 1/hard aj na prvom requeste a po reštarte
        waits: list[float] = []
        session = _Seq(Clock(1000.0), [_Resp(), _Resp()])
        kwargs = dict(min_interval=0.25, session=session, clock=session.clock,
                      rate_wait=lambda _key, interval: waits.append(interval),
                      rate_initial_rps=0.1, rate_hard_max_rps=0.1, rate_state=state)
        state.write_text(json.dumps({"schema": "surebet-native-rates/1", "rates": {}}), encoding="utf-8")
        h = PoliteHTTP("http://test", {}, "test", **kwargs)
        assert h.interval >= 10.0 and h.max_interval >= 10.0
        assert h.get("/d").ok and waits[-1] >= 10.0
        h2 = PoliteHTTP("http://test", {}, "test", **kwargs)
        assert h2.interval >= 10.0 and h2.get("/d").ok and waits[-1] >= 10.0
        # nekladný alebo podprahový explicitný strop = jasná chyba, nie tichý prevrátený interval
        for bad in (0, -1, 0.01, float("inf"), "x"):
            try:
                PoliteHTTP("http://test", {}, "test", min_interval=0.5, rate_hard_max_rps=bad)
            except ValueError as exc:
                assert "hard_max_rps" in str(exc)
            else:
                raise AssertionError(f"hard_max_rps={bad!r} sa musí odmietnuť")
        # zlomkový strop nad technickým minimom je platný: 0,5 rps = 2 s odstup
        slow = PoliteHTTP("http://test", {}, "test", min_interval=0.25, rate_hard_max_rps=0.5)
        assert slow.interval == 2.0 and slow.stats()["adaptive_rate"]["hard_max_rps"] == 0.5
        # pôvodný veľmi dlhý interval (1/60 rps) zostáva konzistentný aj po spomalení
        legacy = PoliteHTTP("http://test", {}, "test", min_interval=60.0,
                            session=_Seq(Clock(1000.0), [_Resp(500)]), clock=Clock(1000.0),
                            rate_wait=lambda *_: None)
        assert legacy.interval == 60.0 and legacy.get("/d").error == "server_error"
        assert legacy.interval == 60.0
        # initial == hard == 4: spomalenie ani obnova nesmie prekročiť 4 rps ani ísť pod 1/4 s
        tight_clock = Clock(2000.0)
        tight = PoliteHTTP("http://test", {}, "test", min_interval=0.25,
                           session=_Seq(tight_clock, [_Resp(500)] * 3), clock=tight_clock,
                           rate_wait=lambda *_: None, rate_initial_rps=4, rate_hard_max_rps=4,
                           rate_window_sec=60, rate_state=None)
        assert (tight.rate.initial, tight.rate.ceiling, tight.rate.hard, tight.interval) == (4.0, 4.0, 4.0, 0.25)
        assert [tight.get("/d").error for _ in range(3)] == ["server_error"] * 3
        rate = tight.stats()["adaptive_rate"]
        assert abs(rate["current_rps"] - 3.0) < 1e-9 and rate["current_rps"] <= rate["hard_max_rps"]
        assert abs(1.0 / tight.interval - rate["current_rps"]) < 1e-9


def test_http_traffic_counts_socket_bytes() -> None:
    """Prenos sa meria na socketovom čítači: chunked gzip (urllib3 tell() = 0), Content-Length, POST telo,
    neprečítané telo 404 a odmietnuté spojenie. Počty sa porovnávajú s bajtmi, ktoré server naozaj zapísal/prečítal."""
    import gzip
    import io
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from .transport.http import PoliteHTTP

    payload = json.dumps({"rows": [{"id": i, "name": f"Zápas {i}"} for i in range(400)]}).encode()
    packed = gzip.compress(payload)
    seen = {}

    class Count:
        def __init__(self, f):
            self.f, self.n = f, 0

        def write(self, b):
            self.n += len(b)
            return self.f.write(b)

        def readline(self, *a):
            b = self.f.readline(*a)
            self.n += len(b)
            return b

        def read(self, *a):
            b = self.f.read(*a)
            self.n += len(b)
            return b

        def __getattr__(self, name):
            return getattr(self.f, name)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def setup(self):
            super().setup()
            self.rfile, self.wfile = Count(self.rfile), Count(self.wfile)

        def handle_one_request(self):
            self.rfile.n = self.wfile.n = 0
            super().handle_one_request()
            if self.raw_requestline:
                seen[self.path.split("?")[0]] = (self.rfile.n, self.wfile.n)

        def do_GET(self):
            if self.path.startswith("/chunked"):
                self.send_response(200)
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for i in range(0, len(packed), 700):
                    part = packed[i:i + 700]
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(part), part))
                self.wfile.write(b"0\r\n\r\n")
            elif self.path.startswith("/missing"):
                self.send_response(404)
                self.send_header("Content-Length", "4")
                self.end_headers()
                self.wfile.write(b"nope")

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(packed)))
            self.end_headers()
            self.wfile.write(packed)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.handle_error = lambda *a: None       # klient po 404 zatvorí spojenie bez čítania tela (očakávané)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        h = PoliteHTTP(f"http://127.0.0.1:{server.server_port}", {"User-Agent": "test"}, "traffic",
                       min_interval=0, rate_wait=lambda *_: None)
        r1 = h.get("/chunked", params={"q": "x"}, endpoint="list")
        assert r1.ok and r1.bytes_body == len(payload) and r1.bytes_wire > len(packed), r1
        r2 = h.post("/detail", {"id": 1}, endpoint="detail")
        assert r2.ok and r2.bytes_wire == len(packed), r2
        r3 = h.get("/missing", endpoint="detail")
        assert r3.status == 404 and not r3.ok
        deadline = time.monotonic() + 5             # server zapíše počty až po odoslaní odpovede (iné vlákno)
        while len(seen) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        t = h.traffic()
        c, ep = t["c"], t["endpoints"]
        read = {p: v[0] for p, v in seen.items()}
        wrote = {p: v[1] for p, v in seen.items()}
        assert c["requests"] == 3 and c["failed"] == 1, c
        assert ep["list"]["rx"] == wrote["/chunked"] and ep["list"]["tx"] == read["/chunked"], (ep, seen)
        assert ep["detail"]["tx"] == read["/detail"] + read["/missing"], (ep, seen)
        # 404: hlavičky áno, telo sa nečíta (zostane ako deklarované `unread`, nie ako prijaté bajty)
        assert c["failed_rx"] == wrote["/missing"] - 4 and c["unread"] == 4, (c, seen)
        assert c["rx"] == wrote["/chunked"] + wrote["/detail"] + wrote["/missing"] - 4, (c, seen)
        assert c["body"] == 2 * len(payload) and c["body_wire"] == r1.bytes_wire + len(packed), c
        assert t["schema"] == "surebet-traffic/1" and t["epoch"] and "unmeasured" not in c
        assert h.stats()["traffic"]["c"] == c and h.stats()["bytes_wire"] == r1.bytes_wire + len(packed)
    finally:
        server.shutdown()
        server.server_close()
    dead = PoliteHTTP(f"http://127.0.0.1:{server.server_port}", {}, "traffic-dead", min_interval=0,
                      rate_wait=lambda *_: None, timeout=2)
    assert dead.get("/x").error == "connection"
    c = dead.traffic()["c"]
    assert (c["requests"], c["failed"], c["unmeasured"], c.get("rx", 0)) == (1, 1, 1, 0), c
    assert PoliteHTTP("http://x", {}, "e").traffic()["epoch"] != dead.traffic()["epoch"]


def test_forced_tipos_cannot_borrow_earlier_request():
    from .refresh import RefreshCoordinator, RefreshRequest, STATUS_NOT_FOUND
    coordinator = RefreshCoordinator()
    def run(refresh):
        return coordinator.execute(RefreshRequest('Tipos', '3028563', force_fresh=True, deadline_ms=20),
                                   get_current=lambda: None, get_source_state=lambda: ('HEALTHY', True),
                                   perform_refresh=refresh)
    def earlier(req):
        later = run(lambda r: (STATUS_NOT_FOUND, None, 'missing'))
        assert later.status == STATUS_NOT_FOUND and not later.deduplicated
        return STATUS_NOT_FOUND, None, 'missing'
    assert run(earlier).status == STATUS_NOT_FOUND


def test_local_adapter_refusal_is_not_unsupported():
    from types import SimpleNamespace
    from unittest.mock import patch
    from .refresh import RefreshRequest, STATUS_ERROR
    adapter = SimpleNamespace(info=SimpleNamespace(bookmaker='Tipos'), refresh=lambda *a, **k: False)
    store = SimpleNamespace(sources=lambda *a: [SimpleNamespace(usable=True, fixtures=())])
    with patch.dict(runtime._RUNNERS, {'test': SimpleNamespace(adapter=adapter, store=store)}, clear=True):
        result = runtime.refresh_local(RefreshRequest('Tipos', '3028563', force_fresh=True))
        assert (result.status, result.error) == (STATUS_ERROR, 'adapter_refresh_failed')


def test_adapter_contracts():
    import unittest
    from . import tests_adapter_parity, tests_r39_selection, tests_registry
    suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromModule(mod)
                               for mod in (tests_registry, tests_adapter_parity, tests_r39_selection))
    result = unittest.TextTestRunner().run(suite)
    assert result.wasSuccessful(), "adapter registry, reference replay or selection receipt regression"


def run() -> None:
    status_file = runtime.STATUS_FILE
    with tempfile.TemporaryDirectory() as tmp:
        runtime.STATUS_FILE = Path(tmp) / "ingest_status.json"      # testy nesmú písať do pracovného adresára
        try:
            tests = [v for k, v in globals().items() if k.startswith("test_") and callable(v)]
            for t in tests:
                t()
        finally:
            runtime.STATUS_FILE = status_file
    print(f"ingestion.tests: OK – {len(tests)} scenárov offline")


if __name__ == "__main__":
    run()
