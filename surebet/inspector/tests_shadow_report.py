"""Offline deterministic tests for surebet/inspector/shadow_report.py.

Verifies:
- Strictly read-only loading of pre-generated shadow-sim JSON reports and bounded
  in-memory anonymized replay of `arb_history.sqlite3` snapshots (`chmod 0444`,
  `chmod 0555` parent dir, byte-identical source DB, zero WAL/SHM/journal creation).
- Exact Phase 1 Inspector API contract fields (disclaimer, metadata, sample sizes,
  low-N warnings, 2s/5s/10s/15s latency cutoff zones, storno ordering, daily cap &
  spacing profiles including Conservative 4/day & Balanced 8/day + 45m, and
  pair-level realizable P/L flagging double-no-online-storno Stake × Synottip).
- Strict anonymization (zero leakage of raw event/team/key/path/token strings).
- Graceful handling of missing, corrupt, NaN, and empty report/snapshot inputs.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from surebet.inspector import shadow_report  # noqa: E402
from surebet.inspector.arb_history import ArbHistory  # noqa: E402
from tools.replay import r16_bridge, shadow_sim  # noqa: E402


def _seed_snapshot_db(
    db_path: Path,
    *,
    n_days: int = 6,
    episodes_per_day: int = 6,
    include_canaries: bool = True,
) -> None:
    meta = {
        "profile": {"name": "Prod", "version": 1, "digest": "p1"},
        "config_revision": 3,
        "input": {"seq": 1, "digest": "in1", "at": 1_765_000_000.0},
    }
    pair_specs = [
        ("FortunaSK", "Tipos", "totals_2.5", "soccer", ("over", "under"), (2.06, 2.08)),
        ("FortunaSK", "NikeSK", "btts", "soccer", ("yes", "no"), (2.05, 2.09)),
        ("Stake", "Synottip", "totals_2.5", "soccer", ("over", "under"), (2.07, 2.07)),
        ("FortunaSK", "Synottip", "ah_-0.5", "soccer", ("home", "away"), (2.08, 2.06)),
        ("FortunaSK", "Stake", "h2h", "tabletennis", ("home", "away"), (2.10, 2.05)),
        ("Tipos", "Synottip", "pts_totals_160.5", "basketball", ("over", "under"), (2.06, 2.08)),
    ]
    base_dt = datetime(2026, 12, 10, 9, 0, tzinfo=r16_bridge.BRATISLAVA_TZ)
    t_now = [base_dt.timestamp()]
    hist = ArbHistory(str(db_path), clock=lambda: t_now[0])
    try:
        batch = []
        ep_num = 0
        for d in range(n_days):
            for slot in range(episodes_per_day):
                ep_num += 1
                bk1, bk2, mkt, sport, (out1, out2), (p1, p2) = pair_specs[(ep_num - 1) % len(pair_specs)]
                det_ts = (base_dt + timedelta(days=d, hours=slot * 1.5)).timestamp()
                t_now[0] = det_ts
                inv_sum = 1.0 / p1 + 1.0 / p2
                profit_pct = round(((1.0 / inv_sum) - 1.0) * 100.0, 4)
                is_canary = include_canaries and ep_num == 1
                rec = {
                    "key": "ver:secret-canary-key-xyz" if is_canary else f"ver:ep-{ep_num}",
                    "market": mkt,
                    "label": "Secret Canary Market" if is_canary else mkt,
                    "state": "invalid",
                    "profit": profit_pct,
                    "best_profit": profit_pct,
                    "active_since": det_ts,
                    "first_seen": det_ts,
                    "last_seen": det_ts + 12.0,
                    "invalid_at": det_ts + 12.0,
                    "end_kind": "ended",
                    "end_cause": "price_moved_unprofitable",
                    "reason": "secret_token=bearer_9999" if is_canary else "price_moved_unprofitable",
                    "identity_verified": True,
                    "identity_provisional": False,
                    "live": False,
                    "event": {
                        "id": "raw-secret-ev-4444" if is_canary else f"ev-{ep_num}",
                        "sport": sport,
                        "league": "Secret Canary League" if is_canary else f"League-{d}",
                        "home": "SecretHomeFC" if is_canary else f"Home-{ep_num}",
                        "away": "SecretAwaySC" if is_canary else f"Away-{ep_num}",
                        "start": det_ts + 7200.0,
                        "live": False,
                    },
                    "legs": [
                        {
                            "bookmaker": bk1,
                            "source": "prematch",
                            "outcome": out1,
                            "fixture": "raw-secret-fx-1" if is_canary else f"fx1-{ep_num}",
                            "market_id": "raw-secret-mid-1" if is_canary else f"m1-{ep_num}",
                            "selection_id": "raw-secret-sid-1" if is_canary else f"s1-{ep_num}",
                            "price": p1,
                            "stake": 12.0,
                            "updated": det_ts - 5.0,
                        },
                        {
                            "bookmaker": bk2,
                            "source": "prematch",
                            "outcome": out2,
                            "fixture": "raw-secret-fx-2" if is_canary else f"fx2-{ep_num}",
                            "market_id": "raw-secret-mid-2" if is_canary else f"m2-{ep_num}",
                            "selection_id": "raw-secret-sid-2" if is_canary else f"s2-{ep_num}",
                            "price": p2,
                            "stake": 12.0,
                            "updated": det_ts - 7.0,
                        },
                    ],
                }
                batch.append(("A", "run-1", rec, meta))
        if batch:
            # Also insert shadow B & LIVE rows to prove exclusion
            batch.append(("B", "run-shadow", dict(batch[0][2], key="ver:shadow-b", profit=99.0), meta))
            batch.append(
                (
                    "A",
                    "run-live",
                    dict(
                        batch[0][2],
                        key="ver:live-row",
                        live=True,
                        event=dict(batch[0][2]["event"], id="ev-live", live=True),
                    ),
                    meta,
                )
            )
            hist.write(batch)
    finally:
        hist.close()


class TestShadowReportService(unittest.TestCase):
    def _assert_contract_shape(self, payload: dict, *, expect_available: bool) -> None:
        # Must be cleanly JSON-serializable without NaN/Infinity
        serialized = json.dumps(payload, allow_nan=False)
        self.assertTrue(len(serialized) > 0)

        for key in (
            "available",
            "source_kind",
            "calibrated_simulation_disclaimer",
            "is_simulated",
            "anonymized",
            "metadata",
            "latency_sweep",
            "storno_ordering",
            "cap_spacing_sensitivity",
            "pair_realizable_pl",
        ):
            self.assertIn(key, payload)

        self.assertEqual(payload["available"], expect_available)
        self.assertTrue(payload["is_simulated"])
        self.assertTrue(payload["anonymized"])
        self.assertIn("CALIBRATED OFFLINE SIMULATION", payload["calibrated_simulation_disclaimer"])
        self.assertIn("NOT A LIVE FINANCIAL GUARANTEE", payload["calibrated_simulation_disclaimer"])

        meta = payload["metadata"]
        for mkey in (
            "generated_at",
            "horizon_days",
            "seeds",
            "seed_count",
            "baseline_policy",
            "sample_size",
            "low_sample_warning",
            "low_sample_threshold",
            "breakeven_latency_sec",
        ):
            self.assertIn(mkey, meta)
        self.assertIn("r16", meta["breakeven_latency_sec"])
        self.assertIn("unconstrained", meta["breakeven_latency_sec"])

    def test_load_from_pregenerated_report_file_matches_phase1_contract(self) -> None:
        with tempfile.TemporaryDirectory(prefix="shadow-rep-file-") as tmpdir:
            raw = shadow_sim.run_all_sweeps(days=5, seed=20261215, n_seeds=1, fast=True)
            json_path, _ = shadow_sim.write_results(raw, Path(tmpdir))
            os.chmod(json_path, 0o444)
            try:
                payload = shadow_report.load_shadow_report(json_path, low_sample_threshold=20)
            finally:
                os.chmod(json_path, 0o644)

            self._assert_contract_shape(payload, expect_available=True)
            self.assertEqual(payload["source_kind"], "report_file")
            self.assertGreater(payload["metadata"]["sample_size"], 0)
            self.assertEqual(payload["metadata"]["horizon_days"], 5)
            self.assertEqual(payload["metadata"]["seed_count"], 1)
            self.assertEqual(payload["metadata"]["seeds"], [20261215])
            self.assertEqual(payload["metadata"]["baseline_policy"]["stake_eur"], 25.0)
            self.assertEqual(payload["metadata"]["baseline_policy"]["daily_limit"], 4)

            # Latency sweep contract & cutoff zones (2s, 5s, 10s, 15s)
            lat_by_sec = {row["latency_sec"]: row for row in payload["latency_sweep"]}
            for sec, zone in ((2.0, "target"), (5.0, "target"), (10.0, "soft_warn"), (15.0, "hard_warn")):
                self.assertIn(sec, lat_by_sec)
                row = lat_by_sec[sec]
                self.assertEqual(row["cutoff_zone"], zone)
                for k in (
                    "latency_sec",
                    "cutoff_zone",
                    "n",
                    "filled_per_run",
                    "fill_rate_pct",
                    "nominal_roi_pct",
                    "expected_net_roi_pct",
                    "realized_roi_pct",
                    "roi_capture",
                    "expected_pl_eur",
                    "realized_pl_eur",
                    "unhedged_pct",
                    "max_drawdown_eur",
                    "low_sample_warning",
                ):
                    self.assertIn(k, row)

            # Storno ordering contract
            storno_modes = [r["mode"] for r in payload["storno_ordering"]]
            self.assertEqual(storno_modes, ["storno_first", "baseline_outcome", "worst_order"])
            for row in payload["storno_ordering"]:
                for k in (
                    "mode",
                    "label",
                    "n",
                    "filled_per_run",
                    "expected_net_roi_pct",
                    "expected_pl_eur",
                    "storno_trigger_pct",
                    "storno_ok_pct",
                    "phone_storno_pct",
                    "unhedged_pct",
                    "max_drawdown_eur",
                    "low_sample_warning",
                ):
                    self.assertIn(k, row)

            # Cap & spacing sensitivity contract (Conservative 4/day + Balanced 8/day + 45m)
            profiles = {r["profile"]: r for r in payload["cap_spacing_sensitivity"]}
            self.assertIn("conservative_default", profiles)
            self.assertEqual(profiles["conservative_default"]["daily_limit"], 4)
            self.assertIn("balanced_8_day_45m", profiles)
            self.assertEqual(profiles["balanced_8_day_45m"]["daily_limit"], 8)
            self.assertEqual(profiles["balanced_8_day_45m"]["spacing_min"], 45)
            for row in payload["cap_spacing_sensitivity"]:
                for k in (
                    "profile",
                    "label",
                    "daily_limit",
                    "spacing_min",
                    "n",
                    "filled_per_run",
                    "turnover_eur",
                    "expected_net_roi_pct",
                    "expected_pl_eur",
                    "max_drawdown_eur",
                    "unhedged_pct",
                    "low_sample_warning",
                ):
                    self.assertIn(k, row)

            # Pair realizable P/L contract
            self.assertGreater(len(payload["pair_realizable_pl"]), 0)
            for row in payload["pair_realizable_pl"]:
                for k in (
                    "pair",
                    "bookmakers",
                    "double_no_online_storno",
                    "risk_flag",
                    "n",
                    "detected_per_run",
                    "filled_per_run",
                    "nominal_roi_pct",
                    "expected_net_roi_pct",
                    "expected_pl_eur",
                    "realized_pl_eur",
                    "roi_capture",
                    "unhedged_pct",
                    "low_sample_warning",
                ):
                    self.assertIn(k, row)
                self.assertIn(" × ", row["pair"])

    def test_load_bounded_snapshot_replay_chmod0444_zero_wal_shm_and_anonymized(self) -> None:
        with tempfile.TemporaryDirectory(prefix="shadow-rep-snap-") as tmpdir:
            snap_dir = Path(tmpdir) / "secret_snap_folder_321"
            snap_dir.mkdir()
            db_path = snap_dir / "private_history_654.sqlite3"
            _seed_snapshot_db(db_path, n_days=6, episodes_per_day=6, include_canaries=True)

            self.assertEqual(sorted(os.listdir(snap_dir)), ["private_history_654.sqlite3"])
            raw_before = db_path.read_bytes()
            sha_before = hashlib.sha256(raw_before).hexdigest()

            os.chmod(db_path, 0o444)
            os.chmod(snap_dir, 0o555)
            try:
                # Without allow_snapshot_replay=True, must NOT run replay
                blocked = shadow_report.load_shadow_report(
                    None, snapshot_db_path=db_path, allow_snapshot_replay=False
                )
                self._assert_contract_shape(blocked, expect_available=False)
                self.assertEqual(blocked["source_kind"], "unavailable")

                # With allow_snapshot_replay=True, runs strictly read-only in memory
                payload = shadow_report.load_shadow_report(
                    None,
                    snapshot_db_path=db_path,
                    allow_snapshot_replay=True,
                    low_sample_threshold=20,
                    seed=20261215,
                    n_seeds=2,
                )
                # Verify ZERO WAL/SHM/journal created & byte-identical DB
                self.assertEqual(sorted(os.listdir(snap_dir)), ["private_history_654.sqlite3"])
                raw_after = db_path.read_bytes()
                self.assertEqual(hashlib.sha256(raw_after).hexdigest(), sha_before)
                self.assertEqual(raw_after, raw_before)
            finally:
                os.chmod(snap_dir, 0o755)
                os.chmod(db_path, 0o644)

            self._assert_contract_shape(payload, expect_available=True)
            self.assertEqual(payload["source_kind"], "snapshot_replay")
            self.assertEqual(payload["metadata"]["sample_size"], 36)
            self.assertEqual(payload["metadata"]["excluded"]["shadow_B"], 1)
            self.assertEqual(payload["metadata"]["excluded"]["live"], 1)

            # Verify Stake × Synottip flagged as double_no_online_storno
            pairs = {p["pair"]: p for p in payload["pair_realizable_pl"]}
            self.assertIn("Stake × Synottip", pairs)
            self.assertTrue(pairs["Stake × Synottip"]["double_no_online_storno"])
            self.assertEqual(pairs["Stake × Synottip"]["risk_flag"], "double_no_online_storno")
            self.assertIn("FortunaSK × Tipos", pairs)
            self.assertFalse(pairs["FortunaSK × Tipos"]["double_no_online_storno"])
            self.assertIsNone(pairs["FortunaSK × Tipos"]["risk_flag"])

            # Verify ZERO raw canary/path leakage
            dumped = json.dumps(payload, allow_nan=False)
            for canary in (
                "SecretHomeFC",
                "SecretAwaySC",
                "Secret Canary League",
                "Secret Canary Market",
                "secret-canary-key-xyz",
                "raw-secret-ev-4444",
                "raw-secret-fx-1",
                "raw-secret-mid-1",
                "raw-secret-sid-1",
                "bearer_9999",
                "secret_snap_folder_321",
                "private_history_654",
            ):
                self.assertNotIn(canary, dumped)

    def test_low_sample_warning_honest_n_and_missing_rates_none(self) -> None:
        with tempfile.TemporaryDirectory(prefix="shadow-rep-low-") as tmpdir:
            small_db = Path(tmpdir) / "small.sqlite3"
            _seed_snapshot_db(small_db, n_days=2, episodes_per_day=3, include_canaries=False)
            # Even with n_seeds=3, honest sample_size MUST stay 6 (never 18!)
            payload = shadow_report.load_shadow_report(
                None,
                snapshot_db_path=small_db,
                allow_snapshot_replay=True,
                low_sample_threshold=20,
                seed=77,
                n_seeds=3,
            )
            self._assert_contract_shape(payload, expect_available=True)
            self.assertEqual(payload["metadata"]["sample_size"], 6)
            self.assertTrue(payload["metadata"]["low_sample_warning"])
            for row in payload["latency_sweep"]:
                self.assertTrue(row["low_sample_warning"])

            # Pairs with 0 turnover/leg1 must return None (never misleading 0.0) for undefined rates
            zero_row_report = {
                "disclaimer": shadow_report.CALIBRATED_SIMULATION_DISCLAIMER,
                "meta": {"days": 1, "seeds": [1], "n_seeds": 1, "n": 25},
                "baseline": {"detected_per_run": 25.0, "eligible_per_run": 25.0, "config": {"daily_limit": 4}},
                "sweeps": {
                    "latency_r16": {
                        "breakeven_latency_sec": None,
                        "rows": [
                            {
                                "config": {"reaction_latency_sec": 2.0},
                                "eligible_per_run": 0.0,
                                "leg1_accepted_per_run": 0.0,
                                "filled_per_run": 0.0,
                                "turnover_eur_per_run": 0.0,
                                "fill_rate_pct": 0.0,
                                "nominal_roi_pct": 0.0,
                                "expected_net_roi_pct": 0.0,
                                "realized_roi_pct": 0.0,
                                "roi_capture_ratio": 0.0,
                                "expected_net_pnl_eur": 0.0,
                                "net_pnl_eur": 0.0,
                                "unhedged_exposure_rate_pct": 0.0,
                                "worst_drawdown_max_eur": 0.0,
                            }
                        ],
                    },
                    "latency_unconstrained": {"breakeven_latency_sec": None, "rows": []},
                    "storno_vs_naive_r16": [],
                    "policy_levers": [],
                    "pair_ranking_r16": [],
                },
            }
            norm = shadow_report.normalize_shadow_report(zero_row_report, low_sample_threshold=20)
            self.assertTrue(norm["available"])
            row0 = norm["latency_sweep"][0]
            self.assertEqual(row0["n"], 0)
            self.assertIsNone(row0["fill_rate_pct"])
            self.assertIsNone(row0["expected_net_roi_pct"])
            self.assertIsNone(row0["unhedged_pct"])

    def test_graceful_missing_corrupt_nan_and_empty_snapshot_zero_writes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="shadow-rep-err-") as tmpdir:
            tmp = Path(tmpdir)
            # 1) Missing report path
            r_miss = shadow_report.load_shadow_report(tmp / "does_not_exist.json")
            self._assert_contract_shape(r_miss, expect_available=False)
            self.assertEqual(r_miss["source_kind"], "unavailable")

            # 2) Corrupt JSON report
            bad_json = tmp / "corrupt.json"
            bad_json.write_text("{not valid json", encoding="utf-8")
            r_bad = shadow_report.load_shadow_report(bad_json)
            self._assert_contract_shape(r_bad, expect_available=False)

            # 3) NaN JSON report (fail-closed)
            nan_json = tmp / "nan.json"
            nan_json.write_text('{"baseline": {"detected_per_run": NaN}, "sweeps": {}}', encoding="utf-8")
            r_nan = shadow_report.load_shadow_report(nan_json)
            self._assert_contract_shape(r_nan, expect_available=False)

            # 4) Missing snapshot DB
            r_nosnap = shadow_report.load_shadow_report(
                None, snapshot_db_path=tmp / "missing.sqlite3", allow_snapshot_replay=True
            )
            self._assert_contract_shape(r_nosnap, expect_available=False)

            # 5) Corrupt non-SQLite file as snapshot DB
            bad_db = tmp / "not_sqlite.sqlite3"
            bad_db.write_bytes(b"definitely not a sqlite database")
            r_baddb = shadow_report.load_shadow_report(
                None, snapshot_db_path=bad_db, allow_snapshot_replay=True
            )
            self._assert_contract_shape(r_baddb, expect_available=False)

            # 6) Valid empty ArbHistory DB (0 rows, chmod 0444, zero WAL/SHM)
            empty_dir = tmp / "empty_snap"
            empty_dir.mkdir()
            empty_db = empty_dir / "arb_history.sqlite3"
            h = ArbHistory(str(empty_db), clock=lambda: 1_765_000_000.0)
            h.close()
            os.chmod(empty_db, 0o444)
            try:
                r_empty = shadow_report.load_shadow_report(
                    None, snapshot_db_path=empty_db, allow_snapshot_replay=True
                )
                self._assert_contract_shape(r_empty, expect_available=False)
                self.assertEqual(r_empty["source_kind"], "snapshot_replay")
                self.assertEqual(r_empty["metadata"]["sample_size"], 0)
                self.assertTrue(r_empty["metadata"]["low_sample_warning"])
                self.assertEqual(sorted(os.listdir(empty_dir)), ["arb_history.sqlite3"])
            finally:
                os.chmod(empty_db, 0o644)

            # 7) Auto fallback: missing report file + valid snapshot DB -> snapshot_replay
            valid_db = tmp / "valid.sqlite3"
            _seed_snapshot_db(valid_db, n_days=2, episodes_per_day=3, include_canaries=False)
            r_auto = shadow_report.load_shadow_report(
                tmp / "missing.json",
                snapshot_db_path=valid_db,
                allow_snapshot_replay=True,
                low_sample_threshold=20,
            )
            self._assert_contract_shape(r_auto, expect_available=True)
            self.assertEqual(r_auto["source_kind"], "snapshot_replay")

            # 8) Non-dict passed to normalize_shadow_report
            r_non = shadow_report.normalize_shadow_report("bad")  # type: ignore[arg-type]
            self._assert_contract_shape(r_non, expect_available=False)

    def test_legacy_lab_sim_payload_normalization(self) -> None:
        """Legacy lab-sim summary.json (ASCII 'x' pairs, no sample_summary/disclaimer) normalizes cleanly."""
        legacy = {
            "meta": {
                "days": 30,
                "seeds": [20261215, 20262224],
                "n_seeds": 2,
                "r16_policy_defaults": {"stake": 25.0, "leg_limit": 15.0, "daily_limit": 4, "spacing": 0, "two_only": True},
            },
            "baseline": {"detected_per_run": 1393.2, "eligible_per_run": 80.6, "config": {"daily_limit": 4}},
            "sweeps": {
                "latency_r16": {
                    "breakeven_latency_sec": 19.0,
                    "rows": [
                        {
                            "config": {"reaction_latency_sec": lat},
                            "eligible_per_run": 75.0,
                            "leg1_accepted_per_run": 60.0,
                            "filled_per_run": 40.0,
                            "turnover_eur_per_run": 750.0,
                            "fill_rate_pct": 53.3,
                            "nominal_roi_pct": 2.9,
                            "expected_net_roi_pct": 2.0,
                            "realized_roi_pct": 1.8,
                            "roi_capture_ratio": 0.69,
                            "expected_net_pnl_eur": 15.0,
                            "net_pnl_eur": 13.5,
                            "unhedged_exposure_rate_pct": 5.0,
                            "worst_drawdown_max_eur": 18.0,
                        }
                        for lat in (2.0, 5.0, 10.0, 15.0)
                    ],
                },
                "latency_unconstrained": {"breakeven_latency_sec": 18.74, "rows": []},
                "storno_vs_naive_r16": [
                    {
                        "label": "r16_storno_ordered",
                        "config": {"leg_ordering": "storno"},
                        "eligible_per_run": 80.0,
                        "leg1_accepted_per_run": 65.0,
                        "filled_per_run": 40.6,
                        "turnover_eur_per_run": 755.0,
                        "expected_net_roi_pct": 1.93,
                        "expected_net_pnl_eur": 14.58,
                        "storno_trigger_rate_pct": 35.6,
                        "storno_success_rate_pct": 81.2,
                        "phone_only_storno_rate_pct": 0.9,
                        "unhedged_exposure_rate_pct": 6.67,
                        "worst_drawdown_max_eur": 28.95,
                    }
                ],
                "policy_levers": [
                    {
                        "label": "spacing_45m_d8",
                        "config": {"daily_limit": 8, "spacing_min": 45, "daily_cap_eur": 0.0},
                        "eligible_per_run": 170.0,
                        "leg1_accepted_per_run": 130.0,
                        "filled_per_run": 89.2,
                        "turnover_eur_per_run": 1517.0,
                        "expected_net_roi_pct": 2.16,
                        "expected_net_pnl_eur": 32.78,
                        "unhedged_exposure_rate_pct": 4.91,
                        "worst_drawdown_max_eur": 21.81,
                    }
                ],
                "pair_ranking_r16": [
                    {
                        "pair": "Stake x Synottip",
                        "detected_per_run": 12.8,
                        "eligible_per_run": 3.0,
                        "leg1_accepted_per_run": 2.0,
                        "filled_per_run": 0.2,
                        "turnover_eur_per_run": 5.5,
                        "nominal_roi_pct": 2.01,
                        "expected_net_roi_pct": -2.7,
                        "expected_net_pnl_eur_per_run": -0.15,
                        "net_pnl_eur_per_run": -1.96,
                        "roi_capture_ratio": -1.343,
                        "unhedged_exposure_rate_pct": 50.0,
                    }
                ],
            },
        }
        norm = shadow_report.normalize_shadow_report(legacy, low_sample_threshold=20)
        self._assert_contract_shape(norm, expect_available=True)
        self.assertEqual(norm["metadata"]["sample_size"], 1393)
        self.assertFalse(norm["metadata"]["low_sample_warning"])
        self.assertEqual(norm["metadata"]["breakeven_latency_sec"], {"r16": 19.0, "unconstrained": 18.74})
        self.assertEqual(len(norm["pair_realizable_pl"]), 1)
        p0 = norm["pair_realizable_pl"][0]
        self.assertEqual(p0["pair"], "Stake × Synottip")
        self.assertEqual(p0["bookmakers"], ["Stake", "Synottip"])
        self.assertTrue(p0["double_no_online_storno"])
        self.assertEqual(p0["risk_flag"], "double_no_online_storno")
        self.assertTrue(p0["low_sample_warning"])  # n=13 < 20

    def test_resolve_default_report_path_env_and_default(self) -> None:
        prev = os.environ.get("SUREBET_SHADOW_REPORT_PATH")
        try:
            with tempfile.TemporaryDirectory(prefix="shadow-rep-env-") as tmpdir:
                p = Path(tmpdir) / "custom_summary.json"
                p.write_text("{}", encoding="utf-8")
                os.environ["SUREBET_SHADOW_REPORT_PATH"] = str(p)
                self.assertEqual(shadow_report.resolve_default_report_path(), p)
                os.environ["SUREBET_SHADOW_REPORT_PATH"] = str(Path(tmpdir) / "missing.json")
                self.assertIsNone(shadow_report.resolve_default_report_path())
            os.environ.pop("SUREBET_SHADOW_REPORT_PATH", None)
            default_p = shadow_report.resolve_default_report_path()
            if default_p is not None:
                loaded = shadow_report.load_shadow_report(default_p)
                self._assert_contract_shape(loaded, expect_available=True)
                lats = {row["latency_sec"] for row in loaded["latency_sweep"]}
                for req in (2.0, 5.0, 10.0, 15.0):
                    self.assertIn(req, lats)
        finally:
            if prev is None:
                os.environ.pop("SUREBET_SHADOW_REPORT_PATH", None)
            else:
                os.environ["SUREBET_SHADOW_REPORT_PATH"] = prev


if __name__ == "__main__":
    unittest.main(verbosity=2)
