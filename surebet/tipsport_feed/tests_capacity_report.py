"""Report kapacity: testy generátora reportu zo záznamu receivera a série monitora.

Všetko offline zo syntetického záznamu v tempdir (bez receivera aj siete); spúšťa sa aj
v surebet.tests.
"""
from __future__ import annotations

import contextlib
import copy
import io
import json
import tempfile
from pathlib import Path

from .capacity_report import build_report, main

FIXTURES = Path(__file__).resolve().parent / "fixtures"
CLIENT = {"instance": "worker-a", "version": "0.3.0"}
LIVE_A = {"tab_id": 1, "generation": 1, "path": "/live", "mode": "live"}
CARD_B1 = {"tab_id": 2, "generation": 1, "path": "/kurzy/zapas/test/8424987", "mode": "prematch"}
CARD_B2 = {"tab_id": 2, "generation": 2, "path": "/kurzy/zapas/test/8424987", "mode": "prematch"}


def _fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _control(body, table_name, odd):
    control = json.loads(json.dumps(body))
    tables = {table["name"]: table for table in control["matchPatches"]["patches"][0]["value"]["eventTables"]}
    tables[table_name]["boxes"][0]["cells"][0]["odd"] = odd
    return control


def _two_changes(body):
    control = _control(body, "Víťaz zápasu", 1.10)
    tables = {table["name"]: table for table in control["matchPatches"]["patches"][0]["value"]["eventTables"]}
    tables["Rohy - počet"]["boxes"][0]["cells"][0]["odd"] = 1.70
    return control


def _frame(namespace, event, payload):
    return "42/" + namespace + "," + json.dumps([event, payload])


def _live_row(t, source, message):
    return {"received_at": t, "client": CLIENT, "source": source, "message": {"at": t, **message}}


def _measure_row(t, source, message):
    return {"received_at": t, "channel": "measure", "client": CLIENT, "source": source,
            "message": {"at": t, **message}}


