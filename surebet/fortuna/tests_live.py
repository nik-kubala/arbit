"""Offline deterministické testy pre surebet/fortuna/stomp.py a surebet/fortuna/live.py.

    venv/bin/python -c "from surebet.fortuna.tests_live import run; run()"

Nič nesiahá na sieť: WebSocket aj HTTP sú fake objekty, čas je injektovaný.
Referenčné hodnoty replaya sú z local://fortuna-contract.md (41 trhov / 135 výsledkov / 19 SUSPENDED).
"""
from __future__ import annotations

import copy
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import probe
from ..ingestion.transport import stomp
from ..ingestion.transport.http import Result
from .live import FortunaLive, LiveSync
from .model import REST
from .parse import parse_fixture, parse_tournament

FIX = Path(__file__).parent / "fixtures"
FID = "ufo:mtch:1xn-0bo"
TOPIC_FIXTURES = "/topic/offer/sk/fixtures"
TOPIC_MINISCOREBOARD = "/topic/offer/v2/sk/miniscoreboard"
TOPIC_MARKET = "/topic/offer/sk/market." + FID
TOPIC_OVERVIEW = "/topic/offer/sk/sport/ufo:sprt:0w/overview-markets"
CONNECTED = "a" + stomp.sockjs_message([stomp.encode_frame("CONNECTED", {
    "version": "1.2", "heart-beat": "10000,10000",
    "user-name": "00000000-0000-0000-0000-000000000000"})])


# ---------------------------------------------------------------------------------------------- fixtures

def _load(name: str):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def _frames(name: str) -> list:
    return [json.loads(line) for line in (FIX / name).read_text(encoding="utf-8").splitlines()]


def _messages(name: str):
    """(t, destination, telo) pre všetky prijaté STOMP MESSAGE rámce v súbore."""
    for frame in _frames(name):
        if frame["dir"] != "recv" or not frame["data"].startswith("a"):
            continue
        for item in json.loads(frame["data"][1:]):
            for fr in stomp.parse_stomp(item):
                if fr.command != "MESSAGE":
                    continue
                body = json.loads(fr.body) if fr.body.strip() else None
                yield frame["t"], fr.headers["destination"], body


def _fixture_body(name: str, fid: str, has_markets: bool) -> dict:
    """Zaznamenané FIXTURE UPDATE telo pre zápas s daným hasMarkets."""
    for _t, destination, body in _messages(name):
        if destination != TOPIC_FIXTURES:
            continue
        if body.get("id") == fid and (body.get("data") or {}).get("hasMarkets") is has_markets:
            return body
    raise AssertionError(f"{name}: chýba FIXTURE UPDATE {fid} hasMarkets={has_markets}")


def _overview_delete(mid: str) -> dict:
    """Zaznamenané MARKET DELETE z overview topicy (nesmie zmazať trh v LiveSync)."""
    for _t, destination, body in _messages("ws_354.jsonl"):
        if "overview-markets" in destination and body.get("operation") == "DELETE" and body.get("id") == mid:
            return body
    raise AssertionError(f"chýba overview DELETE {mid}")


def _mk(fid: str, mid: str, odds: float, name: str = "Trh") -> dict:
    """Syntetický trh (telo MARKET UPDATE)."""
    return {"id": mid, "fixtureId": fid, "marketTypeId": "ufo:mtyp:test", "marketTypeName": name,
            "name": name, "kind": "LIVE", "variant": "STANDARD", "specifiers": None, "order": 1,
            "overview": False,
            "outcomes": [{"id": mid + "-00", "marketId": mid, "name": "1", "odds": odds,
                          "displayType": "OPEN", "order": {"rowOrder": 1, "columnOrder": 0}},
                         {"id": mid + "-01", "marketId": mid, "name": "2", "odds": 2.0,
                          "displayType": "OPEN", "order": {"rowOrder": 1, "columnOrder": 1}}]}


def _fx_dict(fid: str = "ufo:mtch:test-1", kind: str = "LIVE", status: str = "ACTIVE",
             has_markets: bool = True, sport: str = "ufo:sprt:0w", start_ms: int = 1794477600000) -> dict:
    return {"id": fid, "sportId": sport, "categoryId": "ufo:ctgr:0w-0f", "tournamentId": "ufo:tour:0w-00f",
            "kind": kind, "name": "A - B", "startDatetime": start_ms, "status": status,
            "hasMarkets": has_markets, "totalMarketCount": 1, "sportSeoName": "hokej",
            "participants": [{"id": "t-a", "name": "A", "type": "HOME"},
                             {"id": "t-b", "name": "B", "type": "AWAY"}]}


def _update_msg(market: dict) -> dict:
    return {"data": market, "id": market["id"], "operation": "UPDATE", "type": "MARKET"}


def _delete_msg(mid: str) -> dict:
    return {"id": mid, "operation": "DELETE", "type": "MARKET"}


def _fx_msg(fid: str = "ufo:mtch:test-1", **kw) -> dict:
    return {"id": fid, "data": _fx_dict(fid, **kw), "operation": "UPDATE", "type": "FIXTURE"}


def _tracked(sync: LiveSync, fid: str, t: float) -> None:
    sync.on_frame(t)
    sync.on_message(TOPIC_FIXTURES, _fx_msg(fid), t)


def _live(sync: LiveSync, fid: str, t: float) -> None:
    """Zároveň session + SUBSCRIBE (skratka pre syntetické scenáre)."""
    sync.on_session_start("test-session", t)
    sync.on_frame(t)
    sync.on_subscribed(fid, t)


def _odds(view, mid: str) -> dict:
    market = next(m for m in view.markets if m.id == mid)
    return {o.name: o.odds for o in market.outcomes}


def _jsonable(obj) -> None:
    json.dumps(obj, ensure_ascii=False)


# ---------------------------------------------------------------------------------------------- STOMP

def test_stomp_codec() -> None:
    assert stomp.decode_sockjs("o") == ("o", None)
    assert stomp.decode_sockjs("h") == ("h", None)
    assert stomp.decode_sockjs('a["x","y"]') == ("a", ["x", "y"])
    assert stomp.decode_sockjs('c[3000,"Go away!"]') == ("c", [3000, "Go away!"])
    assert stomp.decode_sockjs('a[1]')[0] == "?"
    assert stomp.decode_sockjs('c[3000]')[0] == "?"
    assert stomp.decode_sockjs('X"čudný"') == ("?", 'X"čudný"')

    # heartbeat: prázdny rám, klientská správa je JSON pole s novým riadkom
    assert stomp.parse_stomp(stomp.HEARTBEAT) == []
    assert stomp.parse_stomp("\n\n\r\n") == []
    assert stomp.sockjs_message([stomp.HEARTBEAT]) == '["\\n"]'

    # viac rámov v jednom prvku poľa + escape '\c' v destinácii
    raw = ("MESSAGE\ndestination:/topic/offer/sk/sport/ufo\\csprt\\c0w/overview-markets\n"
           "subscription:sub-1\nmessage-id:m1\ncontent-length:0\n\n\x00\n"
           "MESSAGE\ndestination:/topic/offer/sk/fixtures\n\n\x00")
    frames = stomp.parse_stomp(raw)
    assert [f.command for f in frames] == ["MESSAGE", "MESSAGE"]
    assert frames[0].headers["destination"] == "/topic/offer/sk/sport/ufo:sprt:0w/overview-markets"
    assert frames[1].body == ""

    # content-length je v BYTOCH UTF-8
    body = '{"name":"Výsledok 2. tretiny - dvojtip"}'
    parsed = stomp.parse_stomp(stomp.encode_frame("MESSAGE", {"destination": "/t"}, body))[0]
    assert parsed.body == body
    assert int(parsed.headers["content-length"]) == len(body.encode("utf-8")) > len(body)

    # round-trip klient -> server (escape ':') a STOMP 1.2: prvý výskyt hlavičky vyhráva
    text = stomp.sockjs_message([stomp.encode_frame("SUBSCRIBE", {
        "id": "sub-1", "destination": "/topic/offer/sk/market.ufo:mtch:1xn-0bo"})])
    payload = json.loads(text)                          # klientská správa = JSON pole (bez 'a' prefixu)
    assert isinstance(payload, list) and len(payload) == 1
    frame = stomp.parse_stomp(payload[0])[0]
    assert frame.command == "SUBSCRIBE"
    assert frame.headers["destination"] == "/topic/offer/sk/market.ufo:mtch:1xn-0bo"
    assert "\\c" in payload[0]
    assert stomp.parse_stomp("MESSAGE\na:1\na:2\n\n\x00")[0].headers["a"] == "1"

    for bad in ("MESSAGE\na:1\n\nbez NUL",
                "MESSAGE\nbez dvojbodky\n\n\x00",
                "MESSAGE\ncontent-length:10\n\nabc\x00",
                "MESSAGE\ncontent-length:x\n\n\x00",
                "MESSAGE\na:\\q\n\n\x00"):
        try:
            stomp.parse_stomp(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"nemalo prejsť: {bad!r}")


def test_stomp_fixture_frames() -> None:
    """Všetky zaznamenané MESSAGE rámce sa dajú rozparsovať a content-length sedí na BYTY."""
    total = byte_diff = 0
    for name in ("ws_354.jsonl", "ws_1310.jsonl"):
        for frame in _frames(name):
            if frame["dir"] != "recv":
                continue
            kind, payload = stomp.decode_sockjs(frame["data"])
            if kind == "o":
                continue
            assert kind == "a", (name, frame["data"][:40])
            for item in payload:
                for fr in stomp.parse_stomp(item):
                    if fr.command != "MESSAGE":
                        continue
                    total += 1
                    body_bytes = len(fr.body.encode("utf-8"))
                    assert int(fr.headers["content-length"]) == body_bytes, fr.headers
                    assert fr.headers["message-id"], fr.headers
                    if body_bytes != len(fr.body):
                        byte_diff += 1
    assert (total, byte_diff) == (277, 121), (total, byte_diff)


# ---------------------------------------------------------------------------------------------- LiveSync replay

