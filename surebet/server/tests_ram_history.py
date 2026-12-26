"""Offline regression testy trvalej 14-dňovej RAM histórie a reader-memory kontraktu.

Všetky vstupy sú syntetické v tmp adresároch. Žiadny skutočný /proc, systemd,
žurnál ani produkčný stav sa nečíta. Príkazový riadok procesov sa nikdy neotvára.
"""
from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path

from . import ram_history as rh


def _write_raw(directory: Path, day: str, records: list[dict]) -> Path:
    path = directory / f"raw-{day}.ndjson"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        for rec in records:
            f.write(json.dumps(rec, separators=(",", ":")) + "\n")
    return path


def _ts(day_offset: int, hour: int = 12, minute: int = 0) -> float:
    """Epoch pre deň offsetnutý od dneška (lokálna časová zóna)."""
    now = time.time()
    day_start = now - (now % 86400)
    return day_start + day_offset * 86400 + hour * 3600 + minute * 60


def _day_str(day_offset: int) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(_ts(day_offset)))


# === 1. Append-only zápis a základné čítanie ==================================

def test_append_and_read_preaggregated() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "ram-history"
        now = time.time()
        # 24 vzoriek za poslednú hodinu (každých 150 s)
        for i in range(24):
            at = now - 3600 + i * 150
            assert rh.append_sample(d, at, 8000.0 - i * 10,
                                    {"surebet-server-inspector.service": 200.0 + i * 5})
        result = rh.read_preaggregated(d, now=now)
        assert result["available"] is True, result
        assert "1h" in result["ranges"] and "6h" in result["ranges"] and "24h" in result["ranges"]
        assert len(result["ranges"]["1h"]) <= 12, result["ranges"]["1h"]
        assert len(result["ranges"]["6h"]) <= 24
        assert len(result["ranges"]["24h"]) <= 24
        assert result["reserve"]["level"] in ("ok", "warn", "critical")
        assert result["oldest_at"] is not None and result["newest_at"] is not None
        # raw súbor existuje a je append-only (jeden riadok na vzorku)
        raw_files = list(d.glob("raw-*.ndjson"))
        assert len(raw_files) >= 1
        total_lines = sum(len(p.read_text().strip().splitlines()) for p in raw_files)
        assert total_lines == 24, total_lines


def test_append_empty_sample_rejected() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "ram-history"
        # žiadne units ani available = nič na uloženie
        assert rh.append_sample(d, time.time(), None, {}) is False
        assert not list(d.glob("raw-*.ndjson"))


def test_append_null_values_skipped() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "ram-history"
        now = time.time()
        rh.append_sample(d, now, None, {"unit-a": None, "unit-b": 100.0})
        result = rh.read_preaggregated(d, now=now)
        assert result["available"] is True
        # unit-a s null sa neuložil, unit-b áno
        found = False
        for rng in result["ranges"].values():
            for pt in rng:
                if "unit-b" in pt.get("units_mb", {}):
                    found = True
                assert "unit-a" not in pt.get("units_mb", {})
        assert found


# === 2. Retention 14 dní =======================================================

def test_retention_prunes_old_files() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "ram-history"
        d.mkdir(parents=True)
        now = time.time()
        # súbory: 20 dní starý (maže sa), 10 dní starý (ostáva), dnešný (ostáva)
        old_day = _day_str(-20)
        mid_day = _day_str(-10)
        today = _day_str(0)
        _write_raw(d, old_day, [{"at": _ts(-20), "available_mb": 1000, "units_mb": {"a": 50}}])
        _write_raw(d, mid_day, [{"at": _ts(-10), "available_mb": 2000, "units_mb": {"a": 60}}])
        _write_raw(d, today, [{"at": now, "available_mb": 3000, "units_mb": {"a": 70}}])
        # aj readers súbor starý
        (d / f"readers-{old_day}.ndjson").write_text('{"at": 1}\n')
        result = rh.prune(d, now=now)
        assert result["removed_files"] >= 2, result   # raw + readers starý
        assert not (d / f"raw-{old_day}.ndjson").exists()
        assert not (d / f"readers-{old_day}.ndjson").exists()
        assert (d / f"raw-{mid_day}.ndjson").exists()
        assert (d / f"raw-{today}.ndjson").exists()


