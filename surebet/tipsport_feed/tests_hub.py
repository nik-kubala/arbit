"""Regresie izolácie kariet receivera; iba lokálne zaznamenané športové dáta."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path

from .hub import FeedReceiver
from ..providers.tipsport_sk_live import parse_snapshot

FIXTURES = Path(__file__).resolve().parent / "fixtures"


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _body(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _send(rx, clock, tab, generation, path, mode, messages, instance="worker-a"):
    return rx.accept({"protocol": 2, "client": {"instance": instance, "version": "0.2.0"},
                      "source": {"tab_id": tab, "generation": generation, "path": path, "mode": mode},
                      "messages": [{"at": clock(), **m} for m in messages]})


def _detail(rx, clock, tab=2, generation=1, instance="worker-a"):
    return _send(rx, clock, tab, generation, "/kurzy/zapas/hadzana-viborg-esbjerg/8424987", "prematch", [
        {"seq": 1, "type": "attached"},
        {"seq": 2, "type": "rest", "endpoint": "detail", "status": 200,
         "request_path": "/rest/offer/v3/matches/8424987", "started_at": clock() - 0.1,
         "body": _body("prematch/match_detail_8424987.json")},
    ], instance)


def _live(rx, clock, tab=1):
    entities, odds = _body("entities_snapshot.json"), _body("odds_snapshot.json")
    return _send(rx, clock, tab, 1, "/live", "live", [
        {"seq": 1, "type": "attached", "path": "/live"},
        {"seq": 2, "type": "ws_open", "socket": "socket-one"},
        {"seq": 3, "type": "rest", "endpoint": "entities", "status": 200, "body": entities},
        {"seq": 4, "type": "rest", "endpoint": "odds", "status": 200, "body": odds},
        {"seq": 5, "type": "ws_event", "socket": "socket-one",
         "frame": '42/LEIsk,' + json.dumps(["LE", {"version": entities["patches"][0]["version"] + 1, "patch": []}])},
        {"seq": 6, "type": "ws_event", "socket": "socket-one",
         "frame": '42/LMEGIsk,' + json.dumps(["LMEG", {"version": odds["patches"][0]["version"] + 1, "patch": []}])},
    ])


def _selections(snapshot):
    return {s["opp_id"]: s["odd"] for m in snapshot["matches"] for market in m["markets"] for s in market["selections"]}


def _test_concurrent_sources_and_expiry():
    clock = _Clock()
    rx = FeedReceiver(clock=clock)
    rx.start()
    try:
        _live(rx, clock)
        _detail(rx, clock)
        rx.wait_idle()
        assert rx.snapshot_json()["usable"]
        observed = _selections(rx.prematch_json())
        assert observed[2766116577] == 7.1 and observed[2766116568] == 2.06
        assert not rx.prematch_json()["usable"]
        assert parse_snapshot(rx.prematch_json(), {"soccer", "handball"}) == []
        # Ping inej karty nesmie predĺžiť život detailu bez kontaktu z jeho vlastného zdroja.
        clock.now += 10
        _send(rx, clock, 1, 1, "/live", "live", [{"seq": 7, "type": "heartbeat", "attached": True, "socket_open": True}])
        clock.now += 6
        _send(rx, clock, 1, 1, "/live", "live", [{"seq": 8, "type": "heartbeat", "attached": True, "socket_open": True}])
        rx.wait_idle()
        assert rx.snapshot_json()["usable"]
        assert not _selections(rx.prematch_json())
    finally:
        rx.stop()


def _test_navigation_and_retired_instances():
    clock = _Clock()
    rx = FeedReceiver(clock=clock)
    rx.start()
    path = "/kurzy/zapas/hadzana-viborg-esbjerg/8424987"
    try:
        _detail(rx, clock)
        assert _selections(rx.prematch_json())[2766116577] == 7.1
        _send(rx, clock, 2, 2, "/kurzy/hadzana-20", "prematch", [{"seq": 1, "type": "attached"}])
        assert not _selections(rx.prematch_json())
        # Dobehnutá odpoveď starej generácie nesmie znovu aktivovať detail.
        _send(rx, clock, 2, 1, path, "prematch", [{"seq": 3, "type": "rest", "endpoint": "detail", "status": 200,
              "request_path": "/rest/offer/v3/matches/8424987", "body": _body("prematch/match_detail_8424987.json")}])
        assert not _selections(rx.prematch_json())
        _send(rx, clock, 3, 1, "/kurzy", "prematch", [{"seq": 1, "type": "attached"}], instance="worker-b")
        _detail(rx, clock, tab=4, generation=10, instance="worker-a")
        assert not _selections(rx.prematch_json())
        assert all(s["path"] != path for s in rx.status()["sources"])
    finally:
        rx.stop()


def _test_source_gap_detach_and_catalogue():
    clock = _Clock()
    rx = FeedReceiver(clock=clock)
    rx.start()
    path = "/kurzy/zapas/hadzana-viborg-esbjerg/8424987"
    try:
        _live(rx, clock)
        _detail(rx, clock)
        _send(rx, clock, 3, 1, "/kurzy", "prematch", [
            {"seq": 1, "type": "attached"},
            {"seq": 2, "type": "rest", "endpoint": "sports", "status": 200,
             "request_path": "/rest/offer/v6/sports", "body": _body("prematch/sports_tree_snapshot.json")},
        ])
        before_catalogue = rx.catalog_json()["captured_at"]
        _send(rx, clock, 2, 1, path, "prematch", [{"seq": 4, "type": "heartbeat", "attached": True}])
        rx.wait_idle()
        assert rx.snapshot_json()["usable"]
        detail_status = next(s for s in rx.status()["sources"] if s["tab_id"] == 2)
        assert detail_status["status"] == "STALE"
        assert rx.catalog_json()["captured_at"] == before_catalogue
        _send(rx, clock, 2, 1, path, "prematch", [{"seq": 5, "type": "detached"}])
        rx.wait_idle()
        assert not _selections(rx.prematch_json())
        assert rx.snapshot_json()["usable"]
    finally:
        rx.stop()


def _test_repeated_live_contact_loss():
    clock = _Clock()
    rx = FeedReceiver(clock=clock)
    rx.start()
    try:
        _live(rx, clock)
        rx.wait_idle()
        assert rx.snapshot_json()["usable"]
        clock.now += 16
        entities, odds = _body("entities_snapshot.json"), _body("odds_snapshot.json")
        for body in (entities, odds):
            body["patches"][0]["version"] += 2
        _send(rx, clock, 1, 1, "/live", "live", [
            {"seq": 7, "type": "rest", "endpoint": "entities", "status": 200, "body": entities},
            {"seq": 8, "type": "rest", "endpoint": "odds", "status": 200, "body": odds},
            {"seq": 9, "type": "ws_event", "socket": "socket-one",
             "frame": '42/LEIsk,' + json.dumps(["LE", {"version": entities["patches"][0]["version"] + 1, "patch": []}])},
            {"seq": 10, "type": "ws_event", "socket": "socket-one",
             "frame": '42/LMEGIsk,' + json.dumps(["LMEG", {"version": odds["patches"][0]["version"] + 1, "patch": []}])},
        ])
        rx.wait_idle()
        assert rx.snapshot_json()["usable"]
        clock.now += 16
        _send(rx, clock, 1, 1, "/live", "live", [
            {"seq": 11, "type": "heartbeat", "attached": True, "socket_open": True},
        ])
        rx.wait_idle()
        assert not rx.snapshot_json()["usable"]
    finally:
        rx.stop()


def _test_live_spa_keeps_versioned_state_but_reconfirms_transport():
    clock = _Clock()
    rx = FeedReceiver(clock=clock)
    rx.start()
    try:
        _live(rx, clock)
        rx.wait_idle()
        before = rx.snapshot_json()
        versions = {kind: version + 1 for kind, version in before["versions"].items()}
        _send(rx, clock, 1, 2, "/live/futbal", "live", [
            {"seq": 1, "type": "attached"},
            {"seq": 2, "type": "ws_open", "socket": "socket-one"},
            {"seq": 3, "type": "ws_event", "socket": "socket-one",
             "frame": '42/LEIsk,' + json.dumps(["LE", {"version": versions["LE"], "patch": []}])},
            {"seq": 4, "type": "ws_event", "socket": "socket-one",
             "frame": '42/LMEGIsk,' + json.dumps(["LMEG", {"version": versions["LMEG"], "patch": []}])},
        ])
        rx.wait_idle()
        after = rx.snapshot_json()
        assert after["usable"] and after["versions"] == versions
        assert _selections(after) == _selections(before)
        _send(rx, clock, 1, 1, "/live", "live", [
            {"seq": 7, "type": "frame_error", "socket": "socket-one", "error": "opustená navigácia"},
        ])
        rx.wait_idle()
        assert rx.snapshot_json()["usable"] and rx.snapshot_json()["versions"] == versions
    finally:
        rx.stop()


def _test_top_on_detail_tab_does_not_gain_detail_priority():
    clock = _Clock()
    rx = FeedReceiver(clock=clock)
    rx.start()
    detail_path = "/kurzy/zapas/hadzana-viborg-esbjerg/8424987"
    offer = _body("prematch/offers/competition_9703.json")
    native_match = next(match for annual in offer["offerSuperSports"][0]["tabs"][0]["offerCompetitionAnnuals"]
                        for match in annual["matches"] if match["id"] == 8424987)
    top = {"matches": [deepcopy(native_match)], "opportunitySelectionSource": {"sourceForAll": "TOP_MATCHES"}}
    top["matches"][0]["oppRows"][0]["oppsTab"][0]["odd"] = 8.0
    try:
        _send(rx, clock, 2, 1, detail_path, "prematch", [
            {"seq": 1, "type": "attached"},
            {"seq": 2, "type": "rest", "endpoint": "top", "status": 200,
             "request_path": "/rest/offer/v1/matches/top", "body": top},
        ])
        clock.now += 1
        _send(rx, clock, 3, 1, "/kurzy/hadzana-20", "prematch", [
            {"seq": 1, "type": "attached"},
            {"seq": 2, "type": "rest", "endpoint": "offer", "status": 200,
             "request_path": "/rest/offer/v2/offer", "body": offer},
        ])
        assert _selections(rx.prematch_json())[2766116577] == 7.1
        match = next(m for m in rx.prematch_json()["matches"] if m["match_id"] == 8424987)
        market = next(m for m in match["markets"] if m["event_id"] == 2295367321)
        assert (market["source"]["endpoint"], market["source"]["tab_id"]) == ("offer", 3)

        # Len skutočná detailová odpoveď má prednosť pred neskoršou prehľadovou cenou.
        detail = _body("prematch/match_detail_8424987.json")
        cell = next(cell for table in detail["match"]["eventTables"] for box in table["boxes"]
                    for cell in box["cells"] if cell["id"] == 2766116577)
        cell["odd"] = 6.5
        clock.now += 1
        _send(rx, clock, 2, 1, detail_path, "prematch", [
            {"seq": 3, "type": "rest", "endpoint": "detail", "status": 200,
             "request_path": "/rest/offer/v3/matches/8424987", "body": detail},
        ])
        clock.now += 1
        _send(rx, clock, 3, 1, "/kurzy/hadzana-20", "prematch", [
            {"seq": 3, "type": "rest", "endpoint": "offer", "status": 200,
             "request_path": "/rest/offer/v2/offer", "body": offer},
        ])
        assert _selections(rx.prematch_json())[2766116577] == 6.5
        match = next(m for m in rx.prematch_json()["matches"] if m["match_id"] == 8424987)
        market = next(m for m in match["markets"] if m["event_id"] == 2295367321)
        assert (market["source"]["endpoint"], market["source"]["tab_id"]) == ("detail", 2)
    finally:
        rx.stop()


def _test_tab_views_keep_independent_prices_and_states():
    clock = _Clock()
    rx = FeedReceiver(clock=clock)
    rx.start()
    offer_a = _body("prematch/offers/competition_9703.json")
    offer_b = deepcopy(offer_a)
    for annual in offer_b["offerSuperSports"][0]["tabs"][0]["offerCompetitionAnnuals"]:
        for match in annual["matches"]:
            for row in match["oppRows"]:
                for cell in row["oppsTab"]:
                    if cell["id"] == 2766116577:
                        cell["odd"] = 8.5
    try:
        _send(rx, clock, 1, 1, "/kurzy/hadzana-20", "prematch", [
            {"seq": 1, "type": "attached"},
            {"seq": 2, "type": "rest", "endpoint": "offer", "status": 200,
             "request_path": "/rest/offer/v2/offer", "body": offer_a},
        ])
        clock.now += 1
        _send(rx, clock, 2, 1, "/kurzy/hadzana-20", "prematch", [
            {"seq": 1, "type": "attached"},
            {"seq": 2, "type": "rest", "endpoint": "offer", "status": 200,
             "request_path": "/rest/offer/v2/offer", "body": offer_b},
        ])
        assert _selections(rx.prematch_json())[2766116577] == 8.5
        assert _selections(rx.prematch_json(tab_id=1))[2766116577] == 7.1
        assert _selections(rx.prematch_json(tab_id=2))[2766116577] == 8.5
        assert {tab["tab_id"] for tab in rx.prematch_json(tab_id=1)["tabs"]} == {1, 2}
        missing = rx.prematch_json(tab_id=999)
        assert missing["status"] == "DISCONNECTED" and missing["matches"] == []

        # Chybná odpoveď jednej karty nesmie prepísať jej pohľad cenami zdravej karty.
        _send(rx, clock, 1, 1, "/kurzy/hadzana-20", "prematch", [
            {"seq": 3, "type": "rest", "endpoint": "offer", "status": 200, "body": {}},
        ])
        stale = rx.prematch_json(tab_id=1)
        assert stale["status"] == "STALE" and stale["matches"] == []
        assert _selections(rx.prematch_json(tab_id=2))[2766116577] == 8.5
        clock.now += 10
        _send(rx, clock, 2, 1, "/kurzy/hadzana-20", "prematch", [
            {"seq": 3, "type": "heartbeat", "attached": True},
        ])
        clock.now += 6
        _send(rx, clock, 2, 1, "/kurzy/hadzana-20", "prematch", [
            {"seq": 4, "type": "heartbeat", "attached": True},
        ])
        assert rx.prematch_json(tab_id=1)["status"] == "DISCONNECTED"
        # Zatvorenie vybranej karty nesmie potichu prepnúť výsledok na inú.
        _send(rx, clock, 1, 1, "/kurzy/hadzana-20", "prematch", [
            {"seq": 4, "type": "detached"},
        ])
        closed = rx.prematch_json(tab_id=1)
        assert closed["status"] == "DISCONNECTED" and closed["matches"] == []
        assert {tab["tab_id"] for tab in closed["tabs"]} == {2}
        assert _selections(rx.prematch_json(tab_id=2))[2766116577] == 8.5
    finally:
        rx.stop()


def _test_detail_subview_matches_only_selected_match():
    clock = _Clock()
    rx = FeedReceiver(clock=clock)
    rx.start()
    path = "/kurzy/zapas/hadzana-viborg-esbjerg/8424987/co-sa-tipuje"
    try:
        _send(rx, clock, 1, 1, path, "prematch", [
            {"seq": 1, "type": "attached"},
            {"seq": 2, "type": "rest", "endpoint": "detail", "status": 200,
             "request_path": "/rest/offer/v3/matches/8424987", "body": _body("prematch/match_detail_8424987.json")},
        ])
        assert _selections(rx.prematch_json())[2766116568] == 2.06
        assert sum(len(market["selections"]) for match in rx.prematch_json()["matches"]
                   for market in match["markets"]) == 40
        # Platné telo iného zápasu na tej istej karte nesmie prejsť ako vybraný detail.
        _send(rx, clock, 1, 2, "/kurzy/zapas/iny-zapas/999/co-sa-tipuje", "prematch", [
            {"seq": 1, "type": "attached"},
            {"seq": 2, "type": "rest", "endpoint": "detail", "status": 200,
             "request_path": "/rest/offer/v3/matches/8424987", "body": _body("prematch/match_detail_8424987.json")},
        ])
        assert rx.prematch_json()["matches"] == []
    finally:
        rx.stop()


def _test_tab_keeps_observed_match_without_quotes():
    clock = _Clock()
    rx = FeedReceiver(clock=clock)
    rx.start()
    offer = _body("prematch/offers/competition_9703.json")
    for annual in offer["offerSuperSports"][0]["tabs"][0]["offerCompetitionAnnuals"]:
        for match in annual["matches"]:
            if match["id"] == 8424987:
                match["oppRows"] = []
    try:
        _send(rx, clock, 1, 1, "/kurzy/hadzana-20", "prematch", [
            {"seq": 1, "type": "attached"},
            {"seq": 2, "type": "rest", "endpoint": "offer", "status": 200,
             "request_path": "/rest/offer/v2/offer", "body": offer},
        ])
        for snapshot in (rx.prematch_json(), rx.prematch_json(tab_id=1)):
            match = next((m for m in snapshot["matches"] if m["match_id"] == 8424987), None)
            assert match is not None, "pozorovaný zápas bez kurzov sa nesmie stratiť"
            assert match["name"] == "Viborg Ž - Esbjerg Ž" and match["markets"] == []
            assert 2766116577 not in _selections(snapshot)
    finally:
        rx.stop()


def run():
    _test_concurrent_sources_and_expiry()
    _test_navigation_and_retired_instances()
    _test_source_gap_detach_and_catalogue()
    _test_repeated_live_contact_loss()
    _test_live_spa_keeps_versioned_state_but_reconfirms_transport()
    _test_top_on_detail_tab_does_not_gain_detail_priority()
    _test_tab_views_keep_independent_prices_and_states()
    _test_detail_subview_matches_only_selected_match()
    _test_tab_keeps_observed_match_without_quotes()
    print("Tipsport viac-kartový receiver: testy prešli")


if __name__ == "__main__":
    run()
