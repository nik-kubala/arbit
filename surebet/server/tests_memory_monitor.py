"""Offline behaviorálne testy rozšíreného monitora pamäte (`memory` v host-statuse).

Všetky vstupy sú syntetické: tmp `/proc`, tmp cgroup root, tmp dátový koreň a fake
`systemctl`/`journalctl` runner. Žiadny skutočný hostiteľský `/proc`, systemd ani
žurnál sa nečíta a príkazový riadok procesov sa nikdy neotvára.
"""
from __future__ import annotations

import json
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from . import memory_monitor as mm
from . import monitor
from .monitor import (HISTORY_MAX_BYTES, HISTORY_MAX_SAMPLES, MEMORY_STATUS_SAMPLES,
                      build_status, collect_once, load_history, read_psi, read_vmstat,
                      save_history, scan_processes, state_sizes)

INSPECTOR = "surebet-server-inspector.service"
BROWSER = "surebet-server-browser@prematch.service"
GUARD = "surebet-server-collection-guard.service"
DISK = {"total_mb": 1000.0, "free_mb": 900.0, "used_pct": 10.0}


def _proc(root: Path) -> Path:
    proc = root / "proc"
    (proc / "pressure").mkdir(parents=True)
    (proc / "pressure" / "cpu").write_text(
        "some avg10=1.50 avg60=2.00 avg300=3.00 total=100\n"
        "full avg10=0.25 avg60=0.00 avg300=0.00 total=5\n")
    (proc / "pressure" / "memory").write_text(
        "some avg10=2.50 avg60=2.00 avg300=3.00 total=100\n"
        "full avg10=0.50 avg60=0.00 avg300=0.00 total=5\n")
    (proc / "vmstat").write_text("pswpin 11\npswpout 22\n")
    (proc / "meminfo").write_text(
        "MemTotal: 16384000 kB\nMemAvailable: 8192000 kB\n"
        "SwapTotal: 0 kB\nSwapFree: 0 kB\n")
    return proc


def _pid(proc: Path, pid: int, name: str, rss_kb: int | None,
         pss_kb: int | None = None) -> None:
    d = proc / str(pid)
    d.mkdir(parents=True, exist_ok=True)
    (d / "comm").write_text(name + "\n")
    (d / "cmdline").write_text("token=SECRET\x00")     # monitor ho nesmie čítať
    if rss_kb is not None or pss_kb is not None:
        lines = []
        if rss_kb is not None:
            lines.append(f"Rss: {rss_kb} kB")
        if pss_kb is not None:
            lines.append(f"Pss: {pss_kb} kB")
        (d / "smaps_rollup").write_text("\n".join(lines) + "\n")


def _cgroup(root: Path, unit: str, pids: list[int]) -> Path:
    cg = root / "sys" / "fs" / "cgroup" / "system.slice" / unit
    cg.mkdir(parents=True, exist_ok=True)
    (cg / "cgroup.procs").write_text("".join(f"{p}\n" for p in pids))
    for pid in pids:
        d = root / "proc" / str(pid)
        if d.is_dir():
            (d / "cgroup").write_text(f"0::/system.slice/{unit}\n")
    return cg


def _rows_by_pid(rows):
    return {r["pid"]: r for r in rows}


def test_psi_and_swap_parsing() -> None:
    assert read_psi("/neexistuje") == {"cpu": None, "memory": None}
    with tempfile.TemporaryDirectory() as tmp:
        proc_path = _proc(Path(tmp))
        assert read_psi(str(proc_path)) == {"cpu": {"some": 1.5, "full": 0.25},
                                            "memory": {"some": 2.5, "full": 0.5}}
        assert read_vmstat(str(proc_path)) == (11, 22)
        (proc_path / "vmstat").write_text("pswpin -1\npswpout x\n")
        assert read_vmstat(str(proc_path)) == (None, None)
        (proc_path / "pressure" / "cpu").write_text("some avg10=nan total=9\nfull avg10=inf total=1\n")
        assert read_psi(str(proc_path))["cpu"] is None