def _record_lines():
    body = _fixture("live_detail_patches.json")
    entities, odds = _fixture("entities_snapshot.json"), _fixture("odds_snapshot.json")
    return [
        _live_row(100.0, LIVE_A, {"seq": 1, "type": "rest", "endpoint": "entities", "status": 200, "body": entities}),
        _live_row(100.1, LIVE_A, {"seq": 2, "type": "rest", "endpoint": "odds", "status": 200, "body": odds}),
        _live_row(100.2, LIVE_A, {"seq": 3, "type": "ws_event", "socket": "s1",
                                  "frame": _frame("LEIsk", "LE", {"version": 16148, "patch": []})}),
        _live_row(100.3, LIVE_A, {"seq": 4, "type": "ws_event", "socket": "s1",
                                  "frame": _frame("LMEGIsk", "LMEG", {"version": 16501, "patch": []})}),
        _live_row(100.4, LIVE_A, {"seq": 5, "type": "heartbeat", "attached": True, "socket_open": True,
                                  "measure": {
                                      "active": True,
                                      "ns": {"LEIsk": {"rx": 100, "tx": 1, "events": {"LE": 100}, "last": 100.4},
                                             "MID8736661sk": {"rx": 12, "tx": 3, "events": {"UO": 6}, "last": 100.4}},
                                      "joins": {"MID8736661sk": {"event": "JOIN_ROOM", "room": "ODDS",
                                                                 "count": 3, "last": 100.4}},
                                      "ws": {"open": 2, "closed": 1, "errors": 0, "refused": 1},
                                      "http": {"403": 1, "429": 0, "4xx": 0, "5xx": 0},
                                      "frames": {"rx": 200, "tx": 5}, "events": {"UO": 6, "LE": 100},
                                      "uo": 6, "lm": 4, "uo_last": 100.4, "lm_last": 100.4, "test": {}}}),
        _measure_row(101.0, LIVE_A, {"seq": 1, "type": "measure_start", "version": "0.3.0"}),
        _measure_row(101.1, LIVE_A, {"seq": 2, "type": "ns_seen", "namespace": "LEIsk",
                                     "direction": "received", "kind": "connect"}),
        _measure_row(101.2, LIVE_A, {"seq": 3, "type": "ns_seen", "namespace": "MID8736661sk",
                                     "direction": "sent", "kind": "connect"}),
        _measure_row(101.3, LIVE_A, {"seq": 4, "type": "ns_join", "namespace": "MID8736661sk",
                                     "event": "JOIN_ROOM", "room": "ODDS"}),
        _measure_row(101.4, LIVE_A, {"seq": 5, "type": "rest_status",
                                     "request_path": "/rest/offer/v1/mock-denied", "status": 403}),
        _measure_row(101.5, LIVE_A, {"seq": 6, "type": "ws_refused", "request_path": "/socket.io/",
                                     "error": "net::ERR_FAILED"}),
        _measure_row(102.0, LIVE_A, {"seq": 7, "type": "rest_measure", "endpoint": "lm", "match_id": 8736664,
                                     "status": 200,
                                     "request_path": "/rest/offer/v3/live/matches/8736664/patches", "body": body}),
        # medzera seq 8-9 (načasovaná po prvej snímke zápasu 8736664)
        _measure_row(102.9, LIVE_A, {"seq": 10, "type": "rest_measure", "endpoint": "lm", "match_id": 8736661,
                                     "status": 200,
                                     "request_path": "/rest/offer/v3/live/matches/8736661/patches", "body": body}),
        _measure_row(103.2, LIVE_A, {"seq": 11, "type": "ws_test", "match_id": 8736661,
                                     "namespace": "MID8736661sk", "event": "UO",
                                     "frame": _frame("MID8736661sk", "UO", [{"oppId": 2767577023, "odd": 1.10},
                                                                               {"oppId": 999999999, "odd": 1.5}])}),
        _measure_row(103.4, LIVE_A, {"seq": 12, "type": "rest_measure", "endpoint": "lm", "match_id": 8736663,
                                     "status": 200,
                                     "request_path": "/rest/offer/v3/live/matches/8736663/patches", "body": body}),
        _measure_row(103.5, LIVE_A, {"seq": 13, "type": "ws_test", "match_id": 8736664,
                                     "namespace": "MID8736664sk", "event": "UO",
                                     "frame": _frame("MID8736664sk", "UO", [{"oppId": 2767577023, "odd": 1.45}])}),
        _measure_row(103.6, LIVE_A, {"seq": 14, "type": "rest_measure", "endpoint": "lm", "match_id": 8736664,
                                     "status": 200,
                                     "request_path": "/rest/offer/v3/live/matches/8736664/patches",
                                     "body": _control(body, "Víťaz zápasu", 1.45)}),
        _measure_row(103.8, LIVE_A, {"seq": 15, "type": "rest_measure", "endpoint": "lm", "match_id": 8736662,
                                     "status": 200,
                                     "request_path": "/rest/offer/v3/live/matches/8736662/patches", "body": body}),
        _measure_row(103.9, LIVE_A, {"seq": 16, "type": "ws_test", "match_id": 8736662,
                                     "namespace": "MID8736662sk", "event": "UO",
                                     "frame": _frame("MID8736662sk", "UO", [{"oppId": 2767577023, "odd": 1.35}])}),
        _measure_row(104.0, LIVE_A, {"seq": 17, "type": "rest_measure", "endpoint": "lm", "match_id": 8736662,
                                     "status": 200,
                                     "request_path": "/rest/offer/v3/live/matches/8736662/patches",
                                     "body": _control(body, "Víťaz zápasu", 1.35)}),
        _measure_row(104.2, LIVE_A, {"seq": 18, "type": "rest_measure", "endpoint": "lm", "match_id": 8736661,
                                     "status": 200,
                                     "request_path": "/rest/offer/v3/live/matches/8736661/patches",
                                     "body": _two_changes(body)}),
        _measure_row(105.0, CARD_B1, {"seq": 1, "type": "measure_start", "version": "0.3.0"}),
        _measure_row(105.1, CARD_B1, {"seq": 2, "type": "ns_seen", "namespace": "MID8424987sk",
                                      "direction": "sent", "kind": "connect"}),
        _measure_row(105.2, CARD_B1, {"seq": 3, "type": "ns_seen", "namespace": "S1234abcd-ef56",
                                      "direction": "sent", "kind": "connect"}),
        _measure_row(105.3, CARD_B1, {"seq": 4, "type": "ns_join", "namespace": "MID8424987sk",
                                      "event": "JOIN_ROOM", "room": "ODDS"}),
        _measure_row(105.4, CARD_B1, {"seq": 5, "type": "ns_join", "namespace": "LMSID8424987sk",
                                      "event": "JOIN_ROOM", "room": "SCORE"}),
        _live_row(105.5, CARD_B1, {"seq": 1, "type": "heartbeat", "attached": True,
                                   "measure": {
                                       "active": True,
                                       "joins": {"MID8424987sk": {"event": "JOIN_ROOM", "room": "ODDS",
                                                                 "count": 1, "last": 105.5}},
                                       "ws": {"open": 1, "closed": 0, "errors": 0, "refused": 0},
                                       "http": {"403": 0, "429": 0, "4xx": 0, "5xx": 0},
                                       "frames": {"rx": 14, "tx": 2}, "events": {"ODD": 3}}}),
        # seq pokračuje per karta aj po navigácii na novú generáciu; 6-7 chýbajú → medzera 2
        _measure_row(105.6, CARD_B2, {"seq": 8, "type": "ns_seen", "namespace": "LMSID8424987sk",
                                      "direction": "sent", "kind": "connect"}),
        # reštart receivera (append do toho istého záznamu): seq sa vráti späť, nie je to medzera
        _measure_row(106.0, LIVE_A, {"seq": 1, "type": "measure_start", "version": "0.3.0"}),
    ]


