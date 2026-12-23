"""Unit tests for surebet.analytics.partial_accept and surebet.analytics.bankroll."""
from __future__ import annotations

import json
import math
import unittest

from surebet.analytics.bankroll import (
    build_bankroll_report,
    build_parametric_plans,
    optimize_bankroll_ev_weighted,
    optimize_bankroll_littles_law,
    poisson_cdf_non_stockout,
    project_simplex_with_floor,
    round_bankroll_exact_cents,
    smooth_non_stockout,
)
from surebet.analytics.partial_accept import (
    build_standard_partial_accept_scenarios,
    decide_partial_accept,
    eval_continuous_hedge_ev,
    eval_storno_ev,
    solve_partial_accept_policy,
    verify_partial_accept_dominance,
)
from surebet.analytics.schemas import (
    SK_BOOKMAKERS,
    SK_PAIRS_15,
    PairEmpiricalStats,
    PartialAcceptParams,
    ProportionCI,
    QuantileSummary,
    TelemetrySnapshot,
)


def _empty_quantiles(mean: float | None = None) -> QuantileSummary:
    return QuantileSummary(
        n=10 if mean is not None else 0,
        mean=mean,
        p10=mean,
        p25=mean,
        p50=mean,
        p75=mean,
        p90=mean,
        p95=mean,
        min_val=mean,
        max_val=mean,
        low_sample=True,
    )


def _empty_prop() -> ProportionCI:
    return ProportionCI(k=0, n=0, rate=None, ci_low=None, ci_high=None, low_sample=True)


def _make_snapshot(pair_rates: dict[tuple[str, str], float], lockup_mean: float = 2.5) -> TelemetrySnapshot:
    pair_stats: dict[tuple[str, str], PairEmpiricalStats] = {}
    for pair in SK_PAIRS_15:
        rate = pair_rates.get(pair, 0.0)
        pair_stats[pair] = PairEmpiricalStats(
            pair=pair,
            overlap_days=5.0,
            n_all_2leg=int(rate * 5),
            n_market_ended=int(rate * 5),
            n_right_censored=0,
            n_instant_rejected_or_stale=0,
            n_identity_verified=int(rate * 5),
            freq_per_day_all=rate,
            freq_per_day_market=rate,
            freq_per_day_verified=rate,
            roi_pct_all=_empty_quantiles(2.0),
            roi_pct_market=_empty_quantiles(2.0),
            roi_above_thresholds={"1.0": int(rate * 5)},
            lifespan_ended_sec=_empty_quantiles(20.0),
            lifespan_lower_bound_sec=_empty_quantiles(20.0),
            lifespan_all_sec=_empty_quantiles(20.0),
            lockup_hours=_empty_quantiles(lockup_mean),
            exec_prep_latency_sec=4.0,
            exec_total_horizon_sec=7.0,
            survival_at_prep_exec=_empty_prop(),
            survival_at_total_horizon=_empty_prop(),
            survival_lower_bound_at_prep=0.85,
            cond_survive_leg2_gap=0.92,
            hazard_per_sec=0.02,
            pilot_attempts_n=0,
            pilot_completed_n=0,
            pilot_odds_dropped_n=0,
            pilot_technical_n=0,
            pilot_guard_n=0,
            pilot_access_n=0,
            avg_leg1_stake_share=0.5,
        )
    return TelemetrySnapshot(
        extracted_at_utc="2026-12-23T16:00:00Z",
        source_mode="synthetic_test",
        arb_history_span_days=5.0,
        pilot_attempts_span_days=0.0,
        filter_funnel={},
        scanner_crosscheck={},
        seen_jsonl_crosscheck={},
        bookmaker_windows={},
        bookmaker_latencies={},
        pair_stats=pair_stats,
        sport_stats=[],
        market_family_stats=[],
        failure_breakdown={},
        pilot_skips_summary={},
        global_waterfall_ms={},
    )


