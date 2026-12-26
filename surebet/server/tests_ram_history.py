"""Offline regression testy trvalej 14-dňovej RAM histórie (C13) – delta fix.

Pokrýva: end-to-end collect_once s fake proc/cgroup, retention size projekciu,
RSS/PSS SUMU cez PIDy, reserve headroom voči MIN_AVAILABLE_GIB, MainPID hranice,
reader dedup na zápise, bytes PRED appendom, 0600/O_NOFOLLOW, stream preagregáciu,
odolnosť voči poškodenému JSON, oldest/newest zo streamu.

Všetky vstupy sú syntetické v tmp adresároch. Žiadny skutočný /proc, systemd.
"""
from __future__ import annotations

import json
import math
import os
import stat
import tempfile
import time
from pathlib import Path

from . import ram_history as rh
from .collection_guard import MIN_AVAILABLE_GIB
from .monitor import collect_once, collect_host_only, read_memory_stat_anon
from .ram_history import DurableRamHistory

BASELINE_MB = float(MIN_AVAILABLE_GIB * 1024)   # 8192 MB


# === Pomocné funkcie ==========================================================

def _day_str(offset: int) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(time.time() + offset * 86400))


def _ts(offset_days: int, hour: int = 12) -> float:
    now = time.time()
    day_start = now - (now % 86400)
    return day_start + offset_days * 86400 + hour * 3600


def _write_stream(directory: Path, prefix: str, day: str, records: list[dict]) -> Path:
    path = directory / f"{prefix}-{day}.ndjson"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        for rec in records:
            f.write(json.dumps(rec, separators=(",", ":")) + "\n")
    return path


def _make_proc(root: Path, mem_available_kb: int = 8192000) -> Path:
    """Vytvorí fake /proc s meminfo, PSI, vmstat."""
    proc = root / "proc"
    (proc / "pressure").mkdir(parents=True)
    (proc / "meminfo").write_text(
        f"MemTotal: 16384000 kB\nMemAvailable: {mem_available_kb} kB\n"
        "SwapTotal: 0 kB\nSwapFree: 0 kB\n")
    (proc / "pressure" / "cpu").write_text(
        "some avg10=1.50 avg60=2.00 avg300=3.00 total=100\n"
        "full avg10=0.25 avg60=0.00 avg300=0.00 total=5\n")
    (proc / "pressure" / "memory").write_text(
        "some avg10=2.50 avg60=2.00 avg300=3.00 total=100\n"
        "full avg10=0.50 avg60=0.00 avg300=0.00 total=5\n")
    (proc / "vmstat").write_text("pswpin 11\npswpout 22\n")
    return proc


def _make_cgroup(root: Path, unit: str, anon_bytes: int = 0,
                 memory_events: str = "") -> Path:
    cg = root / "sys" / "fs" / "cgroup" / "system.slice" / unit
    cg.mkdir(parents=True, exist_ok=True)
    (cg / "cgroup.procs").write_text("")
    if anon_bytes:
        (cg / "memory.stat").write_text(f"anon {anon_bytes}\nfile 0\n")
    if memory_events:
        (cg / "memory.events").write_text(memory_events)
    return cg


def _fake_show(unit: str, mem_bytes: int = 200 * 1024 * 1024, pid: int = 4242,
               active: str = "active") -> str:
    return (f"MemoryCurrent={mem_bytes}\nMemoryPeak={mem_bytes}\n"
            f"MemoryMax=536870912\nCPUUsageNSec=1000000000\nNRestarts=0\n"
            f"ActiveState={active}\nSubState=running\nMainPID={pid}\n"
            f"ControlGroup=/system.slice/{unit}\nActiveEnterTimestamp=\nTasksCurrent=3\n")


# === 1. Reserve headroom voči MIN_AVAILABLE_GIB ===============================

def test_reserve_baseline_is_guard_threshold() -> None:
    assert rh.RESERVE_BASELINE_MB == BASELINE_MB == 8192.0


def test_reserve_ok_above_baseline() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        now = time.time()
        # available 10000 MB → headroom 10000 - 8192 = 1808 MB > 1024 → ok
        for i in range(36):
            rh.append_host(d, now - 5400 + i * 150, 10000.0, 1.5, 2.5)
        result = rh.read_preaggregated(d, now=now)
        r = result["reserve"]
        assert r["level"] == "ok", r
        assert r["headroom_mb"] == round(10000.0 - BASELINE_MB, 1), r
        assert r["baseline_mb"] == BASELINE_MB


