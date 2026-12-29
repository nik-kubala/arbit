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
from ...ingestion.contract import Health, from_json, market_min_multiple, selection_stamp, to_json
from ...ingestion.store import OddsStore
from ...matcher import merge_sources
from . import INFO
from .cdp_source import CaptureSource, _REFRESH_LEAD
from .mapping import PRE_MAX_AGE, prematch_fixture, retain_limits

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
                          "624", "4393", "4396", "4395", "4397", "458", "168", "169",
                          "115", "127", "170", "171", "810", "3128", "3727", "3728", "3731", "3732"}, classified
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
    # Novší zoznam potvrdzuje zhodné trhy, nie celý detail ani jeho sémantiku.
    assert half.accept(dict(list_item, captured_at=AT + 60)) is None
    half.resync("prematch")
    later, = half.collect()[0].fixtures
    assert later.confirmed_at == AT + 30, "zoznam neomladí detail"
    proof = lambda f: {m.id: (m.semantics, tuple((s.id, s.role, s.price) for s in m.selections))
                       for m in f.markets if m.semantics is not None}
    assert proof(later) == proof(fx)
    assert any(m.confirmed_at == AT + 60 and m.semantics for m in later.markets)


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
    assert store.apply(from_json(to_json(src.collect()[0]))).status == "applied"
    (after,) = store.sources()[0].fixtures
    assert after.confirmed_at == AT + 3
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
    assert after.confirmed_at == before.confirmed_at == AT + 1, "detail sa neobnovuje"
    # zoznam môže obnoviť cenu, ale nikdy nie dokázanú rolu ani význam trhu
    proof = lambda fx: {m.id: (m.semantics, {s.id: (s.role, s.price) for s in m.selections})
                        for m in fx.markets if m.semantics is not None}
    assert proof(after) == proof(before), "zoznam neprepíše dokázaný význam ani rolu"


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


def test_parse_error_counts_separate_operations_and_exclude_other_rejections():
    src = CaptureSource(clock=lambda: AT)
    detail = _detail(load()["details"][0], AT)
    for url in (LIST, detail["url"]):
        assert src.accept({"url": url, "data": {}, "captured_at": AT}) == "parse_error"
        assert src.accept({"url": url, "data": {"sportEvents": []}, "captured_at": AT}) == "parse_error"
    assert src.accept(None) == "parse_error"
    assert src.accept(dict(detail, captured_at=False)) == "parse_error"
    assert src.accept(dict(detail, url=CATALOGUE, data={"menu": {}})) == "parse_error"
    assert src.accept(dict(detail, url=DETAIL.format(""))) == "parse_error"
    assert src.accept(dict(detail, data=dict(detail["data"], bets=[None]))) == "parse_error"
    assert src.accept(dict(detail, url="https://example.invalid/")) == "unknown_url"
    assert src.accept(dict(detail, data="invalid")) == "not_json"
    st = src.status()
    assert st["rejected"] == {"parse_error": 9, "unknown_url": 1, "not_json": 1}
    assert st["last_error"] == "not_json" and src.collect() == []
    assert st.get("parse_error_counts") == {
        "list.invalid_events": 1, "list.invalid_bets": 1, "detail.invalid_events": 1,
        "detail.invalid_bets": 1, "upload.invalid_item": 1, "detail.invalid_captured_at": 1,
        "catalogue.invalid_menu_items": 1, "detail.missing_requested_id": 1, "detail.invalid_bet": 1,
    }


def test_parse_error_exceptions_never_expose_input_or_exception_text():
    from unittest.mock import patch
    from . import cdp_source

    src = CaptureSource(clock=lambda: AT)
    with patch.object(cdp_source, "prematch_fixture", side_effect=ValueError("synthetic-canary")):
        for item in list(upload_items())[:2]:
            assert src.accept(item) == "parse_error"
            assert src.status()["last_error"] == "parse_error"
    assert src.status().get("parse_error_counts") == {"list.exception": 1, "detail.exception": 1}
    assert "synthetic-canary" not in json.dumps(src.status())
    assert src.collect() == []


def test_parse_error_gateway_keeps_ack_identity_and_confirmation():
    """Aj odmietnuté odpovede môžu mať všetky polia vyžadované v NikeCollector.validResponse()."""
    import tempfile
    import uuid
    from ...cdp_gateway.gateway import Gateway

    data = load()["details"][0]
    event, = data["sportEvents"]
    with tempfile.TemporaryDirectory() as tmp:
        gw = Gateway(["nike"], tmp, clock=lambda: AT + 10, lock_dir="")
        assert gw.claim_nike_generation(0, str(uuid.uuid4()))["ok"]
        valid = dict(_detail(data, AT), generation=1)
        assert gw.ingest([valid])["accepted"] == 1
        gw.pump()
        before, = gw.store.sources(INFO.bookmaker)[0].fixtures
        empty = dict(data, sportEvents=[], bets=[], markets=[])
        mutations = [
            empty, dict(data, sportEvents=[dict(event, sportEventId="synthetic-canary")]),
            dict(data, sportEvents=[event, event]), dict(data, sportEvents=[dict(event, sportId=None)]),
            dict(data, bets=[*data["bets"], {"sportEventId": "synthetic-canary"}]),
        ]
        bad = [dict(valid, url=valid["url"] + "&test=synthetic-canary", data=body, captured_at=AT + 5)
               for body in mutations]
        bad.append(dict(valid, url=CATALOGUE, data={"menu": {"items": []}}))
        reply = gw.ingest([*bad, dict(valid, generation=0)])
        assert reply == {"ok": True, "accepted": 0, "rejected": {"parse_error": 6, "stale_generation": 1},
                         "rejected_indices": list(range(7))}
        gw.pump()
        after, = gw.store.sources(INFO.bookmaker)[0].fixtures
        assert (after.id, after.confirmed_at) == (before.id, AT)
        assert after.markets == before.markets
        assert {selection_stamp(s) for m in after.markets for s in m.selections if s.offered} == {AT}
        site = gw.status()["sites"]["nike"]
        pkg = site["package"]
        assert site["rejected"] == reply["rejected"] and pkg["rejected"] == {"parse_error": 6}
        assert pkg["last_accept_at"] == AT and pkg["last_error"] == "parse_error"
        assert pkg.get("parse_error_counts") == {
            "detail.empty_events": 1, "detail.event_mismatch": 1, "detail.duplicate_event": 1,
            "detail.missing_sport_id": 1, "detail.bet_event_mismatch": 1, "catalogue.no_root_menu": 1,
        }
        assert "synthetic-canary" not in json.dumps(pkg)
        assert gw.ingest([bad[0]])["rejected"] == {"parse_error": 1}
        assert gw.status()["sites"]["nike"]["package"]["parse_error_counts"]["detail.empty_events"] == 2
        assert pkg["parse_error_counts"]["detail.empty_events"] == 1
        assert gw.claim_nike_generation(1, str(uuid.uuid4()))["ok"]
        assert gw.status()["sites"]["nike"]["package"]["parse_error_counts"] == {}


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
    fx, = src.collect()[0].fixtures
    assert fx.confirmed_at == AT, "oprava štartu nesmie omladiť celý zápas"
    assert fx.start == AT - 600 and fx.identity_conflict, "posun v zozname nestačí na obnovenie PREMATCH"


# ---------------------------------------------- plán detailov, čiastočné odpovede a čerstvosť trhov

def _detail(data: dict, at: float) -> dict:
    return {"url": DETAIL.format(data["sportEvents"][0]["sportEventId"]), "host": "nike.sk",
            "body": None, "data": data, "captured_at": at, "via": None}

def test_reschedule_recovers_only_with_current_complete_detail():
    original = load()["details"][0]
    moved = deepcopy(original)
    start = AT + 3600
    moved["sportEvents"][0]["expiration"] = datetime.fromtimestamp(start, timezone.utc).isoformat()
    partial = deepcopy(moved)
    partial["bets"] = partial["bets"][:1]
    src = CaptureSource(clock=lambda: AT + 10)
    for item in (page(original), _detail(original, AT + 1), page(moved, at=AT + 3)):
        assert src.accept(item) is None
    (waiting,) = src.collect()[0].fixtures
    assert waiting.identity_conflict and waiting.confirmed_at == AT + 1
    assert src.accept(_detail(partial, AT + 4)) is None
    assert src.collect()[0].fixtures[0].identity_conflict
    assert src.accept(_detail(original, AT + 2)) is None
    assert src.accept(_detail(moved, AT + 5)) is None
    (recovered,) = src.collect()[0].fixtures
    assert not recovered.identity_conflict and not recovered.identity_extra_headers
    assert recovered.start == start and recovered.confirmed_at == AT + 5
    assert all(m.confirmed_at == AT + 5 for m in recovered.markets)

    # Detail samotný: neúplný capture ostáva blokovaný aj bez zoznamu a starší capture ho neopraví.
    src = CaptureSource(clock=lambda: AT + 10)
    assert src.accept(_detail(original, AT + 1)) is None
    assert src.accept(_detail(partial, AT + 4)) is None
    assert src.accept(_detail(moved, AT + 2)) is None
    assert src.collect()[0].fixtures[0].identity_conflict
    assert src.accept(_detail(moved, AT + 5)) is None
    assert not src.collect()[0].fixtures[0].identity_conflict


def test_native_live_header_closes_prematch_without_renewing_odds():
    original = load()["details"][0]
    live = deepcopy(original)
    live["sportEvents"][0]["isLive"] = True
    src = CaptureSource(clock=lambda: AT + 10)
    store = OddsStore(clock=lambda: AT + 10)
    for item in (page(original), _detail(original, AT + 1)):
        assert src.accept(item) is None
    store.apply(src.collect()[0])
    assert testkit.prices(store, INFO.bookmaker, False, AT + 10)
    assert src.accept(page(live, at=AT + 5)) is None
    batch, = src.collect()
    (closed,) = batch.fixtures
    assert closed.confirmed_at == AT + 1 and not closed.live
    assert all(m.confirmed_at == AT + 1 for m in closed.markets)
    store.apply(batch)
    assert not testkit.prices(store, INFO.bookmaker, False, AT + 10)
    relisted = deepcopy(original)
    del relisted["sportEvents"][0]["isLive"]
    assert src.accept(page(relisted, at=AT + 6)) is None
    store.apply(src.collect()[0])
    assert not testkit.prices(store, INFO.bookmaker, False, AT + 10)
    assert src.accept(page(original, at=AT + 7)) is None
    assert src.accept(_detail(original, AT + 4)) is None
    store.apply(src.collect()[0])
    assert not testkit.prices(store, INFO.bookmaker, False, AT + 10)
    assert src.accept(_detail(original, AT + 8)) is None
    store.apply(src.collect()[0])
    assert testkit.prices(store, INFO.bookmaker, False, AT + 10)


def test_reschedule_without_detail_start_does_not_clear_veto():
    original = load()["details"][0]
    moved = deepcopy(original)
    moved["sportEvents"][0]["expiration"] = datetime.fromtimestamp(AT + 3600, timezone.utc).isoformat()
    no_start = deepcopy(moved)
    del no_start["sportEvents"][0]["expiration"]
    src = CaptureSource(clock=lambda: AT + 10)
    for item in (page(original), _detail(original, AT + 1), page(moved, at=AT + 3),
                 _detail(no_start, AT + 4), page(moved, at=AT + 5)):
        assert src.accept(item) is None
    assert src.collect()[0].fixtures[0].identity_conflict
    assert src.accept(_detail(moved, AT + 6)) is None
    assert not src.collect()[0].fixtures[0].identity_conflict


def test_reschedule_keeps_newer_market_suspension_at_same_start():
    original = load()["details"][0]
    moved = deepcopy(original)
    moved["sportEvents"][0]["expiration"] = datetime.fromtimestamp(AT + 3600, timezone.utc).isoformat()
    suspended = deepcopy(moved)
    bet = suspended["bets"][0]
    for row in bet["selectionGrid"]:
        for selection in row:
            if selection:
                selection["enabled"] = False
    src = CaptureSource(clock=lambda: AT + 10)
    for item in (page(original), _detail(original, AT + 1), page(suspended, at=AT + 5),
                 _detail(moved, AT + 4)):
        assert src.accept(item) is None
    fixture = src.collect()[0].fixtures[0]
    assert not fixture.identity_conflict
    market = next(m for m in fixture.markets if m.id == bet["betId"])
    assert market.confirmed_at == AT + 5 and not any(s.offered for s in market.selections)


def test_missing_shared_ref_on_reschedule_is_not_permanent_conflict():
    original = load()["details"][0]
    moved = deepcopy(original)
    moved["sportEvents"][0]["expiration"] = datetime.fromtimestamp(AT + 3600, timezone.utc).isoformat()
    before = deepcopy(original)
    del before["sportEvents"][0]["statisticsId"]
    del before["sportEvents"][0]["streams"]
    incomplete_id = deepcopy(moved)
    del incomplete_id["sportEvents"][0]["tournamentId"]
    src = CaptureSource(clock=lambda: AT + 10)
    for item in (page(before), _detail(before, AT + 1), _detail(incomplete_id, AT + 2)):
        assert src.accept(item) is None
    assert src.collect()[0].fixtures[0].identity_conflict
    assert src.accept(page(moved, at=AT + 3)) is None
    assert src.accept(_detail(incomplete_id, AT + 4)) is None
    fixture = src.collect()[0].fixtures[0]
    assert not fixture.identity_conflict and fixture.start == AT + 3600



def test_plan_exposes_detail_timing_prior_and_pending_overdue():
    """`plan` nesie časovanie detailov: riadok `detail` = [id, target, prior, start], počty pending/overdue.

    `wanted` ostáva pre starý zberač (chýbajúci alebo vypršaný detail, poradie podľa štartu); nový
    zberač plánuje obnovu pred vypršaním: target = posledné potvrdenie trhu + PRE_MAX_AGE/2.
    """
    clock = {"now": AT}
    src = CaptureSource(clock=lambda: clock["now"])
    details = load()["details"]
    ids = [str(d["sportEvents"][0]["sportEventId"]) for d in details[:2]]
    for det in details[:2]:
        assert src.accept(page(det)) is None
    plan = src.plan(AT, [])
    assert set(plan) >= {"wanted", "detail", "pending", "overdue"}
    assert set(plan["wanted"]) == set(ids) and plan["pending"] == 2 and plan["overdue"] == 0
    assert [(r[0], r[1], r[2]) for r in plan["detail"]] == [(ids[0], 0.0, 0), (ids[1], 0.0, 0)], \
        "prvý detail sa žiada hneď (target 0, prior 0), poradie podľa štartu"
    assert all(r[3] is not None for r in plan["detail"]), "štart zápasu je v riadku plánu"

    assert src.accept(_detail(details[0], AT)) is None
    assert src.accept(_detail(details[1], AT + 60)) is None
    plan = src.plan(AT + 90, [])
    rows = {r[0]: r for r in plan["detail"]}
    assert rows[ids[0]][2] == 1 and abs(rows[ids[0]][1] - (AT + PRE_MAX_AGE / 2)) < 1e-6
    assert abs(rows[ids[1]][1] - (AT + 60 + PRE_MAX_AGE / 2)) < 1e-6
    assert [r[0] for r in plan["detail"]] == [ids[0], ids[1]], "najstaršie potvrdenie (najbližšie vypršaniu) prvé"
    assert plan["wanted"] == [] and plan["overdue"] == 0, "čerstvé ceny sa znovu nežiadajú"

    plan = src.plan(AT + PRE_MAX_AGE + 1, [])
    assert plan["overdue"] == 1 and plan["wanted"] == [ids[0]], "target je polovica platnosti, overdue až vypršanie"
    assert src.plan(AT + PRE_MAX_AGE + 62, [])["overdue"] == 2
    clock["now"] = AT + PRE_MAX_AGE + 62
    assert src.status()["overdue"] == 2 and src.status()["pending"] == 0


def test_refresh_plan_uses_current_classification_and_market_confirmations():
    from . import mapping

    original = load()["details"][0]
    eid = str(original["sportEvents"][0]["sportEventId"])
    src = CaptureSource(clock=lambda: AT)
    assert src.accept(page(original)) is None
    assert src.plan(AT, [])["detail"][0][4] is None, "objavený zápas bez detailu je neznámy"
    assert src.accept(_detail(original, AT)) is None
    stale = src.plan(AT + PRE_MAX_AGE + 1, [])["detail"][0]
    assert stale[0] == eid and stale[4] > 0, "expirácia ani chýbajúci partner nezruší prioritu"
    market_id = next(m.id for m, k, *_ in bridge._rows(src.collect()[0].fixtures[0]) if k == "btts")
    one = {"sportEvents": original["sportEvents"],
           "bets": [b for b in original["bets"] if b["betId"] == market_id]}
    assert len(one["bets"]) == 1
    assert src.accept(page(one, AT + 90)) is None
    assert src.plan(AT + PRE_MAX_AGE + 1, [])["detail"][0][4] == stale[4] - 1, \
        "prehľad splní termín iba trhu, ktorý skutočne potvrdil"

    menu = "%2Fnovy-sport"
    src = CaptureSource(clock=lambda: AT)
    assert src.accept(page(original, menu=menu)) is None
    assert src.accept(_detail(original, AT)) is None
    assert src.plan(AT + PRE_MAX_AGE + 1, [])["detail"][0][4] == 0
    mapping.SPORTS["/novy-sport"] = "soccer"  # nová klasifikácia bez zmeny plánovača
    try:
        assert src.accept(_detail(original, AT + 2)) is None
        assert src.plan(AT + PRE_MAX_AGE + 1, [])["detail"][0][4] == stale[4]
    finally:
        del mapping.SPORTS["/novy-sport"]


def test_plan_skips_fixtures_too_close_to_start():
    """Zápas, ktorý začne skôr, než detail stihne prísť, sa neplánuje (ani `wanted`, ani `detail`)."""
    src = CaptureSource(clock=lambda: AT + 1)
    detail = deepcopy(load()["details"][3])
    start = AT + 60
    detail["sportEvents"][0]["expiration"] = datetime.fromtimestamp(start, timezone.utc).isoformat()
    assert src.accept(_detail(detail, AT)) is None
    assert src.plan(AT + 1, [])["detail"], "do štartu 59 s: detail ešte stihne byť použiteľný"
    plan = src.plan(start - 1.5, [])
    assert plan["detail"] == [] and plan["wanted"] == [] and plan["pending"] == 0, \
        "do štartu 1,5 s sa detail nežiada (kurz by prišiel po štarte)"


def test_plan_row_exposes_eligible_keys_separate_from_expiring():
    """Riadok `detail` má 9 polí; posledné `eligible_keys` je štrukturálna splnenosť (počet
    použiteľných kľúčov trhov) NEZÁVISLÁ od blízkosti expirácie – narozdiel od `due_keys` (index 4)
    neklesá na 0, keď sú ceny čerstvé.

    Zberač podľa neho rozlišuje stavy, ktoré `due_keys` zamieňa: žiadne použiteľné kľúče (pozadie),
    použiteľné kľúče mimo núdze (horizontová kadencia) a kľúče blízko expirácie (núdzová obnova).
    """
    src = CaptureSource(clock=lambda: AT)
    detail = load()["details"][0]
    eid = str(detail["sportEvents"][0]["sportEventId"])
    assert src.accept(page(detail)) is None
    row = src.plan(AT, [])["detail"][0]
    assert len(row) == 9, "riadok detailu má 9 polí (spätná kompatibilita prvých 6)"
    assert row[4] is None and row[8] == 0, "objavený zápas bez detailu: keys None, žiadne kľúče"
    assert src.accept(_detail(detail, AT)) is None
    fresh = src.plan(AT + 1, [])["detail"][0]
    assert fresh[4] == 0 and fresh[8] == 14, \
        "čerstvý detail: žiadny kľúč neexpiruje (0), ale splatnosť drží všetkých 14 použiteľných kľúčov"
    near = src.plan(AT + PRE_MAX_AGE - _REFRESH_LEAD + 1, [])["detail"][0]
    assert near[4] == 14 and near[8] == 14, \
        "blízko expirácie: všetkých 14 kľúčov núdzových, štrukturálny počet sa nemení"
    late = src.plan(AT + PRE_MAX_AGE * 2, [])["detail"][0]
    assert late[4] == 14 and late[8] == 14, \
        "ani po expirácii sa použiteľné kľúče štrukturálne nestrácajú (zotavenie ostáva splatné)"
    # Riadok bez úplného detailu nikdy nedeklaruje splnenosť: neúplná odpoveď nemá dôkaz o kľúčoch.
    src2 = CaptureSource(clock=lambda: AT)
    assert src2.accept(page(detail)) is None
    row2 = src2.plan(AT, [])["detail"][0]
    assert row2[4] is None and row2[8] == 0, \
        "neúplný/chýbajúci detail nevie o použiteľných kľúčoch – zostáva úloha prvého detailu"


def test_incomplete_detail_preserves_markets_with_their_own_freshness():
    """Neúplný detail (betCount nesedí) obnoví len trhy, ktoré v odpovedi sú a majú rovnakú definíciu.

    Chýbajúci trh ostáva s pôvodným `confirmed_at` – nezmizne, ale po svojom `max_age` prestane byť
    použiteľný sám. Žiadna cena sa neomladí len preto, že prišla iná, neúplná odpoveď.
    """
    clock = {"now": AT}
    src = CaptureSource(clock=lambda: clock["now"])
    detail = deepcopy(load()["details"][0])
    eid = str(detail["sportEvents"][0]["sportEventId"])
    assert src.accept(page(detail)) is None
    assert src.accept(_detail(detail, AT)) is None
    before = {m.id: m for m in src.collect()[0].fixtures[0].markets}
    assert before and all(m.confirmed_at == AT for m in before.values())

    dropped = next(b for b in detail["bets"] if str(b["marketId"]) == "361")
    partial = deepcopy(detail)
    partial["bets"] = [b for b in partial["bets"] if b["betId"] != dropped["betId"]]
    kept = next(b for b in partial["bets"] if str(b["marketId"]) == "223")
    for cell in _cells(kept).values():
        cell["odds"] = round(float(cell["odds"]) + 0.5, 2)
    assert src.accept(_detail(partial, AT + 10)) is None

    clock["now"] = AT + PRE_MAX_AGE + 1
    (delta,) = src.collect()
    fx, = delta.fixtures
    assert not fx.complete, "neúplná odpoveď sa nesmie vydávať za úplný detail"
    after = {m.id: m for m in fx.markets}
    assert set(after) == set(before), "chýbajúci trh sa nesmie zmazať"
    assert after[dropped["betId"]].confirmed_at == AT == after[dropped["betId"] + "/double"].confirmed_at
    assert after[kept["betId"]].confirmed_at == AT + 10, "trh z odpovede má vlastný nový čas"
    assert after[kept["betId"]].selections != before[kept["betId"]].selections, "nové kurzy z odpovede"
    assert delta.coverage.pending["fixtures"] == 1, "zápas s trhom, ktorý sa nepotvrdil, čaká na detail"

    # čerstvosť je per trh: chýbajúci (AT) vyprší skôr než ten z odpovede (AT+10)
    from ...ingestion.adapter import BatchBuilder, Item
    from ...ingestion.contract import Health as H
    now = AT + PRE_MAX_AGE + 1
    builder = BatchBuilder(INFO.bookmaker, "prematch", lambda: now)
    store = OddsStore(clock=lambda: now)
    store.apply(builder.build([Item.of(fx)], H(True, "ok", (), 7200.0)))
    assert "h2h" in testkit.prices(store, INFO.bookmaker, False, AT + PRE_MAX_AGE - 1)[eid], \
        "starý trh platil do svojho max_age"
    usable = testkit.prices(store, INFO.bookmaker, False, now)[eid]
    assert "h2h" not in usable and "dc" not in usable, "chýbajúci trh po svojom max_age zmizol"
    assert "1h_h2h" in usable, "trh z neúplnej odpovede ešte platí"


