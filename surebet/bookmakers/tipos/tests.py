"""Testy adaptéra Tipos – offline nad zaznamenanými odpoveďami vo `fixtures/`.

Spúšťa ich `python -m surebet.tests` (registry nájde tests.py aj tests_*.py) a samostatne
`python -m surebet.bookmakers.tipos.tests`. Štýl repozitára: obyčajné `assert`, žiadna sieť, žiadne
tajné údaje, injektovaný čas. Povinná matica je v skille: references/testing.md.

PRE-MATCH stránka aj LIVE zoznam sú úplný stav, nie rozdiel (test_snapshot_delta_removal_resync). Priebežný prúd
je SignalR `livehub` (každá správa = celý zápas): test_update_stream_replay prehrá zaznamenaný prúd
`hub_stream.json.gz` vrátane duplicity, neskorej správy, stratenej správy a nového spojenia.
"""
from __future__ import annotations

import copy
import functools
import gzip
import json
import os
import tempfile
import threading
import time
from collections import deque
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import websocket

from ...ingestion import bridge, testkit
from ...ingestion.adapter import BaseHttpAdapter, BatchBuilder
from ...ingestion.contract import (BTTS, CLOSED, DOUBLE_CHANCE, DRAW_NO_BET, HANDICAP, MARGIN, MATCH,
                                   market_problems as contract_market_problems,
                                   NOT_APPLICABLE, OPEN, OVERTIME, RANGE, REGULATION, SUSPENDED, TOTALS, WINNER,
                                   Fixture, Health, Semantics)
from ...ingestion.semantics import engine_market
from ...ingestion.store import APPLIED, OddsStore
from . import INFO, api, mapping, signalr
from . import adapter as tipos_adapter
from .adapter import (COUNT, HUB_LIST_SEC, INVOKE_TIMEOUT, LIST_LAG_SEC, LIVE_GAP, REFRESH_SEC, RETRY_SEC, SUBSCRIBE,
                      UNSUBSCRIBE, TiposAdapter)

FIX = Path(__file__).parent / "fixtures"
CAPTURE_AT = 1794920764.98      # categories.json.gz (2026-11-17); každý záznam nesie vlastný čas prijatia "t"
CAPTURE_MAX_AGE = 3600.0
LISTS = ("events_28", "events_31", "events_2", "events_5", "events_41", "events_43", "events_54", "events_42")
LIVES = ("live_1", "live_2", "live_3")
HUB = "hub_stream"              # SignalR: list + odoslané volania + prijaté rámce (17. 11. 2026, fixtures/README.md)
HOCKEY_MATCH = "2968621"        # Slovan Bratislava - Banská Bystrica (event_2968621 = detail toho istého zápasu)


@functools.lru_cache(maxsize=None)
def _load(name: str):
    with gzip.open(FIX / f"{name}.json.gz") as f:
        return json.loads(f.read())


def load(name: str):
    """Záznam {"t", "path", "body", "response"} (probes = zoznam záznamov); vždy nová kópia."""
    return copy.deepcopy(_load(name))


@functools.lru_cache(maxsize=None)
def _decoded(name: str) -> dict:
    rec = _load(name)
    return api.decode(rec["response"], "Ext" if name.startswith("event_") else "Events")


def decoded(name: str) -> dict:
    return copy.deepcopy(_decoded(name))


@functools.lru_cache(maxsize=1)
def _recorded_cached() -> tuple[tuple[str, tuple[Fixture, ...]], ...]:
    rows: list[tuple[str, tuple[Fixture, ...]]] = []
    for name in LISTS + (f"event_{HOCKEY_MATCH}",):
        t = _load(name)["t"]
        tree = decoded(name)
        tree = tree["Event"]["EventTree"] if name.startswith("event_") else tree["EventTree"]
        rows.append((f"{name}.json.gz", tuple(
            mapping.prematch(str(path[0]["Id"]), path, event, confirmed_at=t, max_age=CAPTURE_MAX_AGE, observed_at=t,
                             transport="rest:event" if name.startswith("event_") else "rest:events")
            for path, event in api.walk(tree))))
    for name in LIVES:
        rec = load(name)
        rows.append((f"{name}.json.gz", tuple(
            mapping.live(str(sport["ID"]), event, confirmed_at=rec["t"], max_age=CAPTURE_MAX_AGE, observed_at=rec["t"])
            for sport in rec["response"]["ReturnValue"] for event in sport["Events"])))
    rows.append((f"{HUB}.json.gz", tuple(
        mapping.live(str(event["DisciplineID"]), event, confirmed_at=t, max_age=CAPTURE_MAX_AGE, observed_at=t,
                     detail=True) for t, event in hub_snapshots())))
    return tuple(rows)


def recorded() -> list[tuple[str, list[Fixture]]]:
    """[(názov záznamu, [contract.Fixture])] pre KAŽDÝ záznam so zápasmi a trhmi – bez siete a hodín.
    Číta to `python -m surebet.ingestion evidence tipos` (tabuľky do COVERAGE.md). Sondy `probes` (Top 1 bez
    GameIds) adaptér používa len na zistenie typov trhov, nie ako zápasy – preto tu nie sú."""
    return [(label, list(fixtures)) for label, fixtures in _recorded_cached()]


def hub_frames() -> list[tuple[float, list[tuple]]]:
    """Zaznamenané rámce SignalR -> [(čas, správy)] cez skutočný dekodér `signalr.messages`."""
    return [(t, signalr.messages(raw)) for t, raw in load(HUB)["frames"]]


def hub_snapshots() -> list[tuple[float, dict]]:
    """Výsledky subscribeToEventDetail (celý LIVE zápas); null = zápas, ktorý server neodoberá (PRE-MATCH)."""
    return [(t, m[2]) for t, msgs in hub_frames() for m in msgs
            if m[0] == "result" and isinstance(m[2], dict) and "ID" in m[2]]


# ------------------------------------------------------------------------------------------ falošný klient

def _tree(rows) -> dict:
    """[(cesta, zápas)] -> strom kategórií v tvare odpovede (každý zápas vo vlastnej vetve)."""
    sports = []
    for path, event in rows:
        node = {"Base": dict({k: v for k, v in path[-1].items() if k != "Events"}, Events=[event])}
        for base in reversed(path[:-1]):
            node = {"Base": {k: v for k, v in base.items() if k != "Events"}, "Categories": [node]}
        sports.append(node)
    return {"Categories": sports}


class Clock:
    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t


class FakeClient:
    """`TiposClient` nad záznamami: rovnaké metódy a tvary odpovedí, každé volanie dá nové objekty (ako dekódovanie)."""

    def __init__(self, sports=("31", "41"), clock=None, live="live_1"):
        self.clock = clock or Clock(CAPTURE_AT)
        self.cats = [c for c in decoded_categories() if c.get("IsVirtual") or str(c["Base"]["Id"]) in sports]
        self.rows = {sid: list(api.walk(decoded(f"events_{sid}")["EventTree"])) for sid in sports}
        self.available = {p["body"]["CategoryID"]: api.decode(p["response"], "Events").get("AvailableGames", [])
                          for p in load("probes")}
        self.declared: dict[str, int] = {}          # šport -> UnpaginatedEventCount (inak počet zápasov)
        self.extra_games: dict[str, list] = {}      # šport -> AvailableGames navyše v plnej stránke
        self.live_sports = load(live)["response"]["ReturnValue"] if live else []
        self.token = "L"
        self.details: dict[str, dict] = {}
        self.fail: api.ApiError | None = None
        self.calls: list[tuple] = []

    def _check(self, *call):
        self.calls.append(call)
        if self.fail:
            raise self.fail

    def categories(self):
        self._check("categories")
        return copy.deepcopy(self.cats), self.clock()

    def events(self, category, games, top, skip):
        self._check("events", category, None if games is None else len(games), top, skip)
        rows = self.rows[category]
        page = rows[:1] if games is None else rows[skip:skip + top]
        available = list(self.available.get(category, [])) + ([] if games is None else
                                                               self.extra_games.get(category, []))
        return copy.deepcopy({"EventTree": _tree(page), "AvailableGames": available,
                              "UnpaginatedEventCount": self.declared.get(category, len(rows))}), self.clock()

    def event(self, event_id, *, retry_session=True):
        self._check("event", event_id)
        if event_id in self.details:
            return copy.deepcopy(self.details[event_id]), self.clock()
        hits = [r for rows in self.rows.values() for r in rows if str(r[1]["Id"]) == event_id]
        return copy.deepcopy({"Event": {"EventTree": _tree(hits)}}), self.clock()

    def live(self):
        self._check("live")
        return copy.deepcopy(self.live_sports), self.clock()

    def stats(self):
        return {}

    def live_token(self):
        return self.token

    # pomocníci testov
    def event_of(self, sport: str, event_id: str) -> dict:
        return next(e for _p, e in self.rows[sport] if str(e["Id"]) == event_id)


def decoded_categories() -> list[dict]:
    return decoded_cats()["Categories"]["Categories"]


@functools.lru_cache(maxsize=None)
def _cats() -> dict:
    return api.decode(_load("categories")["response"], "Cats")


def decoded_cats() -> dict:
    return copy.deepcopy(_cats())


def detail(event: dict, type_id: str, name: str | None = None) -> dict:
    """Prvý detail natívneho typu (a názvu) v zápase zo záznamu."""
    return next(d for g in event["GameGroups"] for game in g["Games"] if mapping.type_of(game) == type_id
                and (name is None or game["Name"] == name) for d in game["Details"])


def adapter_for(client: FakeClient, clock: Clock, **kwargs) -> TiposAdapter:
    adapter = TiposAdapter(client, clock=clock, threads=False, **kwargs)
    adapter.start()
    return adapter


# ------------------------------------------------------------------------------------------ mapovanie

def _raw_counts(name: str) -> tuple[int, int, int]:
    """(zápasy, trhy = unikátne detaily, výbery) priamo zo surovej odpovede, bez mapping.py."""
    if name.startswith("live_"):
        events = [e for s in _load(name)["response"]["ReturnValue"] for e in s["Events"]]
    elif name == HUB:
        events = [e for _t, e in hub_snapshots()]
    else:
        tree = _decoded(name)
        events = [e for _p, e in api.walk(tree["Event"]["EventTree"] if name.startswith("event_") else tree["EventTree"])]
    markets = selections = 0
    for e in events:
        seen = {}
        for g in e.get("GameGroups") or ():
            for game in g.get("Games") or ():
                for d in game.get("Details") or ():
                    seen.setdefault(d["ID"], len(d.get("OddsList") or ()))
        markets += len(seen)
        selections += sum(seen.values())
    return len(events), markets, selections


# pevné počty zo záznamov 2026-11-17 (zmena záznamu = zmena tu aj v COVERAGE.md)
RECORDED = {
    "events_28": (20, 4941, 33208), "events_31": (20, 1286, 3775), "events_2": (20, 491, 1657),
    "events_5": (20, 2527, 7941), "events_41": (20, 462, 1044), "events_43": (20, 283, 566),
    "events_54": (20, 487, 1377), "events_42": (15, 253, 805), f"event_{HOCKEY_MATCH}": (1, 109, 279),
    "live_1": (64, 166, 370), "live_2": (63, 169, 378), "live_3": (63, 169, 378), HUB: (5, 261, 686),
}


def test_recorded_is_valid_and_keeps_everything():
    """Kontrakt platí a nič sa nestratilo: počty zápasov/trhov/výberov = počty v surových záznamoch."""
    rows = recorded()
    assert not testkit.recorded_problems(rows), testkit.recorded_problems(rows)[:10]
    got = {label.removesuffix(".json.gz"): (len(fx), sum(len(f.markets) for f in fx),
                                            sum(len(m.selections) for f in fx for m in f.markets))
           for label, fx in rows}
    assert got == {name: _raw_counts(name) for name in got}, got
    assert got == RECORDED, got
    by_label = dict(rows)
    # zoznam so všetkými GameIds = celá ponuka zápasu: rovnaké trhy aj kurzy ako detail toho istého zápasu
    listed = next(f for f in by_label["events_31.json.gz"] if f.id == HOCKEY_MATCH)
    single = by_label[f"event_{HOCKEY_MATCH}.json.gz"][0]
    assert listed.complete and listed.declared_markets == len(listed.markets) == 109
    assert {m.id: [s.price for s in m.selections] for m in listed.markets} == \
        {m.id: [s.price for s in m.selections] for m in single.markets}
    # LIVE zoznam nesie len hlavné trhy -> zápas nie je úplný a deklarovaný počet trhov je vyšší
    live = by_label["live_1.json.gz"]
    assert all(not f.complete and f.live for f in live)
    assert sum(f.declared_markets or 0 for f in live) > sum(len(f.markets) for f in live)
    # SignalR detail = celá ponuka: trhov presne toľko, koľko server deklaruje (DetailsCount bez opakovaní)
    hub = by_label[f"{HUB}.json.gz"]
    assert all(f.complete and f.live and f.declared_markets == len(f.markets) for f in hub)
    assert all(m.transport == "signalr" for f in hub for m in f.markets)
    listed = {str(e["ID"]): e for s in load(HUB)["list"]["response"]["ReturnValue"] for e in s["Events"]}
    assert sum(len(f.markets) for f in hub) > 2 * sum(
        len(mapping.live(f.sport_raw, listed[f.id], confirmed_at=0, max_age=1, observed_at=0).markets) for f in hub)
    # dlhodobé stávky (bez „ - “) ostávajú v kontrakte, len bez domácich/hostí
    outright = [f for label, fx in rows for f in fx if f.home is None]
    assert outright and all(" - " not in f.name for f in outright)


def test_sports_come_from_catalogue():
    """Každý šport z katalógu stávkovky je buď v mapping.SPORTS, alebo vedome nezmapovaný (uvedený v COVERAGE.md)."""
    catalogue = {str(c["Base"]["Id"]): c["Base"]["Name"] for c in decoded_categories() if not c.get("IsVirtual")}
    virtual = [c for c in decoded_categories() if c.get("IsVirtual")]
    assert len(catalogue) == 32 and len(virtual) == 6, (len(catalogue), len(virtual))
    assert {sid: catalogue[sid] for sid in mapping.SPORTS} == {
        "28": "Futbal", "31": "Hokej", "2": "Tenis", "5": "Basketbal", "41": "Volejbal", "43": "Stolný tenis",
        "54": "Hádzaná"}
    # LIVE používa tie isté ID (DisciplineID); elektronický futbal 164 je len v LIVE a zámerne bez športu scannera
    live = {str(s["ID"]): s["Name"] for s in _load("live_1")["response"]["ReturnValue"]}
    assert all(catalogue.get(sid, name) == name for sid, name in live.items()) and live["164"] == "Elektronický futbal"
    rows = dict(recorded())
    assert all(f.sport is None and f.markets for f in rows["events_42.json.gz"])        # šípky: zozbierané, nie porovnávané
    assert all(f.sport is None for f in rows["live_1.json.gz"] if f.sport_raw == "164")
    assert {f.sport_raw for f in rows["live_1.json.gz"]} - set(catalogue) == {"164"}       # e-futbal len LIVE


# pravidlá bez trhu v záznamoch (Top 20 zápasov na šport); ich tvar je overený rovnakými typmi v iných športoch
# basketbal: 2./4. štvrtina (190/192 handicap, 246 body) – záznamy majú len 1. a 3. štvrtinu tých istých typov
# s rovnakým tvarom výsledkov aj čiar
NOT_IN_RECORDINGS: set[tuple[str, str]] = {("5", "190"), ("5", "192"), ("5", "246")}


def test_semantics_rules():
    """Pre každé pravidlo v mapping.RULES: skutočný trh zo záznamu -> očakávaný význam a roly; pozmenený trh
    (iná sada výsledkov, variant, nesúhlasná čiara) -> bez významu s dôvodom."""
    found = {}
    for _label, fixtures in recorded():
        for f in fixtures:
            for m in f.markets:
                if (f.sport_raw, m.type_id) in mapping.RULES and m.semantics is not None:
                    found.setdefault((f.sport_raw, m.type_id), (f, m))
    assert set(mapping.RULES) - set(found) == NOT_IN_RECORDINGS, set(mapping.RULES) - set(found)
    for key, (f, m) in found.items():
        rule = mapping.RULES[key]
        want = rule.semantics
        if "{p}" in want.period:                 # obdobie nesie názov typu (1./2./3. tretina, set, štvrtina)
            want = replace(want, period=want.period.format(p=m.semantics.period.lstrip("abcdefghijklmnopqrstuvwxyz")[-1]))
        got = m.semantics
        if want.family == "combo":               # pravidlo nesie časti bez čiary; trh čiaru a počet kombinácií
            got = replace(got, way=0, parts=tuple(replace(p, line=None) for p in got.parts))
        assert (got == want if want.line is not None else replace(got, line=None) == want), (key, m.semantics)
        roles = [s.role for s in m.selections]
        if want.family in ("margin", "range"):
            # intervalové trhy: jediné bez roly je reziduálne „iný“; ostatné role sú platné intervaly
            assert all((r is None and mapping._norm(sel.name) in mapping._RESIDUAL)
                       or want.role_ok(r) for r, sel in zip(roles, m.selections)), (key, m.name)
            assert any(r is not None for r in roles), (key, m.name)
        else:
            assert all(s.role for s in m.selections), (key, m.name)
        assert contract_market_problems(m) == [], (key, m.name)
    hockey = FakeClient(("31",)).event_of("31", HOCKEY_MATCH)
    home, away = "Slovan Bratislava", "Banská Bystrica"

    def cls(type_id, name, odds, sport="31", teams=(home, away)):
        return mapping.classify(sport, type_id, name, odds, *teams)

    # hokej: „Zápas“ = riadny čas, „Víťaz (vrátane predĺženia a nájazdov)“ = do rozhodnutia
    reg = detail(hockey, "19")["OddsList"]
    assert cls("19", "Zápas", reg)[0] == replace(mapping.RULES["31", "19"].semantics)
    assert cls("19", "Zápas", reg)[0].scope == REGULATION and len(cls("19", "Zápas", reg)[1]) == 3
    ot = detail(hockey, "100")["OddsList"]
    sem, roles, _ = cls("100", "Víťaz (vrátane predĺženia a nájazdov)", ot)
    assert (sem.family, sem.way, sem.scope) == (WINNER, 2, OVERTIME) and sorted(roles.values()) == ["away", "home"]
    # totals: čiara z výsledkov, riadny čas vs. predĺženie podľa typu
    tot = next(d for g in hockey["GameGroups"] for game in g["Games"] if mapping.type_of(game) == "25"
               for d in game["Details"] if {o["Name"] for o in d["OddsList"]} == {"Pod (5.5)", "Nad (5.5)"})
    sem, roles, _ = cls("25", "Celkový počet gólov", tot["OddsList"])
    assert (sem.family, sem.scope, sem.line, sem.unit) == (TOTALS, REGULATION, 5.5, "goals")
    assert cls("102", "Počet gólov (vrátane predĺženia a nájazdov)", tot["OddsList"])[0].scope == OVERTIME
    # handicap: čiara domácich so znamienkom („Tím 1 (-1.5)“ -> -1.5)
    hc = [{"TipID": "a", "Name": "Tím 1 (-1.5)"}, {"TipID": "b", "Name": "Tím 2 (+1.5)"}]
    sem, roles, _ = cls("24", "Handicap", hc)
    assert (sem.family, sem.line, roles) == (HANDICAP, -1.5, {"a": "home", "b": "away"})
    assert cls("24", "Handicap", [{"TipID": "a", "Name": "Tím 1 (0)"}, {"TipID": "b", "Name": "Tím 2 (0)"}])[0].line == 0.0
    # európsky handicap: čiaru nesie názov typu, výsledky musia mať tú istú čiaru
    eh_odds = [{"TipID": "a", "Name": "Tím 1(0:2)"}, {"TipID": "b", "Name": "X (0:2)"},
               {"TipID": "c", "Name": "Tím 2 (0:2)"}]
    eh_sem, eh_roles, eh_note = cls("22", "Handicap 0:2", eh_odds, sport="28")
    assert (eh_sem.family, eh_sem.way, eh_sem.line, eh_sem.unit) == (HANDICAP, 3, -2.0, "goals") and not eh_note
    assert sorted(eh_roles.values()) == ["away", "draw", "home"]
    # opačná orientácia: „1:0“ = domáci +1
    mate = [{"TipID": "a", "Name": "Tím 1(1:0)"}, {"TipID": "b", "Name": "X (1:0)"},
            {"TipID": "c", "Name": "Tím 2 (1:0)"}]
    assert cls("22", "Handicap 1:0", mate, sport="28")[0].line == 1.0
    # pozmenené trhy -> bez významu s dôvodom
    bad = [
        (cls("19", "Zápas", reg[:2]), "neočakávaná sada výsledkov"),                       # chýba výsledok
        (cls("19", "Zápas (vrátane predĺženia)", reg), "názov typu trhu nesedí s pravidlom"),
        (cls("25", "Celkový počet gólov", [tot["OddsList"][0]]), "chýba strana alebo rôzne čiary"),
        (cls("25", "Celkový počet gólov", [{"TipID": "a", "Name": "Pod (5.5)"}, {"TipID": "b", "Name": "Nad (6.5)"}]),
         "chýba strana alebo rôzne čiary"),
        (cls("24", "Handicap", [{"TipID": "a", "Name": "Tím 1 (-1.5)"}, {"TipID": "b", "Name": "Tím 2 (-1.5)"}]),
         "handicap strán nie je zrkadlový"),
        (cls("24", "Handicap", [{"TipID": "a", "Name": "Tím 1 (-1.5)"}, {"TipID": "a", "Name": "Tím 2 (+1.5)"}]),
         "duplicitné výsledky"),
        (cls("6", "8. set - Víťaz", [{"TipID": "a", "Name": "1"}, {"TipID": "b", "Name": "2"}], sport="2"),
         "názov typu trhu nesedí s pravidlom"),                        # set8: mimo rozsahu setov scannera
        (cls("27", "Iný tím celkový počet gólov", tot["OddsList"], sport="28"), "názov typu trhu nesedí s pravidlom"),
        (cls("27", f"{home} celkový počet gólov", tot["OddsList"], sport="28", teams=(home, home)),
         "tímy zápasu sa nedajú rozlíšiť"),
        (cls("21", "Stávka bez remízy", _odds(["1", "X", "2"])), "neočakávaná sada výsledkov"),
        (cls("22", "Handicap 0:1", eh_odds, sport="28"), "neočakávané výsledky"),   # čiara názvu ≠ výsledkov
        (cls("19", "Zápas", reg, sport="42"), mapping.UNVERIFIED),                         # nezmapovaný šport
    ]
    for (sem, roles, note), why in bad:
        assert sem is None and roles == {} and note == why, (sem, note, why)
    # futbalové góly tímu: názov typu = presné meno tímu, strana podľa typu 27/28
    soccer = dict(recorded())["events_28.json.gz"]
    team = next(m for f in soccer for m in f.markets if m.type_id == "28" and m.semantics)
    assert team.semantics.side == "away"


def _market_lookup():
    """Čítanie mnohých trhov nad jednou čerstvou sadou záznamov pre konkrétny test."""
    rows = recorded()

    def markets(tid, sport, name=None):
        out = [(f, m) for _, fixtures in rows for f in fixtures if f.sport_raw == sport
               for m in f.markets if m.type_id == tid and m.semantics is not None
               and (name is None or m.name == name)]
        assert out, (tid, sport, name)
        return out

    def first(tid, sport, name=None):
        return markets(tid, sport, name)[0]

    return first, markets


def _odds(names):
    return [{"TipID": chr(ord("a") + i), "Name": n} for i, n in enumerate(names)]


def test_new_market_families():
    """Nové pravidlá 2026-11-23: skutočný zaznamenaný trh -> očakávaný Semantics a kľúč scannera;
    pozmenené trhy -> bez významu s dôvodom (obdobie/čiara/rozsah/verzia názvu)."""
    _first, _ = _market_lookup()
    _B = BTTS


    def key(f, m):
        return engine_market(f.sport, m.semantics)[0]

    # basketbal: body/základ vs. predĺženie (semantics.scope = overtime/regulation)
    f, m = _first("183", "5")
    assert m.name == "Počet bodov (vrátane predĺženia)" and m.semantics.scope == OVERTIME
    assert key(f, m).startswith("pts_totals_"), key(f, m)
    f, m = _first("182", "5")
    assert key(f, m).startswith("pts_ah_"), key(f, m)
    f, m = _first("25", "5")                       # „Celkový počet bodov“ = riadny čas (čl. 14)
    assert m.semantics.scope == REGULATION and key(f, m).startswith("rt_pts_totals_"), key(f, m)
    f, m = _first("24", "5")                       # „Handicap“ bez OT v názve = riadny čas
    assert m.semantics.scope == REGULATION and key(f, m).startswith("rt_pts_ah_"), key(f, m)
    # basketbal 1. polčas: body, handicap, víťaz, tímové body
    f, m = _first("69", "5")
    assert key(f, m).startswith("1h_pts_totals_"), key(f, m)
    f, m = _first("68", "5")
    assert key(f, m).startswith("1h_pts_ah_"), key(f, m)
    f, m = _first("70", "5")
    assert m.semantics.side == "home" and key(f, m).startswith("home_1h_pts_totals_"), key(f, m)
    f, m = _first("71", "5")
    assert m.semantics.side == "away" and key(f, m).startswith("away_1h_pts_totals_"), key(f, m)
    f, m = _first("89", "5")
    assert key(f, m).startswith("2h_pts_totals_"), key(f, m)
    f, m = _first("64", "5")
    assert key(f, m) == "1h_h2h" and m.semantics.way == 3, key(f, m)
    # štvrtiny: víťaz, body, handicap (obdobie podľa názvu)
    q = {(t, n): _first(t, "5", n) for t, n in [("187", "1. štvrtina"), ("187", "4. štvrtina"),
                                                  ("243", "1. štvrtina - Počet bodov"), ("245", "3. štvrtina - Počet bodov"),
                                                  ("189", "1. štvrtina - Handicap"), ("191", "3. štvrtina - Handicap")]}
    assert q[("187", "1. štvrtina")][1].semantics.period == "quarter1" and key(q[("187", "1. štvrtina")][0], q[("187", "1. štvrtina")][1]) == "q1_h2h"
    assert q[("187", "4. štvrtina")][1].semantics.period == "quarter4"
    assert q[("243", "1. štvrtina - Počet bodov")][1].semantics.period == "quarter1"
    assert q[("245", "3. štvrtina - Počet bodov")][1].semantics.period == "quarter3"
    assert q[("191", "3. štvrtina - Handicap")][1].semantics.period == "quarter3"
    assert key(q[("243", "1. štvrtina - Počet bodov")][0], q[("243", "1. štvrtina - Počet bodov")][1]).startswith("q1_pts_totals_")
    # futbal: 2. polčas totals + polčasové AH + európske handicapy
    f, m = _first("89", "28")
    assert key(f, m) == "2h_totals_0.5", key(f, m)
    f, m = _first("81", "28")
    assert key(f, m) == "2h_h2h" and m.semantics.way == 3, key(f, m)
    f, m = _first("74", "28")
    assert key(f, m) == "1h_btts" and m.semantics.family == _B, key(f, m)
    f, m = _first("94", "28")
    assert key(f, m) == "2h_btts" and m.semantics.family == _B, key(f, m)
    for tid, side, period in (("70", "home", "1h"), ("71", "away", "1h"), ("90", "home", "2h"), ("91", "away", "2h")):
        f, m = _first(tid, "28")
        assert m.semantics.side == side and key(f, m).startswith(f"{side}_{period}_totals_"), (tid, key(f, m))
    # zámena Tím1/Tím2 v názve typu: pravidlo typu 70 ho neprijme (strana sa nikdy neodvodí z iného typu)
    f, m = _first("70", "28")
    odds = [{"TipID": s.id, "Name": s.name} for s in m.selections]
    assert mapping.classify("28", "70", "1. polčas - Tím2 počet gólov", odds, f.home, f.away)[0] is None
    f, m = _first("68", "28")
    assert key(f, m) == "1h_ah_-1.0", key(f, m)
    f, m = _first("85", "28")
    assert key(f, m) == "2h_ah_-1.0", key(f, m)
    f, m = _first("22", "28")
    assert m.semantics.way == 3 and key(f, m) == "eh_-1.0", (m.name, key(f, m))
    f, m = _first("169", "28")
    assert key(f, m) == "1h_eh_-1.0" and m.semantics.period == "half1", key(f, m)
    f, m = _first("487", "28")
    assert key(f, m) == "2h_eh_-1.0" and m.semantics.period == "half2", key(f, m)
    # hokej: tretiny, BTTS, tímové góly (scope riadny čas)
    f, m = _first("105", "31")
    assert m.semantics.period == "period1" and key(f, m) == "p1_h2h", key(f, m)
    f, m = _first("107", "31")
    assert key(f, m).startswith("p1_totals_"), key(f, m)
    f, m = _first("110", "31")
    assert key(f, m) == "p1_btts" and m.semantics.family == _B, key(f, m)
    f, m = _first("113", "31")
    assert key(f, m).startswith("p1_ah_"), key(f, m)
    f, m = _first("27", "31")
    assert m.semantics.side == "home" and key(f, m).startswith("home_rt_totals_"), key(f, m)
    f, m = _first("28", "31")
    assert m.semantics.side == "away" and key(f, m).startswith("away_rt_totals_"), key(f, m)
    f, m = _first("22", "31")
    assert key(f, m) == "rt_eh_-1.0", key(f, m)
    # hádzaná: základné trhy + 1. polčas
    f, m = _first("25", "54")
    assert key(f, m).startswith("rt_totals_"), key(f, m)
    f, m = _first("24", "54")
    assert key(f, m).startswith("rt_ah_") and m.semantics.line == 0.5, key(f, m)
    f, m = _first("69", "54")
    assert key(f, m).startswith("1h_totals_"), key(f, m)
    f, m = _first("27", "54")
    assert m.semantics.side == "home", m.semantics
    # tenis: gemy a sety
    f, m = _first("3", "2")
    assert m.semantics.unit == "games" and key(f, m).startswith("games_ah_"), key(f, m)
    f, m = _first("4", "2")
    assert key(f, m).startswith("games_totals_"), key(f, m)
    f, m = _first("7", "2")
    assert key(f, m).startswith("set1_games_totals_"), key(f, m)
    f, m = _first("175", "2")
    assert key(f, m).startswith("set1_games_ah_"), key(f, m)
    f, m = _first("9", "2")
    assert key(f, m).startswith("sets_ah_"), key(f, m)
    # volejbal / stolný tenis: body + sety
    f, m = _first("265", "41")
    assert m.semantics.period == "set1" and key(f, m).startswith("set1_pts_ah_"), key(f, m)
    f, m = _first("266", "41")
    assert key(f, m).startswith("set1_pts_totals_"), key(f, m)
    f, m = _first("196", "41")
    assert key(f, m).startswith("pts_ah_"), key(f, m)
    f, m = _first("27", "41")
    assert key(f, m).startswith("home_pts_totals_"), key(f, m)
    f, m = _first("6", "41")
    assert key(f, m) == "set1_h2h" and m.semantics.period == "set1", key(f, m)
    f, m = _first("277", "43")
    assert key(f, m) == "set1_h2h", key(f, m)
    f, m = _first("279", "43")
    assert key(f, m).startswith("set1_pts_ah_"), key(f, m)
    f, m = _first("280", "43")
    assert key(f, m).startswith("set1_pts_totals_"), key(f, m)
    f, m = _first("196", "43")
    assert key(f, m).startswith("pts_ah_"), key(f, m)

    # ------------- negatíva: pozmenené skutočné trhy
    hockey = FakeClient(("31",)).event_of("31", HOCKEY_MATCH)
    home, away = "Slovan Bratislava", "Banská Bystrica"

    def cls(type_id, name, odds, sport="31", teams=(home, away)):
        return mapping.classify(sport, type_id, name, odds, *teams)

    pric = {"Pod (1.5)": "0", "Nad (1.5)": "0"}
    u = _odds(["Pod (1.5)", "Nad (1.5)"])
    neg = [
        # iná čiara / iné znamienko v AH
        (cls("113", "1. tretina - Handicap", _odds(["Tím 1 (0.5)", "Tím 2 (+0.5)"]), sport="31"),
         "handicap strán nie je zrkadlový"),
        (cls("182", "Handicap (vrátane predĺženia)", _odds(["Tím 1 (-1.5)", "Tím 2 (+1.5)"]), sport="5")[0].scope
         if False else cls("182", "Handicap (vrátane predĺženia)", _odds(["Tím 1 (-2.5)", "Tím 2 (-2.5)"]), sport="5"),
         "handicap strán nie je zrkadlový"),
        # chybajúca strana pri over/under
        (cls("25", "Celkový počet bodov", u[:1], sport="5"), "chýba strana alebo rôzne čiary"),
        # typ 105 bez zodpovedajúcej sady výsledkov (tu totals-podoba), iný tvar
        (cls("105", "1. tretina", u, sport="31"), "neočakávaná sada výsledkov"),
        # pripevnené obdobie: typ 107 je len 1. tretina – názov 2. tretiny nesmie prejsť ako period2
        (cls("107", "2. tretina - Počet gólov", u, sport="31"), "názov typu trhu nesedí s pravidlom"),
        (cls("189", "3. štvrtina - Handicap",
             [{"TipID": "a", "Name": "Tím 1 (-7.5)"}, {"TipID": "b", "Name": "Tím 2 (+7.5)"}], sport="5"),
         "názov typu trhu nesedí s pravidlom"),
        # neznámy variant názvu počtu bodov
        (cls("25", "Celkový počet bodov (vrátane predĺženia)", u, sport="5"), "názov typu trhu nesedí s pravidlom"),
        # „2. set a zápas“ je kombinácia, nie samostatný set
        (cls("6", "2. set a zápas", [{"TipID": "a", "Name": "1"}, {"TipID": "b", "Name": "2"}], sport="41"),
         "názov typu trhu nesedí s pravidlom"),
    ]
    for (sem, roles, note), why in neg:
        assert sem is None and roles == {} and note == why, (sem, note, why)


