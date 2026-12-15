"""Testy NikePRE klientskej vrstvy (`prematch.py`) – offline nad fixtures/ a syntetickými stranami.

Spúšťa ich `python -m surebet.tests` (registry nájde tests_*.py) a samostatne
`python -m surebet.bookmakers.nike.tests_prematch`. Žiadna sieť, žiadne tajné údaje, injektovaný čas.

Fixture `fixtures/prematch.json.gz` (HAR 2026-11-18, ~/bookmaker-captures/nike/www.nike.sk.har):
menu má 32 koreňov/486 listov; detail 4 unikátne eventy (1019828022/23/44, superchance 1015894699).
Parentov native probe /hokej (28. 11. live=false): p1 7 boxov/50 bets/50 eventov, p2 8/49/49,
disjunktné boxId, oboje hasMoreBets=true – stránkovanie object kurzoru `order`.
"""
from __future__ import annotations

import gzip
import json
from pathlib import Path

from . import prematch
from .prematch import Catalogue, Entry, OfferError

FIX = Path(__file__).parent / "fixtures"
PAGE_LIMIT = prematch.PAGE_LIMIT
CATALOGUE_PARAMS = {"live": "false", "prematch": "true", "results": "false"}


def _load_fixtures():
    with gzip.open(FIX / "prematch.json.gz") as f:
        return json.loads(f.read())


# ------------------------------------------------------------------------------------------ pomôcky

class _Reply:
    def __init__(self, ok=True, status=200, data=None, error=None, finished_at=1.0):
        self.ok, self.status, self.data, self.error = ok, status, data, error
        self.finished_at = finished_at


class _Http:
    """Skriptované odpovede v poradí; cache-busting `ts` sa z výpisu params vynecháva.
    Čas prijatia n-tej požiadavky = 100.0 + n, takže stránky majú rôzne at."""

    def __init__(self, replies):
        self.replies, self.calls = list(replies), []
        self.i = 0

    def get(self, path, params=None, endpoint="other"):
        self.calls.append((path, {k: v for k, v in (params or {}).items() if k != "ts"}))
        r = self.replies[self.i]
        self.i += 1
        if isinstance(r, _Reply):
            return _Reply(ok=r.ok, status=r.status, data=r.data, error=r.error,
                          finished_at=100.0 + self.i)
        return _Reply(data=r, finished_at=100.0 + self.i)


def _event(eid="1017372836", sport="1", bet_count=1, is_live=False):
    return {"sportEventId": eid, "sportId": sport, "betCount": bet_count, "isLive": is_live,
            "participants": ["A", "B"], "matchHeaders": ["A", "B"],
            "expiration": "2026-11-24T18:45:00+01:00", "sportName": "Futbal",
            "tournamentName": "Liga", "tournamentId": "953"}


def _bet(bid="960412525", eid="1017372836", market="363", game="Prematch", state="RUNNING"):
    return {"betId": bid, "sportEventId": eid, "marketId": market, "game": game,
            "bettingState": state, "header": "Zápas",
            "selectionGrid": [[{"type": "selection", "tip": "49", "name": "A", "odds": 1.61,
                                "enabled": True, "locked": False}]]}


def _box(box_id="bi-1-809-30", order=7.0, bet_ids=("960412525",), event_ids=("1017372836",),
         special=False):
    return {"boxId": box_id, "order": order, "betIds": list(bet_ids), "sportEventIds": list(event_ids),
            "marketIds": [], "liveSportEventIds": [], "special": special}


def _page(boxes, events, bets, has_more):
    return {"boxes": boxes, "bets": bets, "markets": [], "sportEvents": events,
            "maxBoxOrder": max(b["order"] for b in boxes) if boxes else 0.0,
            "primaryBetCount": len(bets), "hasMoreBets": has_more}


GLOBAL_PAGE = "global"
EMPTY = ("global",)


def _menu_item(item_id, slug, sport_id, items=()):
    return {"itemId": item_id, "parentId": 0, "boxId": "bi-%d-null-null" % sport_id, "slug": slug,
            "label": slug, "sportId": sport_id, "items": list(items)}


