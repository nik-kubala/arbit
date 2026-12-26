"""EV-optimal leg-ordering matrix across the 15 SK bookmaker pairs.

Enforces the hard structural constraint from ``get_bookmaker_capabilities()``:
any bookmaker with ``online_cancel_supported == False`` (``Synottip``) can
NEVER be Leg 1, regardless of synthetic or empirical latency/odds-move stats.
"""
from __future__ import annotations

import math

from surebet.analytics.ev_simulator import (
    analytical_ev_per_submitted,
    build_sim_params_for_direction,
    expected_unhedged_loss_frac,
    simulate_execution,
)
from surebet.analytics.schemas import (
    LegOrderEvaluation,
    PairLegOrderDecision,
    SK_PAIRS_15,
    SimParams,
    TelemetrySnapshot,
    canonical_pair,
    get_bookmaker_capabilities,
)
from surebet.execution.storno import select_leg_order

_CVAR_PENALTY_WEIGHT = 0.05
_EV_TIE_TOL_EUR = 1e-5
_UTILITY_TIE_TOL_EUR = 1e-6


def _evaluate_direction(
    leg1: str,
    leg2: str,
    snapshot: TelemetrySnapshot,
    *,
    feasible: bool,
    reference_roi_pct: float,
    stake_eur: float,
    p_cancel_base: float,
    p_conditional_active: float,
    rehedge_loss_mean_frac: float,
    p_naked_ride: float,
    n_paths: int,
    seed: int,
) -> tuple[LegOrderEvaluation, SimParams]:
    params = build_sim_params_for_direction(
        leg1,
        leg2,
        snapshot,
        roi_pct=reference_roi_pct,
        stake_eur=stake_eur,
        p_cancel_base=p_cancel_base,
        p_conditional_active=p_conditional_active,
        rehedge_loss_mean_frac=rehedge_loss_mean_frac,
        p_naked_ride=p_naked_ride,
    )
    res = simulate_execution(params, n_paths=n_paths, seed=seed)
    utility = res.ev_per_submitted_eur + _CVAR_PENALTY_WEIGHT * res.cvar_95_eur
    infeasible_reason = None if feasible else "online_cancel_unsupported_leg2_only"
    window_int = (
        int(round(params.leg1_cancel_window_sec))
        if params.leg1_cancel_window_sec is not None
        else None
    )
    ev = LegOrderEvaluation(
        leg1=leg1,
        leg2=leg2,
        feasible=feasible,
        infeasible_reason=infeasible_reason,
        ev_per_submitted_eur=res.ev_per_submitted_eur,
        ev_bps_per_submitted=res.ev_bps_per_submitted,
        cvar_95_eur=res.cvar_95_eur,
        breakeven_roi_pct=res.breakeven_roi_pct,
        analytical_ev_eur=res.analytical_ev_per_submitted_eur,
        analytical_breakeven_roi_pct=res.analytical_breakeven_roi_pct,
        mean_leg2_gap_sec=res.mean_leg2_gap_sec,
        mean_p_leg2_fail=res.mean_p_leg2_fail,
        mean_p_cancel_effective=res.mean_p_cancel_effective,
        leg1_window_sec=window_int,
        leg1_conditional=params.leg1_cancel_conditional,
        leg2_hazard_per_sec=params.leg2_hazard_per_sec,
        risk_adjusted_utility=utility,
    )
    return (ev, params)


def _perturbed_analytical_ev(
    eval_dir: LegOrderEvaluation,
    params: SimParams,
    *,
    p_conditional_active: float,
    hazard_multiplier: float,
) -> float:
    gap = eval_dir.mean_leg2_gap_sec
    eff_hazard = max(0.0, params.leg2_hazard_per_sec * hazard_multiplier)
    p_fail2 = 1.0 - (1.0 - params.p_leg2_tech_reject) * math.exp(-eff_hazard * gap)
    if params.leg1_online_cancel_supported:
        # Preserve empirical deadline-survival ratio from the baseline simulation.
        base_active = params.p_cancel_base * (
            params.p_conditional_active if params.leg1_cancel_conditional else 1.0
        )
        deadline_survival = (
            min(1.0, eval_dir.mean_p_cancel_effective / base_active)
            if base_active > 0.0
            else 1.0
        )
        p_cancel_eff = deadline_survival * params.p_cancel_base * (
            p_conditional_active if params.leg1_cancel_conditional else 1.0
        )
    else:
        p_cancel_eff = 0.0
    l_u = expected_unhedged_loss_frac(
        params.p_naked_ride,
        params.rehedge_loss_mean_frac,
        params.vig_frac,
        params.adverse_edge_frac,
    )
    return analytical_ev_per_submitted(
        params.roi_pct / 100.0,
        params.stake_eur,
        params.leg1_stake_share,
        p_fail2,
        p_cancel_eff,
        params.storno_slippage_frac,
        params.storno_fixed_cost_eur,
        l_u,
    )


