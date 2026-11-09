"""LIVE experiment hlavného prehľadu: UO predikcia z jednej natívnej prehľadovej karty.

Offline, deterministické testy čistého enginu (bez siete): natívne LM telá detailu,
postupnosť ``value`` + patchov v jednej odpovedi, presné viazanie zdroja a socketov,
indexové LE/LMEG patche prehľadu a štyri výsledky (COVERED/MISSED/AMBIGUOUS/NO_SUBSCRIPTION).
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / "fixtures"
MATCH_ID = 8736661
EXPERIMENT_ID = "live-experiment-1"
INSTANCE = "live-test-worker"
OVERVIEW = {"tab_id": 10, "generation": 1, "path": "/live", "mode": "live"}
DETAIL = {"tab_id": 20, "generation": 1, "path": f"/live/zapas/mock/{MATCH_ID}", "mode": "live"}
CONTROL = {**DETAIL, "tab_id": 21}
OTHER = {**OVERVIEW, "tab_id": 30}

MAIN_ID = 2767577023            # víťaz zápasu; je v zozname prehľadu
COVERED_ID = 2768100001         # handicap; iba v detaile, zmenu vedie prehľadové UO
MISSED_ID = 2768000001          # rohy; iba v detaile, bez oprávneného UO
UNPRICED_LISTED_ID = 2768200001 # polčasy; indexový LMEG patch bez ceny, ale v zozname
MAIN_BASE = 1.05
MAIN_FINAL = 1.30
COVERED_BASE = 2.4
COVERED_FINAL = 2.65
MISSED_BASE = 1.8


def _fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _row(source, at, message_type, channel="measure", instance=INSTANCE, **fields):
    return {"received_at": at, "channel": channel, "client": {"instance": instance},
            "source": source, "message": {"type": message_type, "at": at, **fields}}


def _lm_body(version, patch=None, value=None):
    """Natívna LM obálka: plná hodnota a prípadné nadväzujúce patche v jednej odpovedi."""
    if value is None:
        value = _fixture("live_detail_patches.json")["matchPatches"]["patches"][0]["value"]
    entries = [{"version": version, "value": copy.deepcopy(value)}]
    if patch is not None:
        entries.append({"version": version + 1, "patch": patch})
    return {"matchPatches": {"patches": entries}}


def _detail_version():
    return _fixture("live_detail_patches.json")["matchPatches"]["patches"][0]["version"]


def _detail_cells():
    value = _fixture("live_detail_patches.json")["matchPatches"]["patches"][0]["value"]
    return value["eventTables"]



def _uo(source, at, entries, socket):
    namespace = f"MID{MATCH_ID}sk"
    return _row(source, at, "live_uo", experiment_id=EXPERIMENT_ID, match_id=MATCH_ID,
                namespace=namespace, socket=socket,
                frame=f"42/{namespace}," + json.dumps(["UO", entries]))


def _sequenced(rows):
    """Meracie riadky prehľadovej karty dostanú súvislú seq (vlastná fronta zdroja)."""
    rows = copy.deepcopy(list(rows))
    own = [row for row in rows
           if row["source"] == OVERVIEW and row["channel"] == "measure"]
    for seq, row in enumerate(sorted(own, key=lambda row: row["message"]["at"]), 1):
        row["message"]["seq"] = seq
    return rows


def _analyze(rows):
    from .match_experiment import analyze_record
    return analyze_record(rows)


def _live_result(rows, experiment_id=EXPERIMENT_ID):
    results = _analyze(rows)
    matching = [result for result in results if result["experiment_id"] == experiment_id]
    assert matching, "LIVE experiment sa nemá vôbec analyzovať (žiadny výsledok)"
    return matching[0]


def _result_with(rows, *extra):
    return _live_result(list(rows) + list(extra))


def _replace_message(rows, index, **fields):
    rows = list(rows)
    rows[index] = {**rows[index], "message": {**rows[index]["message"], **fields}}
    return rows


def _message_index(rows, message_type):
    return next(index for index, row in enumerate(rows)
                if row["message"].get("type") == message_type)


def _snapshot_index(rows, tab_id):
    return next(index for index, row in enumerate(rows)
                if row["message"].get("type") == "live_snapshot"
                and (row.get("source") or {}).get("tab_id") == tab_id)


def _without(rows, *kinds):
    return _sequenced([row for row in rows
                       if row["message"].get("type") not in kinds])



def _overview_bodies():
    """Nachystá natívne LE/LMEG obálky prehľadu pre presne viazaný zápas.

    Zápas sa do entít dostane iba indexovým ``LE`` patchom a bunka bez ceny iba
    indexovým ``LMEG`` patchom; obe verzie musia pri prehratí sedieť.
    """
    entities = _fixture("entities_snapshot.json")
    odds = _fixture("odds_snapshot.json")
    entities_value = entities["patches"][0]["value"]
    match_entry = next(item for item in entities_value["matches"] if item["id"] == MATCH_ID)
    entities_value["matches"] = [item for item in entities_value["matches"]
                                 if item["id"] != MATCH_ID]
    odds_value = odds["patches"][0]["value"]
    group_index = next(index for index, group in enumerate(odds_value["matchEventGroups"])
                       if group.get("matchId") == MATCH_ID)
    group = odds_value["matchEventGroups"][group_index]
    assert len(group["eventGroups"]) >= 2
    tables = _detail_cells()
    winner_event = tables[0]["boxes"][0]["cells"][0]["eventId"]
    corners_event = tables[1]["boxes"][0]["cells"][0]["eventId"]
    group["eventGroups"][0]["cells"].append(
        {"info": {"odd": MAIN_BASE, "label": "1", "oppId": MAIN_ID,
                  "eventId": winner_event, "bettingEnabled": True}})
    group["eventGroups"][0]["cells"].append(
        {"info": {"odd": 9.5, "label": "2", "oppId": 2767577024,
                  "eventId": winner_event, "bettingEnabled": True}})
    group["eventGroups"][1]["cells"].append(
        {"info": {"odd": 2.0, "label": "Viac ako 9.5", "oppId": 2768000002,
                  "eventId": corners_event, "bettingEnabled": True}})
    return entities, odds, group_index, match_entry



def _overview_rows(entities, odds, group_index, match_entry):
    entities_version = entities["patches"][0]["version"]
    odds_version = odds["patches"][0]["version"]
    halftime_event = _detail_cells()[3]["boxes"][0]["cells"][0]["eventId"]
    le_frame = "42/LEIsk," + json.dumps(["LE", {"version": entities_version + 1,
        "patch": [{"op": "add", "path": "/matches/-", "value": match_entry}]}])
    lmeg_frame = "42/LMEGIsk," + json.dumps(["LMEG", {"version": odds_version + 1,
        "patch": [{"op": "add",
                   "path": f"/matchEventGroups/{group_index}/eventGroups/1/cells/-",
                   "value": {"info": {"label": "1. set", "oppId": UNPRICED_LISTED_ID,
                                      "eventId": halftime_event,
                                      "bettingEnabled": False}}}]}])
    return [
        _row(OVERVIEW, 1.0, "rest", channel="live", endpoint="entities", status=200,
             request_path="/rest/offer/v1/live/in-play/entities", body=entities),
        _row(OVERVIEW, 1.1, "rest", channel="live", endpoint="odds", status=200,
             request_path="/rest/offer/v1/live/in-play/event-groups/odds", body=odds),
        _row(OVERVIEW, 1.2, "ws_event", channel="live", socket="overview-socket",
             frame=le_frame),
        _row(OVERVIEW, 1.3, "ws_event", channel="live", socket="overview-socket",
             frame=lmeg_frame),
    ]


def _capture_rows(*, target):
    """Odberové metadáta presnej prehľadovej karty; ``target=False`` bez MID/ODDS cieľa."""
    namespace = f"MID{MATCH_ID}sk" if target else f"MID{MATCH_ID + 1}sk"
    return [
        _row(OVERVIEW, 2.05, "measure_start"),
        _row(OVERVIEW, 2.1, "live_socket", socket="overview-socket", state="open"),
        _row(OVERVIEW, 2.2, "live_socket", socket="overview-socket", state="handshake",
             ping_interval=25, ping_timeout=20),
        _row(OVERVIEW, 2.3, "ns_seen", socket="overview-socket", namespace=namespace,
             direction="received", kind="connect"),
        _row(OVERVIEW, 2.4, "ns_join", socket="overview-socket", namespace=namespace,
             event="JOIN_ROOM", room="ODDS"),
        _row(OVERVIEW, 2.5, "ns_seen", socket="overview-socket",
             namespace=f"MID{MATCH_ID + 9}sk", direction="received", kind="connect"),
        _row(OVERVIEW, 2.6, "ns_join", socket="overview-socket",
             namespace=f"MID{MATCH_ID + 9}sk", event="JOIN_ROOM", room="ODDS"),
        _row(OVERVIEW, 14, "live_socket", socket="overview-socket", state="ping"),
        _row(OVERVIEW, 19, "live_socket", socket="overview-socket", state="ping"),
    ]



def _scenario(outcome="covered"):
    """Deterministické riadky LIVE experimentu: (rows, (main, covered, missed), telo LM).

    ``covered`` zmenu detail-only vedie UO presnej prehľadovej karty, ``missed`` ju vedie iba
    detailový rámec, ``quiet`` nemení ceny a ``nosub`` má úplný zber bez MID/ODDS odberu.
    """
    assert outcome in ("covered", "missed", "quiet", "nosub"), outcome
    changing = outcome in ("covered", "missed")
    version = _detail_version()
    initial_body = _lm_body(version, [
        {"op": "replace", "path": "/eventTables/0/boxes/0/cells/0/odd", "value": MAIN_BASE}])
    final_patch = [{"op": "replace", "path": "/eventTables/0/boxes/0/cells/0/odd",
                    "value": MAIN_FINAL if changing else MAIN_BASE}]
    if changing:
        final_patch.append({"op": "replace",
                            "path": "/eventTables/2/boxes/0/cells/0/odd",
                            "value": COVERED_FINAL})
    final_body = _lm_body(version + 100, final_patch)
    entities, odds, group_index, match_entry = _overview_bodies()
    rows = _overview_rows(entities, odds, group_index, match_entry)
    rows.append(_row(OVERVIEW, 2, "live_start", experiment_id=EXPERIMENT_ID,
                     match_id=MATCH_ID, overview_tab_id=10, overview_path=OVERVIEW["path"],
                     overview_generation=1, detail_tab_id=20,
                     overview_capture_from_navigation=True))
    rows += _capture_rows(target=outcome != "nosub")
    rows += [
        _row(DETAIL, 11, "live_snapshot", experiment_id=EXPERIMENT_ID, match_id=MATCH_ID,
             status=200, request_path=f"/rest/offer/v3/live/matches/{MATCH_ID}/patches",
             started_at=10.5, body=initial_body),
        _row(DETAIL, 12, "detached", channel="live", reason="karta zatvorená"),
        _row(OVERVIEW, 12, "live_detail_closed", experiment_id=EXPERIMENT_ID,
             match_id=MATCH_ID, detail_tab_id=20),
    ]
    if outcome == "covered":
        rows.append(_uo(OVERVIEW, 13,
                        [{"oppId": MAIN_ID, "odd": MAIN_FINAL},
                         {"oppId": COVERED_ID, "odd": COVERED_FINAL}], "overview-socket"))
    elif outcome == "missed":
        rows.append(_uo(DETAIL, 14,
                        [{"oppId": MAIN_ID, "odd": MAIN_FINAL},
                         {"oppId": COVERED_ID, "odd": COVERED_FINAL}], "detail-socket"))
    rows += [
        _row(OVERVIEW, 20, "live_window_end", experiment_id=EXPERIMENT_ID,
             match_id=MATCH_ID, measure_dropped=0),
        _row(OVERVIEW, 21, "live_detail_open", experiment_id=EXPERIMENT_ID,
             match_id=MATCH_ID, detail_tab_id=21),
    ]
    if changing:
        rows.append(_uo(OVERVIEW, 21.5,
                        [{"oppId": MAIN_ID, "odd": MAIN_FINAL},
                         {"oppId": COVERED_ID, "odd": COVERED_FINAL}], "overview-socket"))
    rows.append(_row(CONTROL, 22, "live_snapshot", experiment_id=EXPERIMENT_ID,
                     match_id=MATCH_ID, status=200,
                     request_path=f"/rest/offer/v3/live/matches/{MATCH_ID}/patches",
                     started_at=21.2, body=final_body))
    rows = sorted(rows, key=lambda row: row["message"]["at"])
    return _sequenced(rows), (MAIN_ID, COVERED_ID, MISSED_ID), initial_body



def _test_covered_detail_only_move_is_covered():
    rows, (main_id, covered_id, missed_id), body = _scenario("covered")
    result = _live_result(rows)
    assert result["mode"] == "live" and "sport_source" not in result
    assert result["overview_source"] == {"tab_id": 10, "path": "/live", "generation": 1}
    assert result["outcome"] == "COVERED", result
    assert result["baseline"]["tab_id"] == 20 and result["final"]["tab_id"] == 21
    assert result["baseline"]["body"] == body
    assert result["interval"] == {"closed_at": 12, "end_at": 20, "seconds": 8.0,
                                  "ended_explicitly": True, "control_gap_seconds": 1.2}
    summary = result["summary"]
    assert summary["changed_opps"] == 2 and summary["covered_changes"] == 2
    assert summary["uncovered_changes"] == 0 and summary["all_prices_match"] is True
    assert summary["all_states_match"] is True and summary["availability_changed_opps"] == 0
    assert summary["detail_only_opps"] == 5 and summary["detail_only_changed"] == 1
    assert summary["detail_only_covered"] == 1 and summary["detail_only_price_changed"] == 1
    assert summary["detail_only_missed"] == 0 and summary["sport_uo_messages"] == 1
    assert summary["sport_uo_entries"] == 2
    assert summary["ignored_detail_uo_messages"] == 0
    assert summary["ignored_other_uo_messages"] == 0
    assert summary["ignored_outside_window_uo_messages"] == 1
    assert summary["observed_lm_messages"] == 0
    quotes = {quote["opp_id"]: quote for quote in result["opportunities"]}
    assert quotes[main_id]["detail_only"] is False
    assert quotes[main_id]["covered_by_sport"] is True and quotes[main_id]["outcome"] == "COVERED"
    assert quotes[covered_id]["detail_only"] is True
    assert quotes[covered_id]["initial_odd"] == COVERED_BASE
    assert quotes[covered_id]["final_odd"] == COVERED_FINAL
    assert quotes[covered_id]["covered_by_sport"] is True
    assert quotes[missed_id]["detail_only"] is True and quotes[missed_id]["changed"] is False
    assert quotes[UNPRICED_LISTED_ID]["detail_only"] is False
    assert sum(market["covered"] for market in result["markets"]) == 2
    assert sum(market["uncovered"] for market in result["markets"]) == 0
    assert result["continuity"]["proven"] is False
    assert result["continuity"]["status"] == "NO_OBSERVED_BREAK"
    assert result["continuity"]["missing_evidence"] == []
    subscription = result["subscription"]
    assert subscription["status"] == "OBSERVED_UPDATES"
    assert subscription["capture_complete"] is True
    assert subscription["namespace_connected"] is True
    assert subscription["join_room_odds_requested"] is True
    entry = next(source for source in result["sources"]
                 if source["socket_id"] == "overview-socket"
                 and source["namespace"] == f"MID{MATCH_ID}sk")
    assert entry["role"] == "sport" and entry["sport_only_messages"] == 1
    assert entry["entries"] == 2


def _test_missed_detail_only_change_is_decisive():
    rows, (_, covered_id, _), _ = _scenario("missed")
    result = _live_result(rows)
    summary = result["summary"]
    assert result["outcome"] == "MISSED", result
    assert summary["changed_opps"] == 2 and summary["covered_changes"] == 0
    assert summary["uncovered_changes"] == 2 and summary["mismatched_opps"] == 2
    assert summary["detail_only_covered"] == 0 and summary["detail_only_price_changed"] == 1
    assert summary["sport_uo_messages"] == 0 and summary["sport_uo_entries"] == 0
    assert summary["ignored_detail_uo_messages"] == 1
    assert summary["ignored_outside_window_uo_messages"] == 1
    quotes = {quote["opp_id"]: quote for quote in result["opportunities"]}
    assert quotes[covered_id]["detail_only"] is True
    assert quotes[covered_id]["changed"] is True and quotes[covered_id]["matched"] is False
    assert quotes[covered_id]["predicted_odd"] == COVERED_BASE
    assert "TARGET_UO_NOT_OBSERVED" in result["continuity"]["missing_evidence"]
    assert result["continuity"]["proven"] is False


def _test_quiet_live_market_is_ambiguous():
    rows, _, _ = _scenario("quiet")
    result = _live_result(rows)
    summary = result["summary"]
    assert result["outcome"] == "AMBIGUOUS_NO_CHANGES", result
    assert summary["changed_opps"] == 0 and summary["covered_changes"] == 0
    assert summary["detail_only_price_changed"] == 0
    assert summary["all_prices_match"] is True and summary["all_states_match"] is True
    assert summary["sport_uo_messages"] == 0
    assert result["subscription"]["status"] == "REQUESTED"
    assert result["subscription"]["capture_complete"] is True
    assert result["continuity"]["status"] == "NO_OBSERVED_BREAK"
    assert result["continuity"]["proven"] is False
    assert "TARGET_UO_NOT_OBSERVED" in result["continuity"]["missing_evidence"]
    assert "DETAIL_ONLY_PRICE_CHANGE_NOT_OBSERVED" in result["continuity"]["missing_evidence"]


def _test_capture_without_subscription_is_no_subscription():
    rows, _, _ = _scenario("nosub")
    result = _live_result(rows)
    assert result["outcome"] == "NO_SUBSCRIPTION", result
    subscription = result["subscription"]
    assert subscription["status"] == "NO_SUBSCRIPTION"
    assert subscription["namespace"] == f"MID{MATCH_ID}sk"
    assert subscription["namespace_connected"] is False
    assert subscription["join_room_odds_requested"] is False
    assert subscription["capture_complete"] is True
    assert subscription["observed_uo_messages"] == 0
    assert result["summary"]["changed_opps"] == 0
    assert result["summary"]["detail_only_price_changed"] == 0
    assert "MID_CONNECT_NOT_OBSERVED" in result["continuity"]["missing_evidence"]
    assert "ODDS_JOIN_NOT_OBSERVED" in result["continuity"]["missing_evidence"]


def _test_every_cell_has_a_prediction_in_quiet():
    rows, _, _ = _scenario("quiet")
    result = _live_result(rows)
    expected = {MAIN_ID: MAIN_BASE, COVERED_ID: COVERED_BASE, MISSED_ID: MISSED_BASE,
                2767577024: 9.5, 2768000002: 2.0, 2768100002: 1.5,
                UNPRICED_LISTED_ID: 1.9, 2768200002: 1.9, 2768200003: 1.0}
    assert {quote["opp_id"]: quote["predicted_odd"]
            for quote in result["opportunities"]} == expected
    assert result["summary"]["all_prices_match"] is True


def _test_lm_envelope_value_and_ordered_patches_decode():
    rows, (main_id, covered_id, missed_id), body = _scenario("covered")
    assert body["matchPatches"]["patches"][0]["value"]["eventTables"][0]["boxes"][0]["cells"][0]["odd"] == 1.04
    result = _live_result(rows)
    quotes = {quote["opp_id"]: quote for quote in result["opportunities"]}
    assert quotes[main_id]["initial_odd"] == MAIN_BASE
    assert quotes[main_id]["final_odd"] == MAIN_FINAL
    assert quotes[covered_id]["initial_odd"] == COVERED_BASE
    assert quotes[covered_id]["final_odd"] == COVERED_FINAL
    assert quotes[missed_id]["initial_odd"] == MISSED_BASE
    counts = (result["baseline"]["table_count"], result["baseline"]["box_count"],
              result["baseline"]["cell_count"], result["baseline"]["priced_count"])
    assert counts == (4, 5, 9, 9), counts
    assert result["final"]["body"] == rows[_snapshot_index(rows, CONTROL["tab_id"])]["message"]["body"]


def _test_invalid_lm_snapshots_are_rejected():
    base_rows, _, _ = _scenario("covered")
    index = _snapshot_index(base_rows, DETAIL["tab_id"])
    value = _fixture("live_detail_patches.json")["matchPatches"]["patches"][0]["value"]
    wrong = copy.deepcopy(value)
    wrong["id"] = MATCH_ID + 1
    without_tables = copy.deepcopy(value)
    without_tables.pop("eventTables")
    broken_patch = [{"op": "replace", "path": "/eventTables/99/name", "value": "x"}]
    variants = [
        {"body": "poskodene"},
        {"body": {}},
        {"body": {"matchPatches": {}}},
        {"body": {"matchPatches": {"patches": []}}},
        {"body": {"matchPatches": {"patches": [{"version": 9, "patch": []}]}}},
        {"body": {"matchPatches": {"patches": [{"version": 9, "value": []}]}}},
        {"body": {"matchPatches": {"patches": [{"version": 9, "value": without_tables}]}}},
        {"body": {"matchPatches": {"patches": [{"version": 9, "value": wrong}]}}},
        {"body": {"matchPatches": {"patches": [{"version": 9, "value": value},
                                                 {"version": 10, "patch": broken_patch}]}}},
        {"status": 404},
        {"request_path": f"/rest/offer/v3/live/matches/{MATCH_ID + 1}/patches"},
        {"error": "getResponseBody zlyhalo"},
    ]
    for variant in variants:
        result = _live_result(_replace_message(base_rows, index, **variant))
        assert result["baseline"] is None, variant
        assert result["outcome"] == "INVALID_EVIDENCE", variant
        assert result["continuity"]["proven"] is False


def _test_baseline_close_and_request_identity_fences():
    base_rows, _, _ = _scenario("covered")
    index = _snapshot_index(base_rows, DETAIL["tab_id"])
    for variant in ({"at": 12.5}, {"started_at": 12.5}):
        result = _live_result(_replace_message(base_rows, index, **variant))
        assert result["baseline"] is None, variant
        assert result["outcome"] == "INVALID_EVIDENCE", variant
    other_tab = list(base_rows)
    other_tab[index] = {**other_tab[index], "source": CONTROL}
    result = _live_result(other_tab)
    assert result["baseline"] is None and result["outcome"] == "INVALID_EVIDENCE"


def _test_control_identity_and_first_control_wins():
    base_rows, _, body = _scenario("covered")
    index = _snapshot_index(base_rows, CONTROL["tab_id"])
    wrong = copy.deepcopy(body)
    wrong["matchPatches"]["patches"][0]["value"]["id"] = MATCH_ID + 1
    wrong_result = _live_result(_replace_message(base_rows, index, body=wrong))
    assert wrong_result["final"] is None
    assert wrong_result["outcome"] == "WAITING_FINAL"
    early = _live_result(_replace_message(base_rows, index, started_at=19.5, at=19.8))
    assert early["final"] is None and early["outcome"] == "WAITING_FINAL"
    reopened = list(base_rows)
    reopened[index] = {**reopened[index], "source": DETAIL}
    same_detail = _live_result(reopened)
    assert same_detail["final"] is None and same_detail["outcome"] == "WAITING_FINAL"
    assert any("kontroln" in limitation for limitation in same_detail["limitations"])
    later_body = _lm_body(_detail_version() + 200, [
        {"op": "replace", "path": "/eventTables/0/boxes/0/cells/0/odd", "value": 2.0}])
    later = _result_with(base_rows, _row(
        CONTROL, 25, "live_snapshot", experiment_id=EXPERIMENT_ID, match_id=MATCH_ID,
        status=200, request_path=f"/rest/offer/v3/live/matches/{MATCH_ID}/patches",
        started_at=24, body=later_body))
    assert later["final"]["at"] == 22
    assert later["summary"]["covered_changes"] == 2


def _test_missing_control_keeps_null_comparison():
    base_rows, _, _ = _scenario("covered")
    rows = [row for row in base_rows
            if not (row["message"].get("type") == "live_snapshot"
                    and row["source"]["tab_id"] == CONTROL["tab_id"])]
    result = _result_with(rows, _row(OVERVIEW, 14, "live_pause", experiment_id=EXPERIMENT_ID,
                                     match_id=MATCH_ID, reason="prerusene meranie"))
    assert result["outcome"] == "ABORTED" and result["final"] is None
    assert result["summary"]["final_opps"] is None
    assert result["summary"]["changed_opps"] is None
    assert result["summary"]["covered_changes"] is None
    assert result["summary"]["uncovered_changes"] is None
    assert result["summary"]["all_prices_match"] is None
    assert all(quote["changed"] is None and quote["matched"] is None
               for quote in result["opportunities"])
    assert result["markets"] == []


def _test_full_native_body_survives_and_input_is_not_mutated():
    from .match_experiment import MatchExperimentStore
    rows, _, body = _scenario("covered")
    index = _snapshot_index(rows, DETAIL["tab_id"])
    store = MatchExperimentStore()
    for row in rows:
        store.observe(row["source"], row["message"], channel=row["channel"],
                      received_at=row["received_at"], instance=row["client"]["instance"])
    result = store.result(EXPERIMENT_ID)
    assert result["baseline"]["body"] == body
    assert result["baseline"]["body"] is not rows[index]["message"]["body"]
    counts = (result["baseline"]["table_count"], result["baseline"]["box_count"],
              result["baseline"]["cell_count"], result["baseline"]["priced_count"])
    assert counts == (4, 5, 9, 9), counts
    rows[index]["message"]["body"] = {"matchPatches": {"patches": []}}
    again = store.result(EXPERIMENT_ID)
    assert again["baseline"]["body"] == body
    assert again["outcome"] == "COVERED"


def _test_overview_prefix_replay_marks_listed_identities():
    rows, (main_id, covered_id, missed_id), _ = _scenario("covered")
    result = _live_result(rows)
    quotes = {quote["opp_id"]: quote for quote in result["opportunities"]}
    assert quotes[main_id]["detail_only"] is False
    assert quotes[2767577024]["detail_only"] is False
    assert quotes[2768000002]["detail_only"] is False
    assert quotes[UNPRICED_LISTED_ID]["detail_only"] is False
    assert quotes[covered_id]["detail_only"] is True
    assert quotes[missed_id]["detail_only"] is True
    assert result["summary"]["detail_only_opps"] == 5


def _test_overview_lmeg_patch_adds_unpriced_listed_cell():
    rows, _, _ = _scenario("covered")
    without = [row for row in rows
               if not (row["message"].get("type") == "ws_event"
                       and "LMEG" in (row["message"].get("frame") or ""))]
    result = _live_result(without)
    quotes = {quote["opp_id"]: quote for quote in result["opportunities"]}
    assert quotes[UNPRICED_LISTED_ID]["detail_only"] is True
    assert result["summary"]["detail_only_opps"] == 6


def _test_overview_le_patch_is_required_for_membership():
    rows, _, _ = _scenario("covered")
    without = [row for row in rows
               if not (row["message"].get("type") == "ws_event"
                       and "42/LE" in (row["message"].get("frame") or ""))]
    result = _live_result(without)
    assert result["summary"]["detail_only_opps"] is None
    assert all(quote["detail_only"] is None for quote in result["opportunities"])
    assert result["outcome"] == "AMBIGUOUS_NO_CHANGES"
    assert any("LE/LMEG" in limitation for limitation in result["limitations"])


def _test_overview_stream_gap_makes_listing_unknown():
    rows, _, _ = _scenario("covered")
    index = next(index for index, row in enumerate(rows)
                 if row["message"].get("type") == "ws_event"
                 and "LMEG" in (row["message"].get("frame") or ""))
    odds_version = _fixture("odds_snapshot.json")["patches"][0]["version"]
    gap_frame = "42/LMEGIsk," + json.dumps(["LMEG", {"version": odds_version + 5, "patch": []}])
    result = _live_result(_replace_message(rows, index, frame=gap_frame))
    assert result["summary"]["detail_only_opps"] is None
    assert all(quote["detail_only"] is None for quote in result["opportunities"])


def _test_later_and_foreign_overview_data_cannot_change_listing():
    rows, (_, covered_id, _), _ = _scenario("covered")
    base = _live_result(rows)
    entities_version = _fixture("entities_snapshot.json")["patches"][0]["version"]
    odds_version = _fixture("odds_snapshot.json")["patches"][0]["version"]
    _, odds, group_index, _ = _overview_bodies()
    odds["patches"][0]["value"]["matchEventGroups"][group_index]["eventGroups"][1]["cells"].append(
        {"info": {"oppId": covered_id, "bettingEnabled": True}})
    extra = [
        _row(OVERVIEW, 12.5, "ws_event", channel="live", socket="overview-socket",
             frame="42/LEIsk," + json.dumps(["LE", {"version": entities_version + 2,
                 "patch": [{"op": "replace", "path": "/matches/0/nameFull", "value": "neskoro"}]}])),
        _row(OVERVIEW, 12.6, "ws_event", channel="live", socket="overview-socket",
             frame="42/LMEGIsk," + json.dumps(["LMEG", {"version": odds_version + 2,
                 "patch": [{"op": "add",
                             "path": f"/matchEventGroups/{group_index}/eventGroups/0/cells/-",
                             "value": {"info": {"oppId": covered_id, "bettingEnabled": True}}}]}])),
        _row(OTHER, 1.4, "rest", channel="live", endpoint="odds", status=200,
             request_path="/rest/offer/v1/live/in-play/event-groups/odds", body=odds),
        _row(OTHER, 1.5, "ws_event", channel="live", socket="other-socket",
             frame="42/LEIsk," + json.dumps(["LE", {"version": entities_version + 2, "patch": []}])),
    ]
    result = _result_with(rows, *extra)
    assert result["summary"] == base["summary"]
    assert result["outcome"] == "COVERED"
    quotes = {quote["opp_id"]: quote for quote in result["opportunities"]}
    assert quotes[covered_id]["detail_only"] is True


def _test_overview_listing_never_crosses_instance_or_generation():
    rows, _, _ = _scenario("covered")
    for change in ("instance", "generation"):
        damaged = copy.deepcopy(rows)
        for row in damaged:
            if (row["message"].get("type") in ("rest", "ws_event")
                    and row["source"]["tab_id"] == OVERVIEW["tab_id"]):
                if change == "instance":
                    row["client"] = {"instance": "foreign-worker"}
                else:
                    row["source"]["generation"] = 2
        result = _live_result(damaged)
        assert result["summary"]["detail_only_opps"] is None, change


def _test_missing_overview_makes_detail_only_unknown():
    rows, _, _ = _scenario("covered")
    without = [row for row in rows
               if not (row["message"].get("type") in ("rest", "ws_event")
                       and row["source"]["tab_id"] == OVERVIEW["tab_id"])]
    result = _live_result(without)
    summary = result["summary"]
    assert summary["detail_only_opps"] is None and summary["detail_only_changed"] is None
    assert summary["detail_only_covered"] is None
    assert all(quote["detail_only"] is None for quote in result["opportunities"])
    assert result["outcome"] == "AMBIGUOUS_NO_CHANGES"


def _test_bound_overview_uo_only_covers():
    rows, (_, covered_id, _), _ = _scenario("covered")
    result = _live_result(rows)
    assert result["summary"]["sport_uo_messages"] == 1
    assert result["summary"]["sport_uo_entries"] == 2
    detail_uo = _uo(DETAIL, 13.5, [{"oppId": covered_id, "odd": COVERED_FINAL}],
                    "detail-socket")
    with_detail = _result_with(rows, detail_uo)
    assert with_detail["summary"]["sport_uo_messages"] == 1
    assert with_detail["summary"]["ignored_detail_uo_messages"] == 1
    assert with_detail["outcome"] == "COVERED"


def _test_uo_without_prior_socket_metadata_is_not_eligible():
    rows, (_, covered_id, _), _ = _scenario("covered")
    stripped = _without(rows, "live_socket", "ns_seen", "ns_join")
    result = _live_result(stripped)
    assert result["summary"]["sport_uo_messages"] == 0
    assert result["outcome"] == "MISSED"
    assert "UO_SOURCE_NOT_VERIFIED" in result["continuity"]["missing_evidence"]
    quote = next(quote for quote in result["opportunities"] if quote["opp_id"] == covered_id)
    assert quote["predicted_odd"] == COVERED_BASE


def _test_future_socket_metadata_cannot_authorize_uo():
    rows, (_, covered_id, _), _ = _scenario("covered")
    for index, row in enumerate(rows):
        if row["message"].get("type") in ("live_socket", "ns_seen", "ns_join"):
            row["message"]["at"] = 13.5 + 0.01 * index
    result = _live_result(_sequenced(rows))
    assert result["summary"]["sport_uo_messages"] == 0
    assert "UO_SOURCE_NOT_VERIFIED" in result["continuity"]["missing_evidence"]
    quote = next(quote for quote in result["opportunities"] if quote["opp_id"] == covered_id)
    assert quote["predicted_odd"] == COVERED_BASE


def _test_uo_requires_literal_mid_namespace_and_frame():
    rows, (_, covered_id, _), _ = _scenario("covered")
    index = next(index for index, row in enumerate(rows)
                 if row["message"].get("type") == "live_uo"
                 and row["message"]["at"] == 13)
    entries = [{"oppId": covered_id, "odd": COVERED_FINAL}]
    foreign = f"MID{MATCH_ID + 1}sk"
    variants = [
        {"namespace": foreign, "frame": f"42/{foreign}," + json.dumps(["UO", entries])},
        {"frame": f"42/MID{MATCH_ID}cz," + json.dumps(["UO", entries])},
        {"match_id": MATCH_ID + 1},
    ]
    for variant in variants:
        result = _live_result(_replace_message(rows, index, **variant))
        assert result["summary"]["sport_uo_messages"] == 0, variant
        assert result["outcome"] == "MISSED", variant
        quote = next(quote for quote in result["opportunities"] if quote["opp_id"] == covered_id)
        assert quote["predicted_odd"] == COVERED_BASE, variant


def _test_other_tab_uo_cannot_cover():
    rows, (main_id, covered_id, _), _ = _scenario("missed")
    foreign = _uo(OTHER, 13.5, [{"oppId": main_id, "odd": MAIN_FINAL},
                                {"oppId": covered_id, "odd": COVERED_FINAL}],
                  "other-socket")
    result = _result_with(rows, foreign)
    assert result["outcome"] == "MISSED"
    assert result["summary"]["sport_uo_messages"] == 0
    assert result["summary"]["ignored_other_uo_messages"] == 1
    quote = next(quote for quote in result["opportunities"] if quote["opp_id"] == covered_id)
    assert quote["predicted_odd"] == COVERED_BASE


def _test_foreign_instance_uo_is_invalid_evidence():
    rows, _, _ = _scenario("covered")
    index = next(index for index, row in enumerate(rows)
                 if row["message"].get("type") == "live_uo")
    rows[index]["client"] = {"instance": "foreign-worker"}
    result = _live_result(rows)
    assert result["outcome"] == "INVALID_EVIDENCE"
    assert result["instance"] == INSTANCE
    assert any("inštancia" in reason for reason in result["continuity"]["reasons"])


def _test_ns_seen_metadata_alone_authenticates_socket():
    rows, _, _ = _scenario("covered")
    stripped = _without(rows, "live_socket")
    result = _live_result(stripped)
    assert result["summary"]["sport_uo_messages"] == 1
    assert result["outcome"] == "COVERED"
    assert result["subscription"]["capture_complete"] is False
    assert "SOCKET_OPEN_NOT_OBSERVED" in result["continuity"]["missing_evidence"]
    assert "SOCKET_HANDSHAKE_NOT_OBSERVED" in result["continuity"]["missing_evidence"]


def _test_warmup_uo_sets_interval_start_only():
    rows, (main_id, _, _), _ = _scenario("quiet")
    final = _lm_body(_detail_version() + 100, [
        {"op": "replace", "path": "/eventTables/0/boxes/0/cells/0/odd", "value": 1.15}])
    rows = _replace_message(rows, _snapshot_index(rows, CONTROL["tab_id"]), body=final)
    warmup = _uo(OVERVIEW, 11.5, [{"oppId": main_id, "odd": 1.15}], "overview-socket")
    result = _result_with(rows, warmup)
    summary = result["summary"]
    assert summary["warmup_uo_messages"] == 1 and summary["warmup_uo_entries"] == 1
    assert summary["sport_uo_messages"] == 0
    assert summary["changed_opps"] == 0 and summary["uncovered_changes"] == 0
    quote = next(quote for quote in result["opportunities"] if quote["opp_id"] == main_id)
    assert quote["initial_odd"] == MAIN_BASE and quote["interval_initial_odd"] == 1.15
    assert quote["changed"] is False and quote["changed_since_baseline"] is True
    assert quote["matched"] is True
    assert result["outcome"] == "AMBIGUOUS_NO_CHANGES"


def _test_record_order_does_not_change_result():
    rows, _, _ = _scenario("covered")
    forward = _live_result(rows)
    backward = _live_result(list(reversed(rows)))
    assert forward["outcome"] == backward["outcome"] == "COVERED"
    assert forward["summary"] == backward["summary"]
    assert forward["baseline"]["at"] == backward["baseline"]["at"] == 11
    assert forward["final"]["at"] == backward["final"]["at"] == 22
    assert forward["continuity"] == backward["continuity"]


def _test_measure_sequence_gap_and_heartbeat_breaks_invalidate():
    rows, _, _ = _scenario("covered")
    gapped = [row for row in rows
              if not (row["message"].get("type") == "live_socket"
                      and row["message"].get("state") == "ping")]
    result = _live_result(gapped)
    assert result["continuity"]["status"] == "OBSERVED_BREAK"
    assert result["outcome"] == "INVALID_EVIDENCE"
    assert any("medzera" in reason for reason in result["continuity"]["reasons"])
    detached = _result_with(rows, _row(OVERVIEW, 15, "heartbeat", channel="live",
                                       attached=False))
    assert detached["continuity"]["status"] == "OBSERVED_BREAK"
    assert detached["outcome"] == "INVALID_EVIDENCE"
    inactive = _result_with(rows, _row(OVERVIEW, 15, "heartbeat", channel="live",
                                       attached=True, measure={"active": False}))
    assert inactive["continuity"]["status"] == "OBSERVED_BREAK"
    generation = _result_with(rows, _row({**OVERVIEW, "generation": 2}, 15, "heartbeat",
                                         channel="live", attached=True))
    assert generation["outcome"] == "INVALID_EVIDENCE"
    restart = _result_with(rows, _row(OVERVIEW, 15, "heartbeat", channel="live",
                                      attached=True, instance="other-worker"))
    assert restart["outcome"] == "INVALID_EVIDENCE"
    assert any("inštancia" in reason for reason in restart["continuity"]["reasons"])


def _test_socket_loss_http_refusal_and_pause():
    rows, _, _ = _scenario("covered")
    lost = _result_with(rows, _row(OVERVIEW, 15, "live_socket", socket="overview-socket",
                                   state="closed"))
    assert lost["continuity"]["status"] == "OBSERVED_BREAK"
    assert lost["outcome"] == "INVALID_EVIDENCE"
    assert any("WebSocket" in reason for reason in lost["continuity"]["reasons"])
    refused = _result_with(rows, _row(OVERVIEW, 14, "rest_status", request_path="/live",
                                      status=403))
    assert refused["continuity"]["status"] == "OBSERVED_BREAK"
    assert refused["outcome"] == "INVALID_EVIDENCE"
    assert any("403" in reason for reason in refused["continuity"]["reasons"])
    paused = _result_with(rows, _row(OVERVIEW, 14, "live_pause", experiment_id=EXPERIMENT_ID,
                                     match_id=MATCH_ID, reason="odmietnute pripojenie"))
    assert paused["outcome"] == "ABORTED"
    late = _result_with(rows, _row(OVERVIEW, 21, "live_pause", experiment_id=EXPERIMENT_ID,
                                   match_id=MATCH_ID, reason="neskoro"))
    assert late["outcome"] == "COVERED"


def _test_availability_change_needs_matching_uo_flag():
    rows, (_, covered_id, _), _ = _scenario("quiet")
    blocked = _lm_body(_detail_version() + 100, [
        {"op": "replace", "path": "/eventTables/0/boxes/0/cells/0/odd", "value": MAIN_BASE},
        {"op": "replace", "path": "/eventTables/2/boxes/0/cells/0/active", "value": False}])
    rows = _replace_message(rows, _snapshot_index(rows, CONTROL["tab_id"]), body=blocked)
    none = _live_result(rows)
    assert none["outcome"] == "MISSED"
    quote = next(quote for quote in none["opportunities"] if quote["opp_id"] == covered_id)
    assert quote["availability_changed"] is True and quote["price_changed"] is False
    assert quote["initial_betting_enabled"] is True
    assert quote["final_betting_enabled"] is False
    covered = _result_with(rows, _uo(OVERVIEW, 13, [{"oppId": covered_id, "active": False}],
                                     "overview-socket"))
    summary = covered["summary"]
    assert summary["availability_changed_opps"] == 1
    assert summary["detail_only_changed"] == 1
    assert summary["detail_only_price_changed"] == 0
    quote = next(quote for quote in covered["opportunities"] if quote["opp_id"] == covered_id)
    assert quote["covered_by_sport"] is True
    assert covered["outcome"] == "AMBIGUOUS_NO_CHANGES"


def _test_added_and_removed_cells_are_uncovered():
    rows, (_, covered_id, _), _ = _scenario("quiet")
    value = _fixture("live_detail_patches.json")["matchPatches"]["patches"][0]["value"]
    tables = value["eventTables"]
    tables[2]["boxes"][0]["cells"].pop(0)
    new_id = 900000001
    tables[0]["boxes"][0]["cells"].append(
        {"id": new_id, "eventId": tables[0]["boxes"][0]["cells"][0]["eventId"],
         "odd": 3.33, "active": True, "name": "nova cena"})
    final = _lm_body(_detail_version() + 100, [
        {"op": "replace", "path": "/eventTables/0/boxes/0/cells/0/odd", "value": MAIN_BASE}],
        value=value)
    rows = _replace_message(rows, _snapshot_index(rows, CONTROL["tab_id"]), body=final)
    result = _live_result(rows)
    summary = result["summary"]
    assert summary["baseline_opps"] == 9 and summary["final_opps"] == 9
    assert summary["changed_opps"] == 2 and summary["uncovered_changes"] == 2
    assert summary["covered_changes"] == 0 and result["outcome"] == "MISSED"
    quotes = {quote["opp_id"]: quote for quote in result["opportunities"]}
    assert quotes[covered_id]["final_odd"] is None and quotes[covered_id]["changed"] is True
    assert quotes[new_id]["initial_odd"] is None and quotes[new_id]["changed"] is True
    assert quotes[new_id]["matched"] is False and quotes[new_id]["covered_by_sport"] is False


def _test_null_odd_cell_is_compared():
    rows, (_, covered_id, _), _ = _scenario("quiet")
    baseline_value = _fixture("live_detail_patches.json")["matchPatches"]["patches"][0]["value"]
    baseline_value["eventTables"][2]["boxes"][0]["cells"][0].update(odd=None, active=False)
    baseline = _lm_body(_detail_version(), [
        {"op": "replace", "path": "/eventTables/0/boxes/0/cells/0/odd", "value": MAIN_BASE}],
        value=baseline_value)
    final = _lm_body(_detail_version() + 100, [
        {"op": "replace", "path": "/eventTables/0/boxes/0/cells/0/odd", "value": MAIN_BASE}])
    rows = _replace_message(rows, _snapshot_index(rows, DETAIL["tab_id"]), body=baseline)
    rows = _replace_message(rows, _snapshot_index(rows, CONTROL["tab_id"]), body=final)
    result = _live_result(rows)
    quote = next(quote for quote in result["opportunities"] if quote["opp_id"] == covered_id)
    assert quote["initial_present"] is True and quote["final_present"] is True
    assert quote["initial_odd"] is None and quote["final_odd"] == COVERED_BASE
    assert quote["initial_betting_enabled"] is False
    assert quote["final_betting_enabled"] is True
    assert quote["availability_changed"] is True and quote["matched"] is False
    assert result["summary"]["baseline_opps"] == 9
    assert result["summary"]["changed_opps"] == 1
    assert result["outcome"] == "MISSED"


def _test_covered_requires_a_detail_only_move():
    rows, (main_id, _, _), _ = _scenario("quiet")
    final = _lm_body(_detail_version() + 100, [
        {"op": "replace", "path": "/eventTables/0/boxes/0/cells/0/odd", "value": 1.35}])
    rows = _replace_message(rows, _snapshot_index(rows, CONTROL["tab_id"]), body=final)
    result = _result_with(rows, _uo(OVERVIEW, 13, [{"oppId": main_id, "odd": 1.35}],
                                    "overview-socket"))
    summary = result["summary"]
    assert summary["covered_changes"] == 1 and summary["uncovered_changes"] == 0
    assert summary["detail_only_price_changed"] == 0
    assert result["outcome"] == "AMBIGUOUS_NO_CHANGES", result


def _lm_frames(rows):
    common = _row(DETAIL, 13.5, "ws_test", match_id=MATCH_ID,
                  namespace=f"LMJPID{MATCH_ID}sk", event="LM", socket="detail-socket",
                  frame=f"42/LMJPID{MATCH_ID}sk," + json.dumps(["LM", {"version": 5,
                                                                       "patch": []}]))
    ws_uo = _row(DETAIL, 13.6, "ws_test", match_id=MATCH_ID, namespace=f"MID{MATCH_ID}sk",
                 event="UO", socket="detail-socket",
                 frame=f"42/MID{MATCH_ID}sk," + json.dumps(["UO", [{"oppId": MAIN_ID,
                                                                      "odd": 1.95}]]))
    other = _row(OVERVIEW, 13.7, "ws_test", match_id=MATCH_ID + 1,
                 namespace=f"LMJPID{MATCH_ID + 1}sk", event="LM", socket="detail-socket",
                 frame=f"42/LMJPID{MATCH_ID + 1}sk," + json.dumps(["LM", {"version": 9,
                                                                            "patch": []}]))
    return _sequenced(sorted(list(rows) + [common, ws_uo, other],
                             key=lambda row: row["message"]["at"]))


def _test_lm_frames_are_counted_but_never_predict():
    rows, (main_id, _, _), _ = _scenario("quiet")
    result = _live_result(_lm_frames(rows))
    assert result["outcome"] == "AMBIGUOUS_NO_CHANGES", result
    assert result["summary"]["observed_lm_messages"] == 1
    assert result["summary"]["sport_uo_messages"] == 0
    assert result["summary"]["all_prices_match"] is True
    quote = next(quote for quote in result["opportunities"] if quote["opp_id"] == main_id)
    assert quote["predicted_odd"] == MAIN_BASE


def _test_export_roundtrip_reproduces_result():
    from .match_experiment import MatchExperimentStore
    rows, _, body = _scenario("covered")
    rows = _lm_frames(rows)
    store = MatchExperimentStore()
    for row in rows:
        store.observe(row["source"], row["message"], channel=row["channel"],
                      received_at=row["received_at"], instance=row["client"]["instance"])
    result = store.result(EXPERIMENT_ID)
    assert result["outcome"] == "COVERED"
    assert result["summary"]["observed_lm_messages"] == 1
    exported = store.export_record(EXPERIMENT_ID)
    assert all(row.get("message", {}).get("type") != "_sequence" for row in exported)
    assert not any(row.get("message", {}).get("type") == "ws_test"
                   and row["message"].get("match_id") == MATCH_ID + 1 for row in exported)
    assert any(row.get("message", {}).get("type") == "live_uo" and row["message"]["at"] == 13
               for row in exported)
    assert any(row.get("message", {}).get("type") == "live_start" for row in exported)
    assert any(row.get("message", {}).get("type") == "live_socket"
               and row["message"].get("state") == "open" for row in exported)
    assert any(row.get("message", {}).get("type") == "ws_event" and row["message"]["at"] == 1.2
               for row in exported)
    assert any(row.get("message", {}).get("type") == "live_snapshot"
               and row["message"].get("body") == body for row in exported)
    assert any(row.get("message", {}).get("type") == "ws_test" and row["message"].get("event") == "LM"
               and row["message"]["match_id"] == MATCH_ID for row in exported)
    assert all(row["source"]["mode"] == "live" for row in exported)
    assert all(row["client"] == {"instance": INSTANCE} for row in exported)
    replay = _live_result(exported)
    assert replay["outcome"] == "COVERED"
    assert replay["summary"] == result["summary"]
    assert replay["subscription"] == result["subscription"]
    assert result["subscription"]["capture_complete"] is True
    lost_receipt = _live_result([row for row in exported if row["channel"] != "measure_receipt"])
    assert lost_receipt["subscription"]["capture_complete"] is False
    assert replay["baseline"]["body"] == body


def _test_post_close_overview_events_are_not_retained():
    from .match_experiment import MatchExperimentStore
    rows, _, _ = _scenario("quiet")
    odds_value = _fixture("odds_snapshot.json")["patches"][0]["value"]
    odds_version = _fixture("odds_snapshot.json")["patches"][0]["version"]
    group_index = next(index for index, group in enumerate(odds_value["matchEventGroups"])
                       if group.get("matchId") == MATCH_ID)
    late = [_row(OVERVIEW, 20.5 + index * 0.5, "ws_event", channel="live",
                 socket="overview-socket",
                 frame="42/LMEGIsk," + json.dumps(["LMEG", {
                     "version": odds_version + 2 + index,
                     "patch": [{"op": "replace",
                                 "path": f"/matchEventGroups/{group_index}/eventGroups/1/cells/0/info/odd",
                                 "value": 4.0}]}]))
            for index in range(30)]
    store = MatchExperimentStore()
    for row in rows + late:
        store.observe(row["source"], row["message"], channel=row["channel"],
                      received_at=row["received_at"], instance=row["client"]["instance"])
    result = store.result(EXPERIMENT_ID)
    assert result["outcome"] == "AMBIGUOUS_NO_CHANGES"
    exported = store.export_record(EXPERIMENT_ID)
    assert not [row for row in exported if row["message"].get("type") == "ws_event"
                and row["message"]["at"] > 20]
    assert [row for row in exported if row["message"].get("type") == "ws_event"
            and row["message"]["at"] < 11]
    assert _live_result(exported)["summary"] == result["summary"]


def _test_later_rest_cannot_replace_baseline_listing_history():
    rows, _, _ = _scenario("covered")
    expected = _live_result(rows)
    later = _row(OVERVIEW, 13, "rest", channel="live", endpoint="entities",
                 status=200, body=_fixture("entities_snapshot.json"))
    extended = rows + [later]
    close = next(row for row in rows if row["message"]["type"] == "live_detail_closed")
    delayed_close = [row for row in extended if row is not close] + [close]
    for delivered in (extended, list(reversed(extended)), delayed_close):
        result = _live_result(delivered)
        assert result["outcome"] == "COVERED", result
        assert result["summary"] == expected["summary"]


def _test_waiting_and_wrong_binding_are_structured():
    start = _row(OVERVIEW, 2, "live_start", experiment_id=EXPERIMENT_ID, match_id=MATCH_ID,
                 overview_tab_id=10, overview_path=OVERVIEW["path"], overview_generation=1,
                 detail_tab_id=20, overview_capture_from_navigation=True)
    waiting = _live_result(_sequenced([start]))
    assert waiting["outcome"] == "WAITING_BASELINE"
    assert waiting["mode"] == "live"
    assert waiting["overview_source"] == {"tab_id": 10, "path": "/live", "generation": 1}
    assert waiting["baseline"] is None and waiting["final"] is None
    assert waiting["summary"]["changed_opps"] is None
    assert waiting["summary"]["observed_lm_messages"] == 0
    assert waiting["continuity"]["proven"] is False
    rows, _, _ = _scenario("covered")
    index = _message_index(rows, "live_start")
    for field, value in (("overview_generation", None), ("overview_path", "/live/iny"),
                         ("detail_tab_id", None)):
        broken = _live_result(_replace_message(rows, index, **{field: value}))
        assert broken["outcome"] == "INVALID_EVIDENCE", field
        assert "OVERVIEW_BINDING_INCOMPLETE" in broken["continuity"]["missing_evidence"], field
    conflicting = _replace_message(rows, index, overview_generation=2)
    conflict = _result_with(rows, conflicting[index])
    assert conflict["outcome"] == "INVALID_EVIDENCE"
    assert any("protichodné" in limitation for limitation in conflict["limitations"])
    mode_row = _row(OVERVIEW, 3, "pm_start", experiment_id=EXPERIMENT_ID, match_id=MATCH_ID,
                    sport_tab_id=10, sport_path="/live", sport_generation=1, detail_tab_id=20)
    mixed = _result_with(rows, mode_row)
    assert mixed["outcome"] == "INVALID_EVIDENCE"
    assert mixed["mode"] == "live"
    prematch_source = list(rows)
    prematch_source[index] = {**prematch_source[index],
                              "source": {**OVERVIEW, "mode": "prematch"}}
    invalid = _live_result(prematch_source)
    assert invalid["outcome"] == "INVALID_EVIDENCE"
    assert "OVERVIEW_BINDING_INCOMPLETE" in invalid["continuity"]["missing_evidence"]
    anonymous = copy.deepcopy(list(rows))
    for row in anonymous:
        row["client"] = {}
    blank = _live_result(anonymous)
    assert blank["outcome"] == "INVALID_EVIDENCE"
    assert "CLIENT_INSTANCE_NOT_OBSERVED" in blank["continuity"]["missing_evidence"]
    assert "OVERVIEW_BINDING_INCOMPLETE" in blank["continuity"]["missing_evidence"]


def _test_native_insert_patch_is_reconstructed_once_per_read_and_export():
    from .match_experiment import MatchExperimentStore, analyze_record

    rows, _, _ = _scenario("quiet")
    for row in rows:
        if row["message"]["type"] != "live_snapshot":
            continue
        entries = row["message"]["body"]["matchPatches"]["patches"]
        cell = copy.deepcopy(entries[0]["value"]["eventTables"][0]["boxes"][0]["cells"][0])
        cell.update({"id": 987654321, "odd": 1.9, "active": True})
        entries.append({"version": entries[-1]["version"] + 1,
                        "patch": [{"op": "add", "path": "/eventTables/0/boxes/0/cells/-",
                                   "value": cell}]})
    store = MatchExperimentStore()
    for row in rows:
        store.observe(row["source"], row["message"], channel=row["channel"],
                      received_at=row["received_at"], instance=row["client"]["instance"])
    first = store.result(EXPERIMENT_ID)
    assert first["baseline"] is not None, first
    assert first["baseline"]["cell_count"] == 10, first["baseline"]
    assert first["summary"]["baseline_opps"] == 10
    assert first["summary"]["all_states_match"] is True
    assert store.result(EXPERIMENT_ID) == first
    replayed = analyze_record(store.export_record(EXPERIMENT_ID))[0]
    assert replayed["baseline"]["cell_count"] == 10
    assert replayed["summary"] == first["summary"]


def _test_pre_registration_live_socket_states_survive_cache():
    rows, _, _ = _scenario("nosub")
    for row in rows:
        message = row["message"]
        if message.get("type") == "live_start":
            message["at"] = 2.8
            row["received_at"] = message["at"]
    rows.append(_row(OVERVIEW, 2.7, "live_socket", socket="overview-socket", state="ping"))
    result = _live_result(_sequenced(sorted(rows, key=lambda row: row["message"]["at"])))
    assert result["outcome"] == "NO_SUBSCRIPTION", result["subscription"]
    assert result["subscription"]["capture_complete"] is True


def run():
    _test_covered_detail_only_move_is_covered()
    _test_missed_detail_only_change_is_decisive()
    _test_quiet_live_market_is_ambiguous()
    _test_capture_without_subscription_is_no_subscription()
    _test_pre_registration_live_socket_states_survive_cache()
    _test_every_cell_has_a_prediction_in_quiet()
    _test_lm_envelope_value_and_ordered_patches_decode()
    _test_native_insert_patch_is_reconstructed_once_per_read_and_export()
    _test_invalid_lm_snapshots_are_rejected()
    _test_baseline_close_and_request_identity_fences()
    _test_later_rest_cannot_replace_baseline_listing_history()
    _test_control_identity_and_first_control_wins()
    _test_missing_control_keeps_null_comparison()
    _test_full_native_body_survives_and_input_is_not_mutated()
    _test_overview_prefix_replay_marks_listed_identities()
    _test_overview_lmeg_patch_adds_unpriced_listed_cell()
    _test_overview_le_patch_is_required_for_membership()
    _test_overview_stream_gap_makes_listing_unknown()
    _test_later_and_foreign_overview_data_cannot_change_listing()
    _test_overview_listing_never_crosses_instance_or_generation()
    _test_missing_overview_makes_detail_only_unknown()
    _test_bound_overview_uo_only_covers()
    _test_uo_without_prior_socket_metadata_is_not_eligible()
    _test_future_socket_metadata_cannot_authorize_uo()
    _test_uo_requires_literal_mid_namespace_and_frame()
    _test_other_tab_uo_cannot_cover()
    _test_foreign_instance_uo_is_invalid_evidence()
    _test_ns_seen_metadata_alone_authenticates_socket()
    _test_warmup_uo_sets_interval_start_only()
    _test_record_order_does_not_change_result()
    _test_measure_sequence_gap_and_heartbeat_breaks_invalidate()
    _test_socket_loss_http_refusal_and_pause()
    _test_availability_change_needs_matching_uo_flag()
    _test_added_and_removed_cells_are_uncovered()
    _test_null_odd_cell_is_compared()
    _test_covered_requires_a_detail_only_move()
    _test_lm_frames_are_counted_but_never_predict()
    _test_export_roundtrip_reproduces_result()
    _test_post_close_overview_events_are_not_retained()
    _test_waiting_and_wrong_binding_are_structured()
    print("Tipsport LIVE prehľadový experiment: testy prešli")


if __name__ == "__main__":
    run()
