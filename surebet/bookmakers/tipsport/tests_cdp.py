"""Testy CDP cesty Tipsportu – offline, bez siete, nad zaznamenanými odpoveďami.

Spúšťa ich `python -m surebet.tests` (registry nájde `tests_*.py` s `run()`) aj samostatne
`python -m surebet.bookmakers.tipsport.tests_cdp`. Vstup ide tou istou cestou ako za behu:
upload zberača -> `cdp_source.CaptureSource` -> kontrakt -> `OddsStore` -> `bridge` -> arbitráž.

Vlna 2B: zlučovanie je cell-exact (bunka = (matchId, eventId, oppId)) – čiastočné pohľady nikdy
nemažu a len autoritatívny úplný detail nahrádza vo svojom rozsahu; čerstvosť je per-cell minimum.
Bez obálky sú testované uploady legacy (bez request_started_at); novú obálku pokrýva
`tests_cdp_source.py`. Fáza zápasu je fail-closed: archívny záznam má `inLive: true` aj na
prematch zápasoch (dôkaz nejednoznačnosti z docs/tipsport-prematch-discovery.md:194–195), preto
`_rebase` synteticky doplní `inLive=false`/`ended=false` – iba tak je zápas použiteľný (OPEN).
"""
from __future__ import annotations

import json
import tempfile
import time

from ...ingestion import bridge, locks, testkit
from ...ingestion.adapter import Item as _Item
from ...ingestion.contract import batch_problems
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

def _list(name: str = "supersport_20.json", at: float = CAPTURE_AT + 2.0, via: str | None = None) -> dict:
    return {"url": LIST_URL, "host": "www.tipsport.sk", "body": None,
            "data": _load("prematch", "offers", name), "captured_at": at, "via": via}


def _clock(at: float = CAPTURE_AT + 10.0):
    return lambda: at


def _prematch_flags(node) -> None:
    """Syntetický pozitívny dôkaz prematch fázy: archívny záznam má `inLive: true` aj na prematch
    zápasoch, čo dokazuje, že `inLive` fázu nedokazuje (discovery.md:194–195). Preto rebase doplní
    explicitné `inLive=false`/`ended=false`; archívny súbor sa nemení."""
    if isinstance(node, dict):
        if isinstance(node.get("nameFull"), str) or node.get("eventTables"):
            node["inLive"] = False
            node["ended"] = False
        for value in node.values():
            _prematch_flags(value)
    elif isinstance(node, list):
        for item in node:
            _prematch_flags(item)

def _rebase(data: dict, start: float) -> dict:
    """Záznam posunutý do budúcnosti: zápas so začiatkom `start` (inak ho odreže čistenie starých)
    + syntetické prematch fázové príznaky (viď `_prematch_flags`)."""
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
    else:
        def walk(node):
            if isinstance(node, list):
                for item in node:
                    walk(item)
            elif isinstance(node, dict):
                if "nameFull" in node and "id" in node:
                    node["dateClosed"] = stamp
                    # Aj existujúce dátumy buniek v2 posuň spolu s hlavičkou, rovnako ako v detaile.
                    for row in node.get("oppRows") or ():
                        if not isinstance(row, dict):
                            continue
                        for cell in row.get("oppsTab") or ():
                            if (isinstance(cell, dict) and type(cell.get("eventId")) is int and cell["eventId"] > 0
                                    and isinstance(cell.get("dateClosed"), str) and cell["dateClosed"]):
                                cell["dateClosed"] = stamp
                for value in node.values():
                    walk(value)
        walk(out)
    _prematch_flags(out)
    return out