def _build_rationale(
    winner: LegOrderEvaluation,
    other: LegOrderEvaluation,
    *,
    hard_constraint_enforced: bool,
    ev_advantage_bps: float,
) -> str:
    if hard_constraint_enforced:
        return (
            f"Hard constraint: {other.leg1} lacks online cancel (LEG2_ONLY); "
            f"{winner.leg1}->{winner.leg2} EV advantage {ev_advantage_bps:+.1f} bps vs counterfactual."
        )
    if abs(winner.ev_per_submitted_eur - other.ev_per_submitted_eur) < _EV_TIE_TOL_EUR:
        return (
            f"Near-tie (|dEV| < 1e-5 EUR); selected {winner.leg1}->{winner.leg2} via "
            f"risk-adjusted utility / R16 static tie-break (CVaR95 {winner.cvar_95_eur:.2f} vs {other.cvar_95_eur:.2f} EUR)."
        )
    drivers: list[str] = []
    if winner.mean_p_leg2_fail < other.mean_p_leg2_fail - 0.02:
        drivers.append(
            f"Leg-2 fail {100.0 * winner.mean_p_leg2_fail:.1f}% vs {100.0 * other.mean_p_leg2_fail:.1f}%"
        )
    if winner.leg1_conditional != other.leg1_conditional:
        if not winner.leg1_conditional:
            drivers.append(f"{winner.leg1} unconditional cancel vs {other.leg1} conditional")
        else:
            drivers.append(f"lower risk outweighs {winner.leg1} conditional cancel")
    if abs(winner.leg2_hazard_per_sec - other.leg2_hazard_per_sec) > 0.002:
        drivers.append(
            f"Leg-2 hazard {winner.leg2_hazard_per_sec:.4f}/s vs {other.leg2_hazard_per_sec:.4f}/s"
        )
    if winner.leg1_window_sec != other.leg1_window_sec:
        w_win = winner.leg1_window_sec or 0
        w_oth = other.leg1_window_sec or 0
        if w_win > w_oth:
            drivers.append(f"cancel window {winner.leg1_window_sec}s vs {other.leg1_window_sec}s")
        elif not drivers:
            drivers.append(f"cancel window {winner.leg1_window_sec}s vs {other.leg1_window_sec}s")
    if abs(winner.mean_leg2_gap_sec - other.mean_leg2_gap_sec) > 0.1:
        drivers.append(
            f"gap {winner.mean_leg2_gap_sec:.2f}s vs {other.mean_leg2_gap_sec:.2f}s"
        )
    if not drivers:
        drivers.append(
            f"p_fail2 {winner.mean_p_leg2_fail:.3f} vs {other.mean_p_leg2_fail:.3f}, "
            f"p_cancel {winner.mean_p_cancel_effective:.3f} vs {other.mean_p_cancel_effective:.3f}"
        )
    return (
        f"{winner.leg1}->{winner.leg2} leads by {ev_advantage_bps:+.1f} bps: "
        + "; ".join(drivers[:2])
        + "."
    )


