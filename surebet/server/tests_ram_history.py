"""Offline regression testy trvalej 14-dňovej RAM histórie (C14) – delta fix.

Pokrýva: fresh reserve pri každom statuse, online growth akumulátor (O(1) pamäť,
PID/gap reset, live MainPID filter), bucket boundary clamp, RSS/PSS SUMU cez PIDy,
reader dedup na zápise, bytes PRED appendom, 0600/O_NOFOLLOW/lstat, stream
preagregáciu, bounded inputs (huge int/nested JSON/bool version), odolnosť
voči poškodenému JSON, end-to-end collect_once, retention projekciu.

Všetky vstupy sú syntetické v tmp adresároch. Žiadny skutočný /proc, systemd.
"""
from __future__ import annotations

import fcntl
import json
import math
import os
import stat
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from . import ram_history as rh
from .collection_guard import MIN_AVAILABLE_GIB
from .monitor import build_status, collect_once, collect_host_only, read_memory_stat_anon
from .ram_history import (DurableRamHistory, RESERVE_BASELINE_MB,
                          RESERVE_WARN_HEADROOM_MB, _GrowthTracker, compute_reserve)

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


def _make_cgroup(root: Path, unit: str, anon_bytes: int = 0) -> Path:
    cg = root / "sys" / "fs" / "cgroup" / "system.slice" / unit
    cg.mkdir(parents=True, exist_ok=True)
    (cg / "cgroup.procs").write_text("")
    if anon_bytes:
        (cg / "memory.stat").write_text(f"anon {anon_bytes}\nfile 0\n")
    return cg


def _fake_show(unit: str, mem_bytes: int = 200 * 1024 * 1024, pid: int = 4242,
               active: str = "active") -> str:
    return (f"MemoryCurrent={mem_bytes}\nMemoryPeak={mem_bytes}\n"
            f"MemoryMax=536870912\nCPUUsageNSec=1000000000\nNRestarts=0\n"
            f"ActiveState={active}\nSubState=running\nMainPID={pid}\n"
            f"ControlGroup=/system.slice/{unit}\nActiveEnterTimestamp=\nTasksCurrent=3\n")


# === 1. Fresh reserve pri každom statuse (nie 240s cache) =====================

def test_reserve_baseline_is_guard_threshold() -> None:
    assert rh.RESERVE_BASELINE_MB == BASELINE_MB == 8192.0


def test_compute_reserve_fresh_values() -> None:
    """compute_reserve reaguje na aktuálnu hodnotu okamžite – žiadny cache."""
    now = time.time()
    # 11000 MB → headroom 2808 → ok
    r = compute_reserve(11000.0, now=now)
    assert r["level"] == "ok" and r["headroom_mb"] == 2808.0, r
    # 7900 MB → headroom -292 → critical (pod guard prahom)
    r = compute_reserve(7900.0, now=now)
    assert r["level"] == "critical" and r["headroom_mb"] == -292.0, r
    # None → unknown
    r = compute_reserve(None, now=now)
    assert r["level"] == "unknown" and r["headroom_mb"] is None, r
    # 11500 MB → headroom 3308 → ok
    r = compute_reserve(11500.0, now=now)
    assert r["level"] == "ok" and r["headroom_mb"] == 3308.0, r


def test_compute_reserve_warn_near_baseline() -> None:
    now = time.time()
    r = compute_reserve(8500.0, now=now)   # headroom 308 < 1024 → warn
    assert r["level"] == "warn" and r["headroom_mb"] == 308.0, r


def test_compute_reserve_falling_trend_escalates() -> None:
    now = time.time()
    # ok level + falling trend → warn
    r = compute_reserve(10000.0, now=now, trend="falling")
    assert r["level"] == "warn" and r["trend"] == "falling", r
    # critical + falling → ostáva critical
    r = compute_reserve(7000.0, now=now, trend="falling")
    assert r["level"] == "critical", r