def _write_record(path):
    lines = [json.dumps(row, ensure_ascii=False) for row in _record_lines()]
    lines.insert(0, "")                            # prázdny riadok
    lines.append("{poškodený json")                # poškodený riadok
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _sample(**fields):
    sample = {"t": 1000.0, "phase": "meranie-1", "receiver": {"ok": True, "status": "CONNECTED"},
              "metrics": {"matches": 111, "loaded_matches": 104, "selections": 622, "available": 579,
                          "test_full": 3, "test_current": 1, "test_drift_missed": 1, "test_unknown_opps": 1,
                          "namespaces": 4, "rooms_with_observed_updates": 1, "update_age": 0.5,
                          "data_age": 1.2, "lost_versions": 0, "errors": 0},
              "counters": {"updates_received": 100, "joins": 5, "uo": 6, "lm": 4, "frames_rx": 200,
                           "ws_open": 2, "ws_closed": 1, "ws_errors": 0, "ws_refused": 1,
                           "http_403": 1, "http_429": 0, "measure_lost": 2},
              "procs": {"chrome_ram_mb": 800.0, "chrome_cpu_percent": 5.0, "receiver_ram_mb": 60.0,
                        "receiver_cpu_percent": 1.0},
              "receiver_error": None}
    for section in ("receiver", "metrics", "counters", "procs"):
        if section in fields:
            sample[section].update(fields.pop(section))
    sample.update(fields)
    return sample


def _series_lines():
    return [
        _sample(),
        _sample(t=1060.0, metrics={"update_age": 0.4}, counters={"updates_received": 700},
                procs={"chrome_ram_mb": 810.0, "receiver_ram_mb": 61.0, "receiver_cpu_percent": 2.0}),
        _sample(t=1120.0, receiver={"ok": True, "status": "DISCONNECTED"}, metrics={"update_age": None},
                counters={"updates_received": 1180}, procs={"chrome_ram_mb": 825.0, "receiver_ram_mb": 63.0,
                                                              "receiver_cpu_percent": 9.0,
                                                              "chrome_cpu_percent": None}),
    ]


def _write_series(path):
    path.write_text("\n".join(json.dumps(sample, ensure_ascii=False) for sample in _series_lines()) + "\n",
                    encoding="utf-8")


def _fallback_counts(entities, odds):
    matches = entities["patches"][0]["value"]["matches"]
    groups = odds["patches"][0]["value"]["matchEventGroups"]
    loaded = sum(1 for group in groups
                 if any(cell.get("info") for event_group in group["eventGroups"] for cell in event_group["cells"]))
    return len(matches), loaded


