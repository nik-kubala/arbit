"""Záznamy Niké na ceste CDP zberača: upload položky -> brána (CaptureSource) -> store -> /odds/v1 -> RemoteAdapter -> arbitráž.

Záznamy vychádzajú z `fixtures/prematch.json.gz` (HAR 2026-11-18, vetva `feat/nike-ingestion`);
list a detail tvary sa nesmú teda normovať: make sure `collect_all` posiela surovené telo API.
Žiadna sieť, žiadny Chrome, injektovaný čas. Príkaz: `python -m surebet.bookmakers.nike.tests`.
"""
from __future__ import annotations

import gzip
import json
from datetime import datetime, timezone
from copy import deepcopy
from pathlib import Path

from ...arbitrage import find_surebets
from ...ingestion import bridge, testkit, wire
from ...ingestion.contract import Health, from_json, to_json
from ...ingestion.store import OddsStore
from ...matcher import merge_sources
from . import INFO
from .cdp_source import CaptureSource
from .mapping import PRE_MAX_AGE, prematch_fixture

FIX = Path(__file__).with_name("fixtures")
AT = 1795040765.0            # ~2026-11-18 22:26 UTC (HAR podľa zostavy stop) – čas zachytenia záznamov
DETAIL = "https://www.nike.sk/api-gw/nikeone/v1/boxes/extended/sport-event-id?sportEventId={}"
LIST = ("https://www.nike.sk/api-gw/nikeone/v1/boxes/search/portal"
        "?date=2026-11-18&limit=50&live=false&menu=%2Ffutbal&minutes&order=&prematch=true&results=false")


def load() -> dict:
    with gzip.open(FIX / "prematch.json.gz", "rt", encoding="utf-8") as f:
        return json.load(f)


def upload_items(at: float = AT):
    """Položky uploadu, aké by poslal main.mjs pri `collect_all`: každá stránka zoznamu + detail.

    Search stránka sa zloží z detailu (tie isté telá, čo by vrátilo API: boxes, bets, sportEvents).
    """
    for detail in load()["details"]:
        yield {"url": LIST, "host": "nike.sk", "body": None,
               "data": {"boxes": detail["boxes"], "bets": detail["bets"],
                        "sportEvents": detail["sportEvents"], "markets": detail.get("markets", []),
                        "hasMoreBets": False, "maxBoxOrder": detail.get("maxBoxOrder")},
               "captured_at": at, "via": None}
        yield {"url": DETAIL.format(detail["sportEvents"][0]["sportEventId"]), "host": "nike.sk",
               "body": None, "data": detail, "captured_at": at, "via": None}


def recorded():
    """Kontraktné zápasy presne v čase záznamu (`evidence` hodnotí dáta, keď vznikli)."""
    src = CaptureSource(clock=lambda: AT)
    for item in upload_items(AT):
        assert src.accept(item) is None
    published = src.collect()
    assert len(published) == 1
    yield "prematch", list(published[0].fixtures)


def test_recordings():
    rows = dict(recorded())
    assert testkit.recorded_problems(rows.items()) == []
    fixtures = rows["prematch"]
    assert len(fixtures) == 4 and all(fx.complete for fx in fixtures), "detaily tu sú úplné (betCount)"
    assert all(fx.confirmed_at > 0 and fx.max_age == PRE_MAX_AGE for fx in fixtures)
    counts = {fx.id: (len(fx.markets), sum(len(m.selections) for m in fx.markets)) for fx in fixtures}
    assert counts == {"1019828022": (28, 101), "1019828023": (28, 101),
                      "1019828044": (27, 99), "1015894699": (95, 274)}, counts
    classified = {m.type_id for fx in fixtures for m in fx.markets if m.semantics is not None}
    assert classified == {"361", "374", "223", "122", "627", "657", "658", "3675", "507", "508", "623",
                          "624", "4393", "4396", "4395", "4397", "458", "109"}, classified
    assert all(m.semantics is None or m.note is None for fx in fixtures for m in fx.markets)
    # promo box (superchance) je prezentácia: nesie CELÝ zoznam trhov zápasu (92 = betCount), takže jeho
    # bežné trhy sa klasifikujú; variant dokazuje až pole betu (Superšanca má extras SUPER_CHANCE)
    promo = next(fx for fx in fixtures if fx.id == "1015894699")
    promo_box = {bid for det in load()["details"] for box in det["boxes"] if box.get("special") is True
                 for bid in box.get("betIds") or []}
    assert len(promo_box) == 92, "superchance box nesie celý zoznam trhov zápasu"
    assert all(m.extra["promo_box"] for m in promo.markets if m.extra["bet_id"] in promo_box)
    assert next(m for m in promo.markets if m.type_id == "361").semantics is not None
    special = [m for m in promo.markets if m.extra["special"]]
    assert [m.type_id for m in special] == ["5659"], "jediný variant záznamu je samotná Superšanca"
    assert special[0].semantics is None and "špeciál" in (special[0].note or "")
    assert special[0].selections and all(s.role is None for s in special[0].selections)


def test_accept_list_then_detail_confirmed_at():
    half = CaptureSource(clock=lambda: AT)
    data = load()
    list_item = {"url": LIST, "host": "nike.sk", "body": None,
                 "data": {"boxes": data["details"][0]["boxes"], "bets": data["details"][0]["bets"],
                          "sportEvents": data["details"][0]["sportEvents"]},
                 "captured_at": AT, "via": None}
    assert half.accept(list_item) is None
    (batch,) = half.collect()
    fx, = batch.fixtures
    assert fx.id == "1019828022" and fx.confirmed_at == AT and not fx.complete, "zoznam = čiastočný bez sémantiky"
    detail_item = {"url": DETAIL.format("1019828022"), "host": "nike.sk", "body": None,
                   "data": data["details"][0], "captured_at": AT + 30, "via": None}
    assert half.accept(detail_item) is None
    (batch,) = half.collect()
    fx = batch.fixtures[0]
    assert fx.complete and len({m.id.partition("/")[0] for m in fx.markets}) == 25
    assert sum(len(m.selections) for m in fx.markets) == 101 and fx.confirmed_at == AT + 30
    # Neskorší zoznam neprepíše detail ani neomladí jeho kurzy.
    assert half.accept(dict(list_item, captured_at=AT + 60)) is None
    half.resync("prematch")
    assert half.collect()[0].fixtures == (fx,)