def test_scan_processes_throttle_bounds_and_cmdline() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        proc = _proc(root)
        _pid(proc, 222, "chrome", 204800, pss_kb=102400)
        _pid(proc, 333, "chrome", 51200, pss_kb=25600)
        _pid(proc, 444, "chrome", 10240, pss_kb=5120)
        _cgroup(root, BROWSER, [222, 333, 444, 999])     # 999 = mŕtvy PID
        rows, at, truncated = scan_processes(str(proc), [BROWSER], 5000.0)
        by_pid = _rows_by_pid(rows)
        assert at == 5000.0 and not truncated, (rows, at, truncated)
        assert set(by_pid) == {222, 333, 444}, rows
        assert by_pid[222] == {"unit": BROWSER, "pid": 222, "name": "chrome",
                               "rss_mb": 200.0, "pss_mb": 100.0}, by_pid[222]
        assert "SECRET" not in json.dumps(rows) and "token=" not in json.dumps(rows)

        # nečitateľný smaps = riadok s null hodnotami, nie vymyslená nula
        _pid(proc, 555, "chrome", None, pss_kb=None)
        (proc / "555").mkdir(exist_ok=True)
        _cgroup(root, BROWSER, [555])
        rows, _, _ = scan_processes(str(proc), [BROWSER], 5010.0)
        row = _rows_by_pid(rows)[555]
        assert row["rss_mb"] is None and row["pss_mb"] is None, row


def test_thread_window_excludes_other_services() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        proc = _proc(root)
        _pid(proc, 10, "python", 2048, 1024)
        current = _cgroup(root, INSPECTOR, [10]) / "pids.current"
        status = proc / "10/status"
        renderers = list(range(20, 38))
        for pid in renderers:
            _pid(proc, pid, "chromium", 1024, 512)
            (proc / str(pid) / "status").write_text("Threads: 2\n")
        browser = _cgroup(root, BROWSER, renderers) / "pids.current"
        browser.write_text("36\n")
        read = Path.read_text
        walk = monitor._proc_pids

        def ordered(directory):
            pids, complete = walk(directory)
            return sorted(pids), complete  # Inspector precedes every Chromium rollup.

        for before, after in ((1, 2), (2, 1)):
            for change in (proc / "37/smaps_rollup", status, None):
                status.write_text(f"Threads: {before}\n")
                current.write_text(f"{before + int(change is None)}\n")
                reads = []

                def on_read(path, *args, **kwargs):
                    text = read(path, *args, **kwargs)
                    reads.append(path)
                    if path == change:
                        status.write_text(f"Threads: {after}\n")
                        current.write_text(f"{after}\n")
                    return text

                totals = {}
                with patch.object(Path, "read_text", on_read), \
                        patch.object(monitor, "_proc_pids", side_effect=ordered) as walks:
                    rows, _, partial = scan_processes(str(proc), [BROWSER, INSPECTOR], 1,
                                                      task_counts={INSPECTOR: before}, totals=totals)
                assert walks.call_count == 1 and len(rows) == 19
                assert totals[BROWSER]["pss_mb"] == 9 and totals[BROWSER]["rss_mb"] == 18
                sample = totals[INSPECTOR]
                assert sample["pids"] == sample["pss_pids"] == 1
                if change == status or change is None:  # late change or missing descendant
                    assert partial and sample["gaps"] == ["tasks"]
                    assert sample["rss_mb"] is sample["pss_mb"] is None
                else:
                    assert not partial and sample["gaps"] == []
                    assert (sample["rss_mb"], sample["pss_mb"]) == (2, 1)
                for pid in [10, *renderers]:
                    for file in ("smaps_rollup", "status"):
                        assert reads.count(proc / str(pid) / file) == 1
                assert reads.count(current) == reads.count(browser) == 1
                # Neither service waits on another service's status or rollup.
                last_rollup = max(i for i, p in enumerate(reads) if p.name == "smaps_rollup")
                browser_reads = [reads.index(proc / str(pid) / "status") for pid in renderers]
                assert last_rollup < reads.index(status) < reads.index(current)
                assert last_rollup < min(browser_reads) <= max(browser_reads) < reads.index(browser)
                assert reads.index(browser) < reads.index(status) or reads.index(current) < min(browser_reads)


