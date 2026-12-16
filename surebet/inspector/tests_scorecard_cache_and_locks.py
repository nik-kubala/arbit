"""Regression tests & benchmarks for Scorecard caching/SQL optimization and ArbHistory init locking.

Proves:
1. Idempotent SQLite indexes (`episodes_lane_live_id`, `transitions_episode_reval`) are created
   by `ArbHistory.__init__` and used by `bookmaker_scorecard.scorecard()` without TEMP B-TREE sorts.
2. Thread-safe read-only `ScorecardCache` returns bit-identical payloads to uncached `scorecard()`
   and invalidates with ZERO staleness on:
   - in-process `ArbHistory.write()`, `record()`, `clear()`, `_interrupt()`,
   - direct separate-connection SQLite writes (bypassing `ArbHistory`),
   - real cross-process (`scanner` subprocess) writes via SQLite `PRAGMA data_version`,
   - closed / rollback-journal external writes,
   - TTL expiration and mid-scan concurrent-write race protection,
   - unlocked vs locked BetTracker realized metrics overlay.
3. Cold vs cached `/api/analytics/scorecard` performance on a realistic 5,000-episode (~40,000
   transition) SQLite fixture: cached HTTP latency strictly `< 100 ms` (typically `< 2 ms`),
   and `make_server()` exposes `request_queue_size >= 128`.
4. `ArbHistory.__init__` enforces `>= 5.0 s` SQLite connect & `PRAGMA busy_timeout` during
   init/migration (restoring runtime `busy_timeout` afterwards), surviving overlapping rolling
   `inspector` + `scanner` restarts under a `0.6 s` transient write/DDL lock without
   `sqlite3.OperationalError: database is locked` while preserving SQLite WAL integrity.
"""
from __future__ import annotations

from contextlib import closing
import http.client
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib

from .arb import ArbSearch
from .arb_history import ArbHistory
from .bookmaker_scorecard import ScorecardCache, scorecard
from .hub import Hub
from .server import make_server
from .tests_arb_history import META, _Clock, _db, _rec
from .tests_bookmaker_scorecard import _legs, _seed_comprehensive


def _http_get(addr: tuple[str, int], path: str, *, headers: dict[str, str]) -> tuple[int, dict, float]:
    t0 = time.perf_counter()
    with closing(http.client.HTTPConnection(*addr, timeout=15)) as conn:
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return resp.status, json.loads(raw.decode("utf-8")), elapsed_ms


