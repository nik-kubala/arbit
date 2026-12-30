"""Offline concurrency regression + scaling probe for the compact/grouped
read path in `arb_history` (same-instance reader/writer).

Finding 3 (compact-release hold): the page repeated full-table GROUP/JOIN
work for total and page, issued N extra queries, and decompressed JSON /
ran money math under the same RLock as the Inspector writer.

This file proves, offline and reproducibly:
  * statement count for a page is O(1) (no per-group queries),
  * a writer on the SAME ArbHistory instance commits while a reader holds
    a payload, and the reader never observes a torn snapshot,
  * page/delta/group semantics (filters, cursors) stay coherent.

Run directly:  python -m surebet.inspector.tests_history_read_concurrency
Timing lines are printed (not asserted) so Main can record scaling on
another machine; correctness asserts are hard failures.
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, suppress
from unittest.mock import patch

from ..scanner_arb_history import HistorySink
from .arb_history import ArbHistory, _LOOKUP_INDEXES, group_key
from .archive_writer import ArchiveWriter


class _Clock:
    def __init__(self, t: float = 1_700_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


META = {"profile": {"name": "Produkcia", "version": 1, "digest": "p1"}, "config_revision": 3,
        "input": {"seq": 7, "digest": "in1", "at": 100.0}}


def _rec(key="ver:k1", since=100.0, last=100.0, profit=4.0, state="active", *, live=False,
         market="1x2", event=None, legs=None, **kw):
    rec = {"key": key, "market": market, "label": "Zápas", "state": state, "profit": profit,
           "best_profit": profit, "active_since": since, "first_seen": since, "last_seen": last,
           "invalid_at": None if state == "active" else last, "reason": None, "identity_verified": True,
           "identity_provisional": False, "live": live,
           "event": event or {"id": "ev1", "sport": "soccer", "league": "Liga", "home": "Alfa", "away": "Beta",
                              "start": since + 3600, "live": live},
           "legs": legs if legs is not None else [
               {"bookmaker": "FortunaSK", "source": "prematch", "outcome": "home", "fixture": "f1",
                "market_id": "m1", "selection_id": "s1", "price": 2.0, "stake": 50.0},
               {"bookmaker": "Tipos", "source": "prematch", "outcome": "away", "fixture": "f2",
                "market_id": "m2", "selection_id": "s2", "price": 2.1, "stake": 47.6}]}
    rec.update(kw)
    return rec


def _seed(h: ArbHistory, n_groups: int, per_group: int = 1) -> None:
    for gi in range(n_groups):
        legs = [{"bookmaker": f"Book{gi}", "source": "prematch", "outcome": "home", "fixture": f"f{gi}",
                 "market_id": "m", "selection_id": "s", "price": 2.0, "stake": 50.0},
                {"bookmaker": "Tipos", "source": "prematch", "outcome": "away", "fixture": "fx",
                 "market_id": "m2", "selection_id": "s2", "price": 2.1, "stake": 47.6}]
        for ei in range(per_group):
            h.write([("A", "run1", _rec(key=f"k{gi}e{ei}", since=100.0 + gi * 10 + ei,
                                        last=200.0 + gi * 10 + ei, profit=3.0 + gi, legs=legs,
                                        event={"id": f"ev{gi}", "sport": "soccer", "league": "Liga",
                                               "home": f"Dom{gi}", "away": "Beta", "start": 9999.0,
                                               "live": False}), META)])


def test_page_statement_budget() -> None:
    """A compact page must not issue per-group queries: statement count is
    bounded independently of page size (was total+page GROUP scans + ~6/group)."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(os.path.join(tmp, "h.db"), clock=_Clock())
        _seed(h, 60)
        orig_snap = h._read_snapshot
        counts: list[int] = []

        from contextlib import contextmanager as _cm

        @_cm
        def counting_snap():
            with orig_snap() as con:
                n = [0]
                con.set_trace_callback(lambda _sql: n.__setitem__(0, n[0] + 1))
                try:
                    yield con
                finally:
                    con.set_trace_callback(None)
                    counts.append(n[0])

        h._read_snapshot = counting_snap  # type: ignore[method-assign]
        try:
            p5 = h.episodes(lane="A", limit=5, compact=True)
            assert len(p5["rows"]) == 5 and p5["total"] == 60, p5["total"]
            c5 = counts[-1]
            p20 = h.episodes(lane="A", limit=20, compact=True)
            assert len(p20["rows"]) == 20
            c20 = counts[-1]
            assert c5 <= 12 and c20 <= c5 + 3, (c5, c20)  # O(1) statements, not O(page)
            print(f"[statement-budget] limit=5 stmts={c5} limit=20 stmts={c20}")
        finally:
            h._read_snapshot = orig_snap  # type: ignore[method-assign]
            h.close()


