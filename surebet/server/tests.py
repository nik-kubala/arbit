"""Offline testy monitora: fake systemctl, bez systemd — beží aj na macOS."""
from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path

from .monitor import (HISTORY_MAX_SAMPLES, build_status, collect_once, load_history,
                      parse_systemctl_show, save_history)

FAKE_SHOW = """MemoryCurrent=52428800
MemoryPeak=62914560
MemoryMax=536870912
CPUUsageNSec=1000000000
NRestarts=2
ActiveState=active
SubState=running
MainPID=1234
ActiveEnterTimestamp=Tue 2026-11-24 10:00:00 UTC
TasksCurrent=10
"""


def _runner(calls: list[list[str]]):
    def fake(argv: list[str]) -> str:
        calls.append(argv)
        if argv[:2] == ["systemctl", "show"]:
            return FAKE_SHOW
        return ""
    return fake


def run() -> None:
    props = parse_systemctl_show(FAKE_SHOW)
    assert props["MemoryCurrent"] == 52428800 and props["ActiveState"] == "active", props
    assert parse_systemctl_show("MemoryCurrent=infinity\n")["MemoryCurrent"] is None

    # cpu_pct z delty: 2 s práce za 10 s = 20 % jedného jadra (nezávislé od počtu CPU stroja)
    hist = {"samples": [{"at": 1000.0, "cpu": {"u.service": 500_000_000}, "restarts": {"u.service": 1}}]}
    raw = {"u.service": {**props, "CPUUsageNSec": 2_500_000_000, "NRestarts": 3}}
    status, alerts = build_status(1010.0, raw, hist, meminfo={"MemTotal": 100, "MemAvailable": 50, "SwapTotal": 0, "SwapFree": 0},
                                  load=[1.0, 0.5, 0.2], disk={"total_mb": 1000.0, "free_mb": 900.0, "used_pct": 10.0})
    assert status["schema"] == "surebet-host-status/1"
    assert status["units"]["u.service"]["cpu_pct"] == 20.0, status["units"]
    assert status["units"]["u.service"]["memory_mb"] == 50.0
    assert status["units"]["u.service"]["memory_max_mb"] == 512.0
    assert any("reštartov 1 → 3" in a for a in alerts), alerts

    # pamäť > 90 % MemoryMax = alert; failed = alert
    hot = {"u.service": {**props, "MemoryCurrent": 500_000_000}}
    _, alerts = build_status(2000.0, hot, {"samples": []}, meminfo={}, load=[0, 0, 0],
                             disk={"total_mb": 1.0, "free_mb": 1.0, "used_pct": 0.0})
    assert any("pamäť" in a and "90 %" in a for a in alerts), alerts
    dead = {"u.service": {**props, "ActiveState": "failed", "SubState": "failed"}}
    _, alerts = build_status(2000.0, dead, {"samples": []}, meminfo={}, load=[0, 0, 0],
                             disk={"total_mb": 1.0, "free_mb": 1.0, "used_pct": 0.0})
    assert any("failed" in a for a in alerts), alerts

    # disk pod prahom = alert
    _, alerts = build_status(2000.0, {}, {"samples": []}, meminfo={}, load=[0, 0, 0],
                             disk={"total_mb": 1000.0, "free_mb": 500.0, "used_pct": 50.0})
    assert any("voľných 500" in a for a in alerts), alerts
    _, alerts = build_status(2000.0, {}, {"samples": []}, meminfo={}, load=[0, 0, 0],
                             disk={"total_mb": 1000.0, "free_mb": 0.0, "used_pct": 100.0})
    assert any("voľných 0 MB" in a for a in alerts), "plný disk (0 MB) musí hlásiť alert"
    from .monitor import statvfs_mb
    bad = statvfs_mb("/neexistuje/surebet-monitor-test")
    assert bad["free_mb"] is None and bad["error"], bad
    _, alerts = build_status(2000.0, {}, {"samples": []}, meminfo={}, load=[0, 0, 0], disk=bad)
    assert any("nedá zistiť" in a for a in alerts), alerts

    # collect_once s fake runnerom + ohraničená história
    with tempfile.TemporaryDirectory() as tmp:
        calls: list[list[str]] = []
        out, histp = str(Path(tmp) / "status.json"), str(Path(tmp) / "history.json")
        status = collect_once(3000.0, out, histp, units=["surebet-server-gateway.service"],
                              runner=_runner(calls))
        assert json.loads(Path(out).read_text())["schema"] == "surebet-host-status/1"
        assert status["units"]["surebet-server-gateway.service"]["active"] == "active"
        assert any("show" in c for c in calls)
        long = {"samples": [{"at": float(i), "cpu": {}, "restarts": {}} for i in range(HISTORY_MAX_SAMPLES + 50)]}
        save_history(histp, long)
        assert len(load_history(histp)["samples"]) <= HISTORY_MAX_SAMPLES
    # nedostupný systemctl = prázdne jednotky, nie pád
    assert collect_once(time.time(), "/nonexistent-dir/x.json", "/nonexistent-dir/h.json",
                        units=[], runner=None)["units"] == {}
    print("surebet.server.tests: OK (fake systemctl, alerty, cpu_pct, ohraničená história)")


if __name__ == "__main__":
    run()
