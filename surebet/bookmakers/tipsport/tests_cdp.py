"""Testy CDP cesty Tipsportu – offline, bez siete, nad zaznamenanými odpoveďami.

Spúšťa ich `python -m surebet.tests` (registry nájde `tests_*.py` s `run()`) aj samostatne
`python -m surebet.bookmakers.tipsport.tests_cdp`. Vstup ide tou istou cestou ako za behu:
upload zberača -> `cdp_source.CaptureSource` -> kontrakt -> `OddsStore` -> `bridge` -> arbitráž.

Tvary uploadov sú tie z `tools/bet365-cdp/tipsport.mjs` (GET: `body=None`, nosičom je `data`).
"""
from __future__ import annotations

import json
import tempfile
import time

from ...ingestion import bridge, locks, testkit
from ...ingestion.adapter import Item as _Item
from ...ingestion.store import OddsStore
from ...ingestion.wire import RemoteAdapter
from ...tipsport_feed.source import RECORDED_DIR
from . import INFO
from .cdp_source import HOSTS, SITE, SOURCE, CaptureSource

ORIGIN = "https://www.tipsport.sk"
DETAIL_URL = f"{ORIGIN}/rest/offer/v3/matches/8424987?fromResults=false"
LIST_URL = f"{ORIGIN}/rest/offer/v2/offer?limit=1000"
CAPTURE_AT = 1793867710.0
DETAIL_PATH = "/rest/offer/v3/matches/8424987"
EID = "8424987"


def _load(*parts: str) -> dict:
    return json.loads((RECORDED_DIR.joinpath(*parts)).read_text(encoding="utf-8"))


def _detail(at: float = CAPTURE_AT + 1.0, via: str | None = None) -> dict:
    return {"url": DETAIL_URL, "host": "www.tipsport.sk", "body": None,
            "data": _load("prematch", "match_detail_8424987.json"), "captured_at": at, "via": via}


def _list(name: str = "supersport_20.json", at: float = CAPTURE_AT + 2.0) -> dict:
    return {"url": LIST_URL, "host": "www.tipsport.sk", "body": None,
            "data": _load("prematch", "offers", name), "captured_at": at, "via": None}


def _clock(at: float = CAPTURE_AT + 10.0):
    return lambda: at


def _rebase(data: dict, start: float) -> dict:
    """Záznam posunutý do budúcnosti: zápas so začiatkom `start` (inak ho odreže čistenie starých)."""
    from datetime import datetime, timedelta, timezone
    moment = datetime.fromtimestamp(start, tz=timezone(timedelta(hours=1)))
    stamp = moment.strftime("%Y-%m-%dT%H:%M:%S.000+01:00")
    out = json.loads(json.dumps(data))
    match = out.get("match")
    if isinstance(match, dict):
        match["dateClosed"] = stamp
        for table in match.get("eventTables") or ():
            for box in table.get("boxes") or ():
                for cell in box.get("cells") or ():
                    if isinstance(cell, dict):
                        cell["dateClosed"] = stamp
        return out
    def walk(node):
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            if "nameFull" in node and "id" in node:
                node["dateClosed"] = stamp
            for value in node.values():
                walk(value)
    walk(out)
    return out


def _fresh(now: float) -> dict:
    """Detail, ktorý sa práve hral o dve hodiny – pre testy, ktoré idú do arbitráže v reálnom čase."""
    item = _detail(at=now)
    item["data"] = _rebase(item["data"], now + 7200.0)
    return item


def _fresh_list(now: float) -> dict:
    """Ponuka posunutá do budúcnosti (inak by čistenie starých zápasov odrezalo všetky)."""
    item = _list(at=now)
    item["data"] = _rebase(item["data"], now + 7200.0)
    return item


# ------------------------------------------------------------------------------- syntetický bulk pohľad
BULK_URL = f"{ORIGIN}/rest/offer/v3/offer?limit=3000"
BULK_VIEW = "SYNTH_ASIAN_TOTAL_25"