class TestPartialAccept(unittest.TestCase):
    def test_continuous_boundary_continuity_and_monotonicity(self) -> None:
        scenarios = [
            PartialAcceptParams(
                planned_leg1_eur=10.0,
                planned_leg2_eur=10.0,
                odds1="2.04",
                odds2="2.04",
                min_leg2_stake_eur=1.0,
                max_total_exposure_eur=25.0,
                max_leg2_exposure_eur=15.0,
                p_leg2_fail=0.08,
                p_cancel_immediate=0.92,
                p_cancel_after_leg2=0.90,
                storno_fixed_cost_eur=0.0,
                leg2_submit_cost_eur=0.15,
                unhedged_expected_loss_frac=0.12,
            ),
            PartialAcceptParams(
                planned_leg1_eur=7.0,
                planned_leg2_eur=3.28,
                odds1="1.50",
                odds2="3.20",
                min_leg2_stake_eur=1.0,
                max_total_exposure_eur=15.0,
                max_leg2_exposure_eur=14.0,
                p_leg2_fail=0.12,
                p_cancel_immediate=0.88,
                p_cancel_after_leg2=0.85,
                storno_fixed_cost_eur=0.05,
                leg2_submit_cost_eur=0.20,
                unhedged_expected_loss_frac=0.15,
            ),
            PartialAcceptParams(
                planned_leg1_eur=12.0,
                planned_leg2_eur=23.23,
                odds1="3.00",
                odds2="1.55",
                min_leg2_stake_eur=1.0,
                max_total_exposure_eur=40.0,
                max_leg2_exposure_eur=28.0,
                p_leg2_fail=0.10,
                p_cancel_immediate=0.90,
                p_cancel_after_leg2=0.85,
                storno_fixed_cost_eur=0.02,
                leg2_submit_cost_eur=0.30,
                unhedged_expected_loss_frac=0.18,
            ),
        ]

        for p in scenarios:
            policy = solve_partial_accept_policy(p)
            self.assertGreater(policy.alpha_ev_indifference, 0.0)
            self.assertLess(policy.alpha_ev_indifference, 1.0)
            ev_h = eval_continuous_hedge_ev(policy.alpha_ev_indifference, p)
            ev_s = eval_storno_ev(policy.alpha_ev_indifference, p)
            self.assertLess(abs(ev_h - ev_s), 1e-12)

            # Monotonicity around alpha_continuous_cutoff.
            cutoff = policy.alpha_continuous_cutoff
            self.assertLess(cutoff, policy.alpha_max_exposure)
            if policy.alpha_ev_indifference > 0.01:
                below_ev = max(0.0, policy.alpha_ev_indifference - 0.01)
                self.assertGreaterEqual(
                    eval_storno_ev(below_ev, p),
                    eval_continuous_hedge_ev(below_ev, p),
                )
            above = min(policy.alpha_max_exposure, cutoff + 0.01)
            self.assertGreater(
                eval_continuous_hedge_ev(above, p),
                eval_storno_ev(above, p),
            )

    def test_zero_cost_hurdle_and_non_arb_always_storno(self) -> None:
        # C0 <= 0 -> alpha_ev == 0.0
        p_zero = PartialAcceptParams(
            planned_leg1_eur=10.0,
            planned_leg2_eur=10.0,
            odds1="2.04",
            odds2="2.04",
            storno_fixed_cost_eur=0.10,
            leg2_submit_cost_eur=0.0,
        )
        pol_zero = solve_partial_accept_policy(p_zero)
        self.assertEqual(pol_zero.alpha_ev_indifference, 0.0)
        self.assertFalse(pol_zero.always_storno_required)

        # R1 <= 0 -> always storno
        p_bad = PartialAcceptParams(
            planned_leg1_eur=10.0,
            planned_leg2_eur=10.0,
            odds1="1.90",
            odds2="1.90",
        )
        pol_bad = solve_partial_accept_policy(p_bad)
        self.assertLess(pol_bad.r1_hedge_margin, 0.0)
        self.assertTrue(pol_bad.always_storno_required)
        self.assertEqual(pol_bad.alpha_continuous_cutoff, 1.0)
        self.assertEqual(pol_bad.alpha_discrete_cutoff, 1.0)
        self.assertEqual(decide_partial_accept(1.0, p_bad, pol_bad).action, "STORNO_LEG1")

    def test_zero_loss_min_stake_cutoff_exact(self) -> None:
        p = PartialAcceptParams(
            planned_leg1_eur=10.0,
            planned_leg2_eur=10.0,
            odds1="2.04",
            odds2="2.04",
            min_leg2_stake_eur=1.0,
            max_total_exposure_eur=25.0,
            max_leg2_exposure_eur=15.0,
        )
        pol = solve_partial_accept_policy(p)
        a0 = pol.alpha_zero_loss_min_stake
        expected_a0 = 1.0 / (10.0 * (2.04 - 1.0))
        self.assertAlmostEqual(a0, expected_a0, places=12)
        # At alpha_zero_loss, Leg 1 win payoff minus min_leg2 stake is identically 0.
        self.assertAlmostEqual(a0 * p.planned_leg1_eur * (2.04 - 1.0) - p.min_leg2_stake_eur, 0.0, places=12)
        # Strictly less than alpha_min_leg2_stake for positive-ROI arb.
        self.assertLess(pol.alpha_zero_loss_min_stake, pol.alpha_min_leg2_stake)

    def test_discrete_whole_euro_constraints_and_dead_bands(self) -> None:
        p = PartialAcceptParams(
            planned_leg1_eur=5.0,
            planned_leg2_eur=5.0,
            odds1="2.04",
            odds2="2.04",
            min_leg2_stake_eur=1.0,
            max_total_exposure_eur=15.0,
            max_leg2_exposure_eur=14.0,
        )
        pol = solve_partial_accept_policy(p)
        # Whole-euro rounding creates real dead bands for S1=5 EUR at ~2% ROI.
        self.assertGreater(len(pol.rounding_dead_bands), 0)
        # At alpha=0.50 (2.50 EUR), neither 2 EUR nor 3 EUR gives non-negative worst-net.
        dec_mid = decide_partial_accept(0.50, p, pol)
        self.assertEqual(dec_mid.action, "STORNO_LEG1")
        self.assertEqual(dec_mid.reason, "negative_hedged_worst_net")
        self.assertLess(dec_mid.hedged_worst_net_cents, 0)

        # Every cent step must satisfy all hard caps & non-negative worst-net whenever HEDGE_LEG2.
        for c in range(1, 501):
            a = c / 500.0
            dec = decide_partial_accept(a, p, pol)
            if dec.action == "HEDGE_LEG2":
                self.assertGreaterEqual(dec.hedge_leg2_cents, 100)
                self.assertEqual(dec.hedge_leg2_cents % 100, 0)
                self.assertLessEqual(dec.hedge_leg2_cents, 1400)
                self.assertLessEqual(dec.accepted_leg1_cents + dec.hedge_leg2_cents, 1500)
                self.assertIsNotNone(dec.hedged_worst_net_cents)
                self.assertGreaterEqual(dec.hedged_worst_net_cents, 0)
                self.assertGreater(dec.ev_hedge_eur, dec.ev_storno_eur)

        # Above alpha_discrete_cutoff up to alpha_max_exposure, HEDGE_LEG2 persists.
        for c in range(math.ceil(pol.alpha_discrete_cutoff * 500), 501):
            dec = decide_partial_accept(c / 500.0, p, pol)
            self.assertEqual(dec.action, "HEDGE_LEG2")

    def test_synottip_no_online_cancel(self) -> None:
        p = PartialAcceptParams(
            planned_leg1_eur=10.0,
            planned_leg2_eur=10.0,
            odds1="2.04",
            odds2="2.04",
            min_leg2_stake_eur=1.0,
            max_total_exposure_eur=25.0,
            max_leg2_exposure_eur=15.0,
            p_cancel_immediate=0.99,
            p_cancel_after_leg2=0.99,
            unhedged_expected_loss_frac=0.12,
            leg1_online_cancel_supported=False,
        )
        pol = solve_partial_accept_policy(p)
        self.assertAlmostEqual(pol.l0_storno_loss_frac, 0.12, places=12)
        self.assertAlmostEqual(pol.l1_post_leg2_loss_frac, 0.12, places=12)
        # Because immediate storno loses 12% while hedge succeeds 92% of the time, marginal gain is strongly positive.
        self.assertGreater(pol.marginal_gain_m, 0.10)
        self.assertEqual(pol.alpha_ev_indifference, 0.0)
        # JSON round-trip check (no NaN/Inf).
        json.dumps(pol.to_dict(), allow_nan=False)

    def test_worst_loss_when_perfect_storno_and_continuous_leg2(self) -> None:
        p = PartialAcceptParams(
            planned_leg1_eur=10.0,
            planned_leg2_eur=10.0,
            odds1="2.04",
            odds2="2.04",
            p_cancel_immediate=1.0,
            storno_slippage_frac=0.0,
            storno_fixed_cost_eur=0.05,
            whole_euro_leg2=False,
        )
        dec = decide_partial_accept(0.50, p)
        self.assertAlmostEqual(dec.worst_loss_storno_eur, -0.05, places=12)
        self.assertEqual(dec.action, "HEDGE_LEG2")

    def test_monte_carlo_dominance_and_reproducibility(self) -> None:
        p = PartialAcceptParams(
            planned_leg1_eur=10.0,
            planned_leg2_eur=10.0,
            odds1="2.04",
            odds2="2.04",
            min_leg2_stake_eur=1.0,
            max_total_exposure_eur=25.0,
            max_leg2_exposure_eur=15.0,
            p_leg2_fail=0.08,
            p_cancel_immediate=0.92,
            p_cancel_after_leg2=0.90,
            unhedged_expected_loss_frac=0.12,
        )
        v1 = verify_partial_accept_dominance(p, n_paths=10_000, seed=20261223)
        v2 = verify_partial_accept_dominance(p, n_paths=10_000, seed=20261223)
        self.assertEqual(v1.to_dict(), v2.to_dict())
        self.assertTrue(v1.ev_dominates)
        self.assertTrue(v1.worst_case_dominates)
        # Ensure ALWAYS_HEDGE actually suffers a negative worst-net over-hedge at tiny alpha=0.05.
        dec_tiny = decide_partial_accept(0.05, p)
        self.assertEqual(dec_tiny.action, "STORNO_LEG1")
        self.assertGreater(v1.mean_ev_threshold, v1.mean_ev_always_storno)
        json.dumps(v1.to_dict(), allow_nan=False)

    def test_standard_scenarios_with_and_without_snapshot(self) -> None:
        base = build_standard_partial_accept_scenarios()
        self.assertEqual(len(base), 11)
        snap = _make_snapshot({SK_PAIRS_15[0]: 2.0})
        grounded = build_standard_partial_accept_scenarios(snap)
        self.assertEqual(len(grounded), 11)
        for pol in grounded:
            json.dumps(pol.to_dict(), allow_nan=False)