def test_retention_empty_dir_safe() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "neexistuje"
        result = rh.prune(d, now=time.time())
        assert result == {"removed_files": 0, "freed_bytes": 0}


def test_total_size_cap_prunes_oldest() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "ram-history"
        d.mkdir(parents=True)
        now = time.time()
        # vytvor viac denných súborov, ktoré spolu prekročia TOTAL_MAX_BYTES
        # (použijeme malé súbory a znížime strop cez monkeypatch)
        original_max = rh.TOTAL_MAX_BYTES
        try:
            rh.TOTAL_MAX_BYTES = 500  # veľmi malý strop pre test
            for offset in range(-5, 1):
                day = _day_str(offset)
                # ~200 bajtov na súbor
                recs = [{"at": _ts(offset) + i, "available_mb": 1000,
                         "units_mb": {"unit-with-long-name": 100.0 + i}}
                        for i in range(5)]
                _write_raw(d, day, recs)
            result = rh.prune(d, now=now)
            # najstaršie súbory sa zmazali, newest ostal
            remaining = list(d.glob("raw-*.ndjson"))
            total_bytes = sum(p.stat().st_size for p in remaining)
            assert total_bytes <= 500 or len(remaining) <= 1, (total_bytes, remaining)
            assert result["removed_files"] > 0
        finally:
            rh.TOTAL_MAX_BYTES = original_max


# === 3. Korupcia a chýbajúce súbory ============================================

def test_corrupt_lines_skipped() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "ram-history"
        d.mkdir(parents=True)
        now = time.time()
        day = _day_str(0)
        path = d / f"raw-{day}.ndjson"
        path.write_text(
            '{"at": ' + str(now - 100) + ', "available_mb": 5000, "units_mb": {"a": 100}}\n'
            'toto nie je json\n'
            '{"at": "zle", "available_mb": 1}\n'
            '{"at": ' + str(now - 50) + ', "available_mb": 4000, "units_mb": {"a": 150}}\n'
            '[1,2,3]\n'
            '{"at": ' + str(now) + ', "available_mb": 3000, "units_mb": {"a": 200}}\n'
        )
        result = rh.read_preaggregated(d, now=now)
        assert result["available"] is True
        # 3 platné vzorky prežili, 3 poškodené sa preskočili
        assert result["newest_at"] == round(now, 1)


def test_missing_directory_safe() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "neexistuje"
        result = rh.read_preaggregated(d, now=time.time())
        assert result["available"] is False
        assert result["ranges"] == {}
        assert result["growth"] == []


def test_disk_full_append_safe() -> None:
    """Simulácia plného disku: append do read-only adresára nesmie vyhodiť."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "ram-history"
        d.mkdir(parents=True)
        readonly = d / "readonly"
        readonly.mkdir()
        readonly.chmod(0o444)
        try:
            # append zlyhá potichu (PermissionError → OSError)
            result = rh.append_sample(readonly, time.time(), 1000.0, {"a": 50.0})
            assert result is False
        finally:
            readonly.chmod(0o755)


# === 4. Restarty a medzery v dátach ============================================

def test_growth_restart_aware_gap_breaks_series() -> None:
    """Medzera > GROWTH_MAX_GAP_SEC preruší rad – rast pred medzerou sa nepočíta."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "ram-history"
        now = time.time()
        unit = "surebet-server-inspector.service"
        # Segment 1: rast 100→500 MB za hodinu (spĺňa growth)
        # Medzera: 2 hodiny nič (reštart)
        # Segment 2: stabilných 200 MB (žiadny rast)
        base = now - 4 * 3600
        for i in range(12):
            at = base + i * 300  # každých 5 min
            rh.append_sample(d, at, 8000.0, {unit: 100.0 + i * 36})
        # medzera 2 hodiny
        seg2_start = base + 12 * 300 + 2 * 3600
        for i in range(12):
            at = seg2_start + i * 300
            rh.append_sample(d, at, 8000.0, {unit: 200.0})
        result = rh.read_preaggregated(d, now=now)
        # Rast v segmente 1 sa nepočíta – posledný segment (aktuálny beh) je plochý
        growth_units = [g["unit"] for g in result["growth"]]
        assert unit not in growth_units, result["growth"]


