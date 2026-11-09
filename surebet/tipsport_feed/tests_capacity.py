"""Merací režim kapacity: kanál /ingest-measure, izolácia od LIVE a stavy testovacích zápasov.

Všetko offline z balíkových fixtures a syntetických meracích správ; spúšťa sa v surebet.tests.
"""
from __future__ import annotations

import json
import logging
import tempfile
from pathlib import Path

from .hub import FeedReceiver

FIXTURES = Path(__file__).resolve().parent / "fixtures"
DETAIL_PATH = "/kurzy/zapas/hadzana-viborg-esbjerg/8424987"


class _Clock:
    def __init__(self, now=100.0):
        self.now = now

    def __call__(self):
        return self.now


def _body(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _send(rx, clock, tab, generation, path, mode, messages, instance="worker-a"):
    return rx.accept({"protocol": 2, "client": {"instance": instance, "version": "0.3.0"},
                      "source": {"tab_id": tab, "generation": generation, "path": path, "mode": mode},
                      "messages": [{"at": clock(), **m} for m in messages]})


def _measure(rx, clock, tab, generation, path, mode, messages, instance="worker-a"):
    return rx.accept_measure({"protocol": 2, "client": {"instance": instance, "version": "0.3.0"},
                              "source": {"tab_id": tab, "generation": generation, "path": path, "mode": mode},
                              "messages": [{"at": clock(), **m} for m in messages]})


def _live(rx, clock, tab=1, generation=1, instance="worker-a"):
    entities, odds = _body("entities_snapshot.json"), _body("odds_snapshot.json")
    return _send(rx, clock, tab, generation, "/live", "live", [
        {"seq": 1, "type": "attached", "path": "/live"},
        {"seq": 2, "type": "ws_open", "socket": "socket-one"},
        {"seq": 3, "type": "rest", "endpoint": "entities", "status": 200, "body": entities},
        {"seq": 4, "type": "rest", "endpoint": "odds", "status": 200, "body": odds},
        {"seq": 5, "type": "ws_event", "socket": "socket-one",
         "frame": '42/LEIsk,' + json.dumps(["LE", {"version": entities["patches"][0]["version"] + 1, "patch": []}])},
        {"seq": 6, "type": "ws_event", "socket": "socket-one",
         "frame": '42/LMEGIsk,' + json.dumps(["LMEG", {"version": odds["patches"][0]["version"] + 1, "patch": []}])},
    ], instance)


def _detail(rx, clock, tab=2, generation=1, instance="worker-a"):
    return _send(rx, clock, tab, generation, DETAIL_PATH, "prematch", [
        {"seq": 1, "type": "attached"},
        {"seq": 2, "type": "rest", "endpoint": "detail", "status": 200,
         "request_path": "/rest/offer/v3/matches/8424987", "started_at": clock() - 0.1,
         "body": _body("prematch/match_detail_8424987.json")},
    ], instance)


def _source(rx, tab):
    return next(s for s in rx.capacity_json()["sources"] if s["tab_id"] == tab)


def _test_measure_naming_and_counters():
    clock = _Clock()
    rx = FeedReceiver(clock=clock)
    rx.start()
    try:
        _live(rx, clock)
        rx.wait_idle()
        assert rx.snapshot_json()["usable"]
        live_before = rx.snapshot_json()
        _measure(rx, clock, 1, 1, "/live", "live", [
            {"seq": 1, "type": "measure_start", "version": "0.3.0"},
            {"seq": 2, "type": "ns_seen", "namespace": "LEIsk", "direction": "received", "kind": "connect", "socket": "socket-one"},
            {"seq": 3, "type": "ns_seen", "namespace": "MID8737430sk", "direction": "sent", "kind": "connect", "socket": "socket-one"},
            {"seq": 4, "type": "ns_join", "namespace": "MID8737430sk", "event": "JOIN_ROOM", "room": "ODDS", "socket": "socket-one"},
            {"seq": 5, "type": "rest_status", "request_path": "/rest/offer/v1/mock-denied", "status": 403},
            {"seq": 6, "type": "ws_refused", "request_path": "/socket.io/", "error": "net::ERR_FAILED"},
        ])
        _send(rx, clock, 1, 1, "/live", "live", [
            {"seq": 7, "type": "heartbeat", "attached": True, "socket_open": True, "measure": {
                "active": True,
                "ns": {"LEIsk": {"rx": 89, "tx": 1, "events": {"LE": 89}, "last": clock()},
                       "MID8737430sk": {"rx": 9, "tx": 2, "events": {"UO": 9}, "last": clock()},
                       "LMSID8737430sk": {"rx": 2, "tx": 1, "events": {"LSCBE": 2}, "last": clock()}},
                "joins": {"MID8737430sk": {"event": "JOIN_ROOM", "room": "ODDS", "count": 1, "last": clock()}},
                "ws": {"open": 2, "closed": 1, "errors": 0, "refused": 1},
                "http": {"403": 1, "429": 0, "4xx": 0, "5xx": 0},
                "frames": {"rx": 100, "tx": 4},
                "events": {"UO": 9, "LE": 89, "LSCBE": 2},
                "uo": 0, "lm": 0, "test": {},
            }},
        ])
        rx.wait_idle()
        capacity = rx.capacity_json()
        assert capacity["enabled"] and capacity["measured"], capacity
        session = capacity["session"]
        assert session["join_requested"] == 1, session
        assert session["joins_by_room"] == {"ODDS": 1}, session
        assert session["rooms_with_observed_updates"] == 2, session
        assert session["distinct_match_rooms"] == 1, session
        assert session["namespaces_active"] == 3 and session["namespaces_distinct"] == 3, session
        assert session["namespaces_by_class"] == {"live": 1, "lmsid": 1, "mid": 1}, session
        assert session["ws"] == {"open": 2, "closed": 1, "errors": 0, "refused": 1}, session
        assert session["reconnects"] == 1 and session["http"]["403"] == 1, session
        assert session["measure_lost"] == 0
        source = _source(rx, 1)
        assert source["namespaces"]["MID8737430sk"]["class"] == "mid"
        assert source["namespaces"]["MID8737430sk"]["rx"] == 9
        assert source["namespaces"]["MID8737430sk"]["connects"] == 1
        assert source["http_log"] == [{"at": 100.0, "request_path": "/rest/offer/v1/mock-denied", "status": 403}]
        assert source["errors"] and "odmietnut" in source["errors"][0]["message"]
        # Meranie nesmie zmeniť potvrdené LIVE dáta ani pridať chybu živého parsera.
        assert rx.snapshot_json() == live_before
        assert rx.status()["status"] == "CONNECTED"
        assert not any("merac" in e["message"] for e in rx.status()["errors"])
    finally:
        rx.stop()


def _test_measure_gap_only_affects_measure():
    clock = _Clock()
    rx = FeedReceiver(clock=clock)
    rx.start()
    try:
        _live(rx, clock)
        rx.wait_idle()
        _measure(rx, clock, 1, 1, "/live", "live", [
            {"seq": 1, "type": "measure_start", "version": "0.3.0"},
            {"seq": 2, "type": "ns_seen", "namespace": "MID8737430sk", "direction": "received", "kind": "connect"},
        ])
        clock.now += 1
        _measure(rx, clock, 1, 1, "/live", "live", [
            {"seq": 5, "type": "ns_join", "namespace": "MID8737430sk", "event": "JOIN_ROOM", "room": "ODDS"},
        ])
        rx.wait_idle()
        capacity = rx.capacity_json()
        assert capacity["session"]["measure_lost"] == 2, capacity["session"]
        assert rx.snapshot_json()["usable"] and rx.status()["status"] == "CONNECTED"
        assert rx.status()["unconfirmed"] == []
        source = _source(rx, 1)
        assert source["lost"] == 2 and source["joins"][0]["count"] == 0
    finally:
        rx.stop()


def _test_test_match_incomplete_and_generation_carry():
    clock = _Clock()
    rx = FeedReceiver(clock=clock)
    rx.start()
    try:
        _live(rx, clock)
        rx.wait_idle()
        body = _body("live_detail_patches.json")
        _measure(rx, clock, 1, 1, "/live", "live", [
            {"seq": 1, "type": "measure_start", "version": "0.3.0"},
            {"seq": 2, "type": "rest_measure", "endpoint": "lm", "match_id": 8736661, "status": 200,
             "request_path": "/rest/offer/v3/live/matches/8736661/patches", "started_at": clock() - 0.2, "body": body},
            {"seq": 3, "type": "ws_test", "match_id": 8736661, "namespace": "MID8736661sk", "event": "UO",
             "frame": '42/MID8736661sk,' + json.dumps(["UO", [{"oppId": 2767577023, "odd": 1.10}, {"oppId": 999999999, "odd": 1.5}]])},
        ])
        rx.wait_idle()
        test = _source(rx, 1)["test_matches"][0]
        assert test["state"] == "INCOMPLETE", test
        assert test["unknown_count"] == 1 and test["unknown_opps"] == [999999999]
        assert test["known_opps"] == 9 and test["uo_opps"] == 2
        assert test["snapshots"][0]["cells"] == 9 and test["snapshots"][0]["active_cells"] == 8
        assert test["snapshots"][0]["tables"] == 4 and test["snapshots"][0]["version"] == 100
        tables = {entry["name"]: entry for entry in test["tables"]}
        assert tables["Víťaz zápasu"]["updated"] == 1, tables
        assert tables["Rohy - počet"]["updated"] == 0, tables
        assert test["lm_messages"] == 1 and test["uo_messages"] == 1 and test["uo_entries"] == 2
        _send(rx, clock, 1, 2, "/live/zapas/mock-test/8736661", "live", [
            {"seq": 7, "type": "attached", "path": "/live/zapas/mock-test/8736661"},
        ])
        rx.wait_idle()
        test = _source(rx, 1)["test_matches"][0]
        assert test["state"] == "INCOMPLETE" and test["lm_messages"] == 1, test
        assert test["unknown_count"] == 1
    finally:
        rx.stop()


def _test_test_match_current_and_drift():
    clock = _Clock()
    rx = FeedReceiver(clock=clock)
    rx.start()
    try:
        _live(rx, clock)
        rx.wait_idle()
        body = _body("live_detail_patches.json")
        control = json.loads(json.dumps(body))
        tables = {table["name"]: table for table in control["matchPatches"]["patches"][0]["value"]["eventTables"]}
        tables["Víťaz zápasu"]["boxes"][0]["cells"][0]["odd"] = 1.10
        tables["Rohy - počet"]["boxes"][0]["cells"][0]["odd"] = 1.70
        _measure(rx, clock, 1, 1, "/live", "live", [
            {"seq": 1, "type": "measure_start", "version": "0.3.0"},
            {"seq": 2, "type": "rest_measure", "endpoint": "lm", "match_id": 8736661, "status": 200,
             "request_path": "/rest/offer/v3/live/matches/8736661/patches", "started_at": clock() - 0.2, "body": body},
            {"seq": 3, "type": "ws_test", "match_id": 8736661, "namespace": "MID8736661sk", "event": "UO",
             "frame": '42/MID8736661sk,' + json.dumps(["UO", [{"oppId": 2767577023, "odd": 1.10}]])},
        ])
        rx.wait_idle()
        test = _source(rx, 1)["test_matches"][0]
        assert test["state"] == "FULL", test  # prvá snímka ešte nekontroluje kontinuitu
        assert test["unknown_count"] == 0 and test["drift"] is None
        covered = json.loads(json.dumps(body))
        covered["matchPatches"]["patches"][0]["value"]["eventTables"][0]["boxes"][0]["cells"][0]["odd"] = 1.10
        _measure(rx, clock, 1, 1, "/live", "live", [
            {"seq": 4, "type": "rest_measure", "match_id": 8736661, "status": 200, "body": covered},
        ])
        assert _source(rx, 1)["test_matches"][0]["state"] == "CURRENT"
        _measure(rx, clock, 1, 1, "/live", "live", [{"seq": 5, "type": "measure_stop"}])
        assert _source(rx, 1)["test_matches"][0]["state"] == "FULL"
        _measure(rx, clock, 1, 1, "/live", "live", [{"seq": 6, "type": "measure_start"}])
        _measure(rx, clock, 1, 1, "/live", "live", [
            {"seq": 7, "type": "rest_measure", "endpoint": "lm", "match_id": 8736661, "status": 200,
             "request_path": "/rest/offer/v3/live/matches/8736661/patches", "started_at": clock() - 0.1, "body": control},
        ])
        rx.wait_idle()
        test = _source(rx, 1)["test_matches"][0]
        assert test["state"] == "DRIFT", test
        assert test["drift"] == {"changed": 2, "covered": 1, "missed_count": 1, "missed": [2768000001]}, test["drift"]
    finally:
        rx.stop()


def _test_prematch_tab_measurement():
    clock = _Clock()
    rx = FeedReceiver(clock=clock)
    rx.start()
    try:
        _live(rx, clock)
        _detail(rx, clock)
        rx.wait_idle()
        _measure(rx, clock, 2, 1, DETAIL_PATH, "prematch", [
            {"seq": 1, "type": "measure_start", "version": "0.3.0"},
            {"seq": 2, "type": "ns_seen", "namespace": "MID8424987sk", "direction": "sent", "kind": "connect"},
            {"seq": 3, "type": "ns_join", "namespace": "MID8424987sk", "event": "JOIN_ROOM", "room": "ODDS"},
            {"seq": 4, "type": "ns_seen", "namespace": "S1234abcd-ef56", "direction": "sent", "kind": "connect"},
        ])
        _send(rx, clock, 2, 1, DETAIL_PATH, "prematch", [
            {"seq": 3, "type": "heartbeat", "attached": True, "measure": {
                "active": True,
                "ns": {"MID8424987sk": {"rx": 5, "tx": 2, "events": {"ODD": 5}, "last": clock()}},
                "joins": {"MID8424987sk": {"event": "JOIN_ROOM", "room": "ODDS", "count": 1, "last": clock()}},
                "ws": {"open": 1, "closed": 0, "errors": 0, "refused": 0},
                "http": {"403": 0, "429": 0, "4xx": 0, "5xx": 0},
                "frames": {"rx": 6, "tx": 3}, "events": {"ODD": 5}, "uo": 0, "lm": 0, "test": {},
            }},
        ])
        rx.wait_idle()
        capacity = rx.capacity_json()
        assert capacity["enabled"]
        assert [s["tab_id"] for s in capacity["sources"]] == [2], capacity["sources"]
        source = _source(rx, 2)
        assert source["mode"] == "prematch" and source["namespaces"]["MID8424987sk"]["rx"] == 5
        assert source["namespaces"]["S1234abcd-ef56"]["class"] == "session"
        assert capacity["session"]["join_requested"] == 1
        assert capacity["session"]["rooms_with_observed_updates"] == 1
        assert rx.status()["status"] == "CONNECTED"
    finally:
        rx.stop()


def _test_measure_channel_validation_and_record():
    clock = _Clock()
    rx = FeedReceiver(clock=clock)
    rx.start()
    try:
        _live(rx, clock)
        rx.wait_idle()
        try:
            rx.accept_measure({"protocol": 1, "client": {"instance": "x"}, "source": {}, "messages": []})
            raise AssertionError("neplatný protokol musí odmietnuť")
        except ValueError:
            pass
        assert _measure(rx, clock, 1, 1, "/live", "live", [], instance="worker-b")["ignored"] is True
        assert _measure(rx, clock, 1, 9, "/live", "live", [{"seq": 1, "type": "ns_seen", "namespace": "MID1sk"}])["ignored"] is True
        assert not rx.capacity_json()["measured"]
        first = _measure(rx, clock, 1, 1, "/live", "live", [
            {"seq": 1, "type": "measure_start", "version": "0.3.0"},
            {"seq": 2, "type": "ns_seen", "namespace": "MID8737430sk", "direction": "received", "kind": "connect"},
        ])
        assert first["ok"] and first["ack"] == 2
        assert _measure(rx, clock, 1, 1, "/live", "live", [
            {"seq": 2, "type": "ns_seen", "namespace": "MID8737430sk", "direction": "received", "kind": "connect"},
        ])["ack"] == 2
        source = _source(rx, 1)
        assert source["namespaces"]["MID8737430sk"]["connects"] == 1
        _measure(rx, clock, 1, 1, "/live", "live", [{"seq": 3, "type": "neznamy"}])
        assert "neznáma meracia správa neznamy" in _source(rx, 1)["errors"][0]["message"]
    finally:
        rx.stop()
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "record.jsonl"
        clock = _Clock()
        rx = FeedReceiver(clock=clock, record_path=str(path))
        rx.start()
        try:
            _live(rx, clock)
            _measure(rx, clock, 1, 1, "/live", "live", [{"seq": 1, "type": "measure_start", "version": "0.3.0"}])
            rx.wait_idle()
        finally:
            rx.stop()
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        measure_rows = [row for row in rows if row.get("channel") == "measure"]
        assert len(measure_rows) == 1 and measure_rows[0]["message"]["type"] == "measure_start"
        assert any(row.get("message", {}).get("type") == "attached" for row in rows)


def _test_heartbeat_merge_keeps_maxima():
    clock = _Clock()
    rx = FeedReceiver(clock=clock)
    rx.start()
    try:
        _live(rx, clock)
        rx.wait_idle()

        def heartbeat(seq, measure):
            _send(rx, clock, 1, 1, "/live", "live", [{"seq": seq, "type": "heartbeat", "attached": True, "socket_open": True, "measure": measure}])

        heartbeat(7, {"active": True,
                      "ws": {"open": 3},
                      "joins": {"MID8737430sk": {"event": "JOIN_ROOM", "room": "ODDS", "count": 2, "last": clock()}},
                      "ns": {"MID8737430sk": {"rx": 7, "events": {"UO": 7}, "last": clock()}},
                      "frames": {"rx": 10}, "events": {"UO": 7}, "uo": 3, "lm": 1,
                      "uo_last": 99.5, "lm_last": 98.5,
                      "test": {"8736661": {"uo": 3, "lm": 1, "uo_last": 99.5, "lm_last": 98.5}}})
        clock.now += 5
        heartbeat(8, {"active": True,
                      "ws": {"open": 2},
                      "joins": {"MID8737430sk": {"count": 1}},
                      "ns": {"MID8737430sk": {"rx": 5, "events": {"UO": 5}}},
                      "frames": {"rx": 4}, "events": {"UO": 5}, "uo": 2, "lm": 0,
                      "uo_last": 90.0, "lm_last": 91.0,
                      "test": {"8736661": {"uo": 2, "lm": 0, "uo_last": 90.0, "lm_last": 91.0}}})
        rx.wait_idle()
        source = _source(rx, 1)
        assert source["ws"]["open"] == 3 and source["joins"][0]["count"] == 2
        assert source["namespaces"]["MID8737430sk"]["rx"] == 7
        assert source["frames"]["rx"] == 10 and source["events"]["UO"] == 7
        assert source["uo"] == 3 and source["lm"] == 1
        assert source["uo_last_at"] == 99.5 and source["lm_last_at"] == 98.5
        test = source["test_matches"][0]
        assert test["state"] == "NO_SNAPSHOT"
        assert test["uo_messages"] == 3 and test["lm_messages"] == 1
        assert test["uo_last_at"] == 99.5 and test["lm_last_at"] == 98.5
    finally:
        rx.stop()



def _test_heartbeat_junk_measure_block_is_ignored():
    clock = _Clock()
    rx = FeedReceiver(clock=clock)
    rx.start()
    try:
        _live(rx, clock)
        rx.wait_idle()
        resp = _send(rx, clock, 1, 1, "/live", "live", [
            {"seq": 7, "type": "heartbeat", "attached": True, "socket_open": True,
             "measure": {"active": True, "ws": "nie objekt", "joins": [1, 2, 3],
                         "test": {"8736661": "nie objekt", "nezname": {"uo": "veľa"}}}},
        ])
        rx.wait_idle()
        assert resp["ok"] and resp["status"] == "CONNECTED"
        assert rx.snapshot_json()["usable"]
        capacity = rx.capacity_json()
        assert capacity["enabled"] and capacity["session"]["test_matches"] == 0
        assert _source(rx, 1)["ws"] == {"open": 0, "closed": 0, "errors": 0, "refused": 0}
    finally:
        rx.stop()


def _test_handshake_is_not_an_update():
    clock = _Clock()
    rx = FeedReceiver(clock=clock)
    rx.start()
    try:
        _live(rx, clock)
        _send(rx, clock, 1, 1, "/live", "live", [
            {"seq": 7, "type": "heartbeat", "measure": {"active": True,
             "ns": {"MID8736661sk": {"rx": 1, "tx": 1, "events": {}}}}},
        ])
        assert rx.capacity_json()["session"]["rooms_with_observed_updates"] == 0
        _send(rx, clock, 1, 1, "/live", "live", [
            {"seq": 8, "type": "heartbeat", "measure": {"active": True,
             "ns": {"MID8736661sk": {"rx": 2, "tx": 1, "events": {"UO": 1}}}}},
        ])
        assert rx.capacity_json()["session"]["rooms_with_observed_updates"] == 1
    finally:
        rx.stop()


def _test_control_window_cannot_be_repaired_by_future_uo():
    clock = _Clock()
    rx = FeedReceiver(clock=clock)
    rx.start()
    try:
        _live(rx, clock)
        rx.wait_idle()
        body = _body("live_detail_patches.json")
        control = json.loads(json.dumps(body))
        control["matchPatches"]["patches"][0]["value"]["eventTables"][0]["boxes"][0]["cells"][0]["odd"] = 1.10
        def snapshot(seq, value):
            _measure(rx, clock, 1, 1, "/live", "live", [
                {"seq": seq, "type": "rest_measure", "match_id": 8736661,
                 "status": 200, "body": value},
            ])
        _measure(rx, clock, 1, 1, "/live", "live", [{"seq": 1, "type": "measure_start"}])
        snapshot(2, body)
        assert _source(rx, 1)["test_matches"][0]["state"] == "FULL"
        clock.now += 1
        snapshot(3, control)
        assert _source(rx, 1)["test_matches"][0]["drift"]["missed_count"] == 1
        clock.now += 1
        _measure(rx, clock, 1, 1, "/live", "live", [
            {"seq": 4, "type": "ws_test", "match_id": 8736661, "event": "UO",
             "frame": '42/MID8736661sk,' + json.dumps(["UO", [{"oppId": 2767577023, "odd": 1.10}]])},
        ])
        assert _source(rx, 1)["test_matches"][0]["state"] == "DRIFT"
        clock.now += 1
        snapshot(5, body)
        test = _source(rx, 1)["test_matches"][0]
        assert test["state"] == "DRIFT" and test["drift"]["missed_count"] == 2, test
    finally:
        rx.stop()


def _test_measure_counts_all_observed_match_namespaces():
    clock = _Clock()
    rx = FeedReceiver(clock=clock)
    rx.start()
    try:
        _live(rx, clock)
        namespaces = {f"MID{8736000 + i}sk": {"rx": 2, "tx": 1, "events": {"UO": 1}}
                      for i in range(205)}
        _send(rx, clock, 1, 1, "/live", "live", [
            {"seq": 7, "type": "heartbeat", "measure": {"active": True, "ns": namespaces}},
        ])
        session = rx.capacity_json()["session"]
        assert session["distinct_match_rooms"] == 205
        assert session["rooms_with_observed_updates"] == 205
    finally:
        rx.stop()


def run():
    logging.getLogger("surebet.tipsport_feed.hub").setLevel(logging.ERROR)
    _test_measure_naming_and_counters()
    _test_measure_gap_only_affects_measure()
    _test_test_match_incomplete_and_generation_carry()
    _test_test_match_current_and_drift()
    _test_prematch_tab_measurement()
    _test_measure_channel_validation_and_record()
    _test_heartbeat_merge_keeps_maxima()
    _test_heartbeat_junk_measure_block_is_ignored()
    _test_handshake_is_not_an_update()
    _test_control_window_cannot_be_repaired_by_future_uo()
    _test_measure_counts_all_observed_match_namespaces()
    print("Tipsport merací režim kapacity: testy prešli ✅")


if __name__ == "__main__":
    run()
