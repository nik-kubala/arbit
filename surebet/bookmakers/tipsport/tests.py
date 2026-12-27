"""Testy adaptéra Tipsport SK – offline nad zaznamenanými odpoveďami vo `surebet/tipsport_feed/fixtures`.

Spúšťa ich `python -m surebet.tests` (registry nájde tests.py aj tests_*.py) a samostatne
`python -m surebet.bookmakers.tipsport.tests`. Štýl repozitára: obyčajné `assert`, žiadna sieť,
žiadne tajné údaje, injektovaný čas.

Vstupy prechádzajú tou istou cestou ako za behu: protokol 2 správy rozšírenia -> `FeedReceiver` (hub)
-> `hub_source.HubSource` -> kontrakt -> `OddsStore` -> `bridge` -> arbitráž. Kde test potrebuje stav,
ktorý sa zo záznamu nedá vyrobiť (zmazaný zápas, ticho receivera), použije `_Hub`, ktorý vracia rovnaké
JSON tvary ako `FeedReceiver`.
"""
from __future__ import annotations

import json
import time
from datetime import datetime

from ... import config
from ...ingestion import bridge, coverage as coverage_module, registry, testkit
from ...ingestion.contract import SUSPENDED, Fixture
from ...ingestion.semantics import engine_market
from ...ingestion.store import OddsStore
from ...models import Event, Quote
from ...providers.tipsport_sk_live import parse_snapshot
from ...tipsport_feed.feed import TipsportFeed
from ...tipsport_feed.hub import FeedReceiver
from ...tipsport_feed.prematch import PrematchFeed
from ...tipsport_feed.source import RECORDED_DIR, RecordedTipsportSource, replay
from . import INFO, mapping
from .adapter import TipsportAdapter, build
from .hub_source import LIVE, PREMATCH, HubExport, HubSource

CAPTURE_AT = 1793867710.64981      # čas prvého REST snapshotu (fixtures/snapshot_times.json)
CAPTURE_END = 1793867744.024682    # čas poslednej zaznamenanej LE/LMEG udalosti
SPAN = CAPTURE_END - CAPTURE_AT    # dĺžka záznamu; čerstvý beh ho posunie tak, aby skončil pred `now`
PREMATCH_TAB_PATH = "/kurzy/zapas/hadzana-viborg-esbjerg/8424987"
SPORTS = frozenset(mapping.SPORTS.values())
OFFERS = tuple(sorted((RECORDED_DIR / "prematch" / "offers").glob("*.json")))


class _Clock:
    def __init__(self, now: float = CAPTURE_AT):
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def set(self, value: float) -> None:
        self.now = float(value)


class _Ext:
    """Správy protokolu 2 tak, ako ich posiela rozšírenie; `seq` rastie v generácii karty."""

    def __init__(self) -> None:
        self.seq = 0

    def msg(self, kind: str, at: float, **fields) -> dict:
        self.seq += 1
        return {"seq": self.seq, "type": kind, "at": at, **fields}

    def batch(self, messages: list, *, tab: int = 7, generation: int = 1, path: str = "/live",
              mode: str = "live", instance: str = "test") -> dict:
        return {"protocol": 2, "client": {"instance": instance, "version": "test"},
                "source": {"tab_id": tab, "generation": generation, "path": path, "mode": mode},
                "messages": messages}


class _Hub:
    """Rozhranie `FeedReceiver` (snapshot_json/prematch_json/catalog_json) pre riadené stavy."""

    def __init__(self, live: dict | None = None, prematch: dict | None = None, catalog: dict | None = None):
        self.live = live or {"status": "DISCONNECTED", "usable": False, "reasons": ["nedodané dáta"],
                             "confirmed_at": None, "matches": []}
        self.prematch = prematch or {"status": "WAITING_SNAPSHOT", "usable": False,
                                     "reasons": ["no prematch odds observed"], "matches": []}
        self.catalog = catalog or {"captured_at": None, "nodes": [], "edges": []}

    def snapshot_json(self) -> dict:
        return self.live

    def prematch_json(self, tab_id: int | None = None) -> dict:
        return self.prematch

    def catalog_json(self) -> dict:
        return self.catalog


def _body(name: str) -> dict:
    return json.loads((RECORDED_DIR / name).read_text(encoding="utf-8"))


def _frame(message) -> str:
    return f"42/{message.namespace}," + json.dumps(
        [message.event, {"version": message.payload.get("version"), "patch": message.payload.get("patch")}])


def _feed_live(rx: FeedReceiver, ext: _Ext, clock: _Clock, base: float, *, skip=None) -> None:
    """Pripojenie, REST snímky a zaznamenané LE/LMEG udalosti s časmi posunutými na `base`.

    Celý záznam ide v jednej dávke protokolu 2 (rovnako ako keď rozšírenie doženie frontu): medzi
    dávkami by `_expire` videl hodinový skok záznamu a kartu by označil za odpojenú.
    """
    source = RecordedTipsportSource(RECORDED_DIR)
    bundle = source.snapshots()
    first = bundle.entities_received_at

    def at(value: float) -> float:
        return base + (value - first)

    opening = [ext.msg("attached", at(first), tab_id=7, path="/live"),
               ext.msg("ws_open", at(first), socket="s1"),
               ext.msg("ws_handshake", at(first), socket="s1", ping_interval=25000, ping_timeout=20000),
               ext.msg("ws_ns", at(first), socket="s1", namespace="LEIsk"),
               ext.msg("ws_ns", at(first), socket="s1", namespace="LMEGIsk")]
    rest = [ext.msg("rest", at(bundle.entities_received_at), endpoint="entities", status=200, body=bundle.entities),
            ext.msg("rest", at(bundle.odds_received_at), endpoint="odds", status=200, body=bundle.odds)]
    if bundle.catalog is not None:
        rest.append(ext.msg("rest", at(bundle.odds_received_at), endpoint="catalog", status=200,
                            body=bundle.catalog))
    events = []
    for message in source.messages():
        if skip is not None and skip(message):
            continue
        events.append(ext.msg("ws_event", at(message.received_at), socket="s1", frame=_frame(message)))
    clock.set(at(CAPTURE_END))
    rx.accept(ext.batch(opening + rest + events))
    rx.wait_idle()


def _feed_prematch(rx: FeedReceiver, ext: _Ext, clock: _Clock, *, offers: bool = True) -> None:
    """Katalóg, detail vybraného zápasu, ponuky a TOP – cez ten istý protokol ako rozšírenie."""
    bodies = [("sports", "prematch/sports_tree_snapshot.json", "/rest/offer/v6/sports?withLive=true"),
              ("detail", "prematch/match_detail_8424987.json", "/rest/offer/v3/matches/8424987")]
    if offers:
        bodies += [("offer", f"prematch/offers/{path.name}", "/rest/offer/v2/offer?limit=75") for path in OFFERS]
        bodies.append(("top", "prematch/top_matches_context.json", "/rest/offer/v1/matches/top"))
    messages = [ext.msg("attached", clock(), tab_id=2, path=PREMATCH_TAB_PATH)]
    for index, (endpoint, name, request) in enumerate(bodies):
        messages.append(ext.msg("rest", clock() + 0.01 * index, endpoint=endpoint, status=200,
                                request_path=request, started_at=clock(), body=_body(name)))
    rx.accept(ext.batch(messages, tab=2, path=PREMATCH_TAB_PATH, mode="prematch"))
    rx.wait_idle()


def _live_receiver(clock: _Clock, *, skip=None, ext: _Ext | None = None) -> FeedReceiver:
    rx = FeedReceiver(clock=clock)
    rx.start()
    _feed_live(rx, ext or _Ext(), clock, clock(), skip=skip)
    return rx


def _fresh(now: float) -> _Clock:
    """Hodiny posunú záznam tak, aby posledný rámec prišiel sekundu pred `now` (nie do budúcnosti)."""
    return _Clock(now - SPAN - 1.0)


def _full_receiver(clock: _Clock) -> FeedReceiver:
    rx = FeedReceiver(clock=clock)
    rx.start()
    ext = _Ext()
    _feed_live(rx, ext, clock, clock())
    _feed_prematch(rx, ext, clock)
    return rx


def _capture_receiver(clock: _Clock) -> FeedReceiver:
    """Relácia 11:12–11:14 z `live_capture_2026-11-05.jsonl` – hotové správy protokolu 2."""
    rx = FeedReceiver(clock=clock)
    rx.start()
    messages = [json.loads(line) for line in
                (RECORDED_DIR / "live_capture_2026-11-05.jsonl").read_text(encoding="utf-8").splitlines() if line]
    clock.set(max(float(message.get("at") or 0) for message in messages))
    rx.accept({"protocol": 2, "client": {"instance": "capture", "version": "0.1.0"},
               "source": {"tab_id": 53244010, "generation": 1, "path": "/live", "mode": "live"},
               "messages": messages})
    rx.wait_idle()
    return rx


def recorded() -> list[tuple[str, list[Fixture]]]:
    """[(názov záznamu, [Fixture])] pre každý záznam so zápasmi a trhmi – bez siete a hodín.

    Každý riadok ide tou istou cestou ako za behu (protokol 2 -> hub -> `HubSource`); čas snímky je čas
    záznamu, nie `time.time()`. Jeden riadok = jeden súbor záznamu, aby počty v COVERAGE.md patrili
    konkrétnej odpovedi (predzápasové snímky sa v hube miešajú, pozri INTEGRATION.md).
    """
    rows: list[tuple[str, list[Fixture]]] = []
    clock = _Clock(CAPTURE_AT)
    rx = _live_receiver(clock)
    try:
        rows.append(("live/entities_snapshot + odds_snapshot + updates_tezt.jsonl",
                     list(next(batch for batch in HubSource(rx, clock).collect()
                               if batch.source == LIVE).fixtures)))
    finally:
        rx.stop()
    clock = _Clock(CAPTURE_AT)
    rx = _capture_receiver(clock)
    try:
        rows.append(("live/live_capture_2026-11-05.jsonl",
                     list(next(batch for batch in HubSource(rx, clock).collect()
                               if batch.source == LIVE).fixtures)))
    finally:
        rx.stop()
    for name, endpoint in [("prematch/match_detail_8424987.json", "detail"),
                           ("prematch/top_matches_context.json", "top")] + [
                               (f"prematch/offers/{path.name}", "offer") for path in OFFERS]:
        fixtures = _prematch_fixtures(name, endpoint)
        if fixtures:
            rows.append((name, fixtures))
    return rows


def _prematch_fixtures(name: str, endpoint: str) -> list[Fixture]:
    """Jedna predzápasová odpoveď v izolácii -> fixtures (rovnaký `PrematchFeed` a mapovanie ako v hube)."""
    body, request = _body(name), {"detail": "/rest/offer/v3/matches/8424987",
                                  "offer": "/rest/offer/v2/offer?limit=75",
                                  "top": "/rest/offer/v1/matches/top"}[endpoint]
    at = CAPTURE_AT + 1.0
    feed = PrematchFeed()
    feed.ingest(endpoint, body, at, request)
    catalog = PrematchFeed()
    catalog.ingest("sports", _body("prematch/sports_tree_snapshot.json"), at, "/rest/offer/v6/sports")
    hub = _Hub(prematch=feed.snapshot_json(at), catalog=catalog.catalog_json())
    return [fixture for batch in HubSource(hub, _Clock(at)).collect() if batch.source == PREMATCH
            for fixture in batch.fixtures]


# ------------------------------------------------------------------ počítanie zo surových záznamov

def _raw_live() -> dict:
    """Počty priamo z JSON snímky: zápasy, trhy (eventId), bunky, neponúknuté bunky."""
    entities = _body("entities_snapshot.json")["patches"][0]["value"]
    odds = _body("odds_snapshot.json")["patches"][0]["value"]
    markets, cells, suspended = set(), 0, 0
    for group in odds["matchEventGroups"]:
        for event_group in group["eventGroups"]:
            for cell in event_group["cells"]:
                info = cell.get("info")
                if not info:
                    continue
                markets.add((group["matchId"], info["eventId"]))
                cells += 1
                suspended += info["bettingEnabled"] is not True
    return {"fixtures": len(entities["matches"]), "markets": len(markets),
            "selections": cells, "suspended": suspended}