def test_period_team_totals_and_htft():
    """Pravidlá 2026-11-26: tímový počet v tretine/štvrtine, gemy hráča, počet setov, polčas/zápas, rozdiel
    1. štvrtiny. Zaznamenaný trh -> presný kľúč scannera; trh iného významu (iná strana/obdobie, jednosmerný
    počet, presný počet setov) -> bez významu."""
    _first, _ = _market_lookup()

    def key(f, m):
        return engine_market(f.sport, m.semantics)[0]

    # hokej: tímové góly v tretine – obdobie z predpony názvu, strana z natívneho typu 430/438/441 vs 431/439/442
    for tid, side, per in (("430", "home", 1), ("431", "away", 1), ("438", "home", 2), ("439", "away", 2),
                           ("441", "home", 3), ("442", "away", 3)):
        f, m = _first(tid, "31")
        assert (m.semantics.family, m.semantics.side, m.semantics.period, m.semantics.unit,
                m.semantics.scope) == (TOTALS, side, f"period{per}", "goals", REGULATION), (tid, m.semantics)
        assert key(f, m).startswith(f"{side}_p{per}_totals_"), (tid, key(f, m))
    # šesť rôznych trhov: tretiny ani strany sa medzi sebou neporovnávajú
    assert len({key(*_first(t, "31")) for t in ("430", "431", "438", "439", "441", "442")}) == 6
    assert not key(*_first("430", "31")).startswith("home_rt_totals")      # nie je tímový počet za zápas

    # basketbal: body tímu v 1. štvrtine (194 domáci, 195 hostia) a rozdiel 1. štvrtiny
    for tid, side in (("194", "home"), ("195", "away")):
        f, m = _first(tid, "5")
        assert (m.semantics.side, m.semantics.period, m.semantics.unit) == (side, "quarter1", "points"), tid
        assert key(f, m).startswith(f"{side}_q1_pts_totals_"), (tid, key(f, m))
    f, m = _first("497", "5")
    assert m.semantics.period == "quarter1" and key(f, m) == "q1_pts_margin", key(f, m)
    assert {s.name: s.role for s in m.selections} == {"Tím 1 o 3+": "3:", "Tím 2 o 3+": ":-3", "Iný": None}

    # tenis: gemy hráča (170 prvý uvedený, 171 druhý) a počet setov
    for tid, side in (("170", "home"), ("171", "away")):
        f, m = _first(tid, "2")
        assert (m.semantics.side, m.semantics.unit, m.semantics.period) == (side, "games", MATCH), tid
        assert key(f, m).startswith(f"{side}_games_totals_"), (tid, key(f, m))
    f, m = _first("350", "2")
    assert key(f, m) == "sets_totals_2.5" and m.semantics.unit == "sets", key(f, m)

    # basketbal: výsledok a počet bodov v úseku (kombinácia 3 × 2); handicap × počet sa vyjadriť nedá
    f, m = _first("2370", "5")
    assert key(f, m).startswith("x:q1_h2h&q1_pts_totals_") and m.semantics.way == 6, key(f, m)
    assert len(m.selections) == 6
    f, m = _first("2372", "5")
    assert key(f, m).startswith("x:1h_h2h&1h_pts_totals_") and m.semantics.way == 6, key(f, m)

    # polčas / zápas = 9 kombinácií výsledku 1. polčasu a zápasu (hádzaná s riadnym časom zápasu)
    f, m = _first("46", "28")
    assert key(f, m) == "x:1h_h2h&h2h" and m.semantics.way == 9 and len(m.selections) == 9, key(f, m)
    f, m = _first("46", "54")
    assert key(f, m) == "x:1h_h2h&h2h_regtime" and len(m.selections) == 9, key(f, m)
    assert {s.role for s in m.selections} == {"home+home", "home+draw", "home+away", "draw+home", "draw+draw",
                                             "draw+away", "away+home", "away+draw", "away+away"}

    # ------------- negatíva: pozmenené skutočné trhy
    f, m = _first("430", "31")
    odds = [{"TipID": s.id, "Name": s.name} for s in m.selections]

    def cls(type_id, name, odds, sport="31", teams=("Slovan Bratislava", "Banská Bystrica")):
        return mapping.classify(sport, type_id, name, odds, *teams)

    # meno druhého tímu pri type domácich: strana sa nikdy neodvodí z názvu iného typu
    assert cls("430", f"1. tretina - {f.away} počet gólov", odds) == (None, {}, "názov typu trhu nesedí s pravidlom")
    # „Nad (0.5)“/„Pod (1.5)“ = rôzne čiary; jednosmerný trh (len „Nad“) sa neporovnáva
    assert cls("430", m.name, [{"TipID": "a", "Name": "Nad (0.5)"}, {"TipID": "b", "Name": "Pod (1.5)"}]) == \
        (None, {}, "chýba strana alebo rôzne čiary")
    assert cls("430", m.name, odds[:1]) == (None, {}, "chýba strana alebo rôzne čiary")
    # štvrťinový tímový počet neprijme polčasový názov a naopak (obdobie je v názve typu)
    assert cls("194", "1. polčas - Slovan Bratislava počet bodov", odds, sport="5") == \
        (None, {}, "názov typu trhu nesedí s pravidlom")
    assert cls("69", "1. štvrtina - Počet bodov", odds, sport="5") == (None, {}, "názov typu trhu nesedí s pravidlom")
    # počet setov musí byť nad/pod; presný počet setov (typ 173) ostáva bez významu
    assert cls("350", "Počet setov", _odds(["Pod (2.5)"]), sport="2") == (None, {}, "chýba strana alebo rôzne čiary")
    exact = next(m for f in dict(recorded())["events_2.json.gz"] for m in f.markets if m.type_id == "173")
    assert exact.semantics is None and "presný počet setov" in exact.note, exact.note
    # polčas / zápas: kombinácia s neznámym tokenom sa nespracuje, basketbal (predĺženie) ostáva bez významu
    assert cls("46", "1. polčas / zápas", _odds(["Tím 1 / Remíza", "Tím 2 / Tím 2"]), sport="28") == \
        (None, {}, "neočakávané výsledky")
    assert cls("46", "1. polčas / zápas", _odds(["Tím 1 / Tím 1 / Tím 2"]), sport="54") == \
        (None, {}, "neočakávané výsledky")
    basket = dict(recorded())["events_5.json.gz"]
    assert all(m.semantics is None for f in basket for m in f.markets if m.type_id == "46")
    # handicap × počet bodov (2371/2373): kombinácia s handicapom nemá kľúč scannera
    assert all(m.semantics is None for f in basket for m in f.markets if m.type_id in ("2371", "2373"))


def test_intervals_dnb_dc_markets():
    """Nové intervalové/DNB/dvojtipové pravidlá 2026-11-24: zaznamenané trhy -> presné Semantics, roly
    „od:do“ a kľúč scannera; reziduálny výber bez roly; pozmenené trhy -> bez významu s dôvodom."""
    _first, _markets = _market_lookup()

    def key(f, m):
        return engine_market(f.sport, m.semantics)[0]

    def first(tid, sport, name=None):
        return _first(tid, sport, name)

    # víťazný rozdiel: futbal/hokej/hádzaná = góly v riadnom čase; roly podľa názvov výsledkov
    f, m = first("23", "28")
    assert (m.semantics.family, m.semantics.way, m.semantics.scope, m.semantics.unit) == (MARGIN, 1, REGULATION,
                                                                                           "goals")
    assert key(f, m) == "margin"
    roles = {s.name: s.role for s in m.selections}
    assert roles["X"] == "0:0" and roles["Tím 1 o 1"] == "1:1" and roles["Tím 1 o 3+"] == "3:"
    assert roles["Tím 2 o 2"] == "-2:-2" and roles["Tím 2 o 3+"] == ":-3"
    f, m = first("23", "31")
    assert key(f, m) == "rt_margin" and m.semantics.period == "match"
    f, m = first("23", "54")
    assert key(f, m) == "rt_margin"
    assert {s.name: s.role for s in m.selections}["Tím 1 o 1-5"] == "1:5"
    f, m = first("23", "54")
    # basketbal: len varianta „vrátane predĺženia“; hrubá má reziduálne „Iný“ bez roly, jemná pásma
    b495 = [(f, m) for f, m in _markets("495", "5")]
    coarse = next(m for f, m in b495 if "Iný" in {s.name for s in m.selections})
    fine = max((m for f, m in b495), key=lambda m: len(m.selections))
    assert (m.semantics.family for m in (coarse,)) and coarse.semantics.scope == OVERTIME
    sel = {s.name: s.role for s in coarse.selections}
    assert sel["Iný"] is None and sel["Tím 1 o 6+"] == "6:" and sel["Tím 2 o 6+"] == ":-6"
    sel = {s.name: s.role for s in fine.selections}
    assert sel["Tím 1 o 11-15"] == "11:15" and sel["Tím 2 o 21-25"] == "-25:-21" and sel["Tím 1 o 26+"] == "26:"
    bf = next(f for f, m in b495 if m is fine)
    assert engine_market(bf.sport, fine.semantics)[0] == "pts_margin"
    # presný počet / rozpätie gólov futbal (riadny čas)
    f, m = first("29", "28")
    assert (m.semantics.family, m.semantics.way, m.semantics.scope, m.semantics.unit) == (RANGE, 1, REGULATION,
                                                                                           "goals")
    assert key(f, m) == "range"
    assert {s.name: s.role for s in m.selections}["5+"] == "5:"
    f, m = first("32", "28")
    assert key(f, m) == "range" and {s.name: s.role for s in m.selections}["0-1"] == "0:1"
    f, m = first("72", "28")
    assert key(f, m) == "1h_range"
    f, m = first("92", "28")
    assert key(f, m) == "2h_range" and m.semantics.period == "half2"
    # tímový presný počet gólov: názov nesie meno tímu, side podľa typu 30/31
    f, m = first("30", "28")
    assert m.semantics.side == "home" and key(f, m) == "home_range" and m.name == f"{f.home} presný počet gólov"
    f, m = first("31", "28")
    assert m.semantics.side == "away" and key(f, m) == "away_range" and m.name == f"{f.away} presný počet gólov"
    # stávka bez remízy a dvojtip: hokej, hádzaná, polčasy, tretiny, štvrtiny
    f, m = first("21", "31")
    assert m.semantics.family == DRAW_NO_BET and m.semantics.scope == REGULATION and key(f, m) == "dnb"
    assert sorted(s.role for s in m.selections) == ["away", "home"]
    f, m = first("21", "54")
    assert key(f, m) == "dnb"
    f, m = _first("112", "31")
    assert m.semantics.period == "period1" and key(f, m) == "p1_dnb", key(f, m)
    f, m = first("117", "31")
    assert m.semantics.family == DOUBLE_CHANCE and m.semantics.period == "period1" and key(f, m) == "p1_dc"
    f, m = first("20", "54")
    assert key(f, m) == "dc" and sorted(s.role for s in m.selections) == ["12", "1X", "X2"]
    f, m = _first("66", "28")
    assert m.semantics.period == "half1" and key(f, m) == "1h_dc", key(f, m)
    f, m = first("67", "28")
    assert key(f, m) == "1h_dnb" and m.semantics.family == DRAW_NO_BET
    f, m = first("82", "54")
    assert key(f, m) == "2h_dc"
    f, m = first("83", "54")
    assert key(f, m) == "2h_dnb"
    f, m = first("188", "5")
    assert m.semantics.period == "quarter1" and key(f, m) == "q1_dnb", key(f, m)
    f, m = first("67", "5")
    assert key(f, m) == "1h_dnb"

    # ------------- negatíva
    soccer = dict(recorded())["events_28.json.gz"]
    home = next(f.home for f in soccer if f.home)
    away = next(f.away for f in soccer if f.away and f.away != f.home)

    def cls(type_id, name, odds, sport="28", teams=(home, away)):
        return mapping.classify(sport, type_id, name, odds, *teams)

    marg = _odds(["X", "Tím 1 o 1", "Tím 2 o 1"])
    rng = _odds(["0", "1", "2+"])
    neg = [
        # OT-variant nesmie prejsť cez pravidlo riadneho času: basketbal nemá typ 23 vôbec
        (cls("23", "Víťazný rozdiel (vrátane predĺženia)", marg, sport="5"),
         mapping.UNVERIFIED),
        (cls("495", "Víťazný rozdiel", _odds(["Tím 1 o 1-5", "Tím 2 o 1-5", "X"]), sport="5"),
         "názov typu trhu nesedí s pravidlom"),
        # dva výsledky s rovnakým intervalom -> trhy odmietnuté
        (cls("29", "Presný počet gólov", _odds(["1", "1-1"]), "28"), "duplicitné výsledky"),
        (cls("23", "Víťazný rozdiel", _odds(["Tím 1 o 1", "Tím 1 o 1-1"]), "28"), "duplicitné výsledky"),
        # neznámy tvar výsledku: interval bez roly, trh bez intervalov vôbec = bez významu
        (cls("29", "Presný počet gólov", _odds(["málo", "veľa"])),
         "neočakávané výsledky"),
        # reziduálny/neznámy výber zostáva bez roly, ostatným rola zostáva
        (cls("32", "Rozpätie gólov", _odds(["0-1", "2-3", "4-5", "6+", "Iné"])),
         None),
        # hokejové DNB s troma výsledkami (1/X/2) nesedí na 2-cestu
        (cls("21", "Stávka bez remízy", _odds(["1", "X", "2"]), sport="31"),
         "neočakávaná sada výsledkov"),
        # obdobie podľa názvu: tretina bez čísla nesedí
        (cls("112", "tretina - Stávka bez remízy", _odds(["1", "2"]), sport="31"),
         "názov typu trhu nesedí s pravidlom"),
        (cls("188", ". štvrtina - Stávka bez remízy", _odds(["1", "2"]), sport="5"),
         "názov typu trhu nesedí s pravidlom"),
        # tímový presný počet gólov s cudzím menom tímu
        (cls("30", "Nikto presný počet gólov", rng, "28"), "názov typu trhu nesedí s pravidlom"),
        (cls("31", f"{home} presný počet gólov", rng, "28"), "názov typu trhu nesedí s pravidlom"),
    ]
    for res, why in neg:
        sem, roles, note = res
        if why is None:                       # reziduálny výber: význam aj roly ostanú, „Iný“ bez roly
            assert sem is not None and roles and set(roles.values()) == {"0:1", "2:3", "4:5", "6:"}, (sem, roles)
            continue
        assert sem is None and roles == {} and note == why, (sem, note, why)
    # hokej: DNB v riadnom čase (101/102 sú OT varianty, tie zostávajú overené ako overtime)
    f, m = first("101", "31")
    assert m.semantics.scope == OVERTIME and key(f, m).startswith("ah_"), key(f, m)


_COMBO_KEYS = {("28", "44"): "x:h2h&totals_", ("31", "44"): "x:h2h_regtime&rt_totals_",
               ("54", "44"): "x:h2h_regtime&rt_totals_", ("5", "44"): "x:h2h_regtime&rt_pts_totals_",
               ("28", "78"): "x:1h_h2h&1h_totals_", ("28", "248"): "x:2h_h2h&2h_totals_",
               ("28", "42"): "x:h2h&btts", ("28", "77"): "x:1h_h2h&1h_btts", ("28", "247"): "x:2h_h2h&2h_btts",
               ("28", "43"): "x:totals_", ("28", "484"): "x:1h_h2h&h2h&totals_",
               ("28", "485"): "x:1h_h2h&h2h&1h_totals_"}


def test_combo_markets():
    """Kombinované trhy (jeden trh ponuky, nie BetBuilder): každý zaznamenaný trh dá kľúč scannera a presne
    možné výsledky (Tipos vynecháva nemožné, napr. 484 s 14 výsledkami); pozmenené trhy -> bez významu."""
    from ...markets import combo_outcomes
    _first, _markets = _market_lookup()
    seen = set()
    for (sport, tid), prefix in _COMBO_KEYS.items():
        for f, m in _markets(tid, sport):
            k = engine_market(f.sport, m.semantics)[0]
            assert k and k.startswith(prefix), (tid, sport, k)
            assert {s.role for s in m.selections} == set(combo_outcomes(k)), (tid, k, m.name)
            seen.add((sport, tid))
    assert seen == set(_COMBO_KEYS), set(_COMBO_KEYS) - seen
    m = next(m for f, m in _markets("484", "28") if len(m.selections) == 14)
    roles = {s.name: s.role for s in m.selections}
    assert len(roles) == 14 and roles["X / Tím 1 a pod (1.5)"] == "draw+home+under", roles
    assert "Tím 1 / Tím 2 a pod (1.5)" not in roles      # nemožné: polčas domáci, zápas hostia, najviac 1 gól
    f, m = _first("43", "28")
    assert {s.name: s.role for s in m.selections}["Pod (2.5) a nie"] == "under+no"

    def cls(type_id, name, names, sport="28"):
        return mapping.classify(sport, type_id, name, _odds(names), "Domáci", "Hostia")

    six = ["Tím 1 a pod (2.5)", "Tím 1 a nad (2.5)", "X a pod (2.5)", "X a nad (2.5)", "Tím 2 a pod (2.5)",
           "Tím 2 a nad (2.5)"]
    sem, roles, note = cls("44", "1x2 a celkový počet gólov", six)
    assert engine_market("soccer", sem)[0] == "x:h2h&totals_2.5" and roles["c"] == "draw+under", (sem, note)
    neg = [
        (cls("44", "1x2 a celkový počet gólov", six[:5] + ["Tím 2 a nad (3.5)"]), "rôzne čiary alebo nie polová čiara"),
        (cls("44", "1x2 a celkový počet gólov", [n.replace("2.5", "2") for n in six]),
         "rôzne čiary alebo nie polová čiara"),
        (cls("44", "1x2 a celkový počet gólov", six[:5] + ["Tím 3 a nad (2.5)"]), "neočakávané výsledky"),
        (cls("44", "1x2 a celkový počet gólov", six[:5] + ["Tím 1 a pod (2.5)"]), "duplicitné výsledky"),
        (cls("42", "výsledok a obaja dajú gól", ["Tím 1 / áno / nie"]), "neočakávané výsledky"),
        (cls("43", "počet gólov v zápase a obaja dajú gól", ["áno a Nad (2.5)"]), "neočakávané výsledky"),
        (cls("44", "1x2 a celkový počet bodov", six), "názov typu trhu nesedí s pravidlom"),
        # dvojtip × góly/BTTS sú prekrývajúce sa výsledky, nie rozklad -> zostávajú bez významu
        (cls("54", "Dvojtip a počet gólov", ["1X a pod (2.5)", "X2 a nad (2.5)"]), None),
        (cls("53", "Dvojtip a obaja dajú gól", ["1X / áno", "12 / nie"]), None),
    ]
    for (sem, roles, note), why in neg:
        assert sem is None and roles == {} and (why is None or note == why), (sem, note, why)


def test_combo_price_consistency():
    """Dôkaz významu kombinácií: marginála normalizovaných implied pravdepodobností kombinovaného trhu sa zhoduje
    so samostatným trhom toho istého zápasu (1/X/2, počet gólov pri rovnakej čiare, BTTS, polčasy) do 3,1 p. b.
    Prehodené strany alebo nad/pod by dali desiatky p. b."""
    from ...markets import combo_parts
    worst, checked = 0.0, 0
    for _label, fixtures in recorded():
        for f in fixtures:
            plain, combos = {}, []
            for m in f.markets:
                k = m.semantics and engine_market(f.sport, m.semantics)[0]
                if not k:
                    continue
                sel = {s.role: s.price for s in m.selections if s.role and s.price and s.price > 1}
                (combos.append((k, sel)) if k.startswith("x:") else plain.setdefault(k, sel))
            for k, sel in combos:
                tot = sum(1 / p for p in sel.values())
                for i, part in enumerate(combo_parts(k)):
                    ref = plain.get(part)
                    if not ref:
                        continue
                    rtot = sum(1 / p for p in ref.values())
                    for role, p in ref.items():
                        marg = sum(1 / q for o, q in sel.items() if o.split("+")[i] == role) / tot
                        worst, checked = max(worst, abs(marg - 1 / p / rtot)), checked + 1
    assert checked > 1500 and worst < 0.031, (checked, worst)

# ------------------------------------------------------------------------------------------ adaptér

def _pump(adapter, store) -> dict:
    return {b.source: (b, store.apply(b)) for b in adapter.collect()}


def test_http_base_streams_and_resync():
    """Oba prúdy používajú vlastnú kontinuitu aj po potvrdení a resyncu druhého prúdu."""
    clock = Clock(CAPTURE_AT)
    client = FakeClient(("31",), clock)
    adapter = adapter_for(client, clock)
    assert isinstance(adapter, BaseHttpAdapter)
    assert not adapter.ready() and not adapter.ready(live=True)
    adapter.cycle()
    assert adapter.ready() and not adapter.ready(live=True)
    adapter.poll()
    assert adapter.ready(live=True)
    pre, live = adapter.collect()
    assert (pre.source, live.source) == ("prematch", "live")
    assert pre.epoch == adapter._prematch.epoch != live.epoch == adapter._live_batches.epoch
    for batch in (pre, live):
        assert batch.bookmaker == "Tipos" and batch.kind == "snapshot" and batch.seq == 1
        assert batch.fixtures and all(f.live == (batch.source == "live") for f in batch.fixtures)
        assert all(f.url == f"https://tipkurz.etipos.sk/zapas/{f.id}" for f in batch.fixtures)

    clock.t += 1
    adapter.cycle()
    adapter.poll()
    adapter.resync("other")
    for batch, first in zip(adapter.collect(), (pre, live), strict=True):
        assert (batch.kind, batch.epoch, batch.seq, batch.after) == ("delta", first.epoch, 2, 1)
        assert batch.at == clock.t and not batch.fixtures
        assert batch.confirmed == tuple((f.id, clock.t) for f in first.fixtures)
        assert bool(batch.selection_confirmed) == (batch.source == "prematch")

    for source, expected in (("live", (("delta", 2), ("snapshot", 3))),
                             ("prematch", (("snapshot", 3), ("delta", 3)))):
        adapter.resync(source)
        batches = adapter.collect()
        assert tuple((b.kind, b.seq) for b in batches) == expected
        for batch, first in zip(batches, (pre, live), strict=True):
            assert batch.epoch == first.epoch
            if batch.kind == "snapshot":
                assert [(f.id, f.confirmed_at) for f in batch.fixtures] == [(f.id, clock.t) for f in first.fixtures]


def test_http_base_locked_continuity():
    """Reset nesmie prebehnúť uprostred skladania dávok; základ sám zámok nedrží."""
    clock = Clock(CAPTURE_AT)
    adapter = adapter_for(FakeClient((), clock, live=None), clock)

    def locked(method):
        def checked(*args, **kwargs):
            assert adapter._lock.locked()
            return method(*args, **kwargs)
        return checked

    with patch.object(BatchBuilder, "build", locked(BatchBuilder.build)), \
            patch.object(BatchBuilder, "reset", locked(BatchBuilder.reset)):
        adapter.collect()
        adapter.resync("prematch")
        adapter.resync("live")
        assert [b.kind for b in adapter.collect()] == ["snapshot", "snapshot"]


def test_http_base_disabled_live():
    """Iba kladný interval povoľuje LIVE; resync vypnutého prúdu nenaruší PREMATCH."""
    clock = Clock(CAPTURE_AT)
    for interval in (0, -1, float("nan")):
        client = FakeClient((), clock, live=None)
        adapter = adapter_for(client, clock, live_sec=interval, hub=lambda: None)
        assert isinstance(adapter, BaseHttpAdapter)
        assert adapter.info.prematch and not adapter.info.live and INFO.live
        assert adapter._live_batches is None and not adapter.capabilities().supports_live_push
        (first,) = adapter.collect()
        assert first.source == "prematch" and first.kind == "snapshot" and first.coverage.gaps
        adapter.resync("live")
        (delta,) = adapter.collect()
        assert delta.kind == "delta" and delta.seq == first.seq and not adapter.ready(live=True)
        assert not client.calls