def test_incomplete_detail_never_rewrites_a_different_definition():
    """Rovnaké natívne ID nestačí: trh s inou definíciou sa neaktualizuje a neznámy tvar odpovede
    (chýbajúca selectionGrid) nesmie zhodiť zber ani vyzerať ako úplný detail."""
    src = CaptureSource(clock=lambda: AT)
    detail = deepcopy(load()["details"][0])
    assert src.accept(page(detail, at=AT - 1)) is None
    assert src.accept(_detail(detail, AT)) is None
    src.collect()

    changed = deepcopy(detail)
    bet = next(b for b in changed["bets"] if str(b["marketId"]) == "361")
    changed["bets"] = [b for b in changed["bets"] if b["betId"] != detail["bets"][-1]["betId"]]
    _cells(bet)["49"]["name"] = "iný tím"
    assert src.accept(_detail(changed, AT + 5)) is None
    (delta,) = src.collect()
    kept = next(m for m in delta.fixtures[0].markets if m.id == str(bet["betId"]))
    assert kept.confirmed_at == AT and kept.semantics is not None, "cudzia definícia neprepíše potvrdený trh"

    broken = deepcopy(detail)
    broken["bets"][0].pop("selectionGrid")
    assert src.accept(_detail(broken, AT + 9)) is None
    (delta,) = src.collect()
    fx, = delta.fixtures
    assert not fx.complete and fx.markets, "neznámy tvar: zápas ostáva, ale ako neúplný"
    assert next(m for m in fx.markets if m.id == str(bet["betId"])).confirmed_at == AT


def test_unchanged_detail_confirms_markets_but_metadata_change_replaces_content():
    src = CaptureSource(clock=lambda: AT + 40)
    detail = load()["details"][0]
    assert src.accept(_detail(detail, AT)) is None
    snapshot, = src.collect()
    fx, = snapshot.fixtures
    store = OddsStore(clock=lambda: AT + 40)
    assert store.apply(snapshot).status == "applied"
    initial = store.changes(INFO.bookmaker, "prematch")

    assert src.accept(_detail(detail, AT + 30)) is None
    delta, = src.collect()
    assert not delta.fixtures, "rovnaký detail nevyžaduje prenos celého zápasu"
    assert store.apply(delta).status == "applied"
    cursor = INFO.bookmaker, "prematch", initial.epoch, initial.seq
    compact = from_json(to_json(store.changes(*cursor, market_level=True)))
    assert not compact.fixtures and not compact.removed
    assert compact.confirmed == ((fx.id, AT + 30),)
    assert set(compact.market_confirmed) == {(fx.id, m.id, AT + 30) for m in fx.markets}
    legacy, = store.changes(*cursor).fixtures
    assert all(m.confirmed_at == AT + 30 for m in legacy.markets)

    bet = detail["bets"][0]
    bet["betNumber"] = "999999"
    assert src.accept(_detail(detail, AT + 40)) is None
    updated, = src.collect()[0].fixtures
    assert next(m for m in updated.markets if m.id == str(bet["betId"])).extra["bet_number"] == "999999"


def test_repeated_overview_only_confirms_returned_markets():
    src = CaptureSource(clock=lambda: AT + 30)
    detail = load()["details"][0]
    bet = next(b for b in detail["bets"] if str(b["marketId"]) == "361")
    one = {"sportEvents": detail["sportEvents"], "bets": [bet]}
    assert src.accept(page(detail, at=AT - 1)) is None
    assert src.accept(_detail(detail, AT)) is None
    assert src.accept(page(one, at=AT + 10)) is None
    fx, = src.collect()[0].fixtures
    assert src.accept(page(one, at=AT + 30)) is None
    delta, = src.collect()
    assert not delta.fixtures and not delta.confirmed
    assert set(delta.market_confirmed) == {(fx.id, bet["betId"] + suffix, AT + 30)
                                           for suffix in ("", "/double")}
    assert src.accept(page(one, at=AT + 20)) is None
    late, = src.collect()
    assert not late.fixtures and not late.market_confirmed and not late.confirmed


def test_list_page_keeps_markets_it_does_not_repeat():
    """Zoznam skladá trhy po jednom: stránka, ktorá trh nepriniesla, mu nesmie prepísať čas –
    inak by stará cena vyzerala ako potvrdená novšou stránkou."""
    src = CaptureSource(clock=lambda: AT)
    detail = deepcopy(load()["details"][0])
    first = {"url": LIST, "host": "nike.sk", "body": None,
             "data": {"sportEvents": detail["sportEvents"], "bets": detail["bets"]}, "captured_at": AT, "via": None}
    assert src.accept(first) is None
    store = OddsStore(clock=lambda: AT + 30)
    snapshot, = src.collect()
    assert store.apply(snapshot).status == "applied"
    ids = {m.id for m in snapshot.fixtures[0].markets}
    assert ids == {str(b["betId"]) for b in detail["bets"]}

    page2 = deepcopy(first)
    page2["data"]["bets"] = detail["bets"][:2]
    page2["captured_at"] = AT + 30
    assert src.accept(page2) is None
    delta, = src.collect()
    assert store.apply(from_json(to_json(delta))).status == "applied"
    fx, = store.sources()[0].fixtures
    by_id = {m.id: m for m in fx.markets}
    assert set(by_id) == ids, "stránka bez trhu ho nesmie zmazať"
    assert by_id[str(detail["bets"][2]["betId"])].confirmed_at == AT, "neprítomný trh si drží pôvodný čas"
    assert by_id[str(detail["bets"][1]["betId"])].confirmed_at == AT + 30, "prítomný trh má nový čas"


def test_first_partial_detail_keeps_listed_markets_and_old_times():
    """Prvý (neúplný) detail nesmie zahodiť trhy, ktoré prišli zo zoznamu pred ním: ostanú bez roly
    a s pôvodnými časmi, takže vypršia podľa svojho capture, nie podľa detailu."""
    src = CaptureSource(clock=lambda: AT + 20)
    full = deepcopy(load()["details"][0])
    listing = {"url": LIST, "host": "nike.sk", "body": None,
               "data": {"sportEvents": full["sportEvents"], "bets": full["bets"]}, "captured_at": AT, "via": None}
    assert src.accept(listing) is None
    src.collect()
    partial = deepcopy(full)
    partial["bets"] = partial["bets"][:4]                 # betCount ostáva 25 -> neúplný detail
    assert src.accept(_detail(partial, AT + 10)) is None
    fx, = [f for batch in src.collect() for f in batch.fixtures]
    by_id = {m.id: m for m in fx.markets}
    native = {m.id for m in prematch_fixture(full["sportEvents"][0], partial["bets"], AT + 10, "/futbal").markets}
    assert not fx.complete
    assert set(by_id) == {str(b["betId"]) for b in full["bets"]} | native, "trhy zo zoznamu ostávajú"
    assert all(by_id[i].confirmed_at == AT for i in set(by_id) - native), "zoznam si drží pôvodný čas"
    assert all(by_id[i].transport == "CDP:detail" for i in native), "trhy detailu nesú detail"
    assert next(m for m in fx.markets if m.id == str(partial["bets"][0]["betId"])).semantics is not None
    assert all(by_id[i].semantics is None for i in set(by_id) - native), "zoznam nedokazuje význam"


def test_list_after_complete_detail_adds_and_reprices_catalogue_markets():
    """Zoznam po úplnom detaile: pridá nový trh a obnoví cenu trhu s rovnakou definíciou.

    Dokázaná rola a vek detailu ostávajú – obnova ceny katalógom nesmie posunúť termín ďalšieho
    detailu. Zmena ide do store ako reálna delta so zachovanými natívnymi ID.
    """
    src = CaptureSource(clock=lambda: AT + 60)
    full = deepcopy(load()["details"][0])
    assert src.accept(page(full, at=AT - 1)) is None
    assert src.accept(_detail(full, AT)) is None
    store = OddsStore(clock=lambda: AT + 60)
    snap, = src.collect()
    store.apply(snap)
    before = {m.id: m for m in snap.fixtures[0].markets}
    proven_id = next(b["betId"] for b in full["bets"] if str(b["marketId"]) == "361")
    assert before[proven_id].semantics is not None

    bets = deepcopy(full["bets"])
    unknown = next(b for b in bets if str(b["marketId"]) == "113")
    proven = next(b for b in bets if str(b["marketId"]) == "361")
    for cell in _cells(unknown).values():
        cell["odds"] = 9.99
    for cell in _cells(proven).values():
        cell["odds"] = 7.77
    added = deepcopy(unknown)
    added["betId"], added["marketId"] = "9999001", "555"
    update = {"url": LIST, "host": "nike.sk", "body": None,
            "data": {"sportEvents": full["sportEvents"], "bets": bets + [added]},
            "captured_at": AT + 30, "via": None}
    assert src.accept({**update, "captured_at": AT - 0.5}) is None
    assert all(m.id != "9999001" for batch in src.collect() for fixture in batch.fixtures for m in fixture.markets), \
        "oneskorený zoznam nesmie vrátiť trh nezahrnutý v novšom úplnom detaile"
    assert src.accept(update) is None
    (delta,) = src.collect()
    assert delta.kind == "delta" and not delta.removed
    fx, = delta.fixtures
    after = {m.id: m for m in fx.markets}
    assert "9999001" in after and after["9999001"].confirmed_at == AT + 30, "nový trh zo zoznamu"
    assert {s.price for s in after[str(unknown["betId"])].selections} == {9.99}, "novšia cena bez roly"
    assert after[str(unknown["betId"])].confirmed_at == AT + 30
    repriced = after[proven_id]
    assert repriced.semantics == before[proven_id].semantics, "zoznam nemení dokázaný význam"
    assert {s.id: s.role for s in repriced.selections} == {s.id: s.role for s in before[proven_id].selections}
    assert {s.price for s in repriced.selections} == {7.77}, "novšie ceny so zachovanou rolou"
    assert repriced.confirmed_at == AT + 30, "dostupnosť a cena majú čas zoznamu"
    assert repriced.extra["detail_confirmed_at"] == AT, "vek detailu sa neposunul"
    assert src.plan(AT + 30, [])["detail"] and src.plan(AT + 30, [])["wanted"] == [], \
        "plán detailu sa riadi vekom detailu, nie obnovou ceny katalógom"
    assert src.plan(AT + PRE_MAX_AGE + 1, [])["overdue"] == 1

    store.apply(delta)

    def prices():
        return set(testkit.prices(store, INFO.bookmaker, False, AT + 60)["1019828022"]["h2h"].values())

    assert prices() == {7.77}
    assert src.accept(_detail(full, AT + 20)) is None
    late, = src.collect()
    store.apply(late)
    assert prices() == {7.77}, "oneskorený úplný detail nesmie prepísať novší kurz"
    assert any(m.id == "9999001" for m in late.fixtures[0].markets)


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
            "data": {"sportEvents": data["sportEvents"], "bets": data["bets"], "boxes": data.get("boxes", []),
                     "markets": data.get("markets", []),
                     "hasMoreBets": data.get("hasMoreBets", kw.get("end") is None)}, "captured_at": at, "via": None}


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

def test_missing_native_end_cannot_remove_a_valid_event():
    src = CaptureSource(clock=lambda: AT + 30)
    original = load()["details"][0]
    assert src.accept(page(original)) is None
    assert src.accept(_detail(original, AT + 1)) is None
    assert src.collect()[0].fixtures
    for i, marker in enumerate((None, "false", True)):
        partial = {"sportEvents": [], "bets": [], "hasMoreBets": marker}
        assert src.accept(page(partial, at=AT + 9 + i, pid=str(1000 + i), end="done")) is None
        assert not src.collect()[0].removed
    contradictory = {"sportEvents": [], "bets": [], "boxes": [{"betIds": ["960306088"]}],
                     "hasMoreBets": False}
    for i, payload in enumerate((page(contradictory), page({**contradictory, "boxes": None})), 1100):
        assert src.accept({**payload, "url": list_url(pid=str(i), end="done"), "captured_at": AT + 13}) is None
        assert not src.collect()[0].removed
    terminal = {"sportEvents": [], "bets": [], "hasMoreBets": False}
    missing_markets = page(terminal, at=AT + 14, pid="1200", end="done")
    del missing_markets["data"]["markets"]
    assert src.accept(missing_markets) is None
    assert not src.collect()[0].removed
    eid = str(original["sportEvents"][0]["sportEventId"])
    assert src.accept(page(terminal, at=AT + 14, pid="1300", chains=2, end="done")) is None
    batch = src.collect()[0]
    assert not batch.removed and not batch.fixtures and not batch.market_confirmed
    assert src._fixture(eid).status == "open" and src._fixture(eid).confirmed_at == AT + 1
    assert src.accept(page(terminal, at=AT + 15, pid="2000", end="done")) is None
    batch = src.collect()[0]
    assert not batch.removed and batch.fixtures[0].status == "suspended"
    assert src.accept(page(terminal, at=AT + 400, pid="3000", end="done")) is None
    assert src.collect()[0].removed == (str(original["sportEvents"][0]["sportEventId"]),)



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
    batch = src.collect()[0]
    assert not batch.removed
    held = next(f for f in batch.fixtures if f.id == eid)
    assert held.status == "suspended" and held.confirmed_at == AT + 8
    assert eid in src.plan(AT + 16, [])["wanted"]
    assert not src.collect()[0].removed
    # Ani oneskorený detail ani novší neúplný detail nesmú vrátiť ceny do výpočtu.
    for data, at in ((one, AT + 14), ({**one, "bets": []}, AT + 16)):
        assert src.accept(_detail(data, at)) is None
        assert src._fixture(eid).status == "suspended"
    assert src.accept(_detail(one, AT + 17)) is None
    restored = next(f for f in src.collect()[0].fixtures if f.id == eid)
    assert restored.status == "open" and restored.confirmed_at == AT + 17


def test_unknown_sport_collected():
    """Menu mimo mapovania (napr. neznámy šport / nová esport hra) sa zbiera: sport=None, trhy bez sémantiky."""
    src = CaptureSource(clock=lambda: AT)
    data = load()["details"][0]
    assert src.accept(page(data, menu="%2Fnova-esport-hra", pid="1000", end="done")) is None
    (batch,) = src.collect()
    fx = batch.fixtures[0]
    assert fx.sport is None and fx.extra["sports_slug"] == "/nova-esport-hra"
    assert fx.markets and all(m.semantics is None for m in fx.markets)
    assert src.status()["menus_listed"] == 1
    # Overenie namapovanej esport hry (/league-of-legends): sport='esports', esport_game='lol', trhy bez sémantiky
    src_lol = CaptureSource(clock=lambda: AT)
    assert src_lol.accept(page(data, menu="%2Fleague-of-legends", pid="1001", end="done")) is None
    fx_lol = src_lol.collect()[0].fixtures[0]
    assert fx_lol.sport == "esports" and fx_lol.extra["esport_game"] == "lol"
    assert fx_lol.markets and all(m.semantics is None for m in fx_lol.markets)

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
    # „do rozhodnutia" (109) ostáva bez sémantiky (pohár/postup) -> 0 engine_unsupported a 0 duplicate_key
    assert report.unsupported == {}, report.unsupported
    assert report.market_rejections.get("engine_unsupported", 0) == 0
    assert report.market_rejections.get("duplicate_key", 0) == 0
    # 7 nových futbalových rodín z prematch.json.gz vrátane dvojitých medzier a NBSP na Flamengu
    assert (price("x:1h_h2h&h2h", "home+home"), price("x:1h_h2h&h2h", "away+home")) == (1.46, 23.0)
    assert (price("x:h2h&totals_2.5", "home+over"), price("x:h2h&totals_2.5", "away+under")) == (1.57, 29.0)
    assert {"x:h2h&totals_1.5", "x:h2h&totals_2.5", "x:h2h&totals_3.5", "x:h2h&totals_4.5"} <= set(ev.markets)
    assert (price("x:h2h&btts", "home+yes"), price("x:h2h&btts", "away+yes")) == (2.8, 28.0)
    # 3731 kanonické poradie častí (TOTALS, BTTS): tip 49 „áno / menej ako 2.5“ -> under+yes!
    assert (price("x:totals_2.5&btts", "under+yes"), price("x:totals_2.5&btts", "over+yes"),
            price("x:totals_2.5&btts", "under+no"), price("x:totals_2.5&btts", "over+no")) == (16.0, 2.43, 3.1, 3.2)
    # 3727 + 3728 sa čisto zlúčia pod range bez duplicate_key
    assert (price("range", "0:1"), price("range", "2:3"), price("range", "4:6"), price("range", "7:")) == (5.8, 2.22, 2.33, 14.0)
    assert (price("range", "0:0"), price("range", "1:1"), price("range", "5:5"), price("range", "6:")) == (23.0, 7.0, 6.6, 6.6)
    # 3732 víťazný rozdiel vrátane dvojitej medzery „Atlético PR  o 1 gól“
    assert (price("margin", "0:0"), price("margin", "1:1"), price("margin", "3:"),
            price("margin", "-1:-1"), price("margin", ":-3")) == (6.6, 4.1, 2.18, 17.0, 101.0)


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


# ------------------------------------------------- ostatné športy (prematch-extra.json.gz)
EXTRA_AT = 1796145279.0        # čas snímky z 1. 12. 2026 18:14 (NIKE-MARKET-CLASSIFICATION)
_EXTRA_SLUG = {"icehockey": "/hokej", "tennis": "/tenis", "basketball": "/basketbal", "handball": "/hadzana",
               "volleyball": "/volejbal", "tabletennis": "/stolny-tenis"}


def _extra_fixtures():
    with gzip.open(FIX / "prematch-extra.json.gz", "rt", encoding="utf-8") as f:
        data = json.load(f)
    return [prematch_fixture(d["event"], d["bets"], EXTRA_AT, _EXTRA_SLUG[d["sport"]]) for d in data["fixtures"]]


def _extra_semantics():
    """(sport, typ, id) -> Semantics pre všetky klasifikované trhy extra fixture."""
    out = {}
    for fx in _extra_fixtures():
        for m in fx.markets:
            if m.semantics is not None:
                out[(fx.sport, m.type_id, m.id)] = m.semantics
    return out, _extra_fixtures()


def test_extra_sports_classified_positives_and_engine_keys():
    """Pozitívne prípady: klasifikované trhy majú overený význam (rozsah/obdobie/jednotka/strana)
    a každý má kľúč scannera; počty zodpovedajú offline rekonštrukcii pravidiel."""
    from collections import Counter
    from ...ingestion.semantics import engine_market
    sems, fixtures = _extra_semantics()
    by_sport = Counter(fx.sport for fx in fixtures for m in fx.markets if m.semantics is not None)
    # rekonštrukcia pravidiel nad záznamom: 24 hokejových typov + 4 dvojtipy, 11 hádzaných + 3 dvojtipy,
    # basketbal bez neistých 2H/Q4, volejbal víťazi + 1. set body/handicap (230/3140 imúnne voči zlatému setu)
    assert by_sport == {"icehockey": 28, "handball": 14, "basketball": 18,
                        "tennis": 11, "volleyball": 6, "tabletennis": 1}, by_sport
    assert sum(by_sport.values()) == 78
    # kľúčové rozdiely rozsahu/jednotky/obdobia (RT vs do rozhodnutia je jadro zadania)
    assert sems[("icehockey", "363", "967010023")].scope == "regulation"
    assert sems[("icehockey", "324", "967010020")].scope == "overtime"
    assert sems[("basketball", "365", "967271209")].scope == "regulation"
    assert sems[("basketball", "172", "967271208")].scope == "overtime"
    assert sems[("basketball", "3126", "967503772")].scope == "overtime"
    assert sems[("basketball", "3126", "967503772")].unit == "points"
    assert sems[("tennis", "243", "967365953")].unit == "games"
    assert sems[("tennis", "3914", "967281855")].unit == "sets"
    assert sems[("icehockey", "383", "967010024")].period == "period1"
    assert sems[("tennis", "235", "1000514830948")].period == "set1"
    # strany tímových totálov
    assert sems[("icehockey", "621", "967170472")].side == "home"
    assert sems[("icehockey", "622", "967170480")].side == "away"
    # orientácia handicapu: čiara betParams patrí domácim (znamienko sa zachová)
    assert sems[("icehockey", "459", "967170465")].line == -1.5
    assert sems[("handball", "409", "966619144")].line == 2.5
    assert sems[("icehockey", "3142", "967155131")].line == 1.5
    # presné kľúče scannera pre reprezentantov každej rodiny (klasifikovaný dvojtip zdieľa typ so základom)
    def key_of(sp, tid, mid):
        key, why = engine_market(sp, sems[(sp, tid, mid)])
        assert key is not None, (sp, tid, mid, why)
        return key
    assert key_of("icehockey", "363", "967010023") == "h2h_regtime"
    assert key_of("icehockey", "363", "967010023/double") == "dc"
    assert key_of("icehockey", "324", "967010020") == "h2h"
    assert key_of("icehockey", "4135", "967170507") == "rt_totals_1.5"
    assert key_of("icehockey", "459", "967170465") == "rt_ah_-1.5"
    assert key_of("icehockey", "383", "967010024") == "p1_h2h"
    assert key_of("icehockey", "654", "967170488") == "rt_btts"
    assert key_of("icehockey", "621", "967170472") == "home_rt_totals_0.5"
    assert key_of("icehockey", "10548", "967170521") == "home_p1_totals_0.5"
    assert key_of("basketball", "365", "967271209") == "h2h_regtime"
    assert key_of("basketball", "172", "967271208") == "h2h"
    assert key_of("basketball", "3126", "967503772") == "pts_totals_150.5"
    assert key_of("basketball", "3127", "967265721") == "pts_ah_-10.5"
    assert key_of("basketball", "173", "967265987") == "1h_h2h"
    assert key_of("basketball", "175", "967314821") == "q1_h2h"
    assert key_of("tennis", "367", "1000514733642") == "h2h"
    assert key_of("tennis", "243", "967365953") == "games_totals_13.5"
    assert key_of("tennis", "3914", "967281855") == "sets_totals_2.5"
    assert key_of("tennis", "3141", "967365972") == "set1_games_ah_-2.5"
    assert key_of("handball", "364", "966118876") == "h2h_regtime"
    assert key_of("handball", "200", "966619138") == "1h_h2h"
    assert key_of("handball", "200", "966619138/double") == "1h_dc"
    assert key_of("volleyball", "366", "967381776") == "h2h"
    assert key_of("volleyball", "217", "967381774") == "set1_h2h"
    assert any(engine_market("volleyball", sem)[0] == "set1_pts_totals_44.5" for (sp, tid, _), sem in sems.items() if (sp, tid) == ("volleyball", "230"))
    assert any(engine_market("volleyball", sem)[0] == "set1_pts_ah_+2.5" for (sp, tid, _), sem in sems.items() if (sp, tid) == ("volleyball", "3140"))
    assert key_of("tabletennis", "2782", "967577581") == "h2h"
    # každý klasifikovaný význam má kľúč scannera (žiadny engine_unsupported)
    for (sport, tid, mid), sem in sems.items():
        key, why = engine_market(sport, sem)
        assert key is not None, (sport, tid, sem, why)

