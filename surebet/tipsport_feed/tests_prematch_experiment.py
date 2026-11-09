"""Izolované PRE-MATCH meranie: detail zavretý, iba prirodzené UO športovej karty."""
from __future__ import annotations

import copy
import json
from pathlib import Path

from .prematch import PrematchFeed

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "prematch"
MATCH_ID = 8424987
SPORT = {"tab_id": 10, "generation": 1, "path": "/kurzy/hadzana-20", "mode": "prematch"}
DETAIL = {"tab_id": 20, "generation": 1, "path": "/kurzy/zapas/mock/8424987", "mode": "prematch"}
CONTROL = {**DETAIL, "tab_id": 21}
OTHER = {**SPORT, "tab_id": 30}


def _fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _cells(body):
    return {cell["id"]: cell for table in body["match"]["eventTables"]
            for box in table["boxes"] for cell in box["cells"]
            if isinstance(cell.get("odd"), (int, float)) and not isinstance(cell["odd"], bool)}


def _row(source, at, message_type, channel="measure", **fields):
    return {"received_at": at, "channel": channel, "client": {"instance": "pm-test-worker"},
            "source": source, "message": {"type": message_type, "at": at, **fields}}


def _uo(source, at, entries, socket):
    namespace = f"MID{MATCH_ID}sk"
    return _row(source, at, "pm_uo", experiment_id="experiment-1", match_id=MATCH_ID,
                namespace=namespace, socket=socket,
                frame=f"42/{namespace}," + json.dumps(["UO", entries]))


def _scenario(quiet=False):
    body = _fixture("match_detail_8424987.json")
    offer = _fixture("offers/supersport_20.json")
    feed = PrematchFeed()
    feed.ingest("offer", offer, 1.0, "/rest/offer/v2/offer")
    listing = next(match for match in feed.snapshot_json(1.0)["matches"] if match["match_id"] == MATCH_ID)
    listed = {selection["opp_id"] for market in listing["markets"] for selection in market["selections"]}
    cells = _cells(body)
    main_id = next(iter(sorted(set(cells) & listed)))
    extra = sorted(set(cells) - listed)
    assert len(extra) >= 2
    covered_id = extra[0]  # natívny totals; nezobrazená handicapová cena je nezávislý protidôkaz
    missed_id = next(cell["id"] for table in body["match"]["eventTables"] if table["id"] == "thc_2w_gp1-1"
                     for box in table["boxes"] for cell in box["cells"] if cell["id"] in extra)
    final = copy.deepcopy(body)
    if not quiet:
        for opp_id in (main_id, covered_id, missed_id):
            _cells(final)[opp_id]["odd"] = round(cells[opp_id]["odd"] + 0.25, 2)
    changed = _cells(final)
    rows = [
        _row(SPORT, 1, "rest", channel="live", endpoint="offer", status=200,
             request_path="/rest/offer/v2/offer", body=offer),
        _row(SPORT, 10, "pm_start", experiment_id="experiment-1", match_id=MATCH_ID,
             sport_tab_id=10, sport_path=SPORT["path"], sport_generation=1, detail_tab_id=20),
        _row(SPORT, 10.25, "pm_socket", socket="sport-socket", state="open"),
        _row(DETAIL, 11, "pm_snapshot", experiment_id="experiment-1", match_id=MATCH_ID,
             status=200, request_path=f"/rest/offer/v3/matches/{MATCH_ID}", started_at=10.5, body=body),
        _row(DETAIL, 12, "detached", channel="live", reason="karta zatvorená"),
        _row(SPORT, 12, "pm_detail_closed", experiment_id="experiment-1", match_id=MATCH_ID, detail_tab_id=20),
    ]
    if not quiet:
        rows += [
            _uo(SPORT, 13, [{"oppId": main_id, "odd": changed[main_id]["odd"]},
                            {"oppId": covered_id, "odd": changed[covered_id]["odd"]}], "sport-socket"),
            _uo(DETAIL, 14, [{"oppId": missed_id, "odd": changed[missed_id]["odd"]}], "detail-socket"),
            _uo(OTHER, 14, [{"oppId": missed_id, "odd": changed[missed_id]["odd"]}], "other-socket"),
        ]
    rows += [
        _row(SPORT, 20, "pm_window_end", experiment_id="experiment-1", match_id=MATCH_ID),
        _row(SPORT, 21, "pm_detail_open", experiment_id="experiment-1", match_id=MATCH_ID, detail_tab_id=21),
    ]
    if not quiet:
        rows.append(_uo(SPORT, 21.5, [{"oppId": missed_id, "odd": changed[missed_id]["odd"]}], "sport-socket"))
    rows.append(_row(CONTROL, 22, "pm_snapshot", experiment_id="experiment-1", match_id=MATCH_ID,
                     status=200, request_path=f"/rest/offer/v3/matches/{MATCH_ID}", started_at=21.2, body=final))
    return rows, (main_id, covered_id, missed_id), body


def _test_sport_only_provenance_and_retained_detail():
    from .match_experiment import analyze_record
    rows, (main_id, covered_id, missed_id), body = _scenario()
    result = analyze_record(rows)[0]
    assert result["outcome"] == "MISSED", result
    assert result["baseline"]["body"] == body
    assert result["baseline"]["tab_id"] == 20 and result["final"]["tab_id"] == 21
    assert result["summary"]["changed_opps"] == 3
    assert result["summary"]["covered_changes"] == 2
    assert result["summary"]["uncovered_changes"] == 1
    assert result["summary"]["all_prices_match"] is False
    assert result["summary"]["detail_only_changed"] == 2
    assert result["summary"]["detail_only_covered"] == 1
    assert result["summary"]["sport_uo_messages"] == 1
    assert result["summary"]["ignored_detail_uo_messages"] == 1
    assert result["summary"]["ignored_other_uo_messages"] == 1
    assert result["summary"]["ignored_outside_window_uo_messages"] == 1
    quotes = {quote["opp_id"]: quote for quote in result["opportunities"]}
    assert quotes[covered_id]["detail_only"] and quotes[covered_id]["covered_by_sport"]
    assert quotes[missed_id]["detail_only"] and not quotes[missed_id]["matched"]
    assert not quotes[main_id]["detail_only"]
    assert any(source["tab_id"] == 10 and source["socket_id"] == "sport-socket"
               and source["namespace"] == f"MID{MATCH_ID}sk" for source in result["sources"])
    assert sum(market["uncovered"] for market in result["markets"]) == 1
    assert result["continuity"]["proven"] is False