def _test_with_series(tmp):
    record, series = Path(tmp) / "record.jsonl", Path(tmp) / "series.jsonl"
    _write_record(record)
    _write_series(series)
    report = build_report(str(record), str(series))
    assert report["phase"] == "meranie-1" and report["phase_source"] == "séria"
    assert report["duration"] == 120.0 and report["samples"] == 3
    assert report["receiver_status_histogram"] == {"CONNECTED": 2, "DISCONNECTED": 1}
    assert report["matches"]["discovered"] == 111 and report["matches"]["loaded"] == 104
    assert "séria" in report["matches"]["discovered_source"]
    websockets = report["websockets"]
    assert websockets["connects"] == 5 and websockets["ns_seen_messages"] == 5
    assert websockets["join_requested"] == 5
    assert websockets["distinct_join_namespaces"] == 3 and websockets["duplicate_joins"] == 2
    assert websockets["distinct_match_rooms"] == 2
    assert websockets["rooms_with_observed_updates"] == 1
    assert websockets["frames"] == {"rx": 214, "tx": 7}
    assert websockets["test_frames"] == 3
    assert len(websockets["sources"]) == 2
    assert websockets["sources"][0]["ns_classes"] == {"live": 1, "mid": 1}
    assert websockets["sources"][0]["frames"] == {"rx": 200, "tx": 5}
    assert websockets["sources"][0]["seq_resets"] == 1
    assert websockets["sources"][1]["ns_classes"] == {"lmsid": 1, "mid": 1, "session": 1}
    assert websockets["sources"][1]["generations"] == [1, 2]
    assert websockets["sources"][1]["join_requested"] == 2
    assert websockets["sources"][1]["seq_resets"] == 0
    updates = report["updates"]
    assert updates["per_second"]["mean"] == 9.0 and updates["per_second"]["median"] == 9.0
    assert updates["per_second"]["p95"] == 10.0 and updates["per_second"]["count"] == 2
    assert "séria" in updates["per_second"]["source"]
    assert updates["missed_updates"] == 4
    assert updates["missed_components"]["record_seq_gaps"] == 4
    assert updates["missed_components"]["series_measure_lost"] == 2
    assert updates["missed_components"]["series_lost_versions"] == 0
    assert [(gap["tab_id"], gap["lost"]) for gap in updates["missed_components"]["record_gap_events"]] == [(1, 2), (2, 2)]
    assert updates["last_update_age"]["count"] == 2 and updates["last_update_age"]["median"] == 0.45
    assert updates["last_update_age"]["max"] == 0.5
    assert updates["drift_rate"] == 0.25
    assert updates["drift"] == {"matches_with_control": 3, "changed": 4, "covered": 3, "missed": 1}
    summary = report["test_matches_summary"]
    assert summary["matches"] == 4
    assert summary["matches_with_full_snapshot"] == 4
    assert summary["matches_with_current_full_market"] == 1
    assert summary["labels"] == {"NEÚPLNÁ – UO mimo snímky": 1, "ÚPLNÁ – strata merania": 1, "IBA SNÍMKA": 1, "ÚPLNÁ – bez protidôkazu": 1}
    labels = {match["match_id"]: match["label"] for match in report["test_matches"]}
    assert labels[8736661] == "NEÚPLNÁ – UO mimo snímky"
    assert labels[8736664] == "ÚPLNÁ – strata merania"
    assert labels[8736663] == "IBA SNÍMKA"
    assert labels[8736662] == "ÚPLNÁ – bez protidôkazu"
    match = next(item for item in report["test_matches"] if item["match_id"] == 8736661)
    assert match["unknown_count"] == 1 and match["unknown"] == [999999999]
    assert match["drift"]["changed"] == 2 and match["drift"]["covered"] == 1
    assert match["drift"]["missed_count"] == 1 and match["drift"]["missed"] == [2768000001]
    assert match["uo_messages"] == 1 and match["uo_opps"] == 2
    assert match["unparsed_uo_frames"] == 0
    assert [snapshot["version"] for snapshot in match["snapshots"]] == [100, 100]
    assert match["snapshots"][0]["cells"] == 9 and match["snapshots"][0]["active_cells"] == 8
    assert match["snapshots"][0]["tables"] == 4
    coverage = {table["name"]: table for table in match["coverage"]}
    assert coverage["Víťaz zápasu"]["updated"] == 1 and coverage["Rohy - počet"]["updated"] == 0
    assert [table["updated"] for table in match["coverage"]] == sorted((table["updated"] for table in match["coverage"]), reverse=True)
    asserted = next(item for item in report["test_matches"] if item["match_id"] == 8736664)
    assert asserted["loss_after_first_snapshot"] is True
    errors = report["errors"]
    assert errors["http_403"]["count"] == 1
    assert errors["http_403"]["first"]["request_path"] == "/rest/offer/v1/mock-denied"
    assert errors["http_403"]["first"]["at"] == 101.4
    assert errors["ws_refused"]["count"] == 1 and "ERR_FAILED" in errors["ws_refused"]["first"]["error"]
    assert errors["reconnects"] == 1
    assert errors["measure_lost"]["total"] == 4 and errors["measure_lost"]["record_seq_gaps"] == 4
    assert errors["skipped_lines"] == 2
    assert errors["observed"]
    resources = report["resources"]
    assert resources["series"] is True
    assert resources["chrome_ram_mb"]["peak"] == 825.0 and resources["chrome_ram_mb"]["median"] == 810.0
    assert resources["receiver_cpu_percent"]["peak"] == 9.0
    assert resources["chrome_ram_mb"]["growth_per_hour"] == 750.0
    assert resources["receiver_ram_mb"]["peak"] == 63.0


def _test_without_series(tmp):
    record = Path(tmp) / "record-only.jsonl"
    _write_record(record)
    report = build_report(str(record))
    assert report["series_path"] is None and report["samples"] == 0
    assert report["resources"] == {"series": False}
    entities, odds = _fixture("entities_snapshot.json"), _fixture("odds_snapshot.json")
    discovered, loaded = _fallback_counts(entities, odds)
    assert report["matches"]["discovered"] == discovered
    assert report["matches"]["loaded"] == loaded
    assert "záznam" in report["matches"]["discovered_source"]
    assert report["updates"]["per_second"]["source"].startswith("záznam")
    assert report["updates"]["per_second"]["mean"] == 2.0 and report["updates"]["total_updates"] == 2
    assert report["updates"]["missed_updates"] == 4
    assert report["updates"]["missed_components"]["series_measure_lost"] is None
    assert report["updates"]["last_update_age"]["count"] == 1
    assert report["updates"]["last_update_age"]["max"] == 0.0
    assert report["test_matches_summary"]["matches_with_current_full_market"] == 1
    assert report["phase"] == "neurčená" and report["phase_source"] == "bez zdroja"


def _test_cli(tmp):
    record, series = Path(tmp) / "cli-record.jsonl", Path(tmp) / "cli-series.jsonl"
    _write_record(record)
    _write_series(series)
    out, json_path = Path(tmp) / "out.md", Path(tmp) / "out.json"
    assert main(["--record", str(record), "--series", str(series), "--phase", "fáza-cli",
                 "--out", str(out), "--json", str(json_path)]) == 0
    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["phase"] == "fáza-cli" and data["phase_source"] == "parameter --phase"
    assert data["websockets"]["join_requested"] == 5
    assert data["test_matches_summary"]["matches_with_current_full_market"] == 1
    assert data["errors"]["http_403"]["count"] == 1
    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr):
        assert main(["--record", str(Path(tmp) / "neexistuje.jsonl")]) == 2
    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr):
        assert main([]) == 2
    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout):
        assert main(["--record", str(record)]) == 0