def test_extra_sports_negative_scope_and_units_do_not_cross():
    """Negatívne dvojice: RT vs OT, gemy vs sety, tretina vs zápas – rôzne kľúče."""
    from ...ingestion.semantics import engine_market
    sems, _ = _extra_semantics()
    # 4135 (riadny čas) a 324 (do rozhodnutia) nie sú ten istý trh; 2510 do rozhodnutia je bez sémantiky
    rt4135, ot324 = sems[("icehockey", "4135", "967170507")], sems[("icehockey", "324", "967010020")]
    assert engine_market("icehockey", rt4135)[0] != engine_market("icehockey", ot324)[0]
    fx_list = _extra_fixtures()
    raw_2510 = next(m for fx in fx_list if fx.sport == "icehockey" for m in fx.markets if m.type_id == "2510") \
        if any(m.type_id == "2510" for fx in fx_list for m in fx.markets) else None
    assert raw_2510 is None or raw_2510.semantics is None
    # gemy vs sety
    games = sems[("tennis", "243", "967365953")]
    sets = next(sem for (sp, tid, mid), sem in sems.items() if (sp, tid) == ("tennis", "3914"))
    assert games.unit == "games" and sets.unit == "sets"
    assert engine_market("tennis", games)[0] != engine_market("tennis", sets)[0]
    # tretina vs zápas
    p1, match = sems[("icehockey", "383", "967010024")], sems[("icehockey", "363", "967010023")]
    assert engine_market("icehockey", p1)[0] == "p1_h2h" and engine_market("icehockey", match)[0] == "h2h_regtime"
    # basketbal: 365 (riadny čas) vs 172 (do rozhodnutia) voľba 2 vs 3
    b365, b172 = sems[("basketball", "365", "967271209")], sems[("basketball", "172", "967271208")]
    assert (b365.way, b172.way) == (3, 2)


def test_extra_sports_raw_partition_and_ambiguity_counts():
    """Neklasifikované nezmizne: neúplná dvojtipová sada basketbalu ide ako surový `/double`
    (2 výbery, bez sémantiky), neisté 2H/Q4 a volejbalové počty nesú explicitnú poznámku."""
    fixtures = _extra_fixtures()
    raw_double = [m for fx in fixtures for m in fx.markets
                  if m.id.endswith("/double") and m.semantics is None]
    assert len(raw_double) == 5, "365 + 173 + 175/176/177 po jednom raw dvojtipe"
    assert all(tuple(s.id for s in m.selections) == ("52", "53") and all(s.role is None for s in m.selections)
               for m in raw_double), "raw dvojtip nesie len dvojtipové výbery bez rolí"
    assert all("neúplná dvojtipová sada" in (m.note or "") for m in raw_double)
    assert sum(len(m.selections) for m in raw_double) == 10, "10 surových výberov zostáva v kontrakte"
    assert {m.type_id for m in raw_double} == {"365", "173", "175", "176", "177"}
    # klasifikovaný základ partial dvojtipu nesie len výsledkové výbery s rolou
    fx = next(f for f in fixtures if f.sport == "basketball" and f.id == "1016350972")
    m365, = [m for m in fx.markets if m.type_id == "365" and not m.id.endswith("/double")]
    assert m365.semantics is not None and {s.role for s in m365.selections} == {"home", "draw", "away"}
    assert len(m365.selections) == 3
    # kompletné dvojtipy (hokej, hádzaná) sú klasifikované – a ostávajú v kontrakte raz
    full = [m for fx2 in fixtures for m in fx2.markets
            if m.id.endswith("/double") and m.semantics is not None]
    assert len(full) == 7 and all(len(m.selections) == 3 for m in full), "4 hokej + 3 hádzaná dvojtipy"
    # neisté započítanie predĺženia (2H/Q4 basketbal) a zlatého setu (volejbal): nič z toho sémantiku nemá
    ot_note = [m for fx2 in fixtures for m in fx2.markets
               if "predĺženia do 2. polčasu" in (m.note or "")]
    assert sorted({m.type_id for m in ot_note}) == ["174", "178", "183", "422"], "4 neisté basketbalové typy"
    assert len(ot_note) == 4 and all(m.semantics is None for m in ot_note)
    assert sum(len(m.selections) for m in ot_note) == 14, "2× 5 výberov (výsledok) + 2× 2 výbery (totál)"
    golden = [m for fx2 in fixtures for m in fx2.markets if "zlatého setu" in (m.note or "")]
    assert sorted({m.type_id for m in golden}) == ["228", "229", "4289", "5492"]
    assert len(golden) == 4 and all(m.semantics is None for m in golden)
    # 2510 (totál do rozhodnutia hokej) v offline zázname nie je; ak by bol, sémantiku mať nesmie
    assert not any(m.type_id == "2510" and m.semantics is not None for fx2 in fixtures for m in fx2.markets)
    # žiadny neklasifikovaný trh nemá vyplnené roly (žiadny prenášaný význam bez dôkazu)
    assert all(m.semantics is not None or all(s.role is None for s in m.selections)
               for fx2 in fixtures for m in fx2.markets)


def test_extra_sports_partial_double_merge_and_mutations():
    """Repricing katalógu zachová partíciu základ/raw-`/double` aj ich roly; mutácie sa správajú uzavreto."""
    from .mapping import merge_catalogue
    raw = json.load(gzip.open(FIX / "prematch-extra.json.gz", "rt", encoding="utf-8"))
    d = next(x for x in raw["fixtures"] if x["event"]["sportEventId"] == "1016350972")
    ev, bets = d["event"], d["bets"]
    detail = prematch_fixture(ev, bets, EXTRA_AT, "/basketbal")
    listing = prematch_fixture(ev, bets, EXTRA_AT + 60, "/basketbal", classify=False)
    merged = {m.id: m for m in merge_catalogue(detail.markets, listing.markets)}
    assert {m.id for m in detail.markets} == set(merged), "partícia sa nespojí ani nestratí"
    base, dbl = merged["967271209"], merged["967271209/double"]
    assert base.semantics is not None and [s.role for s in base.selections] == ["home", "draw", "away"]
    assert dbl.semantics is None and [s.id for s in dbl.selections] == ["52", "53"], \
        "repricing nespojil raw dvojtip do základu ani mu nedal sémantiku"
    assert "neúplná dvojtipová sada" in (dbl.note or ""), "poznámka raw dvojtipu sa zachová"
    # hokej: plný dvojtip má po repricingu roly aj sémantiku, rozdelenie ostáva
    h = next(x for x in raw["fixtures"] if x["event"]["sportEventId"] == "1016360821")
    hdetail = prematch_fixture(h["event"], h["bets"], EXTRA_AT, "/hokej")
    hlisting = prematch_fixture(h["event"], h["bets"], EXTRA_AT + 60, "/hokej", classify=False)
    hmerged = {m.id: m for m in merge_catalogue(hdetail.markets, hlisting.markets)}
    hbase, hdbl = hmerged["967010023"], hmerged["967010023/double"]
    assert [s.role for s in hdbl.selections] == ["1X", "12", "X2"] and hdbl.semantics is not None
    assert len(hbase.selections) == 3 and hbase.semantics is not None
    # mutácia: basketbalová 365 s pribudnutým tipom 51 sa klasifikuje ako kompletný dvojtip
    bb = deepcopy(bets)
    for b in bb:
        if str(b["marketId"]) == "365":
            assert all(c["tip"] != "51" for row in b["selectionGrid"] for c in row)
            b["selectionGrid"][0].append({"type": "selection", "tip": "51", "name": "12", "odds": 2.0,
                                          "enabled": True, "locked": False})
    fx2 = prematch_fixture(ev, bb, EXTRA_AT, "/basketbal")
    d365 = [m for m in fx2.markets if m.type_id == "365" and m.id.endswith("/double")]
    assert len(d365) == 1 and d365[0].semantics is not None, "plná trojica dvojtip klasifikuje"
    # mutácia: štvrtinová čiara na bodovom totále → bez sémantiky (nemá dôkaz rozdelenia)
    bb2 = deepcopy(bets)
    for b in bb2:
        if str(b["marketId"]) == "3126":
            b["betParams"] = ["150.25"]
    fx3 = prematch_fixture(ev, bb2, EXTRA_AT, "/basketbal")
    assert all(m.semantics is None for m in fx3.markets if m.type_id == "3126")
    # mutácia: celá čiara na bodovom totále → bez sémantiky (half_only: push refund nedoložený)
    bb3 = deepcopy(bets)
    for b in bb3:
        if str(b["marketId"]) == "3126":
            b["betParams"] = ["150"]
    fx4 = prematch_fixture(ev, bb3, EXTRA_AT, "/basketbal")
    assert all(m.semantics is None for m in fx4.markets if m.type_id == "3126")
    # futbalová celá čiara naopak zostáva (legacy záznam 2.0 dokazuje) – žiadna regresia
    assert any(m.semantics is not None and m.semantics.line == 2.0
               for fx5 in [prematch_fixture(load()["details"][3]["sportEvents"][0],
                                            load()["details"][3]["bets"], AT, "/futbal")]
               for m in fx5.markets if m.type_id == "3675")
    # mutácia: tím v hlavičke tímového totálu nesedí (strana sa nedá dokázať)
    hb = deepcopy(h["bets"])
    for b in hb:
        if str(b["marketId"]) == "621":
            b["header"] = "NY Islanders - Florida: Florida počet gólov"
    fx6 = prematch_fixture(h["event"], hb, EXTRA_AT, "/hokej")
    assert all(m.semantics is None for m in fx6.markets if m.type_id == "621")
    # mutácia: hokejový dvojtip so zlým menom („11“ namiesto „12“) → celý trh bez sémantiky
    hb2 = deepcopy(h["bets"])
    for b in hb2:
        if str(b["marketId"]) == "363":
            for row in b["selectionGrid"]:
                for c in row:
                    if c.get("tip") == "51":
                        c["name"] = "11"
    fx7 = prematch_fixture(h["event"], hb2, EXTRA_AT, "/hokej")
    assert all(m.semantics is None for m in fx7.markets if m.type_id == "363")
    # mutácia: raw partial dvojtip so zlým menom 1X → výsledok stále klasifikovaný, raw ostáva raw
    bb4 = deepcopy(bets)
    for b in bb4:
        if str(b["marketId"]) == "365":
            for row in b["selectionGrid"]:
                for c in row:
                    if c.get("tip") == "52":
                        c["name"] = "1Y"
    fx8 = prematch_fixture(ev, bb4, EXTRA_AT, "/basketbal")
    b365 = next(m for m in fx8.markets if m.type_id == "365" and not m.id.endswith("/double"))
    assert b365.semantics is not None, "meno raw výberu nedokazuje nič – výsledok sa nemení"
    # mutácia rozsahu v hlavičke: klauzula predĺženia je pre OVERTIME nutná a pre riadny čas zakázaná
    hb4 = deepcopy(h["bets"])
    for b in hb4:
        if str(b["marketId"]) == "4135":
            b["header"] = b["header"] + " do rozhodnutia"
    fx9 = prematch_fixture(h["event"], hb4, EXTRA_AT, "/hokej")
    assert all(m.semantics is None for m in fx9.markets if m.type_id == "4135"), \
        "totál 'do rozhodnutia' sa nesmie vydávať za riadny čas (tvar natívneho 2510)"
    for wrong_scope in ("Víťaz zápasu", "Víťaz zápasu vrátane predĺženia"):
        hb5 = [{**b, "header": wrong_scope} if str(b["marketId"]) == "324" else b for b in h["bets"]]
        fx10 = prematch_fixture(h["event"], hb5, EXTRA_AT, "/hokej")
        unsupported, = [m for m in fx10.markets if m.type_id == "324"]
        assert unsupported.semantics is None and len(unsupported.selections) == 2, wrong_scope
    # legítimne sa nič nestratilo: 'do rozhodnutia' aj skratky 'predl.'/'predĺž.' prechádzajú
    fx11 = prematch_fixture(h["event"], deepcopy(h["bets"]), EXTRA_AT, "/hokej")
    assert any(m.semantics is not None for m in fx11.markets if m.type_id == "324")
    assert any(m.semantics is not None for m in fx11.markets if m.type_id == "10548")
    bd = next(x for x in raw["fixtures"] if x["event"]["sportEventId"] == "1016706016")
    fxv = prematch_fixture(bd["event"], bd["bets"], EXTRA_AT, "/basketbal")
    assert all(m.semantics is not None for m in fxv.markets if m.type_id in {"3124", "3125"}), \
        "tímové totály 'vrátane predĺž.' zostávajú klasifikované"


def test_extra_sports_merge_never_crosses_scope_conflict():
    """Rovnaké betId/tipy, ale hlavička s konfliktným rozsahom (RT ↔ OT) je iná definícia:
    merge neprenesie dokázanú sémantiku, cenu ani potvrdenie na zmenený trh."""
    from .mapping import merge_catalogue, merge_markets
    raw = json.load(gzip.open(FIX / "prematch-extra.json.gz", "rt", encoding="utf-8"))
    h = next(x for x in raw["fixtures"] if x["event"]["sportEventId"] == "1016360821")
    detail = prematch_fixture(h["event"], deepcopy(h["bets"]), EXTRA_AT, "/hokej")
    base4135 = next(m for m in detail.markets if m.type_id == "4135")
    base324 = next(m for m in detail.markets if m.type_id == "324")
    assert base4135.semantics is not None and base4135.semantics.scope == "regulation"
    assert base324.semantics is not None and base324.semantics.scope == "overtime"

    def reprice(bets):
        for b in bets:
            if str(b["marketId"]) == "4135":
                for row in b["selectionGrid"]:
                    for c in row:
                        if c.get("type") == "selection" and c.get("odds"):
                            c["odds"] = round(c["odds"] + 0.5, 2)
        return bets

    # pozitívna kontrola: nezmenená hlavička sa repricuje a sémantika ostáva
    ok = prematch_fixture(h["event"], reprice(deepcopy(h["bets"])), EXTRA_AT + 100, "/hokej")
    merged = {m.type_id: m for m in merge_catalogue(detail.markets, ok.markets)}
    assert merged["4135"].semantics is not None
    assert merged["4135"].selections[0].price != base4135.selections[0].price, "cena sa preniesla"
    # konflikt: zoznam prinesie ten istý trh s klauzulou 'do rozhodnutia' – RT trh sa neaktualizuje
    bad = deepcopy(h["bets"])
    for b in bad:
        if str(b["marketId"]) == "4135":
            b["header"] = b["header"] + " do rozhodnutia"
    reprice(bad)
    fresh = prematch_fixture(h["event"], bad, EXTRA_AT + 100, "/hokej")
    assert next(m for m in fresh.markets if m.type_id == "4135").semantics is None, \
        "klauzula predĺženia sama osebe neklasifikuje"
    merged2 = {m.type_id: m for m in merge_catalogue(detail.markets, fresh.markets)}
    assert merged2["4135"].semantics == base4135.semantics, "RT sémantika sa nesmie preniesť na OT tvar"
    assert merged2["4135"].name == base4135.name, "hlavička starého trhu ostáva (nový tvar sa neprevezme)"
    assert merged2["4135"].selections[0].price == base4135.selections[0].price, "cena konfliktu sa neprenesie"
    assert merged2["4135"].confirmed_at == base4135.confirmed_at, "potvrdenie sa nepredlžuje"
    # neúplný detail (merge_markets) má rovnakú ochranu
    merged3 = {m.type_id: m for m in merge_markets(detail.markets, fresh.markets)}
    assert merged3["4135"].semantics == base4135.semantics and merged3["4135"].name == base4135.name
    # opačný smer: detail 324 (OT), zoznam bez klauzuly – OT sémantika sa nesmie preniesť na RT tvar
    bad2 = deepcopy(h["bets"])
    for b in bad2:
        if str(b["marketId"]) == "324":
            b["header"] = "Víťaz zápasu"
    fresh2 = prematch_fixture(h["event"], bad2, EXTRA_AT + 100, "/hokej")
    merged4 = {m.type_id: m for m in merge_catalogue(detail.markets, fresh2.markets)}
    assert merged4["324"].name == base324.name and merged4["324"].semantics == base324.semantics
    # Tipy „menej/viac“ a čiara nemenia ID pri zmene tímu v hlavičke.
    swap = [{**b, "header": "NY Islanders - Florida: Florida počet gólov"}
            if str(b["marketId"]) == "621" else b for b in h["bets"]]
    changed = prematch_fixture(h["event"], swap, EXTRA_AT + 100, "/hokej", classify=False)
    home_total, = [m for m in detail.markets if m.type_id == "621"]
    merged_total, = [m for m in merge_catalogue(detail.markets, changed.markets) if m.type_id == "621"]
    assert merged_total == home_total, "zámena tímu nesmie obnoviť potvrdenie pôvodného trhu"
    # legacy futbal: bezhlavičkové trhy zostávajú repricovateľné (žiadna regresia katalógu)
    evs = load()["details"][3]["sportEvents"][0]
    fxs = prematch_fixture(evs, deepcopy(load()["details"][3]["bets"]), AT, "/futbal")
    merged5 = merge_catalogue(fxs.markets, fxs.markets)
    assert len(merged5) == len(fxs.markets)
    assert sum(1 for m in merged5 if m.semantics is not None) == \
        sum(1 for m in fxs.markets if m.semantics is not None)


def test_wave1_unified_ttl_and_freshness_policy():
    """Wave 0 PrematchFreshnessPolicy: legacy (120 s) vs unified_300s (300 s) bez duplicitnej autority."""
    from surebet.ingestion.freshness import PrematchFreshnessPolicy
    legacy_pol = PrematchFreshnessPolicy(mode="legacy")
    unified_pol = PrematchFreshnessPolicy(mode="unified_300s")
    src_leg = CaptureSource(clock=lambda: AT, freshness_policy=legacy_pol)
    src_uni = CaptureSource(clock=lambda: AT, freshness_policy=unified_pol)
    for item in upload_items(AT):
        assert src_leg.accept(item) is None
        assert src_uni.accept(item) is None
    fx_leg = src_leg.collect()[0].fixtures
    fx_uni = src_uni.collect()[0].fixtures
    assert all(fx.max_age == 120.0 for fx in fx_leg)
    assert all(fx.max_age == 300.0 for fx in fx_uni)
    assert all(m.max_age is None or m.max_age == 300.0 for fx in fx_uni for m in fx.markets)
    # O 200 s neskôr: v legacy sú overdue (120 s TTL), v unified_300s ešte platné (300 s kandidátske okno)
    p_leg = src_leg.plan(AT + 200, ())
    p_uni = src_uni.plan(AT + 200, ())
    assert p_leg["overdue"] == len(fx_leg) and p_leg["candidate_ttl_sec"] == 120.0
    assert p_uni["overdue"] == 0 and p_uni["candidate_ttl_sec"] == 300.0
    assert src_uni.status()["freshness_mode"] == "unified_300s"



def test_plan_row_capture_stays_detail_based_and_keys_track_expiry():
    """Zmluva riadku plánu, na ktorej stojí rozhodovanie zberača (`nextPriority`):

    1) `detail_at` (r[5]) je výhradne čas posledného DETAILU – prehľadová obnova cien ho
       nesmie posunúť, inak by zberač nemohol z času riadku poznať, či plán vie o jeho
       poslednom obnovení (dôvera v počet expirujúcich kľúčov r[4]).
    2) r[4] = počet použiteľných kľúčov trhov blížiacich sa expirácii: prehľadovo
       obnovený trh má deadline podľa najnovšieho potvrdenia (cena je použiteľná),
       takže z počtu ubudne práve tých kľúčov, ktoré prehľad naozaj obnovil.
    """
    original = load()["details"][0]
    eid = str(original["sportEvents"][0]["sportEventId"])
    src = CaptureSource(clock=lambda: AT)
    assert src.accept(page(original)) is None
    assert src.accept(_detail(original, AT)) is None
    row = src.plan(AT + PRE_MAX_AGE + 1, [])["detail"][0]
    assert abs(row[5] - AT) < 0.15, "detail_at je čas posledného detailu"
    keys_before = row[4]
    # Prehľad s novšími cenami jediného (btts) trhu: deadline sa posunie, detail_at ostane.
    market_id = next(m.id for m, k, *_ in bridge._rows(src.collect()[0].fixtures[0]) if k == "btts")
    one = {"sportEvents": original["sportEvents"],
           "bets": [b for b in original["bets"] if b["betId"] == market_id]}
    assert len(one["bets"]) == 1
    assert src.accept(page(one, AT + 90)) is None
    row2 = src.plan(AT + PRE_MAX_AGE + 1, [])["detail"][0]
    assert abs(row2[5] - AT) < 0.15, \
        "prehľadová obnova cien nesmie posunúť detail_at – r[5] zostáva čas detailu"
    assert row2[4] == keys_before - 1, "prehľadovo obnovený kľúč už nepatrí medzi expirujúce"
    # Nový detail: detail_at sa posunie na jeho capture (a plán tak vie, že obnova prebehla).
    assert src.accept(_detail(original, AT + 100)) is None
    row3 = src.plan(AT + PRE_MAX_AGE + 1, [])["detail"][0]
    assert abs(row3[5] - (AT + 100)) < 0.15, "detail_at sleduje posledný prijatý detail"

def _sel(tip: str, name: str, odds: float, *, locked: bool = False, enabled: bool = True) -> dict:
    return {"type": "selection", "tip": tip, "name": name, "odds": odds, "locked": locked, "enabled": enabled}


