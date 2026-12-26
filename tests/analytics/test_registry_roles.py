"""Registry projections are import-time snapshots. Exercise them in a fresh interpreter."""
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path


class TestRegisteredSessions(unittest.TestCase):
    def test_registered_history_and_approved_pairs(self):
        subprocess.run([sys.executable, __file__, "history"], check=True)

    def test_orders_and_directed_ev(self):
        subprocess.run([sys.executable, __file__, "orders"], check=True)

    def test_default_and_explicit_allocations(self):
        subprocess.run([sys.executable, __file__, "allocations"], check=True)

    def test_legacy_snapshot_retains_history_without_authorizing_new_plans(self):
        subprocess.run([sys.executable, __file__, "legacy"], check=True)


def _seed(root):
    arb = root / "episodes.db"
    pilot = root / "pilot.db"
    with sqlite3.connect(arb) as db:
        db.execute("""CREATE TABLE episodes (producer, origin, state, end_kind, end_cause,
            since, last, ended, seen_count, first_profit, profit, best, sport, books,
            identity_verified, was_verified, publication_verified, first_summary, latest_summary)""")
        for book in ("NikeSK", "NewSK", "Synottip", "Stake"):
            legs = [{"bookmaker": "FortunaSK"}, {"bookmaker": book}]
            db.execute("""INSERT INTO episodes (producer, state, since, last, books, first_summary)
                VALUES ('inspector', 'active', 100, 103, ?, ?)""",
                       ("FortunaSK|" + book, json.dumps({"legs": legs}).encode()))
    with sqlite3.connect(pilot) as db:
        db.execute("""CREATE TABLE pilot_attempts (mode, status, started_at, finished_at, bratislava_date,
            sport, market, leg1_bookmaker, leg2_bookmaker, reason, anomaly_code, meta_json)""")
        db.execute("CREATE TABLE pilot_skips (skipped_at, sport, market, roi_pct, mode, reason_code)")
        for book in ("NikeSK", "NewSK", "Synottip", "Stake"):
            db.execute("""INSERT INTO pilot_attempts (mode, status, started_at, finished_at,
                leg1_bookmaker, leg2_bookmaker) VALUES ('DRY_RUN', 'DRY_RUN_COMPLETE', 100, 103, ?, 'FortunaSK')""",
                       (book,))
    return arb, pilot


def _check_extractors():
    from surebet.analytics import telemetry as tm
    from surebet.analytics.schemas import SK_PAIRS_15, TelemetrySnapshot
    with tempfile.TemporaryDirectory() as work:
        arb, pilot = _seed(Path(work))
        cfg = tm._remote_config(arb_history_db=str(arb), pilot_state_db=str(pilot), seen_jsonl=None,
                                submit_latency_sec=tm.DEFAULT_SUBMIT_LATENCY_SEC,
                                recheck_submit_sec=tm.DEFAULT_RECHECK_SUBMIT_SEC,
                                cancel_latency_sec=tm.DEFAULT_CANCEL_LATENCY_SEC, source_mode="local_sqlite_ro")
        proc = subprocess.run([sys.executable, "-", json.dumps(cfg)], input=tm._REMOTE_EXTRACT_SCRIPT,
                              text=True, capture_output=True, check=True)
        remote = json.loads(proc.stdout)
        snap = tm.extract_from_local_sqlite(arb, pilot)
    remote["extracted_at_utc"] = snap.extracted_at_utc
    assert remote == snap.to_dict()
    assert TelemetrySnapshot.from_dict(remote).to_dict() == remote
    assert snap.bookmaker_windows["NewSK"]["episode_count"] == 1
    assert "Stake" not in snap.bookmaker_latencies
    assert snap.filter_funnel["strict_2leg_sk_episodes"] == 3
    assert snap.failure_breakdown["summary"]["total"] == 3
    assert snap.failure_breakdown["excluded_non_sk_attempts"] == 1
    assert set(snap.failure_breakdown["by_pair"]) == {"FortunaSK__NikeSK"}
    assert isinstance(SK_PAIRS_15, tuple) and len(SK_PAIRS_15) == 14
    assert set(snap.pair_stats) == set(SK_PAIRS_15)
    assert not any("NewSK" in pair for pair in snap.pair_stats)
    assert ("FortunaSK", "Synottip") not in snap.pair_stats
    assert snap.pair_stats["FortunaSK", "NikeSK"].pilot_completed_n == 1
    return snap