def test_snapshot_delta_removal_resync():
    """Snímka -> zmena kurzu ako delta -> zrušený zápas ako `removed` -> resync() dá znovu snímku."""
    clock = Clock(CAPTURE_AT + 60)
    client = FakeClient(("31", "41"), clock)
    adapter = adapter_for(client, clock)
    store = OddsStore(clock=clock)
    adapter.cycle()
    adapter.poll()
    out = _pump(adapter, store)
    pre, applied = out["prematch"]
    assert (pre.kind, len(pre.fixtures), applied.status) == ("snapshot", 40, APPLIED), (pre.kind, applied)
    assert pre.health.usable and out["live"][0].kind == "snapshot" and len(out["live"][0].fixtures) == 64
    assert {f.id for f in pre.fixtures} == {str(e["Id"]) for rows in client.rows.values() for _p, e in rows}
    # ďalší prechod bez zmeny: nič sa neposiela, len potvrdenie času
    clock.t += 180
    adapter.cycle()
    pre = _pump(adapter, store)["prematch"][0]
    assert pre.kind == "delta" and pre.fixtures == () and len(pre.confirmed) == 40 and pre.removed == ()
    # zmena kurzu jedného zápasu -> delta len s ním; zápas, ktorý zmizol z úplného športu -> removed
    odds = detail(client.event_of("31", HOCKEY_MATCH), "100")["OddsList"]
    odds[0]["Rate"] = 1.33
    gone = str(client.rows["41"].pop()[1]["Id"])
    clock.t += 180
    adapter.cycle()
    pre, applied = _pump(adapter, store)["prematch"]
    assert [f.id for f in pre.fixtures] == [HOCKEY_MATCH] and pre.removed == (gone,) and applied.status == APPLIED
    assert testkit.prices(store, "Tipos", False, clock.t)[HOCKEY_MATCH]["h2h"]["home"] == 1.33
    # neúplný šport (server hlási viac zápasov, než prišlo): chýbajúce zápasy sa NEODSTRÁNIA
    client.declared["41"] = 30
    dropped = str(client.rows["41"].pop()[1]["Id"])
    clock.t += 180
    adapter.cycle()
    pre = _pump(adapter, store)["prematch"][0]
    assert pre.removed == () and dropped in testkit.prices(store, "Tipos", False, clock.t)
    # resync -> ďalšia dávka je snímka so všetkým, čo adaptér drží
    adapter.resync("prematch")
    pre, applied = _pump(adapter, store)["prematch"]
    assert pre.kind == "snapshot" and len(pre.fixtures) == 39 and applied.status == APPLIED
    # LIVE: každá odpoveď je úplný zoznam -> po druhej odpovedi zmeny ako delta, chýbajúce zápasy removed
    first = {str(e["ID"]): e for s in client.live_sports for e in s["Events"]}
    client.live_sports = load("live_2")["response"]["ReturnValue"]
    second = {str(e["ID"]): e for s in client.live_sports for e in s["Events"]}
    adapter.poll()
    live = _pump(adapter, store)["live"][0]
    changed = {i for i in second if i not in first or mapping.live_key(first[i]) != mapping.live_key(second[i])}
    assert live.kind == "delta" and {f.id for f in live.fixtures} == changed
    assert set(live.removed) == set(first) - set(second)
    client.live_sports = load("live_3")["response"]["ReturnValue"]
    adapter.poll()
    _pump(adapter, store)
    # konečný stav store po troch odpovediach = priame mapovanie poslednej odpovede
    final = {f.id: f for f in dict(recorded())["live_3.json.gz"]}
    state = {f.id: f for f in store.changes("Tipos", "live").fixtures}
    assert set(state) == set(final)
    assert all([s.price for m in state[i].markets for s in m.selections] ==
               [s.price for m in final[i].markets for s in m.selections] for i in final)


def test_unchanged_pass_keeps_retained_graph_and_advances_confirmation():
    """Prechod bez zmeny drží tie isté objekty zápasov: nové dekódovanie ponuky sa zahodí (adaptér nedrží dva
    grafy zároveň) a posúva sa iba confirmed_at, takže ďalšia dávka je len potvrdenie."""
    clock = Clock(CAPTURE_AT)
    client = FakeClient(("31",), clock, live=None)
    adapter = adapter_for(client, clock, live_sec=0)
    adapter.cycle()
    items = dict(adapter._items["prematch"])
    assert len(items) == 20
    tokens = {fid: it.token for fid, it in items.items()}
    clock.t += 180
    adapter.cycle()
    again = adapter._items["prematch"]
    assert set(again) == set(items)
    for fid, before in items.items():
        after = again[fid]
        assert after.token is tokens[fid] and after.token[2] is tokens[fid][2], fid
        assert after is not before and after.confirmed_at == clock.t, fid
    # zmena kurzu jedného zápasu: nový token, ostatné zápasy si držia pôvodný graf
    detail(client.event_of("31", HOCKEY_MATCH), "100")["OddsList"][0]["Rate"] = 1.33
    clock.t += 180
    adapter.cycle()
    changed = adapter._items["prematch"]
    assert changed[HOCKEY_MATCH].token is not tokens[HOCKEY_MATCH]
    untouched = next(fid for fid in items if fid != HOCKEY_MATCH)
    assert changed[untouched].token is tokens[untouched]


def test_unchanged_pass_resync_carries_latest_confirmation():
    """Snímka po resyncu nesie čas posledného prechodu, nie čas prvého objavenia obsahu; store ju prijme."""
    clock = Clock(CAPTURE_AT)
    client = FakeClient(("31",), clock, live=None)
    adapter = adapter_for(client, clock, live_sec=0)
    store = OddsStore(clock=clock)
    adapter.cycle()
    first = adapter.collect()[0]
    assert first.kind == "snapshot" and {f.confirmed_at for f in first.fixtures} == {CAPTURE_AT}
    store.apply(first)
    clock.t += 180
    adapter.cycle()
    adapter.resync("prematch")
    snap = adapter.collect()[0]
    assert snap.kind == "snapshot" and {f.confirmed_at for f in snap.fixtures} == {clock.t}
    assert store.apply(snap).status == APPLIED


def test_paging_and_new_market_types():
    """Stránkovanie podľa UnpaginatedEventCount; nový typ trhu počas prechodu = šport sa stiahne znovu so všetkými."""
    clock = Clock(CAPTURE_AT)
    client = FakeClient(("31",), clock, live=None)
    adapter = adapter_for(client, clock, page=7, live_sec=0)
    adapter.cycle()
    pages = [c for c in client.calls if c[0] == "events" and c[2] is not None]
    assert [c[4] for c in pages] == [0, 7, 14], pages
    assert client.calls[1][2] is None and client.calls[1][3] == 1           # sonda Top 1 bez GameIds
    known = adapter.status()["game_types"]
    client.extra_games["31"] = [{"Id": 999_999, "Name": "nový typ"}]
    client.calls.clear()
    adapter.cycle()
    pages = [c for c in client.calls if c[0] == "events"]
    assert [c[4] for c in pages] == [0, 0, 7, 14] and pages[1][2] == known + 1, pages
    assert len(adapter.collect()) == 1                                       # LIVE vypnuté = jedna dávka


def test_shrinking_page_count_stops_without_removal():
    clock = Clock(CAPTURE_AT)
    client = FakeClient(("31",), clock, live=None)
    adapter = adapter_for(client, clock, page=7, live_sec=0)
    adapter.cycle()
    adapter.collect()
    events = client.events

    def shrinking(category, games, top, skip):
        if skip == 14:
            client.rows[category].pop()
        return events(category, games, top, skip)

    client.calls.clear()
    client.events = shrinking
    clock.t += 60
    adapter.cycle()
    batch = adapter.collect()[0]
    assert not batch.removed and not batch.coverage.complete and batch.coverage.pending["fixtures"] == 1
    assert [c[4] for c in client.calls if c[0] == "events"] == [0, 7, 14]


def test_late_missing_page_keeps_only_real_confirmations():
    from ...ingestion.contract import market_confirmed_at

    clock = Clock(CAPTURE_AT)
    client = FakeClient(("31", "41"), clock, live=None)
    adapter = adapter_for(client, clock, page=7, live_sec=0)
    store = OddsStore(clock=clock)
    orig = client.events
    ids = [str(e["Id"]) for _, e in client.rows["31"]]

    def broken(category, games, top, skip):
        if category == "31" and skip == 14:
            raise api.ApiError("events: chýba snímka zápasov")
        return orig(category, games, top, skip)

    client.events = broken
    adapter.cycle()
    pre, applied = _pump(adapter, store)["prematch"]
    assert applied.status == APPLIED and pre.health.usable and pre.health.reasons
    assert pre.coverage.pending["fixtures"] == 6 and not pre.coverage.complete
    assert {f.id for f in pre.fixtures if f.sport_raw == "31"} == set(ids[:14])
    client.events = orig
    clock.t += 60
    adapter.cycle()
    assert _pump(adapter, store)["prematch"][0].coverage.complete
    client.events = broken
    clock.t += 60
    adapter.cycle()
    pre, applied = _pump(adapter, store)["prematch"]
    assert applied.status == APPLIED and not pre.removed and not pre.coverage.complete
    hockey = {f.id: f for f in store.changes("Tipos", "prematch").fixtures if f.sport_raw == "31"}
    assert set(hockey) == set(ids)
    for fid, fx in hockey.items():
        expected = clock.t if fid in ids[:14] else clock.t - 60
        assert {market_confirmed_at(fx, m, strict=True)[0] for m in fx.markets} == {expected}


def test_incomplete_sport_preserves_missing_market_until_complete():
    from ...ingestion.contract import market_confirmed_at

    clock = Clock(CAPTURE_AT)
    client = FakeClient(("31",), clock, live=None)
    ad = adapter_for(client, clock, page=7, live_sec=0)
    store = OddsStore(clock=clock)
    ad.cycle()
    _pump(ad, store)
    event = client.rows["31"][0][1]
    fid = str(event["Id"])
    previous = ad._prematch_state[fid].obs
    missing = next(iter(previous))
    for group in event["GameGroups"]:
        for game in group["Games"]:
            game["Details"] = [d for d in game.get("Details", []) if str(d["ID"]) != missing]
    event["DetailCount"] = len(previous) - 1
    orig = client.events

    def broken(category, games, top, skip):
        if skip == 14:
            raise api.ApiError("events: chýba snímka zápasov")
        return orig(category, games, top, skip)

    clock.t += 60
    client.events = broken
    ad.cycle()
    pre, applied = _pump(ad, store)["prematch"]
    assert applied.status == APPLIED and not pre.coverage.complete and pre.health.usable
    fx = next(f for f in store.changes("Tipos", "prematch").fixtures if f.id == fid)
    assert {m.id: market_confirmed_at(fx, m, strict=True)[0] for m in fx.markets} == {
        mid: CAPTURE_AT if mid == missing else clock.t for mid in previous}
    client.events = orig
    clock.t += 60
    event["DetailCount"] += 1
    ad.cycle()
    assert not _pump(ad, store)["prematch"][0].coverage.complete
    assert missing in ad._prematch_state[fid].obs
    event["DetailCount"] -= 1
    clock.t += 60
    ad.cycle()
    assert _pump(ad, store)["prematch"][0].coverage.complete
    assert missing not in ad._prematch_state[fid].obs


def test_priority_fast_stops_after_target_without_narrowing_catalogue():
    clock = Clock(CAPTURE_AT)
    client = FakeClient(("31", "41"), clock, live=None)
    ad = adapter_for(client, clock, page=7, live_sec=0)
    ad.cycle()
    target = str(client.rows["41"][8][1]["Id"])
    ad.boost([target])
    client.calls.clear()
    clock.t += 45
    ad.fast_cycle()
    assert [(c[1], c[4]) for c in client.calls if c[0] == "events"] == [("41", 0), ("41", 7)]
    assert ad._items["prematch"][target].confirmed_at == clock.t
    client.calls.clear()
    clock.t += 135
    ad.cycle()
    assert [c[1] for c in client.calls if c[0] == "events"] == ["41"] * 3 + ["31"] * 3
    assert ad.collect()[0].coverage.complete and len(ad._items["prematch"]) == 40


def test_parallel_prematch_exports_same_sports_as_serial():
    clock = Clock(CAPTURE_AT)
    prices = []
    for workers in (1, 10):
        client = FakeClient(("41", "43"), clock, live=None)
        adapter = adapter_for(client, clock, live_sec=0, workers=workers)
        store = OddsStore(clock=clock)
        adapter.cycle()
        adapter.fast_cycle()
        _pump(adapter, store)
        assert adapter.collect()[0].health.usable
        prices.append(testkit.prices(store, "Tipos", False, clock.t))
    assert prices[0] and prices[0] == prices[1]


def test_catalogue_failure_until_recovery():
    clock = Clock(CAPTURE_AT)
    client = FakeClient(("41",), clock, live=None)
    adapter = adapter_for(client, clock, live_sec=0)
    adapter.cycle()
    before = adapter.collect()[0]
    client.fail = api.ApiError("categories: proxy_error")
    with patch.object(adapter._stop, "wait", return_value=True):
        adapter._prematch_loop()
        assert adapter.status()["operational_state"] == "DEGRADED"
        assert adapter.status()["operational_reason"] == "categories: proxy_error"
        batch = adapter.collect()[0]
        assert before.fixtures and batch.health.usable and not batch.removed
        clock.t += adapter.prematch_max_age + 1
        assert adapter.status()["operational_state"] == "STALE"
        client.fail = None
        adapter._prematch_loop()
        assert adapter.status()["operational_state"] == "HEALTHY"


def test_failing_sport_does_not_abort_pass():
    """Jeden zlyhaný šport nezastaví ostatné: ich kurzy sa obnovia (inak po dvoch prechodoch expirujú a ich zápasy
    sa odstránia a vrátia ako nové). Zlyhaný šport je `pending` s dôvodom, zdravé ostanú použiteľné; ak nevyšiel
    žiadny šport, zdroj je `stale`. Blokovanie a pauza pruhu prechod zastavia."""
    clock = Clock(CAPTURE_AT)
    client = FakeClient(("41", "43"), clock, live=None)      # volejbal je v katalógu pred stolným tenisom
    adapter = adapter_for(client, clock, live_sec=0)
    store = OddsStore(clock=clock)
    adapter.cycle()
    _pump(adapter, store)
    assert len(adapter._items["prematch"]) == 40 and adapter.collect()[0].health.usable
    orig = client.events

    def broken(category, games, top, skip):
        if category == "41":
            raise api.ApiError("events: Result 0")
        return orig(category, games, top, skip)

    client.events = broken
    clock.t += 180
    adapter.cycle()                                          # žiadna výnimka
    pre, applied = _pump(adapter, store)["prematch"]
    assert pre.removed == () and applied.status == APPLIED
    tennis = {i: it.confirmed_at for i, it in adapter._items["prematch"].items() if it.token[0] == "43"}
    volley = {i: it.confirmed_at for i, it in adapter._items["prematch"].items() if it.token[0] == "41"}
    assert tennis and set(tennis.values()) == {clock.t}       # šport za zlyhaným sa obnovil
    assert volley and set(volley.values()) == {CAPTURE_AT}    # zlyhaný šport si drží staré potvrdenia
    pre = adapter.collect()[0]
    assert pre.health.usable and "nedokončil 1" in pre.health.reasons[0], pre.health
    assert pre.coverage.pending == {"sports": 0, "fixtures": 1} and not pre.coverage.complete
    client.events = lambda category, games, top, skip: (_ for _ in ()).throw(api.ApiError("events: Result 0"))
    clock.t += 180
    adapter.cycle()                                          # nevyšiel žiadny šport = systémové zlyhanie
    pre = adapter.collect()[0]
    assert not pre.health.usable and pre.health.state == "stale", pre.health
    client.events = orig
    clock.t += 180
    adapter.cycle()
    health = adapter.collect()[0].health
    assert health.usable and not health.reasons               # ďalší úplný prechod je znovu „ok“ bez dôvodu
    # pauza pruhu (429/503) a blokovanie prechod zastavia: ďalšie športy sa v ňom už nepýtajú
    asked = []

    def paused(category, games, top, skip):
        asked.append(category)
        if category == "41":
            raise api.ApiError("events: rate_limited 429", paused=True)
        return orig(category, games, top, skip)

    client.events = paused
    try:
        adapter.cycle()
        raise AssertionError("pauza pruhu musí prechod zastaviť")
    except api.ApiError as e:
        assert e.paused
    assert asked == ["41"]                                    # šport za pauzou sa už nepýtal


def test_all_failed_pass_stays_stale_until_next_completes():
    """Posledné dokončené zlyhania (`_pass_errors`) platia, kým ďalší prechod nedobehne: prechod, v ktorom nevyšiel
    žiadny šport, nesmie byť „ok“ len preto, že začal ďalší prechod a na prvú odpoveď ešte čaká – inak by staré
    neexpirnuté kurzy vyzerali čerstvé (nikto ich neobnovil)."""
    clock = Clock(CAPTURE_AT)
    client = FakeClient(("31",), clock, live=None)
    adapter = adapter_for(client, clock, live_sec=0)
    store = OddsStore(clock=clock)
    adapter.cycle()
    _pump(adapter, store)
    assert testkit.prices(store, "Tipos", False, clock.t)
    orig = client.events
    client.events = lambda *a: (_ for _ in ()).throw(api.ApiError("events: Result 0"))
    clock.t += 180
    adapter.cycle()                                                       # nevyšiel žiadny šport
    pre = _pump(adapter, store)["prematch"][0]
    assert not pre.health.usable and pre.health.state == "stale", pre.health
    assert testkit.prices(store, "Tipos", False, clock.t) == {}           # kurzy sú ešte v lehote, ale neobnovené
    gate, entered = threading.Event(), threading.Event()
    # katalóg medzitým narástol: posledný dokončený prechod videl jediný šport (a ten zlyhal), nový ešte nemá kurzy
    client.cats.append({"Base": {"Id": "41"}, "IsVirtual": False})
    client.rows["41"] = list(api.walk(decoded("events_41")["EventTree"]))

    def blocked(category, games, top, skip):                              # ďalší prechod čaká na prvú odpoveď
        entered.set()
        gate.wait(5.0)
        return orig(category, games, top, skip)

    client.events = blocked
    worker = threading.Thread(target=adapter.cycle, daemon=True)
    worker.start()
    assert entered.wait(5.0)
    pre = adapter.collect()[0]
    assert not pre.health.usable and pre.health.state == "stale", pre.health
    assert pre.health.reasons and "31: events: Result 0" in pre.health.reasons[0], pre.health   # dôvod posledného prechodu
    gate.set()
    worker.join(5.0)
    assert not worker.is_alive()
    health = adapter.collect()[0].health
    assert health.usable and not health.reasons, health                  # dokončený prechod je znovu „ok“


def test_missing_declared_count_pages_to_the_end():
    """Bez `UnpaginatedEventCount` sa stránkuje až po krátku/prázdnu stránku; odstraňuje sa len po pozorovanom
    konci ponuky (inak by prvá stránka „stačila“ a zvyšok športu by sa odstránil)."""
    clock = Clock(CAPTURE_AT)
    client = FakeClient(("31",), clock, live=None)
    adapter = adapter_for(client, clock, page=7, live_sec=0)
    store = OddsStore(clock=clock)
    adapter.cycle()
    _pump(adapter, store)
    assert len(adapter._items["prematch"]) == 20
    orig = client.events

    def no_count(category, games, top, skip):
        data, at = orig(category, games, top, skip)
        data.pop("UnpaginatedEventCount", None)
        return data, at

    client.events = no_count
    client.calls.clear()
    gone = str(client.rows["31"].pop()[1]["Id"])
    clock.t += 180
    adapter.cycle()
    assert [c[4] for c in client.calls if c[0] == "events"] == [0, 7, 14]
    pre, applied = _pump(adapter, store)["prematch"]
    assert pre.removed == (gone,) and applied.status == APPLIED   # len zápas, ktorý naozaj zmizol


def test_count_change_between_pages_blocks_removal():
    """Keď sa počet zápasov medzi stránkami zmenil, posun stránok mohol zápas preskočiť -> nič sa neodstraňuje;
    odstráni ho až prechod, v ktorom počet sedí."""
    clock = Clock(CAPTURE_AT)
    client = FakeClient(("31",), clock, live=None)
    adapter = adapter_for(client, clock, page=7, live_sec=0)
    store = OddsStore(clock=clock)
    adapter.cycle()
    _pump(adapter, store)
    orig = client.events

    def shifting(category, games, top, skip):
        data, at = orig(category, games, top, skip)
        if skip:
            data["UnpaginatedEventCount"] -= 1               # medzi stránkami zápas skončil/pribudol
        return data, at

    client.events = shifting
    gone = str(client.rows["31"].pop()[1]["Id"])
    clock.t += 180
    adapter.cycle()
    pre = _pump(adapter, store)["prematch"][0]
    assert pre.removed == () and gone in adapter._items["prematch"]
    assert adapter.collect()[0].coverage.pending == {"sports": 0, "fixtures": 1}
    client.events = orig
    clock.t += 180
    adapter.cycle()
    pre, applied = _pump(adapter, store)["prematch"]
    assert pre.removed == (gone,) and applied.status == APPLIED


def test_repeated_page_without_count_marks_sport_incomplete():
    """Server ignoruje `skip` a vracia tú istú plnú stránku bez `UnpaginatedEventCount`: koniec ponuky sa nikdy
    nepozoruje. Šport ostáva neúplný (`pending` s dôvodom), jeho zápasy sa neodstraňujú a prechod pokračuje
    ďalším športom – nie nekonečné stránkovanie."""
    clock = Clock(CAPTURE_AT)
    client = FakeClient(("31", "41"), clock, live=None)
    adapter = adapter_for(client, clock, page=7, live_sec=0)
    store = OddsStore(clock=clock)
    adapter.cycle()
    _pump(adapter, store)
    before = {fid: it.confirmed_at for fid, it in adapter._items["prematch"].items() if it.token[0] == "31"}
    assert before and set(before.values()) == {CAPTURE_AT}
    orig = client.events

    def repeated(category, games, top, skip):
        data, at = orig(category, games, top, skip)
        if category == "31" and games is not None:      # plná prvá stránka znova, počet zápasov chýba
            data["EventTree"] = _tree(client.rows[category][:top])
            data.pop("UnpaginatedEventCount", None)
        return data, at

    client.events = repeated
    clock.t += 180
    adapter.cycle()                                     # vracia sa (predtým nekonečné stránkovanie)
    pre, applied = _pump(adapter, store)["prematch"]
    assert pre.health.usable and pre.health.reasons and "nedokončil 1" in pre.health.reasons[0], pre.health
    assert pre.coverage.pending.get("fixtures", 0) >= 1 and not pre.coverage.complete, pre.coverage
    assert applied.status == APPLIED and pre.removed == ()          # neúplný šport sa neodstraňuje
    kept = {fid: it.confirmed_at for fid, it in adapter._items["prematch"].items() if it.token[0] == "31"}
    first = {str(e["Id"]) for _, e in client.rows["31"][:7]}
    assert kept == {fid: clock.t if fid in first else at for fid, at in before.items()}
    other = {it.confirmed_at for it in adapter._items["prematch"].values() if it.token[0] == "41"}
    assert other and other == {clock.t}                 # prechod pokračoval ďalším športom


def test_probe_failure_superseded_by_complete_traversal():
    """Sonda (Top 1 bez GameIds) zlyhá, ale úplný prechod toho istého športu v tom istom prechode prejde: zlyhanie
    sondy sa nesmie držať – health aj pokrytie sú čisté a šport sa normálne obnoví."""
    clock = Clock(CAPTURE_AT)
    client = FakeClient(("31",), clock, live=None)
    adapter = adapter_for(client, clock, page=7, live_sec=0)
    orig = client.events

    def probe_fails(category, games, top, skip):
        if games is None:
            raise api.ApiError("events: Result 0")
        return orig(category, games, top, skip)

    client.events = probe_fails
    adapter.cycle()
    pre = adapter.collect()[0]
    assert pre.health.usable and not pre.health.reasons, pre.health
    assert pre.coverage.complete and pre.coverage.pending == {"sports": 0}, pre.coverage
    assert len(adapter._items["prematch"]) == 20


def test_unusable_states():
    """Blokovanie (401/403/429/challenge), mŕtve vlákno, neúplný prvý prechod = Health.usable False
    a most nič neexportuje (`testkit.prices(...) == {}`)."""
    clock = Clock(CAPTURE_AT)
    client = FakeClient(("31",), clock)
    adapter = TiposAdapter(client, clock=clock, threads=False)
    store = OddsStore(clock=clock)
    for b in adapter.collect():                                             # nespustený
        assert b.health.state == "stopped" and store.apply(b).status == APPLIED
    adapter.start()
    for b in adapter.collect():
        assert b.health.state == "syncing" and store.apply(b).status == APPLIED
    adapter.cycle()
    adapter.poll()
    for b in adapter.collect():
        store.apply(b)
    assert HOCKEY_MATCH in testkit.prices(store, "Tipos", False, clock.t)
    # zber mešká dlhšie než max_age -> stale, nič sa neexportuje
    clock.t += adapter.prematch_max_age + 1
    for b in adapter.collect():
        assert not b.health.usable and b.health.state == "stale", b.health
        store.apply(b)
    assert testkit.prices(store, "Tipos", False, clock.t) == {} and testkit.prices(store, "Tipos", True, clock.t) == {}
    # 403: vlákno sa zastaví bez ďalšieho pokusu, refresh nič nevolá
    clock = Clock(CAPTURE_AT)
    client = FakeClient(("31",), clock)
    client.fail = api.ApiError("categories: HTTP 403", blocked=True)
    adapter = TiposAdapter(client, clock=clock, cycle_sec=0.01, live_sec=0.01)
    adapter.start()
    deadline = time.time() + 5
    while any(t.is_alive() for t in adapter._workers) and time.time() < deadline:
        time.sleep(0.01)
    calls = len(client.calls)
    # každé vlákno najviac 1 požiadavka; LIVE vlákno, ktoré blok uvidí skôr, už nepošle nič
    assert calls in (1, 2) and not any(t.is_alive() for t in adapter._workers), client.calls
    store = OddsStore(clock=clock)
    for b in adapter.collect():
        assert not b.health.usable and b.health.state == "blocked", b.health
        store.apply(b)
    assert testkit.prices(store, "Tipos", False, clock.t) == {}
    assert adapter.refresh(HOCKEY_MATCH) is False and len(client.calls) == calls
    adapter.stop()
    # bežná chyba: vlákno žije ďalej (len pauza), stop() ho ukončí a zdroj je „stopped“
    client = FakeClient(("31",), clock)
    client.fail = api.ApiError("events: Result 0")
    adapter = TiposAdapter(client, clock=clock, cycle_sec=0.01, live_sec=0)
    adapter.start()
    deadline = time.time() + 5
    while not client.calls and time.time() < deadline:
        time.sleep(0.01)
    assert adapter._workers[0].is_alive() and adapter.status()["errors"]["prematch"] == "events: Result 0"
    adapter.stop()
    assert adapter.collect()[0].health.state == "stopped"


def test_coverage_reports_declared_pending_and_gaps():
    """Coverage.declared zodpovedá katalógu, pending klesá na 0, každý filter/strop je v gaps."""
    clock = Clock(CAPTURE_AT)
    client = FakeClient(("31", "41"), clock)
    client.declared["31"] = 182                                             # skutočný počet zo záznamu
    adapter = adapter_for(client, clock)
    adapter.poll()
    orig = client.events

    def broken(category, games, top, skip):                                 # volejbal zlyhá uprostred prechodu
        if category == "41" and games is not None:
            raise api.ApiError("events: Result 0")
        return orig(category, games, top, skip)

    client.events = broken
    adapter.cycle()                                                        # chyba športu prechod nezastaví
    pre, live = adapter.collect()
    hockey_markets = sum(e["DetailCount"] for _p, e in client.rows["31"])
    assert pre.coverage.declared == {"sports": 2, "fixtures": 182, "markets": hockey_markets}, pre.coverage
    missing = 182 - len(client.rows["31"])
    assert missing > 0 and pre.coverage.pending == {"sports": 1, "fixtures": missing}
    assert not pre.coverage.complete
    assert pre.health.usable and pre.health.reasons      # hokej je čerstvý, volejbal čaká (pending) s dôvodom
    client.events = orig
    adapter.cycle()
    pre, live = adapter.collect()
    volley_markets = sum(e["DetailCount"] for _p, e in client.rows["41"])
    assert pre.coverage.declared == {"sports": 2, "fixtures": 182 + 20, "markets": hockey_markets + volley_markets}
    assert pre.coverage.pending == {"sports": 0, "fixtures": missing} and not pre.coverage.complete
    assert pre.coverage.gaps == ()
    live_events = [e for s in client.live_sports for e in s["Events"]]
    assert live.coverage.declared == {"sports": 11, "fixtures": len(live_events),
                                      "markets": sum(e["DetailsCount"] for e in live_events)}
    assert live.coverage.gaps == (LIVE_GAP,) and live.coverage.complete
    client.declared["31"] = len(client.rows["31"])
    adapter.cycle()
    pre, _ = adapter.collect()
    assert pre.coverage.pending == {"sports": 0} and pre.coverage.complete
    # A retained fixture from that pass must not mask a short current page.
    del client.rows["31"][-1]
    adapter.cycle()
    pre, _ = adapter.collect()
    assert pre.coverage.pending == {"sports": 0, "fixtures": 1} and not pre.coverage.complete
    off = adapter_for(FakeClient(("31",), clock, live=None), clock, live_sec=0)
    off.cycle()
    (only,) = off.collect()
    assert only.coverage.gaps == ("TIPOS_LIVE_SEC=0: LIVE zápasy sa nezbierajú",) and off.info.live is False