def _catalogue_body(menu, days=("2026-11-18",)):
    return {"bettingDays": list(days), "menu": {"items": menu}, "n1Version": "x", "fppVersion": "y"}


def _search_params(order=None, menu=None):
    q = {"live": "false", "prematch": "true", "results": "false", "limit": PAGE_LIMIT}
    if menu is not None:
        q["menu"] = menu
    if order is not None:
        q["order"] = order
    return q


def _empty_page(has_more=False):
    return _page([], [], [], has_more=has_more)


# --------------------------------------------------------------------------------- katalóg a enumerácia

def test_catalogue_global_search_first_then_dynamic_leaves():
    menu = [_menu_item(1, "/futbal", 1, [_menu_item(2, "/futbal/slovensko", 1)]),
            _menu_item(3, "/hokej", 3)]
    global_page = _page([_box("superoffer", -3.0, bet_ids=("700001",), event_ids=("1010000009",),
                              special=True)],
                        [_event(eid="1010000009")],
                        [_bet(bid="700001", eid="1010000009")], has_more=False)
    hokej_page = _page([_box("bi-3-1-1", 10.0, bet_ids=("900100",), event_ids=("1015962604",))],
                       [_event(eid="1015962604", sport="3")],
                       [_bet(bid="900100", eid="1015962604")], has_more=False)
    futbal_page = _page([_box("bi-1-809-30", 7.0, bet_ids=("960412525",), event_ids=("1017372836",))],
                        [_event()], [_bet()], has_more=False)
    http = _Http([_catalogue_body(menu), global_page, futbal_page, hokej_page])
    partials = []
    cat = prematch.catalogue(http, lambda: False,
                             on_partial=lambda initial: partials.append((initial, len(http.calls))))
    assert [(set(page.events), requests) for page, requests in partials] == [
        ({"1010000009"}, 2), ({"1017372836"}, 3), ({"1015962604"}, 4)]
    assert all(not page.exhausted for page, _ in partials)
    assert set(cat.events) == {"1010000009", "1017372836", "1015962604"}
    assert isinstance(cat, Catalogue) and cat.gaps == (
        "catalogue: parent/root-only ponuka nie je dokázaná – "
        "zber prechádza listy menu a globálny search",)
    assert http.calls[0] == ("/v1/init-data/portal", CATALOGUE_PARAMS)
    assert http.calls[1] == ("/v1/boxes/search/portal", _search_params())          # global bez menu
    assert http.calls[2] == ("/v1/boxes/search/portal", _search_params(menu="/futbal/slovensko"))
    assert http.calls[3] == ("/v1/boxes/search/portal", _search_params(menu="/hokej"))
    assert len(http.calls) == 4                  # koreň s potomkami sa nequeryuje, slugy raz
    e = cat.events["1017372836"]
    assert isinstance(e, Entry)
    assert e.bets == ("960412525",)              # natívne ID, dedup
    assert e.raw_bets == (futbal_page["bets"][0],)
    assert e.raw_bets[0] is futbal_page["bets"][0]  # bez kópie
    assert e.box_id == "bi-1-809-30" and e.at == 103.0
    assert e.special_bets == frozenset()
    assert cat.sports == frozenset({"1", "3"})
    assert cat.slugs == {"1": "/futbal", "3": "/hokej"}
    assert cat.betting_days == ("2026-11-18",) and cat.at == 101.0


def test_catalogue_global_promo_event_kept_with_promo_fallback_detail():
    menu = [_menu_item(1, "/futbal", 1)]
    global_page = _page([_box("superchance", -2.0, bet_ids=("700002",), event_ids=("1010000010",),
                              special=True)],
                        [_event(eid="1010000010", sport="2")],
                        [_bet(bid="700002", eid="1010000010")], has_more=False)
    http = _Http([_catalogue_body(menu), global_page, _empty_page()])
    cat = prematch.catalogue(http, lambda: False)
    e = cat.events["1010000010"]                 # promo-only event z globálnej strany
    assert e.box_id == "superchance"             # fallback promo box pre detail (HAR E[198,205])
    assert e.bets == ("700002",) and e.raw_bets[0]["betId"] == "700002"
    assert e.special_bets == frozenset({"700002"})
    assert "1010000010" in cat.events


