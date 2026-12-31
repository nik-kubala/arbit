"""Unit tests for ``surebet.analytics.ev_simulator`` and ``surebet.analytics.leg_order``."""
from __future__ import annotations

import math
import unittest
from dataclasses import replace
from decimal import Decimal

from surebet.analytics.ev_simulator import (
    analytical_breakeven_roi_frac,
    analytical_ev_per_submitted,
    build_sim_params_for_direction,
    compute_pair_breakeven_table,
    expected_unhedged_loss_frac,
    simulate_execution,
    sweep_roi_thresholds,
)
from surebet.analytics.leg_order import (
    build_leg_ordering_matrix,
    optimize_pair_leg_order,
)
from surebet.analytics.schemas import (
    BookmakerLatencyProfile,
    PairEmpiricalStats,
    ProportionCI,
    QuantileSummary,
    SK_BOOKMAKERS,
    SK_PAIRS_15,
    SimParams,
    TelemetrySnapshot,
    canonical_pair,
)
from surebet.execution.pilot_engine import solve_whole_euro_pilot_stakes
from tests.analytics.test_privacy_and_telemetry import TelemetryFixtures


def _qs(val: float, n: int = 50) -> QuantileSummary:
    return QuantileSummary(
        n=n,
        mean=val,
        p10=val * 0.7,
        p25=val * 0.85,
        p50=val,
        p75=val * 1.2,
        p90=val * 1.5,
        p95=val * 1.8,
        min_val=val * 0.5,
        max_val=val * 2.0,
        low_sample=(n < 20),
    )


def _pci(k: int, n: int) -> ProportionCI:
    rate = (k / n) if n > 0 else None
    return ProportionCI(k=k, n=n, rate=rate, ci_low=rate, ci_high=rate, low_sample=(n < 20))


def _make_snapshot(
    *,
    book_prep_ms: dict[str, float] | None = None,
    book_odds_shift: dict[str, tuple[int, int]] | None = None,
    book_down_rate: dict[str, tuple[int, int]] | None = None,
    book_reject: dict[str, tuple[int, int]] | None = None,
    pair_hazard: float = 0.012,
    avg_w1: float = 0.5,
) -> TelemetrySnapshot:
    prep_map = book_prep_ms or {b: 2500.0 for b in SK_BOOKMAKERS}
    shift_map = book_odds_shift or {b: (5, 100) for b in SK_BOOKMAKERS}
    down_map = book_down_rate or {b: (10, 200) for b in SK_BOOKMAKERS}
    rej_map = book_reject or {b: (3, 100) for b in SK_BOOKMAKERS}

    latencies: dict[str, BookmakerLatencyProfile] = {}
    for b in SK_BOOKMAKERS:
        p50 = prep_map.get(b, 2500.0)
        sigma = 0.30
        mu = math.log(max(0.1, p50 / 1000.0)) - 0.5 * sigma * sigma
        sk, sn = shift_map.get(b, (5, 100))
        dk, dn = down_map.get(b, (10, 200))
        rk, rn = rej_map.get(b, (3, 100))
        latencies[b] = BookmakerLatencyProfile(
            bookmaker=b,
            warm_ready_prep_ms=_qs(p50, n=60),
            warm_all_prep_ms=_qs(p50 * 1.1, n=80),
            stage_medians_ms={},
            lognormal_mu_sec=mu,
            lognormal_sigma_sec=sigma,
            ready_rate=_pci(60, 80),
            odds_shifted_rate=_pci(sk, sn),
            rejected_rate=_pci(rk, rn),
            uncertain_rate=_pci(1, 80),
            arb_history_odds_down_rate=_pci(dk, dn),
        )

    pair_stats: dict[tuple[str, str], PairEmpiricalStats] = {}
    for a, b in SK_PAIRS_15:
        pair_stats[(a, b)] = PairEmpiricalStats(
            pair=(a, b),
            overlap_days=7.0,
            n_all_2leg=100,
            n_market_ended=80,
            n_right_censored=20,
            n_instant_rejected_or_stale=5,
            n_identity_verified=70,
            freq_per_day_all=14.3,
            freq_per_day_market=11.4,
            freq_per_day_verified=10.0,
            roi_pct_all=_qs(2.0),
            roi_pct_market=_qs(1.8),
            roi_above_thresholds={"1.0": 80, "2.0": 40},
            lifespan_ended_sec=_qs(80.0),
            lifespan_lower_bound_sec=_qs(120.0),
            lifespan_all_sec=_qs(90.0),
            lockup_hours=_qs(2.5),
            exec_prep_latency_sec=5.0,
            exec_total_horizon_sec=8.7,
            survival_at_prep_exec=_pci(75, 80),
            survival_at_total_horizon=_pci(68, 80),
            survival_lower_bound_at_prep=0.90,
            cond_survive_leg2_gap=0.92,
            hazard_per_sec=pair_hazard,
            pilot_attempts_n=20,
            pilot_completed_n=15,
            pilot_odds_dropped_n=2,
            pilot_technical_n=2,
            pilot_guard_n=1,
            pilot_access_n=0,
            avg_leg1_stake_share=avg_w1,
        )

    return TelemetrySnapshot(
        extracted_at_utc="2026-12-23T00:00:00Z",
        source_mode="synthetic_test",
        arb_history_span_days=7.0,
        pilot_attempts_span_days=7.0,
        filter_funnel={},
        scanner_crosscheck={},
        seen_jsonl_crosscheck={},
        bookmaker_windows={},
        bookmaker_latencies=latencies,
        pair_stats=pair_stats,
        sport_stats=[],
        market_family_stats=[],
        failure_breakdown={},
        pilot_skips_summary={},
        global_waterfall_ms={},
    )