def _limit_capture(kind, offset, limit, *, count=1, price=2.06, locked=False, cells=None, typ=122, line=None,
                   teams=("Axelion", "Quorvantis"), rules=None):
    at = AT + offset
    event = {"sportEventId": "71", "sportId": 1, "matchTemplate": "H2H", "participants": list(teams),
             "tournamentName": "Lunaris", "tournamentId": 81, "betCount": count, "isLive": False,
             "expiration": datetime.fromtimestamp(AT + 7200, timezone.utc).isoformat()}
    if cells is None:
        cells = [_sel("49", "áno", price, locked=locked), _sel("50", "nie", 1.72)]
    bet = {"betId": "91", "marketId": typ, "sportEventId": "71", "bettingState": "RUNNING",
           "header": "Axelion - Quorvantis Obaja dajú gól" if typ == 122 else "Zápas", "selectionGrid": [cells]}
    if rules is not None:
        bet["validationRules"] = rules
    elif limit is not None:
        bet["validationRules"] = {"minMultiple": limit}
    if line is not None:
        bet["betParams"] = [line]
    data = {"sportEvents": [event], "bets": [bet], "markets": [{"marketId": typ}], "boxes": [{"betIds": ["91"]}],
            "hasMoreBets": False}
    if kind == "detail":
        return _detail(data, at)
    assert kind == "list"
    return page(data, at, pid=str(int(at * 1000)), started=at, end="done")


def _check_limit_readers(restricted_at):
    """Rovnaké ceny a ID: zmení sa len minimum. Obe čítačky už majú uložený export aj základ vektorov."""
    from ...ingestion import vectors
    from ...ingestion.store import APPLIED
    from ...inspector.hub import Hub

    def clock():
        return AT + 5

    book = INFO.bookmaker
    src = CaptureSource(clock=clock)
    gateway, scanner = OddsStore(clock), OddsStore(clock, identity_index=True)
    hub = Hub([], {}, clock=clock)
    try:
        stores = (scanner, hub.lane(book).store)
        bases = [({}, {}), ({}, {})]
        cursor = ()
        revisions = [None, None]
        listed = None
        assert src.accept(_limit_capture("list", 0, 1)) is None
        for kind, at, minimum in (("detail", 1, 1), ("list", 2, 1), ("list", restricted_at, 2), ("detail", 4, 1)):
            assert src.accept(_limit_capture(kind, at, minimum)) is None
            batch, = src.collect()
            assert gateway.apply(batch).status == APPLIED
            delta = gateway.changes(book, "prematch", *cursor, market_level=True)
            cursor = (delta.epoch, delta.seq)
            for i, (store, (encode, decode)) in enumerate(zip(stores, bases)):
                head, *rows = map(json.loads, vectors.encode(delta, encode))
                assert store.apply(vectors.decode(head, rows, decode)).status == APPLIED
                view, = store.sources(book, clock())
                assert view.usable and not view.rejects
                fx, = view.fixtures
                m, = fx.markets
                assert (fx.id, m.id, m.semantics.family) == ("71", "91", "btts")
                assert [(s.id, s.role, s.price, selection_stamp(s)) for s in m.selections] == [
                    ("49", "yes", 2.06, AT + at), ("50", "no", 1.72, AT + at)]
                assert m.confirmed_at == AT + at and m.extra["evidence"]
                if kind == "list":
                    assert m.transport == "CDP:list" and m.extra["detail_confirmed_at"] == fx.confirmed_at == AT + 1
                assert market_min_multiple(m) == minimum
                assert view.fixture_revisions[fx.id] != revisions[i]
                revisions[i] = view.fixture_revisions[fx.id]
            assert len(batch.fixtures) == len(delta.fixtures) == 1
            assert not delta.market_confirmed and not delta.selection_confirmed
            if kind == "list" and minimum == 1:
                listed = delta.fixtures[0].markets[0]
            if minimum == 2 and restricted_at == 2:
                # Dataclass rovnosť ignoruje extra. Aj samotná zmena minima musí nahradiť obsah.
                assert m == listed and market_min_multiple(listed) == 1
                assert m.extra == {**listed.extra, "min_multiple": 2}
                assert [s.extra for s in m.selections] == [s.extra for s in listed.selections]
            for events, report in (bridge.export(scanner, book, False, clock()), hub.export(book, False, clock())):
                assert (report.quotes, report.market_rejections["combo_only"]) == ((0, 1) if minimum == 2 else (2, 0))
                assert bool(events) == (minimum == 1)
    finally:
        hub.close()


def test_min_multiple_newer_list_masks_both_readers():
    _check_limit_readers(3)


def test_min_multiple_same_time_list_replaces_content_in_both_readers():
    _check_limit_readers(2)


def test_min_multiple_unchanged_rule_keeps_compact_confirmations():
    for limit in (None, 1, 2):
        src = CaptureSource(clock=lambda: AT + 4)
        assert src.accept(_limit_capture("list", 0, 1)) is None
        assert src.accept(_limit_capture("detail", 1, limit)) is None
        assert src.accept(_limit_capture("list", 2, limit)) is None
        initial, = src.collect()
        assert market_min_multiple(initial.fixtures[0].markets[0]) == (limit or 1)
        for at in (2, 3):
            assert src.accept(_limit_capture("list", at, limit)) is None
            delta, = src.collect()
            assert not delta.fixtures and not delta.confirmed and not delta.removed
            assert delta.market_confirmed == (() if at == 2 else (("71", "91", AT + 3),))
            assert len(delta.selection_confirmed) == (0 if at == 2 else 2)


def _limit_markets(*captures):
    src = CaptureSource(clock=lambda: AT + 10)
    for item in captures:
        assert src.accept(item) is None
    batch, = src.collect()
    fx, = batch.fixtures
    return fx.markets


def test_min_multiple_tie_with_detail_only_tightens_without_repricing():
    seed = _limit_capture("list", 0, 1)
    detail = _limit_capture("detail", 2, 1)
    restricted = _limit_capture("list", 2, 3, price=1.94)
    for captures in ((seed, detail, restricted), (restricted, detail),
                     (seed, detail, _limit_capture("detail", 2, 3, price=1.94))):
        m, = _limit_markets(*captures)
        assert market_min_multiple(m) == 3
        assert m.transport == "CDP:detail" and m.confirmed_at == AT + 2 and m.selections[0].price == 2.06


def test_min_multiple_equal_list_or_partial_never_reprices_or_reopens():
    seed = (_limit_capture("list", 0, 1), _limit_capture("detail", 1, 1))
    for kind in ("list", "detail"):
        for first, second in ((1, 3), (3, 1)):
            m, = _limit_markets(*seed, _limit_capture(kind, 2, first, count=2),
                                _limit_capture(kind, 2, second, count=2, price=1.94))
            assert market_min_multiple(m) == 3 and m.confirmed_at == AT + 2
            assert m.selections[0].price == 2.06 and selection_stamp(m.selections[0]) == AT + 2
        # Bez obmedzenia na AKO musí aj naďalej fungovať pôvodná blokácia výberu.
        locked, = _limit_markets(*seed, _limit_capture(kind, 2, 1, count=2),
                                 _limit_capture(kind, 2, 1, count=2, locked=True))
        assert not locked.selections[0].offered and selection_stamp(locked.selections[0]) is None


def test_min_multiple_tied_detail_preserves_already_proven_prices():
    seed = (_limit_capture("list", 0, 1), _limit_capture("detail", 1, 1))
    for kind in ("list", "detail"):
        for first, second in ((1, 3), (3, 1)):
            m, = _limit_markets(*seed, _limit_capture(kind, 2, first, count=2),
                                _limit_capture("detail", 2, second, price=1.94))
            assert market_min_multiple(m) == 3 and m.confirmed_at == AT + 2
            assert m.selections[0].price == 2.06 and selection_stamp(m.selections[0]) == AT + 2


def test_min_multiple_different_selection_line_or_fixture_never_updates_detail():
    seed = (_limit_capture("list", 0, 1), _limit_capture("detail", 1, 1))
    for cells in ([_sel("99", "áno", 1.94), _sel("50", "nie", 1.88)],
                  [_sel("49", "nie", 1.94), _sel("50", "áno", 1.88)]):
        m, = _limit_markets(*seed, _limit_capture("list", 2, 2, cells=cells))
        assert market_min_multiple(m) == 1 and m.confirmed_at == AT + 1
        assert m.selections[0].price == 2.06 and selection_stamp(m.selections[0]) == AT + 1

    def totals(kind, at, line, limit):
        cells = [_sel("49", f"menej ako {line}", 1.80), _sel("50", f"viac ako {line}", 1.94)]
        return _limit_capture(kind, at, limit, typ=3675, line=line, cells=cells)

    m, = _limit_markets(totals("list", 0, 1.5, 1), totals("detail", 1, 1.5, 2), totals("list", 2, 2.5, 1))
    assert m.semantics.line == 1.5 and market_min_multiple(m) == 2 and m.confirmed_at == AT + 1
    alien = _limit_capture("detail", 3, 1, teams=("Axelion", "Polaris"))
    src = CaptureSource(clock=lambda: AT + 4)
    for capture in (*seed, _limit_capture("list", 2, 2), alien):
        assert src.accept(capture) is None
    fx, = src.collect()[0].fixtures
    assert fx.identity_conflict and market_min_multiple(fx.markets[0]) == 2
    assert fx.markets[0].confirmed_at == AT + 2


def test_min_multiple_requires_newer_explicit_complete_detail_to_relax():
    seed = _limit_capture("list", 0, 1)
    restricted = _limit_capture("detail", 1, 3)
    for update in (_limit_capture("list", 2, 1), _limit_capture("list", 2, None),
                   _limit_capture("detail", 2, 1, count=2),
                   *(_limit_capture("detail", 2, None, rules=v) for v in ({}, [], {"minMultiple": None}, "1")),
                   *(_limit_capture("detail", 2, v) for v in (None, True, 0, -1, 1.0, "1"))):
        m, = _limit_markets(seed, restricted, update)
        assert market_min_multiple(m) == 3
        released, = _limit_markets(seed, restricted, update, _limit_capture("detail", 3, 1))
        assert market_min_multiple(released) == 1 and released.semantics.family == "btts"
    # Ani následný odomknutý zoznam bez pravidiel nesmie odkryť predtým zamaskovaný kurz.
    m, = _limit_markets(seed, _limit_capture("detail", 1, 1), _limit_capture("list", 2, 2, locked=True),
                        _limit_capture("list", 3, None))
    assert m.selections[0].offered and market_min_multiple(m) == 2
    legacy, = _limit_markets(_limit_capture("list", 0, None), _limit_capture("detail", 1, None),
                             _limit_capture("list", 2, None, price=2.08))
    assert market_min_multiple(legacy) == 1 and legacy.selections[0].price == 2.08
    assert legacy.confirmed_at == AT + 2 and legacy.extra["detail_confirmed_at"] == AT + 1


def test_min_multiple_late_list_and_concurrent_detail_keep_capture_order():
    initial = (_limit_capture("list", 0, 1), _limit_capture("detail", 1, 1))
    pending = (*initial, _limit_capture("list", 4, 2, price=2.08), _limit_capture("detail", 3, 1))
    m, = _limit_markets(*pending)
    assert m.extra["detail_confirmed_at"] == AT + 3 and market_min_multiple(m) == 2
    assert m.selections[0].price == 2.08 and selection_stamp(m.selections[0]) == AT + 4
    restored, = _limit_markets(*pending, _limit_capture("detail", 6, 1), _limit_capture("list", 5, 3, price=1.98))
    assert market_min_multiple(restored) == 1 and restored.confirmed_at == AT + 6
    assert restored.selections[0].price == 2.06 and selection_stamp(restored.selections[0]) == AT + 6


def test_min_multiple_partial_grid_blocks_both_parts_without_renewal():
    cells = [_sel("49", "Axelion", 2.0), _sel("88", "remíza", 3.4), _sel("50", "Quorvantis", 3.6),
             _sel("52", "1X", 1.30), _sel("51", "12", 1.28), _sel("53", "X2", 1.75)]
    initial = (_limit_capture("list", 0, 1, cells=cells, typ=361), _limit_capture("detail", 1, 1, cells=cells, typ=361))
    full = _limit_markets(*initial, _limit_capture("list", 3, 2, cells=cells, typ=361))
    assert {m.id for m in full} == {"91", "91/double"}
    assert all(m.confirmed_at == AT + 3 and market_min_multiple(m) == 2 for m in full)
    for kind in ("list", "detail"):
        markets = _limit_markets(*initial, _limit_capture(kind, 3, 2, cells=cells[:1], typ=361, count=2))
        assert {m.id for m in markets} == {"91", "91/double"}
        for m in markets:
            assert market_min_multiple(m) == 2 and m.confirmed_at == AT + 1
            assert all(selection_stamp(s) == AT + 1 for s in m.selections)
    other = _limit_markets(*initial, _limit_capture("list", 3, 2))
    assert all(m.confirmed_at == AT + 1 and market_min_multiple(m) == 1 for m in other)


def test_min_multiple_reused_bet_id_keeps_tip_sets_per_definition():
    # Neúplný detail môže k pôvodnému BTTS pridať dvojtip iného typu s rovnakým betId.
    cells = [_sel("49", "Axelion", 2.0), _sel("88", "remíza", 3.4), _sel("50", "Quorvantis", 3.6),
             _sel("52", "1X", 1.30), _sel("51", "12", 1.28), _sel("53", "X2", 1.75)]
    seed = (_limit_capture("list", 0, 1), _limit_capture("detail", 1, 1),
            _limit_capture("detail", 2, 1, typ=361, cells=cells, count=2))
    for typ, tip, expected in ((122, cells[3], (1, 1)), (361, cells[3], (1, 3)),
                               (122, _sel("49", "áno", 1.94), (3, 1))):
        main, double = _limit_markets(*seed, _limit_capture("list", 3, 3, typ=typ, cells=[tip]))
        assert (main.id, main.type_id, double.id, double.type_id) == ("91", "122", "91/double", "361")
        assert (market_min_multiple(main), market_min_multiple(double)) == expected
        assert main.selections[0].price == 2.06 and selection_stamp(main.selections[0]) == AT + 1
        assert main.confirmed_at == AT + 1 and double.confirmed_at == AT + 2
    restricted = _limit_capture("list", 3, 3, cells=[_sel("49", "áno", 1.94)])
    main, _ = _limit_markets(*seed, restricted, _limit_capture("list", 4, 1, cells=[cells[3]]))
    assert market_min_multiple(main) == 3 and main.confirmed_at == AT + 1


def test_min_multiple_list_rule_outlives_older_detail_and_missing_evidence():
    restricted = _limit_capture("list", 2, 2)
    for following in ((_limit_capture("detail", 3, None),),
                      (_limit_capture("list", 3, None), _limit_capture("detail", 1, 1))):
        m, = _limit_markets(restricted, *following)
        assert market_min_multiple(m) == 2 and m.semantics.family == "btts"
    # Čas pravidla môže byť novší ako čas ceny. Starší detail ešte nemôže odblokovať sólo.
    m, = _limit_markets(_limit_capture("list", 0, 1), _limit_capture("detail", 1, 1),
                        _limit_capture("list", 4, 2, cells=[_sel("49", "áno", 1.94)]),
                        _limit_capture("detail", 3, 1))
    assert market_min_multiple(m) == 2 and m.confirmed_at == AT + 3
    assert m.selections[0].price == 2.06 and selection_stamp(m.selections[0]) == AT + 3


def test_min_multiple_first_partial_detail_cannot_release_list_restriction():
    for limit in (None, 1):
        m, = _limit_markets(_limit_capture("list", 1, 2), _limit_capture("detail", 2, limit, count=2))
        assert m.semantics.family == "btts" and market_min_multiple(m) == 2


def test_min_multiple_concurrent_detail_can_clear_older_rule_without_reverting_newer_price():
    # Zoznam s jednotkou sám neodblokuje sólo, ale ani neobnoví čas starého zákazu.
    pending = (_limit_capture("list", 0, 1), _limit_capture("detail", 1, 1),
               _limit_capture("list", 2, 2), _limit_capture("list", 5, 1, price=2.08))
    blocked, = _limit_markets(*pending)
    assert market_min_multiple(blocked) == 2
    released, = _limit_markets(*pending, _limit_capture("detail", 4, 1))
    assert market_min_multiple(released) == 1 and released.extra["detail_confirmed_at"] == AT + 4
    assert released.selections[0].price == 2.08 and selection_stamp(released.selections[0]) == AT + 5


def _limit_gap(at, *, other=False):
    item = _limit_capture("detail", at, None, count=int(other))
    data = item["data"]
    if other:
        data["bets"][0]["betId"] = "92"
        data["boxes"][0]["betIds"] = ["92"]
    else:
        data.update(bets=[], markets=[], boxes=[])
    return item


def test_min_multiple_gap_preserves_only_rule_on_full_and_partial_return():
    for other in (False, True):
        gap = _limit_gap(2, other=other)
        seed = (_limit_capture("list", 0, 1), _limit_capture("detail", 1, 3), gap)
        assert [(m.id, market_min_multiple(m)) for m in _limit_markets(*seed)] == ([("92", 1)] if other else [])
        for count, limit in ((1, None), (2, 1), (1, True), (1, "1")):
            back = _limit_capture("detail", 4, limit, count=count, price=1.94)
            m = next(m for m in _limit_markets(*seed, back) if m.id == "91")
            assert market_min_multiple(m) == 3 and m.extra["min_multiple_at"] == AT + 1
            assert m.confirmed_at == AT + 4 and m.selections[0].price == 1.94
            assert all(selection_stamp(s) == AT + 4 for s in m.selections)
            released, = _limit_markets(*seed, back, _limit_capture("detail", 5, 1))
            assert market_min_multiple(released) == 1


def test_min_multiple_gap_refuses_unproven_release():
    seed = (_limit_capture("list", 0, 2), _limit_gap(1))
    missing_start = _limit_capture("detail", 2, 1)
    missing_start["data"]["sportEvents"][0].pop("expiration")
    duplicate = _limit_capture("detail", 2, 1, count=2)
    duplicate["data"]["bets"].append(_limit_capture("detail", 2, 3)["data"]["bets"][0])
    for attempt in (missing_start, duplicate, _limit_capture("detail", 2, 1, teams=()),
                    _limit_capture("detail", 2, 1, cells=[_sel("49", "áno", 1.94)]),
                    _limit_capture("detail", 2, 1, cells=[_sel("99", "áno", 1.94), _sel("50", "nie", 1.72)]),
                    _limit_capture("list", 2, 1), _limit_capture("detail", 1, 1)):
        m, = _limit_markets(*seed, attempt, _limit_capture("detail", 3, None))
        assert market_min_multiple(m) == 2 and m.confirmed_at == AT + 3


def test_min_multiple_gap_keeps_new_barriers_and_capture_order():
    seed = (_limit_capture("list", 0, 1), _limit_capture("detail", 1, 1))
    for kind in ("detail", "list"):
        tied = _limit_capture(kind, 2, 3)
        gap = _limit_gap(2)
        for pair in ((tied, gap), (gap, tied)):
            m, = _limit_markets(*seed, *pair, _limit_capture("detail", 3, None))
            assert market_min_multiple(m) == 3
    absent = (*seed, _limit_capture("list", 2, 3), _limit_gap(3))
    latest = _limit_capture("list", 5, 2)
    for at in (4, 5):
        # Úplná jednotka ruší 3 z t2. Zákaz 2 z t5 je novší alebo súčasný.
        release = _limit_capture("detail", at, 1)
        for pair in ((latest, release), (release, latest)):
            m, = _limit_markets(*absent, *pair)
            assert market_min_multiple(m) == 2 and m.extra.get("min_multiple_at", m.confirmed_at) == AT + 5
    m, = _limit_markets(*absent, latest, _limit_capture("detail", 4, None))
    assert market_min_multiple(m) == 3 and m.extra.get("min_multiple_at", m.confirmed_at) == AT + 5
    m, = _limit_markets(*absent, latest, _limit_capture("detail", 6, 1))
    assert market_min_multiple(m) == 1
    # Obe správy sú pre 92. Čiastočná jednotka na 92 neruší jeho vlastný zákaz.
    newer = _limit_capture("detail", 6, 1, count=2)
    late = _limit_capture("list", 5, 3)
    for item in (newer, late):
        item["data"]["bets"][0]["betId"] = "92"
        item["data"]["boxes"][0]["betIds"] = ["92"]
    gap = (*seed, _limit_capture("detail", 2, 2), _limit_gap(3, other=True))
    for pair in ((newer, late), (late, newer)):
        m, = _limit_markets(*gap, *pair)
        assert m.id == "92" and m.confirmed_at == AT + 6 and market_min_multiple(m) == 3
    # Skutočne iné ID: oneskorený zákaz 91 sa neprenesie na 92.
    m, = _limit_markets(*gap, newer, _limit_capture("detail", 2, 3))
    assert m.id == "92" and m.confirmed_at == AT + 6 and market_min_multiple(m) == 1


def test_min_multiple_gap_split_and_reused_id_release_independently():
    cells = [_sel("49", "Axelion", 2.0), _sel("88", "remíza", 3.4), _sel("50", "Quorvantis", 3.6),
             _sel("52", "1X", 1.30), _sel("51", "12", 1.28), _sel("53", "X2", 1.75)]
    seed = (_limit_capture("list", 0, 1), _limit_capture("detail", 1, 2, typ=361, cells=cells),
            _limit_gap(2), _limit_capture("detail", 3, 1), _limit_gap(4))
    short = _limit_capture("detail", 5, 1, typ=361, cells=cells[:3])
    back = _limit_capture("detail", 6, None, typ=361, cells=cells[::-1])
    markets = _limit_markets(*seed, short, back)
    assert [(m.id, market_min_multiple(m)) for m in markets] == [("91", 2), ("91/double", 2)]
    released = _limit_markets(*seed, short, back, _limit_capture("detail", 7, 1, typ=361, cells=cells))
    assert [market_min_multiple(m) for m in released] == [1, 1]


def test_min_multiple_gap_overflow_suspends_only_retained_fixture():
    many = _limit_capture("detail", 1, 2, count=65)
    data = many["data"]
    ids = [str(n) for n in range(91, 156)]
    data["bets"] = [dict(data["bets"][0], betId=bid) for bid in ids]
    data["boxes"][0]["betIds"] = ids
    src = CaptureSource(clock=lambda: AT + 10)
    for item in (_limit_capture("list", 0, 1), many, _limit_gap(2), _limit_capture("detail", 3, None)):
        assert src.accept(item) is None
    fx, = src.collect()[0].fixtures
    assert fx.status == "suspended" and fx.markets[0].id == "91"
    moved = _limit_capture("detail", 4, None)
    moved["data"]["sportEvents"][0]["expiration"] = datetime.fromtimestamp(AT + 10800, timezone.utc).isoformat()
    assert src.accept(moved) is None
    fx, = src.collect()[0].fixtures
    assert fx.status == "open" and market_min_multiple(fx.markets[0]) == 1


