"""Offline regresie Fortuna browser feedu (protokol 2): rozšírenie -> receiver -> hub.

Žiadna komunikácia s Fortunou; používajú sa iba lokálne fixtures a vymyslené testovacie správy.
Pokrývajú sa požiadavky zmluvy: súvislý ACK viazaný na identitu zdroja, diery/duplicity,
staršie generácie, nemenné REST capture dvojice, kvalifikovaná LIVE základňa až po SUBSCRIBE,
izolácia fyzických socketov, UNSUBSCRIBE iba s id, race/tombstone, overview DELETE, filtre
odkazov, sanitizácia záznamu, offline prehratie a klasifikácia REST diagnostiky (očakávané 404
vs. viditeľné zlyhania, dedup vzorov ciest).
"""
from __future__ import annotations

import gzip
import json
import tempfile
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from ..ingestion.transport import stomp
from ..bookmakers.fortuna.hub_source import LIVE as LIVE_SOURCE, PREMATCH, HubSource
from ..bookmakers.fortuna.tests_hub import Wire
from . import __main__ as feed_main
from .hub import FeedHub
from .receiver import Receiver

FIXTURES = Path(__file__).resolve().parent.parent / "fortuna" / "fixtures"
GOLDEN_FID = "ufo:mtch:1xn-014"
GOLDEN_MARKETS = 1706
GOLDEN_OUTCOMES = 2796
GOLDEN_OPEN_ONE = 4          # OPEN outcomes s odds=1.0, ktoré sa musia zachovať


class Clock:
    """Posuvné hodiny pre deterministické časy (testy nemenia systémový čas)."""

    def __init__(self, now: float = 0.0):
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def set(self, value: float) -> None:
        self.now = float(value)


def _source(tab: int = 7, generation: int = 1, run: str = "run-1", client: str = "client-1") -> dict:
    return {"client_instance": client, "run_id": run, "tab_id": tab, "generation": generation,
            "path": "/stavkovanie/hokej"}


def _msg(seq: int, type_: str, at: float = 0.0, **fields) -> dict:
    return {"seq": seq, "type": type_, "at": at, **fields}


def sockjs_text(frame: str) -> str:
    """Server SockJS správa ``a["rám"]`` (tvar z reálneho záznamu)."""
    return "a[" + json.dumps(frame, ensure_ascii=False) + "]"


def stomp_message(destination: str, body: dict) -> str:
    body_text = json.dumps(body, ensure_ascii=False)
    frame = stomp.encode_frame("MESSAGE", {"destination": destination,
                                           "content-length": str(len(body_text.encode("utf-8")))},
                               body_text)
    return sockjs_text(frame)


def _market(mid: str, fid: str = "ufo:mtch:aa", odds=(1.95, 2.10), kind: str = "LIVE") -> dict:
    return {"id": mid, "fixtureId": fid, "marketTypeId": "ufo:mtyp:0w-0d",
            "marketTypeName": "Víťaz zápasu do rozhodnutia", "name": "Víťaz zápasu do rozhodnutia",
            "kind": kind, "syntheticGroupKey": "winner(incl._ot_and_decisive_so)",
            "outcomes": [{"id": mid + "-1", "marketId": mid, "name": "1", "odds": odds[0],
                          "displayType": "OPEN"},
                         {"id": mid + "-2", "marketId": mid, "name": "2", "odds": odds[1],
                          "displayType": "OPEN"}]}


def _fixture(fid: str = "ufo:mtch:aa", **over) -> dict:
    data = {"id": fid, "sportId": "ufo:sprt:0w", "categoryId": "ufo:cat:0w-0",
            "tournamentId": "ufo:tour:0w-00", "kind": "LIVE", "status": "ACTIVE", "name": "A - B",
            "startDatetime": 1794481200000, "hasMarkets": True, "totalMarketCount": 1,
            "sportSeoName": "hokej", "categorySeoName": "hokej", "tournamentSeoName": "nhl",
            "seoName": "a-b",
            "participants": [{"id": "t1", "name": "Detroit", "type": "HOME"},
                             {"id": "t2", "name": "Boston", "type": "AWAY"}]}
    data.update(over)
    return data


def _matches_body(fid: str = "ufo:mtch:aa", **over) -> dict:
    return {"tournament": {"id": "ufo:tour:0w-00", "sportId": "ufo:sprt:0w", "name": "NHL",
                            "fixturesCount": 1, "features": ["MATCHES"]},
            "fixtures": [_fixture(fid, **over)]}


class Flow:
    """Skladanie dávky protokolu 2 (sekvencie od 1, časy po krokoch)."""

    def __init__(self, source: dict | None = None, at: float = 100.0, socket: str = "s1",
                 after: int = 0):
        self.source = source or _source()
        self.messages: list[dict] = []
        self.seq = int(after)
        self.at = float(at)
        self.socket = socket

    def add(self, type_: str, at: float | None = None, **fields) -> "Flow":
        self.seq += 1
        self.messages.append(_msg(self.seq, type_, self.at if at is None else at, **fields))
        return self

    def connect(self, at: float | None = None, socket: str | None = None) -> "Flow":
        sock = socket or self.socket
        return self.add("ws_open", at, socket=sock).add("ws_connected", at, socket=sock)

    def subscribe(self, fid: str, sub: str = "sub-1", at: float | None = None,
                  socket: str | None = None) -> "Flow":
        return self.add("ws_subscribe", at, socket=socket or self.socket, subscription_id=sub,
                        destination="/topic/offer/sk/market." + fid)

    def unsubscribe(self, sub: str = "sub-1", at: float | None = None,
                    socket: str | None = None) -> "Flow":
        return self.add("ws_unsubscribe", at, socket=socket or self.socket, subscription_id=sub)

    def frame(self, data: str, at: float | None = None, socket: str | None = None,
              direction: str = "received") -> "Flow":
        return self.add("ws_frame", at, socket=socket or self.socket, direction=direction, data=data)

    def ws_market(self, fid: str, body: dict, at: float | None = None,
                  socket: str | None = None) -> "Flow":
        return self.frame(stomp_message("/topic/offer/sk/market." + fid, body), at, socket)

    def heartbeat(self, at: float | None = None, socket: str | None = None) -> "Flow":
        return self.add("ws_heartbeat", at, socket=socket or self.socket)

    def matches(self, fid: str = "ufo:mtch:aa", at: float | None = None, **over) -> "Flow":
        return self.add("rest", at, url_path="/offer/structure/api/v1_0/tournament/ufo:tour:0w-00/matches",
                        status=200, request_started_at=self.at, request_finished_at=self.at,
                        body=_matches_body(fid, **over))

    def detail(self, fid: str, body, request_started_at: float, request_finished_at: float,
               at: float | None = None) -> "Flow":
        return self.add("rest", at, url_path=f"/offer/markets/api/v1_0/fixture/{fid}/markets",
                        status=200, request_started_at=request_started_at,
                        request_finished_at=request_finished_at, body=body)

    def ingest(self, hub: FeedHub) -> int:
        return hub.ingest(self.source, self.messages)


def _golden_detail() -> list:
    with gzip.open(FIXTURES / "detail_1xn-014.json.gz", "rb") as handle:
        return json.load(handle)


def _market_ids(record: dict) -> list:
    return [item.get("id") for item in record["raw"]]


def _export(hub: FeedHub, live: bool = True) -> list:
    """Nový exportný reťazec: hub -> kontrakt. Vráti Fixture daného režimu (bez HTTP)."""
    batches = HubSource(hub, clock=hub.clock).collect()
    return [fixture for batch in batches
            if batch.source == (LIVE_SOURCE if live else PREMATCH) for fixture in batch.fixtures]


def _nothing(hub: FeedHub) -> bool:
    return _export(hub) == [] and _export(hub, live=False) == []


def _live_prices(hub: FeedHub) -> dict:
    """ID trhu -> kurz prvého výsledku v LIVE exporte; prázdny slovník = nič sa neexportuje."""
    exported = _export(hub)
    return {market.id: market.selections[0].price for market in exported[0].markets} if exported else {}