def test_catalogue_duplicate_event_prefers_normal_box_over_promo_fallback():
    menu = [_menu_item(1, "/futbal", 1)]
    promo = _box("superoffer", -3.0, bet_ids=("100001",), event_ids=("1010000001",), special=True)
    normal = _box("bi-1-9-9", 10.0, bet_ids=("100001",), event_ids=("1010000001",))
    ev = _event(eid="1010000001")
    bet = _bet(bid="100001", eid="1010000001")
    global_page = _page([promo], [ev], [bet], has_more=False)
    fut_page = _page([normal], [ev], [bet], has_more=False)
    http = _Http([_catalogue_body(menu), global_page, fut_page])
    cat = prematch.catalogue(http, lambda: False)
    e = cat.events["1010000001"]
    assert e.box_id == "bi-1-9-9"                # normal box má prednosť aj pri zlúčení
    assert e.special_bets == frozenset({"100001"})
    assert e.bets == ("100001",) and e.raw_bets == (bet,)


def test_catalogue_dedups_leaf_aliases_same_slug_queried_once():
    menu = [_menu_item(1, "/futbal", 1,
                       [_menu_item(2, "/futbal/liga", 1), _menu_item(3, "/futbal/liga", 1)])]
    http = _Http([_catalogue_body(menu), _empty_page(), _empty_page()])
    cat = prematch.catalogue(http, lambda: False)
    assert len(http.calls) == 3                  # global + jeden alias listu
    menus = [q.get("menu") for _, q in http.calls[1:]]
    assert menus == [None, "/futbal/liga"]


def test_catalogue_reports_gaps_for_empty_leaf_page_and_broken_ownership():
    menu = [_menu_item(1, "/a", 1), _menu_item(2, "/b", 2)]
    bad_box = _box("bi-2-1-1", 7.0, bet_ids=("999",), event_ids=("888",))  # neznáme bet aj event
    http = _Http([
        _catalogue_body(menu),
        _empty_page(),                            # global
        _empty_page(),                            # /a: prázdna stránka
        _page([bad_box], [_event(eid="1017372836")], [_bet(eid="1017372836")], has_more=False),
    ])
    cat = prematch.catalogue(http, lambda: False)
    assert "/a: prázdna stránka" in cat.gaps
    assert "global" not in str(cat.gaps)          # globálna hlavná stránka je promo len doplnok
    assert "/b: betIds mimo bets" in cat.gaps
    assert "/b: sportEventIds mimo sportEvents" in cat.gaps
    assert list(cat.events) == ["1017372836"]     # event sedel, ostáva; box bol porušený


def test_catalogue_global_looping_pagination_is_explicit_gap():
    menu = [_menu_item(1, "/futbal", 1)]
    p = _page([_box("superoffer", -3.0, bet_ids=("100001",), event_ids=("1010000001",),
                    special=True)],
              [_event(eid="1010000001")], [_bet(bid="100001", eid="1010000001")],
              has_more=True)
    http = _Http([_catalogue_body(menu), p, json.loads(json.dumps(p)), _empty_page()])
    cat = prematch.catalogue(http, lambda: False)
    assert "global: stránkovanie sa zacyklilo (order=-3.0)" in cat.gaps
    assert [q.get("order") for _, q in http.calls[1:3]] == [None, -3.0]   # global scope sa zacyclil


def test_catalogue_bet_for_event_not_in_page_is_gap():
    menu = [_menu_item(1, "/a", 1)]
    http = _Http([_catalogue_body(menu), _empty_page(),
                  _page([_box("bi-1-9-9", 9.0, event_ids=("1017372836",))],
                        [_event(eid="1017372836")],
                        [_bet(bid="111", eid="998877")], has_more=False)])
    cat = prematch.catalogue(http, lambda: False)
    assert "/a: bet mimo sportEvents" in cat.gaps
    assert cat.events["1017372836"].bets == ()   # cudzí bet do eventu nepatrí