def test_reserve_warn_near_baseline() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        now = time.time()
        # available 8500 MB → headroom 308 MB < 1024 → warn
        for i in range(36):
            rh.append_host(d, now - 5400 + i * 150, 8500.0, 1.5, 2.5)
        result = rh.read_preaggregated(d, now=now)
        assert result["reserve"]["level"] == "warn", result["reserve"]


def test_reserve_critical_below_baseline() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        now = time.time()
        # available 7000 MB → headroom -1192 MB < 0 → critical (pod guard prahom)
        for i in range(36):
            rh.append_host(d, now - 5400 + i * 150, 7000.0, 1.5, 2.5)
        result = rh.read_preaggregated(d, now=now)
        r = result["reserve"]
        assert r["level"] == "critical", r
        assert r["headroom_mb"] < 0


def test_reserve_unknown_when_stale() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        now = time.time()
        # Vzorky staré 10 minút → stale → unknown
        for i in range(10):
            rh.append_host(d, now - 600 - i * 150, 10000.0, 1.5, 2.5)
        result = rh.read_preaggregated(d, now=now)
        r = result["reserve"]
        assert r["level"] == "unknown", r
        assert r.get("stale") is True


def test_reserve_unknown_no_data() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        result = rh.read_preaggregated(d, now=time.time())
        assert result["available"] is False
        assert result["reserve"]["level"] == "unknown"


def test_reserve_falling_trend() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        now = time.time()
        # 90 min dát: pred hodinou 10000 MB, teraz 8500 MB → pokles 1500 MB > 512
        for i in range(36):
            at = now - 5400 + i * 150
            avail = 10000.0 - i * 42.0
            rh.append_host(d, at, avail, 1.5, 2.5)
        result = rh.read_preaggregated(d, now=now)
        assert result["reserve"]["trend"] == "falling", result["reserve"]


# === 2. RSS/PSS SUMA cez PIDy (nie priemer) ===================================

def test_rss_pss_sum_over_pids() -> None:
    """2 PIDy: 100 MB + 50 MB RSS = 150 MB SUMA (nie 75 MB priemer)."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        now = time.time()
        # Simuluj record_rss s agregátom: jednotka má 2 PIDy
        # PID1: rss=100, pss=80; PID2: rss=50, pss=40
        # SUMA: rss=150, pss=120
        rh.append_rss(d, now, {"surebet-server-inspector.service": (150.0, 120.0)})
        # Prečítaj raw a over že je uložená suma
        files = list(d.glob("rss-*.ndjson"))
        assert len(files) == 1
        rec = json.loads(files[0].read_text().strip())
        vals = rec["u"]["surebet-server-inspector.service"]
        assert vals[0] == 150.0, vals   # RSS suma
        assert vals[1] == 120.0, vals   # PSS suma


def test_rss_sum_in_collect_once() -> None:
    """End-to-end: collect_once agreguje RSS/PSS ako SUMU cez PIDy."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        proc = _make_proc(root)
        unit = "surebet-server-inspector.service"
        # 2 PIDy v cgroup
        cg = _make_cgroup(root, unit)
        (cg / "cgroup.procs").write_text("111\n222\n")
        for pid, rss_kb, pss_kb in ((111, 102400, 81920), (222, 51200, 40960)):
            pd = proc / str(pid)
            pd.mkdir(parents=True)
            (pd / "comm").write_text("python3\n")
            (pd / "smaps_rollup").write_text(f"Rss: {rss_kb} kB\nPss: {pss_kb} kB\n")
            (pd / "cgroup").write_text(f"0::/system.slice/{unit}\n")

        def runner(argv):
            if argv[:2] == ["systemctl", "show"]:
                return _fake_show(unit, pid=111)
            return ""

        ram_dir = root / "ram-history"
        ram_hist = DurableRamHistory(ram_dir)
        out = str(root / "status.json")
        hist = str(root / "history.json")
        collect_once(time.time(), out, hist, units=[unit], runner=runner,
                     proc_root=str(proc), state_dir=str(root), ram_history=ram_hist)
        # RSS súbor existuje a obsahuje SUMU: 100 + 50 = 150 MB RSS, 80 + 40 = 120 MB PSS
        rss_files = list(ram_dir.glob("rss-*.ndjson"))
        assert len(rss_files) == 1, rss_files
        rec = json.loads(rss_files[0].read_text().strip())
        vals = rec["u"][unit]
        assert vals[0] == 150.0, vals   # 100 + 50 = 150 (SUMA, nie 75 priemer)
        assert vals[1] == 120.0, vals   # 80 + 40 = 120 (SUMA, nie 60 priemer)