def test_replay_ws_1310() -> None:
    """Snímka detailu 1371 + všetky WS správy session 1310 = referenčný konečný stav.

    Pozn.: HAR mal poradie obrátene (prehliadač stiahol detail PRED SUBSCRIBE); korektné poradie
    je subscribe -> buffer -> snímka, preto snímka používa časy 1794481469.80/1794481469.85.
    """
    sync = LiveSync(clock=lambda: 1794481486.3)
    sync.on_frame(1794481462.744)
    sync.on_message(TOPIC_FIXTURES, _fixture_body("ws_354.jsonl", FID, True), 1794481462.744)
    sync.on_session_start("s-1310", 1794481469.514)
    sync.on_frame(1794481469.514)
    sync.on_subscribed(FID, 1794481469.771)
    detail = _load("detail_1xn-0bo.json")["1371"]["body"]
    sync.apply_snapshot(FID, detail, 1794481469.80, 1794481469.85)
    for t, destination, body in _messages("ws_1310.jsonl"):
        sync.on_frame(t)
        sync.on_message(destination, body, t)

    views = sync.views(1794481486.3)
    assert len(views) == 1, views
    view = views[0]
    assert view.fixture.id == FID
    markets = view.markets
    assert len(markets) == 41, len(markets)
    outcomes = [o for m in markets for o in m.outcomes]
    assert len(outcomes) == 135, len(outcomes)
    assert sum(o.display_type == "SUSPENDED" for o in outcomes) == 19
    assert view.confirmed_at == 1794481486.242          # posledný prijatý rám
    assert view.score == "2-1" and view.clock == "2. tretina < 11 min."

    by_id = {m.id: m for m in markets}
    assert set(by_id) & {"ufo:mkt:1xn-0bo-00u", "ufo:mkt:1xn-0bo-00s"} == set()
    assert "ufo:mkt:1xn-0bo-001" in by_id and by_id["ufo:mkt:1xn-0bo-001"].name == \
        "Yokohama Grits: počet gólov do rozhodnutia 3.5"
    assert by_id["ufo:mkt:1xn-0bo-00i"].name == "Handicap v zápase -0.5"
    assert {o.name: o.odds for o in by_id["ufo:mkt:1xn-0bo-00w"].outcomes} == {"0": 4.15, "1": 1.4, "2": 6.8}
    assert {o.name: o.odds for o in by_id["ufo:mkt:1xn-0bo-00p"].outcomes} == {"1": 1.2, "2": 3.6}
    assert {o.name: o.odds for o in by_id["ufo:mkt:1xn-0bo-002"].outcomes} == {"10": 1.05, "02": 2.55, "12": 1.18}
    assert {o.name: o.odds for o in by_id["ufo:mkt:1xn-0bo-013"].outcomes} == {"Menej ako 6.5": 1.9, "Viac ako 6.5": 1.74}
    assert {o.name: o.odds for o in by_id["ufo:mkt:1xn-0bo-00l"].outcomes} == {"Menej ako 5.5": 2.47, "Viac ako 5.5": 1.41}
    assert {o.name: o.odds for o in by_id["ufo:mkt:1xn-0bo-00k"].outcomes} == {"Menej ako 7.5": 1.26, "Viac ako 7.5": 3.1}
    suspended_02 = next(o for o in by_id["ufo:mkt:1xn-0bo-026"].outcomes if o.name == "02")
    assert suspended_02.display_type == "SUSPENDED" and suspended_02.odds is None

    status = sync.status(1794481486.3)
    assert status["state"] == "CONNECTED" and status["sessions"] == 1 and status["reconnects"] == 0
    assert status["markets"] == {"total": 41, "ambiguous": 0, "tombstones": 2}
    assert status["fixtures"]["usable"] == 1 and status["fixtures"]["tracked"] == 16
    assert status["messages"]["market_update"] == 86 and status["messages"]["market_delete"] == 2
    assert status["messages"]["fixture_update"] == 27        # 26 z replaya + 1 úvodný
    _jsonable(sync.raw())
    _jsonable(status)



def test_ws_354_lifecycle() -> None:
    """Session 354: DELETE zápasu, hasMarkets False->True, overview DELETE nesmie zmazať trh."""
    sync = LiveSync(clock=lambda: 1794481468.5)
    for t, destination, body in _messages("ws_354.jsonl"):
        sync.on_frame(t)
        sync.on_message(destination, body, t)

    # FIXTURE DELETE ufo:mtch:1xn-2rn -> zápas aj trhy preč, topic už netreba
    raw = sync.raw()["fixtures"]
    assert raw["ufo:mtch:1xn-2rn"]["deleted"] is True and raw["ufo:mtch:1xn-2rn"]["markets"] == {}
    assert "/topic/offer/sk/market.ufo:mtch:1xn-2rn" not in sync.wanted_topics()
    assert TOPIC_MARKET in sync.wanted_topics()
    assert sync.status(1794481468.5)["fixtures"]["deleted"] == 1
    assert raw[FID]["has_markets"] is True

    # 1xn-0bo: hasMarkets False (1428.787) -> True (1462.744); snímka 896 (HAR poradie obrátene)
    sync.on_session_start("s-354", 1794481468.0)
    sync.on_frame(1794481468.0)
    sync.on_subscribed(FID, 1794481468.246)
    detail = _load("detail_1xn-0bo.json")["896"]["body"]
    sync.apply_snapshot(FID, detail, 1794481466.175, 1794481466.231)
    views = sync.views(1794481468.5)
    assert len(views) == 1 and len(views[0].markets) == 41, (len(views), len(views[0].markets))
    assert views[0].score == "2-1" and views[0].clock == "2. tr. < 11m"
    ids = {m.id for m in views[0].markets}
    assert {"ufo:mkt:1xn-0bo-02f", "ufo:mkt:1xn-0bo-00h"} <= ids

    # overview DELETE (aj keď príde neskôr) stav trhov nemení
    before = sync.status(1794481470.5)["messages"]["overview_markets"]
    for mid in ("ufo:mkt:1xn-0bo-02f", "ufo:mkt:1xn-0bo-00h"):
        sync.on_frame(1794481470.0)
        sync.on_message(TOPIC_OVERVIEW, _overview_delete(mid), 1794481470.0)
    views = sync.views(1794481470.5)
    assert len(views) == 1 and len(views[0].markets) == 41
    assert {"ufo:mkt:1xn-0bo-02f", "ufo:mkt:1xn-0bo-00h"} <= {m.id for m in views[0].markets}
    assert sync.status(1794481470.5)["messages"]["overview_markets"] == before + 2

    # hasMarkets False -> True vyžaduje NOVÚ snímku
    sync.on_frame(1794481471.0)
    sync.on_message(TOPIC_FIXTURES, _fixture_body("ws_354.jsonl", FID, False), 1794481471.0)
    assert sync.views(1794481471.5) == []
    assert sync.status(1794481471.5)["fixtures"]["unusable"]["has_markets_false"] == 1
    sync.on_frame(1794481472.0)
    sync.on_message(TOPIC_FIXTURES, _fixture_body("ws_354.jsonl", FID, True), 1794481472.0)
    assert sync.views(1794481472.5) == []                       # bez novej snímky nepoužiteľný
    assert sync.snapshot_due(1794481472.5) == [FID]
    sync.apply_snapshot(FID, detail, 1794481472.6, 1794481472.65)
    assert len(sync.views(1794481473.0)) == 1
    _jsonable(sync.status(1794481473.0))
    _jsonable(sync.raw())


def test_ehokej_line_change() -> None:
    """Zmena čiary = nové id trhu: overview -006 zmizne, na market topici príde -00f (2.5)."""
    fid = "ufo:mtch:1xn-2g0"
    match = _load("live_tournament_matches.json")["matches"]["ufo:tour:35-001"]
    fixture = parse_fixture(match["fixtures"][0], REST, 1000.0)
    sync = LiveSync(clock=lambda: 1001.5)
    sync.apply_tournaments([parse_tournament(match["tournament"])])
    sync.apply_fixtures([fixture], 1000.0, complete=False)
    sync.on_session_start("s", 1000.0)
    sync.on_frame(1000.0)
    sync.on_subscribed(fid, 1000.1)
    overview = _load("overview_live.json")[fid]                 # [-007, -006 (3.5), -008]
    sync.apply_snapshot(fid, overview, 1000.2, 1000.25)
    view = sync.views(1000.5)[0]
    assert view.league == "ESports Battle - Western Conference (3x4 min.)"
    assert {m.id for m in view.markets} == {"ufo:mkt:1xn-2g0-007", "ufo:mkt:1xn-2g0-006",
                                             "ufo:mkt:1xn-2g0-008"}

    # syntetické správy na market topic zo zaznamenaných overview payloadov (HAR: DELETE -006, UPDATE -00f)
    old = next(m for m in overview if m["id"] == "ufo:mkt:1xn-2g0-006")
    new = json.loads(json.dumps(old, ensure_ascii=False))
    new["id"] = new["marketTypeName"] = new["name"] = "ufo:mkt:1xn-2g0-00f"
    new["name"] = "Počet gólov v zápase 2.5"
    new["marketTypeName"] = new["name"]
    new["outcomes"] = [dict(o, id=f"ufo:opt:1xn-2g0-00f-0{i}", marketId=new["id"],
                             name=f"{'Menej' if i == 0 else 'Viac'} ako 2.5", odds=(1.9, 1.85)[i])
                       for i, o in enumerate(old["outcomes"])]
    topic = "/topic/offer/sk/market." + fid
    sync.on_frame(1001.0)
    sync.on_message(topic, _update_msg(new), 1001.0)
    sync.on_message(topic, _delete_msg("ufo:mkt:1xn-2g0-006"), 1001.0)
    view = sync.views(1001.1)[0]
    ids = {m.id for m in view.markets}
    assert ids == {"ufo:mkt:1xn-2g0-007", "ufo:mkt:1xn-2g0-008", "ufo:mkt:1xn-2g0-00f"}, ids
    assert "ufo:mkt:1xn-2g0-006" not in ids
    assert _odds(view, "ufo:mkt:1xn-2g0-00f") == {"Menej ako 2.5": 1.9, "Viac ako 2.5": 1.85}
    assert sync.status(1001.1)["markets"]["tombstones"] == 1


# ---------------------------------------------------------------------------------------------- súbehy a spoľahlivosť

def test_race_ambiguity() -> None:
    """Okno snímky: WS verzia vyhráva; konflikt = AMBIGUOUS (nikdy nie do views())."""
    fid = "ufo:mtch:test-1"
    mid = "ufo:mkt:test-1-001"
    topic = "/topic/offer/sk/market." + fid

    # a) WS správa V OKNE s iným obsahom -> po snímke AMBIGUOUS, vyrieši až správa po okne
    sync = LiveSync(margin=1.0)
    _tracked(sync, fid, 10.0)
    _live(sync, fid, 11.0)
    sync.on_frame(20.0)
    sync.on_message(topic, _update_msg(_mk(fid, mid, 3.0)), 20.0)     # t_req - 1 = 19.0
    sync.apply_snapshot(fid, [_mk(fid, mid, 2.5)], 20.0, 20.05)
    assert sync.views(20.1)[0].markets == ()
    assert sync.status(20.1)["markets"]["ambiguous"] == 1
    sync.on_frame(21.5)
    sync.on_message(topic, _update_msg(_mk(fid, mid, 1.9)), 21.5)     # >= t_resp + 1 = 21.05
    view = sync.views(21.6)[0]
    assert _odds(view, mid) == {"1": 1.9, "2": 2.0}
    assert sync.status(21.6)["markets"]["ambiguous"] == 0

    # b) správa pred oknom (t < t_req - margin) je prekrytá snímkou
    sync2 = LiveSync(margin=1.0)
    _tracked(sync2, fid, 30.0)
    _live(sync2, fid, 31.0)
    sync2.on_frame(38.5)
    sync2.on_message(topic, _update_msg(_mk(fid, mid, 9.9)), 38.5)    # < 40 - 1
    sync2.apply_snapshot(fid, [_mk(fid, mid, 2.5)], 40.0, 40.05)
    assert _odds(sync2.views(40.1)[0], mid) == {"1": 2.5, "2": 2.0}
    assert sync2.status(40.1)["markets"]["ambiguous"] == 0

    # c) správa po zlúčení, ale pred koncom okna, s iným obsahom -> AMBIGUOUS
    sync2.on_frame(40.5)
    sync2.on_message(topic, _update_msg(_mk(fid, mid, 2.2)), 40.5)
    assert sync2.views(40.6)[0].markets == ()
    sync2.on_frame(41.2)
    sync2.on_message(topic, _update_msg(_mk(fid, mid, 2.1)), 41.2)
    assert _odds(sync2.views(41.3)[0], mid) == {"1": 2.1, "2": 2.0}

    # d) neskoršia snímka bez WS aktivity v okne nejednoznačnosť vyrieši
    sync3 = LiveSync(margin=1.0)
    _tracked(sync3, fid, 50.0)
    _live(sync3, fid, 51.0)
    sync3.on_frame(60.0)
    sync3.on_message(topic, _update_msg(_mk(fid, mid, 3.0)), 60.0)
    sync3.apply_snapshot(fid, [_mk(fid, mid, 2.5)], 60.0, 60.05)
    assert sync3.views(60.1)[0].markets == ()
    sync3.on_frame(70.0)
    sync3.apply_snapshot(fid, [_mk(fid, mid, 2.7)], 70.0, 70.05)      # last_ws 60 < 69
    assert _odds(sync3.views(70.1)[0], mid) == {"1": 2.7, "2": 2.0}
    assert sync3.status(70.1)["markets"]["ambiguous"] == 0

    # e) obnova (reconcile) so zmeškanou aktualizáciou: zmena + pridanie + odobratie
    sync4 = LiveSync(margin=1.0)
    m2, m3 = "ufo:mkt:test-1-002", "ufo:mkt:test-1-003"
    _tracked(sync4, fid, 80.0)
    _live(sync4, fid, 81.0)
    sync4.apply_snapshot(fid, [_mk(fid, mid, 2.5), _mk(fid, m2, 5.0)], 90.0, 90.05)
    assert sync4.status(90.1)["reconcile"] == {"runs": 0, "diffs": 0, "changed": 0, "added": 0, "removed": 0}
    assert len(sync4.views(90.2)[0].markets) == 2
    sync4.on_frame(95.0)
    sync4.apply_snapshot(fid, [_mk(fid, mid, 2.6), _mk(fid, m3, 1.5)], 95.0, 95.05)
    rec = sync4.status(95.1)["reconcile"]
    assert rec == {"runs": 1, "diffs": 3, "changed": 1, "added": 1, "removed": 1}, rec
    view = sync4.views(95.2)[0]
    assert len(view.markets) == 2 and _odds(view, mid) == {"1": 2.6, "2": 2.0}