def test_recorded_identity_survives_export_and_conflict_delta():
    detail = load()["details"][0]
    eid = detail["sportEvents"][0]["sportEventId"]
    src = CaptureSource(clock=lambda: AT + 3)
    item = {"url": DETAIL.format(eid), "host": "nike.sk", "data": detail, "captured_at": AT + 1}
    assert src.accept(page(detail)) is None
    assert src.accept(item) is None
    store = OddsStore(lambda: AT + 3, identity_index=True)
    (snapshot,) = src.collect()
    assert store.apply(from_json(to_json(snapshot))).status == "applied"
    (fx,) = snapshot.fixtures
    assert fx.participant_ids is None
    assert tuple(fx.extra["unassigned_participant_ids"]) == ("team:3460", "team:6745")
    assert fx.refs == {"nike-betradar": "76511414"}
    assert (fx.home, fx.away, fx.competition_id) == ("Exeter City", "Stevenage", "53")

    # Late catalogue disagrees with the same native detail, without changing its odds.
    disputed = deepcopy(detail)
    header = disputed["sportEvents"][0]
    header["statisticsId"] = "76511415"
    for stream in header["streams"]:
        for key in ("id", "streamId", "streamParamId"):
            stream[key] = "76511415"
    assert src.accept(page(disputed, at=AT + 2)) is None
    (delta,) = src.collect()
    assert delta.kind == "delta" and store.apply(from_json(to_json(delta))).status == "applied"
    (changed,) = delta.fixtures
    assert changed.identity_conflict and changed.markets == fx.markets
    assert changed.confirmed_at == fx.confirmed_at
    assert from_json(to_json(delta)).fixtures[0].identity_extra_refs == (("soccer", "nike-betradar", "76511415"),)
    assert src.accept(dict(item, captured_at=AT + 3)) is None
    (after,) = src.collect()[0].fixtures
    assert after.identity_conflict and after.identity_extra_refs == changed.identity_extra_refs

    shifted = deepcopy(disputed)
    shifted["sportEvents"][0]["expiration"] = "2026-01-01T12:00:00Z"
    # Poradie protirečivého zoznamu a detailu nesmie zmeniť veto.
    newest = dict(item, captured_at=AT + 4)
    first, second = page(detail), page(shifted, at=AT + 2)
    for order in ((first, newest, second), (first, second, newest)):
        source = CaptureSource(clock=lambda: AT + 4)
        for capture in order:
            assert source.accept(capture) is None
        (result,) = from_json(to_json(source.collect()[0])).fixtures
        assert result.identity_conflict and result.confirmed_at == AT + 4
        assert result.identity_extra_refs == changed.identity_extra_refs
        assert (result.sport, result.home, result.away) == (fx.sport, fx.home, fx.away)
        assert any(h[1] != result.start for h in result.identity_extra_headers)

    # Starší detail aj starší katalóg môžu priniesť rozpor, ale nie obnoviť ceny.
    for old in (second, dict(item, data=shifted)):
        source = CaptureSource(clock=lambda: AT + 5)
        for capture in (first, newest, page(detail, at=AT + 5)):
            assert source.accept(capture) is None
        (before,) = source.collect()[0].fixtures
        assert source.accept(old) is None
        (result,) = from_json(to_json(source.collect()[0])).fixtures
        assert result.identity_conflict and result.confirmed_at == before.confirmed_at == AT + 4
        assert result.markets == before.markets
        assert result.identity_extra_refs == changed.identity_extra_refs
        assert any(h[1] != result.start for h in result.identity_extra_headers)

    # Detail bez kotvy nesmie skryť rozpor pozorovaný medzi inými hlavičkami toho istého ID.
    no_ref = deepcopy(detail)
    for key in ("streams", "statisticsId"):
        no_ref["sportEvents"][0].pop(key)
    list_a, detail_c = page(detail, at=AT + 3), dict(newest, data=no_ref)
    for b in (page(disputed, at=AT + 2), dict(item, data=disputed, captured_at=AT + 2)):
        for order in ((list_a, detail_c, b), (list_a, b, detail_c), (b, list_a, detail_c)):
            source = CaptureSource(clock=lambda: AT + 5)
            for capture in order:
                assert source.accept(capture) is None
            (one,) = from_json(to_json(source.collect()[0])).fixtures
            assert one.identity_conflict and one.confirmed_at == AT + 4 and one.markets
            assert ("soccer", "nike-betradar", "76511415") in one.identity_extra_refs

    # Šport detailu je daný jeho vlastným sportId, nie inou hlavičkou toho istého ID.
    football_id = detail["sportEvents"][0]["sportId"]
    hockey = deepcopy(detail)
    hockey["sportEvents"][0]["sportId"] = 999
    hockey_page = page(hockey)
    hockey_page["url"] = LIST.replace("%2Ffutbal", "%2Fhokej")
    manifest = {"menu": {"items": [{"slug": "/futbal", "sportId": football_id},
                                   {"slug": "/hokej", "sportId": 999}]}}
    for catalogue, expected in ((manifest, "soccer"), (None, "")):
        source = CaptureSource(clock=lambda: AT + 5)
        if catalogue:
            assert source.accept(dict(item, url="https://www.nike.sk/api-gw/nikeone/v1/init-data/portal",
                                      data=catalogue)) is None
        for capture in (hockey_page, dict(newest, data=hockey), dict(item, data=disputed)):
            assert source.accept(capture) is None
        (one,) = from_json(to_json(source.collect()[0])).fixtures
        assert one.sport == "icehockey" and one.identity_conflict and one.confirmed_at == AT + 4
        assert one.identity_extra_refs == ((expected, "nike-betradar", "76511415"),)

    # Ani konzistentne obrátené poradie anonymných ID nepreukazuje roly.
    wrong_order = deepcopy(detail)
    for bet in wrong_order["bets"]:
        if bet.get("betParticipants"):
            bet["betParticipants"].reverse()
    unordered = prematch_fixture(wrong_order["sportEvents"][0], wrong_order["bets"], AT, "/futbal")
    assert not unordered.identity_conflict and unordered.participant_ids is None and unordered.markets
    assert unordered.extra["unassigned_participant_ids"] == fx.extra["unassigned_participant_ids"]

    # The statistics field survives without falsely assigning an upstream namespace.
    weak = deepcopy(detail["sportEvents"][0])
    weak.pop("streams")
    assert prematch_fixture(weak, [], AT, "/futbal").refs == {"nike-statistics": "76511414"}
    malformed = {**weak, "streams": [{**detail["sportEvents"][0]["streams"][0], "streamId": 76511414}]}
    parsed = prematch_fixture(malformed, detail["bets"], AT, "/futbal")
    assert parsed.refs == {"nike-statistics": "76511414"} and parsed.markets