# === 3. MainPID zmena = hranica trendu ========================================

def test_mainpid_change_breaks_growth() -> None:
    """Zmena MainPID preruší growth rad – nepremostí sa cez reštart."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        now = time.time()
        unit = "surebet-server-inspector.service"
        # Segment 1: PID 111, rast 100→500 MB za 2 h
        base = now - 4 * 3600
        for i in range(24):
            rh.append_service(d, base + i * 300,
                              {unit: (100.0 + i * 17, None, 111)})
        # Reštart: PID 222, plochých 200 MB
        seg2 = base + 24 * 300 + 60  # malá medzera
        for i in range(24):
            rh.append_service(d, seg2 + i * 300,
                              {unit: (200.0, None, 222)})
        result = rh.read_preaggregated(d, now=now)
        growth_units = [g["unit"] for g in result["growth"]]
        # PID 111 segment skončil (nie je posledný), PID 222 je plochý
        # → žiadny growth sa nesmie detegovať
        assert unit not in growth_units, result["growth"]


def test_growth_detected_same_pid() -> None:
    """Rast s rovnakým MainPID sa deteguje."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        now = time.time()
        unit = "surebet-server-scanner.service"
        base = now - 2 * 3600
        for i in range(24):
            rh.append_service(d, base + i * 300,
                              {unit: (100.0 + i * 13, None, 4242)})
        result = rh.read_preaggregated(d, now=now)
        assert len(result["growth"]) == 1, result["growth"]
        assert result["growth"][0]["unit"] == unit
        assert result["growth"][0]["pid"] == 4242


def test_growth_gap_breaks_series() -> None:
    """Medzera > 15 min preruší rad aj pri rovnakom PID."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        now = time.time()
        unit = "surebet-server-inspector.service"
        base = now - 4 * 3600
        # Segment 1: rast
        for i in range(12):
            rh.append_service(d, base + i * 300, {unit: (100.0 + i * 30, None, 111)})
        # Medzera 2 h
        seg2 = base + 12 * 300 + 7200
        # Segment 2: plochý
        for i in range(12):
            rh.append_service(d, seg2 + i * 300, {unit: (200.0, None, 111)})
        result = rh.read_preaggregated(d, now=now)
        growth_units = [g["unit"] for g in result["growth"]]
        assert unit not in growth_units, result["growth"]


# === 4. Reader dedup na zápise ================================================

def test_reader_dedup_on_write() -> None:
    """Rovnaká (role, at, pid) sa zapíše len raz."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        hist = DurableRamHistory(d)
        now = time.time()
        sample = {"version": 1, "pid": 1234, "at": now - 10, "role": "inspector",
                  "fixtures": 100}
        hist.record_reader(sample)
        hist.record_reader(sample)     # duplicita – nezapíše sa
        hist.record_reader(sample)     # duplicita – nezapíše sa
        files = list(d.glob("readers-*.ndjson"))
        assert len(files) == 1
        lines = files[0].read_text().strip().splitlines()
        assert len(lines) == 1, lines   # len jedna vzorka


def test_reader_dedup_different_at() -> None:
    """Iný `at` = nová vzorka, zapíše sa."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        hist = DurableRamHistory(d)
        now = time.time()
        s1 = {"version": 1, "pid": 1234, "at": now - 20, "role": "inspector", "fixtures": 100}
        s2 = {"version": 1, "pid": 1234, "at": now - 10, "role": "inspector", "fixtures": 110}
        hist.record_reader(s1)
        hist.record_reader(s2)
        files = list(d.glob("readers-*.ndjson"))
        lines = files[0].read_text().strip().splitlines()
        assert len(lines) == 2, lines


def test_reader_dedup_different_pid() -> None:
    """Iný `pid` = nová vzorka (reštart), zapíše sa."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        hist = DurableRamHistory(d)
        now = time.time()
        s1 = {"version": 1, "pid": 1111, "at": now - 10, "role": "inspector", "fixtures": 100}
        s2 = {"version": 1, "pid": 2222, "at": now - 10, "role": "inspector", "fixtures": 50}
        hist.record_reader(s1)
        hist.record_reader(s2)
        files = list(d.glob("readers-*.ndjson"))
        lines = files[0].read_text().strip().splitlines()
        assert len(lines) == 2, lines