def _raw_detail(name: str) -> dict:
    match = _body(name)["match"]
    markets, cells = set(), 0
    for table in match["eventTables"]:
        for box in table.get("boxes") or ():
            for cell in box.get("cells") or ():
                if isinstance(cell.get("odd"), (int, float)):
                    markets.add(cell["eventId"])
                    cells += 1
    return {"fixtures": 1, "markets": len(markets), "selections": cells,
            "declared": match.get("countEventTables")}


def _absent(opp) -> bool:
    """Potvrdená prázdna bunka ponuky (null alebo nulová výplň) – nie je príležitosť."""
    return opp is None or (isinstance(opp, dict) and opp.get("id") == 0 and opp.get("eventId") == 0
                           and opp.get("label") == "" and opp.get("odd") == 1
                           and opp.get("bettingEnabled") is False)


def _raw_offer(name: str) -> dict:
    body = _body(name)
    matches, markets, cells, declared = set(), set(), 0, set()
    for supersport in body["offerSuperSports"]:
        for tab in supersport["tabs"]:
            for annual in tab["offerCompetitionAnnuals"]:
                for match in annual["matches"]:
                    matches.add(match["id"])
                    declared.add(match.get("countEventTables"))
                    for row in match.get("oppRows") or ():
                        for opp in row.get("oppsTab") or ():
                            if _absent(opp):
                                continue
                            markets.add((match["id"], opp.get("eventId")))
                            cells += 1
    return {"fixtures": len(matches), "markets": len(markets), "selections": cells,
            "declared": {value for value in declared if value is not None}}


def _mapped(fixtures) -> dict:
    return {"fixtures": len(fixtures),
            "markets": sum(len(fixture.markets) for fixture in fixtures),
            "selections": sum(len(market.selections) for fixture in fixtures for market in fixture.markets),
            "priced": sum(1 for fixture in fixtures for market in fixture.markets
                          for selection in market.selections if selection.price is not None)}


# ------------------------------------------------------------------ mapovanie

def test_recorded_is_valid_and_keeps_everything():
    """Kontrakt platí a nič sa nestratilo: počty zápasov/trhov/výberov = počty v surových záznamoch."""
    rows = recorded()
    assert not testkit.recorded_problems(rows), testkit.recorded_problems(rows)[:10]
    # Zmrazený výstup aadd8eda vrátane nemenných záznamov prijímača.
    assert testkit.recorded_digest(INFO.bookmaker, rows) == (
        "76f2aaaa81f2e6b2c53b59d450f67bd60d667aa27d6fe44c977147857f63f415")
    by_label = {label: fixtures for label, fixtures in rows}
    assert len(rows) == 1 + 1 + 1 + 1 + len(OFFERS), [label for label, _ in rows]
    raw = _raw_live()
    replay_report = replay(RecordedTipsportSource(RECORDED_DIR))
    final = replay_report.snapshot
    added = sum(1 for change in replay_report.changes if change.kind == "added")
    removed = sum(1 for change in replay_report.changes if change.kind == "removed")
    # Nezávislá aritmetika nad surovou snímkou: bunky v snímke + pridané - odobraté udalosti.
    assert raw["fixtures"] == 113 and len(final.matches) == 111, (raw, len(final.matches))
    assert sum(len(market.selections) for match in final.matches.values() for market in match.markets) == (
        raw["selections"] + added - removed), (raw, added, removed)
    # Mapovanie nezahadzuje nič z toho, čo adaptér exportuje (zápasy pred začiatkom sú filter, nie strata).
    exported = [match for match in final.matches.values() if match.not_started is False]
    live = by_label["live/entities_snapshot + odds_snapshot + updates_tezt.jsonl"]
    mapped = _mapped(live)
    assert mapped["fixtures"] == len(exported) == 68, (mapped, len(exported))
    assert sum(1 for match in final.matches.values() if match.not_started is not False) == 43
    assert mapped["markets"] == sum(len(match.markets) for match in exported)
    assert mapped["selections"] == sum(len(market.selections) for match in exported for market in match.markets)
    assert not final.orphan_markets, "záznam nemá mať kurzy bez zápasu; inak by sa stratili ticho"
    detail_label = "prematch/match_detail_8424987.json"
    counted = _raw_detail(detail_label)
    detail = _mapped(by_label[detail_label])
    assert (detail["fixtures"], detail["markets"], detail["selections"]) == (
        counted["fixtures"], counted["markets"], counted["selections"]), (detail, counted)
    assert by_label[detail_label][0].complete is True            # detail = úplný zoznam trhov zápasu
    assert by_label[detail_label][0].declared_markets is None    # detail odpoveď počet trhov neuvádza
    for path in OFFERS:
        label = f"prematch/offers/{path.name}"
        counted, mapped = _raw_offer(label), _mapped(by_label[label])
        assert (mapped["fixtures"], mapped["markets"], mapped["selections"]) == (
            counted["fixtures"], counted["markets"], counted["selections"]), (label, mapped, counted)
        assert {fixture.declared_markets for fixture in by_label[label]} <= counted["declared"] | {None}
        assert all(fixture.complete is False for fixture in by_label[label]), "ponuka je prehľad"
    top_label = "prematch/top_matches_context.json"
    top = by_label[top_label]
    assert len(top) == len(_body(top_label)["matches"])
    assert all(fixture.complete is False for fixture in top), "TOP je prehľad, nie úplný zoznam trhov"
    # Hub mieša predzápasové snímky podľa (zápas, eventId): novšia ponuka prepíše starší detail toho
    # istého trhu. Nie je to strata mapovania – v merged stave je proste menej buniek než v detaile.
    clock = _Clock(CAPTURE_AT)
    rx = _full_receiver(clock)
    try:
        merged = next(m for m in rx.prematch_json()["matches"] if m["match_id"] == 8424987)
    finally:
        rx.stop()
    replaced = next(market for market in merged["markets"] if market["event_id"] == 2295367314)
    assert replaced["event_group_id"] == "WINNER_WHOLE_MATCH" and len(replaced["selections"]) == 2, replaced


def test_sports_come_from_catalogue():
    """Každý šport z katalógu stávkovky je buď v mapping.SPORTS, alebo vedome nezmapovaný."""
    seen = set()

    def walk(node: dict) -> None:
        if node.get("type") == "SUPERSPORT":
            seen.add(node["id"])
        for child in node.get("children") or ():
            walk(child)

    walk(_body("prematch/sports_tree_snapshot.json")["data"])
    assert len(seen) == 25, sorted(seen)
    assert not seen & set(mapping.UNMAPPED_SPORTS) & set(mapping.SPORTS), "šport je aj mapovaný aj nie"
    missing = sorted(seen - set(mapping.SPORTS) - set(mapping.UNMAPPED_SPORTS))
    assert not missing, f"nový šport v katalógu bez rozhodnutia: {missing}"
    live = {match["superSportId"] for match in _body("entities_snapshot.json")["patches"][0]["value"]["matches"]}
    assert not live - set(mapping.SPORTS) - set(mapping.UNMAPPED_SPORTS), live
    assert set(mapping.SPORTS) <= {16, 23, 43, 7, 47, 40, 20, 188} and set(mapping.SPORTS) == {
        16, 23, 43, 7, 47, 40, 20, 188}


def test_semantics_rules():
    """Pre každé pravidlo: skutočný trh zo záznamu -> očakávaný význam a roly; pozmenený -> bez významu."""

    def classified(sport_name, code, name, labels, **kw):
        return mapping.classify(sport_name, code, name, labels, **kw)

    for sport_name in ("soccer", "icehockey", "basketball", "handball"):
        assert classified(sport_name, "WINNER_3W_2W_2W_3U", None, ["1", "0", "2"])[0] == mapping.Semantics(
            "winner", 3, "match", "regulation"), sport_name
        assert classified(sport_name, "WINNER_3W_2W_2W_3U", None, ["10", "12", "02"])[0] == mapping.Semantics(
            "double_chance", 3, "match", "regulation"), sport_name
    # WINNER_HALFTIME nesie oba polčasy: obdobie je v `label`, nie v kóde trhu.
    for sport_name in ("soccer", "basketball", "handball"):
        assert classified(sport_name, "WINNER_HALFTIME", None, ["1", "0", "2"],
                          segment="1.pol")[0] == mapping.Semantics("winner", 3, "half1", "regulation"), sport_name
        assert classified(sport_name, "WINNER_HALFTIME", None, ["1", "0", "2"],
                          segment="2.pol")[0] == mapping.Semantics("winner", 3, "half2", "regulation"), sport_name
    # Bez segmentu alebo s neplatným segmentom sa trh neklasifikuje (fail-closed, nie tichý 1. polčas).
    assert classified("soccer", "WINNER_HALFTIME", None, ["1", "0", "2"])[0] is None
    assert classified("soccer", "WINNER_HALFTIME", None, ["1", "0", "2"], segment="3.pol")[0] is None
    # Hokej polčas nemá – trh s rovnakým kódom by nemal prejsť ticho.
    assert classified("icehockey", "WINNER_HALFTIME", None, ["1", "0", "2"], segment="1.pol")[0] is None
    for sport_name in ("tennis", "tabletennis", "volleyball", "esports"):
        assert classified(sport_name, "WINNER_3W_2W_2W_2U", None, ["1", "2"])[0] == mapping.Semantics(
            "winner", 2, "match", "na"), sport_name
    assert classified("soccer", "WINNER_3W_2W_2W_3U", None, ["1", "0", "2"])[1] == {
        "1": "home", "0": "draw", "2": "away"}
    assert classified("soccer", "WINNER_3W_2W_2W_3U", None, ["10", "12", "02"])[1] == {
        "10": "1X", "12": "12", "02": "X2"}
    # PREMATCH detail: obdobie určuje názov tabuľky, nie číslo skupiny (v zázname ho majú obe rovnaké).
    # Polčas z detailu sa neklasifikuje: jeho bunky nesú poradové čísla ponuky, nie kódy výsledkov.
    assert classified("handball", "WINNER_3W-1/1", "Výsledok zápasu", ["1", "0", "2"])[0] == mapping.Semantics(
        "winner", 3, "match", "regulation")
    half_table = next(t for t in _body("prematch/match_detail_8424987.json")["match"]["eventTables"]
                      if t["name"] == "Výsledok 1. polčasu")
    half_labels = [cell["oppNumber"] for cell in half_table["boxes"][0]["cells"]]
    assert classified("handball", half_table["eventStatId"], half_table["name"], half_labels)[0] is None
    assert "mená" in classified("handball", half_table["eventStatId"], half_table["name"], half_labels)[2]
    # S menami doloženými iným trhom toho istého zápasu sa polčas klasifikuje (test nižšie).
    half_known = {"Viborg Ž": "home", "Remíza": "draw", "Esbjerg Ž": "away"}
    half_names = [cell["name"] for cell in half_table["boxes"][0]["cells"]]
    assert classified("handball", half_table["eventStatId"], half_table["name"], half_labels,
                      names=half_names, known=half_known)[0] == mapping.Semantics(
        "winner", 3, "half1", "regulation")
    assert classified("handball", "WINNER_3W-1/1", "Výsledok zápasu", ["10", "12", "02"])[0] == mapping.Semantics(
        "double_chance", 3, "match", "regulation")
    assert classified("tennis", "WINNER_WHOLE_MATCH", "Zápas", ["1", "2"])[0] == mapping.Semantics(
        "winner", 2, "match", "na")
    # Pravidlo nesmie platiť pre šport, pre ktorý nie je doložené.
    assert classified("volleyball", "WINNER_3W_2W_2W_3U", None, ["1", "0", "2"])[0] is None
    # Dvojcestný „víťaz“ vo futbale by mohol byť bez remízy (vrátenie vkladu) – bez dôkazu sa neklasifikuje.
    assert classified("soccer", "WINNER_3W_2W_2W_2U", None, ["1", "2"])[0] is None
    # Pozmenené sady výsledkov: bez významu s konkrétnym dôvodom, nikdy tichý preklep.
    for labels, code, name in ((("1", "2"), "WINNER_3W_2W_2W_3U", None),          # chýba remíza
                               (("1", "0", "2", "10"), "WINNER_3W_2W_2W_3U", None),  # zmiešané trhy
                               (("10", "02"), "WINNER_WHOLE_MATCH", "Zápas"),         # neúplná dvojitá šanca
                               (("1", "1", "2"), "WINNER_WHOLE_MATCH", "Zápas"),      # duplicitný label
                               (("1", "0", "2"), "WINNER_3W-1/1", "Výsledok zápasu (predĺženie)")):
        semantics, role_map, note = classified("soccer", code, name, labels)
        assert semantics is None and note and not role_map, (code, name, labels, note)
    # Detail ASIAN_TOTAL-1/1: bez mien („Menej/Viac ako x.5“) sa neklasifikuje; s menami .5 áno; .0/quarterLine nie.
    assert classified("soccer", "ASIAN_TOTAL-1/1", "Počet gólov v zápase", ["- 2.5", "+ 2.5"])[0] is None
    sem_at, roles_at, note_at = mapping.classify(
        "soccer", "ASIAN_TOTAL-1/1", "Počet gólov v zápase", ["1010", "1210"],
        names=["Menej ako 2.5", "Viac ako 2.5"])
    assert note_at is None and sem_at == mapping.Semantics("totals", 2, "match", "regulation", "goals", 2.5)
    assert roles_at == {"1010": "under", "1210": "over"}
    assert mapping.classify("soccer", "ASIAN_TOTAL-1/1", "Počet gólov v zápase", ["1008", "1208"],
                            names=["Menej ako 2.0", "Viac ako 2.0"])[0] is None
    assert mapping.classify("soccer", "ASIAN_TOTAL-1/1", "Počet gólov v zápase", ["1011", "1211"],
                            names=["Menej ako 2.5", "Viac ako 2.5"], quarter_line=True)[0] is None
    assert mapping.classify("icehockey", "ASIAN_TOTAL-1/0", "Počet gólov do rozhodnutia", ["1", "2"],
                            names=["Menej ako 4.5", "Viac ako 4.5"])[0] is None
    # Reálne trhy zo záznamov, nie vymyslené: hodnoty sedia s fixtures.
    detail = _body("prematch/match_detail_8424987.json")["match"]
    table = next(t for t in detail["eventTables"] if t["eventStatId"] == "WINNER_3W-1/1")
    labels = [cell["oppNumber"] for cell in table["boxes"][0]["cells"]]
    assert classified("handball", table["eventStatId"], table["name"], labels)[0] == mapping.Semantics(
        "winner", 3, "match", "regulation")
    odds = _body("odds_snapshot.json")["patches"][0]["value"]["matchEventGroups"]
    group = next(g for g in odds[0]["eventGroups"] if g["eventGroupId"] == "WINNER_3W_2W_2W_3U")
    assert classified("soccer", group["eventGroupId"], None, [c["info"]["label"] for c in group["cells"]])[0] == (
        mapping.Semantics("winner", 3, "match", "regulation"))