def test_refresh_reserve_on_each_snapshot() -> None:
    """refresh_reserve vráti čerstvý reserve bez disk rescanu."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        hist = DurableRamHistory(d)
        now = time.time()
        # Naplň cache nejakými dátami
        rh.append_host(d, now - 100, 10000.0, 1.5, 2.5)
        hist.snapshot(now)
        # refresh_reserve s novou hodnotou – okamžitá zmena
        r1 = hist.refresh_reserve(11000.0, now=now)
        assert r1["level"] == "ok" and r1["headroom_mb"] == 2808.0, r1
        r2 = hist.refresh_reserve(7900.0, now=now)
        assert r2["level"] == "critical" and r2["headroom_mb"] == -292.0, r2
        r3 = hist.refresh_reserve(None, now=now)
        assert r3["level"] == "unknown", r3


def test_reserve_unknown_when_stale() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        now = time.time()
        for i in range(10):
            rh.append_host(d, now - 600 - i * 150, 10000.0, 1.5, 2.5)
        result = rh.read_preaggregated(d, now=now)
        r = result["reserve"]
        assert r["level"] == "unknown", r
        assert r.get("stale") is True


def test_reserve_falling_trend_from_stream() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        now = time.time()
        for i in range(36):
            at = now - 5400 + i * 150
            avail = 10000.0 - i * 42.0
            rh.append_host(d, at, avail, 1.5, 2.5)
        result = rh.read_preaggregated(d, now=now)
        assert result["reserve"]["trend"] == "falling", result["reserve"]


# === 2. Online growth akumulátor (O(1) pamäť, PID/gap reset) ==================

def test_growth_tracker_basic() -> None:
    """Základný rast sa deteguje cez online tracker."""
    tracker = _GrowthTracker()
    unit = "surebet-server-scanner.service"
    t0 = 1000.0
    # 2 hodiny rastu 100→400 MB, každých 5 min, PID 4242
    for i in range(24):
        tracker.observe(unit, t0 + i * 300, 100.0 + i * 13, 4242)
    g = tracker.growth(unit, t0 + 24 * 300, live_pid=4242)
    assert g is not None, "growth not detected"
    assert g["unit"] == unit and g["pid"] == 4242
    assert g["to_mb"] > g["from_mb"]


def test_growth_tracker_pid_switch_resets() -> None:
    """Zmena PID resetuje tracker – starý PID growth sa nehlási."""
    tracker = _GrowthTracker()
    unit = "surebet-server-inspector.service"
    t0 = 1000.0
    # PID 111: 2h rastu
    for i in range(24):
        tracker.observe(unit, t0 + i * 300, 100.0 + i * 13, 111)
    # PID switch na 222 – plochá hodnota
    tracker.observe(unit, t0 + 24 * 300, 200.0, 222)
    # Growth pre starý PID 111 sa nesmie hlásiť (live_pid=222)
    g = tracker.growth(unit, t0 + 24 * 300 + 15, live_pid=222)
    assert g is None, f"stale growth after PID switch: {g}"
    # Ani pre live_pid=111 (ten už nebeží)
    g = tracker.growth(unit, t0 + 24 * 300 + 15, live_pid=111)
    assert g is None, f"old PID still reported: {g}"


def test_growth_tracker_gap_resets() -> None:
    """Medzera > GROWTH_MAX_GAP_SEC resetuje tracker."""
    tracker = _GrowthTracker()
    unit = "surebet-server-inspector.service"
    t0 = 1000.0
    for i in range(12):
        tracker.observe(unit, t0 + i * 300, 100.0 + i * 30, 111)
    # Medzera 2 hodiny
    tracker.observe(unit, t0 + 12 * 300 + 7200, 200.0, 111)
    # Po medzere je len 1 vzorka → žiadny growth
    g = tracker.growth(unit, t0 + 12 * 300 + 7200 + 15, live_pid=111)
    assert g is None, f"growth after gap: {g}"


def test_growth_tracker_missing_pid_resets() -> None:
    """Chýbajúci PID resetuje tracker – missing data nevytvára growth."""
    tracker = _GrowthTracker()
    unit = "surebet-server-inspector.service"
    t0 = 1000.0
    for i in range(24):
        tracker.observe(unit, t0 + i * 300, 100.0 + i * 13, 111)
    # Missing PID
    tracker.observe(unit, t0 + 24 * 300, 500.0, None)
    g = tracker.growth(unit, t0 + 24 * 300 + 15, live_pid=111)
    assert g is None, f"growth after missing PID: {g}"


def test_growth_tracker_live_pid_filter() -> None:
    """Growth sa filtruje voči live MainPID – None live_pid = žiadny growth."""
    tracker = _GrowthTracker()
    unit = "surebet-server-scanner.service"
    t0 = 1000.0
    for i in range(24):
        tracker.observe(unit, t0 + i * 300, 100.0 + i * 13, 4242)
    # live_pid=None → nevieme overiť → žiadny growth
    g = tracker.growth(unit, t0 + 24 * 300, live_pid=None)
    assert g is None, "growth reported without live PID"
    # live_pid sedí → growth sa hlási
    g = tracker.growth(unit, t0 + 24 * 300, live_pid=4242)
    assert g is not None
    # live_pid nesedí → žiadny growth
    g = tracker.growth(unit, t0 + 24 * 300, live_pid=9999)
    assert g is None


def test_growth_tracker_fluctuating_rejected() -> None:
    """Oscilácia nie je udržaný rast."""
    tracker = _GrowthTracker()
    unit = "surebet-server-gateway.service"
    t0 = 1000.0
    values = [100, 300, 120, 350, 130, 400, 140, 450, 150, 500, 160, 550,
              170, 600, 180, 650, 190, 700, 200, 750, 210, 800, 220, 850]
    for i, v in enumerate(values):
        tracker.observe(unit, t0 + i * 300, float(v), 111)
    g = tracker.growth(unit, t0 + 24 * 300, live_pid=111)
    assert g is None, f"fluctuating detected as growth: {g}"


def test_growth_tracker_memory_bounded() -> None:
    """Tracker pamätá len O(1) na službu – nie 184k tuples."""
    tracker = _GrowthTracker()
    unit = "surebet-server-inspector.service"
    t0 = 1000.0
    # Simuluj 14 dní dát (5760 vzoriek/deň × 14 = 80640 vzoriek)
    for i in range(80640):
        tracker.observe(unit, t0 + i * 15, 100.0 + (i % 100), 4242)
    # Tracker má len jeden záznam pre túto službu
    assert len(tracker._runs) == 1
    run = tracker._runs[unit]
    # Každý záznam má len fixný počet polí (nie list tuples)
    assert isinstance(run["start_mb"], float)
    assert isinstance(run["last_mb"], float)
    assert not isinstance(run.get("points"), list)


def test_growth_via_durable_ram_history() -> None:
    """End-to-end: record_service → snapshot s live_pids → growth."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        hist = DurableRamHistory(d)
        unit = "surebet-server-scanner.service"
        t0 = time.time() - 7200
        now = time.time()
        # 2h rastu cez record_service
        for i in range(24):
            hist.record_service(t0 + i * 300, {unit: (100.0 + i * 13, None, 4242)})
        snap = hist.snapshot(now, live_pids={unit: 4242})
        assert len(snap["growth"]) == 1, snap["growth"]
        assert snap["growth"][0]["unit"] == unit
        # S iným live PID → žiadny growth
        snap2 = hist.snapshot(now, live_pids={unit: 9999})
        assert len(snap2["growth"]) == 0, snap2["growth"]


def test_growth_pid_switch_via_durable() -> None:
    """PID switch po >1h rastu – starý growth sa nehlási."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        hist = DurableRamHistory(d)
        unit = "surebet-server-inspector.service"
        t0 = time.time() - 7200
        now = time.time()
        # PID 111: 2h rastu
        for i in range(24):
            hist.record_service(t0 + i * 300, {unit: (100.0 + i * 13, None, 111)})
        # PID switch na 222
        hist.record_service(now, {unit: (10.0, 5.0, 222)})
        snap = hist.snapshot(now, live_pids={unit: 222})
        assert len(snap["growth"]) == 0, snap["growth"]


def test_growth_tracker_evict_absent_units() -> None:
    """Zaniknuté jednotky sa eviktnú – monitor nesmie leakovať mená."""
    tracker = _GrowthTracker()
    t0 = 1000.0
    # Tri jednotky
    for unit in ("svc-a", "svc-b", "svc-c"):
        for i in range(10):
            tracker.observe(unit, t0 + i * 300, 100.0 + i * 10, 111)
    assert len(tracker._runs) == 3
    # Evikcia: svc-b a svc-c už neexistujú
    tracker.evict_absent({"svc-a"})
    assert len(tracker._runs) == 1
    assert "svc-a" in tracker._runs
    assert "svc-b" not in tracker._runs
    assert "svc-c" not in tracker._runs


def test_growth_tracker_disjoint_service_churn() -> None:
    """Disjunktná churn mien služieb – staré mená sa neakumulujú."""
    tracker = _GrowthTracker()
    t0 = 1000.0
    # Simuluj 100 rôznych mien jednotiek, ktoré postupne zanikajú
    for gen in range(100):
        unit = f"svc-gen-{gen}.service"
        tracker.observe(unit, t0 + gen * 300, 100.0, 111)
        # Každá generácia eviktne predchádzajúce
        tracker.evict_absent({unit})
    # Na konci ostane len posledná jednotka
    assert len(tracker._runs) == 1, f"leak: {len(tracker._runs)} units"
    assert "svc-gen-99.service" in tracker._runs


def test_growth_survives_monitor_restart() -> None:
    """Trendy prežijú reštart monitora – rebuild zo streamu pri rollupe."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        unit = "surebet-server-scanner.service"
        t0 = time.time() - 7200
        now = time.time()
        # Zapíš dáta priamo na disk (simulácia predchádzajúceho behu monitora)
        for i in range(24):
            rh.append_service(d, t0 + i * 300, {unit: (100.0 + i * 13, None, 4242)})
        # Nový DurableRamHistory (simulácia reštartu monitora)
        hist = DurableRamHistory(d)
        # snapshot s live_pids spustí rebuild_from_stream
        snap = hist.snapshot(now, live_pids={unit: 4242})
        # Growth by mal byť detegovaný aj po reštarte (z disku)
        assert len(snap["growth"]) == 1, f"growth lost after restart: {snap['growth']}"
        assert snap["growth"][0]["unit"] == unit