def test_stale_and_session() -> None:
    """STALE, koniec session a nová session: žiadne staré dáta, povinná čerstvá snímka."""
    fid = "ufo:mtch:test-1"
    mid = "ufo:mkt:test-1-001"
    sync = LiveSync(stale_after=25.0)
    _tracked(sync, fid, 100.0)
    _live(sync, fid, 100.0)
    sync.apply_snapshot(fid, [_mk(fid, mid, 2.0)], 100.2, 100.25)
    assert len(sync.views(100.3)) == 1
    assert sync.views(125.5) == []                       # 25.5 s bez rámu = STALE
    assert sync.status(125.5)["state"] == "STALE"
    sync.on_frame(126.0)                                 # akýkoľvek rám = spojenie žije
    assert len(sync.views(126.1)) == 1

    sync.on_session_end(127.0, "close")
    assert sync.views(127.1) == []
    assert sync.status(127.1)["state"] == "DISCONNECTED"
    assert "/topic/offer/sk/market." + fid in sync.wanted_topics()   # topic zostáva želaný
    assert sync.snapshot_due(127.2) == []                # bez session sa snímky neberú

    sync.on_session_start("s2", 128.0)
    assert sync.snapshot_due(128.1) == []                # ešte nebolo SUBSCRIBE
    assert sync.views(128.2) == []                       # nová session = žiadne staré dáta
    sync.on_frame(128.3)
    sync.on_subscribed(fid, 128.4)
    assert sync.snapshot_due(128.5) == [fid]             # potrebná ČERSTVÁ snímka
    assert sync.views(128.6) == []
    sync.apply_snapshot(fid, [_mk(fid, mid, 2.1)], 128.7, 128.75)
    view = sync.views(129.0)[0]
    assert _odds(view, mid) == {"1": 2.1, "2": 2.0} and view.confirmed_at == 128.3
    status = sync.status(129.0)
    assert status["sessions"] == 2 and status["reconnects"] == 1

    # snímka bez SUBSCRIBE / pre neznámy zápas sa ignoruje
    sync2 = LiveSync()
    _tracked(sync2, fid, 0.0)
    sync2.on_session_start("s", 0.1)
    sync2.on_frame(0.1)
    sync2.apply_snapshot(fid, [_mk(fid, mid, 2.0)], 0.2, 0.25)
    sync2.apply_snapshot("ufo:mtch:neznamy", [], 0.3, 0.35)
    assert sync2.views(0.4) == []
    ignored = sync2.status(0.5)["ignored"]
    assert ignored["snapshot_before_subscribe"] == 1 and ignored["snapshot_unknown_fixture"] == 1


def test_snapshot_schedule() -> None:
    """Poradie snímok: prvé podľa SUBSCRIBE, obnova od najstaršej; zlyhanie = odklad."""
    a, b, c = "ufo:mtch:a-1", "ufo:mtch:b-1", "ufo:mtch:c-1"
    sync = LiveSync(reconcile_sec=20.0)
    sync.on_session_start("s", 9.0)
    for fid, t in ((a, 10.0), (b, 11.0), (c, 12.0)):
        _tracked(sync, fid, 9.5)
        sync.on_frame(t)
        sync.on_subscribed(fid, t)
    assert sync.snapshot_due(12.1) == [a, b, c]
    sync.snapshot_failed(b, 12.2, "timeout")
    assert sync.snapshot_due(12.3) == [a, c]                    # zlyhanie = odklad (retry)
    assert sync.snapshot_due(12.2 + sync.retry_sec + 0.1) == [a, b, c]
    assert sync.status(12.3)["snapshots"]["failed"] == 1
    assert sync.status(12.3)["snapshots"]["last_error"] == f"{b}: timeout"

    for fid, t in ((a, 17.4), (b, 17.5), (c, 17.6)):
        sync.on_frame(t)
        sync.apply_snapshot(fid, [], t + 0.05, t + 0.1)
    assert sync.snapshot_due(17.7) == []
    assert sync.status(17.7)["snapshots"]["ok"] == 3
    assert sync.snapshot_due(37.5) == [a]                       # najstaršia snímka prvá
    assert sync.snapshot_due(37.6) == [a, b]
    assert sync.snapshot_due(37.7) == [a, b, c]

    # snímka mimo session sa ignoruje
    sync.on_session_end(38.0, "close")
    sync.apply_snapshot(a, [], 38.1, 38.15)
    assert sync.status(38.2)["ignored"]["snapshot_before_subscribe"] == 1


def test_first_sync_done() -> None:
    """--live-once: hotovo až po objave a snímkach odoberaných zápasov; zlyhaná snímka nečaká donekonečna,
    STALE ani nová session nie sú hotové."""
    a, b = "ufo:mtch:a-1", "ufo:mtch:b-1"
    sync = LiveSync(stale_after=25.0)
    assert not sync.first_sync_done([], 1.0)                       # bez session
    sync.on_session_start("s", 1.0)
    assert not sync.first_sync_done([], 1.5)                       # objav ešte neprebehol
    sync.apply_fixtures([parse_fixture(_fx_dict(fid), REST, 2.0) for fid in (a, b)], 2.0, complete=True)
    assert sync.first_sync_done([], 2.0)                           # 0 odoberaných zápasov = hotovo
    for fid in (a, b):
        sync.on_frame(3.0)
        sync.on_subscribed(fid, 3.0)
    assert not sync.first_sync_done([a, b], 3.1)
    sync.apply_snapshot(a, [], 3.2, 3.3)
    assert not sync.first_sync_done([a, b], 3.4)                   # b ešte bez snímky
    sync.snapshot_failed(b, 3.5, "timeout")
    assert sync.first_sync_done([a, b], 3.6)                       # zlyhanie = nečakať ďalej
    assert not sync.first_sync_done([a, b], 3.0 + 25.0 + 0.1)      # ticho dlhšie ako stale_after
    sync.on_session_start("s2", 30.0)                             # nová session = nové snímky
    for fid in (a, b):
        sync.on_subscribed(fid, 30.0)
    assert not sync.first_sync_done([a, b], 30.1)
    sync.apply_snapshot(a, [], 30.2, 30.3)
    sync.apply_snapshot(b, [], 30.2, 30.3)
    assert sync.first_sync_done([a, b], 30.4)


def test_filters_and_counts() -> None:
    """PRE-MATCH správy, iný šport, nezhody id a neplatné telá sa počítajú a ignorujú."""
    fid = "ufo:mtch:test-1"
    sync = LiveSync(sports=("ufo:sprt:0w",))
    sync.on_frame(1.0)
    sync.on_message(TOPIC_FIXTURES, _fx_msg(fid, kind="PREMATCH"), 1.0)
    sync.on_message(TOPIC_FIXTURES, _fx_msg("ufo:mtch:in-1", sport="ufo:sprt:0x"), 1.1)
    sync.on_message("/topic/offer/sk/market.ufo:mtch:neznamy",
                    _update_msg(_mk("ufo:mtch:neznamy", "ufo:mkt:neznamy-001", 2.0)), 1.2)
    sync.on_message(TOPIC_FIXTURES, {"id": fid, "data": {"id": "ufo:mtch:iny"},
                                     "operation": "UPDATE"}, 1.3)
    sync.on_message(TOPIC_FIXTURES, "nie objekt", 1.4)
    sync.on_message("/topic/offer/sk/market." + fid, {"operation": "DELETE"}, 1.5)
    sync.on_message(TOPIC_MINISCOREBOARD, {"id": "ufo:mtch:neznamy", "data": {}}, 1.6)
    assert sync.raw()["fixtures"] == {}
    ignored = sync.status(1.7)["ignored"]
    assert ignored["prematch_fixture"] == 1 and ignored["other_sport_fixture"] == 1
    assert ignored["market_unknown_fixture"] == 2        # UPDATE aj DELETE na cudzí zápas
    assert ignored["fixture_id_mismatch"] == 1 and ignored["invalid_body"] == 1
    assert ignored["score_unknown_fixture"] == 1
    messages = sync.status(1.7)["messages"]
    assert messages["fixture_update"] == 3, messages            # aj neúspešné UPDATE správy
    assert messages["miniscoreboard"] == 1

    # trh s cudzím fixtureId na topici zápasu sa zahodí; DELETE bez id sa počíta
    _tracked(sync, fid, 2.0)
    sync.on_message("/topic/offer/sk/market." + fid, _update_msg(_mk("ufo:mtch:iny", "ufo:mkt:iny-001", 2.0)), 2.1)
    sync.on_message("/topic/offer/sk/market." + fid, {"operation": "DELETE"}, 2.15)
    ignored = sync.status(2.2)["ignored"]
    assert ignored["market_fixture_mismatch"] == 1 and ignored["market_without_id"] == 1
    assert sync.raw()["fixtures"][fid]["markets"] == {}

    # FIXTURE DELETE neznámeho zápasu sa počíta
    sync.on_message(TOPIC_FIXTURES, {"id": "ufo:mtch:neznamy", "operation": "DELETE",
                                     "type": "FIXTURE"}, 2.3)
    assert sync.status(2.4)["ignored"]["fixture_delete_unknown"] == 1


# ---------------------------------------------------------------------------------------------- snímky a metriky