def test_late_promo_metadata_keeps_semantics_and_prices():
    """Neskorý promo box nezruší sémantiku ani neobnoví ceny: promo box je prezentácia, nie variant trhu
    (rovnaké pravidlo ako pri Superšanci, ktorá nesie celý zoznam trhov zápasu). Exportovaný obsah sa nemení."""
    src = CaptureSource(clock=lambda: AT)
    detail = load()["details"][0]
    assert src.accept(page(detail)) is None
    eid = detail["sportEvents"][0]["sportEventId"]
    assert src.accept({"url": DETAIL.format(eid), "host": "nike.sk", "body": None, "data": detail,
                       "captured_at": AT + 1}) is None
    before, = src.collect()[0].fixtures
    bid = next(m.extra["bet_id"] for m in before.markets if m.id.endswith("/double"))
    expected = {s.id: (s.price, s.role) for m in before.markets if m.extra["bet_id"] == bid for s in m.selections}
    assert all(role for _, role in expected.values()), "pred promo príznakom bol trh klasifikovaný"
    promo = page(detail, at=AT + 2)
    promo["data"]["boxes"] = [{"special": True, "betIds": [bid]}]
    assert src.accept(promo) is None
    deltas = [f for batch in src.collect() for f in batch.fixtures]
    assert all(m.semantics is not None for f in deltas for m in f.markets if m.extra["bet_id"] == bid), \
        "promo box nesmie vrátiť trh do stavu bez sémantiky"
    src.resync("prematch")
    after, = src.collect()[0].fixtures
    markets = [m for m in after.markets if m.extra["bet_id"] == bid]
    assert all(m.semantics is not None and m.extra["special"] is False for m in markets)
    assert all(m.extra["promo_box"] is True for m in markets)
    assert {s.id: (s.price, s.role) for m in markets for s in m.selections} == expected
    assert after.confirmed_at == before.confirmed_at == AT + 1, "ceny sa neobnovujú"
    assert [m for m in after.markets if m.extra["bet_id"] != bid] == [
        m for m in before.markets if m.extra["bet_id"] != bid]


def test_newest_capture_wins():
    """Requeue staršieho uploadu nesmie prepísať čerstvejšie ceny (detail ani zoznam)."""
    src = CaptureSource(clock=lambda: AT + 300)
    data = load()["details"][0]
    eid = str(data["sportEvents"][0]["sportEventId"])
    fresh = {"url": DETAIL.format(eid), "host": "nike.sk", "body": None,
             "data": data, "captured_at": AT + 300, "via": None}
    assert src.accept(fresh) is None
    stale = dict(fresh, captured_at=AT)                       # ten istý detail, starší capture
    assert src.accept(stale) is None, "starší capture sa spotrebuje, ale neprepíše"
    fx = src.collect()[0].fixtures[0]
    assert fx.confirmed_at == AT + 300 and fx.complete

    # zoznam: čerstvejší capture vyhrá, starší (requeue) sa zahodí
    listing = {"url": LIST, "host": "nike.sk", "body": None,
               "data": {"boxes": data["boxes"], "bets": data["bets"],
                        "sportEvents": data["sportEvents"]}, "captured_at": AT + 300, "via": None}
    assert src.accept(listing) is None
    assert src.accept(dict(listing, captured_at=AT)) is None
    src.resync("prematch")
    assert src.collect()[0].fixtures[0].confirmed_at == AT + 300
    assert src.status()["last_accept_at"] == AT + 300, "horizont prunovania sa nesmie posunúť dozadu"


def test_rejections_never_raise():
    src = CaptureSource(clock=lambda: AT)
    assert src.collect() == []
    cases = [
        ({"url": "https://example.com/x", "data": {}, "captured_at": AT}, "unknown_url"),
        ({"url": "https://nike.sk/api-gw/nikeone/v1/boxes/search/portal", "data": "nie-json",
          "captured_at": AT}, "not_json"),
        ({"url": DETAIL.format("111"), "data": {"sportEvents": [], "bets": []}, "captured_at": AT},
         "parse_error"),
        ({"url": LIST, "data": {"sportEvents": [], "bets": []}}, "parse_error"),
        ("nie-dict", "parse_error"),
        ({"url": "https://push.nike.sk/n1/match/1/bets/portal/", "data": {}, "captured_at": AT},
         "unknown_url"),                                    # LIVE push nepatrí do CDP cesty
    ]
    for item, code in cases:
        assert src.accept(item) == code, (item, code)
    assert src.collect() == []                              # odmietnuté nikam neviedlo
    skip = {"url": "https://www.nike.sk/__surebet_blocked", "data": {"status": 429},
            "captured_at": AT}
    assert src.accept(skip) is None, "hlásenie bloku sa konzumuje bez vplyvu"
    assert src.collect() == []
    st = src.status()
    assert st["rejected"]["unknown_url"] == 2 and st["rejected"]["parse_error"] == 3