def test_contiguous_ack_and_source_identity() -> None:
    hub = FeedHub(clock=Clock(0.0), stale_after=25.0)
    src = _source()
    first = Flow(src, at=1.0).add("attached", path="/stavkovanie/hokej")
    assert first.ingest(hub) == 1
    assert hub.last_batch["status"] == "ok" and hub.last_batch["contiguous"] == 1
    # duplicitná dávka je idempotentná a nesmie vymyslieť ďalší seq
    assert first.ingest(hub) == 1
    assert hub.last_batch["contiguous"] == 1
    assert hub.status()["stats"].get("messages_duplicate") == 1
    # diera: [3] potvrdí iba dovtedajší súvislý prefix, nikdy nie prijaté 3
    gap = Flow(src, at=2.0, after=2).add("attached", at=2.0)
    assert gap.ingest(hub) == 1
    assert hub.last_batch["status"] == "gap" and hub.last_batch["reason"] == "gap"
    assert hub.last_batch["received"] == 3
    assert "seq_gap" in {err["code"] for err in hub.errors()}
    # dorobený chýbajúci seq posunie súvislý prefix na 3; dôveru to samo neobnoví
    fill = Flow(src, at=2.5, after=1).add("attached", at=2.5)
    assert fill.ingest(hub) == 3
    assert hub.last_batch["status"] == "invalidated"
    # staršia generácia musí zlyhať
    try:
        hub.ingest(dict(src, generation=0), [_msg(1, "attached", 3.0)])
        raise AssertionError("staršia generácia musí vyhodiť ValueError")
    except ValueError:
        pass
    # normálne ukončenie zdroja (detached) ukončí iba tento zdroj
    closing = Flow(src, at=4.0, after=3).add("detached", at=4.0)
    assert closing.ingest(hub) == 4
    assert hub.last_batch["status"] == "invalidated" and hub.last_batch["reason"] == "detached"
    assert hub.last_batch["ended"] is True
    source = hub.status()["sources"][hub.last_batch["source_key"]]
    assert source["generation"] == 1 and source["contiguous"] == 4 and source["ended"] is True


def test_receiver_binds_epoch_and_ack_shape() -> None:
    rec = Receiver(clock=Clock(1000.0), stale_after=25.0)
    payload = {"protocol": 2, "receiver_epoch": "epoch",
               "client": {"instance_id": "client-one"}, "run_id": "run-one",
               "source": {"tab_id": 10, "generation": 1, "path": "/stavkovanie/test"},
               "messages": [{"seq": 1, "type": "attached", "at": 1000.0}]}
    ack = rec.ingest(payload)
    assert ack["ack"] == 1 and ack["protocol"] == 2 and ack["receiver_epoch"] == "epoch"
    assert (ack["client_instance"], ack["run_id"], ack["tab_id"], ack["generation"]) == (
        "client-one", "run-one", 10, 1)
    assert ack["status"] == "ok" and ack["ended"] is False and isinstance(ack["revision"], int)
    assert rec.ingest(payload)["ack"] == 1          # duplicitný retry po strate odpovede
    try:
        rec.ingest(dict(payload, receiver_epoch="iná"))
        raise AssertionError("zmena receiver epoch musí zlyhať")
    except ValueError:
        pass
    try:
        rec.ingest({"protocol": 1, "messages": []})
        raise AssertionError("protokol 1 musí zlyhať")
    except ValueError:
        pass
    try:
        rec.ingest({"protocol": 2, "receiver_epoch": "epoch", "client": {}, "run_id": "r",
                    "source": {"tab_id": 1, "generation": 1}, "messages": []})
        raise AssertionError("chýbajúca identita musí zlyhať")
    except ValueError:
        pass


def test_catalog_discovery_and_revisions() -> None:
    hub = FeedHub(clock=Clock(10.0), stale_after=25.0)
    sports = json.loads((FIXTURES / "structure_sports_all.json").read_text(encoding="utf-8"))
    matches = json.loads((FIXTURES / "structure_tournament_matches.json").read_text(encoding="utf-8"))
    tid = sorted(matches)[0]
    body = matches[tid]
    tournament = body["tournament"]
    fid = body["fixtures"][0]["id"]
    flow = Flow(_source(), at=10.0)
    flow.add("attached", path="/stavkovanie/hokej", at=10.0)
    flow.add("rest", at=10.1, url_path="/offer/structure/api/v1_0/sports", status=200,
             request_started_at=10.0, request_finished_at=10.1, body=sports)
    flow.add("rest", at=10.2, url_path=f"/offer/structure/api/v1_0/sport/{sports[0]['id']}/tournaments",
             status=200, request_started_at=10.1, request_finished_at=10.2,
             body={"sport": sports[0], "categories": [{"id": "ufo:cat:0w-0", "name": "Hokej"}],
                   "tournaments": [tournament]})
    flow.add("rest", at=10.3, url_path=f"/offer/structure/api/v1_0/tournament/{tid}/matches",
             status=200, request_started_at=10.2, request_finished_at=10.3, body=body)
    flow.add("links", at=10.4,
             hrefs=["https://www.ifortuna.sk/stavkovanie/hokej/nhl?tab=matches&filter=all",
                    "https://www.ifortuna.sk/ucet/prihlasenie?token=SECRET123"])
    flow.ingest(hub)
    catalog = hub.catalog()
    sport = next(item for item in catalog["sports"] if item["id"] == sports[0]["id"])
    assert sport["name"] == sports[0]["name"] and sport["seo"] == sports[0]["seoName"]
    assert sport["prematch"] is True and sport["fixtures_count_prematch"] == sports[0].get("fixturesCount")
    assert catalog["categories"][0]["id"] == "ufo:cat:0w-0"
    tournament_item = next(item for item in catalog["tournaments"] if item["id"] == tid)
    assert tournament_item["matches_captured"] is True
    assert tournament_item["declared_fixtures"] == tournament.get("fixturesCount")
    assert [item["url"] for item in catalog["links"]] == [
        "https://www.ifortuna.sk/stavkovanie/hokej/nhl?tab=matches&filter=all"]
    assert any(err["code"] == "link_rejected" for err in hub.errors())
    records = {item["fixture_id"]: item for item in hub.records()}
    assert fid in records
    discovered = records[fid]
    assert discovered["markets"] == [] and discovered["raw"] == [] and discovered["raw_source"] is None
    assert discovered["from_structure"] is True and discovered["complete_detail"] is False
    assert discovered["stale"] is True and discovered["fixture"]["id"] == fid
    revision = hub.revision
    assert hub.records(since_revision=revision) == []
    # zastavenie zberu musí posunúť revízie, aby dashboard obnovil STALE stav
    hub.invalidate("zastavené používateľom")
    changed = hub.records(since_revision=revision)
    assert changed and all(item["revision"] > revision for item in changed)
    assert hub.status()["invalidated"] == "zastavené používateľom"
    assert _nothing(hub)


def test_golden_detail_is_immutable_capture_pair() -> None:
    hub = FeedHub(clock=Clock(1000.0), stale_after=25.0)
    body = _golden_detail()
    fixture = {"id": GOLDEN_FID, "sportId": "ufo:sprt:0w", "kind": "PREMATCH",
               "status": "ACTIVE", "name": "Třinec - Liberec", "startDatetime": 1794481200000,
               "hasMarkets": True, "sportSeoName": "hokej", "categorySeoName": "hokej",
               "tournamentSeoName": "extraliga", "seoName": "trinec-liberec"}
    flow = Flow(_source(), at=1000.0)
    flow.add("attached", at=1000.0, path="/stavkovanie/hokej/extraliga/trinec-liberec")
    flow.add("rest", at=1000.5,
             url_path="/offer/structure/api/v1_0/tournament/ufo:tour:1xn-014/matches", status=200,
             request_started_at=1000.2, request_finished_at=1000.4,
             body={"tournament": {"id": "ufo:tour:1xn-014", "name": "Extraliga",
                                  "fixturesCount": 1},
                   "fixtures": [fixture]})
    flow.detail(GOLDEN_FID, body, 1001.0, 1001.5, at=1001.6)
    flow.ingest(hub)
    captures = hub.snapshot_captures()
    assert len(captures) == 1
    capture = captures[0]
    assert capture["fixture_id"] == GOLDEN_FID and isinstance(capture["capture_id"], str)
    assert capture["at"] == 1001.5 and capture["request_started_at"] == 1001.0
    assert capture["fixture"] == fixture          # nemenná kópia identity v čase capture
    assert len(capture["raw"]) == GOLDEN_MARKETS and capture["raw"] == body
    assert len(capture["parsed"]) == GOLDEN_MARKETS
    assert sum(len(market.outcomes) for market in capture["parsed"]) == GOLDEN_OUTCOMES
    assert all(market.id.startswith("ufo:mkt:1xn-014") for market in capture["parsed"])
    accepted = [outcome for market in capture["parsed"] for outcome in market.outcomes
                if outcome.display_type == "OPEN" and outcome.raw_odds == 1.0]
    assert len(accepted) == GOLDEN_OPEN_ONE        # OPEN s odds=1.0 sa nesmie stratiť
    assert all(outcome.odds is None for outcome in accepted)
    assert capture["parser_issues"]["invalid_odds"] >= GOLDEN_OPEN_ONE
    record = next(item for item in hub.records() if item["fixture_id"] == GOLDEN_FID)
    assert record["complete_detail"] is True and record["raw_source"] == "detail"
    assert len(record["raw"]) == GOLDEN_MARKETS and len(record["markets"]) == GOLDEN_MARKETS
    assert record["detail_at"] == 1001.5 and record["overview_at"] is None
    assert record["stale"] is False and record["stale_reason"] is None
    assert record["from_structure"] is True
    assert record["source_key"].startswith("client-1|run-1|7|1")