def _test_temporal_drift_and_measure_loss(tmp):
    body = _fixture("live_detail_patches.json")
    control = _control(body, "Víťaz zápasu", 1.10)
    path = Path(tmp) / "windows.jsonl"
    rows = [
        _live_row(99, LIVE_A, {"type": "heartbeat", "measure": {
            "ns": {"LMJPID8736661sk": {"rx": 1, "tx": 1, "events": {}}}}}),
        _measure_row(100, LIVE_A, {"seq": 1, "type": "rest_measure", "match_id": 8736661,
                                  "status": 200, "body": body}),
        _measure_row(101, LIVE_A, {"seq": 2, "type": "rest_measure", "match_id": 8736661,
                                  "status": 200, "body": control}),
        _measure_row(102, LIVE_A, {"seq": 3, "type": "ws_test", "match_id": 8736661, "event": "UO",
                                  "frame": _frame("MID8736661sk", "UO", [{"oppId": 2767577023, "odd": 1.10}])}),
        _measure_row(103, LIVE_A, {"seq": 6, "type": "rest_measure", "match_id": 8736661,
                                  "status": 200, "body": body}),
    ]
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    series = Path(tmp) / "windows-series.jsonl"
    series.write_text(json.dumps(_sample(counters={"measure_lost": 2})) + "\n")
    report = build_report(str(path), str(series))
    match = report["test_matches"][0]
    assert match["drift"]["changed"] == 2 and match["drift"]["missed_count"] == 2, match
    assert report["test_matches_summary"]["matches_with_current_full_market"] == 0
    assert report["websockets"]["rooms_with_observed_updates"] == 0
    assert report["updates"]["missed_updates"] == 2  # tie isté seq medzery nie sú dve straty


def _prematch_report(tmp, rows, name="prematch.jsonl"):
    record = Path(tmp) / name
    record.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    return build_report(str(record))


def _test_prematch_sport_experiment_report(tmp):
    from .tests_prematch_experiment import _cells, _scenario
    rows, (main_id, covered_id, missed_id), body = _scenario()
    report = _prematch_report(tmp, rows, "prematch-experiment.jsonl")
    result = report["prematch_experiments"][0]
    assert result["match_id"] == 8424987
    sport = result["sport_source"]
    assert (sport["tab_id"], sport["path"], sport["generation"]) == (10, "/kurzy/hadzana-20", 1)
    assert result["baseline"]["body"] == body
    assert result["baseline"]["tab_id"] == 20 and result["final"]["tab_id"] == 21
    assert result["baseline"]["at"] == 11 and result["final"]["at"] == 22
    priced = len(_cells(body))
    assert result["baseline"]["priced_count"] == priced
    assert result["summary"]["baseline_opps"] == result["summary"]["final_opps"] == priced
    assert result["interval"]["closed_at"] == 12 and result["interval"]["end_at"] == 20
    assert result["interval"]["seconds"] == 8 and result["interval"]["ended_explicitly"] is True
    summary = result["summary"]
    assert result["outcome"] == "MISSED", result["continuity"]
    assert summary["changed_opps"] == 3
    assert summary["covered_changes"] == 2 and summary["uncovered_changes"] == 1
    assert summary["all_prices_match"] is False
    assert summary["all_states_match"] is False
    assert summary["availability_changed_opps"] == 0
    assert summary["detail_only_changed"] == 2 and summary["detail_only_covered"] == 1
    assert summary["detail_only_price_changed"] == 2 and summary["detail_only_missed"] == 1
    subscription = result["subscription"]
    assert subscription["namespace"] == "MID8424987sk"
    assert subscription["status"] == "OBSERVED_UPDATES"
    assert subscription["observed_uo_messages"] == 1
    assert isinstance(subscription["sockets"], list)
    assert "CAPTURE_COMPLETENESS_NOT_ESTABLISHED" in subscription["missing_evidence"]
    assert isinstance(result["continuity"]["missing_evidence"], list)
    assert isinstance(result["continuity"]["diagnostics"], list)
    assert summary["sport_uo_messages"] == 1
    assert summary["ignored_detail_uo_messages"] == 1
    assert summary["ignored_other_uo_messages"] == 1
    assert summary["ignored_outside_window_uo_messages"] == 1
    cells = _cells(body)
    quotes = {quote["opp_id"]: quote for quote in result["opportunities"]}
    assert quotes[covered_id]["detail_only"] is True
    assert quotes[covered_id]["covered_by_sport"] is True and quotes[covered_id]["matched"] is True
    assert quotes[covered_id]["initial_odd"] == cells[covered_id]["odd"]
    assert quotes[covered_id]["final_odd"] == round(cells[covered_id]["odd"] + 0.25, 2)
    assert quotes[covered_id]["predicted_odd"] == quotes[covered_id]["final_odd"]
    assert quotes[covered_id]["event_id"] == cells[covered_id]["eventId"]
    assert quotes[missed_id]["detail_only"] is True and quotes[missed_id]["changed"] is True
    assert quotes[missed_id]["matched"] is False and quotes[missed_id]["covered_by_sport"] is False
    assert quotes[main_id]["detail_only"] is False
    sport_sources = [source for source in result["sources"] if source["tab_id"] == 10]
    assert any(source["socket_id"] == "sport-socket" and source["namespace"] == "MID8424987sk"
               for source in sport_sources)
    assert sum(market["uncovered"] for market in result["markets"]) == 1
    assert sum(market["covered"] for market in result["markets"]) == 2
    assert result["continuity"]["proven"] is False
    # Nezhoda ceny sama o sebe nie je pozorovaná strata: v okne nebol žiadny socket/seq výpadok.
    assert result["continuity"]["status"] == "NO_OBSERVED_BREAK"