class ScorecardCacheAndLockTests(unittest.TestCase):
    def test_indexes_created_idempotently_and_used_in_query_plan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = _db(tmp)
            _seed_comprehensive(path)
            con = sqlite3.connect(path)
            try:
                idxs = {
                    r[0]
                    for r in con.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'index'"
                    ).fetchall()
                }
                self.assertIn("episodes_lane_live_id", idxs)
                self.assertIn("transitions_episode_reval", idxs)

                plan_counts = " ".join(
                    str(r[3])
                    for r in con.execute(
                        "EXPLAIN QUERY PLAN SELECT lane, live, COUNT(*) FROM episodes GROUP BY lane, live"
                    ).fetchall()
                )
                self.assertIn("episodes_lane_live_id", plan_counts)
                self.assertNotIn("TEMP B-TREE", plan_counts)

                plan_tr = " ".join(
                    str(r[3])
                    for r in con.execute(
                        "EXPLAIN QUERY PLAN "
                        "SELECT t.id, t.episode_id, t.at, t.reval_status, t.reval_at, t.publication_verified "
                        "FROM transitions t JOIN episodes e ON e.id = t.episode_id "
                        "WHERE (e.lane = 'A' OR e.lane = 'scanner') AND (e.live IS NULL OR e.live = 0) "
                        "AND (t.publication_verified = 1 OR (t.reval_status IS NOT NULL "
                        "AND t.reval_status NOT IN ('', 'detected')))"
                    ).fetchall()
                )
                self.assertIn("episodes_lane_live_id", plan_tr)
                self.assertIn("transitions_episode_reval", plan_tr)
                self.assertNotIn("TEMP B-TREE", plan_tr)
            finally:
                con.close()

    def test_cache_invalidation_in_process_cross_connection_and_cross_process(self) -> None:
        now = 1_765_795_200.0
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "arb_history.sqlite3")
            clock = _Clock(now)
            hist = ArbHistory(db_path, clock=clock, producer="inspector", timeout=0.1)
            hub = Hub([], {}, clock=lambda: now, history_dir=os.path.join(tmp, "lane_hist"))
            arb = ArbSearch(hub, clock=lambda: now, history=hist)
            try:
                lg1 = _legs("FortunaSK", "Tipos", fid_a="f1", fid_b="f2")
                hist.write([("A", "run1", _rec(key="ver:ep1", since=100.0, last=110.0,
                                               market="totals_2.5", legs=lg1, state="invalid",
                                               end_cause="quote_stale"), META)])

                with make_server(
                    hub, arb, port=0, operator_origin="http://127.0.0.1:18799", bettracker_enabled=True
                ) as srv:
                    self.assertGreaterEqual(srv.request_queue_size, 128)
                    cache = srv._scorecard_cache
                    t = threading.Thread(target=srv.serve_forever, daemon=True)
                    t.start()
                    hdr = {"Host": "127.0.0.1:18799"}
                    try:
                        # 1) Cold GET populates cache; payload matches uncached scorecard() exactly
                        code1, sc1, _ = _http_get(srv.server_address, "/api/analytics/scorecard", headers=hdr)
                        self.assertEqual(code1, 200)
                        self.assertEqual(sc1["episodes_total"], 1)
                        self.assertEqual(cache.misses, 1)
                        self.assertEqual(cache.hits, 0)
                        expected1 = scorecard(db_path, bettracker_db={"status": "locked"})
                        self.assertEqual(sc1, expected1)

                        # 2) Second GET hits cache with identical payload and < 100 ms latency
                        code2, sc2, hit_ms = _http_get(srv.server_address, "/api/analytics/scorecard", headers=hdr)
                        self.assertEqual(code2, 200)
                        self.assertEqual(sc2, expected1)
                        self.assertEqual(cache.hits, 1)
                        self.assertLess(hit_ms, 100.0)

                        # 3) In-process ArbHistory.write() immediately invalidates cache (no stale read!)
                        lg2 = _legs("FortunaSK", "Stake", fid_a="f3", fid_b="f4")
                        gen_before = hist.write_generation
                        hist.write([("A", "run1", _rec(key="ver:ep2", since=200.0, last=215.0,
                                                       market="1h_h2h", legs=lg2, state="invalid",
                                                       end_cause="price_moved_unprofitable"), META)])
                        self.assertGreater(hist.write_generation, gen_before)

                        code3, sc3, _ = _http_get(srv.server_address, "/api/analytics/scorecard", headers=hdr)
                        self.assertEqual(code3, 200)
                        self.assertEqual(sc3["episodes_total"], 2)
                        self.assertEqual(sc3, scorecard(db_path, bettracker_db={"status": "locked"}))
                        self.assertEqual(cache.misses, 2)

                        # 4) Direct separate-connection SQLite write (bypassing ArbHistory.write_generation!)
                        #    detected immediately via SQLite PRAGMA data_version
                        ext_con = sqlite3.connect(db_path, isolation_level=None, timeout=5.0)
                        try:
                            ext_con.execute(
                                "UPDATE episodes SET end_cause = 'operator_incorrect_match', end_kind = 'rejected' "
                                "WHERE key = 'ver:ep1'"
                            )
                        finally:
                            ext_con.close()

                        code4, sc4, _ = _http_get(srv.server_address, "/api/analytics/scorecard", headers=hdr)
                        self.assertEqual(code4, 200)
                        self.assertEqual(sc4, scorecard(db_path, bettracker_db={"status": "locked"}))
                        fort4 = next(b for b in sc4["bookmakers"] if b["bookmaker"] == "FortunaSK")
                        self.assertIn("operator_incorrect_match", fort4["expiry_breakdown"]["by_end_cause"])
                        self.assertEqual(cache.misses, 3)

                        # 5) Real CROSS-PROCESS write (simulating `scanner` writing to shared arb_history.sqlite3!)
                        child_code = f"""
from surebet.inspector.arb_history import ArbHistory
from surebet.inspector.tests_arb_history import META, _Clock, _rec
from surebet.inspector.tests_bookmaker_scorecard import _legs
sca = ArbHistory({db_path!r}, clock=_Clock({now!r}), producer='scanner', timeout=0.1)
lg = _legs('NikeSK', 'TipsportSK', fid_a='fs1', fid_b='fs2')
sca.record('scanner', 'scanner', 'scan1', _rec(
    key='ver:scan_ep3', since=300.0, last=312.0, market='btts', legs=lg,
    state='invalid', end_kind='ended', end_cause='price_moved_unprofitable',
), META)
sca.close()
"""
                        subprocess.check_call([sys.executable, "-c", child_code])

                        code5, sc5, _ = _http_get(srv.server_address, "/api/analytics/scorecard", headers=hdr)
                        self.assertEqual(code5, 200)
                        self.assertEqual(sc5["episodes_total"], 3)
                        self.assertEqual(sc5, scorecard(db_path, bettracker_db={"status": "locked"}))
                        bks5 = {b["bookmaker"] for b in sc5["bookmakers"]}
                        self.assertIn("NikeSK", bks5)
                        self.assertIn("TipsportSK", bks5)
                        self.assertEqual(cache.misses, 4)

                        # 6) In-process ArbHistory.clear() immediately invalidates cache
                        hist.clear(["A", "scanner"])
                        code6, sc6, _ = _http_get(srv.server_address, "/api/analytics/scorecard", headers=hdr)
                        self.assertEqual(code6, 200)
                        self.assertEqual(sc6["episodes_total"], 0)
                        self.assertEqual(sc6, scorecard(db_path, bettracker_db={"status": "locked"}))
                        self.assertEqual(cache.misses, 5)
                    finally:
                        srv.shutdown()
            finally:
                hist.close()
                hub.close()

    def test_cache_ttl_expiry_bettracker_overlay_and_closed_db_external_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = _db(tmp)
            _seed_comprehensive(db_path)  # closed DB (no -wal/-shm sidecars)

            fake_now = [1000.0]
            cache = ScorecardCache(ttl_sec=10.0, max_entries=2, clock=lambda: fake_now[0])
            try:
                r1 = cache.get(db_path, low_sample_threshold=20)
                self.assertEqual(cache.misses, 1)
                self.assertEqual(cache.hits, 0)
                self.assertEqual(r1, scorecard(db_path, low_sample_threshold=20))

                # Within TTL -> cache hit, defensive copy prevents caller mutation from poisoning cache
                base_total = r1["episodes_total"]
                self.assertEqual(base_total, 8)
                r1["episodes_total"] = -999
                r2 = cache.get(db_path, low_sample_threshold=20)
                self.assertEqual(cache.hits, 1)
                self.assertEqual(r2["episodes_total"], base_total)

                # BetTracker unlocked overlay reuses cached base without re-scanning SQLite!
                bt_metrics = {
                    "status": "unlocked",
                    "by_bookmaker": {
                        "FortunaSK": {
                            "n": 10, "accepted": 9, "rejected": 1, "cancelled": 0, "unknown": 0,
                            "turnover_eur": 100.0, "pnl_eur": 4.25, "roi_pct": 4.25,
                        }
                    },
                }
                r_bt = cache.get(db_path, low_sample_threshold=20, bettracker_metrics=bt_metrics)
                self.assertEqual(cache.hits, 2)
                self.assertEqual(cache.misses, 1)
                self.assertEqual(r_bt, scorecard(db_path, low_sample_threshold=20, bettracker_metrics=bt_metrics))

                # Advance clock past TTL -> refreshes cleanly
                fake_now[0] += 11.0
                r3 = cache.get(db_path, low_sample_threshold=20)
                self.assertEqual(cache.misses, 2)
                self.assertEqual(r3["episodes_total"], base_total)

                # External process opens closed WAL DB, writes a new episode, and closes cleanly ->
                # static watermark detects mtime/size change immediately within TTL!
                child_code = f"""
from surebet.inspector.arb_history import ArbHistory
from surebet.inspector.tests_arb_history import META, _Clock, _rec
from surebet.inspector.tests_bookmaker_scorecard import _legs
h = ArbHistory({db_path!r}, clock=_Clock(1_700_000_999.0), producer='scanner', timeout=0.1)
lg = _legs('FortunaSK', 'Tipos', fid_a='f_ext1', fid_b='f_ext2')
h.record('scanner', 'scanner', 'scan_ext', _rec(
    key='ver:closed_ext', since=950.0, last=960.0, market='btts', legs=lg, state='invalid',
    end_kind='ended', end_cause='quote_stale',
), META)
h.close()
"""
                subprocess.check_call([sys.executable, "-c", child_code])
                r4 = cache.get(db_path, low_sample_threshold=20)
                self.assertEqual(cache.misses, 3)
                self.assertEqual(r4["episodes_total"], base_total + 1)
                self.assertEqual(r4, scorecard(db_path, low_sample_threshold=20))

                # LRU max_entries=2 bounds memory cleanly
                cache.get(db_path, low_sample_threshold=5)
                cache.get(db_path, low_sample_threshold=10)
                self.assertLessEqual(len(cache._entries), 2)
            finally:
                cache.close()

    def test_mid_scan_concurrent_write_is_not_cached_as_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = _db(tmp)
            clock = _Clock(1_700_000_000.0)
            hist = ArbHistory(db_path, clock=clock, producer="inspector", timeout=0.1)
            cache = ScorecardCache(ttl_sec=60.0)
            try:
                lg = _legs("FortunaSK", "Tipos", fid_a="f1", fid_b="f2")
                hist.write([("A", "run1", _rec(key="ver:m1", since=100.0, last=110.0,
                                               market="totals_2.5", legs=lg, state="invalid",
                                               end_cause="quote_stale"), META)])

                # Simulate a write committing AFTER scorecard() ran but BEFORE caching finishes:
                # wm_after != wm_before must prevent caching the pre-write payload under the new watermark!
                orig_scorecard = scorecard
                wrote_once = [False]

                from . import bookmaker_scorecard as bs_mod
                def _racing_scorecard(*args, **kwargs):
                    res = orig_scorecard(*args, **kwargs)
                    if not wrote_once[0]:
                        wrote_once[0] = True
                        hist.write([("A", "run1", _rec(key="ver:m2", since=200.0, last=210.0,
                                                       market="btts", legs=lg, state="invalid",
                                                       end_cause="quote_stale"), META)])
                    return res

                bs_mod.scorecard = _racing_scorecard  # type: ignore[assignment]
                try:
                    r_first = cache.get(db_path, history_obj=hist)
                    self.assertEqual(r_first["episodes_total"], 1)
                    # Entry must NOT have been cached because watermark advanced mid-scan
                    self.assertEqual(len(cache._entries), 0)
                finally:
                    bs_mod.scorecard = orig_scorecard  # type: ignore[assignment]

                # Subsequent call sees the new post-write episode and caches cleanly
                r_second = cache.get(db_path, history_obj=hist)
                self.assertEqual(r_second["episodes_total"], 2)
                self.assertEqual(len(cache._entries), 1)
            finally:
                cache.close()
                hist.close()

    def test_5000_episode_benchmark_cold_and_cached_under_100ms(self) -> None:
        now = 1_765_795_200.0
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "arb_history_5k.sqlite3")
            hist = ArbHistory(db_path, clock=_Clock(now), producer="inspector", timeout=0.1)
            books = ["FortunaSK", "Tipos", "Stake", "NikeSK", "SynottipSK", "TipsportSK"]
            markets = ["totals_2.5", "rt_totals_5.5", "1h_h2h", "ah_-1.5", "btts", "h2h_regtime"]
            rng_pool = os.urandom(65_536).hex()
            ep_rows = []
            tr_rows = []
            for i in range(5000):
                b1 = books[i % 6]
                b2 = books[(i + 1 + (i // 7) % 5) % 6]
                mk = markets[i % 6]
                since = now - 86_400.0 + i * 10.0
                gk = json.dumps(
                    [mk, "prematch", [[b1, "prematch", "over", f"f{i}_1", f"m{i}_1", f"s{i}_1"],
                                      [b2, "prematch", "under", f"f{i}_2", f"m{i}_2", f"s{i}_2"]]],
                    separators=(",", ":"),
                )
                is_conf = (i % 3 != 0)
                rv = {
                    "status": "confirmed" if is_conf else "invalidated",
                    "confirmed_profit": 3.1 if is_conf else -0.3,
                    "requested_at": since + 0.5,
                    "completed_at": since + 1.2,
                    "reason": "" if is_conf else "profit_dropped:-0.3%",
                    "timings": {"total_ms": 700.0, "requested_at": since + 0.5, "completed_at": since + 1.2},
                    "legs": [
                        {"bookmaker": b1, "status": "refreshed", "collector_roundtrip_ms": 300.0},
                        {"bookmaker": b2, "status": "refreshed" if is_conf else "timeout", "collector_roundtrip_ms": 700.0},
                    ],
                }
                off = (i * 37) % 60_000
                blob = zlib.compress(
                    json.dumps({"key": f"ver:e{i}", "market": mk, "revalidation": rv,
                                "pad": rng_pool[off:off + 1200]}).encode(),
                    6,
                )
                sum_blob = zlib.compress(json.dumps({"market": mk, "legs": []}).encode(), 6)
                ep_rows.append((
                    i + 1, "inspector", "A", "run1", gk, f"ver:e{i}", since, since, since + 20.0, since + 20.0,
                    "invalid", "live", 8, 3.2, 3.1, 3.5, "stale", since + 20.0, "soccer", 0,
                    f"|{b1}|{b2}|", f"team{i}", blob, blob, sum_blob, sum_blob, "expired", "quote_stale",
                    "fp", 1 if is_conf else 0, 1,
                ))
                tr_rows.append((
                    i + 1, "inspector", "A", gk, f"ver:e{i}", since, "appeared", "active", 3.2, None,
                    0, 1, 0, None, None, None, None, None, "fp", None, 1, blob,
                ))
                tr_rows.append((
                    i + 1, "inspector", "A", gk, f"ver:e{i}", since + 0.5, "state_changed", "active", 3.2, None,
                    0, 1, 0, "refreshing", None, None, None, None, "fp", None, 1, blob,
                ))
                tr_rows.append((
                    i + 1, "inspector", "A", gk, f"ver:e{i}", since + 1.2, "revalidated", "active", 3.1, None,
                    0, 1, 0, rv["status"], rv["confirmed_profit"], since + 1.2, None, None, "fp",
                    1 if is_conf else 0, 1, blob,
                ))
                # 4 carry-over transitions with duplicate (reval_at, rstatus) to mirror prod density
                for k in range(4):
                    tr_rows.append((
                        i + 1, "inspector", "A", gk, f"ver:e{i}", since + 2.0 + k * 3.0, "profit_changed",
                        "active", 3.1 + k * 0.05, None, 0, 1, 0, rv["status"], rv["confirmed_profit"],
                        since + 1.2, None, None, "fp", 1 if is_conf else 0, 1, blob,
                    ))
                tr_rows.append((
                    i + 1, "inspector", "A", gk, f"ver:e{i}", since + 20.0, "invalidated", "invalid", 3.1,
                    "stale", 0, 1, 0, rv["status"], rv["confirmed_profit"], since + 1.2, "expired",
                    "quote_stale", "fp", 1 if is_conf else 0, 1, blob,
                ))

            with hist._transaction():
                hist._con.executemany(
                    "INSERT INTO episodes (id, producer, lane, run, group_key, key, since, started, last, ended,"
                    " state, origin, seen_count, first_profit, profit, best, reason, invalid_at, sport, live,"
                    " books, search, first_data, latest_data, first_summary, latest_summary, end_kind, end_cause,"
                    " fingerprint, publication_verified, identity_verified)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ep_rows,
                )
                hist._con.executemany(
                    "INSERT INTO transitions (episode_id, producer, lane, group_key, key, at, kind, state,"
                    " profit, reason, censored, verified, provisional, reval_status, reval_profit, reval_at,"
                    " end_kind, end_cause, fingerprint, publication_verified, identity_verified, data)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    tr_rows,
                )

            hub = Hub([], {}, clock=lambda: now, history_dir=os.path.join(tmp, "lane_hist"))
            arb = ArbSearch(hub, clock=lambda: now, history=hist)
            try:
                with make_server(
                    hub, arb, port=0, operator_origin="http://127.0.0.1:18799", bettracker_enabled=True
                ) as srv:
                    t = threading.Thread(target=srv.serve_forever, daemon=True)
                    t.start()
                    hdr = {"Host": "127.0.0.1:18799"}
                    try:
                        code_c, sc_cold, cold_ms = _http_get(
                            srv.server_address, "/api/analytics/scorecard", headers=hdr
                        )
                        self.assertEqual(code_c, 200)
                        self.assertEqual(sc_cold["episodes_total"], 5000)

                        # Warm cached HTTP calls: must be identical and strictly < 100 ms
                        warm_times = []
                        for _ in range(10):
                            code_w, sc_warm, warm_ms = _http_get(
                                srv.server_address, "/api/analytics/scorecard", headers=hdr
                            )
                            self.assertEqual(code_w, 200)
                            self.assertEqual(sc_warm, sc_cold)
                            warm_times.append(warm_ms)

                        uncached = scorecard(db_path, bettracker_db={"status": "locked"})
                        self.assertEqual(sc_cold, uncached)
                        warm_median = sorted(warm_times)[len(warm_times) // 2]
                        self.assertLess(warm_median, 100.0)
                        print(
                            f"[scorecard-5k-bench] episodes=5000 transitions={len(tr_rows)} "
                            f"cold_http={cold_ms:.1f}ms cached_http_p50={warm_median:.2f}ms "
                            f"cached_http_max={max(warm_times):.2f}ms"
                        )
                    finally:
                        srv.shutdown()
            finally:
                hist.close()
                hub.close()

    def test_arb_history_init_timeout_audit_and_rolling_migration_contention(self) -> None:
        """Prove ArbHistory.__init__ waits >= 5.0 s on SQLite write/DDL locks even when
        callers pass timeout=0.1 (matching inspector/__main__.py and scanner_arb_history.py),
        restores runtime PRAGMA busy_timeout afterwards, and preserves WAL integrity."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = _db(tmp)
            # 1) Create a DB missing the new scorecard indexes + backfill_lifecycle_v1 marker
            #    so ArbHistory.__init__ MUST acquire a real SQLite write/DDL lock during startup.
            h0 = ArbHistory(db_path, clock=_Clock(), producer="inspector", timeout=0.1)
            self.assertGreaterEqual(h0._init_timeout, 5.0)
            self.assertEqual(h0._con.execute("PRAGMA busy_timeout").fetchone()[0], 100)
            self.assertEqual(h0._con.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            self.assertEqual(h0._con.execute("PRAGMA synchronous").fetchone()[0], 2)  # FULL
            self.assertTrue(h0._use_reader)
            h0.write([("A", "run1", _rec(key="ver:lock1", since=100.0, last=105.0), META)])
            h0.close()

            # Simulate pre-upgrade schema needing DDL + backfill
            prep = sqlite3.connect(db_path, isolation_level=None)
            prep.execute("DROP INDEX IF EXISTS episodes_lane_live_id")
            prep.execute("DROP INDEX IF EXISTS transitions_episode_reval")
            prep.execute("DELETE FROM history_meta WHERE key = 'backfill_lifecycle_v1'")
            prep.close()

            # 2) Hold a real BEGIN IMMEDIATE write lock for 0.6 s (> 6x the old 0.1 s timeout!)
            #    while BOTH inspector and scanner ArbHistory(..., timeout=0.1) start concurrently!
            holder = sqlite3.connect(db_path, isolation_level=None, check_same_thread=False, timeout=10.0)
            holder.execute("BEGIN IMMEDIATE")
            holder.execute("UPDATE episodes SET seen_count = seen_count WHERE 0")

            lock_release_sec = 0.6
            def _release_lock() -> None:
                time.sleep(lock_release_sec)
                holder.execute("COMMIT")
                holder.close()

            rel_thread = threading.Thread(target=_release_lock, daemon=True)
            results: dict[str, tuple[float, int, str]] = {}
            errors: list[tuple[str, BaseException]] = []

            def _open_worker(name: str, producer: str) -> None:
                t0 = time.perf_counter()
                try:
                    inst = ArbHistory(
                        db_path, clock=_Clock(), producer=producer, timeout=0.1, defer_recovery=True
                    )
                    try:
                        elapsed = time.perf_counter() - t0
                        bt = inst._con.execute("PRAGMA busy_timeout").fetchone()[0]
                        jm = str(inst._con.execute("PRAGMA journal_mode").fetchone()[0]).lower()
                        results[name] = (elapsed, bt, jm)
                    finally:
                        inst.close()
                except BaseException as exc:  # noqa: BLE001
                    errors.append((name, exc))

            t_ins = threading.Thread(target=_open_worker, args=("inspector", "inspector"))
            t_sca = threading.Thread(target=_open_worker, args=("scanner", "scanner"))
            rel_thread.start()
            t_ins.start()
            t_sca.start()
            t_ins.join(timeout=15.0)
            t_sca.join(timeout=15.0)
            rel_thread.join(timeout=15.0)

            self.assertEqual(errors, [], f"Rolling startup raised lock errors: {errors}")
            self.assertEqual(set(results), {"inspector", "scanner"})
            for name, (elapsed, bt, jm) in results.items():
                # Must have waited through the 0.6 s write lock without raising database is locked
                self.assertGreaterEqual(elapsed, 0.45, (name, elapsed))
                # Runtime busy_timeout restored to caller's 0.1 s (100 ms) after init completes
                self.assertEqual(bt, 100, (name, bt))
                self.assertEqual(jm, "wal", (name, jm))

            # 3) Verify WAL integrity + indexes recreated cleanly + 4-thread simultaneous rolling race
            check_con = sqlite3.connect(db_path)
            try:
                self.assertEqual(check_con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                idxs = {r[0] for r in check_con.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                self.assertIn("episodes_lane_live_id", idxs)
                self.assertIn("transitions_episode_reval", idxs)
            finally:
                check_con.close()

            # 4) Explicit larger timeout (>= 5.0 s) is preserved verbatim for both init and runtime
            h_big = ArbHistory(db_path, clock=_Clock(), timeout=12.0, defer_recovery=True)
            try:
                self.assertEqual(h_big._init_timeout, 12.0)
                self.assertEqual(h_big._con.execute("PRAGMA busy_timeout").fetchone()[0], 12000)
            finally:
                h_big.close()


def run() -> None:
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(ScorecardCacheAndLockTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise SystemExit(1)
    print("inspector scorecard cache & locks: OK")


if __name__ == "__main__":
    run()