def test_growth_detected_on_sustained_rise() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "ram-history"
        now = time.time()
        unit = "surebet-server-scanner.service"
        # 2 hodiny kontinuálneho rastu 100→400 MB, každých 5 min, bez medzier
        base = now - 2 * 3600
        for i in range(24):
            at = base + i * 300
            rh.append_sample(d, at, 8000.0, {unit: 100.0 + i * 13})
        result = rh.read_preaggregated(d, now=now)
        growth = result["growth"]
        assert len(growth) == 1, growth
        assert growth[0]["unit"] == unit
        assert growth[0]["to_mb"] > growth[0]["from_mb"]
        assert growth[0]["to_mb"] - growth[0]["from_mb"] >= rh.GROWTH_MIN_DELTA_MB


def test_growth_fluctuating_rejected() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "ram-history"
        now = time.time()
        unit = "surebet-server-gateway.service"
        base = now - 2 * 3600
        # oscilácia: hore-dole, nie udržaný rast
        values = [100, 300, 120, 350, 130, 400, 140, 450, 150, 500, 160, 550,
                  170, 600, 180, 650, 190, 700, 200, 750, 210, 800, 220, 850]
        for i, v in enumerate(values):
            rh.append_sample(d, base + i * 300, 8000.0, {unit: float(v)})
        result = rh.read_preaggregated(d, now=now)
        growth_units = [g["unit"] for g in result["growth"]]
        assert unit not in growth_units, result["growth"]


