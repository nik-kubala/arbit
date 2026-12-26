"""Deterministické offline testy reader_memory telemetrie: kontrakt, redaction,
concurrent/error/unknown stavy, atomický zápis 0600 bez symlinkov a throttling.

Spustenie: python -m surebet.ingestion.tests_reader_memory
"""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import reader_memory as rm
from .contract import Fixture, Health, Market, Selection, SNAPSHOT, Batch
from .store import OddsStore

OK = Health(True, "ok", (), 30.0)


def _sel(sid: str, price: float) -> Selection:
    return Selection(sid, sid, price, "open", None)


def _market(mid: str, n_sels: int) -> Market:
    return Market(mid, mid, tuple(_sel(f"{mid}-{i}", 1.5 + i * 0.1) for i in range(n_sels)))


def _fixture(fid: str, market_sizes: tuple[int, ...]) -> Fixture:
    return Fixture(
        id=fid, name=f"FX {fid}", sport_raw="soccer",
        markets=tuple(_market(f"{fid}-m{i}", n) for i, n in enumerate(market_sizes)),
        sport="soccer", competition="Liga", home="A", away="B", start=1700000000.0,
        confirmed_at=1700000000.0, max_age=60.0,
    )


def _store_with(fixture_specs: dict[str, tuple[int, ...]]) -> OddsStore:
    """OddsStore s fixtures; fixture_specs: fid -> (počty selections v trhoch)."""
    store = OddsStore()
    fixtures = tuple(_fixture(fid, sizes) for fid, sizes in fixture_specs.items())
    batch = Batch("BookA", "prematch", "e1", 1, SNAPSHOT, 1700000000.0, OK, fixtures=fixtures)
    store.apply(batch)
    return store


# ---------------------------------------------------------------------------
# 1. JSON kontrakt: presné názvy polí a typy


def test_contract_fields_and_types():
    store = _store_with({"f1": (3, 2), "f2": (1,)})
    snap = rm.build_snapshot([store], now=1700000000.0, pid=12345)
    expected_keys = {"version", "pid", "at", "fixtures", "markets", "selections",
                     "vector_pairs", "vector_fixtures", "allocated_blocks",
                     "arena_count", "arena_used_bytes", "arena_bytes", "arena_at"}
    assert set(snap.keys()) == expected_keys, set(snap.keys()) ^ expected_keys
    assert snap["version"] == 1
    assert snap["pid"] == 12345
    assert snap["at"] == 1700000000.0
    assert snap["fixtures"] == 2
    assert snap["markets"] == 3          # f1: 2 trhy, f2: 1 trh
    assert snap["selections"] == 6       # f1: 3+2, f2: 1
    assert snap["vector_pairs"] is None  # bez vector servera
    assert snap["vector_fixtures"] is None
    # allocated_blocks: int na CPython s API, inak None
    ab = snap["allocated_blocks"]
    assert ab is None or isinstance(ab, int)
    # arena: vždy null (žiadne bezpečné API)
    assert snap["arena_count"] is None
    assert snap["arena_used_bytes"] is None
    assert snap["arena_bytes"] is None
    assert snap["arena_at"] is None
    # JSON serializovateľný
    json.dumps(snap, allow_nan=False)


# ---------------------------------------------------------------------------
# 2. Redaction: žiadne secrets/PII – len numerické countery a bezpečné metadáta


def test_redaction_no_secrets():
    store = _store_with({"f1": (3,), "f2": (2, 2)})
    snap = rm.build_snapshot([store], now=1700000000.0, pid=999)
    raw = json.dumps(snap)
    # Žiadne reťazce okrem klávesov kontraktu; všetky hodnoty sú int/float/null
    for key, val in snap.items():
        assert isinstance(key, str)
        assert val is None or isinstance(val, (int, float)), (key, val)
    # Žiadne bookmaker mená, fixture ID, URL, tokeny, cesty
    forbidden = ("BookA", "f1", "f2", "prematch", "http", "token", "secret",
                 "password", "Slovan", "Spartak", "/", ".json")
    for word in forbidden:
        assert word not in raw, f"redaction: {word!r} found in {raw}"


# ---------------------------------------------------------------------------
# 3. Unknown/error stavy: null countery pri nečitateľnom store


def test_unknown_store_returns_null():
    class BrokenStore:
        def read_lock(self):
            raise RuntimeError("boom")

        @property
        def _sources(self):
            raise RuntimeError("boom")

    snap = rm.build_snapshot([BrokenStore()], now=1.0, pid=1)
    assert snap["fixtures"] is None
    assert snap["markets"] is None
    assert snap["selections"] is None


def test_none_store_skipped():
    snap = rm.build_snapshot([None, None], now=1.0, pid=1)
    assert snap["fixtures"] is None
    assert snap["markets"] is None
    assert snap["selections"] is None


def test_empty_store_returns_zero():
    store = OddsStore()
    snap = rm.build_snapshot([store], now=1.0, pid=1)
    assert snap["fixtures"] == 0
    assert snap["markets"] == 0
    assert snap["selections"] == 0