# --------------------------------------------------------------------------------------- stránkovanie

def _pag_menu():
    return _catalogue_body([_menu_item(1, "/liga", 1)])


def test_catalogue_paginates_by_last_box_order_until_has_more_false():
    ev1, ev2, ev3 = _event(eid="1010000001"), _event(eid="1010000002"), _event(eid="1010000003")
    b1, b2, b3 = (_box("b1", 1.0, bet_ids=("900001",), event_ids=("1010000001",)),
                  _box("b2", 2.0, bet_ids=("900002",), event_ids=("1010000002",)),
                  _box("b3", 3.0, bet_ids=("900003",), event_ids=("1010000003",)))
    bet1, bet2, bet3 = (_bet(bid="900001", eid="1010000001"),
                        _bet(bid="900002", eid="1010000002"),
                        _bet(bid="900003", eid="1010000003"))
    p1 = _page([b1, b2], [ev1, ev2], [bet1, bet2], has_more=True)
    p2 = _page([b3], [ev3], [bet3], has_more=False)
    http = _Http([_pag_menu(), _empty_page(), p1, p2])
    partials = []
    cat = prematch.catalogue(http, lambda: False,
                             on_partial=lambda initial: partials.append((initial, len(http.calls))))
    assert [(set(page.events), requests) for page, requests in partials] == [
        ({"1010000001", "1010000002"}, 3), ({"1010000003"}, 4)]
    assert [q.get("order") for _, q in http.calls[2:]] == [None, 2.0]
    assert sorted(cat.events) == ["1010000001", "1010000002", "1010000003"]
    assert cat.events["1010000001"].bets == ("900001",)
    assert cat.events["1010000001"].raw_bets == (bet1,)
    assert cat.events["1010000003"].bets == ("900003",) and cat.events["1010000003"].at == 104.0


def test_catalogue_cursor_regression_and_loop_guard():
    ev = _event(eid="1010000001")
    b1 = _box("b1", 1.0, bet_ids=("900001",), event_ids=("1010000001",))
    bet1 = _bet(bid="900001", eid="1010000001")
    p1 = _page([b1], [ev], [bet1], has_more=True)
    http = _Http([_pag_menu(), _empty_page(), p1, json.loads(json.dumps(p1)), _empty_page()])
    cat = prematch.catalogue(http, lambda: False)
    assert len(http.calls) == 4                   # štvrtá stránka sa už nežiada
    assert "/liga: stránkovanie sa zacyklilo (order=1.0)" in cat.gaps
    assert list(cat.events) == ["1010000001"]     # doterajšie dáta ostanú, žiadny hang


def test_catalogue_empty_looping_page_is_gap_not_hang():
    http = _Http([_pag_menu(), _empty_page(),
                  _page([], [], [], has_more=True), _empty_page()])
    cat = prematch.catalogue(http, lambda: False)
    assert len(http.calls) == 3
    assert "/liga: hasMoreBets bez cursora" in cat.gaps


def test_catalogue_does_not_invent_last_box_cursor_or_end():
    event = _event()
    page = _page([_box(), _box("last", order=9.0)], [event], [_bet()], has_more=True)
    missing_cursor = dict(page, boxes=[page["boxes"][0], {"boxId": "last"}])
    missing_end = {k: v for k, v in page.items() if k != "hasMoreBets"}
    for bad, reason in [(missing_cursor, "hasMoreBets bez cursora"), (missing_end, "neplatné hasMoreBets")]:
        http = _Http([_pag_menu(), _empty_page(), bad, _empty_page()])
        cat = prematch.catalogue(http, lambda: False)
        assert not cat.exhausted and f"/liga: {reason}" in cat.gaps
        assert list(cat.events) == [event["sportEventId"]] and len(http.calls) == 3