def _test_prematch_report_quiet_ambiguous(tmp):
    from .tests_prematch_experiment import _scenario
    rows, _, _ = _scenario(quiet=True)
    result = _prematch_report(tmp, rows, "prematch-quiet.jsonl")["prematch_experiments"][0]
    assert result["outcome"] == "AMBIGUOUS_NO_CHANGES"
    summary = result["summary"]
    assert summary["changed_opps"] == 0 and summary["all_prices_match"] is True
    assert summary["covered_changes"] == 0 and summary["uncovered_changes"] == 0
    assert summary["sport_uo_messages"] == 0
    assert result["continuity"]["proven"] is False


def _test_prematch_report_unknown_list(tmp):
    from .tests_prematch_experiment import _scenario
    rows, _, _ = _scenario()
    rows = [row for row in rows if row["message"].get("endpoint") != "offer"]
    result = _prematch_report(tmp, rows, "prematch-unknown.jsonl")["prematch_experiments"][0]
    summary = result["summary"]
    assert summary["detail_only_opps"] is None
    assert summary["detail_only_changed"] is None and summary["detail_only_covered"] is None
    assert result["continuity"]["proven"] is False


def _test_prematch_report_loss_is_break(tmp):
    from .tests_prematch_experiment import SPORT, _row, _scenario
    rows, _, _ = _scenario()
    rows.append(_row(SPORT, 15, "pm_socket", socket="sport-socket", state="closed"))
    result = _prematch_report(tmp, rows, "prematch-loss.jsonl")["prematch_experiments"][0]
    assert result["outcome"] == "INVALID_EVIDENCE"
    assert result["continuity"]["proven"] is False
    assert result["continuity"]["status"] == "OBSERVED_BREAK"
    assert result["continuity"]["reasons"]


def _test_prematch_report_pause_aborted(tmp):
    from .tests_prematch_experiment import SPORT, _row, _scenario
    rows, _, _ = _scenario()
    rows.append(_row(SPORT, 15, "pm_pause", experiment_id="experiment-1", match_id=8424987,
                     reason="socket zatvorený"))
    result = _prematch_report(tmp, rows, "prematch-pause.jsonl")["prematch_experiments"][0]
    assert result["outcome"] == "ABORTED"
    assert result["continuity"]["proven"] is False


def _test_prematch_report_reopen_before_end_invalid(tmp):
    from .tests_prematch_experiment import _scenario
    rows, _, _ = _scenario()
    rows = [row for row in rows if row["message"].get("type") != "pm_window_end"]
    result = _prematch_report(tmp, rows, "prematch-reopen.jsonl")["prematch_experiments"][0]
    assert result["outcome"] == "INVALID_EVIDENCE"
    assert result["continuity"]["proven"] is False
    assert result["interval"]["ended_explicitly"] is False
    assert result["final"] is None


def _test_prematch_report_markdown_section(tmp):
    from .capacity_report import render_markdown
    from .tests_prematch_experiment import _cells, _scenario
    rows, (main_id, covered_id, missed_id), body = _scenario()
    markdown = render_markdown(_prematch_report(tmp, rows, "prematch-md.jsonl"))
    # Štrukturálna kontrola tabuľky zmien: nesú identitu oppId/eventId zmenených cien.
    cells = _cells(body)
    assert str(covered_id) in markdown and str(cells[covered_id]["eventId"]) in markdown
    assert str(missed_id) in markdown and str(cells[missed_id]["eventId"]) in markdown


# --------------------------------------------------------------------------- uložený JSON a CLI režim

def _saved_report_path(tmp, name="saved"):
    """Uloží report.json presne tak, ako ho ukladá receiver, bez HTTP a siete."""
    from .experiment_export import save_export
    from .match_experiment import MatchExperimentStore
    from .tests_prematch_experiment import _scenario
    rows, _, _ = _scenario()
    store = MatchExperimentStore()
    for row in rows:
        store.observe(row["source"], row["message"], channel=row["channel"],
                      received_at=row["received_at"], instance=row["client"]["instance"])
    result = store.result("experiment-1")
    assert result is not None and result["outcome"] == "MISSED", result
    directory = Path(tmp) / name
    directory.mkdir()
    files = save_export("experiment-1", result, store.export_record("experiment-1"),
                        directory=str(directory))
    assert "html" in files and "evidence" in json.loads(Path(files["json"]).read_text(encoding="utf-8"))
    return files["json"], result