def test_earlier_task_count_cannot_be_satisfied_by_late_thread_growth() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        proc = _proc(root)
        for pid in (10, 11):
            _pid(proc, pid, "worker", 2048, 1024)
        group = _cgroup(root, INSPECTOR, [10])
        _cgroup(root, BROWSER, [11])
        (group / "nested").mkdir()
        (group / "nested/cgroup.procs").write_text("99\n")  # missing from the proc walk
        current = group / "pids.current"
        status = proc / "10/status"
        read = Path.read_text

        def grow(path, *args, **kwargs):
            if path == proc / "11/smaps_rollup":
                status.write_text("Threads: 2\n")
                current.unlink(missing_ok=True)
            return read(path, *args, **kwargs)

        for disappears in (False, True):
            status.write_text("Threads: 1\n")
            if disappears:
                current.write_text("2\n")
            totals = {}
            with patch.object(Path, "read_text", grow), \
                    patch.object(monitor, "_proc_pids", return_value=([10, 11], True)):
                scan_processes(str(proc), [INSPECTOR, BROWSER], 1, task_counts={INSPECTOR: 2}, totals=totals)
            assert totals[INSPECTOR]["gaps"] == ["tasks"]
            assert totals[INSPECTOR]["rss_mb"] is totals[INSPECTOR]["pss_mb"] is None


def test_deferred_status_checks_nested_membership_and_pid_identity() -> None:
    child = "worker.service"
    paths = {child: f"/system.slice/{INSPECTOR}/worker"}
    for event in ("stable", "reuse", "move", "exit", "transient", "incoming", "during_status"):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = _proc(root)
            for pid in (10, 11, 12):
                _pid(proc, pid, "worker", 2048, 1024)
                (proc / str(pid) / "status").write_text("Threads: 1\n")
            parent = _cgroup(root, INSPECTOR, [10])
            (parent / "pids.current").write_text("2\n")
            (parent / "worker").mkdir()
            (parent / "worker/pids.current").write_text("1\n")
            _cgroup(root, BROWSER, [12])
            member = proc / "11"
            original = f"0::{paths[child]}/sub\n"
            (member / "cgroup").write_text(original)
            read = Path.read_text

            def on_read(path, *args, **kwargs):
                text = read(path, *args, **kwargs)
                if path == member / "smaps_rollup" and event == "transient":
                    (member / "cgroup").write_text("0::/outside\n")
                if path == member / "status" and event == "during_status":
                    (member / "cgroup").write_text("0::/outside\n")
                if path == proc / "12/smaps_rollup":
                    if event in ("reuse", "exit"):
                        member.rename(root / "gone")
                        if event == "reuse":
                            member.mkdir()
                            (member / "cgroup").write_text(original)
                            (member / "status").write_text("Threads: 1\n")
                    elif event in ("move", "transient"):
                        (member / "cgroup").write_text(original if event == "transient" else "0::/outside\n")
                    elif event == "incoming":
                        # The receiving subgroup is invisible to the direct membership check.
                        (member / "cgroup").write_text(f"0::/system.slice/{BROWSER}/renderer\n")
                return text

            totals = {}
            with patch.object(Path, "read_text", on_read), \
                    patch.object(monitor, "_proc_pids", return_value=([10, 11, 12], True)):
                rows, _, partial = scan_processes(str(proc), [INSPECTOR, child, BROWSER], 1,
                                                  paths, totals=totals)
            if event == "incoming":
                assert totals[BROWSER]["gaps"] == ["changed"]
                assert totals[BROWSER]["rss_mb"] is totals[BROWSER]["pss_mb"] is None
            else:
                assert totals[BROWSER]["pss_mb"] == 1
            if event == "stable":
                assert not partial and len(rows) == 3
                assert totals[INSPECTOR]["pss_mb"] == totals[child]["pss_mb"] == 1
            else:
                assert partial and {row["pid"] for row in rows} == {10, 12}
                for unit in (INSPECTOR, child):
                    assert totals[unit]["gaps"] and totals[unit]["rss_mb"] is totals[unit]["pss_mb"] is None