def test_catalogue_stop_callback_interrupts_between_pages_and_keeps_partial():
    ev1, ev2 = _event(eid="1010000001"), _event(eid="1010000002")
    bet1, bet2 = _bet(bid="900001", eid="1010000001"), _bet(bid="900002", eid="1010000002")
    p1 = _page([_box("b1", 1.0, bet_ids=("900001",), event_ids=("1010000001",))], [ev1],
               [bet1], has_more=True)
    p2 = _page([_box("b2", 2.0, bet_ids=("900002",), event_ids=("1010000002",))], [ev2],
               [bet2], has_more=False)
    calls = {"n": 0}

    def stop():
        calls["n"] += 1
        return calls["n"] >= 3                   # po global + p1 už nie

    http = _Http([_pag_menu(), _empty_page(), p1, p2])
    cat = prematch.catalogue(http, stop)
    assert len(http.calls) == 2 and list(cat.events) == []
    assert "catalogue: stop – katalóg je čiastkový" in cat.gaps


def test_catalogue_stop_before_start_is_error_without_requests():
    http = _Http([_pag_menu()])
    try:
        prematch.catalogue(http, lambda: True)
        raise AssertionError("mal byť OfferError")
    except OfferError as e:
        assert "stop" in str(e)
    assert http.calls == []


# ------------------------------------------------------------------------------- promo, dedup, zlúčenie

def test_catalogue_keeps_special_bets_and_promo_only_event():
    spoffer = _box("superoffer", -3.0, bet_ids=("700001",), event_ids=("1010000009",), special=True)
    spchance = _box("superchance", -2.0, bet_ids=("700002",), event_ids=("1010000010",), special=True)
    normal = _box("bi-1-9-9", 10.0, bet_ids=("700001",), event_ids=("1010000009",))
    ev9, ev10 = _event(eid="1010000009"), _event(eid="1010000010", sport="2")
    bet9, bet10 = _bet(bid="700001", eid="1010000009"), _bet(bid="700002", eid="1010000010")
    http = _Http([_pag_menu(), _empty_page(),
                  _page([spoffer, spchance, normal], [ev9, ev10], [bet9, bet10], has_more=False)])
    cat = prematch.catalogue(http, lambda: False)
    e9 = cat.events["1010000009"]
    assert e9.bets == ("700001",)                 # zdieľaný promo bet patriaci eventu
    assert e9.raw_bets == (bet9,)
    assert e9.special_bets == frozenset({"700001"})   # prišiel aj cez promo box
    assert e9.box_id == "bi-1-9-9"               # normal box má prednosť na detail
    e10 = cat.events["1010000010"]               # promo-only event
    assert e10.box_id == "superchance"           # fallback promo box
    assert e10.bets == ("700002",) and e10.raw_bets == (bet10,)
    assert e10.special_bets == frozenset({"700002"})
    assert e10.event is ev10 and e10.at == 103.0


def test_catalogue_prefers_first_normal_box_and_dedups_native_bet_id():
    normal1 = _box("bi-1-1-1", 5.0, bet_ids=("100001",), event_ids=("1010000001",))
    normal2 = _box("bi-1-2-2", 6.0, bet_ids=("100001", "100002"),
                   event_ids=("1010000001", "1010000002"))
    ev1, ev2 = _event(eid="1010000001"), _event(eid="1010000002")
    bet1, bet2 = _bet(bid="100001", eid="1010000001"), _bet(bid="100002", eid="1010000002")
    page = _page([normal1, normal2], [ev1, ev2], [bet1, bet2, json.loads(json.dumps(bet1))],
                 has_more=False)                  # duplicitný natívny betId v bets[]
    http = _Http([_pag_menu(), _empty_page(), page])
    cat = prematch.catalogue(http, lambda: False)
    e1 = cat.events["1010000001"]
    assert e1.box_id == "bi-1-1-1" and e1.bets == ("100001",) and e1.raw_bets == (bet1,)
    assert cat.events["1010000002"].box_id == "bi-1-2-2"