def test_growth_stale_segment_ignored() -> None:
    """Posledný bod segmentu starší než GROWTH_MAX_GAP_SEC = služba nebeží, ignoruj."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "ram-history"
        now = time.time()
        unit = "surebet-server-inspector.service"
        # rast pred 3 hodinami, potom nič (služba sa zastavila)
        base = now - 5 * 3600
        for i in range(24):
            at = base + i * 300
            rh.append_sample(d, at, 8000.0, {unit: 100.0 + i * 13})
        result = rh.read_preaggregated(d, now=now)
        growth_units = [g["unit"] for g in result["growth"]]
        assert unit not in growth_units, result["growth"]


# === 5. Reserve warning ========================================================

def test_reserve_critical_low_available() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "ram-history"
        now = time.time()
        for i in range(12):
            rh.append_sample(d, now - 3600 + i * 300, 500.0, {"a": 100.0})
        result = rh.read_preaggregated(d, now=now)
        assert result["reserve"]["level"] == "critical", result["reserve"]


def test_reserve_warn_low_available() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "ram-history"
        now = time.time()
        for i in range(12):
            rh.append_sample(d, now - 3600 + i * 300, 1500.0, {"a": 100.0})
        result = rh.read_preaggregated(d, now=now)
        assert result["reserve"]["level"] == "warn", result["reserve"]


def test_reserve_falling_trend() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "ram-history"
        now = time.time()
        # 90 minút dát: pred hodinou 8000 MB, teraz ~6000 MB → pokles > 512 MB prah
        for i in range(36):
            at = now - 5400 + i * 150
            avail = 8000.0 - i * 57.0  # lineárny pokles na ~6000
            rh.append_sample(d, at, avail, {"a": 100.0})
        result = rh.read_preaggregated(d, now=now)
        assert result["reserve"]["trend"] == "falling", result["reserve"]
        assert result["reserve"]["level"] in ("warn", "ok"), result["reserve"]


def test_reserve_stable_trend() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "ram-history"
        now = time.time()
        for i in range(36):
            rh.append_sample(d, now - 5400 + i * 150, 8000.0, {"a": 100.0})
        result = rh.read_preaggregated(d, now=now)
        assert result["reserve"]["trend"] == "stable", result["reserve"]
        assert result["reserve"]["level"] == "ok", result["reserve"]


def test_reserve_unknown_no_data() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "ram-history"
        result = rh.read_preaggregated(d, now=time.time())
        assert result["reserve"]["level"] == "unknown"


# === 6. reader-memory.json kontrakt ============================================

def test_reader_valid_sample() -> None:
    now = time.time()
    body = {"version": 1, "pid": 1234, "at": now - 10,
            "fixtures": 100, "markets": 500, "selections": 2000,
            "vector_pairs": 50, "vector_fixtures": 30,
            "allocated_blocks": 42,
            "arena_count": 4, "arena_used_bytes": 1024000,
            "arena_bytes": 2048000, "arena_at": now - 10}
    result = rh.validate_reader_sample(body, role="inspector", now=now,
                                       active_main_pid=1234)
    assert result is not None, result
    assert result["pid"] == 1234
    assert result["fixtures"] == 100
    assert result["arena"]["arena_count"] == 4
    assert result["role"] == "inspector"


def test_reader_null_counts_stay_null() -> None:
    now = time.time()
    body = {"version": 1, "pid": 1234, "at": now - 10,
            "fixtures": None, "markets": None, "selections": 100}
    result = rh.validate_reader_sample(body, role="scanner", now=now,
                                       active_main_pid=1234)
    assert result is not None
    assert result["fixtures"] is None      # null ostáva null, nie 0
    assert result["markets"] is None
    assert result["selections"] == 100


def test_reader_stale_sample_rejected() -> None:
    now = time.time()
    body = {"version": 1, "pid": 1234, "at": now - 200}  # > 150 s
    assert rh.validate_reader_sample(body, role="inspector", now=now,
                                     active_main_pid=1234) is None


def test_reader_future_sample_rejected() -> None:
    now = time.time()
    body = {"version": 1, "pid": 1234, "at": now + 60}  # > 30 s tolerancia
    assert rh.validate_reader_sample(body, role="inspector", now=now,
                                     active_main_pid=1234) is None


def test_reader_pid_mismatch_rejected() -> None:
    now = time.time()
    body = {"version": 1, "pid": 9999, "at": now - 10}
    assert rh.validate_reader_sample(body, role="inspector", now=now,
                                     active_main_pid=1234) is None


def test_reader_wrong_version_rejected() -> None:
    now = time.time()
    body = {"version": 2, "pid": 1234, "at": now - 10}
    assert rh.validate_reader_sample(body, role="inspector", now=now,
                                     active_main_pid=1234) is None


def test_reader_arena_aged_out() -> None:
    """Arena polia staršie než 10 min sa ignorujú, count polia ostávajú."""
    now = time.time()
    body = {"version": 1, "pid": 1234, "at": now - 10,
            "fixtures": 100,
            "arena_count": 4, "arena_used_bytes": 1024000,
            "arena_bytes": 2048000, "arena_at": now - 700}  # > 600 s
    result = rh.validate_reader_sample(body, role="inspector", now=now,
                                       active_main_pid=1234)
    assert result is not None
    assert result["fixtures"] == 100
    assert "arena" not in result     # staré arena polia sa zahodili


def test_reader_arena_fresh_accepted() -> None:
    now = time.time()
    body = {"version": 1, "pid": 1234, "at": now - 10,
            "fixtures": 100,
            "arena_count": 4, "arena_used_bytes": 1024000,
            "arena_bytes": 2048000, "arena_at": now - 120}  # < 600 s
    result = rh.validate_reader_sample(body, role="inspector", now=now,
                                       active_main_pid=1234)
    assert result is not None
    assert result["arena"]["arena_count"] == 4
    assert result["arena"]["arena_used_bytes"] == 1024000


def test_reader_negative_counts_rejected() -> None:
    now = time.time()
    body = {"version": 1, "pid": 1234, "at": now - 10,
            "fixtures": -5, "markets": 100}
    result = rh.validate_reader_sample(body, role="inspector", now=now,
                                       active_main_pid=1234)
    assert result is not None
    assert result["fixtures"] is None     # záporná hodnota = neznáma, nie -5
    assert result["markets"] == 100


def test_reader_bool_counts_rejected() -> None:
    now = time.time()
    body = {"version": 1, "pid": 1234, "at": now - 10,
            "fixtures": True, "markets": 100}
    result = rh.validate_reader_sample(body, role="inspector", now=now,
                                       active_main_pid=1234)
    assert result is not None
    assert result["fixtures"] is None     # bool nie je platný count


def test_read_reader_memory_file() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        state = Path(tmp)
        now = time.time()
        # platný súbor
        rdir = state / "inspector"
        rdir.mkdir(parents=True)
        (rdir / "reader-memory.json").write_text(json.dumps({
            "version": 1, "pid": 1234, "at": now - 10, "fixtures": 42}))
        result = rh.read_reader_memory(state, "inspector", now=now, active_main_pid=1234)
        assert result is not None and result["fixtures"] == 42
        # chýbajúci súbor
        assert rh.read_reader_memory(state, "scanner", now=now, active_main_pid=1234) is None
        # poškodený JSON
        (rdir / "reader-memory.json").write_text("nie je json{{{")
        assert rh.read_reader_memory(state, "inspector", now=now, active_main_pid=1234) is None
        # príliš veľký súbor
        (rdir / "reader-memory.json").write_text("x" * (rh.READER_FILE_MAX_BYTES + 1))
        assert rh.read_reader_memory(state, "inspector", now=now, active_main_pid=1234) is None
        # neznáma rola
        assert rh.read_reader_memory(state, "hacker", now=now, active_main_pid=1234) is None


def test_reader_append_and_dedup() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "ram-history"
        now = time.time()
        sample = {"version": 1, "pid": 1234, "at": round(now - 10, 1),
                  "role": "inspector", "fixtures": 100, "markets": 500,
                  "selections": 2000, "vector_pairs": 50, "vector_fixtures": 30,
                  "allocated_blocks": None}
        assert rh.append_reader_sample(d, sample) is True
        # rovnaká vzorka ešte raz (deduplikácia pri čítaní)
        assert rh.append_reader_sample(d, sample) is True
        # iná vzorka
        sample2 = dict(sample, at=round(now - 5, 1), fixtures=110)
        assert rh.append_reader_sample(d, sample2) is True
        history = rh.read_reader_history(d, role="inspector", now=now)
        assert len(history) == 2, history     # dedup odstránil duplicitu
        assert history[0]["fixtures"] == 100
        assert history[1]["fixtures"] == 110
        # iná rola nevráti nič
        assert rh.read_reader_history(d, role="scanner", now=now) == []


def test_reader_append_invalid_sample_rejected() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "ram-history"
        assert rh.append_reader_sample(d, {"at": 0}) is False
        assert rh.append_reader_sample(d, {"at": "zle"}) is False
        assert rh.append_reader_sample(d, None) is False


# === 7. DurableRamHistory trieda (integrácia) ==================================

def test_durable_ram_history_record_and_snapshot() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "ram-history"
        hist = rh.DurableRamHistory(d)
        now = time.time()
        for i in range(10):
            hist.record(now - 1500 + i * 150, 8000.0 - i * 100,
                        {"surebet-server-inspector.service": 200.0 + i * 10})
        snap = hist.snapshot(now)
        assert snap["available"] is True
        assert "1h" in snap["ranges"]
        # cache: druhý snapshot vráti to isté bez prepočtu
        snap2 = hist.snapshot(now)
        assert snap2 is snap


def test_durable_ram_history_record_reader() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "ram-history"
        hist = rh.DurableRamHistory(d)
        now = time.time()
        hist.record_reader({"version": 1, "pid": 1234, "at": round(now - 10, 1),
                            "role": "inspector", "fixtures": 42})
        hist.record_reader(None)     # None sa ignoruje
        files = list(d.glob("readers-*.ndjson"))
        assert len(files) == 1
        lines = files[0].read_text().strip().splitlines()
        assert len(lines) == 1


def test_durable_ram_history_prune_on_rollup() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "ram-history"
        d.mkdir(parents=True)
        # starý súbor, ktorý sa má pri rollupe zmazať
        old_day = _day_str(-20)
        _write_raw(d, old_day, [{"at": _ts(-20), "available_mb": 1000}])
        hist = rh.DurableRamHistory(d)
        now = time.time()
        # prvý record spustí rollup (last_rollup_at=0)
        hist.record(now, 8000.0, {"a": 100.0})
        assert not (d / f"raw-{old_day}.ndjson").exists()


# === 8. Preagregácia – buckety a limity ========================================

def test_bucketize_respects_max_points() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "ram-history"
        now = time.time()
        # 48 vzoriek za 24 hodín (každých 30 min) → 24h range má max 24 bodov
        for i in range(48):
            rh.append_sample(d, now - 86400 + i * 1800, 8000.0,
                             {"a": 100.0 + i})
        result = rh.read_preaggregated(d, now=now)
        assert len(result["ranges"]["24h"]) <= 24, len(result["ranges"]["24h"])
        assert len(result["ranges"]["1h"]) <= 12
        assert len(result["ranges"]["6h"]) <= 24


def test_bucketize_gaps_not_zero_filled() -> None:
    """Prázdne buckety sa vynechajú – medzera nie je nula."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "ram-history"
        now = time.time()
        # iba 2 vzorky s veľkou medzerou
        rh.append_sample(d, now - 7200, 8000.0, {"a": 100.0})
        rh.append_sample(d, now - 60, 7000.0, {"a": 200.0})
        result = rh.read_preaggregated(d, now=now)
        pts = result["ranges"]["6h"]
        # žiadny bod nesmie mať vymyslenú nulu za medzeru
        for pt in pts:
            if "units_mb" in pt:
                assert pt["units_mb"].get("a", 0) > 0