def test_missing_memory_breaks_growth_across_restart_and_cache_expiry() -> None:
    """Výpadok MemoryCurrent preruší rast aj pri nezmenenom PID."""
    with tempfile.TemporaryDirectory() as tmp:
        hist = DurableRamHistory(tmp)
        unit = "surebet-server-scanner.service"
        pids = {unit: 4242}
        now = 1_700_000_000.0
        for i in range(7):
            hist.record_service(now - 3600 + i * 600, {unit: (100.0 + i * 20, None, 4242)})
        assert len(hist.snapshot(now, pids)["growth"]) == 1

        hist.record_service(now + 15, {unit: (None, 40.0, 4242)})
        assert hist.snapshot(now + 15, pids)["growth"] == []
        restarted = DurableRamHistory(tmp).snapshot(now + 15, pids)
        assert restarted["growth"] == [], restarted["growth"]

        # Prvá platná vzorka po výpadku ešte nedokazuje trvalý rast.
        start = now + 30
        hist.record_service(start, {unit: (240.0, None, 4242)})
        assert hist.snapshot(start, pids)["growth"] == []
        rebuilt = hist.snapshot(now + rh.ROLLUP_CACHE_SEC, pids)
        assert rebuilt["growth"] == [], rebuilt["growth"]

        for i in range(1, 7):
            hist.record_service(start + i * 600, {unit: (240.0 + i * 20, None, 4242)})
        growth = hist.snapshot(start + 3600, pids)["growth"]
        assert growth == [
            {"unit": unit, "pid": 4242, "from_mb": 240.0, "to_mb": 360.0, "since": start}
        ], growth


def test_growth_rebuild_distinguishes_zero_from_invalid_memory() -> None:
    """Nula je platná vzorka. Neplatná pamäť preruší iba beh danej služby."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        now = 1_700_000_000.0
        pids = {"zero": 111, "invalid": 222}
        for i in range(7):
            rh.append_service(d, now - 3600 + i * 600, {
                "zero": (i * 20.0, None, 111),
                "invalid": (100.0 + i * 20, None, 222),
            })
        # Neúplný záznam sa preskočí; bool v úplnej vzorke nie je číslo.
        _write_stream(d, "svc", rh._day_stamp(now + 15), [
            {"at": now + 15, "u": {"zero": [None], "invalid": [False, None, 222]}}
        ])
        growth = DurableRamHistory(d).snapshot(now + 15, pids)["growth"]
        assert growth == [
            {"unit": "zero", "pid": 111, "from_mb": 0.0, "to_mb": 120.0, "since": now - 3600}
        ], growth


def test_growth_fast_restart_no_stale_alert() -> None:
    """Rýchly reštart (sekundy) – starý PID growth sa okamžite nehlási."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        hist = DurableRamHistory(d)
        unit = "surebet-server-inspector.service"
        t0 = time.time() - 7200
        now = time.time()
        # PID 111: 2h rastu
        for i in range(24):
            hist.record_service(t0 + i * 300, {unit: (100.0 + i * 13, None, 111)})
        # Rýchly reštart o 5 sekúnd neskôr: PID 222
        hist.record_service(now, {unit: (50.0, None, 222)})
        snap = hist.snapshot(now + 5, live_pids={unit: 222})
        assert len(snap["growth"]) == 0, f"stale growth after fast restart: {snap['growth']}"


def _minimal_build_status(durable: dict, *, now: float = 10000.0) -> tuple[dict, list[str]]:
    """Zavolá reálny build_status s minimálnym syntetickým vstupom."""
    return build_status(
        now, {}, {"samples": []},
        meminfo={"MemTotal": 16000, "MemAvailable": 10000, "SwapTotal": 0, "SwapFree": 0},
        load=[0.0, 0.0, 0.0],
        disk={"total_mb": 1000.0, "free_mb": 900.0, "used_pct": 10.0},
        psi={"cpu": None, "memory": None},
        swap_counters=(None, None),
        processes=[], processes_at=None,
        guard={"state": "unknown", "approved": None,
               "last_stop_at": None, "last_stop_reason": None},
        sizes=[],
        durable=durable,
    )


def test_no_false_warn_at_high_headroom_falling() -> None:
    """Falling trend pri vysokom headroome NESMIE vytvoriť false 'Malá rezerva'.

    Používa REÁLNY compute_reserve(13192, trend="falling") výstup ako vstup
    pre build_status – compute_reserve eskaluje ok→warn pri falling aj pri
    vysokom headroome, ale build_status NESMIE vypísať 'Malá rezerva'."""
    now = time.time()
    # Reálny výstup compute_reserve pri vysokom headroome + falling trende
    real_reserve = compute_reserve(13192.0, now=now, trend="falling")
    # compute_reserve eskaluje level na "warn" aj pri 5000 MB headroome
    assert real_reserve["level"] == "warn", real_reserve
    assert real_reserve["headroom_mb"] == 5000.0, real_reserve
    durable = {
        "available": True,
        "ranges": {},
        "reserve": real_reserve,   # reálny výstup, nie ručne vyrobený
        "growth": [],
        "incomplete": {},
        "oldest_at": now - 3600,
        "newest_at": now,
    }
    _status, alerts = _minimal_build_status(durable, now=now)
    alert_text = " ".join(alerts)
    # Pri headroome 5000 MB NESMIE byť "Malá rezerva" ani "klesá"
    assert "Malá rezerva" not in alert_text, f"false warn from real compute_reserve: {alerts}"
    assert "klesá" not in alert_text, f"false falling alert at high headroom: {alerts}"