def optimize_pair_leg_order(
    book_a: str,
    book_b: str,
    snapshot: TelemetrySnapshot,
    *,
    reference_roi_pct: float = 2.0,
    stake_eur: float = 10.0,
    p_cancel_base: float = 0.92,
    p_conditional_active: float = 0.90,
    rehedge_loss_mean_frac: float = 0.10,
    p_naked_ride: float = 0.20,
    n_paths: int = 8_000,
    seed: int = 20261223,
) -> PairLegOrderDecision:
    """Choose the EV-optimal feasible leg order for ``(book_a, book_b)`` under hard storno rules."""
    pair = canonical_pair(book_a, book_b)
    caps = get_bookmaker_capabilities()
    feasible_ab = caps[pair[0]].online_cancel_supported and caps[pair[0]].max_leg_order_role == "EITHER"
    feasible_ba = caps[pair[1]].online_cancel_supported and caps[pair[1]].max_leg_order_role == "EITHER"
    if not feasible_ab and not feasible_ba:
        raise ValueError(
            f"Neither {pair[0]!r} nor {pair[1]!r} supports online cancel; no feasible Leg 1 exists."
        )

    hard_constraint_enforced = not (feasible_ab and feasible_ba)

    eval_ab, params_ab = _evaluate_direction(
        pair[0],
        pair[1],
        snapshot,
        feasible=feasible_ab,
        reference_roi_pct=reference_roi_pct,
        stake_eur=stake_eur,
        p_cancel_base=p_cancel_base,
        p_conditional_active=p_conditional_active,
        rehedge_loss_mean_frac=rehedge_loss_mean_frac,
        p_naked_ride=p_naked_ride,
        n_paths=n_paths,
        seed=seed,
    )
    eval_ba, params_ba = _evaluate_direction(
        pair[1],
        pair[0],
        snapshot,
        feasible=feasible_ba,
        reference_roi_pct=reference_roi_pct,
        stake_eur=stake_eur,
        p_cancel_base=p_cancel_base,
        p_conditional_active=p_conditional_active,
        rehedge_loss_mean_frac=rehedge_loss_mean_frac,
        p_naked_ride=p_naked_ride,
        n_paths=n_paths,
        seed=seed,
    )

    r16_ordered = select_leg_order([{"bookmaker": pair[0]}, {"bookmaker": pair[1]}])
    r16_static_order = (r16_ordered[0].canonical_bookmaker, r16_ordered[1].canonical_bookmaker)

    if feasible_ab and not feasible_ba:
        winner, other = eval_ab, eval_ba
    elif feasible_ba and not feasible_ab:
        winner, other = eval_ba, eval_ab
    else:
        ev_diff = eval_ab.ev_per_submitted_eur - eval_ba.ev_per_submitted_eur
        if abs(ev_diff) >= _EV_TIE_TOL_EUR:
            winner, other = (eval_ab, eval_ba) if ev_diff > 0.0 else (eval_ba, eval_ab)
        else:
            u_diff = eval_ab.risk_adjusted_utility - eval_ba.risk_adjusted_utility
            if abs(u_diff) >= _UTILITY_TIE_TOL_EUR:
                winner, other = (eval_ab, eval_ba) if u_diff > 0.0 else (eval_ba, eval_ab)
            elif r16_static_order == (pair[0], pair[1]):
                winner, other = eval_ab, eval_ba
            else:
                winner, other = eval_ba, eval_ab

    agrees_with_r16 = (winner.leg1, winner.leg2) == r16_static_order
    ev_adv_eur = winner.ev_per_submitted_eur - other.ev_per_submitted_eur
    ev_adv_bps = winner.ev_bps_per_submitted - other.ev_bps_per_submitted

    if hard_constraint_enforced:
        sensitivity_stable = True
    else:
        winner_is_ab = (winner.leg1, winner.leg2) == (pair[0], pair[1])
        sensitivity_stable = True
        for pc_act in (0.80, 0.90, 0.95):
            for h_mult in (0.7, 1.0, 1.3):
                p_ab = _perturbed_analytical_ev(
                    eval_ab, params_ab, p_conditional_active=pc_act, hazard_multiplier=h_mult
                )
                p_ba = _perturbed_analytical_ev(
                    eval_ba, params_ba, p_conditional_active=pc_act, hazard_multiplier=h_mult
                )
                if abs(p_ab - p_ba) < _EV_TIE_TOL_EUR:
                    continue
                if (p_ab > p_ba) != winner_is_ab:
                    sensitivity_stable = False
                    break
            if not sensitivity_stable:
                break

    rationale = _build_rationale(
        winner,
        other,
        hard_constraint_enforced=hard_constraint_enforced,
        ev_advantage_bps=ev_adv_bps,
    )

    return PairLegOrderDecision(
        pair=pair,
        recommended_leg1=winner.leg1,
        recommended_leg2=winner.leg2,
        recommended=winner,
        reverse=other,
        ev_advantage_eur=ev_adv_eur,
        ev_advantage_bps=ev_adv_bps,
        r16_static_order=r16_static_order,
        agrees_with_r16_static=agrees_with_r16,
        hard_constraint_enforced=hard_constraint_enforced,
        sensitivity_stable=sensitivity_stable,
        rationale=rationale,
    )


def build_leg_ordering_matrix(
    snapshot: TelemetrySnapshot,
    *,
    reference_roi_pct: float = 2.0,
    stake_eur: float = 10.0,
    p_cancel_base: float = 0.92,
    p_conditional_active: float = 0.90,
    rehedge_loss_mean_frac: float = 0.10,
    p_naked_ride: float = 0.20,
    n_paths: int = 8_000,
    seed: int = 20261223,
) -> list[PairLegOrderDecision]:
    """Compute optimal feasible leg-ordering decisions for all 15 SK bookmaker pairs."""
    return [
        optimize_pair_leg_order(
            a,
            b,
            snapshot,
            reference_roi_pct=reference_roi_pct,
            stake_eur=stake_eur,
            p_cancel_base=p_cancel_base,
            p_conditional_active=p_conditional_active,
            rehedge_loss_mean_frac=rehedge_loss_mean_frac,
            p_naked_ride=p_naked_ride,
            n_paths=n_paths,
            seed=seed,
        )
        for a, b in SK_PAIRS_15
    ]