def test_cgroup_recheck_distinguishes_unknown_membership_from_exit_and_move() -> None:
    for recheck in (2, 3):  # after rollup, then after deferred status
        for event, gaps in (("exit", []), ("move", ["changed"]), ("denied", ["proc"]),
                            ("denied-v1", ["proc"])):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                proc = _proc(root)
                _pid(proc, 10, "python", 1024, 512)
                _pid(proc, 20, "chromium", 2048, 1024)
                inspector = _cgroup(root, INSPECTOR, [10])
                _cgroup(root, BROWSER, [20])
                units = [INSPECTOR, BROWSER]
                counts = {}
                if event == "denied-v1":
                    for pid, unit in ((10, INSPECTOR), (20, BROWSER)):
                        (proc / str(pid) / "cgroup").write_text(f"1:name=systemd:/system.slice/{unit}\n")
                    counts[BROWSER] = 1  # Earlier TasksCurrent cannot rule out a new arrival.
                else:
                    (inspector / "pids.current").write_text("1\n")
                    _pid(proc, 30, "worker", 0, 0)
                    (_cgroup(root, GUARD, [30]) / "pids.current").write_text("1\n")
                    (_cgroup(root, "empty.service", []) / "pids.current").write_text("0\n")
                    units.extend([GUARD, "empty.service"])
                read = Path.read_text
                reads = 0

                def on_read(path, *args, **kwargs):
                    nonlocal reads
                    if path == proc / "10/cgroup":
                        reads += 1
                        if reads == recheck:
                            (inspector / "cgroup.procs").write_text("")
                            if event == "exit":
                                path.parent.rename(root / "gone")
                            elif event == "move":
                                path.write_text(f"0::/system.slice/{BROWSER}/renderer\n")
                            else:
                                raise PermissionError
                    return read(path, *args, **kwargs)

                totals = {}
                with patch.object(Path, "read_text", on_read):
                    rows, _, partial = scan_processes(str(proc), units, 1, task_counts=counts, totals=totals)
                assert partial and 10 not in _rows_by_pid(rows)
                sample = totals[BROWSER]
                assert sample["gaps"] == gaps, (recheck, event, sample)
                assert (sample["rss_mb"], sample["pss_mb"]) == ((None, None) if gaps else (2, 1))
                if event != "denied-v1":
                    assert totals[GUARD]["rss_mb"] == totals[GUARD]["pss_mb"] == 0
                    assert "empty.service" not in totals


def test_guard_journal_and_approval() -> None:
    tz = timezone(timedelta(hours=1))
    at = datetime(2026, 12, 10, 13, 35, 0, tzinfo=tz).timestamp()
    text = ("2026-12-10T13:30:00+01:00 host python3[1]: Zdroje hostiteľa OK\n"
            "2026-12-10T13:35:00+01:00 host python3[1]: STOP prevádzkového zberu: "
            "MemAvailable 7.98 GiB < 8 GiB\n")
    got_at, reason = mm.parse_guard_journal(text)
    assert reason == "MemAvailable 7.98 GiB < 8 GiB", reason
    assert got_at == at, (got_at, at)
    assert mm.parse_guard_journal("nič tu STOP nie je\n") == (None, None)

    calls: list[list[str]] = []

    def denied(argv):
        calls.append(argv)
        raise OSError("permission denied")

    assert mm.read_guard_journal(runner=denied) == (None, None)   # neznáme zostáva neznáme
    assert calls and mm.GUARD_UNIT in calls[0] and "-n" in calls[0], calls

    with tempfile.TemporaryDirectory() as tmp:
        approval = Path(tmp) / "live-approved"
        assert mm.approved_state(approval) is False
        approval.touch()
        assert mm.approved_state(approval) is True
        info = mm.guard_info({GUARD: {"ActiveState": "failed", "SubState": "failed"}},
                             approval_path=approval, last_stop_at=at, last_stop_reason=reason)
        assert info == {"state": "failed", "approved": True,
                        "last_stop_at": at, "last_stop_reason": reason}, info
        assert mm.guard_info({}, approval_path=Path(tmp) / "chýba")["state"] == "unknown"


def test_state_sizes_stat_only() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for rel, size in (("arb-history/arb_history.sqlite3", 100),
                          ("arb-history/arb_history.sqlite3-wal", 10),
                          ("identity/match_registry.sqlite3", 200),
                          ("inspector/history/collection-quality.sqlite", 50),
                          ("inspector/history/FortunaSK.sqlite", 70),
                          ("inde/úplne-iné.sqlite", 555)):
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"x" * size)
        got = state_sizes(str(root))
        by_label = {r["label"]: r["bytes"] for r in got}
        assert by_label["arb_history"] == 110, by_label          # hlavný + WAL
        assert by_label["match_registry"] == 200, by_label
        assert by_label["collection_quality"] == 50, by_label
        assert by_label["FortunaSK"] == 70, by_label
        assert by_label["Tipos"] is None, by_label               # chýbajúci súbor = null
        assert all(set(r) == {"label", "bytes"} for r in got), got