def _fresh(now: float) -> dict:
    """Detail, ktorý sa bude hrať o dve hodiny – pre testy, ktoré idú do arbitráže v reálnom čase.

    Rebase nesie syntetické `inLive=false`/`ended=false` (pozitívny dôkaz prematch fázy);
    bez neho by zápas ostal nejednoznačnej fázy (SUSPENDED) a neexportoval sa – to je zámer
    fail-closed správania, nie chyba testu.
    """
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
                "inLive": False, "ended": False,
                "participantHome": "Viborg Ž", "participantVisiting": "Esbjerg Ž",
                "oppRows": [{"oppsTab": [
                    {"id": 990001, "eventId": 990000, "type": "o", "label": "Viac ako 25.5", "odd": odd,
                     "bettingEnabled": True},
                    {"id": 990002, "eventId": 990000, "type": "u", "label": "Menej ako 25.5", "odd": odd,
                     "bettingEnabled": True}]}]} for eid in eids]
    data = {"offerSuperSports": [{"id": {"superSportId": 20}, "name": "Hádzaná", "tabs": [{
        "matchView": view, "offerCompetitionAnnuals": [{"name": "Liga", "oppHeaders": ["viac", "mene"],
                                                        "matches": matches}]}]}]}
    return {"url": BULK_URL, "host": "www.tipsport.sk",
            "body": json.dumps({"matchView": view, "sports": [20]}), "data": data, "captured_at": at, "via": via}


_VIEWS: dict[int, dict] = {}


def _fixture(src: CaptureSource, eid: str = EID):
    """Kumulatívny pohľad cez skutočné dávky: kontrakt je delta-stream (nezmenené zápasy sa
    neposielajú znova), test ale potrebuje plný stav – dávky sa skladajú rovnako ako store."""
    view = _VIEWS.setdefault(id(src), {})
    for batch in src.collect():
        for fixture in batch.fixtures:
            view[fixture.id] = fixture
        for removed in batch.removed:
            view.pop(removed, None)
    return view.get(eid)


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
    # Štrukturálna úplnosť: detail je autoritatívny (GROUP_ALL ⊇ eventTables v archíve) a čerstvý
    # zoznam nesie len bunky trhov, ktoré detail pozná – nič neodporuje jeho úplnosti.
    assert detail.complete, "úplný detail bez protirečenia z čiastkového zoznamu ostáva complete"
    assert detail.max_age == 300.0 and detail.confirmed_at == CAPTURE_AT + 2.0, \
        "potvrdenie zápasu je maximum per-cell časov (zoznam je novší než detail)"
    assert len(detail.markets) == 14 and sum(len(m.selections) for m in detail.markets) == 40
    assert detail.sport == "handball" and detail.competition_id == "9703"
    overview = [fx for fx in batch.fixtures if fx.id != EID]
    assert overview and all(not fx.complete for fx in overview) and len(overview) == 20
    assert src.status()["detailed"] == 1 and src.status()["fixtures"] == 21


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


def test_cdp_third_party_origin_never_confirms():
    """Žiadna substitúcia: `via=chance` (ani iná tretia strana) sa odmietne pre prematch-cdp –
    rovnaké natívne ID inde nedokazuje rovnaké ceny ani oprávnenie."""
    src = CaptureSource(clock=_clock())
    for item in (_detail(via="chance"), _list(via="chance"), _detail(via="iná")):
        assert src.accept(item) == "third_party_origin", item["via"]
    assert not src.collect() and src.status()["rejected"]["third_party_origin"] == 3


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
    assert not src._fixtures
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
                       "via": "iná"}) == "third_party_origin"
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
    open_count = sum(1 for fx in fixtures if fx.status == "open")
    negative = sum(1 for fx in fixtures if fx.status != "open")
    assert negative > 0, "riadky s archívnym inLive=true ostávajú nejednoznačné (fail closed)"
    assert open_count + negative == 21
    wanted = src.plan(CAPTURE_AT + 20.0)["wanted"]
    suspended_ids = {fx.id for fx in fixtures if fx.status != "open"}
    assert len(wanted) == open_count == 11, "plán pýta detail len pre spôsobilé OPEN zápasy"
    assert suspended_ids.isdisjoint(wanted), "SUSPENDED zápasy nepatria do wanted"


def test_cdp_bulk_view_parses_native_identity_and_keeps_every_cell():
    """Syntetický bulk pohľad: trh má identitu natívnych buniek (eventId/oppId), nie odhadnutý význam."""
    src = CaptureSource(clock=_clock())
    assert src.accept(_bulk()) is None
    batch, = src.collect()
    known = next(fx for fx in batch.fixtures if fx.id == EID)
    market = next(m for m in known.markets if m.id == "990000")
    assert market.type_id == BULK_VIEW and market.status == "open" or market.status == "suspended"
    assert market.semantics is None and market.note, "bez doloženého významu ostáva sémantika prázdna s dôvodom"
    assert (market.confirmed_at, market.max_age) == (CAPTURE_AT + 3.0, 300.0)
    assert [(s.id, s.price, s.role) for s in market.selections] == [("990001", 1.9, None), ("990002", 1.9, None)]
    assert market.transport == "CDP:v3/offer" and market.extra["structure_source"] == "view"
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