def test_pre_subscribe_snapshot_diagnostic_then_resync() -> None:
    clock = Clock(100.0)
    hub = FeedHub(clock=clock, stale_after=25.0)
    flow = Flow(_source(), at=100.0)
    flow.connect(at=100.0)
    flow.matches(at=100.1)
    flow.subscribe("ufo:mtch:aa", at=100.5)
    flow.detail("ufo:mtch:aa", [_market("mid-1", odds=(1.90, 2.20))], 99.0, 101.0, at=101.1)
    clock.set(101.2)
    flow.ingest(hub)
    record = next(item for item in hub.records() if item["fixture_id"] == "ufo:mtch:aa")
    assert record["complete_detail"] is True and record["detail_at"] == 101.0
    assert record["stale"] is True and record["stale_reason"] == "not_synced"
    assert _nothing(hub)
    # neskoršia kvalifikovaná snímka (požiadavka začala až po SUBSCRIBE) obnoví dôveru
    second = Flow(_source(), at=102.0, after=flow.seq)
    second.heartbeat(at=101.5)
    second.detail("ufo:mtch:aa", [_market("mid-1", odds=(2.05, 2.00))], 101.5, 102.0, at=102.1)
    clock.set(102.2)
    second.ingest(hub)
    exported = _export(hub)
    assert [fixture.id for fixture in exported] == ["ufo:mtch:aa"] and exported[0].live is True
    assert exported[0].confirmed_at == 101.5
    odds = {selection.name: selection.price for selection in exported[0].markets[0].selections}
    assert odds == {"1": 2.05, "2": 2.00}
    record = next(item for item in hub.records() if item["fixture_id"] == "ufo:mtch:aa")
    assert record["stale"] is False and record["ambiguous"] == []
    # reálny reťazec scannera (RemoteAdapter -> store -> bridge) vidí potvrdené LIVE kurzy
    events, report = Wire(hub, clock).export_events(live=True, now=clock())
    assert [event.id for event in events] == ["FortunaSK:ufo:mtch:aa"]
    event = events[0]
    assert event.sport == "icehockey" and event.live
    assert event.home == "Detroit" and event.away == "Boston"
    quotes = event.markets["h2h"]
    assert {role: quote.price for role, quote_list in quotes.items() for quote in quote_list} == {
        "home": 2.05, "away": 2.00}
    assert all(quote.bookmaker == "FortunaSK" for quote_list in quotes.values() for quote in quote_list)
    assert report.quotes == 2 and not report.fixture_rejections["source_unusable"]

def test_sockets_are_isolated_and_id_only_unsubscribe() -> None:
    clock = Clock(100.0)
    hub = FeedHub(clock=clock, stale_after=25.0)
    first = Flow(_source(), at=100.0)
    first.connect(at=100.0)
    first.matches(at=100.1)
    first.subscribe("ufo:mtch:aa", sub="sub-1", at=100.5)
    first.detail("ufo:mtch:aa", [_market("mid-1", odds=(1.95, 2.10))], 101.0, 102.0, at=102.1)
    clock.set(102.2)
    first.ingest(hub)
    assert len(_export(hub)) == 1
    # druhá karta má vlastnú základňu; snímka bez vlastného odberu nesmie potvrdiť cudziu
    second = Flow(_source(tab=8), at=103.0)
    second.connect(at=103.0)
    second.matches(at=103.1)
    second.subscribe("ufo:mtch:aa", sub="sub-b", at=103.2)
    second.detail("ufo:mtch:aa", [_market("mid-1", odds=(1.70, 2.30))], 103.5, 104.0, at=104.1)
    clock.set(104.2)
    second.ingest(hub)
    assert _live_prices(hub) == {"mid-1": 1.70}
    # UNSUBSCRIBE iba s id na druhom sockete zneplatní presne jeho základňu, nie všetky
    unsub = Flow(_source(tab=8), at=105.0, after=second.seq).unsubscribe("sub-b", at=105.0)
    clock.set(105.1)
    unsub.ingest(hub)
    assert _live_prices(hub) == {"mid-1": 1.95}
    # heartbeaty zneplatnenej základne ju neoživia
    beats = Flow(_source(tab=8), at=106.0, after=unsub.seq)
    beats.heartbeat(at=106.0)
    beats.heartbeat(at=107.0)
    clock.set(107.1)
    beats.ingest(hub)
    assert _live_prices(hub) == {"mid-1": 1.95}
    # vyprázdnenie druhej základne nechá scanner bez dát, nový odber a snímka ho obnovia
    drop = Flow(_source(), at=108.0, after=first.seq).unsubscribe("sub-1", at=108.0)
    clock.set(108.1)
    drop.ingest(hub)
    assert _export(hub) == []
    again = Flow(_source(), at=109.0, after=drop.seq)
    again.subscribe("ufo:mtch:aa", sub="sub-2", at=109.0)
    again.detail("ufo:mtch:aa", [_market("mid-1", odds=(2.50, 1.50))], 109.5, 110.0, at=110.1)
    clock.set(110.2)
    again.ingest(hub)
    assert _live_prices(hub) == {"mid-1": 2.50}
    # druhá karta má vlastnú čerstvú základňu; detached prvej ju nesmie zrušiť
    revive = Flow(_source(tab=8), at=111.0, after=beats.seq)
    revive.subscribe("ufo:mtch:aa", sub="sub-b2", at=111.0)
    revive.detail("ufo:mtch:aa", [_market("mid-1", odds=(1.60, 2.40))], 111.5, 112.0, at=112.1)
    clock.set(112.2)
    revive.ingest(hub)
    close = Flow(_source(), at=113.0, after=again.seq).add("detached", at=113.0)
    clock.set(113.1)
    close.ingest(hub)
    assert hub.last_batch["reason"] == "detached" and hub.last_batch["ended"] is True
    assert _live_prices(hub) == {"mid-1": 1.60}


def test_ws_race_tombstone_and_overview_delete() -> None:
    clock = Clock(100.0)
    hub = FeedHub(clock=clock, stale_after=25.0)
    flow = Flow(_source(), at=100.0)
    flow.connect(at=100.0)
    flow.matches(at=100.1)
    flow.subscribe("ufo:mtch:aa", at=100.5)
    # WS update medzi začiatkom a koncom REST požiadavky -> LiveSync ho nesmie použiť ako platný
    flow.ws_market("ufo:mtch:aa", {"operation": "UPDATE", "id": "mid-1",
                                    "data": _market("mid-1", odds=(3.00, 1.40))}, at=105.0)
    flow.detail("ufo:mtch:aa", [_market("mid-1"), _market("mid-2")], 100.6, 110.0, at=110.1)
    clock.set(110.2)
    flow.ingest(hub)
    record = next(item for item in hub.records() if item["fixture_id"] == "ufo:mtch:aa")
    assert record["ambiguous"] == ["mid-1"]
    exported = _export(hub)
    assert [(market.id, market.selections[0].price) for market in exported[0].markets] == [("mid-2", 1.95)]
    # neskorší WS update po okne snímky potvrdí živý stav a nejednoznačnosť zmizne
    later = Flow(_source(), at=111.0, after=flow.seq)
    later.ws_market("ufo:mtch:aa", {"operation": "UPDATE", "id": "mid-1",
                                     "data": _market("mid-1", odds=(3.10, 1.35))}, at=111.0)
    clock.set(111.1)
    later.ingest(hub)
    record = next(item for item in hub.records() if item["fixture_id"] == "ufo:mtch:aa")
    assert record["ambiguous"] == []
    assert _live_prices(hub) == {"mid-1": 3.10, "mid-2": 1.95}
    # DELETE trhu = tombstone, trh zmizne z aktuálneho pohľadu
    delete = Flow(_source(), at=112.0, after=later.seq)
    delete.ws_market("ufo:mtch:aa", {"operation": "DELETE", "id": "mid-2"}, at=112.0)
    clock.set(112.1)
    delete.ingest(hub)
    assert [market.id for market in _export(hub)[0].markets] == ["mid-1"]
    record = next(item for item in hub.records() if item["fixture_id"] == "ufo:mtch:aa")
    assert _market_ids(record) == ["mid-1"]
    # DELETE na overview topike nesmie zmazať detailný trh
    overview = Flow(_source(), at=113.0, after=delete.seq)
    overview.frame(stomp_message("/topic/offer/sk/overview-markets",
                                 {"operation": "DELETE", "id": "mid-1"}), at=113.0)
    clock.set(113.1)
    overview.ingest(hub)
    record = next(item for item in hub.records() if item["fixture_id"] == "ufo:mtch:aa")
    assert _market_ids(record) == ["mid-1"]
    assert [market.id for market in _export(hub)[0].markets] == ["mid-1"]