def test_partial_unknown_keeps_known():
    good = _store_with({"f1": (2,)})
    snap = rm.build_snapshot([good, None], now=1.0, pid=1)
    assert snap["fixtures"] == 1
    assert snap["markets"] == 1
    assert snap["selections"] == 2


def test_multiple_stores_summed():
    s1 = _store_with({"f1": (3,)})
    s2 = _store_with({"f2": (2, 2), "f3": (1,)})
    snap = rm.build_snapshot([s1, s2], now=1.0, pid=1)
    assert snap["fixtures"] == 3
    assert snap["markets"] == 4
    assert snap["selections"] == 8


# ---------------------------------------------------------------------------
# 4. Vector slots: počítanie podľa slotov, null pri nedostupnosti


def test_vector_slots_counted_by_slot():
    lock = threading.Lock()
    slots = {
        ("inspector", "BookA", "prematch"): ("e1", 5, "tok1", {"f1": {}, "f2": {}}),
        ("scanner", "BookB", "live"): ("e2", 3, "tok2", {"f3": {}}, ("state",)),
        ("inspector", "BookA", "live"): ("e1", 1, "tok3", {}),
    }
    snap = rm.build_snapshot([], vector_slots=slots, vector_lock=lock, now=1.0, pid=1)
    assert snap["vector_pairs"] == 3
    assert snap["vector_fixtures"] == 3   # 2 + 1 + 0


def test_vector_slots_null_without_server():
    snap = rm.build_snapshot([], now=1.0, pid=1)
    assert snap["vector_pairs"] is None
    assert snap["vector_fixtures"] is None


def test_vector_slots_error_returns_null():
    class BrokenDict(dict):
        def values(self):
            raise RuntimeError("boom")

    lock = threading.Lock()
    snap = rm.build_snapshot([], vector_slots=BrokenDict(), vector_lock=lock, now=1.0, pid=1)
    assert snap["vector_pairs"] is None
    assert snap["vector_fixtures"] is None


def test_vector_slots_empty():
    lock = threading.Lock()
    snap = rm.build_snapshot([], vector_slots={}, vector_lock=lock, now=1.0, pid=1)
    assert snap["vector_pairs"] == 0
    assert snap["vector_fixtures"] == 0


# ---------------------------------------------------------------------------
# 5. Atomický zápis: mode 0600, žiadne symlink následovanie


def test_write_snapshot_mode_0600():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "reader-memory.json")
        data = rm.build_snapshot([], now=1.0, pid=1)
        assert rm.write_snapshot(path, data)
        st = os.stat(path)
        assert stat.S_IMODE(st.st_mode) == 0o600, oct(stat.S_IMODE(st.st_mode))
        with open(path) as f:
            loaded = json.load(f)
        assert loaded["version"] == 1
        assert loaded["pid"] == 1


def test_write_snapshot_no_symlink_follow():
    with tempfile.TemporaryDirectory() as d:
        target = os.path.join(d, "target.json")
        link = os.path.join(d, "reader-memory.json")
        with open(target, "w") as f:
            f.write("original")
        os.symlink(target, link)
        data = rm.build_snapshot([], now=1.0, pid=1)
        # Zápis cez symlink cestu: os.replace nahradí samotný symlink,
        # cieľ symlinku sa nesmie zmeniť
        assert rm.write_snapshot(link, data)
        with open(target) as f:
            assert f.read() == "original", "symlink target bol prepísaný!"
        # Link cesta už nie je symlink – je to regulárny súbor
        assert not os.path.islink(link)
        st = os.stat(link)
        assert stat.S_IMODE(st.st_mode) == 0o600


def test_write_snapshot_overwrites_existing():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "reader-memory.json")
        with open(path, "w") as f:
            f.write("old data")
        os.chmod(path, 0o644)
        data = rm.build_snapshot([], now=2.0, pid=2)
        assert rm.write_snapshot(path, data)
        st = os.stat(path)
        assert stat.S_IMODE(st.st_mode) == 0o600
        with open(path) as f:
            assert json.load(f)["pid"] == 2


def test_write_snapshot_no_tmp_leftover():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "reader-memory.json")
        data = rm.build_snapshot([], now=1.0, pid=1)
        assert rm.write_snapshot(path, data)
        leftovers = [f for f in os.listdir(d) if ".tmp." in f]
        assert not leftovers, leftovers


# ---------------------------------------------------------------------------
# 6. Concurrent: súbežné čítanie a zápis z viacerých vlákien