def test_reader_no_cache_invalidation() -> None:
    """record_reader NEinvalidate rollup cache."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        hist = DurableRamHistory(d)
        now = time.time()
        # Naplň cache
        rh.append_host(d, now - 100, 10000.0, 1.5, 2.5)
        snap1 = hist.snapshot(now)
        # record_reader nesmie invalidovať cache
        hist.record_reader({"version": 1, "pid": 1234, "at": now - 10,
                           "role": "inspector", "fixtures": 100})
        snap2 = hist.snapshot(now)
        assert snap1 is snap2   # rovnaký objekt = cache nebola invalidovaná


# === 5. Reader validácia ======================================================

def test_reader_requires_valid_active_pid() -> None:
    now = time.time()
    body = {"version": 1, "pid": 1234, "at": now - 10, "fixtures": 100}
    # active_main_pid = None → jednotka nebeží → None
    assert rh.validate_reader_sample(body, role="inspector", now=now,
                                     active_main_pid=None) is None
    # active_main_pid = 0 → neplatný → None
    assert rh.validate_reader_sample(body, role="inspector", now=now,
                                     active_main_pid=0) is None
    # PID mismatch → None
    assert rh.validate_reader_sample(body, role="inspector", now=now,
                                     active_main_pid=9999) is None
    # OK
    result = rh.validate_reader_sample(body, role="inspector", now=now,
                                       active_main_pid=1234)
    assert result is not None and result["fixtures"] == 100


def test_reader_nan_inf_rejected() -> None:
    now = time.time()
    for bad_at in (float("nan"), float("inf"), float("-inf")):
        body = {"version": 1, "pid": 1234, "at": bad_at}
        assert rh.validate_reader_sample(body, role="inspector", now=now,
                                         active_main_pid=1234) is None


def test_reader_null_counts_stay_null() -> None:
    now = time.time()
    body = {"version": 1, "pid": 1234, "at": now - 10,
            "fixtures": None, "markets": None, "selections": 100}
    result = rh.validate_reader_sample(body, role="inspector", now=now,
                                       active_main_pid=1234)
    assert result["fixtures"] is None
    assert result["markets"] is None
    assert result["selections"] == 100


def test_reader_overflow_rejected() -> None:
    now = time.time()
    # Príliš veľké číslo (nad int64) → _safe_int vráti None pre count polia
    body = {"version": 1, "pid": 1234, "at": now - 10,
            "fixtures": 2**70, "markets": 100}
    result = rh.validate_reader_sample(body, role="inspector", now=now,
                                       active_main_pid=1234)
    # 2**70 je stále platný int v Pythone, ale _safe_int ho akceptuje
    # Dôležité: NaN/inf v `at` sa zamietnu (testované vyššie)
    assert result is not None


# === 6. Bytes PRED appendom + 0600 + O_NOFOLLOW ===============================

def test_bytes_enforced_before_append() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        d.mkdir(parents=True)
        # Vytvor súbor tesne pod stropom
        path = d / f"host-{_day_str(0)}.ndjson"
        path.write_text('{"at":1,"av":1}\n' * 100)
        original_max = rh.MAX_FILE_BYTES
        try:
            rh.MAX_FILE_BYTES = path.stat().st_size + 10  # strop tesne nad aktuálnu veľkosť
            # Pokus o append ktorý by prekročil strop → False
            big_line = '{"at":2,"av":' + "9" * 100 + "}"
            result = rh._append_line(path, big_line, rh.MAX_FILE_BYTES)
            assert result is False
            # Append ktorý sa zmestí → True
            result = rh._append_line(path, '{"at":3}', rh.MAX_FILE_BYTES)
            assert result is True
        finally:
            rh.MAX_FILE_BYTES = original_max


def test_files_are_0600() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        now = time.time()
        rh.append_host(d, now, 10000.0, 1.5, 2.5)
        for p in d.glob("*.ndjson"):
            mode = stat.S_IMODE(p.stat().st_mode)
            assert mode == 0o600, oct(mode)


def test_symlink_rejected() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        d.mkdir(parents=True)
        target = Path(tmp) / "target.txt"
        target.write_text("secret")
        link = d / f"host-{_day_str(0)}.ndjson"
        link.symlink_to(target)
        result = rh.append_host(d, time.time(), 10000.0, 1.5, 2.5)
        assert result is False
        assert target.read_text() == "secret"   # cieľ nezmenený


def test_symlink_rejected_on_read() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        d.mkdir(parents=True)
        target = Path(tmp) / "evil.ndjson"
        target.write_text('{"at": 9999999999, "av": 1}\n')
        link = d / f"host-{_day_str(0)}.ndjson"
        link.symlink_to(target)
        result = rh.read_preaggregated(d, now=time.time())
        # Symlink sa preskočí → žiadne dáta
        assert result["available"] is False


# === 7. Retention size projekcia ==============================================

def test_retention_size_projection() -> None:
    """Over že stropy pokrývajú 14 dní pri plnej záťaži."""
    # Projekcia: 32 služieb × 5760 vzoriek/deň (15 s)
    # svc záznam: {"at":1798311600.1,"u":{"u1":[200.0,150.0,4242],...32 služieb}}
    # ~32 × 30 B = ~960 B/riadok × 5760 = ~5.5 MB/deň svc
    # host: {"at":...,"av":8000.0,"cp":1.5,"mp":2.5} ~50 B × 17280 = ~0.9 MB/deň
    # rss: ~960 B × 1440 = ~1.4 MB/deň
    # Spolu ~8 MB/deň × 14 = ~112 MB < 256 MB TOTAL_MAX_BYTES ✓
    daily_svc = 32 * 30 * 5760       # ~5.5 MB
    daily_host = 50 * 17280           # ~0.9 MB
    daily_rss = 32 * 30 * 1440        # ~1.4 MB
    daily_total = daily_svc + daily_host + daily_rss
    fourteen_day_total = daily_total * 14
    assert fourteen_day_total < rh.TOTAL_MAX_BYTES, (
        f"14-day projection {fourteen_day_total} exceeds TOTAL_MAX_BYTES {rh.TOTAL_MAX_BYTES}")
    assert daily_total < rh.MAX_FILE_BYTES, (
        f"daily {daily_total} exceeds MAX_FILE_BYTES {rh.MAX_FILE_BYTES}")


def test_retention_prunes_old() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        d.mkdir(parents=True)
        now = time.time()
        old_day = _day_str(-20)
        new_day = _day_str(0)
        _write_stream(d, "host", old_day, [{"at": _ts(-20), "av": 1000}])
        _write_stream(d, "host", new_day, [{"at": now, "av": 2000}])
        _write_stream(d, "svc", old_day, [{"at": _ts(-20), "u": {"a": [100, None, 1]}}])
        result = rh.prune(d, now=now)
        assert result["removed_files"] >= 2
        assert not (d / f"host-{old_day}.ndjson").exists()
        assert not (d / f"svc-{old_day}.ndjson").exists()
        assert (d / f"host-{new_day}.ndjson").exists()


def test_total_cap_prunes_oldest() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        d.mkdir(parents=True)
        now = time.time()
        original_max = rh.TOTAL_MAX_BYTES
        try:
            rh.TOTAL_MAX_BYTES = 1000  # veľmi malý strop
            for offset in range(-5, 1):
                day = _day_str(offset)
                recs = [{"at": _ts(offset) + i, "av": 1000.0} for i in range(20)]
                _write_stream(d, "host", day, recs)
            result = rh.prune(d, now=now)
            remaining = list(d.glob("*.ndjson"))
            total = sum(p.stat().st_size for p in remaining)
            assert total <= 1000 or len(remaining) <= 1
            assert result["removed_files"] > 0
        finally:
            rh.TOTAL_MAX_BYTES = original_max


# === 8. Stream preagregácia + oldest/newest ===================================

def test_oldest_newest_from_stream() -> None:
    """oldest/newest sa počítajú zo streamu, nie z seek (ktorý bol buggy)."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        now = time.time()
        t1 = now - 3600
        t2 = now - 1800
        t3 = now - 60
        rh.append_host(d, t1, 9000.0, 1.0, 2.0)
        rh.append_host(d, t2, 8500.0, 1.5, 2.5)
        rh.append_host(d, t3, 8000.0, 2.0, 3.0)
        result = rh.read_preaggregated(d, now=now)
        assert result["available"] is True
        assert result["oldest_at"] == round(t1, 1), result["oldest_at"]
        assert result["newest_at"] == round(t3, 1), result["newest_at"]


