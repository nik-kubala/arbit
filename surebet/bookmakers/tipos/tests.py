"""Testy adaptéra Tipos – offline nad zaznamenanými odpoveďami vo `fixtures/`.

Spúšťa ich `python -m surebet.tests` (registry nájde tests.py aj tests_*.py) a samostatne
`python -m surebet.bookmakers.tipos.tests`. Štýl repozitára: obyčajné `assert`, žiadna sieť, žiadne
tajné údaje, injektovaný čas. Povinná matica je v skille: references/testing.md.

Priebežný prúd zmien (test_update_stream_replay zo šablóny) adaptér nemá: každá PRE-MATCH stránka aj LIVE
odpoveď je úplný stav, nie rozdiel (COVERAGE.md). Postupnosť troch LIVE odpovedí overuje
test_snapshot_delta_removal_resync.
"""
from __future__ import annotations

import copy
import functools
import gzip
import json
import threading
import time
from dataclasses import replace
from pathlib import Path

from ...ingestion import bridge, testkit
from ...ingestion.contract import (CLOSED, HANDICAP, OPEN, OVERTIME, REGULATION, SUSPENDED, TOTALS, WINNER,
                                   Fixture, Health)
from ...ingestion.store import APPLIED, OddsStore
from . import INFO, api, mapping
from .adapter import LIVE_GAP, TiposAdapter

FIX = Path(__file__).parent / "fixtures"
CAPTURE_AT = 1794920764.98      # categories.json.gz (2026-11-17); každý záznam nesie vlastný čas prijatia "t"
CAPTURE_MAX_AGE = 3600.0
LISTS = ("events_28", "events_31", "events_2", "events_5", "events_41", "events_43", "events_54", "events_42")
LIVES = ("live_1", "live_2", "live_3")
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


def recorded() -> list[tuple[str, list[Fixture]]]:
    """[(názov záznamu, [contract.Fixture])] pre KAŽDÝ záznam so zápasmi a trhmi – bez siete a hodín.
    Číta to `python -m surebet.ingestion evidence tipos` (tabuľky do COVERAGE.md). Sondy `probes` (Top 1 bez
    GameIds) adaptér používa len na zistenie typov trhov, nie ako zápasy – preto tu nie sú."""
    rows: list[tuple[str, list[Fixture]]] = []
    for name in LISTS + (f"event_{HOCKEY_MATCH}",):
        t = _load(name)["t"]
        tree = decoded(name)
        tree = tree["Event"]["EventTree"] if name.startswith("event_") else tree["EventTree"]
        rows.append((f"{name}.json.gz", [
            mapping.prematch(str(path[0]["Id"]), path, event, confirmed_at=t, max_age=CAPTURE_MAX_AGE, observed_at=t,
                             transport="rest:event" if name.startswith("event_") else "rest:events")
            for path, event in api.walk(tree)]))
    for name in LIVES:
        rec = load(name)
        rows.append((f"{name}.json.gz", [
            mapping.live(str(sport["ID"]), event, confirmed_at=rec["t"], max_age=CAPTURE_MAX_AGE, observed_at=rec["t"])
            for sport in rec["response"]["ReturnValue"] for event in sport["Events"]]))
    return rows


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

    def event(self, event_id):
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
    "live_1": (64, 166, 370), "live_2": (63, 169, 378), "live_3": (63, 169, 378),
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
NOT_IN_RECORDINGS: set[tuple[str, str]] = set()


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
        assert replace(m.semantics, line=None) == rule.semantics, (key, m.semantics)
        assert all(s.role for s in m.selections), (key, m.name)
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
        (cls("6", "2. set - Víťaz", [{"TipID": "a", "Name": "1"}, {"TipID": "b", "Name": "2"}], sport="2"),
         "názov typu trhu nesedí s pravidlom"),                                             # typ 6 = každý set
        (cls("27", "Iný tím celkový počet gólov", tot["OddsList"], sport="28"), "názov typu trhu nesedí s pravidlom"),
        (cls("27", f"{home} celkový počet gólov", tot["OddsList"], sport="28", teams=(home, home)),
         "tímy zápasu sa nedajú rozlíšiť"),
        (cls("21", "Stávka bez remízy", [{"TipID": "a", "Name": "1"}, {"TipID": "b", "Name": "2"}]),
         mapping.KNOWN_UNMAPPED["21"]),                                                     # hokej: bez pravidla
        (cls("22", "Handicap 0:1", reg, sport="28"), mapping.UNVERIFIED),
        (cls("19", "Zápas", reg, sport="42"), mapping.UNVERIFIED),                         # nezmapovaný šport
    ]
    for (sem, roles, note), why in bad:
        assert sem is None and roles == {} and note == why, (sem, note, why)
    # futbalové góly tímu: názov typu = presné meno tímu, strana podľa typu 27/28
    soccer = dict(recorded())["events_28.json.gz"]
    team = next(m for f in soccer for m in f.markets if m.type_id == "28" and m.semantics)
    assert team.semantics.side == "away"


# ------------------------------------------------------------------------------------------ adaptér