def test_lined_and_segment_semantics():
    """Čiarové a segmentové rodiny: reálny zaznamenaný trh -> význam, roly a kľúč scannera; každá
    mutácia (zlá čiara, nemirrorovaná strana, zlý segment, zlý šport) skončí bez významu s dôvodom."""
    snap = _live_snapshot(_Clock(CAPTURE_AT))
    clock = _Clock(CAPTURE_AT)
    rx = _capture_receiver(clock)
    try:
        capture = json.loads(json.dumps(rx.snapshot_json()))
    finally:
        rx.stop()
    matches = [*snap["matches"], *capture["matches"]]   # dve nezávislé LIVE relácie (volleyball len v druhej)

    def real(sport, type_id):
        for match in matches:
            if mapping.sport(match.get("super_sport_id"))[0] != sport:
                continue
            for mk in match["markets"]:
                if mk["event_group_id"] == type_id:
                    return mk
        raise AssertionError(f"záznam nemá {type_id} pre {sport}")

    def classified(sport, mk):
        labels = [s["label"] for s in mk["selections"]]
        return mapping.classify(sport, mk["event_group_id"], mk.get("name"), labels, segment=mk.get("label"))

    def segment(period_from, number):
        return f"{period_from}{number}"

    # WINNER_2W_SET: obdobie zo segmentu (label "N.s"), dvojcestný víťaz bez remízy.
    mk = real("tennis", "WINNER_2W_SET")
    number = mk["label"].split(".")[0]
    sem, roles, note = classified("tennis", mk)
    assert note is None and sem == mapping.Semantics("winner", 2, segment("set", number), "na"), (mk, sem)
    assert set(roles.values()) == set(sem.roles()) == {"home", "away"}
    assert engine_market("tennis", sem)[0] == f"set{number}_h2h"
    # ... a tabuľkový tenis/volejbal, kde je tabuľka setov iná (set7).
    assert classified("tabletennis", real("tabletennis", "WINNER_2W_SET"))[0] is not None
    assert classified("volleyball", real("volleyball", "WINNER_2W_SET"))[0] is not None

    # Celozápasové gamy tenisu, setové gamy a setové body: rovnaká stavba, rôzny druh/obdobie.
    mk = real("tennis", "ASIAN_TOTAL_WHOLE_MATCH_GAMS")
    line = float(mk["selections"][0]["label"].split()[1])
    sem, roles, note = classified("tennis", mk)
    assert note is None and sem == mapping.Semantics("totals", 2, "match", "na", "games", line), sem
    assert set(roles.values()) == {"over", "under"} and engine_market("tennis", sem)[0] == f"games_totals_{line}"
    mk = real("tennis", "ASIAN_TOTAL_SET_GAMS")
    number = mk["label"].split(".")[0]
    line = float(mk["selections"][0]["label"].split()[1])
    sem, roles, note = classified("tennis", mk)
    assert note is None and sem == mapping.Semantics("totals", 2, segment("set", number), "na", "games", line), sem
    assert engine_market("tennis", sem)[0] == f"set{number}_games_totals_{line}"
    mk = real("tabletennis", "ASIAN_TOTAL_SET_POINTS")
    number = mk["label"].split(".")[0]
    line = float(mk["selections"][0]["label"].split()[1])
    sem, roles, note = classified("tabletennis", mk)
    assert note is None and sem == mapping.Semantics("totals", 2, segment("set", number), "na", "points", line), sem
    assert engine_market("tabletennis", sem)[0] == f"set{number}_pts_totals_{line}"

    # Basketbal: body štvrtiny (riadny čas), body zápasu vrátane predĺženia a handicap vrátane predĺženia.
    mk = real("basketball", "ASIAN_TOTAL_QUARTER_POINTS")
    number = mk["label"].split(".")[0]
    line = float(mk["selections"][0]["label"].split()[1])
    sem, _, note = classified("basketball", mk)
    assert note is None and sem == mapping.Semantics("totals", 2, segment("quarter", number), "regulation", "points", line)
    assert engine_market("basketball", sem)[0] == f"q{number}_pts_totals_{line}"
    mk = real("basketball", "ASIAN_TOTAL_WHOLE_MATCH_WITH_OVERTIME_POINTS")
    line = float(mk["selections"][0]["label"].split()[1])
    sem, _, note = classified("basketball", mk)
    assert note is None and sem == mapping.Semantics("totals", 2, "match", "overtime", "points", line), sem
    assert engine_market("basketball", sem)[0] == f"pts_totals_{line}"
    mk = real("basketball", "ASIAN_HANDICAP_WHOLE_MATCH_WITH_OVERTIME")
    home_line = float(mk["selections"][0]["label"].split("(")[1].rstrip(")").replace(" ", ""))
    sem, roles, note = classified("basketball", mk)
    assert note is None and sem == mapping.Semantics("handicap", 2, "match", "overtime", "points", home_line), sem
    assert set(roles.values()) == {"home", "away"} and engine_market("basketball", sem)[0] is not None

    # Basketbal: body polčasu (riadny čas). Typ aj `label` hovoria obdobie; polčas nemá predĺženie.
    mk = real("basketball", "ASIAN_TOTAL_HALFTIME_POINTS")
    number = mk["label"].split(".")[0]
    line = float(mk["selections"][0]["label"].split()[1])
    sem, roles, note = classified("basketball", mk)
    assert note is None and sem == mapping.Semantics("totals", 2, segment("half", number), "regulation", "points",
                                                    line), sem
    assert set(roles.values()) == {"over", "under"}
    assert engine_market("basketball", sem)[0] == f"{number}h_pts_totals_{line}"
    for bad, why in ((dict(mk, label=None), "chýbajúci segment"),
                     (dict(mk, label="3.pol"), "neplatný polčas"),
                     (dict(mk, label="1.št"), "štvrtina namiesto polčasu")):
        assert classified("basketball", bad)[0] is None, why
    assert classified("soccer", mk)[0] is None                       # futbalové totaly zakazuje AGENTS.md
    assert classified("esports", mk)[0] is None                      # ešporty nemajú jednotku bodov
    three = dict(mk, selections=[*mk["selections"], {**mk["selections"][0], "opp_id": 999}])
    assert classified("basketball", three)[0] is None                 # tretia bunka nie je total

    # WINNER_HALFTIME nesie oba polčasy rovnakým kódom: obdobie musí ísť z `label`, inak by 2. polčas
    # vyšiel ako 1. (chyba nájdená v zázname: basketbal Cairns – Illawarra má `label` „2.pol“).
    halves = [(mapping.sport(match.get("super_sport_id"))[0], m) for match in matches
              for m in match["markets"] if m["event_group_id"] == "WINNER_HALFTIME"]
    sport_name, second = next((sport_name, m) for sport_name, m in halves
                              if sport_name == "basketball" and m["label"] == "2.pol")
    sem, roles, note = classified(sport_name, second)
    assert note is None and sem == mapping.Semantics("winner", 3, "half2", "regulation"), sem
    assert set(roles.values()) == {"home", "draw", "away"}
    assert engine_market(sport_name, sem)[0] == "2h_h2h"
    _, first = next((sport_name, m) for sport_name, m in halves
                    if sport_name == "basketball" and m["label"] == "1.pol")
    assert classified("basketball", first)[0] == mapping.Semantics("winner", 3, "half1", "regulation")
    assert classified("basketball", first)[0] != sem, "1. a 2. polčas nesmú mať ten istý význam"

    # WINNER_QUARTER: trojcestný víťaz štvrtiny; dvojcestný variant (bez remízy) sa neklasifikuje.
    mk = real("basketball", "WINNER_QUARTER")
    number = mk["label"].split(".")[0]
    sem, roles, note = classified("basketball", mk)
    assert note is None and sem == mapping.Semantics("winner", 3, segment("quarter", number), "regulation"), sem
    assert set(roles.values()) == {"home", "draw", "away"}
    assert engine_market("basketball", sem)[0] == f"q{number}_h2h"

    # Negatívy: každá mutácia reálneho trhu skončí bez významu a s konkrétnym dôvodom.
    def mutate(mk, **changes):
        out = json.loads(json.dumps(mk))
        out.update(changes)
        return out

    base = real("tennis", "ASIAN_TOTAL_SET_GAMS")
    assert classified("tennis", mutate(base, label=None))[0] is None                  # chýbajúci segment
    assert classified("tennis", mutate(base, label="9.s"))[0] is None                 # neplatný set
    assert classified("esports", base)[0] is None                                     # šport bez gám
    bad = mutate(base)
    bad["selections"][1]["label"] = bad["selections"][0]["label"]                     # zhodné čiary
    assert classified("tennis", bad)[0] is None
    extra = mutate(base)
    extra["selections"].append({**base["selections"][0], "opp_id": 999, "label": "+ 11.5"})
    assert classified("tennis", extra)[0] is None                                     # tretia bunka
    ah = real("basketball", "ASIAN_HANDICAP_WHOLE_MATCH_WITH_OVERTIME")
    nonmirror = json.loads(json.dumps(ah))
    side, inner = nonmirror["selections"][1]["label"].split("(", 1)
    inner = inner.rstrip(")").strip()
    nonmirror["selections"][1]["label"] = f"{side.strip()} ({inner[0]} {float(inner[1:]) + 1.0})"
    assert classified("basketball", nonmirror)[0] is None                             # nemirrorovaná čiara
    assert classified("basketball", mutate(real("basketball", "WINNER_QUARTER"), label="5.št"))[0] is None
    # Sutiny: hokejové góly celého zápasu (rozsah nepodložený), futbalové totaly (AGENTS.md) a ešporty.
    assert classified("icehockey", next(it for m in matches
                                        if mapping.sport(m.get("super_sport_id"))[0] == "icehockey"
                                        for it in m["markets"] if it["event_group_id"] == "ASIAN_TOTAL_WHOLE_MATCH_GOALS"))[0] is None
    assert classified("soccer", next(it for m in matches
                                     if mapping.sport(m.get("super_sport_id"))[0] == "soccer"
                                     for it in m["markets"] if it["event_group_id"] == "ASIAN_TOTAL_WHOLE_MATCH_GOALS"))[0] is None
    assert classified("esports", next(it for m in matches
                                      if mapping.sport(m.get("super_sport_id"))[0] == "esports"
                                      for it in m["markets"] if it["event_group_id"] == "ASIAN_TOTAL_WHOLE_MATCH_GOALS"))[0] is None