def _stamp(moment: float) -> str:
    from datetime import datetime, timedelta, timezone
    return datetime.fromtimestamp(moment, tz=timezone(timedelta(hours=1))).strftime("%Y-%m-%dT%H:%M:%S.000+01:00")


def _bulk(view: str = BULK_VIEW, at: float = CAPTURE_AT + 3.0, eids: tuple[str, ...] = (EID, "9555001"),
          odd: float = 1.9, start: float | None = None, via: str | None = None) -> dict:
    """SYNTETICKÉ telo `POST /rest/offer/v3/offer` (žiadny záznam z reálnej stránky).

    Tvar je z archívneho zberača: telo `refreshBulkView` (`tipsport.js:876-940`) a odpoveď
    `offerSuperSports[].tabs[].offerCompetitionAnnuals[].matches[].oppRows[].oppsTab[]` s `oppHeaders`
    (`tipsport.js:377-398`). Meno pohľadu je `SYNTH_…`, aby sa syntetický trh nedal zameniť za reálny.
    """
    when = _stamp(start) if start is not None else "2026-11-05T20:00:00.000+01:00"
    matches = [{"id": int(eid), "url": f"/kurzy/zapas/a-b/{eid}", "dateClosed": when,
                "participantHome": "Viborg Ž", "participantVisiting": "Esbjerg Ž",
                "oppRows": [{"oppsTab": [
                    {"id": 990001, "eventId": 990000, "type": "o", "label": "Viac ako 25.5", "odd": odd,
                     "bettingEnabled": True},
                    {"id": 990002, "eventId": 990000, "type": "u", "label": "Menej ako 25.5", "odd": odd,
                     "bettingEnabled": True}]}]} for eid in eids]
    data = {"offerSuperSports": [{"id": {"superSportId": 20}, "name": "Hádzaná", "tabs": [{
        "matchView": view, "offerCompetitionAnnuals": [{"name": "Liga", "oppHeaders": ["viac", "menej"],
                                                        "matches": matches}]}]}]}
    return {"url": BULK_URL, "host": "www.tipsport.sk",
            "body": json.dumps({"matchView": view, "sports": [20]}), "data": data, "captured_at": at, "via": via}


def _fixture(src: CaptureSource, eid: str = EID):
    batch, = src.collect()
    return next(fx for fx in batch.fixtures if fx.id == eid)


# ------------------------------------------------------------------------------- zber a mapovanie
def test_cdp_accepts_detail_and_list_into_one_snapshot():
    src = CaptureSource(clock=_clock())
    assert src.accept(_detail()) is None
    assert src.accept(_list()) is None
    batches = src.collect()
    assert len(batches) == 1, "jeden zdroj = jedna dávka"
    batch = batches[0]
    assert (batch.bookmaker, batch.source) == (INFO.bookmaker, SOURCE) == ("TipsportSK", "prematch-cdp")
    assert batch.kind == "snapshot" and batch.health.usable
    assert all(not fx.live for fx in batch.fixtures), "LIVE patrí receiveru, nie tomuto zdroju"
    detail = next(fx for fx in batch.fixtures if fx.id == EID)
    assert detail.complete and detail.max_age == 300.0 and detail.confirmed_at == CAPTURE_AT + 1.0
    assert len(detail.markets) == 14 and sum(len(m.selections) for m in detail.markets) == 40
    assert detail.sport == "handball" and detail.competition_id == "9703"
    overview = [fx for fx in batch.fixtures if fx.id != EID]
    assert overview and all(not fx.complete for fx in overview) and len(overview) == 20
    assert src.status()["detailed"] == 1 and src.status()["listed"] == 21


