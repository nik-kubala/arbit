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


def test_collection_headroom() -> None:
    import contextlib
    import io
    from unittest.mock import MagicMock, patch

    from . import collection_guard as guard

    with tempfile.TemporaryDirectory() as tmp:
        proc = Path(tmp)
        approval = proc / "approved"
        (proc / "pressure").mkdir()

        def sample(cpu=29.99, mem=2.99, ram=8 * 1024**2, swap=42):
            (proc / "meminfo").write_text(f"MemAvailable: {ram} kB\n")
            (proc / "vmstat").write_text(f"pswpout {swap}\n")
            for resource, value in (("cpu", cpu), ("memory", mem)):
                (proc / "pressure" / resource).write_text(f"some avg10={value} avg60=0.00 avg300=0.00 total=0\n")
            return guard.read_sample(proc)

        def run_guard(samples, args=(), approved=True):
            if approved:
                approval.touch()
            else:
                approval.unlink(missing_ok=True)
            out = io.StringIO()
            wire = MagicMock()
            with contextlib.redirect_stderr(out), contextlib.redirect_stdout(out), \
                    patch.object(guard, "APPROVAL", approval), patch.object(guard.sys, "argv", ["guard", *args]), \
                    patch.dict(guard.os.environ, {"NOTIFY_SOCKET": "/unused"}), \
                    patch.object(guard, "read_sample", side_effect=samples), \
                    patch.object(guard.time, "sleep") as sleep, patch.object(guard.socket, "socket", return_value=wire):
                result = guard.main()
            return result, out.getvalue(), [call.args[0] for call in sleep.call_args_list], \
                [call.args[0] for call in wire.__enter__.return_value.sendall.call_args_list]

        healthy = sample()
        cpu = sample(cpu=30)
        mem = sample(mem=3)
        for pressure, count, reason in ((cpu, 6, "CPU PSI"), (mem, 3, "memory PSI")):
            # Štartová vzorka sa počíta; po zdravej sa celý súvislý interval meria odznova.
            status, log, sleeps, pings = run_guard([pressure] * (count - 1) + [healthy] + [pressure] * count)
            assert status == 1 and reason in log
            assert sleeps == [3] * (2 * count - 1)
            assert pings == [b"READY=1\nWATCHDOG=1"] + [b"WATCHDOG=1"] * (len(sleeps) - 1)
            assert run_guard([pressure], ("--check",), approved=False)[0] == 0

        for unsafe, reason in ((sample(cpu=40), "CPU PSI"), (sample(mem=5), "memory PSI"),
                               (sample(ram=8 * 1024**2 - 1), "MemAvailable")):
            for args in ((), ("--check",)):
                status, log, sleeps, pings = run_guard([unsafe], args)
                assert status == 1 and reason in log and not sleeps and not pings
            status, log, sleeps, _ = run_guard([healthy, unsafe])
            assert status == 1 and reason in log and sleeps == [3]
        assert "swap-out" in run_guard([healthy, sample(swap=43)])[1]
        assert run_guard([healthy], ("--check",), approved=False)[0] == 0
        status, log, sleeps, pings = run_guard([healthy], approved=False)
        assert status == 1 and "chýba schválenie" in log and not sleeps and not pings
        assert not approval.exists()

        for path, invalid in (("pressure/cpu", "some avg10=nan"), ("pressure/memory", "some avg10=inf"),
                              ("meminfo", "MemTotal: 33554432 kB"), ("vmstat", "pswpout -1")):
            def unreadable():
                sample()
                (proc / path).write_text(invalid)
                return guard.read_sample(proc)

            try:
                unreadable()
            except ValueError as exc:
                assert run_guard([exc], ("--check",))[0] == 1
                assert run_guard([healthy, exc])[0] == 1
            else:
                raise AssertionError(f"neplatná metrika {path} musí zablokovať zber")
        sample()
        (proc / "pressure" / "memory").unlink()
        try:
            guard.read_sample(proc)
        except OSError as exc:
            assert run_guard([exc])[0] == 1
            assert run_guard([healthy, exc])[0] == 1
        else:
            raise AssertionError("chýbajúca metrika musí zablokovať zber")


def test_native_access_stop() -> None:
    from unittest.mock import patch

    from ..ingestion.transport.http import PoliteHTTP

    class Session:
        headers = {}

        def __init__(self, status):
            self.status_code = status
            self.calls = 0

        def get(self, *args, **kwargs):
            self.calls += 1
            return self

    with tempfile.TemporaryDirectory() as tmp:
        for status in (401, 403, 429):
            marker = Path(tmp) / f"stop-{status}"
            with patch.dict("os.environ", {"SUREBET_NATIVE_STOP_FILE": str(marker)}):
                pm, live = Session(status), Session(200)
                make = lambda session, lane: PoliteHTTP("http://127.0.0.1", {}, "test", lane=lane,
                                                        session=session, rate_wait=lambda *_: None)
                client, other_lane = make(pm, "prematch"), make(live, "live")
                assert client.get("/").error == "blocked"
                assert f"HTTP {status}" in marker.read_text()
                assert client.get("/").error == "blocked" and pm.calls == 1
                assert other_lane.get("/").error == "blocked" and live.calls == 0
                assert make(live, "prematch").get("/").error == "blocked" and live.calls == 0



def run() -> None:
    test_collection_headroom()
    test_native_access_stop()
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