def test_refresh_before_alert():
    """refresh(): PRE-MATCH detail zápasu nahradí stav (novší než ďalšia stránka), LIVE = nová LIVE odpoveď."""
    clock = Clock(CAPTURE_AT)
    client = FakeClient(("31",), clock)
    adapter = adapter_for(client, clock)
    store = OddsStore(clock=clock)
    adapter.cycle()
    adapter.poll()
    _pump(adapter, store)
    clock.t += 5
    ext = decoded(f"event_{HOCKEY_MATCH}")
    (_path, event), = api.walk(ext["Event"]["EventTree"])
    detail(event, "100")["OddsList"][0]["Rate"] = 1.25
    client.details[HOCKEY_MATCH] = ext
    assert adapter.refresh(HOCKEY_MATCH) is True
    pre = _pump(adapter, store)["prematch"][0]
    assert [f.id for f in pre.fixtures] == [HOCKEY_MATCH] and pre.fixtures[0].confirmed_at == clock.t
    assert testkit.prices(store, "Tipos", False, clock.t)[HOCKEY_MATCH]["h2h"]["home"] == 1.25
    # zápas už beží: detail bez stromu (IsLiveAvailable) -> False, stav sa nemení
    client.details[HOCKEY_MATCH] = {"IsLiveAvailable": 1}
    assert adapter.refresh(HOCKEY_MATCH) is False and adapter.refresh("neznamy") is False
    live_id = str(client.live_sports[0]["Events"][0]["ID"])
    polls = adapter.status()["live_polls"]
    assert adapter.refresh(live_id) is True and adapter.status()["live_polls"] == polls + 1
    client.live_sports = []
    assert adapter.refresh(live_id) is False                                # zápas z LIVE zmizol


def test_c4_fixture_flight_only_before_send():
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace
    from ...ingestion.refresh import RefreshRequest, RefreshCoordinator, call_adapter_refresh

    sent, release = threading.Event(), threading.Event()
    second_sent, release_second = threading.Event(), threading.Event()
    clock = Clock(CAPTURE_AT)
    ext = load(f"event_{HOCKEY_MATCH}")["response"]

    def post(url, **kwargs):
        assert url.endswith(api.EVENT)
        sent.set()
        assert release.wait(5)
        if h.total == 2:
            # Druhý POST už beží. Jeho odpoveď smie prepísať _items až po prevzatí prvého výsledku.
            second_sent.set()
            assert release_second.wait(5)
        clock.t += 1
        return SimpleNamespace(status_code=200, headers={}, json=lambda: ext)

    h = tipos_adapter._PrematchHTTP(api.BASE, api.HEADERS, name="flight", min_interval=.01,
                                    session=SimpleNamespace(headers={}, post=post), max_in_flight=1, clock=clock)
    client = api.TiposClient(h)
    client._tokens[api.PREMATCH_APP] = "offline"
    ad = TiposAdapter(client, live_sec=0, threads=False, clock=clock)
    coord = RefreshCoordinator(clock=clock)

    def perform(req):
        if not call_adapter_refresh(ad, req):
            return "error", None, "failed"
        assert second_sent.wait(2)
        return "refreshed", ad._items["prematch"][HOCKEY_MATCH].make(), None

    def run(mid, sid):
        req = RefreshRequest("Tipos", HOCKEY_MATCH, market_ids=(mid,), selection_ids=(sid,),
                             deadline_ms=4000, force_fresh=True)
        return coord.execute(req, get_current=lambda: None, get_source_state=lambda: ("HEALTHY", True),
                             perform_refresh=perform)

    with ThreadPoolExecutor(5) as pool:
        first = pool.submit(run, "429529976", "1162719895")
        assert sent.wait(2)
        try:
            later = [pool.submit(run, *pair) for pair in (
                ("429529976", "1162719896"), ("429529976", "1162719897"),
                ("429530662", "1162721346"), ("429530662", "1162719895"))]
            with h._turn:
                assert h._turn.wait_for(lambda: h.c4_stats().get("joined", 0) == 3, 1)
            assert not ad.refresh(HOCKEY_MATCH, deadline_ms=10, force_fresh=True)
            assert h.total == 1
        finally:
            release.set()
        try:
            early = first.result()
            assert second_sent.is_set() and h.in_flight == 1
        finally:
            release_second.set()
        results = [f.result() for f in later]
    assert early.ok and [r.status for r in results] == ["refreshed"] * 3 + ["not_found"]
    assert results[0].fixture_confirmed_at > early.fixture_confirmed_at
    assert early.fixture_confirmed_at == CAPTURE_AT + 1
    assert all(r.fixture_confirmed_at == CAPTURE_AT + 2 for r in results[:3])
    assert h.total == 2 and h.c4_stats().get("rejected", 0) == 0

    def other_fixture():
        with h.priority(2000):
            return h.post(api.EVENT, {"EventID": 42}, "event")

    pending_at_cancel = []
    with ThreadPoolExecutor(3) as pool:
        h._last = time.monotonic() + .3
        short = pool.submit(ad.refresh, HOCKEY_MATCH, deadline_ms=100, force_fresh=True)
        with h._turn:
            assert h._turn.wait_for(lambda: h._urgent, 1)
            h._flights[HOCKEY_MATCH].add_done_callback(
                lambda f: pending_at_cancel.append(h.c4_stats()["pending"]) if f.cancelled() else None)
        other = pool.submit(other_fixture)
        survivor = pool.submit(ad.refresh, HOCKEY_MATCH, deadline_ms=2000, force_fresh=True)
        with h._turn:
            assert h._turn.wait_for(lambda: len(h._urgent) == 2 and h.c4_stats()["joined"] == 5, 1)
        assert not short.result() and survivor.result() and other.result().ok
    assert pending_at_cancel == [1], pending_at_cancel
    assert h.total == 4 and h.c4_stats().get("rejected", 0) == 0


def test_c4_withdrawn_market_pumps_removal():
    from ...ingestion.runtime import Runner
    from ...ingestion.refresh import RefreshRequest

    clock = Clock(CAPTURE_AT)
    client = FakeClient(("31",), clock, live=None)
    ad = adapter_for(client, clock, live_sec=0)
    ad.cycle()
    store = OddsStore(clock=clock)
    runner = Runner(ad, store)
    runner.pump()
    def markets():
        return {m.id for v in store.sources("Tipos", clock()) for f in v.fixtures
                if f.id == HOCKEY_MATCH for m in f.markets}
    assert "429529976" in markets()
    ext = decoded(f"event_{HOCKEY_MATCH}")
    (_, event), = api.walk(ext["Event"]["EventTree"])
    for group in event["GameGroups"]:
        for game in group["Games"]:
            game["Details"] = [d for d in game["Details"] if d["ID"] != 429529976]
    client.details[HOCKEY_MATCH] = ext
    clock.t += 1
    missing = runner.refresh(RefreshRequest("Tipos", HOCKEY_MATCH, market_ids=("429529976",), force_fresh=True))
    assert missing.status == "not_found" and not missing.matched_requested_markets, missing
    assert "429529976" not in markets() and "429530662" in markets()


def test_c4_stale_ext_cannot_confirm_stored_market():
    clock = Clock(CAPTURE_AT)
    client = FakeClient(("31",), clock, live=None)
    ad = adapter_for(client, clock, live_sec=0)
    mid = ("429529976",)
    assert ad.refresh(HOCKEY_MATCH, market_ids=mid, force_fresh=True)
    assert not ad.refresh(HOCKEY_MATCH, market_ids=mid, force_fresh=True)  # nezmenený čas aj obsah
    clock.t -= 1
    assert not ad.refresh(HOCKEY_MATCH, market_ids=mid, force_fresh=True)
    assert ad._items["prematch"][HOCKEY_MATCH].confirmed_at == CAPTURE_AT
    # Oneskorený Ext začal skôr, hoci jeho odpoveď prišla neskôr.
    client.last_request_started_at = lambda: CAPTURE_AT - 1
    clock.t = CAPTURE_AT + 1
    assert not ad.refresh(HOCKEY_MATCH, market_ids=mid, force_fresh=True)
    assert ad._items["prematch"][HOCKEY_MATCH].confirmed_at == CAPTURE_AT


def test_refresh_preempts_pending_page_without_extra_budget():
    """Aj pri jednom HTTP slote musí ďalší voľný štart dostať C4, nie čakajúca stránka."""
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    sent = []
    entered, release = threading.Event(), threading.Event()
    ext = load(f"event_{HOCKEY_MATCH}")["response"]

    def post(url, **kwargs):
        sent.append((url.removeprefix(api.BASE), time.monotonic()))
        if url.endswith("/first"):
            entered.set()
            assert release.wait(5)
        return SimpleNamespace(status_code=200, headers={}, json=lambda: ext)

    http = tipos_adapter._PrematchHTTP(api.BASE, api.HEADERS, name="tipos-test-priority", min_interval=0.05,
                                       session=SimpleNamespace(headers={}, post=post), max_in_flight=1)
    client = api.TiposClient(http)
    client._tokens[api.PREMATCH_APP] = "offline"
    adapter = TiposAdapter(client, live_sec=0, threads=False)
    with ThreadPoolExecutor(3) as pool:
        first = pool.submit(http.post, "/first", {})
        assert entered.wait(5)
        try:
            page = pool.submit(http.post, "/page", {})
            with http._turn:
                assert http._turn.wait_for(lambda: http._pages, 2)
            assert not adapter.refresh(HOCKEY_MATCH, force_fresh=True, deadline_ms=10)
            urgent = pool.submit(adapter.refresh, HOCKEY_MATCH, force_fresh=True, deadline_ms=4000)
            with http._turn:
                assert http._turn.wait_for(lambda: http._urgent, 2)
        finally:
            release.set()
        assert first.result().ok and urgent.result() and page.result().ok
    assert [path for path, _ in sent] == ["/first", api.EVENT, "/page"]
    assert all(b[1] - a[1] >= 0.045 for a, b in zip(sent, sent[1:]))
    assert http.total == 3 and adapter.status()["c4"]["expired"] == 1


def test_refresh_overtakes_already_pacing_page_and_bounds_burst():
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    waiting, release = threading.Event(), threading.Event()
    third, resume = threading.Event(), threading.Event()
    sent = []

    def pace(key, interval):
        if not waiting.is_set():
            waiting.set()
            assert release.wait(5)

    def post(url, **kwargs):
        sent.append(url.removeprefix(api.BASE))
        if url.endswith("/c4-2"):
            third.set()
            assert resume.wait(5)
        return SimpleNamespace(status_code=200, headers={}, json=lambda: {})

    http = tipos_adapter._PrematchHTTP(api.BASE, api.HEADERS, name="tipos-test-burst", min_interval=0.01,
                                       session=SimpleNamespace(headers={}, post=post), max_in_flight=1)

    def urgent(path):
        with http.priority(4000):
            return http.post(path, {})

    with patch.object(tipos_adapter.RateLimiter, "wait", side_effect=pace) as limiter, ThreadPoolExecutor(4) as pool:
        page = pool.submit(http.post, "/page", {})
        assert waiting.wait(2)
        try:
            burst = []
            for n in (1, 2):
                burst.append(pool.submit(urgent, f"/c4-{n}"))
                with http._turn:
                    assert http._turn.wait_for(lambda: len(http._urgent) == n, 2)
            try:
                urgent("/excess")
                assert False, "ďalšie C4 nesmie pri čakajúcej stránke predĺžiť sériu"
            except api.ApiError:
                pass
        finally:
            release.set()
        assert third.wait(3)
        try:
            later = pool.submit(urgent, "/later")
            with http._turn:
                assert http._turn.wait_for(lambda: http._waiting, 2)
        finally:
            resume.set()
        assert page.result().ok and all(f.result().ok for f in burst) and later.result().ok
        assert limiter.call_count == len(sent) == 4
    assert sent == ["/c4-1", "/c4-2", "/page", "/later"]
    assert http.c4_stats()["rejected"] == 1


def test_c4_paid_deadline_and_interval_growth():
    from types import SimpleNamespace

    sent = []
    def post(url, **kwargs):
        sent.append(url)
        return SimpleNamespace(status_code=200, headers={}, json=lambda: {})

    h = tipos_adapter._PrematchHTTP(api.BASE, api.HEADERS, name="paid", min_interval=.01,
                                    session=SimpleNamespace(headers={}, post=post))
    def expire(*args):
        h._local.deadline = 0

    with patch.object(tipos_adapter.RateLimiter, "wait", side_effect=expire) as limiter:
        with h.priority(500):
            try:
                h.post("/expired", {})
                assert False
            except api.ApiError:
                pass
        limiter.side_effect = None
        assert h.post("/page", {}).ok
        assert len(sent) == limiter.call_count == 1


def test_c4_interval_grows_before_dispatch():
    h = tipos_adapter._PrematchHTTP(api.BASE, api.HEADERS, name="growth", min_interval=.01)
    h._last = time.monotonic() - .02
    with patch.object(h, "_rate_wait", side_effect=lambda key, interval: h._pace(key, 8)), \
            patch.object(tipos_adapter.RateLimiter, "wait", side_effect=AssertionError("unbounded wait")), \
            h.priority(30):
        try:
            h.post("/expired", {})
            assert False
        except api.ApiError:
            assert h.total == 0 and h.c4_stats()["expired"] == 1


def test_c4_abort_queue():
    from concurrent.futures import ThreadPoolExecutor

    for reason in ("blocked", "paused", "shutdown"):
        h = tipos_adapter._PrematchHTTP(api.BASE, api.HEADERS, name="abort", min_interval=8)
        h._last = time.monotonic()
        with ThreadPoolExecutor(1) as pool:
            page = pool.submit(h.post, "/page", {})
            try:
                with h._turn:
                    assert h._turn.wait_for(lambda: h._pages, 1)
                    if reason == "blocked":
                        h._terminal = True
                    elif reason == "paused":
                        h.paused_until = h.clock() + 30
                    else:
                        TiposAdapter(api.TiposClient(h), live_sec=0, threads=False).stop()
                    if reason != "shutdown":
                        h._turn.notify_all()
                expected = "paused" if reason == "paused" else "blocked"
                with h.priority(30):
                    assert h.post("/c4", {}).error == expected
                assert page.result(timeout=1).error == expected and not h.total
            finally:
                with h._turn:
                    h._terminal = True
                    h._last = -float("inf")
                    h._turn.notify_all()


def test_c4_expired_does_not_spend_burst():
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    sent = []
    def post(url, **kwargs):
        sent.append(url.removeprefix(api.BASE))
        return SimpleNamespace(status_code=200, headers={}, json=lambda: {})

    h = tipos_adapter._PrematchHTTP(api.BASE, api.HEADERS, name="expiry", min_interval=.01,
                                    session=SimpleNamespace(headers={}, post=post))
    h._last = time.monotonic() + 5
    with ThreadPoolExecutor(1) as pool:
        page = pool.submit(h.post, "/page", {})
        with h._turn:
            assert h._turn.wait_for(lambda: h._pages, 1)
        for _ in range(2):
            with h.priority(10):
                try:
                    h.post("/expired", {})
                    assert False
                except api.ApiError:
                    pass
        with h._turn, h.priority(1000):
            h._last = -float("inf")
            assert h.post("/valid", {}).ok
        assert page.result().ok
    assert sent == ["/valid", "/page"] and h.total == 2


def test_client_protocol_and_http_post():
    """TiposClient cez PoliteHTTP.post: token zo session, `Verify` hlavička pre LIVE, obnova vypršanej session
    (Result 3) aj odmietnutého tokenu (Result 0) raz, `paused` pri 429, 403 = blokované bez ďalšieho requestu."""
    from ...ingestion.transport.http import PoliteHTTP

    class Resp:
        def __init__(self, status, body=None, headers=None):
            self.status_code, self.body, self.headers = status, body, headers or {}

        def json(self):
            return self.body

    class Session:
        def __init__(self, script):
            self.headers, self.script, self.calls, self.kw = {}, list(script), [], []

        def post(self, url, json=None, headers=None, timeout=None, stream=False, **kw):
            self.calls.append((url.removeprefix(api.BASE), json, headers))
            self.kw.append(kw)
            return self.script.pop(0)

    def client(script, **kw):
        s = Session(script)
        http = PoliteHTTP(api.BASE, api.HEADERS, name="tipos", session=s, clock=Clock(1.0),
                          rate_wait=lambda k, i: None, **kw)
        return api.TiposClient(http), s

    # 30. 11. 2026: API (aj tipkurz/tipkurzm) pre IP servera 302 -> offline.etipos.sk -> blog „odstávka“, hoci zo
    # slovenskej mobilnej IP web súčasne fungoval -> brána prístupu: presmerovanie sa nesleduje, zdroj je fail closed
    # a ďalšia požiadavka už neodíde (žiadne skúšanie dookola)
    c, s = client([Resp(302, headers={"Location": "https://offline.etipos.sk"}),
                   Resp(200, {"Result": 1, "Token": "t1"})], redirects=False)
    for _ in range(2):
        try:
            c.categories()
            raise AssertionError("presmerovanie musí byť blokovanie")
        except api.ApiError as e:
            assert e.blocked and not e.paused, e
    st = c.http.stats()
    assert s.kw == [{"allow_redirects": False}] and len(s.script) == 1, (s.kw, s.script)
    assert st["terminal"] and st["last_error"] == "blocked 302 presmerovanie -> offline.etipos.sk", st
    # natívna jednotka so STOP súborom: marker prežije reštart, nový klient sa nepýta vôbec
    with tempfile.TemporaryDirectory() as tmp:
        marker = Path(tmp) / "ACCESS-STOP"
        with patch.dict(os.environ, {"SUREBET_NATIVE_STOP_FILE": str(marker)}):
            c, s = client([Resp(302, headers={"Location": "https://offline.etipos.sk/x?t=1"})], redirects=False)
            try:
                c.categories()
                raise AssertionError("presmerovanie musí byť blokovanie")
            except api.ApiError as e:
                assert e.blocked
            assert marker.read_text() == "HTTP 302 presmerovanie -> offline.etipos.sk/x\n", marker.read_text()
            c, s = client([Resp(200, {"Result": 1, "Token": "t1"})], redirects=False)
            try:
                c.categories()
                raise AssertionError("STOP marker musí zastaviť nový proces")
            except api.ApiError as e:
                assert e.blocked and s.calls == [], s.calls

    cats = _load("categories")["response"]
    c, s = client([Resp(200, {"Result": 1, "Token": "t"}), Resp(200, {"Result": 3}),
                   Resp(200, {"Result": 1, "Token": "new"}), Resp(200, cats)])
    try:
        c.event(HOCKEY_MATCH, retry_session=False)
        raise AssertionError("expirovaná relácia")
    except api.ApiError:
        assert len(s.calls) == 2
    assert len(c.categories()[0]) == 38 and len(s.calls) == 4
    for bad in ({"Result": api.NO_CHANGE}, {"Result": 1}, {"Result": 1, "ReturnValue": ""},
                {"Result": 1, "ReturnValue": "CgA="}):  # prázdny vnorený strom bez počtu
        for catalog in (True, False):
            c, s = client([Resp(200, {"Result": 1, "Token": "t"}), Resp(200, bad), Resp(200, cats)])
            try:
                if catalog:
                    c.categories()
                else:
                    c.events("41", None, 100, 0)
                raise AssertionError("bez snímky nemožno stiahnuť ponuku")
            except api.ApiError as e:
                assert not e.paused and not e.blocked and len(s.calls) == 2
            assert len(c.categories()[0]) == 38 and len(s.calls) == 3
    c, _ = client([Resp(200, {"Result": 1, "Token": "t"}), Resp(200, {"Result": 1, "ReturnValue": "GAA="})])
    assert c.events("41", None, 100, 0)[0]["UnpaginatedEventCount"] == 0

    c, s = client([Resp(200, {"Result": 1, "Token": "t1"}), Resp(200, dict(cats)),
                   Resp(200, {"Result": 3}), Resp(200, {"Result": 1, "Token": "t2"}), Resp(200, dict(cats))])
    assert len(c.categories()[0]) == 38 and len(c.categories()[0]) == 38
    assert [(p, b.get("Token"), b.get("AppType")) for p, b, _h in s.calls] == [
        (api.INIT, None, 1), (api.CATEGORIES, "t1", None), (api.CATEGORIES, "t1", None), (api.INIT, None, 1),
        (api.CATEGORIES, "t2", None)]
    assert s.headers["Accept"].startswith("application/json")              # bez neho server vracia XML
    live = _load("live_1")["response"]
    c, s = client([Resp(200, {"Result": 1, "Token": "L"}), Resp(200, dict(live))])
    sports, _at = c.live()
    assert len(sports) == 11 and s.calls[1][2] == {"Verify": "sport L"} and s.calls[0][1]["AppType"] == 0
    c, s = client([Resp(200, {"Result": 1, "Token": "t1"}), Resp(200, {"Result": 0}),
                   Resp(200, {"Result": 1, "Token": "t2"}), Resp(200, dict(cats))])
    assert len(c.categories()[0]) == 38                                    # Result 0 = raz nový token a pokus
    assert [(p, b.get("Token")) for p, b, _h in s.calls] == [
        (api.INIT, None), (api.CATEGORIES, "t1"), (api.INIT, None), (api.CATEGORIES, "t2")]
    c, s = client([Resp(200, {"Result": 1, "Token": "t1"}), Resp(200, {"Result": 0}),
                   Resp(200, {"Result": 1, "Token": "t2"}), Resp(200, {"Result": 0})])
    try:
        c.categories()
        raise AssertionError("opakovaný Result 0 musí byť chyba")
    except api.ApiError as e:
        assert not e.blocked and not e.paused and len(s.calls) == 4        # bez ďalších pokusov
    c, s = client([Resp(200, {"Result": 1, "Token": "t"}), Resp(429)])
    try:
        c.categories()
        raise AssertionError("429 musí byť chyba")
    except api.ApiError as e:
        assert e.paused and not e.blocked and len(s.calls) == 2             # pauza pruhu, nie nový token
    c, s = client([Resp(200, {"Result": 1, "Token": "t"}), Resp(403)])
    try:
        c.categories()
        raise AssertionError("403 musí byť chyba")
    except api.ApiError as e:
        assert e.blocked
    try:
        c.categories()
    except api.ApiError as e:
        assert len(s.calls) == 2                                            # pauza PoliteHTTP: žiadny ďalší request
    try:
        api.decode({"ReturnValue": "nie je base64!"}, "Events")
        raise AssertionError("poškodená odpoveď musí byť chyba")
    except api.ApiError:
        pass


# ------------------------------------------------------------------------------------------ SignalR (LIVE detail)

class FakeWS:
    """WebSocket `livehub` nad záznamom: odber vráti zaznamenaný celý zápas (R), neznámy/odmietnutý zápas null.
    Ďalšie rámce (zmeny, keepalive) dáva test do fronty; prázdna fronta = timeout ako vo websocket-client."""

    def __init__(self, details: dict[str, dict], first: list[str] = ()):
        self.details = details
        self.queue: deque = deque(first)
        self.sent: list[tuple[str, list]] = []
        self.refuse: set[str] = set()
        self.hold = False                        # server na volania neodpovedá
        self.closed = False

    def settimeout(self, timeout):
        pass

    def send(self, raw):
        msg = json.loads(raw)
        self.sent.append((msg["M"], msg["A"]))
        if self.hold:
            return
        if msg["M"] == SUBSCRIBE:
            fid = str(msg["A"][2])
            value = None if fid in self.refuse else copy.deepcopy(self.details.get(fid))
        elif msg["M"] == COUNT:
            value = {"Count": len(self.details)}  # záznam: {"Count": 59} = všetky LIVE zápasy
        else:
            value = None                          # odhlásenie vracia null (záznam)
        self.queue.append(json.dumps({"R": value, "I": msg["I"]}))

    def recv(self):
        if not self.queue:
            raise websocket.WebSocketTimeoutException("timed out")
        return self.queue.popleft()

    def push(self, method: str, *args):
        self.queue.append(json.dumps({"C": "d-1", "M": [{"H": "liveHub", "M": method, "A": list(args)}]}))

    def close(self):
        self.closed = True


def _relist(client: FakeClient, states: dict[str, dict]) -> None:
    """LIVE zoznam s tými istými kurzami ako detail (ustálený stav; skutočný zoznam sa líši najviac pár sekúnd)."""
    client.live_sports = [dict(s, Events=[copy.deepcopy(states[str(e["ID"])]) for e in s["Events"]
                                          if str(e["ID"]) in states]) for s in client.live_sports]
    client.live_sports = [s for s in client.live_sports if s["Events"]]


def _hub_setup():
    """Adaptér + skutočné `signalr.Connection` nad FakeWS; LIVE zoznam = 5 zápasov, ktorých detail je v záznamoch."""
    rec = load(HUB)
    snaps = {str(e["ID"]): e for _t, e in hub_snapshots()}
    clock = Clock(rec["list"]["t"])
    client = FakeClient(("31",), clock, live=None)
    client.live_sports = rec["list"]["response"]["ReturnValue"]
    _relist(client, snaps)
    ws = FakeWS(snaps)
    conn = signalr.Connection(ws, keepalive=20.0)
    adapter = adapter_for(client, clock, hub=lambda: conn)
    adapter.poll()
    adapter.hub_open(conn)
    return adapter, client, ws, conn, clock, snaps


def _drain(adapter, conn, steps: int = 12) -> None:
    for _ in range(steps):
        adapter.hub_step(conn, wait=0)


def _tick(adapter, client, conn, ws, clock, sec: float, states: dict) -> None:
    """Čas beží po 5 s: keepalive rámec servera, zoznam každých 15 s (ako vlákno), kolo hubu."""
    end = clock.t + sec
    while clock.t < end:
        clock.t = min(end, clock.t + 5)
        ws.queue.append("{}")
        if clock.t - adapter._poll_at >= 15:
            _relist(client, states)
            adapter.poll()
        _drain(adapter, conn, 3)


def _state(store) -> dict[str, list]:
    return {f.id: [(m.id, [(s.id, s.price, s.status) for s in m.selections]) for m in f.markets]
            for f in store.changes("Tipos", "live").fixtures}