def _test_cli_experiment_json_replays_without_receiver(tmp):
    saved, expected = _saved_report_path(tmp, "cli-report")
    out = Path(tmp) / "cli-report.md"
    replay_json = Path(tmp) / "cli-replay.json"
    assert main(["--experiment-json", saved, "--out", str(out), "--json", str(replay_json)]) == 0
    payload = json.loads(replay_json.read_text(encoding="utf-8"))
    assert payload["source"] == saved
    replayed = next(row for row in payload["experiments"] if row["experiment_id"] == "experiment-1")
    assert replayed["outcome"] == expected["outcome"] == "MISSED"
    assert replayed["summary"] == expected["summary"]
    assert replayed["continuity"] == expected["continuity"]
    assert replayed["subscription"] == expected["subscription"]
    assert "experiment-1" in out.read_text(encoding="utf-8")


def _test_cli_experiment_json_rejects_broken_evidence(tmp):
    saved, _ = _saved_report_path(tmp, "broken-base")

    def expect_reject(name, argv):
        out = Path(tmp) / f"reject-{name}.md"
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main([*argv, "--out", str(out)])
        assert code == 2, (name, code, stdout.getvalue())
        assert stderr.getvalue().strip(), name
        assert not out.exists(), name
        return stderr.getvalue()

    expect_reject("missing", ["--experiment-json", str(Path(tmp) / "neexistuje.json")])
    bad = Path(tmp) / "bad.json"
    bad.write_text("{poškodený json", encoding="utf-8")
    expect_reject("invalid", ["--experiment-json", str(bad)])
    for name, document in (
            ("no-evidence", {"experiment_id": "experiment-1", "outcome": "COVERED"}),
            ("empty", {"evidence": {"records": []}}),
            ("not-dicts", {"evidence": {"records": [1, "x"]}}),
            ("nothing", {"evidence": {"records": [{"channel": "live",
                                                      "client": {"instance": "x"},
                                                      "source": {}, "message": {"type": "rest"}}]}})):
        path = Path(tmp) / f"{name}.json"
        path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        expect_reject(name, ["--experiment-json", str(path)])
    document = json.loads(Path(saved).read_text(encoding="utf-8"))
    first = document["evidence"]["records"][0]
    bad_receipt = {key: value for key, value in first.items() if key != "message"}
    bad_receipt.update(channel="measure_receipt", receipt={"at": first["message"]["at"]})
    for name, row in (
            ("empty-row", {}),
            ("missing-message", {**first, "message": None}),
            ("empty-message", {**first, "message": {}}),
            ("missing-source", {**first, "source": {}}),
            ("unknown-source-mode", {**first, "source": {**first["source"], "mode": "unknown"}}),
            ("missing-receipt-seq", bad_receipt),
            ("invalid-receipt-seq", {**bad_receipt, "receipt": {"seq": True, "at": 1}})):
        broken = copy.deepcopy(document)
        index = len(broken["evidence"]["records"])
        broken["evidence"]["records"].append(row)
        path = Path(tmp) / f"{name}.json"
        path.write_text(json.dumps(broken, ensure_ascii=False), encoding="utf-8")
        error = expect_reject(name, ["--experiment-json", str(path)])
        assert f"evidence.records[{index}]" in error, error
    claimed = json.loads(Path(saved).read_text(encoding="utf-8"))
    claimed["export_schema"]["experiment_id"] = "cudzi-experiment"
    claimed_path = Path(tmp) / "claimed.json"
    claimed_path.write_text(json.dumps(claimed, ensure_ascii=False), encoding="utf-8")
    expect_reject("claimed", ["--experiment-json", str(claimed_path)])
    expect_reject("combined", ["--record", saved, "--experiment-json", saved])


def _test_cli_experiment_json_ignores_stored_aggregates(tmp):
    saved, expected = _saved_report_path(tmp, "tamper-base")
    document = json.loads(Path(saved).read_text(encoding="utf-8"))
    document["outcome"] = "COVERED"
    document["summary"] = {**document["summary"], "changed_opps": 999,
                           "covered_changes": 999, "uncovered_changes": 0}
    tampered = Path(tmp) / "tampered.json"
    tampered.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    replay_json = Path(tmp) / "tampered-replay.json"
    assert main(["--experiment-json", str(tampered), "--json", str(replay_json)]) == 0
    replayed = json.loads(replay_json.read_text(encoding="utf-8"))["experiments"][0]
    # Odvodené agregáty v koreni nie sú dôkaz: rozhoduje prehratie evidence.records.
    assert replayed["outcome"] == "MISSED"
    assert replayed["summary"] == expected["summary"]