def test_reconnect_generation_and_unknown_protocol() -> None:
    clock = Clock(100.0)
    hub = FeedHub(clock=clock, stale_after=25.0)
    flow = Flow(_source(), at=100.0)
    flow.connect(at=100.0)
    flow.matches(at=100.1)
    flow.subscribe("ufo:mtch:aa", at=100.5)
    flow.detail("ufo:mtch:aa", [_market("mid-1")], 101.0, 102.0, at=102.1)
    clock.set(102.2)
    flow.ingest(hub)
    assert len(_export(hub)) == 1
    # reconnect (nové CONNECTED) zneplatní predošlú session; nový odber a snímka obnovia dôveru
    again = Flow(_source(), at=103.0, after=flow.seq).connect(at=103.0)
    clock.set(103.1)
    again.ingest(hub)
    assert _export(hub) == []
    again2 = Flow(_source(), at=104.0, after=again.seq)
    again2.subscribe("ufo:mtch:aa", sub="sub-2", at=104.0)
    again2.detail("ufo:mtch:aa", [_market("mid-1", odds=(2.00, 2.00))], 104.5, 105.0, at=105.1)
    clock.set(105.2)
    again2.ingest(hub)
    assert len(_export(hub)) == 1
    # neznámy typ správy aj poškodený rám zneplatnia kontinuitu zdroja
    unknown = Flow(_source(), at=106.0, after=again2.seq).add("neznamy_typ", at=106.0, vzorka="x")
    clock.set(106.1)
    unknown.ingest(hub)
    assert hub.last_batch["status"] == "invalidated"
    assert "unknown_message" in {err["code"] for err in hub.errors()}
    assert _export(hub) == []
    broken = Flow(_source(), at=107.0, after=unknown.seq).frame("nie je sockjs rám", at=107.0)
    clock.set(107.1)
    broken.ingest(hub)
    assert "ws_protocol" in {err["code"] for err in hub.errors()}
    assert _export(hub) == []
    # nová generácia začína čisto a stará sa už nikdy neobnoví
    fresh = Flow(_source(generation=2), at=108.0)
    fresh.connect(at=108.0)
    fresh.matches(at=108.1)
    fresh.subscribe("ufo:mtch:aa", at=108.2)
    fresh.detail("ufo:mtch:aa", [_market("mid-1", odds=(1.60, 2.40))], 108.5, 109.0, at=109.1)
    clock.set(109.2)
    fresh.ingest(hub)
    assert _live_prices(hub) == {"mid-1": 1.60}
    assert any(item.get("generation") == 2 for item in hub.status()["sources"].values())
    try:
        hub.ingest(_source(), [_msg(fresh.seq + 1, "attached", 110.0)])
        raise AssertionError("stará generácia musí byť odmietnutá")
    except ValueError:
        pass


def test_links_are_filtered_to_public_offer() -> None:
    hub = FeedHub(clock=Clock(0.0), stale_after=25.0)
    valid = "https://www.ifortuna.sk/stavkovanie/hokej/nhl?tab=matches&filter=all"
    loopback = "http://127.0.0.1:8765/stavkovanie/hokej"
    flow = Flow(_source(), at=0.0)
    flow.add("links", at=0.0, hrefs=[valid, loopback,
                                     "https://www.ifortuna.sk/ucet/prihlasenie",
                                     "https://example.test/stavkovanie/hokej",
                                     "https://www.ifortuna.sk/stavkovanie/hokej?token=SECRET123",
                                     "http://www.ifortuna.sk/stavkovanie/hokej",
                                     "https://www.ifortuna.sk/stavkovanie/null/null",
                                     "https://www.ifortuna.sk/stavkovanie/hokej/undefined",
                                     "https://www.ifortuna.sk/stavkovanie/statistiky"])
    flow.ingest(hub)
    urls = sorted(item["url"] for item in hub.catalog()["links"])
    assert urls == sorted([valid, loopback])
    text = json.dumps(hub.errors(), ensure_ascii=False)
    assert "link_rejected" in text and "SECRET123" not in text and "example.test" not in text


def test_receiver_record_retains_lines_and_strips_secrets() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "capture.jsonl"
        rec = Receiver(clock=Clock(0.0), stale_after=25.0, record=path)
        connect = "a[" + json.dumps("CONNECT\nlogin:user\npasscode:sekret\n\n\u0000") + "]"
        first = {"protocol": 2, "receiver_epoch": "e1", "client": {"instance_id": "c1"},
                 "run_id": "r1", "source": {"tab_id": 1, "generation": 1, "path": "/x"},
                 "messages": [{"seq": 1, "type": "ws_frame", "at": 1.0, "socket": "s1",
                               "direction": "sent", "data": connect},
                              {"seq": 2, "type": "ws_error", "at": 1.1, "socket": "s1",
                               "error": "SECRET-BODY", "code": "handshake"}]}
        rec.ingest(first)
        second = {**first, "messages": [{"seq": 3, "type": "detached", "at": 2.0,
                                           "path": "/x"}]}
        rec.ingest(second)
        lines = path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 2                      # predošlé riadky záznamu ostávajú
        stored = lines[0]
        assert "sekret" not in stored and "passcode" not in stored and "login" not in stored
        assert "SECRET-BODY" not in stored
        envelope = json.loads(stored)
        assert envelope["protocol"] == 2 and envelope["messages"][0]["type"] == "ws_frame"
        assert envelope["messages"][1]["code"] == "handshake"
        assert json.loads(lines[1])["messages"][0]["type"] == "detached"
        assert "SECRET-BODY" not in json.dumps(rec.hub.errors(), ensure_ascii=False)


def test_replay_offline_command() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "record.jsonl"
        rec = Receiver(clock=Clock(0.0), stale_after=25.0, record=path)
        flow = Flow({"client_instance": "c1", "run_id": "r1", "tab_id": 7,
                     "generation": 1, "path": "/stavkovanie/hokej"}, at=100.0)
        flow.connect(at=100.0)
        flow.matches(at=100.1)
        flow.subscribe("ufo:mtch:aa", at=100.5)
        flow.detail("ufo:mtch:aa", [_market("mid-1")], 101.0, 102.0, at=102.1)
        payload = {"protocol": 2, "receiver_epoch": "e1", "client": {"instance_id": "c1"},
                   "run_id": "r1", "source": {"tab_id": 7, "generation": 1, "path": "/x"},
                   "messages": flow.messages}
        rec.ingest(payload)
        out = StringIO()
        with redirect_stdout(out):
            result = feed_main.replay(Path(path))
        assert result["batches"] == 1
        assert result["status"]["fixtures_total"] == 1
        assert any(batch["health"]["usable"] for batch in result["export"])
        assert "prehrané dávky: 1" in out.getvalue()