def test_named_half_markets():
    """Detail bez kódov výsledkov: roly 1. polčasu sa čítajú z mien doložených tým istým zápasom."""
    detail = _prematch_fixtures("prematch/match_detail_8424987.json", "detail")[0]
    half = [m for m in detail.markets if m.name == "Výsledok 1. polčasu"]
    assert len(half) == 2, [(m.type_id, m.name) for m in detail.markets]
    winner = next(m for m in half if {s.role for s in m.selections} == {"home", "draw", "away"})
    chance = next(m for m in half if {s.role for s in m.selections} == {"1X", "X2", "12"})
    assert winner.semantics == mapping.Semantics("winner", 3, "half1", "regulation")
    assert chance.semantics == mapping.Semantics("double_chance", 3, "half1", "regulation")
    assert {s.name: s.role for s in winner.selections} == {
        "Viborg Ž": "home", "Remíza": "draw", "Esbjerg Ž": "away"}
    assert {s.name: s.role for s in chance.selections} == {
        "Neprehra Viborg Ž": "1X", "Nebude remíza": "12", "Neprehra Esbjerg Ž": "X2"}
    assert engine_market("handball", winner.semantics)[0] == "1h_h2h"
    assert engine_market("handball", chance.semantics)[0] == "1h_dc"
    # Detail 8424987 má 12 klasifikovaných trhov (1X2/DC zápasu aj 1H, 3× total, 2× tímový total, DNB, AH, HT/FT);
    # neklasifikované ostávajú len BOTH_SHOOTS_X_GOALS („28 a viac gólov“) a HALFTIME_OR_FULLTIME.
    classified = [m for m in detail.markets if m.semantics is not None]
    assert len(classified) == 12, [(m.type_id, m.name) for m in classified]
    match_winner = next(m for m in classified if m.name == "Výsledok zápasu" and m.semantics.family == "winner")
    assert engine_market("handball", match_winner.semantics)[0] == "h2h_regtime"
    assert winner.semantics != match_winner.semantics
    # Prepis trhov pre ten istý detail: bez doložených mien, s cudzím menom, s neúplnou sadou, v športe bez
    # polčasu alebo pod iným názvom tabuľky sa neklasifikuje (fail-closed, nikdy tichá rola).
    table = next(t for t in _body("prematch/match_detail_8424987.json")["match"]["eventTables"]
                 if t["name"] == "Výsledok 1. polčasu")
    labels = [cell["oppNumber"] for cell in table["boxes"][0]["cells"]]
    names = [cell["name"] for cell in table["boxes"][0]["cells"]]
    known = {s.name: s.role for m in half for s in m.selections if s.role}
    code = winner.type_id
    assert mapping.classify("handball", code, winner.name, labels, names=names, known=known)[0] == winner.semantics
    assert mapping.classify("handball", code, winner.name, labels, names=names)[0] is None
    assert mapping.classify("handball", code, winner.name, labels, names=["A", "B", "C"], known=known)[0] is None
    assert mapping.classify("icehockey", code, winner.name, labels, names=names, known=known)[0] is None
    assert mapping.classify("handball", code, winner.name, labels[:2], names=names[:2], known=known)[0] is None
    extra = mapping.classify("handball", code, winner.name, [*labels, "10007"],
                             names=[*names, names[0]], known=known)
    assert extra[0] is None, extra                    # štvrtá bunka nie je súčasťou 3-cestného trhu
    assert mapping.classify("handball", code, winner.name, labels, names=names,
                            known={"Remíza": "draw"})[0] is None
    assert mapping.classify("handball", code, "Výsledok zápasu", labels, names=names, known=known)[0] is None
    # Poradie buniek nerozhoduje: rolu určuje meno, preto prehodené bunky dajú tie isté roly.
    swapped = mapping.classify("handball", code, winner.name, [labels[2], labels[1], labels[0]],
                               names=names, known=known)
    assert swapped[0] == winner.semantics
    assert swapped[1] == {labels[2]: "home", labels[1]: "draw", labels[0]: "away"}, swapped[1]