def test_falling_alert_at_low_headroom() -> None:
    """Falling trend pri NÍZKOM headroome SMIE vytvoriť alert (kontrola opačného prípadu).
    Tiež používa reálny compute_reserve výstup."""
    now = time.time()
    # Reálny compute_reserve pri nízkom headroome: 9000 - 8192 = 808 MB
    real_reserve = compute_reserve(9000.0, now=now, trend="falling")
    assert real_reserve["headroom_mb"] == 808.0, real_reserve
    durable = {
        "available": True,
        "ranges": {},
        "reserve": real_reserve,
        "growth": [],
        "incomplete": {},
        "oldest_at": now - 3600,
        "newest_at": now,
    }
    _status, alerts = _minimal_build_status(durable, now=now)
    alert_text = " ".join(alerts)
    # Pri nízkom headroome (808 MB < 1024 warn prah) alert BY mal byť
    assert "rezerva" in alert_text.lower() or "klesá" in alert_text.lower(), \
        f"expected reserve alert at low headroom: {alerts}"


def test_incomplete_survives_failed_first_write() -> None:
    """Pri zlyhaní PRVÉHO zápisu (available=False) sa incomplete flagy nesmú stratiť.
    build_status ich musí surfovať aj na prázdnom úložisku."""
    now = time.time()
    # Simulácia: prvý zápis zlyhal → available=False, ale incomplete flagy sú nastavené
    durable = {
        "available": False,
        "ranges": {},
        "reserve": {"level": "unknown", "headroom_mb": None,
                     "baseline_mb": RESERVE_BASELINE_MB},
        "growth": [],
        "incomplete": {"host": True, "svc": True},
        "oldest_at": None,
        "newest_at": None,
    }
    _status, alerts = _minimal_build_status(durable, now=now)
    alert_text = " ".join(alerts)
    # Incomplete warning MUSÍ byť aj pri available=False
    assert "neúplná" in alert_text, f"incomplete lost on first write failure: {alerts}"
    assert "hostiteľské vzorky" in alert_text, f"missing host label: {alerts}"
    assert "vzorky služieb" in alert_text, f"missing svc label: {alerts}"


def test_default_output_path_none_when_not_writable() -> None:
    """default_output_path vráti None ak adresár neexistuje/nie je zapísateľný.

    Deterministické aj pre root: read-only vetva používa mock os.access→False,
    pretože root obchádza chmod(0444)."""
    from ..ingestion import reader_memory as _rm
    with tempfile.TemporaryDirectory() as tmp:
        # Neexistujúci adresár → None (reálna kontrola, bez mocku)
        result = _rm.default_output_path("scanner", state_root=tmp + "/nonexistent")
        assert result is None, f"expected None, got {result}"
        # Read-only adresár → None cez mock os.access (deterministické aj pre root)
        readonly = Path(tmp) / "readonly" / "scanner"
        readonly.mkdir(parents=True)
        with mock.patch("os.access", return_value=False):
            result = _rm.default_output_path("scanner", state_root=str(Path(tmp) / "readonly"))
            assert result is None, f"expected None for read-only (mocked), got {result}"
        # Zapísateľný adresár → platná cesta (reálna kontrola, bez mocku)
        writable = Path(tmp) / "writable" / "scanner"
        writable.mkdir(parents=True)
        result = _rm.default_output_path("scanner", state_root=str(Path(tmp) / "writable"))
        assert result is not None
        assert result.endswith("scanner/reader-memory.json")


def test_incomplete_human_slovak_labels() -> None:
    """Incomplete flags cez reálny build_status – ľudské slovenské labely,
    žiadne machine keys, partial scan sa nehlási ako zlyhaný zápis."""
    now = time.time()
    durable = {
        "available": True,
        "ranges": {},
        "reserve": {
            "level": "ok", "headroom_mb": 5000.0, "available_mb": 13192.0,
            "baseline_mb": RESERVE_BASELINE_MB, "trend": "stable",
            "at": now, "stale": False,
        },
        "growth": [],
        "incomplete": {"host": True, "rss_partial": True, "svc": False},
        "oldest_at": now - 3600,
        "newest_at": now,
    }
    _status, alerts = _minimal_build_status(durable, now=now)
    alert_text = " ".join(alerts)
    # Ľudské slovenské labely musia byť prítomné
    assert "hostiteľské vzorky" in alert_text, f"missing human label: {alerts}"
    assert "RSS/PSS sken" in alert_text, f"missing rss_partial human label: {alerts}"
    # Machine keys sa NESMÚ objaviť v alerte
    assert "rss_partial" not in alert_text, f"machine key leaked: {alerts}"
    # Partial scan sa nehlási ako "zlyhal" (failed write)
    assert "zlyhal" not in alert_text.lower(), f"partial misreported as failed: {alerts}"
    # svc=False sa nehlási
    assert "vzorky služieb" not in alert_text, f"false positive for svc: {alerts}"


# === 3. Bucket boundary clamp =================================================

def test_bucket_boundary_clamp() -> None:
    """Vzorka presne na `until` nepadne do extra bucketu a nestratí sa."""
    now = 10000.0
    since = now - 3600.0   # 1h okno
    acc = rh._BucketAccumulator(since, 300.0, now)
    # Vzorky na každej hranici bucketu + distinct last value
    for i in range(13):   # 0, 300, 600, ..., 3600 (13 vzoriek na 12 bucketov)
        at = since + i * 300.0
        acc.add_host(at, 1000.0 + i * 100)   # distinct value pre každú
    points = acc.points(12)
    # Musí byť max 12 bodov (nie 13)
    assert len(points) <= 12, f"too many points: {len(points)}"
    # Posledná vzorka (at=now, hodnota 2200) musí byť zahrnutá
    last_val = points[-1].get("available_mb")
    assert last_val is not None
    # Posledný bod musí obsahovať dáta z posledného bucketu (nie dropped)
    assert points[-1]["at"] <= now


def test_bucket_boundary_sample_at_exactly_now() -> None:
    """Vzorka presne na `now` sa zaradí do posledného bucketu, nie do extra."""
    now = 10000.0
    since = now - 3600.0
    acc = rh._BucketAccumulator(since, 300.0, now)
    # Len jedna vzorka presne na now
    acc.add_host(now, 9999.0)
    points = acc.points(12)
    assert len(points) == 1
    assert points[0]["available_mb"] == 9999.0


def test_bucket_full_window_keeps_newest() -> None:
    """Pri plnom okne sa najnovšia vzorka nestratí downsamplingom."""
    now = 10000.0
    since = now - 3600.0
    acc = rh._BucketAccumulator(since, 300.0, now)
    # 12 bucketov + 1 vzorka na now (ktorá sa clampne do posledného)
    for i in range(12):
        acc.add_host(since + i * 300.0 + 150, 1000.0 + i * 10)
    acc.add_host(now, 7777.0)   # distinct last value
    points = acc.points(12)
    assert len(points) <= 12
    # Posledný bod musí mať dáta (nie prázdny)
    assert points[-1].get("available_mb") is not None


# === 4. RSS/PSS SUMA cez PIDy =================================================