def _test_quiet_market_is_ambiguous():
    from .match_experiment import analyze_record
    rows, _, _ = _scenario(quiet=True)
    result = analyze_record(rows)[0]
    assert result["outcome"] == "AMBIGUOUS_NO_CHANGES", result
    assert result["summary"]["changed_opps"] == 0 and result["summary"]["all_prices_match"]
    assert result["continuity"]["proven"] is False


def _analyze(rows):
    from .match_experiment import analyze_record
    return analyze_record(rows)[0]


def _result_with(rows, *extra):
    return _analyze(list(rows) + list(extra))


def _replace_message(rows, index, **fields):
    rows = list(rows)
    rows[index] = {**rows[index], "message": {**rows[index]["message"], **fields}}
    return rows


def _snapshot_index(rows, tab_id):
    return next(index for index, row in enumerate(rows)
                if row["message"].get("type") == "pm_snapshot"
                and (row.get("source") or {}).get("tab_id") == tab_id)


def _test_full_native_body_survives_close_and_input_is_not_mutated():
    from .match_experiment import MatchExperimentStore
    rows, _, body = _scenario()
    index = _snapshot_index(rows, 20)
    store = MatchExperimentStore()
    for row in rows:
        store.observe(row["source"], row["message"], channel=row["channel"],
                      received_at=row["received_at"], instance=row["client"]["instance"])
    result = store.results()[0]
    assert result["baseline"]["body"] == body
    assert result["baseline"]["body"] is not rows[index]["message"]["body"]
    counts = (result["baseline"]["table_count"], result["baseline"]["box_count"],
              result["baseline"]["cell_count"], result["baseline"]["priced_count"])
    assert counts == (9, 16, 40, 40), counts
    rows[index]["message"]["body"] = {"match": {"id": MATCH_ID, "eventTables": []}}
    again = store.results()[0]
    assert again["baseline"]["body"] == body
    assert again["outcome"] == "MISSED"


def _test_unknown_list_evidence_is_null():
    rows, _, _ = _scenario()
    rows = [row for row in rows if row["message"].get("endpoint") != "offer"]
    result = _analyze(rows)
    summary = result["summary"]
    assert summary["detail_only_opps"] is None
    assert summary["detail_only_changed"] is None and summary["detail_only_covered"] is None
    assert summary["changed_opps"] == 3 and summary["covered_changes"] == 2
    assert result["outcome"] == "MISSED"


def _test_wrong_prediction_without_price_change_is_mismatch():
    rows, (_, _, missed_id), body = _scenario(quiet=True)
    odd = _cells(body)[missed_id]["odd"]
    wrong = round(odd + 0.4, 2)
    rows = list(rows[:-1]) + [_uo(SPORT, 19.5, [{"oppId": missed_id, "odd": wrong}],
                                  "sport-socket")] + list(rows[-1:])
    result = _analyze(rows)
    assert result["outcome"] == "MISSED", result
    summary = result["summary"]
    assert summary["changed_opps"] == 0 and summary["all_prices_match"] is False
    assert summary["mismatched_opps"] == 1 and summary["covered_changes"] == 0
    quotes = {quote["opp_id"]: quote for quote in result["opportunities"]}
    assert quotes[missed_id]["predicted_odd"] == wrong
    assert quotes[missed_id]["matched"] is False and quotes[missed_id]["changed"] is False
    assert result["continuity"]["status"] == "NO_OBSERVED_BREAK"


def _test_uo_without_odd_is_activity_not_deletion():
    rows, (_, covered_id, _), body = _scenario(quiet=True)
    odd = _cells(body)[covered_id]["odd"]
    extra = [_uo(SPORT, 12.5, [{"oppId": covered_id, "odd": odd}], "sport-socket"),
             _uo(SPORT, 13.5, [{"oppId": covered_id}], "sport-socket")]
    result = _analyze(list(rows[:-1]) + extra + list(rows[-1:]))
    summary = result["summary"]
    assert summary["sport_uo_messages"] == 2 and summary["sport_uo_entries"] == 2
    quotes = {quote["opp_id"]: quote for quote in result["opportunities"]}
    assert quotes[covered_id]["predicted_odd"] == odd
    assert quotes[covered_id]["matched"] is True and quotes[covered_id]["changed"] is False
    assert result["outcome"] == "AMBIGUOUS_NO_CHANGES", result


def _test_added_and_removed_opps_are_uncovered():
    rows, (_, covered_id, _), body = _scenario(quiet=True)
    final = copy.deepcopy(body)
    new_id = 900000001
    removed = None
    for table in final["match"]["eventTables"]:
        for box in table["boxes"]:
            for cell in list(box["cells"]):
                if cell["id"] == covered_id:
                    removed = cell
                    box["cells"].remove(cell)
    assert removed is not None
    first_box = final["match"]["eventTables"][0]["boxes"][0]
    first_box["cells"].append({"id": new_id, "eventId": first_box["cells"][0]["eventId"],
                               "odd": 3.33, "name": "nova cena"})
    rows = _replace_message(rows, _snapshot_index(rows, 21), body=final)
    result = _result_with(rows, _uo(SPORT, 13, [{"oppId": new_id, "odd": 3.33}], "sport-socket"))
    summary = result["summary"]
    assert summary["baseline_opps"] == 40 and summary["final_opps"] == 40
    assert summary["changed_opps"] == 2 and summary["uncovered_changes"] == 2
    assert summary["covered_changes"] == 0 and result["outcome"] == "MISSED"
    quotes = {quote["opp_id"]: quote for quote in result["opportunities"]}
    assert quotes[covered_id]["final_odd"] is None and quotes[covered_id]["changed"] is True
    assert quotes[covered_id]["matched"] is False
    assert quotes[new_id]["initial_odd"] is None and quotes[new_id]["changed"] is True
    assert quotes[new_id]["matched"] is False and quotes[new_id]["covered_by_sport"] is False