def test_cdp_matches_native_hub_ids_and_prices():
    """CDP cesta musí dať tie isté identity a kurzy ako natívna vetva (inak most zápasy nespája)."""
    from . import tests as native

    src = CaptureSource(clock=_clock())
    src.accept(_detail())
    cdp = _fixture(src)
    body, at = _load("prematch", "match_detail_8424987.json"), CAPTURE_AT + 1.0
    rows = native._prematch_fixtures("prematch/match_detail_8424987.json", "detail")
    ref = next(fx for fx in rows if fx.id == EID)
    assert cdp.id == ref.id and cdp.home == ref.home and cdp.away == ref.away
    assert [m.id for m in cdp.markets] == [m.id for m in ref.markets]
    assert {(m.id, s.id, s.price) for m in cdp.markets for s in m.selections} == {
        (m.id, s.id, s.price) for m in ref.markets for s in m.selections}
    assert body["match"]["id"] == int(EID) and at == cdp.confirmed_at


def test_cdp_role_ids_come_from_the_same_native_detail():
    from ...ingestion.contract import from_json, to_json

    src = CaptureSource(clock=_clock())
    assert src.accept(_detail()) is None
    (fx,) = from_json(to_json(src.collect()[0])).fixtures
    event = bridge.native_event(fx, INFO.bookmaker, SOURCE)
    assert event is not None and event.participant_ids == ("team:36207", "team:45703")

    bad = _detail(CAPTURE_AT + 2)
    match = bad["data"]["match"]
    match["homeParticipants"], match["visitingParticipants"] = match["visitingParticipants"], match["homeParticipants"]
    match["homeParticipants"][0].pop("entityTeamId")
    assert src.accept(bad) is None
    (updated,) = src.collect()[0].fixtures
    assert updated.identity_conflict and updated.participant_ids is None
    assert len(updated.markets) == len(fx.markets)

    chance = _detail(CAPTURE_AT + 3, via="chance")
    chance["data"]["match"]["homeParticipants"][0]["entityTeamId"] = 9
    mirrored = CaptureSource(clock=_clock())
    assert mirrored.accept(chance) is None
    (from_chance,) = mirrored.collect()[0].fixtures
    assert from_chance.participant_ids is None and from_chance.markets


def test_cdp_requeue_older_capture_never_overwrites():
    src = CaptureSource(clock=_clock())
    assert src.accept(_detail(at=CAPTURE_AT + 100.0)) is None
    newer = _detail(at=CAPTURE_AT + 200.0)
    newer["data"]["match"]["eventTables"][0]["boxes"][0]["cells"][0]["odd"] = 9.9
    assert src.accept(newer) is None
    older = _detail(at=CAPTURE_AT + 150.0)
    older["data"]["match"]["eventTables"][0]["boxes"][0]["cells"][0]["odd"] = 1.01
    assert src.accept(older) is None, "starší capture sa zahodí ticho, nie ako chyba"
    fx = _fixture(src)
    prices = {s.id: s.price for m in fx.markets for s in m.selections}
    assert 9.9 in prices.values() and 1.01 not in prices.values()
    assert fx.confirmed_at == CAPTURE_AT + 200.0
    assert src.status()["last_accept_at"] == CAPTURE_AT + 200.0, \
        "starší capture nesmie posunúť horizont prunovania dozadu"


def test_cdp_pruned_last_event_is_removed_in_delta():
    """Keď čistenie odreže posledný zápas, `collect` musí aj tak vydať dávku s `removed` – inak
    zápas ostane v store navždy."""
    clock = {"now": CAPTURE_AT + 10.0}
    src = CaptureSource(clock=lambda: clock["now"])
    assert src.accept(_detail()) is None
    assert [fx.id for fx in src.collect()[0].fixtures] == [EID]
    clock["now"] = CAPTURE_AT + 3 * 86400.0
    assert src.accept(_detail(at=clock["now"])) is None, "starý zápas sa prijme, ale hneď padne v čistení"
    batch, = src.collect()
    assert batch.kind == "delta" and batch.removed == (EID,) and not batch.fixtures
    assert not src._listed and not src._details
    assert src.collect()[0].removed == (), "po výmaze už nie je čo odstraňovať"