def test_freshness_stale_and_resync():
    from ...ingestion.adapter import BatchBuilder, Item
    from ...ingestion.contract import Health as H

    src = CaptureSource(clock=lambda: AT)
    for item in upload_items(AT):
        assert src.accept(item) is None
    (snapshot,) = src.collect()
    fixtures = list(snapshot.fixtures)
    # vek kurzu riadi max_age, nie ttl dávky: dlhé ttl odhalí práve PRE_MAX_AGE
    builder = BatchBuilder(INFO.bookmaker, "prematch", lambda: AT)
    store = OddsStore(clock=lambda: AT)
    store.apply(builder.build([Item.of(fx) for fx in fixtures], H(True, "ok", (), 7200.0)))
    assert testkit.prices(store, INFO.bookmaker, False, AT)["1019828022"]["h2h"] == {
        "home": 3.55, "draw": 3.55, "away": 1.89}
    assert testkit.prices(store, INFO.bookmaker, False, AT + PRE_MAX_AGE - 1), "pred max_age ešte platí"
    assert testkit.prices(store, INFO.bookmaker, False, AT + PRE_MAX_AGE + 1) == {}, "po max_age staré"
    src.resync("prematch")
    (batch,) = src.collect()
    assert batch.kind == "snapshot", "resync vynúti snapshot"


def test_plan_wanted_sorted_and_fresh_excluded():
    src = CaptureSource(clock=lambda: AT)
    for item in upload_items(AT):
        if "search/portal" in item["url"]:
            assert src.accept(item) is None
    assert src.plan(AT + 5, [])["wanted"] == ["1015894699", "1019828044", "1019828022", "1019828023"]
    detail = {"url": DETAIL.format("1019828022"), "host": "nike.sk", "body": None,
              "data": load()["details"][0], "captured_at": AT, "via": None}
    assert src.accept(detail) is None
    assert src.plan(AT + 5, [])["wanted"] == ["1015894699", "1019828044", "1019828023"]
    assert "1019828022" in src.plan(AT + PRE_MAX_AGE + 1, [])["wanted"], "prehľad po max_age znovu chce"
    # Začatý zápas sa na detail neplánuje: bridge._fixture_reason ho odmietne ako `started`,
    # takže požiadavka na jeho detail by bola premárnená (ostáva v katalógu pre pokrytie).
    later = AT + 1400000.0        # 1015894699 aj 1019828044 už začali, 1019828022/23 ešte nie
    assert src.plan(later, [])["wanted"] == ["1019828022", "1019828023"], src.plan(later, [])["wanted"]
    assert len(set(src._listed) | set(src._details)) == 4, "katalóg sa nemazá, iba sa neplánuje detail"


def test_plan_uses_newer_list_start():
    """Zoznam, ktorý posunie štart, platí pre plán; inak sa zápas už nikdy neobnoví.

    Detail hovorí, že zápas začal (prematch ceny z neho `bridge` zahodí ako `started`), ale novší
    zoznam posunul štart do budúcnosti. Keby plán čítal štart z detailu, detail s opraveným štartom
    by sa nikdy nestiahol. Ceny sa pritom neomladzujú – mení sa len poradie plánu.
    """
    src = CaptureSource(clock=lambda: AT)
    detail = deepcopy(load()["details"][3])                          # 1015894699
    detail["sportEvents"][0]["expiration"] = datetime.fromtimestamp(AT - 600, timezone.utc).isoformat()
    assert src.accept({"url": DETAIL.format("1015894699"), "host": "nike.sk", "body": None,
                       "data": detail, "captured_at": AT, "via": None}) is None
    assert src.plan(AT + 700, [])["wanted"] == [], "podľa detailu zápas už začal"
    moved = deepcopy(detail)
    moved["sportEvents"][0]["expiration"] = datetime.fromtimestamp(AT + 2 * 86400, timezone.utc).isoformat()
    page = {"url": LIST, "host": "nike.sk", "body": None,
            "data": {"boxes": moved["boxes"], "bets": moved["bets"], "sportEvents": moved["sportEvents"],
                     "markets": moved.get("markets", []), "hasMoreBets": False,
                     "maxBoxOrder": moved.get("maxBoxOrder")},
            "captured_at": AT + 10, "via": None}
    assert src.accept(page) is None
    assert src.plan(AT + 700, [])["wanted"] == ["1015894699"], "novší štart zo zoznamu platí pre plán"
    assert src._details["1015894699"].fixture.confirmed_at == AT, "ceny detailu sa neomladzujú"
    assert src._details["1015894699"].fixture.start == AT - 600, "exportovaný štart sa nemení"