def _test_malformed_and_late_baseline_are_invalid():
    for patch in ("late", "malformed"):
        rows, _, _ = _scenario()
        baseline_index = _snapshot_index(rows, DETAIL["tab_id"])
        if patch == "late":
            rows = _replace_message(rows, baseline_index, started_at=12.5)
        else:
            rows = _replace_message(rows, baseline_index, body="poskodene")
        result = _analyze(rows)
        assert result["outcome"] == "INVALID_EVIDENCE", (patch, result["outcome"])
        assert result["baseline"] is None


def _test_reopen_before_end_invalidates_window():
    rows, _, _ = _scenario()
    index = next(i for i, row in enumerate(rows) if row["message"].get("type") == "pm_detail_open")
    result = _analyze(_replace_message(rows, index, at=15.0))
    assert result["outcome"] == "INVALID_EVIDENCE", result
    assert result["continuity"]["proven"] is False


def _test_sport_socket_loss_is_observed_break():
    rows, _, _ = _scenario()
    result = None
    for state in ("closed", "error"):
        result = _result_with(rows, _row(SPORT, 15, "pm_socket", socket="sport-socket",
                                         state=state))
        assert result["continuity"]["status"] == "OBSERVED_BREAK", (state, result["continuity"])
        assert result["continuity"]["reasons"], state
        assert result["outcome"] == "INVALID_EVIDENCE", (state, result["outcome"])
    entry = next(source for source in result["sources"] if source["tab_id"] == 10
                 and source["socket_id"] == "sport-socket"
                 and source["namespace"] == f"MID{MATCH_ID}sk")
    assert entry["sport_only_messages"] == 1 and entry["entries"] == 2
    assert entry["excluded_messages"] == 1


def _test_measure_gap_restart_and_generation_invalidate():
    rows, _, _ = _scenario()
    gapped = _result_with(
        rows,
        _row(SPORT, 13.0, "rest_status", request_path="/rest/offer/v2/offer", status=200,
             seq=1),
        _row(SPORT, 13.4, "rest_status", request_path="/rest/offer/v2/offer", status=200,
             seq=7))
    assert gapped["continuity"]["status"] == "OBSERVED_BREAK"
    assert gapped["outcome"] == "INVALID_EVIDENCE"
    restart = _row(SPORT, 15, "heartbeat", channel="live", attached=True)
    restart["client"] = {"instance": "pm-test-worker-2"}
    restarted = _result_with(rows, restart)
    assert restarted["continuity"]["status"] == "OBSERVED_BREAK"
    assert restarted["outcome"] == "INVALID_EVIDENCE"
    other_generation = _row({**SPORT, "generation": 2}, 15, "heartbeat", channel="live",
                            attached=True)
    changed = _result_with(rows, other_generation)
    assert changed["continuity"]["status"] == "OBSERVED_BREAK"
    assert changed["outcome"] == "INVALID_EVIDENCE"


def _test_http_403_in_window_is_break():
    rows, _, _ = _scenario()
    result = _result_with(rows, _row(SPORT, 14, "rest_status",
                                     request_path="/rest/offer/v2/offer", status=403))
    assert result["continuity"]["status"] == "OBSERVED_BREAK"
    assert result["outcome"] == "INVALID_EVIDENCE"
    assert any("403" in reason for reason in result["continuity"]["reasons"])


def _test_pause_aborts_but_post_window_pause_does_not():
    rows, _, _ = _scenario()
    result = _result_with(rows, _row(SPORT, 14, "pm_pause", experiment_id="experiment-1",
                                     match_id=MATCH_ID, reason="odmietnute pripojenie"))
    assert result["outcome"] == "ABORTED", result
    late = _result_with(rows, _row(SPORT, 21, "pm_pause", experiment_id="experiment-1",
                                   match_id=MATCH_ID, reason="neskoro"))
    assert late["outcome"] == "MISSED", late


def _test_initial_tab_post_end_snapshot_is_not_final():
    rows, _, body = _scenario()
    late_initial = _row(DETAIL, 21, "pm_snapshot", experiment_id="experiment-1",
                        match_id=MATCH_ID, status=200,
                        request_path=f"/rest/offer/v3/matches/{MATCH_ID}", started_at=20.5,
                        body=body)
    result = _result_with(rows, late_initial)
    assert result["final"]["tab_id"] == 21 and result["final"]["at"] == 22
    without_control = [row for row in rows
                       if not (row["message"].get("type") == "pm_snapshot"
                               and (row.get("source") or {}).get("tab_id") == 21)]
    result = _analyze(without_control + [late_initial])
    assert result["final"] is None and result["outcome"] == "WAITING_FINAL", result


def _test_capture_time_order_beats_record_order():
    rows, _, _ = _scenario()
    forward = _analyze(rows)
    backward = _analyze(list(reversed(rows)))
    assert forward["summary"] == backward["summary"]
    assert forward["outcome"] == backward["outcome"]
    assert forward["continuity"] == backward["continuity"]
    assert forward["baseline"]["at"] == backward["baseline"]["at"] == 11
    assert forward["final"]["at"] == backward["final"]["at"] == 22
    assert [(quote["opp_id"], quote["predicted_odd"], quote["covered_by_sport"])
            for quote in forward["opportunities"]] == \
           [(quote["opp_id"], quote["predicted_odd"], quote["covered_by_sport"])
            for quote in backward["opportunities"]]