def test_cdp_rejects_bad_uploads():
    src = CaptureSource(clock=_clock())
    assert src.accept({"url": "https://www.tipsport.sk/other", "host": "www.tipsport.sk", "body": None,
                       "data": {}, "captured_at": CAPTURE_AT}) == "unknown_url"
    assert src.accept({"url": DETAIL_URL, "host": "example.com", "body": None, "data": {},
                       "captured_at": CAPTURE_AT}) == "unknown_url"
    assert src.accept({"url": DETAIL_URL, "host": "www.tipsport.sk", "body": None,
                       "data": "nie json", "captured_at": CAPTURE_AT}) == "not_json"
    assert src.accept({"url": DETAIL_URL, "host": "www.tipsport.sk", "body": None,
                       "data": _load("prematch", "match_detail_8424987.json"), "captured_at": CAPTURE_AT,
                       "via": "iná"}) == "unknown_via"
    assert src.accept({"url": LIST_URL, "host": "www.tipsport.sk", "body": None, "data": _load(
        "prematch", "offers", "supersport_20.json"), "captured_at": CAPTURE_AT, "via": "chance"}) == "chance_list"
    # telo detailu o inom zápase než v URL = zámena identity
    other = _detail()
    other["data"] = json.loads(json.dumps(other["data"]))
    other["data"]["match"]["id"] = 1111
    assert src.accept(other) == "identity_mismatch"
    assert src.status()["rejected"]["identity_mismatch"] == 1


def test_cdp_trimmed_detail_rejected_trimmed_list_registers_metadata():
    """`trimDetail` zahadzuje superSportId/competitionId; `trimList` bunky – zoznam sa nesmie ticho vypustiť."""
    trimmed = _detail()
    trimmed["data"] = {"match": {"id": 8424987, "nameFull": "Viborg - Esbjerg",
                                 "eventTables": [{"id": "t1", "boxes": [{"cells": [{"id": 1, "eventId": 2,
                                                                                      "odd": 2.0}]}]}]}}
    src = CaptureSource(clock=_clock())
    assert src.accept(trimmed) == "trimmed_detail"
    assert not src.collect()
    listing = _list()
    listing["data"] = json.loads(json.dumps(listing["data"]))
    for annual in listing["data"]["offerSuperSports"][0]["tabs"][0]["offerCompetitionAnnuals"]:
        for match in annual["matches"]:
            for row in match["oppRows"]:
                row["oppsTab"] = [{"label": "1", "odd": 1.8, "bettingEnabled": True}]
    assert src.accept(listing) is None
    fixtures = src.collect()[0].fixtures
    assert len(fixtures) == 21 and all(not fx.markets and not fx.complete for fx in fixtures)
    assert all(fx.start is not None and fx.sport == "handball" for fx in fixtures), "meta zostáva čitateľná"
    wanted = src.plan(CAPTURE_AT + 20.0)["wanted"]
    assert len(wanted) == 21, "bez cien si plán vypýta detail každého zápasu"


def test_cdp_bulk_view_parses_native_identity_and_keeps_every_cell():
    """Syntetický bulk pohľad: trh má identitu pohľadu a buniek, nie odhadnutý význam."""
    src = CaptureSource(clock=_clock())
    assert src.accept(_bulk()) is None
    status = src.status()
    assert status["bulk_views"] == {BULK_VIEW: CAPTURE_AT + 3.0}
    assert status["bulk_markets"] == 2 and status["bulk_only"] == 2
    batch, = src.collect()
    known = next(fx for fx in batch.fixtures if fx.id == EID)
    market = next(m for m in known.markets if m.id.startswith(f"{BULK_VIEW}/"))
    assert market.type_id == BULK_VIEW and market.status == "open"
    assert market.semantics is None and market.note.startswith(f"bulk view {BULK_VIEW}")
    assert (market.confirmed_at, market.max_age) == (CAPTURE_AT + 3.0, 300.0)
    assert [(s.id, s.price, s.role) for s in market.selections] == [("990001", 1.9, None), ("990002", 1.9, None)]
    assert market.transport == "CDP:v3/offer" and market.extra["view"] == BULK_VIEW
    assert not known.complete, "bulk nikdy netvrdí complete"
    stranger = next(fx for fx in batch.fixtures if fx.id == "9555001")
    assert (stranger.sport, stranger.home, stranger.away) == ("handball", "Viborg Ž", "Esbjerg Ž")
    assert not stranger.complete and len(stranger.markets) == 1, "neznámy zápas sa z bulk doplní, nie stratí"


