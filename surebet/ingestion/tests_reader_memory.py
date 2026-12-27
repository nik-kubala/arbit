"""Deterministické offline testy reader_memory telemetrie: kontrakt, redaction,
reader-side vector cache (real Endpoint/RuntimeAdapter), count_store nad reálnym
OddsStore, atomický zápis 0600 cez mkstemp+fchmod, concurrent/error/unknown
stavy, throttling a production hook selektory.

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

from . import reader_memory as rm
from . import runtime
from .adapter import BookmakerInfo
from .contract import Fixture, Health, Market, Selection, SNAPSHOT, Batch
from .store import OddsStore
from .wire import RemoteAdapter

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
    """Reálny OddsStore s fixtures; fixture_specs: fid -> (počty selections v trhoch)."""
    store = OddsStore()
    fixtures = tuple(_fixture(fid, sizes) for fid, sizes in fixture_specs.items())
    batch = Batch("BookA", "prematch", "e1", 1, SNAPSHOT, 1700000000.0, OK, fixtures=fixtures)
    result = store.apply(batch)
    assert result.status == "applied", result.detail
    return store


def _vector_entry(url: str, epoch: str, seq: int, token: str, n_fixtures: int):
    """Reader-side vector cache entry: (url, epoch, seq, token, basis)."""
    basis = {f"fx{i}": (f"m{i}",) for i in range(n_fixtures)}
    return (url, epoch, seq, token, basis)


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
    assert snap["markets"] == 3
    assert snap["selections"] == 6
    assert snap["vector_pairs"] is None
    assert snap["vector_fixtures"] is None
    ab = snap["allocated_blocks"]
    assert ab is None or isinstance(ab, int)
    assert snap["arena_count"] is None
    assert snap["arena_used_bytes"] is None
    assert snap["arena_bytes"] is None
    assert snap["arena_at"] is None
    json.dumps(snap, allow_nan=False)


# ---------------------------------------------------------------------------
# 2. Redaction: žiadne secrets/PII – len numerické countery


def test_redaction_no_secrets():
    store = _store_with({"f1": (3,), "f2": (2, 2)})
    caches = [{"BookA/prematch": _vector_entry("http://x:8770", "e1", 1, "tok", 5)}]
    snap = rm.build_snapshot([store], vector_caches=caches, now=1700000000.0, pid=999)
    raw = json.dumps(snap)
    for key, val in snap.items():
        assert isinstance(key, str)
        assert val is None or isinstance(val, (int, float)), (key, val)
    forbidden = ("BookA", "f1", "f2", "prematch", "http", "token", "secret",
                 "password", "Slovan", "Spartak", "/", ".json", "fx0", "tok")
    for word in forbidden:
        assert word not in raw, f"redaction: {word!r} found in {raw}"


# ---------------------------------------------------------------------------
# 3. count_store nad reálnym OddsStore


def test_count_store_real_store():
    store = _store_with({"f1": (3, 2), "f2": (1,), "f3": (2, 2, 2)})
    c = rm.count_store(store)
    assert c["fixtures"] == 3
    assert c["markets"] == 6       # 2+1+3
    assert c["selections"] == 12   # 3+2 + 1 + 2+2+2


def test_count_store_empty():
    c = rm.count_store(OddsStore())
    assert c == {"fixtures": 0, "markets": 0, "selections": 0}


def test_count_store_broken_returns_null():
    class BrokenStore:
        def read_lock(self):
            raise RuntimeError("boom")
    c = rm.count_store(BrokenStore())
    assert c["fixtures"] is None
    assert c["markets"] is None
    assert c["selections"] is None


def test_count_store_concurrent_mutation():
    """Počítanie počas zápisu dávok nesmie spadnúť ani vrátiť nezmysel."""
    store = OddsStore()
    errors = []
    stop = threading.Event()

    def writer():
        try:
            seq = 0
            while not stop.is_set():
                seq += 1
                fixtures = tuple(_fixture(f"f{seq}-{i}", (2,)) for i in range(5))
                batch = Batch("BookA", "prematch", "e1", seq, SNAPSHOT,
                              1700000000.0 + seq, OK, fixtures=fixtures)
                store.apply(batch)
        except Exception as e:
            errors.append(e)

    def counter():
        try:
            for _ in range(200):
                c = rm.count_store(store)
                assert c["fixtures"] is None or isinstance(c["fixtures"], int)
                if c["fixtures"] is not None:
                    assert c["markets"] is not None and c["selections"] is not None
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
# 4. count_reader_vectors: reader-side cache, retain bez kurzora, expiry = 0


def test_vector_cache_retained_no_cursor_counted():
    """Cache entry existuje (basis má fixture), kurzor môže byť None – počíta sa."""
    cache = {
        ("BookA", "prematch"): _vector_entry("http://x:8770", "e1", 5, "tok1", 3),
        ("BookA", "live"): _vector_entry("http://x:8770", "e1", 2, "tok2", 0),
        ("BookB", "prematch"): _vector_entry("http://y:8770", "e2", 1, "tok3", 7),
    }
    c = rm.count_reader_vectors([cache])
    assert c["vector_pairs"] == 3
    assert c["vector_fixtures"] == 10   # 3 + 0 + 7


def test_vector_cache_expiry_shows_zero():
    """Po odstránení entries z cache (expiry) klesne počet na nulu."""
    cache = {
        ("BookA", "prematch"): _vector_entry("http://x:8770", "e1", 5, "tok1", 3),
        ("BookB", "prematch"): _vector_entry("http://y:8770", "e2", 1, "tok3", 7),
    }
    c = rm.count_reader_vectors([cache])
    assert c["vector_pairs"] == 2 and c["vector_fixtures"] == 10
    # Expiry: entries sa odstránia (rovnako ako RemoteAdapter._vectors.pop / ep.vectors clearing)
    cache.clear()
    c = rm.count_reader_vectors([cache])
    assert c["vector_pairs"] == 0
    assert c["vector_fixtures"] == 0


def test_vector_cache_partial_expiry():
    cache = {
        ("BookA", "prematch"): _vector_entry("http://x:8770", "e1", 5, "tok1", 3),
        ("BookB", "prematch"): _vector_entry("http://y:8770", "e2", 1, "tok3", 7),
    }
    del cache[("BookA", "prematch")]
    c = rm.count_reader_vectors([cache])
    assert c["vector_pairs"] == 1
    assert c["vector_fixtures"] == 7


def test_vector_caches_multiple_sources_summed():
    c1 = {("BookA", "prematch"): _vector_entry("http://x", "e1", 1, "t1", 3)}
    c2 = {("BookB", "live"): _vector_entry("http://y", "e2", 2, "t2", 5),
          ("BookB", "prematch"): _vector_entry("http://y", "e2", 3, "t3", 2)}
    c = rm.count_reader_vectors([c1, c2])
    assert c["vector_pairs"] == 3
    assert c["vector_fixtures"] == 10


def test_vector_caches_none_returns_null():
    c = rm.count_reader_vectors([None, None])
    assert c["vector_pairs"] is None
    assert c["vector_fixtures"] is None


def test_vector_caches_empty_list_returns_null():
    c = rm.count_reader_vectors([])
    assert c["vector_pairs"] is None
    assert c["vector_fixtures"] is None


def test_vector_caches_broken_returns_null():
    class BrokenDict(dict):
        def items(self):
            raise RuntimeError("boom")
    c = rm.count_reader_vectors([BrokenDict()])
    assert c["vector_pairs"] is None
    assert c["vector_fixtures"] is None


def test_vector_entry_malformed_skipped():
    """Hodnota, ktorá nie je (url, epoch, seq, token, basis), sa počíta ako pair, ale 0 fixtures."""
    cache = {
        ("BookA", "prematch"): _vector_entry("http://x", "e1", 1, "t", 3),
        ("BookB", "live"): ("short",),           # priskrátky tuple
        ("BookC", "prematch"): "not-a-tuple",     # nie tuple
    }
    c = rm.count_reader_vectors([cache])
    assert c["vector_pairs"] == 3
    assert c["vector_fixtures"] == 3   # len prvý entry má platný basis


# ---------------------------------------------------------------------------
# 5. Production hook selektory: real RemoteAdapter + runtime._RUNNERS, real Hub/Endpoint


def test_scanner_vector_caches_selector():
    """scanner_vector_caches číta RemoteAdapter._vectors z runtime._RUNNERS pod zámkom."""
    info = BookmakerInfo("booka", "BookA", "BookA", "https://example.invalid")
    adapter = RemoteAdapter(info, "http://collector:8770")
    adapter._vectors[("BookA", "prematch")] = _vector_entry("http://collector:8770", "e1", 5, "tok", 4)
    adapter._vectors[("BookA", "live")] = _vector_entry("http://collector:8770", "e1", 2, "tok2", 1)

    class FakeRunner:
        def __init__(self, ad):
            self.adapter = ad

    saved = dict(runtime._RUNNERS)
    try:
        runtime._RUNNERS.clear()
        runtime._RUNNERS["booka"] = FakeRunner(adapter)
        # Pridáme aj non-RemoteAdapter runner – nemal by sa počítať
        runtime._RUNNERS["other"] = FakeRunner(object())
        caches = rm.scanner_vector_caches()
        assert len(caches) == 1
        c = rm.count_reader_vectors(caches)
        assert c["vector_pairs"] == 2
        assert c["vector_fixtures"] == 5   # 4 + 1
        # Expiry: adapter vyčistí cache
        adapter._vectors.clear()
        caches = rm.scanner_vector_caches()
        c = rm.count_reader_vectors(caches)
        assert c["vector_pairs"] == 0
        assert c["vector_fixtures"] == 0
    finally:
        runtime._RUNNERS.clear()
        runtime._RUNNERS.update(saved)


def test_scanner_vector_caches_empty_runners():
    saved = dict(runtime._RUNNERS)
    try:
        runtime._RUNNERS.clear()
        caches = rm.scanner_vector_caches()
        assert caches == []
        c = rm.count_reader_vectors(caches)
        assert c["vector_pairs"] is None   # prázdny zoznam = neznáme
    finally:
        runtime._RUNNERS.clear()
        runtime._RUNNERS.update(saved)


def test_inspector_vector_caches_selector():
    """inspector_vector_caches číta ep.vectors z hub.endpoints."""
    from ..inspector.hub import Endpoint, Hub

    with tempfile.TemporaryDirectory() as d:
        ep1 = Endpoint("http://exp1:8770", "test")
        ep2 = Endpoint("http://exp2:8770", "test")
        ep1.vectors[("BookA", "prematch")] = _vector_entry("http://exp1:8770", "e1", 5, "t1", 3)
        ep2.vectors[("BookB", "live")] = _vector_entry("http://exp2:8770", "e2", 1, "t2", 2)
        hub = Hub([ep1, ep2], {}, history_dir=d, min_free_mb=0)
        try:
            caches = rm.inspector_vector_caches(hub)
            assert len(caches) == 2
            c = rm.count_reader_vectors(caches)
            assert c["vector_pairs"] == 2
            assert c["vector_fixtures"] == 5   # 3 + 2
            # Expiry na jednom endpointe
            ep1.vectors.clear()
            c = rm.count_reader_vectors(rm.inspector_vector_caches(hub))
            assert c["vector_pairs"] == 1
            assert c["vector_fixtures"] == 2
        finally:
            hub.close()


def test_inspector_vector_caches_no_endpoints():
    from ..inspector.hub import Hub
    with tempfile.TemporaryDirectory() as d:
        hub = Hub([], {}, history_dir=d, min_free_mb=0)
        try:
            caches = rm.inspector_vector_caches(hub)
            assert caches == []
        finally:
            hub.close()


# ---------------------------------------------------------------------------
# 6. build_snapshot s vector caches


def test_snapshot_with_vector_caches():
    store = _store_with({"f1": (2,)})
    caches = [{"BookA/prematch": _vector_entry("http://x", "e1", 1, "t", 5)}]
    snap = rm.build_snapshot([store], vector_caches=caches, now=1.0, pid=1)
    assert snap["fixtures"] == 1
    assert snap["vector_pairs"] == 1
    assert snap["vector_fixtures"] == 5


def test_snapshot_vector_caches_none():
    store = _store_with({"f1": (2,)})
    snap = rm.build_snapshot([store], vector_caches=None, now=1.0, pid=1)
    assert snap["vector_pairs"] is None
    assert snap["vector_fixtures"] is None


# ---------------------------------------------------------------------------
# 7. Unknown/error stavy naprieč build_snapshot


def test_unknown_store_returns_null():
    class BrokenStore:
        def read_lock(self):
            raise RuntimeError("boom")
    snap = rm.build_snapshot([BrokenStore()], now=1.0, pid=1)
    assert snap["fixtures"] is None
    assert snap["markets"] is None
    assert snap["selections"] is None


def test_none_store_skipped():
    snap = rm.build_snapshot([None, None], now=1.0, pid=1)
    assert snap["fixtures"] is None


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
# 8. Atomický zápis: mkstemp + fchmod 0600, žiadny chmod po replace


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
        assert rm.write_snapshot(link, data)
        with open(target) as f:
            assert f.read() == "original", "symlink target bol prepísaný!"
        assert not os.path.islink(link)
        st = os.stat(link)
        assert stat.S_IMODE(st.st_mode) == 0o600


def test_write_snapshot_no_chmod_after_replace():
    """Po os.replace sa nesmie volať os.chmod na cieli (symlink race)."""
    import unittest.mock as mock
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "reader-memory.json")
        data = rm.build_snapshot([], now=1.0, pid=1)
        with mock.patch("os.chmod", side_effect=AssertionError("chmod po replace!")):
            assert rm.write_snapshot(path, data)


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
        leftovers = [f for f in os.listdir(d) if f.startswith(".reader-memory.")]
        assert not leftovers, leftovers


def test_write_snapshot_error_cleans_own_temp():
    """Pri chybe sa uprace len vlastný dočasný súbor."""
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "nonexistent-dir", "reader-memory.json")
        data = rm.build_snapshot([], now=1.0, pid=1)
        assert rm.write_snapshot(path, data) is False
        # V adresári nesmú ostať žiadne .reader-memory.* súbory
        leftovers = [f for f in os.listdir(d) if f.startswith(".reader-memory.")]
        assert not leftovers, leftovers


# ---------------------------------------------------------------------------
# 9. Concurrent: súbežné čítanie a zápis


def test_concurrent_snapshot_and_write():
    store = _store_with({f"f{i}": (2, 3) for i in range(20)})
    cache = {("BookA", "prematch"): _vector_entry("http://x", "e1", 1, "t", 5)}
    errors = []

    def reader(n):
        try:
            for _ in range(50):
                snap = rm.build_snapshot([store], vector_caches=[cache],
                                         now=float(n), pid=n)
                assert snap["fixtures"] == 20
                assert snap["vector_pairs"] == 1
                assert snap["vector_fixtures"] == 5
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
        with open(path) as f:
            loaded = json.load(f)
        assert loaded["version"] == 1


# ---------------------------------------------------------------------------
# 10. Reporter: throttling, best-effort, start/stop


def test_reporter_throttling():
    now = [1000.0]
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "reader-memory.json")
        rep = rm.Reporter(lambda: [], path=path, clock=lambda: now[0],
                          write_interval=60.0)
        assert rep.maybe_write(force=True)
        now[0] += 30.0
        assert not rep.maybe_write()
        now[0] += 29.0
        assert not rep.maybe_write()
        now[0] += 2.0
        assert rep.maybe_write()
        assert rep.maybe_write(force=True)


def test_reporter_never_raises():
    def broken_stores():
        raise RuntimeError("boom")
    rep = rm.Reporter(broken_stores, path="/nonexistent/x.json")
    assert rep.maybe_write(force=True) is False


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


def test_reporter_with_vector_caches_fn():
    now = [1000.0]
    cache = {("BookA", "prematch"): _vector_entry("http://x", "e1", 1, "t", 3)}
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "reader-memory.json")
        rep = rm.Reporter(lambda: [], vector_caches_fn=lambda: [cache],
                          path=path, clock=lambda: now[0])
        assert rep.maybe_write(force=True)
        with open(path) as f:
            loaded = json.load(f)
        assert loaded["vector_pairs"] == 1
        assert loaded["vector_fixtures"] == 3


# ---------------------------------------------------------------------------
# 11. Startup context determinácia


def test_startup_context_determination():
    def scanner_enabled(once, demo, live_once, require_remote):
        return not (once or demo or live_once) and require_remote

    assert scanner_enabled(once=False, demo=False, live_once=False, require_remote=True)
    assert not scanner_enabled(once=True, demo=False, live_once=False, require_remote=True)
    assert not scanner_enabled(once=False, demo=True, live_once=False, require_remote=True)
    assert not scanner_enabled(once=False, demo=False, live_once=True, require_remote=True)
    assert not scanner_enabled(once=False, demo=False, live_once=False, require_remote=False)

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