def test_prematch_detail_and_offer_view_expansion():
    """R19 PREMATCH rozšírenie: Q1–Q4/P1–P3, zrkadlové AH bez zámeny znamienka, prísne prahy BTTS,
    úplné combo, tímové totaly, intervaly a ponukové pohľady (v2/offer) vrátane zábran."""
    from ...markets import combo_outcomes

    # 1. _PERIOD_RESULT: Q1..Q4 basketbal a P1..P3 hokej (1X2 aj DC), zlé čísla/športy odmietnuté
    b_known = {"Domáci": "home", "Remíza": "draw", "Hostia": "away",
               "Neprehra Domáci": "1X", "Nebude remíza": "12", "Neprehra Hostia": "X2"}
    for q in range(1, 5):
        sem, _, note = mapping.classify("basketball", f"WINNER_3W-{q}/4", f"Výsledok {q}. štvrtiny",
                                        ["1", "2", "3"], names=["Domáci", "Remíza", "Hostia"], known=b_known)
        assert note is None and engine_market("basketball", sem) == (f"q{q}_h2h", None)
        sem_dc, _, note_dc = mapping.classify("basketball", f"WINNER_3W-{q}/4", f"Výsledok {q}. štvrtiny",
                                              ["4", "5", "6"],
                                              names=["Neprehra Domáci", "Nebude remíza", "Neprehra Hostia"],
                                              known=b_known)
        assert note_dc is None and engine_market("basketball", sem_dc) == (f"q{q}_dc", None)
    assert mapping.classify("basketball", "WINNER_3W-5/4", "Výsledok 5. štvrtiny",
                            ["1", "2", "3"], names=["Domáci", "Remíza", "Hostia"], known=b_known)[0] is None
    for p in range(1, 4):
        sem, _, note = mapping.classify("icehockey", f"WINNER_3W-{p}/3", f"Výsledok {p}. tretiny",
                                        ["1", "2", "3"], names=["Domáci", "Remíza", "Hostia"], known=b_known)
        assert note is None and engine_market("icehockey", sem) == (f"p{p}_h2h", None)
        sem_dc, _, note_dc = mapping.classify("icehockey", f"WINNER_3W-{p}/3", f"Výsledok {p}. tretiny",
                                              ["4", "5", "6"],
                                              names=["Neprehra Domáci", "Nebude remíza", "Neprehra Hostia"],
                                              known=b_known)
        assert note_dc is None and engine_market("icehockey", sem_dc) == (f"p{p}_dc", None)
    assert mapping.classify("icehockey", "WINNER_3W-4/3", "Výsledok 4. tretiny",
                            ["1", "2", "3"], names=["Domáci", "Remíza", "Hostia"], known=b_known)[0] is None
    assert mapping.classify("basketball", "WINNER_3W-1/3", "Výsledok 1. tretiny",
                            ["1", "2", "3"], names=["Domáci", "Remíza", "Hostia"], known=b_known)[0] is None

    # 2. ASIAN_HANDICAP_2W_HOME / _AWAY: nulové riziko zámeny znamienka + basketbal OT -1/0
    s_known = {"Bodö Glimt": "home", "Remíza": "draw", "LASK Linz": "away"}
    for code, names, want_key in (
        ("ASIAN_HANDICAP_2W_HOME-1/1", ["Bodö Glimt -1.5", "LASK Linz +1.5"], "ah_-1.5"),
        ("ASIAN_HANDICAP_2W_HOME-1/1", ["Bodö Glimt +1.5", "LASK Linz -1.5"], "ah_+1.5"),
        ("ASIAN_HANDICAP_2W_AWAY-1/1", ["Bodö Glimt +2.5", "LASK Linz -2.5"], "ah_+2.5"),
        ("ASIAN_HANDICAP_2W_AWAY-1/1", ["LASK Linz +1.5", "Bodö Glimt -1.5"], "ah_-1.5"),
    ):
        sem, roles, note = mapping.classify("soccer", code, "Handicap v zápase", ["a", "b"],
                                            names=names, known=s_known)
        assert note is None and engine_market("soccer", sem) == (want_key, None), (code, names, sem, note)
        assert set(roles.values()) == {"home", "away"}
    # polčasový handicap
    sem_1h_ah, _, note = mapping.classify("soccer", "ASIAN_HANDICAP_2W_HOME-1/2", "Handicap 1. polčas",
                                          ["a", "b"], names=["Bodö Glimt -0.5", "LASK Linz +0.5"], known=s_known)
    assert note is None and engine_market("soccer", sem_1h_ah) == ("1h_ah_-0.5", None)
    # basketbal OT handicap -1/0
    sem_b_ah, roles_b_ah, note = mapping.classify(
        "basketball", "ASIAN_HANDICAP_2W_HOME-1/0", "Handicap v zápase vrátane predĺženia", ["a", "b"],
        names=["Baskonia +7.5", "Barcelona -7.5"], known={"Baskonia": "home", "Barcelona": "away"})
    assert note is None and engine_market("basketball", sem_b_ah) == ("pts_ah_+7.5", None)
    assert roles_b_ah == {"a": "home", "b": "away"}
    # nezrkadlové / rovnaké znamienko / celá čiara / quarter_line / neznámy tím -> odmietnuté
    for bad_names, ql in (
        (["Bodö Glimt -1.5", "LASK Linz +2.5"], None),
        (["Bodö Glimt -1.5", "LASK Linz -1.5"], None),
        (["Bodö Glimt -1.0", "LASK Linz +1.0"], None),
        (["Bodö Glimt -1.5", "LASK Linz +1.5"], True),
        (["Bodö Glimt -1.5", "Cudzí +1.5"], None),
    ):
        assert mapping.classify("soccer", "ASIAN_HANDICAP_2W_HOME-1/1", "Handicap v zápase",
                                ["a", "b"], names=bad_names, known=s_known, quarter_line=ql)[0] is None

    # 3. BOTH_SHOOTS_X_GOALS: prísne len „1 a viac gólov“ (futbal/hokej); 2+ / 28+ / hádzaná zamietnuté
    sem, roles, note = mapping.classify("soccer", "BOTH_SHOOTS_X_GOALS-1/1", "Každý tím dá v zápase",
                                        ["301", "326"], segment="1 a viac gólov", names=["Áno", "Nie"])
    assert note is None and engine_market("soccer", sem) == ("btts", None) and roles == {"301": "yes", "326": "no"}
    sem, _, note = mapping.classify("soccer", "BOTH_SHOOTS_X_GOALS-1/2", "Každý tím dá v 1. polčase",
                                    ["10301", "10326"], segment="1 a viac gólov", names=["Áno", "Nie"])
    assert note is None and engine_market("soccer", sem) == ("1h_btts", None)
    sem, _, note = mapping.classify("icehockey", "BOTH_SHOOTS_X_GOALS-1/1", "Každý tím dá v zápase",
                                    ["301", "326"], segment="1 a viac gólov", names=["Áno", "Nie"])
    assert note is None and engine_market("icehockey", sem) == ("rt_btts", None)
    for sp, seg in (("soccer", "2 a viac gólov"), ("soccer", None), ("handball", "1 a viac gólov"),
                    ("handball", "28 a viac gólov")):
        assert mapping.classify(sp, "BOTH_SHOOTS_X_GOALS-1/1", "Každý tím dá v zápase",
                                ["1", "2"], segment=seg, names=["Áno", "Nie"])[0] is None

    # 4. Hokej TOTAL_PARTICIPANT-1/3 a tenis ASIAN_TOTAL-1/1 (gamy)
    h_known = {"Slovan": "home", "Remíza": "draw", "Košice": "away"}
    sem, _, note = mapping.classify("icehockey", "TOTAL_PARTICIPANT-1/3", "Počet gólov tímu v 1. tretine",
                                    ["1", "2"], segment="Slovan", names=["Menej ako 0.5", "Viac ako 0.5"],
                                    known=h_known)
    assert note is None and engine_market("icehockey", sem) == ("home_p1_totals_0.5", None)
    sem, _, note = mapping.classify("tennis", "ASIAN_TOTAL-1/1", "Počet gamov v zápase",
                                    ["1", "2"], names=["Menej ako 17.5", "Viac ako 17.5"])
    assert note is None and engine_market("tennis", sem) == ("games_totals_17.5", None)

    # 5. Combo: úplné 6-way MATCH_BET_AND_TOTALS, čiastočné zamietnuté; HT/FT aj s tímom obsahujúcim „ a “
    full6_names = ["Bodö Glimt a Menej ako 3.5", "Remíza a Menej ako 3.5", "LASK Linz a Menej ako 3.5",
                   "Bodö Glimt a Viac ako 3.5", "Remíza a Viac ako 3.5", "LASK Linz a Viac ako 3.5"]
    sem, roles, note = mapping.classify("soccer", "MATCH_BET_AND_TOTALS-1/1",
                                        "Výsledok zápasu a počet gólov v zápase",
                                        [str(i) for i in range(6)], names=full6_names, known=s_known)
    assert note is None and engine_market("soccer", sem) == ("x:h2h&totals_3.5", None)
    assert set(roles.values()) == set(combo_outcomes("x:h2h&totals_3.5"))
    # čiastočných 5/6 zamietnuté
    assert mapping.classify("soccer", "MATCH_BET_AND_TOTALS-1/1", "Výsledok zápasu a počet gólov v zápase",
                            [str(i) for i in range(5)], names=full6_names[:5], known=s_known)[0] is None
    # HT/FT s tímom obsahujúcim „ a “
    tricky = {"Brighton a Hove": "home", "Remíza": "draw", "Arsenal": "away"}
    htft_names = [f"{a} a {b}" for a in ("Brighton a Hove", "Remíza", "Arsenal")
                  for b in ("Brighton a Hove", "Remíza", "Arsenal")]
    sem, roles, note = mapping.classify("soccer", "HALFTIME_VS_FULLTIME-1/1",
                                        "Výsledok 1. polčasu a výsledok zápasu",
                                        [str(i) for i in range(9)], names=htft_names, known=tricky)
    assert note is None and engine_market("soccer", sem) == ("x:1h_h2h&h2h", None)
    assert set(roles.values()) == set(combo_outcomes("x:1h_h2h&h2h"))
    # TOTAL_GOALS_AND_BOTH_TEAMS_TO_SCORE 1.5 (3 možné bunky) vs 4 (nemožná under+yes)
    ou15_names = ["Menej ako 1.5 a každý tím dá gól - nie",
                  "Viac ako 1.5 a každý tím dá gól - áno",
                  "Viac ako 1.5 a každý tím dá gól - nie"]
    sem, roles, note = mapping.classify("soccer", "TOTAL_GOALS_AND_BOTH_TEAMS_TO_SCORE-1/1",
                                        "Počet gólov v zápase a góly tímov",
                                        ["1", "2", "3"], names=ou15_names, known=s_known)
    assert note is None and engine_market("soccer", sem) == ("x:totals_1.5&btts", None)
    assert set(roles.values()) == set(combo_outcomes("x:totals_1.5&btts"))
    assert mapping.classify("soccer", "TOTAL_GOALS_AND_BOTH_TEAMS_TO_SCORE-1/1",
                            "Počet gólov v zápase a góly tímov", ["1", "2", "3", "4"],
                            names=[*ou15_names, "Menej ako 1.5 a každý tím dá gól - áno"], known=s_known)[0] is None

    # 6. Ponukové pohľady (v2/offer): presné čiary, trailing spaces, basketbal WINNER_FIRST_GAME_PART zamietnutý
    for view, line, want_key in (
        ("ASIAN_TOTAL_15", "1.5", "totals_1.5"),
        ("ASIAN_TOTAL_25", "2.5", "totals_2.5"),
        ("ASIAN_TOTAL_35", "3.5", "totals_3.5"),
        ("ASIAN_TOTAL_05_FIRST_GAME_PART", "0.5", "1h_totals_0.5"),
        ("ASIAN_TOTAL_15_FIRST_GAME_PART", "1.5", "1h_totals_1.5"),
    ):
        sem, roles, note = mapping.classify("soccer", view, view, [f"Viac ako {line}", f"Menej ako {line}"])
        assert note is None and engine_market("soccer", sem) == (want_key, None), (view, sem, note)
        assert roles == {f"Viac ako {line}": "over", f"Menej ako {line}": "under"}
    # nezhodná čiara pre ASIAN_TOTAL_25 (napr. 59.5) zamietnutá; hokej ASIAN_TOTAL_55 zamietnutý
    assert mapping.classify("soccer", "ASIAN_TOTAL_25", "ASIAN_TOTAL_25",
                            ["Viac ako 59.5", "Menej ako 59.5"])[0] is None
    assert mapping.classify("icehockey", "ASIAN_TOTAL_55", "ASIAN_TOTAL_55",
                            ["Viac ako 5.5", "Menej ako 5.5"])[0] is None
    assert mapping.classify("soccer", "BOTH_SHOOT_GOALS_1", "BOTH_SHOOT_GOALS_1", ["Áno", "Nie"])[0] == (
        mapping.Semantics("btts", 2, "match", "regulation"))
    assert mapping.classify("soccer", "BOTH_SHOOT_GOALS_2", "BOTH_SHOOT_GOALS_2", ["Áno", "Nie"])[0] is None
    # DRAW_NO_BET a WINNER_FIRST_GAME_PART s medzerami na konci mena tímu
    sem, roles, note = mapping.classify("soccer", "DRAW_NO_BET", "DRAW_NO_BET", ["Belgicko ", "Nemecko "],
                                        teams=("Belgicko", "Nemecko"))
    assert note is None and engine_market("soccer", sem) == ("dnb", None)
    assert roles == {"Belgicko ": "home", "Nemecko ": "away"}
    for sp, labels_v, teams_v, want_key in (
        ("soccer", ["Belgicko ", "Nemecko ", "Remíza"], ("Belgicko", "Nemecko"), "1h_h2h"),
        ("handball", ["Viborg Ž", "Esbjerg Ž", "Remíza"], ("Viborg Ž", "Esbjerg Ž"), "1h_h2h"),
        ("icehockey", ["Eisbären", "Pardubice", "Remíza"], ("Eisbären", "Pardubice"), "p1_h2h"),
        ("tennis", ["Br.Braga", "Bataljin"], ("Br.Braga", "Bataljin"), "set1_h2h"),
    ):
        sem, roles, note = mapping.classify(sp, "WINNER_FIRST_GAME_PART", "WINNER_FIRST_GAME_PART",
                                            labels_v, teams=teams_v)
        assert note is None and engine_market(sp, sem) == (want_key, None), (sp, sem, note)
    # basketbal WINNER_FIRST_GAME_PART musí ostať bez významu (Q1 vs 1H nejednoznačnosť!)
    assert mapping.classify("basketball", "WINNER_FIRST_GAME_PART", "WINNER_FIRST_GAME_PART",
                            ["Brooklyn Nets", "Remíza", "Boston Celtics"],
                            teams=("Brooklyn Nets", "Boston Celtics"))[0] is None


def test_half_period_is_not_interchangeable():
    """2. polčas nesmie vytvoriť arbitráž s 1. polčasom: rovnaký typ trhu, iné obdobie."""
    rows = dict(recorded())
    second = next(m for f in rows["live/live_capture_2026-11-05.jsonl"] for m in f.markets
                  if m.extra.get("label") == "2.pol" and m.semantics is not None)
    first = next(m for f in rows["live/entities_snapshot + odds_snapshot + updates_tezt.jsonl"]
                 for m in f.markets if m.type_id == "WINNER_HALFTIME" and m.extra.get("label") == "1.pol")
    assert engine_market("basketball", second.semantics)[0] == "2h_h2h"
    assert engine_market("basketball", first.semantics)[0] == "1h_h2h"
    assert second.semantics != first.semantics
    ours = Event("TipsportSK:8463369", "basketball", "NBL", "Cairns", "Illawarra",
                 datetime.fromtimestamp(CAPTURE_AT), live=True)
    for role, price in (("home", 2.0), ("draw", 3.5), ("away", 4.0)):
        ours.add_quote("2h_h2h", role, Quote(INFO.bookmaker, price))
    assert not testkit.surebets([ours], [testkit.rival(ours, "BookB",
                                  {"1h_h2h": {"home": 99.0, "draw": 99.0, "away": 99.0}})])
    assert testkit.surebets([ours], [testkit.rival(ours, "BookB",
                              {"2h_h2h": {"home": 99.0, "draw": 99.0, "away": 99.0}})])


# ------------------------------------------------------------------ adaptér

def test_snapshot_delta_removal_resync():
    """Snímka -> zmena kurzu ako delta -> zrušený zápas ako `removed` -> resync() dá znovu snímku."""
    clock = _Clock(CAPTURE_AT)
    snapshot = _live_snapshot(clock)
    hub = _Hub(live=snapshot)
    source, store = HubSource(hub, clock), OddsStore(clock=clock)
    batches = {batch.source: batch for batch in source.collect()}
    for batch in batches.values():
        store.apply(batch)
    assert batches[LIVE].kind == "snapshot" and batches[PREMATCH].kind == "snapshot"
    view = next(v for v in store.sources(INFO.bookmaker, clock()) if v.source == LIVE)
    assert view.usable and not view.reasons, (view.state, view.reasons)
    target = str(next(m["match_id"] for m in snapshot["matches"] if m["not_started"] is False))
    prices = testkit.prices(store, INFO.bookmaker, True, clock(), SPORTS)
    assert prices[target], prices.keys()
    # Nezmenený stav = potvrdenie, nie nový zápas.
    clock.set(clock() + 2)
    hub.live = {**snapshot, "confirmed_at": clock()}
    batch = next(b for b in source.collect() if b.source == LIVE)
    assert batch.kind == "delta" and not batch.fixtures and target in dict(batch.confirmed), batch
    store.apply(batch)
    # Zmena jedného kurzu = delta práve s tým zápasom.
    changed = json.loads(json.dumps(snapshot))
    match = next(m for m in changed["matches"] if str(m["match_id"]) == target)
    selection = next(s for market in match["markets"] for s in market["selections"] if s["odd"] > 1)
    selection["odd"] = round(float(selection["odd"]) + 0.5, 2)
    hub.live = {**changed, "confirmed_at": clock()}
    batch = next(b for b in source.collect() if b.source == LIVE)
    assert [fixture.id for fixture in batch.fixtures] == [target] and not batch.removed, batch
    store.apply(batch)
    assert testkit.prices(store, INFO.bookmaker, True, clock(), SPORTS)[target] != prices[target]
    # Zmazaný zápas = `removed` a zmizne z cien.
    hub.live = {**changed, "confirmed_at": clock(),
                "matches": [m for m in changed["matches"] if str(m["match_id"]) != target]}
    batch = next(b for b in source.collect() if b.source == LIVE)
    assert batch.removed == (target,), batch.removed
    store.apply(batch)
    assert target not in testkit.prices(store, INFO.bookmaker, True, clock(), SPORTS)
    # Strata kontinuity -> ďalšia dávka musí byť snímka.
    source.resync(LIVE)
    assert next(b for b in source.collect() if b.source == LIVE).kind == "snapshot"