def test_writer_commits_during_reader_snapshot() -> None:
    """Same-instance writer must commit while a reader transaction is open;
    the reader snapshot stays coherent (no torn read, no lock wait)."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(os.path.join(tmp, "h.db"), clock=_Clock())
        _seed(h, 8)
        assert h._use_reader, "file+WAL db must use reader snapshots"
        done = threading.Event()
        errors: list[str] = []

        def writer() -> None:
            try:
                for i in range(5):
                    h.write([("A", "run1", _rec(key=f"w{i}", since=1000.0 + i, last=1000.0 + i,
                                                 legs=[{"bookmaker": f"W{i}", "source": "prematch",
                                                        "outcome": "home", "fixture": f"fw{i}",
                                                        "market_id": "m", "selection_id": "s",
                                                        "price": 2.0, "stake": 50.0},
                                                       {"bookmaker": "Tipos", "source": "prematch",
                                                        "outcome": "away", "fixture": "fx",
                                                        "market_id": "m2", "selection_id": "s2",
                                                        "price": 2.1, "stake": 47.6}]), META)])
            except BaseException as e:  # noqa: BLE001
                errors.append(repr(e))
            finally:
                done.set()

        with h._read_snapshot() as rcon:
            base = rcon.execute("SELECT COUNT(*) FROM episodes").fetchone()[0]
            t = threading.Thread(target=writer, daemon=True)
            t.start()
            # Writer must finish while this snapshot is still open (no RLock).
            assert done.wait(timeout=10), "writer blocked behind reader snapshot"
            t.join(timeout=10)
            assert not errors, errors
            mid = rcon.execute("SELECT COUNT(*) FROM episodes").fetchone()[0]
            assert mid == base, (base, mid)  # snapshot is one committed instant
        after = h.episodes(lane="A", limit=100, compact=True)
        assert after["total"] == base + 5, (after["total"], base)
        h.close()


def test_episode_page_keeps_one_snapshot_during_scanner_append() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "h.db")
        with (closing(ArbHistory(path, defer_recovery=True)) as reader,
              closing(ArbHistory(path, producer="scanner", defer_recovery=True)) as scanner):
            assert reader._use_reader
            assert scanner.write([("scanner", "s", _rec(last=100 + i, profit=4 + i), META)
                                  for i in range(3)])
            eid = reader.episodes()["rows"][0]["latest_episode_id"]
            cursor = reader.episode(eid, limit=1)["next_cursor"]
            generation = reader.write_generation
            committed = []

            def append_before_page(sql):
                # The count and metadata are already read. Commit on a separate WAL connection.
                if "FROM transitions" in sql and "ORDER BY" in sql:
                    committed.append(scanner.write([("scanner", "s", _rec(last=103, profit=7), META)]))

            reader._con.set_trace_callback(append_before_page)
            try:
                page = reader.episode(eid, limit=2, before_cursor=cursor)
            finally:
                reader._con.set_trace_callback(None)
            assert committed == [True]  # sqlite3 swallows exceptions in trace callbacks
            assert (page["transitions_total"], page["returned"], page["next_cursor"]) == (3, 2, None)
            assert (page["last_seen"], page["profit"], page["latest"]["profit"]) == (102, 6, 6)
            assert [t["profit"] for t in page["transitions"]] == [5, 6]
            assert not reader._con.in_transaction and reader.write_generation == generation
            fresh = reader.episode(eid, limit=2, before_cursor=cursor)
            assert fresh["transitions_total"] == 4 and fresh["last_seen"] == 103
            assert json.loads(fresh["next_cursor"]) == [102, page["transitions"][-1]["id"]]
            tail = reader.episode(eid, before_cursor=fresh["next_cursor"])
            assert [t["profit"] for t in tail["transitions"]] == [7] and tail["next_cursor"] is None


def test_episode_leaves_caller_transaction_open() -> None:
    with tempfile.TemporaryDirectory() as tmp, closing(ArbHistory(os.path.join(tmp, "h.db"))) as h:
        assert h.write([("A", "i", _rec(), META)])
        eid = h.episodes()["rows"][0]["latest_episode_id"]
        h._con.execute("BEGIN")
        try:
            h._con.execute("UPDATE episodes SET seen_count = 42 WHERE id = ?", (eid,))
            assert h.episode(eid)["seen_count"] == 42
            assert h.episode(eid + 1) is None and h._con.in_transaction
        finally:
            h._con.rollback()
        assert h.episode(eid)["seen_count"] == 1


def test_active_page_during_inspector_write_keeps_scanner_delta() -> None:
    """A reader starting *after* the writer must also get one committed snapshot."""
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "h.db")
        with (closing(ArbHistory(path, clock=_Clock(), defer_recovery=True)) as h,
              closing(ArchiveWriter(h, os.path.join(tmp, "pending.db"))) as writer,
              closing(HistorySink(path, os.path.join(tmp, "spool.db"), "s")) as scanner,
              ThreadPoolExecutor(1) as pool):
            assert writer.recover() and scanner.can_admit_scan() and h._use_reader
            old = _rec("old", legs=[])
            scanner.write([("scanner", "s", old, {})])
            before = h.episodes(compact=True, state="active")
            assert before["total"] == 1 and json.loads(before["rev_cursor"]) == ["rev", 1, 0]
            inserted, selected = threading.Event(), threading.Event()
            upsert, fetch = h._upsert_episode, h._compact_fetch

            def hold_write(*args, **kwargs):
                upsert(*args, **kwargs)
                inserted.set()
                assert selected.wait(timeout=10), "WAL reader blocked behind Inspector writer"

            def finish_writes(con, gks, kw):
                # The page has selected active groups, but not their payloads or revision.
                selected.set()
                assert writing.result(timeout=10) and writer.pending == 0
                assert con is not h._con and con.in_transaction
                ended = dict(old, state="invalid", last_seen=110.0, invalid_at=110.0, end_kind="ended")
                scanner.write([("scanner", "s", ended, {}),
                               ("scanner", "s", _rec("new", legs=[]), {})])
                assert scanner.health()["durable"]
                return fetch(con, gks, kw)

            with patch.object(h, "_upsert_episode", hold_write), patch.object(h, "_compact_fetch", finish_writes):
                writing = pool.submit(writer.write, [("A", "i", _rec("inspector", legs=[]), {})])
                assert inserted.wait(timeout=10)
                page = h.episodes(compact=True, state="active")

            assert page["total"] == 1 and page["rev_cursor"] == before["rev_cursor"]
            assert [(r["key"], r["state"]) for r in page["rows"]] == [("old", "active")]
            delta = h.episodes(compact=True, state="active", rev_cursor=page["rev_cursor"])
            assert json.loads(delta["rev_cursor"]) == ["rev", 4, 0]
            assert not delta.get("reset") and delta["removed"] == [group_key(old)]
            assert [r["key"] for r in delta["rows"]] == ["new", "inspector"]
            latest = h.episodes(compact=True, state="active")
            assert latest["total"] == 2 and latest["rev_cursor"] == delta["rev_cursor"]
            assert latest["rows"] == delta["rows"]


def test_nested_reader_sees_own_write_until_rollback() -> None:
    class Abort(Exception):
        pass

    with tempfile.TemporaryDirectory() as tmp, closing(ArbHistory(os.path.join(tmp, "h.db"))) as h:
        rows = [("A", "i", _rec("nested", legs=[]), {})]
        for immediate in (True, False):
            with suppress(Abort), h._transaction(immediate=immediate):
                assert h.write(rows, batch_id="nested")
                with h._transaction():
                    group = h.episodes(compact=True)["rows"][0]
                    assert group["key"] == "nested"
                    assert h.episode(group["latest_episode_id"])["key"] == "nested"
                    raise Abort
            assert not h._con.in_transaction and h.episodes(compact=True)["total"] == 0
            with suppress(Abort), h._read_snapshot() as con:
                assert con is not h._con and con.in_transaction
                raise Abort
        assert h.write(rows, batch_id="nested")
        assert h.episodes(compact=True)["total"] == 1


def test_non_wal_keeps_shared_connection() -> None:
    for path in (":memory:", ""):  # SQLite's private temporary file uses a rollback journal.
        with closing(ArbHistory(path)) as h, h._read_snapshot() as con:
            assert not h._use_reader and con is h._con


def test_memory_isolation_unchanged() -> None:
    """:memory: instances stay isolated (no reader connection sharing)."""
    a = ArbHistory(":memory:", clock=_Clock())
    b = ArbHistory(":memory:", clock=_Clock())
    assert not a._use_reader and not b._use_reader
    a.write([("A", "run1", _rec(), META)])
    assert a.episodes(lane="A", compact=True)["total"] == 1
    assert b.episodes(lane="A", compact=True)["total"] == 0
    b.write([("A", "run1", _rec(key="ver:other"), META)])
    assert a.episodes(lane="A", compact=True)["total"] == 1
    assert b.episodes(lane="A", compact=True)["total"] == 1
    a.close(); b.close()


def test_recent_groups_work_after_analyze() -> None:
    """The lookup indexes must not turn a narrow TTL into an archive scan."""
    h = ArbHistory(":memory:", clock=_Clock())
    try:
        con = h._con
        # 200 historical episodes, Inspector:Scanner 3:1. One key in five repeats.
        rows = []
        for i in range(220):
            old = i < 200
            scanner = old and i % 4 == 0
            group = (i - 4 if i % 5 == 4 else i) if old else i - 200
            rows.append(("scanner" if scanner else "inspector", "scanner" if scanner else "A",
                         f"g{group:04}", f"k{i}", i if old else 700,
                         "active" if not old and i % 5 == 0 else "invalid"))
        con.executemany(
            "INSERT INTO episodes(producer,lane,group_key,key,last,state,run,since,started,origin,first_data,latest_data)"
            " VALUES (?,?,?,?,?,?,'r',0,0,'test',X'00',X'00')", rows)
        expected = {f"g{i:04}" for i in range(20)}

        def measure():
            con.execute("ANALYZE")
            ticks = 0

            def progress():
                nonlocal ticks
                ticks += 1
                return 0

            con.set_progress_handler(progress, 100)
            try:
                assert h.recent_groups("inspector", since_last=700) == expected
            finally:
                con.set_progress_handler(None, 0)
            assert h.recent_groups("inspector", since_last=700.001) == set()
            return ticks

        indexed = measure()
        for name in _LOOKUP_INDEXES:
            con.execute(f"DROP INDEX {name}")
        baseline = measure()
        # Relative to this SQLite build's original plan; allow setup/rounding noise.
        assert indexed <= 3 * baseline + 4, (indexed, baseline)
    finally:
        h.close()


def test_active_context_work_is_bounded_by_selected_rows() -> None:
    """A fixed poll must not scan older, unrelated episodes in the same lane."""
    h = ArbHistory(":memory:", clock=_Clock())
    try:
        _seed(h, 19)
        h.write([("A", "run1", _rec(), META)])
        wanted = h._con.execute("SELECT group_key, key, since FROM episodes ORDER BY id").fetchall()

        def poll():
            ticks = 0

            def progress():
                nonlocal ticks
                ticks += 1
                return 0

            h._con.set_progress_handler(progress, 100)
            try:
                context = h.active_episode_context(wanted)
            finally:
                h._con.set_progress_handler(None, 0)
            return context, ticks

        before, small = poll()
        assert len(before["active_by_key"]) == len(before["return_stats"]) == 20
        h.write([("A", "other", _rec(key=f"other{i}", legs=[], state="invalid"), META)
                 for i in range(2000)])
        after, large = poll()
        assert after == before
        # Allow planner/setup variance, but not work proportional to the whole archive.
        assert large <= 3 * small + 20, (small, large)
        # A group can also be extremely common in a *different* lane.
        h.write([("B", "shadow", _rec(key=f"shadow{i}", state="invalid"), META)
                 for i in range(2000)])
        after, skewed = poll()
        assert after == before
        assert skewed <= 3 * small + 20, (small, skewed)
    finally:
        h.close()


def test_active_context_keeps_run_ties_and_independent_group_identity() -> None:
    h = ArbHistory(":memory:", clock=_Clock())
    try:
        first = _rec(key="shared", since=100, last=120)
        other = _rec(key="shared", since=100, last=120, market="other")
        h.write([("A", "r1", first, META), ("A", "r2", other, META),
                 ("A", "r3", _rec(key="shared", since=90, last=130, state="invalid"), META),
                 ("B", "r4", _rec(key="shared", since=100, last=150), META),
                 ("A", "r5", _rec(key="distinct", since=80, last=90, state="interrupted"), META)])
        gk = group_key(first)
        assert gk != group_key(other)
        wanted = [(gk, "shared", 100.0)] * 2
        ctx = h.active_episode_context(wanted)
        # Latest active wins by (last, id), across runs, even with a different group.
        assert ctx["active_by_key"]["shared"]["id"] == 2
        assert list(ctx["persisted_episodes"]) == [("shared", 90.0), ("shared", 100.0)]
        assert ctx["persisted_episodes"][("shared", 100.0)]["id"] == 2
        assert list(ctx["return_stats"]) == [gk]
        assert ctx["return_stats"][gk]["occurrence_count"] == 3
        assert ctx["return_stats"][gk]["first_seen_at"] == 80
        assert ctx["return_stats"][gk]["last_seen_at"] == 130
    finally:
        h.close()


def test_payload_not_decoded_under_writer_lock() -> None:
    """Public behavior proof (no private lock internals): while a reader is
    paused inside group building (decompress/econ), a writer on the SAME
    instance must complete. If building held the writer lock, the write
    would block until the reader is released."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(os.path.join(tmp, "h.db"), clock=_Clock())
        for gi in range(10):
            big_legs = [{"bookmaker": f"B{gi}_{i}", "source": "prematch", "outcome": "home",
                         "fixture": f"f{gi}_{i}", "market_id": "m", "selection_id": "s",
                         "price": 2.0 + i * 0.01, "stake": 10.0} for i in range(200)]
            h.write([("A", "run1", _rec(key=f"big{gi}", since=100.0 + gi, last=200.0 + gi,
                                        legs=big_legs), META)])
        orig = h._group_row
        inside = threading.Event()
        release = threading.Event()
        calls = [0]

        def spy(gk, disc, raw):  # noqa: ANN001
            calls[0] += 1
            if calls[0] == 1:
                inside.set()
                assert release.wait(timeout=10), "test harness deadlock"
            return orig(gk, disc, raw)

        reader_done = threading.Event()
        reader_err: list[str] = []
        writer_done = threading.Event()
        writer_err: list[str] = []

        def reader() -> None:
            try:
                h.episodes(lane="A", limit=10, compact=True)
            except BaseException as e:  # noqa: BLE001
                reader_err.append(repr(e))
            finally:
                reader_done.set()

        def writer() -> None:
            try:
                h.write([("A", "run1", _rec(key="ver:late", since=900.0, last=900.0,
                                             legs=[{"bookmaker": "Late", "source": "prematch",
                                                    "outcome": "home", "fixture": "flate",
                                                    "market_id": "m", "selection_id": "s",
                                                    "price": 2.0, "stake": 50.0},
                                                   {"bookmaker": "Tipos", "source": "prematch",
                                                    "outcome": "away", "fixture": "fx",
                                                    "market_id": "m2", "selection_id": "s2",
                                                    "price": 2.1, "stake": 47.6}]), META)])
            except BaseException as e:  # noqa: BLE001
                writer_err.append(repr(e))
            finally:
                writer_done.set()

        h._group_row = spy  # type: ignore[method-assign]
        rt = wt = None
        try:
            rt = threading.Thread(target=reader, daemon=True)
            rt.start()
            assert inside.wait(timeout=10), "reader never reached group building"
            wt = threading.Thread(target=writer, daemon=True)
            wt.start()
            assert writer_done.wait(timeout=10), "writer blocked while reader was building (lock held?)"
            assert not writer_err, writer_err
            release.set()
            assert reader_done.wait(timeout=10), "reader never finished"
            assert not reader_err, reader_err
            print("[no-lock-decode] writer completed while reader paused in build")
        finally:
            release.set()
            h._group_row = orig  # type: ignore[method-assign]
            for t in (wt, rt):
                if t is not None:
                    t.join(timeout=10)
            h.close()


