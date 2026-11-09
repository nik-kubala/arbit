"""Synthetic LMJPID boundary regressions; not evidence of a native WS schema."""
from __future__ import annotations

import copy
import json

from .lmjpid import LMStream
from .match_experiment import analyze_record
from .tests_lmjpid_experiment import scenario
from .tests_live_experiment import MATCH_ID, DETAIL, OVERVIEW, COVERED_ID, _lm_body, _row

PATH = "/eventTables/2/boxes/0/cells/0/odd"


def frame(version, operations):
    return f"42/LMJPID{MATCH_ID}sk," + json.dumps(["LM", {"version": version, "patch": operations}])


def _result(rows):
    return analyze_record(rows)[0]["stages"]["detail_open"]


def _test_native_lm_versioned_patch():
    stream = LMStream(MATCH_ID, _lm_body(100))
    native = f"42/LMJPID{MATCH_ID}sk," + json.dumps(["LM", {"version": 101, "patch": [
        {"op": "replace", "path": PATH, "value": 2.65},
        {"op": "replace", "path": "/eventTables/0/boxes/0/cells/0/active", "value": False},
    ]}])
    disposition = stream.apply(native)
    assert disposition == "applied", (disposition, stream.errors)
    assert stream.version == 101 and stream.valid
    assert stream.state["eventTables"][2]["boxes"][0]["cells"][0]["odd"] == 2.65
    assert stream.state["eventTables"][0]["boxes"][0]["cells"][0]["active"] is False


def _test_control_capture_keeps_earlier_measurement_receipts():
    rows = scenario(shared=True)
    control = next(row for row in rows if row["source"] == DETAIL
                   and row["message"].get("type") == "live_snapshot" and row["message"]["at"] == 8)
    sequence = control["message"]["seq"]
    for row in rows:
        if row["source"] == DETAIL and row["channel"] == "measure" and row["message"]["seq"] >= sequence:
            row["message"]["seq"] += 1
    # REST capture time precedes getResponseBody completion and sequence assignment.
    metadata = _row(DETAIL, 8.01, "ns_seen", namespace=f"LMJPID{MATCH_ID}sk",
                    socket="detail", direction="received", kind="event", event="LM")
    metadata["message"]["seq"] = sequence
    control["received_at"] = 8.02
    rows.insert(rows.index(control), metadata)
    healthy = _result(rows)
    assert healthy["outcome"] == "COVERED", healthy["continuity"]
    assert healthy["summary"]["covered_changes"] == 1
    # A genuinely missing accepted receipt must still invalidate the same result.
    missing = _result([row for row in rows if row is not metadata])
    assert missing["outcome"] == "INVALID_EVIDENCE"
    assert "MEASUREMENT_SEQUENCE_GAP" in missing["continuity"]["reasons"]


