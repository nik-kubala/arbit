"""Deterministic offline unit tests for `surebet.inspector.bookmaker_scorecard`.

Covers:
- Strict read-only proof on chmod 0444 DB inside a chmod 0555 read-only dir:
  byte-identical file, zero mtime/size change, zero WAL/SHM/journal creation,
  and `PRAGMA query_only = ON` enforcement.
- Live WAL writer concurrency without blocking or creating extra sidecars.
- Missing, empty, corrupt, and minimal/legacy SQLite schemas.
- Per-bookmaker and per-(bookmaker, market_family) metrics over real
  `ArbHistory` fixtures (Inspector lane A + Scanner lane + shadow B/LIVE/foreign
  exclusions): unique vs. verified opportunities, revalidation success rate &
  exact p50/p95 latencies, deduplication of carry-over transitions, per-leg
  failure attribution, price-change kill rate & reasons, expiry breakdown
  (including R8 read-only `scan_combination_absent` translation), and lock-in
  window / time-to-confirm durations.
- Explicit sample size `n` and configurable `low_sample_warning` everywhere.
- Optional BetTracker realized metrics: unavailable, locked (dict, attr, 403),
  and unlocked (metrics dict, report buckets, v2 SQLite DB with reversed events,
  v1 BetStore DB, Coordinator wrapper) all strictly read-only.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import unittest

from .arb_history import ArbHistory, SCAN_ABSENT_CAUSE, _SCAN_ABSENT_REASON
from .bookmaker_scorecard import (
    DEFAULT_LOW_SAMPLE_THRESHOLD,
    _open_readonly_sqlite,
    canonical_book_key,
    extract_market_family,
    scorecard,
)
from .redesign.bettracker_schema import _V2_DDL
from .redesign.bettracker_store import BetError
from .tests_arb_history import META, _Clock, _db, _rec


def _legs(a="FortunaSK", b="Tipos", *, fid_a="f1", fid_b="f2", mid_a="m1", mid_b="m2",
          sid_a="s1", sid_b="s2", p_a=2.05, p_b=2.05):
    return [
        {"bookmaker": a, "source": "prematch", "outcome": "over", "fixture": fid_a,
         "market_id": mid_a, "selection_id": sid_a, "price": p_a, "stake": 50.0},
        {"bookmaker": b, "source": "prematch", "outcome": "under", "fixture": fid_b,
         "market_id": mid_b, "selection_id": sid_b, "price": p_b, "stake": 50.0},
    ]


def _sha256(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def _seed_comprehensive(path: str) -> None:
    """Seed realistic Inspector (lane A/B/LIVE/other) and Scanner episodes."""
    clock = _Clock(1_700_000_000.0)
    h = ArbHistory(path, clock=clock)

    # 1) e1a + e1b: SAME unique opportunity (same group_key) appearing in TWO episodes
    #    FortunaSK x Tipos, totals_2.5.
    #    Episode e1a: since=100, confirmed at 101.4 (per-leg Fortuna=200ms, Tipos=400ms),
    #    expires quote_stale at 120.0 (window=20s, ttc=1.4s, post_confirm=18.6s).
    legs_ft = _legs("FortunaSK", "Tipos", fid_a="f1", fid_b="f2")
    h.write([("A", "run1", _rec(key="ver:e1", since=100.0, last=100.0, profit=3.2,
                                market="totals_2.5", legs=legs_ft), META)])
    h.write([("A", "run1", _rec(
        key="ver:e1", since=100.0, last=101.4, profit=3.1, market="totals_2.5", legs=legs_ft,
        revalidation={
            "status": "confirmed", "confirmed_profit": 3.1,
            "requested_at": 101.0, "completed_at": 101.4,
            "timings": {"total_ms": 400.0, "requested_at": 101.0, "completed_at": 101.4},
            "legs": [
                {"bookmaker": "FortunaSK", "status": "refreshed", "collector_roundtrip_ms": 200.0},
                {"bookmaker": "Tipos", "status": "refreshed", "collector_roundtrip_ms": 400.0},
            ],
        }), META)])
    # Carry-over same revalidation on close transition -> must NOT double-count revalidation!
    h.write([("A", "run1", _rec(
        key="ver:e1", since=100.0, last=120.0, profit=3.1, state="invalid",
        market="totals_2.5", legs=legs_ft, end_cause="quote_stale", reason="stale",
        revalidation={
            "status": "confirmed", "confirmed_profit": 3.1,
            "requested_at": 101.0, "completed_at": 101.4,
            "timings": {"total_ms": 400.0},
        }), META)])

    #    Episode e1b (same group_key, later since=200): unverified, ended scan_combination_absent
    #    via exact R8 fallback text (`end_cause='unknown'` + `_SCAN_ABSENT_REASON`) at 210.0 (window=10s).
    h.write([("A", "run1", _rec(key="ver:e1", since=200.0, last=200.0, profit=2.5,
                                market="totals_2.5", legs=legs_ft), META)])
    h.write([("A", "run1", _rec(
        key="ver:e1", since=200.0, last=210.0, profit=2.5, state="invalid",
        market="totals_2.5", legs=legs_ft,
        end_kind="ended", end_cause="unknown", reason=_SCAN_ABSENT_REASON), META)])

    # 2) e2: FortunaSK x Stake, rt_totals_5.5 (family=totals).
    #    Revalidation invalidated by Stake timeout (Fortuna=300ms refreshed, Stake=2500ms timeout),
    #    closed at 305.0 (window=5s) with end_cause=revalidation_timeout.
    legs_fs = _legs("FortunaSK", "Stake", fid_a="f10", fid_b="f11")
    h.write([("A", "run1", _rec(key="ver:e2", since=300.0, last=300.0, profit=4.5,
                                market="rt_totals_5.5", legs=legs_fs), META)])
    h.write([("A", "run1", _rec(
        key="ver:e2", since=300.0, last=302.5, profit=4.5, market="rt_totals_5.5", legs=legs_fs,
        revalidation={
            "status": "invalidated", "reason": "Stake:timeout",
            "requested_at": 300.0, "completed_at": 302.5,
            "legs": [
                {"bookmaker": "FortunaSK", "status": "refreshed", "collector_roundtrip_ms": 300.0},
                {"bookmaker": "Stake", "status": "timeout", "collector_roundtrip_ms": 2500.0},
            ],
        }), META)])
    h.write([("A", "run1", _rec(
        key="ver:e2", since=300.0, last=305.0, profit=4.5, state="invalid",
        market="rt_totals_5.5", legs=legs_fs, end_cause="revalidation_timeout", reason="timeout"), META)])

    # 3) e3: FortunaSK x Stake, 1h_h2h (family=h2h).
    #    Revalidation invalidated by profit_dropped:-0.40% (episode timing 800ms),
    #    closed at 404.0 (window=4s) with end_cause=price_moved_unprofitable.
    legs_fs2 = _legs("FortunaSK", "Stake", fid_a="f20", fid_b="f21")
    h.write([("A", "run1", _rec(key="ver:e3", since=400.0, last=400.0, profit=2.8,
                                market="1h_h2h", legs=legs_fs2), META)])
    h.write([("A", "run1", _rec(
        key="ver:e3", since=400.0, last=400.8, profit=2.8, market="1h_h2h", legs=legs_fs2,
        revalidation={
            "status": "invalidated", "reason": "profit_dropped:-0.40%",
            "requested_at": 400.0, "completed_at": 400.8,
            "legs": [
                {"bookmaker": "FortunaSK", "status": "refreshed", "collector_roundtrip_ms": 500.0},
                {"bookmaker": "Stake", "status": "refreshed", "collector_roundtrip_ms": 800.0},
            ],
        }), META)])
    h.write([("A", "run1", _rec(
        key="ver:e3", since=400.0, last=404.0, profit=2.8, state="invalid",
        market="1h_h2h", legs=legs_fs2, end_cause="price_moved_unprofitable", reason="cena"), META)])

    # 4) e4: Tipos x Stake, ah_-1.5 (family=ah).
    #    Confirmed first, THEN operator vetoed as operator_incorrect_match!
    #    Must NOT count as verified_opportunities (bad match), must appear under rejected!
    legs_ts = _legs("Tipos", "Stake", fid_a="f30", fid_b="f31")
    h.write([("A", "run1", _rec(key="ver:e4", since=500.0, last=500.0, profit=6.0,
                                market="ah_-1.5", legs=legs_ts), META)])
    h.write([("A", "run1", _rec(
        key="ver:e4", since=500.0, last=501.0, profit=6.0, market="ah_-1.5", legs=legs_ts,
        revalidation={"status": "confirmed", "confirmed_profit": 5.9,
                      "requested_at": 500.0, "completed_at": 501.0}), META)])
    h.write([("A", "run1", _rec(
        key="ver:e4", since=500.0, last=530.0, profit=6.0, state="invalid",
        market="ah_-1.5", legs=legs_ts, end_kind="rejected",
        end_cause="operator_incorrect_match", reason="bad match"), META)])

    # 5) e5: Active episode (FortunaSK x Tipos, btts) -> right-censored, excluded from lock_in_time/expiry!
    legs_ft_btts = _legs("FortunaSK", "Tipos", fid_a="f40", fid_b="f41")
    h.write([("A", "run1", _rec(key="ver:e5", since=600.0, last=605.0, profit=3.0,
                                market="btts", legs=legs_ft_btts, publication_verified=True), META)])

    # 6) e6: Interrupted episode (FortunaSK x Tipos, btts) -> excluded from lock_in_time/expiry!
    legs_ft_int = _legs("FortunaSK", "Tipos", fid_a="f42", fid_b="f43")
    h.write([("A", "run1", _rec(key="ver:e6", since=700.0, last=750.0, profit=2.0,
                                state="interrupted", market="btts", legs=legs_ft_int), META)])

    # Excluded rows: shadow lane B, LIVE on lane A, foreign lane X
    h.write([("B", "run1", _rec(key="ver:shadow", since=100.0, last=150.0, profit=50.0,
                                market="totals_2.5", legs=legs_ft), META)])
    h.write([("A", "run1", _rec(key="ver:live", since=100.0, last=150.0, profit=40.0,
                                live=True, market="totals_2.5", legs=legs_ft), META)])
    h.write([("X", "run1", _rec(key="ver:other", since=100.0, last=150.0, profit=30.0,
                                market="totals_2.5", legs=legs_ft), META)])
    h.close()

    # 7) e7: Scanner producer lane='scanner', FortunaSK x NikéSK, h2h_regtime (family=h2h)
    #    Scanner post_refresh_legs with started_at / completed_at and price_moved_unprofitable.
    sca = ArbHistory(path, clock=clock, producer="scanner")
    legs_fn = _legs("FortunaSK", "NikéSK", fid_a="f50", fid_b="f51")
    sca.record("scanner", "scanner", "scan1", _rec(
        key="ver:e7", since=800.0, last=800.0, profit=2.2, market="h2h_regtime",
        legs=legs_fn, publication_verified=False), META)
    sca.record("scanner", "scanner", "scan1", _rec(
        key="ver:e7", since=800.0, last=812.0, profit=2.2, state="invalid",
        market="h2h_regtime", legs=legs_fn, publication_verified=False,
        end_kind="ended", end_cause="price_moved_unprofitable", reason="moved",
        revalidation={
            "status": "invalidated", "cause": "price_moved_unprofitable",
            "started_at": 801.0, "completed_at": 802.2,
            "post_refresh_legs": [
                {"bookmaker": "FortunaSK", "status": "refreshed", "started_at": 801.0, "completed_at": 801.6},
                {"bookmaker": "NikéSK", "status": "refreshed", "started_at": 801.0, "completed_at": 802.2},
            ],
        }), META)
    sca.close()


class BookmakerScorecardTests(unittest.TestCase):
    def test_strict_readonly_proof_chmod_0444_and_ro_dir(self) -> None:
        """Proof: chmod 0444 DB inside chmod 0555 dir -> byte-identical, zero mtime/size
        change, zero WAL/SHM/journal created, PRAGMA query_only=ON enforced."""
        with tempfile.TemporaryDirectory() as tmp:
            path = _db(tmp)
            parent = os.path.dirname(path)
            _seed_comprehensive(path)

            self.assertEqual(sorted(os.listdir(parent)), ["arb.sqlite3"])
            os.chmod(path, 0o444)
            os.chmod(parent, 0o555)
            try:
                st_before = os.stat(path)
                digest_before = _sha256(path)

                res = scorecard(path)
                json.dumps(res, allow_nan=False)

                st_after = os.stat(path)
                digest_after = _sha256(path)

                self.assertTrue(res["available"])
                self.assertEqual(res["episodes_total"], 8)
                self.assertEqual(sorted(os.listdir(parent)), ["arb.sqlite3"])
                self.assertEqual(st_after.st_mtime_ns, st_before.st_mtime_ns)
                self.assertEqual(st_after.st_size, st_before.st_size)
                self.assertEqual(digest_after, digest_before)

                # Direct PRAGMA query_only = ON proof
                con = _open_readonly_sqlite(path)
                self.assertIsNotNone(con)
                try:
                    self.assertEqual(con.execute("PRAGMA query_only").fetchone()[0], 1)
                    with self.assertRaises(sqlite3.OperationalError):
                        con.execute("DELETE FROM episodes")
                finally:
                    con.close()
                self.assertEqual(sorted(os.listdir(parent)), ["arb.sqlite3"])
            finally:
                os.chmod(parent, 0o755)
                os.chmod(path, 0o644)

    def test_live_wal_reader_without_blocking(self) -> None:
        """Reader sees live WAL commits while ArbHistory writer stays open."""
        with tempfile.TemporaryDirectory() as tmp:
            path = _db(tmp)
            clock = _Clock()
            h = ArbHistory(path, clock=clock)
            try:
                h.write([("A", "run1", _rec(key="ver:w1", since=100.0, last=100.0,
                                            market="totals_2.5", legs=_legs()), META)])
                r1 = scorecard(path)
                self.assertTrue(r1["available"])
                self.assertEqual(r1["episodes_total"], 1)

                h.write([("A", "run1", _rec(key="ver:w2", since=110.0, last=110.0,
                                            market="h2h", legs=_legs("FortunaSK", "Stake", fid_a="f9", fid_b="f8")), META)])
                r2 = scorecard(path)
                self.assertTrue(r2["available"])
                self.assertEqual(r2["episodes_total"], 2)
            finally:
                h.close()

    def test_missing_empty_corrupt_and_minimal_schema(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Missing path -> available=False, creates nothing
            missing = os.path.join(tmp, "nonexistent.sqlite3")
            r = scorecard(missing)
            json.dumps(r, allow_nan=False)
            self.assertFalse(r["available"])
            self.assertFalse(os.path.exists(missing))
            self.assertEqual(r["episodes_total"], 0)
            self.assertIsNone(r["summary"]["verification_rate_pct"])
            self.assertTrue(r["summary"]["low_sample_warning"])
            self.assertEqual(r["bookmakers"], [])
            self.assertEqual(r["by_bookmaker_market_family"], [])
            self.assertEqual(r["bettracker"], {"included": False, "status": "unavailable"})

            # None / empty path
            self.assertFalse(scorecard(None)["available"])
            self.assertFalse(scorecard("")["available"])

            # Corrupt / non-SQLite file
            corrupt = os.path.join(tmp, "corrupt.sqlite3")
            with open(corrupt, "wb") as f:
                f.write(b"not a sqlite database")
            with open(corrupt, "rb") as f:
                raw_before = f.read()
            self.assertFalse(scorecard(corrupt)["available"])
            with open(corrupt, "rb") as f:
                self.assertEqual(f.read(), raw_before)

            # SQLite without episodes table
            no_ep = os.path.join(tmp, "no_ep.sqlite3")
            c = sqlite3.connect(no_ep)
            c.execute("CREATE TABLE other (x INTEGER)")
            c.commit()
            c.close()
            self.assertFalse(scorecard(no_ep)["available"])
            self.assertFalse(os.path.exists(no_ep + "-wal"))
            self.assertFalse(os.path.exists(no_ep + "-shm"))

            # Valid empty ArbHistory DB
            empty_path = _db(tmp)
            h = ArbHistory(empty_path, clock=_Clock())
            h.close()
            r_empty = scorecard(empty_path)
            self.assertTrue(r_empty["available"])
            self.assertEqual(r_empty["episodes_total"], 0)
            self.assertIsNone(r_empty["summary"]["verification_rate_pct"])
            self.assertTrue(r_empty["summary"]["low_sample_warning"])
            self.assertEqual(r_empty["bookmakers"], [])

            # Minimal legacy schema (no transitions table, no publication_verified column)
            min_path = os.path.join(tmp, "minimal.sqlite3")
            c = sqlite3.connect(min_path)
            c.execute(
                "CREATE TABLE episodes (id INTEGER PRIMARY KEY, lane TEXT, state TEXT, "
                "since REAL, last REAL, ended REAL, books TEXT, group_key TEXT, "
                "end_kind TEXT, end_cause TEXT, latest_data TEXT)"
            )
            payload = json.dumps({
                "market": "totals_2.5",
                "revalidation": {"status": "confirmed", "requested_at": 100.0, "completed_at": 100.5},
            })
            c.execute(
                "INSERT INTO episodes VALUES (1, 'A', 'invalid', 100.0, 115.0, 115.0, "
                "'|FortunaSK|Tipos|', '[\"totals_2.5\",\"prematch\",[]]', 'expired', 'quote_stale', ?)",
                (payload,),
            )
            c.commit()
            c.close()
            r_min = scorecard(min_path)
            self.assertTrue(r_min["available"])
            self.assertEqual(r_min["episodes_total"], 1)
            self.assertEqual(r_min["summary"]["verified_opportunities"], 1)
            by_bk = {b["bookmaker"]: b for b in r_min["bookmakers"]}
            self.assertEqual(by_bk["FortunaSK"]["revalidation"]["latency_p50_sec"], 0.5)
            self.assertEqual(by_bk["FortunaSK"]["lock_in_time"]["avg_sec"], 15.0)
            self.assertFalse(os.path.exists(min_path + "-wal"))
            self.assertFalse(os.path.exists(min_path + "-shm"))

    def test_per_bookmaker_and_market_family_metrics_and_exclusions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = _db(tmp)
            _seed_comprehensive(path)
            res = scorecard(path)
            json.dumps(res, allow_nan=False)

            # Determinism check
            self.assertEqual(res, scorecard(path))

            # Scope & exclusions
            self.assertTrue(res["available"])
            self.assertEqual(res["episodes_total"], 8)
            self.assertEqual(res["excluded"], {"shadow_B": 1, "live": 1, "other_lane": 1})

            # Unique vs verified summary:
            # 7 unique group_keys (e1a+e1b share 1, plus e2, e3, e4, e5, e6, e7).
            # Verified: e1 (confirmed in e1a) + e5 (publication_verified=True) = 2.
            # e4 was vetoed by operator_incorrect_match -> NOT verified!
            summary = res["summary"]
            self.assertEqual(summary["unique_opportunities"], 7)
            self.assertEqual(summary["episodes_total"], 8)
            self.assertEqual(summary["verified_opportunities"], 2)
            self.assertEqual(summary["verification_n"], 7)
            self.assertAlmostEqual(summary["verification_rate_pct"], round(200.0 / 7.0, 4))
            self.assertTrue(summary["low_sample_warning"])

            bks = {b["bookmaker"]: b for b in res["bookmakers"]}
            self.assertEqual(set(bks), {"FortunaSK", "Tipos", "Stake", "NikéSK"})

            # --- FortunaSK: e1a, e1b (same group), e2, e3, e5, e6, e7 -> 7 episodes, 6 unique, 2 verified
            fort = bks["FortunaSK"]
            self.assertEqual(fort["episodes"], 7)
            self.assertEqual(fort["unique_opportunities"], 6)
            self.assertEqual(fort["verified_opportunities"], 2)
            self.assertEqual(fort["verification_n"], 6)
            self.assertAlmostEqual(fort["verification_rate_pct"], round(200.0 / 6.0, 4))
            self.assertEqual(fort["sample_size"], 6)
            self.assertTrue(fort["low_sample_warning"])

            # FortunaSK revalidation:
            # e1a (confirmed, 0.2s — carry-over deduped!), e2 (invalidated, 0.3s, counterparty_failure),
            # e3 (invalidated, 0.5s, profit_dropped), e7 (invalidated, 0.6s, price_moved_unprofitable).
            frv = fort["revalidation"]
            self.assertEqual(frv["n"], 4)
            self.assertEqual(frv["confirmed"], 1)
            self.assertEqual(frv["success_rate_pct"], 25.0)
            self.assertEqual(frv["latency_n"], 4)
            # Sorted latencies: [0.2, 0.3, 0.5, 0.6] -> p50=0.4, p95=0.5 + 0.85*0.1 = 0.585
            self.assertEqual(frv["latency_p50_sec"], 0.4)
            self.assertEqual(frv["latency_p95_sec"], 0.585)
            self.assertEqual(frv["failure_reasons"], {
                "counterparty_failure": 1,
                "price_moved_unprofitable": 1,
                "profit_dropped": 1,
            })
            self.assertTrue(frv["low_sample_warning"])

            # FortunaSK price-change kill:
            # Closed episodes: e1a, e1b, e2, e3, e7 = 5 (e5 active, e6 interrupted excluded).
            # Kills: e3 + e7 (both price_moved_unprofitable) = 2 -> 40.0%.
            fpk = fort["price_change_kill"]
            self.assertEqual(fpk["n"], 5)
            self.assertEqual(fpk["kills"], 2)
            self.assertEqual(fpk["rate_pct"], 40.0)
            self.assertEqual(fpk["reasons"], {"price_moved_unprofitable": 2})
            self.assertEqual(sum(fpk["reasons"].values()), fpk["kills"])

            # FortunaSK expiry breakdown (e1a quote_stale, e1b scan_combination_absent, e2 revalidation_timeout,
            # e3 price_moved_unprofitable, e7 price_moved_unprofitable)
            fex = fort["expiry_breakdown"]
            self.assertEqual(fex["n"], 5)
            self.assertEqual(fex["by_end_kind"], {"ended": 4, "expired": 1})
            self.assertEqual(fex["by_end_cause"], {
                "price_moved_unprofitable": 2,
                "quote_stale": 1,
                "revalidation_timeout": 1,
                SCAN_ABSENT_CAUSE: 1,
            })

            # FortunaSK lock-in time (closed durations: e1a=20, e1b=10, e2=5, e3=4, e7=12 -> sorted [4,5,10,12,20])
            flt = fort["lock_in_time"]
            self.assertEqual(flt["n"], 5)
            self.assertEqual(flt["avg_sec"], 10.2)
            self.assertEqual(flt["median_sec"], 10.0)
            self.assertEqual(flt["time_to_confirm_n"], 2)  # e1a (1.4s) + e5 (5.0s)
            self.assertEqual(flt["time_to_confirm_avg_sec"], 3.2)
            self.assertEqual(flt["post_confirm_window_n"], 1)  # e1a (18.6s)
            self.assertEqual(flt["post_confirm_window_avg_sec"], 18.6)

            # --- Stake: e2, e3, e4 -> 3 episodes, 3 unique, 0 verified (e4 vetoed!)
            stake = bks["Stake"]
            self.assertEqual(stake["episodes"], 3)
            self.assertEqual(stake["unique_opportunities"], 3)
            self.assertEqual(stake["verified_opportunities"], 0)
            self.assertEqual(stake["verification_rate_pct"], 0.0)
            # Stake revalidation: e2 (invalidated, 2.5s, timeout), e3 (invalidated, 0.8s, profit_dropped),
            # e4 (confirmed, 1.0s) -> sorted [0.8, 1.0, 2.5], p50=1.0, p95=1.0+0.9*1.5=2.35
            srv = stake["revalidation"]
            self.assertEqual(srv["n"], 3)
            self.assertEqual(srv["confirmed"], 1)
            self.assertEqual(srv["latency_n"], 3)
            self.assertEqual(srv["latency_p50_sec"], 1.0)
            self.assertEqual(srv["latency_p95_sec"], 2.35)
            self.assertEqual(srv["failure_reasons"], {"profit_dropped": 1, "timeout": 1})
            self.assertEqual(stake["expiry_breakdown"]["by_end_kind"], {"ended": 2, "rejected": 1})
            self.assertEqual(stake["expiry_breakdown"]["by_end_cause"]["operator_incorrect_match"], 1)

            # --- Per-(bookmaker, market_family) breakdown
            fams = {(r["bookmaker"], r["market_family"]): r for r in res["by_bookmaker_market_family"]}
            # FortunaSK x totals combines totals_2.5 (e1a, e1b) + rt_totals_5.5 (e2) = 3 episodes, 2 unique
            ftot = fams[("FortunaSK", "totals")]
            self.assertEqual(ftot["episodes"], 3)
            self.assertEqual(ftot["unique_opportunities"], 2)
            self.assertEqual(ftot["verified_opportunities"], 1)
            self.assertEqual(ftot["verification_rate_pct"], 50.0)
            self.assertEqual(ftot["revalidation"]["n"], 2)
            self.assertEqual(ftot["revalidation"]["confirmed"], 1)
            self.assertEqual(ftot["revalidation"]["success_rate_pct"], 50.0)
            self.assertEqual(ftot["lock_in_time"]["n"], 3)  # e1a=20, e1b=10, e2=5

            # FortunaSK x h2h combines 1h_h2h (e3) + h2h_regtime (e7) = 2 episodes, 2 unique, 100% price kill
            fh2h = fams[("FortunaSK", "h2h")]
            self.assertEqual(fh2h["episodes"], 2)
            self.assertEqual(fh2h["unique_opportunities"], 2)
            self.assertEqual(fh2h["price_change_kill"]["n"], 2)
            self.assertEqual(fh2h["price_change_kill"]["kills"], 2)
            self.assertEqual(fh2h["price_change_kill"]["rate_pct"], 100.0)

            # FortunaSK x btts has e5 (active) + e6 (interrupted) -> 0 closed -> None rates/latencies, NEVER 0!
            fbtts = fams[("FortunaSK", "btts")]
            self.assertEqual(fbtts["episodes"], 2)
            self.assertEqual(fbtts["revalidation"]["n"], 0)
            self.assertIsNone(fbtts["revalidation"]["success_rate_pct"])
            self.assertIsNone(fbtts["revalidation"]["latency_p50_sec"])
            self.assertIsNone(fbtts["revalidation"]["latency_p95_sec"])
            self.assertEqual(fbtts["price_change_kill"]["n"], 0)
            self.assertIsNone(fbtts["price_change_kill"]["rate_pct"])
            self.assertEqual(fbtts["lock_in_time"]["n"], 0)
            self.assertIsNone(fbtts["lock_in_time"]["avg_sec"])
            self.assertIsNone(fbtts["lock_in_time"]["median_sec"])

    def test_low_sample_warnings_configurable_threshold(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = _db(tmp)
            clock = _Clock()
            h = ArbHistory(path, clock=clock)
            # 25 unique opportunities for FortunaSK x Tipos (totals_2.5),
            # only 5 with measured latency to test partial latency low-N warning too!
            for i in range(25):
                t0 = 1000.0 + i * 100.0
                lg = _legs("FortunaSK", "Tipos", fid_a=f"fa{i}", fid_b=f"fb{i}")
                h.write([("A", "run1", _rec(key=f"ver:ft{i}", since=t0, last=t0,
                                            market="totals_2.5", legs=lg), META)])
                rv = {"status": "confirmed", "confirmed_profit": 2.5, "completed_at": t0 + 1.0}
                if i < 5:
                    rv["requested_at"] = t0 + 0.5
                h.write([("A", "run1", _rec(key=f"ver:ft{i}", since=t0, last=t0 + 1.0,
                                            market="totals_2.5", legs=lg, revalidation=rv), META)])
                h.write([("A", "run1", _rec(key=f"ver:ft{i}", since=t0, last=t0 + 15.0,
                                            state="invalid", market="totals_2.5", legs=lg,
                                            end_cause="quote_stale", reason="stale"), META)])
            # 5 unique opportunities for Stake x Synottip (h2h)
            for i in range(5):
                t0 = 5000.0 + i * 100.0
                lg = _legs("Stake", "Synottip", fid_a=f"sa{i}", fid_b=f"sb{i}")
                h.write([("A", "run1", _rec(key=f"ver:ss{i}", since=t0, last=t0,
                                            market="h2h", legs=lg), META)])
                h.write([("A", "run1", _rec(key=f"ver:ss{i}", since=t0, last=t0 + 4.0,
                                            state="invalid", market="h2h", legs=lg,
                                            end_cause="price_moved_unprofitable", reason="moved"), META)])
            h.close()

            # Default threshold = 20
            r20 = scorecard(path)
            self.assertEqual(r20["low_sample_threshold"], DEFAULT_LOW_SAMPLE_THRESHOLD)
            self.assertFalse(r20["summary"]["low_sample_warning"])  # 30 >= 20
            b20 = {b["bookmaker"]: b for b in r20["bookmakers"]}
            self.assertFalse(b20["FortunaSK"]["low_sample_warning"])  # 25 >= 20
            self.assertFalse(b20["FortunaSK"]["price_change_kill"]["low_sample_warning"])
            self.assertFalse(b20["FortunaSK"]["expiry_breakdown"]["low_sample_warning"])
            self.assertFalse(b20["FortunaSK"]["lock_in_time"]["low_sample_warning"])
            # Latency n=5 < 20 flags revalidation warning even though revalidation n=25!
            self.assertEqual(b20["FortunaSK"]["revalidation"]["n"], 25)
            self.assertEqual(b20["FortunaSK"]["revalidation"]["latency_n"], 5)
            self.assertTrue(b20["FortunaSK"]["revalidation"]["latency_low_sample_warning"])
            self.assertTrue(b20["FortunaSK"]["revalidation"]["low_sample_warning"])

            # Stake has n=5 < 20 -> all low_sample_warning True
            self.assertTrue(b20["Stake"]["low_sample_warning"])
            self.assertTrue(b20["Stake"]["price_change_kill"]["low_sample_warning"])
            self.assertTrue(b20["Stake"]["expiry_breakdown"]["low_sample_warning"])
            self.assertTrue(b20["Stake"]["lock_in_time"]["low_sample_warning"])

            # Higher threshold = 30 -> FortunaSK (n=25) flips to low_sample_warning=True
            r30 = scorecard(path, low_sample_threshold=30)
            self.assertEqual(r30["low_sample_threshold"], 30)
            b30 = {b["bookmaker"]: b for b in r30["bookmakers"]}
            self.assertTrue(b30["FortunaSK"]["low_sample_warning"])
            self.assertTrue(b30["FortunaSK"]["lock_in_time"]["low_sample_warning"])

            # Lower threshold = 4 -> Stake (n=5) flips to low_sample_warning=False
            r4 = scorecard(path, low_sample_threshold=4)
            b4 = {b["bookmaker"]: b for b in r4["bookmakers"]}
            self.assertFalse(b4["Stake"]["low_sample_warning"])
            self.assertFalse(b4["FortunaSK"]["revalidation"]["low_sample_warning"])

    def test_bettracker_locked_vs_unlocked_and_readonly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = _db(tmp)
            _seed_comprehensive(path)

            # 1) Locked via metrics sentinel -> never fails, never reads DB
            class _BoomDB:
                def read(self, *_a, **_kw):
                    raise AssertionError("Must never query BetTracker when locked!")

            for sentinel in ({"status": "locked"}, {"locked": True}, {"unlocked": False}):
                r_lock = scorecard(path, bettracker_db=_BoomDB(), bettracker_metrics=sentinel)
                self.assertEqual(r_lock["bettracker"], {"included": False, "status": "locked"})
                self.assertTrue(all(b["realized"] is None for b in r_lock["bookmakers"]))

            # 2) Locked via object attribute or 403 BetError
            class _LockedObj:
                unlocked = False

            r_lock_attr = scorecard(path, bettracker_db=_LockedObj())
            self.assertEqual(r_lock_attr["bettracker"], {"included": False, "status": "locked"})

            class _ForbiddenCoord:
                def read(self, *_a, **_kw):
                    raise BetError("forbidden", 403, "locked")

            r_lock_403 = scorecard(path, bettracker_db=_ForbiddenCoord())
            self.assertEqual(r_lock_403["bettracker"], {"included": False, "status": "locked"})

            # 3) Unlocked via direct metrics dict
            r_dict = scorecard(path, bettracker_metrics={
                "unlocked": True,
                "by_bookmaker": {
                    "fortuna": {"accepted": 22, "rejected": 2, "cancelled": 1, "unknown": 0,
                                "turnover_eur": 550.0, "pnl_eur": 16.5},
                    "nike": {"accepted": 3, "rejected": 1, "cancelled": 0, "unknown": 0,
                             "turnover_eur": 75.0, "pnl_eur": -2.0},
                },
            })
            self.assertEqual(r_dict["bettracker"], {"included": True, "status": "unlocked"})
            b_dict = {b["bookmaker"]: b for b in r_dict["bookmakers"]}
            self.assertEqual(b_dict["FortunaSK"]["realized"], {
                "n": 25, "accepted": 22, "rejected": 2, "cancelled": 1, "unknown": 0,
                "turnover_eur": 550.0, "pnl_eur": 16.5, "roi_pct": 3.0,
                "low_sample_warning": False,
            })
            self.assertEqual(b_dict["NikéSK"]["realized"]["n"], 4)
            self.assertTrue(b_dict["NikéSK"]["realized"]["low_sample_warning"])
            self.assertIsNone(b_dict["Stake"]["realized"])

            # 4) Unlocked via BetTracker v2 report() bucket structure
            r_buckets = scorecard(path, bettracker_metrics={
                "buckets": [
                    {"accounts": [
                        {"book": "fortuna", "currency": "EUR", "scale": 2,
                         "accepted": 10, "rejected": 1, "cancelled_count": 0, "unknown_count": 1,
                         "turnover": 25000, "settled_cost": 20000, "pnl": 600},
                        {"book": "tipos", "currency": "EUR", "scale": 2,
                         "accepted": 5, "rejected": 0, "cancelled_count": 1, "unknown_count": 0,
                         "turnover": 10000, "settled_cost": 10000, "pnl": 250},
                    ]},
                ],
            })
            self.assertEqual(r_buckets["bettracker"], {"included": True, "status": "unlocked"})
            b_buck = {b["bookmaker"]: b for b in r_buckets["bookmakers"]}
            self.assertEqual(b_buck["FortunaSK"]["realized"], {
                "n": 12, "accepted": 10, "rejected": 1, "cancelled": 0, "unknown": 1,
                "turnover_eur": 250.0, "pnl_eur": 6.0, "roi_pct": 3.0,
                "low_sample_warning": True,
            })
            self.assertEqual(b_buck["Tipos"]["realized"]["n"], 5)  # accepted=5 overlaps cancelled=1 -> n=5, not 6
            self.assertEqual(b_buck["Tipos"]["realized"]["pnl_eur"], 2.5)
            self.assertEqual(b_buck["Tipos"]["realized"]["cancelled"], 1)

            # 4b) Report buckets honest-n edge cases: 10 accepted+10 cancelled -> n=10 (low_sample_warning=True!),
            #     and cross-period carry-over (accepted=0, cancelled_count=1) -> n=1.
            r_buck_edge = scorecard(path, bettracker_metrics={
                "buckets": [
                    {"accounts": [
                        {"book": "fortuna", "currency": "EUR", "scale": 2,
                         "accepted": 10, "rejected": 0, "cancelled_count": 10, "unknown_count": 0,
                         "turnover": 25000, "settled_cost": 0, "pnl": 0},
                        {"book": "tipos", "currency": "EUR", "scale": 2,
                         "accepted": 0, "rejected": 0, "cancelled_count": 1, "unknown_count": 0,
                         "turnover": 0, "settled_cost": 0, "pnl": 0},
                    ]},
                ],
            })
            b_edge = {b["bookmaker"]: b for b in r_buck_edge["bookmakers"]}
            self.assertEqual(b_edge["FortunaSK"]["realized"]["n"], 10)
            self.assertTrue(b_edge["FortunaSK"]["realized"]["low_sample_warning"])
            self.assertEqual(b_edge["Tipos"]["realized"]["n"], 1)

            # 5) Unlocked real BetTracker v2 SQLite DB (chmod 0444, with reversed event!)
            bt_dir = os.path.join(tmp, "bt")
            os.makedirs(bt_dir)
            bt_path = os.path.join(bt_dir, "bettracker.sqlite3")
            c = sqlite3.connect(bt_path)
            for stmt in _V2_DDL:
                c.execute(stmt)
            c.execute("INSERT INTO control VALUES (1, 0, 1, 0)")
            c.execute("INSERT INTO accounts VALUES ('acc_f', 'fortuna', 'main', 'EUR', 2, 'active', 1, NULL)")
            c.execute("INSERT INTO accounts VALUES ('acc_s', 'stake', 'main', 'EUR', 2, 'active', 1, NULL)")
            c.execute("INSERT INTO accounts VALUES ('acc_t', 'tipos', 'main', 'EUR', 2, 'active', 1, NULL)")
            c.execute("INSERT INTO accounts VALUES ('acc_n', 'nike', 'main', 'EUR', 2, 'active', 1, NULL)")
            c.execute("INSERT INTO operations VALUES ('op1', 'scanner', 'k1', 100.0, 100.0, NULL, 'fp1', 'closed', 1, 1000, NULL, '{}', 2000)")
            c.execute("INSERT INTO tickets VALUES ('t1', 'op1', 0, 'acc_f', NULL, '{}', 10000, '2.00', 'accepted', 'won', NULL, 'ext1', 1000, 1100, 10000, '2.00', 2000, 1)")
            c.execute("INSERT INTO tickets VALUES ('t2', 'op1', 1, 'acc_s', NULL, '{}', 10000, '2.10', 'rejected', 'none', NULL, NULL, 1000, NULL, NULL, NULL, 1500, 1)")
            c.execute("INSERT INTO tickets VALUES ('t3', 'op1', 2, 'acc_t', NULL, '{}', 5000, '2.05', 'accepted', 'cancelled', NULL, 'ext3', 1000, 1100, 5000, '2.05', 1800, 1)")
            c.execute("INSERT INTO tickets VALUES ('t4', 'op1', 3, 'acc_n', NULL, '{}', 5000, '2.00', 'unknown', 'none', NULL, NULL, 1000, NULL, NULL, NULL, 1900, 1)")
            c.execute("INSERT INTO commands VALUES ('req1', 'owner', ?, 1000, '{}')", ("a" * 64,))
            c.execute("INSERT INTO commands VALUES ('req2', 'owner', ?, 1100, '{}')", ("b" * 64,))
            c.execute("INSERT INTO commands VALUES ('req3', 'owner', ?, 1200, '{}')", ("c" * 64,))
            c.execute("INSERT INTO commands VALUES ('req4', 'owner', ?, 1300, '{}')", ("d" * 64,))
            c.execute("INSERT INTO commands VALUES ('req5', 'owner', ?, 1400, '{}')", ("e" * 64,))
            # Active accept on t1 + active credit with PnL +5.00 EUR on 100.00 EUR settled
            c.execute("INSERT INTO events VALUES (1, 'ev1', 'req1', 0, 'accept', 'owner', 'op1', 't1', 'acc_f', 1100, 1100, '{}', '{\"accepted_minor\":10000}', NULL)")
            c.execute("INSERT INTO entries VALUES (1, 0, 'acc_f', 't1', 'accept', -10000, 0, 10000, 10000, 0, 0)")
            c.execute("INSERT INTO events VALUES (2, 'ev2', 'req1', 1, 'credit', 'owner', 'op1', 't1', 'acc_f', 2000, 2000, '{}', '{\"result\":\"won\"}', NULL)")
            c.execute("INSERT INTO entries VALUES (2, 0, 'acc_f', 't1', 'credit', 10500, 0, -10000, 0, 10000, 500)")
            # Active reject on t2
            c.execute("INSERT INTO events VALUES (3, 'ev3', 'req2', 0, 'reject', 'owner', 'op1', 't2', 'acc_s', 1500, 1500, '{}', '{}', NULL)")
            # Erroneous extra credit on t1 that gets REVERSED by seq=5 -> must be ignored!
            c.execute("INSERT INTO events VALUES (4, 'ev4', 'req3', 0, 'credit', 'owner', 'op1', 't1', 'acc_f', 2100, 2100, '{}', '{\"result\":\"won\"}', NULL)")
            c.execute("INSERT INTO entries VALUES (4, 0, 'acc_f', 't1', 'credit', 99900, 0, 0, 0, 0, 99900)")
            c.execute("INSERT INTO events VALUES (5, 'ev5', 'req3', 1, 'reversal', 'owner', 'op1', 't1', 'acc_f', 2200, 2200, '{}', '{}', 4)")
            # Accepted + cancelled (storno) on same ticket t3 -> accepted=1, cancelled=1, MUST have n=1 (not 2!)
            c.execute("INSERT INTO events VALUES (6, 'ev6', 'req4', 0, 'accept', 'owner', 'op1', 't3', 'acc_t', 1100, 1100, '{}', '{\"accepted_minor\":5000}', NULL)")
            c.execute("INSERT INTO entries VALUES (6, 0, 'acc_t', 't3', 'accept', -5000, 0, 5000, 5000, 0, 0)")
            c.execute("INSERT INTO events VALUES (7, 'ev7', 'req4', 1, 'credit', 'owner', 'op1', 't3', 'acc_t', 1800, 1800, '{}', '{\"result\":\"cancelled\"}', NULL)")
            c.execute("INSERT INTO entries VALUES (7, 0, 'acc_t', 't3', 'credit', 5000, 0, -5000, 0, 0, 0)")
            # record_external with submission='accepted' and missing accepted_minor -> parity with bettracker_reports: unknown!
            c.execute("INSERT INTO events VALUES (8, 'ev8', 'req5', 0, 'record_external', 'owner', 'op1', 't4', 'acc_n', 1900, 1900, '{}', '{\"submission\":\"accepted\"}', NULL)")
            c.commit()
            c.close()

            os.chmod(bt_path, 0o444)
            os.chmod(bt_dir, 0o555)
            try:
                bt_sha_before = _sha256(bt_path)
                r_v2 = scorecard(path, bettracker_db=bt_path)
                self.assertEqual(r_v2["bettracker"], {"included": True, "status": "unlocked"})
                b_v2 = {b["bookmaker"]: b for b in r_v2["bookmakers"]}
                self.assertEqual(b_v2["FortunaSK"]["realized"], {
                    "n": 1, "accepted": 1, "rejected": 0, "cancelled": 0, "unknown": 0,
                    "turnover_eur": 100.0, "pnl_eur": 5.0, "roi_pct": 5.0,
                    "low_sample_warning": True,
                })
                self.assertEqual(b_v2["Stake"]["realized"], {
                    "n": 1, "accepted": 0, "rejected": 1, "cancelled": 0, "unknown": 0,
                    "turnover_eur": None, "pnl_eur": None, "roi_pct": None,
                    "low_sample_warning": True,
                })
                # Tipos: 1 accepted+cancelled ticket -> n MUST be 1, not 2!
                self.assertEqual(b_v2["Tipos"]["realized"], {
                    "n": 1, "accepted": 1, "rejected": 0, "cancelled": 1, "unknown": 0,
                    "turnover_eur": 50.0, "pnl_eur": 0.0, "roi_pct": 0.0,
                    "low_sample_warning": True,
                })
                # NikéSK: record_external accepted without accepted_minor -> unknown, n=1
                self.assertEqual(b_v2["NikéSK"]["realized"], {
                    "n": 1, "accepted": 0, "rejected": 0, "cancelled": 0, "unknown": 1,
                    "turnover_eur": None, "pnl_eur": None, "roi_pct": None,
                    "low_sample_warning": True,
                })
                self.assertEqual(sorted(os.listdir(bt_dir)), ["bettracker.sqlite3"])
                self.assertEqual(_sha256(bt_path), bt_sha_before)

                # Also verify Coordinator-shaped wrapper (.path = scanner JSON, .store.path = bt_path):
                # 1) Raw Coordinator without explicit unlock attestation MUST fail closed as locked
                class _StoreStub:
                    def __init__(self, p):
                        self.path = p

                class _RawCoordStub:
                    def __init__(self, p):
                        self.store = _StoreStub(p)
                        self.path = os.path.join(tmp, "scanner_state.json")

                r_raw_coord = scorecard(path, bettracker_db=_RawCoordStub(bt_path))
                self.assertEqual(r_raw_coord["bettracker"], {"included": False, "status": "locked"})
                self.assertTrue(all(b["realized"] is None for b in r_raw_coord["bookmakers"]))

                # 2) Explicitly unlocked Coordinator (unlocked=True / locked=False / is_unlocked()->True) succeeds
                class _UnlockedCoordStub(_RawCoordStub):
                    unlocked = True

                class _MethodUnlockedCoordStub(_RawCoordStub):
                    def is_unlocked(self):
                        return True

                for coord_obj in (_UnlockedCoordStub(bt_path), _MethodUnlockedCoordStub(bt_path)):
                    r_coord = scorecard(path, bettracker_db=coord_obj)
                    self.assertEqual(r_coord["bettracker"], {"included": True, "status": "unlocked"})
                    self.assertEqual(
                        {b["bookmaker"]: b["realized"] for b in r_coord["bookmakers"]},
                        {b["bookmaker"]: b["realized"] for b in r_v2["bookmakers"]},
                    )

                # Also verify direct open sqlite3.Connection read-only
                ro_con = _open_readonly_sqlite(bt_path)
                try:
                    r_con = scorecard(path, bettracker_db=ro_con)
                    self.assertEqual(r_con["bettracker"], {"included": True, "status": "unlocked"})
                    self.assertEqual(
                        {b["bookmaker"]: b["realized"] for b in r_con["bookmakers"]},
                        {b["bookmaker"]: b["realized"] for b in r_v2["bookmakers"]},
                    )
                finally:
                    ro_con.close()
                self.assertEqual(sorted(os.listdir(bt_dir)), ["bettracker.sqlite3"])
            finally:
                os.chmod(bt_dir, 0o755)
                os.chmod(bt_path, 0o644)

            # 6) Unlocked BetTracker v1 SQLite DB (`bets` table, chmod 0444, zero WAL/SHM)
            bt1_dir = os.path.join(tmp, "bt1")
            os.makedirs(bt1_dir)
            bt1_path = os.path.join(bt1_dir, "bettracker_v1.sqlite3")
            c1 = sqlite3.connect(bt1_path)
            c1.execute("CREATE TABLE bets (seq INTEGER PRIMARY KEY, id TEXT, data TEXT)")
            c1.execute(
                "INSERT INTO bets VALUES (1, 'b1', ?)",
                (json.dumps({
                    "id": "b1", "status": "settled",
                    "legs": [
                        {"book": "fortuna", "stake_eur": 50.0, "result": "won", "actual_payout_eur": 105.0},
                        {"book": "tipos", "stake_eur": 50.0, "result": "lost", "actual_payout_eur": 0.0},
                    ],
                }),),
            )
            c1.execute(
                "INSERT INTO bets VALUES (2, 'b2', ?)",
                (json.dumps({
                    "id": "b2", "status": "cancelled",
                    "legs": [{"book": "fortuna", "stake_eur": 25.0, "result": None, "actual_payout_eur": None}],
                }),),
            )
            c1.commit()
            c1.close()
            os.chmod(bt1_path, 0o444)
            os.chmod(bt1_dir, 0o555)
            try:
                r_v1 = scorecard(path, bettracker_db=bt1_path)
                self.assertEqual(r_v1["bettracker"], {"included": True, "status": "unlocked"})
                b_v1 = {b["bookmaker"]: b for b in r_v1["bookmakers"]}
                self.assertEqual(b_v1["FortunaSK"]["realized"], {
                    "n": 2, "accepted": 1, "rejected": 0, "cancelled": 1, "unknown": 0,
                    "turnover_eur": 50.0, "pnl_eur": 55.0, "roi_pct": 110.0,
                    "low_sample_warning": True,
                })
                self.assertEqual(b_v1["Tipos"]["realized"], {
                    "n": 1, "accepted": 1, "rejected": 0, "cancelled": 0, "unknown": 0,
                    "turnover_eur": 50.0, "pnl_eur": -50.0, "roi_pct": -100.0,
                    "low_sample_warning": True,
                })
                self.assertEqual(sorted(os.listdir(bt1_dir)), ["bettracker_v1.sqlite3"])
            finally:
                os.chmod(bt1_dir, 0o755)
                os.chmod(bt1_path, 0o644)

            # 7) Minimal v2 DB with tickets-table fallback (no verdict events):
            #    accepted+cancelled ticket still counts distinct n=1 (not 2!).
            bt_fb = os.path.join(tmp, "bt_fallback.sqlite3")
            cfb = sqlite3.connect(bt_fb)
            for stmt in _V2_DDL:
                cfb.execute(stmt)
            cfb.execute("INSERT INTO accounts VALUES ('acc_t', 'tipos', 'main', 'EUR', 2, 'active', 1, NULL)")
            cfb.execute("INSERT INTO operations VALUES ('op1', 'scanner', 'k1', 100.0, 100.0, NULL, 'fp1', 'closed', 1, 1000, NULL, '{}', 2000)")
            cfb.execute("INSERT INTO tickets VALUES ('t_storno', 'op1', 0, 'acc_t', NULL, '{}', 5000, '2.05', 'accepted', 'cancelled', NULL, 'ext_s', 1000, 1100, 5000, '2.05', 1800, 1)")
            cfb.commit()
            cfb.close()
            r_fb = scorecard(path, bettracker_db=bt_fb)
            b_fb = {b["bookmaker"]: b for b in r_fb["bookmakers"]}
            self.assertEqual(b_fb["Tipos"]["realized"], {
                "n": 1, "accepted": 1, "rejected": 0, "cancelled": 1, "unknown": 0,
                "turnover_eur": None, "pnl_eur": None, "roi_pct": None,
                "low_sample_warning": True,
            })

    def test_refreshing_transition_latency_and_multi_reval_and_null_books(self) -> None:
        """Covers refreshing->confirmed timing fallback, 2 distinct revals in one episode,
        profit_dropped price-kill detection without explicit end_cause, and NULL books safety."""
        with tempfile.TemporaryDirectory() as tmp:
            path = _db(tmp)
            clock = _Clock()
            h = ArbHistory(path, clock=clock)
            lg = _legs("FortunaSK", "TipsportSK", fid_a="fa99", fid_b="fb99")
            # Episode with refreshing at 101.0 -> confirmed at 101.7 (no requested_at in blob -> 0.7s)
            # -> later second reval invalidated by profit_dropped at 106.0 (requested_at=105.0 -> 1.0s)
            h.write([("A", "run1", _rec(key="ver:mr1", since=100.0, last=100.0,
                                        market="totals_2.5~totals_2.0", legs=lg), META)])
            h.write([("A", "run1", _rec(key="ver:mr1", since=100.0, last=101.0,
                                        market="totals_2.5~totals_2.0", legs=lg,
                                        revalidation={"status": "refreshing"}), META)])
            h.write([("A", "run1", _rec(key="ver:mr1", since=100.0, last=101.7,
                                        market="totals_2.5~totals_2.0", legs=lg,
                                        revalidation={"status": "confirmed", "confirmed_profit": 2.9,
                                                      "completed_at": 101.7}), META)])
            h.write([("A", "run1", _rec(key="ver:mr1", since=100.0, last=106.0,
                                        market="totals_2.5~totals_2.0", legs=lg,
                                        revalidation={"status": "invalidated", "reason": "profit_dropped:-0.15%",
                                                      "requested_at": 105.0, "completed_at": 106.0}), META)])
            h.write([("A", "run1", _rec(key="ver:nullbk", since=200.0, last=205.0,
                                        market="btts", legs=lg), META)])
            h.close()

            con = sqlite3.connect(path)
            con.execute("UPDATE episodes SET books = NULL WHERE key = 'ver:nullbk'")
            con.commit()
            con.close()

            res = scorecard(path)
            self.assertTrue(res["available"])
            self.assertEqual(res["episodes_total"], 2)
            bks = {b["bookmaker"]: b for b in res["bookmakers"]}
            self.assertEqual(set(bks), {"FortunaSK", "TipsportSK"})
            fort = bks["FortunaSK"]
            # Two distinct revalidations: 1 confirmed (0.7s), 1 invalidated (1.0s)
            self.assertEqual(fort["revalidation"]["n"], 2)
            self.assertEqual(fort["revalidation"]["confirmed"], 1)
            self.assertEqual(fort["revalidation"]["success_rate_pct"], 50.0)
            self.assertEqual(fort["revalidation"]["latency_n"], 2)
            self.assertEqual(fort["revalidation"]["latency_p50_sec"], 0.85)
            self.assertEqual(fort["revalidation"]["latency_p95_sec"], 0.985)
            # Active episode still killed by profit_dropped revalidation -> counted in price_change_kill
            self.assertEqual(fort["price_change_kill"]["n"], 1)
            self.assertEqual(fort["price_change_kill"]["kills"], 1)
            self.assertEqual(fort["price_change_kill"]["rate_pct"], 100.0)
            self.assertEqual(fort["price_change_kill"]["reasons"], {"profit_dropped": 1})
            # Market family for totals_2.5~totals_2.0 is "totals"
            fams = {(r["bookmaker"], r["market_family"]) for r in res["by_bookmaker_market_family"]}
            self.assertIn(("FortunaSK", "totals"), fams)
            self.assertIn(("TipsportSK", "totals"), fams)

    def test_market_family_and_book_key_helpers(self) -> None:
        self.assertEqual(extract_market_family("h2h"), "h2h")
        self.assertEqual(extract_market_family("h2h_regtime"), "h2h")
        self.assertEqual(extract_market_family("1h_h2h"), "h2h")
        self.assertEqual(extract_market_family("totals_2.5"), "totals")
        self.assertEqual(extract_market_family("rt_totals_5.5"), "totals")
        self.assertEqual(extract_market_family("pts_totals_164.5"), "totals")
        self.assertEqual(extract_market_family("home_totals_1.5"), "totals")
        self.assertEqual(extract_market_family("ah_-1.5"), "ah")
        self.assertEqual(extract_market_family("eh_-1.0"), "eh")
        self.assertEqual(extract_market_family("btts"), "btts")
        self.assertEqual(extract_market_family("dc"), "dc")
        self.assertEqual(extract_market_family("dnb"), "dnb")
        self.assertEqual(extract_market_family("cross_home"), "cross")
        self.assertEqual(extract_market_family("x:h2h&totals_2.5"), "combo")
        self.assertEqual(extract_market_family("totals_2.5~totals_2.0"), "totals")
        self.assertEqual(extract_market_family("h2h=home~dc=X2"), "cross")
        self.assertEqual(extract_market_family(""), "unknown")
        self.assertEqual(extract_market_family(None), "unknown")

        self.assertEqual(canonical_book_key("FortunaSK"), "fortuna")
        self.assertEqual(canonical_book_key("NikéSK"), "nike")
        self.assertEqual(canonical_book_key("NikeSK"), "nike")
        self.assertEqual(canonical_book_key("Tipos"), "tipos")
        self.assertEqual(canonical_book_key("SYNOTtip"), "synottip")
        self.assertEqual(canonical_book_key("Synottip"), "synottip")
        self.assertEqual(canonical_book_key("Stake"), "stake")
        self.assertEqual(canonical_book_key("TipsportSK"), "tipsport")
        self.assertEqual(canonical_book_key("MonacoBetSK"), "monacobet")


def run() -> None:
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(BookmakerScorecardTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise SystemExit(1)
    print("inspector bookmaker scorecard: OK")


if __name__ == "__main__":
    run()