def test_cdp_newer_bulk_without_row_never_removes_market():
    """Čiastočná odpoveď pohľadu bez riadku zápasu NIKDY nemaže trh – len autoritatívny detail môže."""
    src = CaptureSource(clock=_clock())
    assert src.accept(_bulk(at=CAPTURE_AT + 3.0)) is None
    fx = _fixture(src)
    assert len(fx.markets) == 1
    assert src.accept(_bulk(at=CAPTURE_AT + 4.0, eids=("9555001",))) is None
    fx = _fixture(src)
    assert len(fx.markets) == 1, "novšia odpoveď bez riadku zápasu trh nemaže (čiastočná vrstva)"
    assert fx.markets[0].confirmed_at == CAPTURE_AT + 3.0, "ani potvrdenie sa nehýbe"
    assert src.accept(_bulk(at=CAPTURE_AT + 3.5)) is None
    assert len(_fixture(src).markets) == 1


def test_cdp_complete_detail_replaces_scope_and_old_detail_cannot_resurrect():
    src = CaptureSource(clock=_clock())
    assert src.accept(_bulk(at=CAPTURE_AT + 5.0)) is None
    assert src.accept(_detail(at=CAPTURE_AT + 6.0)) is None, "detail tie syntetické trhy neobsahuje"
    fx = _fixture(src)
    assert len(fx.markets) == 14
    assert all(m.id != "990000" for m in fx.markets), \
        "autoritatívny úplný detail nahradil rozsah: trhy mimo neho zanikli"
    assert src.accept(_detail(at=CAPTURE_AT + 4.0)) is None, "starší detail sa ticho zahodí"
    assert len(_fixture(src).markets) == 14, "starý detail vymazaný trh neznovuzrodení (tombstone)"


def test_cdp_bulk_newer_than_detail_survives_without_claiming_complete():
    src = CaptureSource(clock=_clock())
    assert src.accept(_detail(at=CAPTURE_AT + 1.0)) is None
    assert src.accept(_bulk(at=CAPTURE_AT + 2.0)) is None
    fx = _fixture(src)
    assert len(fx.markets) == 15 and not fx.complete, \
        "novšia bunka mimo detailnej štruktúry odporuje úplnosti zoznamu"
    assert fx.confirmed_at == CAPTURE_AT + 2.0
    market = next(m for m in fx.markets if m.type_id == BULK_VIEW)
    assert market.confirmed_at == CAPTURE_AT + 2.0
    assert EID not in src.plan(CAPTURE_AT + 10.0)["wanted"], "čerstvý detail ostáva čerstvý aj s bulkom"