class TestEvSimulator(unittest.TestCase):
    def _base_params(self, **overrides: object) -> SimParams:
        defaults: dict[str, object] = {
            "leg1_bookmaker": "FortunaSK",
            "leg2_bookmaker": "NikeSK",
            "roi_pct": 2.0,
            "stake_eur": 10.0,
        }
        defaults.update(overrides)
        return SimParams(**defaults)  # type: ignore[arg-type]

    def test_analytical_formulas_exact(self) -> None:
        l_u = expected_unhedged_loss_frac(0.20, 0.10, 0.05, 0.04)
        self.assertAlmostEqual(l_u, 0.80 * 0.10 + 0.20 * 0.09, places=12)

        ev = analytical_ev_per_submitted(0.02, 10.0, 0.5, 0.10, 0.90, 0.01, 0.05, l_u)
        expected = 0.90 * 10.0 * 0.02 - 0.10 * (5.0 * (0.90 * 0.01 + 0.10 * l_u) + 0.90 * 0.05)
        self.assertAlmostEqual(ev, expected, places=12)

        r_star = analytical_breakeven_roi_frac(0.5, 0.10, 0.90, 0.01, 0.05, l_u, 10.0)
        ev_at_star = analytical_ev_per_submitted(r_star, 10.0, 0.5, 0.10, 0.90, 0.01, 0.05, l_u)
        self.assertAlmostEqual(ev_at_star, 0.0, places=12)
        self.assertEqual(analytical_breakeven_roi_frac(0.5, 0.0, 0.9, 0.0, 0.0, 0.1, 10.0), 0.0)
        self.assertTrue(math.isinf(analytical_breakeven_roi_frac(0.5, 1.0, 0.9, 0.0, 0.0, 0.1, 10.0)))

    def test_ev_strictly_increasing_in_roi(self) -> None:
        base = self._base_params()
        rois = (0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0)
        evs = [
            simulate_execution(replace(base, roi_pct=r), n_paths=10_000, seed=20261223).ev_per_submitted_eur
            for r in rois
        ]
        for a, b in zip(evs, evs[1:]):
            self.assertLess(a, b)

    def test_ev_strictly_increasing_in_cancel_prob(self) -> None:
        base = self._base_params(roi_pct=2.0, leg2_hazard_per_sec=0.025)
        probs = (0.75, 0.85, 0.90, 0.95, 0.98)
        evs = [
            simulate_execution(replace(base, p_cancel_base=p), n_paths=10_000, seed=20261223).ev_per_submitted_eur
            for p in probs
        ]
        for a, b in zip(evs, evs[1:]):
            self.assertLess(a, b)

    def test_ev_strictly_decreasing_in_hazard_and_tech_reject(self) -> None:
        base = self._base_params(roi_pct=2.5)
        hazards = (0.002, 0.01, 0.025, 0.05, 0.10)
        evs_h = [
            simulate_execution(replace(base, leg2_hazard_per_sec=h), n_paths=10_000, seed=20261223).ev_per_submitted_eur
            for h in hazards
        ]
        for a, b in zip(evs_h, evs_h[1:]):
            self.assertGreater(a, b)

        rejects = (0.01, 0.04, 0.08, 0.15, 0.25)
        evs_r = [
            simulate_execution(replace(base, p_leg2_tech_reject=r), n_paths=10_000, seed=20261223).ev_per_submitted_eur
            for r in rejects
        ]
        for a, b in zip(evs_r, evs_r[1:]):
            self.assertGreater(a, b)

    def test_mc_converges_to_analytical_within_3_se(self) -> None:
        params = self._base_params(
            roi_pct=2.0,
            stake_eur=10.0,
            p_cancel_base=0.92,
            rehedge_loss_mean_frac=0.10,
            rehedge_loss_sigma=0.55,
            p_naked_ride=0.20,
            leg2_hazard_per_sec=0.015,
        )
        res = simulate_execution(params, n_paths=25_000, seed=20261223)
        diff = abs(res.ev_per_submitted_eur - res.analytical_ev_per_submitted_eur)
        self.assertLessEqual(diff, 3.0 * res.se_ev_eur)

    def test_capped_lognormal_parity_even_with_large_mean_and_sigma(self) -> None:
        params = self._base_params(
            roi_pct=3.0,
            p_cancel_base=0.70,
            rehedge_loss_mean_frac=0.55,
            rehedge_loss_sigma=0.90,
            p_naked_ride=0.0,
            leg2_hazard_per_sec=0.05,
        )
        res = simulate_execution(params, n_paths=25_000, seed=1337)
        diff = abs(res.ev_per_submitted_eur - res.analytical_ev_per_submitted_eur)
        self.assertLessEqual(diff, 3.0 * res.se_ev_eur)

    def test_seed_reproducibility_and_distinctness(self) -> None:
        params = self._base_params()
        r1 = simulate_execution(params, n_paths=5_000, seed=42)
        r2 = simulate_execution(params, n_paths=5_000, seed=42)
        r3 = simulate_execution(params, n_paths=5_000, seed=99)
        self.assertEqual(r1, r2)
        self.assertNotEqual(r1.ev_per_submitted_eur, r3.ev_per_submitted_eur)

    def test_tail_risk_ordering_invariant(self) -> None:
        params = self._base_params(leg2_hazard_per_sec=0.04, p_cancel_base=0.80)
        res = simulate_execution(params, n_paths=10_000, seed=7)
        self.assertLessEqual(res.worst_case_eur, res.cvar_99_eur)
        self.assertLessEqual(res.cvar_99_eur, res.cvar_95_eur)
        self.assertLessEqual(res.cvar_95_eur, res.var_95_eur)
        self.assertAlmostEqual(res.p_hedged + res.p_storno_ok + res.p_unhedged, 1.0, places=12)

    def test_whole_euro_alloc_exact_solver_and_nonneg_drag(self) -> None:
        # Balanced 2% arb at 10 EUR: (2.040, 2.040) -> 5+5 EUR, 20c profit, drag == 0.
        p_even = self._base_params(
            roi_pct=2.0,
            stake_eur=10.0,
            leg1_stake_share=0.5,
            use_whole_euro_alloc=True,
        )
        r_even = simulate_execution(p_even, n_paths=5_000, seed=20261223)
        self.assertAlmostEqual(r_even.whole_euro_drag_eur, 0.0, places=9)

        # Asymmetric 2% arb at 10 EUR: exact solver incurs positive whole-euro drag.
        p_asym = self._base_params(
            roi_pct=2.0,
            stake_eur=10.0,
            leg1_stake_share=0.45,
            use_whole_euro_alloc=True,
        )
        sol = solve_whole_euro_pilot_stakes(Decimal("2.267"), Decimal("1.855"), max_stake_eur=10)
        self.assertIsNotNone(sol)
        r_asym = simulate_execution(p_asym, n_paths=5_000, seed=20261223)
        self.assertGreater(r_asym.whole_euro_drag_eur, 0.0)
        self.assertGreater(r_asym.breakeven_roi_pct, 0.0)

        # Above 15 EUR pilot clamp: falls back to continuous mode with 0 drag.
        p_big = self._base_params(roi_pct=2.0, stake_eur=25.0, leg1_stake_share=0.45, use_whole_euro_alloc=True)
        r_big = simulate_execution(p_big, n_paths=2_000, seed=20261223)
        self.assertEqual(r_big.whole_euro_drag_eur, 0.0)

    def test_input_validation(self) -> None:
        with self.assertRaises(ValueError):
            simulate_execution(self._base_params(p_cancel_base=1.2), n_paths=100)
        with self.assertRaises(ValueError):
            simulate_execution(self._base_params(stake_eur=0.0), n_paths=100)
        with self.assertRaises(ValueError):
            simulate_execution(self._base_params(), n_paths=0)
        with self.assertRaises(ValueError):
            simulate_execution(self._base_params(leg1_stake_share=1.0), n_paths=100)

    def test_sweep_and_breakeven_table(self) -> None:
        points = sweep_roi_thresholds(
            self._base_params(),
            roi_pcts=(1.0, 2.0, 3.0),
            stakes=(5.0, 10.0),
            cancel_probs=(0.85, 0.95),
            n_paths=1_000,
            seed=20261223,
        )
        self.assertEqual(len(points), 12)
        snap = _make_snapshot()
        rows = compute_pair_breakeven_table(snap, stakes=(10.0, 15.0), n_paths=1_000, seed=20261223)
        self.assertEqual(len(rows), 30)
        for row in rows:
            self.assertNotIn("Stake", row["pair"])
            self.assertNotEqual(row["leg1"], "Synottip")