def test_unusable_states():
    """Nepotvrdený stav (DISCONNECTED/STALE, medzera) = Health.usable False a most nič neexportuje."""
    clock = _Clock(CAPTURE_AT)
    source, store = HubSource(_Hub(), clock), OddsStore(clock=clock)
    batch = next(b for b in source.collect() if b.source == LIVE)
    assert batch.health.usable is False and batch.health.reasons and batch.health.ttl > 0
    store.apply(batch)
    assert testkit.prices(store, INFO.bookmaker, True, clock(), SPORTS) == {}
    # Medzera vo verziách LMEG: kurzy sú viditeľné, ale nepoužiteľné.
    rx = _live_receiver(_Clock(CAPTURE_AT),
                        skip=lambda m: m.event == "LMEG" and m.payload.get("version") == 10670)
    try:
        clock = _Clock(CAPTURE_END)
        source, store = HubSource(rx, clock), OddsStore(clock=clock)
        batch = next(b for b in source.collect() if b.source == LIVE)
        assert batch.health.usable is False and batch.health.state in ("stale", "disconnected"), batch.health
        assert rx.snapshot_json()["matches"], "záznam musí obsahovať zápasy, aby test nebol prázdny"
        store.apply(batch)
        assert testkit.prices(store, INFO.bookmaker, True, clock(), SPORTS) == {}
        clock.set(clock() + 60)
        assert rx.snapshot_json()["usable"] is False
    finally:
        rx.stop()
    # Predzápasová vetva je vždy nepoužiteľná, aj keď snímky existujú: do arbitráže nevstúpi.
    clock = _Clock(CAPTURE_AT)
    rx = FeedReceiver(clock=clock)
    rx.start()
    try:
        _feed_prematch(rx, _Ext(), clock)
        source, store = HubSource(rx, clock), OddsStore(clock=clock)
        batches = {batch.source: batch for batch in source.collect()}
        assert batches[PREMATCH].fixtures and batches[PREMATCH].health.usable is False
        assert any("kontinuita" in reason for reason in batches[PREMATCH].health.reasons)
        for batch in batches.values():
            store.apply(batch)
        assert testkit.prices(store, INFO.bookmaker, False, clock(), SPORTS) == {}
    finally:
        rx.stop()


def test_coverage_reports_declared_pending_and_gaps():
    """Coverage.declared zodpovedá katalógu, pending je vidno a každá známa medzera je v gaps."""
    clock = _Clock(CAPTURE_AT)
    rx = _full_receiver(clock)
    try:
        batches = {batch.source: batch for batch in HubSource(rx, clock).collect()}
    finally:
        rx.stop()
    live, prematch = batches[LIVE], batches[PREMATCH]
    raw = _body("entities_snapshot.json")["patches"][0]["value"]["matches"]
    final = replay(RecordedTipsportSource(RECORDED_DIR)).snapshot.matches
    # Počas záznamu odišli z LE dva zápasy: deklarovaný zoznam je konečný stav servera, nie prvá snímka.
    assert len(raw) == 113 and len(final) == 111
    assert live.coverage.declared["fixtures"] == len(final) == 111
    assert live.coverage.declared["markets"] == sum(m.declared_markets or 0 for m in final.values())
    not_started = sum(1 for m in final.values() if m.not_started is not False)
    assert live.coverage.pending["fixtures"] == not_started == 43
    assert live.coverage.complete is True
    assert any("countEventTables" in gap for gap in live.coverage.gaps)
    types = {}

    def walk(node: dict) -> None:
        types[node.get("type")] = types.get(node.get("type"), 0) + 1
        for child in node.get("children") or ():
            walk(child)

    walk(_body("prematch/sports_tree_snapshot.json")["data"])
    assert prematch.coverage.declared["sports"] == types["SUPERSPORT"] == 25
    assert prematch.coverage.declared["competitions"] == types["COMPETITION"] == 301
    assert prematch.coverage.complete is None and len(prematch.coverage.gaps) == 3
    store = OddsStore(clock=clock)
    for batch in batches.values():
        store.apply(batch)
    view = next(v for v in store.sources(INFO.bookmaker, clock()) if v.source == LIVE)
    measured = coverage_module.measure(view, clock())
    assert any("menej trhov" in problem for problem in measured["problems"]), measured["problems"]
    assert measured["declared"]["fixtures"] == len(final)
    assert measured["collected"]["fixtures"] == 68, measured["collected"]   # 62 sa dostane do mostu


def test_update_stream_replay():
    """Prehratie prúdu dá známy stav; duplicita nič nezmení; medzera a nová snímka sú riešené vrstvou."""
    exported = [match for match in replay(RecordedTipsportSource(RECORDED_DIR)).snapshot.matches.values()
                if match.not_started is False]
    final = {sel.opp_id: sel.odd for match in exported for market in match.markets for sel in market.selections}
    clock = _Clock(CAPTURE_AT)
    ext = _Ext()
    rx = _live_receiver(clock, ext=ext)
    try:
        source, store = HubSource(rx, clock), OddsStore(clock=clock)
        batch = next(b for b in source.collect() if b.source == LIVE)
        assert batch.health.usable is True, batch.health
        store.apply(batch)
        mapped = {int(selection.id): selection.price for fixture in batch.fixtures
                  for market in fixture.markets for selection in market.selections
                  if selection.price is not None}
        assert mapped == {opp: odd for opp, odd in final.items() if odd > 1}
        prices = testkit.prices(store, INFO.bookmaker, True, clock(), SPORTS)
        # Duplicitný rámec (verzia <= aktuálna) je bez zmeny.
        last = list(RecordedTipsportSource(RECORDED_DIR).messages())[-1]
        rx.accept(ext.batch([ext.msg("ws_event", clock(), socket="s1", frame=_frame(last))]))
        rx.wait_idle()
        assert rx.snapshot_json()["usable"] and testkit.prices(
            store, INFO.bookmaker, True, clock(), SPORTS) == prices
    finally:
        rx.stop()
    # Beh s vynechanou verziou je STALE; nová snímka ho obnoví.
    gap_ext = _Ext()
    gap = _live_receiver(_Clock(CAPTURE_AT), ext=gap_ext,
                         skip=lambda m: m.event == "LMEG" and m.payload.get("version") == 10670)
    try:
        assert gap.snapshot_json()["usable"] is False
        assert gap.status()["lost_versions"], gap.status()["lost_versions"]
        fresh = TipsportFeed()
        fresh.load(RecordedTipsportSource(RECORDED_DIR).snapshots())
        for message in RecordedTipsportSource(RECORDED_DIR).messages():
            fresh.handle(message)
            if message.event == "LMEG" and message.payload.get("version") == 10670:
                break
        snapshot = {"patches": [{"version": 10670, "value": json.loads(json.dumps(fresh.odds.doc))}]}
        gap.accept(gap_ext.batch([gap_ext.msg("rest", clock(), endpoint="odds", status=200, body=snapshot)]))
        gap.wait_idle()
        assert gap.snapshot_json()["usable"] is True, gap.status()["reasons"]
    finally:
        gap.stop()


def test_valid_arbitrage_and_false_positives():
    """Cez celú cestu: jedna skutočná príležitosť sa nájde a každý podobný trh nie."""
    now = time.time()
    clock = _fresh(now)
    rx = _full_receiver(clock)
    try:
        source, store = HubSource(rx, clock), OddsStore(clock=clock)
        for batch in source.collect():
            store.apply(batch)
    finally:
        rx.stop()
    events, report = bridge.export(store, INFO.bookmaker, True, now, SPORTS)
    # 35 = 68 použiteľných - 4 ukončené - 5 nezmapovaných - 24 bez trhu. Bolo 32: tri zápasy (tenis,
    # basketbal) mali predtým len neklasifikované trhy a teraz majú prvý kľúč scannera (set/gamy/štvrtina).
    assert len(events) == 35, len(events)
    assert report.quotes > 0
    soccer = next(ev for ev in events if ev.sport == "soccer")
    assert set(soccer.markets["h2h"]) == {"home", "draw", "away"}, soccer.markets
    price = {role: quotes[0].price for role, quotes in soccer.markets["h2h"].items()}
    rival = testkit.rival(soccer, "OtherBook", {"h2h": {**price, "home": round(price["home"] * 1.6, 2)}})
    found = testkit.surebets([soccer], [rival])
    assert found and {leg.outcome for leg in found[0].legs} == {"home", "draw", "away"}, found
    # 3-cestný trh so všetkými výsledkami sa nesmie počítať ako 2-cestný: remíza musí byť v legách.
    half = [ev for ev in events if "1h_h2h" in ev.markets]
    assert half, "záznam obsahuje trh 1. polčasu"
    for ev in half:
        assert "h2h" not in ev.markets or {role: quotes[0].price for role, quotes in ev.markets["h2h"].items()} != {
            role: quotes[0].price for role, quotes in ev.markets["1h_h2h"].items()}
        assert set(ev.markets["1h_h2h"]) == {"home", "draw", "away"}
    # Riadny čas (hokej/basketbal/hádzaná) je iný kľúč než víťaz vrátane predĺženia.
    regtime = [ev for ev in events if "h2h_regtime" in ev.markets]
    assert regtime, "záznam obsahuje 3-cestný výsledok"
    for ev in regtime:
        assert "h2h" not in ev.markets
        assert not testkit.surebets([ev], [testkit.rival(ev, "OtherBook", {"h2h": {"home": 9.9, "away": 9.9}})])
    # Futbal a hokej stále nevyvážajú totaly ani handicapy: hokejový rozsah (riadny čas vs. predĺženie)
    # nie je doložený a futbal zakazuje AGENTS.md. Tenis/basketbal teraz majú doložené gamy/body.
    assert not [key for ev in events if ev.sport in ("soccer", "icehockey")
                for key in ev.markets if "totals" in key or "_ah_" in key]
    # Čiarové rodiny sa nehádajú cez hranicu obdobia: tenis celozápasové gamy vs. setové gamy a basketbal
    # body zápasu (vč. predĺženia) vs. štvrtinové body sú rôzne kľúče, preto protihráč v inom období
    # nevytvorí príležitosť; ten istý kľúč s prehnaným kurzom ju vytvorí (kontrola, že kľúč je naozaj použitý).
    tennis = next(ev for ev in events if ev.sport == "tennis"
                  and any(k.startswith("games_totals_") for k in ev.markets)
                  and any(k.startswith("set") and "_games_totals_" in k for k in ev.markets))
    match_key = next(k for k in tennis.markets if k.startswith("games_totals_"))
    set_key = next(k for k in tennis.markets if k.startswith("set") and "_games_totals_" in k)
    ours = testkit.rival(tennis, "BookA", {match_key: {r: q[0].price for r, q in tennis.markets[match_key].items()}})
    assert not testkit.surebets([ours], [testkit.rival(tennis, "BookB", {set_key: {"over": 99.0, "under": 99.0}})])
    assert testkit.surebets([ours], [testkit.rival(tennis, "BookB", {match_key: {"over": 99.0, "under": 99.0}})])
    hoops = next(ev for ev in events if ev.sport == "basketball" and "pts_totals_164.5" in ev.markets
                 and "q2_pts_totals_38.5" in ev.markets)
    ours = testkit.rival(hoops, "BookA",
                         {"pts_totals_164.5": {r: q[0].price for r, q in hoops.markets["pts_totals_164.5"].items()}})
    assert not testkit.surebets([ours], [testkit.rival(hoops, "BookB",
                                  {"q2_pts_totals_38.5": {"over": 99.0, "under": 99.0}})])
    assert testkit.surebets([ours], [testkit.rival(hoops, "BookB",
                              {"pts_totals_164.5": {"over": 99.0, "under": 99.0}})])
    # Pozastavená remíza: trh so sémantikou bez ponúknutého výsledku sa vyradí, nie prepočíta na 2 cesty.
    snapshot = _live_snapshot(clock)
    target = next(m for m in snapshot["matches"] if m["super_sport_id"] == 16 and m["not_started"] is False)
    draw = next(sel for group in target["markets"] if group["event_group_id"] == "WINNER_3W_2W_2W_3U"
                for sel in group["selections"] if sel["label"] == "0")
    draw["betting_enabled"] = False
    source = HubSource(_Hub(live=snapshot), clock)
    store = OddsStore(clock=clock)
    batches = source.collect()
    for batch in batches:
        store.apply(batch)
    suspended, _ = bridge.export(store, INFO.bookmaker, True, now, SPORTS)
    # Trh s neponúknutou remízou sa vyradí; ak bol jediný, zmizne aj zápas – nikdy nie dvojcestný tip.
    event = next((ev for ev in suspended if ev.id.endswith(str(target["match_id"]))), None)
    assert event is None or "h2h" not in event.markets, event.markets
    if event is not None:
        assert not testkit.surebets([event], [testkit.rival(event, "OtherBook",
                                                            {"h2h": {"home": 9.9, "away": 9.9}})])
    live_batch = next(batch for batch in batches if batch.source == LIVE)
    assert any(market.status == SUSPENDED for fixture in live_batch.fixtures for market in fixture.markets), \
        "pozastavená remíza robí trh neporovnateľným"
    # Predzápasové ceny sú v store, ale zdroj je nepoužiteľný -> do arbitráže nevstúpia.
    assert testkit.prices(store, INFO.bookmaker, False, now, SPORTS) == {}
    # Staré potvrdenie: tie isté zápasy o hodinu neskôr už nemajú kurz.
    assert testkit.prices(store, INFO.bookmaker, True, now + 3600, SPORTS) == {}


