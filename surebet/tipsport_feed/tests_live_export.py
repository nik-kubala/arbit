"""LIVE experiment: izolácia prehľadu a prenosný report, iba offline/localhost."""
from __future__ import annotations

import json
import tempfile
import threading
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from .hub import FeedReceiver
from .receiver import make_server
from .tests_hub import _Clock, _live, _send


def _get(port: int, path: str) -> tuple[int, dict]:
    try:
        with urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as response:
            return response.status, json.loads(response.read())
    except HTTPError as error:
        return error.code, json.loads(error.read())


def _post(port: int, path: str, body: dict, origin: str = "chrome-extension://testext") -> tuple[int, dict]:
    request = Request(f"http://127.0.0.1:{port}{path}",
                      json.dumps(body).encode("utf-8"), method="POST",
                      headers={"Content-Type": "application/json", "Origin": origin})
    try:
        with urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())
    except HTTPError as error:
        return error.code, json.loads(error.read())


def _test_live_snapshot_requires_explicit_source_without_global_fallback():
    clock = _Clock()
    receiver = FeedReceiver(clock=clock)
    receiver.start()
    server = make_server(receiver, "127.0.0.1", 0, {"testext"})
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        _live(receiver, clock, tab=1)
        receiver.wait_idle()
        assert receiver.snapshot_json()["usable"] is True
        for path in ("/live/snapshot", "/live/snapshot?tab_id=", "/live/snapshot?tab_id=0",
                     "/live/snapshot?tab_id=-1", "/live/snapshot?tab_id=1&tab_id=2"):
            status, body = _get(port, path)
            assert status == 400, (path, status, body)
        status, body = _get(port, "/live/snapshot?tab_id=1")
        assert status == 200 and body["usable"] is True, (status, body)
        assert body["source"] == {"tab_id": 1, "generation": 1, "path": "/live", "mode": "live"}
        assert any(match["match_id"] == 8736661 for match in body["matches"])
        _send(receiver, clock, 2, 1, "/kurzy", "prematch", [{"seq": 1, "type": "attached"}])
        for tab in (2, 999999):
            status, body = _get(port, f"/live/snapshot?tab_id={tab}")
            assert status == 200 and body["usable"] is False, (tab, status, body)
            assert body["status"] == "DISCONNECTED" and body["matches"] == [], body
            assert body["source"] is None, body
        _send(receiver, clock, 1, 1, "/live", "live", [{"seq": 7, "type": "detached"}])
        status, body = _get(port, "/live/snapshot?tab_id=1")
        assert status == 200 and body["usable"] is False and body["matches"] == [], body
    finally:
        server.shutdown()
        server.server_close()
        receiver.stop()


def _test_experiment_messages_cannot_cross_live_and_prematch_modes():
    clock = _Clock()
    receiver = FeedReceiver(clock=clock)
    receiver.start()
    server = make_server(receiver, "127.0.0.1", 0, {"testext"})
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    try:
        _live(receiver, clock, tab=1)
        _send(receiver, clock, 2, 1, "/kurzy", "prematch", [{"seq": 1, "type": "attached"}])
        for mode, tab, path, kind in (("prematch", 2, "/kurzy", "live_start"),
                                      ("live", 1, "/live", "pm_start")):
            status, body = _post(port, "/ingest-measure", {
                "protocol": 2, "client": {"instance": "worker-a", "version": "0.4.0"},
                "source": {"tab_id": tab, "generation": 1, "path": path, "mode": mode},
                "messages": [{"seq": 1, "at": clock(), "type": kind,
                              "experiment_id": "11111111-1111-1111-1111-111111111111",
                              "match_id": 8736661}]})
            assert status == 400, (mode, status, body)
        assert receiver.snapshot_json()["usable"] is True
    finally:
        server.shutdown()
        server.server_close()
        receiver.stop()


