"""Verification test suite for the R16 Shadow-Execution Replay Simulator.

Verifies:
1. Strict determinism (identical seed -> byte-identical JSON & Markdown outputs).
2. Exact lossless parity of SQLite daily compaction and Step-A precomputation.
3. Direct integration with real R16 modules (execution_policy, owner_stake,
   assisted.js storno rules, execution.js whole-euro math, arbitrage.alternative,
   settlement_tiers, PrematchFreshnessPolicy, allocation.allocate,
   bettracker_policy.policy_check, arb_analytics.analytics).
4. Policy enforcement invariants (daily_limit, active hours Europe/Bratislava,
   two_only, spacing, same_direction_opposite, Tipos 4.13 EUR -> 4 EUR cap).
5. Monotonicity & economic sanity invariants (latency decay & break-even,
   storno ordering vs naive on Synottip/Stake pairs, rejection-rate sensitivity,
   and explicit offline simulation disclaimer honesty).
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from surebet.inspector.arb_history import ArbHistory  # noqa: E402
from tools.replay import market_stream, r16_bridge, shadow_sim, snapshot_replay  # noqa: E402


class TestR16BridgeIntegration(unittest.TestCase):
    def test_assisted_js_storno_rules_and_ordering(self) -> None:
        rules = r16_bridge.load_assisted_storno_rules()
        expected_books = {
            "FortunaSK",
            "NikeSK",
            "Tipos",
            "TipsportSK",
            "MonacoBetSK",
            "Synottip",
            "Stake",
        }
        self.assertEqual(set(rules.keys()), expected_books)
        self.assertEqual(rules["FortunaSK"]["rank"], 1)
        self.assertEqual(rules["FortunaSK"]["online"], "verified")
        self.assertEqual(rules["NikeSK"]["rank"], 2)
        self.assertEqual(rules["Tipos"]["rank"], 3)
        self.assertEqual(rules["Synottip"]["rank"], 5)
        self.assertEqual(rules["Synottip"]["online"], "unavailable")
        self.assertEqual(rules["Stake"]["rank"], 6)
        self.assertEqual(rules["Stake"]["online"], "unavailable")

        ordered = r16_bridge.order_legs_storno(
            [
                {"bookmaker": "Stake", "outcome": "away"},
                {"bookmaker": "Synottip", "outcome": "draw"},
                {"bookmaker": "Tipos", "outcome": "home"},
                {"bookmaker": "FortunaSK", "outcome": "over"},
            ]
        )
        self.assertEqual(
            [l["bookmaker"] for l in ordered],
            ["FortunaSK", "Tipos", "Synottip", "Stake"],
        )
        self.assertTrue(ordered[0]["storno_online"])
        self.assertTrue(ordered[2]["storno_phone_only"])
        self.assertTrue(ordered[3]["storno_unavailable"])

    def test_real_execution_policy_and_owner_stake_roundtrip(self) -> None:
        pol = r16_bridge.build_validated_policy()
        self.assertEqual(pol["stake"], 25.0)
        self.assertEqual(pol["leg_limit"], 15.0)
        self.assertEqual(pol["daily_limit"], 4)
        self.assertEqual(pol["start"], "08:00")
        self.assertEqual(pol["end"], "22:00")
        self.assertEqual(pol["spacing"], 0)
        self.assertTrue(pol["two_only"])

        with r16_bridge.owner_policy_file_env(pol) as loaded:
            self.assertEqual(loaded, pol)

        # Real execution_policy.validate rejects invalid inputs
        with self.assertRaises(ValueError):
            r16_bridge.build_validated_policy(start="08:00", end="08:00")
        with self.assertRaises(ValueError):
            r16_bridge.build_validated_policy(daily_limit=0)
        with self.assertRaises(ValueError):
            r16_bridge.build_validated_policy(spacing=-5)

    def test_whole_euro_counterpart_and_tipos_413_cap(self) -> None:
        pol = r16_bridge.build_validated_policy(stake=25.0, leg_limit=15.0)
        cap413 = r16_bridge.caps_whole(pol, leg2_book_cap_cents=413)
        self.assertEqual(cap413["leg_cap_euros"], 4)  # 4.13 EUR -> 4 whole EUR
        # Exact mirror of execution.node-test.mjs bestCounterpart(413, 2.0, 1.9, cap)
        cap_default = r16_bridge.caps_whole(pol)
        s2_eur, worst_c = r16_bridge.best_counterpart_whole(413, 2.0, 1.9, cap_default)
        self.assertEqual(s2_eur, 4)
        self.assertEqual(worst_c, -53)

        # R17 exact rational parity (3 cliff vectors from execution.node-test.mjs — zero +1e-6 epsilon)
        self.assertEqual(min(r16_bridge.scenario_nets_cents(100, 2.009999995, 100, 2.009999995)), 0)
        self.assertEqual(min(r16_bridge.scenario_nets_cents(100, 1.999999995, 100, 2.0)), -1)
        self.assertEqual(r16_bridge.best_counterpart_whole(100, 3.01, 2.009999995, cap_default), (2, 1))
        # Floor (not round) on caps_whole and unlimited caps (leg_limit=0, stake=0, daily_cap=0) without OverflowError
        self.assertEqual(r16_bridge.caps_whole({"leg_limit": 4.999, "stake": 25})["leg_cap_euros"], 4)
        self.assertEqual(r16_bridge.caps_whole({"leg_limit": 1e-7, "stake": 25})["leg_cap_euros"], 0)
        cap_unlim = r16_bridge.caps_whole({"leg_limit": 0, "stake": 0, "daily_cap": 0})
        self.assertEqual(cap_unlim["leg_cap_euros"], float("inf"))
        self.assertEqual(r16_bridge.best_counterpart_whole(1000, 2.0, 2.0, cap_unlim), (10, 0))

        # Real allocation.allocate enforces 4.13 EUR -> 4 EUR whole-euro cap
        led = r16_bridge.SimBetTrackerLedger()
        try:
            now_us = int(datetime(2026, 12, 15, 12, 0, tzinfo=r16_bridge.BRATISLAVA_TZ).timestamp() * 1_000_000)
            row = {
                "event_id": "ev-cap",
                "canonical_market": "totals_2.5",
                "sport": "soccer",
                "home": "A",
                "away": "B",
                "start": int(now_us // 1_000_000) + 7200,
                "settlement": "verified",
                "klass": "confirmed",
                "event": {"sport": "soccer"},
                "legs": [
                    {
                        "bookmaker": "FortunaSK",
                        "outcome": "over",
                        "price": 2.08,
                        "market": "totals_2.5",
                        "source": "prematch",
                        "fixture": "fx1",
                        "market_id": "m1",
                        "selection_id": "s1",
                        "semantics": {"family": "totals", "way": 2},
                    },
                    {
                        "bookmaker": "Tipos",
                        "outcome": "under",
                        "price": 2.08,
                        "market": "totals_2.5",
                        "source": "prematch",
                        "fixture": "fx2",
                        "market_id": "m2",
                        "selection_id": "s2",
                        "semantics": {"family": "totals", "way": 2},
                    },
                ],
            }
            gate = led.allocate_and_check_policy(
                row, now_us, pol, {"FortunaSK": 5000, "Tipos": 413}, order=[0, 1]
            )
            self.assertTrue(gate["allowed"], gate)
            stakes = gate["variant"]["stakes_minor"]
            self.assertEqual(stakes[1], 400)  # Tipos capped at 4.00 EUR whole euros!
            self.assertEqual(stakes[0] % 100, 0)
            self.assertEqual(stakes[1] % 100, 0)
        finally:
            led.close()

    def test_real_bettracker_policy_blocks_hours_limit_spacing_two_only_and_same_direction(self) -> None:
        led = r16_bridge.SimBetTrackerLedger()
        try:
            pol = r16_bridge.build_validated_policy(
                stake=25.0, leg_limit=15.0, daily_limit=4, start="08:00", end="22:00", spacing=45, two_only=True
            )
            t_night = int(datetime(2026, 12, 15, 3, 0, tzinfo=r16_bridge.BRATISLAVA_TZ).timestamp() * 1_000_000)
            t_noon = int(datetime(2026, 12, 15, 12, 0, tzinfo=r16_bridge.BRATISLAVA_TZ).timestamp() * 1_000_000)
            t_noon_10m = t_noon + 10 * 60 * 1_000_000
            t_noon_50m = t_noon + 50 * 60 * 1_000_000

            def _mk_row(ev_id: str, bk0: str, out0: str, bk1: str, out1: str, third: bool = False) -> dict:
                legs = [
                    {
                        "bookmaker": bk0, "outcome": out0, "price": 2.10, "market": "h2h",
                        "source": "prematch", "fixture": f"fx-{ev_id}-0", "market_id": "m0", "selection_id": "s0",
                        "semantics": {"family": "winner", "way": 3 if third else 2},
                    },
                    {
                        "bookmaker": bk1, "outcome": out1, "price": 2.10, "market": "h2h",
                        "source": "prematch", "fixture": f"fx-{ev_id}-1", "market_id": "m1", "selection_id": "s1",
                        "semantics": {"family": "winner", "way": 3 if third else 2},
                    },
                ]
                if third:
                    legs.append(
                        {
                            "bookmaker": "NikeSK", "outcome": "draw", "price": 3.50, "market": "h2h",
                            "source": "prematch", "fixture": f"fx-{ev_id}-2", "market_id": "m2", "selection_id": "s2",
                            "semantics": {"family": "winner", "way": 3},
                        }
                    )
                return {
                    "event_id": ev_id, "canonical_market": "h2h", "sport": "tabletennis" if not third else "soccer",
                    "home": "H", "away": "A", "start": int(t_noon // 1_000_000) + 14400,
                    "settlement": "verified", "klass": "confirmed",
                    "event": {"sport": "tabletennis" if not third else "soccer"},
                    "legs": legs,
                }

            caps = {"FortunaSK": 5000, "Tipos": 2000, "NikeSK": 4000}

            # 1) Active hours block at 03:00 Bratislava
            r1 = _mk_row("ev1", "FortunaSK", "home", "Tipos", "away")
            g_night = led.allocate_and_check_policy(r1, t_night, pol, caps, order=[0, 1])
            self.assertFalse(g_night["allowed"])
            self.assertIn("policy_hours", {b["field"] for b in g_night["blocks"]})

            # 2) two_only block on 3-leg row
            r3 = _mk_row("ev3", "FortunaSK", "home", "Tipos", "away", third=True)
            g_3leg = led.allocate_and_check_policy(r3, t_noon, pol, caps, order=[0, 1, 2])
            self.assertFalse(g_3leg["allowed"])
            self.assertIn("policy_two_only", {b["field"] for b in g_3leg["blocks"]})

            # 3) Allowed at noon -> record 2 accepted legs on ev1 (FortunaSK home, Tipos away)
            g_ok = led.allocate_and_check_policy(r1, t_noon, pol, caps, order=[0, 1])
            self.assertTrue(g_ok["allowed"], g_ok)
            led.open_operation("op1", r1, t_noon)
            led.record_ticket_accepted("op1", "op1-t0", 0, r1["legs"][0], 1200, 2.10, t_noon)
            led.record_ticket_accepted("op1", "op1-t1", 1, r1["legs"][1], 1200, 2.10, t_noon + 1000)

            # 4) Spacing block 10 min later (requires 45 min)
            r_other = _mk_row("ev2", "FortunaSK", "home", "NikeSK", "away")
            g_sp = led.allocate_and_check_policy(r_other, t_noon_10m, pol, caps, order=[0, 1])
            self.assertFalse(g_sp["allowed"])
            self.assertIn("policy_spacing", {b["field"] for b in g_sp["blocks"]})

            # 5) Same-direction opposite block 50 min later on SAME match ev1 (FortunaSK away vs open home!)
            r_opp = _mk_row("ev1", "FortunaSK", "away", "NikeSK", "home")
            g_opp = led.allocate_and_check_policy(r_opp, t_noon_50m, pol, caps, order=[0, 1])
            self.assertFalse(g_opp["allowed"])
            self.assertIn("same_direction_opposite", {b["field"] for b in g_opp["blocks"]})

            # 6) Second 2-leg op on ev2 passes -> hits daily_limit=4 -> third op blocked by policy_daily_limit
            g_ok2 = led.allocate_and_check_policy(r_other, t_noon_50m, pol, caps, order=[0, 1])
            self.assertTrue(g_ok2["allowed"], g_ok2)
            led.open_operation("op2", r_other, t_noon_50m)
            led.record_ticket_accepted("op2", "op2-t0", 0, r_other["legs"][0], 1200, 2.10, t_noon_50m)
            led.record_ticket_accepted("op2", "op2-t1", 1, r_other["legs"][1], 1200, 2.10, t_noon_50m + 1000)

            r_third = _mk_row("ev4", "FortunaSK", "home", "NikeSK", "away")
            g_lim = led.allocate_and_check_policy(
                r_third, t_noon_50m + 50 * 60 * 1_000_000, pol, caps, order=[0, 1]
            )
            self.assertFalse(g_lim["allowed"])
            self.assertIn("policy_daily_limit", {b["field"] for b in g_lim["blocks"]})
        finally:
            led.close()

    def test_freshness_300_30_15_and_high_roi_20_rules(self) -> None:
        fp = r16_bridge.make_freshness_policy()
        self.assertEqual(fp.candidate_ttl_sec, 300.0)
        self.assertEqual(fp.publish_fresh_without_reval_sec, 15.0)
        self.assertEqual(fp.publish_max_age_sec, 30.0)
        self.assertEqual(fp.high_profit_publish_max_age_sec, 15.0)
        self.assertEqual(fp.high_profit_threshold_pct, 10.0)
        self.assertEqual(fp.high_roi_review_threshold_pct, 20.0)

        # Fresh-enough shortcut at <=15s for normal ROI; network reval required >15s
        self.assertFalse(fp.requires_fresh_confirmation(12.0, profit_pct=2.5))
        self.assertTrue(fp.requires_fresh_confirmation(16.0, profit_pct=2.5))
        # Publish max age: 30s normally, stricter 15s for ROI >= 10%
        self.assertTrue(fp.check_publish_freshness(25.0, trusted_confirmation=True, profit_pct=3.0)[0])
        self.assertFalse(fp.check_publish_freshness(31.0, trusted_confirmation=True, profit_pct=3.0)[0])
        self.assertFalse(fp.check_publish_freshness(20.0, trusted_confirmation=True, profit_pct=12.0)[0])
        self.assertTrue(fp.check_publish_freshness(14.0, trusted_confirmation=True, profit_pct=12.0)[0])
        # ROI >= 20% triggers high-ROI review and forced fresh confirmation even at 5s age
        self.assertTrue(fp.requires_high_roi_review(21.0))
        self.assertTrue(fp.requires_fresh_confirmation(5.0, force_fresh=True, profit_pct=21.0))

    def test_duplicate_bookmaker_alternative_and_settlement_tiers(self) -> None:
        now = 1_800_000_000.0
        t0 = datetime.fromtimestamp(now + 7200, tz=timezone.utc)
        ev = r16_bridge.Event("e-dup", "soccer", "L", "Home", "Away", t0)
        # Duplicate FortunaSK on home & draw, Tipos on away, NikeSK alternative on draw
        ev.add_quote("h2h", "home", r16_bridge.Quote("FortunaSK", 3.30, updated=now, ref="f1", trace="prematch|m1|s1"))
        ev.add_quote("h2h", "draw", r16_bridge.Quote("FortunaSK", 3.60, updated=now, ref="f1", trace="prematch|m1|s2"))
        ev.add_quote("h2h", "draw", r16_bridge.Quote("NikeSK", 3.40, updated=now, ref="f2", trace="prematch|m2|s2"))
        ev.add_quote("h2h", "away", r16_bridge.Quote("Tipos", 3.40, updated=now, ref="f3", trace="prematch|m3|s3"))
        ops = r16_bridge.classify_opportunities([ev], total_stake=25.0, min_profit=0.5, round_to=1.0, now=now)
        top = (ops.confirmed + ops.provisional)[0]
        self.assertLess(len({l.bookmaker for l in top.legs}), 3)
        alt = r16_bridge.alternative(top, total_stake=25.0, round_to=1.0, min_profit=0.5, now=now)
        self.assertIsNotNone(alt)
        self.assertEqual(len({l.bookmaker for l in alt.legs}), 3)
        self.assertGreater(alt.profit_pct, 0.0)


class TestShadowSimulatorDeterminismAndInvariants(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.profiles = market_stream.build_bookmaker_profiles()
        cls.eps_14d = market_stream.generate_market_stream(days=14, seed=20261215, profiles=cls.profiles)
        cls.streams_20d = [
            (s, market_stream.generate_market_stream(days=20, seed=s, profiles=cls.profiles))
            for s in (20261215, 20262224, 20263233)
        ]
        cls.step_a_cache: dict = {}

    def test_cli_flags_and_required_output_schema(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            rc = shadow_sim.main(
                ["--days", "5", "--seed", "20261215", "--seeds", "1", "--fast", "--sweep", "--out-dir", tmpdir]
            )
            self.assertEqual(rc, 0)
            json_path = Path(tmpdir) / "summary.json"
            md_path = Path(tmpdir) / "sensitivity_tables.md"
            self.assertTrue(json_path.is_file())
            self.assertTrue(md_path.is_file())
            data = json.loads(json_path.read_text(encoding="utf-8"))
            for key in ("disclaimer", "meta", "calibration_assumptions", "baseline", "sweeps"):
                self.assertIn(key, data)
            for sw_key in (
                "latency_r16",
                "latency_unconstrained",
                "storno_vs_naive_r16",
                "storno_vs_naive_unconstrained",
                "rejection_x_cap_matrix",
                "policy_levers",
                "pair_ranking_r16",
                "pair_ranking_unconstrained",
            ):
                self.assertIn(sw_key, data["sweeps"])
            base = data["baseline"]
            for mkey in (
                "fill_rate_pct",
                "nominal_roi_pct",
                "realized_roi_pct",
                "expected_net_roi_pct",
                "roi_capture_ratio",
                "net_pnl_eur",
                "worst_drawdown_max_eur",
                "storno_trigger_rate_pct",
                "storno_success_rate_pct",
                "phone_only_storno_rate_pct",
                "unhedged_exposure_rate_pct",
                "policy_blocked_counts",
            ):
                self.assertIn(mkey, base)

    def test_byte_identical_determinism_and_disclaimer(self) -> None:
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2:
            r1 = shadow_sim.run_all_sweeps(days=5, seed=999111, n_seeds=1, fast=True)
            r2 = shadow_sim.run_all_sweeps(days=5, seed=999111, n_seeds=1, fast=True)
            j1, m1 = shadow_sim.write_results(r1, Path(d1))
            j2, m2 = shadow_sim.write_results(r2, Path(d2))
            self.assertEqual(j1.read_bytes(), j2.read_bytes())
            self.assertEqual(m1.read_bytes(), m2.read_bytes())
            # Explicit offline-simulation disclaimer present in both JSON and Markdown
            data = json.loads(j1.read_text(encoding="utf-8"))
            self.assertIn("CALIBRATED OFFLINE SIMULATION", data["disclaimer"])
            self.assertIn("NOT A LIVE FINANCIAL GUARANTEE", data["disclaimer"])
            self.assertIn("SIMULATION DISCLAIMER", m1.read_text(encoding="utf-8"))

        # Different seed produces distinct stream/metrics
        r3 = shadow_sim.run_all_sweeps(days=5, seed=111999, n_seeds=1, fast=True)
        self.assertNotEqual(r1["baseline"]["detected_per_run"], r3["baseline"]["detected_per_run"])

    def test_compaction_and_step_a_cache_exact_parity(self) -> None:
        cfg = shadow_sim.SimConfig(label="parity", daily_limit=8, spacing_min=30)
        uncompacted = shadow_sim.simulate_single_run(
            self.eps_14d, cfg, exec_seed=4242, profiles=self.profiles, compact_closed_days=False
        )
        compacted = shadow_sim.simulate_single_run(
            self.eps_14d, cfg, exec_seed=4242, profiles=self.profiles, compact_closed_days=True
        )
        self.assertEqual(uncompacted, compacted)

        fp = r16_bridge.make_freshness_policy()
        pre_a = [
            shadow_sim._detect_step_a(ep, cfg.stake_eur, cfg.min_profit_pct, fp)
            for ep in self.eps_14d
        ]
        cached_a = shadow_sim.simulate_single_run(
            self.eps_14d, cfg, exec_seed=4242, profiles=self.profiles, precomputed_step_a=pre_a
        )
        self.assertEqual(compacted, cached_a)

    def test_stream_calibration_via_real_arb_analytics(self) -> None:
        eps_30 = market_stream.generate_market_stream(days=30, seed=20261215, profiles=self.profiles)
        rows = shadow_sim._build_analytics_input(eps_30)
        agg = r16_bridge.compute_arb_analytics_for_episodes(rows)
        self.assertTrue(agg["available"])
        self.assertGreater(agg["episodes_total"], 1000)
        # Mean nominal ROI calibrated around ~2.25%
        self.assertGreaterEqual(agg["roi"]["avg_pct"], 1.90)
        self.assertLessEqual(agg["roi"]["avg_pct"], 2.65)
        # Pair shares led by FortunaSK x Tipos
        self.assertEqual(agg["pairs_most"]["pair"], "FortunaSK × Tipos")

    def test_latency_monotonicity_and_breakeven(self) -> None:
        lats = [2.0, 5.0, 10.0, 20.0, 25.0]
        rows = [
            shadow_sim.run_ensemble(
                self.streams_20d,
                shadow_sim.SimConfig(label=f"l_{l}", reaction_latency_sec=l, daily_limit=100),
                profiles=self.profiles,
                step_a_cache=self.step_a_cache,
            )
            for l in lats
        ]
        # Fill rate strictly decreases with latency
        for a, b in zip(rows, rows[1:]):
            self.assertGreater(a["fill_rate_pct"], b["fill_rate_pct"])
            self.assertGreater(a["expected_net_roi_pct"], b["expected_net_roi_pct"])
            self.assertLess(a["storno_trigger_rate_pct"], b["storno_trigger_rate_pct"])
        # Starts clearly positive at 2s and turns negative by 25s -> finite break-even latency
        self.assertGreater(rows[0]["expected_net_roi_pct"], 1.0)
        self.assertLess(rows[-1]["expected_net_roi_pct"], 0.0)
        be = shadow_sim._find_breakeven_latency(rows, "expected_net_roi_pct")
        self.assertIsNotNone(be)
        self.assertGreater(be, 5.0)
        self.assertLess(be, 25.0)

    def test_storno_ordering_protects_synottip_and_stake_pairs(self) -> None:
        storno = shadow_sim.run_ensemble(
            self.streams_20d,
            shadow_sim.SimConfig(label="st", leg_ordering="storno", daily_limit=100),
            profiles=self.profiles,
            step_a_cache=self.step_a_cache,
        )
        naive_out = shadow_sim.run_ensemble(
            self.streams_20d,
            shadow_sim.SimConfig(label="no", leg_ordering="naive_outcome", daily_limit=100),
            profiles=self.profiles,
            step_a_cache=self.step_a_cache,
        )
        naive_worst = shadow_sim.run_ensemble(
            self.streams_20d,
            shadow_sim.SimConfig(label="nw", leg_ordering="naive_worst_first", daily_limit=100),
            profiles=self.profiles,
            step_a_cache=self.step_a_cache,
        )
        # Overall: storno ordering dramatically lowers phone-only and no-storno incidents and unhedged rate
        self.assertLess(storno["phone_storno_incidents_per_run"], naive_out["phone_storno_incidents_per_run"])
        self.assertLess(storno["no_storno_incidents_per_run"], naive_out["no_storno_incidents_per_run"])
        self.assertLess(storno["unhedged_exposure_rate_pct"], naive_worst["unhedged_exposure_rate_pct"])
        self.assertGreater(storno["storno_success_rate_pct"], naive_worst["storno_success_rate_pct"])

        # Specifically on Synottip x {FortunaSK,NikeSK,Tipos}: 0 phone storno incidents under storno ordering!
        syn_st = storno["by_pair_group"]["Synottip x {FortunaSK,NikeSK,Tipos}"]
        syn_no = naive_out["by_pair_group"]["Synottip x {FortunaSK,NikeSK,Tipos}"]
        syn_nw = naive_worst["by_pair_group"]["Synottip x {FortunaSK,NikeSK,Tipos}"]
        self.assertEqual(syn_st["phone_storno_incidents_per_run"], 0.0)
        self.assertGreater(syn_no["phone_storno_incidents_per_run"], 0.0)
        self.assertGreater(syn_nw["phone_storno_incidents_per_run"], syn_no["phone_storno_incidents_per_run"])
        self.assertLess(syn_st["unhedged_exposure_rate_pct"], syn_nw["unhedged_exposure_rate_pct"])
        self.assertGreater(syn_st["expected_net_roi_pct"], syn_nw["expected_net_roi_pct"])

        # Specifically on Stake x {FortunaSK,NikeSK,Tipos}: 0 Stake no-storno incidents under storno ordering!
        stk_st = storno["by_pair_group"]["Stake x {FortunaSK,NikeSK,Tipos}"]
        stk_nw = naive_worst["by_pair_group"]["Stake x {FortunaSK,NikeSK,Tipos}"]
        self.assertEqual(stk_st["no_storno_incidents_per_run"], 0.0)
        self.assertGreater(stk_nw["no_storno_incidents_per_run"], 0.0)
        self.assertEqual(stk_nw["storno_success_rate_pct"], 0.0)
        self.assertLess(stk_st["unhedged_exposure_rate_pct"], stk_nw["unhedged_exposure_rate_pct"])

    def test_rejection_rate_and_policy_levers_invariants(self) -> None:
        r_low = shadow_sim.run_ensemble(
            self.streams_20d,
            shadow_sim.SimConfig(label="r5", leg2_reject_rate=0.05, daily_limit=100),
            profiles=self.profiles,
            step_a_cache=self.step_a_cache,
        )
        r_high = shadow_sim.run_ensemble(
            self.streams_20d,
            shadow_sim.SimConfig(label="r35", leg2_reject_rate=0.35, daily_limit=100),
            profiles=self.profiles,
            step_a_cache=self.step_a_cache,
        )
        self.assertGreater(r_low["fill_rate_pct"], r_high["fill_rate_pct"])
        self.assertLess(r_low["storno_trigger_rate_pct"], r_high["storno_trigger_rate_pct"])
        self.assertGreater(r_low["expected_net_pnl_eur"], r_high["expected_net_pnl_eur"])

        # Daily limit 4 vs 8, two_only True vs False, hours 08-22 vs 24h, spacing 0 vs 45m
        d4 = shadow_sim.simulate_single_run(
            self.eps_14d, shadow_sim.SimConfig(daily_limit=4), exec_seed=101, profiles=self.profiles
        )
        d8 = shadow_sim.simulate_single_run(
            self.eps_14d, shadow_sim.SimConfig(daily_limit=8), exec_seed=101, profiles=self.profiles
        )
        self.assertGreater(d8["filled"], d4["filled"])
        # Max 2 two-leg arbs/day * 14 days = 28 filled arbs under daily_limit=4!
        self.assertLessEqual(d4["filled"], 28)
        self.assertGreater(d4["policy_blocked_counts"].get("policy_daily_limit", 0), 0)
        self.assertGreater(d4["policy_blocked_counts"].get("policy_hours", 0), 0)
        self.assertGreater(d4["policy_blocked_counts"].get("policy_two_only", 0), 0)

        both_legs = shadow_sim.simulate_single_run(
            self.eps_14d, shadow_sim.SimConfig(two_only=False, daily_limit=8), exec_seed=101, profiles=self.profiles
        )
        self.assertEqual(both_legs["policy_blocked_counts"].get("policy_two_only", 0), 0)

        h24 = shadow_sim.simulate_single_run(
            self.eps_14d,
            shadow_sim.SimConfig(start_hm="00:00", end_hm="23:59", daily_limit=8),
            exec_seed=101,
            profiles=self.profiles,
        )
        self.assertLess(
            h24["policy_blocked_counts"].get("policy_hours", 0),
            d8["policy_blocked_counts"].get("policy_hours", 0),
        )

        sp45 = shadow_sim.simulate_single_run(
            self.eps_14d, shadow_sim.SimConfig(spacing_min=45, daily_limit=8), exec_seed=101, profiles=self.profiles
        )
        self.assertGreater(sp45["policy_blocked_counts"].get("policy_spacing", 0), 0)


def _create_synthetic_arb_history_snapshot(
    db_path: Path,
    *,
    n_days: int = 6,
    include_canaries: bool = False,
    include_exclusions: bool = True,
    episodes_per_day: int = 6,
) -> None:
    """Create a realistic closed ArbHistory SQLite snapshot using real production ArbHistory."""
    meta = {
        "profile": {"name": "Prod", "version": 1, "digest": "p1"},
        "config_revision": 3,
        "input": {"seq": 1, "digest": "in1", "at": 1_765_000_000.0},
    }
    pair_specs = [
        ("FortunaSK", "Tipos", "totals_2.5", "soccer", ("over", "under"), (2.06, 2.08)),
        ("FortunaSK", "NikeSK", "btts", "soccer", ("yes", "no"), (2.05, 2.09)),
        ("FortunaSK", "Synottip", "ah_-0.5", "soccer", ("home", "away"), (2.08, 2.06)),
        ("Stake", "Synottip", "totals_2.5", "soccer", ("over", "under"), (2.07, 2.07)),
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
                det_ts = (base_dt + timedelta(days=d, hours=slot * 1.75)).timestamp()
                t_now[0] = det_ts
                kickoff_ts = det_ts + 7200.0
                if include_canaries and ep_num == 1:
                    ev_id = "raw-secret-event-998877"
                    home = "FC SecretBratislava99"
                    away = "SK PrivateKosice88"
                    league = "Confidential Superliga 2026"
                    rec_key = "ver:raw-secret-key-abc123"
                    run_id = "prod-secret-run-42"
                    fx1, fx2 = "raw-fixture-token-xyz-1", "raw-fixture-token-xyz-2"
                    mid1, mid2 = "raw-market-id-secret-1", "raw-market-id-secret-2"
                    sid1, sid2 = "raw-selection-id-secret-1", "raw-selection-id-secret-2"
                    mname, sname = "Secret Market Label", "Secret Selection Label"
                    reason = "token=sk_live_secret_12345"
                else:
                    ev_id = f"ev-hist-{d}-{slot}"
                    home = f"HomeClub_{ep_num}"
                    away = f"AwayClub_{ep_num}"
                    league = f"RealLeague_{d}"
                    rec_key = f"ver:snap-{ep_num}"
                    run_id = f"run-{d}"
                    fx1, fx2 = f"fx-{bk1}-{ep_num}", f"fx-{bk2}-{ep_num}"
                    mid1, mid2 = f"m-{bk1}-{ep_num}", f"m-{bk2}-{ep_num}"
                    sid1, sid2 = f"s-{out1}-{ep_num}", f"s-{out2}-{ep_num}"
                    mname, sname = f"Native {mkt}", f"Native {out1}"
                    reason = "price_moved_unprofitable"

                inv_sum = 1.0 / p1 + 1.0 / p2
                profit_pct = round(((1.0 / inv_sum) - 1.0) * 100.0, 4)
                rec = {
                    "key": rec_key,
                    "market": mkt,
                    "label": mname,
                    "state": "invalid",
                    "profit": profit_pct,
                    "best_profit": profit_pct,
                    "active_since": det_ts,
                    "first_seen": det_ts,
                    "last_seen": det_ts + 14.0,
                    "invalid_at": det_ts + 14.0,
                    "end_kind": "ended",
                    "end_cause": "price_moved_unprofitable",
                    "reason": reason,
                    "identity_verified": True,
                    "identity_provisional": False,
                    "live": False,
                    "event": {
                        "id": ev_id,
                        "sport": sport,
                        "league": league,
                        "home": home,
                        "away": away,
                        "start": kickoff_ts,
                        "live": False,
                    },
                    "legs": [
                        {
                            "bookmaker": bk1,
                            "source": "prematch",
                            "outcome": out1,
                            "fixture": fx1,
                            "market_id": mid1,
                            "selection_id": sid1,
                            "market_name": mname,
                            "selection_name": sname,
                            "price": p1,
                            "stake": 12.0,
                            "updated": det_ts - 4.0,
                        },
                        {
                            "bookmaker": bk2,
                            "source": "prematch",
                            "outcome": out2,
                            "fixture": fx2,
                            "market_id": mid2,
                            "selection_id": sid2,
                            "market_name": mname,
                            "selection_name": sname,
                            "price": p2,
                            "stake": 12.0,
                            "updated": det_ts - 6.0,
                        },
                    ],
                    "revalidation": {
                        "status": "confirmed",
                        "confirmed_profit": round(profit_pct - 0.15, 4),
                        "attempts": 1,
                        "completed_at": det_ts + 2.0,
                    },
                }
                batch.append(("A", run_id, rec, meta))

        if include_exclusions:
            base_ts = (base_dt + timedelta(hours=1)).timestamp()
            t_now[0] = base_ts
            # Shadow lane B (must be excluded)
            rec_shadow = dict(batch[0][2], key="ver:shadow-b", profit=88.0)
            batch.append(("B", "run-shadow", rec_shadow, meta))
            # LIVE episode (must be excluded)
            rec_live = dict(
                batch[0][2],
                key="ver:live-1",
                live=True,
                event=dict(batch[0][2]["event"], id="ev-live-1", live=True),
                profit=77.0,
            )
            batch.append(("A", "run-live", rec_live, meta))
            # Explicitly unverified/rejected identity (must be skipped)
            rec_rej = dict(batch[0][2], key="ver:bad-id", identity_verified=False)
            batch.append(("A", "run-badid", rec_rej, meta))
            # Unclassified unknown market ("Collect all, classify few" — NEVER promoted)
            rec_unk = dict(batch[0][2], key="ver:unknown-mkt", market="exotic_unclassified_corners_99")
            batch.append(("A", "run-unk", rec_unk, meta))

        if batch:
            hist.write(batch)
    finally:
        hist.close()


class TestSnapshotReplayOffline(unittest.TestCase):
    def test_snapshot_readonly_chmod0444_byte_identical_and_zero_wal_shm(self) -> None:
        with tempfile.TemporaryDirectory(prefix="snap-ro-") as tmpdir:
            snap_dir = Path(tmpdir) / "readonly_dir"
            snap_dir.mkdir()
            db_path = snap_dir / "arb_history.sqlite3"
            out_dir = Path(tmpdir) / "out"
            _create_synthetic_arb_history_snapshot(db_path, n_days=6, include_exclusions=True)

            # Ensure clean closed snapshot with no sidecars before locking permissions
            self.assertEqual(sorted(os.listdir(snap_dir)), ["arb_history.sqlite3"])
            raw_before = db_path.read_bytes()
            sha_before = hashlib.sha256(raw_before).hexdigest()

            os.chmod(db_path, 0o444)
            os.chmod(snap_dir, 0o555)
            try:
                # Direct PRAGMA query_only + mode=ro check: write attempts MUST fail closed
                con = snapshot_replay.open_readonly_snapshot(db_path)
                try:
                    self.assertEqual(con.execute("PRAGMA query_only").fetchone()[0], 1)
                    with self.assertRaises(sqlite3.OperationalError):
                        con.execute("CREATE TABLE should_fail (x INTEGER)")
                    with self.assertRaises(sqlite3.OperationalError):
                        con.execute("DELETE FROM episodes")
                finally:
                    con.close()

                rc = shadow_sim.main(
                    [
                        "--snapshot-db",
                        str(db_path),
                        "--seed",
                        "20261215",
                        "--seeds",
                        "2",
                        "--fast",
                        "--sweep",
                        "--out-dir",
                        str(out_dir),
                    ]
                )
                self.assertEqual(rc, 0)
                # ZERO WAL/SHM/journal sidecar creation!
                self.assertEqual(sorted(os.listdir(snap_dir)), ["arb_history.sqlite3"])
                raw_after = db_path.read_bytes()
                self.assertEqual(hashlib.sha256(raw_after).hexdigest(), sha_before)
                self.assertEqual(raw_after, raw_before)
            finally:
                os.chmod(snap_dir, 0o755)
                os.chmod(db_path, 0o644)

            data = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
            snap_stats = data["calibration_assumptions"]["snapshot_real_arb_analytics"]
            self.assertEqual(snap_stats["replayed_episodes_n"], 36)
            self.assertEqual(snap_stats["excluded"]["shadow_B"], 1)
            self.assertEqual(snap_stats["excluded"]["live"], 1)
            self.assertEqual(snap_stats["skipped"].get("identity_or_settlement_rejected"), 1)
            self.assertEqual(snap_stats["skipped"].get("unsupported_market"), 1)

    def test_snapshot_anonymization_no_raw_sensitive_leak(self) -> None:
        with tempfile.TemporaryDirectory(prefix="snap-anon-") as tmpdir:
            secret_dir = Path(tmpdir) / "secret_canary_folder_777"
            secret_dir.mkdir()
            db_path = secret_dir / "private_prod_dump_888.sqlite3"
            out_dir = Path(tmpdir) / "out"
            _create_synthetic_arb_history_snapshot(
                db_path, n_days=3, episodes_per_day=4, include_canaries=True, include_exclusions=True
            )
            os.chmod(db_path, 0o444)
            try:
                rc = shadow_sim.main(
                    ["--snapshot-db", str(db_path), "--seed", "777", "--seeds", "1", "--fast", "--out-dir", str(out_dir)]
                )
                self.assertEqual(rc, 0)
            finally:
                os.chmod(db_path, 0o644)

            json_text = (out_dir / "summary.json").read_text(encoding="utf-8")
            md_text = (out_dir / "sensitivity_tables.md").read_text(encoding="utf-8")
            canaries = [
                "SecretBratislava99",
                "PrivateKosice88",
                "Confidential Superliga",
                "raw-secret-event-998877",
                "raw-secret-key-abc123",
                "prod-secret-run-42",
                "raw-fixture-token-xyz",
                "raw-market-id-secret",
                "raw-selection-id-secret",
                "Secret Market Label",
                "Secret Selection Label",
                "sk_live_secret_12345",
                "secret_canary_folder_777",
                "private_prod_dump_888",
                "exotic_unclassified_corners_99",
            ]
            for canary in canaries:
                self.assertNotIn(canary, json_text, f"Raw canary leaked into JSON: {canary}")
                self.assertNotIn(canary, md_text, f"Raw canary leaked into Markdown: {canary}")

    def test_snapshot_deterministic_and_all_four_sweeps_plus_double_no_storno_flag(self) -> None:
        with tempfile.TemporaryDirectory(prefix="snap-det-") as tmpdir:
            db_path = Path(tmpdir) / "arb_history.sqlite3"
            out1 = Path(tmpdir) / "out1"
            out2 = Path(tmpdir) / "out2"
            _create_synthetic_arb_history_snapshot(db_path, n_days=6, episodes_per_day=6, include_exclusions=False)
            os.chmod(db_path, 0o444)
            try:
                args_base = ["--snapshot-db", str(db_path), "--seed", "424242", "--seeds", "2", "--fast", "--sweep"]
                self.assertEqual(shadow_sim.main(args_base + ["--out-dir", str(out1)]), 0)
                self.assertEqual(shadow_sim.main(args_base + ["--out-dir", str(out2)]), 0)
            finally:
                os.chmod(db_path, 0o644)

            self.assertEqual((out1 / "summary.json").read_bytes(), (out2 / "summary.json").read_bytes())
            self.assertEqual(
                (out1 / "sensitivity_tables.md").read_bytes(), (out2 / "sensitivity_tables.md").read_bytes()
            )

            data = json.loads((out1 / "summary.json").read_text(encoding="utf-8"))
            md = (out1 / "sensitivity_tables.md").read_text(encoding="utf-8")

            # Disclaimer & sample size
            self.assertIn("CALIBRATED OFFLINE SIMULATION", data["calibrated_simulation_disclaimer"])
            self.assertIn("NOT A LIVE FINANCIAL GUARANTEE", data["calibrated_simulation_disclaimer"])
            self.assertEqual(data["sample_summary"]["n"], 36)
            self.assertEqual(data["meta"]["mode"], "snapshot")

            # 1) Latency sweep includes 2s / 5s / 10s / 15s
            lats = [r["config"]["reaction_latency_sec"] for r in data["sweeps"]["latency_r16"]["rows"]]
            for req_lat in (2.0, 5.0, 10.0, 15.0):
                self.assertIn(req_lat, lats)

            # 2) Storno ordering sweep (storno-first vs baseline vs worst-order)
            storno_modes = [r["config"]["leg_ordering"] for r in data["sweeps"]["storno_vs_naive_r16"]]
            self.assertEqual(storno_modes, ["storno", "naive_outcome", "naive_worst_first"])

            # 3) Daily cap & spacing sensitivity (Conservative 4/day, Balanced 8/day + 45m, daily cap)
            policy_labels = {r["label"]: r["config"] for r in data["sweeps"]["policy_levers"]}
            self.assertIn("baseline_25_15_d4_08_22_sp0_2leg", policy_labels)
            self.assertEqual(policy_labels["baseline_25_15_d4_08_22_sp0_2leg"]["daily_limit"], 4)
            self.assertIn("spacing_45m_d8", policy_labels)
            self.assertEqual(policy_labels["spacing_45m_d8"]["daily_limit"], 8)
            self.assertEqual(policy_labels["spacing_45m_d8"]["spacing_min"], 45)
            self.assertIn("stake_25_leg_15_dailycap_50", policy_labels)

            # 4) Pair-level realizable P/L clearly flags Stake x Synottip as double_no_online_storno
            pairs = {p["pair"]: p for p in data["sweeps"]["pair_ranking_r16"]}
            self.assertIn("Stake x Synottip", pairs)
            self.assertTrue(pairs["Stake x Synottip"]["double_no_online_storno"])
            self.assertEqual(pairs["Stake x Synottip"]["risk_flag"], "double_no_online_storno")
            self.assertIn("DOUBLE NO-ONLINE-STORNO", md)
            # Standard online-storno pair is NOT flagged double_no_online_storno
            self.assertIn("FortunaSK x Tipos", pairs)
            self.assertFalse(pairs["FortunaSK x Tipos"]["double_no_online_storno"])
            self.assertIsNone(pairs["FortunaSK x Tipos"]["risk_flag"])

    def test_snapshot_low_sample_warning_and_empty_db_handling(self) -> None:
        with tempfile.TemporaryDirectory(prefix="snap-low-") as tmpdir:
            # Small snapshot (N=6 < 20) triggers low_sample_warning
            small_db = Path(tmpdir) / "small.sqlite3"
            _create_synthetic_arb_history_snapshot(small_db, n_days=2, episodes_per_day=3, include_exclusions=False)
            small_rep = snapshot_replay.run_snapshot_sweeps(
                small_db, seed=123, n_seeds=1, low_sample_threshold=20, fast=True
            )
            self.assertEqual(small_rep["sample_summary"]["n"], 6)
            self.assertTrue(small_rep["sample_summary"]["low_sample_warning"])
            self.assertIn("LOW SAMPLE WARNING", shadow_sim.render_markdown_report(small_rep))

            # Empty snapshot DB (0 rows, chmod 0444) handles gracefully with zero WAL/SHM creation
            empty_dir = Path(tmpdir) / "empty_dir"
            empty_dir.mkdir()
            empty_db = empty_dir / "arb_history.sqlite3"
            h = ArbHistory(str(empty_db), clock=lambda: 1_765_000_000.0)
            h.close()
            os.chmod(empty_db, 0o444)
            try:
                out_dir = Path(tmpdir) / "out_empty"
                rc = shadow_sim.main(
                    ["--snapshot-db", str(empty_db), "--seed", "123", "--seeds", "1", "--fast", "--out-dir", str(out_dir)]
                )
                self.assertEqual(rc, 0)
                self.assertEqual(sorted(os.listdir(empty_dir)), ["arb_history.sqlite3"])
                empty_data = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
                self.assertEqual(empty_data["sample_summary"]["n"], 0)
                self.assertTrue(empty_data["sample_summary"]["low_sample_warning"])
                self.assertEqual(empty_data["sweeps"]["pair_ranking_r16"], [])
                self.assertIn("SIMULATION DISCLAIMER", (out_dir / "sensitivity_tables.md").read_text(encoding="utf-8"))
            finally:
                os.chmod(empty_db, 0o644)


if __name__ == "__main__":
    unittest.main(verbosity=2)