def _order_capture(kind, at, minimum, **kw):
    return _limit_capture("list" if kind == "list" else "detail", at, minimum,
                          count=2 if kind == "partial" else 1, **kw)


def test_min_multiple_order_price_and_rule_have_separate_clocks():
    seed = (_limit_capture("list", 0, 1), _limit_capture("detail", 1, 1))
    kinds = ("list", "partial", "full")
    failures = []
    for older in kinds:
        ban = _order_capture(older, 3, 2, price=1.94)
        for newer in kinds:
            for minimum in (None, 0, 1):
                price = _order_capture(newer, 4, minimum, price=2.18)
                expected = 1 if newer == "full" and minimum == 1 else 2
                for pair in ((ban, price), (price, ban)):
                    m, = _limit_markets(*seed, *pair)
                    assert m.semantics.family == "btts" and m.confirmed_at == m.observed_at == AT + 4
                    assert [(s.price, selection_stamp(s)) for s in m.selections] == [(2.18, AT + 4), (1.72, AT + 4)]
                    if market_min_multiple(m) != expected or (expected == 2 and m.extra.get("min_multiple_at") != AT + 3):
                        failures.append((older, newer, minimum, pair[0] is price, market_min_multiple(m)))
    assert not failures, failures


def test_min_multiple_order_ties_keep_first_price_and_block_solo():
    seed = (_limit_capture("list", 0, 1), _limit_capture("detail", 1, 1))
    for a in ("list", "partial", "full"):
        for b in ("list", "partial", "full"):
            for first, second in ((1, 2), (2, 1)):
                m, = _limit_markets(*seed, _order_capture(a, 3, first, price=2.11),
                                    _order_capture(b, 3, second, price=1.94))
                assert market_min_multiple(m) == 2 and m.confirmed_at == AT + 3
                assert m.selections[0].price == 2.11 and selection_stamp(m.selections[0]) == AT + 3


def test_min_multiple_order_late_rule_only_delta_and_locked_selection():
    for older, newer in (("list", "list"), ("partial", "list"), ("full", "partial"), ("list", "full")):
        src = CaptureSource(clock=lambda: AT + 6)
        for item in (_limit_capture("list", 0, 1), _limit_capture("detail", 1, 1),
                     _order_capture(newer, 4, None, locked=True, price=2.18)):
            assert src.accept(item) is None
        initial, = src.collect()
        old, = initial.fixtures[0].markets
        ban = _order_capture(older, 3, 2, price=1.94)
        assert src.accept(ban) is None
        delta, = src.collect()
        assert len(delta.fixtures) == 1 and not (delta.market_confirmed or delta.selection_confirmed or delta.confirmed)
        m, = delta.fixtures[0].markets
        assert market_min_multiple(old) == 1 and m.extra == {**old.extra, "min_multiple": 2, "min_multiple_at": AT + 3}
        assert m == old and [s.extra for s in m.selections] == [s.extra for s in old.selections]
        assert m.selections[0].price == 2.18 and not m.selections[0].offered and selection_stamp(m.selections[0]) is None
        assert src.accept(ban) is None
        again, = src.collect()
        assert not (again.fixtures or again.market_confirmed or again.selection_confirmed or again.confirmed)


def test_min_multiple_order_gaps_keep_rules_and_release_proof_without_prices():
    seed = (_limit_capture("list", 0, 1), _limit_capture("detail", 1, 1))
    for kind in ("list", "partial", "full"):
        ban = _order_capture(kind, 3, 2)
        for other in (False, True):
            gap = _limit_gap(4, other=other)
            for pair in ((gap, ban), (ban, gap)):
                markets = _limit_markets(*seed, *pair)
                assert [(m.id, market_min_multiple(m)) for m in markets] == ([("92", 1)] if other else [])
                m, = _limit_markets(*seed, *pair, _limit_capture("detail", 5, 0, price=2.19))
                assert market_min_multiple(m) == 2 and m.extra["min_multiple_at"] == AT + 3
                assert m.selections[0].price == 2.19 and selection_stamp(m.selections[0]) == AT + 5
            release = _limit_capture("detail", 3.5, 1)
            for sequence in ((ban, release, gap), (release, gap, ban), (gap, ban, release)):
                m, = _limit_markets(*seed, *sequence, _limit_capture("detail", 5, None))
                assert market_min_multiple(m) == 1 and m.confirmed_at == AT + 5


def test_min_multiple_order_before_first_detail_and_unknown_zero():
    # C1 pozná iba `min_multiple`. Nula sa neexportuje, výstup je zhodný s chýbajúcim pravidlom.
    ban = _limit_capture("list", 3, 2, price=1.94)
    newer = _limit_capture("list", 4, 0, price=2.19)
    assert newer["data"]["bets"][0]["validationRules"] == {"minMultiple": 0}
    detail = _limit_capture("detail", 1, 1)
    unknown, = _limit_markets(ban, _limit_capture("list", 4, None, price=2.19), detail)
    for pair in ((ban, newer), (newer, ban)):
        m, = _limit_markets(*pair, detail)
        assert m.confirmed_at == AT + 4 and m.selections[0].price == 2.19
        assert market_min_multiple(m) == 2 and m.extra["min_multiple_at"] == AT + 3
        assert "native_min_multiple" not in m.extra and m.extra == unknown.extra
    for kind in ("list", "partial", "full"):
        seed = (_limit_capture("list", 0, 1), detail)
        m, = _limit_markets(*seed, _order_capture(kind, 4, 0))
        unknown, = _limit_markets(*seed, _order_capture(kind, 4, None))
        assert not {"min_multiple", "min_multiple_at", "native_min_multiple"} & m.extra.keys()
        assert m.extra == unknown.extra


def test_min_multiple_order_release_cuts_only_earlier_restrictions():
    from itertools import permutations
    seed = (_limit_capture("list", 0, 1), _limit_capture("detail", 1, 1))
    newer = _limit_capture("detail", 6, 0, count=2, price=2.19)
    evidence = (_limit_capture("list", 2, 3), _limit_capture("detail", 3, 1),
                _limit_capture("detail", 4, 2, count=2), newer)
    for order in permutations(evidence):
        m, = _limit_markets(*seed, *order)
        assert market_min_multiple(m) == 2 and m.extra.get("min_multiple_at") == AT + 4
        assert m.confirmed_at == AT + 6 and m.selections[0].price == 2.19
        m, = _limit_markets(*seed, *order, _limit_capture("detail", 5, 1))
        assert market_min_multiple(m) == 1 and m.confirmed_at == AT + 6
        assert m.selections[0].price == 2.19 and selection_stamp(m.selections[0]) == AT + 6


def test_min_multiple_order_different_picks_and_ids_are_independent():
    seed = (_limit_capture("list", 0, 1), _limit_capture("detail", 1, 1), _limit_capture("detail", 4, None))
    for kind in ("list", "partial", "full"):
        other = _order_capture(kind, 3, 2)
        other["data"]["bets"][0]["betId"] = "92"
        other["data"]["boxes"][0]["betIds"] = ["92"]
        for capture in (other, _order_capture(kind, 3, 2, typ=92),
                        _order_capture(kind, 3, 2, cells=[_sel("49", "nie", 2.0), _sel("50", "áno", 1.99)])):
            m, = _limit_markets(*seed, capture)
            assert m.id == "91" and m.confirmed_at == AT + 4 and market_min_multiple(m) == 1
    same = (_limit_capture("detail", 4, None, typ=92), _limit_capture("list", 3, 2, typ=92))
    m, = _limit_markets(*seed[:2], *same)
    assert m.type_id == "92" and m.semantics is None and m.note and market_min_multiple(m) == 2


def test_min_multiple_order_late_detail_does_not_replace_newer_grid():
    seed = (_limit_capture("list", 0, 1), _limit_capture("detail", 1, 1),
            _limit_capture("list", 4, None, price=2.18))
    for tip, expected in (("49", 2), ("99", 1)):
        late = _limit_capture("detail", 3, 2, cells=[_sel(tip, "áno", 1.94)])
        m, = _limit_markets(*seed, late)
        assert m.confirmed_at == m.observed_at == AT + 4 and market_min_multiple(m) == expected
        assert [(s.id, s.price, selection_stamp(s)) for s in m.selections] == [
            ("49", 2.18, AT + 4), ("50", 1.72, AT + 4)]


def test_min_multiple_order_release_and_unknown_at_same_time():
    seed = (_limit_capture("list", 0, 1), _limit_capture("detail", 1, 2))
    one = _limit_capture("detail", 3, 1)
    zero = _limit_capture("detail", 3, 0)
    for pair in ((one, zero), (zero, one)):
        m, = _limit_markets(*seed, *pair)
        assert market_min_multiple(m) == 1 and m.confirmed_at == AT + 3
    # Dva úplné súpisy toho istého času sa nezhodujú ani na prítomnosti trhu.
    gap = _limit_gap(3)
    for pair in ((one, gap), (gap, one)):
        m, = _limit_markets(*seed, *pair, _limit_capture("detail", 4, None))
        assert market_min_multiple(m) == 2 and m.confirmed_at == AT + 4


def _roster_steps():
    """Každá správa prejde ako samostatná dávka vrátane zmien samotného minima."""
    from ...ingestion.store import APPLIED

    def clock():
        return AT + 6

    src, store = CaptureSource(clock=clock), OddsStore(clock)

    def step(item):
        assert src.accept(item) is None
        batch, = src.collect()
        assert store.apply(batch).status == APPLIED
        view, = store.sources(INFO.bookmaker, clock())
        assert view.usable and not view.rejects
        fx, = view.fixtures
        events, report = bridge.export(store, INFO.bookmaker, False, clock())
        return fx.markets, events, report

    step(_limit_capture("list", 0, 1))
    _, (ev,), _ = step(_limit_capture("detail", 1, 1))
    rival = testkit.rival(ev, "OtherBook", {"btts": {"no": 2.08}}, updated=clock())

    def result(state, at, price):
        (m,), events, report = state
        assert m.id == "91" and m.confirmed_at == m.observed_at == AT + at
        assert [(s.id, s.role, s.price, selection_stamp(s)) for s in m.selections] == [
            ("49", "yes", price, AT + at), ("50", "no", 1.72, AT + at)]
        found = find_surebets(merge_sources([events, [rival]]), min_profit=0.5, now=clock())
        return (market_min_multiple(m), m.extra.get("min_multiple_at"), report.quotes,
                report.market_rejections["combo_only"], [sb.market for sb in found])

    return step, result


def test_min_multiple_zero_never_releases_a_ban_in_export():
    for kind in ("list", "partial", "full"):
        step, result = _roster_steps()
        step(_limit_capture("detail", 2, 3))
        state = step(_order_capture(kind, 4, 0, price=2.10))
        assert "native_min_multiple" not in state[0][0].extra
        assert result(state, 4, 2.10) == (3, AT + 2, 0, 1, [])
        assert result(step(_limit_capture("detail", 5, 1, price=2.12)), 5, 2.12) == (1, None, 2, 0, ["btts"])


def test_min_multiple_roster_conflict_survives_partial_return():
    from itertools import permutations

    messages = {"F": _limit_capture("detail", 3, 1), "G": _limit_gap(3),
                "P": _order_capture("partial", 4, 0, price=2.10)}
    blocked = (3, AT + 2, 0, 1, [])
    failures = []
    for order in permutations(messages):
        step, result = _roster_steps()
        step(_limit_capture("detail", 2, 3))
        for key in order:
            state = step(messages[key])
        partial = result(state, 4, 2.10)
        back = result(step(_limit_capture("detail", 5, None, price=2.13)), 5, 2.13)
        if partial != blocked or back != blocked:
            failures.append(("".join(order), partial, back))
        assert result(step(_limit_capture("detail", 6, 1, price=2.12)), 6, 2.12) == (1, None, 2, 0, ["btts"])
    assert not failures, failures


def test_min_multiple_roster_release_survives_shorter_list():
    half = _limit_capture("list", 5, 0, cells=[_sel("49", "áno", 1.93)])
    full = _limit_capture("detail", 4, 1, price=2.07)
    failures = []
    for first, second in ((half, full), (full, half)):
        for minimum in (None, 0, 1):
            step, result = _roster_steps()
            step(_limit_capture("detail", 2, 3))
            assert not step(_limit_gap(3))[0]
            step(first)
            state = step(second)
            if first is half:
                m, = state[0]
                assert m.confirmed_at == m.observed_at == AT + 5 and m.semantics is None
                assert [(s.id, s.price, selection_stamp(s)) for s in m.selections] == [("49", 1.93, AT + 5)]
                assert not state[1] and state[2].quotes == 0
            else:
                assert result(state, 4, 2.07) == (1, None, 2, 0, ["btts"])
            back = result(step(_limit_capture("detail", 6, minimum, price=2.10)), 6, 2.10)
            if back != (1, None, 2, 0, ["btts"]):
                failures.append((first is half, minimum, back))
    assert not failures, failures


def test_min_multiple_roster_ties_before_or_after_newer_detail():
    from itertools import permutations

    # Aj zákaz môže prísť posledný. Nula pri rovnakej mriežke jednotke neprotirečí.
    ban = _limit_capture("detail", 2, 3)
    release = _limit_capture("detail", 3, 1)
    back = _limit_capture("detail", 5, None, price=2.13)
    short = _limit_capture("detail", 3, 0, cells=[_sel("49", "áno", 1.93)])
    failures = []
    for other, expected in ((_limit_gap(3), 3), (short, 3), (_limit_capture("detail", 3, 0), 1)):
        for order in permutations((ban, release, other, back)):
            m, = _limit_markets(_limit_capture("list", 0, None), *order)
            assert m.confirmed_at == AT + 5 and m.selections[0].price == 2.13
            if market_min_multiple(m) != expected:
                failures.append((expected, tuple(order.index(row) for row in (ban, release, other, back))))
    assert not failures, failures


def test_min_multiple_roster_repeated_prices_do_not_decide_a_release():
    seed = (_limit_capture("list", 0, None), _limit_capture("detail", 2, 3))
    one, gap = _limit_capture("detail", 3, 1), _limit_gap(3)
    prices = tuple(_limit_capture("detail", t, 0, price=2.10 + t / 100) for t in range(4, 11))
    failures = []
    for pair, expected in (((one,), 1), ((one, gap), 3), ((gap, one), 3)):
        for i in range(len(pair) + 1):
            m, = _limit_markets(*seed, *pair[:i], *prices, *pair[i:])
            assert m.confirmed_at == selection_stamp(m.selections[0]) == AT + 10
            assert m.selections[0].price == 2.20
            if market_min_multiple(m) != expected:
                failures.append((expected, i, market_min_multiple(m)))
    assert not failures, failures


def _retained_steps():
    from ...ingestion.store import APPLIED

    now = AT
    src = CaptureSource(clock=lambda: now)
    store = OddsStore(clock=lambda: now)

    def step(item):
        nonlocal now
        now = max(now, item["captured_at"])
        assert src.accept(item) is None
        batch, = src.collect()
        assert store.apply(batch).status == APPLIED
        view, = store.sources(INFO.bookmaker, now)
        assert view.usable and not view.rejects
        fx, = view.fixtures
        events, report = bridge.export(store, INFO.bookmaker, False, now)
        assert bool(events) == bool(report.quotes)
        return fx, report.quotes

    step(_limit_capture("list", 0, None))
    return step


def _rescheduled(kind, at, minimum, *, start=14400, **kw):
    item = _order_capture(kind, at, minimum, **kw)
    event, = item["data"]["sportEvents"]
    event["expiration"] = datetime.fromtimestamp(AT + start, timezone.utc).isoformat()
    return item


def test_min_multiple_delayed_release_keeps_locks():
    failures = []
    for kind in ("list", "partial"):
        release = _order_capture("full", 3, 1)
        for late in (False, True):
            for locked_first in (False, True):
                step, result = _roster_steps()
                step(_order_capture("full", 2, 3))
                if not late:
                    step(release)
                step(_order_capture(kind, 4, 0, price=2.10, locked=locked_first))
                state = step(_order_capture(kind, 4, 0, price=2.10, locked=not locked_first))
                if late:
                    state = step(release)
                (m,), events, report = state
                assert m.confirmed_at == AT + 4 and "min_multiple" not in m.extra
                assert m.selections[1].offered and selection_stamp(m.selections[1]) == AT + 4
                rival = testkit.rival(events[0], "OtherBook", {"btts": {"no": 2.08}}, updated=AT + 6)
                arbs = find_surebets(merge_sources([events, [rival]]), min_profit=0.5, now=AT + 6)
                if m.selections[0].offered or selection_stamp(m.selections[0]) or report.quotes != 1 or arbs:
                    failures.append((kind, late, locked_first, report.quotes, len(arbs)))
                assert result(step(_order_capture(kind, 5, 0)), 5, 2.06) == (1, None, 2, 0, ["btts"])
    assert not failures, failures


def test_min_multiple_delayed_release_preserves_explicit_one_only():
    failures = []
    for kind in ("list", "partial"):
        release = _order_capture("full", 3, 1)
        for late in (False, True):
            for native in (1, 0, None):
                step = _retained_steps()
                step(_order_capture("full", 1, 3))
                price = _order_capture(kind, 4, native, price=2.10)
                for item in ((price, release) if late else (release, price)):
                    fx, quotes = step(item)
                market, = fx.markets
                assert market.confirmed_at == AT + 4 and market.selections[0].price == 2.10 and quotes == 2
                assert not {"native_min_multiple", "min_multiple_at"} & market.extra.keys()
                if market.extra.get("min_multiple") != (1 if native == 1 else None):
                    failures.append((kind, late, native))
    assert not failures, failures


def test_min_multiple_reschedule_without_shared_identifier_waits_for_matching_start():
    failures = []
    for kind in ("list", "partial", "full"):
        ban = _rescheduled(kind, 2, 4, price=1.88)
        del ban["data"]["sportEvents"][0]["tournamentId"]
        for start in (10800, 14400):
            confirmed = _rescheduled("full", 3, 0, start=start, price=2.10)
            for order in ((ban, confirmed), (confirmed, ban)):
                step = _retained_steps()
                step(_order_capture("full", 1, 3))
                fx, quotes = step(order[0])
                if order[0] is ban:
                    assert fx.identity_conflict and not quotes and fx.start == AT + 7200
                    assert fx.markets[0].confirmed_at == AT + 1 and market_min_multiple(fx.markets[0]) == 3
                fx, quotes = step(order[1])
                assert fx.start == AT + start and not fx.identity_conflict
                m, = fx.markets
                assert m.confirmed_at == selection_stamp(m.selections[0]) == AT + 3
                assert m.selections[0].price == 2.10
                expected = (4, AT + 2, 0) if start == 14400 else (None, None, 2)
                if (m.extra.get("min_multiple"), m.extra.get("min_multiple_at"), quotes) != expected:
                    failures.append((kind, start, order[0] is ban, quotes))
                assert step(_rescheduled("full", 5, 1, start=start))[1] == 2
    assert not failures, failures


def test_min_multiple_pending_reference_must_not_cross_fixtures():
    for kind in ("partial", "full"):
        ban = _rescheduled(kind, 2, 4)
        event, = ban["data"]["sportEvents"]
        del event["tournamentId"]
        event["statisticsId"] = "51"
        for ref, expected in (("51", 0), ("52", 2)):
            step = _retained_steps()
            step(_order_capture("full", 1, 1))
            step(ban)
            confirmed = _rescheduled("full", 3, 0)
            confirmed["data"]["sportEvents"][0]["statisticsId"] = ref
            fx, quotes = step(confirmed)
            assert fx.start == AT + 14400 and not fx.identity_conflict
            assert quotes == expected, (kind, ref, quotes)


def _pending_fixture(kind, at, minimum, *, start=14400, **identity):
    item = _rescheduled(kind, at, minimum, start=start)
    event, = item["data"]["sportEvents"]
    del event["tournamentId"]
    event.update(identity)
    return prematch_fixture(event, item["data"]["bets"], item["captured_at"], "/futbal",
                            complete=kind == "full", classify=True, transport="CDP:detail")


def test_min_multiple_pending_identity_checked_on_later_call():
    # Priamo bez CaptureSource: stará hlavička pozná len jeden zo spoločných identifikátorov.
    for shared, field, pending, other in (
        ({"tournamentId": 81}, "statisticsId", "51", "52"),
        ({"statisticsId": "51"}, "tournamentId", 81, 82),
    ):
        old = _pending_fixture("full", 1, None, start=7200, **shared)
        ban = _pending_fixture("partial", 2, 4, **(shared | {field: pending}))
        for value, expected in ((pending, (4, AT + 2)), (other, (None, None))):
            held, current = retain_limits(None, old, ban)
            assert market_min_multiple(held.project(current).markets[0]) == 1
            confirmed = _pending_fixture("full", 3, None, **(shared | {field: value}))
            held, current = retain_limits(held, confirmed, confirmed, proof=True)
            market, = held.project(current).markets
            assert market.confirmed_at == AT + 3
            actual = market.extra.get("min_multiple"), market.extra.get("min_multiple_at")
            assert actual == expected, (field, value, actual)


def test_min_multiple_oversized_pending_identity_suspends_only_new_start():
    old = _pending_fixture("full", 1, None, start=7200)
    for field in ("statisticsId", "tournamentId"):
        for size in (256, 257):
            ban = _pending_fixture("partial", 2, 4, **{field: "7" * size})
            held, _ = retain_limits(None, old, ban)
            assert not held.suspended(old.start)
            assert held.suspended(ban.start) == (size == 257), (field, size)


def test_min_multiple_retained_new_start_before_and_after_confirmation():
    from itertools import permutations

    failures = []
    for kind in ("partial", "list"):
        ban = _rescheduled(kind, 12, 4, price=1.88)
        page = _rescheduled("list", 16, 0, price=2.02)
        full = _rescheduled("full", 18, 0, price=2.12)
        for order in permutations((ban, page, full)):
            step = _retained_steps()
            step(_order_capture("full", 6, 0, price=2.03))
            for item in order:
                fx, quotes = step(item)
            assert fx.start == AT + 14400 and not fx.identity_conflict
            m, = fx.markets
            assert m.confirmed_at == m.observed_at == AT + 18
            assert [(s.price, selection_stamp(s)) for s in m.selections] == [(2.12, AT + 18), (1.72, AT + 18)]
            if (market_min_multiple(m), m.extra.get("min_multiple_at"), quotes) != (4, AT + 12, 0):
                failures.append((kind, [x["captured_at"] - AT for x in order]))
            fx, quotes = step(_rescheduled("full", 23, 1, price=2.07))
            assert market_min_multiple(fx.markets[0]) == 1 and quotes == 2
            fx, quotes = step(ban)
            assert quotes == 2 and fx.markets[0].confirmed_at == AT + 23
    assert not failures, failures