def bench_same_instance() -> None:
    """Reproducible offline scaling probe (printed, not asserted):
    N groups, reader thread polls compact pages while writer thread writes
    on the SAME instance; report page latency + writer latency."""
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(os.path.join(tmp, "bench.db"), clock=_Clock())
        _seed(h, 400)
        stop = threading.Event()
        lat: list[float] = []

        def reader() -> None:
            while not stop.is_set():
                t0 = time.perf_counter()
                h.episodes(lane="A", limit=20, compact=True)
                lat.append(time.perf_counter() - t0)

        th = threading.Thread(target=reader, daemon=True)
        th.start()
        time.sleep(0.05)
        wt0 = time.perf_counter()
        for i in range(40):
            h.write([("A", "run1", _rec(key=f"bench{i}", since=5000.0 + i, last=5000.0 + i,
                                        legs=[{"bookmaker": f"Bench{i}", "source": "prematch",
                                               "outcome": "home", "fixture": f"fb{i}",
                                               "market_id": "m", "selection_id": "s",
                                               "price": 2.0, "stake": 50.0},
                                              {"bookmaker": "Tipos", "source": "prematch",
                                               "outcome": "away", "fixture": "fx",
                                               "market_id": "m2", "selection_id": "s2",
                                               "price": 2.1, "stake": 47.6}]), META)])
        wt = (time.perf_counter() - wt0) / 40 * 1000
        stop.set(); th.join(timeout=10)
        lat_ms = sorted(x * 1000 for x in lat)
        if lat_ms:
            p50 = lat_ms[len(lat_ms) // 2]
            p95 = lat_ms[int(len(lat_ms) * 0.95)]
            print(f"[bench] groups={400} reader_pages={len(lat)} page_p50={p50:.2f}ms "
                  f"page_p95={p95:.2f}ms writer_avg={wt:.2f}ms (same instance, WAL reader)")
        h.close()


def run() -> None:
    test_page_statement_budget()
    test_writer_commits_during_reader_snapshot()
    test_episode_page_keeps_one_snapshot_during_scanner_append()
    test_episode_leaves_caller_transaction_open()
    test_active_page_during_inspector_write_keeps_scanner_delta()
    test_nested_reader_sees_own_write_until_rollback()
    test_non_wal_keeps_shared_connection()
    test_memory_isolation_unchanged()
    test_recent_groups_work_after_analyze()
    test_active_context_work_is_bounded_by_selected_rows()
    test_active_context_keeps_run_ties_and_independent_group_identity()
    test_payload_not_decoded_under_writer_lock()
    bench_same_instance()
    print("tests_history_read_concurrency: OK")


if __name__ == "__main__":
    run()