def test_cdp_status_and_plan():
    src = CaptureSource(clock=_clock())
    src.accept(_list())
    plan = src.plan(CAPTURE_AT + 20.0)
    listed = {fx.id: fx for fx in src.collect()[0].fixtures}
    open_ids = {eid for eid, fx in listed.items() if fx.status == "open"}
    suspended_ids = {eid for eid, fx in listed.items() if fx.status != "open"}
    starts = [listed[eid].start for eid in plan["wanted"]]
    assert len(open_ids) == 11 and len(suspended_ids) == 10
    assert len(plan["wanted"]) == 11 and set(plan["wanted"]) == open_ids and starts == sorted(starts), \
        "plán pýta iba spôsobilé OPEN zápasy, najskôr začínajúce idú prvé"
    assert suspended_ids.isdisjoint(plan["wanted"]), "10 SUSPENDED zápasov z archívu sa z wanted vylúči"
    src.accept(_detail())
    status = src.status()
    assert status["sports"] == {"20": 21}, status["sports"]
    assert status["accepted"] == 2 and status["last_accept_at"] == CAPTURE_AT + 2.0, \
        "horizont prunovania drží najnovšie prijaté capture, nie poradie uploadov"
    assert isinstance(status.get("telemetry"), dict) and status["telemetry"]["native_markets_count"] > 0
    assert isinstance(status.get("scopes"), dict)
    # Čerstvý detail spôsobilého OPEN zápasu vypadne z wanted a po max_age sa doň vráti.
    src_open = CaptureSource(clock=_clock())
    open_list = _list()
    open_list["data"] = _rebase(open_list["data"], CAPTURE_AT + 7200.0)
    open_detail = _detail()
    open_detail["data"] = _rebase(open_detail["data"], CAPTURE_AT + 7200.0)
    src_open.accept(open_list)
    assert len(src_open.plan(CAPTURE_AT + 20.0)["wanted"]) == 21
    src_open.accept(open_detail)
    fresh = src_open.plan(CAPTURE_AT + 30.0)["wanted"]
    assert EID not in fresh and len(fresh) == 20, "čerstvý detail sa znova nepýta"
    stale = src_open.plan(CAPTURE_AT + 1.0 + 300.0 + 1.0)["wanted"]
    assert EID in stale, "po max_age sa detail pýta znova"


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
    """Po `max_age` je detail nedôveryhodný; novší zoznam nesie čerstvé ceny aspoň jednej bunky
    a trh je čerstvý podľa per-cell minima – žiadne fixture razítko ho neomladi."""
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
    fx = src._export_fixture(EID, src._fixtures[EID])
    assert fx.confirmed_at == later, "potvrdenie zápasu = maximum per-cell časov (zoznam je najnovší)"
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
    assert len(events[0].markets) == 12, "všetkých 12 klasifikovaných detail trhov ostáva"
    assert sum(len(markets) for markets in events[0].markets.values()) == 35, "detail trhy ostávajú"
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


def test_cdp_list_prices_merge_cell_exact_into_detail():
    """Cell-exact merge: zoznam a detail zdieľajú eventId; novšia bunka vyhráva bez ohľadu na vrstvu,
    roly a štruktúra ostávajú z detailu, čerstvosť je per-cell minimum.

    Obidva vstupy sú rebasnuté s pozitívnym prematch dôkazom (inak by fáza bola nejednoznačná
    a export by bol fail-closed prázdný – inLive=true archívu totiž fázu nedokazuje)."""
    now = CAPTURE_AT
    src = CaptureSource(clock=lambda: now)
    listed_item = _list()
    listed_item["data"] = _rebase(listed_item["data"], now + 7200.0)
    src.accept(listed_item)
    store = OddsStore(clock=lambda: now)
    testkit.pump(src, store)
    listed, _ = bridge.export(store, INFO.bookmaker, False, now)
    before = next((e for e in listed if e.home == "Viborg Ž"), None)
    assert before is not None, "zoznamové ceny sa exportujú"
    detail_item = _detail()
    detail_item["data"] = _rebase(detail_item["data"], now + 7200.0)
    src.accept(detail_item)
    testkit.pump(src, store)
    both, _ = bridge.export(store, INFO.bookmaker, False, now)
    after = next((e for e in both if e.home == "Viborg Ž"), None)
    assert after is not None
    assert "h2h_regtime" in after.markets and "dc" in after.markets, sorted(after.markets)
    from ...ingestion.semantics import engine_market
    expect = sorted(k for m in src._export_fixture(EID, src._fixtures[EID]).markets
                    if m.semantics is not None
                    for k in [engine_market(src._export_fixture(EID, src._fixtures[EID]).sport, m.semantics)[0]] if k)
    assert sorted(after.markets) == expect, \
        "exportované trhy = práve klasifikované trhy zápasu (šírka klasifikácie je vecou mappingu)"
    # Zoznam (capture +2) je novší než detail (+1) pre zdieľané bunky: ceny h2h/dc sú zo zoznamu.
    fx = src._export_fixture(EID, src._fixtures[EID])
    merged = {m.id: m for m in fx.markets}
    win = merged["2295367321"]
    cells = {s.id: s.extra.get("cdp") or {} for s in win.selections}
    assert cells["2766116577"]["channel"] == "v2/offer" and cells["2766116577"]["confirmed_at"] == CAPTURE_AT + 2.0
    dc = merged["2295367314"]
    dc_cells = {s.id: s.extra.get("cdp") or {} for s in dc.selections}
    assert dc_cells["2766116561"]["channel"] == "v3/matches", \
        "bunka, ktorú zoznam nemá, drží pôvod a čas detailu (žiadne market razítko)"
    at = min((ev["confirmed_at"] for ev in dc_cells.values()))
    assert dc.confirmed_at == at, "trh je čerstvý len ako jeho najslabšia bunka"