def test_update_stream_replay():
    """Zaznamenaný SignalR prúd cez skutočný dekodér a adaptér: odber = úplná snímka (všetky trhy, complete),
    eventDetailChanged = nový celý stav (delta len so zmenenými zápasmi), duplicitná správa nič nemení,
    pozastavený trh vypadne z arbitráže, stratená správa (zoznam má iný kurz než starší detail) vráti zápas
    na zoznam a pošle nový odber, skončený zápas odíde ako removed a neskorá správa oň sa ignoruje."""
    adapter, client, ws, conn, clock, snaps = _hub_setup()
    store = OddsStore(clock=clock)
    _drain(adapter, conn)
    assert [m for m, _a in ws.sent] == [COUNT] + [SUBSCRIBE] * 5
    assert all(a[:2] == [api.LANGUAGE, "L"] and str(a[2]) in snaps for m, a in ws.sent if m == SUBSCRIBE)
    live, applied = _pump(adapter, store)["live"]
    assert live.kind == "snapshot" and applied.status == APPLIED and {f.id for f in live.fixtures} == set(snaps)
    assert all(f.complete and f.declared_markets == len(f.markets) for f in live.fixtures)
    assert live.coverage.complete and live.coverage.pending == {"fixtures": 0} and live.coverage.gaps == ()
    assert live.coverage.declared["markets"] == sum(len(f.markets) for f in live.fixtures) == 261
    assert live.health.usable and adapter.status()["hub"]["detail"] == 5
    # rámce zo záznamu v pôvodnom poradí a čase (zmeny, keepalive, zmena počtu LIVE zápasov)
    rec = load(HUB)
    subscribed = max(t for t, msgs in hub_frames() if any(m[0] == "result" for m in msgs) and t < rec["sent"][-1][0])
    states = dict(snaps)
    deltas = []
    for t, raw in rec["frames"]:
        if t <= subscribed or t >= rec["sent"][-1][0]:      # po odhlásení 3007974 (vlastný scenár nižšie)
            continue
        clock.t = t
        ws.queue.append(raw)
        pushed = {str(m[2][1]): m[2][2] for m in signalr.messages(raw) if m[0] == "push" and m[1] == "eventDetailChanged"}
        before = {fid: mapping.live_key(states[fid]) for fid in pushed}
        states.update(pushed)
        adapter.hub_step(conn, wait=0)
        if clock.t - adapter._poll_at >= 15:        # zoznam po detaile (skutočný zaostáva o ~0,3 s)
            _relist(client, states)
            adapter.poll()
        live, applied = _pump(adapter, store)["live"]
        assert live.kind == "delta" and applied.status == APPLIED and live.health.usable, (live.kind, live.health)
        changed = {fid for fid in pushed if mapping.live_key(pushed[fid]) != before[fid]}
        assert {f.id for f in live.fixtures} == changed, (t, changed)
        deltas.append(len(changed))
    # 16 správ eventDetailChanged, z toho 1 bez zmeny trhov (republish) -> 15 zápasov v deltách
    assert sum(deltas) == 15 and adapter.status()["hub"]["pushes"] == 16 and adapter._wake.is_set()
    # konečný stav store = priame mapovanie posledného stavu každého zápasu
    expected = {fid: mapping.live(str(e["DisciplineID"]), e, confirmed_at=clock.t, max_age=60, observed_at=clock.t,
                                  detail=True) for fid, e in states.items()}
    assert _state(store) == {fid: [(m.id, [(s.id, s.price, s.status) for s in m.selections]) for m in f.markets]
                             for fid, f in expected.items()}
    # duplicitná správa (ten istý stav ešte raz) -> žiadny zápas v dávke, len potvrdenie
    clock.t += 1
    ws.push("eventDetailChanged", 17, 3021842, states["3021842"])
    adapter.hub_step(conn, wait=0)
    live = _pump(adapter, store)["live"][0]
    assert live.fixtures == () and ("3021842", clock.t) in live.confirmed
    # pozastavenie: víťaz vrátane predĺženia (typ 100) so stavom 3 -> h2h zmizne z exportu
    assert "h2h" in testkit.prices(store, "Tipos", True, clock.t)["3021842"]
    hockey = copy.deepcopy(states["3021842"])
    for o in detail(hockey, "100")["OddsList"]:
        o["State"] = 3
    states["3021842"] = hockey
    ws.push("eventDetailChanged", 17, 3021842, hockey)
    adapter.hub_step(conn, wait=0)
    _pump(adapter, store)
    assert "h2h" not in testkit.prices(store, "Tipos", True, clock.t)["3021842"]
    # zoznam (o 3 s neskôr) má pri tom istom trhu iný kurz: zatiaľ len podozrenie, zoznam býva aj pred detailom
    def raised(event):
        event = copy.deepcopy(event)
        odds = next(d for g in event["GameGroups"] for game in g["Games"] for d in game["Details"] if d["OddsList"])
        odds["OddsList"][0]["Rate"] = round(odds["OddsList"][0]["Rate"] + 0.5, 2)
        return event

    tennis = raised(states["3023135"])
    clock.t += 3
    _relist(client, dict(states, **{"3023135": tennis}))
    adapter.poll()
    assert "lagging" not in adapter.status()["hub"] and adapter._list_every() == adapter.live_sec
    # detail zmenu dorovná (push prišiel po zozname) -> nie je to strata, zoznam opäť zriedka
    states["3023135"] = tennis
    ws.push("eventDetailChanged", 17, 3023135, tennis)
    adapter.hub_step(conn, wait=0)
    clock.t += LIST_LAG_SEC
    _relist(client, states)
    adapter.poll()
    assert "lagging" not in adapter.status()["hub"] and adapter._list_every() == max(adapter.live_sec, HUB_LIST_SEC)
    # stratená správa: nezhoda trvá LIST_LAG_SEC a server o zápase nič neposlal -> zápas zo zoznamu
    lost = dict(states, **{"3023135": raised(tennis)})
    for step in (3, LIST_LAG_SEC):
        clock.t += step
        _relist(client, lost)
        adapter.poll()
    live = _pump(adapter, store)["live"][0]
    (fallback,) = [f for f in live.fixtures if f.id == "3023135"]
    assert not fallback.complete and adapter.status()["hub"]["lagging"] == 1
    sent = len(ws.sent)
    _drain(adapter, conn, 2)
    assert ws.sent[sent:] == [(SUBSCRIBE, [api.LANGUAGE, "L", 3023135])] and adapter.status()["hub"]["resubscribes"] == 1
    live = _pump(adapter, store)["live"][0]
    assert [f.complete for f in live.fixtures if f.id == "3023135"] == [True]
    # skončený zápas: zmizne zo zoznamu -> removed + odhlásenie; neskorá správa oň sa ignoruje
    del states["3007974"]
    _relist(client, states)
    adapter.poll()
    sent = len(ws.sent)
    _drain(adapter, conn, 2)
    assert ws.sent[sent:] == [(UNSUBSCRIBE, [api.LANGUAGE, "L", 3007974])]
    ws.push("eventDetailChanged", 17, 3007974, snaps["3007974"])
    adapter.hub_step(conn, wait=0)
    live = _pump(adapter, store)["live"][0]
    assert live.removed == ("3007974",) and adapter.status()["hub"]["ignored"] == 1
    assert "3007974" not in testkit.prices(store, "Tipos", True, clock.t)


def test_hub_lost_state_and_subscription_bookkeeping():
    """Stratené pozastavenie (rovnaké kurzy, iný stav) aj stratený nový trh odhalí zoznam -> nový odber; zápas,
    ktorý zmizne zo zoznamu počas rozpracovaného obnovenia, sa odhlási po vypršaní volania; MAX_IN_FLIGHT platí
    aj pre odhlásenia a neposlané ostanú evidované na ďalšie kolo."""
    adapter, client, ws, conn, clock, snaps = _hub_setup()
    _drain(adapter, conn)
    assert adapter.status()["hub"]["detail"] == 5
    hockey = copy.deepcopy(snaps["3021842"])
    detail(hockey, "100")["Suspended"] = True
    for step in (3, LIST_LAG_SEC):                        # nezhoda musí trvať LIST_LAG_SEC
        clock.t += step
        _relist(client, dict(snaps, **{"3021842": hockey}))
        adapter.poll()
    assert adapter.status()["hub"]["lagging"] == 1 and "3021842" not in adapter._proof
    tennis = copy.deepcopy(snaps["3023135"])
    game = next(game for g in tennis["GameGroups"] for game in g["Games"] if game["Details"])
    game["Details"].append(dict(game["Details"][0], ID=-1))
    for step in (3, LIST_LAG_SEC):
        clock.t += step
        _relist(client, dict(snaps, **{"3023135": tennis}))
        adapter.poll()
    assert adapter.status()["hub"]["lagging"] == 2 and "3023135" not in adapter._proof
    # obnovenie oboch visí; tenis medzitým zo zoznamu zmizne -> odhlásenie až po vypršaní volania
    ws.hold = True
    sent = len(ws.sent)
    _drain(adapter, conn, 2)
    assert sorted((m, a[2]) for m, a in ws.sent[sent:]) == [(SUBSCRIBE, 3021842), (SUBSCRIBE, 3023135)]
    _relist(client, {k: v for k, v in snaps.items() if k != "3023135"})
    adapter.poll()
    sent = len(ws.sent)
    _drain(adapter, conn, 2)
    assert ws.sent[sent:] == [] and "3023135" in adapter._subs
    for _ in range(3):                                    # 21 s > INVOKE_TIMEOUT, keepalive drží spojenie
        clock.t += 7
        ws.queue.append("{}")
        _drain(adapter, conn, 2)
    assert ws.sent[sent:] == [(UNSUBSCRIBE, [api.LANGUAGE, "L", 3023135])] and "3023135" not in adapter._subs
    # všetky zápasy skončia naraz: pri limite 3 a jednom rozpracovanom volaní odídu len 2 odhlásenia
    saved = tipos_adapter.MAX_IN_FLIGHT
    tipos_adapter.MAX_IN_FLIGHT = 3
    try:
        _relist(client, {})
        adapter.poll()
        sent = len(ws.sent)
        _drain(adapter, conn, 2)
        assert [m for m, _a in ws.sent[sent:]] == [UNSUBSCRIBE] * 2 and adapter.status()["hub"]["in_flight"] == 3
        assert len(adapter._subs) == 2
        for _ in range(3):
            clock.t += 7
            ws.queue.append("{}")
            _drain(adapter, conn, 2)
        assert sorted(a[2] for m, a in ws.sent[sent:] if m == UNSUBSCRIBE) == sorted(int(f) for f in snaps
                                                                                       if f != "3023135")
        assert adapter._subs == set()
    finally:
        tipos_adapter.MAX_IN_FLIGHT = saved


def test_hub_refused_timeout_stale_and_reconnect():
    """Odmietnutý odber (null) = zápas zo zoznamu a nový pokus po RETRY_SEC; tichý zápas sa po REFRESH_SEC odoberie
    znova a kým odpoveď nepríde, detail ešte platí; nezodpovedané volanie vyprší a neskorý výsledok sa zahodí;
    spojenie bez rámca dlhšie než max_age = zápasy zo zoznamu, dlhšie než KeepAliveTimeout = HubError; nové
    spojenie obnoví všetky odbery; zmena počtu LIVE zápasov zobudí zoznam."""
    adapter, client, ws, conn, clock, snaps = _hub_setup()
    states = dict(snaps)
    ws.refuse = {"3025507"}
    _drain(adapter, conn)
    live = adapter.collect()[1]
    by = {f.id: f for f in live.fixtures}
    assert not by["3025507"].complete and {m.transport for m in by["3025507"].markets} == {"rest:live"}
    assert sum(f.complete for f in live.fixtures) == 4 and adapter.status()["hub"]["refused"] == 1
    assert live.coverage.pending == {"fixtures": 1} and not live.coverage.complete
    assert live.coverage.gaps == ("LIVE zápasy bez SignalR detailu majú len hlavné trhy zo zoznamu "
                                  "(odber detailu čaká alebo ho server odmietol)",)
    ws.refuse = set()
    sent = len(ws.sent)
    _tick(adapter, client, conn, ws, clock, RETRY_SEC - 5, states)
    assert len(ws.sent) == sent                                     # pred RETRY_SEC žiadny nový pokus
    _tick(adapter, client, conn, ws, clock, 10, states)
    assert ws.sent[sent:] == [(SUBSCRIBE, [api.LANGUAGE, "L", 3025507])] and adapter.collect()[1].coverage.complete
    # REFRESH_SEC bez správy o zápase -> nový odber; server mlčí -> detail platí ešte INVOKE_TIMEOUT.
    # Čas od prvých odberov: teraz 35 s, štyri zápasy sa odoberú znova pri 125 s (3025507 má odber z 30 s).
    ws.hold = True
    _tick(adapter, client, conn, ws, clock, REFRESH_SEC - 30, states)
    assert adapter.status()["hub"]["resubscribes"] == 4 and adapter.status()["hub"]["detail"] == 5
    _tick(adapter, client, conn, ws, clock, INVOKE_TIMEOUT + 10, states)
    hub = adapter.status()["hub"]
    assert hub["timeouts"] >= 4 and hub["detail"] < 5 and not adapter.collect()[1].coverage.complete
    # neskorý výsledok vypršaného volania (I "1") sa zahodí
    ws.queue.append(json.dumps({"R": snaps["3007974"], "I": "1"}))
    detail_before = hub["detail"]
    adapter.hub_step(conn, wait=0)
    assert adapter.status()["hub"]["detail"] == detail_before
    ws.hold = False                                                 # nový pokus o RETRY_SEC po vypršaní
    _tick(adapter, client, conn, ws, clock, RETRY_SEC + 30, states)
    assert adapter.status()["hub"]["detail"] == 5 and adapter.collect()[1].coverage.complete
    # ticho dlhšie než max_age (keepalive je ~10 s): detail sa neposiela, zápasy zo zoznamu
    store = OddsStore(clock=clock)
    adapter.resync("live")
    _pump(adapter, store)
    clock.t += adapter.live_max_age + 1
    adapter.hub_step(conn, wait=0)
    live = _pump(adapter, store)["live"][0]
    assert not any(f.complete for f in live.fixtures) and len(live.fixtures) == 5
    assert "SignalR spojenie nie je otvorené" in live.coverage.gaps[0]
    clock.t += conn.keepalive
    try:
        adapter.hub_step(conn, wait=0)
        raise AssertionError("spojenie bez rámca dlhšie než KeepAliveTimeout musí byť HubError")
    except signalr.HubError:
        pass
    # nové spojenie: stav sa zahodí, odbery sa pošlú znova
    adapter.hub_closed()
    assert adapter.status()["hub"]["up"] is False and adapter.status()["hub"]["subscribed"] == 0
    ws2 = FakeWS(snaps)
    conn2 = signalr.Connection(ws2, keepalive=20.0)
    _relist(client, states)
    adapter.poll()
    adapter.hub_open(conn2)
    _drain(adapter, conn2)
    assert [m for m, _a in ws2.sent] == [COUNT] + [SUBSCRIBE] * 5 and adapter.status()["hub"]["connects"] == 2
    live = _pump(adapter, store)["live"][0]
    assert all(f.complete for f in live.fixtures) and live.coverage.complete
    # liveEventsCountChanged s iným počtom než zoznam -> zoznam hneď
    adapter._wake.clear()
    ws2.push("liveEventsCountChanged", {"Count": 5})
    adapter.hub_step(conn2, wait=0)
    assert not adapter._wake.is_set()
    ws2.push("liveEventsCountChanged", {"Count": 6})
    adapter.hub_step(conn2, wait=0)
    assert adapter._wake.is_set()


def test_hub_refused_event_without_offer():
    """Server odber odmietne (null) a zoznam nemá žiadny trh (DetailsCount 0, bez skupín; reálne: snooker
    „Udalosť už nie je aktívna“ ostáva v LIVE zozname hodiny) -> nie je čo zbierať: zápas je úplný a nedrží pokrytie
    ani zoznam na live_sec. Nové pokusy o RETRY_SEC bežia ďalej; keď server detail dá, použije sa; keď zoznam trh
    znova ponúkne, zápas je opäť neúplný. Odmietnutý zápas s trhmi v zozname ostáva neúplný (test vyššie)."""
    adapter, client, ws, conn, clock, snaps = _hub_setup()
    states = dict(snaps)
    states["3025507"] = dict(snaps["3025507"], DetailsCount=0, GameGroups=[])
    _relist(client, states)
    adapter.poll()
    ws.refuse = {"3025507"}
    _drain(adapter, conn)
    store = OddsStore(clock=clock)
    live = _pump(adapter, store)["live"][0]
    by = {f.id: f for f in live.fixtures}
    assert by["3025507"].complete and by["3025507"].markets == ()
    assert all(f.complete for f in live.fixtures) and live.coverage.complete and not live.coverage.gaps
    assert live.coverage.pending == {"fixtures": 0}
    hub = adapter.status()["hub"]
    assert hub["refused"] == 1 and hub["no_offer"] == 1 and hub["detail"] == 4
    assert adapter._list_every() == HUB_LIST_SEC
    # ďalší odber stále null -> stav sa nemení; server detail znova dá -> SignalR detail
    sent = len(ws.sent)
    _tick(adapter, client, conn, ws, clock, RETRY_SEC + 5, states)
    assert [a[2] for m, a in ws.sent[sent:] if m == SUBSCRIBE] == [3025507]
    assert adapter.status()["hub"]["no_offer"] == 1 and adapter.collect()[1].coverage.complete
    ws.refuse = set()
    _tick(adapter, client, conn, ws, clock, RETRY_SEC + 5, states)
    fx = {f.id: f for f in _pump(adapter, store)["live"][0].fixtures}["3025507"]
    assert fx.complete and {m.transport for m in fx.markets} == {"signalr"}
    assert adapter.status()["hub"]["no_offer"] == 0
    # opäť null, ale zoznam trh ponúka -> neúplný zápas zo zoznamu
    adapter, client, ws, conn, clock, snaps = _hub_setup()
    states = dict(snaps)
    states["3025507"] = dict(snaps["3025507"], DetailsCount=0, GameGroups=[])
    _relist(client, states)
    adapter.poll()
    ws.refuse = {"3025507"}
    _drain(adapter, conn)
    assert adapter.collect()[1].coverage.complete
    _relist(client, snaps)
    adapter.poll()
    live = adapter.collect()[1]
    assert not {f.id: f for f in live.fixtures}["3025507"].complete
    assert live.coverage.pending == {"fixtures": 1} and adapter._list_every() == adapter.live_sec
    # každá polovica podmienky sama: zoznam deklaruje trhy bez skupín, alebo nesie skupiny pri DetailsCount 0
    for half in (dict(DetailsCount=5, GameGroups=[]), dict(DetailsCount=0)):
        _relist(client, dict(snaps, **{"3025507": dict(snaps["3025507"], **half)}))
        adapter.poll()
        live = adapter.collect()[1]
        assert not {f.id: f for f in live.fixtures}["3025507"].complete and live.coverage.pending == {"fixtures": 1}


def test_signalr_protocol():
    """Rámce SignalR 2 (záznam aj syntetické chyby), handshake negotiate -> connect -> start, 401/403 = koniec,
    vlákno hubu po zablokovaní skončí bez ďalšieho pokusu a po bežnej chybe sa spojí znova."""
    from ...ingestion.transport.http import Result

    frames = hub_frames()
    results = {m[1]: m[2] for _t, msgs in frames for m in msgs if m[0] == "result"}
    assert results["0"] == {"Count": 59} and results["6"] is None       # počet LIVE zápasov / PRE-MATCH zápas: null
    assert sum(1 for _t, msgs in frames if msgs == []) >= 5               # {} keepalive a rámce so skupinami
    for raw in ('{"T":1}', '{"D":1}', 'nie je json', '[]'):
        try:
            signalr.messages(raw)
            raise AssertionError(raw)
        except signalr.HubError:
            pass
    assert signalr.messages('{"I":"3","P":{"x":1}}') == [] and signalr.messages("{}") == []

    class HTTP:
        def __init__(self, *results):
            self.results, self.calls = list(results), []

        def get(self, path, params=None, endpoint="other"):
            self.calls.append((path, params, endpoint))
            return self.results.pop(0)

    neg = Result(True, 200, {"ConnectionToken": "c/t", "TryWebSockets": True, "KeepAliveTimeout": 20.0})
    started = Result(True, 200, {"Response": "started"})
    opened = []

    def factory(first):
        def make(url, timeout):
            opened.append(url)
            return FakeWS({}, [first])
        return make

    http = HTTP(neg, started)
    conn = signalr.connect(http, factory('{"C":"d-1","S":1,"M":[]}'))
    assert conn.keepalive == 20.0 and [c[0] for c in http.calls] == ["/Api/signalr/negotiate", "/Api/signalr/start"]
    assert opened[0].startswith(signalr.WS_BASE + "/Api/signalr/connect?transport=webSockets&clientProtocol=1.5")
    assert "connectionToken=c%2Ft" in opened[0] and http.calls[1][1]["connectionToken"] == "c/t"
    for http, make, error in (
            (HTTP(Result(False, 403, error="blocked")), factory("{}"), api.ApiError),
            (HTTP(neg), lambda url, timeout: (_ for _ in ()).throw(
                websocket.WebSocketBadStatusException("Handshake status %d", 403)), api.ApiError),
            (HTTP(neg, started), factory('{"C":"d-1","M":[]}'), signalr.HubError),       # bez S=1
            (HTTP(neg, Result(True, 200, {"Response": "x"})), factory('{"S":1}'), signalr.HubError)):
        try:
            signalr.connect(http, make)
            raise AssertionError(error)
        except error as e:
            assert not isinstance(e, api.ApiError) or e.blocked
    # vlákno hubu: 403 -> zber zastavený, žiadny ďalší pokus; HubError -> nové spojenie po RECONNECT_SEC
    for failure, blocked in ((api.ApiError("signalr connect: HTTP 403", blocked=True), True),
                             (signalr.HubError("spojenie zatvorené serverom"), False)):
        calls = []

        def hub(failure=failure):
            calls.append(1)
            raise failure

        saved = tipos_adapter.RECONNECT_SEC
        tipos_adapter.RECONNECT_SEC = 0.01
        clock = Clock(CAPTURE_AT)
        adapter = TiposAdapter(FakeClient(("31",), clock), clock=clock, cycle_sec=3600, live_sec=3600, hub=hub)
        try:
            adapter.start()
            deadline = time.time() + 5
            while time.time() < deadline and (len(calls) < 3 if not blocked else
                                              any(t.name == "tipos-hub" and t.is_alive() for t in adapter._workers)):
                time.sleep(0.01)
            if blocked:
                assert calls == [1] and adapter.collect()[1].health.state == "blocked"
            else:
                assert len(calls) >= 3 and adapter.status()["errors"]["hub"] == "spojenie zatvorené serverom"
        finally:
            tipos_adapter.RECONNECT_SEC = saved
            adapter.stop()


# ------------------------------------------------------------------------------------------ arbitráž

def _live_now_adapter(**changes):
    """Adaptér nad hokejom so skutočným časom (arbitráž číta systémové hodiny) a zápasom o hodinu."""
    now = time.time()
    client = FakeClient(("31",), Clock(now), live=None)
    event = client.event_of("31", HOCKEY_MATCH)
    event["Date"]["Value"] = int((now + 3600) * 1000)
    for type_id, edit in changes.items():
        edit(event, type_id)
    adapter = adapter_for(client, Clock(now), live_sec=0)
    adapter.cycle()
    store = OddsStore(clock=Clock(now))
    _pump(adapter, store)
    events, _report = bridge.export(store, "Tipos", False, now)
    (tipos,) = [e for e in events if e.id.endswith(HOCKEY_MATCH)]
    return tipos, now


def _over(event, type_id, under=None):
    for g in event["GameGroups"]:
        for game in g["Games"]:
            if mapping.type_of(game) == type_id:
                for d in game["Details"]:
                    for o in d["OddsList"]:
                        if o["Name"] == "Pod (5.5)" and under:
                            o["Rate"] = under


def test_valid_arbitrage_and_false_positives():
    """Cez celú cestu (testkit.pump -> bridge -> testkit.surebets) s `confirmed_at=time.time()`:
    skutočná príležitosť proti `testkit.rival(...)` sa nájde; a NENÁJDE sa pre každý trh tejto stávkovky,
    ktorý sa na porovnateľný iba podobá (riadny čas vs. predĺženie, iná čiara, polčas vs. zápas,
    2-cestný vs. 3-cestný, pozastavený alebo stiahnutý kurz, starý kurz, LIVE vs. PREMATCH)."""
    tipos, now = _live_now_adapter()
    assert tipos.markets["h2h"]["home"][0].price == 1.28 and tipos.markets["h2h_regtime"]["away"][0].price == 5.71
    # platná: víťaz vrátane predĺženia Tipos 1.28 proti 5.0 u súpera (1/1.28 + 1/5 < 1)
    sbs = testkit.surebets([tipos], [testkit.rival(tipos, "Rival", {"h2h": {"away": 5.0}}, updated=now)])
    assert [(sb.market, {(l.bookmaker, l.outcome, l.price) for l in sb.legs}) for sb in sbs] == [
        ("h2h", {("Tipos", "home", 1.28), ("Rival", "away", 5.0)})], sbs
    # súper s opačným poradím tímov: strany sa otočia, príležitosť ostáva
    swapped = testkit.rival(tipos, "Rival", {"h2h": {"home": 5.0}}, updated=now, swapped=True)
    assert len(testkit.surebets([tipos], [swapped])) == 1
    # znamienko handicapu: Tipos „Tím 1 (-1.5)“ 1.70 = ah_-1.5; proti hosťom +1.5 platí, proti -1.5 nie
    assert len(testkit.surebets([tipos], [testkit.rival(tipos, "Rival", {"ah_-1.5": {"away": 2.6}}, updated=now)])) == 1
    assert testkit.surebets([tipos], [testkit.rival(tipos, "Rival", {"ah_+1.5": {"away": 2.6}}, updated=now)]) == []
    # 3-cestný riadny čas (hostia 5.71) sa nespáruje s 2-cestným víťazom do rozhodnutia u súpera
    assert testkit.surebets([tipos], [testkit.rival(tipos, "Rival", {"h2h": {"home": 1.25}}, updated=now)]) == []
    # góly v riadnom čase (typ 25) sa nespárujú s gólmi vrátane predĺženia: lákavý kurz len v riadnom čase
    reg, _ = _live_now_adapter(**{"25": lambda e, t: _over(e, t, under=2.5)})
    assert reg.markets["rt_totals_5.5"]["under"][0].price == 2.5 and reg.markets["totals_5.5"]["under"][0].price == 1.98
    assert testkit.surebets([reg], [testkit.rival(reg, "Rival", {"totals_5.5": {"over": 1.9}}, updated=now)]) == []
    # iná čiara: 5.5 u Tipos sa nespáruje so 6.5 u súpera
    assert testkit.surebets([reg], [testkit.rival(reg, "Rival", {"rt_totals_6.5": {"over": 1.9}}, updated=now)]) == []
    # pozastavený kurz (stav 3) a kurz mimo ponuky (0) -> trh sa neexportuje
    for edit in ({"State": 3}, {"Rate": 0.0}):
        def suspend(e, t, edit=edit):
            for o in detail(e, t)["OddsList"]:
                o.update(edit)
        cut, _ = _live_now_adapter(**{"100": suspend})
        assert "h2h" not in cut.markets
        assert testkit.surebets([cut], [testkit.rival(cut, "Rival", {"h2h": {"away": 5.0}}, updated=now)]) == []
    # LIVE súper sa s PRE-MATCH zápasom nespáruje
    live_rival = testkit.rival(tipos, "Rival", {"h2h": {"away": 5.0}}, updated=now)
    live_rival.live = True
    assert testkit.surebets([tipos], [live_rival]) == []
    # starý kurz: posledný prechod pred dlhšie než max_age -> zápas sa neexportuje vôbec
    client = FakeClient(("31",), Clock(now - 1000), live=None)
    client.event_of("31", HOCKEY_MATCH)["Date"]["Value"] = int((now + 3600) * 1000)
    old = adapter_for(client, client.clock, live_sec=0)
    old.cycle()
    store = OddsStore(clock=lambda: now)
    old.clock = lambda: now
    _pump(old, store)
    assert bridge.export(store, "Tipos", False, now)[0] == []
    # polčas vs. zápas: futbalový „1. polčas“ ide do 1h_h2h, nie do h2h
    soccer = next(f for f in dict(recorded())["events_28.json.gz"]
                  if any(m.type_id == "64" and m.semantics for m in f.markets))
    first_half = next(m for m in soccer.markets if m.type_id == "64")
    assert first_half.semantics.period == "half1" and first_half.semantics.family == WINNER
    # tímové góly v tretine: pár vznikne len s tou istou tretinou a stranou (nie s 2. tretinou, hosťami ani zápasom)
    assert tipos.markets["home_p1_totals_0.5"]["over"][0].price == 1.4
    assert len(testkit.surebets([tipos], [testkit.rival(tipos, "Rival", {"home_p1_totals_0.5": {"under": 4.0}},
                                                      updated=now)])) == 1
    for other in ("away_p1_totals_0.5", "home_p2_totals_0.5", "home_rt_totals_0.5"):
        assert {sb.market for sb in testkit.surebets(
            [tipos], [testkit.rival(tipos, "Rival", {other: {"under": 4.0}}, updated=now)])} <= {other}, other


def test_equivalence_with_legacy_source():
    """Starší zdroj tej istej stávkovky (`providers/tipos.py`, zberač tipos.mjs) nad tými istými záznamami: nová
    cesta dá rovnaké kurzy pre každý trh, ktorý starý zdroj poznal (a nič z neho nestratí)."""
    from ...providers import tipos as legacy

    compared = keys = 0
    by_name = dict(recorded())
    for name in LISTS + (f"event_{HOCKEY_MATCH}",):
        rec = load(name)
        url = api.BASE + rec["path"]
        old = legacy.parse([{"url": url, "data": legacy.compact(url, rec["response"]), "ts": rec["t"],
                             "body": legacy.safe_body(rec["body"]) or json.dumps({"EventID": rec["body"].get("EventID")})}])
        fixtures = by_name[f"{name}.json.gz"]
        store = OddsStore(clock=lambda: rec["t"])
        from ...ingestion.adapter import BatchBuilder, Item
        store.apply(BatchBuilder("Tipos", "prematch", clock=lambda: rec["t"]).build(
            [Item(f.id, f.id, f.confirmed_at, lambda f=f: f) for f in fixtures], Health(True, "ok", (), 60)))
        new = testkit.prices(store, "Tipos", False, rec["t"])
        for ev in old:
            fid = ev.id.split(":", 1)[1]
            if fid not in new:                     # zápas už začal (most ho v PRE-MATCH neposiela)
                continue
            compared += 1
            for key, outs in ev.markets.items():
                keys += 1
                assert new[fid].get(key) == {o: qs[0].price for o, qs in outs.items()}, (name, fid, key)
    assert (compared, keys) == (68, 846), (compared, keys)