def test_no_cmdline_never_read() -> None:
    """Raw súbory nesmú obsahovať cmdline ani secrets – len numerické MB."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "ram-history"
        now = time.time()
        rh.append_sample(d, now, 8000.0, {"surebet-server-inspector.service": 200.0})
        for p in d.glob("*.ndjson"):
            text = p.read_text()
            assert "cmdline" not in text
            assert "SECRET" not in text
            assert "token" not in text
            assert "/proc/" not in text


def run() -> None:
    test_append_and_read_preaggregated()
    test_append_empty_sample_rejected()
    test_append_null_values_skipped()
    test_retention_prunes_old_files()
    test_retention_empty_dir_safe()
    test_total_size_cap_prunes_oldest()
    test_corrupt_lines_skipped()
    test_missing_directory_safe()
    test_disk_full_append_safe()
    test_growth_restart_aware_gap_breaks_series()
    test_growth_detected_on_sustained_rise()
    test_growth_fluctuating_rejected()
    test_growth_stale_segment_ignored()
    test_reserve_critical_low_available()
    test_reserve_warn_low_available()
    test_reserve_falling_trend()
    test_reserve_stable_trend()
    test_reserve_unknown_no_data()
    test_reader_valid_sample()
    test_reader_null_counts_stay_null()
    test_reader_stale_sample_rejected()
    test_reader_future_sample_rejected()
    test_reader_pid_mismatch_rejected()
    test_reader_wrong_version_rejected()
    test_reader_arena_aged_out()
    test_reader_arena_fresh_accepted()
    test_reader_negative_counts_rejected()
    test_reader_bool_counts_rejected()
    test_read_reader_memory_file()
    test_reader_append_and_dedup()
    test_reader_append_invalid_sample_rejected()
    test_durable_ram_history_record_and_snapshot()
    test_durable_ram_history_record_reader()
    test_durable_ram_history_prune_on_rollup()
    test_bucketize_respects_max_points()
    test_bucketize_gaps_not_zero_filled()
    test_no_cmdline_never_read()
    print("surebet.server.tests_ram_history: OK (36 testov – append/retention/korupcia/"
          "restarty/rezerva/reader-kontrakt/preagregácia)")


if __name__ == "__main__":
    run()