def test_catalogue_merges_event_seen_on_two_scopes_keeps_last_receipt():
    global_page = _page([_box("superoffer", -3.0, bet_ids=("100001",), event_ids=("1010000001",),
                              special=True)],
                        [_event(eid="1010000001")],
                        [_bet(bid="100001", eid="1010000001")], has_more=False)
    liga_page = _page([_box("bi-1-2-2", 2.0, bet_ids=("100002",), event_ids=("1010000001",))],
                      [_event(eid="1010000001")],
                      [_bet(bid="100002", eid="1010000001")], has_more=False)
    menu = [_menu_item(1, "/liga", 1)]
    http = _Http([_catalogue_body(menu), global_page, liga_page])
    cat = prematch.catalogue(http, lambda: False)
    e = cat.events["1010000001"]
    assert list(e.bets) == ["100001", "100002"]
    assert e.raw_bets == (global_page["bets"][0], liga_page["bets"][0])
    assert e.box_id == "bi-1-2-2" and e.at == 103.0   # normal box z druhej strany, čas poslednej


# ------------------------------------------------------------------------------------------- detail

def test_detail_returns_raw_event_bets_and_receipt_time():
    detail = _load_fixtures()["details"][0]       # 1019828022, Anglicko FA Cup, 25 bets
    http = _Http([detail])
    event, bets, at = prematch.detail(http, "1019828022", "bi-1-802-53")
    assert event["sportEventId"] == "1019828022" and len(bets) == 25 and at == 101.0
    assert http.calls[0] == ("/v1/boxes/extended/sport-event-id",
                             {"boxId": "bi-1-802-53", "hideCollapsedMarkets": "false",
                              "sportEventId": "1019828022"})
    assert bets is detail["bets"] and event is detail["sportEvents"][0]  # žiadna kópia


def test_detail_rejects_mismatched_event_and_foreign_bet():
    detail = _load_fixtures()["details"][0]
    http = _Http([detail])
    try:
        prematch.detail(http, "9999999999", "bi-1-802-53")
        raise AssertionError("mal byť OfferError (iný event)")
    except OfferError as e:
        assert "detail: odpoveď pre iný event" in str(e)
    bad = json.loads(json.dumps(detail))
    bad["bets"][2]["sportEventId"] = "999"
    http2 = _Http([bad])
    try:
        prematch.detail(http2, "1019828022", "bi-1-802-53")
        raise AssertionError("mal byť OfferError (cudzí bet)")
    except OfferError as e:
        assert "detail: bet mimo eventu" in str(e)


def test_detail_errors_reason_only_and_fail_closed():
    http = _Http([_Reply(ok=False, status=503, error="server_error", data=None)])
    try:
        prematch.detail(http, "1019828022", "bi-1-802-53")
        raise AssertionError("mal byť OfferError")
    except OfferError as e:
        assert str(e) == "detail: server_error"  # len reason, žiadny status kód
    http2 = _Http([_Reply(ok=True, data=[], finished_at=5.0)])
    try:
        prematch.detail(http2, "1019828022", "bi-1-802-53")
        raise AssertionError("mal byť OfferError")
    except OfferError as e:
        assert "detail: odpoveď nie je objekt" in str(e)


def test_fixture_details_verbatim_betcount_and_receipt():
    for d in _load_fixtures()["details"]:
        ev = d["sportEvents"][0]
        http = _Http([d])
        event, bets, at = prematch.detail(http, ev["sportEventId"], d["boxes"][0]["boxId"])
        assert event == ev and bets == d["bets"] and at == 101.0
        assert len(bets) == ev["betCount"] == len({b["betId"] for b in bets})


def test_fixture_superchance_detail_exact_promo_box_supported():
    d = _load_fixtures()["details"][3]            # superchance box, event 1015894699
    http = _Http([d])
    event, bets, at = prematch.detail(http, "1015894699", "superchance")
    assert event["participants"] == ["CR Flamengo RJ", "Atlético PR "]
    assert len(bets) == 92 and at == 101.0
    assert http.calls[0][1]["boxId"] == "superchance"