def test_cdp_bulk_older_capture_never_overwrites_newer():
    src = CaptureSource(clock=_clock())
    assert src.accept(_bulk(at=CAPTURE_AT + 5.0, odd=1.9)) is None
    assert src.accept(_bulk(at=CAPTURE_AT + 4.0, odd=9.9)) is None, "starší capture sa prijme, ale nezapíše"
    fx = _fixture(src)
    assert [s.price for m in fx.markets for s in m.selections] == [1.9, 1.9]
    assert fx.confirmed_at == CAPTURE_AT + 5.0
    assert src.status()["bulk_views"] == {BULK_VIEW: CAPTURE_AT + 5.0}


def test_cdp_bulk_newer_reply_without_row_removes_that_view_market():
    src = CaptureSource(clock=_clock())
    assert src.accept(_bulk(at=CAPTURE_AT + 3.0)) is None
    assert src._fixture(EID, CAPTURE_AT + 10.0).markets
    assert src.accept(_bulk(at=CAPTURE_AT + 4.0, eids=("9555001",))) is None
    assert not src._fixture(EID, CAPTURE_AT + 10.0).markets, "novšia odpoveď pohľadu riadok zápasu nemá = trh zmizol"
    assert src.status()["bulk_markets"] == 1
    assert src.accept(_bulk(at=CAPTURE_AT + 3.5)) is None, "staršia odpoveď trh nevráti"
    assert not src._fixture(EID, CAPTURE_AT + 10.0).markets and src.status()["bulk_markets"] == 1


def test_cdp_newer_detail_supersedes_older_bulk_and_old_detail_does_not_resurrect():
    src = CaptureSource(clock=_clock())
    assert src.accept(_bulk(at=CAPTURE_AT + 5.0)) is None
    assert src.accept(_detail(at=CAPTURE_AT + 6.0)) is None, "detail tie trhy neobsahuje = pozamykané"
    fx = _fixture(src)
    assert fx.complete and len(fx.markets) == 14
    assert all((m.type_id or "") != BULK_VIEW for m in fx.markets), "detail je autoritatívny pre celý zápas"
    assert src.accept(_detail(at=CAPTURE_AT + 4.0)) is None, "starší detail sa ticho zahodí"
    assert len(src._fixture(EID, CAPTURE_AT + 10.0).markets) == 14 and src.status()["bulk_markets"] == 2


def test_cdp_bulk_newer_than_detail_survives_without_claiming_complete():
    src = CaptureSource(clock=_clock())
    assert src.accept(_detail(at=CAPTURE_AT + 1.0)) is None
    assert src.accept(_bulk(at=CAPTURE_AT + 2.0)) is None
    fx = _fixture(src)
    assert len(fx.markets) == 15 and not fx.complete, "bulk iná snímka -> complete=False"
    assert fx.confirmed_at == CAPTURE_AT + 2.0
    market = next(m for m in fx.markets if m.type_id == BULK_VIEW)
    assert market.confirmed_at == CAPTURE_AT + 2.0
    assert EID not in src.plan(CAPTURE_AT + 10.0)["wanted"], "čerstvý detail ostáva čerstvý aj s bulkom"


def test_cdp_bulk_is_not_chance_channel():
    src = CaptureSource(clock=_clock())
    assert src.accept(_bulk(via="chance")) == "chance_list"
    assert not src.collect() and src.status()["rejected"] == {"chance_list": 1}



    src = CaptureSource(clock=_clock())
    assert src.accept(_detail(via="chance")) is None
    fx = _fixture(src)
    assert fx.extra["via"] == "chance.sk" and fx.max_age == 300.0 and not fx.live
    status = src.status()
    assert status["chance_details"] == 1 and status["detailed"] == 1
    batch, = src.collect()
    assert batch.source == SOURCE, "Chance nesmie vytvoriť druhý zdroj ani vlastnú identitu"
    assert batch.bookmaker == INFO.bookmaker