def _check_orders(snap):
    from surebet.analytics.ev_simulator import compute_pair_breakeven_table
    from surebet.analytics.leg_order import optimize_pair_leg_order, build_leg_ordering_matrix
    t = unittest.TestCase()
    for pair in (("NewSK", "NikeSK"), ("FortunaSK", "Synottip"), ("NikeSK", "Stake")):
        for direction in (pair, pair[::-1]):
            with t.assertRaises(ValueError):
                optimize_pair_leg_order(*direction, snap, n_paths=100)
            with t.assertRaises(ValueError):
                compute_pair_breakeven_table(snap, ordered_pairs=[direction], n_paths=100)
    with t.assertRaises(ValueError):
        compute_pair_breakeven_table(snap, ordered_pairs=[("FortunaSK", "NikeSK")], n_paths=100)
    for pair in (("FortunaSK", "NikeSK"), ("NikeSK", "FortunaSK")):
        decision = optimize_pair_leg_order(*pair, snap, n_paths=100)
        t.assertEqual((decision.recommended_leg1, decision.recommended_leg2), ("NikeSK", "FortunaSK"))
        t.assertNotIn("lacks online cancel", decision.rationale)
        t.assertEqual(decision.reverse.infeasible_reason, "registry_leg2_only")
    matrix = build_leg_ordering_matrix(snap, n_paths=100)
    rows = compute_pair_breakeven_table(snap, stakes=(10.0,), n_paths=100)
    t.assertEqual(len(matrix), 14)
    t.assertEqual(len(rows), 14)
    for row in rows:
        t.assertNotIn(row["leg1"], ("FortunaSK", "Synottip", "NewSK"))
        t.assertNotEqual(row["leg2"], "NewSK")


def _check_allocations(snap):
    from surebet.analytics import bankroll as br
    t = unittest.TestCase()
    report = br.build_bankroll_report(snap, {})
    for alloc in report.allocations:
        t.assertNotIn("NewSK", alloc.active_bookmakers)
        t.assertEqual(alloc.weights["NewSK"], 0.0)
        t.assertAlmostEqual(sum(alloc.weights.values()), 1)
    for plan in report.parametric_plans:
        t.assertEqual(plan.allocations_eur["NewSK"], 0.0)
    rates = {("NikeSK", "FortunaSK"): 1.0}
    for alloc in (br.optimize_bankroll_littles_law(rates, rates, min_active_weight=0.05),
                  br.optimize_bankroll_ev_weighted(rates, rates, rates, min_active_weight=0.05)):
        t.assertEqual(alloc.weights["NewSK"], 0.0)
    for book in ("NewSK", "Stake"):
        active = ("NikeSK", book)
        with t.assertRaises(ValueError):
            br.build_bankroll_report(snap, {}, phase1_books=active)
        with t.assertRaises(ValueError):
            br.optimize_bankroll_ev_weighted({}, {}, {}, active_books=active)
        with t.assertRaises(ValueError):
            br.optimize_bankroll_littles_law({}, {}, active_books=active)
        with t.assertRaises(ValueError):
            br.round_bankroll_exact_cents(1, {book: 1.0})
        with t.assertRaises(ValueError):
            br.project_simplex_with_floor({book: 1.0}, ("NikeSK",))
        with t.assertRaises(ValueError):
            br.build_parametric_plans(replace(report.allocations[0], active_bookmakers=active), {}, {}, {})
        with t.assertRaises(ValueError):
            br.build_bankroll_report(snap, {active: 1.0})
    with t.assertRaises(ValueError):
        br.optimize_bankroll_littles_law({}, {}, active_books=("FortunaSK", "Synottip"))


def _check_legacy(snap):
    from surebet.analytics.cli import run_pipeline
    from surebet.analytics.schemas import TelemetrySnapshot
    data = snap.to_dict()
    for k in ("bookmaker_windows", "bookmaker_latencies"):
        data[k].pop("NewSK")
    key = "FortunaSK__Synottip"
    data["pair_stats"][key] = dict(data["pair_stats"]["FortunaSK__NikeSK"], pair=["FortunaSK", "Synottip"])
    result = run_pipeline(TelemetrySnapshot.from_dict(data), mc_paths=100)
    assert key in result["bundle"]["snapshot"]["pair_stats"]
    assert len(result["bundle"]["leg_order_matrix"]) == 14
    assert "All 14 SK Pairs" in result["markdown"]
    assert "FortunaSK × Synottip" not in result["markdown"]


if __name__ == "__main__":
    from surebet.ingestion.registry import BookmakerInfo, SessionInfo, infos
    books = infos()
    books["newsk"] = BookmakerInfo("newsk", "NewSK", "New", "", session=SessionInfo(order=99, sk=True))
    f = books["fortuna"]
    books["fortuna"] = replace(f, session=replace(f.session, leg2_only=True))
    snapshot = _check_extractors()
    if sys.argv[1] == "orders":
        _check_orders(snapshot)
    elif sys.argv[1] == "allocations":
        _check_allocations(snapshot)
    elif sys.argv[1] == "legacy":
        _check_legacy(snapshot)