def test_min_multiple_retained_pending_start_isolated_from_old_prices_and_other_grids():
    for kind in ("partial", "list"):
        for kw in ({"start": 10800}, {"typ": 92}, {"cells": [_sel("99", "áno", 1.88)]}):
            step = _retained_steps()
            step(_order_capture("full", 6, 5, price=2.03))
            pending, _ = step(_rescheduled(kind, 12, 4, price=1.88, **kw))
            old, = pending.markets
            assert pending.identity_conflict and pending.start == AT + 7200
            assert old.confirmed_at == selection_stamp(old.selections[0]) == AT + 6
            assert old.selections[0].price == 2.03 and market_min_multiple(old) == 5
            fx, quotes = step(_rescheduled("full", 18, None, price=2.12))
            assert not fx.identity_conflict and fx.start == AT + 14400 and quotes == 2
            fx, quotes = step(_order_capture(kind, 9, 7, price=1.84))
            assert quotes == 2 and market_min_multiple(fx.markets[0]) == 1

    step = _retained_steps()
    step(_order_capture("full", 6, 0))
    step(_rescheduled("partial", 12, 4))
    fx, _ = step(_rescheduled("full", 10, 1))
    assert fx.identity_conflict and fx.confirmed_at == fx.markets[0].confirmed_at == AT + 6
    fx, quotes = step(_rescheduled("full", 18, 0))
    assert not fx.identity_conflict and market_min_multiple(fx.markets[0]) == 4 and not quotes


def test_min_multiple_retained_missing_start_does_not_forget_a_ban():
    ban = _order_capture("full", 4, 3)
    del ban["data"]["sportEvents"][0]["expiration"]
    # Aj keď štart ešte doložil iba zoznam, zákaz nesmie prejsť na iný termín.
    step = _retained_steps()
    step(ban)
    assert step(_rescheduled("full", 8, 0))[1] == 2
    assert step(_order_capture("full", 10, 0))[1] == 0

    step = _retained_steps()
    step(_order_capture("full", 2, 0))
    step(ban)
    fx, quotes = step(_order_capture("full", 6, 0))
    assert market_min_multiple(fx.markets[0]) == 3 and not quotes
    assert step(_rescheduled("full", 8, 0))[1] == 2
    assert step(_order_capture("full", 10, None))[1] == 0
    assert step(_order_capture("full", 12, 1))[1] == 2


def _many_limits(at, limit, count, *, other_type=False):
    item = _limit_capture("detail", at, limit, count=count)
    data = item["data"]
    for i in range(1, count):
        bid = str(100 + (at if other_type else i))
        data["bets"].append(dict(data["bets"][0], betId=bid, marketId=98761 if other_type else 122))
        data["boxes"][0]["betIds"].append(bid)
    return item


def test_min_multiple_retained_capacity_loss_stays_with_affected_start():
    # Pri presune sa všetky pôvodné mriežky stávajú históriou aj vtedy, keď už
    # nový termín sám prekročil limit počtu tipov.
    wide = _rescheduled("full", 4, 3, cells=[_sel(str(i), str(i), 2.0) for i in range(33)])
    src = CaptureSource(clock=lambda: AT + 6)
    for item in (_limit_capture("list", 0, None), _many_limits(2, 3, 65), wide):
        assert src.accept(item) is None
    fx, = src.collect()[0].fixtures
    assert fx.status == "suspended" and not fx.identity_conflict
    limits = src._details["71"].limits
    assert limits.rules is None or sum(max(1, len(r.bans)) for r in limits.rules.values()) <= 64

    step = _retained_steps()
    step(_many_limits(2, 3, 65))
    fx, quotes = step(_limit_gap(4))
    assert fx.status == "suspended" and not quotes and not fx.identity_conflict
    # Ani po strate histórie pre prvý termín nemožno zahodiť zákaz na ďalšom.
    step(_rescheduled("partial", 6, 4))
    fx, quotes = step(_rescheduled("full", 8, 0))
    assert fx.status == "open" and not quotes and market_min_multiple(fx.markets[0]) == 4
    assert step(_rescheduled("full", 10, 1))[1] == 2
    fx, quotes = step(_order_capture("full", 12, 0))
    assert fx.status == "suspended" and not quotes and not fx.identity_conflict
    assert step(_rescheduled("full", 14, 0))[1] == 2


def test_min_multiple_retained_dispute_across_both_roster_caps():
    ban = _order_capture("full", 2, 3)
    proof, gap = _order_capture("full", 7, 1), _limit_gap(7)
    failures = []
    for count, width in ((4, 2), (64, 1)):
        for early, late in (((ban, proof), (gap,)), ((ban, gap), (proof,)),
                            ((ban, proof, gap), (proof,)), ((proof, gap), (proof, ban))):
            step = _retained_steps()
            for item in early:
                step(item)
            for t in range(8, 8 + count):
                fx, quotes = step(_many_limits(t, 0, width, other_type=True))
            if early == (ban, proof):
                assert quotes == 2  # Samotné vytlačenie platnej jednotky zákaz neobnoví.
            for item in late:
                fx, quotes = step(item)
            m = next(m for m in fx.markets if m.id == "91")
            assert m.confirmed_at == AT + t and all(selection_stamp(s) == AT + t for s in m.selections)
            if (market_min_multiple(m), m.extra.get("min_multiple_at"), quotes) != (3, AT + 2, 0):
                failures.append((count, len(early), late[0] is gap))
            assert step(proof)[1] == quotes
            assert step(_order_capture("full", t + 1, 1, price=2.12))[1] == 2
            assert step(gap)[1] == 2
    assert not failures, failures


def test_min_multiple_retained_hidden_bans_drop_only_dominated_evidence():
    for count in (32, 33):
        step = _retained_steps()
        for at, minimum in ((5, 2), (11, 3), (17, 1), (23, 0)):
            step(_many_limits(at, minimum, count))
        absent, quotes = step(_limit_gap(29))
        assert not absent.markets and not quotes and absent.status == "open"
        fx, quotes = step(_order_capture("full", 35, 1, price=2.09))
        assert fx.status == "open" and quotes == 2
        assert step(_limit_gap(35))[1] == 2  # Ešte platí nezávislá jednotka zo 17.
        fx, quotes = step(_limit_gap(17))
        assert quotes == 0 and market_min_multiple(fx.markets[0]) == 3
        assert fx.markets[0].extra["min_multiple_at"] == AT + 11
    # Silnejší, ale starší zákaz sa musí zachovať až do doloženej jednotky medzi nimi.
    step = _retained_steps()
    step(_order_capture("full", 5, 3))
    fx, quotes = step(_order_capture("full", 11, 2))
    assert not quotes and market_min_multiple(fx.markets[0]) == 3
    fx, quotes = step(_order_capture("full", 8, 1))
    assert not quotes and market_min_multiple(fx.markets[0]) == 2


def test_min_multiple_order_partial_double_keeps_unclassified_tips():
    with gzip.open(FIX / "prematch-extra.json.gz", "rt", encoding="utf-8") as f:
        raw = next(x for x in json.load(f)["fixtures"] if x["event"]["sportEventId"] == "1016350972")
    bet = next(b for b in raw["bets"] if str(b["marketId"]) == "365")
    data = {"sportEvents": [dict(raw["event"], betCount=1)], "bets": [bet]}
    seed = page(data, AT, menu="%2Fbasketbal")
    ban = _detail({**data, "bets": [dict(bet, validationRules={"minMultiple": 2})]}, AT + 2)
    one = _detail({**data, "bets": [dict(bet, validationRules={"minMultiple": 1})]}, AT + 3)
    for pair in ((ban, one), (one, ban)):
        main, double = _limit_markets(seed, *pair)
        assert main.semantics and double.semantics is None and double.note
        assert {s.id for s in double.selections} == {"52", "53"}
        assert all(market_min_multiple(m) == 2 and m.confirmed_at == AT + 3 for m in (main, double))


def test_min_multiple_order_overflow_is_not_an_identity_conflict():
    src = CaptureSource(clock=lambda: AT + 100)
    assert src.accept(_limit_capture("list", 0, 1)) is None
    assert src.accept(_limit_gap(70)) is None
    for i in range(65):
        ban = _limit_capture("detail", i + 1, 2)
        ban["data"]["bets"][0]["betId"] = str(100 + i)
        assert src.accept(ban) is None
        if i == 63:
            fx, = src.collect()[0].fixtures
            assert fx.status == "open" and not fx.markets
    delta, = src.collect()
    assert len(delta.fixtures) == 1
    fx, = delta.fixtures
    assert fx.status == "suspended" and not fx.markets and not fx.identity_conflict
    assert src.accept(_limit_capture("list", 71, None)) is None
    fx, = src.collect()[0].fixtures
    assert fx.status == "suspended" and not fx.identity_conflict


def test_wave1_defensive_validation_locked_min_multiple_and_dc_1x2():
    """Ochrany: validationRules.minMultiple>1, locked bunka s kurzom>1, 1X2/DC prepočet a rozpor."""
    from surebet.bookmakers.nike.mapping import merge_catalogue
    from surebet.ingestion.bridge import export
    from surebet.ingestion.contract import SUSPENDED
    exp = datetime.fromtimestamp(AT + 7200, timezone.utc).isoformat()
    ev = {"sportEventId": "9001", "sportId": 1, "matchTemplate": "H2H", "participants": ["Slovan", "Trnava"],
          "expiration": exp, "isLive": False, "betCount": 3, "tournamentName": "Liga"}
    bet_combo = {
        "betId": "b_combo", "marketId": 627, "sportEventId": "9001", "header": "Stávka bez remízy",
        "bettingState": "RUNNING", "validationRules": {"minMultiple": 3},
        "selectionGrid": [[_sel("49", "Slovan", 1.85), _sel("50", "Trnava", 2.05)]],
    }
    bet_locked = {
        "betId": "b_lock", "marketId": 122, "sportEventId": "9001", "header": "Obaja dajú gól",
        "bettingState": "RUNNING",
        "selectionGrid": [[_sel("49", "áno", 1.85, locked=True), _sel("50", "nie", 1.95)]],
    }
    bet_1x2_recalc = {
        "betId": "b_dc", "marketId": 361, "sportEventId": "9001", "header": "Zápas",
        "bettingState": "RUNNING",
        "selectionGrid": [[_sel("49", "Slovan", 2.0), _sel("88", "remíza", 3.5), _sel("50", "Trnava", 3.6),
                           _sel("52", "1X", 1.3, locked=True), _sel("51", "12", 1.28), _sel("53", "X2", 1.75)]],
    }
    fx = prematch_fixture(ev, [bet_combo, bet_locked, bet_1x2_recalc], AT, "/futbal", complete=True)
    m_combo = next(m for m in fx.markets if m.id == "b_combo")
    assert m_combo.extra["min_multiple"] == 3
    m_lock = next(m for m in fx.markets if m.id == "b_lock")
    assert m_lock.selections[0].offered is False and m_lock.selections[0].price == 1.85
    m_dc = next(m for m in fx.markets if m.id == "b_dc/double")
    assert m_dc.status == SUSPENDED and m_dc.extra.get("dc_recalc_locked") is True
    # Bridge musí vyradiť combo-only trh (`min_multiple > 1`)
    from surebet.ingestion.contract import Batch, Health, SNAPSHOT
    store = OddsStore(clock=lambda: AT + 5)
    store.apply(Batch("NikeSK", "prematch", "e1", 1, SNAPSHOT, AT, Health(True, "connected"), fixtures=(fx,)))
    events, rep = export(store, "NikeSK", False, AT + 5)
    assert rep.market_rejections["combo_only"] >= 1
    # 1X2 vs DC štrukturálny rozpor cez >30 s časový posun v merge_catalogue: staršia polovica sa pozastaví
    b_base = {
        "betId": "b_pair", "marketId": 361, "sportEventId": "9001", "header": "Zápas", "bettingState": "RUNNING",
        "selectionGrid": [[_sel("49", "Slovan", 2.0), _sel("88", "remíza", 3.4), _sel("50", "Trnava", 3.6),
                           _sel("52", "1X", 1.30), _sel("51", "12", 1.28), _sel("53", "X2", 1.75)]],
    }
    fx_old = prematch_fixture(ev, [b_base], AT, "/futbal", complete=True)
    # Simuluj novšiu 1X2 so zmeneným kurzom 1=1.40, X=4.50 (impl. 1X ≈ 1.07), kým stará DC ostala na 1X=1.30 (>0.04 rozdiel)
    b_new_only_1x2 = {
        "betId": "b_pair", "marketId": 361, "sportEventId": "9001", "header": "Zápas", "bettingState": "RUNNING",
        "selectionGrid": [[_sel("49", "Slovan", 1.40), _sel("88", "remíza", 4.50), _sel("50", "Trnava", 7.50)]],
    }
    fx_new = prematch_fixture(ev, [b_new_only_1x2], AT + 45, "/futbal", complete=False, classify=False)
    merged = merge_catalogue(fx_old.markets, fx_new.markets)
    m_main = next(m for m in merged if m.id == "b_pair")
    m_dbl = next(m for m in merged if m.id == "b_pair/double")
    assert m_main.status != SUSPENDED and m_dbl.status == SUSPENDED and m_dbl.extra.get("dc_1x2_contradiction") is True


def test_wave1_expanded_classification_and_review_evidence():
    """Overenie nových klasifikácií (futbal 168/169, hokej 3184/4131/4132, basket DNB, hádzaná DNB,
    volejbal 1. set body 230/3140) a neklasifikovaných nejednoznačných typov v review evidencii."""
    from surebet.bookmakers.nike.mapping import market_review_evidence
    # Hokej P1/P2/P3 BTTS + nejednoznačný SO totál (2510)
    exp = datetime.fromtimestamp(AT + 7200, timezone.utc).isoformat()
    ev_hk = {"sportEventId": "8100", "sportId": 3, "matchTemplate": "H2H", "participants": ["Slovan", "Košice"],
             "expiration": exp, "isLive": False, "betCount": 4, "tournamentName": "Tipos"}
    hk_bets = [
        {"betId": "h1", "marketId": 3184, "sportEventId": "8100", "header": "Obaja dajú gól v 1.tretine",
         "selectionGrid": [[_sel("49", "áno", 2.4), _sel("50", "nie", 1.5)]]},
        {"betId": "h2", "marketId": 4131, "sportEventId": "8100", "header": "Obaja dajú gól v 2.tretine",
         "selectionGrid": [[_sel("49", "áno", 2.3), _sel("50", "nie", 1.55)]]},
        {"betId": "h3", "marketId": 4132, "sportEventId": "8100", "header": "Obaja dajú gól v 3.tretine",
         "selectionGrid": [[_sel("49", "áno", 2.2), _sel("50", "nie", 1.6)]]},
        # Nejednoznačný OT/SO totál 2510 ostáva neklasifikovaný a objaví sa v review evidencii
        {"betId": "h4", "marketId": 2510, "sportEventId": "8100", "header": "Počet gólov do rozhodnutia",
         "betParams": ["5.5"],
         "selectionGrid": [[_sel("49", "menej ako 5.5", 1.85), _sel("50", "viac ako 5.5", 1.95)]]},
    ]
    fx_hk = prematch_fixture(ev_hk, hk_bets, AT, "/hokej", complete=True)
    by_id = {m.id: m for m in fx_hk.markets}
    assert by_id["h1"].semantics.family == "btts" and by_id["h1"].semantics.period == "period1"
    assert by_id["h2"].semantics.family == "btts" and by_id["h2"].semantics.period == "period2"
    assert by_id["h3"].semantics.family == "btts" and by_id["h3"].semantics.period == "period3"
    assert by_id["h4"].semantics is None and "nájazdov" in (by_id["h4"].note or "")
    # Basketbal DNB (FT/1H/Q1) + nejednoznačný 2H OT (174)
    ev_bk = {"sportEventId": "8101", "sportId": 5, "matchTemplate": "H2H", "participants": ["Lakers", "Celtics"],
             "expiration": exp, "isLive": False, "betCount": 4, "tournamentName": "NBA"}
    bk_bets = [
        {"betId": "b1", "marketId": 10321, "sportEventId": "8101", "header": "Stávka bez remízy",
         "selectionGrid": [[_sel("49", "Lakers", 1.8), _sel("50", "Celtics", 2.0)]]},
        {"betId": "b2", "marketId": 656, "sportEventId": "8101", "header": "Bez remízy 1.polčas",
         "selectionGrid": [[_sel("49", "Lakers", 1.9), _sel("50", "Celtics", 1.9)]]},
        {"betId": "b3", "marketId": 10324, "sportEventId": "8101", "header": "1.štvrtina stávka bez remízy",
         "selectionGrid": [[_sel("49", "Lakers", 1.85), _sel("50", "Celtics", 1.95)]]},
        {"betId": "b4", "marketId": 174, "sportEventId": "8101", "header": "2. polčas",
         "selectionGrid": [[_sel("49", "Lakers", 1.9), _sel("88", "X", 9.0), _sel("50", "Celtics", 2.1)]]},
    ]
    fx_bk = prematch_fixture(ev_bk, bk_bets, AT, "/basketbal", complete=True)
    bk_by = {m.id: m for m in fx_bk.markets}
    assert [(bk_by[k].semantics.family, bk_by[k].semantics.period) for k in ("b1", "b2", "b3")] == [
        ("draw_no_bet", "match"), ("draw_no_bet", "half1"), ("draw_no_bet", "quarter1")]
    assert bk_by["b4"].semantics is None and "predĺženia" in (bk_by["b4"].note or "")
    # Hádzaná FT DNB (5241, ordinary)
    ev_hb = {"sportEventId": "8104", "sportId": 11, "matchTemplate": "H2H", "participants": ["Karviná", "Torrelavega"],
             "expiration": exp, "isLive": False, "betCount": 1, "tournamentName": "EHF"}
    fx_hb = prematch_fixture(ev_hb, [
        {"betId": "hb1", "marketId": 5241, "sportEventId": "8104", "header": "Bez remízy",
         "selectionGrid": [[_sel("49", "Karviná", 3.4), _sel("50", "Torrelavega", 1.27)]]},
    ], AT, "/hadzana", complete=True)
    assert fx_hb.markets[0].semantics.family == "draw_no_bet" and fx_hb.markets[0].semantics.period == "match"
    # Volejbal 1. set body (imúnne voči zlatému setu) vs zápasové body (ostávajú neklasifikované)
    ev_vb = {"sportEventId": "8102", "sportId": 13, "matchTemplate": "H2H", "participants": ["Tím A", "Tím B"],
             "expiration": exp, "isLive": False, "betCount": 3, "tournamentName": "CEV"}
    vb_bets = [
        {"betId": "v1", "marketId": 230, "sportEventId": "8102", "header": "počet bodov 1.set",
         "betParams": ["45.5"],
         "selectionGrid": [[_sel("49", "menej ako 45.5", 1.85), _sel("50", "viac ako 45.5", 1.95)]]},
        {"betId": "v2", "marketId": 3140, "sportEventId": "8102", "header": "Prvý set - handicap body",
         "betParams": ["-2.5"],
         "selectionGrid": [[_sel("49", "Tím A -2.5", 1.9), _sel("50", "Tím B +2.5", 1.9)]]},
        {"betId": "v3", "marketId": 229, "sportEventId": "8102", "header": "Počet bodov v zápase",
         "betParams": ["180.5"],
         "selectionGrid": [[_sel("49", "menej ako 180.5", 1.85), _sel("50", "viac ako 180.5", 1.95)]]},
    ]
    fx_vb = prematch_fixture(ev_vb, vb_bets, AT, "/volejbal", complete=True)
    vby = {m.id: m for m in fx_vb.markets}
    assert vby["v1"].semantics.family == "totals" and vby["v1"].semantics.period == "set1" and vby["v1"].semantics.line == 45.5
    assert vby["v2"].semantics.family == "handicap" and vby["v2"].semantics.period == "set1" and vby["v2"].semantics.line == -2.5
    assert vby["v3"].semantics is None and "zlatého setu" in (vby["v3"].note or "")
    # Review evidence zoskupí neklasifikované trhy podľa (sport, type_id, reason)
    review = market_review_evidence([fx_hk, fx_bk, fx_vb])
    assert any(r["type_id"] == "2510" and r["count"] == 1 for r in review)
    assert any(r["type_id"] == "174" and r["count"] == 1 for r in review)
    assert any(r["type_id"] == "229" and r["count"] == 1 for r in review)
    # Esport game tag bez falošného SRL vylúčenia
    ev_es = {"sportEventId": "8103", "sportId": 183, "matchTemplate": "H2H", "participants": ["Navi", "FaZe"],
             "expiration": exp, "isLive": False, "betCount": 0, "tournamentName": "ESL"}
    fx_es = prematch_fixture(ev_es, [], AT, "/counter-strike", complete=True)
    assert fx_es.extra.get("esport_game") == "cs2"


def test_wave1_srl_exclusion_and_esports_preserved():
    """SRL udalosti sa vylúčia v _list aj _detail a stiahnu zo skladu; pravý esport a reálny šport ostávajú."""
    from surebet.bookmakers.nike.mapping import is_srl_event
    assert is_srl_event({"isVirtual": True, "participants": ["A", "B"], "tournamentName": "Liga"}) is True
    assert is_srl_event({"participants": ["Arsenal SRL", "Chelsea SRL"], "tournamentName": "SRL Premier"}) is True
    assert is_srl_event({"participants": ["Navi", "FaZe"], "tournamentName": "ESL Pro League"}) is False
    assert is_srl_event({"participants": ["Sunderland", "Leeds"], "tournamentName": "Championship"}) is False
    src = CaptureSource(clock=lambda: AT)
    exp = datetime.fromtimestamp(AT + 7200, timezone.utc).isoformat()
    srl_ev = {"sportEventId": "777", "sportId": 1, "matchTemplate": "H2H", "participants": ["Real Madrid SRL", "Barcelona SRL"],
              "expiration": exp, "isLive": False, "betCount": 1,
              "tournamentName": "Simulated Reality League"}
    real_ev = {"sportEventId": "778", "sportId": 1, "matchTemplate": "H2H", "participants": ["Slovan", "Trnava"],
               "expiration": exp, "isLive": False, "betCount": 1, "tournamentName": "Niké liga"}
    assert src.accept({"url": LIST, "data": {"sportEvents": [srl_ev, real_ev], "bets": [], "markets": [], "boxes": [],
                                             "hasMoreBets": False}, "captured_at": AT}) is None
    assert src.accept({"url": "https://www.nike.sk/api-gw/nikeone/v1/boxes/extended/sport-event-id?sportEventId=777",
                       "data": {"sportEvents": [srl_ev], "bets": [], "markets": []}, "captured_at": AT + 1}) is None
    batches = src.collect()
    assert [fx.id for fx in batches[0].fixtures] == ["778"]
    assert src.status()["filtered_srl_events_count"] == 1
    assert src.status()["filtered_srl_events_seen"] == 2