# ------------------------------------------------------------------------------ chyba transportu v cat

def test_catalogue_raises_OfferError_on_failed_init():
    http = _Http([_Reply(ok=False, status=403, error="blocked", data=None)])
    try:
        prematch.catalogue(http, lambda: False)
        raise AssertionError("mal byť OfferError")
    except OfferError as e:
        assert str(e) == "init-data: blocked" and e.blocked


def test_catalogue_raises_OfferError_on_bad_menu_shape():
    http = _Http([_Reply(data={"menu": "nope"})])
    try:
        prematch.catalogue(http, lambda: False)
        raise AssertionError("mal byť OfferError")
    except OfferError as e:
        assert "init-data: menu nie je objekt" in str(e)


def test_catalogue_search_failure_preserves_events_in_other_scopes():
    menu = [_menu_item(1, "/failed", 1), _menu_item(2, "/ok", 2)]
    page = _page([_box()], [_event()], [_bet()], has_more=False)
    http = _Http([_catalogue_body(menu), _empty_page(),
                  _Reply(ok=False, status=502, error="server_error"), page])
    cat = prematch.catalogue(http, lambda: False)
    assert not cat.exhausted and "/failed: search: server_error" in cat.gaps
    assert list(cat.events) == [_event()["sportEventId"]]


def test_catalogue_search_rate_limit_and_refusal_do_not_start_another_scope():
    limited = _Http([_pag_menu(), _Reply(ok=False, status=429, error="rate_limited")])
    cat = prematch.catalogue(limited, lambda: False)
    assert not cat.exhausted and "global: search: rate_limited" in cat.gaps
    assert len(limited.calls) == 2
    refused = _Http([_pag_menu(), _Reply(ok=False, status=403, error="blocked")])
    try:
        prematch.catalogue(refused, lambda: False)
        raise AssertionError("mal byť OfferError")
    except OfferError as e:
        assert e.blocked and str(e) == "global: search: blocked"
    assert len(refused.calls) == 2


# ------------------------------------------------------------------------------- fixtures/HAR replays

def test_fixture_menu_walks_486_leaves_days_and_slugs():
    """Celé menu z fixture: 715 uzlov/486 listov/koreňov 32; dni, slugy a športy sa nesmú stratiť."""
    cat_data = _load_fixtures()["catalogue"]
    leaves = []

    def walk(items):
        for it in items:
            kids = it.get("items") or []
            if kids:
                walk(kids)
            else:
                leaves.append(it["slug"])

    walk(cat_data["menu"]["items"])
    assert len(leaves) == 486 and len(set(leaves)) == 385   # HAR: 486 listov, 385 unikátnych slugov
    http = _Http([_catalogue_body(cat_data["menu"]["items"], days=cat_data["bettingDays"])] +
                 [_page([], [], [], has_more=False)] +           # globálny search
                 [_page([], [], [], has_more=False) for _ in set(leaves)])
    cat = prematch.catalogue(http, lambda: False)
    assert len(http.calls) == 1 + 1 + len(set(leaves))      # init-data + global + každý slug raz
    assert cat.betting_days == tuple(cat_data["bettingDays"])
    assert len(cat.slugs) == 32 and "/futbal" in cat.slugs.values()
    assert all(g.endswith("prázdna stránka") or g.startswith("catalogue: parent/root-only")
               for g in cat.gaps)


def test_fuzz_ingest_non_iterable_fields() -> None:
    events: dict = {}
    gaps: list[str] = []
    prematch._ingest({"boxes": 1.5, "bets": True, "sportEvents": 42}, events, gaps, "/futbal", 1000.0)
    prematch._ingest(
        {"boxes": [{"boxId": "x", "betIds": [{}], "sportEventIds": 99}], "bets": [], "sportEvents": []},
        events, gaps, "/futbal", 1000.0,
    )
    assert events == {}


# ------------------------------------------------------------------------------------------- run

def run() -> None:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
    print(f"NikeSK prematch klient: OK – {len(tests)} testov")


if __name__ == "__main__":
    run()