def test_cdp_export_requires_positive_prematch_phase():
    """Bez explicitného `inLive=false`/`ended=false` je fáza nejednoznačná (archív má inLive=true
    aj na prematch) – zápas sa zbiera pre diagnostiku, ale do arbitráže nevojde."""
    now = time.time()
    src = CaptureSource(clock=lambda: now)
    item = _fresh(now)
    # Odobratie syntetického pozitívneho dôkazu: archívna pravda (inLive=true, bez ended).
    def strip(node):
        if isinstance(node, dict):
            node.pop("ended", None)
            if isinstance(node.get("nameFull"), str) or node.get("eventTables"):
                node["inLive"] = True
            for value in node.values():
                strip(value)
        elif isinstance(node, list):
            for child in node:
                strip(child)
    strip(item["data"])
    assert src.accept(item) is None
    store = OddsStore(clock=lambda: now)
    testkit.pump(src, store)
    events, report = bridge.export(store, INFO.bookmaker, False, now)
    assert not events, "nejednoznačná fáza nesmie vojsť do arbitráže (fail closed)"
    fx = src._export_fixture(EID, src._fixtures[EID])
    assert fx.status == "suspended" and fx.markets, "zbierané ostáva pre diagnostiku"


def _cdp(now: float) -> CaptureSource:
    src = CaptureSource(clock=lambda: now)
    src.accept(_fresh(now))
    return src


# ------------------------------------------------------------------------------- záťaž exportu
def _bulk_event(event: int, **kw) -> dict:
    """`_bulk` s iným natívnym trhom (eventId) a bunkami `event+1`, `event+2`."""
    item = _bulk(view=f"SYNTH_{event}", **kw)
    for ss in item["data"]["offerSuperSports"]:
        for match in ss["tabs"][0]["offerCompetitionAnnuals"][0]["matches"]:
            for offset, opp in enumerate(match["oppRows"][0]["oppsTab"], 1):
                opp["id"], opp["eventId"] = event + offset, event
    return item


def test_cdp_reconfirmation_goes_out_per_market_and_changes_as_fixture():
    """Samotné potvrdenie ide von hneď ako `market_confirmed` presného trhu (celý zápas pri každom
    potvrdení pri ~45 tis. trhoch zahltil bránu); zmena ceny ide hneď ako celý zápas; zmena hlavičky
    bez vplyvu na fázu najviac raz za 60 s. Potvrdenie nesie svoj pravý čas zachytenia."""
    t0 = time.time()
    start = t0 + 7200.0
    clock = {"now": t0}
    src = CaptureSource(clock=lambda: clock["now"])
    store = OddsStore(clock=lambda: clock["now"])

    def step(at: float, *items: dict):
        clock["now"] = at
        for item in items:
            assert src.accept(item) is None
        [batch] = src.collect()
        assert not batch_problems(batch) and store.apply(batch).status == "applied"
        return batch

    def bulk(event: int, at: float, **kw) -> dict:
        return _bulk_event(event, at=at, start=start, eids=(EID,), **kw)

    def stored() -> dict:
        fx = next(f for f in store.changes(INFO.bookmaker, SOURCE).fixtures if f.id == EID)
        return {m.id: m.confirmed_at for m in fx.markets}

    first = step(t0, bulk(990000, t0), bulk(880000, t0))
    assert [fx.id for fx in first.fixtures] == [EID] and stored() == {"990000": t0, "880000": t0}
    # Potvrdenie jedného trhu: žiadny celý zápas, len tento trh s časom zachytenia; druhý trh stojí.
    again = step(t0 + 20, bulk(990000, t0 + 20))
    assert again.fixtures == () and again.market_confirmed == ((EID, "990000", t0 + 20),)
    assert again.confirmed == ((EID, t0 + 20),)
    assert stored() == {"990000": t0 + 20, "880000": t0}
    assert step(t0 + 25).market_confirmed == (), "bez nového dôkazu nič"
    # Zmena ceny ide hneď ako celý zápas.
    moved = step(t0 + 30, bulk(880000, t0 + 30, odd=2.05))
    assert [fx.id for fx in moved.fixtures] == [EID] and moved.market_confirmed == ()
    assert {s.price for m in moved.fixtures[0].markets for s in m.selections} == {1.9, 2.05}
    # Zmena hlavičky bez vplyvu na fázu (meno) počká; potvrdenie medzitým ide samostatne.
    renamed = bulk(990000, t0 + 40)
    for ss in renamed["data"]["offerSuperSports"]:
        ss["tabs"][0]["offerCompetitionAnnuals"][0]["matches"][0]["participantHome"] = "Viborg HK"
    held = step(t0 + 40, renamed)
    assert held.fixtures == () and held.market_confirmed == ((EID, "990000", t0 + 40),)
    [late] = step(t0 + 90).fixtures
    assert late.name.startswith("Viborg HK") and {m.id: m.confirmed_at for m in late.markets} == \
        {"990000": t0 + 40, "880000": t0 + 30}
    # Oneskorená staršia odpoveď nič nevráti ani nepotvrdí.
    assert src.accept(bulk(990000, t0 + 35)) is None
    stale = step(t0 + 95)
    assert stale.fixtures == () and stale.market_confirmed == ()
    assert stored() == {"990000": t0 + 40, "880000": t0 + 30}
    assert src.status()["exports"]["patched"] == 2