def test_stale_after_and_invalidate_revisions() -> None:
    clock = Clock(100.0)
    hub = FeedHub(clock=clock, stale_after=25.0)
    flow = Flow(_source(), at=100.0)
    flow.connect(at=100.0)
    flow.matches(at=100.1)
    flow.subscribe("ufo:mtch:aa", at=100.5)
    flow.detail("ufo:mtch:aa", [_market("mid-1")], 101.0, 102.0, at=102.1)
    clock.set(102.2)
    flow.ingest(hub)
    assert len(_export(hub)) == 1
    # ticho dlhšie než stale_after -> kurzy sa nesmú použiť, dáta ostávajú diagnosticky
    clock.set(150.0)
    assert _export(hub) == []
    record = next(item for item in hub.records() if item["fixture_id"] == "ufo:mtch:aa")
    assert record["stale"] is True and "stale" in (record["stale_reason"] or "")
    assert record["raw"] and record["complete_detail"] is True
    beat = Flow(_source(), at=151.0, after=flow.seq).heartbeat(at=151.0)
    clock.set(151.1)
    beat.ingest(hub)
    assert len(_export(hub)) == 1
    # invalidate zastaví použiteľnosť a posunie revízie pre dashboard
    revision = hub.revision
    hub.invalidate("spojenie s localhostom sa stratilo")
    assert hub.status()["invalidated"] == "spojenie s localhostom sa stratilo"
    assert _nothing(hub)
    changed = {item["fixture_id"]: item for item in hub.records(since_revision=revision)}
    assert changed["ufo:mtch:aa"]["stale"] is True
    assert "no_session" in (changed["ufo:mtch:aa"]["stale_reason"] or "")
    hub.close()
    try:
        hub.ingest(_source(tab=9), [_msg(1, "attached", 200.0)])
        raise AssertionError("zatvorený hub nesmie prijímať dávky")
    except RuntimeError:
        pass


def test_real_ws_record_replay() -> None:
    """Prehratie skutočného WS záznamu (fixtures/ws_354.jsonl) cez protokol 2 – bez odberu trhov."""
    hub = FeedHub(clock=Clock(1794481460.0), stale_after=25.0)
    messages = []
    seq = 0
    direction = {"recv": "received", "send": "sent"}
    for line in (FIXTURES / "ws_354.jsonl").read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        seq += 1
        if seq == 1:
            messages.append(_msg(seq, "ws_open", record["t"], socket="s1"))
        else:
            messages.append(_msg(seq, "ws_frame", record["t"], socket="s1",
                                 direction=direction[record["dir"]], data=record["data"]))
    hub.ingest(_source(), messages)
    sockets = hub.status()["sockets"]
    assert len(sockets) == 1
    assert next(iter(sockets.values()))["state"] == "connected"
    records = hub.records()
    assert len(records) > 5, "záznam musí priniesť zápasy z fixtures topiky"
    named = [item for item in records if isinstance(item["fixture"].get("name"), str)]
    assert len(named) > 5
    # bez pozorovaného SUBSCRIBE a REST snímky nesmie byť nič použiteľné pre scanner
    assert _export(hub) == []


def test_detail_without_subscribe_never_confirms() -> None:
    """Snímka bez pozorovaného SUBSCRIBE na tom istom sockete nesmie potvrdiť použiteľnosť."""
    clock = Clock(100.0)
    hub = FeedHub(clock=clock, stale_after=25.0)
    flow = Flow(_source(), at=100.0)
    flow.connect(at=100.0)
    flow.matches(at=100.1)
    flow.detail("ufo:mtch:aa", [_market("mid-1")], 101.0, 102.0, at=102.1)
    clock.set(102.2)
    flow.ingest(hub)
    assert _nothing(hub)
    assert hub.snapshot_captures()[0]["fixture_id"] == "ufo:mtch:aa"
    record = next(item for item in hub.records() if item["fixture_id"] == "ufo:mtch:aa")
    assert record["complete_detail"] is True and record["stale"] is True


def test_capture_error_invalidates_applicable_continuity() -> None:
    """capture_error so socketom zneplatní kontinuitu toho socketu; bez socketu celého zdroja."""
    clock = Clock(100.0)
    hub = FeedHub(clock=clock, stale_after=25.0)
    flow = Flow(_source(), at=100.0)
    flow.connect(at=100.0)
    flow.matches(at=100.1)
    flow.subscribe("ufo:mtch:aa", at=100.5)
    flow.detail("ufo:mtch:aa", [_market("mid-1")], 101.0, 102.0, at=102.1)
    clock.set(102.2)
    flow.ingest(hub)
    assert len(_export(hub)) == 1
    broken = Flow(_source(), at=103.0, after=flow.seq)
    broken.add("capture_error", at=103.0, socket="s1", code="unknown_frame")
    clock.set(103.1)
    broken.ingest(hub)
    assert "capture_error" in {err["code"] for err in hub.errors()}
    assert _export(hub) == []                       # kontinuita socketu je zneplatnená
    again = Flow(_source(), at=104.0, after=broken.seq)
    again.connect(at=104.0)
    again.subscribe("ufo:mtch:aa", sub="sub-2", at=104.2)
    again.detail("ufo:mtch:aa", [_market("mid-1", odds=(2.10, 1.80))], 104.5, 105.0, at=105.1)
    clock.set(105.2)
    again.ingest(hub)
    assert len(_export(hub)) == 1
    blind = Flow(_source(), at=106.0, after=again.seq)
    blind.add("capture_error", at=106.0, code="queue_loss")
    clock.set(106.1)
    blind.ingest(hub)
    assert hub.last_batch["status"] == "invalidated" and hub.last_batch["reason"] == "capture_error"
    assert _export(hub) == []
    # capture_error s neznámym socketom nesmie vyfabrikovať falošnú session
    phantom = Flow(_source(), at=107.0, after=blind.seq)
    phantom.add("capture_error", at=107.0, socket="s9", code="stray")
    clock.set(107.1)
    phantom.ingest(hub)
    assert len(hub.status()["sockets"]) == 1
    assert _export(hub) == []


def test_export_fixture_follows_winning_socket_not_global_identity() -> None:
    """Export nesmie požičať metadáta/orientáciu inej karte, čo vyhrá podľa confirmed_at."""
    clock = Clock(100.0)
    hub = FeedHub(clock=clock, stale_after=25.0)
    a = Flow(_source(), at=100.0)
    a.connect(at=100.0)
    a.matches(at=100.1)
    a.subscribe("ufo:mtch:aa", sub="sub-a", at=100.5)
    a.detail("ufo:mtch:aa", [_market("mid-1", odds=(1.95, 2.10))], 101.0, 102.0, at=102.1)
    clock.set(102.2)
    a.ingest(hub)
    # karta B (neskôr doručená štruktúra) vidí ten istý zápas s inými menami
    b = Flow(_source(tab=8), at=103.0)
    b.connect(at=103.0)
    b.matches(at=103.1, name="X - Y",
              participants=[{"id": "t1", "name": "Prague", "type": "HOME"},
                            {"id": "t2", "name": "Vienna", "type": "AWAY"}])
    b.subscribe("ufo:mtch:aa", sub="sub-b", at=103.2)
    b.detail("ufo:mtch:aa", [_market("mid-1", odds=(1.70, 2.30))], 103.5, 104.0, at=104.1)
    clock.set(104.2)
    b.ingest(hub)
    assert _export(hub)[0].name == "X - Y"   # víťaz je B
    # po odbere B ostáva A – export musí vrátiť DÁTA KARTY A, nie poslednú globálnu identitu
    unsub = Flow(_source(tab=8), at=105.0, after=b.seq).unsubscribe("sub-b", at=105.0)
    clock.set(105.1)
    unsub.ingest(hub)
    entry = _export(hub)[0]
    assert entry.name == "A - B" and (entry.home, entry.away) == ("Detroit", "Boston")
    assert entry.markets[0].selections[0].price == 1.95


def test_records_delta_publishes_live_freshness_transition() -> None:
    """Prechod LIVE čerstvosti (sám čas, bez nových správ) musí prísť v records(since_revision)."""
    clock = Clock(100.0)
    hub = FeedHub(clock=clock, stale_after=25.0)
    flow = Flow(_source(), at=100.0)
    flow.connect(at=100.0)
    flow.matches(at=100.1)
    flow.subscribe("ufo:mtch:aa", at=100.5)
    flow.detail("ufo:mtch:aa", [_market("mid-1")], 101.0, 102.0, at=102.1)
    clock.set(102.2)
    flow.ingest(hub)
    first = {item["fixture_id"]: item for item in hub.records()}
    assert first["ufo:mtch:aa"]["stale"] is False
    revision = max(item["revision"] for item in hub.records())
    clock.set(160.0)                                   # ticho > stale_after, žiadne nové správy
    changed = {item["fixture_id"]: item for item in hub.records(since_revision=revision)}
    assert changed["ufo:mtch:aa"]["stale"] is True
    # opakované čítanie bez zmeny už deltu neposiela (žiadne donekonečna rastúce revízie)
    revision2 = max(item["revision"] for item in hub.records())
    assert hub.records(since_revision=revision2) == []