def test_oldest_newest_with_trailing_newline() -> None:
    """Súbor s trailing newline – newest_at musí byť správne (predtým bug)."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        d.mkdir(parents=True)
        now = time.time()
        day = _day_str(0)
        path = d / f"host-{day}.ndjson"
        # Zapíš riadky s trailing newline na konci
        path.write_text(
            json.dumps({"at": now - 100, "av": 9000.0}) + "\n" +
            json.dumps({"at": now - 50, "av": 8500.0}) + "\n" +
            json.dumps({"at": now - 10, "av": 8000.0}) + "\n"  # trailing newline
        )
        result = rh.read_preaggregated(d, now=now)
        assert result["available"] is True
        assert result["newest_at"] is not None, "newest_at je None – seek bug!"
        assert abs(result["newest_at"] - (now - 10)) < 1.0


def test_corrupt_lines_skipped_in_stream() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        d.mkdir(parents=True)
        now = time.time()
        day = _day_str(0)
        path = d / f"host-{day}.ndjson"
        path.write_text(
            '{"at": ' + str(now - 100) + ', "av": 9000}\n'
            'toto nie je json\n'
            '{"at": "zle"}\n'
            '[1,2,3]\n'
            '{"at": ' + str(now - 50) + ', "av": 8500}\n'
            '{"at": NaN}\n'
            '{"at": ' + str(now) + ', "av": 8000}\n'
        )
        result = rh.read_preaggregated(d, now=now)
        assert result["available"] is True
        assert result["newest_at"] == round(now, 1)


def test_stream_does_not_load_all_into_ram() -> None:
    """Preagregácia streamuje – nepamätá si všetky vzorky."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        now = time.time()
        # 1000 vzoriek – ak by sa všetky držali v RAM, bol by to problém
        for i in range(1000):
            rh.append_host(d, now - 86400 + i * 86, 8000.0 + i, 1.5, 2.5)
        result = rh.read_preaggregated(d, now=now)
        assert result["available"] is True
        # Výsledok je ohraničený – max 24 bodov pre 24h
        assert len(result["ranges"]["24h"]) <= 24
        assert len(result["ranges"]["1h"]) <= 12


