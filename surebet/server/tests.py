"""Offline testy monitora: fake systemctl, bez systemd — beží aj na macOS."""
from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path

from .monitor import (HISTORY_MAX_BYTES, HISTORY_MAX_SAMPLES, PROCESS_MAX_PER_UNIT,
                      PROCESS_MAX_ROWS, build_status, collect_once, load_history,
                      parse_systemctl_show, read_memory_events, read_psi, read_vmstat,
                      save_history, scan_processes, state_sizes)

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

        def sample(cpu=41.99, mem=2.99, ram=8 * 1024**2, swap=42):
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
                    patch.object(guard, "APPROVAL", approval), patch.object(guard, "EXEC_ACTIVE", marker), \
                    patch.object(guard.sys, "argv", ["guard", *args]), \
                    patch.dict(guard.os.environ, {"NOTIFY_SOCKET": "/unused"}), \
                    patch.object(guard, "read_sample", side_effect=samples), \
                    patch.object(guard.time, "sleep") as sleep, patch.object(guard.socket, "socket", return_value=wire):
                result = guard.main()
            return result, out.getvalue(), [call.args[0] for call in sleep.call_args_list], \
                [call.args[0] for call in wire.__enter__.return_value.sendall.call_args_list]

        healthy = sample()
        marker = proc / "active"
        marker.symlink_to(f"/proc/{guard.os.getpid()}/task")
        assert run_guard([healthy], ("--check",))[0] == 0
        assert marker.is_symlink()
        assert run_guard([healthy, sample(ram=8 * 1024**2 - 1)])[0] == 1
        assert not marker.is_symlink(), "Guard STOP musí uzavrieť prijímanie ešte pred ukončením."
        marker.symlink_to("/proc/1/task")
        assert run_guard([healthy, OSError()])[0] == 1
        assert marker.is_symlink(), "Cudziu generáciu nesmie odstrániť."
        cpu = sample(cpu=42)
        mem = sample(mem=3)
        for pressure, count, reason in ((cpu, 8, "CPU PSI"), (mem, 3, "memory PSI")):
            # Štartová vzorka sa počíta; po zdravej sa celý súvislý interval meria odznova.
            status, log, sleeps, pings = run_guard([pressure] * (count - 1) + [healthy] + [pressure] * count)
            assert status == 1 and reason in log
            assert sleeps == [3] * (2 * count - 1)
            assert pings == [b"READY=1\nWATCHDOG=1"] + [b"WATCHDOG=1"] * (len(sleeps) - 1)
            assert run_guard([pressure], ("--check",), approved=False)[0] == 0

        for unsafe, reason in ((sample(cpu=60), "CPU PSI"), (sample(mem=5), "memory PSI"),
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
                              ("meminfo", "MemTotal: 33554432 kB"), ("vmstat", "pswpout -1"),
                              ("meminfo", "MemAvailable: 9999999 B"),
                              ("meminfo", "MemAvailable: 9999999 kB\nMemAvailable: 2 kB"),
                              ("pressure/cpu", "some avg10=1 avg10=99")):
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