def test_socket_drop_bumps_fixture_revision_immediately() -> None:
    """Zatvorenie socketu musí hneď zdvihnúť revíziu – delta adaptéru vidí STALE bez nových správ."""
    clock = Clock(100.0)
    hub = FeedHub(clock=clock, stale_after=25.0)
    flow = Flow(_source(), at=100.0)
    flow.connect(at=100.0)
    flow.matches(at=100.1)
    flow.subscribe("ufo:mtch:aa", at=100.5)
    flow.detail("ufo:mtch:aa", [_market("mid-1")], 101.0, 102.0, at=102.1)
    clock.set(102.2)
    flow.ingest(hub)
    before = max(item["revision"] for item in hub.records())
    closed = Flow(_source(), at=103.0, after=flow.seq).add("ws_closed", at=103.0, socket="s1")
    clock.set(103.1)
    closed.ingest(hub)
    assert hub._fixtures["ufo:mtch:aa"]["revision"] > before
    changed = {item["fixture_id"]: item for item in hub.records(since_revision=before)}
    assert changed["ufo:mtch:aa"]["stale"] is True


def test_late_detail_cannot_rewind_socket_baseline() -> None:
    """Asynchrónne doručená staršia REST odpoveď nesmie prevalcovať novší baseline socketu."""
    clock = Clock(100.0)
    hub = FeedHub(clock=clock, stale_after=25.0)
    flow = Flow(_source(), at=100.0)
    flow.connect(at=100.0)
    flow.matches(at=100.1)
    flow.subscribe("ufo:mtch:aa", at=100.5)
    flow.detail("ufo:mtch:aa", [_market("mid-1", odds=(2.00, 1.90))], 104.0, 105.0, at=105.1)
    clock.set(105.2)
    flow.ingest(hub)
    assert _live_prices(hub) == {"mid-1": 2.00}
    late = Flow(_source(), at=105.3, after=flow.seq)
    late.detail("ufo:mtch:aa", [_market("mid-1", odds=(1.50, 2.50))], 102.0, 103.0, at=105.4)
    clock.set(105.5)
    late.ingest(hub)
    assert _live_prices(hub) == {"mid-1": 2.00}
    assert hub.snapshot_captures()[0]["at"] == 105.0


def test_delayed_detail_does_not_resurrect_deleted_market() -> None:
    """Oneskorený REST, ktorý ZAČAL pred WS DELETE, nesmie vrátiť zmazaný trh (raw capture ostáva)."""
    clock = Clock(100.0)
    hub = FeedHub(clock=clock, stale_after=25.0)
    flow = Flow(_source(), at=100.0)
    flow.connect(at=100.0)
    flow.matches(at=100.1)
    flow.subscribe("ufo:mtch:aa", at=100.5)
    flow.detail("ufo:mtch:aa", [_market("mid-1"), _market("mid-2")], 100.6, 110.0, at=110.1)
    clock.set(110.2)
    flow.ingest(hub)
    delete = Flow(_source(), at=111.0, after=flow.seq)
    delete.ws_market("ufo:mtch:aa", {"operation": "DELETE", "id": "mid-1"}, at=111.0)
    clock.set(111.1)
    delete.ingest(hub)
    assert [market.id for market in _export(hub)[0].markets] == ["mid-2"]
    # oneskorená odpoveď začala (100.6) PRED zmazaním (111.0) -> mid-1 sa nesmie vrátiť
    late = Flow(_source(), at=112.0, after=delete.seq)
    late.detail("ufo:mtch:aa", [_market("mid-1"), _market("mid-2")], 100.6, 112.0, at=112.1)
    clock.set(112.2)
    late.ingest(hub)
    assert [market.id for market in _export(hub)[0].markets] == ["mid-2"]
    captures = hub.snapshot_captures()
    assert len(captures) == 1 and {item["id"] for item in captures[0]["raw"]} == {"mid-1", "mid-2"}


def test_known_structure_metadata_is_counted_ignored() -> None:
    """Známe natívne metadatové cesty hub zámerne neparsuje: iba počítadlo rest_ignored."""
    hub = FeedHub(clock=Clock(100.0), stale_after=25.0)
    flow = Flow(_source(), at=100.0)
    flow.add("attached", at=100.0)
    paths = [
        "/offer/structure/api/v1_0/fixture/ufo:mtch:1xn-014",
        "/offer/structure/api/v1_0/tournament/ufo:tour:0w-00",
        "/offer/structure/api/v1_0/tournament/ufo:tour:0w-00/races",
        "/offer/structure/api/v1_0/sport/ufo:sprt:0w",
        "/offer/structure/api/v1_0/sport/ufo:sprt:0w/categories",
        "/offer/structure/api/v1_0/sport/ufo:sprt:0w/races?timeFilter=all",
        "/offer/structure/api/v1_0/live/sport/ufo:sprt:0w/races?timeFilter=live",
        "/offer/structure/api/v1_0/live/sport/ufo:sprt:0w/categories?timeFilter=live",
        "/offer/structure/api/v1_0/category/ufo:ctgr:0w-0f",
        "/offer/structure/api/v1_0/fixtures",
        "/offer/structure/api/v1_0/tournaments?tournamentIds=ufo:tour:0w-00",
        "/offer/structure/api/v1_0/widget/prematch/bonus-tip?timeFilter=all",
        "/offer/structure/api/v1_0/codebook/timeFilters",
        "/offer/structure/api/v1_0/tournament/ufo:tour:0w-00/outrights",
    ]
    for index, path in enumerate(paths):
        flow.add("rest", at=100.0 + index * 0.01, url_path=path, status=200,
                 request_started_at=100.0, request_finished_at=100.0 + index * 0.01,
                 body={"native_metadata": ["not-a-fixture"]})
    # fixtures/count nesie iba holé číslo a hub ho musí prijať ako známu ignorovanú cestu
    flow.add("rest", at=101.0, url_path="/offer/structure/api/v1_0/fixtures/count?timeFilter=all",
             status=200, request_started_at=100.9, request_finished_at=101.0, body=760)
    flow.ingest(hub)
    stats = hub.status()["stats"]
    assert stats.get("rest_ignored") == 15, stats
    assert stats.get("rest_ok") == 15, stats
    assert stats.get("rest_other", 0) == 0 and "rest_unhandled" not in {err["code"] for err in hub.errors()}
    assert hub.status()["fixtures_total"] == 0, "metadáta sa nesmú vydávať za zápas"
    assert hub.snapshot_captures() == []