def test_wave1_nodate_multimenu_sweep_single_market_and_incomplete_plan():
    """No-date (scope=all) multi-menu sweep, 1-trhový single_ok, incomplete_count a overview reconfirm telemetria."""
    now = AT
    src = CaptureSource(clock=lambda: now)
    cat = {"menu": {"items": [{"slug": "/futbal", "sportId": 1}, {"slug": "/sipky", "sportId": 90}, {"slug": "/golf", "sportId": 92}]}}
    assert src.accept({"url": "https://www.nike.sk/api-gw/nikeone/v1/init-data/portal?live=false&prematch=true",
                       "data": cat, "captured_at": now}) is None
    exp = datetime.fromtimestamp(now + 7200, timezone.utc).isoformat()
    e_single = {"sportEventId": "501", "sportId": 90, "matchTemplate": "H2H", "participants": ["Littler", "Humphries"],
                "expiration": exp, "isLive": False, "betCount": 1, "tournamentName": "PDC"}
    e_inc = {"sportEventId": "502", "sportId": 92, "matchTemplate": "H2H", "participants": ["Scheffler", "McIlroy"],
             "expiration": exp, "isLive": False, "betCount": 5, "tournamentName": "PGA"}
    b_single = {"betId": "bs1", "marketId": 374, "sportEventId": "501", "header": "Víťaz zápasu", "bettingState": "RUNNING",
                "selectionGrid": [[_sel("49", "Littler", 1.8), _sel("50", "Humphries", 2.0)]]}
    # Multi-menu bez-date prechod (scope=all)
    u1 = ("https://www.nike.sk/api-gw/nikeone/v1/boxes/search/portal?date=&limit=100&live=false"
          "&menu=%2Fsipky&menu=%2Fgolf&minutes&order=&prematch=true&results=false"
          f"&scope=all&pass=1000&pass_started_at={now}&page=0&chains=1&end=done")
    assert src.accept({"url": u1, "data": {"sportEvents": [e_single, e_inc], "bets": [b_single],
                                           "markets": [], "boxes": [], "hasMoreBets": False}, "captured_at": now}) is None
    # Úplný detail pre 501 (betCount=1) a neúplný detail pre 502 (betCount=5, 0 bets)
    assert src.accept({"url": "https://www.nike.sk/api-gw/nikeone/v1/boxes/extended/sport-event-id?sportEventId=501",
                       "data": {"sportEvents": [e_single], "bets": [b_single], "markets": []}, "captured_at": now + 1}) is None
    assert src.accept({"url": "https://www.nike.sk/api-gw/nikeone/v1/boxes/extended/sport-event-id?sportEventId=502",
                       "data": {"sportEvents": [e_inc], "bets": [], "markets": []}, "captured_at": now + 1}) is None
    # Novšia stránka zoznamu obnoví cenu jediného trhu 501 -> single_ok=1 a overview_reconfirmed_markets >= 1
    b_single2 = {**b_single, "selectionGrid": [[_sel("49", "Littler", 1.82), _sel("50", "Humphries", 1.98)]]}
    u2 = ("https://www.nike.sk/api-gw/nikeone/v1/boxes/search/portal?date=&limit=100&live=false"
          "&menu=%2Fsipky&menu=%2Fgolf&minutes&order=&prematch=true&results=false"
          f"&scope=all&pass=2000&pass_started_at={now + 40}&page=0&chains=1&end=done")
    assert src.accept({"url": u2, "data": {"sportEvents": [e_single, e_inc], "bets": [b_single2],
                                           "markets": [], "boxes": [], "hasMoreBets": False}, "captured_at": now + 40}) is None
    pl = src.plan(now + 50, ())
    by_eid = {r[0]: r for r in pl["detail"]}
    assert by_eid["501"][7] == 1 and by_eid["501"][1] > now + 800, "1-trhový zápas potvrdený zoznamom preskočí detail"
    assert by_eid["502"][6] == 1, "opakovane neúplný detail má incomplete_count=1"
    assert src.status()["overview_reconfirmed_markets"] >= 1
    # Ak 501 narastie na betCount=2 v zozname, single_ok okamžite padne na 0
    e_single_grew = {**e_single, "betCount": 2}
    u3 = ("https://www.nike.sk/api-gw/nikeone/v1/boxes/search/portal?date=&limit=100&live=false"
          "&menu=%2Fsipky&menu=%2Fgolf&minutes&order=&prematch=true&results=false"
          f"&scope=all&pass=3000&pass_started_at={now + 60}&page=0&chains=1&end=done")
    assert src.accept({"url": u3, "data": {"sportEvents": [e_single_grew], "bets": [b_single2],
                                           "markets": [], "boxes": [], "hasMoreBets": False}, "captured_at": now + 60}) is None
    # 502 zmizla z úplného scope=all prechodu -> _settle() ju korektne odstráni
    src.collect()
    pl2 = src.plan(now + 65, ())
    by_eid2 = {r[0]: r for r in pl2["detail"]}
    assert by_eid2["501"][7] == 0, "po náraste betCount na 2 sa single_ok vypne"
    assert "502" not in by_eid2, "úplný scope=all prechod odstráni zmiznutý zápas"

def test_wave1_deep_link_contract_and_adapter():
    """Overenie NikeAdapter deep-link kontraktu: povolené domény, žiadny root fallback, prefill_betslip=False."""
    from surebet.bookmakers.nike import INFO
    from surebet.bookmakers.nike.adapter import NIKE_DEEP_LINK_CAPABILITIES, NikeAdapter
    from surebet.bookmakers.nike.mapping import ALLOWED_DOMAINS, _event_url
    from surebet.ingestion.deeplink import resolve_deep_link, validate_bookmaker_url
    assert NIKE_DEEP_LINK_CAPABILITIES.event_link is True
    assert NIKE_DEEP_LINK_CAPABILITIES.market_link is False
    assert NIKE_DEEP_LINK_CAPABILITIES.prefill_betslip is False
    assert _event_url("/futbal") == "https://www.nike.sk/tipovanie/futbal"
    assert _event_url("") is None, "bez slugu nesmie vrátiť generickú root URL"
    assert validate_bookmaker_url("https://www.nike.sk/tipovanie/futbal", ALLOWED_DOMAINS)[0] is True
    assert validate_bookmaker_url("https://evil.example/tipovanie/futbal", ALLOWED_DOMAINS)[0] is False
    assert NikeAdapter(INFO, "http://127.0.0.1:0", "").deep_link_capabilities() == NIKE_DEEP_LINK_CAPABILITIES
    ev = {"sportEventId": "1019828022", "sportId": 1, "matchTemplate": "H2H", "participants": ["Slovan", "Trnava"],
          "expiration": datetime.fromtimestamp(AT + 7200, timezone.utc).isoformat(), "isLive": False, "betCount": 1, "tournamentName": "Liga"}
    fx = prematch_fixture(ev, [], AT, "/futbal", complete=True)
    res = resolve_deep_link(fx, "NikeSK", verified=True, capabilities=NIKE_DEEP_LINK_CAPABILITIES)
    assert res.best_navigation_url == "https://www.nike.sk/tipovanie/futbal" and res.native_event_id == "1019828022"
    assert res.betslip_url is None

def test_fuzz_parser_regressions():
    from ...ingestion.contract import ContractError, bad_markets, fixture_problems
    from .mapping import merge_catalogue, merge_markets

    # 1. Missing/empty/None sportEventId raises ContractError instead of emitting id="" or "None"
    for bad_ev in ({"sportId": "1"}, {"sportEventId": None, "sportId": "1"}, {"sportEventId": "", "sportId": "1"}):
        try:
            prematch_fixture(bad_ev, [], AT, "/futbal")
            assert False, f"expected ContractError for {bad_ev}"
        except ContractError:
            pass

    # 2. Non-list participants, non-dict bets, negative betCount, empty/dup betId & /double collision, huge betParams
    ev = {
        "sportEventId": "ev-fuzz-1", "sportId": "1", "matchTemplate": "H2H",
        "participants": None, "betCount": -1,
    }
    bets = [
        None,
        123,
        {"betId": "", "sportEventId": "ev-fuzz-1", "marketId": 361, "bettingState": "RUNNING",
         "selectionGrid": [[{"type": "selection", "tip": "49", "name": "A", "odds": 2.0, "enabled": True, "locked": False}]]},
        {"betId": "b1", "sportEventId": "ev-fuzz-1", "marketId": 3675, "bettingState": "RUNNING",
         "betParams": 123,
         "selectionGrid": [[{"type": "selection", "tip": "", "name": "A", "odds": 2.0, "enabled": True, "locked": False},
                            {"type": "selection", "tip": "49", "name": "menej ako 2.5", "odds": 1.9, "enabled": True, "locked": False}]]},
        {"betId": "b1", "sportEventId": "ev-fuzz-1", "marketId": 3675, "bettingState": "RUNNING",
         "betParams": [10**400],
         "selectionGrid": [[{"type": "selection", "tip": "50", "name": "viac ako 2.5", "odds": 1.9, "enabled": True, "locked": False}]]},
    ]
    fx = prematch_fixture(ev, bets, AT, "/futbal", complete=True)
    assert fixture_problems(fx) == [], fixture_problems(fx)
    assert bad_markets(fx) == {}, bad_markets(fx)
    assert fx.declared_markets is None
    # Non-list betParams must not crash merge_catalogue / merge_markets (_definition)
    assert len(merge_catalogue(fx.markets, fx.markets)) == len(fx.markets)
    assert len(merge_markets(fx.markets, fx.markets)) == len(fx.markets)

    # 3. Overflowing betParams & huge trailing line & /double collision
    ev2 = {"sportEventId": "ev-fuzz-2", "sportId": "1", "matchTemplate": "H2H", "participants": ["Slovan", "Trnava"]}
    huge = "9" * 400 + ".5"
    bets2 = [
        {"betId": "b_ovf", "sportEventId": "ev-fuzz-2", "marketId": 3675, "bettingState": "RUNNING",
         "betParams": [10**400],
         "selectionGrid": [[
             {"type": "selection", "tip": "49", "name": f"menej ako {huge}", "odds": 10**400, "enabled": True, "locked": False},
             {"type": "selection", "tip": "50", "name": f"viac ako {huge}", "odds": 1.9, "enabled": True, "locked": False},
         ]]},
        {"betId": "b_dc", "sportEventId": "ev-fuzz-2", "marketId": 361, "bettingState": "RUNNING",
         "selectionGrid": [[
             {"type": "selection", "tip": "49", "name": "Slovan", "odds": 2.1, "enabled": True, "locked": False},
             {"type": "selection", "tip": "88", "name": "remíza", "odds": 3.2, "enabled": True, "locked": False},
             {"type": "selection", "tip": "50", "name": "Trnava", "odds": 3.4, "enabled": True, "locked": False},
             {"type": "selection", "tip": "52", "name": "1X", "odds": 1.3, "enabled": True, "locked": False},
             {"type": "selection", "tip": "51", "name": "12", "odds": 1.25, "enabled": True, "locked": False},
             {"type": "selection", "tip": "53", "name": "X2", "odds": 1.7, "enabled": True, "locked": False},
         ]]},
        {"betId": "b_dc/double", "sportEventId": "ev-fuzz-2", "marketId": 122, "bettingState": "RUNNING",
         "selectionGrid": [[
             {"type": "selection", "tip": "49", "name": "áno", "odds": 1.8, "enabled": True, "locked": False},
             {"type": "selection", "tip": "50", "name": "nie", "odds": 2.0, "enabled": True, "locked": False},
         ]]},
    ]
    fx2 = prematch_fixture(ev2, bets2, AT, "/futbal", complete=True)
    assert fixture_problems(fx2) == [] and bad_markets(fx2) == {}, bad_markets(fx2)
    assert next(m for m in fx2.markets if m.id == "b_ovf").semantics is None


def test_r19_soccer_combos_intervals_dnb_cashin_hockey_margin_and_esports():
    """R19: 109 bez engine_unsupported, 120/121 bez duplicate_key, 7 futbalových rodín (vr. dvojitých medzier/NBSP
    a kanonického poradia 3731), CASH_IN_FORBIDDEN fix pre basketbal DNB (10321/656/10324 vs 10320 _OT_AMBIGUOUS),
    hokej 3185 rt_margin a esporty 11486/11502/11506 víťaz zápasu (mapy ostávajú neklasifikované)."""
    from ...ingestion.semantics import engine_market

    def _sel(tip, name, odds):
        return {"type": "selection", "tip": tip, "name": name, "odds": odds, "enabled": True, "locked": False}

    # 1. Recorded prematch.json.gz: 109 a 120/121 musia ostať neklasifikované s jasným dôvodom
    fxs = dict(recorded())["prematch"]
    m109 = [m for fx in fxs for m in fx.markets if m.type_id == "109"]
    assert len(m109) == 3 and all(m.semantics is None and "pohár" in (m.note or "") for m in m109)
    m120_121 = [m for fx in fxs for m in fx.markets if m.type_id in ("120", "121")]
    assert len(m120_121) == 8 and all(m.semantics is None for m in m120_121)
    # 115 na všetkých 4 zápasoch (vrátane double-space na Flamengu)
    m115 = [m for fx in fxs for m in fx.markets if m.type_id == "115"]
    assert len(m115) == 4 and all(m.semantics is not None and engine_market("soccer", m.semantics)[0] == "x:1h_h2h&h2h" for m in m115)
    # 3731 na Flamengu: NBSP v hlavičke a obrátené poradie rolí voči textu tipu
    flamengo = next(fx for fx in fxs if fx.id == "1015894699")
    m3731 = next(m for m in flamengo.markets if m.type_id == "3731")
    assert "\xa0" in m3731.name and m3731.semantics is not None
    assert engine_market("soccer", m3731.semantics)[0] == "x:totals_2.5&btts"
    assert {s.id: s.role for s in m3731.selections} == {
        "49": "under+yes", "50": "over+yes", "51": "under+no", "52": "over+no",
    }

    # 2. Negatívne mutácie pre nové futbalové rodiny (fail closed)
    # 3128 a 3731 musia odmietnuť celú aj štvrťovú čiaru a nesúlad čiary s textom
    for bad_line in ("2", "2.0", "2.25", "2.75"):
        assert all(m.semantics is None for m in _mapped(3, "3128", lambda b, bl=bad_line: b.update(betParams=[bl])))
        assert all(m.semantics is None for m in _mapped(3, "3731", lambda b, bl=bad_line: b.update(betParams=[bl])))
    # 3731 so zámenou textu na tipe 49 (áno/viac namiesto áno/menej) -> odmietnuté
    assert all(m.semantics is None for m in _mapped(
        3, "3731", lambda b: _cells(b)["49"].update(name="áno / viac ako 2.5")))
    # 115 so zámenou tímu v texte -> odmietnuté
    assert all(m.semantics is None for m in _mapped(
        3, "115", lambda b: _cells(b)["55"].update(name="CR Flamengo RJ / CR Flamengo RJ")))
    # 3727 s prekrývajúcimi sa pásmami (multigóly) alebo neznámym textom -> odmietnuté
    assert all(m.semantics is None for m in _mapped(
        3, "3727", lambda b: (_cells(b)["49"].update(name="0-2"), _cells(b)["50"].update(name="1-3"))))
    assert all(m.semantics is None for m in _mapped(
        3, "3727", lambda b: _cells(b)["52"].update(name="Iný")))
    # 3732 s cudzím menom tímu alebo zlým textom remízy -> odmietnuté
    assert all(m.semantics is None for m in _mapped(
        3, "3732", lambda b: _cells(b)["52"].update(name="CR Flamengo RJ o 1 gól")))
    assert all(m.semantics is None for m in _mapped(
        3, "3732", lambda b: _cells(b)["88"].update(name="iný")))

    # 3. CASH_IN_FORBIDDEN fix: basketbal DNB 10321/656/10324 sa klasifikujú, 10320 padá na _OT_AMBIGUOUS,
    # zatiaľ čo SUPER_CHANCE / special=True / variant ostávajú odmietnuté!
    exp = datetime.fromtimestamp(AT + 7200, timezone.utc).isoformat()
    ev_bk = {"sportEventId": "8201", "sportId": 5, "matchTemplate": "H2H", "participants": ["Portland", "Denver"],
             "expiration": exp, "isLive": False, "betCount": 6, "tournamentName": "NBA"}
    bk_bets = [
        {"betId": "d1", "marketId": 10321, "sportEventId": "8201", "header": "Stávka bez remízy",
         "extras": ["CASH_IN_FORBIDDEN"],
         "selectionGrid": [[_sel("49", "Portland", 2.06), _sel("50", "Denver", 1.74)]]},
        {"betId": "d2", "marketId": 656, "sportEventId": "8201", "header": "Bez remízy 1.polčas",
         "extras": ["CASH_IN_FORBIDDEN"],
         "selectionGrid": [[_sel("49", "Portland", 1.97), _sel("50", "Denver", 1.75)]]},
        {"betId": "d3", "marketId": 10324, "sportEventId": "8201", "header": "1.štvrtina stávka bez remízy",
         "extras": ["CASH_IN_FORBIDDEN"],
         "selectionGrid": [[_sel("49", "Portland", 1.94), _sel("50", "Denver", 1.77)]]},
        {"betId": "d4", "marketId": 10320, "sportEventId": "8201", "header": "2.polčas stávka bez remízy",
         "extras": ["CASH_IN_FORBIDDEN"],
         "selectionGrid": [[_sel("49", "Portland", 1.95), _sel("50", "Denver", 1.77)]]},
        {"betId": "d5", "marketId": 10321, "sportEventId": "8201", "header": "Stávka bez remízy",
         "extras": ["CASH_IN_FORBIDDEN", "SUPER_CHANCE"],
         "selectionGrid": [[_sel("49", "Portland", 2.06), _sel("50", "Denver", 1.74)]]},
        {"betId": "d6", "marketId": 10321, "sportEventId": "8201", "header": "Stávka bez remízy",
         "extras": ["CASH_IN_FORBIDDEN"], "variant": "BOOST",
         "selectionGrid": [[_sel("49", "Portland", 2.06), _sel("50", "Denver", 1.74)]]},
    ]
    fx_bk = prematch_fixture(ev_bk, bk_bets, AT, "/basketbal", complete=True)
    bk_by = {m.id: m for m in fx_bk.markets}
    assert [engine_market("basketball", bk_by[k].semantics)[0] for k in ("d1", "d2", "d3")] == [
        "dnb", "1h_dnb", "q1_dnb"]
    assert bk_by["d1"].extra["flags"] == ["CASH_IN_FORBIDDEN"] and bk_by["d1"].extra["special"] is False
    # 10320 s CASH_IN_FORBIDDEN už nespadne na "špeciál", ale na _OT_AMBIGUOUS!
    assert bk_by["d4"].semantics is None and "predĺženia" in (bk_by["d4"].note or "")
    assert bk_by["d5"].semantics is None and "špeciál" in (bk_by["d5"].note or "")
    assert bk_by["d6"].semantics is None and "špeciál" in (bk_by["d6"].note or "")

    # 4. Hokej 3185 (Víťazný rozdiel v zápase, riadny čas, tip 88 = „rovnako“)
    ev_hk = {"sportEventId": "8202", "sportId": 3, "matchTemplate": "H2H", "participants": ["Dallas", "Washington"],
             "expiration": exp, "isLive": False, "betCount": 2, "tournamentName": "NHL"}
    hk_margin_grid = [[
        _sel("88", "rovnako", 3.9),
        _sel("49", "Dallas o 1 gól", 9.2), _sel("50", "Dallas o 2 góly", 7.8),
        _sel("51", "Dallas o viac ako 2 góly", 4.3),
        _sel("52", "Washington o 1 gól", 9.6), _sel("53", "Washington o 2 góly", 8.6),
        _sel("54", "Washington o viac ako 2 góly", 5.2),
    ]]
    fx_hk = prematch_fixture(ev_hk, [
        {"betId": "hm1", "marketId": 3185, "sportEventId": "8202", "header": "Víťazný rozdiel v zápase",
         "selectionGrid": hk_margin_grid},
        {"betId": "hm2", "marketId": 3185, "sportEventId": "8202", "header": "Víťazný rozdiel do rozhodnutia",
         "selectionGrid": hk_margin_grid},
    ], AT, "/hokej", complete=True)
    hk_by = {m.id: m for m in fx_hk.markets}
    assert hk_by["hm1"].semantics is not None and engine_market("icehockey", hk_by["hm1"].semantics)[0] == "rt_margin"
    assert {s.id: s.role for s in hk_by["hm1"].selections} == {
        "88": "0:0", "49": "1:1", "50": "2:2", "51": "3:", "52": "-1:-1", "53": "-2:-2", "54": ":-3",
    }
    assert hk_by["hm2"].semantics is None, "OT klauzula na 3185 sa musí odmietnuť"

    # 5. E-športy víťaz zápasu (11486 CS2, 11502 Dota 2, 11506 LoL/Valorant) + Wave 2B 11493 počet máp
    for slug, sid, mid in (("/counter-strike", 174, 11486), ("/dota-2", 175, 11502), ("/league-of-legends", 176, 11506)):
        ev_es = {"sportEventId": f"83{sid}", "sportId": sid, "matchTemplate": "H2H",
                 "participants": ["Metizport", "Fnatic"], "expiration": exp, "isLive": False,
                 "betCount": 3, "tournamentName": "ESL"}
        es_bets = [
            {"betId": f"e1_{mid}", "marketId": mid, "sportEventId": f"83{sid}", "header": "Víťaz zápasu",
             "selectionGrid": [[_sel("49", "Metizport", 3.04), _sel("50", "Fnatic", 1.28)]]},
            {"betId": f"e2_{mid}", "marketId": mid, "sportEventId": f"83{sid}", "header": "1.mapa - Víťaz",
             "selectionGrid": [[_sel("49", "Metizport", 2.4), _sel("50", "Fnatic", 1.47)]]},
            {"betId": f"e3_{mid}", "marketId": 11493, "sportEventId": f"83{sid}", "header": "Počet máp",
             "betParams": ["2.5"],
             "selectionGrid": [[_sel("49", "menej ako 2.5", 1.6), _sel("50", "viac ako 2.5", 2.07)]]},
        ]
        fx_es = prematch_fixture(ev_es, es_bets, AT, slug, complete=True)
        es_by = {m.id: m for m in fx_es.markets}
        assert es_by[f"e1_{mid}"].semantics is not None
        assert engine_market("esports", es_by[f"e1_{mid}"].semantics)[0] == "h2h"
        assert es_by[f"e2_{mid}"].semantics is None, "hlavička mapy pod ID zápasu sa odmietne"
        assert engine_market("esports", es_by[f"e3_{mid}"].semantics) == ("maps_totals_2.5", None)