class TestBankroll(unittest.TestCase):
    def test_simplex_projection_and_floor(self) -> None:
        raw = {b: 0.0 for b in SK_BOOKMAKERS}
        raw["FortunaSK"] = 80.0
        raw["NikeSK"] = 19.0
        raw["Tipos"] = 1.0
        active = ("FortunaSK", "NikeSK", "Tipos", "Synottip")
        w = project_simplex_with_floor(raw, active, min_weight=0.05)
        self.assertEqual(set(w.keys()), set(SK_BOOKMAKERS))
        self.assertNotIn("Stake", w)
        self.assertAlmostEqual(sum(w.values()), 1.0, places=12)
        for b in active:
            self.assertGreaterEqual(w[b], 0.05 - 1e-15)
        for b in SK_BOOKMAKERS:
            if b not in active:
                self.assertEqual(w[b], 0.0)

    def test_exact_cent_rounding_for_standard_bankrolls(self) -> None:
        weights = {
            "FortunaSK": 0.2731,
            "NikeSK": 0.1947,
            "Tipos": 0.1619,
            "TipsportSK": 0.1322,
            "Synottip": 0.1281,
            "MonacoBetSK": 0.1100,
        }
        for total in (500.0, 1000.0, 2000.0):
            alloc = round_bankroll_exact_cents(total, weights)
            self.assertEqual(set(alloc.keys()), set(SK_BOOKMAKERS))
            total_cents = sum(int(round(v * 100)) for v in alloc.values())
            self.assertEqual(total_cents, int(round(total * 100)))
            self.assertAlmostEqual(sum(alloc.values()), total, places=12)

        # Zero-weight books never receive remainder cents.
        subset_w = {b: (1.0 / 3.0 if b in ("FortunaSK", "NikeSK", "Tipos") else 0.0) for b in SK_BOOKMAKERS}
        alloc_sub = round_bankroll_exact_cents(100.0, subset_w)
        self.assertEqual(alloc_sub["Synottip"], 0.0)
        self.assertEqual(alloc_sub["TipsportSK"], 0.0)
        self.assertEqual(alloc_sub["MonacoBetSK"], 0.0)
        self.assertEqual(sum(int(round(v * 100)) for v in alloc_sub.values()), 10_000)

    def test_poisson_cdf_and_smooth_helpers(self) -> None:
        self.assertEqual(poisson_cdf_non_stockout(0.0, 0), 1.0)
        self.assertEqual(poisson_cdf_non_stockout(3.0, -1), 0.0)
        self.assertAlmostEqual(poisson_cdf_non_stockout(2.0, 0), math.exp(-2.0), places=12)
        self.assertAlmostEqual(
            poisson_cdf_non_stockout(2.0, 1),
            math.exp(-2.0) * (1.0 + 2.0),
            places=12,
        )
        # Large mean numerically safe branch (> 500).
        p_mid = poisson_cdf_non_stockout(600.0, 600)
        self.assertGreater(p_mid, 0.45)
        self.assertLess(p_mid, 0.55)
        self.assertEqual(poisson_cdf_non_stockout(600.0, 1200), 1.0)

        self.assertEqual(smooth_non_stockout(2.0, 0.0), 0.0)
        self.assertAlmostEqual(smooth_non_stockout(2.0, 1.0), math.exp(-2.0), places=12)
        expected_mid = 0.5 * poisson_cdf_non_stockout(2.0, 1) + 0.5 * poisson_cdf_non_stockout(2.0, 2)
        self.assertAlmostEqual(smooth_non_stockout(2.0, 2.5), expected_mid, places=12)

    def test_littles_law_symmetry_and_monotonicity(self) -> None:
        uniform_rates = {p: 1.0 for p in SK_PAIRS_15}
        uniform_lockups = {p: 3.0 for p in SK_PAIRS_15}
        base = optimize_bankroll_littles_law(uniform_rates, uniform_lockups)
        self.assertEqual(set(base.weights.keys()), set(SK_BOOKMAKERS))
        self.assertAlmostEqual(sum(base.weights.values()), 1.0, places=12)
        for b in SK_BOOKMAKERS:
            self.assertAlmostEqual(base.weights[b], 1.0 / 6.0, places=12)

        # Doubling one book's frequency strictly increases its weight.
        doubled_freq = {
            p: (2.0 if "FortunaSK" in p else 1.0)
            for p in SK_PAIRS_15
        }
        alloc_freq = optimize_bankroll_littles_law(doubled_freq, uniform_lockups)
        self.assertAlmostEqual(sum(alloc_freq.weights.values()), 1.0, places=12)
        self.assertGreater(alloc_freq.weights["FortunaSK"], base.weights["FortunaSK"])

        # Doubling one book's lockup hours strictly increases its weight.
        doubled_lock = {
            p: (6.0 if "Tipos" in p else 3.0)
            for p in SK_PAIRS_15
        }
        alloc_lock = optimize_bankroll_littles_law(uniform_rates, doubled_lock)
        self.assertAlmostEqual(sum(alloc_lock.weights.values()), 1.0, places=12)
        self.assertGreater(alloc_lock.weights["Tipos"], base.weights["Tipos"])

    def test_zero_frequency_edge_case(self) -> None:
        zero_rates = {p: 0.0 for p in SK_PAIRS_15}
        lockups = {p: 2.5 for p in SK_PAIRS_15}
        evs = {p: 0.0 for p in SK_PAIRS_15}
        alloc_ll = optimize_bankroll_littles_law(zero_rates, lockups)
        alloc_ev = optimize_bankroll_ev_weighted(zero_rates, lockups, evs)
        for alloc in (alloc_ll, alloc_ev):
            self.assertAlmostEqual(sum(alloc.weights.values()), 1.0, places=12)
            for b in SK_BOOKMAKERS:
                self.assertAlmostEqual(alloc.weights[b], 1.0 / 6.0, places=12)
                self.assertFalse(math.isnan(alloc.weights[b]))
        plans = build_parametric_plans(alloc_ev, zero_rates, lockups, evs)
        self.assertEqual(len(plans), 3)
        for plan in plans:
            self.assertAlmostEqual(sum(plan.allocations_eur.values()), plan.total_bankroll_eur, places=12)
            self.assertEqual(plan.expected_daily_volume_eur, 0.0)
            self.assertEqual(plan.expected_daily_ev_eur, 0.0)
            json.dumps(plan.to_dict(), allow_nan=False)

    def test_ev_weighted_downweights_negative_ev_and_builds_report(self) -> None:
        rates = {p: 2.0 for p in SK_PAIRS_15}
        lockups = {p: 3.0 for p in SK_PAIRS_15}
        # Only pairs excluding Synottip have positive EV.
        evs = {p: (-0.05 if "Synottip" in p else 0.15) for p in SK_PAIRS_15}

        alloc_ev = optimize_bankroll_ev_weighted(rates, lockups, evs, total_bankroll_eur=1000.0)
        self.assertAlmostEqual(sum(alloc_ev.weights.values()), 1.0, places=12)
        self.assertEqual(alloc_ev.weights["Synottip"], 0.0)

        # Also test non-saturated capacity regime where Poisson stockout actively bites.
        tight_rates = {p: 10.0 for p in SK_PAIRS_15}
        tight_lockups = {p: 12.0 for p in SK_PAIRS_15}
        tight_evs = {
            p: (0.50 if p == ("FortunaSK", "NikeSK") else (0.0 if "Synottip" in p else 0.05))
            for p in SK_PAIRS_15
        }
        alloc_ll_tight = optimize_bankroll_littles_law(tight_rates, tight_lockups)
        alloc_ev_tight = optimize_bankroll_ev_weighted(
            tight_rates, tight_lockups, tight_evs, total_bankroll_eur=120.0
        )
        self.assertAlmostEqual(sum(alloc_ev_tight.weights.values()), 1.0, places=12)
        self.assertGreater(alloc_ev_tight.weights["FortunaSK"], alloc_ll_tight.weights["FortunaSK"])
        self.assertEqual(alloc_ev_tight.weights["Synottip"], 0.0)
        ll_plans = build_parametric_plans(alloc_ll_tight, tight_rates, tight_lockups, tight_evs, bankrolls=(120.0,))
        ev_plans = build_parametric_plans(alloc_ev_tight, tight_rates, tight_lockups, tight_evs, bankrolls=(120.0,))
        self.assertGreater(ev_plans[0].expected_daily_ev_eur, ll_plans[0].expected_daily_ev_eur)

        snap = _make_snapshot(rates, lockup_mean=3.0)
        report = build_bankroll_report(snap, evs, target_daily_attempts=20.0, avg_stake_eur=10.0)
        self.assertEqual(len(report.allocations), 3)
        self.assertEqual(len(report.parametric_plans), 9)

        p1 = report.allocations[2]
        self.assertEqual(p1.regime_name, "phase1_micro_live_subset")
        self.assertEqual(p1.weights["TipsportSK"], 0.0)
        self.assertEqual(p1.weights["MonacoBetSK"], 0.0)
        self.assertAlmostEqual(sum(p1.weights.values()), 1.0, places=12)

        for plan in report.parametric_plans:
            self.assertEqual(set(plan.allocations_eur.keys()), set(SK_BOOKMAKERS))
            total_cents = sum(int(round(v * 100)) for v in plan.allocations_eur.values())
            self.assertEqual(total_cents, int(round(plan.total_bankroll_eur * 100)))
            self.assertGreaterEqual(plan.capital_turnover_multiple, 0.0)

        json.dumps(report.to_dict(), allow_nan=False)


if __name__ == "__main__":
    unittest.main()