def test_cdp_status_and_plan():
    src = CaptureSource(clock=_clock())
    src.accept(_list())
    plan = src.plan(CAPTURE_AT + 20.0)
    listed = {fx.id: fx for fx in src.collect()[0].fixtures}
    starts = [listed[eid].start for eid in plan["wanted"]]
    assert len(plan["wanted"]) == 21 and starts == sorted(starts), "najskôr začínajúce idú prvé"
    src.accept(_detail())
    fresh = src.plan(CAPTURE_AT + 30.0)["wanted"]
    assert EID not in fresh and len(fresh) == 20, "čerstvý detail sa znova nepýta"
    stale = src.plan(CAPTURE_AT + 1.0 + 300.0 + 1.0)["wanted"]
    assert EID in stale, "po max_age sa detail pýta znova"
    status = src.status()
    assert status["sports"] == {"20": 20} or status["sports"] == {"20": 21}, status["sports"]
    assert status["accepted"] == 2 and status["last_accept_at"] == CAPTURE_AT + 2.0, \
        "horizont prunovania drží najnovšie prijaté capture, nie poradie uploadov"


def test_cdp_collect_is_delta_until_resync():
    src = CaptureSource(clock=_clock())
    src.accept(_detail())
    first, = src.collect()
    second, = src.collect()
    assert first.kind == "snapshot" and second.kind == "delta" and not second.fixtures
    src.resync(SOURCE)
    assert src.collect()[0].kind == "snapshot"
    src.resync("live")
    assert src.collect()[0].kind == "delta"


def test_cdp_skips_collector_markers():
    src = CaptureSource(clock=_clock())
    assert src.accept({"url": f"{ORIGIN}/__surebet_blocked", "host": "www.tipsport.sk",
                       "data": {"status": "403"}, "captured_at": CAPTURE_AT}) is None
    assert src.accept({"url": f"{ORIGIN}/__surebet_state", "host": "www.tipsport.sk",
                       "data": {"ok": True}, "captured_at": CAPTURE_AT}) is None
    assert not src.collect() and src.status()["rejected"] == {}


# ------------------------------------------------------------------------------- most a arbitráž
def test_cdp_stale_detail_yields_to_newer_list_but_stays_wanted():
    """Po `max_age` je detail nedôveryhodný; novší zoznam nesie čerstvé ceny aspoň jedného trhu."""
    start = time.time()
    clock = {"now": start}
    src = CaptureSource(clock=lambda: clock["now"])
    src.accept(_fresh(start))
    store = OddsStore(clock=lambda: clock["now"])
    testkit.pump(src, store)
    assert len(bridge.export(store, INFO.bookmaker, False, start)[0]) == 1
    for step in range(1, 16):                  # brána zberá priebežne; bez toho by bol zdroj `silent`
        clock["now"] = start + step * 20.0
        testkit.pump(src, store)
    later = clock["now"] = start + 301.0
    listing = _fresh_list(later)               # zoznam toho istého zápasu, novší než max_age detailu
    assert src.accept(listing) is None
    fx = src._fixture(EID, later)
    assert not fx.complete and fx.confirmed_at == later, "starý detail nesmie držať zápas v `stale`"
    testkit.pump(src, store)
    events, report = bridge.export(store, INFO.bookmaker, False, later)
    assert events, "čerstvé ceny zoznamu sa nesmú zahodiť len pre existujúci starý detail"
    assert EID in src.plan(later)["wanted"], "úplné trhy stále chýbajú, detail sa musí pýtať znova"


def test_cdp_export_is_prematch_only_and_stale_after_max_age():
    now = time.time()
    src = CaptureSource(clock=lambda: now)
    src.accept(_fresh(now))
    store = OddsStore(clock=lambda: now)
    testkit.pump(src, store)
    assert len(bridge.export(store, INFO.bookmaker, False, now)[0]) > 0
    assert not bridge.export(store, INFO.bookmaker, True, now)[0], "LIVE sa z tohto zdroja neexportuje"
    later = now + 301.0
    events, report = bridge.export(store, INFO.bookmaker, False, later)
    assert not events and report, "po max_age musí byť zdroj nedôveryhodný, nie ticho prázdny"