def test_snapshot_inflight_and_priority() -> None:
    """Rezervácia snímky: bez duplicít, uvoľnenie po dokončení/zlyhaní/timeoute, priorita športov."""
    a, b, p1 = "ufo:mtch:a-1", "ufo:mtch:b-1", "ufo:mtch:p-1"
    sync = LiveSync(priority_sports=("ufo:sprt:0w",))
    sync.on_session_start("s", 100.0)
    for fid, sport, t in ((p1, "ufo:sprt:0w", 101.0), (a, "ufo:sprt:0x", 102.0), (b, "ufo:sprt:0x", 103.0)):
        _tracked(sync, fid, 100.5)
        sync.on_frame(t)
        sync.on_subscribed(fid, t)
    assert sync.snapshot_due(104.0) == [p1, a, b]        # prioritný šport prvý, potom čas SUBSCRIBE
    assert sync.snapshot_started(p1, 104.1)
    assert not sync.snapshot_started(p1, 104.2)          # ten istý zápas práve raz
    assert sync.snapshots_in_flight(104.2) == 1
    assert sync.snapshot_due(104.3) == [a, b]            # rozbehnutá snímka sa preskakuje
    assert sync.status(104.4)["ignored"]["snapshot_start_duplicate"] == 1
    assert sync.status(104.4)["snapshots"]["in_flight"] == 1
    sync.apply_snapshot(p1, [], 104.1, 104.5)            # dokončená = rezervácia sa uvoľní
    assert sync.snapshots_in_flight(104.5) == 0
    assert sync.snapshot_due(104.6) == [a, b]
    sync.snapshot_failed(a, 104.7, "timeout")           # zlyhanie uvoľní tiež (a čaká na odklad)
    assert sync.snapshot_due(104.7) == [b]
    assert sync.snapshot_started(b, 104.8)
    later = 104.9 + sync.inflight_timeout
    sync.on_frame(later)                                 # mŕtve vlákno: rezervácia sa po čase uvoľní
    assert sync.snapshots_in_flight(later) == 0
    assert sync.status(later)["ignored"]["snapshot_inflight_timeout"] == 1
    assert b in sync.snapshot_due(later)
    # bez session (alebo STALE) sa snímky neplánujú a rezervovať sa nedá
    sync2 = LiveSync()
    _tracked(sync2, a, 0.0)
    assert not sync2.snapshot_started(a, 0.1)
    assert sync2.status(0.2)["ignored"]["snapshot_start_unavailable"] == 1


def test_metrics() -> None:
    """Metriky: latencia snímky, čas do prvej použiteľnosti, správy za minútu, obnovy, reconnecty."""
    fid = "ufo:mtch:test-1"
    mid = "ufo:mkt:test-1-001"
    topic = "/topic/offer/sk/market." + fid
    sync = LiveSync(stale_after=1000.0)
    empty = sync.status(0.0)["metrics"]
    assert empty["snapshot_latency_ms"] == {"n": 0, "p50": None, "p95": None, "max": None}
    assert empty["messages_per_minute"] == {"market_update": 0, "market_delete": 0, "fixture_update": 0,
                                            "fixture_delete": 0, "total": 0, "other": 0}
    assert empty["snapshots_in_flight"] == 0 and empty["reconnects_per_hour"] == 0
    sync.on_session_start("s", 1.0)
    _tracked(sync, fid, 1.0)
    sync.on_frame(1.5)
    sync.on_subscribed(fid, 2.0)
    assert sync.snapshot_started(fid, 2.1)
    sync.apply_snapshot(fid, [_mk(fid, mid, 2.0)], 2.1, 2.4)     # 300 ms snímka, 400 ms do použiteľnosti
    sync.on_frame(2.5)
    sync.on_message(topic, _update_msg(_mk(fid, mid, 2.1)), 2.5)
    sync.on_message(topic, _delete_msg(mid), 2.6)
    sync.on_message(TOPIC_FIXTURES, _fx_msg(fid), 2.7)
    sync.on_message(TOPIC_FIXTURES, {"id": fid, "operation": "DELETE", "type": "FIXTURE"}, 2.8)
    sync.on_message(TOPIC_MINISCOREBOARD, {"id": fid, "data": {}}, 2.9)
    sync.on_message("/tema/mimo", {}, 3.0)
    metrics = sync.status(3.1)["metrics"]
    assert set(metrics) == {"snapshot_latency_ms", "first_usable_ms", "messages_per_minute",
                            "reconnects_per_hour", "last_session_duration", "seconds_since_last_frame",
                            "snapshots_in_flight", "initial_pending", "reconcile_corrections"}, metrics
    assert metrics["snapshot_latency_ms"] == {"n": 1, "p50": 300.0, "p95": 300.0, "max": 300.0}
    assert metrics["first_usable_ms"] == {"n": 1, "p50": 400.0, "p95": 400.0, "max": 400.0}
    assert metrics["messages_per_minute"] == {"market_update": 1, "market_delete": 1, "fixture_update": 2,
                                              "fixture_delete": 1, "total": 7, "other": 2}
    assert metrics["reconnects_per_hour"] == 1 and metrics["seconds_since_last_frame"] == 0.6
    assert metrics["snapshots_in_flight"] == 0 and metrics["initial_pending"] == 0
    assert metrics["reconcile_corrections"] == 0
    _jsonable(sync.status(3.1))
    # druhá session: dĺžka tej prvej + miera reconnectov; nová session = čaká sa na prvú snímku
    sync.on_session_start("s2", 4.0)
    sync.on_subscribed(fid, 4.1)
    metrics = sync.status(4.2)["metrics"]
    assert metrics["last_session_duration"] == 3.0 and metrics["reconnects_per_hour"] == 2
    assert metrics["initial_pending"] == 0 and metrics["messages_per_minute"]["total"] == 7
    # nový zápas počas session: čaká na prvú snímku
    other = "ufo:mtch:test-2"
    _tracked(sync, other, 4.3)
    sync.on_frame(4.4)
    sync.on_subscribed(other, 4.5)
    assert sync.status(4.6)["metrics"]["initial_pending"] == 1
    sync.on_session_end(5.0, "close")
    assert sync.status(5.1)["metrics"]["last_session_duration"] == 1.0
    _jsonable(sync.raw())
    # staré session vypadnú z okna hodiny
    starts = sync.status(4000.0)["metrics"]["reconnects_per_hour"]
    assert starts == 0, starts


# ---------------------------------------------------------------------------------------------- runtime