def _test_warmup_uo_sets_interval_start_only():
    rows, (_, covered_id, _), body = _scenario(quiet=True)
    cells = _cells(body)
    warmup_odd = round(cells[covered_id]["odd"] + 0.5, 2)
    final = copy.deepcopy(body)
    _cells(final)[covered_id]["odd"] = warmup_odd
    rows = _replace_message(rows, _snapshot_index(rows, 21), body=final)
    warmup = _uo(DETAIL, 11.5, [{"oppId": covered_id, "odd": warmup_odd}], "detail-socket")
    result = _analyze(rows[:-1] + [warmup] + rows[-1:])
    summary = result["summary"]
    assert summary["warmup_uo_messages"] == 1 and summary["warmup_uo_entries"] == 1
    assert summary["sport_uo_messages"] == 0
    assert summary["changed_opps"] == 0 and summary["uncovered_changes"] == 0
    quotes = {quote["opp_id"]: quote for quote in result["opportunities"]}
    assert quotes[covered_id]["initial_odd"] == cells[covered_id]["odd"]
    assert quotes[covered_id]["interval_initial_odd"] == warmup_odd
    assert quotes[covered_id]["changed"] is False
    assert quotes[covered_id]["changed_since_baseline"] is True
    assert quotes[covered_id]["matched"] is True
    assert result["outcome"] == "AMBIGUOUS_NO_CHANGES", result
    assert result["continuity"]["status"] != "OBSERVED_BREAK"


def _test_eligible_uo_needs_bound_tab_mid_and_socket():
    rows, (_, covered_id, _), body = _scenario(quiet=True)
    odd = _cells(body)[covered_id]["odd"]
    namespace = f"MID{MATCH_ID}sk"
    foreign_namespace = f"MID{MATCH_ID + 1}sk"
    foreign = _row(SPORT, 13, "pm_uo", experiment_id="experiment-1", match_id=MATCH_ID,
                   namespace=foreign_namespace, socket="sport-socket",
                   frame=f"42/{foreign_namespace}," + json.dumps(
                       ["UO", [{"oppId": covered_id, "odd": odd}]]))
    other_tab = _uo(OTHER, 13, [{"oppId": covered_id, "odd": odd}], "other-socket")
    no_socket = _row(SPORT, 13, "pm_uo", experiment_id="experiment-1", match_id=MATCH_ID,
                     namespace=namespace,
                     frame=f"42/{namespace}," + json.dumps(
                         ["UO", [{"oppId": covered_id, "odd": odd}]]))
    eligible = _uo(SPORT, 13, [{"oppId": covered_id, "odd": odd}], "sport-socket-2")
    rows.insert(-1, _row(SPORT, 10.5, "ns_seen", namespace=namespace, socket="sport-socket-2",
                         kind="connect", direction="in"))
    result = _analyze(rows[:-1] + [foreign, other_tab, no_socket, eligible] + rows[-1:])
    summary = result["summary"]
    assert summary["sport_uo_messages"] == 1 and summary["sport_uo_entries"] == 1
    assert summary["ignored_other_uo_messages"] == 3
    assert summary["ignored_detail_uo_messages"] == 0
    entry = next(source for source in result["sources"]
                 if source["socket_id"] == "sport-socket-2")
    assert entry["role"] == "sport" and entry["sport_only_messages"] == 1


def _sequenced_sport(rows):
    rows = copy.deepcopy(rows)
    sport_rows = [row for row in rows if row["source"]["tab_id"] == SPORT["tab_id"]
                  and row["channel"] == "measure"]
    for seq, row in enumerate(sorted(sport_rows, key=lambda row: row["message"]["at"]), 1):
        row["message"]["seq"] = seq
    return rows


def _test_every_price_has_a_prediction():
    rows, _, body = _scenario(quiet=True)
    result = _analyze(rows)
    expected = {opp_id: cell["odd"] for opp_id, cell in _cells(body).items()}
    assert {quote["opp_id"]: quote["predicted_odd"] for quote in result["opportunities"]} == expected
    assert result["summary"]["all_prices_match"] is True


def _test_uo_older_than_baseline_cannot_override_it():
    rows, (_, covered_id, _), body = _scenario(quiet=True)
    old = _uo(SPORT, 10.7, [{"oppId": covered_id, "odd": _cells(body)[covered_id]["odd"] + 0.4}],
              "sport-socket")
    result = _result_with(rows, old)
    assert result["outcome"] == "AMBIGUOUS_NO_CHANGES"
    assert result["summary"]["all_prices_match"] is True
    assert result["summary"]["warmup_uo_messages"] == 0


def _test_first_control_snapshot_cannot_be_repaired_by_later_rest():
    rows, _, body = _scenario()
    later = _row(CONTROL, 25, "pm_snapshot", experiment_id="experiment-1", match_id=MATCH_ID,
                 status=200, request_path=f"/rest/offer/v3/matches/{MATCH_ID}", started_at=24, body=body)
    result = _result_with(rows, later)
    assert result["final"]["at"] == 22
    assert result["summary"]["changed_opps"] == 3 and result["summary"]["uncovered_changes"] == 1


def _test_snapshot_captured_after_close_is_not_a_baseline():
    rows, _, _ = _scenario()
    result = _analyze(_replace_message(rows, _snapshot_index(rows, 20), at=12.5))
    assert result["baseline"] is None and result["outcome"] == "INVALID_EVIDENCE"


def _test_measurement_sequence_includes_prematch_messages():
    rows, _, _ = _scenario()
    rows += [_row(SPORT, 9, "measure_start"),
             _row(SPORT, 25, "pm_socket", socket="sport-socket", state="closed")]
    result = _analyze(_sequenced_sport(rows))
    assert result["outcome"] == "MISSED"
    assert result["continuity"]["status"] == "NO_OBSERVED_BREAK"
    # Aj strata samotného pm_uo, nie iba metadát, musí byť viditeľná.
    rows, _, _ = _scenario()
    rows = _sequenced_sport(rows)
    rows = [row for row in rows if not (row["source"]["tab_id"] == SPORT["tab_id"]
                                      and row["message"]["type"] == "pm_uo"
                                      and row["message"]["at"] == 13)]
    result = _analyze(rows)
    assert result["outcome"] == "INVALID_EVIDENCE"
    assert result["continuity"]["status"] == "OBSERVED_BREAK"


def _test_same_timestamp_uses_causal_sport_sequence():
    rows, _, _ = _scenario()
    for row in rows:
        if row["source"]["tab_id"] == SPORT["tab_id"] and row["message"]["type"] == "pm_uo":
            row["message"]["at"] = 20
    result = _analyze(_sequenced_sport(rows))
    assert result["summary"]["covered_changes"] == 2 and result["summary"]["uncovered_changes"] == 1
    assert result["summary"]["ignored_outside_window_uo_messages"] == 1