def test_cdp_view_after_detail_confirms_without_whole_fixture():
    """Pohľad po detaile mení len diagnostiku bunky (winning/dateClosed bunky pohľad nenesie): to vynúti
    prestavbu, ale porovnávaný obsah je rovnaký, takže ide len `market_confirmed` (inak by každý pohľad po
    každom detaile poslal celý zápas – v produkčnom meradle ~7 400 celých zápasov za 2 min)."""
    t0 = time.time()
    clock = {"now": t0}
    src = CaptureSource(clock=lambda: clock["now"])
    detail = _fresh(t0)
    assert src.accept(detail) is None
    [first] = src.collect()
    match = detail["data"]["match"]
    cells = [c for t in match["eventTables"] for b in t["boxes"] for c in b["cells"]]
    event = cells[0]["eventId"]
    view = _bulk(at=t0 + 20, eids=(str(match["id"]),))
    annual = view["data"]["offerSuperSports"][0]["tabs"][0]["offerCompetitionAnnuals"][0]
    annual["name"] = first.fixtures[0].competition         # hlavička rovnaká ako z detailu (mení sa len bunka)
    [row] = annual["matches"]
    del row["url"]
    row["dateClosed"] = match["dateClosed"]
    row["oppRows"] = [{"oppsTab": [{"id": c["id"], "eventId": event, "type": "o", "label": c["name"],
                                    "odd": c["odd"], "bettingEnabled": True}
                                   for c in cells if c["eventId"] == event]}]
    clock["now"] = t0 + 20
    assert src.accept(view) is None
    [batch] = src.collect()
    assert src.status()["exports"]["change"] == 2, "bunky detailu sa zmenili na bunky pohľadu"
    assert batch.fixtures == () and batch.market_confirmed == ((str(match["id"]), str(event), t0 + 20),)
    assert [fx.id for fx in first.fixtures] == [str(match["id"])]


def test_cdp_detail_goes_out_immediately_for_revalidation():
    """Detail slúži aktívnej revalidácii: aj samotné potvrdenie z detailu ide von hneď (bez zmeny obsahu
    ako `market_confirmed` každého vráteného trhu)."""
    t0 = time.time()
    start = t0 + 7200.0
    clock = {"now": t0}
    src = CaptureSource(clock=lambda: clock["now"])

    def detail(at: float) -> dict:
        item = _detail(at=at)
        item["data"] = _rebase(item["data"], start)
        return item

    assert src.accept(detail(t0)) is None
    [batch] = src.collect()
    assert [fx.id for fx in batch.fixtures] == [EID]
    clock["now"] = t0 + 10
    assert src.accept(detail(t0 + 10)) is None
    [again] = src.collect()
    assert again.fixtures == () and again.market_confirmed
    assert {mid for _, mid, _ in again.market_confirmed} == {m.id for m in batch.fixtures[0].markets}
    assert {t for _, _, t in again.market_confirmed} == {t0 + 10}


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