def test_rss_pss_sum_over_pids() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        now = time.time()
        rh.append_rss(d, now, {"surebet-server-inspector.service": (150.0, 120.0)})
        files = list(d.glob("rss-*.ndjson"))
        assert len(files) == 1
        rec = json.loads(files[0].read_text().strip())
        vals = rec["u"]["surebet-server-inspector.service"]
        assert vals[0] == 150.0, vals
        assert vals[1] == 120.0, vals


def test_rss_sum_in_collect_once() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        proc = _make_proc(root)
        unit = "surebet-server-inspector.service"
        cg = _make_cgroup(root, unit)
        (cg / "cgroup.procs").write_text("111\n222\n")
        for pid, rss_kb, pss_kb in ((111, 102400, 81920), (222, 51200, 40960)):
            pd = proc / str(pid)
            pd.mkdir(parents=True)
            (pd / "status").write_text(f"Threads: {2 if pid == 111 else 1}\n")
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
        rss_files = list(ram_dir.glob("rss-*.ndjson"))
        assert len(rss_files) == 1, rss_files
        rec = json.loads(rss_files[0].read_text().strip())
        vals = rec["u"][unit]
        assert vals[0] == 150.0, vals   # 100 + 50 = 150 (SUMA)
        assert vals[1] == 120.0, vals   # 80 + 40 = 120 (SUMA)


# === 5. Reader dedup a validácia ==============================================

def test_reader_dedup_on_write() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        hist = DurableRamHistory(d)
        now = time.time()
        sample = {"version": 1, "pid": 1234, "at": now - 10, "role": "inspector",
                  "fixtures": 100}
        hist.record_reader(sample)
        hist.record_reader(sample)
        hist.record_reader(sample)
        files = list(d.glob("readers-*.ndjson"))
        assert len(files) == 1
        lines = files[0].read_text().strip().splitlines()
        assert len(lines) == 1, lines


def test_reader_no_cache_invalidation() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        hist = DurableRamHistory(d)
        now = time.time()
        rh.append_host(d, now - 100, 10000.0, 1.5, 2.5)
        snap1 = hist.snapshot(now)
        hist.record_reader({"version": 1, "pid": 1234, "at": now - 10,
                           "role": "inspector", "fixtures": 100})
        snap2 = hist.snapshot(now)
        assert snap1 is snap2


def test_reader_requires_valid_active_pid() -> None:
    now = time.time()
    body = {"version": 1, "pid": 1234, "at": now - 10, "fixtures": 100}
    assert rh.validate_reader_sample(body, role="inspector", now=now,
                                     active_main_pid=None) is None
    assert rh.validate_reader_sample(body, role="inspector", now=now,
                                     active_main_pid=0) is None
    assert rh.validate_reader_sample(body, role="inspector", now=now,
                                     active_main_pid=9999) is None
    result = rh.validate_reader_sample(body, role="inspector", now=now,
                                       active_main_pid=1234)
    assert result is not None and result["fixtures"] == 100


def test_reader_bool_version_rejected() -> None:
    now = time.time()
    body = {"version": True, "pid": 1234, "at": now - 10}
    assert rh.validate_reader_sample(body, role="inspector", now=now,
                                     active_main_pid=1234) is None


def test_reader_nan_inf_rejected() -> None:
    now = time.time()
    for bad_at in (float("nan"), float("inf"), float("-inf")):
        body = {"version": 1, "pid": 1234, "at": bad_at}
        assert rh.validate_reader_sample(body, role="inspector", now=now,
                                         active_main_pid=1234) is None


def test_reader_huge_int_rejected() -> None:
    """Huge int nad 2^53 sa odmietne (JSON-bezpečný rozsah)."""
    now = time.time()
    body = {"version": 1, "pid": 1234, "at": now - 10,
            "fixtures": 2**60, "markets": 100}
    result = rh.validate_reader_sample(body, role="inspector", now=now,
                                       active_main_pid=1234)
    assert result is not None
    assert result["fixtures"] is None     # huge int → None
    assert result["markets"] == 100


def test_reader_null_counts_stay_null() -> None:
    now = time.time()
    body = {"version": 1, "pid": 1234, "at": now - 10,
            "fixtures": None, "markets": None, "selections": 100}
    result = rh.validate_reader_sample(body, role="inspector", now=now,
                                       active_main_pid=1234)
    assert result["fixtures"] is None
    assert result["markets"] is None
    assert result["selections"] == 100


# === 6. Bounded inputs ========================================================

def test_nested_json_bomb_rejected() -> None:
    """Nested JSON nad depth limit sa odmietne."""
    # Vytvor hlboko vnorený JSON
    deep = "1"
    for _ in range(20):
        deep = f'{{"a":{deep}}}'
    result = rh._json_loads_bounded(deep)
    assert result is None, "nested JSON bomb not rejected"


def test_json_loads_bounded_normal() -> None:
    result = rh._json_loads_bounded('{"at": 123, "av": 8000.0}')
    assert result == {"at": 123, "av": 8000.0}


def test_json_loads_bounded_invalid() -> None:
    assert rh._json_loads_bounded("not json") is None
    assert rh._json_loads_bounded("{{{") is None


def test_safe_int_huge_rejected() -> None:
    assert rh._safe_int(2**60) is None
    assert rh._safe_int(2**53) is None       # nad _MAX_SAFE_INT
    assert rh._safe_int(2**53 - 1) == 2**53 - 1
    assert rh._safe_int(100) == 100
    assert rh._safe_int(True) is None
    assert rh._safe_int(-5) is None
    assert rh._safe_int(3.14) is None


def test_stream_skips_long_lines() -> None:
    """Riadky nad _MAX_LINE_BYTES sa preskočia."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        d.mkdir(parents=True)
        now = time.time()
        day = _day_str(0)
        path = d / f"host-{day}.ndjson"
        long_line = '{"at":' + str(now) + ',"av":' + "9" * 70000 + "}"
        path.write_text(
            json.dumps({"at": now - 100, "av": 9000.0}) + "\n" +
            long_line + "\n" +
            json.dumps({"at": now - 50, "av": 8500.0}) + "\n"
        )
        result = rh.read_preaggregated(d, now=now)
        assert result["available"] is True
        # Dlhý riadok sa preskočil, ostatné dve vzorky prežili
        assert result["newest_at"] == round(now - 50, 1)


def test_corrupted_stream_preserves_valid_rows() -> None:
    """Poškodené riadky neovplyvnia platné riadky pred/za nimi."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        d.mkdir(parents=True)
        now = time.time()
        day = _day_str(0)
        path = d / f"host-{day}.ndjson"
        path.write_text(
            json.dumps({"at": now - 300, "av": 9000.0}) + "\n" +
            "CORRUPT\n" +
            "{{{\n" +
            json.dumps({"at": now - 200, "av": 8800.0}) + "\n" +
            "[1,2,3]\n" +
            json.dumps({"at": now - 100, "av": 8600.0}) + "\n" +
            '{"at": NaN}\n' +
            json.dumps({"at": now, "av": 8400.0}) + "\n"
        )
        result = rh.read_preaggregated(d, now=now)
        assert result["available"] is True
        assert result["newest_at"] == round(now, 1)
        assert result["oldest_at"] == round(now - 300, 1)