def test_cdp_arbitrage_against_rival():
    now = time.time()
    src = CaptureSource(clock=lambda: now)
    src.accept(_fresh(now))
    store = OddsStore(clock=lambda: now)
    testkit.pump(src, store)
    events, _ = bridge.export(store, INFO.bookmaker, False, now)
    assert len(events) == 1
    rival = testkit.rival(events[0], "RivalBook",
                          {"h2h_regtime": {"home": 2.6, "draw": 4.6, "away": 2.6},
                           "dc": {"1X": 1.9, "12": 1.9, "X2": 1.9}}, updated=now)
    found = testkit.surebets(events, [rival])
    assert found, "doložený prekryv 1X2 a dvojitej šance musí dať arbitráž"
    assert any("h2h_regtime" in s.market for s in found), [s.market for s in found]
    assert all(s.profit_pct > 0 for s in found)


def test_cdp_bulk_keeps_detail_arbitrage_through_remote_adapter():
    """Bulk trhy (bez sémantiky) nesmú vytlačiť detailové ceny ani rozbiť prevoz cez `/odds/v1`."""
    now = time.time()
    src = CaptureSource(clock=lambda: now)
    src.accept(_fresh(now))
    assert src.accept(_bulk(at=now + 1.0, start=now + 7200.0)) is None
    store = OddsStore(clock=lambda: now)
    testkit.pump(src, store)
    merged = OddsStore(clock=lambda: now)
    for batch in RemoteAdapter(INFO, "http://127.0.0.1:9000", clock=lambda: now,
                               http=_Loopback([store])).collect():
        merged.apply(batch)
    events, _ = bridge.export(merged, INFO.bookmaker, False, now)
    assert len(events) == 1
    assert sum(len(markets) for markets in events[0].markets.values()) == 12, "detail trhy ostávajú"
    rival = testkit.rival(events[0], "RivalBook",
                          {"h2h_regtime": {"home": 2.6, "draw": 4.6, "away": 2.6},
                           "dc": {"1X": 1.9, "12": 1.9, "X2": 1.9}}, updated=now)
    found = testkit.surebets(events, [rival])
    assert any("h2h_regtime" in s.market for s in found), [s.market for s in found]


def test_cdp_remote_adapter_merges_live_and_cdp_producer():
    """Dvaja producenti tej istej stávkovky: LIVE víťazí, prematch-cdp ide do predzápasového exportu."""
    from dataclasses import replace
    from ...ingestion.adapter import BatchBuilder
    from ...ingestion.contract import Health
    now = time.time()
    cdp = _cdp(now)
    prematch_batch, = cdp.collect()
    prematch_fx = next(fx for fx in prematch_batch.fixtures if fx.id == EID)
    prematch_store = OddsStore(clock=lambda: now)
    prematch_store.apply(prematch_batch)
    live_store = OddsStore(clock=lambda: now)
    live_store.apply(BatchBuilder(INFO.bookmaker, "live", lambda: now).build(
        [_Item.of(replace(prematch_fx, live=True))], Health(True, "ok", (), 30.0)))
    stores = [live_store, prematch_store]
    batches = RemoteAdapter(INFO, "|".join(f"http://127.0.0.1:{9000 + i}" for i in range(2)),
                            clock=lambda: now, http=_Loopback(stores)).collect()
    assert {b.source for b in batches} == {"live", SOURCE}, [b.source for b in batches]
    merged = OddsStore(clock=lambda: now)
    for batch in batches:
        merged.apply(batch)
    live_events, _ = bridge.export(merged, INFO.bookmaker, True, now)
    assert len(live_events) == 1, "LIVE dávka sa číta"
    prematch_events, rep = bridge.export(merged, INFO.bookmaker, False, now)
    assert not prematch_events, "LIVE stav toho istého zápasu vyhráva, prematch sa nepoužije"
    assert rep.fixture_rejections["shadowed"] == 1, rep.fixture_rejections
    only_cdp = OddsStore(clock=lambda: now)
    for batch in RemoteAdapter(INFO, "http://127.0.0.1:9001", clock=lambda: now,
                               http=_Loopback([prematch_store, prematch_store])).collect():
        only_cdp.apply(batch)
    assert len(bridge.export(only_cdp, INFO.bookmaker, False, now)[0]) == 1, "samotný CDP zdroj sa číta"
    dup = OddsStore(clock=lambda: now)
    for batch in RemoteAdapter(INFO, "|".join(f"http://127.0.0.1:{9000 + i}" for i in range(2)),
                               clock=lambda: now, http=_Loopback([prematch_store, prematch_store])).collect():
        dup.apply(batch)
    view = next(v for v in dup.sources() if v.source == SOURCE)
    assert not view.usable and any("duplicate_producer" in r for r in view.reasons), view.reasons