class _FakeTime:
    """Injektovaný čas; posúva ho iba WS vlákno (aby boli testy deterministické a rýchle).

    REST vlákno čas neposúva, takže jeho slučka beží okamžite (žiadne reálne čakanie). Krok 0.05
    znamená: heartbeat po 10 s príde po ~200 kolách WS slučky a STALE sa nestihne, lebo falošné
    spojenie posiela 'h' raz za falošnú sekundu.
    """

    step = 0.05

    def __init__(self, t: float = 1000.0):
        self.t = float(t)
        self.beat = float(t)
        self.slept: list = []

    def clock(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        if threading.current_thread().name == "fortuna-live-ws":
            self.t += min(seconds, self.step)


class _FakeConn:
    """Fake SockJS spojenie: skript rámov, potom 'h' raz za fake sekundu, inak timeout."""

    def __init__(self, fake: _FakeTime, script=()):
        self.fake = fake
        self.script = list(script)
        self.sent: list = []
        self.closed = False
        self.raise_once = False

    def settimeout(self, timeout: float) -> None:
        self.timeout = timeout

    def recv(self) -> str:
        if self.closed:
            raise ConnectionError("zatvorené")
        if self.raise_once:
            self.raise_once = False
            raise ConnectionError("síť")
        if self.script:
            return self.script.pop(0)
        if self.fake.t - self.fake.beat >= 1.0:
            self.fake.beat = self.fake.t
            return "h"
        raise TimeoutError("timeout")

    def send(self, message: str) -> None:
        self.sent.append(message)

    def close(self) -> None:
        self.closed = True


def _frames_of(conn: _FakeConn) -> list:
    """STOMP rámce, ktoré runtime poslal (klientská správa je JSON pole textov)."""
    out = []
    for message in conn.sent:
        payload = json.loads(message)
        for item in payload:
            out.extend(stomp.parse_stomp(item))
    return out


def _subscribed(conn: _FakeConn) -> list:
    return [f.headers.get("destination") for f in _frames_of(conn) if f.command == "SUBSCRIBE"]


class _FakeHTTP:
    """Fake FortunaHTTP: LIVE objavovanie + detail trhov (všetko z fixtures, offline)."""

    def __init__(self, fake: _FakeTime, matches: dict, details: dict, sports=None):
        self.fake = fake
        self.matches = matches
        self.details = details
        self.sports = sports if sports is not None else _load("live_sports.json")
        self.tournaments = _load("live_sport_0w_tournaments.json")["tournaments"]
        self.calls: list = []

    def get(self, path: str, params=None, endpoint: str = "other") -> Result:
        self.calls.append((path, dict(params or {}), endpoint))
        started = self.fake.clock()
        ok, status, data, error = False, 404, None, "not_found"
        if path == "/structure/api/v1_0/live/sports":
            ok, status, data, error = True, 200, self.sports, None
        elif path.endswith("/tournaments") and "/live/sport/" in path:
            sport_id = path.split("/")[6]
            listed = self.tournaments if sport_id == "ufo:sprt:0w" else []
            ok, status, data, error = True, 200, {"sport": {"id": sport_id}, "categories": [],
                                                  "tournaments": listed}, None
        elif "/live/tournament/" in path:
            tid = path.split("/")[6]
            if tid in self.matches:
                ok, status, data, error = True, 200, self.matches[tid], None
        elif "/markets/api/v1_0/fixture/" in path:
            fid = path.split("/")[5]
            if fid in self.details:
                ok, status, data, error = True, 200, self.details[fid], None
        return Result(ok, status, data, error, 0.0, started, self.fake.clock())


def _wait_for(condition, timeout: float = 5.0) -> bool:
    """Čakanie na stav z iného vlákna (reálny čas, testy sú rýchle)."""
    end = time.time() + timeout
    while time.time() < end:
        if condition():
            return True
        time.sleep(0.002)
    return bool(condition())


def test_runtime() -> None:
    """WS vlákno: CONNECT, odbery, heartbeaty, reconnect po 'c' aj výnimke, resubscribe + snímka."""
    fake = _FakeTime()
    match = _load("live_tournament_matches.json")["matches"]["ufo:tour:0w-00f"]
    fixture = json.loads(json.dumps(match["fixtures"][0]))
    fixture["hasMarkets"] = True
    matches = {match["tournament"]["id"]: {"tournament": match["tournament"], "fixtures": [fixture]}}
    http = _FakeHTTP(fake, matches, {FID: _load("detail_1xn-0bo.json")["1371"]["body"]})
    conns: list = []

    def factory(url: str) -> _FakeConn:
        conn = _FakeConn(fake, script=["o", CONNECTED])
        conn.url = url
        conns.append(conn)
        return conn

    live = FortunaLive(http, ws_base="wss://test/stomp", info_url=None, discovery_sec=10_000, max_fixtures=5,
                       heartbeat_sec=10, ws_factory=factory, clock=fake.clock, sleep=fake.sleep)
    live.jitter = lambda: 1.0
    threads: list = []
    try:
        live.start()
        threads = list(live._threads)

        # pripojenie: CONNECT s STOMP 1.2 a správnym heart-beat
        assert _wait_for(lambda: len(conns) == 1 and bool([f for f in _frames_of(conns[0])
                                                           if f.command == "CONNECT"]))
        assert conns[0].url.startswith("wss://test/stomp/")
        connect = next(f for f in _frames_of(conns[0]) if f.command == "CONNECT")
        assert connect.headers == {"accept-version": "1.2", "heart-beat": "10000,10000"}

        # odbery: 2 globálne + market.1xn-0bo, každý práve raz
        assert _wait_for(lambda: len(_subscribed(conns[0])) >= 3)
        destinations = _subscribed(conns[0])
        assert destinations.count("/topic/offer/sk/fixtures") == 1
        assert destinations.count(TOPIC_MINISCOREBOARD) == 1
        assert destinations.count(TOPIC_MARKET) == 1
        assert len(destinations) == 3

        # worker: objavovanie + snímka -> použiteľný zápas
        assert _wait_for(lambda: len(live.views()) == 1)
        view = live.views()[0]
        assert view.fixture.id == FID and len(view.markets) == 41
        status = live.status()
        assert status["ws"]["subscriptions"] == {"total": 3, "market": 1, "overflow": 0,
                                                   "overflow_sample": [],
                                                   "max_fixtures": 5, "pending": 0}
        assert status["snapshots"]["workers"] == 2
        assert status["snapshots"]["in_flight"] <= status["queue"]["snapshot_workers"]   # strop snímok
        assert status["queue"]["subscriptions_pending"] == 0
        assert status["queue"]["snapshots_in_flight"] == status["snapshots"]["in_flight"]
        assert status["discovery"]["fixtures"] == 1 and status["discovery"]["complete"] is True
        assert status["sync"]["state"] == "CONNECTED"
        _jsonable(status)

        # heartbeat sa posiela podľa injektovaného času
        assert _wait_for(lambda: stomp.sockjs_message([stomp.HEARTBEAT]) in conns[0].sent)

        # 'c' rám = koniec session -> reconnect s backoffom, nové odbery aj snímka
        conns[0].script.append('c[3000,"Go away!"]')
        assert _wait_for(lambda: len(conns) >= 2)
        assert _wait_for(lambda: TOPIC_MARKET in _subscribed(conns[1]))
        assert _wait_for(lambda: len(live.views()) == 1)
        status = live.status()
        assert status["ws"]["counters"]["backoff_last"] >= 1.0      # backoff po 'c' ráme
        assert len(fake.slept) > 10 and max(fake.slept) <= live.wait_step   # čaká sa po úsekoch
        assert status["sync"]["sessions"] >= 2
        assert status["ws"]["subscriptions"]["market"] == 1

        # výnimka v recv -> ďalší reconnect a ďalšie odbery
        conns[1].raise_once = True
        assert _wait_for(lambda: len(conns) >= 3)
        assert _wait_for(lambda: TOPIC_MARKET in _subscribed(conns[2]))
        assert _wait_for(lambda: len(live.views()) == 1)
        assert live.status()["ws"]["counters"]["ws_errors"] >= 1
    finally:
        live.stop()
    assert threads and not any(t.is_alive() for t in threads), "stop() nemal nechať vlákna bežať"
    assert not live.status()["running"]
    assert conns[0].closed and conns[1].closed   # ukončené session runtime zavrel


def test_status_exposes_live_http_adaptive_rate() -> None:
    """LIVE runtime zverejní vlastný REST pruh a jeho ohraničený `adaptive_rate` (žiadna požiadavka)."""
    from .api import FortunaHTTP

    class Session:
        headers: dict = {}

    clock = lambda: 1000.0
    http = FortunaHTTP("https://fake-fortuna.test", 0.5, lane="live", session=Session(), clock=clock,
                       rate_wait=lambda *_: None, rate_initial_rps=1, rate_hard_max_rps=2,
                       rate_window_sec=120, rate_state=None)
    status = FortunaLive(http, clock=clock).status()
    assert status["http"]["lane"] == "live"
    rate = status["http"]["adaptive_rate"]
    assert (rate["initial_rps"], rate["hard_max_rps"], rate["adaptive_ceiling_rps"]) == (1.0, 2.0, 1.0)
    assert len(rate["adjustments"]) <= 8 and set(rate["latency_ms"]) == {"p50", "p95"}
    assert len(json.dumps(status["http"])) < 20000


def test_native_handshake_has_no_browser_identity() -> None:
    """Skutočný HTTP upgrade na loopback: natívny klient neposiela cudzí Origin ani session."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from .live import _default_ws_factory

    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            received.append(self.headers)
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    from .live import _websocket

    if _websocket is None:
        raise AssertionError("Test natívneho handshake vyžaduje websocket-client.")

    def fail_on_retry(_seconds: float) -> None:
        raise AssertionError("Natívny handshake musí skončiť HTTP 403 bez ďalšieho pokusu.")

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.timeout = 2.0
    worker = threading.Thread(target=server.handle_request, daemon=True)
    worker.start()
    live = FortunaLive(None, info_url=None, ws_base=f"ws://127.0.0.1:{server.server_port}/stomp",
                       ws_factory=_default_ws_factory)
    live._wait = fail_on_retry  # Backoff je už chyba; stop musí nastaviť samotný runtime.
    try:
        live._ws_loop()
        assert len(received) == 1, "Odmietnutie musí ukončiť pokusy."
        assert live._stop.is_set(), "HTTP 403 musí zastaviť aj REST worker."
        headers = received[0]
        assert headers.get("Origin") is None, "Natívny klient nesmie predstierať pôvod webovej stránky."
        assert (headers.get("User-Agent") or "").startswith("surebet-scanner"), "Klient sa musí pravdivo identifikovať."
        assert headers.get("Cookie") is None and headers.get("Authorization") is None
        assert live.status()["ws"]["terminal_reason"] == "ws_http_403"
    finally:
        live.stop()
        worker.join(timeout=3)
        server.server_close()


def test_runtime_failure_diagnostics_are_public() -> None:
    """Handshake výnimka môže niesť cookies, telo aj URL; nič z toho nesmie skončiť v diagnostike."""
    import io
    from websocket import WebSocketBadStatusException

    secret = "private-handshake-cookie-canary"
    logger = logging.getLogger("surebet.fortuna.live")
    for status in (None, 401, 403, 429, 503):
        fake = _FakeTime()
        http = _FakeHTTP(fake, {}, {}, sports=[])
        failure = (ConnectionError("wss://test/?token=" + secret) if status is None else
                   WebSocketBadStatusException(
                       f"Handshake status {status} -+-+- Set-Cookie: session={secret} -+-+- {secret}",
                       status_code=status, resp_headers={
                           "set-cookie": secret, "authorization": secret, "location": "?token=" + secret,
                           "X-Private": secret, "Server": "cloudflare", "CF-Ray": "0123456789abcdef-BTS",
                           "CF-Mitigated": "challenge", "Content-Type": "text/html",
                       }, resp_body=secret.encode()))

        def factory(_url):
            live._stop.set()            # jeden pokus, nezávisle od testovaného pravidla retry
            raise failure

        live = FortunaLive(http, info_url=None, ws_factory=factory, clock=fake.clock, sleep=fake.sleep)
        live._handshake_failure = {"status": 503, "headers": {}, "body_bytes": 0}
        output = io.StringIO()
        handler = logging.StreamHandler(output)
        level = logger.level
        logger.setLevel(logging.DEBUG)
        logger.addHandler(handler)
        try:
            live._ws_loop()
            public = json.dumps(live.status()) + output.getvalue()
            assert secret not in public, "WS diagnostika nesmie zverejniť autentifikačné dáta."
            if status is not None:
                assert str(status) in live.status()["ws"]["last_error"], "HTTP kód musí zostať diagnostikovateľný."
                diagnostic = live.status()["ws"]["handshake_failure"]
                assert diagnostic == {
                    "status": status, "headers": {
                        "server": "cloudflare", "cf-ray": "0123456789abcdef-BTS",
                        "cf-mitigated": "challenge", "content-type": "text/html",
                    }, "body_bytes": len(secret.encode()),
                }
            else:
                assert live.status()["ws"]["handshake_failure"] is None
        finally:
            logger.removeHandler(handler)
            logger.setLevel(level)
            live.stop()


def test_runtime_refusal_stops_and_invalidates_prices() -> None:
    """401/403/429 aj explicitná challenge ukončia pokusy a vyradia predchádzajúce použiteľné ceny."""
    from websocket import WebSocketBadStatusException
    from types import SimpleNamespace

    for transport in ("info", "handshake"):
        for status in (401, 403, 429, 200):
            fake = _FakeTime()
            sync = LiveSync(clock=fake.clock)
            fid, mid = "ufo:mtch:test-1", "ufo:mkt:stop-1"
            _tracked(sync, fid, 997.0)
            _live(sync, fid, 998.0)
            sync.apply_snapshot(fid, [_mk(fid, mid, 2.5)], 999.0, 999.1)
            assert _odds(sync.views()[0], mid)["1"] == 2.5
            http = _FakeHTTP(fake, {}, {}, sports=[])
            attempts = {"info": 0, "handshake": 0}

            def factory(_url):
                attempts["handshake"] += 1
                if attempts["handshake"] > 1 or transport == "info":
                    live._stop.set()         # ohraničí chybnú implementáciu bez nekonečného testu
                raise WebSocketBadStatusException(
                    "local refusal", status_code=status,
                    resp_headers={"cf-mitigated": "challenge"} if status == 200 else {})

            def info(_url):
                attempts["info"] += 1
                if attempts["info"] > 1:
                    live._stop.set()
                if status == 200:
                    return SimpleNamespace(status_code=200, headers={"cf-mitigated": "challenge"})
                return Result(False, status, None, "blocked")

            live = FortunaLive(http, sync, info_url="https://test/info" if transport == "info" else None,
                               ws_factory=factory, clock=fake.clock, sleep=fake.sleep)
            live.info_fetch = info
            try:
                live._ws_loop()
                assert attempts[transport] == 1, "Odmietnutie nesmie spustiť ďalší pokus."
                if transport == "info":
                    assert attempts["handshake"] == 0
                assert live._stop.is_set(), "REST worker musí vidieť ten istý stop signál."
                assert live.views() == [], "Odmietnutá session nesmie exportovať staré použiteľné kurzy."
                reason = live.status()["ws"]["terminal_reason"]
                assert ("challenge" if status == 200 else str(status)) in reason
            finally:
                live.stop()


def test_runtime_limits() -> None:
    """max_fixtures (overflow v status), filter športov a zlyhaná snímka = nič použiteľné."""
    fake = _FakeTime(2000.0)
    source = _load("live_tournament_matches.json")["matches"]
    matches = {}
    for tid in ("ufo:tour:0w-00f", "ufo:tour:0w-002"):
        match = json.loads(json.dumps(source[tid]))
        for item in match["fixtures"]:
            item["hasMarkets"] = True
        matches[tid] = match
    http = _FakeHTTP(fake, matches, {})                     # chýbajúci detail = zlyhaná snímka
    conns: list = []

    def factory(url: str) -> _FakeConn:
        conn = _FakeConn(fake, script=["o", CONNECTED])
        conns.append(conn)
        return conn

    live = FortunaLive(http, ws_base="wss://test/stomp", info_url=None, discovery_sec=10_000, max_fixtures=1,
                       sports=("ufo:sprt:0w",), heartbeat_sec=10, ws_factory=factory,
                       clock=fake.clock, sleep=fake.sleep)
    live.jitter = lambda: 1.0
    try:
        live.start()
        assert _wait_for(lambda: live.status()["ws"]["subscriptions"]["overflow"] == 1)
        assert _wait_for(lambda: len(_subscribed(conns[0])) >= 3)
        markets = [d for d in _subscribed(conns[0]) if d.startswith("/topic/offer/sk/market.")]
        assert markets == ["/topic/offer/sk/market.ufo:mtch:1xn-00b"], markets   # max 1, triedené
        assert len(live.sync.raw()["fixtures"]) == 2                 # surová vrstva drží všetko
        sport_calls = [path for path, _params, _endpoint in http.calls if "/live/sport/" in path]
        assert sport_calls == ["/structure/api/v1_0/live/sport/ufo:sprt:0w/tournaments"] * len(sport_calls)
        assert sport_calls, "filter športov nemal vynechať všetky športy"
        assert _wait_for(lambda: live.status()["snapshots"]["failed"] >= 1)
        assert live.views() == []                                     # zlyhaná snímka = nepoužiteľné
        _jsonable(live.status())
    finally:
        live.stop()


# ---------------------------------------------------------------------------------------------- snímky runtime

class _ManualTime:
    """Injektovaný čas, ktorý posúva výlučne test; spánok je len krátky reálny (aby sa vlákna striedali)."""

    def __init__(self, t: float = 5000.0):
        self.t = float(t)
        self.beat = float(t)
        self.slept: list = []

    def clock(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        time.sleep(min(seconds, 0.001))


class _GateHTTP:
    """Fake FortunaHTTP: objavovanie hneď, detaily blokované, kým ich test neuvoľní (poradie dokončenia)."""

    def __init__(self, clock: _ManualTime, matches: dict, details: dict):
        self.clock = clock
        self.details = details
        self.base = _FakeHTTP(clock, matches, {}, sports=[])
        self.sports = []
        self.detail_calls: dict = {}
        self.started: list = []
        self.finished: list = []
        self.in_flight = 0
        self.peak = 0
        self._lock = threading.Lock()
        self._gates = {fid: threading.Event() for fid in details}

    def release(self, fid: str) -> None:
        self._gates[fid].set()

    def get(self, path: str, params=None, endpoint: str = "other") -> Result:
        if "/markets/api/v1_0/fixture/" not in path:
            return self.base.get(path, params, endpoint)
        fid = path.split("/")[5]
        started = self.clock.clock()
        with self._lock:
            self.detail_calls[fid] = self.detail_calls.get(fid, 0) + 1
            self.started.append(fid)
            self.in_flight += 1
            self.peak = max(self.peak, self.in_flight)
        try:
            gate = self._gates.get(fid)
            if gate is not None and not gate.wait(10.0):
                return Result(False, None, None, "timeout", 0.0, started, self.clock.clock())
        finally:
            with self._lock:
                self.in_flight -= 1
                self.finished.append(fid)
        data = self.details.get(fid)
        if data is None:
            return Result(False, 404, None, "not_found", 0.0, started, self.clock.clock())
        return Result(True, 200, copy.deepcopy(data), None, 0.0, started, self.clock.clock())


def _sent_topics(conn: _FakeConn, command: str) -> list:
    """Destinácie rámov daného príkazu v poradí odoslania."""
    return [f.headers.get("destination") for f in _frames_of(conn) if f.command == command]


def _unsubscribed(conn: _FakeConn) -> list:
    """Destinácie zrušených odberov (UNSUBSCRIBE nesie len id -> mapuje sa zo SUBSCRIBE)."""
    ids = {f.headers.get("id"): f.headers.get("destination") for f in _frames_of(conn)
           if f.command == "SUBSCRIBE"}
    return [ids.get(f.headers.get("id"), f.headers.get("id"))
            for f in _frames_of(conn) if f.command == "UNSUBSCRIBE"]


def _tracked_fixture(sync: LiveSync, manual: _ManualTime, fid: str, sport: str, start_ms: int) -> None:
    """Zápas príde WS správou (nie objavom) – prežije aj kompletný objav v runtime."""
    manual.t += 0.1
    sync.on_message(TOPIC_FIXTURES, _fx_msg(fid, sport=sport, start_ms=start_ms), manual.t)


def test_runtime_concurrent_snapshots() -> None:
    """Súbežné snímky: strop snapshot_workers, žiadne duplicity, poradie dokončenia voľné a WS správy
    v okne snímky sa zlúčia správne (nový trh z WS zostane, konfliktný je nejednoznačný)."""
    manual = _ManualTime(5000.0)
    ids = ("ufo:mtch:c-1", "ufo:mtch:c-2", "ufo:mtch:c-3")
    details = {fid: [_mk(fid, f"{fid}-m1", 2.5), _mk(fid, f"{fid}-m2", 1.5)] for fid in ids}
    http = _GateHTTP(manual, {}, details)
    sync = LiveSync(clock=manual.clock)
    for index, fid in enumerate(ids):
        _tracked_fixture(sync, manual, fid, "ufo:sprt:0w", 5000000 + index * 1000)
    conns: list = []

    def factory(url: str) -> _FakeConn:
        conn = _FakeConn(manual, script=["o", CONNECTED])
        conns.append(conn)
        return conn

    live = FortunaLive(http, sync, ws_base="wss://test/stomp", info_url=None, discovery_sec=10_000,
                       max_fixtures=10, snapshot_workers=2, ws_factory=factory,
                       clock=manual.clock, sleep=manual.sleep)
    live.jitter = lambda: 1.0
    try:
        live.start()
        assert _wait_for(lambda: len(_subscribed(conns[0])) == 5)      # 2 globálne + 3 trhy
        # strop: dve pool vlákna obsadené, tretí zápas čaká na voľné miesto
        assert _wait_for(lambda: http.in_flight == 2)
        assert http.started == ["ufo:mtch:c-1", "ufo:mtch:c-2"], http.started
        assert http.peak == 2
        assert live.sync.snapshot_due(manual.clock()) == ["ufo:mtch:c-3"]
        assert live.sync.snapshots_in_flight(manual.clock()) == 2
        # WS správy pre zápas s rozbehnutou snímkou (do okna): nový trh aj zmena kurzu
        c1 = "ufo:mtch:c-1"
        manual.t = 5000.4
        live.sync.on_frame(manual.t)
        live.sync.on_message(f"/topic/offer/sk/market.{c1}", _update_msg(_mk(c1, f"{c1}-m3", 4.0)), manual.t)
        live.sync.on_message(f"/topic/offer/sk/market.{c1}", _update_msg(_mk(c1, f"{c1}-m1", 9.9)), manual.t)
        # dokončenie v opačnom poradí, než bolo plánovanie
        manual.t = 5001.0
        http.release("ufo:mtch:c-2")
        assert _wait_for(lambda: "ufo:mtch:c-3" in http.started)     # uvoľnené miesto sa doplní
        assert http.peak == 2 and http.in_flight <= 2
        manual.t = 5002.0
        http.release("ufo:mtch:c-3")
        manual.t = 5003.0
        http.release(c1)
        assert _wait_for(lambda: len(live.views()) == 3)
        assert _wait_for(lambda: live.status()["snapshots"]["in_flight"] == 0)
        view = next(v for v in live.views() if v.fixture.id == c1)
        market_ids = {market.id for market in view.markets}
        assert f"{c1}-m3" in market_ids and f"{c1}-m2" in market_ids
        assert f"{c1}-m1" not in market_ids                     # konflikt v okne = nejednoznačný
        assert live.sync.status(manual.t)["markets"]["ambiguous"] == 1
        # správa až po okne snímky nejednoznačnosť vyrieši
        manual.t = 5004.5
        live.sync.on_frame(manual.t)
        live.sync.on_message(f"/topic/offer/sk/market.{c1}", _update_msg(_mk(c1, f"{c1}-m1", 9.9)), manual.t)
        view = next(v for v in live.views() if v.fixture.id == c1)
        assert _odds(view, f"{c1}-m1") == {"1": 9.9, "2": 2.0}
        assert http.detail_calls == {fid: 1 for fid in ids}     # žiadne duplicitné snímky
        status = live.status()
        assert status["snapshots"]["scheduled"] == 3 and status["snapshots"]["ok"] == 3
        metrics = status["sync"]["metrics"]
        assert metrics["snapshot_latency_ms"]["n"] == 3 and metrics["first_usable_ms"]["n"] == 3
        assert metrics["snapshots_in_flight"] == 0
        _jsonable(status)
    finally:
        live.stop()


def test_runtime_discards_snapshot_from_previous_session() -> None:
    fid, mid = "ufo:mtch:test-reconnect", "ufo:mkt:test-reconnect-001"
    for failed in (False, True):
        manual = _ManualTime(100.0)
        sync = LiveSync(clock=manual.clock)
        _tracked(sync, fid, 100.0)
        _live(sync, fid, 100.0)

        class ReconnectHTTP:
            def get(self, path, *, endpoint):
                if manual.t == 101.0:
                    sync.on_session_end(102.0, "close")
                    sync.on_session_start("s2", 103.0)
                    sync.on_subscribed(fid, 103.1)
                    manual.t = 104.0
                    if failed:
                        return Result(False, 404, None, "not_found", 3.0, 101.0, 104.0)
                    return Result(True, 200, [_mk(fid, mid, 2.0)], None, 3.0, 101.0, 104.0)
                return Result(True, 200, [_mk(fid, mid, 2.6)], None, 0.1, 104.0, 104.1)

        runtime = FortunaLive(ReconnectHTTP(), sync, clock=manual.clock)
        manual.t = 101.0
        with ThreadPoolExecutor(max_workers=1) as pool:
            runtime._pool = pool
            runtime._snapshots()
        assert runtime.views() == [], "snímka zo starej session obnovila kurz"
        with ThreadPoolExecutor(max_workers=1) as pool:
            runtime._pool = pool
            runtime._snapshots()
        assert [_odds(view, mid) for view in runtime.views()] == [{"1": 2.6, "2": 2.0}], (
            "stará požiadavka zablokovala novú snímku"
        )


def test_runtime_reconnect_does_not_queue_behind_old_request() -> None:
    fid = "ufo:mtch:test-busy"
    manual = _ManualTime(100.0)
    sync = LiveSync(clock=manual.clock)
    _tracked(sync, fid, 100.0)
    _live(sync, fid, 100.0)
    started, finish = threading.Event(), threading.Event()

    class BlockingHTTP:
        def get(self, path, *, endpoint):
            started.set()
            assert finish.wait(2.0)
            return Result(True, 200, [], None, 1.0, 100.0, 101.0)

    runtime = FortunaLive(BlockingHTTP(), sync, clock=manual.clock, snapshot_workers=1)
    with ThreadPoolExecutor(max_workers=1) as pool:
        runtime._pool = pool
        try:
            runtime._snapshots()
            assert started.wait(2.0)
            sync.on_session_end(100.1, "close")
            sync.on_session_start("s2", 100.2)
            sync.on_subscribed(fid, 100.3)
            manual.t = 100.4
            assert runtime._snapshots() == 0, "nová snímka čaká vo fronte za starou session"
        finally:
            finish.set()


def test_runtime_incomplete_catalogue_does_not_remove_known_fixture() -> None:
    fake = _ManualTime(100.0)
    tid = "ufo:tour:0w-00f"
    match = _load("live_tournament_matches.json")["matches"][tid]
    fixtures = [dict(match["fixtures"][0], hasMarkets=True)]
    for partial_endpoint in ("sports", "tournaments", "matches"):
        http = _FakeHTTP(fake, {tid: {"fixtures": fixtures}}, {})
        runtime = FortunaLive(http, sports=("ufo:sprt:0w",), clock=fake.clock)
        runtime._discover()
        assert fixtures[0]["id"] in runtime.sync.raw()["fixtures"]
        if partial_endpoint == "sports":
            http.sports = {}
        elif partial_endpoint == "tournaments":
            http.tournaments = {"incomplete": []}
        else:
            http.matches[tid] = {"tournament": match["tournament"]}
        runtime._discover()
        assert runtime.status()["discovery"]["complete"] is False, partial_endpoint
        assert not runtime.sync.raw()["fixtures"][fixtures[0]["id"]]["deleted"], partial_endpoint

    http = _FakeHTTP(fake, {tid: {"fixtures": fixtures}}, {})
    runtime = FortunaLive(http, sports=("ufo:sprt:0w",), clock=fake.clock)
    runtime._discover()
    http.matches[tid] = {"fixtures": []}
    runtime._discover()
    assert runtime.status()["discovery"]["complete"] is True
    assert fixtures[0]["id"] not in runtime.sync.raw()["fixtures"]



def test_runtime_initial_snapshot_progresses_during_catalogue_refresh() -> None:
    fid = "ufo:mtch:discover-busy"
    fake = _ManualTime(100.0)
    sync = LiveSync(clock=fake.clock)
    _tracked(sync, fid, 100.0)
    _live(sync, fid, 100.0)
    detail_started = threading.Event()

    class HTTP:
        def get(self, path, params=None, *, endpoint):
            if endpoint == "detail":
                detail_started.set()
                return Result(True, 200, [_mk(fid, "new", 1.5)], None, 0.1, 100.0, 100.1)
            assert detail_started.wait(1.0), "objavovanie blokuje splatnú LIVE snímku"
            return Result(True, 200, [], None, 1.0, 100.0, 101.0)

    runtime = FortunaLive(HTTP(), sync, clock=fake.clock)
    with ThreadPoolExecutor(max_workers=2) as pool:
        runtime._pool = pool
        runtime._discover()
    assert [_odds(view, "new") for view in runtime.views()] == [{"1": 1.5, "2": 2.0}]


def test_older_catalogue_does_not_reverse_live_market_availability() -> None:
    fid = "ufo:mtch:catalogue-flags"
    sync = LiveSync(clock=lambda: 105.0)
    _tracked(sync, fid, 100.0)
    _live(sync, fid, 100.0)
    snapshot = [_mk(fid, "m", 2.4)]
    sync.apply_snapshot(fid, snapshot, 100.2, 101.0)
    sync.on_frame(103.0)
    for rest_flag, ws_flag in ((False, True), (True, False)):
        rest = parse_fixture(_fx_dict(fid, has_markets=rest_flag), REST, 102.0)
        sync.on_message(TOPIC_FIXTURES, _fx_msg(fid, has_markets=ws_flag), 103.0)
        sync.apply_fixtures([rest], 104.0, complete=True)
        assert bool(sync.views()) is ws_flag


def test_runtime_subscription_priority() -> None:
    """Strop max_fixtures: prioritné športy, najskorší štart, žiadny churn pri novom zápase, vzorka nad stropom."""
    manual = _ManualTime(6000.0)
    http = _FakeHTTP(manual, {}, {}, sports=[])
    conns: list = []

    def factory(url: str) -> _FakeConn:
        conn = _FakeConn(manual, script=["o", CONNECTED])
        conns.append(conn)
        return conn

    sync = LiveSync(clock=manual.clock)
    for fid, sport, start in (("ufo:mtch:x-1", "ufo:sprt:0x", 1000), ("ufo:mtch:x-2", "ufo:sprt:0x", 2000),
                              ("ufo:mtch:p-1", "ufo:sprt:0w", 3000), ("ufo:mtch:p-2", "ufo:sprt:0w", 4000)):
        _tracked_fixture(sync, manual, fid, sport, start)
    live = FortunaLive(http, sync, ws_base="wss://test/stomp", info_url=None, discovery_sec=10_000,
                       max_fixtures=2, priority_sports=("ufo:sprt:0w",), ws_factory=factory,
                       clock=manual.clock, sleep=manual.sleep)
    live.jitter = lambda: 1.0
    market = "/topic/offer/sk/market."
    try:
        live.start()
        assert _wait_for(lambda: len(_sent_topics(conns[0], "SUBSCRIBE")) == 4)
        assert _sent_topics(conns[0], "SUBSCRIBE") == [TOPIC_FIXTURES, market + "ufo:mtch:p-1",
                                                       market + "ufo:mtch:p-2", TOPIC_MINISCOREBOARD]
        subs = live.status()["ws"]["subscriptions"]
        assert subs["overflow"] == 2 and subs["overflow_sample"] == ["ufo:mtch:x-1", "ufo:mtch:x-2"]
        # nový prioritný zápas s najskorším štartom: už odoberané zostávajú (žiadny churn)
        _tracked_fixture(sync, manual, "ufo:mtch:p-0", "ufo:sprt:0w", 500)
        assert _wait_for(lambda: live.status()["ws"]["subscriptions"]["overflow"] == 3)
        subs = live.status()["ws"]["subscriptions"]
        assert subs["overflow_sample"] == ["ufo:mtch:p-0", "ufo:mtch:x-1", "ufo:mtch:x-2"]
        assert len(_sent_topics(conns[0], "SUBSCRIBE")) == 4             # nové odbery žiadne
        assert market + "ufo:mtch:p-0" not in _sent_topics(conns[0], "SUBSCRIBE")
        # DELETE odoberaného zápasu uvoľní miesto najvyššej priorite
        manual.t += 0.1
        sync.on_frame(manual.t)
        sync.on_message(TOPIC_FIXTURES, {"id": "ufo:mtch:p-2", "operation": "DELETE",
                                         "type": "FIXTURE"}, manual.t)
        assert _wait_for(lambda: market + "ufo:mtch:p-0" in _sent_topics(conns[0], "SUBSCRIBE"))
        assert _unsubscribed(conns[0]) == [market + "ufo:mtch:p-2"]
        assert live.status()["ws"]["subscriptions"]["overflow"] == 2
        _jsonable(live.status())
    finally:
        live.stop()


# ---------------------------------------------------------------------------------------------- probe (offline)

class _FakeWS:
    """Fake SockJS spojenie pre r10: na CONNECT pošle CONNECTED, na SUBSCRIBE jednu MESSAGE na topic."""

    def __init__(self, clock, script: list | None = None):
        self.clock = clock
        self.queue: list = list(script or ["o"])
        self.sent: list = []
        self.closed = False
        self.raises: str | None = None

    def settimeout(self, timeout: float) -> None:
        pass

    def recv(self) -> str:
        if self.queue:
            return self.queue.pop(0)
        if self.raises is not None:
            raise ConnectionError(self.raises)
        raise TimeoutError("timeout")

    def send(self, message: str) -> None:
        self.sent.append(message)
        for item in json.loads(message):
            for frame in stomp.parse_stomp(item):
                if frame.command == "CONNECT":
                    self.queue.append(CONNECTED)
                elif frame.command == "SUBSCRIBE":
                    topic = frame.headers["destination"]
                    self.queue.append("a" + stomp.sockjs_message([stomp.encode_frame(
                        "MESSAGE", {"destination": topic, "message-id": "probe"}, "{}")]))

    def close(self) -> None:
        self.closed = True


def test_probe_decisions() -> None:
    """Rozhodovacie funkcie proby: stop podmienky, porovnanie dávky, verdikty a odporúčania rampy."""
    assert probe.stop_reason(Result(True, 200, {})) is None
    assert probe.stop_reason(Result(False, 404, None, "not_found")) is None
    assert "rate_limited" in probe.stop_reason(Result(False, 429, None, "rate_limited"))
    assert "blocked" in probe.stop_reason(Result(False, 403, None, "blocked"))
    assert "server_error" in probe.stop_reason(Result(False, 500, None, "server_error"))
    assert probe.stop_reason(Result(False, None, None, "timeout")) is None
    assert probe.stop_reason(Result(False, None, None, "timeout"), timeouts=True) == "timeout"

    single = {"f1": {"m1": {"o1": 2.0, "o2": 3.0}, "m2": {"o3": 1.5}}}
    same = {"f1": {"m1": {"o1": 2.0, "o2": 3.0}, "m2": {"o3": 1.5}}}
    assert probe.overview_diff(single, same)["ok"]
    moved = probe.overview_diff(single, {"f1": {"m1": {"o1": 2.1, "o2": 3.0}, "m2": {"o3": 1.5}}})
    assert moved["ok"] and moved["odds_changed"] == 1        # pohyb kurzu nie je nesúlad
    missing = probe.overview_diff(single, {"f1": {"m1": {"o1": 2.0}, "m2": {"o3": 1.5}}})
    assert not missing["ok"] and missing["outcomes_missing"] == 1
    gone = probe.overview_diff(single, {})
    assert not gone["ok"] and gone["fixtures_missing"] == ["f1"]
    extra = probe.overview_diff(single, {"f1": dict(same["f1"], m3={}), "f2": {}})
    assert not extra["ok"] and extra["markets_extra"] == 1 and extra["fixtures_extra"] == ["f2"]
    assert len(probe.overview_diff(single, {}, )["examples"]) <= 5
    index = probe._overview_index({"f": [{"id": "m", "outcomes": [{"id": "o", "odds": 1.5}]}]})
    assert index == {"f": {"m": {"o": 1.5}}}

    steps = [{"in_flight": 1, "min_interval": 0.5, "verdict": "ok", "p95_ms": 100.0},
             {"in_flight": 2, "min_interval": 0.25, "verdict": "ok", "p95_ms": 150.0},
             {"in_flight": 4, "min_interval": 0.125, "verdict": "degraded", "p95_ms": 900.0,
              "stopped": "p95 > 2x prvý krok"}]
    rec = probe.ramp_recommendation(steps)
    assert rec["last_clean"] == {"in_flight": 2, "min_interval": 0.25}
    assert rec["workers"] == 1 and rec["min_interval"] == 0.5      # rezerva: polovica, 2× odstup
    assert not rec["capped"]
    assert probe.ramp_recommendation([])["workers"] is None
    assert probe.ramp_verdict({"in_flight": 8, "p95_ms": 300.0}, 100.0) == "degraded"
    assert probe.ramp_verdict({"in_flight": 8, "p95_ms": 90.0, "errors": {"timeout": 1}}, 100.0) == "error"
    assert probe.ramp_verdict({"stopped": "rate_limited (HTTP 429)"}, 100.0) == "stopped"
    assert probe.ramp_verdict({"p95_ms": 90.0}, None) == "ok"
    capped = probe.ramp_recommendation([{"in_flight": 8, "min_interval": 0.0625, "verdict": "ok",
                                         "p95_ms": 120.0}])
    assert capped["capped"] and capped["workers"] == 4 and capped["min_interval"] == 0.125

    assert probe.ws_step_plan(300, 200) == [10, 25, 50, 100, 200]
    assert probe.ws_step_plan(30, 200) == [10, 25, 30]
    assert probe.ws_step_plan(5, 200) == [5]
    assert probe.ws_step_plan(0, 200) == [] and probe.ws_step_plan(50, 25) == [10, 25]
    assert probe.ws_step_result(10, 60.0, 5, 3, 0, None)["verdict"] == "ok"
    assert probe.ws_step_result(10, 60.0, 0, 0, 0, None)["verdict"] == "silent"
    assert probe.ws_step_result(10, 5.0, 0, 0, 0, None)["verdict"] == "ok"       # krátky krok ešte nič
    assert probe.ws_step_result(25, 60.0, 5, 0, 1, None)["verdict"] == "error"
    assert probe.ws_step_result(25, 60.0, 5, 0, 0, 'close [3000,"Go away!"]')["verdict"] == "disconnect"
    steps10 = [{"subscriptions": 10, "verdict": "ok"}, {"subscriptions": 25, "verdict": "ok"},
               {"subscriptions": 50, "verdict": "disconnect", "stop_reason": "close"}]
    verdict = probe.ws_verdict(steps10)
    assert verdict["last_clean"] == 25 and verdict["max_fixtures"] == 25
    assert not verdict["capped"] and verdict["stop_reason"] == "close"
    assert probe.ws_verdict([])["max_fixtures"] is None


def test_probe_ws_capacity() -> None:
    """R10 offline: JEDNO spojenie, kroky odberov, správy na topic; ERROR/odpojenie meranie ukončí."""
    clock = [1000.0]

    def now() -> float:
        return clock[0]

    def nap(seconds: float) -> None:
        clock[0] += seconds

    created: list = []

    def factory(url: str) -> _FakeWS:
        conn = _FakeWS(clock)
        created.append(conn)
        return conn

    ids = [f"ufo:mtch:p-{i:02d}" for i in range(30)]
    report = probe.ws_capacity(ids, "wss://test/stomp/123/abc/websocket", [10, 25, 30], 0.2, factory,
                               clock=now, sleep=nap, poll=0.05)
    assert len(created) == 1, "r10 nesmie otvárať ďalšie spojenia"
    assert created[0].closed
    assert [step["subscriptions"] for step in report["steps"]] == [10, 25, 30]
    assert all(step["verdict"] == "ok" for step in report["steps"]), report["steps"]
    assert all(step["topics_with_messages"] == step["subscriptions"] for step in report["steps"])
    assert report["subscriptions"] == 30 and report["recommendation"]["max_fixtures"] == 30
    assert len(report["messages_per_topic"]) == 25               # vzorka je stropovaná
    assert _sub_count_ok(created[0], 30)

    # ERROR rám v druhom kroku: meranie končí, odporúčaním je posledný čistý krok
    clock[0] = 2000.0
    errors: list = []

    def factory_error(url: str) -> _FakeWS:
        conn = _ErrorWS(clock, fail_at=12)
        errors.append(conn)
        return conn

    report = probe.ws_capacity(ids, "wss://test/stomp/123/abc/websocket", [10, 25, 30], 0.2,
                               factory_error, clock=now, sleep=nap, poll=0.05)
    assert len(errors) == 1
    verdicts = [step["verdict"] for step in report["steps"]]
    assert verdicts == ["ok", "error"], report["steps"]
    assert report["recommendation"]["max_fixtures"] == 10


class _ErrorWS(_FakeWS):
    """Fake spojenie, ktoré po `fail_at`-tom odbere pošle ERROR rám (server odmietol veľa odberov)."""

    def __init__(self, clock, fail_at: int = 12):
        super().__init__(clock)
        self.fail_at = fail_at
        self.subs = 0

    def send(self, message: str) -> None:
        super().send(message)
        for item in json.loads(message):
            for frame in stomp.parse_stomp(item):
                if frame.command != "SUBSCRIBE":
                    continue
                self.subs += 1
                if self.subs == self.fail_at:
                    self.queue.append("a" + stomp.sockjs_message([stomp.encode_frame(
                        "ERROR", {"message": "too many subscriptions"}, "")]))


class _StepHTTP:
    """Fake klient proby pre jeden krok rampy: pevná latencia a prípadná chyba."""

    def __init__(self, elapsed: float, error: str | None = None):
        self.elapsed, self.error = elapsed, error

    def get(self, path: str, params=None, endpoint: str = "other") -> Result:
        ok = self.error is None
        return Result(ok, 200 if ok else 429, {} if ok else None, self.error, self.elapsed, 0.0, 0.0)


def test_probe_ramp() -> None:
    """R9 offline: rastúca latencia sa zastaví na 2× p95, chyba okamžite; odporúčanie má rezervu."""
    profiles = {1: _StepHTTP(0.10), 2: _StepHTTP(0.15), 4: _StepHTTP(0.50)}
    made: list = []

    def factory(in_flight: int, interval: float) -> _StepHTTP:
        made.append((in_flight, interval))
        return profiles[in_flight]

    report = probe.run_ramp(["ufo:mtch:p-1", "ufo:mtch:p-2"], per_step=6,
                            steps=((1, 0.5), (2, 0.25), (4, 0.125)), max_requests=60,
                            http_factory=factory, clock=lambda: 1.0)
    assert made == [(1, 0.5), (2, 0.25), (4, 0.125)]
    assert [step["verdict"] for step in report["steps"]] == ["ok", "ok", "degraded"]
    assert all(step["requests"] == 6 for step in report["steps"])
    assert report["steps"][0]["p95_ms"] == 100.0 and report["steps"][2]["p95_ms"] == 500.0
    assert "p95" in report["stopped"]
    rec = report["recommendation"]
    assert rec["last_clean"] == {"in_flight": 2, "min_interval": 0.25}
    assert rec["workers"] == 1 and rec["min_interval"] == 0.5 and not rec["capped"]
    assert report["requests"] == 18

    # 429 v druhom kroku: okamžitý koniec, odporúčanie len z posledného čistého kroku
    bad = {1: _StepHTTP(0.10), 2: _StepHTTP(0.10, "rate_limited"), 4: _StepHTTP(0.10)}
    report = probe.run_ramp(["ufo:mtch:p-1"], per_step=3, steps=((1, 0.5), (2, 0.25), (4, 0.125)),
                            max_requests=60, http_factory=lambda n, i: bad[n], clock=lambda: 1.0)
    assert [step["verdict"] for step in report["steps"]] == ["ok", "stopped"]
    assert "rate_limited" in report["stopped"]
    assert report["recommendation"]["last_clean"] == {"in_flight": 1, "min_interval": 0.5}

    # Po STOP smú dobehnúť len už rozbehnuté requesty, nie zvyšok kroku či ďalší krok rampy.
    for in_flight in (1, 4):
        for status, error in ((401, "blocked"), (403, "blocked"), (429, "rate_limited"),
                              (500, "server_error"), (None, "timeout"), (200, "invalid_json")):
            calls = []

            class RefusingHTTP:
                def get(self, path, params=None, endpoint="other"):
                    calls.append(path)
                    return Result(False, status, None, error, 0.1, 0.0, 0.1)

            report = probe.run_ramp(["ufo:mtch:p-1"], per_step=6,
                                    steps=((in_flight, 0.5), (8, 0.25)), max_requests=12,
                                    http_factory=lambda n, i: RefusingHTTP())
            assert 1 <= len(calls) <= in_flight, (in_flight, status, error, calls)
            assert len(report["steps"]) == 1 and error in report["stopped"]

    # tvrdý strop požiadaviek a prázdny vstup
    report = probe.run_ramp(["ufo:mtch:p-1"], per_step=5, steps=((1, 0.5), (2, 0.25), (4, 0.125)),
                            max_requests=6, http_factory=lambda n, i: _StepHTTP(0.1), clock=lambda: 1.0)
    assert report["requests"] == 6 and len(report["steps"]) == 2
    assert "limit" in report["stopped"]
    empty = probe.run_ramp([], per_step=5)
    assert empty["steps"] == [] and empty["recommendation"]["workers"] is None and empty["error"]


def test_snapshot_detail_results():
    fid, mid = "ufo:mtch:test-detail", "ufo:mkt:test-detail-1"
    sync = LiveSync(stale_after=1000.0)

    def details():
        return sync.status(10.0)["snapshots"]["detail_results"]

    _tracked(sync, fid, 1.0)
    _live(sync, fid, 2.0)
    assert details() == {"unconfirmed": 1, "nonempty": 0, "empty": 0, "failed": 0}
    sync.apply_snapshot(fid, [{}], 2.5, 3.0)
    assert not sync.views(3.0)[0].markets and details()["nonempty"] == 1

    sync.on_message("/topic/offer/sk/market." + fid, _update_msg(_mk(fid, mid, 2.1)), 4.0)
    sync.apply_snapshot(fid, {fid: []}, 4.1, 4.2)
    assert sync.views(4.2)[0].markets and details()["empty"] == 1  # WS a REST sú nezávislé
    sync.apply_snapshot(fid, {}, 5.0, 5.1)
    assert sync.views(5.1)[0].markets and details()["failed"] == 1 and details()["empty"] == 0

    sync.apply_snapshot(fid, [], 5.5, 5.6)
    assert details()["empty"] == 1
    sync.on_message(TOPIC_FIXTURES, _fx_msg(fid, has_markets=False), 6.0)
    sync.on_message(TOPIC_FIXTURES, _fx_msg(fid), 7.0)
    assert details()["unconfirmed"] == 1 and details()["empty"] == 0


def _sub_count_ok(conn: _FakeWS, expected: int) -> bool:
    """Odoslané SUBSCRIBE rámce (každý topic práve raz)."""
    subs = [f for message in conn.sent for item in json.loads(message)
            for f in stomp.parse_stomp(item) if f.command == "SUBSCRIBE"]
    topics = [f.headers["destination"] for f in subs]
    return len(topics) == expected and len(set(topics)) == expected


def run() -> float:
    """Spustí všetky testy; vráti trvanie v sekundách."""
    tests = (test_stomp_codec, test_stomp_fixture_frames, test_replay_ws_1310, test_ws_354_lifecycle,
             test_ehokej_line_change, test_race_ambiguity, test_stale_and_session, test_snapshot_schedule,
             test_first_sync_done, test_filters_and_counts, test_snapshot_inflight_and_priority, test_metrics,
             test_snapshot_detail_results,
             test_runtime, test_status_exposes_live_http_adaptive_rate,
             test_native_handshake_has_no_browser_identity, test_runtime_failure_diagnostics_are_public,
             test_runtime_refusal_stops_and_invalidates_prices, test_runtime_limits, test_runtime_concurrent_snapshots,
             test_runtime_discards_snapshot_from_previous_session,
             test_runtime_reconnect_does_not_queue_behind_old_request,
             test_runtime_incomplete_catalogue_does_not_remove_known_fixture,
             test_runtime_initial_snapshot_progresses_during_catalogue_refresh,
             test_older_catalogue_does_not_reverse_live_market_availability,
             test_runtime_subscription_priority, test_probe_decisions, test_probe_ramp,
             test_probe_ws_capacity)
    logger = logging.getLogger("surebet.fortuna.live")
    previous = logger.level
    logger.setLevel(logging.CRITICAL)          # očakávané výpadky v testoch nemajú zahlcovať výstup
    started = time.time()
    try:
        for test in tests:
            test()
    finally:
        logger.setLevel(previous)
    duration = time.time() - started
    assert duration < 10.0, f"testy trvali {duration:.2f} s"
    print(f"tests_live: OK – {len(tests)} scenárov offline ({duration:.2f} s)")
    return duration


if __name__ == "__main__":
    run()
