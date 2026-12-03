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


def test_list_page_keeps_markets_it_does_not_repeat():
    """Zoznam skladá trhy po jednom: stránka, ktorá trh nepriniesla, mu nesmie prepísať čas –
    inak by stará cena vyzerala ako potvrdená novšou stránkou."""
    src = CaptureSource(clock=lambda: AT)
    detail = deepcopy(load()["details"][0])
    first = {"url": LIST, "host": "nike.sk", "body": None,
             "data": {"sportEvents": detail["sportEvents"], "bets": detail["bets"]}, "captured_at": AT, "via": None}
    assert src.accept(first) is None
    ids = {m.id for m in src.collect()[0].fixtures[0].markets}
    assert ids == {str(b["betId"]) for b in detail["bets"]}

    page2 = deepcopy(first)
    page2["data"]["bets"] = detail["bets"][:2]
    page2["captured_at"] = AT + 30
    assert src.accept(page2) is None
    fx, = [f for batch in src.collect() for f in batch.fixtures]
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
    assert src.accept(page(terminal, at=AT + 15, pid="2000", end="done")) is None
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
    # rekonštrukcia pravidiel nad záznamom: 24 hokejových typov (vrátane 3142 z iného zápasu) + 4 dvojtipy,
    # 11 hádzaných + 3 dvojtipy, basketbal bez neistých 2H/Q4, volejbal len víťazi a víťazi setov
    assert by_sport == {"icehockey": 28, "handball": 14, "basketball": 18,
                        "tennis": 11, "volleyball": 4, "tabletennis": 1}, by_sport
    assert sum(by_sport.values()) == 76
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
    assert sorted({m.type_id for m in golden}) == ["228", "229", "230", "3140", "4289", "5492"]
    assert len(golden) == 6 and all(m.semantics is None for m in golden)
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
    test_pruning_last_event_still_emits_removed()
    test_freshness_stale_and_resync()
    test_plan_wanted_sorted_and_fresh_excluded()
    test_plan_uses_newer_list_start()
    test_plan_exposes_detail_timing_prior_and_pending_overdue()
    test_refresh_plan_uses_current_classification_and_market_confirmations()
    test_plan_skips_fixtures_too_close_to_start()
    test_incomplete_detail_preserves_markets_with_their_own_freshness()
    test_incomplete_detail_never_rewrites_a_different_definition()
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
    print("Niké CDP: záznamy, plan, odmietnutia, čerstvosť a arbitráž cez bránu OK; extra športy 76/91 trhov")


if __name__ == "__main__":
    run()