def _trend_sample(at: float, rss: dict) -> dict:
    return {"at": at, "rss": rss}


def test_growth_rules() -> None:
    key = f"{INSPECTOR}#4242"
    series = [_trend_sample(t, {key: v}) for t, v in
              ((0.0, 100.0), (60.0, 200.0), (120.0, 300.0), (180.0, 400.0), (240.0, 500.0))]
    rows = mm.compute_growth(series)
    assert rows == [{"unit": INSPECTOR, "pid": 4242, "from_mb": 100.0,
                     "to_mb": 500.0, "since": 0.0}], rows

    fluctuating = [_trend_sample(t, {key: v}) for t, v in
                   ((0.0, 100.0), (60.0, 500.0), (120.0, 120.0), (180.0, 480.0), (240.0, 150.0))]
    assert mm.compute_growth(fluctuating) == []          # polovica krokov nadol ≠ udržaný trend

    short = [_trend_sample(t, {key: 100.0 + 100 * t}) for t in (0.0, 10.0, 20.0, 30.0)]
    assert mm.compute_growth(short) == []                # rozpätie < 180 s

    small = [_trend_sample(t, {key: v}) for t, v in
             ((0.0, 100.0), (80.0, 110.0), (160.0, 120.0), (240.0, 140.0))]
    assert mm.compute_growth(small) == []                # delta < 50 MB

    restarted = series[:-1] + [_trend_sample(240.0, {f"{INSPECTOR}#9999": 500.0})]
    assert mm.compute_growth(restarted) == []            # iný PID = iný proces


def _props(mem_bytes=52_428_800, pid=4242, active="active", enter=""):
    return {"MemoryCurrent": mem_bytes, "MemoryPeak": 62_914_560,
            "MemoryMax": 536_870_912, "CPUUsageNSec": 1_000_000_000,
            "NRestarts": 0, "ActiveState": active, "SubState": "running",
            "MainPID": pid, "ActiveEnterTimestamp": enter, "TasksCurrent": 1}


def _explicit(**over):
    base = {"psi": {"cpu": {"some": 1.5, "full": 0.25}, "memory": {"some": 2.5, "full": 0.5}},
            "swap_counters": (11, 22),
            "processes": [{"unit": INSPECTOR, "pid": 4242, "name": "python",
                           "rss_mb": 500.0, "pss_mb": 450.0}],
            "processes_at": 123.0,
            "guard": {"state": "active", "approved": True,
                      "last_stop_at": None, "last_stop_reason": None},
            "sizes": [{"label": "arb_history", "bytes": 100}]}
    base.update(over)
    return base