def _fake_proc(tmp: str) -> Path:
    """Mini /proc: dve jednotky, 3 procesy, 1 nečitateľný smaps, 1 symlink-escape."""
    root = Path(tmp) / "proc"
    (root / "pressure").mkdir(parents=True)
    (root / "pressure" / "cpu").write_text(
        "some avg10=12.50 avg60=9.00 avg300=1.00 total=1000\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n")
    (root / "pressure" / "memory").write_text(
        "some avg10=3.25 avg60=2.00 avg300=0.50 total=2000\nfull avg10=1.50 avg60=0.00 avg300=0.00 total=10\n")
    (root / "vmstat").write_text("pswpin 100\npswpout 250\n")
    units = {
        "surebet-server-gateway.service": (101, "chrome", 2048 * 1024, 1024 * 1024),
        "surebet-server-inspector.service": (202, "python3", 4096 * 1024, 3072 * 1024),
    }
    for unit, (pid, comm, rss_kb, pss_kb) in units.items():
        pdir = root / str(pid)
        (pdir / "cgroup").parent.mkdir(parents=True, exist_ok=True)
        (pdir / "cgroup").write_text(f"0::/system.slice/{unit}\n")
        (pdir / "comm").write_text(f"{comm}\n")
        cgdir = Path(tmp) / "sys" / "fs" / "cgroup" / "system.slice" / unit
        cgdir.mkdir(parents=True, exist_ok=True)
        (cgdir / "memory.events").write_text("low 0\nhigh 2\nmax 3\noom 1\noom_kill 1\noom_group_kill 0\n")
        (cgdir / "cgroup.procs").write_text(f"{pid}\n")
        (pdir / "smaps_rollup").write_text(f"Rss: {rss_kb} kB\nPss: {pss_kb} kB\n")
    # tretí proces: smaps nečitateľný (iný užívateľ) — riadok s null, nie pád ani vynechanie
    pdir = root / "303"
    (pdir / "cgroup").parent.mkdir(parents=True, exist_ok=True)
    (pdir / "cgroup").write_text("0::/system.slice/surebet-server-gateway.service\n")
    (pdir / "comm").write_text("chrome\n")
    gdir = Path(tmp) / "sys" / "fs" / "cgroup" / "system.slice" / "surebet-server-gateway.service"
    (gdir / "cgroup.procs").write_text("101\n303\n")
    # (303 nemá smaps_rollup ⇒ cesta null hodnôt)
    return root


def test_memory_metrics() -> None:
    """PSI/vmstat/events parsers + bounded sken + delty + sizes. Deterministické, offline."""
    with tempfile.TemporaryDirectory() as tmp:
        root = _fake_proc(tmp)
        psi = read_psi(str(root))
        assert psi == {"cpu": {"some": 12.5, "full": 0.0}, "memory": {"some": 3.25, "full": 1.5}}, psi
        assert read_psi(str(Path(tmp) / "chýba")) == {"cpu": None, "memory": None}
        assert read_vmstat(str(root)) == (100, 250)
        ev = read_memory_events(str(root), "surebet-server-gateway.service")
        assert ev == {"low": 0, "high": 2, "max": 3, "oom": 1, "oom_kill": 1, "oom_group_kill": 0}, ev
        assert read_memory_events(str(root), "nope.service") is None

        rows, at, truncated = scan_processes(str(root), ["surebet-server-gateway.service",
                                              "surebet-server-inspector.service"], now=5000.0)
        assert truncated is False, truncated
        assert at == 5000.0, at
        by_pid = {r["pid"]: r for r in rows}
        assert set(by_pid) == {101, 202, 303}, rows
        assert by_pid[101] == {"unit": "surebet-server-gateway.service", "pid": 101, "name": "chrome",
                               "rss_mb": 2048.0, "pss_mb": 1024.0}, by_pid[101]
        assert by_pid[202]["rss_mb"] == 4096.0 and by_pid[202]["pss_mb"] == 3072.0, by_pid[202]
        assert by_pid[303]["rss_mb"] is None and by_pid[303]["pss_mb"] is None, by_pid[303]
        assert len(rows) <= PROCESS_MAX_ROWS

        # sizes: pevné cesty, WAL+SHM, null pri chýbajúcom, symlink-escape = null
        state = Path(tmp) / "state"
        (state / "identity").mkdir(parents=True)
        (state / "arb-history").mkdir(parents=True, exist_ok=True)
        (state / "inspector" / "history").mkdir(parents=True, exist_ok=True)
        reg = state / "identity" / "match_registry.sqlite3"
        reg.write_bytes(b"x" * 100)
        (state / "identity" / "match_registry.sqlite3-wal").write_bytes(b"y" * 23)
        wave = state / "identity" / "match_registry.wave2b.sqlite3"
        wave.write_bytes(b"z" * 7)
        arb = state / "arb-history" / "arb_history.sqlite3"
        arb.write_bytes(b"a" * 50)
        (state / "inspector" / "history" / "collection-quality.sqlite").write_bytes(b"q" * 10)
        (state / "inspector" / "history" / "FortunaSK.sqlite").write_bytes(b"f" * 11)
        sizes = {s["label"]: s["bytes"] for s in state_sizes(str(state))}
        assert sizes["match_registry"] == 123, sizes
        assert sizes["match_registry_wave2b"] == 7, sizes
        assert sizes["arb_history"] == 50 and sizes["collection_quality"] == 10, sizes
        assert sizes["FortunaSK"] == 11 and sizes["NikeSK"] is None, sizes
        # escape: symlink z identity von
        outside = Path(tmp) / "outside.sqlite3"
        outside.write_bytes(b"o" * 999)
        esc = state / "identity" / "match_registry.wave2b.sqlite3"
        esc.unlink()
        esc.symlink_to(outside)
        sizes2 = {s["label"]: s["bytes"] for s in state_sizes(str(state))}
        assert sizes2["match_registry_wave2b"] is None, sizes2


