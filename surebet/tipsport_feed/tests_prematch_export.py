"""Behaviorálne testy backend API a verného exportu PRE-MATCH experimentu (rozšírenie 0.3.2).

Pokrývajú: prehratie reálneho záznamu, priradenie 3 zmeny / 2 pokryté / 1 nepokrytá, zachovanie
natívnych tiel, ``export_record`` roundtrip, uloženie do troch artefaktov mimo repozitára,
idempotenciu, autorizáciu HTTP, neplatné ID/owner a zlyhanie disku. Všetko offline a lokálne.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import threading
import tempfile
from pathlib import Path

from .hub import FeedReceiver
from .match_experiment import MatchExperimentStore, analyze_record
from .tests_prematch_experiment import MATCH_ID, SPORT, _cells, _scenario, _uo

EXPERIMENT_ID = "11111111-1111-1111-1111-111111111111"
INSTANCE = "pm-test-worker"
INJECTION = "<script>alert(1)</script>"


def _experiment_rows():
    rows, ids, body = _scenario()
    for row in rows:
        message = row["message"]
        if "experiment_id" in message:
            message["experiment_id"] = EXPERIMENT_ID
        row["client"]["instance"] = INSTANCE
    _cells(body)[ids[0]]["name"] = INJECTION
    return rows, ids, body


def _store_from(rows):
    store = MatchExperimentStore()
    for row in rows:
        store.observe(row["source"], row["message"], channel=row["channel"],
                      received_at=row["received_at"], instance=row["client"]["instance"])
    return store


def _receiver_with(rows):
    receiver = FeedReceiver(clock=lambda: 1000.0)
    receiver.start()
    receiver._experiments = _store_from(rows)
    return receiver


def _http_full(port, method, path, body=None, origin=None, content_type="application/json"):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers, payload = {}, None
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = content_type
    if origin is not None:
        headers["Origin"] = origin
    conn.request(method, path, payload, headers)
    response = conn.getresponse()
    data = response.read()
    status, ctype = response.status, response.getheader("Content-Type")
    response_headers = {name.lower(): value for name, value in response.getheaders()}
    conn.close()
    return status, data, ctype, response_headers


def _http(port, method, path, body=None, origin=None, content_type="application/json"):
    status, data, ctype, _ = _http_full(port, method, path, body=body, origin=origin,
                                        content_type=content_type)
    return status, data, ctype


def _test_export_record_roundtrip_and_provenance():
    rows, ids, body = _experiment_rows()
    store = _store_from(rows)
    record = store.export_record(EXPERIMENT_ID)
    assert isinstance(record, list) and record
    for row in record:
        assert set(row) == {"received_at", "channel", "client", "source", "message"}
        assert row["message"]["type"] != "_sequence"
        assert "cache_key" not in row and "order" not in row
        assert row["client"] == {"instance": INSTANCE}
    live = [row for row in record if row["channel"] == "live" and row["message"]["type"] == "rest"]
    assert live and live[0]["received_at"] == 1  # received_at sa prenáša aj do kontextových riadkov
    measure = [row for row in record if row["channel"] == "measure"]
    assert measure and all(row["received_at"] is not None for row in measure)
    # cudzia PM správa iného experimentu sa nesmie dostať do exportu
    foreign = _uo(SPORT, 16.0, [{"oppId": 1, "odd": 2.0}], "foreign-socket")
    foreign["client"]["instance"] = INSTANCE
    foreign["message"]["experiment_id"] = "22222222-2222-2222-2222-222222222222"
    store.observe(foreign["source"], foreign["message"], channel=foreign["channel"],
                  received_at=foreign["received_at"], instance=INSTANCE)
    assert all(row["message"].get("experiment_id") != "22222222-2222-2222-2222-222222222222"
               for row in store.export_record(EXPERIMENT_ID))
    again = analyze_record(store.export_record(EXPERIMENT_ID))[0]
    assert again["outcome"] == "MISSED"
    assert again["summary"]["changed_opps"] == 3
    assert again["summary"]["covered_changes"] == 2
    assert again["summary"]["uncovered_changes"] == 1
    assert again["summary"]["detail_only_changed"] == 2
    assert again["summary"]["detail_only_covered"] == 1
    assert again["summary"]["all_prices_match"] is False
    assert again["baseline"]["body"] == body
    assert again["baseline"]["cell_count"] == 40 and again["baseline"]["priced_count"] == 40
    assert again["final"]["body"] is not None
    assert again["continuity"]["proven"] is False


def _test_saved_report_json_embeds_independently_replayable_evidence():
    rows, _, body = _experiment_rows()
    receiver = _receiver_with(rows)
    response = receiver.save_experiment(EXPERIMENT_ID, INSTANCE, "prematch")
    parsed = json.loads(open(response["files"]["json"], encoding="utf-8").read())
    # Koreňové údaje pre spotrebiteľov ostávajú na mieste.
    assert parsed["experiment_id"] == EXPERIMENT_ID and parsed["baseline"]["body"] == body
    assert parsed["outcome"] == "MISSED"
    # Schéma exportu a sanitizované pôvodné prijaté dôkazy sú súčasťou koreňa dokumentu.
    schema = parsed["export_schema"]
    assert schema["version"] == 1 and schema["experiment_id"] == EXPERIMENT_ID
    records = parsed["evidence"]["records"]
    assert isinstance(records, list) and records
    assert records == receiver._experiments.export_record(EXPERIMENT_ID)
    for row in records:
        assert row["client"] == {"instance": INSTANCE} and row["source"]
        assert ("message" in row) != ("receipt" in row)
        assert "cache_key" not in row and "order" not in row
        assert row.get("message", {}).get("type") != "_sequence"
    # Súbor sa dá nezávisle prehrať bez bežiaceho receivera.
    replayed = next(result for result in analyze_record(records)
                    if result["experiment_id"] == EXPERIMENT_ID)
    assert replayed["outcome"] == parsed["outcome"]
    assert replayed["summary"] == parsed["summary"]
    assert replayed["continuity"] == parsed["continuity"]
    assert replayed["subscription"] == parsed["subscription"]


def _test_interleaved_match_sequences_roundtrip():
    rows, _, _ = _experiment_rows()
    foreign_id = "22222222-2222-2222-2222-222222222222"
    foreign = _uo(SPORT, 12.5, [{"oppId": 9999999999, "odd": 2.33}], "sport-socket")
    foreign["message"].update(experiment_id=foreign_id, match_id=MATCH_ID + 1,
                              namespace=f"MID{MATCH_ID + 1}sk")
    foreign["message"]["frame"] = f'42/MID{MATCH_ID + 1}sk,["UO",[{{"oppId":9999999999,"odd":2.33}}]]'
    rows.insert(next(i for i, row in enumerate(rows) if row["message"]["at"] == 13), foreign)
    counters = {}
    for row in rows:
        if row["channel"] != "measure":
            continue
        source = row["source"]
        key = (source["tab_id"], source["generation"])
        counters[key] = counters.get(key, 0) + 1
        row["message"]["seq"] = counters[key]
    foreign_seq = foreign["message"]["seq"]
    store = _store_from(rows)
    expected = store.result(EXPERIMENT_ID)
    assert expected["outcome"] == "MISSED", expected["continuity"]
    exported = store.export_record(EXPERIMENT_ID)
    replayed = next(result for result in analyze_record(exported) if result["experiment_id"] == EXPERIMENT_ID)
    assert replayed["outcome"] == expected["outcome"], replayed["continuity"]
    assert replayed["continuity"] == expected["continuity"]
    assert replayed["summary"] == expected["summary"]
    assert all(row.get("message", {}).get("experiment_id") != foreign_id for row in exported)
    assert all(row.get("message", {}).get("match_id") != MATCH_ID + 1 for row in exported)
    original_seq = {(row["source"]["tab_id"], row["message"]["type"], row["message"]["at"]): row["message"]["seq"]
                    for row in rows if row["message"].get("experiment_id") == EXPERIMENT_ID}
    for row in exported:
        message = row.get("message", {})
        if message.get("experiment_id") == EXPERIMENT_ID:
            assert message["seq"] == original_seq[(row["source"]["tab_id"], message["type"], message["at"])]
    # Aj verejný čítač súborov musí zachovať potvrdenia prijatia, nielen in-memory prehratie.
    from .capacity_report import build_report
    from .experiment_export import save_export
    with tempfile.TemporaryDirectory() as directory:
        record_path = Path(directory) / "record.jsonl"
        record_path.write_text("".join(json.dumps(row) + "\n" for row in exported), encoding="utf-8")
        report = build_report(str(record_path))
        from_file = next(result for result in report["prematch_experiments"]
                         if result["experiment_id"] == EXPERIMENT_ID)
        assert from_file["outcome"] == expected["outcome"], from_file["continuity"]
        assert from_file["summary"] == expected["summary"]
        # Uložený JSON musí niesť tie isté pôvodné dôkazy, nie odvodené agregáty.
        files = save_export(EXPERIMENT_ID, expected, exported, directory=directory)
        document = json.loads(Path(files["json"]).read_text(encoding="utf-8"))
        embedded = document["evidence"]["records"]
        assert embedded == exported
        receipts = [row for row in embedded if row.get("channel") == "measure_receipt"]
        assert any(row.get("receipt", {}).get("seq") == foreign_seq for row in receipts), receipts
        assert all("message" not in row and "receipt" in row for row in receipts)
        replayed_json = next(result for result in analyze_record(embedded)
                             if result["experiment_id"] == EXPERIMENT_ID)
        assert replayed_json["outcome"] == expected["outcome"]
        assert replayed_json["continuity"] == expected["continuity"]
        assert replayed_json["summary"] == expected["summary"]


def _test_html_shows_warmup_prediction_and_control_prices():
    from html.parser import HTMLParser
    from .experiment_export import render_report_html
    rows, (_, covered_id, _), _ = _experiment_rows()
    warmup = _uo(SPORT, 11.5, [{"oppId": covered_id, "odd": 77.77}], "sport-socket")
    mismatch = _uo(SPORT, 15, [{"oppId": covered_id, "odd": 88.88}], "sport-socket")
    for row in (warmup, mismatch):
        row["message"]["experiment_id"] = EXPERIMENT_ID
    rows.extend((warmup, mismatch))
    rows.sort(key=lambda row: row["received_at"])
    result = _store_from(rows).result(EXPERIMENT_ID)
    quote = next(quote for quote in result["opportunities"] if quote["opp_id"] == covered_id)
    assert quote["interval_initial_odd"] == 77.77 and quote["predicted_odd"] == 88.88
    assert quote["matched"] is False
    text = []
    parser = HTMLParser()
    parser.handle_data = text.append
    parser.feed(render_report_html(EXPERIMENT_ID, result))
    for value in (quote["initial_odd"], quote["interval_initial_odd"], quote["predicted_odd"],
                  quote["final_odd"], quote["opp_id"], quote["event_id"]):
        assert str(value) in text, (value, text)


def _test_html_preserves_observed_continuity_break():
    from html.parser import HTMLParser
    from .experiment_export import render_report_html
    reason = "SESSION_LOSS_PROBE_9XZ <sport socket>"
    rows, _, _ = _experiment_rows()
    rows.append({**rows[1], "received_at": 15,
                 "message": {"type": "pm_pause", "at": 15,
                             "experiment_id": EXPERIMENT_ID, "reason": reason}})
    result = _store_from(rows).result(EXPERIMENT_ID)
    assert result["outcome"] == "ABORTED", result
    assert any(reason in value for value in result["continuity"]["reasons"]), result["continuity"]
    text = []
    parser = HTMLParser()
    parser.handle_data = text.append
    page = render_report_html(EXPERIMENT_ID, result)
    parser.feed(page)
    assert any(reason in value for value in text), text
    assert "<sport socket>" not in page


def _test_incomplete_experiment_save_unknown_counts():
    rows, ids, _ = _experiment_rows()
    rows = [row for row in rows
            if not (row["message"].get("type") == "pm_snapshot"
                    and (row.get("source") or {}).get("tab_id") == 21)]
    receiver = _receiver_with(rows)
    result = receiver.experiment_json(EXPERIMENT_ID, "prematch")
    assert result["final"] is None and result["outcome"] == "WAITING_FINAL", result["outcome"]
    assert result["summary"]["final_opps"] is None
    assert result["summary"]["changed_opps"] is None
    assert result["summary"]["covered_changes"] is None
    assert result["summary"]["uncovered_changes"] is None
    assert result["summary"]["all_prices_match"] is None
    response = receiver.save_experiment(EXPERIMENT_ID, INSTANCE, "prematch")
    parsed = json.loads(open(response["files"]["json"], encoding="utf-8").read())
    assert parsed["final"] is None and parsed["outcome"] == "WAITING_FINAL"
    assert parsed["summary"]["final_opps"] is None
    assert parsed["summary"]["changed_opps"] is None and parsed["summary"]["covered_changes"] is None
    assert parsed["summary"]["uncovered_changes"] is None and parsed["summary"]["all_prices_match"] is None
    captured = [json.loads(line) for line in open(response["files"]["record"], encoding="utf-8").read().splitlines()]
    assert captured and all(row["message"]["type"] != "_sequence" for row in captured)
    replayed = analyze_record(captured)[0]
    assert replayed["outcome"] == "WAITING_FINAL" and replayed["final"] is None
    assert replayed["summary"]["final_opps"] is None
    assert replayed["summary"]["changed_opps"] is None and replayed["summary"]["covered_changes"] is None
    assert replayed["summary"]["uncovered_changes"] is None and replayed["summary"]["all_prices_match"] is None


def _test_export_missing_experiment_raises():
    store = _store_from(_experiment_rows()[0])
    try:
        store.export_record("00000000-0000-0000-0000-000000000000")
    except KeyError:
        return
    raise AssertionError("export_record mal vyhodiť KeyError pre neznámy experiment")


def _test_save_creates_artifacts_outside_repo_and_is_idempotent():
    rows, ids, body = _experiment_rows()
    receiver = _receiver_with(rows)
    response = receiver.save_experiment(EXPERIMENT_ID, INSTANCE, "prematch")
    assert response["ok"] is True and response["experiment_id"] == EXPERIMENT_ID
    assert response["report_url"] == f"/prematch/experiments/{EXPERIMENT_ID}/report"
    files = response["files"]
    root = os.path.abspath(os.curdir) + os.sep
    for key in ("markdown", "json", "record", "html"):
        path = files[key]
        assert os.path.isabs(path) and os.path.exists(path), (key, path)
        assert not os.path.abspath(path).startswith(root), (key, path)
    assert os.path.basename(files["html"]) == "report.html"
    parsed = json.loads(open(files["json"], encoding="utf-8").read())
    assert parsed["experiment_id"] == EXPERIMENT_ID and parsed["baseline"]["body"] == body
    assert parsed["evidence"]["records"] and parsed["export_schema"]["experiment_id"] == EXPERIMENT_ID
    markdown = open(files["markdown"], encoding="utf-8").read()
    assert "PRE-MATCH" in markdown and "Report kapacity" not in markdown
    assert EXPERIMENT_ID in open(files["html"], encoding="utf-8").read()
    captured = [json.loads(line) for line in open(files["record"], encoding="utf-8").read().splitlines()]
    assert captured and all(isinstance(row, dict) for row in captured)
    before = open(files["json"], encoding="utf-8").read()
    later = _uo(SPORT, 15.0, [{"oppId": ids[2], "odd": round(_cells(body)[ids[2]]["odd"] + 0.25, 2)}],
                "sport-socket")
    later["client"]["instance"] = INSTANCE
    later["message"]["experiment_id"] = EXPERIMENT_ID
    receiver._experiments.observe(later["source"], later["message"], channel="measure",
                                 received_at=15.0, instance=INSTANCE)
    second = receiver.save_experiment(EXPERIMENT_ID, INSTANCE, "prematch")
    assert second["files"] == files
    assert open(files["json"], encoding="utf-8").read() == before


def _test_save_rejects_wrong_instance_and_unknown():
    receiver = _receiver_with(_experiment_rows()[0])
    try:
        receiver.save_experiment(EXPERIMENT_ID, "cudzia-instancia", "prematch")
    except PermissionError:
        pass
    else:
        raise AssertionError("save mal odmietnuť cudziu inštanciu")
    try:
        receiver.save_experiment("00000000-0000-0000-0000-000000000000", INSTANCE, "prematch")
    except KeyError:
        return
    raise AssertionError("save mal hlásiť KeyError pre neznámy experiment")


def _test_disk_failure_surfaces_and_is_not_claimed():
    from . import experiment_export
    receiver = _receiver_with(_experiment_rows()[0])
    original = experiment_export._atomic_write

    def boom(path, data):
        raise OSError("disk plný")

    experiment_export._atomic_write = boom
    try:
        try:
            receiver.save_experiment(EXPERIMENT_ID, INSTANCE, "prematch")
        except OSError:
            pass
        else:
            raise AssertionError("save mal pri zlyhaní disku vyhodiť OSError")
    finally:
        experiment_export._atomic_write = original
    assert receiver.experiment_export_file(EXPERIMENT_ID, "json", "prematch") is None
    response = receiver.save_experiment(EXPERIMENT_ID, INSTANCE, "prematch")
    assert response["ok"] is True


def _test_status_exposes_capability_without_record():
    receiver = FeedReceiver(clock=lambda: 0.0)
    assert receiver._record is None
    status = receiver.status()
    assert status["features"]["prematch_auto_export"] is True


def _test_http_routes_and_authorization():
    from .receiver import make_server
    receiver = _receiver_with(_experiment_rows()[0])
    server = make_server(receiver, "127.0.0.1", 0, {"testext"})
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    save_path = f"/prematch/experiments/{EXPERIMENT_ID}/save"
    try:
        status, _, _ = _http(port, "POST", save_path, {"client": {"instance": INSTANCE}},
                             origin="chrome-extension://zly")
        assert status == 403, status
        status, _, _ = _http(port, "POST", save_path, {"client": {"instance": INSTANCE}},
                             origin="chrome-extension://testext", content_type="text/plain")
        assert status == 415, status
        status, data, _ = _http(port, "POST", save_path, {"client": {"instance": INSTANCE}},
                                origin="chrome-extension://testext")
        assert status == 200, status
        payload = json.loads(data)
        assert payload["ok"] is True and payload["files"]["markdown"]
        files = payload["files"]
        status, _, _ = _http(port, "POST", save_path, {"client": {"instance": "cudzia"}},
                             origin="chrome-extension://testext")
        assert status == 403, status
        status, data, _ = _http(port, "GET", f"/prematch/experiments/{EXPERIMENT_ID}")
        assert status == 200 and json.loads(data)["outcome"] == "MISSED"
        status, _, _ = _http(port, "GET", "/prematch/experiments/00000000-0000-0000-0000-000000000000")
        assert status == 404, status
        status, _, _ = _http(port, "GET", "/prematch/experiments/..%2f..%2fetc%2fpasswd/report.md")
        assert status == 404, status
        status, data, ctype = _http(port, "GET", f"/prematch/experiments/{EXPERIMENT_ID}/report")
        assert status == 200 and ctype.startswith("text/html"), (status, ctype)
        text = data.decode("utf-8")
        assert INJECTION not in text
        assert "&lt;script&gt;" in text
        assert "<script" not in text
        for suffix, key, marker in (("report.md", "markdown", "text/markdown"),
                                    ("report.json", "json", "application/json"),
                                    ("capture.jsonl", "record", "application/x-ndjson")):
            status, data, ctype = _http(port, "GET", f"/prematch/experiments/{EXPERIMENT_ID}/{suffix}")
            assert status == 200 and ctype.startswith(marker), (suffix, status, ctype)
            assert data == open(files[key], "rb").read()
    finally:
        server.shutdown()
        server.server_close()


def _test_artifact_downloads_and_persistent_report_html():
    from .receiver import make_server
    receiver = _receiver_with(_experiment_rows()[0])
    server = make_server(receiver, "127.0.0.1", 0, {"testext"})
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    save_path = f"/prematch/experiments/{EXPERIMENT_ID}/save"
    try:
        status, data, _ = _http(port, "POST", save_path, {"client": {"instance": INSTANCE}},
                                origin="chrome-extension://testext")
        assert status == 200, status
        files = json.loads(data)["files"]
        assert os.path.basename(files["html"]) == "report.html" and os.path.exists(files["html"])
        page_file = Path(files["html"]).read_text(encoding="utf-8")
        # Odkazy na artefakty musia byť relatívne k samotnej stránke (fungujú aj z disku).
        hrefs = re.findall(r'href=["\']([^"\']+)["\']', page_file)
        assert set(hrefs) == {"report.md", "report.json", "capture.jsonl"}, hrefs
        for href in hrefs:
            assert not href.startswith("/") and (Path(files["html"]).parent / href).is_file(), href
        status, data, ctype = _http(port, "GET", f"/prematch/experiments/{EXPERIMENT_ID}/report.html")
        assert status == 200 and ctype.startswith("text/html"), (status, ctype)
        assert data.decode("utf-8") == page_file
        # Stiahnuteľné artefakty musia mať hlavičku pre priame uloženie, nie zobrazenie v prehliadači.
        for suffix, key in (("report.md", "markdown"), ("report.json", "json"),
                            ("capture.jsonl", "record")):
            status, data, _, headers = _http_full(port, "GET",
                                                  f"/prematch/experiments/{EXPERIMENT_ID}/{suffix}")
            assert status == 200, (suffix, status)
            disposition = headers.get("content-disposition", "")
            assert disposition.startswith("attachment") and suffix in disposition, (suffix, disposition)
            assert data == open(files[key], "rb").read()
        status, _, _, headers = _http_full(port, "GET", f"/prematch/experiments/{EXPERIMENT_ID}/report")
        assert status == 200 and "attachment" not in (headers.get("content-disposition") or "")
    finally:
        server.shutdown()
        server.server_close()


def _test_experiment_json_cli_replays_downloaded_report_with_receiver_stopped():
    from .capacity_report import main as report_main
    from .receiver import make_server
    receiver = _receiver_with(_experiment_rows()[0])
    server = make_server(receiver, "127.0.0.1", 0, {"testext"})
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    save_path = f"/prematch/experiments/{EXPERIMENT_ID}/save"
    try:
        status, data, _ = _http(port, "POST", save_path, {"client": {"instance": INSTANCE}},
                                origin="chrome-extension://testext")
        assert status == 200, status
        status, live, _ = _http(port, "GET", f"/prematch/experiments/{EXPERIMENT_ID}")
        assert status == 200, status
        expected = json.loads(live)
        status, downloaded, _, _ = _http_full(port, "GET",
                                              f"/prematch/experiments/{EXPERIMENT_ID}/report.json")
        assert status == 200, status
    finally:
        server.shutdown()
        server.server_close()
    # Receiver je zastavený: CLI číta iba stiahnutý súbor a počíta vlastnú analýzu.
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "report.json"
        path.write_bytes(downloaded)
        out, replay_json = Path(directory) / "replay.md", Path(directory) / "replay.json"
        assert report_main(["--experiment-json", str(path), "--out", str(out),
                            "--json", str(replay_json)]) == 0
        payload = json.loads(replay_json.read_text(encoding="utf-8"))
        replayed = next(row for row in payload["experiments"]
                        if row["experiment_id"] == EXPERIMENT_ID)
        assert replayed["outcome"] == expected["outcome"] == "MISSED"
        assert replayed["summary"] == expected["summary"]
        assert replayed["continuity"] == expected["continuity"]
        assert replayed["subscription"] == expected["subscription"]
        assert EXPERIMENT_ID in out.read_text(encoding="utf-8")


def run():
    _test_export_record_roundtrip_and_provenance()
    _test_saved_report_json_embeds_independently_replayable_evidence()
    _test_interleaved_match_sequences_roundtrip()
    _test_html_shows_warmup_prediction_and_control_prices()
    _test_html_preserves_observed_continuity_break()
    _test_incomplete_experiment_save_unknown_counts()
    _test_export_missing_experiment_raises()
    _test_save_creates_artifacts_outside_repo_and_is_idempotent()
    _test_save_rejects_wrong_instance_and_unknown()
    _test_disk_failure_surfaces_and_is_not_claimed()
    _test_status_exposes_capability_without_record()
    _test_http_routes_and_authorization()
    _test_artifact_downloads_and_persistent_report_html()
    _test_experiment_json_cli_replays_downloaded_report_with_receiver_stopped()
    print("Tipsport PRE-MATCH automatický export: testy prešli")


if __name__ == "__main__":
    run()