def _test_prematch_report_renders_subscription_evidence(tmp):
    from .capacity_report import render_markdown
    from .tests_prematch_experiment import _scenario, _with_capture_context
    rows, _, _ = _scenario(quiet=True)
    rows = _with_capture_context(rows)          # prijatý connect + JOIN_ROOM ODDS pred oknom
    report = _prematch_report(tmp, rows, "prematch-subscription.jsonl")
    result = report["prematch_experiments"][0]
    subscription = result["subscription"]
    assert subscription["namespace"] == "MID8424987sk"
    assert subscription["namespace_connected"] is True
    assert subscription["join_room_odds_requested"] is True
    assert subscription["observed_uo_messages"] == 0
    assert subscription["sockets"], subscription
    markdown = render_markdown(report)
    assert subscription["namespace"] in markdown
    assert subscription["status"] in markdown
    for socket in subscription["sockets"]:
        assert socket["socket_id"] in markdown
    for code in subscription["missing_evidence"]:
        assert code in markdown, code
    for diagnostic in subscription["reasons"]:
        assert diagnostic in markdown, diagnostic
    for code in result["continuity"]["missing_evidence"]:
        assert code in markdown, code
    for diagnostic in result["continuity"]["diagnostics"]:
        assert diagnostic in markdown, diagnostic


def _test_prematch_report_renders_proven_no_subscription(tmp):
    from .capacity_report import render_markdown
    from .tests_prematch_experiment import _scenario, _with_capture_context
    rows, _, _ = _scenario(quiet=True)
    rows = _with_capture_context(rows, target=False)   # preukázateľne žiadny odber cieľa
    report = _prematch_report(tmp, rows, "prematch-no-subscription.jsonl")
    result = report["prematch_experiments"][0]
    assert result["outcome"] == "NO_SUBSCRIPTION", result
    subscription = result["subscription"]
    assert subscription["namespace_connected"] is False
    assert subscription["join_room_odds_requested"] is False
    markdown = render_markdown(report)
    assert subscription["namespace"] in markdown
    assert subscription["missing_evidence"]
    for code in subscription["missing_evidence"]:
        assert code in markdown, code


def _prematch_availability_text(quote):
    keys = ("initial_betting_enabled", "interval_initial_betting_enabled",
            "predicted_betting_enabled", "final_betting_enabled")
    return "→".join("–" if quote.get(key) is None else str(quote.get(key)) for key in keys)


def _test_prematch_report_renders_availability_change(tmp):
    import copy
    from html.parser import HTMLParser
    from .capacity_report import render_markdown
    from .experiment_export import render_report_html
    from .tests_prematch_experiment import (CONTROL, _cells, _replace_message, _scenario,
                                            _snapshot_index)

    class _Rows(HTMLParser):
        def __init__(self):
            super().__init__()
            self.rows, self._row, self._cell = [], None, None

        def handle_starttag(self, tag, attrs):
            if tag == "tr":
                self._row = []
            elif tag in ("td", "th") and self._row is not None:
                self._cell = []

        def handle_endtag(self, tag):
            if tag in ("td", "th") and self._cell is not None:
                self._row.append("".join(self._cell).strip())
                self._cell = None
            elif tag == "tr" and self._row is not None:
                self.rows.append(self._row)
                self._row = None

        def handle_data(self, data):
            if self._cell is not None:
                self._cell.append(data)

    rows, (_, covered_id, _), body = _scenario(quiet=True)
    final = copy.deepcopy(body)
    _cells(final)[covered_id]["active"] = False
    rows = _replace_message(rows, _snapshot_index(rows, CONTROL["tab_id"]), body=final)
    report = _prematch_report(tmp, rows, "prematch-availability.jsonl")
    result = report["prematch_experiments"][0]
    quote = next(row for row in result["opportunities"] if row["opp_id"] == covered_id)
    assert quote["availability_changed"] is True and quote["price_changed"] is False
    assert quote["initial_betting_enabled"] is True and quote["final_betting_enabled"] is False
    assert result["summary"]["availability_changed_opps"] == 1
    transition = _prematch_availability_text(quote)
    markdown = render_markdown(report)
    row_line = next(line for line in markdown.splitlines() if line.startswith(f"| {covered_id} |"))
    assert transition in row_line, (transition, row_line)
    parser = _Rows()
    parser.feed(render_report_html("experiment-1", result))
    opened = next(row for row in parser.rows if row and row[0] == str(covered_id))
    assert transition in opened, (transition, opened)




def run():
    with tempfile.TemporaryDirectory() as tmp:
        _test_with_series(tmp)
        _test_without_series(tmp)
        _test_cli(tmp)
        _test_temporal_drift_and_measure_loss(tmp)
        _test_prematch_sport_experiment_report(tmp)
        _test_prematch_report_quiet_ambiguous(tmp)
        _test_prematch_report_unknown_list(tmp)
        _test_prematch_report_loss_is_break(tmp)
        _test_prematch_report_pause_aborted(tmp)
        _test_prematch_report_reopen_before_end_invalid(tmp)
        _test_prematch_report_markdown_section(tmp)
        _test_cli_experiment_json_replays_without_receiver(tmp)
        _test_cli_experiment_json_rejects_broken_evidence(tmp)
        _test_cli_experiment_json_ignores_stored_aggregates(tmp)
        _test_prematch_report_renders_subscription_evidence(tmp)
        _test_prematch_report_renders_proven_no_subscription(tmp)
        _test_prematch_report_renders_availability_change(tmp)
    print("Tipsport report kapacity: testy prešli ✅")


if __name__ == "__main__":
    run()