def test_short_detail_ext_repair():
    clock = Clock(CAPTURE_AT)
    client = FakeClient(("31",), clock, live=None)
    ad = adapter_for(client, clock, fast_cycle_sec=0, live_sec=0)
    ad.cycle()
    _, event = next(row for row in client.rows["31"] if str(row[1]["Id"]) == HOCKEY_MATCH)
    missing = event["GameGroups"][0]["Games"][0]["Details"].pop()
    ext = decoded(f"event_{HOCKEY_MATCH}")
    client.details[HOCKEY_MATCH] = ext
    (path, full), = api.walk(ext["Event"]["EventTree"])
    parent = path[-1]["Id"]
    path[-1]["Id"] = "other"
    clock.t += 2
    ad.cycle()
    assert not ad._prematch_coverage().complete
    assert ad.status()["last_repair"]["reason"] == "path"
    path[-1]["Id"] = parent
    details = next(g["Details"] for group in full["GameGroups"] for g in group["Games"]
                   if len(g["Details"]) >= 2)
    removed = details.pop()
    details.extend([details[0], {}])
    clock.t += 2
    ad.cycle()
    result = ad.status()["last_repair"]
    assert result["reason"] == "detail_count" and result["without_id"] == 1
    assert result["rows"] == result["unique"] + 2 and not ad._prematch_coverage().complete
    for reason in ("paused", "blocked"):
        error = api.ApiError("event", **{reason: True})
        with patch.object(client, "event", side_effect=error):
            try:
                ad.cycle()
            except api.ApiError as exc:
                assert exc is error
            else:
                raise AssertionError("Ext nezachoval STOP/pauzu")
        assert ad.status()["last_repair"]["reason"] == reason
        assert not ad._prematch_coverage().complete
    details[-2:] = [removed]
    for _ in range(2):
        clock.t += 2
        with patch.object(client, "event", side_effect=api.ApiError("proxy_error")) as call:
            ad.cycle()
            assert call.call_count == 1
        assert ad._prematch_coverage().pending["markets"] == 1
        assert ad.status()["repair_error"] and not ad._pass_errors
        assert ad.status()["last_repair"]["reason"] == "api_error"
    clock.t += 2
    with patch.object(client, "event", return_value=(ext, clock.t - 1)):
        ad.cycle()
    assert not ad._prematch_coverage().complete
    assert ad.status()["last_repair"]["reason"] == "timing"
    clock.t += 2
    ad.cycle()
    assert ad._prematch_coverage().complete
    assert ad.status()["last_repair"]["reason"] == "applied"
    state = ad._prematch_state[HOCKEY_MATCH]
    assert state.last_auth_at == clock.t and str(missing["ID"]) in state.obs
    full["GameGroups"][0]["Games"][0]["Details"].pop()
    full["DetailCount"] -= 1
    clock.t += 2
    ad.cycle()
    assert ad._prematch_coverage().complete
    assert str(missing["ID"]) not in ad._prematch_state[HOCKEY_MATCH].obs
    event["GameGroups"] = []
    clock.t += 2
    ad.cycle()
    assert ad._prematch_coverage().complete
    assert ad._prematch_state[HOCKEY_MATCH].last_auth_at == clock.t
    full["Date"]["Value"] = None
    clock.t += 2
    ad.cycle()
    assert not ad._prematch_coverage().complete
    assert ad.status()["last_repair"]["reason"] == "start"


def test_full_scheduler_priority_deadline():
    from ...ingestion.overlap import OverlapConsumer

    clock = Clock(CAPTURE_AT)
    client = FakeClient(("41",), clock, live=None)
    ad = adapter_for(client, clock, cycle_sec=180, fast_cycle_sec=0, live_sec=0)
    ad._overlap = OverlapConsumer(clock=clock)
    fid = str(client.rows["41"][0][1]["Id"])

    def wait_after_pass():
        with patch.object(ad._stop, "wait", return_value=True) as wait:
            ad._prematch_loop()
        return wait.call_args.args[0]

    assert wait_after_pass() == 180
    for version, provenance in enumerate(("diagnostic_high", "verified_anchor"), 1):
        assert ad._overlap.apply({
            "schema": "surebet-overlap/1", "version": version, "generated_at": clock.t,
            "ttl_sec": 300, "producer": "test", "books": {"Tipos": {fid: {
                "bookmaker_count": 3, "identity_confidence": 0.99,
                "identity_provenance": provenance, "compatible_market_families": 6,
                "active_arb_candidate": False,
            }}},
        })
        if version == 1:
            assert wait_after_pass() == 60
            cap = ad.status()["capacity"]
            assert cap["overlap_matches"] == cap["priority_candidates"] == cap["priority_sports"] == 1
    clock.t += 120
    assert wait_after_pass() == 60
    cap = ad.status()["capacity"]
    assert cap["overlap_available"] and cap["priority_candidates"] == cap["priority_open"] == 1
    details = client.rows["41"][0][1]["GameGroups"][0]["Games"][0]["Details"]
    missing = details.pop()
    before = clock.t
    clock.t += 1
    assert ad.status()["capacity"]["priority_sports"] == 1
    assert wait_after_pass() == 60
    coverage = ad._prematch_coverage()
    assert not coverage.complete and coverage.pending == {"sports": 0, "markets": 1}
    assert ad.status()["short_details"]["41"][fid]["skip"] == 0
    repair = ad.status()["last_repair"]
    assert repair["reason"] == "detail_count" and repair["fixture"] == fid
    assert repair["unique"] == repair["declared"] - 1
    assert repair["bulk_at"] == clock.t and repair["pass"] == ad.status()["passes"]
    assert ad._prematch_state[fid].obs[str(missing["ID"])].market.confirmed_at == before
    with patch.object(client, "event", side_effect=api.ApiError("proxy_error")):
        assert wait_after_pass() == 180
    client.declared["41"] = len(client.rows["41"]) + 1
    assert wait_after_pass() == 180
    assert not ad.status()["short_details"]
    client.declared.clear()
    details.append(missing)
    assert wait_after_pass() == 60
    assert ad._prematch_coverage().complete and not ad.status()["short_details"]
    categories = client.categories

    def slow_categories():
        clock.t += 120
        return categories()

    client.categories = slow_categories
    assert wait_after_pass() == 0  # termín sa počíta od začiatku, nie konca prechodu
    client.categories = categories
    client.declared["41"] = len(client.rows["41"]) + 1
    assert wait_after_pass() == 180
    client.declared.clear()
    assert wait_after_pass() == 60
    client.fail = api.ApiError("categories: proxy_error")
    assert wait_after_pass() == 180
    client.fail = None
    clock.t += 61
    assert wait_after_pass() == 180
    cap = ad.status()["capacity"]
    assert not cap["overlap_available"] and cap["overlap_age_sec"] > 300 and not cap["overlap_matches"]


def test_failed_sport_waits_without_delaying_other_sports():
    clock = Clock(CAPTURE_AT)
    client = FakeClient(("31", "41"), clock, live=None)
    ad = adapter_for(client, clock, cycle_sec=180, fast_cycle_sec=0, live_sec=0)
    ad.cycle()
    failed, healthy = (str(client.rows[s][0][1]["Id"]) for s in ("31", "41"))
    ad._boosted.add(healthy)
    original = client.events
    attempts = []

    def interrupted(sport, games, top, skip):
        if sport == "31" and not skip:
            attempts.append(clock.t)
            if len(attempts) == 1:
                raise api.ApiError("events: chýba snímka zápasov")
        return original(sport, games, top, skip)

    client.events = interrupted
    clock.t += 60
    start = clock.t

    def wait(delay):
        assert ad._prematch_state[healthy].fixture.confirmed_at == clock.t
        if clock.t == start + 180:
            assert ad._prematch_coverage().complete
            assert ad._prematch_state[failed].fixture.confirmed_at == clock.t
            return True
        assert delay == 60 and clock.t < start + 180
        assert not ad._prematch_coverage().complete and "31" in ad._pass_errors
        assert ad._prematch_state[failed].fixture.confirmed_at == CAPTURE_AT
        clock.t += delay
        return False

    with patch.object(ad._stop, "wait", side_effect=wait):
        ad._prematch_loop()
    assert attempts == [start, start + 180]


def test_native_rate_demand_and_split():
    """PREMATCH reaguje aj na zmeškaný prioritný cieľ, LIVE len na vlastný interval."""
    clock = Clock(CAPTURE_AT)
    client = FakeClient(clock=clock)

    class Recorder:
        def __init__(self):
            self.flags: list[tuple[bool, int, int]] = []

        def set_demand(self, flag: bool, *, pending: int = 0, overdue: int = 0) -> None:
            self.flags.append((flag, pending, overdue))

    client.http, client.live_http = Recorder(), Recorder()
    adapter = adapter_for(client, clock, cycle_sec=180, fast_cycle_sec=0, live_sec=3)
    adapter.cycle()
    assert len(client.http.flags) == 1 and client.http.flags[0][0] is False and client.http.flags[0][2] == 0
    adapter.boost([str(client.rows["41"][0][1]["Id"])])
    clock.t += 61  # prioritný cieľ 60 s, celý katalóg sa stále zmestí do 180 s
    adapter.cycle()
    assert client.http.flags[-1] == (True, 0, 0)
    adapter.cycle()
    assert client.http.flags[-1] == (False, 0, 0)
    # Ani chýbajúci riadok, ani starý prioritný zápas bez ponúkaných kurzov nie sú backlog obnovy.
    client.declared["41"] = len(client.rows["41"]) + 1
    for group in client.rows["41"][0][1]["GameGroups"]:
        for game in group["Games"]:
            game["State"] = 3
    adapter.cycle()
    clock.t += 91
    adapter.cycle()
    assert client.http.flags[-1] == (False, 1, 0)
    categories = client.categories

    def slow_categories():
        clock.t += 200
        return categories()

    client.categories = slow_categories
    events = client.events

    def flaky_events(category, games, top, skip):
        if category == "31":
            raise api.ApiError("test: šport zlyhal")
        return events(category, games, top, skip)

    client.events = flaky_events
    adapter.cycle()
    assert client.http.flags[-1][0] is True and client.http.flags[-1][2] > 0

    adapter.poll()
    assert client.live_http.flags == [(False, len(adapter._list), 0)]
    live = client.live

    def slow_live():
        clock.t += 10
        return live()

    client.live = slow_live
    adapter.poll()
    assert client.live_http.flags[-1][0] is True


def test_build_from_config():
    """Adaptér zo `surebet.config` bez siete; TIPOS_LIVE_SEC=0 vypne LIVE (INFO.live aj druhý HTTP klient)."""
    from ... import config
    from .adapter import build

    saved = (config.TIPOS_CYCLE_SEC, config.TIPOS_MIN_INTERVAL, config.TIPOS_LIVE_SEC,
             config.TIPOS_INITIAL_RPS, config.TIPOS_ADAPTIVE_CEILING_RPS, config.TIPOS_HARD_MAX_RPS,
             config.TIPOS_RATE_WINDOW_SEC, config.TIPOS_RATE_STATE,
             config.TIPOS_LIVE_INITIAL_RPS, config.TIPOS_LIVE_ADAPTIVE_CEILING_RPS,
             config.TIPOS_LIVE_HARD_MAX_RPS, config.TIPOS_LIVE_RATE_WINDOW_SEC)
    try:
        config.TIPOS_CYCLE_SEC, config.TIPOS_MIN_INTERVAL, config.TIPOS_LIVE_SEC = 240, 2.0, 5
        a = build()
        assert (a.cycle_sec, a.live_sec, a.info.live, a.prematch_max_age, a.live_max_age) == (240, 5, True, 480, 20)
        assert a.client.http.min_interval == 2.0 and a.client.live_http.lane == "live"
        assert a.client.http.rate.authorized is False and a.client.http.rate.hard == 0.5
        # Proxy-only Tipos bez trasy: build() zostaví regulátory, ale hub sa potlačí (žiadny direct socket).
        assert a.hub is None and a.status()["live_detail_disabled"] == "proxy_transport_unsupported"
        assert a.status()["proxy"]["effective_route"] == "blocked:proxy_required"
        assert a.collect()[0].health.state == "stopped" and not a.ready()
        (config.TIPOS_INITIAL_RPS, config.TIPOS_ADAPTIVE_CEILING_RPS, config.TIPOS_HARD_MAX_RPS,
         config.TIPOS_RATE_WINDOW_SEC, config.TIPOS_RATE_STATE) = (1.0, 2.0, 3.0, 120.0, None)
        (config.TIPOS_LIVE_INITIAL_RPS, config.TIPOS_LIVE_ADAPTIVE_CEILING_RPS,
         config.TIPOS_LIVE_HARD_MAX_RPS, config.TIPOS_LIVE_RATE_WINDOW_SEC) = (2.0, 3.0, 4.0, 60.0)
        a = build()
        prematch, live = a.client.http.rate, a.client.live_http.rate
        assert (prematch.initial, prematch.ceiling, prematch.hard, prematch.window) == (1.0, 2.0, 3.0, 120.0)
        assert (live.initial, live.ceiling, live.hard, live.window) == (2.0, 3.0, 4.0, 60.0)
        config.TIPOS_LIVE_SEC = 0
        a = build()
        assert a.info.live is False and a.client.live_http is a.client.http and a.hub is None
    finally:
        (config.TIPOS_CYCLE_SEC, config.TIPOS_MIN_INTERVAL, config.TIPOS_LIVE_SEC,
         config.TIPOS_INITIAL_RPS, config.TIPOS_ADAPTIVE_CEILING_RPS, config.TIPOS_HARD_MAX_RPS,
         config.TIPOS_RATE_WINDOW_SEC, config.TIPOS_RATE_STATE,
         config.TIPOS_LIVE_INITIAL_RPS, config.TIPOS_LIVE_ADAPTIVE_CEILING_RPS,
         config.TIPOS_LIVE_HARD_MAX_RPS, config.TIPOS_LIVE_RATE_WINDOW_SEC) = saved


def test_build_live_proxy_fail_closed():
    """Produkčný PREMATCH/LIVE bez proxy je bez zmeny; nakonfigurovaná proxy (centrála alebo proxies.json)
    potlačí SignalR hub fail-closed, PREMATCH ide cez proxy v HTTP transporte a status hlási skutočnú trasu."""
    import json as _json
    import tempfile
    from pathlib import Path
    from ... import config
    from .adapter import build

    # Produkčný cieľ bez trasy: proxy-only Tipos je blocked (žiadny direct), hub sa potlačí.
    saved_live = config.TIPOS_LIVE_SEC
    try:
        config.TIPOS_LIVE_SEC = 5.0
        a = build()
        assert a.hub is None and a.client.live_http is not a.client.http
        assert a.status()["live_detail_disabled"] == "proxy_transport_unsupported"
        assert a.status()["proxy"]["effective_route"] == "blocked:proxy_required"
        assert a.client.http.session.trust_env is False
        # Centrálna proxy: adaptér sa skladá offline, hub je potlačený, PREMATCH HTTP pruh má proxy trasu.
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "bookmakers.json"
            cfg.write_text(_json.dumps({
                "schema": "surebet-bookmakers-config/1",
                "bookmakers": {"tipos": {"enabled": True, "desired_max_rps": 5.0, "initial_rps": 1.0,
                                         "proxy": {"mode": "http", "host": "127.0.0.1", "port": 3128}}},
            }), encoding="utf-8")
            old_env = os.environ.get("SUREBET_BOOKMAKERS_CONFIG")
            os.environ["SUREBET_BOOKMAKERS_CONFIG"] = str(cfg)
            try:
                ap = build()
            finally:
                if old_env is None:
                    os.environ.pop("SUREBET_BOOKMAKERS_CONFIG", None)
                else:
                    os.environ["SUREBET_BOOKMAKERS_CONFIG"] = old_env
            assert ap.hub is None, "proxy z centrály: SignalR hub je potlačený (žiadny priamy socket)"
            assert ap.info.live is True, "LIVE zoznam cez proxy HTTP transport zostáva zapnutý"
            stp = ap.status()
            assert stp["live_detail_disabled"] == "proxy_transport_unsupported"
            assert stp["blocked"] is None and stp["operational_state"] != "BLOCKED"
            assert stp["proxy"]["effective_route"] == "proxy" and stp["proxy"]["host"] is None
            assert stp["proxy"]["enabled"] is True
            # PREMATCH aj LIVE HTTP pruhy sú napojené na proxy (fail-closed transport, žiadny direct fallback).
            assert ap.client.http.session.proxies.get("http", "").startswith("http://127.0.0.1:3128")
            assert ap.client.live_http.session.proxies.get("https", "").startswith("http://127.0.0.1:3128")
            # Operátor želaný strop platí aj cez proxy: prematch hard 5.0, live lane nie nad efektívnym stropom.
            assert ap.client.http.rate.hard == 5.0
            assert ap.client.live_http.rate.hard <= 5.0
    finally:
        config.TIPOS_LIVE_SEC = saved_live


def test_partial_confirmation_delta_and_removed_market_race():
    from dataclasses import asdict

    clock = Clock(CAPTURE_AT)
    client = FakeClient(("28",), clock, live=None)
    ad = adapter_for(client, clock, live_sec=0, fast_cycle_sec=0)
    store = OddsStore(clock=clock)
    ad.cycle()
    _pump(ad, store)
    fid = "2973805"
    path, event = next((p, e) for p, e in client.rows["28"] if str(e["Id"]) == fid)
    narrow = copy.deepcopy(event)
    for group in narrow["GameGroups"]:
        group["Games"] = [g for g in group["Games"] if mapping.type_of(g) == "19"]

    def send(row, *, full=False, started=None, received=None):
        clock.t += 8
        ad._put_prematch(fid, "28", path, row, received or clock.t, req_started=started or clock.t,
                         authoritative=full, transport="rest:events", overview_request_id=str(clock.t))
        batch, result = _pump(ad, store)["prematch"]
        assert result.status == APPLIED
        actual = next(f for f in store.changes("Tipos", "prematch").fixtures if f.id == fid)
        assert asdict(actual) == asdict(ad._items["prematch"][fid].make())
        return batch

    first, = send(narrow).fixtures
    market, = (m for m in first.markets if m.type_id == "19")
    delta = send(narrow)
    assert not delta.fixtures and delta.market_confirmed == ((fid, market.id, clock.t),)
    assert delta.confirmed == ((fid, clock.t),)
    current = ad._items["prematch"][fid].make()
    assert asdict(current) == asdict(replace(first, confirmed_at=clock.t, markets=tuple(
        replace(m, confirmed_at=clock.t, selections=tuple(
            replace(s, extra={**s.extra, "confirmed_at": clock.t}) if "confirmed_at" in s.extra else s
            for s in m.selections)) if m.id == market.id else m for m in first.markets)))
    assert {r[2] for r in delta.selection_confirmed} == {s.id for s in market.selections if s.offered}
    changed = copy.deepcopy(narrow)
    detail(changed, "19")["LineNumber"] = 777
    late = send(changed, started=clock.t - 1)
    assert not (late.fixtures or late.confirmed or late.market_confirmed)
    updated, = send(changed).fixtures
    assert next(m for m in updated.markets if m.id == market.id).extra["line_number"] == 777
    missing = copy.deepcopy(event)
    for group in missing["GameGroups"]:
        group["Games"] = [g for g in group["Games"] if mapping.type_of(g) != "19"]
    removed, = send(missing, full=True).fixtures
    assert market.id not in {m.id for m in removed.markets}
    stale = send(narrow, started=clock.t - 1)
    assert not (stale.fixtures or stale.confirmed or stale.market_confirmed)
    restored, = send(narrow).fixtures
    assert next(m for m in restored.markets if m.id == market.id).confirmed_at == clock.t
    anchored, = send(dict(narrow, StatisticsExternalId=987654321)).fixtures
    assert anchored.refs == {"sportradar": "987654321"}
    assert anchored.extra["statistics_id"] == 987654321
    newer = clock.t
    mixed, = send(dict(event, StatisticsExternalId=123), started=newer - 1).fixtures
    assert mixed.refs == anchored.refs and mixed.extra == anchored.extra
    assert next(m for m in mixed.markets if m.id == market.id).confirmed_at == newer
    assert any(m.confirmed_at == clock.t for m in mixed.markets if m.id != market.id)
    older, = send(dict(event, StatisticsExternalId=123), full=True, started=newer - 0.5, received=newer + 1).fixtures
    assert older.confirmed_at == mixed.confirmed_at
    assert older.refs == anchored.refs and older.extra["statistics_id"] == 987654321
    assert older.complete and older.extra["header_only_confirm"] and "partial_overview" not in older.extra
    assert next(m for m in older.markets if m.id == market.id).confirmed_at == newer
    send(dict(event, StatisticsExternalId=123), full=True)
    reanchored, = send(dict(event, StatisticsExternalId=456), full=True).fixtures
    assert reanchored.refs == {"sportradar": "456"}
    assert reanchored.extra["statistics_id"] == 456


def test_wave1_dynamic_fast_layer_and_per_market_timestamps():
    """Wave 1: dvojvrstvový PRE-MATCH zber – dynamické GameIds z mapping.RULES, aditívne per-market
    confirmed_at bez obnovy ostatných trhov, bez mazania chýbajúcich trhov a ochrana proti oneskorenej odpovedi."""
    from ...ingestion.contract import market_confirmed_at

    # 1. Dynamické GameIds sa odvodzujú priamo z mapping.RULES (nie z pevného zoznamu)
    for sport in mapping.SPORTS:
        gids = mapping.classified_game_ids(sport)
        expected = tuple(sorted({int(tid) for s, tid in mapping.RULES if s == sport and tid.isdigit()}))
        assert gids == expected and len(gids) >= 7, (sport, gids)
    assert mapping.classified_game_ids("42") == ()            # nezmapovaný šport nejde do rýchlej vrstvy

    clock = Clock(CAPTURE_AT)
    client = FakeClient(("31", "42"), clock, live=None)
    seen_game_ids: list[tuple[str, list[int] | None]] = []
    orig_events = client.events
    def filtering_events(category, games, top, skip):
        seen_game_ids.append((category, None if games is None else list(games)))
        data, at = orig_events(category, games, top, skip)
        if games is not None:
            allowed = {str(g) for g in games}
            for _p, ev in api.walk(data["EventTree"]):
                groups = []
                for grp in ev.get("GameGroups") or ():
                    gs = [g for g in grp.get("Games") or () if mapping.type_of(g) in allowed]
                    if gs:
                        grp["Games"] = gs
                        groups.append(grp)
                ev["GameGroups"] = groups
        return data, at
    client.events = filtering_events
    ad = TiposAdapter(client, cycle_sec=180.0, live_sec=0.0, clock=clock, threads=False, fast_cycle_sec=45.0)
    ad.start()

    # 2. Rýchla vrstva pred prvým plným prechodom = neúplný čiastočný záznam bez fallbacku na hlavičku
    ad.fast_cycle()
    assert seen_game_ids and all(s == "31" for s, _ in seen_game_ids)     # šport 42 vynechaný v rýchlej vrstve
    assert seen_game_ids[0][1] == list(mapping.classified_game_ids("31"))
    store = OddsStore(clock=clock)
    for b in ad.collect():
        store.apply(b)
    pre_fxs = {f.id: f for f in store.changes("Tipos", "prematch").fixtures}
    assert pre_fxs and all(not f.complete and f.extra.get("partial_overview") and f.extra.get("header_only_confirm") for f in pre_fxs.values())

    # 3. Plný prechod zozbiera oba športy (vrátane neklasifikovaných trhov a športu 42)
    clock.t += 20
    t_full = clock.t
    ad.cycle()
    for b in ad.collect():
        store.apply(b)
    full_fxs = {f.id: f for f in store.changes("Tipos", "prematch").fixtures}
    assert any(f.sport_raw == "42" for f in full_fxs.values())
    hk = next(f for f in full_fxs.values() if f.sport_raw == "31"
              and any(m.semantics is None for m in f.markets)
              and any(m.semantics is not None for m in f.markets))
    assert hk.complete is True
    uncls_before = {m.id: market_confirmed_at(hk, m, strict=True)[0] for m in hk.markets if m.semantics is None}
    total_markets_before = len(hk.markets)
    assert uncls_before and all(v == t_full for v in uncls_before.values())
    # 4. Rýchly prechod potvrdí IBA vrátené klasifikované trhy; ostatné nepredĺži ani nezmaže!
    clock.t += 45
    t_fast = clock.t
    ad.fast_cycle()
    for b in ad.collect():
        store.apply(b)
    after_fxs = {f.id: f for f in store.changes("Tipos", "prematch").fixtures}
    hk2 = after_fxs[hk.id]
    assert hk2.complete is True
    assert len(hk2.markets) == total_markets_before                      # žiadny neklasifikovaný trh nezmizol
    fast_set = set(mapping.classified_game_ids("31"))
    for m in hk2.markets:
        ca, basis = market_confirmed_at(hk2, m, strict=True)
        assert basis == "market", (m.id, basis)
        if m.type_id.isdigit() and int(m.type_id) in fast_set:
            assert ca == t_fast, (m.type_id, ca, t_fast)
        else:
            assert ca == t_full, (m.type_id, ca, t_full)                 # nesúvisiaci trh NEBOL obnovený!

    # 5. Oneskorená odpoveď plného prechodu (request_started_at < t_fast) nesmie prepísať novšiu rýchlu cenu
    path, raw_ev = next((p, e) for p, e in client.rows["31"] if str(e["Id"]) == hk.id)
    target_gid = next(int(m.type_id) for m in hk2.markets if m.type_id.isdigit() and int(m.type_id) in fast_set)
    target_mid = next(m.id for m in hk2.markets if m.type_id == str(target_gid))
    # Zmeň cenu v raw_ev a simuluj oneskorený plný prechod spustený pred t_fast (t_full + 5)
    stale_ev = copy.deepcopy(raw_ev)
    mutated = 0
    for grp in stale_ev.get("GameGroups") or ():
        for g in grp.get("Games") or ():
            for d in g.get("Details") or ():
                if str(d.get("ID")) == target_mid:
                    for o in d.get("OddsList") or ():
                        o["Rate"] = 9.99                                 # 9.99 – stará oneskorená cena
                        mutated += 1
    assert mutated > 0, f"nenašiel sa target_mid={target_mid} v raw_ev"
    with ad._lock:
        ad._put_prematch(hk.id, "31", path, stale_ev, t_fast + 5,
                         req_started=t_full + 5, authoritative=True, transport="rest:events")
    for b in ad.collect():
        store.apply(b)
    hk3 = {f.id: f for f in store.changes("Tipos", "prematch").fixtures}[hk.id]
    m3 = next(m for m in hk3.markets if m.id == target_mid)
    assert all(s.price != 9.99 for s in m3.selections), "oneskorená odpoveď prepísala novšiu cenu!"
    assert m3.confirmed_at == t_fast


def test_wave1_expanded_classification_and_settlement_safeguards():
    """Wave 1: 4 nové pravidlá s doloženou sémantikou (28/57, 5/755, 5/756, 43/692) + zachovanie zamietnutia
    nejednoznačných typov (basketbal 46, 319; tenis/volejbal 12; futbal 54)."""
    from ...ingestion import semantics as sem
    assert len(mapping.RULES) == 194

    # 1. Futbal 57: Oba tímy skórujú v 1. polčase / 2. polčase -> x:1h_btts&2h_btts
    soccer = dict(recorded())["events_28.json.gz"]
    m57 = [m for f in soccer for m in f.markets if m.type_id == "57"]
    assert len(m57) == 19 and all(m.semantics is not None for m in m57)
    assert sem.engine_market("soccer", m57[0].semantics)[0] == "x:1h_btts&2h_btts"
    assert sorted(s.role for s in m57[0].selections) == ["no+no", "no+yes", "yes+no", "yes+yes"]
    # Neúplná sada výsledkov -> zamietnuté
    assert mapping.classify("28", "57", "Oba tímy skórujú v 1. polčase / 2. polčase",
                            [{"Name": "Áno / Áno"}, {"Name": "Nie / Nie"}], "", "")[0] is None

    # 2. Basketbal 755/756 (Q3 tímové body) z hub_stream.json.gz + kontrola orientácie tímov
    hub = dict(recorded())[f"{HUB}.json.gz"]
    b_ev = next(f for f in hub if f.sport_raw == "5")
    m755 = next(m for m in b_ev.markets if m.type_id == "755")
    m756 = next(m for m in b_ev.markets if m.type_id == "756")
    assert m755.semantics is not None and m755.semantics.period == "quarter3" and m755.semantics.side == "home"
    assert m756.semantics is not None and m756.semantics.period == "quarter3" and m756.semantics.side == "away"
    assert sem.engine_market("basketball", m755.semantics)[0].startswith("home_q3_pts_totals_")
    assert sem.engine_market("basketball", m756.semantics)[0].startswith("away_q3_pts_totals_")
    # Zámena názvu tímu pre 755 (hosť namiesto domáceho) -> musí sa odmietnuť!
    assert mapping.classify("5", "755", "3. štvrtina - Francúzsko počet bodov",
                            [{"Name": "Pod (15.5)"}, {"Name": "Nad (15.5)"}],
                            home="Ukrajina", away="Francúzsko")[0] is None

    # 2b. Basketbal 27/28 (riadny čas tímové body) z hub_stream.json.gz (6x) + kontrola orientácie/rozsahu
    m27 = [m for m in b_ev.markets if m.type_id == "27"]
    m28 = [m for m in b_ev.markets if m.type_id == "28"]
    assert len(m27) == 3 and len(m28) == 3
    assert all(m.semantics is not None and m.semantics.scope == REGULATION and m.semantics.period == MATCH
               and m.semantics.unit == "points" and m.semantics.side == "home" for m in m27)
    assert all(m.semantics is not None and m.semantics.scope == REGULATION and m.semantics.period == MATCH
               and m.semantics.unit == "points" and m.semantics.side == "away" for m in m28)
    assert [sem.engine_market("basketball", m.semantics)[0] for m in m27] == [
        "home_rt_pts_totals_69.5", "home_rt_pts_totals_70.5", "home_rt_pts_totals_71.5"]
    assert [sem.engine_market("basketball", m.semantics)[0] for m in m28] == [
        "away_rt_pts_totals_90.5", "away_rt_pts_totals_91.5", "away_rt_pts_totals_92.5"]
    # Zámena mena tímu alebo OT prípona nesmie prejsť cez 27/28
    assert mapping.classify("5", "27", "Francúzsko celkový počet bodov",
                            [{"TipID": "1", "Name": "Pod (69.5)"}, {"TipID": "2", "Name": "Nad (69.5)"}],
                            home="Ukrajina", away="Francúzsko")[0] is None
    assert mapping.classify("5", "27", "Ukrajina počet bodov (vrátane predĺženia)",
                            [{"TipID": "1", "Name": "Pod (69.5)"}, {"TipID": "2", "Name": "Nad (69.5)"}],
                            home="Ukrajina", away="Francúzsko")[0] is None

    # 3. Stolný tenis 692 (5. set body handicap) z live_1.json.gz
    live1 = dict(recorded())["live_1.json.gz"]
    m692 = next(m for f in live1 if f.sport_raw == "43" for m in f.markets if m.type_id == "692")
    assert m692.semantics is not None and m692.semantics.period == "set5"
    assert sem.engine_market("tabletennis", m692.semantics)[0].startswith("set5_pts_ah_")

    # 4. Nejednoznačné/neoverené typy musia ostať bez sémantiky (settlement safeguard, vr. 55 Multigóly!)
    m55 = [m for f in soccer for m in f.markets if m.type_id == "55"]
    assert m55 and all(m.semantics is None and m.note == mapping.KNOWN_UNMAPPED["55"] for m in m55)
    assert mapping.classify("28", "55", "Multigóly",
                            [{"TipID": "1", "Name": "1-2"}, {"TipID": "2", "Name": "2-3"}],
                            home="A", away="B") == (None, {}, mapping.KNOWN_UNMAPPED["55"])
    basket = dict(recorded())["events_5.json.gz"]
    assert all(m.semantics is None for f in basket for m in f.markets if m.type_id in ("46", "319"))
    tennis = dict(recorded())["events_2.json.gz"]
    assert all(m.semantics is None for f in tennis for m in f.markets if m.type_id in ("12", "276"))