class TestLegOrder(TelemetryFixtures, unittest.TestCase):
    def test_live_and_unknown_waterfalls_do_not_calibrate_simulation(self) -> None:
        dry, mixed = self._waterfall_snapshots()
        for first, second in (("FortunaSK", "NikeSK"), ("NikeSK", "FortunaSK")):
            with self.subTest(first=first):
                baseline = build_sim_params_for_direction(first, second, dry)
                observed = build_sim_params_for_direction(first, second, mixed)
                self.assertEqual(observed.leg2_hazard_per_sec, baseline.leg2_hazard_per_sec)
                self.assertEqual(observed, baseline)

    def test_only_directed_dry_preparation_calibrates_pre_abort(self) -> None:
        snap = _make_snapshot()
        # A legacy aggregate pools directions and does not establish either rate.
        self.assertEqual(build_sim_params_for_direction("FortunaSK", "NikeSK", snap).p_pre_abort, 0.25)
        directed = {
            "FortunaSK__NikeSK": {"DRY_RUN": {"finished": 10, "dry_run_complete": 9},
                                  "LIVE": {"finished": 30, "hedged": 30}},
            "NikeSK__FortunaSK": {"DRY_RUN": {"finished": 10, "dry_run_complete": 1}},
        }
        snap = replace(snap, failure_breakdown={"by_direction": directed})
        forward = build_sim_params_for_direction("FortunaSK", "NikeSK", snap)
        reverse = build_sim_params_for_direction("NikeSK", "FortunaSK", snap)
        self.assertAlmostEqual(forward.p_pre_abort, 2 / 14)
        self.assertAlmostEqual(reverse.p_pre_abort, 10 / 14)
        # A waterfall is preparation evidence; its rejection rate is not a submit rate.
        self.assertEqual(forward.p_leg2_tech_reject, 0.03)
        self.assertEqual(reverse.p_leg2_tech_reject, 0.03)

    def test_synottip_never_leg1_under_extreme_adversarial_snapshot(self) -> None:
        # Make Synottip 10x faster with 0% odds shift/reject and every partner 10x slower with 50% shift!
        prep_ms = {b: 20_000.0 for b in SK_BOOKMAKERS}
        prep_ms["Synottip"] = 200.0
        shifts = {b: (500, 1000) for b in SK_BOOKMAKERS}
        shifts["Synottip"] = (0, 1000)
        downs = {b: (500, 1000) for b in SK_BOOKMAKERS}
        downs["Synottip"] = (0, 1000)
        rejects = {b: (250, 1000) for b in SK_BOOKMAKERS}
        rejects["Synottip"] = (0, 1000)
        adv_snap = _make_snapshot(
            book_prep_ms=prep_ms,
            book_odds_shift=shifts,
            book_down_rate=downs,
            book_reject=rejects,
            pair_hazard=0.05,
        )

        matrix = build_leg_ordering_matrix(adv_snap, n_paths=2_000, seed=20261223)
        self.assertEqual(len(matrix), 15)

        syn_count = 0
        for decision in matrix:
            self.assertNotIn("Stake", decision.pair)
            has_syn = "Synottip" in decision.pair
            self.assertEqual(decision.hard_constraint_enforced, has_syn)
            if has_syn:
                syn_count += 1
                self.assertNotEqual(decision.recommended_leg1, "Synottip")
                self.assertEqual(decision.recommended_leg2, "Synottip")
                self.assertTrue(decision.recommended.feasible)
                self.assertFalse(decision.reverse.feasible)
                self.assertEqual(decision.reverse.infeasible_reason, "online_cancel_unsupported_leg2_only")
                self.assertEqual(decision.reverse.mean_p_cancel_effective, 0.0)
                self.assertTrue(decision.sensitivity_stable)
        self.assertEqual(syn_count, 5)

    def test_dual_cancellable_pairs_pick_higher_ev_direction(self) -> None:
        # Make NikeSK much faster and far lower odds-move rate than FortunaSK.
        snap = _make_snapshot(
            book_prep_ms={
                **{b: 2500.0 for b in SK_BOOKMAKERS},
                "FortunaSK": 6000.0,
                "NikeSK": 1200.0,
            },
            book_odds_shift={
                **{b: (5, 100) for b in SK_BOOKMAKERS},
                "FortunaSK": (45, 100),
                "NikeSK": (1, 100),
            },
            book_down_rate={
                **{b: (10, 200) for b in SK_BOOKMAKERS},
                "FortunaSK": (90, 200),
                "NikeSK": (2, 200),
            },
        )
        decision = optimize_pair_leg_order("FortunaSK", "NikeSK", snap, n_paths=4_000, seed=20261223)
        self.assertFalse(decision.hard_constraint_enforced)
        self.assertTrue(decision.recommended.feasible)
        self.assertTrue(decision.reverse.feasible)
        self.assertGreaterEqual(decision.recommended.ev_per_submitted_eur, decision.reverse.ev_per_submitted_eur)
        # NikeSK->FortunaSK puts the volatile high-hazard book as Leg 2? Wait:
        # Putting NikeSK as Leg 1 means FortunaSK (volatile) is Leg 2 (worse!).
        # Putting FortunaSK as Leg 1 locks the volatile book first and puts stable NikeSK as Leg 2 (better!).
        self.assertEqual(decision.recommended_leg1, "FortunaSK")
        self.assertEqual(decision.recommended_leg2, "NikeSK")
        self.assertTrue(decision.agrees_with_r16_static)
        self.assertTrue(decision.sensitivity_stable)

        # Flip odds volatility: now FortunaSK is rock-solid and NikeSK drops constantly -> NikeSK goes first!
        snap_flip = _make_snapshot(
            book_prep_ms={
                **{b: 2500.0 for b in SK_BOOKMAKERS},
                "FortunaSK": 2500.0,
                "NikeSK": 2500.0,
            },
            book_odds_shift={
                **{b: (5, 100) for b in SK_BOOKMAKERS},
                "FortunaSK": (0, 200),
                "NikeSK": (100, 200),
            },
            book_down_rate={
                **{b: (10, 200) for b in SK_BOOKMAKERS},
                "FortunaSK": (0, 200),
                "NikeSK": (100, 200),
            },
        )
        dec_flip = optimize_pair_leg_order("FortunaSK", "NikeSK", snap_flip, n_paths=4_000, seed=20261223)
        self.assertEqual(dec_flip.recommended_leg1, "NikeSK")
        self.assertEqual(dec_flip.recommended_leg2, "FortunaSK")
        self.assertFalse(dec_flip.agrees_with_r16_static)
        self.assertGreater(dec_flip.ev_advantage_eur, 0.0)

    def test_matrix_all_15_pairs_no_stake_and_feasible_winner(self) -> None:
        snap = _make_snapshot()
        matrix = build_leg_ordering_matrix(snap, n_paths=2_000, seed=20261223)
        self.assertEqual(len(matrix), 15)
        seen_pairs = {d.pair for d in matrix}
        self.assertEqual(seen_pairs, set(SK_PAIRS_15))
        for d in matrix:
            self.assertNotIn("Stake", d.pair)
            self.assertTrue(d.recommended.feasible)
            self.assertEqual(canonical_pair(d.recommended_leg1, d.recommended_leg2), d.pair)
            if not d.hard_constraint_enforced:
                self.assertGreaterEqual(
                    d.recommended.ev_per_submitted_eur,
                    d.reverse.ev_per_submitted_eur - 1e-5,
                )

    def test_build_sim_params_flips_leg1_stake_share(self) -> None:
        snap = _make_snapshot(avg_w1=0.35)
        p_ab = build_sim_params_for_direction("FortunaSK", "NikeSK", snap)
        p_ba = build_sim_params_for_direction("NikeSK", "FortunaSK", snap)
        self.assertAlmostEqual(p_ab.leg1_stake_share, 0.35, places=9)
        self.assertAlmostEqual(p_ba.leg1_stake_share, 0.65, places=9)
        self.assertGreater(p_ab.odds1, p_ba.odds1)


if __name__ == "__main__":
    unittest.main()
