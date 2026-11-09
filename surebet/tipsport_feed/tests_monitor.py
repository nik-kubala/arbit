"""Testy monitoringu meracieho režimu kapacity: ps, vzorky, rýchlosti a dashboard.

Všetko offline a deterministicky; žiadne siete, žiadne servery. Spúšťa sa v surebet.tests.
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

from .monitor import (Monitor, SeriesStore, accel, chrome_totals, collect_procs, parse_ps,
                      receiver_totals, sample_from_status)

PS_TEXT = """
  1 12345 0.0 /sbin/launchd
 42 200000 12.5 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome
 43 100000 3.0 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome Helper (Renderer)
 99 55000 1.5 python -m surebet.tipsport_feed.receiver --port 8765
pokazený riadok
  7 100 0.1 command
"""


def _procs():
    return {"chrome_ram_mb": 292.9, "chrome_cpu_percent": 15.5,
            "receiver_ram_mb": 53.7, "receiver_cpu_percent": 1.5}


def _status():
    return {
        "status": "CONNECTED", "matches": 54, "selections": 104, "available_selections": 100,
        "update_age": 1.5, "updates_received": 1234,
        "socket": {"open": True, "data_age": 0.4},
        "lost_versions": [{"stream": "LE", "from": 5, "to": 6}],
        "errors": [{"at": 1.0, "message": "chyba"}],
        "capacity": {
            "enabled": True, "measured": True,
            "session": {"namespaces_active": 12, "rooms_with_observed_updates": 7, "join_requested": 40,
                        "uo": 33, "lm": 4, "frames_rx": 500,
                        "ws": {"open": 1, "closed": 0, "errors": 2, "refused": 1},
                        "http": {"403": 3, "429": 0, "4xx": 3, "5xx": 0},
                        "test_full": 3, "test_current": 2, "test_drift_missed": 1,
                        "test_unknown_opps": 5, "measure_lost": 2},
            "sources": []},
    }


def _test_parse_ps():
    rows = parse_ps(PS_TEXT)
    assert len(rows) == 5, rows
    assert rows[0] == {"pid": 1, "rss_kb": 12345, "pcpu": 0.0, "command": "/sbin/launchd"}
    assert rows[1]["pid"] == 42 and rows[1]["rss_kb"] == 200000 and rows[1]["pcpu"] == 12.5
    assert rows[1]["command"] == "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    assert rows[3]["pid"] == 99 and rows[3]["rss_kb"] == 55000 and rows[3]["pcpu"] == 1.5
    assert rows[3]["command"].startswith("python -m surebet.tipsport_feed.receiver")
    assert parse_ps("") == [] and parse_ps("\n\n\t\n") == []
    assert parse_ps("  1 12345 0.0") == []          # chýba command
    assert parse_ps("x 1 0.0 cmd") == []           # nečíselné pid


def _test_chrome_totals():
    rows = parse_ps(PS_TEXT)
    assert chrome_totals(rows, ["Google Chrome"]) == (293.0, 15.5)
    assert chrome_totals(rows, ["python"]) == (53.7, 1.5)
    assert chrome_totals(rows, []) == (None, None)
    assert chrome_totals(rows, [""]) == (None, None)
    assert chrome_totals([], ["Google Chrome"]) == (None, None)


def _test_receiver_totals():
    rows = parse_ps(PS_TEXT)
    assert receiver_totals(rows) == (53.7, 1.5, 99)
    assert receiver_totals(rows, pid=42) == (195.3, 12.5, 42)
    assert receiver_totals(rows, pid=777) == (None, None, None)
    assert receiver_totals([row for row in rows if row["pid"] != 99]) == (None, None, None)


def _test_collect_procs():
    procs = collect_procs(parse_ps(PS_TEXT), ["Google Chrome"], None)
    assert procs == {"chrome_ram_mb": 293.0, "chrome_cpu_percent": 15.5,
                     "receiver_ram_mb": 53.7, "receiver_cpu_percent": 1.5}, procs
    procs = collect_procs([], ["Google Chrome"], 1234)
    assert procs == {"chrome_ram_mb": None, "chrome_cpu_percent": None,
                     "receiver_ram_mb": None, "receiver_cpu_percent": None}, procs


def _test_sample_from_status():
    sample = sample_from_status(_status(), None, "fáza A", _procs(), 1700000000.5)
    assert set(sample) == {"t", "phase", "receiver", "metrics", "counters", "procs", "receiver_error"}
    assert sample["t"] == 1700000000.5 and sample["phase"] == "fáza A"
    assert sample["receiver"] == {"ok": True, "status": "CONNECTED"}
    assert sample["receiver_error"] is None
    metrics = sample["metrics"]
    assert set(metrics) == {"matches", "loaded_matches", "selections", "available", "test_full",
                            "test_current", "test_drift_missed", "test_unknown_opps", "namespaces",
                            "rooms_with_observed_updates", "update_age", "data_age",
                            "lost_versions", "errors"}
    assert metrics["matches"] == 54 and metrics["loaded_matches"] is None
    assert metrics["selections"] == 104 and metrics["available"] == 100
    assert metrics["test_full"] == 3 and metrics["test_current"] == 2
    assert metrics["test_drift_missed"] == 1 and metrics["test_unknown_opps"] == 5
    assert metrics["namespaces"] == 12 and metrics["rooms_with_observed_updates"] == 7
    assert metrics["update_age"] == 1.5 and metrics["data_age"] == 0.4
    assert metrics["lost_versions"] == 2 and metrics["errors"] == 1
    assert sample["counters"] == {"updates_received": 1234, "joins": 40, "uo": 33, "lm": 4,
                                   "frames_rx": 500, "ws_open": 1, "ws_closed": 0, "ws_errors": 2,
                                   "ws_refused": 1, "http_403": 3, "http_429": 0, "measure_lost": 2}
    assert sample["procs"] == _procs()


def _test_sample_without_receiver():
    sample = sample_from_status(None, "nedostupný (ConnectionRefusedError)", "", None, 1700000001.0)
    assert sample["receiver"] == {"ok": False, "status": None}
    assert sample["metrics"] is None and sample["counters"] is None
    assert sample["receiver_error"] == "nedostupný (ConnectionRefusedError)"
    assert sample["phase"] == "" and sample["t"] == 1700000001.0
    assert sample["procs"] == {"chrome_ram_mb": None, "chrome_cpu_percent": None,
                               "receiver_ram_mb": None, "receiver_cpu_percent": None}
    assert sample_from_status(None, None, "", None, 2.0)["receiver_error"] == "receiver nedostupný"


def _test_sample_old_receiver_without_capacity():
    status = {"status": "STALE", "matches": 10, "selections": 5, "available_selections": 0,
              "update_age": None, "updates_received": 7, "socket": {"data_age": None},
              "lost_versions": [], "errors": []}
    sample = sample_from_status(status, None, "x", {}, 1.0)
    assert sample["receiver"] == {"ok": True, "status": "STALE"}
    metrics, counters = sample["metrics"], sample["counters"]
    assert metrics["matches"] == 10 and metrics["loaded_matches"] is None
    for key in ("namespaces", "test_full", "test_current", "test_drift_missed",
                "test_unknown_opps", "rooms_with_observed_updates"):
        assert metrics[key] is None
    assert metrics["update_age"] is None and metrics["data_age"] is None
    assert metrics["lost_versions"] == 0 and metrics["errors"] == 0
    assert counters["updates_received"] == 7
    assert all(value is None for key, value in counters.items() if key != "updates_received")
    assert sample["procs"]["chrome_ram_mb"] is None


def _test_accel():
    base = {"t": 10.0, "counters": {"uo": 100, "updates_received": 50}}
    cur = {"t": 12.0, "counters": {"uo": 160, "updates_received": 60}}
    assert accel(base, cur, "counters.uo") == (30.0, False)
    assert accel(base, cur, "counters.updates_received") == (5.0, False)
    assert accel(base, cur, "counters.uo", 5.0) == (12.0, False)
    reset = {"t": 12.0, "counters": {"uo": 40, "updates_received": 10}}
    assert accel(base, reset, "counters.uo") == (0.0, True)
    assert accel(None, cur, "counters.uo") == (None, False)
    assert accel(base, None, "counters.uo") == (None, False)
    assert accel(base, {"t": 10.0, "counters": {"uo": 160}}, "counters.uo") == (None, False)
    assert accel(base, {"t": 12.0, "counters": {"uo": None}}, "counters.uo") == (None, False)
    assert accel(base, cur, "counters.lm") == (None, False)


def _test_series_store():
    store = SeriesStore(phase="fáza B")
    for i in range(2):
        store.add(sample_from_status(_status(), None, "fáza B", None, float(i)), True)
    for i in range(2, 5):
        store.add(sample_from_status(None, "nedostupný", "fáza B", None, float(i)))
    data = store.json(2)
    assert data["phase"] == "fáza B" and data["measure"] == "zapnutý"
    assert data["count"] == 5 and data["total"] == 5 and len(data["samples"]) == 2
    assert data["receiver_error_streak"] == 3 and data["samples"][0]["receiver"]["ok"] is False
    assert isinstance(data["now"], float)
    small = SeriesStore(maxlen=3)
    for i in range(5):
        small.add(sample_from_status(_status(), None, "", None, float(i)))
    assert small.total() == 5 and small.json(10)["count"] == 3
    assert small.json(10)["measure"] == "neznámy"


def _test_write_sample_jsonl():
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "pod" / "vzorky.jsonl"
        monitor = Monitor(out=str(out))
        sample = sample_from_status(_status(), None, "fáza", None, 5.0)
        monitor.write_sample(sample)
        monitor.write_sample(sample)
        lines = out.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 2, lines
        assert json.loads(lines[0]) == sample == json.loads(lines[1])


def run():
    _test_parse_ps()
    _test_chrome_totals()
    _test_receiver_totals()
    _test_collect_procs()
    _test_sample_from_status()
    _test_sample_without_receiver()
    _test_sample_old_receiver_without_capacity()
    _test_accel()
    _test_series_store()
    _test_write_sample_jsonl()
    print("Tipsport monitoring kapacity: testy prešli ✅")


if __name__ == "__main__":
    run()