def test_equivalence_with_legacy_source():
    """Nad tými istými záznamami dá nová cesta rovnaké kurzy pre trhy, ktoré starý provider poznal."""
    now = time.time()
    clock = _fresh(now)
    rx = _live_receiver(clock)
    try:
        snapshot = rx.snapshot_json()
        source, store = HubSource(rx, clock), OddsStore(clock=clock)
        for batch in source.collect():
            store.apply(batch)
    finally:
        rx.stop()
    new = testkit.prices(store, INFO.bookmaker, True, now, SPORTS)
    sports = sorted({mapping.SPORTS[match["super_sport_id"]] for match in snapshot["matches"]
                     if match["super_sport_id"] in mapping.SPORTS})
    legacy = parse_snapshot(snapshot, sports)
    assert legacy, "legacy provider musí na zázname niečo nájsť"
    compared, partial = 0, 0
    for event in legacy:
        fixture_id = event.id.split(":", 1)[1]
        for key, outcomes in event.markets.items():
            if set(outcomes) not in ({"home", "draw", "away"}, {"home", "away"}):
                # Legacy vyviezol len časť trhu (pozastavený výber); nová cesta taký trh vyradí ako
                # neporovnateľný, preto sa neporovnáva.
                partial += 1
                continue
            assert fixture_id in new, (fixture_id, key, new.keys())
            for role, quotes in outcomes.items():
                price = new[fixture_id][key][role]
                assert price == quotes[0].price, (fixture_id, key, role, price, quotes[0].price)
                compared += 1
    assert compared >= 40, f"porovnalo sa len {compared} kurzov (čiastočných trhov {partial})"
    # Nová cesta navyše zbiera trhy, ktoré starý provider nemal (polčas, dvojitá šanca, hádzaná).
    extra = {key for fixture in new.values() for key in fixture} - {"h2h", "h2h_regtime"}
    assert extra, "nová cesta má mať aj trhy, ktoré legacy provider nemal"
    # Identita a rodina zostávajú rovnaké, takže staré tipy sa nerozbijú.
    assert INFO.bookmaker == "TipsportSK" and INFO.family == "Tipsport"


def test_export_serves_the_contract():
    """Receiver vystaví `/odds/v1` a scanner cezňho dostane tú istú dávku ako v procese."""
    now = time.time()
    clock = _fresh(now)
    rx = _live_receiver(clock)
    try:
        export = HubExport(rx, clock)
        status, sources = export.respond("/odds/v1/sources", {})
        assert status == 200 and {"bookmaker": INFO.bookmaker, "source": LIVE} in sources, sources
        status, snapshot = export.respond("/odds/v1/changes",
                                          {"bookmaker": INFO.bookmaker, "source": LIVE, "epoch": "", "after": ""})
        assert status == 200 and snapshot["kind"] == "snapshot" and snapshot["fixtures"], snapshot.keys()
        assert snapshot["health"]["usable"] is True
        status, delta = export.respond("/odds/v1/changes",
                                       {"bookmaker": INFO.bookmaker, "source": LIVE,
                                        "epoch": snapshot["epoch"], "after": str(snapshot["seq"])})
        assert status == 200 and delta["kind"] == "delta" and delta["after"] == snapshot["seq"], delta
        assert export.respond("/odds/v1/unknown", {})[0] == 404
    finally:
        rx.stop()


def test_prematch_export_readers():
    """CDP má vlastný prúd; predvolený prijímač si zachováva svoju adresu a diagnostiku."""
    from unittest.mock import patch
    from ...ingestion import wire
    from ...ingestion.tests import Loopback
    from . import tests_cdp_source as cdp
    from .cdp_source import SOURCE

    now = cdp.CAPTURE_AT
    source = cdp.CaptureSource(clock=lambda: now)
    assert source.accept(cdp._detail(now, started=now - 1, start=now + 7200)) is None
    store = OddsStore(clock=lambda: now)
    testkit.pump(source, store)
    with patch.object(config, "TIPSPORT_SK_LIVE_URL", "https://receiver.invalid"), \
            patch.object(config, "INGEST_REMOTE", {}):
        receiver = registry.build(INFO.key)
    remote = registry.build_remote(INFO.key, "https://remote.invalid", "")
    assert receiver.status()["collector"] == "https://receiver.invalid"
    assert remote.url == "https://remote.invalid" and "collector" not in remote.status()
    receiver._http = Loopback(OddsStore(clock=lambda: now))
    assert not receiver.collect() and not receiver.ready(False)
    batches = [b for reader in (receiver, remote) for b in testkit.reader_replay(reader, store, SOURCE)]
    assert testkit.batch_digest(batches) == "6441edae269498c64b18186ef49563b4e1291c6be9ca725f565ca0f58cbd61e7"
    assert all(isinstance(reader, wire.BaseChromeAdapter) for reader in (receiver, remote))


def test_off_blocks_runner():
    testkit.assert_runner_blocked(INFO.key)


def test_from_config_defaults_to_receiver_and_honours_explicit_export():
    from unittest.mock import patch

    with patch.object(config, "TIPSPORT_SK_LIVE_URL", "https://receiver.invalid/"), \
            patch.object(config, "CDP_GATEWAY_URL", "https://gateway.invalid"), \
            patch.object(config, "INGEST_REMOTE", {}):
        assert TipsportAdapter.from_config(INFO).url == build().url == "https://receiver.invalid"
        with patch.dict(config.INGEST_REMOTE, {INFO.key: "https://export.invalid/"}):
            assert TipsportAdapter.from_config(INFO).url == "https://export.invalid"
            # Runner volá pri presmerovaní build_remote(); lokálna továreň patrí prijímaču.
            assert build().url == "https://receiver.invalid"
        with patch.dict(config.INGEST_REMOTE, {INFO.key: "https://one.invalid/ | https://two.invalid/"}):
            assert TipsportAdapter.from_config(INFO).url == "https://one.invalid|https://two.invalid"


def test_from_config_rejects_empty_explicit_export():
    from unittest.mock import patch

    for value in ("", " \t", "|", " / | // ", None, 42):
        with patch.object(config, "INGEST_REMOTE", {INFO.key: value}):
            try:
                TipsportAdapter.from_config(INFO)
            except registry.AdapterUnavailable:
                continue
            raise AssertionError("Prázdny explicitný export musí zablokovať vytvorenie čítača")


def test_build_from_config():
    """`build()` postaví adaptér z configu bez siete a vypne starý LIVE provider scannera."""
    adapter = TipsportAdapter(INFO, config.TIPSPORT_SK_LIVE_URL)
    assert adapter.info is INFO and adapter.url == config.TIPSPORT_SK_LIVE_URL.rstrip("/")
    made = build()
    assert isinstance(made, TipsportAdapter) and made.url == config.TIPSPORT_SK_LIVE_URL.rstrip("/")
    assert made.status()["error"] is None and made.status()["collector"] == made.url
    assert registry.replaced(("tipsport",)) == {"provider:tipsport-sk-live"}
    assert registry.infos()["tipsport"].family == "Tipsport"
    assert made.refresh("1") is False       # vzdialený režim nevie overiť zápas pred odoslaním


# ------------------------------------------------------------------ pomocníci

def _live_snapshot(clock: _Clock) -> dict:
    """LIVE snímka receivera nad zaznamenanými dátami (rovnaký tvar ako `FeedReceiver.snapshot_json`)."""
    rx = _live_receiver(clock)
    try:
        return json.loads(json.dumps(rx.snapshot_json()))
    finally:
        rx.stop()


def test_fuzz_mapping_and_native_detail_regressions():
    from ...ingestion.contract import ContractError, bad_markets, fixture_problems
    from . import native_detail

    at = 1797158000.0
    # 1. Invalid odds: Inf, NaN, 10**400 must never crash or emit price=Inf
    for bad_odd in (float("inf"), float("-inf"), float("nan"), 10**400, 1.0, 0, -2.0, True):
        sel = mapping.selection({"opp_id": 1, "label": "1", "name": "H", "odd": bad_odd, "betting_enabled": True}, None)
        assert sel.price is None, (bad_odd, sel.price)

    # 2. sport() must not crash on inf/nan/10**400 or accept bool
    assert mapping.sport(float("inf"))[0] is None
    assert mapping.sport(True)[0] is None
    assert mapping.sport(10**400)[0] is None

    # 3. Missing/empty match_id raises ContractError
    for bad_m in ({}, {"match_id": None}, {"match_id": ""}):
        try:
            mapping.fixture(bad_m, live=False, confirmed_at=at, max_age=300.0, complete=True, transport="CDP")
            assert False, f"expected ContractError for {bad_m}"
        except ContractError:
            pass

    # 4. Non-finite updated_at, non-iterable markets/selections/event_stat_ids, bad source, dup/empty ids
    match = {
        "match_id": 8485447, "name": "Home - Away", "super_sport_id": 16,
        "event_stat_ids": None, "event_table_groups": 123,
        "markets": [
            None,
            {"event_id": "", "name": "Bad", "event_group_id": "WINNER_3W-1/1", "selections": []},
            {"event_id": None, "name": "Bad2", "event_group_id": "WINNER_3W-1/1", "selections": []},
            {"event_id": 1001, "name": "Výsledok zápasu", "event_group_id": "WINNER_3W-1/1",
             "source": "not-dict",
             "selections": [
                 None,
                 {"opp_id": 10, "label": "1", "name": "Home", "odd": float("inf"), "betting_enabled": True, "updated_at": float("nan")},
                 {"opp_id": 10, "label": "0", "name": "Draw", "odd": 3.0, "betting_enabled": True, "updated_at": float("inf")},
                 {"opp_id": "", "label": "2", "name": "Away", "odd": 3.5, "betting_enabled": True, "updated_at": 10**400},
             ]},
            {"event_id": 1001, "name": "Dup market", "event_group_id": "WINNER_3W-1/1", "selections": 123},
        ],
    }
    fx = mapping.fixture(match, live=False, confirmed_at=at, max_age=300.0, complete=True, transport="CDP")
    assert fixture_problems(fx) == [], fixture_problems(fx)
    assert bad_markets(fx) == {}, bad_markets(fx)
    assert fx.observed_at == 0.0
    assert len(fx.markets) == 1 and fx.markets[0].semantics is None

    # 5. native_detail.parse_detail must not emit NaN/Inf or crash with OverflowError on 10**400 odd
    detail_body = {
        "match": {
            "id": 999, "nameFull": "A - B", "superSportId": 16, "competitionId": 1,
            "eventTables": [{
                "id": "t1", "eventStatId": "WINNER_3W-1/1", "name": "Výsledok zápasu",
                "boxes": [{"id": "b1", "cells": [
                    {"id": 1, "eventId": 10, "oppNumber": "1", "name": "A", "odd": float("inf"), "active": True},
                    {"id": 2, "eventId": 10, "oppNumber": "2", "name": "B", "odd": 10**400, "active": True},
                ]}],
            }],
        }
    }
    _mid, row = native_detail.parse_detail(detail_body, at)
    assert all(s["odd"] is None for m in row["markets"] for s in m["selections"])


