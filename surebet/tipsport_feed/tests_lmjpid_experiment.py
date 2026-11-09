"""LMJPID instrument tests. All LM websocket payloads here are SYNTHETIC, not native evidence."""
from __future__ import annotations

import copy
import json

from .tests_live_experiment import (MATCH_ID, EXPERIMENT_ID, INSTANCE, OVERVIEW, DETAIL,
                                    CONTROL, _row, _lm_body, _overview_bodies, _overview_rows,
                                    COVERED_ID)


def scenario(*, shared=False, missing=False, opaque=False):
    """Two independent controls: open detail, then only the explicitly bound overview."""
    namespace = f"LMJPID{MATCH_ID}sk"
    initial = _lm_body(100)
    path = "/eventTables/2/boxes/0/cells/0/odd"
    value = copy.deepcopy(initial["matchPatches"]["patches"][0]["value"])
    assert value["eventTables"][2]["boxes"][0]["cells"][0]["id"] == COVERED_ID
    value["eventTables"][2]["boxes"][0]["cells"][0]["odd"] = 2.65
    control = _lm_body(101, value=value)
    value2 = copy.deepcopy(value)
    value2["eventTables"][2]["boxes"][0]["cells"][0]["odd"] = 2.8
    final = _lm_body(102, value=value2)
    entities, odds, index, match = _overview_bodies()
    rows = _overview_rows(entities, odds, index, match)
    for source, socket in ((OVERVIEW, "main"), (DETAIL, "detail")):
        rows += [_row(source, 2, "measure_start"),
                 _row(source, 2.1, "live_socket", socket=socket, state="open"),
                 _row(source, 2.2, "live_socket", socket=socket, state="handshake",
                      ping_interval=25, ping_timeout=20),
                 _row(source, 2.3, "ns_seen", namespace=(namespace if source == DETAIL or shared else "LEIsk"),
                      socket=socket, direction="sent", kind="connect"),
                 _row(source, 2.4, "ns_seen", namespace=(namespace if source == DETAIL or shared else "LEIsk"),
                      socket=socket, direction="received", kind="connect")]
    rows += [_row(OVERVIEW, 3, "live_start", experiment_id=EXPERIMENT_ID, match_id=MATCH_ID,
                  mechanism="lmjpid", overview_tab_id=OVERVIEW["tab_id"],
                  overview_path=OVERVIEW["path"], overview_generation=1,
                  overview_capture_from_navigation=True, detail_tab_id=DETAIL["tab_id"],
                  detail_path=DETAIL["path"], detail_generation=1),
             _row(DETAIL, 4, "live_snapshot", experiment_id=EXPERIMENT_ID, match_id=MATCH_ID,
                  request_path=f"/rest/offer/v3/live/matches/{MATCH_ID}/patches", started_at=3.5,
                  status=200, body=initial)]
    if not missing:
        payload = ({"unknown": [1, 2]} if opaque else
                   {"version": 101, "patch": [{"op": "replace", "path": path, "value": 2.65}]})
        rows.append(_row(DETAIL, 6, "ws_test", match_id=MATCH_ID, namespace=namespace,
                         socket="detail", event="LM", frame=f"42/{namespace}," + json.dumps(["LM", payload])))
    rows += [_row(OVERVIEW, 7, "live_lm_control", experiment_id=EXPERIMENT_ID, match_id=MATCH_ID,
                  detail_tab_id=DETAIL["tab_id"], detail_generation=1, detail_path=DETAIL["path"]),
             _row(DETAIL, 8, "live_snapshot", experiment_id=EXPERIMENT_ID, match_id=MATCH_ID,
                  request_path=f"/rest/offer/v3/live/matches/{MATCH_ID}/patches", started_at=7.5,
                  status=200, body=control),
             _row(OVERVIEW, 10, "live_detail_closed", experiment_id=EXPERIMENT_ID, match_id=MATCH_ID,
                  detail_tab_id=DETAIL["tab_id"], measure_dropped=0)]
    for source, socket in ((DETAIL, "detail"), (OVERVIEW, "main")):
        if source == OVERVIEW and not shared:
            continue
        payload = {"version": 102, "patch": [{"op": "replace", "path": path, "value": 2.8}]}
        rows.append(_row(source, 12, "ws_test", match_id=MATCH_ID, namespace=namespace,
                         socket=socket, event="LM", frame=f"42/{namespace}," + json.dumps(["LM", payload])))
    rows += [_row(OVERVIEW, 15, "live_window_end", experiment_id=EXPERIMENT_ID,
                  match_id=MATCH_ID, measure_dropped=0),
             _row(OVERVIEW, 16, "live_detail_open", experiment_id=EXPERIMENT_ID,
                  match_id=MATCH_ID, detail_tab_id=CONTROL["tab_id"]),
             _row(CONTROL, 17, "live_snapshot", experiment_id=EXPERIMENT_ID, match_id=MATCH_ID,
                  request_path=f"/rest/offer/v3/live/matches/{MATCH_ID}/patches", started_at=16.5,
                  status=200, body=final)]
    for source in (OVERVIEW, DETAIL, CONTROL):
        own = [r for r in rows if r["source"] == source and r["channel"] == "measure"]
        for seq, row in enumerate(sorted(own, key=lambda r: r["message"]["at"]), 1):
            row["message"]["seq"] = seq
    return rows


