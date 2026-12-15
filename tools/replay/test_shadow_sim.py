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

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.replay import market_stream, r16_bridge, shadow_sim  # noqa: E402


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


if __name__ == "__main__":
    unittest.main(verbosity=2)