def test_memory_deltas_and_throttle() -> None:
    """Swap reset = interval null (kumulatívne ostávajú); rast len pri kontinuite."""
    meminfo = {"MemTotal": 16000, "MemAvailable": 8000, "SwapTotal": 0, "SwapFree": 0}
    disk = {"total_mb": 1000.0, "free_mb": 900.0, "used_pct": 10.0}
    hist: dict = {"samples": [], "swap": {"in": 100, "out": 250}, "swap_at": 1000.0,
                  "processes": [], "processes_at": None}
    raw = {"u.service": {**parse_systemctl_show(FAKE_SHOW), "MemoryCurrent": 104857600}}
    status, _ = build_status(1015.0, raw, hist, meminfo=meminfo, load=[0, 0, 0], disk=disk,
                             psi={"cpu": {"some": 12.5, "full": 0.0}, "memory": {"some": 3.25, "full": 1.5}},
                             swap_counters=(130, 400),
                             processes=[{"unit": "u.service", "pid": 7, "name": "python3",
                                         "rss_mb": 100.0, "pss_mb": 90.0}], processes_at=1015.0)
    mem = status["memory"]
    assert mem["psi"]["cpu"] == {"some": 12.5, "full": 0.0}, mem
    assert mem["swap"]["in_pages"] == 130 and mem["swap"]["out_pages"] == 400, mem
    assert mem["swap"]["interval_in_pages"] == 30 and mem["swap"]["interval_out_pages"] == 150, mem
    assert mem["swap"]["interval_s"] == 15.0, mem
    assert mem["processes"][0]["name"] == "python3" and mem["processes_at"] == 1015.0, mem
    assert hist["swap"] == {"in": 130, "out": 400}, hist
    # --- reset (reboot): interval neznámy, absolútne hodnoty platia ---
    status2, _ = build_status(1030.0, raw, hist, meminfo=meminfo, load=[0, 0, 0], disk=disk,
                              psi={"cpu": None, "memory": None}, swap_counters=(5, 9),
                              processes=[], processes_at=None)
    m2 = status2["memory"]
    assert m2["swap"]["in_pages"] == 5 and m2["swap"]["interval_in_pages"] is None, m2
    assert m2["swap"]["interval_s"] is None and m2["psi"] == {"cpu": None, "memory": None}, m2
    # kontinuita procesov: prázdny zoznam pri throttle = držíme posledné známe
    assert m2["processes"] == mem["processes"] and m2["processes_at"] == 1015.0, m2
    assert hist["samples"][-1]["units_mb"] == {"u.service": 100.0}, hist
    assert m2["growth"] == [], m2



def run() -> None:
    test_collection_headroom()
    test_native_access_stop()
    test_memory_metrics()
    test_memory_deltas_and_throttle()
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
