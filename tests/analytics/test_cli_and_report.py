"""End-to-end offline tests for ``surebet.analytics.cli`` and ``report``."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
import zlib
from pathlib import Path

from surebet.analytics.cli import main as cli_main
from surebet.analytics.privacy import assert_zero_pii_text
from tools.identity_mix import compare_snapshots, parse_snapshot


def _zblob(obj: dict) -> bytes:
    return zlib.compress(json.dumps(obj, separators=(",", ":")).encode("utf-8"))


def _seed_synthetic_dbs(root: Path) -> tuple[Path, Path, Path]:
    arb_db = root / "arb_history.sqlite3"
    pilot_db = root / "pilot_state.sqlite3"
    seen_path = root / "surebets_seen.jsonl"

    con = sqlite3.connect(arb_db)
    con.execute(
        """CREATE TABLE episodes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            producer TEXT, origin TEXT, group_key TEXT, state TEXT, end_kind TEXT, end_cause TEXT,
            since REAL, last REAL, ended REAL, seen_count INTEGER,
            first_profit REAL, profit REAL, best REAL,
            sport TEXT, books TEXT, identity_verified INTEGER, was_verified INTEGER,
            publication_verified INTEGER, first_summary BLOB, latest_summary BLOB
        )"""
    )
    t0 = 1_797_000_000.0
    rows = [
        ("FortunaSK", "NikeSK", "basketball", "pts_ah_-5.5", 2.1, 32.0, 1, "ended", None),
        ("FortunaSK", "Tipos", "basketball", "pts_totals_160.5", 1.8, 28.0, 1, "ended", None),
        ("NikeSK", "Synottip", "soccer", "h2h_regtime", 2.4, 18.0, 1, "ended", None),
        ("FortunaSK", "TipsportSK", "handball", "totals_55.5", 1.6, 40.0, 0, "ended", None),
        ("MonacoBetSK", "NikeSK", "icehockey", "ah_-0.5", 2.9, 14.0, 1, "ended", None),
        ("FortunaSK", "NikeSK", "basketball", "pts_ah_-3.5", 1.5, 0.0, 0, "rejected", "cohort_conflict"),
        # A missing sport and identity still contribute one strict Inspector episode.
        ("FortunaSK", "NikeSK", None, "h2h", 1.5, 12.0, None, "ended", None),
    ]
    for i, (b1, b2, sport, mkt, roi, dur, iv, ek, ec) in enumerate(rows):
        books = "|" + "|".join(sorted((b1, b2))) + "|"
        since = t0 + i * 86_400.0
        ended = since + dur
        fs = {
            "market": mkt,
            "event": {"start": since + 7200.0},
            "settlement": "unverified",
            "legs": [
                {"bookmaker": b1, "outcome": "home", "price": 2.04, "stake": 5.0},
                {"bookmaker": b2, "outcome": "away", "price": 2.04, "stake": 5.0},
            ],
        }
        ls = {
            "market": mkt,
            "event": {"start": since + 7200.0},
            "legs": [
                {"bookmaker": b1, "outcome": "home", "price": 2.04 if i % 2 else 1.98, "stake": 5.0},
                {"bookmaker": b2, "outcome": "away", "price": 2.04, "stake": 5.0},
            ],
        }
        con.execute(
            "INSERT INTO episodes(producer,origin,group_key,state,end_kind,end_cause,since,last,ended,"
            "seen_count,first_profit,profit,best,sport,books,identity_verified,was_verified,"
            "publication_verified,first_summary,latest_summary) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "inspector", "live", f"gk-{i}", "invalid", ek, ec, since, ended, ended,
                2, roi, roi, roi, sport, books, iv, iv, None, _zblob(fs), _zblob(ls),
            ),
        )
    # Add a Stake row that must be excluded
    fs_stake = {
        "market": "h2h",
        "event": {"start": t0 + 5000.0},
        "legs": [
            {"bookmaker": "FortunaSK", "outcome": "home", "price": 2.0, "stake": 5.0},
            {"bookmaker": "Stake", "outcome": "away", "price": 2.1, "stake": 5.0},
        ],
    }
    con.execute(
        "INSERT INTO episodes(producer,origin,group_key,state,end_kind,end_cause,since,last,ended,"
        "seen_count,first_profit,profit,best,sport,books,identity_verified,was_verified,"
        "publication_verified,first_summary,latest_summary) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "inspector", "live", "gk-stake", "invalid", "ended", None, t0, t0 + 10.0, t0 + 10.0,
            2, 2.0, 2.0, 2.0, "soccer", "|FortunaSK|Stake|", 1, 1, None, _zblob(fs_stake), _zblob(fs_stake),
        ),
    )
    con.commit()
    con.close()

    con2 = sqlite3.connect(pilot_db)
    con2.execute(
        """CREATE TABLE pilot_attempts (
            mode TEXT, status TEXT, started_at REAL, finished_at REAL, bratislava_date TEXT,
            sport TEXT, market TEXT, leg1_bookmaker TEXT, leg2_bookmaker TEXT,
            reason TEXT, anomaly_code TEXT, meta_json TEXT
        )"""
    )
    con2.execute(
        """CREATE TABLE pilot_skips (
            skipped_at REAL, sport TEXT, market TEXT, roi_pct REAL, mode TEXT, reason_code TEXT
        )"""
    )
    wf = {
        "browser_mode": "warm",
        "parallel_prep_wall_ms": 2500.0,
        "detected_to_ready_ms": 12000.0,
        "oldest_odds_to_ready_ms": 9500.0,
        "legs": {
            "FortunaSK": {
                "browser_mode": "warm",
                "total_prep_ms": 2300.0,
                "browser_ready_ms": 25.0,
                "check_login_ms": 180.0,
                "open_match_done_ms": 400.0,
                "select_and_odds_ms": 1000.0,
                "fill_stake_ms": 550.0,
                "outcome": "READY",
            },
            "NikeSK": {
                "browser_mode": "warm",
                "total_prep_ms": 2400.0,
                "browser_ready_ms": 30.0,
                "check_login_ms": 300.0,
                "open_match_done_ms": 280.0,
                "select_and_odds_ms": 800.0,
                "fill_stake_ms": 400.0,
                "outcome": "READY",
            },
        },
    }
    con2.execute(
        "INSERT INTO pilot_attempts VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("DRY_RUN", "DRY_RUN_COMPLETE", t0, t0 + 3.0, "2026-12-20", "basketball", "pts_ah_-5.5",
         "FortunaSK", "NikeSK", "dry_run_stop_before_submit", "none",
         json.dumps({"latency_waterfall": wf})),
    )
    con2.execute(
        "INSERT INTO pilot_attempts VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("DRY_RUN", "ABORTED", t0 + 60.0, t0 + 62.0, "2026-12-20", "basketball", "pts_ah_-5.5",
         "FortunaSK", "NikeSK", "insufficient_balance:0<600", "insufficient_balance",
         json.dumps({"latency_waterfall": wf})),
    )
    con2.execute(
        "INSERT INTO pilot_skips VALUES (?,?,?,?,?,?)",
        (t0 + 120.0, "basketball", "pts_ah_-5.5", 2.1, "DRY_RUN", "dry_run_match_cooldown"),
    )
    con2.commit()
    con2.close()

    seen_path.write_text(
        json.dumps(
            {
                "dur": 25.0,
                "max": 2.0,
                "legs": [{"bookmaker": "FortunaSK"}, {"bookmaker": "NikeSK"}],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return arb_db, pilot_db, seen_path


class TestCliAndReport(unittest.TestCase):
    def test_offline_cli_deterministic_and_zero_pii(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            arb_db, pilot_db, seen_path = _seed_synthetic_dbs(root)
            snap_path = root / "snapshot.json"
            rep1 = root / "report1.md"
            rep2 = root / "report2.md"
            js1 = root / "bundle1.json"
            js2 = root / "bundle2.json"

            rc1 = cli_main(
                [
                    "--arb-history-db", str(arb_db),
                    "--pilot-state-db", str(pilot_db),
                    "--seen-jsonl", str(seen_path),
                    "--save-snapshot", str(snap_path),
                    "--output-report", str(rep1),
                    "--output-json", str(js1),
                    "--seed", "12345",
                    "--mc-paths", "2000",
                ]
            )
            rc2 = cli_main(
                [
                    "--snapshot-json", str(snap_path),
                    "--output-report", str(rep2),
                    "--output-json", str(js2),
                    "--seed", "12345",
                    "--mc-paths", "2000",
                ]
            )
            self.assertEqual(rc1, 0)
            self.assertEqual(rc2, 0)

            md1 = rep1.read_text(encoding="utf-8")
            md2 = rep2.read_text(encoding="utf-8")
            self.assertEqual(md1, md2)
            self.assertEqual(js1.read_text(encoding="utf-8"), js2.read_text(encoding="utf-8"))
            self.assertEqual(assert_zero_pii_text(md1), [])
            self.assertEqual(assert_zero_pii_text(js1.read_text(encoding="utf-8")), [])
            self.assertNotIn("0<600", md1)
            self.assertIn("insufficient_balance", md1)
            self.assertIn("Synottip", md1)
            self.assertIn("LEG2_ONLY", md1)
            self.assertIn("TipsportSK", md1)
            self.assertIn("500 €", md1)
            self.assertIn("1000 €", md1)
            self.assertIn("2000 €", md1)
            bundle = json.loads(js1.read_text(encoding="utf-8"))
            direct = json.loads(snap_path.read_text(encoding="utf-8"))
            self.assertEqual(parse_snapshot(direct)["unknown"], (0, 1))
            mix = compare_snapshots(direct, bundle)
            self.assertEqual(mix["all_group"]["before"]["n_all_2leg"], 7)
            self.assertEqual(mix["all_group"]["before"]["n_identity_verified"], 4)
            self.assertEqual(mix["all_group"]["change_pp"], 0.0)
            self.assertEqual(mix["decomposition"]["within_sport_pp"], 0.0)
            self.assertEqual(mix["decomposition"]["sport_mix_pp"], 0.0)
            self.assertFalse(mix["decomposition"]["sign_reversal"])

            # Confirm Stake is excluded from all SK tables (only mentioned in scope exclusion note)
            self.assertEqual(len(bundle["leg_order_matrix"]), 15)
            for d in bundle["leg_order_matrix"]:
                self.assertNotIn("Stake", d["pair"])
                if "Synottip" in d["pair"]:
                    self.assertNotEqual(d["recommended_leg1"], "Synottip")
                    self.assertTrue(d["hard_constraint_enforced"])
            for alloc in bundle["bankroll_report"]["allocations"]:
                self.assertAlmostEqual(sum(alloc["weights"].values()), 1.0, places=10)
                self.assertNotIn("Stake", alloc["weights"])