def test_real_engine_through_remote_adapter():
    from ...ingestion import contract
    now = AT
    src = CaptureSource(clock=lambda: now)
    for item in upload_items(now):
        assert src.accept(item) is None
    collector = OddsStore(clock=lambda: now)
    for batch in src.collect():
        collector.apply(batch)
        assert batch.health.usable and batch.source == "prematch"

    class _Reply:
        def __init__(self, payload): self._payload = payload
        def raise_for_status(self): pass
        def json(self): return self._payload

    responses = {}
    code, sources = wire.respond(collector, wire.PREFIX + "sources", {})
    assert code == 200 and sources == [{"bookmaker": "NikeSK", "source": "prematch"}]
    code, snapshot = wire.respond(collector, wire.PREFIX + "changes",
                                  {"bookmaker": "NikeSK", "source": "prematch"})
    assert code == 200
    assert contract.from_json(snapshot).kind == "snapshot"
    responses[wire.PREFIX + "sources"] = sources
    responses[wire.PREFIX + "changes"] = snapshot

    class _Http:
        def get(self, url, params=None, headers=None, timeout=None):
            for key, payload in responses.items():
                if url.endswith(key):
                    return _Reply(payload)
            raise AssertionError(url)

    from .adapter import build
    remote = build()
    assert remote.info.key == "nike" and remote.info.live is False
    from ...ingestion.wire import RemoteAdapter
    remote = RemoteAdapter(INFO, "http://127.0.0.1:8799", "", clock=lambda: now, http=_Http())
    (batch,) = remote.collect()
    assert batch.health.usable and batch.bookmaker == "NikeSK"
    assert len(batch.fixtures) == 4

    reader = OddsStore(clock=lambda: now)
    reader.apply(batch)
    events, report = bridge.export(reader, INFO.bookmaker, False, now)
    assert report.events >= 1 and any(ev.id.endswith("1019828022") for ev in events)
    assert bridge.export(reader, INFO.bookmaker, True, now)[0] == [], "CDP cesta je PREMATCH only"
    ev = next(ev for ev in events if ev.id.endswith("1019828022"))
    rival = testkit.rival(ev, "OtherBook", {"h2h": {"away": 3.4}}, updated=now)

    def evaluate(other):
        return find_surebets(merge_sources([[ev], [other]]), min_profit=0.5, now=now)

    assert evaluate(rival), "Nike 1.89 vs OtherBook 3.40 na rovnakom výsledku"
    false_live = testkit.rival(ev, "OtherBook", {"h2h": {"away": 3.4}}, updated=now)
    false_live.live = True
    assert evaluate(false_live) == []
    assert evaluate(testkit.rival(ev, "OtherBook", {"h2h_regtime": {"away": 3.4}}, updated=now)) == []
    st = src.status()
    assert st["fixtures"] == 4 and st["detailed"] == 4 and st["sports"] == {"1": 4}
    assert st["markets"] == 178 and st["selections"] == 575 and st["accepted"] == 8


def test_pruning_last_event_still_emits_removed():
    """Keď čistenie odreže posledný zápas, ďalšia dávka musí byť delta s `removed` – inak zápas
    zostane v store navždy."""
    clock = {"now": AT}
    src = CaptureSource(clock=lambda: clock["now"])
    for item in upload_items(AT):
        assert src.accept(item) is None
    ids = {fx.id for fx in src.collect()[0].fixtures}
    assert len(ids) == 4
    clock["now"] = AT + 25 * 86400.0        # horizont = posledné capture - 7 dní, teda za všetkými štyrmi
    detail = load()["details"][0]
    later = {"url": DETAIL.format(detail["sportEvents"][0]["sportEventId"]), "host": "nike.sk", "body": None,
             "data": detail, "captured_at": clock["now"], "via": None}
    assert src.accept(later) is None, "staré zápasy padnú až v čistení, nie v accept"
    batch, = src.collect()
    assert batch.kind == "delta" and set(batch.removed) == ids and not batch.fixtures
    assert not src._listed and not src._details
    assert src.collect()[0].removed == (), "po výmaze už nie je čo odstraňovať"



# ------------------------------------------------------------------ katalóg menu a prechod katalógom

CATALOGUE = ("https://www.nike.sk/api-gw/nikeone/v1/init-data/portal"
             "?live=false&prematch=true&results=false")


def list_url(menu: str = "%2Ffutbal", day: str = "2026-11-18", *, pid: str | None = None,
             page: int = 0, chains: int = 1, end: str | None = None, started: float | None = None) -> str:
    """Zoznamová URL so značkami, aké posiela `tools/bet365-cdp/nike.mjs` po úpravách."""
    url = ("https://www.nike.sk/api-gw/nikeone/v1/boxes/search/portal"
           f"?date={day}&limit=100&live=false&menu={menu}&minutes&order=&prematch=true&results=false")
    if pid is not None:
        url += f"&pass={pid}&page={page}&chains={chains}" + (f"&end={end}" if end else "")
        if started is not None:
            url += f"&pass_started_at={started}"
    return url


def page(data: dict, at: float = AT, **kw) -> dict:
    return {"url": list_url(**kw), "host": "nike.sk", "body": None,
            "data": {"sportEvents": data["sportEvents"], "bets": data["bets"]}, "captured_at": at, "via": None}


def test_catalogue_declares_menus():
    """init-data/portal = deklarácia ponuky: koreňové menu (reálny záznam), staršie capture neprepíše."""
    src = CaptureSource(clock=lambda: AT)
    catalogue = {"url": CATALOGUE, "host": "nike.sk", "body": None,
                 "data": load()["catalogue"], "captured_at": AT, "via": None}
    assert src.accept(catalogue) is None
    assert src.status()["menus_declared"] == 32, "záznam z 18. 11. 2026: 32 koreňových menu"
    assert len(src._declared) == 32 and all(slug.count("/") == 1 for slug in src._declared)
    assert src._declared["/stolny-tenis"] == "61" and "/futbal/slovensko/nike-liga" not in src._declared
    stale = dict(catalogue, captured_at=AT - 60,
                 data={"menu": {"items": [{"slug": "/futbal", "sportId": 1}]}})
    assert src.accept(stale) is None and src.status()["menus_declared"] == 32, "requeue nemaže deklaráciu"
    assert src.accept(dict(catalogue, captured_at=AT + 1, data={"menu": "nie"})) == "parse_error"
    assert src.status()["menus_declared"] == 32, "nezmyselné init-data deklaráciu nemení"