def run():
    _test_native_lm_versioned_patch()
    _test_control_capture_keeps_earlier_measurement_receipts()
    body = _lm_body(100)
    malformed = copy.deepcopy(body)
    malformed["matchPatches"]["patches"][0]["value"]["eventTables"].append(None)
    try:
        LMStream(MATCH_ID, malformed)
    except ValueError:
        pass
    else:
        raise AssertionError("Malformed side-market silently omitted from supposedly complete state")

    saved = copy.deepcopy(body)
    update = frame(101, [{"op": "replace", "path": PATH, "value": 2.65}])
    stream = LMStream(MATCH_ID, body)
    assert stream.apply(update) == "applied"
    assert stream.version == 101 and stream.state["eventTables"][2]["boxes"][0]["cells"][0]["odd"] == 2.65
    assert stream.apply(update) == "duplicate" and stream.valid
    before = copy.deepcopy(stream.state)
    broken = frame(102, [{"op": "replace", "path": PATH, "value": 3.9},
                         {"op": "remove", "path": "/missing-cell"}])
    assert stream.apply(broken) == "invalid" and not stream.valid
    assert stream.state == before and stream.version == 101, "Failed patch partially changed prediction"
    assert stream.apply(frame(102, [])) == "invalid", "Failure unexpectedly healed without a new baseline"
    assert body == saved
    conflicting = LMStream(MATCH_ID, body)
    conflicting.apply(update)
    assert conflicting.apply(frame(101, [{"op": "replace", "path": PATH, "value": 4}])) == "invalid"
    gapped = LMStream(MATCH_ID, body)
    assert gapped.apply(frame(103, [])) == "invalid" and gapped.version == 100
    assert gapped.gaps == [{"expected": 101, "received": 103}]

    missing = _result(scenario(missing=True))
    assert missing["outcome"] == "MISSED" and missing["summary"]["uncovered_changes"] == 1
    opaque = _result(scenario(opaque=True))
    assert opaque["outcome"] == "UNKNOWN" and opaque["summary"]["covered_changes"] is None
    assert "UNSUPPORTED_LM_SCHEMA" in opaque["continuity"]["missing_evidence"]
    for key in ("generation", "path"):
        rows = scenario()
        packet = next(r for r in rows if r["message"].get("type") == "ws_test")
        packet["source"] = {**packet["source"], key: None}
        assert _result(rows)["outcome"] != "COVERED", key
    rows = scenario()
    for row in rows:
        if row["source"] == DETAIL and row["message"].get("type") == "ns_seen":
            row["message"]["at"] = 6.5   # a future ACK cannot authorize an earlier packet
    assert _result(rows)["outcome"] == "UNKNOWN"

    # Availability-only changes must be tracked but cannot supply a decisive numeric success.
    rows = scenario(shared=True)
    for row in rows:
        message = row["message"]
        if message.get("type") == "ws_test" and message["at"] == 6:
            message["frame"] = frame(101, [{"op": "replace", "path": PATH.replace("/odd", "/active"), "value": False}])
        if message.get("type") == "live_snapshot" and message["at"] > 4:
            cell = message["body"]["matchPatches"]["patches"][0]["value"]["eventTables"][2]["boxes"][0]["cells"][0]
            cell.update(odd=2.4, active=False)
    availability = _result(rows)
    assert availability["outcome"] == "AMBIGUOUS_NO_CHANGES", availability
    assert availability["summary"]["availability_changed_opps"] == 1
    assert availability["summary"]["covered_changes"] == 1
    assert availability["summary"]["detail_only_price_changed"] == 0

    # The same oppId reassigned to a different eventId is removal + addition, not a price move.
    rows = scenario()
    original = next(r for r in rows if r["message"].get("type") == "live_snapshot")
    cell = original["message"]["body"]["matchPatches"]["patches"][0]["value"]["eventTables"][2]["boxes"][0]["cells"][0]
    old_event = cell["eventId"]
    new_event = old_event + 99
    for row in rows:
        message = row["message"]
        if message.get("type") == "ws_test" and message["at"] == 6:
            message["frame"] = frame(101, [{"op": "replace", "path": PATH.replace("/odd", "/eventId"), "value": new_event}])
        if message.get("type") == "live_snapshot" and message["at"] > 4:
            cell = message["body"]["matchPatches"]["patches"][0]["value"]["eventTables"][2]["boxes"][0]["cells"][0]
            cell.update(odd=2.4, eventId=new_event)
    reassigned = _result(rows)
    prices = [q for q in reassigned["opportunities"] if q["opp_id"] == COVERED_ID]
    assert {q["event_id"] for q in prices} == {old_event, new_event}
    assert reassigned["summary"]["covered_changes"] == 2 and reassigned["summary"]["detail_only_price_changed"] == 0
    rows = scenario()
    control = next(r for r in rows if r["message"].get("type") == "live_snapshot" and r["message"]["at"] == 8)
    control["message"]["body"]["matchPatches"]["patches"][0]["version"] = 99
    rollback = _result(rows)
    assert rollback["outcome"] != "COVERED" and rollback["summary"]["covered_changes"] is None, rollback
    rows = scenario()
    control = next(r for r in rows if r["message"].get("type") == "live_snapshot" and r["message"]["at"] == 8)
    control["message"]["body"]["matchPatches"]["patches"][0]["version"] = 102
    ahead = _result(rows)
    assert ahead["outcome"] == "UNKNOWN", "Equal endpoint prices hid an unreconstructed control version"

    # Detail mseq is unrelated to overview mseq. An overview gap cannot be hidden by a larger detail mseq.
    rows = scenario(shared=True)
    for row in rows:
        if row["channel"] != "measure":
            continue
        if row["source"] == DETAIL:
            row["message"]["seq"] += 1000
        elif row["source"]["tab_id"] == 10 and row["message"]["at"] >= 12:
            row["message"]["seq"] += 1
    gap_result = analyze_record(rows)[0]["stages"]["overview_only"]
    assert gap_result["outcome"] == "INVALID_EVIDENCE", gap_result
    assert gap_result["summary"]["covered_changes"] is None

    # A controlled document reload retires namespace evidence from its previous physical sockets.
    rows = scenario(shared=True)
    rows += [_row(OVERVIEW, 5, "live_socket", state="capture_start", socket=None),
             _row(OVERVIEW, 5.1, "live_socket", state="open", socket="new-main"),
             _row(OVERVIEW, 5.2, "live_socket", state="handshake", socket="new-main"),
             _row(OVERVIEW, 5.3, "ns_seen", namespace="LEIsk", socket="new-main",
                  direction="received", kind="connect")]
    ordered = sorted((r for r in rows if r["source"] == OVERVIEW and r["channel"] == "measure"),
                     key=lambda r: r["message"]["at"])
    for seq, row in enumerate(ordered, 1):
        row["message"]["seq"] = seq
    reloaded = analyze_record(rows)[0]["stages"]["overview_only"]
    assert reloaded["outcome"] != "COVERED", "An old document's LMJPID ACK authorized a retired socket"
    assert "LM_SOURCE_NOT_VERIFIED" in reloaded["continuity"]["missing_evidence"]

    # One native-shaped patch must update every market, not only the headline winner.
    rows = scenario()
    initial = next(r["message"]["body"] for r in rows if r["message"].get("type") == "live_snapshot")
    updated = copy.deepcopy(initial["matchPatches"]["patches"][0]["value"])
    for table in updated["eventTables"]:
        for box in table["boxes"]:
            for cell in box["cells"]:
                cell["odd"] += 0.1
    for row in rows:
        message = row["message"]
        if message.get("type") == "ws_test" and message["at"] == 6:
            message["frame"] = frame(101, [{"op": "replace", "path": "", "value": updated}])
        if message.get("type") == "live_snapshot" and message["at"] == 8:
            message["body"] = _lm_body(101, value=updated)
    all_markets = _result(rows)
    assert all_markets["outcome"] == "COVERED", all_markets
    assert all_markets["summary"]["changed_opps"] == 9 and all_markets["summary"]["covered_changes"] == 9
    assert {m["name"] for m in all_markets["markets"] if m["covered"]} == {
        "Víťaz zápasu", "Rohy - počet", "Handicap 1. setu", "Polčasy"}
    # A newer websocket patch may arrive while the older REST response is still in flight.
    rows = scenario()
    for row in rows:
        message = row["message"]
        if message.get("type") == "ws_test" and message["at"] == 6:
            message["at"] = 3.9  # REST requested at 3.5, captured at 4
        if message.get("type") == "live_snapshot" and message["at"] == 8:
            value = copy.deepcopy(message["body"]["matchPatches"]["patches"][0]["value"])
            value["eventTables"][2]["boxes"][0]["cells"][0]["odd"] = 2.8
            message["body"] = _lm_body(102, value=value)
    rows.append(_row(DETAIL, 6, "ws_test", match_id=MATCH_ID, namespace=f"LMJPID{MATCH_ID}sk",
                     socket="detail", event="LM", frame=frame(102, [
                         {"op": "replace", "path": PATH, "value": 2.8}])))
    own = sorted((r for r in rows if r["source"] == DETAIL and r["channel"] == "measure"),
                 key=lambda r: r["message"]["at"])
    for seq, row in enumerate(own, 1):
        row["message"]["seq"] = seq
    inflight = _result(rows)
    assert inflight["outcome"] == "COVERED", inflight
    opportunity = next(q for q in inflight["opportunities"] if q["opp_id"] == COVERED_ID)
    assert opportunity["initial_odd"] == 2.4 and opportunity["interval_initial_odd"] == 2.65
    assert opportunity["predicted_odd"] == 2.8 and inflight["summary"]["lm_messages"] == 1
    assert inflight["summary"]["applied_messages"] == 1, "Warmup LM was reported as applied inside the measured window"
    # A cell added by overview warmup exists at close, not in the original REST baseline.
    rows = scenario(shared=True)
    added = {"id": 2768999001, "eventId": 2295999001, "name": "Nový handicap",
             "active": True, "odd": 1.5}
    rows.append(_row(OVERVIEW, 9, "ws_test", match_id=MATCH_ID, namespace=f"LMJPID{MATCH_ID}sk",
                     socket="main", event="LM", frame=frame(102, [
                         {"op": "add", "path": "/eventTables/2/boxes/0/cells/-", "value": added}])))
    for row in rows:
        message = row["message"]
        if message.get("type") == "ws_test" and row["source"] == OVERVIEW and message["at"] == 12:
            message["frame"] = frame(103, [{"op": "replace", "path": PATH, "value": 2.8},
                {"op": "replace", "path": "/eventTables/2/boxes/0/cells/2/odd", "value": 1.7}])
        if message.get("type") == "live_snapshot" and message["at"] == 17:
            value = copy.deepcopy(message["body"]["matchPatches"]["patches"][0]["value"])
            value["eventTables"][2]["boxes"][0]["cells"].append({**added, "odd": 1.7})
            message["body"] = _lm_body(103, value=value)
    own = sorted((r for r in rows if r["source"] == OVERVIEW and r["channel"] == "measure"),
                 key=lambda r: r["message"]["at"])
    for seq, row in enumerate(own, 1):
        row["message"]["seq"] = seq
    warmed = analyze_record(rows)[0]["stages"]["overview_only"]
    assert warmed["outcome"] == "COVERED", warmed
    opportunity = next(q for q in warmed["opportunities"] if q["opp_id"] == added["id"])
    assert opportunity["initial_present"] is False and opportunity["interval_initial_present"] is True
    assert warmed["summary"]["baseline_opps"] == 9 and warmed["summary"]["interval_initial_opps"] == 10
    assert opportunity["interval_initial_odd"] == 1.5 and opportunity["final_odd"] == 1.7
    print("LMJPID stream boundaries OK")


if __name__ == "__main__":
    run()