def test_build_status_memory_contract() -> None:
    now = 10_000.0
    key = f"{INSPECTOR}#4242"
    hist = {"samples": [{"at": now - 240 + 60 * i, "available_mb": 8000,
                         "units_mb": {INSPECTOR: 50.0}, "rss": {key: 100.0 + 100.0 * i},
                         "swap_in": 11, "swap_out": 22, "cpu": {}, "restarts": {}}
                        for i in range(4)]}
    status, _ = build_status(now, {INSPECTOR: _props()}, hist,
                             meminfo={"MemTotal": 16000, "MemAvailable": 8000,
                                      "SwapTotal": 0, "SwapFree": 0},
                             load=[0.0, 0.0, 0.0], disk=DISK, **_explicit())
    mem = status["memory"]
    assert mem["available_mb"] == 8000.0, mem
    assert mem["psi"] == {"cpu": {"some": 1.5, "full": 0.25},
                          "memory": {"some": 2.5, "full": 0.5}}, mem
    assert mem["swap"]["in_pages"] == 11 and mem["swap"]["out_pages"] == 22, mem["swap"]
    assert all(set(r) == {"unit", "pid", "name", "rss_mb", "pss_mb"}
               for r in mem["processes"]), mem["processes"]
    assert mem["guard"] == {"state": "active", "approved": True,
                            "last_stop_at": None, "last_stop_reason": None}, mem["guard"]
    assert mem["sizes"] == [{"label": "arb_history", "bytes": 100}], mem["sizes"]
    assert mem["processes_at"] == 123.0, mem
    assert mem["growth"] == [{"unit": INSPECTOR, "pid": 4242, "from_mb": 100.0,
                              "to_mb": 500.0, "since": now - 240}], mem["growth"]

    last = mem["samples"][-1]
    assert set(last) == {"at", "available_mb", "units", "swap_in_pages", "swap_out_pages"}, last
    assert last == {"at": now, "available_mb": 8000.0, "units": {INSPECTOR: 50.0},
                    "swap_in_pages": 11, "swap_out_pages": 22}, last
    saved = hist["samples"][-1]
    assert saved["rss"] == {key: 500.0} and saved["swap_in"] == 11, saved

    many = {"samples": [{"at": 1000.0 + 15 * i, "available_mb": 1, "units_mb": {},
                         "rss": {}, "swap_in": 0, "swap_out": 0, "cpu": {}, "restarts": {}}
                        for i in range(300)]}
    status, _ = build_status(now, {}, many, meminfo={}, load=[0, 0, 0], disk=DISK,
                             **_explicit(processes=[], processes_at=None))
    assert len(status["memory"]["samples"]) == MEMORY_STATUS_SAMPLES, len(status["memory"]["samples"])


def test_build_status_unknowns_are_null_not_zero() -> None:
    status, _ = build_status(2000.0, {}, {"samples": []}, meminfo={}, load=[0, 0, 0],
                             disk=DISK,
                             psi={"cpu": None, "memory": None},
                             swap_counters=(None, None), processes=[], processes_at=None,
                             guard={"state": "unknown", "approved": None,
                                    "last_stop_at": None, "last_stop_reason": None},
                             sizes=[])
    mem = status["memory"]
    assert mem["available_mb"] is None and mem["samples"][-1]["available_mb"] is None, mem
    assert mem["swap"]["in_pages"] is None and mem["swap"]["out_pages"] is None, mem["swap"]
    assert mem["psi"]["cpu"] is None, mem
    assert mem["guard"]["approved"] is None, mem


def test_history_bounds_and_guard_meta() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = str(Path(tmp) / "history.json")
        hist = {"samples": [{"at": float(i), "available_mb": 1, "units_mb": {},
                             "rss": {}, "swap_in": 0, "swap_out": 0, "cpu": {}, "restarts": {}}
                            for i in range(HISTORY_MAX_SAMPLES + 40)],
                "guard_stop_reason": "MemAvailable 7.98 GiB < 8 GiB",
                "processes_at": 42.0}
        save_history(path, hist)
        assert Path(path).stat().st_size <= HISTORY_MAX_BYTES
        loaded = load_history(path)
        assert len(loaded["samples"]) <= HISTORY_MAX_SAMPLES, len(loaded["samples"])
        assert loaded["guard_stop_reason"].startswith("MemAvailable"), loaded.get("guard_stop_reason")
        assert loaded["processes_at"] == 42.0, loaded.get("processes_at")


def _show(unit: str, pid: int, active="active") -> str:
    return (f"MemoryCurrent=209715200\nMemoryPeak=209715200\nMemoryMax=536870912\n"
            f"CPUUsageNSec=1000000000\nNRestarts=0\nActiveState={active}\nSubState=running\n"
            f"MainPID={pid}\nControlGroup=/system.slice/{unit}\n"
            f"ActiveEnterTimestamp=\nTasksCurrent=3\n")