def _test_missing_control_is_unknown_not_removed_prices():
    rows, _, _ = _scenario()
    rows = [row for row in rows if not (row["message"]["type"] == "pm_snapshot"
                                      and row["source"]["tab_id"] == CONTROL["tab_id"])]
    result = _result_with(rows, _row(SPORT, 14, "pm_pause", experiment_id="experiment-1",
                                     match_id=MATCH_ID, reason="prerušené meranie"))
    assert result["outcome"] == "ABORTED" and result["final"] is None
    assert result["summary"]["final_opps"] is None
    assert result["summary"]["changed_opps"] is None
    assert result["summary"]["covered_changes"] is None and result["summary"]["uncovered_changes"] is None
    assert result["summary"]["all_prices_match"] is None
    assert all(quote["changed"] is None and quote["matched"] is None for quote in result["opportunities"])
    assert result["markets"] == []


def _test_async_body_read_keeps_capture_time_for_warmup():
    rows, (_, covered_id, _), body = _scenario(quiet=True)
    rows = _replace_message(rows, _snapshot_index(rows, 20), seq=11)
    final = copy.deepcopy(body)
    moved = _cells(body)[covered_id]["odd"] + 0.4
    _cells(final)[covered_id]["odd"] = moved
    rows = _replace_message(rows, _snapshot_index(rows, 21), body=final)
    warmup = _uo(DETAIL, 11.1, [{"oppId": covered_id, "odd": moved}], "detail-socket")
    warmup["message"]["seq"] = 10  # zachytené po at snímky, ale pred dokončením getResponseBody
    result = _result_with(rows, warmup)
    assert result["outcome"] == "AMBIGUOUS_NO_CHANGES"
    assert result["summary"]["warmup_uo_messages"] == 1
    assert result["summary"]["changed_opps"] == 0 and result["summary"]["all_prices_match"] is True


def _test_offer_pages_and_scopes_survive_pretest_cache():
    def empty_matches(value):
        if isinstance(value, dict):
            for key, child in value.items():
                if key == "matches" and isinstance(child, list):
                    value[key] = []
                else:
                    empty_matches(child)
        elif isinstance(value, list):
            for child in value:
                empty_matches(child)

    for other_scope in (False, True):
        rows, (main_id, _, _), _ = _scenario()
        first = rows[0]
        second_body = copy.deepcopy(first["message"]["body"])
        empty_matches(second_body)
        if other_scope:
            second_body["contentTitle"] = "Iná súťaž (syntetický rozsah)"
        else:
            second_body["pagination"].update(page=2, offset=75)
        second = _row(SPORT, 2, "rest", channel="live", endpoint="offer", status=200,
                      request_path="/rest/offer/v2/offer", body=second_body)
        old_body = copy.deepcopy(first["message"]["body"])
        empty_matches(old_body)
        older = _row(SPORT, 0.5, "rest", channel="live", endpoint="offer", status=200,
                     request_path="/rest/offer/v2/offer", body=old_body)
        result = _analyze([first, second, older] + rows[1:])
        quotes = {quote["opp_id"]: quote for quote in result["opportunities"]}
        assert quotes[main_id]["detail_only"] is False
        assert result["summary"]["detail_only_changed"] == 2


def _test_list_evidence_never_crosses_worker_instances():
    from .match_experiment import analyze_record
    old, _, _ = _scenario(quiet=True)
    current = copy.deepcopy(old[1:])  # nový worker nezachytil žiadny zoznam
    for row in current:
        row["client"]["instance"] = "new-pm-worker"
        row["received_at"] += 100
        row["source"]["tab_id"] = {20: 40, 21: 41}.get(row["source"]["tab_id"], row["source"]["tab_id"])
        message = row["message"]
        for key in ("at", "started_at"):
            if key in message:
                message[key] += 100
        if "experiment_id" in message:
            message["experiment_id"] = "experiment-2"
        if "detail_tab_id" in message:
            message["detail_tab_id"] = {20: 40, 21: 41}[message["detail_tab_id"]]
    result = next(row for row in analyze_record(old + current) if row["experiment_id"] == "experiment-2")
    assert result["summary"]["detail_only_opps"] is None
    assert result["summary"]["detail_only_changed"] is None
    assert all(quote["detail_only"] is None for quote in result["opportunities"])


def _subscription_context(*, target=True):
    namespace = f"MID{MATCH_ID}sk" if target else f"MID{MATCH_ID + 1}sk"
    return [
        _row(SPORT, 1.5, "measure_start"),
        _row(SPORT, 2, "pm_socket", socket="sport-socket", state="open"),
        _row(SPORT, 2.1, "pm_socket", socket="sport-socket", state="handshake"),
        _row(SPORT, 3, "ns_seen", socket="sport-socket", namespace=namespace,
             direction="received", kind="connect"),
        _row(SPORT, 3.1, "ns_join", socket="sport-socket", namespace=namespace,
             event="JOIN_ROOM", room="ODDS"),
        _row(SPORT, 4, "ns_seen", socket="sport-socket", namespace="MID99999sk",
             direction="received", kind="connect"),
        _row(SPORT, 4.1, "ns_join", socket="sport-socket", namespace="MID99999sk",
             event="JOIN_ROOM", room="ODDS"),
        _row(SPORT, 14, "pm_socket", socket="sport-socket", state="ping"),
        _row(SPORT, 19, "pm_socket", socket="sport-socket", state="ping"),
    ]


def _with_capture_context(rows, *, target=True, complete=True):
    rows = copy.deepcopy(rows)
    for row in rows:
        if row["message"]["type"] == "pm_start":
            row["message"]["sport_capture_from_navigation"] = complete
        elif row["message"]["type"] == "pm_window_end":
            row["message"]["measure_dropped"] = 0
    return _sequenced_sport(sorted(rows + _subscription_context(target=target), key=lambda row: row["message"]["at"]))