def test_wave1_pagination_server_capped_and_large_page():
    """Wave 1: bezpečné stránkovanie pri PAGE=200/300 aj keď server vráti menší strop (napr. 100),
    bez predčasného ukončenia a bez falošného mazania pri nekonzistentnom UnpaginatedEventCount."""
    clock = Clock(CAPTURE_AT)
    client = FakeClient(("31",), clock, live=None)
    base_rows = list(client.rows["31"])                 # 20 zápasov
    # Simuluj server, ktorý pri požiadavke Top=200 vráti nanajvýš 7 zápasov (server-imposed cap!)
    orig_events = client.events
    def capped_events(category, games=None, top=100, skip=0):
        data, at = orig_events(category, games, min(top, 7), skip)
        return data, at
    client.events = capped_events

    ad = TiposAdapter(client, cycle_sec=180.0, live_sec=0.0, clock=clock, threads=False, page=200)
    ad.start()
    ad.cycle()
    assert len(ad._items["prematch"]) == len(base_rows)                  # všetkých 20 zápasov cez 3 stránky (7+7+6)
    skips = [c[4] for c in client.calls if c[0] == "events" and c[2] is not None]
    assert skips == [0, 7, 14], skips                                    # posun o len(rows), nie o self.page!
    cov = ad.collect()[0].coverage
    assert cov.complete and cov.pending.get("fixtures", 0) == 0

    # Nekonzistentný UnpaginatedEventCount (zmenený uprostred stránkovania) -> nesmie mazať
    fids_before = set(ad._items["prematch"])
    client.rows["31"] = base_rows[:12]
    call_i = [0]
    def drifting_events(category, games=None, top=100, skip=0):
        data, at = orig_events(category, games, min(top, 7), skip)
        call_i[0] += 1
        data["UnpaginatedEventCount"] = 12 if call_i[0] == 1 else 13     # zmena počtu medzi stránkami
        return data, at
    client.events = drifting_events
    clock.t += 30
    ad.cycle()
    assert set(ad._items["prematch"]) == fids_before                     # nič sa nevymazalo


def test_wave1_srl_exclusion_and_withdrawal():
    """Wave 1: vylúčenie SRL (Simulovaná realita) z objavovania a zberu bez falošných pozitív
    na skutočnú slovinskú hádzanú (`1. SRL`) a korektné stiahnutie skôr uloženého SRL zápasu."""
    from ...ingestion import bridge
    from ...ingestion.contract import is_srl_fixture

    # 1. Skutočná slovinská hádzaná `1. SRL` z categories.json.gz NESMIE byť označená ako SRL
    assert not mapping.is_srl_category("1. SRL")
    assert not mapping.is_srl_event({"Name": "RK Celje - RK Gorenje"},
                                    path=({"Id": 54, "Name": "Hádzaná"}, {"Id": 999, "Name": "Slovinsko"}, {"Id": 1000, "Name": "1. SRL"}))
    # 2. Skutočné SRL zápasy z live_1.json.gz SÚ zachytené a bridge ich vyradí ako `srl_excluded`
    live1 = dict(recorded())["live_1.json.gz"]
    srl_fxs = [f for f in live1 if is_srl_fixture(f)]
    assert {f.id for f in srl_fxs} == {"3004281", "3021279", "3021286"}
    for fx in srl_fxs:
        why, _rows = bridge.describe(fx, CAPTURE_AT)
        assert why == "srl_excluded", why
    # 3. Skutočný e-šport (napr. CS2 / Dota 2 / League of Legends) sa NESMIE vylúčiť
    assert not mapping.is_srl_category("E-športy")
    assert not mapping.is_srl_event({"Name": "NAVI - FaZe"}, path=({"Id": 164, "Name": "E-športy"}, {"Id": 200, "Name": "CS2 Major"}))

    # 4. Adaptér vylúči SRL kategóriu aj SRL zápas v PRE-MATCH a stiahne predtým uložený SRL zápas
    clock = Clock(CAPTURE_AT)
    client = FakeClient(("31",), clock, live=None)
    # Najprv bez vylúčenia uložíme syntetický SRL zápas
    srl_ev = copy.deepcopy(client.rows["31"][0][1])
    srl_ev["Id"] = 9999001
    srl_ev["Name"] = "Team A SRL - Team B SRL"
    srl_path = ({"Id": 31, "Name": "Hokej"}, {"Id": 9990, "Name": "Simulovaná realita liga"})
    client.rows["31"].append((srl_path, srl_ev))
    ad = TiposAdapter(client, cycle_sec=180.0, live_sec=0.0, clock=clock, threads=False, exclude_srl=False)
    ad.start()
    ad.cycle()
    store = OddsStore(clock=clock)
    for b in ad.collect():
        store.apply(b)
    assert "9999001" in ad._items["prematch"]

    # Zapnutie exclude_srl -> pri ďalšom úplnom prechode je SRL zápas stiahnutý (`removed`) a nový nepribudne
    ad.exclude_srl = True
    clock.t += 30
    ad.cycle()
    batches = ad.collect()
    for b in batches:
        store.apply(b)
    assert "9999001" not in ad._items["prematch"]
    assert any("9999001" in b.removed for b in batches)
    assert ad.status()["filtered_srl_events"] >= 1


def test_wave1_shared_contracts_ttl_overlap_refresh_access_stop_proxy_deeplink_review():
    """Wave 1: overenie Wave 0 kontraktov C2 (TTL 300 s), C3 (overlap/boost), C4 (refresh + ACCESS-STOP +
    proxy fail-closed cez runtime.refresh_local), C10 (review evidence), C11 (status) a C13 (deep link)."""
    import tempfile
    from pathlib import Path
    from ...bookmaker_config import ProxySpec
    from ...ingestion.deeplink import resolve_deep_link
    from ...ingestion.freshness import PrematchFreshnessPolicy, UNIFIED_300S_MODE
    from ...ingestion.overlap import OverlapConsumer
    from ...ingestion.refresh import (RefreshRequest, STATUS_REFRESHED, STATUS_SOURCE_UNAVAILABLE,
                                      STATUS_TIMEOUT, STATUS_UNSUPPORTED)
    from ...ingestion.runtime import refresh_local
    from ...ingestion.transport.http import PoliteHTTP

    # C2: Unified 300s TTL policy vs legacy compatibility
    clock = Clock(CAPTURE_AT)
    client = FakeClient(("31", "41"), clock, live=None)
    ad_legacy = TiposAdapter(client, cycle_sec=180.0, live_sec=0.0, clock=clock, threads=False)
    assert ad_legacy.prematch_max_age == 360.0
    ad = TiposAdapter(client, cycle_sec=180.0, live_sec=0.0, clock=clock, threads=False,
                      freshness=PrematchFreshnessPolicy(mode=UNIFIED_300S_MODE))
    assert ad.prematch_max_age == 300.0

    # C3: OverlapConsumer + boost() prioritizuje šport bez hladovania
    ov = OverlapConsumer(clock=clock)
    ad._overlap = ov
    ad.start()
    ad.cycle()
    vb_fid = next(fid for fid, st in ad._prematch_state.items() if st.sport == "41")
    assert ov.apply({
        "schema": "surebet-overlap/1", "version": 1, "generated_at": clock.t, "ttl_sec": 300,
        "producer": "test",
        "books": {"Tipos": {vb_fid: {
            "bookmaker_count": 3, "identity_confidence": 0.99,
            "identity_provenance": "verified_anchor", "compatible_market_families": 6,
            "active_arb_candidate": True,
        }}},
    })
    ordered = ad._ordered_sports(["31", "41"])
    assert ordered[0] == "41" and set(ordered) == {"31", "41"}
    assert ad.status()["capacity"] is not None and ad.status()["capacity"]["total_tasks"] == 2
    ad.boost([vb_fid])
    assert vb_fid in ad._boosted

    # C4: cielený refresh cez GetWebStandardEventExt + zdieľaný RefreshCoordinator
    from ...ingestion.refresh import (RefreshCoordinator, RefreshRequest,
                                      STATUS_REFRESHED, STATUS_SOURCE_UNAVAILABLE,
                                      STATUS_UNSUPPORTED, call_adapter_refresh)
    clock.t += 1  # Nové potvrdenie musí byť odlíšiteľné od predchádzajúceho prechodu.
    assert ad.refresh(HOCKEY_MATCH, deadline_ms=5000, force_fresh=True) is True
    coord = RefreshCoordinator(clock=clock)
    store = OddsStore(clock=clock)
    def _pump_and_get(fid: str):
        for b in ad.collect():
            store.apply(b)
        for v in store.sources("Tipos", clock()):
            for fx in v.fixtures:
                if fx.id == fid:
                    return fx
        return None
    clock.t += 1
    r_ok = coord.execute(
        RefreshRequest(bookmaker="Tipos", fixture_id=HOCKEY_MATCH, force_fresh=True, deadline_ms=5000),
        get_current=lambda: _pump_and_get(HOCKEY_MATCH),
        get_source_state=lambda: ("HEALTHY", True),
        perform_refresh=lambda r: (STATUS_REFRESHED if call_adapter_refresh(ad, r) else STATUS_UNSUPPORTED,
                                   _pump_and_get(r.fixture_id), None),
    )
    assert r_ok.status == STATUS_REFRESHED and r_ok.fixture_confirmed_at is not None, r_ok
    # Expirovaný deadline -> odmietnuté bez zbytočného HTTP volania
    calls_before = len(client.calls)
    assert ad.refresh(HOCKEY_MATCH, deadline_ms=0) is False and len(client.calls) == calls_before
    # Neznámy zápas bez force_fresh -> False (bez LIVE fallbacku)
    assert ad.refresh("999999999") is False

    # C4 + C11: ACCESS-STOP fail-closed – okamžite STATUS_SOURCE_UNAVAILABLE a NULA HTTP volaní!
    with tempfile.TemporaryDirectory() as tmp:
        stop_file = Path(tmp) / "ACCESS-STOP"
        stop_file.write_text("HTTP 302 presmerovanie -> offline.etipos.sk\n", encoding="utf-8")
        called = [0]
        class _NoNetSession:
            headers = {}
            def post(self, *a, **kw):
                called[0] += 1
                raise AssertionError("ACCESS-STOP nesmie poslať žiadny HTTP request!")
        http_stopped = PoliteHTTP(api.BASE, api.HEADERS, name="tipos", session=_NoNetSession(),
                                  clock=clock, rate_wait=lambda k, i: None, redirects=False)
        http_stopped._stop_file = stop_file
        ad_stop = TiposAdapter(api.TiposClient(http_stopped), live_sec=0.0, clock=clock, threads=False)
        st_stop = ad_stop.status()
        assert st_stop["access_stop"] is True and st_stop["stopped"] is True
        assert st_stop["operational_state"] == "ACCESS_STOP"
        assert ad_stop.refresh(HOCKEY_MATCH, deadline_ms=2000, force_fresh=True) is False
        r_stop = coord.execute(
            RefreshRequest(bookmaker="Tipos", fixture_id=HOCKEY_MATCH, reason="test_access_stop", deadline_ms=2000),
            get_current=lambda: None,
            get_source_state=lambda: ("ACCESS_STOP", False),
            perform_refresh=lambda r: (_ for _ in ()).throw(AssertionError("nesmie volať perform_refresh")),
        )
        assert r_stop.status == STATUS_SOURCE_UNAVAILABLE and r_stop.source_state == "ACCESS_STOP"
        ad_stop.cycle()
        ad_stop.fast_cycle()
        assert called[0] == 0, "pri ACCESS-STOP sa vykonal sieťový pokus!"

    # C8 proxy: PREMATCH ide cez nakonfigurovanú proxy vo vlastnom HTTP transporte (nie cez tento fake),
    # adaptér sa NEBLOKUJE ako celok. Fail-closed platí len pre LIVE detail: SignalR WebSocket proxy
    # nepoužije, preto sa hub potlačí a žiadny priamy socket mimo trasy nevznikne. Status hlási skutočnú trasu.
    bad_proxy = ProxySpec(mode="http", host="127.0.0.1", port=9999)
    called_p = [0]
    class _NoNetClient:
        def categories(self):
            called_p[0] += 1
            raise AssertionError("tento fake nemá vlastný transport!")
        def stats(self):
            return {}
    def _rejecting_hub():
        raise AssertionError("pri proxy nesmie vzniknúť SignalR spojenie!")
    ad_proxy = TiposAdapter(_NoNetClient(), live_sec=5.0, clock=clock, threads=False,
                            hub=_rejecting_hub, proxy=bad_proxy)
    st_px = ad_proxy.status()
    assert ad_proxy.hub is None, "proxy zapnutá -> SignalR hub je potlačený (žiadne obídenie trasy)"
    assert st_px["blocked"] is None and st_px["operational_state"] != "BLOCKED"
    assert st_px["proxy"]["mode"] == "http", st_px["proxy"]
    assert st_px["live_detail_disabled"] == "proxy_transport_unsupported"
    # Bez proxy ostáva hub zapnutý a marker čistý.
    ad_plain = TiposAdapter(_NoNetClient(), live_sec=5.0, clock=clock, threads=False,
                            hub=lambda: None)
    assert ad_plain.hub is not None and ad_plain.status()["live_detail_disabled"] is None
    # ResolvedProxy (registrácia proxies.json) potlačí hub rovnako ako centrálny ProxySpec.
    from ...ingestion.transport.proxy import ResolvedProxy
    reg_proxy = ResolvedProxy(bookmaker="tipos", enabled=True, protocol="http",
                              host="127.0.0.1", port=3128, source="proxies.json")
    ad_reg = TiposAdapter(_NoNetClient(), live_sec=5.0, clock=clock, threads=False,
                          hub=_rejecting_hub, proxy=reg_proxy)
    st_reg = ad_reg.status()
    assert ad_reg.hub is None and st_reg["live_detail_disabled"] == "proxy_transport_unsupported"
    # Status nesmie hlásiť direct, keď ide trasa cez proxy – effective_route z ResolvedProxy.
    assert st_reg["proxy"]["effective_route"] == "proxy" and st_reg["proxy"]["host"] is None
    assert st_reg["proxy"]["enabled"] is True
    # SignalR connect s proxy-naloženým HTTP pruhom odmietne ešte pred negotiate (defense-in-depth).
    class _ProxiedHTTP:
        _proxy = reg_proxy
        def get(self, *a, **kw):
            raise AssertionError("proxy lane nesmie spustiť SignalR negotiate!")
    try:
        signalr.connect(_ProxiedHTTP(), lambda url, timeout: None)
        raise AssertionError("connect s proxy pruhom musí zlyhať fail-closed")
    except signalr.HubError as e:
        assert "proxy_transport_unsupported" in str(e)
    # Bez proxy pruhu sa guard nepustí (produkčný direct PREMATCH/LIVE je bez zmeny).
    class _DirectHTTP:
        _proxy = ResolvedProxy(bookmaker="tipos")
        def get(self, *a, **kw):
            raise api.ApiError("stop-after-guard")
    try:
        signalr.connect(_DirectHTTP(), lambda url, timeout: None)
        raise AssertionError("direct lane má prejsť cez guard až k negotiate")
    except api.ApiError as e:
        assert str(e) == "stop-after-guard"

    # C10: zoskupená review evidence (nie 1 položka na zápas, ohraničené vzorky)
    ev_items = ad.market_review_evidence(max_groups=20)
    assert ev_items and len(ev_items) <= 20
    assert all(it["category"] == "market_classification" and it["occurrences"] >= 1 for it in ev_items)
    assert len({it["dedup_key"] for it in ev_items}) == len(ev_items)

    # C13: deep-link kontrakt + URL validácia
    from dataclasses import replace as _dc_replace
    from ...ingestion.deeplink import validate_bookmaker_url
    caps = ad.deep_link_capabilities()
    assert caps.event_link is True and caps.market_link is False and caps.prefill_betslip is False
    fx_h = dict(recorded())[f"event_{HOCKEY_MATCH}.json.gz"][0]
    mk_h = fx_h.markets[0]
    sel_h = mk_h.selections[0]
    link = mapping.resolve_event_link(fx_h, mk_h, sel_h, verified=True)
    assert link.event_url == f"https://tipkurz.etipos.sk/zapas/{HOCKEY_MATCH}"
    assert link.market_url is None and link.betslip_url is None
    assert link.native_event_id == HOCKEY_MATCH and link.native_market_id == mk_h.id and link.native_selection_id == sel_h.id
    bad_dom = resolve_deep_link(_dc_replace(fx_h, url="https://evil.example/zapas/1"), "Tipos", capabilities=caps)
    assert bad_dom.event_url is None and any("disallowed_domain" in l for l in bad_dom.limitations)
    bad_cred = resolve_deep_link(_dc_replace(fx_h, url="https://user:pass@tipkurz.etipos.sk/zapas/1"), "Tipos", capabilities=caps)
    assert bad_cred.event_url is None and any("credentials_in_url" in l for l in bad_cred.limitations)
    assert validate_bookmaker_url("https://tipkurz.etipos.sk/zapas/1?token=secret", caps.allowed_domains)[0] is False
    assert mapping.event_url("not-a-number") is None
def test_wave1_compression_readiness_and_game_info_dropped():
    """Wave 1: Accept-Encoding hlavička pripravená na kompresiu, Game.Info odstránené z dekodéra bez straty trhov
    a prísne OfferItemState (číselný kurz pri stave 4/uzavretý nesmie byť dostupný)."""
    assert "gzip" in api.HEADERS["Accept-Encoding"]
    assert 13 not in api._SCHEMA["Game"]                                 # Game.Info odstránené
    rec = _load("events_28")["response"]
    dec, pb_bytes = api.decode_with_size(rec, "Events")
    assert pb_bytes > 0
    games = [g for _p, ev in api.walk(dec["EventTree"]) for grp in ev.get("GameGroups") or ()
             for g in grp.get("Games") or ()]
    assert games and all("Info" not in g for g in games)
    fxs = [mapping.prematch("28", p, ev, confirmed_at=CAPTURE_AT, max_age=300.0, observed_at=CAPTURE_AT)
           for p, ev in api.walk(dec["EventTree"])]
    assert sum(len(f.markets) for f in fxs) == 4941
    # State=4 (uzavretý) s číselným kurzom 2.10 nesmie byť v ponuke (`offered`); bridge ho vyradí
    closed_sel = mapping.selection({"TipID": 1, "Name": "1", "Rate": 2.10, "State": 4}, role="home")
    assert closed_sel.status == "closed" and closed_sel.price == 2.10
    susp_sel = mapping.selection({"TipID": 2, "Name": "2", "Rate": 1.85, "State": 1}, role="away")
    assert susp_sel.status == "suspended" and susp_sel.price == 1.85


def test_fuzz_tipos_parser_and_pb_regressions():
    import base64
    from ...ingestion.contract import ContractError, bad_markets, fixture_problems

    # 1. Invalid odds: Inf, 10**400, and 1.0004 (rounds to 1.0!) must never crash or emit price <= 1.0 / Inf
    for bad_rate in (float("inf"), float("-inf"), float("nan"), 10**400, 1.0004, 1.0, 0, -2.0, True):
        sel = mapping.selection({"TipID": "t1", "Name": "1", "Rate": bad_rate, "State": 2}, role=None)
        assert sel.price is None, (bad_rate, sel.price)

    # 2. Protobuf wire-type mismatch & overlong varint must raise ApiError cleanly (never AttributeError downstream)
    bad_wire = base64.b64encode(b"\x08\x2a").decode("ascii")  # field 1 (EventTree message) with varint wire=0
    try:
        api.decode({"ReturnValue": bad_wire}, "Events")
        assert False, "expected ApiError on wire-type mismatch"
    except api.ApiError:
        pass
    overlong_varint = base64.b64encode(b"\x08" + b"\x80" * 20 + b"\x01").decode("ascii")
    try:
        api.decode({"ReturnValue": overlong_varint}, "Events")
        assert False, "expected ApiError on overlong varint"
    except api.ApiError:
        pass
    # walk / available / game_ids must survive malformed non-dict trees
    assert list(api.walk({"Categories": [123, {"Base": "bad", "Categories": 456}]})) == []
    assert api.available({"AvailableGames": [None, {"Id": "bad"}, {"Id": True}, {"Id": 19}]}) == {19}

    # 3. Missing/empty fixture Id raises ContractError
    path = ({"Id": "28", "Name": "Futbal"},)
    for bad_ev in ({"Name": "A - B"}, {"Id": None, "Name": "A - B"}, {"Id": "", "Name": "A - B"}):
        try:
            mapping.prematch("28", path, bad_ev, confirmed_at=CAPTURE_AT, max_age=300.0, observed_at=CAPTURE_AT)
            assert False, f"expected ContractError for {bad_ev}"
        except ContractError:
            pass

    # 4. Huge euro handicap (>4300 digits), negative/inf totals, reversed interval ("5-2"), dup/empty IDs, Date=True/10**400
    huge_num = "9" * 4500
    huge_line = "9" * 400 + ".5"
    ev = {
        "Id": 2968621, "Name": "Slovan - Trnava", "Date": {"Value": 10**400}, "DetailCount": 1.5,
        "GameGroups": [
            None,
            {"ID": 1, "Name": "Main", "Games": [
                None,
                {"ID": "22", "Name": f"Handicap {huge_num}:1", "Details": [{"ID": 1, "OddsList": [
                    {"TipID": "1", "Name": f"Tím 1 ({huge_num}:1)", "Rate": 2.0, "State": 2},
                    {"TipID": "2", "Name": f"X ({huge_num}:1)", "Rate": 3.0, "State": 2},
                    {"TipID": "3", "Name": f"Tím 2 ({huge_num}:1)", "Rate": 3.5, "State": 2},
                ]}]},
                {"ID": "25", "Name": "Celkový počet gólov", "Details": [
                    {"ID": 2, "OddsList": [
                        {"TipID": "1", "Name": "Pod (-2.5)", "Rate": 1.9, "State": 2},
                        {"TipID": "2", "Name": "Nad (-2.5)", "Rate": 1.9, "State": 2},
                    ]},
                    {"ID": 3, "OddsList": [
                        {"TipID": "1", "Name": f"Pod ({huge_line})", "Rate": 1.9, "State": 2},
                        {"TipID": "2", "Name": f"Nad ({huge_line})", "Rate": 1.9, "State": 2},
                    ]},
                ]},
                {"ID": "32", "Name": "Rozpätie gólov", "Details": [{"ID": 4, "OddsList": [
                    {"TipID": "1", "Name": "5-2", "Rate": 2.5, "State": 2},
                ]}]},
                {"ID": "44", "Name": "1x2 a celkový počet gólov", "Details": [{"ID": 5, "OddsList": [
                    {"TipID": "1", "Name": "Tím 1 a nad (-1.5)", "Rate": 2.5, "State": 2},
                ]}]},
                {"ID": "19d1", "Name": "Zápas", "Details": [
                    {"ID": ["unhashable"], "OddsList": []},
                    {"ID": "", "OddsList": []},
                    {"ID": 6, "OddsList": [
                        {"TipID": "", "Name": "1", "Rate": 2.0, "State": 2},
                        {"TipID": "dup", "Name": "X", "Rate": 3.0, "State": 2},
                        {"TipID": "dup", "Name": "2", "Rate": 3.5, "State": 2},
                    ]},
                ]},
            ]},
        ],
    }
    fx = mapping.prematch("28", path, ev, confirmed_at=CAPTURE_AT, max_age=300.0, observed_at=CAPTURE_AT)
    assert fixture_problems(fx) == [], fixture_problems(fx)
    assert bad_markets(fx) == {}, bad_markets(fx)
    assert fx.start is None and fx.declared_markets is None
    assert all(m.semantics is None for m in fx.markets)
    # Date.Value = True must NOT become 0.001
    fx_bool = mapping.prematch("28", path, {"Id": 1, "Name": "A - B", "Date": {"Value": True}},
                               confirmed_at=CAPTURE_AT, max_age=300.0, observed_at=CAPTURE_AT)
    assert fx_bool.start is None