def test_cdp_receiver_lock_blocks_second_producer():
    """Zámok drží iný proces (tu simulovaný vlastným `flock`): druhý producent skončí pri štarte."""
    import fcntl
    import os
    with tempfile.TemporaryDirectory() as tmp:
        locks.release_all()
        path = locks._path(tmp, "TipsportSK", "live")
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o640)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.write(fd, b"4242")
            try:
                locks.hold("TipsportSK", "live", tmp)
            except SystemExit as exc:
                assert "producent už beží" in str(exc), exc
            else:
                raise AssertionError("druhý producent LIVE musí skončiť pri štarte")
        finally:
            os.close(fd)
        assert locks.hold("TipsportSK", "live", tmp) is not None
        assert locks.hold("TipsportSK", "prematch", tmp) is not None, "režimy sa nezamykajú navzájom"
        locks.release_all()


def test_cdp_list_prices_reach_arbitrage_and_detail_wins():
    """Zoznam je neúplný (`complete=False`), ale jeho ceny sú použiteľné; detail ich za toho istého zápasu prepíše."""
    now = CAPTURE_AT
    src = CaptureSource(clock=lambda: now)
    src.accept(_list())
    store = OddsStore(clock=lambda: now)
    testkit.pump(src, store)
    listed, _ = bridge.export(store, INFO.bookmaker, False, now)
    assert len(listed) == 17, len(listed)
    assert sum(len(e.markets) for e in listed) == 17
    before = next(e for e in listed if e.home == "Viborg Ž")
    assert sorted(before.markets) == ["h2h_regtime"], sorted(before.markets)
    src.accept(_detail())
    testkit.pump(src, store)
    both, _ = bridge.export(store, INFO.bookmaker, False, now)
    assert len(both) == 17, "detail nesmie pridať druhý zápas, len nahradiť trhy toho istého"
    after = next(e for e in both if e.home == "Viborg Ž")
    assert sorted(after.markets) == ["1h_dc", "1h_h2h", "dc", "h2h_regtime"], sorted(after.markets)
    assert sum(len(q) for m in after.markets.values() for q in m.values()) == 12, "ceny sú z detailu"


def _cdp(now: float) -> CaptureSource:
    src = CaptureSource(clock=lambda: now)
    src.accept(_fresh(now))
    return src


class _Loopback:
    """`requests`-rozhranie nad dvojicou store-ov: `wire.respond` bez HTTP."""

    def __init__(self, stores):
        self._stores = stores

    def get(self, url: str, params=None, headers=None, timeout=None):
        from urllib.parse import urlparse
        from ...ingestion import wire
        index = int(urlparse(url).port) - 9000
        code, data = wire.respond(self._stores[index], urlparse(url).path,
                                  {k: str(v) for k, v in (params or {}).items() if v is not None})
        return _Response(code, data)


class _Response:
    def __init__(self, code: int, data):
        self.status_code, self._data = code, data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._data


def run() -> None:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
    print(f"TipsportSK CDP zdroj: OK – {len(tests)} testov")


if __name__ == "__main__":
    run()