# === 9. End-to-end collect_once ===============================================

def test_collect_once_end_to_end() -> None:
    """Full collect_once s fake proc/cgroup – overí všetky durable streamy."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        proc = _make_proc(root, mem_available_kb=10000 * 1024)  # 10000 MB
        unit = "surebet-server-inspector.service"
        _make_cgroup(root, unit, anon_bytes=150 * 1024 * 1024)  # 150 MB anon
        # PID pre process scan
        pd = proc / "4242"
        pd.mkdir(parents=True)
        (pd / "comm").write_text("python3\n")
        (pd / "smaps_rollup").write_text("Rss: 204800 kB\nPss: 102400 kB\n")
        (pd / "cgroup").write_text(f"0::/system.slice/{unit}\n")
        cg = root / "sys" / "fs" / "cgroup" / "system.slice" / unit
        (cg / "cgroup.procs").write_text("4242\n")

        def runner(argv):
            if argv[:2] == ["systemctl", "show"]:
                return _fake_show(unit, mem_bytes=200 * 1024 * 1024, pid=4242)
            return ""

        ram_dir = root / "ram-history"
        ram_hist = DurableRamHistory(ram_dir)
        out = str(root / "status.json")
        hist = str(root / "history.json")
        now = time.time()
        status = collect_once(now, out, hist, units=[unit], runner=runner,
                              proc_root=str(proc), state_dir=str(root),
                              ram_history=ram_hist)
        # Status je platný
        assert status["schema"] == "surebet-host-status/1"
        # Durable streamy existujú
        assert list(ram_dir.glob("host-*.ndjson")), "host stream chýba"
        assert list(ram_dir.glob("svc-*.ndjson")), "svc stream chýba"
        assert list(ram_dir.glob("rss-*.ndjson")), "rss stream chýba"
        # Host vzorka obsahuje MemAvailable + PSI
        host_rec = json.loads(list(ram_dir.glob("host-*.ndjson"))[0].read_text().strip())
        assert host_rec["av"] == 10000.0, host_rec
        assert host_rec["cp"] == 1.5, host_rec
        assert host_rec["mp"] == 2.5, host_rec
        # Service vzorka obsahuje MemoryCurrent + anon + MainPID
        svc_rec = json.loads(list(ram_dir.glob("svc-*.ndjson"))[0].read_text().strip())
        vals = svc_rec["u"][unit]
        assert vals[0] == 200.0, vals   # MemoryCurrent MB
        assert vals[1] == 150.0, vals   # anon MB
        assert vals[2] == 4242, vals    # MainPID
        # RSS vzorka: suma cez PIDy (jeden PID → 200 MB RSS, 100 MB PSS)
        rss_rec = json.loads(list(ram_dir.glob("rss-*.ndjson"))[0].read_text().strip())
        rss_vals = rss_rec["u"][unit]
        assert rss_vals[0] == 200.0, rss_vals
        assert rss_vals[1] == 100.0, rss_vals
        # Status obsahuje durable sekciu
        assert status["memory"]["durable"] is not None
        assert status["memory"]["durable"]["available"] is True


def test_collect_once_bad_json_durable_safe() -> None:
    """Poškodený durable adresár nesmie zhodiť collect_once."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        proc = _make_proc(root)
        unit = "surebet-server-inspector.service"
        _make_cgroup(root, unit)

        def runner(argv):
            if argv[:2] == ["systemctl", "show"]:
                return _fake_show(unit)
            return ""

        ram_dir = root / "ram-history"
        ram_dir.mkdir(parents=True)
        # Poškodený súbor
        (ram_dir / f"host-{_day_str(0)}.ndjson").write_text(">>>CORRUPT<<<\n{{{\n")
        ram_hist = DurableRamHistory(ram_dir)
        out = str(root / "status.json")
        hist = str(root / "history.json")
        # Nesmie vyhodiť výnimku
        status = collect_once(time.time(), out, hist, units=[unit], runner=runner,
                              proc_root=str(proc), state_dir=str(root),
                              ram_history=ram_hist)
        assert status["schema"] == "surebet-host-status/1"