def test_rest_error_keeps_code_and_expected_404_is_catalog_absence() -> None:
    """``rest_error`` nesie sanitizovaný kód; presné očakávané 404 sú neprítomnosť, nie výpadok."""
    hub = FeedHub(clock=Clock(100.0), stale_after=25.0)
    flow = Flow(_source(), at=100.0)
    flow.add("attached", at=100.0)
    flow.matches(at=100.1)                              # turnaj ufo:tour:0w-00 je známy
    flow.add("rest_error", at=100.2, status=404, code="http_error",
             url_path="/offer/structure/api/v1_0/tournament/ufo:tour:0w-00/matches?timeFilter=live")
    flow.add("rest_error", at=100.3, status=404, code="http_error",
             url_path="/offer/structure/api/v1_0/tournament/ufo:tour:neznamy/matches")
    flow.add("rest_error", at=100.4, status=404, code="http_error",
             url_path="/offer/structure/api/v1_0/sport/ufo:sprt:0w/races?timeFilter=all")
    flow.add("rest_error", at=100.5, status=404, code="http_error",
             url_path="/offer/structure/api/v1_0/live/sport/ufo:sprt:19/races")
    for prefix in ("", "live/"):
        for path in ("tournament/ufo:tour:0w-00", "category/id", "sport/id/tournaments"):
            flow.add("rest_error", at=100.6, status=404, code="http_error",
                     url_path=f"/offer/structure/api/v1_0/{prefix}{path}")
    flow.ingest(hub)
    assert hub.last_batch["status"] == "ok", "očakávaná neprítomnosť nesmie zneplatniť zdroj"
    stats = hub.status()["stats"]
    assert stats.get("rest_404") == 10 and stats.get("rest_error", 0) == 0, stats
    assert "rest_http" not in {err["code"] for err in hub.errors()}
    tournaments = {item["id"]: item for item in hub.catalog()["tournaments"]}
    assert tournaments["ufo:tour:0w-00"]["not_found"] is True
    assert "ufo:tour:neznamy" not in tournaments, "404 nesmie vyrobiť fantómový turnaj"
    # neskorší úspešný katalóg nájdenie vráti späť
    again = Flow(_source(), at=101.0, after=flow.seq).matches(at=101.0)
    again.ingest(hub)
    tournaments = {item["id"]: item for item in hub.catalog()["tournaments"]}
    assert tournaments["ufo:tour:0w-00"]["not_found"] is False
    metadata = Flow(_source(), at=101.1, after=again.seq)
    metadata.add("rest_error", status=404, code="http_error",
                 url_path="/offer/structure/api/v1_0/tournament/ufo:tour:0w-00")
    metadata.ingest(hub)
    tournaments = {item["id"]: item for item in hub.catalog()["tournaments"]}
    assert tournaments["ufo:tour:0w-00"]["not_found"] is False
    # skutočné zlyhania ostávajú viditeľné a nesú presný kód rozšírenia
    failing = Flow(_source(), at=102.0, after=metadata.seq)
    failing.add("rest_error", at=102.0, status=200, code="body_invalid",
                url_path="/offer/structure/api/v1_0/fixtures/count")
    failing.add("rest_error", at=102.1, status=None, code="aborted",
                url_path="/offer/structure/api/v1_0/sports")
    failing.add("rest_error", at=102.2, status=500, code="http_error",
                url_path="/offer/structure/api/v1_0/sports")
    failing.add("rest_error", at=102.3, status=404, code="http_error",
                url_path="/offer/markets/api/v1_0/fixture/ufo:mtch:aa/markets")
    failing.add("rest_error", at=102.4, status=404, code="http_error",
                url_path="/offer/structure/api/v1_0/codebook/timeFilters")
    failing.add("rest_error", at=102.5, status=404, code="http_error",
                url_path="/offer/structure/api/v1_0/live/sports")
    failing.ingest(hub)
    messages = [err["message"] for err in hub.errors() if err["code"] == "rest_http"]
    assert len(messages) == 6, messages
    assert any("REST 200 body_invalid" in item and "fixtures/count" in item for item in messages), messages
    assert any("REST ? aborted" in item for item in messages), messages
    assert any("REST 500 http_error" in item for item in messages), messages
    assert any(item.startswith("REST 404 http_error") and "fixture/ufo:mtch:aa/markets" in item
               for item in messages), messages
    assert any("codebook/timeFilters" in item for item in messages), messages
    assert any(item.endswith("/structure/api/v1_0/live/sports") for item in messages), messages
    stats = hub.status()["stats"]
    assert stats.get("rest_404") == 11 and stats.get("rest_error") == 6, stats
    # aj priama neúspešná správa ``rest`` musí prejsť tou istou klasifikáciou
    direct = Flow(_source(), at=103.0, after=failing.seq)
    direct.add("rest", at=103.0, status=404,
               url_path="/offer/structure/api/v1_0/sport/ufo:sprt:2x/races", body=None)
    direct.add("rest", at=103.1, status=503, url_path="/offer/structure/api/v1_0/sports", body=None)
    direct.ingest(hub)
    stats = hub.status()["stats"]
    assert stats.get("rest_404") == 12 and stats.get("rest_error") == 7, stats
    assert any(err["message"] == "REST 503 /structure/api/v1_0/sports" for err in hub.errors())


def test_catalog_without_fixtures_retains_tournament_but_rejects_wrong_type() -> None:
    for missing in (True, False):
        hub = FeedHub(clock=Clock(100.0))
        body = _matches_body()
        if missing:
            del body["fixtures"]
        else:
            body["fixtures"] = None
        flow = Flow().add("rest", status=200,
                          url_path="/offer/structure/api/v1_0/tournament/ufo:tour:0w-00/matches",
                          body=body)
        flow.ingest(hub)
        assert not hub.errors(), hub.errors()
        assert hub.status()["stats"]["catalog_no_fixtures"] == 1
        tournament = hub.catalog()["tournaments"][0]
        assert tournament["id"] == "ufo:tour:0w-00"
        assert not tournament["matches_captured"]
        body = {**body, "fixtures": "x"}
        Flow(after=flow.seq).add("rest", status=200,
                                url_path="/offer/structure/api/v1_0/tournament/ufo:tour:0w-00/matches",
                                body=body).ingest(hub)
        assert any(err["code"] == "capture_error" for err in hub.errors())
        assert hub.status()["stats"]["catalog_invalid"] == 1


def test_unhandled_paths_dedup_by_template_and_unknown_stays_visible() -> None:
    """Neznáme cesty: jedno hlásenie na vzor s ``{id}``; cudzí tvar ostáva viditeľný."""
    hub = FeedHub(clock=Clock(100.0), stale_after=25.0)
    flow = Flow(_source(), at=100.0)
    flow.add("attached", at=100.0)
    for index in range(2):
        prefix = "/offer" if index == 0 else ""
        flow.add("rest", at=100.1 + index * 0.1, url_path=prefix + "/structure/api/v1_0/catalog-metadata",
                 status=200, request_started_at=100.0, request_finished_at=100.1,
                 body={"native_metadata": []})
    for index in range(20):
        flow.add("rest", at=100.3 + index * 0.01,
                 url_path=("/offer/structure/api/v1_0/live/tournament/list/"
                           f"ufo:tour:1r-{index:03d},ufo:tour:1r-{index + 100:03d}"),
                 status=200, request_started_at=100.3, request_finished_at=100.4,
                 body={"native_metadata": []})
    for index in range(10):
        flow.add("rest", at=101.0 + index * 0.01,
                 url_path=f"/offer/structure/api/v1_0/unknown/{10000 + index}/metrics",
                 status=200, request_started_at=101.0, request_finished_at=101.1,
                 body={"native_metadata": []})
    flow.ingest(hub)
    issues = [err for err in hub.errors() if err["code"] == "rest_unhandled"]
    assert len(issues) == 3, [err["message"] for err in issues]
    assert hub.status()["stats"].get("rest_other") == 32
    text = json.dumps(issues, ensure_ascii=False)
    assert "/structure/api/v1_0/live/tournament/list/{id}" in text, text
    assert "/structure/api/v1_0/unknown/{id}/metrics" in text, text
    assert "catalog-metadata" in text, text
    assert "ufo:tour:1r-001" not in text and "10001" not in text, text
    # opakovanie toho istého vzoru s inými ID nesmie pridať ďalšie hlásenia (ring nezaplavia ID)
    lose = Flow(_source(), at=103.0, after=flow.seq)
    for index in range(20):
        lose.add("rest", at=103.0 + index * 0.001,
                 url_path=f"/offer/structure/api/v1_0/unknown/{20000 + index}/metrics",
                 status=200, request_started_at=103.0, request_finished_at=103.1,
                 body={"native_metadata": []})
    lose.ingest(hub)
    assert len(hub.errors()) == 3, "ring sa nesmie zaplaviť ID"
    assert hub.status()["stats"].get("rest_other") == 52


def test_unknown_live_sport_endpoint_remains_diagnostic() -> None:
    hub = FeedHub(clock=Clock(100.0))
    flow = Flow(_source(), at=100.0)
    flow.add("attached", at=100.0)
    flow.add("rest", at=100.1, status=200, body={},
             url_path="/offer/structure/api/v1_0/live/sport/ufo:sprt:0w/unknown-data")
    flow.ingest(hub)
    assert [(err["code"], err["message"]) for err in hub.errors()] == [
        ("rest_unhandled", "nezachytená offer cesta /structure/api/v1_0/live/sport/{id}/unknown-data")
    ]