def test_collect_once_end_to_end_tmp() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        proc = _proc(root)
        _pid(proc, 111, "python3", 102400, pss_kb=51200)
        _pid(proc, 222, "chrome", 204800, pss_kb=102400)
        _pid(proc, 333, "chrome", 51200, pss_kb=25600)
        _cgroup(root, BROWSER, [222, 333])
        approval = root / "run" / "live-approved"
        approval.parent.mkdir(parents=True)
        approval.touch()
        arb = root / "data" / "arb-history" / "arb_history.sqlite3"
        arb.parent.mkdir(parents=True)
        arb.write_bytes(b"x" * 123)

        def runner(argv):
            if argv[:2] == ["systemctl", "show"]:
                unit = argv[2]
                pid = 222 if unit == BROWSER else 111
                return _show(unit, pid, active="failed" if unit == GUARD else "active")
            return ""

        journal_calls: list[list[str]] = []

        def journal(argv):
            journal_calls.append(argv)
            return ("2026-12-10T13:35:00+01:00 host python3[1]: STOP prevádzkového zberu: "
                    "MemAvailable 7.98 GiB < 8 GiB\n")

        out, histp = str(root / "status.json"), str(root / "history.json")
        kw = dict(proc_root=str(proc), state_dir=str(root / "data"),
                  approval_path=str(approval), journal_runner=journal)
        units = [BROWSER, GUARD]
        status = collect_once(5000.0, out, histp, units=units, runner=runner, **kw)
        mem = status["memory"]
        by_pid = _rows_by_pid(mem["processes"])
        assert by_pid[222]["rss_mb"] == 200.0 and by_pid[222]["pss_mb"] == 100.0, mem["processes"]
        assert by_pid[333]["pss_mb"] == 25.0, mem["processes"]
        assert mem["guard"]["state"] == "failed" and mem["guard"]["approved"] is True, mem["guard"]
        assert mem["guard"]["last_stop_reason"] == "MemAvailable 7.98 GiB < 8 GiB", mem["guard"]
        assert mem["guard"]["last_stop_at"] is not None
        assert {"label": "arb_history", "bytes": 123} in mem["sizes"], mem["sizes"]
        assert mem["samples"][-1]["swap_in_pages"] == 11 and mem["samples"][-1]["available_mb"] == 8000.0
        assert mem["psi"]["cpu"] == {"some": 1.5, "full": 0.25}, mem["psi"]
        assert "SECRET" not in Path(out).read_text() and "token=" not in Path(out).read_text()
        assert json.loads(Path(out).read_text())["memory"]["swap"]["in_pages"] == 11

        # +15 s: procesy/PSS sa nečítajú znova (throttle 60 s), žurnál znova po 300 s
        status = collect_once(5015.0, out, histp, units=units, runner=runner, **kw)
        mem = status["memory"]
        assert mem["processes_at"] == 5000.0, mem
        assert _rows_by_pid(mem["processes"])[222]["pss_mb"] == 100.0, mem["processes"]
        assert len(journal_calls) == 1, journal_calls
        assert mem["guard"]["last_stop_reason"] == "MemAvailable 7.98 GiB < 8 GiB", mem["guard"]

        for step in range(2, 18):
            if step % 4 == 0:
                (proc / "222" / "smaps_rollup").write_text(
                    f"Rss: {(200 + 50 * (step // 4)) * 1024} kB\nPss: 102400 kB\n")
            status = collect_once(5000.0 + 15.0 * step, out, histp, units=units, runner=runner, **kw)
        assert status["memory"]["growth"] == [{"unit": BROWSER, "pid": 222,
                                                  "from_mb": 200.0, "to_mb": 400.0, "since": 5000.0}]
        (proc / "222" / "cgroup").write_text("0::/user.slice\n")
        status = collect_once(5300.0, out, histp, units=units, runner=runner, **kw)
        assert not status["memory"]["growth"]


def run() -> None:
    test_psi_and_swap_parsing()
    test_scan_processes_throttle_bounds_and_cmdline()
    test_thread_window_excludes_other_services()
    test_earlier_task_count_cannot_be_satisfied_by_late_thread_growth()
    test_deferred_status_checks_nested_membership_and_pid_identity()
    test_cgroup_recheck_distinguishes_unknown_membership_from_exit_and_move()
    test_guard_journal_and_approval()
    test_state_sizes_stat_only()
    test_growth_rules()
    test_build_status_memory_contract()
    test_build_status_unknowns_are_null_not_zero()
    test_history_bounds_and_guard_meta()
    test_collect_once_end_to_end_tmp()
    print("surebet.server.tests_memory_monitor: OK (PSI/swap, procesy+PSS throttle, guard/žurnál, "
          "veľkosti, growth, ohraničená história)")


if __name__ == "__main__":
    run()