def _test_subscription_before_window_is_not_lost_to_other_namespaces():
    rows, _, _ = _scenario(quiet=True)
    result = _analyze(_with_capture_context(rows))
    subscription = result["subscription"]
    assert subscription["namespace"] == f"MID{MATCH_ID}sk"
    assert subscription["namespace_connected"] is True
    assert subscription["join_room_odds_requested"] is True
    assert subscription["observed_uo_messages"] == 0
    assert subscription["status"] == "REQUESTED"
    assert result["outcome"] == "AMBIGUOUS_NO_CHANGES"
    assert result["continuity"]["status"] == "NO_OBSERVED_BREAK"
    assert result["continuity"]["proven"] is False
    assert any(source["role"] == "sport" and source["socket_id"] == "sport-socket"
               and source["namespace"] == f"MID{MATCH_ID}sk"
               and source["sport_only_messages"] == 0 for source in result["sources"])


def _test_missing_subscription_is_distinct_from_unobserved_metadata():
    rows, _, _ = _scenario(quiet=True)
    absent = _analyze(_with_capture_context(rows, target=False))
    assert absent["outcome"] == "NO_SUBSCRIPTION"
    assert absent["subscription"]["namespace_connected"] is False
    assert absent["subscription"]["join_room_odds_requested"] is False
    unknown = _analyze(rows)
    assert unknown["outcome"] == "AMBIGUOUS_NO_CHANGES"
    assert unknown["subscription"]["status"] == "UNKNOWN"
    assert unknown["subscription"]["namespace_connected"] is None
    assert "MID_CONNECT_NOT_OBSERVED" in unknown["continuity"]["missing_evidence"]
    assert "ODDS_JOIN_NOT_OBSERVED" in unknown["continuity"]["missing_evidence"]
    assert unknown["continuity"]["diagnostics"]
    partial = _analyze(_with_capture_context(rows, target=False, complete=False))
    assert partial["subscription"]["status"] == "UNKNOWN"
    assert partial["outcome"] == "AMBIGUOUS_NO_CHANGES"
    quiet_transport = [row for row in _with_capture_context(rows)
                       if not (row["message"]["type"] == "pm_socket" and row["message"]["state"] == "ping")]
    no_contact = _analyze(_sequenced_sport(quiet_transport))
    assert no_contact["subscription"]["status"] == "REQUESTED"
    assert no_contact["continuity"]["status"] == "UNKNOWN"
    assert "SOCKET_ACTIVITY_NOT_OBSERVED" in no_contact["continuity"]["missing_evidence"]


def _test_namespace_connect_and_odds_join_must_share_socket():
    rows, _, _ = _scenario(quiet=True)
    rows = _with_capture_context(rows)
    for row in rows:
        message = row["message"]
        if message["type"] == "ns_join" and message["namespace"] == f"MID{MATCH_ID}sk":
            message["socket"] = "different-socket"
    result = _analyze(rows)
    assert result["subscription"]["status"] not in ("REQUESTED", "OBSERVED_UPDATES")
    assert result["outcome"] != "COVERED"
    # Odchádzajúci connect nie je potvrdenie prijatého pripojenia.
    for row in rows:
        if row["message"]["type"] == "ns_seen":
            row["message"]["direction"] = "sent"
    result = _analyze(rows)
    assert result["subscription"]["namespace_connected"] is not True
    # Ping druhého socketu nepotvrdzuje zdravie konkrétneho MID/ODDS odberu.
    original, _, _ = _scenario(quiet=True)
    mixed = [row for row in _with_capture_context(original)
             if not (row["message"]["type"] == "pm_socket" and row["message"]["state"] == "ping")]
    mixed += [_row(SPORT, 2.5, "pm_socket", socket="other-socket", state="open"),
              _row(SPORT, 2.6, "pm_socket", socket="other-socket", state="handshake"),
              _row(SPORT, 19, "pm_socket", socket="other-socket", state="ping")]
    result = _analyze(_sequenced_sport(sorted(mixed, key=lambda row: row["message"]["at"])))
    assert result["subscription"]["status"] == "REQUESTED"
    assert result["continuity"]["status"] == "UNKNOWN"


def _test_frame_mid_and_country_cannot_be_replaced_by_metadata():
    rows, (_, covered_id, _), body = _scenario(quiet=True)
    moved = _cells(body)[covered_id]["odd"] + 0.25
    for namespace in (f"MID{MATCH_ID + 1}sk", f"MID{MATCH_ID}cz"):
        update = _uo(SPORT, 13, [{"oppId": covered_id, "odd": moved}], "sport-socket")
        update["message"]["frame"] = f"42/{namespace}," + json.dumps(
            ["UO", [{"oppId": covered_id, "odd": moved}]])
        result = _result_with(rows, update)
        assert result["summary"]["sport_uo_messages"] == 0
        quote = next(quote for quote in result["opportunities"] if quote["opp_id"] == covered_id)
        assert quote["predicted_odd"] == _cells(body)[covered_id]["odd"]


def _test_availability_changes_are_not_hidden_by_equal_odds():
    rows, (_, covered_id, _), body = _scenario(quiet=True)
    final = copy.deepcopy(body)
    _cells(final)[covered_id]["active"] = False
    rows = _replace_message(rows, _snapshot_index(rows, CONTROL["tab_id"]), body=final)
    for entries, covered in (([{"oppId": covered_id, "odd": _cells(body)[covered_id]["odd"]}], False),
                             ([{"oppId": covered_id, "active": False}], True)):
        result = _result_with(rows, _uo(SPORT, 13, entries, "sport-socket"))
        quote = next(quote for quote in result["opportunities"] if quote["opp_id"] == covered_id)
        assert quote["initial_betting_enabled"] is True
        assert quote["final_betting_enabled"] is False
        assert quote["availability_changed"] is True and quote["price_changed"] is False
        assert quote["covered_by_sport"] is covered
        assert result["summary"]["availability_changed_opps"] == 1
        assert result["summary"]["detail_only_price_changed"] == 0
        assert result["outcome"] == ("AMBIGUOUS_NO_CHANGES" if covered else "MISSED")


