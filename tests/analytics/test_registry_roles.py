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
        subprocess.run([sys.executable, __file__], check=True)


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


if __name__ == "__main__":
    from surebet.ingestion.registry import BookmakerInfo, SessionInfo, infos
    books = infos()
    books["newsk"] = BookmakerInfo("newsk", "NewSK", "New", "", session=SessionInfo(order=99, sk=True))
    f = books["fortuna"]
    books["fortuna"] = replace(f, session=replace(f.session, leg2_only=True))
    _check_extractors()