def test_pass_termination_and_diagnostics():
    """Prechod katalógom: strany per menu, dôvody konca reťazcov, neúplný prechod sa prizná."""
    src = CaptureSource(clock=lambda: AT)
    data = load()["details"][0]
    assert src.accept(page(data, pid="1000", chains=4)) is None            # prebieha: bez `end`
    st = src.status()
    assert (st["chains"], st["chains_declared"], st["ends"]) == (1, 4, {}), st
    assert src.accept(page(data, pid="1000", menu="%2Fhokej", chains=4, end="done")) is None
    assert src.accept(page(data, pid="1000", menu="%2Ftenis", chains=4, end="repeat")) is None
    st = src.status()
    assert st["pages"] == {"/futbal": 1, "/hokej": 1, "/tenis": 1} and st["menus_listed"] == 3
    assert st["ends"] == {"done": 1, "repeat": 1}, st["ends"]
    assert st["chains_open"] == 1, "reťazec bez `end` = prerušený (chyba/blok), nepočíta sa ako koniec"
    assert st["swept"] == [], "neúplný prechod (chýba tretí reťazec, jeden sa zacyklil) nič neodsúdi"
    gaps = src.collect()[0].coverage.gaps
    assert any("nedobehol celý" in g and "repeat" in g for g in gaps), gaps
    assert any("3 z 4 reťazcov" in g for g in gaps), gaps
    # strana staršieho prechodu (requeue) diagnostiku novšieho neprepíše
    assert src.accept(page(data, pid="999", chains=1, end="done")) is None
    assert src.status()["chains_declared"] == 4


def test_incomplete_pass_no_removals():
    """Odstraňuje sa len z menu, ktoré prechod prešiel celé; neúplný prechod nemení stav."""
    clock = {"now": AT + 5}
    src = CaptureSource(clock=lambda: clock["now"])
    details = load()["details"]
    both = {"sportEvents": [d["sportEvents"][0] for d in details[:2]],
            "bets": [b for d in details[:2] for b in d["bets"]]}
    first, second = (str(d["sportEvents"][0]["sportEventId"]) for d in details[:2])
    one = {"sportEvents": details[0]["sportEvents"], "bets": details[0]["bets"]}

    assert src.accept(page(both, at=clock["now"], pid="1000", end="done")) is None
    (snapshot,) = src.collect()
    assert {fx.id for fx in snapshot.fixtures} == {first, second} and not snapshot.removed
    assert src.status()["swept"] == ["/futbal"]

    clock["now"] = AT + 15
    assert src.accept(page(one, at=clock["now"], pid="2000", chains=2)) is None   # neúplný: 1 z 2
    (delta,) = src.collect()
    assert delta.removed == () and set(src._listed) == {first, second}, \
        "neúplný prechod nesmie vyhodiť zápas, ktorý v ňom chýba"

    clock["now"] = AT + 30
    assert src.accept(page(one, at=clock["now"], pid="3000", end="done")) is None
    (delta,) = src.collect()
    assert set(delta.removed) == {second} and set(src._listed) == {first}, \
        "úplne prejdené menu bez zápasu = zápas zo zdroja zmizol"


def test_lost_page_keeps_previous_fixtures():
    """Stratená strana reťazca (fronta/413) nesmie vyzerať ako prejdené menu: odstraňuje sa len pri
    súvislom rozsahu 0…posledná. Opakovaná strana dieru nezakryje."""
    clock = {"now": AT + 5}
    src = CaptureSource(clock=lambda: clock["now"])
    one, two = load()["details"][:2]
    first, second = (str(d["sportEvents"][0]["sportEventId"]) for d in (one, two))
    both = {"sportEvents": [one["sportEvents"][0], two["sportEvents"][0]], "bets": one["bets"] + two["bets"]}
    single = {"sportEvents": two["sportEvents"], "bets": two["bets"]}

    # úplný prechod 0..1: strana 0 má oba zápasy, posledná strana 1 už len druhý
    assert src.accept(page(both, at=clock["now"], pid="1000", page=0, chains=1)) is None
    assert src.accept(page(single, at=clock["now"], pid="1000", page=1, chains=1, end="done")) is None
    assert {fx.id for fx in src.collect()[0].fixtures} == {first, second}
    assert src.status()["swept"] == ["/futbal"]

    # ďalší prechod bez strany 0 (stratila sa vo fronte) a s poslednou stranou 1: nič sa neodstráni
    clock["now"] = AT + 15
    assert src.accept(page(single, at=clock["now"], pid="2000", page=1, chains=1, end="done")) is None
    batch, = src.collect()
    assert batch.removed == () and set(src._listed) == {first, second}, \
        "chýbajúca strana 0 nesmie odobrať zápas, ktorý bol len na nej"
    assert src.status()["swept"] == [], "neúplný rozsah strán sa nepočíta za prejdené menu"
    assert any("chýba strana" in g for g in batch.coverage.gaps), batch.coverage.gaps

    # opakovaná posledná strana dieru nezakryje
    clock["now"] = AT + 20
    assert src.accept(page(single, at=clock["now"], pid="3000", page=1, chains=1, end="done")) is None
    assert src.accept(page(single, at=clock["now"], pid="3000", page=1, chains=1, end="done")) is None
    assert src.collect()[0].removed == () and set(src._listed) == {first, second}

    # celý rozsah 0..1 znovu: zápas, ktorý v ňom nie je, sa odoberie
    clock["now"] = AT + 30
    assert src.accept(page(single, at=clock["now"], pid="4000", page=0, chains=1)) is None
    assert src.accept(page(single, at=clock["now"], pid="4000", page=1, chains=1, end="done")) is None
    assert set(src.collect()[0].removed) == {first} and set(src._listed) == {second}