def _test_null_odds_cell_remains_present_and_is_compared():
    rows, (_, covered_id, _), body = _scenario(quiet=True)
    baseline = copy.deepcopy(body)
    final = copy.deepcopy(body)
    _cells(baseline)[covered_id].update(odd=None, active=False)
    rows = _replace_message(rows, _snapshot_index(rows, DETAIL["tab_id"]), body=baseline)
    rows = _replace_message(rows, _snapshot_index(rows, CONTROL["tab_id"]), body=final)
    result = _analyze(rows)
    quote = next(quote for quote in result["opportunities"] if quote["opp_id"] == covered_id)
    assert quote["initial_present"] is True and quote["final_present"] is True
    assert quote["initial_odd"] is None and quote["final_odd"] == _cells(body)[covered_id]["odd"]
    assert quote["availability_changed"] is True and quote["matched"] is False
    assert result["summary"]["baseline_opps"] == 40
    assert result["outcome"] == "MISSED"


def _test_covered_requires_a_real_detail_only_price_change():
    rows, (main_id, covered_id, _), body = _scenario(quiet=True)
    for opp_id, outcome in ((main_id, "AMBIGUOUS_NO_CHANGES"), (covered_id, "COVERED")):
        final = copy.deepcopy(body)
        moved = _cells(body)[opp_id]["odd"] + 0.25
        _cells(final)[opp_id]["odd"] = moved
        scenario = _replace_message(rows, _snapshot_index(rows, CONTROL["tab_id"]), body=final)
        result = _result_with(scenario, _uo(SPORT, 13, [{"oppId": opp_id, "odd": moved}], "sport-socket"))
        assert result["outcome"] == outcome
        assert result["continuity"]["proven"] is False
        assert result["summary"]["detail_only_price_changed"] == (1 if opp_id == covered_id else 0)


def _test_unpriced_list_cell_is_not_mislabeled_detail_only():
    rows, (main_id, _, _), _ = _scenario(quiet=True)
    offer = copy.deepcopy(rows[0]["message"]["body"])
    for sport in offer["offerSuperSports"]:
        for tab in sport["tabs"]:
            for annual in tab["offerCompetitionAnnuals"]:
                for match in annual["matches"]:
                    if match["id"] == MATCH_ID:
                        for row in match["oppRows"]:
                            for opp in row["oppsTab"]:
                                if isinstance(opp, dict) and opp["id"] == main_id:
                                    opp.update(odd=None, bettingEnabled=False)
    rows = _replace_message(rows, 0, body=offer)
    result = _analyze(rows)
    quote = next(quote for quote in result["opportunities"] if quote["opp_id"] == main_id)
    assert quote["detail_only"] is False, "natívna zoznamová bunka bez ceny nie je detail-only"


def _test_unrelated_leave_is_not_a_break_of_selected_odds():
    rows, _, _ = _scenario(quiet=True)
    rows = _with_capture_context(rows)
    for namespace, room in ((f"MID{MATCH_ID}sk", "OTHER"), (f"MID{MATCH_ID}cz", "ODDS")):
        left = _row(SPORT, 15, "ns_join", namespace=namespace, room=room,
                    event="LEAVE_ROOM", socket="sport-socket")
        result = _result_with(rows, left)
        assert result["outcome"] == "AMBIGUOUS_NO_CHANGES"
        assert result["subscription"]["status"] == "REQUESTED"
        assert result["continuity"]["status"] == "NO_OBSERVED_BREAK"


def _single_detail_change():
    rows, (_, opp_id, _), body = _scenario(quiet=True)
    final = copy.deepcopy(body)
    moved = _cells(body)[opp_id]["odd"] + 0.25
    _cells(final)[opp_id]["odd"] = moved
    return _replace_message(rows, _snapshot_index(rows, CONTROL["tab_id"]), body=final), opp_id, moved


def _test_preclose_sequence_loss_cannot_prove_no_subscription():
    for after_start in (False, True):
        rows, _, _ = _scenario(quiet=True)
        rows = _with_capture_context(rows)
        if after_start:
            for row in rows:
                if row["message"]["type"] in ("ns_seen", "ns_join") and row["message"].get("namespace") == f"MID{MATCH_ID}sk":
                    row["message"]["at"] += 7.3
        rows = _sequenced_sport(sorted(rows, key=lambda row: row["message"]["at"]))
        rows = [row for row in rows if not (
            row["message"]["type"] in ("ns_seen", "ns_join")
            and row["message"].get("namespace") == f"MID{MATCH_ID}sk")]
        result = _analyze(rows)
        assert result["outcome"] != "NO_SUBSCRIPTION"
        assert result["subscription"]["capture_complete"] is False
        assert "SUBSCRIPTION_CAPTURE_SEQUENCE_INCOMPLETE" in result["continuity"]["missing_evidence"]


def _test_same_timestamp_uo_order_follows_source_sequence():
    rows, opp_id, moved = _single_detail_change()
    rows += [_uo(SPORT, 13, [{"oppId": opp_id, "odd": moved - 0.10}], "sport-socket"),
             _uo(SPORT, 13, [{"oppId": opp_id, "odd": moved}], "sport-socket")]
    rows = _sequenced_sport(sorted(rows, key=lambda row: row["message"]["at"]))
    for ordered in (rows, list(reversed(rows))):
        result = _analyze(ordered)
        assert result["outcome"] == "COVERED"
        quote = next(quote for quote in result["opportunities"] if quote["opp_id"] == opp_id)
        assert quote["predicted_odd"] == moved and quote["covered_by_sport"] is True


def _test_future_socket_cannot_change_finished_prediction():
    rows, opp_id, moved = _single_detail_change()
    rows += [_row(SPORT, 10.5, "pm_socket", socket="original-socket", state="open"),
             _uo(SPORT, 13, [{"oppId": opp_id, "odd": moved}], "original-socket")]
    before = _analyze(rows)
    future = _row(SPORT, 20.5, "pm_socket", socket="future-socket", state="open")
    after = _result_with(rows, future)
    assert before["outcome"] == after["outcome"] == "COVERED"
    assert before["summary"] == after["summary"]


def _test_missing_client_instance_cannot_cover_a_change():
    rows, opp_id, moved = _single_detail_change()
    rows.append(_uo(SPORT, 13, [{"oppId": opp_id, "odd": moved}], "sport-socket"))
    for row in rows:
        row["client"] = {}
    result = _analyze(rows)
    assert result["outcome"] != "COVERED"
    assert result["summary"]["sport_uo_messages"] == 0
    assert "CLIENT_INSTANCE_NOT_OBSERVED" in result["continuity"]["missing_evidence"]