def _portable_replay_uses_evidence_not_claimed_totals(rows, expected):
    import socket
    import tempfile
    from pathlib import Path
    from unittest.mock import patch
    from .capacity_report import load_experiment_json
    from .experiment_export import report_document
    from .match_experiment import MatchExperimentStore
    store = MatchExperimentStore()
    for row in rows:
        store.observe(row["source"], row["message"], channel=row["channel"],
                      received_at=row["received_at"], instance=row["client"]["instance"])
    document = report_document(EXPERIMENT_ID, expected, store.export_record(EXPERIMENT_ID))
    # A portable report must reproduce raw prices, not trust an edited COVERED claim.
    document["stages"] = {"detail_open": {"outcome": "MISSED", "summary": {"covered_changes": 999}}}
    def deny_network(*args, **kwargs):
        raise AssertionError("Portable LMJPID replay attempted a network connection")
    with tempfile.TemporaryDirectory(prefix="lmjpid-replay-") as directory:
        path = Path(directory) / "report.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        with patch.object(socket.socket, "connect", deny_network), \
                patch.object(socket.socket, "connect_ex", deny_network):
            replayed = load_experiment_json(path)[0]
    for name in ("detail_open", "overview_only"):
        actual, original = replayed["stages"][name], expected["stages"][name]
        assert actual["outcome"] == original["outcome"]
        assert actual["summary"] == original["summary"]
        assert actual["opportunities"] == original["opportunities"]


def _reused_overview_gets_a_fresh_listing():
    from .match_experiment import MatchExperimentStore
    first, second = scenario(), copy.deepcopy(scenario())
    for row in second:
        message = row["message"]
        row["source"] = {**row["source"], "tab_id": {20: 22, 21: 23}.get(row["source"]["tab_id"], row["source"]["tab_id"])}
        row["received_at"] += 20
        message["at"] += 20
        if "started_at" in message:
            message["started_at"] += 20
        if "experiment_id" in message:
            message["experiment_id"] = "second-lm-experiment"
        if "detail_tab_id" in message:
            message["detail_tab_id"] = {20: 22, 21: 23}.get(message["detail_tab_id"], message["detail_tab_id"])
        if row["channel"] == "live" and message.get("type") == "rest":
            message["body"]["patches"][0]["version"] += 100
            if message["endpoint"] == "odds":
                groups = message["body"]["patches"][0]["value"]["matchEventGroups"]
                group = next(g for g in groups if g["matchId"] == MATCH_ID)
                group["eventGroups"][0]["cells"].append({"info": {
                    "oppId": COVERED_ID, "eventId": 2295943600, "odd": 2.4, "bettingEnabled": True}})
        if row["channel"] == "live" and message.get("type") == "ws_event":
            frame = message["frame"]
            marker = frame.index("[")
            payload = json.loads(frame[marker:])
            payload[1]["version"] += 100
            message["frame"] = frame[:marker] + json.dumps(payload)
    rows = first + [_row(OVERVIEW, 20, "live_socket", state="capture_start", socket=None)] + second
    counters = {}
    store = MatchExperimentStore()
    for row in rows:
        if row["channel"] == "measure":
            key = row["source"]["tab_id"]
            counters[key] = counters.get(key, 0) + 1
            row["message"]["seq"] = counters[key]
        store.observe(row["source"], row["message"], channel=row["channel"],
                      received_at=row["received_at"], instance=INSTANCE)
    latest = store.result("second-lm-experiment")["stages"]["detail_open"]
    assert latest["summary"]["detail_only_price_changed"] == 0, "Old frozen listing misclassified a newly listed main price as detail-only"
    assert latest["outcome"] == "AMBIGUOUS_NO_CHANGES", latest
    assert store.result(EXPERIMENT_ID)["stages"]["detail_open"]["outcome"] == "COVERED"


def run():
    from .match_experiment import analyze_record
    rows = scenario()
    saved = copy.deepcopy(rows)
    result = analyze_record(rows)[0]
    assert result.get("mechanism") == "lmjpid", "LMJPID still evaluated as MID/UO"
    opened = result["stages"]["detail_open"]
    closed = result["stages"]["overview_only"]
    assert opened["outcome"] == "COVERED", opened
    assert opened["summary"]["detail_only_price_changed"] == 1
    assert opened["summary"]["detail_only_covered"] == 1
    assert closed["outcome"] == "NO_SUBSCRIPTION", closed
    assert closed["summary"]["covered_changes"] == 0
    assert not result["continuity"]["proven"]
    assert rows == saved, "Analysis mutated original evidence"
    reordered = analyze_record(list(reversed(rows)))[0]
    for name in ("detail_open", "overview_only"):
        assert reordered["stages"][name]["summary"] == result["stages"][name]["summary"]
        assert reordered["stages"][name]["opportunities"] == result["stages"][name]["opportunities"]
    shared = analyze_record(scenario(shared=True))[0]
    assert shared["stages"]["overview_only"]["outcome"] == "COVERED", shared
    print("LMJPID experiment regression OK")
    _portable_replay_uses_evidence_not_claimed_totals(rows, result)
    _reused_overview_gets_a_fresh_listing()


if __name__ == "__main__":
    run()