def test_catalogue_keeps_detail_captured_during_pass_before_first_page():
    src = CaptureSource(clock=lambda: AT + 20)
    one, two = load()["details"][:2]
    assert src.accept(page(one)) is None
    src.collect()
    eid = one["sportEvents"][0]["sportEventId"]
    assert src.accept({"url": DETAIL.format(eid), "host": "nike.sk", "body": None, "data": one,
                       "captured_at": AT + 8}) is None
    assert src.accept(page(two, at=AT + 10, pid="1001", end="done", started=AT + 5)) is None
    (delta,) = src.collect()
    assert not delta.removed and any(fx.id == eid and fx.confirmed_at == AT + 8 for fx in delta.fixtures)
    assert src.accept(page(two, at=AT + 15, pid="1002", end="done", started=AT + 13)) is None
    assert src.collect()[0].removed == (eid,)


def test_unknown_sport_collected():
    """Menu mimo mapovania (napr. nová esport hra) sa zbiera: sport=None, trhy bez sémantiky."""
    src = CaptureSource(clock=lambda: AT)
    data = load()["details"][0]
    assert src.accept(page(data, menu="%2Fleague-of-legends", pid="1000", end="done")) is None
    (batch,) = src.collect()
    fx = batch.fixtures[0]
    assert fx.sport is None and fx.extra["sports_slug"] == "/league-of-legends"
    assert fx.markets and all(m.semantics is None for m in fx.markets)
    assert src.status()["menus_listed"] == 1

# ------------------------------------------------- polčasy, góly tímu, celé čiary a falošné dvojice

def _store(at: float = AT) -> OddsStore:
    src = CaptureSource(clock=lambda: at)
    for item in upload_items(at):
        assert src.accept(item) is None
    store = OddsStore(clock=lambda: at)
    for batch in src.collect():
        store.apply(batch)
    return store


def _mapped(index: int, market_id: str, mutate) -> list:
    """Trhy jedného natívneho typu po mutácii surového betu (len negatívne prípady – nie dôkaz o webe)."""
    det = load()["details"][index]
    bets = deepcopy(det["bets"])
    for b in bets:
        if str(b["marketId"]) == market_id:
            mutate(b)
    return [m for m in prematch_fixture(det["sportEvents"][0], bets, AT, "/futbal").markets
            if m.type_id == market_id]


def _cells(bet: dict) -> dict:
    return {c["tip"]: c for row in bet["selectionGrid"] for c in row if c.get("type") == "selection"}


def test_half_team_and_whole_line_rules_reach_engine():
    events, report = bridge.export(_store(), INFO.bookmaker, False, AT)
    ev = next(e for e in events if e.id.endswith("1015894699"))

    def price(key, role):
        return ev.markets[key][role][0].price

    # 508 – počet gólov 2. polčasu (polové aj celé čiary)
    assert (price("2h_totals_0.5", "under"), price("2h_totals_0.5", "over")) == (4.8, 1.14)
    assert (price("2h_totals_2.5", "under"), price("2h_totals_2.5", "over")) == (1.31, 3.05)
    # 3675 – celá čiara zápasu (`_line_pairs` ju páruje len s inou čiarou)
    assert (price("totals_2.0", "under"), price("totals_2.0", "over")) == (4.31, 1.17)
    # 623/624 góly tímu v zápase, 4393/4396/4395/4397 góly tímu po polčasoch
    assert (price("home_totals_1.5", "under"), price("home_totals_1.5", "over")) == (3.5, 1.26)
    assert (price("away_totals_0.5", "under"), price("away_totals_0.5", "over")) == (1.73, 2.0)
    assert (price("home_1h_totals_0.5", "under"), price("home_1h_totals_0.5", "over")) == (3.1, 1.31)
    assert (price("away_1h_totals_0.5", "under"), price("away_1h_totals_0.5", "over")) == (1.26, 3.4)
    assert (price("home_2h_totals_0.5", "under"), price("home_2h_totals_0.5", "over")) == (3.55, 1.24)
    assert (price("away_2h_totals_0.5", "under"), price("away_2h_totals_0.5", "over")) == (1.34, 2.9)
    # 458 – handicap, čiara patrí domácim; celé čiary tiež (bez pushu sa samé nepočítajú)
    assert (price("ah_-1.5", "home"), price("ah_-1.5", "away")) == (1.54, 2.32)
    assert {"ah_-1.0", "ah_-2.0", "ah_-3.0"} <= set(ev.markets)
    # 374 – 1X2 2. polčasu + dvojtip; 657/658 – bez remízy po polčasoch
    assert (price("2h_h2h", "home"), price("2h_h2h", "draw"), price("2h_h2h", "away")) == (1.43, 3.55, 10)
    assert (price("2h_dc", "1X"), price("2h_dc", "12"), price("2h_dc", "X2")) == (1.02, 1.25, 2.62)
    assert (price("1h_dnb", "home"), price("1h_dnb", "away")) == (1.09, 6)
    assert (price("2h_dnb", "home"), price("2h_dnb", "away")) == (1.09, 6)
    # „do rozhodnutia" (109) ostáva bez kľúča: scanner po predĺžení/pokutiach nič neporovnáva
    assert report.unsupported == {"soccer: winner/2 match overtime scanner neporovnáva": 3}, report.unsupported