def test_offer_views_respect_coded_known_and_fail_closed_on_conflict():
    """Regresia (#47): ponukové pohľady DRAW_NO_BET / WINNER_FIRST_GAME_PART musia v 2. priechode
    rešpektovať `known` z kódovaného 1/0/2 trhu (žiadne prehodenie strán v rámci jedného zápasu)
    a pri rozpore alebo neúplnom `known` zlyhať uzavreto namiesto tichého pádu na `teams`."""
    # 1. Kódovaný trh má 1=Beta, 2=Alpha napriek hlavičke „Alpha - Beta“ -> DNB a 1H musia zhodne Beta=home, Alpha=away
    fx_coded = mapping.fixture({
        "match_id": "999", "super_sport_id": 16, "name": "Alpha - Beta",
        "markets": [
            {"event_id": "m1", "event_group_id": "WINNER_WHOLE_MATCH", "name": "Výsledok zápasu", "selections": [
                {"opp_id": "1", "label": "1", "name": "Beta", "odd": 2.1, "betting_enabled": True},
                {"opp_id": "2", "label": "0", "name": "Remíza", "odd": 3.3, "betting_enabled": True},
                {"opp_id": "3", "label": "2", "name": "Alpha", "odd": 3.5, "betting_enabled": True},
            ]},
            {"event_id": "m2", "event_group_id": "WINNER_FIRST_GAME_PART", "name": "", "selections": [
                {"opp_id": "4", "label": "Beta", "name": "Beta", "odd": 2.5, "betting_enabled": True},
                {"opp_id": "5", "label": "Remíza", "name": "Remíza", "odd": 2.2, "betting_enabled": True},
                {"opp_id": "6", "label": "Alpha", "name": "Alpha", "odd": 3.8, "betting_enabled": True},
            ]},
            {"event_id": "m3", "event_group_id": "DRAW_NO_BET", "name": "", "selections": [
                {"opp_id": "7", "label": "Beta", "name": "Beta", "odd": 1.6, "betting_enabled": True},
                {"opp_id": "8", "label": "Alpha", "name": "Alpha", "odd": 2.3, "betting_enabled": True},
            ]},
        ],
    }, live=False, confirmed_at=1_700_000_000.0, max_age=60.0, complete=False, transport="cdp")
    by_id = {m.id: m for m in fx_coded.markets}
    for mid in ("m1", "m2", "m3"):
        roles = {s.name: s.role for s in by_id[mid].selections}
        assert by_id[mid].semantics is not None, mid
        assert roles["Beta"] == "home" and roles["Alpha"] == "away", (mid, roles)
    assert {s.name: s.role for s in by_id["m2"].selections}["Remíza"] == "draw"

    # 2. Rozpor dvoch kódovaných trhov (`known` dostane `None`) -> DNB aj 1H zlyhajú uzavreto (nikdy nepadnú na teams)
    fx_conflict = mapping.fixture({
        "match_id": "998", "super_sport_id": 16, "name": "Alpha - Beta",
        "markets": [
            {"event_id": "m1a", "event_group_id": "WINNER_WHOLE_MATCH", "name": "Výsledok zápasu", "selections": [
                {"opp_id": "1", "label": "1", "name": "Alpha", "odd": 2.1, "betting_enabled": True},
                {"opp_id": "2", "label": "0", "name": "Remíza", "odd": 3.3, "betting_enabled": True},
                {"opp_id": "3", "label": "2", "name": "Beta", "odd": 3.5, "betting_enabled": True},
            ]},
            {"event_id": "m1b", "event_group_id": "WINNER_3W-1/1", "name": "Výsledok zápasu", "selections": [
                {"opp_id": "11", "label": "1", "name": "Beta", "odd": 2.1, "betting_enabled": True},
                {"opp_id": "12", "label": "0", "name": "Remíza", "odd": 3.3, "betting_enabled": True},
                {"opp_id": "13", "label": "2", "name": "Alpha", "odd": 3.5, "betting_enabled": True},
            ]},
            {"event_id": "m2", "event_group_id": "WINNER_FIRST_GAME_PART", "name": "", "selections": [
                {"opp_id": "4", "label": "Alpha", "name": "Alpha", "odd": 2.5, "betting_enabled": True},
                {"opp_id": "5", "label": "Remíza", "name": "Remíza", "odd": 2.2, "betting_enabled": True},
                {"opp_id": "6", "label": "Beta", "name": "Beta", "odd": 3.8, "betting_enabled": True},
            ]},
            {"event_id": "m3", "event_group_id": "DRAW_NO_BET", "name": "", "selections": [
                {"opp_id": "7", "label": "Alpha", "name": "Alpha", "odd": 1.6, "betting_enabled": True},
                {"opp_id": "8", "label": "Beta", "name": "Beta", "odd": 2.3, "betting_enabled": True},
            ]},
        ],
    }, live=False, confirmed_at=1_700_000_000.0, max_age=60.0, complete=False, transport="cdp")
    c_by = {m.id: m for m in fx_conflict.markets}
    assert c_by["m2"].semantics is None and c_by["m3"].semantics is None

    # 3. Priamy test `_offer_name_roles` pri čiastočnom alebo rozpornom `known`
    assert mapping.classify("soccer", "DRAW_NO_BET", "DRAW_NO_BET", ["Alpha", "Beta"],
                            known={"Alpha": None, "Beta": "away"}, teams=("Alpha", "Beta"))[0] is None
    assert mapping.classify("soccer", "DRAW_NO_BET", "DRAW_NO_BET", ["Alpha", "Beta"],
                            known={"Alpha": "home"}, teams=("Alpha", "Beta"))[0] is None
    assert mapping.classify("soccer", "WINNER_FIRST_GAME_PART", "WINNER_FIRST_GAME_PART",
                            ["Alpha", "Remíza", "Beta"], known={"Alpha": "home", "Beta": "away"},
                            teams=("Alpha", "Beta"))[0] is None

    # 4. Rozpor hlavičky `native_teams` bez kódovaného trhu -> zlyhá uzavreto
    fx_hdr_conflict = mapping.fixture({
        "match_id": "996", "super_sport_id": 16, "name": "Alpha - Beta",
        "native_teams": [("Beta", "1"), ("Alpha", "2")],
        "markets": [
            {"event_id": "m3", "event_group_id": "DRAW_NO_BET", "name": "", "selections": [
                {"opp_id": "7", "label": "Alpha", "name": "Alpha", "odd": 1.6, "betting_enabled": True},
                {"opp_id": "8", "label": "Beta", "name": "Beta", "odd": 2.3, "betting_enabled": True},
            ]},
        ],
    }, live=False, confirmed_at=1_700_000_000.0, max_age=60.0, complete=False, transport="cdp")
    assert fx_hdr_conflict.identity_conflict is True and fx_hdr_conflict.markets[0].semantics is None

    # 5. Samostatný ponukový pohľad (bez kódovaného trhu, čistá hlavička) stále použije `teams`
    fx_solo = mapping.fixture({
        "match_id": "997", "super_sport_id": 16, "name": "Alpha - Beta",
        "markets": [
            {"event_id": "m2", "event_group_id": "WINNER_FIRST_GAME_PART", "name": "", "selections": [
                {"opp_id": "4", "label": "Alpha", "name": "Alpha", "odd": 2.5, "betting_enabled": True},
                {"opp_id": "5", "label": "Remíza", "name": "Remíza", "odd": 2.2, "betting_enabled": True},
                {"opp_id": "6", "label": "Beta", "name": "Beta", "odd": 3.8, "betting_enabled": True},
            ]},
            {"event_id": "m3", "event_group_id": "DRAW_NO_BET", "name": "", "selections": [
                {"opp_id": "7", "label": "Alpha", "name": "Alpha", "odd": 1.6, "betting_enabled": True},
                {"opp_id": "8", "label": "Beta", "name": "Beta", "odd": 2.3, "betting_enabled": True},
            ]},
        ],
    }, live=False, confirmed_at=1_700_000_000.0, max_age=60.0, complete=False, transport="cdp")
    for m in fx_solo.markets:
        assert m.semantics is not None
        roles = {s.name: s.role for s in m.selections}
        assert roles["Alpha"] == "home" and roles["Beta"] == "away", (m.id, roles)


def test_named_period_lru_cache_equivalence() -> None:
    """Overí, že `_named_period` s `lru_cache(maxsize=512)` vracia nemenné a zhodné výsledky."""
    mapping._named_period.cache_clear()
    info0 = mapping._named_period.cache_info()
    assert info0.maxsize == 512 and info0.hits == 0
    cases = [
        ("WINNER_3W", "Výsledok 1. polčasu", "soccer", "half1", 3),
        ("WINNER_3W", "Výsledok 2. polčasu", "handball", "half2", 3),
        ("WINNER_3W", "Výsledok 3. štvrtiny", "basketball", "quarter3", 3),
        ("WINNER_3W", "Výsledok 2. tretiny", "icehockey", "period2", 3),
        ("WINNER_3W", "Výsledok 1. polčasu", "tennis", None, -1),
        ("WINNER_2W", "Víťaz 4. setu", "tennis", "set4", 2),
        ("WINNER_2W", "Víťaz 1. setu", "soccer", None, -1),
        ("WINNER_2W", "Neznáma tabuľka", "tennis", None, None),
        ("TOTALS", "Víťaz 1. setu", "tennis", None, None),
        ("WINNER_3W", "", "soccer", None, None),
    ]
    first = [mapping._named_period(fam, name, sport) for fam, name, sport, _, _ in cases]
    second = [mapping._named_period(fam, name, sport) for fam, name, sport, _, _ in cases]
    assert first == second
    for (fam, name, sport, period, way), rules in zip(cases, first):
        if way is None:
            assert rules is None, (fam, name, sport, rules)
        elif way == -1:
            assert rules == (), (fam, name, sport, rules)
        else:
            assert isinstance(rules, tuple) and rules
            assert rules[0].semantics.period == period and rules[0].semantics.way == way
    info1 = mapping._named_period.cache_info()
    assert info1.hits >= len(cases) and info1.misses == len(cases)


def run() -> None:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
    print(f"{INFO.bookmaker} adaptér: OK – {len(tests)} testov")


if __name__ == "__main__":
    run()