def test_status_distinguishes_usable_and_with_markets() -> None:
    """Stav rozlišuje zápasy s uloženými trhmi od LIVE-použiteľných; ``fixtures`` si drží význam."""
    clock = Clock(100.0)
    hub = FeedHub(clock=clock, stale_after=25.0)
    flow = Flow(_source(), at=100.0)
    flow.add("attached", at=100.0)
    flow.matches("ufo:mtch:aa", at=100.1)
    flow.matches("ufo:mtch:bb", at=100.2)
    clock.set(100.3)
    flow.ingest(hub)
    state = hub.status()
    assert state["fixtures_total"] == 2 and state["stats"]["fixtures"] == 2
    assert state["fixtures"] == 0 and state["fixtures_usable"] == 0, state
    assert state["fixtures_with_markets"] == 0, state
    # detail bez pozorovaného odberu: surové trhy sú uložené, ale nič nie je použiteľné pre scanner
    detail = Flow(_source(), at=100.4, after=flow.seq)
    detail.detail("ufo:mtch:aa", [_market("mid-1")], 100.4, 100.5, at=100.6)
    clock.set(100.7)
    detail.ingest(hub)
    state = hub.status()
    assert state["fixtures_with_markets"] == 1, state
    assert state["fixtures_usable"] == 0 and state["fixtures"] == 0, state
    assert state["fixtures_total"] == 2
    # po SUBSCRIBE a kvalifikovanej snímke je použiteľný práve jeden zápas
    live = Flow(_source(), at=100.8, after=detail.seq)
    live.connect(at=100.8)
    live.subscribe("ufo:mtch:aa", at=100.9)
    live.heartbeat(at=101.0)
    live.detail("ufo:mtch:aa", [_market("mid-1", odds=(2.20, 1.80))], 101.0, 101.1, at=101.2)
    clock.set(101.3)
    live.ingest(hub)
    state = hub.status()
    assert state["fixtures_usable"] == 1, state
    assert state["fixtures"] == state["fixtures_usable"], "pôvodný význam sa nesmie zmeniť"
    assert state["fixtures_with_markets"] == 1 and state["fixtures_total"] == 2, state
    # Ukončený LIVE a detail bez modelu nesmú nafúknuť aktívny katalóg ani pokrytie.
    ended = Flow(_source(), at=101.4, after=live.seq)
    ended.matches("ufo:mtch:ended")
    ended.frame(stomp_message("/topic/offer/sk/fixtures",
                             {"operation": "DELETE", "id": "ufo:mtch:ended"}))
    ended.detail("ufo:race:1", [_market("race-market", "ufo:race:1")], 101.4, 101.5, at=101.6)
    clock.set(101.7)
    ended.ingest(hub)
    state = hub.status()
    assert state["fixtures_total"] == 2 and state["fixtures_with_markets"] == 1, state
    assert state["fixtures_deleted"] == 1 and state["fixtures_detail_only"] == 1, state
    assert state["stats"]["fixtures"] == 4, "záznamy sa nesmú zmazať zo store"


def test_collector_plan_orders_live_due_then_prematch_by_urgency() -> None:
    clock = Clock(1000.0)
    hub = FeedHub(clock=clock)
    flow = Flow(at=1000.0)
    flow.add("scheduler", owned_tabs=[{"tab_id": 7, "kind": "collector"}])
    flow.matches().connect().subscribe("ufo:mtch:aa")
    for name, seconds, age in [("p1", 1800, None), ("p2", 7200, None),
                               ("p3", 1800, 100), ("p4", 36000, 700),
                               ("p5", 7200, 5), ("p6", -7200, None),
                               ("p7", 36000, 100)]:
        fid = "ufo:mtch:" + name
        flow.matches(fid, kind="PREMATCH", startDatetime=(1000 + seconds) * 1000)
        if age is not None:
            flow.detail(fid, [_market(name, fid, kind="PREMATCH")], 1000 - age, 1000 - age)
    flow.ingest(hub)
    plan = hub.collector_plan()
    # p3 je relatívne viac po termíne (100/60 s) než p4 (700/600 s); p7 (100/600 s) ešte nie je na rade.
    assert plan["fetch"] == ["ufo:mtch:" + name for name in ("aa", "p1", "p2", "p3", "p4")]
    assert plan["topics"] == ["/topic/offer/sk/fixtures", "/topic/offer/v2/sk/miniscoreboard",
                              "/topic/offer/sk/market.ufo:mtch:aa"]
    flow.messages.clear()
    flow.add("scheduler", owned_tabs=[]).ingest(hub)
    assert "ufo:mtch:aa" not in hub.collector_plan()["fetch"]


def test_lost_detail_stays_incomplete_and_is_replanned() -> None:
    clock = Clock(1000)
    hub = FeedHub(clock=clock)
    fid = "ufo:mtch:p1"
    flow = Flow(at=1000)
    flow.add("scheduler", owned_tabs=[{"tab_id": 7, "kind": "collector"}])
    flow.matches(fid, kind="PREMATCH", startDatetime=8200000).ingest(hub)
    for index, failure in enumerate(("body_unavailable", "dict", "http")):
        at = 1000 + index * 20
        flow.messages.clear()
        if failure == "dict":
            flow.detail(fid, {}, at, at, at=at)
        else:
            flow.add("rest_error", at=at, url_path=f"/offer/markets/api/v1_0/fixture/{fid}/markets",
                     status=500 if failure == "http" else 200, code=failure)
        clock.set(at + 5)
        flow.ingest(hub)
        assert fid not in hub.collector_plan()["fetch"]
        assert hub._fixtures[fid]["detail"] is None and hub._fixtures[fid]["detail_at"] is None
        assert _nothing(hub)
        clock.set(at + 16)
        assert fid in hub.collector_plan()["fetch"]
    flow.messages.clear()
    flow.detail(fid, [_market("m1", fid, kind="PREMATCH")], 1056, 1056, at=1056).ingest(hub)
    assert hub._fixtures[fid]["detail_at"] == 1056
    assert fid not in hub.collector_plan()["fetch"]


def test_prematch_export_carries_all_markets_with_age_gate() -> None:
    """PREMATCH exportuje VŠETKY trhy potvrdeného detailu; vek nesie `max_age`, nič sa nevypúšťa ticho."""
    clock = Clock(1000)
    hub = FeedHub(clock=clock)
    fid = "ufo:mtch:p1"
    flow = Flow(at=1000)
    flow.matches(fid, kind="PREMATCH", startDatetime=8200000)
    unsupported = dict(_market("goals", fid, kind="PREMATCH"),
                       marketTypeId="ufo:mtyp:0w-05", name="Góly")
    flow.detail(fid, [_market("winner", fid, kind="PREMATCH"), unsupported], 1000, 1000)
    flow.matches().connect().subscribe("ufo:mtch:aa")
    flow.detail("ufo:mtch:aa", [_market("live")], 1000, 1000).ingest(hub)
    assert [fixture.id for fixture in _export(hub)] == ["ufo:mtch:aa"]
    prematch = _export(hub, live=False)[0]
    assert prematch.id == fid and prematch.live is False and prematch.confirmed_at == 1000
    assert [market.id for market in prematch.markets] == ["winner", "goals"]
    assert prematch.start == 8200 and prematch.max_age == 360      # 2 h do štartu -> tier 180 s
    # Tier sa mení s časom do štartu; export musí niesť aktuálny (inak by staré dáta prešli most).
    clock.set(4601)
    assert _export(hub, live=False)[0].max_age == 120              # menej než hodina do štartu -> 60 s
    clock.set(1000)
    # Za hranicou 2×tier zápas NEZMIZNE: nesie svoj vek a dôvod vyradenia patrí mostu.
    clock.set(1361)
    stale = _export(hub, live=False)[0]
    assert stale.confirmed_at == 1000 and 1361 > stale.confirmed_at + stale.max_age
    clock.set(1000)
    hub.invalidate("x")
    assert all(not batch.health.usable for batch in HubSource(hub, clock=clock).collect())


def test_prematch_export_uses_confirmed_detail_not_overview_cache() -> None:
    clock = Clock(1005)
    hub = FeedHub(clock=clock)
    fid = "ufo:mtch:p1"
    removed = _market("removed", fid, kind="PREMATCH")
    winner = _market("winner", fid, odds=(2.05, 1.85), kind="PREMATCH")
    flow = Flow(at=1000).matches(fid, kind="PREMATCH", startDatetime=8200000)
    flow.detail(fid, [removed, winner], 1000, 1000)
    flow.detail(fid, [winner], 1002, 1003)
    # Oneskorený overview oživí odstránený trh iba v diagnostike.
    flow.add("rest", 1004, url_path="/offer/markets/api/v1_0/fixtures/markets/overview",
             status=200, request_started_at=1000, request_finished_at=1001,
             body={fid: [removed]})
    flow.add("rest", 1005, url_path="/offer/markets/api/v1_0/fixtures/markets/overview",
             status=200, request_started_at=1004, request_finished_at=1005,
             body={fid: [_market("winner", fid, odds=(9.0, 9.0), kind="PREMATCH")]})
    flow.ingest(hub)
    fixture = _export(hub, live=False)[0]
    assert fixture.id == fid and fixture.confirmed_at == 1003
    assert [market.id for market in fixture.markets] == ["winner"]
    assert [selection.price for selection in fixture.markets[0].selections] == [2.05, 1.85]


def run() -> None:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
    print(f"OK: fortuna_feed – {len(tests)} testov")


if __name__ == "__main__":
    run()