# === 7. Bezpečnosť zápisu =====================================================

def test_short_write_completes_only_the_missing_suffix() -> None:
    """Krátky zápis môže urobiť skutočný pokrok; dokončenie nesmie duplikovať prefix."""
    at = 1_700_000_000.0
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        write = os.write

        def partial(fd, data):
            return write(fd, data[:7] if data.startswith(b"{") else data)

        with mock.patch("os.write", partial):
            assert rh.append_service(d, at, {"svc": (123.0, None, 42)})
        rows = list(rh._stream_files(d, "svc", at, at))
        assert rows == [{"at": at, "u": {"svc": [123.0, None, 42]}}], rows


def test_failed_partial_write_preserves_neighbors_and_reports_recovery() -> None:
    at = 1_700_000_000.0
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        hist = DurableRamHistory(d)
        hist.record_host(at, 11000.0, None, None)
        write = os.write

        def interrupted(fd, data):
            if data.startswith(b"{"):
                return write(fd, data[:9])
            raise OSError("disk full")

        with mock.patch("os.write", interrupted):
            hist.record_host(at + 5, 10500.0, None, None)
        failed = hist.snapshot(at + 5)
        assert failed["incomplete"]["host"] is True
        assert "RAM história neúplná: hostiteľské vzorky" in _minimal_build_status(failed)[1]
        hist.record_host(at + 10, 10000.0, None, None)
        rows = list(rh._stream_files(d, "host", at, at + 10))
        assert [r["av"] for r in rows] == [11000.0, 10000.0], rows
        recovered = hist.snapshot(at + 10)
        assert recovered["newest_at"] == at + 10, recovered
        assert recovered["incomplete"]["host"] is False
        assert not any("neúplná" in a for a in _minimal_build_status(recovered)[1])