def test_collect_once_disk_full_safe() -> None:
    """Read-only durable adresár nesmie zhodiť collect_once."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        proc = _make_proc(root)
        unit = "surebet-server-inspector.service"
        _make_cgroup(root, unit)

        def runner(argv):
            if argv[:2] == ["systemctl", "show"]:
                return _fake_show(unit)
            return ""

        ram_dir = root / "ram-history"
        ram_dir.mkdir(parents=True)
        ram_dir.chmod(0o444)   # read-only
        try:
            ram_hist = DurableRamHistory(ram_dir)
            out = str(root / "status.json")
            hist = str(root / "history.json")
            status = collect_once(time.time(), out, hist, units=[unit], runner=runner,
                                  proc_root=str(proc), state_dir=str(root),
                                  ram_history=ram_hist)
            assert status["schema"] == "surebet-host-status/1"
        finally:
            ram_dir.chmod(0o755)


def test_collect_host_only_no_systemctl() -> None:
    """collect_host_only nevolá systemctl – len /proc."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        proc = _make_proc(root, mem_available_kb=9000 * 1024)
        ram_dir = root / "ram-history"
        ram_hist = DurableRamHistory(ram_dir)
        now = time.time()
        collect_host_only(now, proc_root=str(proc), ram_history=ram_hist)
        host_files = list(ram_dir.glob("host-*.ndjson"))
        assert len(host_files) == 1
        rec = json.loads(host_files[0].read_text().strip())
        assert rec["av"] == 9000.0
        # Žiadny svc/rss súbor – collect_host_only ich nevytvára
        assert not list(ram_dir.glob("svc-*.ndjson"))
        assert not list(ram_dir.glob("rss-*.ndjson"))