def test_wave2b_oddeven_and_corners():
    """Wave 2B: Tipos odd_even (naprieč športmi bez hokej 103 a bez basketbal 2H/Q4) + futbalové rohy
    (209/211/212/213/214/215/216/217/219/220/221/222/223/321/519/520) – polarita, znamienko AH,
    .5/.0/.25/.75 čiary, izolácia rohov od gólov a completed=='unverified' v settlement_tiers."""
    from ... import arbitrage as arb
    from ...ingestion import semantics as ing_sem
    from ...settlement_tiers import _proof, settlement_tiers

    def _sem_dict(s: Semantics) -> dict:
        return {k: getattr(s, k) for k in Semantics.__dataclass_fields__}

    def _full_leg(bk: str, tid: str, mname: str, sname: str, out: str, s: Semantics) -> dict:
        return {
            "bookmaker": bk, "source": "prematch", "family": bk, "type_id": tid,
            "fixture": f"f_{bk}", "market_id": f"m_{bk}", "selection_id": f"s_{bk}_{out}",
            "event_name": "Domáci - Hostia", "market_name": mname, "selection_name": sname,
            "outcome": out, "semantics": _sem_dict(s),
        }

    recs = dict(recorded())

    # 1. ODD_EVEN na reálnych záznamoch naprieč športmi + prísna polarita (Nepár == odd, Pár == even)
    oe_checks = [
        ("events_28.json.gz", "28", "soccer", "33", "oddeven"),
        ("events_28.json.gz", "28", "soccer", "34", "home_oddeven"),
        ("events_28.json.gz", "28", "soccer", "35", "away_oddeven"),
        ("events_28.json.gz", "28", "soccer", "73", "1h_oddeven"),
        ("events_28.json.gz", "28", "soccer", "93", "2h_oddeven"),
        ("events_28.json.gz", "28", "soccer", "216", "corners_oddeven"),
        ("events_28.json.gz", "28", "soccer", "223", "1h_corners_oddeven"),
        ("events_31.json.gz", "31", "icehockey", "33", "rt_oddeven"),
        ("events_31.json.gz", "31", "icehockey", "116", "p1_oddeven"),
        ("events_5.json.gz", "5", "basketball", "73", "1h_pts_oddeven"),
        ("events_5.json.gz", "5", "basketball", "193", "q1_pts_oddeven"),
        ("live_1.json.gz", "5", "basketball", "33", "rt_pts_oddeven"),
        ("events_54.json.gz", "54", "handball", "33", "rt_oddeven"),
        ("events_54.json.gz", "54", "handball", "73", "1h_oddeven"),
        ("events_54.json.gz", "54", "handball", "93", "2h_oddeven"),
        ("events_2.json.gz", "2", "tennis", "174", "games_oddeven"),
        ("hub_stream.json.gz", "2", "tennis", "347", "set1_games_oddeven"),
        ("events_41.json.gz", "41", "volleyball", "33", "pts_oddeven"),
        ("events_41.json.gz", "41", "volleyball", "267", "set1_pts_oddeven"),
        ("events_43.json.gz", "43", "tabletennis", "278", "set1_pts_oddeven"),
    ]
    for fname, sid, sp, tid, want_key in oe_checks:
        ms = [m for fx in recs[fname] if fx.sport_raw == sid for m in fx.markets if m.type_id == tid]
        assert ms and all(m.semantics is not None for m in ms), (fname, sid, tid)
        keys = {ing_sem.engine_market(sp, m.semantics)[0] for m in ms}
        assert want_key in keys and None not in keys, (fname, sid, tid, keys)
        for m in ms:
            assert {s.name: s.role for s in m.selections} == {"Nepár": "odd", "Pár": "even"}, (tid, m.selections)
        m0 = next(m for m in ms if ing_sem.engine_market(sp, m.semantics)[0] == want_key)
        l_a = _full_leg("Tipos", tid, m0.name, "Nepár", "odd", m0.semantics)
        l_b = _full_leg("FortunaSK", "x", m0.name, "Párny", "even", m0.semantics)
        assert _proof(sp, l_a) is None and settlement_tiers(sp, want_key, [l_a, l_b])["completed"] == "unverified"

    # 2. Negatívne OT-ambiguity strážne kontroly: hokej OT+SO 103, basketbal 2H 93, basketbal Q4 193
    hk103 = [m for fx in recs["events_31.json.gz"] for m in fx.markets if m.type_id == "103"]
    assert hk103 and all(m.semantics is None and m.note == mapping.KNOWN_UNMAPPED["103"] for m in hk103)
    bb93 = [m for fx in recs["events_5.json.gz"] for m in fx.markets if m.type_id == "93"]
    assert bb93 and all(m.semantics is None and m.note == mapping.SPORT_UNMAPPED[("5", "93")] for m in bb93)
    q4_sem, q4_roles, q4_note = mapping.classify(
        "5", "193", "4. štvrtina - Nepár/Pár (počet bodov)",
        [{"TipID": "1", "Name": "Nepár"}, {"TipID": "2", "Name": "Pár"}], "A", "B",
    )
    assert q4_sem is None and q4_roles == {} and "predĺženia" in (q4_note or "")

    # 3. Futbalové rohy: všetkých 14 ne-OE rohových typov v events_28.json.gz + .5/.0/.25/.75 čiary + znamienko AH
    soc = recs["events_28.json.gz"]
    corner_checks = [
        ("209", "corners_eh_0.0"), ("211", "corners_ah_-1.5"), ("212", "corners_totals_8.5"),
        ("213", "corners_range"), ("214", "home_corners_range"), ("215", "away_corners_range"),
        ("217", "1h_corners_eh_0.0"), ("219", "1h_corners_totals_4.5"),
        ("220", "home_1h_corners_range"), ("221", "away_1h_corners_range"),
        ("222", "1h_corners_range"), ("321", "1h_corners_ah_-0.5"),
        ("519", "home_corners_totals_4.5"), ("520", "away_corners_totals_3.5"),
    ]
    for tid, sample_key in corner_checks:
        ms = [m for fx in soc for m in fx.markets if m.type_id == tid]
        assert ms and all(m.semantics is not None for m in ms), (tid, len(ms))
        keys = {ing_sem.engine_market("soccer", m.semantics)[0] for m in ms}
        assert sample_key in keys and None not in keys, (tid, keys)
        m0 = next(m for m in ms if ing_sem.engine_market("soccer", m.semantics)[0] == sample_key)
        s0, s1 = m0.selections[0], m0.selections[1]
        l_a = _full_leg("Tipos", tid, m0.name, s0.name, s0.role, m0.semantics)
        l_b = _full_leg("FortunaSK", "x", m0.name, s1.name, s1.role, m0.semantics)
        assert _proof("soccer", l_a) is None and settlement_tiers("soccer", sample_key, [l_a, l_b])["completed"] == "unverified"

    # Kontrola znamienka AH rohov: Bosna vs Rumunsko 209 '1'=1.48 == 211 Tím 1 (-0.5)=1.48 (domáci -0.5)
    bosna = next(fx for fx in soc if fx.home == "Bosna a Hercegovina")
    m211_m05 = next(m for m in bosna.markets if m.type_id == "211" and m.semantics and m.semantics.line == -0.5)
    assert {s.role: s.price for s in m211_m05.selections} == {"home": 1.48, "away": 2.34}

    # .5 / .0 / .25 / .75 čiary pre 212 (totals) a 211 (AH) + odmietnutie nezrkadlovej čiary a cudzieho športu
    for line_str, want_t, want_h in (
        ("9.5", "corners_totals_9.5", "corners_ah_-9.5"),
        ("9.0", "corners_totals_9.0", "corners_ah_-9.0"),
        ("9.25", "corners_totals_9.25", "corners_ah_-9.25"),
        ("9.75", "corners_totals_9.75", "corners_ah_-9.75"),
    ):
        st, _, _ = mapping.classify("28", "212", "Počet rohov",
                                    [{"TipID": "1", "Name": f"Pod ({line_str})"}, {"TipID": "2", "Name": f"Nad ({line_str})"}],
                                    "A", "B")
        sh, _, _ = mapping.classify("28", "211", "Rohy - Handicap",
                                    [{"TipID": "1", "Name": f"Tím 1 (-{line_str})"}, {"TipID": "2", "Name": f"Tím 2 (+{line_str})"}],
                                    "A", "B")
        assert ing_sem.engine_market("soccer", st) == (want_t, None)
        assert ing_sem.engine_market("soccer", sh) == (want_h, None)
    assert mapping.classify("31", "212", "Počet rohov",
                            [{"TipID": "1", "Name": "Pod (9.5)"}, {"TipID": "2", "Name": "Nad (9.5)"}],
                            "A", "B")[0] is None
    assert mapping.classify("28", "211", "Rohy - Handicap",
                            [{"TipID": "1", "Name": "Tím 1 (-1.5)"}, {"TipID": "2", "Name": "Tím 2 (-1.5)"}],
                            "A", "B")[0] is None
    # Karty a 5/10/15-min okná rohov musia ostať bez sémantiky
    for bad_tid in ("443", "445", "2465", "529", "604", "605", "1344", "1345", "210", "2434"):
        assert all(m.semantics is None for fxs in recs.values() for fx in fxs for m in fx.markets if m.type_id == bad_tid), bad_tid

    # 4. Arbitrážna izolácia (rohy vs góly -> []) + pozitívny arb pre rohy a odd_even
    ev_mix = arb.Event(
        id="e_mix", sport="soccer", league="L", home="A", away="B", start=CAPTURE_AT + 3600,
        markets={
            "corners_totals_9.5": {"over": [arb.Quote("Tipos", 2.5)]},
            "totals_9.5": {"under": [arb.Quote("FortunaSK", 2.5)]},
            "corners_ah_-1.5": {"home": [arb.Quote("Tipos", 2.5)]},
            "ah_-1.5": {"away": [arb.Quote("FortunaSK", 2.5)]},
            "corners_oddeven": {"odd": [arb.Quote("Tipos", 2.5)]},
            "oddeven": {"even": [arb.Quote("FortunaSK", 2.5)]},
        },
    )
    assert arb.find_surebets([ev_mix]) == []
    ev_ok = arb.Event(
        id="e_ok", sport="soccer", league="L", home="A", away="B", start=CAPTURE_AT + 3600,
        markets={
            "corners_totals_9.5": {"over": [arb.Quote("Tipos", 2.15)], "under": [arb.Quote("FortunaSK", 2.15)]},
            "corners_ah_-1.5": {"home": [arb.Quote("Tipos", 2.15)], "away": [arb.Quote("FortunaSK", 2.15)]},
            "oddeven": {"odd": [arb.Quote("Tipos", 2.15)], "even": [arb.Quote("FortunaSK", 2.15)]},
        },
    )
    assert {sb.market for sb in arb.find_surebets([ev_ok])} == {"corners_totals_9.5", "corners_ah_-1.5", "oddeven"}


def test_race_delayed_full_pass_keeps_newer_fast_header_and_prices():
    """Deterministické poradie bariér, žiadne vlákna ani reálny čas: plný prechod začatý v 110 je v letu,
    keď rýchla vrstva (start 112, príjem 113) prinesie novšiu hlavičku, cenu a trh, ktorý plná odpoveď
    nemá; plný prechod sa dokončí až v 120. Novšia rýchla vrstva sa nesmie vrátiť späť – hlavička (názov,
    štart, refs) aj jej trhy si držia vlastný čas a cenu, plný prechod doplní len chýbajúci trh vlastným
    časom príjmu a jeho start (110) sa stane hranicou autority pre ďalšie rýchle vrstvy."""
    from ...ingestion.contract import market_confirmed_at

    clock = Clock(100.0)
    client = FakeClient(("28",), clock, live=None)
    ad = adapter_for(client, clock, live_sec=0, fast_cycle_sec=0)
    store = OddsStore(clock=clock)
    fid = "2999001"
    path = ({"Id": "28", "Name": "Futbal"}, {"Id": "1", "Name": "Liga"}, {"Id": "77", "Name": "Test"})
    base_ms = 1794920764000

    def event_row(name, start_ms, statistics_id, markets):
        details = [{"ID": int(mid), "State": 2, "OddsList": [
            {"TipID": str(tip), "Name": label, "Rate": rate, "State": state}
            for tip, label, rate, state in odds]} for mid, odds in markets]
        return {"Id": int(fid), "Name": name, "Date": {"Value": start_ms},
                "StatisticsExternalId": statistics_id, "DetailCount": len(details),
                "GameGroups": [{"ID": 1, "Name": "Hlavné", "Games": [
                    {"ID": "19", "Name": "1X2", "State": 2, "Details": details}]}]}

    def put(row, at, *, started, authoritative, transport):
        with ad._lock:
            ad._put_prematch(fid, "28", path, row, at, req_started=started,
                             authoritative=authoritative, transport=transport)
        batch, result = _pump(ad, store)["prematch"]
        assert result.status == APPLIED
        return batch

    def current():
        item = ad._items["prematch"][fid]
        return item, item.make()

    # 1. Kotva: starší úplný prechod s inou hlavičkou aj trhom 102.
    put(event_row("Starý domáci - Starý hostia", base_ms + 3_600_000, 111111,
                  [(101, [("1", "Domáci", 2.55, 2), ("2", "Hostia", 1.60, 2)]),
                   (102, [("1", "Domáci", 1.90, 2), ("2", "Hostia", 2.00, 2)])]),
        101.0, started=100.0, authoritative=True, transport="rest:events")
    # 2. Rýchla vrstva dobehne prvá: novšia hlavička, novšia cena trhu 101 a trh 103, ktorý plná odpoveď nemá.
    fast = event_row("Domáci - Hostia", base_ms, 222222,
                     [(101, [("1", "Domáci", 3.50, 2), ("2", "Hostia", 1.30, 2)]),
                      (103, [("1", "Domáci", 1.50, 2), ("2", "Hostia", 2.40, 2)])])
    fast_fx, = put(fast, 113.0, started=112.0, authoritative=False,
                   transport="rest:events_fast").fixtures
    _, mid = current()
    assert fast_fx.id == fid and mid.extra["partial_overview"] is True
    assert mid.name == "Domáci - Hostia" and mid.refs == {"sportradar": "222222"}
    assert {m.id: m.confirmed_at for m in mid.markets} == {"101": 113.0, "102": 101.0, "103": 113.0}
    # 3. Plný prechod sa dokončí v 120 so staršou hlavičkou aj staršou cenou trhu 101 (2.55).
    delayed = event_row("Starý domáci - Starý hostia", base_ms + 3_600_000, 111111,
                        [(101, [("1", "Domáci", 2.55, 2), ("2", "Hostia", 1.60, 2)]),
                         (102, [("1", "Domáci", 1.95, 2), ("2", "Hostia", 2.00, 2)])])
    put(delayed, 120.0, started=110.0, authoritative=True, transport="rest:events")
    item, fx = current()
    # Hlavička zostáva z novšej rýchlej vrstvy: názov, štart (+3600 s v plnej odpovedi) ani refs sa nevrátia.
    assert fx.name == "Domáci - Hostia" and fx.start == base_ms / 1000
    assert fx.refs == {"sportradar": "222222"} and fx.extra["statistics_id"] == 222222
    assert fx.confirmed_at == 120.0 and fx.complete is True and "partial_overview" not in fx.extra
    # Novšia rýchla cena a trh mimo plnej odpovede prežijú; plný prechod doplní trh 102 vlastným časom príjmu.
    markets = {m.id: m for m in fx.markets}
    assert set(markets) == {"101", "102", "103"}
    assert [s.price for s in markets["101"].selections] == [3.50, 1.30] and markets["101"].confirmed_at == 113.0
    assert [s.price for s in markets["103"].selections] == [1.50, 2.40] and markets["103"].confirmed_at == 113.0
    assert [s.price for s in markets["102"].selections] == [1.95, 2.00] and markets["102"].confirmed_at == 120.0
    # Žiadny trh nededí čas hlavičky: proveniencia je vlastný čas trhu, aj pre čitateľa v store.
    assert {mid: market_confirmed_at(fx, m, strict=True) for mid, m in markets.items()} == {
        "101": (113.0, "market"), "102": (120.0, "market"), "103": (113.0, "market")}
    assert dict(item.markets) == {"101": 113.0, "102": 120.0, "103": 113.0}
    assert next(f for f in store.changes("Tipos", "prematch").fixtures if f.id == fid) == fx
    # 4. Hranicou autority je start plného prechodu (110), hoci hlavička zostala z rýchlej vrstvy:
    #    rýchla vrstva začatá pred ním sa zahodí vrátane trhu, ktorý stav nemá (neskorší príjem ju neoživí).
    ignored = ad._scheduler_stats["stale_responses_ignored"]
    stale = event_row("Ešte starší - Starší", base_ms + 60_000, 333333,
                      [(104, [("1", "Domáci", 9.99, 2), ("2", "Hostia", 1.01, 2)])])
    with ad._lock:
        ad._put_prematch(fid, "28", path, stale, 130.0, req_started=109.0,
                         authoritative=False, transport="rest:events_fast")
    assert ad._scheduler_stats["stale_responses_ignored"] == ignored + 1
    assert ad._items["prematch"][fid] is item                              # stav sa nezmenil


def test_selection_observation_evidence():
    """Selection.extra['confirmed_at'] = observed_at surovej odpovede (len PREMATCH, len OPEN s platným kurzom);
    stamp sa musí zhodovať so strict potvrdením trhu, inak publikácia odmietne fail-closed."""
    from ...ingestion.contract import market_confirmed_at
    path = ({"Id": "28", "Name": "Futbal"}, {"Id": "1", "Name": "Liga"})
    event = {
        "Id": 2968621, "Name": "Slovan - Trnava", "Date": {"Value": 1794920764000},
        "GameGroups": [{"ID": 1, "Name": "Main", "Games": [
            {"ID": "22", "Name": "1X2", "State": 2, "Details": [{"ID": 1, "State": 2, "OddsList": [
                {"TipID": "1", "Name": "Slovan", "Rate": 2.0, "State": 2},
                {"TipID": "2", "Name": "Remíza", "Rate": 3.0, "State": 3},
                {"TipID": "3", "Name": "Trnava", "Rate": 0, "State": 2},
            ]}]},
        ]}],
    }
    fx = mapping.prematch("28", path, event, confirmed_at=1000.0, max_age=300.0, observed_at=1000.0)
    sels = {s.id: s for s in fx.markets[0].selections}
    assert sels["1"].extra["confirmed_at"] == 1000.0      # OPEN + platný kurz
    assert "confirmed_at" not in sels["2"].extra           # State 3 = pozastavený
    assert "confirmed_at" not in sels["3"].extra           # Rate 0 = mimo ponuky (price None)
    cat, _prov = market_confirmed_at(fx, fx.markets[0], strict=True)
    assert cat == 1000.0 and sels["1"].extra["confirmed_at"] == cat
    # Partial (complete=False) nesie čas vlastnej odpovede, nie obálky.
    part = mapping.prematch("28", path, event, confirmed_at=2000.0, max_age=300.0, observed_at=2000.0,
                            complete=False, market_confirmed_at=2000.0)
    psels = {s.id: s for s in part.markets[0].selections}
    assert psels["1"].extra["confirmed_at"] == 2000.0
    pcat, _prov = market_confirmed_at(part, part.markets[0], strict=True)
    assert pcat == 2000.0 and psels["1"].extra["confirmed_at"] == pcat
    # LIVE bez stampu.
    live_fx = mapping.live("28", {"ID": 2968621, "Name": "Slovan - Trnava", "State": 2,
                                  "GameGroups": event["GameGroups"]},
                           confirmed_at=3000.0, max_age=60.0, observed_at=3000.0)
    assert all("confirmed_at" not in s.extra for m in live_fx.markets for s in m.selections)
    # Compat: selection() bez explicitného času nedáva dôkaz.
    assert "confirmed_at" not in mapping.selection({"TipID": "1", "Name": "A", "Rate": 2.0, "State": 2}, None).extra


# --- PREMATCH výkop: `Date.Value` [ms] -> unix s (UTC) -------------------------------------------
# Očakávania sa počítajú z UTC epochy, nikdy z lokálneho času procesu; procesné pásmo sa nemení.
MISSING = object()
PATH_28 = ({"Id": "28", "Name": "Futbal"},)
# Hranice EÚ letného času 2027 (posledná nedeľa marca/októbra, 01:00 UTC) ako pevné offsety:
# zima +01:00, leto +02:00. Fixný offset drží test nezávislý od tzdata hostiteľa.
SPRING_UTC = datetime(2027, 3, 28, 1, 0, tzinfo=timezone.utc)
FALL_UTC = datetime(2027, 10, 31, 1, 0, tzinfo=timezone.utc)


def _ms(dt: datetime) -> int:
    """UTC datetime -> milisekundy (jediný zdroj očakávaní; nikdy lokálny čas)."""
    return round(dt.timestamp() * 1000)


def _start(value=MISSING, *, date=MISSING, complete: bool = True):
    """`mapping.prematch()` na minimálnom zápase; vráti iba `fixture.start`."""
    event = {"Id": 1, "Name": "A - B"}
    if date is not MISSING:
        event["Date"] = date
    elif value is not MISSING:
        event["Date"] = {"Value": value}
    fx = mapping.prematch("28", PATH_28, event, confirmed_at=CAPTURE_AT, max_age=300.0,
                          observed_at=CAPTURE_AT, complete=complete)
    return fx.start


def _utc_whole(dt: datetime) -> float:
    return float(int(dt.timestamp()))


def test_prematch_start_scales_ms_exactly():
    """`Date.Value` [ms] -> `start` [unix s] je presné delenie 1000 pre celé sekundy a je to UTC epoch."""
    instants = [
        datetime(2026, 11, 17, 19, 30, tzinfo=timezone.utc),          # uložené zachytenie
        SPRING_UTC, SPRING_UTC.replace(minute=30), FALL_UTC, FALL_UTC.replace(minute=30),
        datetime(2027, 1, 1, 0, 0, tzinfo=timezone.utc),
        datetime(2027, 12, 31, 23, 59, 59, tzinfo=timezone.utc),      # max. v okne zberu
    ]
    for dt in instants:
        ms = _ms(dt)
        start = _start(ms)
        assert start == ms / 1000, (dt.isoformat(), ms, start)
        assert start == _utc_whole(dt), (dt.isoformat(), start, _utc_whole(dt))
        assert round(start * 1000) == ms, (ms, start)
        # Celé sekundy: spätný prevod na milisekundy nesmie stratiť ani jeden dielik.
        assert int(start) == ms // 1000, (ms, start)


def test_prematch_start_offset_and_order_relations():
    """Metamorfná relácia: posun vstupu o k sekúnd posunie `start` presne o k a poradie zostane ostré."""
    base = datetime(2027, 3, 28, 0, 0, tzinfo=timezone.utc)
    base_ms = _ms(base)
    base_start = _start(base_ms)
    # Posuny prechádzajú zimný aj letný režim (01:00 UTC) aj jesenný prechod (2027-10-31 01:00 UTC).
    for off_s in (0, 1, 3599, 3600, 3601, 7200, -1, -3600, 86400, 7 * 86400, 30 * 86400, 31 * 86400):
        got = _start(base_ms + off_s * 1000)
        assert got - base_start == float(off_s), (off_s, got, base_start)
        assert got == base_start + off_s, (off_s, got)
    series = sorted({base_ms + k * 1000 for k in (-7200, -3600, -1, 0, 1, 3600, 7200)})
    starts = [_start(ms) for ms in series]
    assert all(a < b for a, b in zip(starts, starts[1:])), starts


def test_prematch_start_is_absolute_epoch_across_eu_dst():
    """`start` je absolútna UTC epocha: na hraniciach EÚ času 2027 ho lokálne pásmo nemení.

    Procesné pásmo sa neprepína (`time.tzset` by bol globálny stav procesu). Stena sa overuje fixnými
    offsetmi (+01:00 zima / +02:00 leto), takže test nepotrebuje tzdata hostiteľa a nie je prázdny.
    """
    instants = [SPRING_UTC.replace(minute=30), SPRING_UTC,
                FALL_UTC.replace(minute=30), FALL_UTC,
                datetime(2026, 11, 17, 19, 30, tzinfo=timezone.utc)]
    for dt in instants:
        ms = _ms(dt)
        assert _start(ms) == dt.timestamp(), (dt.isoformat(), _start(ms), dt.timestamp())
        assert _start(ms) == ms / 1000, (dt.isoformat(), ms, _start(ms))
    # Obe strany hranice: zima +01:00 vs leto +02:00, rozdiel výkopov presne 3600 s.
    winter = SPRING_UTC.replace(hour=0, minute=30)                 # 01:30 stena, ešte +01:00
    summer = SPRING_UTC.replace(minute=30)                         # 03:30 stena, už +02:00
    assert winter.astimezone(timezone(timedelta(hours=1))).strftime("%H:%M") == "01:30"
    assert summer.astimezone(timezone(timedelta(hours=2))).strftime("%H:%M") == "03:30"
    assert _start(_ms(summer)) - _start(_ms(winter)) == 3600.0
    assert _start(_ms(winter)) == winter.timestamp() == _ms(winter) / 1000


def test_prematch_start_fall_back_wall_clock_collision():
    """Jesenný prechod: dve epochy so zhodným lokálnym časom 02:30 zostávajú 3600 s od seba."""
    first = FALL_UTC.replace(hour=0, minute=30)          # 00:30 UTC = 02:30 CEST (+02:00)
    second = FALL_UTC.replace(minute=30)                 # 01:30 UTC = 02:30 CET  (+01:00)
    assert first.astimezone(timezone(timedelta(hours=2))).strftime("%H:%M") == "02:30"
    assert second.astimezone(timezone(timedelta(hours=1))).strftime("%H:%M") == "02:30"
    a, b = _start(_ms(first)), _start(_ms(second))
    assert a == first.timestamp() and b == second.timestamp(), (a, b)
    assert b - a == 3600.0, (a, b)


def test_prematch_start_spring_forward_naive_wall_time_not_accepted():
    """Jarný prechod: neexistujúca stena 02:30 sa nesmie doplniť a ISO reťazec bez pásma je None."""
    before = SPRING_UTC.replace(hour=0, minute=30)       # 00:30 UTC = 01:30 CET (+01:00)
    after = SPRING_UTC.replace(minute=30)                # 01:30 UTC = 03:30 CEST (+02:00)
    assert before.astimezone(timezone(timedelta(hours=1))).strftime("%H:%M") == "01:30"
    assert after.astimezone(timezone(timedelta(hours=2))).strftime("%H:%M") == "03:30"
    assert _start(_ms(before)) == before.timestamp()
    assert _start(_ms(after)) == after.timestamp()
    assert _start(_ms(after)) - _start(_ms(before)) == 3600.0
    # Stena 02:30 medzi nimi neexistuje; bez pásma ju parser nesmie prijať ani dopočítať.
    for naive in ("2027-03-28 02:30", "2027-03-28T02:30:00", "2027-10-31T02:30:00"):
        assert _start(naive) is None, naive
        assert _start({"Value": naive}) is None, naive


def test_prematch_start_rejects_non_ms_payloads():
    """`start` vzniká iba z celočíselných ms: reťazec, float, bool a zložené hodnoty sú fail-closed None."""
    good = _ms(SPRING_UTC)
    assert _start(good) == good / 1000
    bad = (None, True, False, 0.0, 1.0, float(good), f"{good}", f"{good}.0", b"1794943800000",
           bytearray(b"1794943800000"), [], [good], {}, {"Value": good}, str(good / 1000), object())
    for value in bad:
        try:
            start = _start(value)
        except Exception as exc:                                # noqa: BLE001 – zlyhanie musí byť None, nie pád
            raise AssertionError(f"{value!r} vyhodilo {type(exc).__name__}") from exc
        assert start is None, (value, start)
    # Kontrola: tie isté čísla ako int sú prijaté (rozdiel je iba v type, nie v hodnote).
    # Epocha (0) a pred-epochové ms sa netvrdia: `_safe_ms_to_sec` nemá doloženú rozsahovú
    # poistku, takže ich prijatie by zamrzlo nešpecifikované správanie namiesto kontraktu.
    for value in (good, 1794920764980):
        assert _start(value) == value / 1000, value


def test_prematch_start_date_payload_shapes():
    """Iný tvar `Date` než {"Value": int} nikdy nezaloží `start` (žiadny odhad, žiadne 0)."""
    good = _ms(FALL_UTC)
    for date in (MISSING, None, [], (), {}, {"Value": None}, {"Value": ""}, {"Value": []},
                 {"Value": {"Value": good}}, good, str(good), {"value": good},
                 {"Value": True}, {"Value": "0"}):          # `good` = holé číslo miesto objektu Date
        try:
            start = _start(date=date)
        except Exception as exc:                                # noqa: BLE001
            raise AssertionError(f"Date={date!r} vyhodilo {type(exc).__name__}") from exc
        assert start is None, (date, start)
    assert _start(date={"Value": good}) == good / 1000
    assert _start(date={"Value": good, "Nested": {"Value": 1}}) == good / 1000


def test_prematch_start_subsecond_and_overflow():
    """Podsekundové ms ostávajú presné na milisekundu; nepredstaviteľne veľké číslo sa odmietne bez výnimky."""
    ms = _ms(datetime(2026, 11, 17, 13, 6, 5, tzinfo=timezone.utc)) - 20   # 13:06:04.980
    start = _start(ms)
    assert start is not None and round(start * 1000) == ms, (ms, start)
    assert abs(start - ms / 1000) <= 1e-9, (ms, start)
    for value in (10 ** 400, -(10 ** 400), 10 ** 400 + 999):
        assert _start(value) is None, value
    # `complete=False` (rýchla vrstva) nesie ten istý čas ako úplný záznam.
    for dt in (SPRING_UTC.replace(minute=30), FALL_UTC.replace(minute=30)):
        assert _start(_ms(dt), complete=False) == _start(_ms(dt), complete=True) == dt.timestamp()


def test_prematch_start_recorded_captures_and_decode_parity():
    """Nahraté záznamy (155 zápasov): ms -> s presne, zhodné pre `decode` aj `decode_raw_events` cestu."""
    files = sorted(FIX.glob("events_*.json.gz"))
    assert files, "chýbajú záznamy fixtures/events_*.json.gz"
    checked = 0
    seen: set[int] = set()
    for path in files:
        with gzip.open(path) as fh:
            response = json.loads(fh.read())["response"]
        full = [event for _p, event in api.walk((api.decode(response, "Events") or {}).get("EventTree"))]
        raw = [api.decode_event_bytes(blob) for _p, blob in
               api.walk_raw((api.decode_raw_events(response, "Events") or {}).get("EventTree"))]
        assert len(full) == len(raw), (path.name, len(full), len(raw))
        for event, raw_event in zip(full, raw):
            assert event.get("Date") == raw_event.get("Date"), (path.name, event.get("Id"))
            value = (event.get("Date") or {}).get("Value")
            assert type(value) is int and value > 0, (path.name, event.get("Id"), value)
            start = _start(value)
            assert start == value / 1000, (path.name, event.get("Id"), value, start)
            utc = datetime.fromtimestamp(value // 1000, tz=timezone.utc).timestamp()
            assert start == utc + (value % 1000) / 1000, (path.name, event.get("Id"), value, start)
            seen.add(value)
            checked += 1
    assert checked == 155, checked          # fixtures/README.md: 155 zápasov v zoznamoch
    assert len(seen) > 50, len(seen)        # rôzne časy štartu, nie jedna konštanta pre všetko


def test_prematch_kickoff_utc_equivalence_with_nike():
    """Ten istý reálny výkop = rovnaký unix čas v Niké (`expiration` s offsetom) aj Tipos (`Date.Value` ms)."""
    from ..nike import mapping as nike_mapping
    instants = [datetime(2026, 11, 17, 19, 30, tzinfo=timezone.utc), SPRING_UTC, SPRING_UTC.replace(minute=30),
                FALL_UTC, FALL_UTC.replace(minute=30), datetime(2027, 1, 1, 0, 0, tzinfo=timezone.utc),
                datetime(2026, 11, 24, 18, 45, tzinfo=timezone.utc)]        # kotva oracle z Niké sady
    for dt in instants:
        want, ms = dt.timestamp(), _ms(dt)
        assert _start(ms) == want, (dt.isoformat(), ms, _start(ms), want)
        # Niké posiela stenu s offsetom +01:00 / +02:00 / holé UTC (`Z`).
        for offset in (3600, 7200, 0):
            text = dt.astimezone(timezone(timedelta(seconds=offset))).isoformat(timespec="seconds")
            assert nike_mapping._start(text) == _start(ms) == want, (text, ms, nike_mapping._start(text))
    # Bez offsetu Niké výkop neuzná; Tipos drží ten istý okamih ako celé ms.
    assert nike_mapping._start("2027-03-28T02:30:00") is None
    assert _start(_ms(SPRING_UTC.replace(minute=30))) == SPRING_UTC.replace(minute=30).timestamp()


def run() -> None:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
    print(f"{INFO.bookmaker} adaptér: OK – {len(tests)} testov")

if __name__ == "__main__":
    run()