def test_new_markets_pair_only_with_the_same_key():
    events, _ = bridge.export(_store(), INFO.bookmaker, False, AT)
    ev = next(e for e in events if e.id.endswith("1015894699"))

    def arbs(quotes):
        return find_surebets(merge_sources([[ev], [testkit.rival(ev, "OtherBook", quotes)]]),
                             min_profit=0.5, now=AT)

    # 2. polčas: Nike over 1.68 + OtherBook under 2.60 = 0,98
    found = arbs({"2h_totals_1.5": {"under": 2.6}})
    assert found and all("2h_totals_1.5" in s.market for s in found), found
    # góly domácich: Nike over 1.26 + OtherBook under 5.00 = 0,99
    assert arbs({"home_totals_1.5": {"under": 5.0}})
    # celá čiara sa počíta len v páre čiar: over 2.0 (OtherBook 1.90) + under 2.5 (Nike 2.60) = 0,91
    whole = arbs({"totals_2.0": {"over": 1.9}})
    assert whole and all("~" in s.market for s in whole), whole
    # ...ale tá istá celá čiara sama nie: stav 2 góly by nevyhral ani jednu nohu (push)
    assert arbs({"totals_2.0": {"under": 3.5}}) == []


def test_look_alike_period_side_and_sign_never_share_a_key():
    events, _ = bridge.export(_store(), INFO.bookmaker, False, AT)
    ev = next(e for e in events if e.id.endswith("1015894699"))

    def arbs(quotes):
        return find_surebets(merge_sources([[ev], [testkit.rival(ev, "OtherBook", quotes)]]),
                             min_profit=0.5, now=AT)

    # kontrola: ten istý kurz na správnom kľúči arbitráž nájde (inak by test nič nedokazoval)
    assert arbs({"1h_totals_1.5": {"under": 3.0}}), "Nike over 1. polčasu 2.00 + 3.00 = 0,83"
    # 1. polčas vs celý zápas: rovnaký kurz na kľúči zápasu sa s ním nestretne
    assert arbs({"totals_1.5": {"under": 3.0}}) == []
    # kontrola: góly domácich
    assert arbs({"home_totals_1.5": {"under": 5.0}}), "Nike góly domácich over 1.26 + 5.00 = 0,99"
    # góly tímu vs góly zápasu
    assert arbs({"totals_1.5": {"under": 5.0}}) == []
    # kontrola: správne znamienko handicapu
    assert arbs({"ah_-1.5": {"away": 2.9}}), "Nike domáci -1.5 1.54 + hostia 2.90 = 0,99"
    # opačné znamienko je iný kľúč (domáci +1.5), nie ten istý trh
    assert arbs({"ah_1.5": {"away": 2.9}}) == []
    # OPRAVA: aj 1X2 2. polčasu je samostatný kľúč
    assert "2h_h2h" in ev.markets and "h2h" in ev.markets and ev.markets["2h_h2h"] is not ev.markets["h2h"]


def test_mutations_never_gain_semantics():
    # štvrtinová čiara: v zázname nie je, pravidlo ju nepodporuje
    quarter = _mapped(3, "3675", lambda b: b.update(betParams=["2.25"]))
    assert len(quarter) == 9 and all(m.semantics is None and "čiara" in (m.note or "") for m in quarter)
    # trh tímu, ktorý menuje súpera: strana sa nedá dokázať
    def away_name(b):
        b["header"] = "CR Flamengo RJ - Atlético PR : Atlético PR  počet gólov"
    swapped = _mapped(3, "623", away_name)
    assert swapped and all(m.semantics is None and "nesúlad" in (m.note or "") for m in swapped)
    # handicap so znamienkom, ktoré nezodpovedá betParams
    def sign(b):
        if b["betParams"] != ["-1.0"]:
            return
        _cells(b)["50"]["name"] = "Atlético PR  +1.5"
    signed = _mapped(3, "458", sign)
    assert [m.semantics is None for m in signed].count(True) == 1
    assert [m.note for m in signed if m.semantics is None] == ["nepodporovaná čiara alebo nesúlad parametrov a tipov"]
    # 2-cestný trh bez remízy s pribudnutou remízou = iná sada výberov
    def add_draw(b):
        b["selectionGrid"][0].append({"type": "selection", "tip": "88", "name": "remíza", "odds": 3.0,
                                      "enabled": True, "locked": False})
    assert [m.note for m in _mapped(0, "627", add_draw)] == ["neočakávané natívne výbery"]
    # 1X2 2. polčasu bez remízy = iná sada výberov (2-cestný trh sa nesmie vydávať za 1X2)
    def drop_draw(b):
        b["selectionGrid"][0] = [c for c in b["selectionGrid"][0] if c.get("tip") != "88"]
    assert [m.note for m in _mapped(0, "374", drop_draw)] == ["neočakávané natívne výbery"]
    # variant (boost) na bežnom trhu: zberá sa, ale bez sémantiky
    boosted = _mapped(0, "361", lambda b: b.update(extras=["SUPER_CHANCE"]))
    assert boosted and all(m.semantics is None and "špeciál" in (m.note or "") for m in boosted)


def run():
    test_recordings()
    test_recorded_identity_survives_export_and_conflict_delta()
    test_late_promo_metadata_keeps_semantics_and_prices()
    test_accept_list_then_detail_confirmed_at()
    test_newest_capture_wins()
    test_rejections_never_raise()
    test_pruning_last_event_still_emits_removed()
    test_freshness_stale_and_resync()
    test_plan_wanted_sorted_and_fresh_excluded()
    test_plan_uses_newer_list_start()
    test_catalogue_declares_menus()
    test_pass_termination_and_diagnostics()
    test_incomplete_pass_no_removals()
    test_lost_page_keeps_previous_fixtures()
    test_catalogue_keeps_detail_captured_during_pass_before_first_page()
    test_unknown_sport_collected()
    test_real_engine_through_remote_adapter()
    test_half_team_and_whole_line_rules_reach_engine()
    test_new_markets_pair_only_with_the_same_key()
    test_look_alike_period_side_and_sign_never_share_a_key()
    test_mutations_never_gain_semantics()
    print("Niké CDP: záznamy, plan, odmietnutia, čerstvosť a arbitráž cez bránu OK")


if __name__ == "__main__":
    run()