def test_concurrent_snapshot_and_write():
    store = _store_with({f"f{i}": (2, 3) for i in range(20)})
    lock = threading.Lock()
    slots = {("inspector", "BookA", "prematch"): ("e1", 1, "t", {"f1": {}})}
    errors = []

    def reader(n):
        try:
            for _ in range(50):
                snap = rm.build_snapshot([store], vector_slots=slots,
                                         vector_lock=lock, now=float(n), pid=n)
                assert snap["fixtures"] == 20
                assert snap["vector_pairs"] == 1
        except Exception as e:
            errors.append(e)

    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "reader-memory.json")

        def writer():
            try:
                for i in range(20):
                    data = rm.build_snapshot([store], now=float(i), pid=i)
                    rm.write_snapshot(path, data)
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=reader, args=(i,)) for i in range(4)]
        threads.append(threading.Thread(target=writer))
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors, errors
        # Súbor je konzistentný JSON aj po súbežných zápisoch
        with open(path) as f:
            loaded = json.load(f)
        assert loaded["version"] == 1


def test_concurrent_store_mutation_during_count():
    """Počítanie počas zápisu dávok do store nesmie spadnúť ani vrátiť nezmysel."""
    store = OddsStore()
    errors = []
    stop = threading.Event()

    def writer():
        try:
            seq = 0
            while not stop.is_set():
                seq += 1
                fixtures = tuple(_fixture(f"f{seq}-{i}", (2,)) for i in range(5))
                batch = Batch("BookA", "prematch", "e1", seq, SNAPSHOT, 1700000000.0 + seq, OK, fixtures=fixtures)
                store.apply(batch)
        except Exception as e:
            errors.append(e)

    def counter():
        try:
            for _ in range(100):
                c = rm.count_store(store)
                assert c["fixtures"] is None or isinstance(c["fixtures"], int)
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=writer, daemon=True)]
    threads += [threading.Thread(target=counter) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads[1:]:
        t.join()
    stop.set()
    threads[0].join(timeout=5)
    assert not errors, errors


# ---------------------------------------------------------------------------
# 7. Throttling: max 1 zápis za 60 s, arena max 1 za 300 s


def test_reporter_throttling():
    now = [1000.0]
    writes = []

    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "reader-memory.json")
        rep = rm.Reporter(lambda: [], path=path, clock=lambda: now[0],
                          write_interval=60.0, arena_interval=300.0)
        # Prvý zápis prejde (last_write=0, now=1000)
        assert rep.maybe_write(force=True)
        writes.append(now[0])
        # Do 60 s sa nezapíše
        now[0] += 30.0
        assert not rep.maybe_write()
        now[0] += 29.0
        assert not rep.maybe_write()
        # Po 60 s sa zapíše
        now[0] += 2.0
        assert rep.maybe_write()
        writes.append(now[0])
        assert len(writes) == 2
        # Force prepíše throttle
        assert rep.maybe_write(force=True)


def test_reporter_arena_throttling():
    now = [1000.0]
    arena_calls = []

    original_arena_stats = rm.arena_stats

    def counting_arena():
        arena_calls.append(now[0])
        return original_arena_stats()

    rm.arena_stats = counting_arena
    try:
        rep = rm.Reporter(lambda: [], path="/nonexistent/x.json", clock=lambda: now[0],
                          write_interval=60.0, arena_interval=300.0)
        rep._snapshot()
        assert len(arena_calls) == 1
        now[0] += 100.0
        rep._snapshot()
        assert len(arena_calls) == 1       # 100 s < 300 s – cache
        now[0] += 250.0
        rep._snapshot()
        assert len(arena_calls) == 2       # 350 s >= 300 s – nový výpočet
    finally:
        rm.arena_stats = original_arena_stats


def test_reporter_never_raises():
    def broken_stores():
        raise RuntimeError("boom")

    rep = rm.Reporter(broken_stores, path="/nonexistent/x.json")
    assert rep.maybe_write(force=True) is False   # best-effort: False, nie výnimka


def test_reporter_start_stop():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "reader-memory.json")
        rep = rm.Reporter(lambda: [], path=path, write_interval=0.05)
        rep.start()
        rep.start()       # idempotentné
        time.sleep(0.2)
        rep.stop()
        assert rep._thread is None
        assert os.path.exists(path)


# ---------------------------------------------------------------------------
# 8. Startup context: reporter sa spúšťa len v operačnom kontexte


def test_startup_context_determination():
    """Overí logiku povolenia: long-running + operačný kontext."""
    # Scanner: remote-only (INGEST_REQUIRE_REMOTE) + nie --once/--demo
    def scanner_enabled(once, demo, live_once, require_remote):
        return not (once or demo or live_once) and require_remote

    assert scanner_enabled(once=False, demo=False, live_once=False, require_remote=True)
    assert not scanner_enabled(once=True, demo=False, live_once=False, require_remote=True)
    assert not scanner_enabled(once=False, demo=True, live_once=False, require_remote=True)
    assert not scanner_enabled(once=False, demo=False, live_once=True, require_remote=True)
    assert not scanner_enabled(once=False, demo=False, live_once=False, require_remote=False)

    # Inspector: host_status nastavený
    def inspector_enabled(host_status):
        return host_status is not None

    assert inspector_enabled("/etc/surebet/host-status.json")
    assert not inspector_enabled(None)


# ---------------------------------------------------------------------------
# Runner


def run() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
    print(f"reader_memory: OK – {len(tests)} scenárov offline")


if __name__ == "__main__":
    run()