def _pump(adapter, store) -> dict:
    return {b.source: (b, store.apply(b)) for b in adapter.collect()}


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
    assert [c[4] for c in pages] == [0, 7, 14, 0, 7, 14] and pages[3][2] == known + 1, pages
    assert len(adapter.collect()) == 1                                       # LIVE vypnuté = jedna dávka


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
    try:
        adapter.cycle()
    except api.ApiError:
        pass
    pre, live = adapter.collect()
    hockey_markets = sum(e["DetailCount"] for _p, e in client.rows["31"])
    assert pre.coverage.declared == {"sports": 2, "fixtures": 182, "markets": hockey_markets}, pre.coverage
    assert pre.coverage.pending == {"sports": 1} and pre.coverage.complete is False
    assert not pre.health.usable                                            # prvý prechod nedobehol
    client.events = orig
    adapter.cycle()
    pre, live = adapter.collect()
    volley_markets = sum(e["DetailCount"] for _p, e in client.rows["41"])
    assert pre.coverage.declared == {"sports": 2, "fixtures": 182 + 20, "markets": hockey_markets + volley_markets}
    assert pre.coverage.pending == {"sports": 0} and pre.coverage.complete and pre.coverage.gaps == ()
    live_events = [e for s in client.live_sports for e in s["Events"]]
    assert live.coverage.declared == {"sports": 11, "fixtures": len(live_events),
                                      "markets": sum(e["DetailsCount"] for e in live_events)}
    assert live.coverage.gaps == (LIVE_GAP,) and live.coverage.complete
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


def test_client_protocol_and_http_post():
    """TiposClient cez PoliteHTTP.post: token zo session, `Verify` hlavička pre LIVE, obnova vypršanej session,
    Result 0 = chyba, 403 = blokované bez ďalšieho requestu."""
    from ...ingestion.transport.http import PoliteHTTP

    class Resp:
        def __init__(self, status, body=None):
            self.status_code, self.body, self.headers = status, body, {}

        def json(self):
            return self.body

    class Session:
        def __init__(self, script):
            self.headers, self.script, self.calls = {}, list(script), []

        def post(self, url, json=None, headers=None, timeout=None, stream=False):
            self.calls.append((url.removeprefix(api.BASE), json, headers))
            return self.script.pop(0)

    def client(script):
        s = Session(script)
        http = PoliteHTTP(api.BASE, api.HEADERS, name="tipos", session=s, clock=Clock(1.0),
                          rate_wait=lambda k, i: None)
        return api.TiposClient(http), s

    cats = _load("categories")["response"]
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
    c, s = client([Resp(200, {"Result": 1, "Token": "t"}), Resp(200, {"Result": 0, "ReturnValue": None})])
    try:
        c.categories()
        raise AssertionError("Result 0 musí byť chyba")
    except api.ApiError as e:
        assert not e.blocked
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


def test_equivalence_with_legacy_source():
    """Starší zdroj tej istej stávkovky (`providers/tipos.py`, zberač tipos.mjs) nad tými istými záznamami: nová
    cesta dá rovnaké kurzy pre každý trh, ktorý starý zdroj poznal (a nič z neho nestratí)."""
    from ...providers import tipos as legacy

    compared = keys = 0
    for name in LISTS + (f"event_{HOCKEY_MATCH}",):
        rec = load(name)
        url = api.BASE + rec["path"]
        old = legacy.parse([{"url": url, "data": legacy.compact(url, rec["response"]), "ts": rec["t"],
                             "body": legacy.safe_body(rec["body"]) or json.dumps({"EventID": rec["body"].get("EventID")})}])
        fixtures = dict(recorded())[f"{name}.json.gz"]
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


def test_build_from_config():
    """Adaptér zo `surebet.config` bez siete; TIPOS_LIVE_SEC=0 vypne LIVE (INFO.live aj druhý HTTP klient)."""
    from ... import config
    from .adapter import build

    saved = config.TIPOS_CYCLE_SEC, config.TIPOS_MIN_INTERVAL, config.TIPOS_LIVE_SEC
    try:
        config.TIPOS_CYCLE_SEC, config.TIPOS_MIN_INTERVAL, config.TIPOS_LIVE_SEC = 240, 2.0, 5
        a = build()
        assert (a.cycle_sec, a.live_sec, a.info.live, a.prematch_max_age, a.live_max_age) == (240, 5, True, 480, 20)
        assert a.client.http.min_interval == 2.0 and a.client.live_http.lane == "live"
        assert a.collect()[0].health.state == "stopped" and not a.ready()
        config.TIPOS_LIVE_SEC = 0
        a = build()
        assert a.info.live is False and a.client.live_http is a.client.http
    finally:
        config.TIPOS_CYCLE_SEC, config.TIPOS_MIN_INTERVAL, config.TIPOS_LIVE_SEC = saved
    assert INFO.replaces == ("ext:tipos",) and INFO.live and INFO.prematch


def run() -> None:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
    print(f"{INFO.bookmaker} adaptér: OK – {len(tests)} testov")


if __name__ == "__main__":
    run()