def _test_incomplete_provenance_cannot_authorize_sport_uo():
    rows, opp_id, moved = _single_detail_change()
    rows = [row for row in rows if row["message"]["type"] not in ("pm_socket", "ns_seen", "ns_join")]
    rows += [_row(SPORT, 10.5, "pm_socket", socket="sport-socket", state="open"),
             _uo(SPORT, 13, [{"oppId": opp_id, "odd": moved}], "sport-socket")]
    assert _analyze(rows)["outcome"] == "COVERED"
    for missing in ("socket", "row-path", "row-generation", "bound-path",
                    "bound-generation", "socket-path", "future-socket"):
        damaged = copy.deepcopy(rows)
        update = next(row for row in damaged if row["message"]["type"] == "pm_uo")
        metadata = next(row for row in damaged if row["message"]["type"] == "pm_socket")
        start = next(row for row in damaged if row["message"]["type"] == "pm_start")
        if missing == "socket":
            damaged.remove(metadata)
        elif missing.startswith("row-"):
            update["source"] = {**update["source"], missing[4:]: None}
        elif missing.startswith("bound-"):
            start["message"]["sport_" + missing[6:]] = None
        elif missing == "socket-path":
            metadata["source"] = {**metadata["source"], "path": None}
        else:
            metadata["message"]["at"] = metadata["received_at"] = 14
        result = _analyze(damaged)
        assert result["outcome"] != "COVERED", (missing, result)
        assert result["summary"]["sport_uo_messages"] == 0, (missing, result["summary"])
        if missing.startswith("bound-"):
            assert result["outcome"] == "INVALID_EVIDENCE", (missing, result)
            assert result["summary"]["changed_opps"] is None
        else:
            quote = next(quote for quote in result["opportunities"] if quote["opp_id"] == opp_id)
            assert quote["predicted_odd"] == quote["interval_initial_odd"], (missing, quote)
        assert "UO_SOURCE_NOT_VERIFIED" in result["continuity"]["missing_evidence"]


def _test_list_identity_requires_complete_source_and_binding():
    rows, (main_id, _, _), _ = _scenario(quiet=True)
    for missing in ("list-path", "list-generation", "bound-path", "bound-generation"):
        damaged = copy.deepcopy(rows)
        if missing.startswith("list-"):
            damaged[0]["source"] = {**damaged[0]["source"], missing[5:]: None}
        else:
            start = next(row for row in damaged if row["message"]["type"] == "pm_start")
            start["message"]["sport_" + missing[6:]] = None
        result = _analyze(damaged)
        if missing.startswith("bound-"):
            assert result["outcome"] == "INVALID_EVIDENCE", (missing, result)
            assert result["summary"]["detail_only_opps"] is None
        else:
            quote = next(quote for quote in result["opportunities"] if quote["opp_id"] == main_id)
            assert quote["detail_only"] is None, (missing, quote)


def _test_result_mode_and_source_schema_is_prematch():
    from .match_experiment import analyze_record
    rows, _, _ = _scenario()
    result = analyze_record(rows)[0]
    assert result["mode"] == "prematch"
    assert result["sport_source"] == {"tab_id": 10, "path": SPORT["path"], "generation": 1}
    assert "overview_source" not in result


def run():
    _test_sport_only_provenance_and_retained_detail()
    _test_quiet_market_is_ambiguous()
    _test_full_native_body_survives_close_and_input_is_not_mutated()
    _test_unknown_list_evidence_is_null()
    _test_wrong_prediction_without_price_change_is_mismatch()
    _test_uo_without_odd_is_activity_not_deletion()
    _test_added_and_removed_opps_are_uncovered()
    _test_malformed_and_late_baseline_are_invalid()
    _test_reopen_before_end_invalidates_window()
    _test_sport_socket_loss_is_observed_break()
    _test_measure_gap_restart_and_generation_invalidate()
    _test_http_403_in_window_is_break()
    _test_pause_aborts_but_post_window_pause_does_not()
    _test_initial_tab_post_end_snapshot_is_not_final()
    _test_capture_time_order_beats_record_order()
    _test_warmup_uo_sets_interval_start_only()
    _test_eligible_uo_needs_bound_tab_mid_and_socket()
    _test_every_price_has_a_prediction()
    _test_uo_older_than_baseline_cannot_override_it()
    _test_first_control_snapshot_cannot_be_repaired_by_later_rest()
    _test_snapshot_captured_after_close_is_not_a_baseline()
    _test_measurement_sequence_includes_prematch_messages()
    _test_same_timestamp_uses_causal_sport_sequence()
    _test_missing_control_is_unknown_not_removed_prices()
    _test_async_body_read_keeps_capture_time_for_warmup()
    _test_offer_pages_and_scopes_survive_pretest_cache()
    _test_list_evidence_never_crosses_worker_instances()
    _test_subscription_before_window_is_not_lost_to_other_namespaces()
    _test_missing_subscription_is_distinct_from_unobserved_metadata()
    _test_namespace_connect_and_odds_join_must_share_socket()
    _test_frame_mid_and_country_cannot_be_replaced_by_metadata()
    _test_availability_changes_are_not_hidden_by_equal_odds()
    _test_null_odds_cell_remains_present_and_is_compared()
    _test_covered_requires_a_real_detail_only_price_change()
    _test_unpriced_list_cell_is_not_mislabeled_detail_only()
    _test_unrelated_leave_is_not_a_break_of_selected_odds()
    _test_preclose_sequence_loss_cannot_prove_no_subscription()
    _test_same_timestamp_uo_order_follows_source_sequence()
    _test_future_socket_cannot_change_finished_prediction()
    _test_missing_client_instance_cannot_cover_a_change()
    _test_incomplete_provenance_cannot_authorize_sport_uo()
    _test_list_identity_requires_complete_source_and_binding()
    _test_result_mode_and_source_schema_is_prematch()
    print("Tipsport PRE-MATCH \u0161portov\u00e1 karta: testy pre\u0161li")


if __name__ == "__main__":
    run()