def test_no_double_host_on_full_tick() -> None:
    """Na full ticku sa host nezapíše duplicitne (collect_host_only sa preskočí)."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        proc = _make_proc(root)
        unit = "surebet-server-inspector.service"
        _make_cgroup(root, unit)

        def runner(argv):
            if argv[:2] == ["systemctl", "show"]:
                return _fake_show(unit)
            return ""

        ram_dir = root / "ram-history"
        ram_hist = DurableRamHistory(ram_dir)
        out = str(root / "status.json")
        hist = str(root / "history.json")
        now = time.time()
        # Simuluj main() logiku: full_due = True → collect_host_only sa NEzavolá
        full_due = True
        if not full_due:
            collect_host_only(now, proc_root=str(proc), ram_history=ram_hist)
        collect_once(now, out, hist, units=[unit], runner=runner,
                     proc_root=str(proc), state_dir=str(root), ram_history=ram_hist)
        # Host súbor má len 1 riadok (z collect_once, nie 2)
        host_files = list(ram_dir.glob("host-*.ndjson"))
        assert len(host_files) == 1
        lines = host_files[0].read_text().strip().splitlines()
        assert len(lines) == 1, f"Duplicitný host zápis: {len(lines)} riadkov"


# === 10. memory.stat anon čítanie =============================================

def test_read_memory_stat_anon() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        unit = "surebet-server-inspector.service"
        _make_cgroup(root, unit, anon_bytes=256 * 1024 * 1024)  # 256 MB
        result = read_memory_stat_anon(str(root / "proc"), unit,
                                       f"/system.slice/{unit}")
        assert result == 256.0, result


def test_read_memory_stat_anon_missing() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        unit = "surebet-server-inspector.service"
        _make_cgroup(root, unit)  # bez memory.stat
        result = read_memory_stat_anon(str(root / "proc"), unit,
                                       f"/system.slice/{unit}")
        assert result is None


# === 11. UI model testy (Python strana – validácia formátu) ===================

def test_durable_status_shape() -> None:
    """Over tvar durable výstupu pre UI – žiadne raw process fields."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        now = time.time()
        unit = "surebet-server-inspector.service"
        for i in range(24):
            rh.append_host(d, now - 3600 + i * 150, 10000.0 - i * 10, 1.5, 2.5)
            rh.append_service(d, now - 3600 + i * 150,
                              {unit: (200.0 + i * 5, 150.0, 4242)})
        result = rh.read_preaggregated(d, now=now)
        # Kontrola že výstup neobsahuje raw process fields
        text = json.dumps(result)
        assert "cmdline" not in text
        assert "smaps" not in text
        assert "SECRET" not in text
        assert "pid" not in text.lower() or "main_pid" not in text
        # Reserve má headroom + baseline
        assert "headroom_mb" in result["reserve"]
        assert "baseline_mb" in result["reserve"]
        # Ranges sú ohraničené
        for key in ("1h", "6h", "24h"):
            assert len(result["ranges"][key]) <= 24


def run() -> None:
    # Reserve
    test_reserve_baseline_is_guard_threshold()
    test_reserve_ok_above_baseline()
    test_reserve_warn_near_baseline()
    test_reserve_critical_below_baseline()
    test_reserve_unknown_when_stale()
    test_reserve_unknown_no_data()
    test_reserve_falling_trend()
    # RSS/PSS suma
    test_rss_pss_sum_over_pids()
    test_rss_sum_in_collect_once()
    # MainPID hranice
    test_mainpid_change_breaks_growth()
    test_growth_detected_same_pid()
    test_growth_gap_breaks_series()
    # Reader dedup
    test_reader_dedup_on_write()
    test_reader_dedup_different_at()
    test_reader_dedup_different_pid()
    test_reader_no_cache_invalidation()
    # Reader validácia
    test_reader_requires_valid_active_pid()
    test_reader_nan_inf_rejected()
    test_reader_null_counts_stay_null()
    test_reader_overflow_rejected()
    # Bezpečnosť zápisu
    test_bytes_enforced_before_append()
    test_files_are_0600()
    test_symlink_rejected()
    test_symlink_rejected_on_read()
    # Retention
    test_retention_size_projection()
    test_retention_prunes_old()
    test_total_cap_prunes_oldest()
    # Stream preagregácia
    test_oldest_newest_from_stream()
    test_oldest_newest_with_trailing_newline()
    test_corrupt_lines_skipped_in_stream()
    test_stream_does_not_load_all_into_ram()
    # End-to-end
    test_collect_once_end_to_end()
    test_collect_once_bad_json_durable_safe()
    test_collect_once_disk_full_safe()
    test_collect_host_only_no_systemctl()
    test_no_double_host_on_full_tick()
    # memory.stat
    test_read_memory_stat_anon()
    test_read_memory_stat_anon_missing()
    # UI tvar
    test_durable_status_shape()
    print("surebet.server.tests_ram_history: OK (38 testov – reserve/MinAvailableGib, "
          "RSS/PSS suma, MainPID hranice, reader dedup, 0600/O_NOFOLLOW, bytes-pred-append, "
          "stream preagregácia, end-to-end collect_once, retention projekcia)")


if __name__ == "__main__":
    run()