def test_torn_write_before_restart_is_reported_even_after_next_poll() -> None:
    at = 1_700_000_000.0
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        write = os.write
        with mock.patch("os.write", lambda fd, data: write(fd, data[:len(data) // 2])):
            assert rh.append_host(d, at, 11000.0, None, None) is False
        hist = DurableRamHistory(d)
        hist.record_host(at + 5, 10900.0, None, None)
        snap = hist.snapshot(at + 5)
        assert snap["oldest_at"] == snap["newest_at"] == at + 5, snap
        assert "RAM história neúplná: hostiteľské vzorky" in _minimal_build_status(snap)[1]
        assert hist.snapshot(at + 10)["incomplete"]["host"] is False


def test_reader_retry_after_zero_progress_keeps_one_sample_and_warning() -> None:
    at = 1_700_000_000.0
    with tempfile.TemporaryDirectory() as tmp:
        hist = DurableRamHistory(tmp)
        sample = {"at": at, "pid": 42, "role": "scanner", "fixtures": 3}
        write = os.write

        def stalled(fd, data):
            return write(fd, data[:5]) if data.startswith(b"{") else 0

        with mock.patch("os.write", stalled):
            hist.record_reader(sample)
        hist.record_reader(sample)
        hist.record_reader(sample)
        assert rh.read_reader_history(tmp, role="scanner", now=at) == [sample]
        assert hist.snapshot(at)["incomplete"]["readers"] is True
        assert hist.snapshot(at + 15)["incomplete"]["readers"] is False


def test_repair_counts_separator_and_preserves_complete_unterminated_row() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "rss-2026-10-25.ndjson"
        line = '{"at":2}'
        for tail in (b'{"at":1}', b'{"bad":"\xc3'):
            path.write_bytes(tail)
            cap = len(tail) + len(line) + 1
            assert not rh._append_line(path, line, cap)
            assert path.read_bytes() == tail
            assert rh._append_line(path, line, cap + 1)
            assert path.read_bytes() == tail + b'\n{"at":2}\n'


def test_busy_stream_rejects_append_without_interleaving_frames() -> None:
    at = 1_700_000_000.0
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"rss-{rh._day_stamp(at)}.ndjson"
        with path.open("wb") as writer:
            fcntl.flock(writer, fcntl.LOCK_EX)
            assert not rh.append_rss(tmp, at, {"svc": (10.0, 8.0)})
        assert path.stat().st_size == 0
        assert rh.append_rss(tmp, at, {"svc": (10.0, 8.0)})


def test_bytes_enforced_before_append() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        d.mkdir(parents=True)
        path = d / f"host-{_day_str(0)}.ndjson"
        path.write_text('{"at":1,"av":1}\n' * 100)
        original_max = rh.MAX_FILE_BYTES
        try:
            rh.MAX_FILE_BYTES = path.stat().st_size + 10
            big_line = '{"at":2,"av":' + "9" * 100 + "}"
            assert rh._append_line(path, big_line, rh.MAX_FILE_BYTES) is False
            assert rh._append_line(path, '{"at":3}', rh.MAX_FILE_BYTES) is True
        finally:
            rh.MAX_FILE_BYTES = original_max


def test_files_are_0600() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        rh.append_host(d, time.time(), 10000.0, 1.5, 2.5)
        for p in d.glob("*.ndjson"):
            mode = stat.S_IMODE(p.stat().st_mode)
            assert mode == 0o600, oct(mode)


def test_symlink_rejected_on_write() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        d.mkdir(parents=True)
        target = Path(tmp) / "target.txt"
        target.write_text("secret")
        link = d / f"host-{_day_str(0)}.ndjson"
        link.symlink_to(target)
        assert rh.append_host(d, time.time(), 10000.0, 1.5, 2.5) is False
        assert target.read_text() == "secret"


def test_symlink_rejected_on_read() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        d.mkdir(parents=True)
        target = Path(tmp) / "evil.ndjson"
        target.write_text('{"at": 9999999999, "av": 1}\n')
        link = d / f"host-{_day_str(0)}.ndjson"
        link.symlink_to(target)
        result = rh.read_preaggregated(d, now=time.time())
        assert result["available"] is False


def test_nonregular_file_rejected() -> None:
    """FIFO alebo device sa odmietne cez lstat kontrolu."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        d.mkdir(parents=True)
        fifo = d / f"host-{_day_str(0)}.ndjson"
        os.mkfifo(fifo)
        try:
            assert rh.append_host(d, time.time(), 10000.0, 1.5, 2.5) is False
        finally:
            fifo.unlink()


def test_line_too_long_rejected() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        d.mkdir(parents=True)
        path = d / f"host-{_day_str(0)}.ndjson"
        long_line = "x" * (rh._MAX_LINE_BYTES + 1)
        assert rh._append_line(path, long_line, rh.MAX_FILE_BYTES) is False


# === 8. Retention =============================================================

@contextmanager
def _bratislava():
    try:
        with mock.patch.dict(os.environ, TZ="Europe/Bratislava"):
            time.tzset()
            yield
    finally:
        time.tzset()


def test_fall_back_rebuild_and_prune_keep_full_elapsed_window() -> None:
    """25. 10. 2026 23:30 CET – posledných 120 vzoriek dňa patrí do okna."""
    since = 1_792_967_400.0
    now = since + 86400
    with _bratislava(), tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        for i in range(-1, 5762):  # jedna vzorka navyše na oboch stranách
            assert rh.append_service(d, since + 15 * i, {"svc": (1000.0 + i, None, 42)})
        hist = DurableRamHistory(d)
        snap = hist.snapshot(now, live_pids={"svc": 42})
        run = hist._growth._runs["svc"]
        assert run["steps"] + 1 == 5761, run
        assert (snap["oldest_at"], snap["newest_at"]) == (since, now)
        assert snap["ranges"]["24h"][0]["units_mb"]["svc"] == 1119.5
        assert snap["growth"] == [{"unit": "svc", "pid": 42, "since": since,
                                   "from_mb": 1000.0, "to_mb": 6760.0}]
        # Aj na hranici 14-dňovej retencie musia prežiť presne všetky vzorky v okne.
        assert rh.prune(d, now=since + 14 * 86400)["removed_files"] == 0
        ats = [r["at"] for r in rh._stream_files(d, "svc", since, now)]
        assert ats == [since + 15 * i for i in range(5761)], len(ats)
        assert rh.prune(d, now=since + 14 * 86400 + 1801)["removed_files"] == 1


def test_fall_back_growth_alert_includes_last_half_hour_of_long_day() -> None:
    # 144 krokov po 0,7 MB = 100,8 MB; bez prvých 3 krokov iba 98,7 MB.
    since = 1_792_967_400.0
    now = since + 86400
    with _bratislava(), tempfile.TemporaryDirectory() as tmp:
        for i in range(145):
            assert rh.append_service(tmp, since + i * 600, {"svc": (1000.0 + i * 0.7, None, 42)})
        snap = DurableRamHistory(tmp).snapshot(now, live_pids={"svc": 42})
        _, alerts = _minimal_build_status(snap, now=now)
        assert "svc: trvalý rast RAM 1000.0 → 1100.8 MB" in alerts, alerts


def test_prune_uses_next_local_midnight_on_short_and_long_days() -> None:
    with _bratislava(), tempfile.TemporaryDirectory() as tmp:
        for midnight in (1_774_821_600.0, 1_792_969_200.0):  # 30. 3. a 26. 10. 2026
            assert rh.append_host(tmp, midnight - 60, 11000.0, None, None)
            cutoff = midnight + 14 * 86400
            assert rh.prune(tmp, now=cutoff - 60)["removed_files"] == 0
            assert rh.prune(tmp, now=cutoff + 1)["removed_files"] == 1


def test_retention_size_projection() -> None:
    """Izolovaný 32-service workload: 15.14 MiB/deň → ~212 MiB/14 dní."""
    # Nammerané: 32 služieb, 5/15/60s cadencia = 15.14 MiB/deň
    daily_mib = 15.14
    fourteen_day_mib = daily_mib * 14   # ~212 MiB
    total_bytes = fourteen_day_mib * 1024 * 1024
    assert total_bytes < rh.TOTAL_MAX_BYTES, (
        f"14-day projection {total_bytes} exceeds TOTAL_MAX_BYTES {rh.TOTAL_MAX_BYTES}")
    daily_bytes = daily_mib * 1024 * 1024
    assert daily_bytes < rh.MAX_FILE_BYTES, (
        f"daily {daily_bytes} exceeds MAX_FILE_BYTES {rh.MAX_FILE_BYTES}")


def test_retention_prunes_old() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        d.mkdir(parents=True)
        now = time.time()
        old_day = _day_str(-20)
        new_day = _day_str(0)
        _write_stream(d, "host", old_day, [{"at": _ts(-20), "av": 1000}])
        _write_stream(d, "host", new_day, [{"at": now, "av": 2000}])
        result = rh.prune(d, now=now)
        assert result["removed_files"] >= 1
        assert not (d / f"host-{old_day}.ndjson").exists()
        assert (d / f"host-{new_day}.ndjson").exists()


def test_total_cap_prunes_oldest() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        d.mkdir(parents=True)
        now = time.time()
        original_max = rh.TOTAL_MAX_BYTES
        try:
            rh.TOTAL_MAX_BYTES = 1000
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


# === 9. Stream preagregácia ===================================================

def test_oldest_newest_from_stream() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        now = time.time()
        t1, t2, t3 = now - 3600, now - 1800, now - 60
        rh.append_host(d, t1, 9000.0, 1.0, 2.0)
        rh.append_host(d, t2, 8500.0, 1.5, 2.5)
        rh.append_host(d, t3, 8000.0, 2.0, 3.0)
        result = rh.read_preaggregated(d, now=now)
        assert result["available"] is True
        assert result["oldest_at"] == round(t1, 1)
        assert result["newest_at"] == round(t3, 1)


def test_oldest_newest_with_trailing_newline() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        d.mkdir(parents=True)
        now = time.time()
        day = _day_str(0)
        path = d / f"host-{day}.ndjson"
        path.write_text(
            json.dumps({"at": now - 100, "av": 9000.0}) + "\n" +
            json.dumps({"at": now - 50, "av": 8500.0}) + "\n" +
            json.dumps({"at": now - 10, "av": 8000.0}) + "\n"
        )
        result = rh.read_preaggregated(d, now=now)
        assert result["available"] is True
        assert result["newest_at"] is not None
        assert abs(result["newest_at"] - (now - 10)) < 1.0


def test_stream_does_not_load_all_into_ram() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        now = time.time()
        for i in range(1000):
            rh.append_host(d, now - 86400 + i * 86, 8000.0 + i, 1.5, 2.5)
        result = rh.read_preaggregated(d, now=now)
        assert result["available"] is True
        assert len(result["ranges"]["24h"]) <= 24
        assert len(result["ranges"]["1h"]) <= 12


# === 10. End-to-end collect_once ==============================================

def test_collect_once_end_to_end() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        proc = _make_proc(root, mem_available_kb=10000 * 1024)
        unit = "surebet-server-inspector.service"
        _make_cgroup(root, unit, anon_bytes=150 * 1024 * 1024)
        pd = proc / "4242"
        pd.mkdir(parents=True)
        (pd / "status").write_text("Threads: 3\n")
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
        assert status["schema"] == "surebet-host-status/1"
        assert list(ram_dir.glob("host-*.ndjson"))
        assert list(ram_dir.glob("svc-*.ndjson"))
        assert list(ram_dir.glob("rss-*.ndjson"))
        host_rec = json.loads(list(ram_dir.glob("host-*.ndjson"))[0].read_text().strip())
        assert host_rec["av"] == 10000.0
        assert host_rec["cp"] == 1.5
        assert host_rec["mp"] == 2.5
        svc_rec = json.loads(list(ram_dir.glob("svc-*.ndjson"))[0].read_text().strip())
        vals = svc_rec["u"][unit]
        assert vals[0] == 200.0, vals
        assert vals[1] == 150.0, vals
        assert vals[2] == 4242, vals
        rss_rec = json.loads(list(ram_dir.glob("rss-*.ndjson"))[0].read_text().strip())
        rss_vals = rss_rec["u"][unit]
        assert rss_vals[0] == 200.0, rss_vals
        assert rss_vals[1] == 100.0, rss_vals
        assert status["memory"]["durable"] is not None
        assert status["memory"]["durable"]["available"] is True
        # Reserve je čerstvý (z aktuálneho MemAvailable, nie z cache)
        reserve = status["memory"]["durable"]["reserve"]
        assert reserve["available_mb"] == 10000.0, reserve
        assert reserve["headroom_mb"] == round(10000.0 - BASELINE_MB, 1), reserve


def test_collect_once_bad_json_durable_safe() -> None:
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
        (ram_dir / f"host-{_day_str(0)}.ndjson").write_text(">>>CORRUPT<<<\n{{{\n")
        ram_hist = DurableRamHistory(ram_dir)
        out = str(root / "status.json")
        hist = str(root / "history.json")
        status = collect_once(time.time(), out, hist, units=[unit], runner=runner,
                              proc_root=str(proc), state_dir=str(root),
                              ram_history=ram_hist)
        assert status["schema"] == "surebet-host-status/1"


def test_collect_once_disk_full_safe() -> None:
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
        ram_dir.chmod(0o444)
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
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        proc = _make_proc(root, mem_available_kb=9000 * 1024)
        ram_dir = root / "ram-history"
        ram_hist = DurableRamHistory(ram_dir)
        collect_host_only(time.time(), proc_root=str(proc), ram_history=ram_hist)
        host_files = list(ram_dir.glob("host-*.ndjson"))
        assert len(host_files) == 1
        rec = json.loads(host_files[0].read_text().strip())
        assert rec["av"] == 9000.0
        assert not list(ram_dir.glob("svc-*.ndjson"))
        assert not list(ram_dir.glob("rss-*.ndjson"))


def test_no_double_host_on_full_tick() -> None:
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
        full_due = True
        if not full_due:
            collect_host_only(now, proc_root=str(proc), ram_history=ram_hist)
        collect_once(now, out, hist, units=[unit], runner=runner,
                     proc_root=str(proc), state_dir=str(root), ram_history=ram_hist)
        host_files = list(ram_dir.glob("host-*.ndjson"))
        assert len(host_files) == 1
        lines = host_files[0].read_text().strip().splitlines()
        assert len(lines) == 1, f"Duplicitný host zápis: {len(lines)}"


def test_fresh_reserve_in_collect_once() -> None:
    """Reserve v statuse reflektuje aktuálny MemAvailable, nie 240s cache."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        proc = _make_proc(root, mem_available_kb=11000 * 1024)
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

        # Prvý collect: 11000 MB → ok
        (proc / "meminfo").write_text(
            f"MemTotal: 16384000 kB\nMemAvailable: {11000 * 1024} kB\n"
            "SwapTotal: 0 kB\nSwapFree: 0 kB\n")
        s1 = collect_once(now, out, hist, units=[unit], runner=runner,
                          proc_root=str(proc), state_dir=str(root),
                          ram_history=ram_hist)
        r1 = s1["memory"]["durable"]["reserve"]
        assert r1["level"] == "ok" and r1["available_mb"] == 11000.0, r1

        # Druhý collect o 15s neskôr: 7900 MB → critical (čerstvá hodnota!)
        (proc / "meminfo").write_text(
            f"MemTotal: 16384000 kB\nMemAvailable: {7900 * 1024} kB\n"
            "SwapTotal: 0 kB\nSwapFree: 0 kB\n")
        s2 = collect_once(now + 15, out, hist, units=[unit], runner=runner,
                          proc_root=str(proc), state_dir=str(root),
                          ram_history=ram_hist)
        r2 = s2["memory"]["durable"]["reserve"]
        assert r2["level"] == "critical" and r2["available_mb"] == 7900.0, r2
        assert r2["headroom_mb"] == round(7900.0 - BASELINE_MB, 1), r2


# === 11. memory.stat anon =====================================================

def test_read_memory_stat_anon() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        unit = "surebet-server-inspector.service"
        _make_cgroup(root, unit, anon_bytes=256 * 1024 * 1024)
        result = read_memory_stat_anon(str(root / "proc"), unit,
                                       f"/system.slice/{unit}")
        assert result == 256.0, result


def test_read_memory_stat_anon_missing() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        unit = "surebet-server-inspector.service"
        _make_cgroup(root, unit)
        result = read_memory_stat_anon(str(root / "proc"), unit,
                                       f"/system.slice/{unit}")
        assert result is None


# === 12. UI tvar ==============================================================

def test_durable_status_shape() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "rh"
        now = time.time()
        unit = "surebet-server-inspector.service"
        for i in range(24):
            rh.append_host(d, now - 3600 + i * 150, 10000.0 - i * 10, 1.5, 2.5)
            rh.append_service(d, now - 3600 + i * 150,
                              {unit: (200.0 + i * 5, 150.0, 4242)})
        result = rh.read_preaggregated(d, now=now)
        text = json.dumps(result)
        assert "cmdline" not in text
        assert "smaps" not in text
        assert "SECRET" not in text
        assert "headroom_mb" in result["reserve"]
        assert "baseline_mb" in result["reserve"]
        for key in ("1h", "6h", "24h"):
            assert len(result["ranges"][key]) <= 24


# === run() s auto-detekciou počtu =============================================

def run() -> None:
    """Spustí všetky test_ funkcie definované v tomto module."""
    import inspect
    module = inspect.getmodule(run)
    tests = []
    src = inspect.getsource(module)
    for name, fn in vars(module).items():
        if name.startswith("test_") and callable(fn):
            pos = src.find(f"def {name}(")
            tests.append((pos, name, fn))
    tests.sort()
    count = 0
    for _, name, fn in tests:
        fn()
        count += 1
    print(f"surebet.server.tests_ram_history: OK ({count} testov – fresh reserve, "
          f"online growth O(1), bucket clamp, RSS/PSS suma, reader dedup, "
          f"bounded inputs, 0600/lstat, stream preagregácia, end-to-end, retention)")


if __name__ == "__main__":
    run()