def test_wave2b_oddeven_and_esports_maps():
    """Wave 2B: futbal 127/170/171 pár/nepár (49=even, 50=odd!) a e-šport mapy (11493/11495-11497, 11503-11504, 12024-12025)
    vrátane negatívnych testov (otočená polarita, celé čiary, kolá/killy/presné skóre) a settlement_tiers == unverified."""
    from ... import arbitrage as arb
    from ...ingestion.contract import Semantics
    from ...ingestion.semantics import engine_market
    from ...settlement_tiers import _proof, settlement_tiers

    def _sem_dict(s: Semantics) -> dict:
        return {k: getattr(s, k) for k in Semantics.__dataclass_fields__}

    def _full_leg(bk: str, tid: str, mname: str, sname: str, out: str, s: Semantics) -> dict:
        return {
            "bookmaker": bk, "source": "prematch", "family": bk, "type_id": tid,
            "fixture": f"f_{bk}", "market_id": f"m_{bk}", "selection_id": f"s_{bk}_{out}",
            "event_name": "A - B", "market_name": mname, "selection_name": sname,
            "outcome": out, "semantics": _sem_dict(s),
        }

    def _sel(tip: str, name: str, odds: float):
        return {"type": "selection", "tip": tip, "name": name, "odds": odds, "enabled": True, "locked": False}

    # 1. Reálny prematch.json.gz: 127 (zápas), 170 (1. polčas), 171 (2. polčas) vo všetkých 4 zápasoch
    fxs = dict(recorded())["prematch"]
    for tid, want_key in (("127", "oddeven"), ("170", "1h_oddeven"), ("171", "2h_oddeven")):
        ms = [m for fx in fxs for m in fx.markets if m.type_id == tid]
        assert len(ms) == 4, (tid, len(ms))
        for m in ms:
            assert m.semantics is not None and engine_market("soccer", m.semantics) == (want_key, None)
            roles = {s.id: (s.name, s.role) for s in m.selections}
            assert roles == {"49": ("pár", "even"), "50": ("nepár", "odd")}, (tid, roles)
        la = _full_leg("NikeSK", tid, ms[0].name, "pár", "even", ms[0].semantics)
        lb = _full_leg("FortunaSK", "ufo:mtyp:00-19", ms[0].name, "Nepárny", "odd", ms[0].semantics)
        assert _proof("soccer", la) is None and settlement_tiers("soccer", want_key, [la, lb])["completed"] == "unverified", (tid, want_key)

    # Negatívne ODD_EVEN: obrátené labely (49='nepár', 50='pár') alebo neprázdne betParams musia zlyhať!
    exp = "2026-12-01T18:00:00Z"
    ev_soc = {"sportEventId": "9001", "sportId": 1, "matchTemplate": "H2H",
              "participants": ["Slovan", "Trnava"], "expiration": exp, "isLive": False, "betCount": 2}
    bad_oe = prematch_fixture(ev_soc, [
        {"betId": "oe_inv", "marketId": 127, "sportEventId": "9001",
         "header": "Zápas - Súčet gólov párny (+0:0)/nepárny",
         "selectionGrid": [[_sel("49", "nepár", 1.9), _sel("50", "pár", 1.9)]]},
        {"betId": "oe_param", "marketId": 127, "sportEventId": "9001",
         "header": "Zápas - Súčet gólov párny (+0:0)/nepárny", "betParams": ["2.5"],
         "selectionGrid": [[_sel("49", "pár", 1.9), _sel("50", "nepár", 1.9)]]},
    ], AT, "/futbal", complete=True)
    assert all(m.semantics is None for m in bad_oe.markets)

    # 2. E-športy CS2 (174: 11493/11495/11496/11497) a Dota 2 (175: 11503/11504/12024/12025)
    ev_cs = {"sportEventId": "9174", "sportId": 174, "matchTemplate": "H2H",
             "participants": ["Metizport", "Fnatic"], "expiration": exp, "isLive": False, "betCount": 8}
    fx_cs = prematch_fixture(ev_cs, [
        {"betId": "c1", "marketId": 11495, "sportEventId": "9174", "header": "1.mapa - Víťaz",
         "selectionGrid": [[_sel("49", "Metizport", 2.4), _sel("50", "Fnatic", 1.47)]]},
        {"betId": "c2", "marketId": 11496, "sportEventId": "9174", "header": "2.mapa - Víťaz",
         "selectionGrid": [[_sel("49", "Metizport", 2.81), _sel("50", "Fnatic", 1.35)]]},
        {"betId": "c3", "marketId": 11497, "sportEventId": "9174", "header": "3.mapa - Víťaz",
         "selectionGrid": [[_sel("49", "Metizport", 2.62), _sel("50", "Fnatic", 1.4)]]},
        {"betId": "ct", "marketId": 11493, "sportEventId": "9174", "header": "Počet máp", "betParams": ["2.5"],
         "selectionGrid": [[_sel("49", "menej ako 2.5", 1.6), _sel("50", "viac ako 2.5", 2.07)]]},
        # Negatívne: zlá hlavička, celá čiara, presné skóre máp (11494), počty kôl (11499/12020/12021)
        {"betId": "cb_hdr", "marketId": 11495, "sportEventId": "9174", "header": "2.mapa - Víťaz",
         "selectionGrid": [[_sel("49", "Metizport", 2.4), _sel("50", "Fnatic", 1.47)]]},
        {"betId": "cb_whole", "marketId": 11493, "sportEventId": "9174", "header": "Počet máp", "betParams": ["2"],
         "selectionGrid": [[_sel("49", "menej ako 2", 1.6), _sel("50", "viac ako 2", 2.07)]]},
        {"betId": "cb_cs", "marketId": 11494, "sportEventId": "9174", "header": "Presný výsledok na mapy",
         "selectionGrid": [[_sel("49", "2:0", 5.8), _sel("51", "0:2", 2.04)]]},
        {"betId": "cb_rnd", "marketId": 11499, "sportEventId": "9174", "header": "1.mapa počet kôl", "betParams": ["20.5"],
         "selectionGrid": [[_sel("49", "menej ako 20.5", 2.18), _sel("50", "viac ako 20.5", 1.58)]]},
    ], AT, "/counter-strike", complete=True)
    cs_by = {m.id: m for m in fx_cs.markets}
    assert engine_market("esports", cs_by["c1"].semantics) == ("map1_h2h", None)
    assert engine_market("esports", cs_by["c2"].semantics) == ("map2_h2h", None)
    assert engine_market("esports", cs_by["c3"].semantics) == ("map3_h2h", None)
    assert engine_market("esports", cs_by["ct"].semantics) == ("maps_totals_2.5", None)
    assert {s.id: s.role for s in cs_by["ct"].selections} == {"49": "under", "50": "over"}
    for bad_id in ("cb_hdr", "cb_whole", "cb_cs", "cb_rnd"):
        assert cs_by[bad_id].semantics is None, bad_id

    ev_dota = {"sportEventId": "9175", "sportId": 175, "matchTemplate": "H2H",
               "participants": ["Playtime", "Do Konca"], "expiration": exp, "isLive": False, "betCount": 8}
    fx_dota = prematch_fixture(ev_dota, [
        {"betId": "d1", "marketId": 12024, "sportEventId": "9175", "header": "1.mapa - Víťaz",
         "selectionGrid": [[_sel("49", "Playtime", 2.37), _sel("50", "Do Konca", 1.5)]]},
        {"betId": "d2", "marketId": 12025, "sportEventId": "9175", "header": "2.mapa - Víťaz",
         "selectionGrid": [[_sel("49", "Playtime", 2.37), _sel("50", "Do Konca", 1.5)]]},
        {"betId": "dt", "marketId": 11504, "sportEventId": "9175", "header": "Počet máp", "betParams": ["2.5"],
         "selectionGrid": [[_sel("49", "menej ako 2.5", 1.72), _sel("50", "viac ako 2.5", 1.96)]]},
        {"betId": "dh", "marketId": 11503, "sportEventId": "9175", "header": "Handicap mapy", "betParams": ["-1.5"],
         "selectionGrid": [[_sel("49", "Playtime -1.5", 5.5), _sel("50", "Do Konca +1.5", 1.12)]]},
        # Negatívne: killy (12017/12030), presné skóre (11505), zrkadlovo nesediaca čiara na 11503
        {"betId": "db_kill_t", "marketId": 12017, "sportEventId": "9175", "header": "1.mapa počet killov",
         "betParams": ["54.5"], "selectionGrid": [[_sel("49", "menej ako 54.5", 1.83), _sel("50", "viac ako 54.5", 1.84)]]},
        {"betId": "db_kill_h", "marketId": 12030, "sportEventId": "9175", "header": "1.mapa handicap killy",
         "betParams": ["4.5"], "selectionGrid": [[_sel("49", "Playtime +4.5", 1.85), _sel("50", "Do Konca -4.5", 1.82)]]},
        {"betId": "db_cs", "marketId": 11505, "sportEventId": "9175", "header": "Presný výsledok na mapy",
         "selectionGrid": [[_sel("49", "2:0", 5.3), _sel("51", "0:2", 2.14)]]},
        {"betId": "db_sign", "marketId": 11503, "sportEventId": "9175", "header": "Handicap mapy", "betParams": ["-1.5"],
         "selectionGrid": [[_sel("49", "Playtime -1.5", 5.5), _sel("50", "Do Konca -1.5", 1.12)]]},
    ], AT, "/dota-2", complete=True)
    d_by = {m.id: m for m in fx_dota.markets}
    assert engine_market("esports", d_by["d1"].semantics) == ("map1_h2h", None)
    assert engine_market("esports", d_by["d2"].semantics) == ("map2_h2h", None)
    assert engine_market("esports", d_by["dt"].semantics) == ("maps_totals_2.5", None)
    assert engine_market("esports", d_by["dh"].semantics) == ("maps_ah_-1.5", None)
    assert {s.id: s.role for s in d_by["dh"].selections} == {"49": "home", "50": "away"}
    for bad_id in ("db_kill_t", "db_kill_h", "db_cs", "db_sign"):
        assert d_by[bad_id].semantics is None, bad_id

    # 3. settlement_tiers: všetky e-šport mapové trhy ostávajú completed == "unverified"
    for mk, outs, m_obj in (
        ("map1_h2h", ("home", "away"), cs_by["c1"]),
        ("map2_h2h", ("home", "away"), cs_by["c2"]),
        ("map3_h2h", ("home", "away"), cs_by["c3"]),
        ("maps_totals_2.5", ("over", "under"), cs_by["ct"]),
        ("maps_ah_-1.5", ("home", "away"), d_by["dh"]),
    ):
        la = _full_leg("NikeSK", m_obj.type_id, m_obj.name, m_obj.selections[0].name, outs[0], m_obj.semantics)
        lb = _full_leg("Stake", "x", m_obj.name, m_obj.selections[1].name, outs[1], m_obj.semantics)
        assert _proof("esports", la) is None and settlement_tiers("esports", mk, [la, lb])["completed"] == "unverified", mk

    # 4. Arbitrážna izolácia (map1 vs map2/match, corners vs goals, oddeven vs 1h_oddeven -> []) + pozitívny arb
    ev_mix = arb.Event(
        id="e_mix", sport="esports", league="ESL", home="Metizport", away="Fnatic", start=AT + 3600,
        markets={
            "map1_h2h": {"home": [arb.Quote("NikeSK", 2.5)]},
            "map2_h2h": {"away": [arb.Quote("Stake", 2.5)]},
            "h2h": {"away": [arb.Quote("FortunaSK", 2.5)]},
        },
    )
    assert arb.find_surebets([ev_mix]) == []
    ev_soc_mix = arb.Event(
        id="e_soc_mix", sport="soccer", league="L", home="A", away="B", start=AT + 3600,
        markets={
            "corners_totals_9.5": {"over": [arb.Quote("FortunaSK", 2.5)]},
            "totals_9.5": {"under": [arb.Quote("NikeSK", 2.5)]},
            "oddeven": {"even": [arb.Quote("NikeSK", 2.5)]},
            "1h_oddeven": {"odd": [arb.Quote("FortunaSK", 2.5)]},
        },
    )
    assert arb.find_surebets([ev_soc_mix]) == []
    ev_ok = arb.Event(
        id="e_ok", sport="esports", league="ESL", home="Metizport", away="Fnatic", start=AT + 3600,
        markets={
            "map1_h2h": {"home": [arb.Quote("NikeSK", 2.2)], "away": [arb.Quote("Stake", 2.2)]},
            "maps_totals_2.5": {"over": [arb.Quote("NikeSK", 2.2)], "under": [arb.Quote("Stake", 2.2)]},
            "maps_ah_-1.5": {"home": [arb.Quote("NikeSK", 2.2)], "away": [arb.Quote("Stake", 2.2)]},
        },
    )
    assert {sb.market for sb in arb.find_surebets([ev_ok])} == {"map1_h2h", "maps_totals_2.5", "maps_ah_-1.5"}


def test_r20_unified_300s_plan_target_separates_unclassified_bg_and_horizons():
    """R20: unified_300s plan() používa unmatched_bg (240 s) pre detaily s eligible_keys==0
    a horizontové ciele 30/60/120/180 s pre použiteľné detaily; legacy mód ostáva TTL/2."""
    from surebet.ingestion.freshness import PrematchFreshnessPolicy

    base = load()["details"][0]
    base_eid = str(base["sportEvents"][0]["sportEventId"])
    base_json = json.dumps(base)

    def mk_detail(eid: str, start_sec: float, *, classified: bool) -> dict:
        d = json.loads(base_json.replace(base_eid, eid))
        d["sportEvents"][0]["expiration"] = datetime.fromtimestamp(start_sec, timezone.utc).isoformat()
        if classified:
            return d
        # Dva neklasifikované trhy (Presný výsledok, marketId 117+118) -> complete detail, single_ok=False, eligible_keys==0.
        unks = [b for b in d["bets"] if str(b.get("marketId")) in {"117", "118"}]
        assert len(unks) >= 2
        d["sportEvents"][0]["betCount"] = len(unks)
        d["bets"] = unks
        d["boxes"] = [{"boxId": "b-unk", "betIds": [b["betId"] for b in unks], "sportEventIds": [eid],
                       "selectedSportEventId": eid, "special": False}]
        return d

    src_uni = CaptureSource(clock=lambda: AT, freshness_policy=PrematchFreshnessPolicy(mode="unified_300s"))
    src_leg = CaptureSource(clock=lambda: AT, freshness_policy=PrematchFreshnessPolicy(mode="legacy"))
    cases = [
        ("r20_lt1h", AT + 1800, True, 30.0),
        ("r20_h1_6", AT + 7200, True, 60.0),
        ("r20_h6_24", AT + 43200, True, 120.0),
        ("r20_gt24h", AT + 120000, True, 180.0),
        ("r20_unmatched_bg", AT + 1800, False, 240.0),
    ]
    for eid, start_sec, classified, _expected in cases:
        payload = mk_detail(eid, start_sec, classified=classified)
        assert src_uni.accept(page(payload, AT)) is None
        assert src_uni.accept(_detail(payload, AT)) is None
        assert src_leg.accept(page(payload, AT)) is None
        assert src_leg.accept(_detail(payload, AT)) is None

    uni_rows = {row[0]: row for row in src_uni.plan(AT + 1, ())["detail"]}
    leg_rows = {row[0]: row for row in src_leg.plan(AT + 1, ())["detail"]}
    for eid, _start_sec, classified, expected_gap in cases:
        row = uni_rows[eid]
        assert (row[8] > 0) is classified, f"{eid}: eligible_keys={row[8]}"
        assert abs(row[1] - (AT + expected_gap)) < 0.2, f"{eid}: target={row[1]} != {AT + expected_gap}"
        # Legacy mód ostáva na TTL/2 (60 s) bez zmeny.
        assert abs(leg_rows[eid][1] - (AT + PRE_MAX_AGE / 2.0)) < 0.2, f"{eid} legacy: {leg_rows[eid][1]}"


def run():
    test_recordings()
    test_recorded_identity_survives_export_and_conflict_delta()
    test_reschedule_recovers_only_with_current_complete_detail()
    test_native_live_header_closes_prematch_without_renewing_odds()
    test_reschedule_without_detail_start_does_not_clear_veto()
    test_reschedule_keeps_newer_market_suspension_at_same_start()
    test_missing_shared_ref_on_reschedule_is_not_permanent_conflict()
    test_late_promo_metadata_keeps_semantics_and_prices()
    test_accept_list_then_detail_confirmed_at()
    test_newest_capture_wins()
    test_rejections_never_raise()
    test_parse_error_counts_separate_operations_and_exclude_other_rejections()
    test_parse_error_exceptions_never_expose_input_or_exception_text()
    test_parse_error_gateway_keeps_ack_identity_and_confirmation()
    test_pruning_last_event_still_emits_removed()
    test_freshness_stale_and_resync()
    test_plan_wanted_sorted_and_fresh_excluded()
    test_plan_uses_newer_list_start()
    test_plan_exposes_detail_timing_prior_and_pending_overdue()
    test_refresh_plan_uses_current_classification_and_market_confirmations()
    test_plan_row_capture_stays_detail_based_and_keys_track_expiry()
    test_plan_row_exposes_eligible_keys_separate_from_expiring()
    test_plan_skips_fixtures_too_close_to_start()
    test_incomplete_detail_preserves_markets_with_their_own_freshness()
    test_incomplete_detail_never_rewrites_a_different_definition()
    test_unchanged_detail_confirms_markets_but_metadata_change_replaces_content()
    test_repeated_overview_only_confirms_returned_markets()
    test_list_page_keeps_markets_it_does_not_repeat()
    test_first_partial_detail_keeps_listed_markets_and_old_times()
    test_list_after_complete_detail_adds_and_reprices_catalogue_markets()
    test_catalogue_declares_menus()
    test_pass_termination_and_diagnostics()
    test_incomplete_pass_no_removals()
    test_lost_page_keeps_previous_fixtures()
    test_missing_native_end_cannot_remove_a_valid_event()
    test_catalogue_keeps_detail_captured_during_pass_before_first_page()
    test_unknown_sport_collected()
    test_real_engine_through_remote_adapter()
    test_half_team_and_whole_line_rules_reach_engine()
    test_new_markets_pair_only_with_the_same_key()
    test_look_alike_period_side_and_sign_never_share_a_key()
    test_mutations_never_gain_semantics()
    test_extra_sports_classified_positives_and_engine_keys()
    test_extra_sports_negative_scope_and_units_do_not_cross()
    test_extra_sports_raw_partition_and_ambiguity_counts()
    test_extra_sports_partial_double_merge_and_mutations()
    test_extra_sports_merge_never_crosses_scope_conflict()
    test_wave1_unified_ttl_and_freshness_policy()
    test_min_multiple_newer_list_masks_both_readers()
    test_min_multiple_same_time_list_replaces_content_in_both_readers()
    test_min_multiple_unchanged_rule_keeps_compact_confirmations()
    test_min_multiple_tie_with_detail_only_tightens_without_repricing()
    test_min_multiple_equal_list_or_partial_never_reprices_or_reopens()
    test_min_multiple_tied_detail_preserves_already_proven_prices()
    test_min_multiple_different_selection_line_or_fixture_never_updates_detail()
    test_min_multiple_requires_newer_explicit_complete_detail_to_relax()
    test_min_multiple_late_list_and_concurrent_detail_keep_capture_order()
    test_min_multiple_partial_grid_blocks_both_parts_without_renewal()
    test_min_multiple_reused_bet_id_keeps_tip_sets_per_definition()
    test_min_multiple_list_rule_outlives_older_detail_and_missing_evidence()
    test_min_multiple_first_partial_detail_cannot_release_list_restriction()
    test_min_multiple_concurrent_detail_can_clear_older_rule_without_reverting_newer_price()
    test_min_multiple_gap_preserves_only_rule_on_full_and_partial_return()
    test_min_multiple_gap_refuses_unproven_release()
    test_min_multiple_gap_keeps_new_barriers_and_capture_order()
    test_min_multiple_gap_split_and_reused_id_release_independently()
    test_min_multiple_gap_overflow_suspends_only_retained_fixture()
    test_min_multiple_order_price_and_rule_have_separate_clocks()
    test_min_multiple_order_ties_keep_first_price_and_block_solo()
    test_min_multiple_order_late_rule_only_delta_and_locked_selection()
    test_min_multiple_order_gaps_keep_rules_and_release_proof_without_prices()
    test_min_multiple_order_before_first_detail_and_unknown_zero()
    test_min_multiple_order_release_cuts_only_earlier_restrictions()
    test_min_multiple_order_different_picks_and_ids_are_independent()
    test_min_multiple_order_late_detail_does_not_replace_newer_grid()
    test_min_multiple_order_release_and_unknown_at_same_time()
    test_min_multiple_zero_never_releases_a_ban_in_export()
    test_min_multiple_roster_conflict_survives_partial_return()
    test_min_multiple_roster_release_survives_shorter_list()
    test_min_multiple_roster_ties_before_or_after_newer_detail()
    test_min_multiple_roster_repeated_prices_do_not_decide_a_release()
    test_min_multiple_delayed_release_keeps_locks()
    test_min_multiple_delayed_release_preserves_explicit_one_only()
    test_min_multiple_reschedule_without_shared_identifier_waits_for_matching_start()
    test_min_multiple_pending_reference_must_not_cross_fixtures()
    test_min_multiple_pending_identity_checked_on_later_call()
    test_min_multiple_oversized_pending_identity_suspends_only_new_start()
    test_min_multiple_retained_new_start_before_and_after_confirmation()
    test_min_multiple_retained_pending_start_isolated_from_old_prices_and_other_grids()
    test_min_multiple_retained_missing_start_does_not_forget_a_ban()
    test_min_multiple_retained_capacity_loss_stays_with_affected_start()
    test_min_multiple_retained_dispute_across_both_roster_caps()
    test_min_multiple_retained_hidden_bans_drop_only_dominated_evidence()
    test_min_multiple_order_partial_double_keeps_unclassified_tips()
    test_min_multiple_order_overflow_is_not_an_identity_conflict()
    test_wave1_defensive_validation_locked_min_multiple_and_dc_1x2()
    test_wave1_expanded_classification_and_review_evidence()
    test_wave1_srl_exclusion_and_esports_preserved()
    test_wave1_nodate_multimenu_sweep_single_market_and_incomplete_plan()
    test_wave1_deep_link_contract_and_adapter()
    test_fuzz_parser_regressions()
    test_r19_soccer_combos_intervals_dnb_cashin_hockey_margin_and_esports()
    test_wave2b_oddeven_and_esports_maps()
    test_r20_unified_300s_plan_target_separates_unclassified_bg_and_horizons()
    print("Niké CDP: všetky regresie a Wave 1 v2 testy prešli ✅")

if __name__ == "__main__":
    run()