def _test_native_live_baseline_export_is_mode_isolated_and_portable():
    from .tests_hub import _body
    from .capacity_report import main as report_main
    clock = _Clock()
    receiver = FeedReceiver(clock=clock)
    receiver.start()
    server = make_server(receiver, "127.0.0.1", 0, {"testext"})
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    experiment_id = "22222222-2222-2222-2222-222222222222"
    detail_path = "/live/zapas/test/8736661"
    body = _body("live_detail_patches.json")
    client = {"instance": "worker-a", "version": "0.4.0"}
    overview = {"tab_id": 1, "generation": 1, "path": "/live", "mode": "live"}
    detail = {"tab_id": 20, "generation": 1, "path": detail_path, "mode": "live"}
    base = f"/live/experiments/{experiment_id}"
    try:
        _live(receiver, clock, tab=1)
        _send(receiver, clock, 20, 1, detail_path, "live", [{"seq": 1, "type": "attached"}])
        clock.now = 1001
        status, reply = _post(port, "/ingest-measure", {
            "protocol": 2, "client": client, "source": overview,
            "messages": [{"seq": 1, "at": 1001, "type": "live_start",
                          "experiment_id": experiment_id, "match_id": 8736661,
                          "overview_tab_id": 1, "overview_path": "/live",
                          "overview_generation": 1, "detail_tab_id": 20,
                          "overview_capture_from_navigation": False}]})
        assert status == 200 and reply["ok"] is True, (status, reply)
        clock.now = 1002
        status, reply = _post(port, "/ingest-measure", {
            "protocol": 2, "client": client, "source": detail,
            "messages": [{"seq": 1, "at": 1002, "type": "live_snapshot",
                          "experiment_id": experiment_id, "match_id": 8736661,
                          "status": 200, "request_path": "/rest/offer/v3/live/matches/8736661/patches",
                          "started_at": 1001.9, "body": body}]})
        assert status == 200 and reply["ok"] is True, (status, reply)
        status, result = _get(port, base)
        assert status == 200 and result["mode"] == "live", (status, result)
        assert result["baseline"]["body"] == body
        assert result["baseline"]["cell_count"] == 9
        assert result["final"] is None and result["summary"]["changed_opps"] is None
        assert _get(port, f"/prematch/experiments/{experiment_id}")[0] == 404
        assert _post(port, base + "/save", {"client": {"instance": "foreign-worker"}})[0] == 403
        assert _post(port, f"/prematch/experiments/{experiment_id}/save", {"client": client})[0] == 404
        status, saved = _post(port, base + "/save", {"client": client})
        assert status == 200 and saved["report_url"] == base + "/report", (status, saved)
        status, archived = _get(port, base + "/report.json")
        assert status == 200 and archived["export_schema"]["kind"] == "live-overview-experiment-report"
    finally:
        server.shutdown()
        server.server_close()
        receiver.stop()
    # Odvodený koreň je zámerne nesprávny; samostatné prehratie musí veriť pôvodným správam.
    archived["mode"], archived["outcome"] = "prematch", "COVERED"
    with tempfile.TemporaryDirectory() as directory:
        path, replayed_path = Path(directory) / "report.json", Path(directory) / "replayed.json"
        path.write_text(json.dumps(archived), encoding="utf-8")
        assert report_main(["--experiment-json", str(path), "--json", str(replayed_path),
                            "--out", str(Path(directory) / "report.md")]) == 0
        replayed = json.loads(replayed_path.read_text(encoding="utf-8"))["experiments"][0]
        assert replayed["mode"] == "live" and replayed["outcome"] != "COVERED"
        assert replayed["baseline"]["body"] == body
        assert replayed["final"] is None and replayed["summary"]["changed_opps"] is None


def run():
    _test_live_snapshot_requires_explicit_source_without_global_fallback()
    _test_experiment_messages_cannot_cross_live_and_prematch_modes()
    _test_native_live_baseline_export_is_mode_isolated_and_portable()
    print("Tipsport LIVE experiment a export: testy prešli")


if __name__ == "__main__":
    run()
