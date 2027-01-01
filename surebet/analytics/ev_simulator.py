"""Deterministic Monte Carlo EV & tail-risk simulator for 2-leg SK execution.

Pure Python stdlib + ``surebet.analytics.schemas`` + read-only
``surebet.execution.{calculator,pilot_engine,storno}``.
Uses Common Random Numbers (CRN) and an exact closed-form bias-calibrated
capped lognormal re-hedge loss model for tight MC/analytical parity.
"""
from __future__ import annotations

import math
import random
from collections.abc import Sequence
from dataclasses import replace
from decimal import Decimal, ROUND_HALF_UP
from fractions import Fraction
from typing import Any

from surebet.analytics.schemas import (
    DEFAULT_CANCEL_LATENCY_SEC,
    DEFAULT_RECHECK_SUBMIT_SEC,
    DEFAULT_SUBMIT_LATENCY_SEC,
    SK_PAIRS_15,
    SimParams,
    SimResult,
    SweepPoint,
    TelemetrySnapshot,
    planning_pair,
    get_bookmaker_capabilities,
    pair_key_str,
)
from surebet.execution.calculator import parse_price_fraction
from surebet.execution.pilot_engine import solve_whole_euro_pilot_stakes
from surebet.execution.pilot_contracts import permits_leg
from surebet.execution.storno import select_leg_order

_SQRT2 = math.sqrt(2.0)
_WHOLE_EURO_HARD_CAP = 15
_MIN_WHOLE_EURO_STAKE = 2
_EXP_CLAMP = 50.0


def _clamp(val: float, low: float, high: float) -> float:
    return max(low, min(high, val))


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / _SQRT2))


def _safe_exp(x: float) -> float:
    return math.exp(_clamp(x, -_EXP_CLAMP, _EXP_CLAMP))


def _calibrate_capped_lognormal_mu(target_mean_frac: float, sigma: float) -> float | None:
    """Solve for ``mu`` such that ``E[min(1, exp(mu + sigma * Z))] == target_mean_frac``.

    Exact closed form for ``Y = exp(mu + sigma * Z)`` with ``Z ~ N(0, 1)``:
        ``E[min(1, Y)] = exp(mu + 0.5 * sigma^2) * Phi((-mu - sigma^2) / sigma) + Phi(mu / sigma)``
    Strictly increasing in ``mu``, solved via bisection to ~1e-13 accuracy.
    Returns ``None`` when the distribution is degenerate (mean <= 0, mean >= 1, or sigma <= 0).
    """
    if target_mean_frac <= 0.0 or target_mean_frac >= 1.0 or sigma <= 0.0:
        return None
    half_s2 = 0.5 * sigma * sigma
    s2 = sigma * sigma
    lo = math.log(target_mean_frac) - half_s2 - 6.0 * sigma - 2.0
    hi = max(6.0 * sigma + 2.0, 2.0)
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        val = (
            _safe_exp(mid + half_s2) * _norm_cdf((-mid - s2) / sigma)
            + _norm_cdf(mid / sigma)
        )
        if val < target_mean_frac:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def _derive_decimal_odds(roi_pct: float, leg1_stake_share: float) -> tuple[Decimal, Decimal]:
    """Derive clean 3-decimal ``Decimal`` odds matching target ROI% and Leg-1 stake share."""
    r = Decimal(str(roi_pct)) / Decimal("100")
    w1 = Decimal(str(leg1_stake_share))
    w2 = Decimal("1") - w1
    o1 = ((Decimal("1") + r) / w1).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
    o2 = ((Decimal("1") + r) / w2).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
    return (o1, o2)


def _validate_prob(name: str, value: float) -> None:
    if not math.isfinite(value) or value < 0.0 or value > 1.0:
        raise ValueError(f"{name} must be finite in [0, 1], got {value!r}")


def _validate_sim_params(params: SimParams, n_paths: int) -> None:
    if isinstance(n_paths, bool) or not isinstance(n_paths, int) or n_paths <= 0:
        raise ValueError(f"n_paths must be a positive integer, got {n_paths!r}")
    if not math.isfinite(params.stake_eur) or params.stake_eur <= 0.0:
        raise ValueError(f"stake_eur must be finite and > 0, got {params.stake_eur!r}")
    if not math.isfinite(params.leg1_stake_share) or not (0.0 < params.leg1_stake_share < 1.0):
        raise ValueError(f"leg1_stake_share must be in (0, 1), got {params.leg1_stake_share!r}")
    if not math.isfinite(params.roi_pct):
        raise ValueError(f"roi_pct must be finite, got {params.roi_pct!r}")
    if not math.isfinite(params.odds1) or params.odds1 <= 1.0:
        raise ValueError(f"odds1 must be finite and > 1.0, got {params.odds1!r}")
    if not math.isfinite(params.leg2_hazard_per_sec) or params.leg2_hazard_per_sec < 0.0:
        raise ValueError(f"leg2_hazard_per_sec must be finite and >= 0, got {params.leg2_hazard_per_sec!r}")
    for fname in (
        "p_pre_abort",
        "p_leg1_reject",
        "p_leg2_tech_reject",
        "p_cancel_base",
        "p_conditional_active",
        "storno_slippage_frac",
        "rehedge_loss_mean_frac",
        "p_naked_ride",
        "vig_frac",
        "adverse_edge_frac",
    ):
        _validate_prob(fname, float(getattr(params, fname)))
    if not math.isfinite(params.storno_fixed_cost_eur) or params.storno_fixed_cost_eur < 0.0:
        raise ValueError(
            f"storno_fixed_cost_eur must be finite and >= 0, got {params.storno_fixed_cost_eur!r}"
        )
    for fname in (
        "leg1_prep_sigma_sec",
        "leg2_prep_sigma_sec",
        "leg1_submit_sigma_sec",
        "leg2_recheck_submit_sigma_sec",
        "leg1_cancel_sigma_sec",
        "rehedge_loss_sigma",
        "cancel_safety_margin_sec",
    ):
        val = float(getattr(params, fname))
        if not math.isfinite(val) or val < 0.0:
            raise ValueError(f"{fname} must be finite and >= 0, got {val!r}")
    if params.leg1_cancel_window_sec is not None and (
        not math.isfinite(params.leg1_cancel_window_sec) or params.leg1_cancel_window_sec < 0.0
    ):
        raise ValueError(
            f"leg1_cancel_window_sec must be None or finite >= 0, got {params.leg1_cancel_window_sec!r}"
        )


def analytical_ev_per_submitted(
    roi_frac: float,
    stake_eur: float,
    leg1_stake_share: float,
    p_leg2_fail: float,
    p_cancel_success: float,
    storno_slippage_frac: float,
    storno_fixed_cost_eur: float,
    unhedged_expected_loss_frac: float,
) -> float:
    """Exact closed-form expected PnL (EUR) per submitted Leg-1 bet."""
    if not math.isfinite(stake_eur) or stake_eur <= 0.0:
        raise ValueError(f"stake_eur must be finite and > 0, got {stake_eur!r}")
    _validate_prob("leg1_stake_share", leg1_stake_share)
    _validate_prob("p_leg2_fail", p_leg2_fail)
    _validate_prob("p_cancel_success", p_cancel_success)
    s1 = stake_eur * leg1_stake_share
    leg2_fail_cost = (
        s1 * (p_cancel_success * storno_slippage_frac + (1.0 - p_cancel_success) * unhedged_expected_loss_frac)
        + p_cancel_success * storno_fixed_cost_eur
    )
    return (1.0 - p_leg2_fail) * stake_eur * roi_frac - p_leg2_fail * leg2_fail_cost


def analytical_breakeven_roi_frac(
    leg1_stake_share: float,
    p_leg2_fail: float,
    p_cancel_success: float,
    storno_slippage_frac: float,
    storno_fixed_cost_eur: float,
    unhedged_expected_loss_frac: float,
    stake_eur: float,
) -> float:
    """Exact closed-form breakeven ROI fraction ``r*`` where analytical EV == 0."""
    if not math.isfinite(stake_eur) or stake_eur <= 0.0:
        raise ValueError(f"stake_eur must be finite and > 0, got {stake_eur!r}")
    _validate_prob("leg1_stake_share", leg1_stake_share)
    _validate_prob("p_leg2_fail", p_leg2_fail)
    _validate_prob("p_cancel_success", p_cancel_success)
    if p_leg2_fail >= 1.0:
        return math.inf
    if p_leg2_fail <= 0.0:
        return 0.0
    cost_ratio = (
        leg1_stake_share
        * (p_cancel_success * storno_slippage_frac + (1.0 - p_cancel_success) * unhedged_expected_loss_frac)
        + p_cancel_success * storno_fixed_cost_eur / stake_eur
    )
    return p_leg2_fail * cost_ratio / (1.0 - p_leg2_fail)


def expected_unhedged_loss_frac(
    p_naked_ride: float,
    rehedge_loss_mean_frac: float,
    vig_frac: float,
    adverse_edge_frac: float,
) -> float:
    """Exact expected unhedged loss fraction matching the MC fallback loss distribution."""
    _validate_prob("p_naked_ride", p_naked_ride)
    return (1.0 - p_naked_ride) * rehedge_loss_mean_frac + p_naked_ride * (vig_frac + adverse_edge_frac)


def _whole_euro_breakeven_roi_pct(
    params: SimParams,
    cap_eur: int,
    p_leg2_fail: float,
    p_cancel_eff: float,
    unhedged_loss_frac: float,
) -> float:
    """Deterministic step-function breakeven ROI% using exact ``solve_whole_euro_pilot_stakes``."""
    if p_leg2_fail >= 1.0:
        return math.inf

    def _ev_at(roi_pct: float) -> float | None:
        o1, o2 = _derive_decimal_odds(roi_pct, params.leg1_stake_share)
        sol = solve_whole_euro_pilot_stakes(o1, o2, max_stake_eur=cap_eur)
        if sol is None:
            return None
        s1_c, _s2_c, worst_net_c, _ = sol
        s1 = s1_c / 100.0
        hedged_profit = worst_net_c / 100.0
        fail_cost = (
            s1 * (p_cancel_eff * params.storno_slippage_frac + (1.0 - p_cancel_eff) * unhedged_loss_frac)
            + p_cancel_eff * params.storno_fixed_cost_eur
        )
        return (1.0 - p_leg2_fail) * hedged_profit - p_leg2_fail * fail_cost

    # Coarse scan handles discrete whole-euro allocation jumps cleanly.
    prev_r = 0.0
    for step in range(1, 201):  # 0.25% .. 50.0%
        r = step * 0.25
        ev = _ev_at(r)
        if ev is not None and ev >= 0.0:
            lo = prev_r
            hi = r
            for _ in range(12):
                mid = 0.5 * (lo + hi)
                ev_mid = _ev_at(mid)
                if ev_mid is not None and ev_mid >= 0.0:
                    hi = mid
                else:
                    lo = mid
            return hi
        prev_r = r
    return math.inf


def simulate_execution(
    params: SimParams,
    *,
    n_paths: int = 10_000,
    seed: int = 20261223,
) -> SimResult:
    """Run deterministic CRN Monte Carlo simulation for sequential 2-leg execution."""
    _validate_sim_params(params, n_paths)
    rng = random.Random(seed)

    roi_frac = params.roi_pct / 100.0
    use_discrete = bool(
        params.use_whole_euro_alloc
        and params.stake_eur >= _MIN_WHOLE_EURO_STAKE
        and params.stake_eur <= _WHOLE_EURO_HARD_CAP
    )

    alloc_feasible = True
    whole_euro_drag_eur = 0.0
    cap_eur = 0
    if use_discrete:
        cap_eur = max(
            _MIN_WHOLE_EURO_STAKE,
            min(int(round(params.stake_eur)), int(params.max_stake_eur), _WHOLE_EURO_HARD_CAP),
        )
        o1_dec, o2_dec = _derive_decimal_odds(params.roi_pct, params.leg1_stake_share)
        f1 = parse_price_fraction(o1_dec)
        f2 = parse_price_fraction(o2_dec)
        if f1 is not None and f2 is not None:
            inv_sum = Fraction(1, 1) / f1 + Fraction(1, 1) / f2
            if inv_sum < 1:
                continuous_hedged_profit = cap_eur * float(Fraction(1, 1) / inv_sum - Fraction(1, 1))
            else:
                continuous_hedged_profit = max(0.0, params.stake_eur * roi_frac)
        else:
            continuous_hedged_profit = max(0.0, params.stake_eur * roi_frac)

        sol = solve_whole_euro_pilot_stakes(o1_dec, o2_dec, max_stake_eur=cap_eur)
        if sol is not None:
            s1_c, _s2_c, worst_net_c, _ = sol
            s1 = s1_c / 100.0
            hedged_pnl = worst_net_c / 100.0
            whole_euro_drag_eur = max(0.0, continuous_hedged_profit - hedged_pnl)
        else:
            alloc_feasible = False
            s1 = 0.0
            hedged_pnl = 0.0
            whole_euro_drag_eur = max(0.0, continuous_hedged_profit)
    else:
        s1 = params.stake_eur * params.leg1_stake_share
        hedged_pnl = params.stake_eur * roi_frac

    storno_ok_pnl = -params.storno_slippage_frac * s1 - params.storno_fixed_cost_eur
    p_cancel_active = params.p_cancel_base * (
        params.p_conditional_active if params.leg1_cancel_conditional else 1.0
    )
    cancel_deadline = (
        params.leg1_cancel_window_sec - params.cancel_safety_margin_sec
        if params.leg1_cancel_window_sec is not None
        else None
    )

    rehedge_mu = _calibrate_capped_lognormal_mu(params.rehedge_loss_mean_frac, params.rehedge_loss_sigma)
    q1 = _clamp((1.0 - params.vig_frac - params.adverse_edge_frac) / params.odds1, 0.05, 0.95)
    naked_win_pnl = s1 * (params.odds1 - 1.0)
    naked_lose_pnl = -s1

    p_pre_abort = params.p_pre_abort
    p_leg1_reject = params.p_leg1_reject
    p_leg2_tech_reject = params.p_leg2_tech_reject
    one_minus_tech_reject = 1.0 - p_leg2_tech_reject
    hazard = params.leg2_hazard_per_sec
    online_cancel = bool(params.leg1_online_cancel_supported)

    mu_sub1 = params.leg1_submit_mu_sec
    sig_sub1 = params.leg1_submit_sigma_sec
    mu_recheck2 = params.leg2_recheck_submit_mu_sec
    sig_recheck2 = params.leg2_recheck_submit_sigma_sec
    mu_cancel = params.leg1_cancel_mu_sec
    sig_cancel = params.leg1_cancel_sigma_sec
    rehedge_mean_frac = params.rehedge_loss_mean_frac
    rehedge_sigma = params.rehedge_loss_sigma
    p_naked_ride = params.p_naked_ride

    submitted_pnls: list[float] = []
    sum_gap = 0.0
    sum_p_fail2 = 0.0
    sum_p_fail2_x_cancel = 0.0
    n_hedged = 0
    n_storno_ok = 0
    n_unhedged = 0
    n_profit = 0
    n_loss = 0

    gauss = rng.gauss
    rand = rng.random

    for _ in range(n_paths):
        # Unconditional fixed draw sequence per path for variance-reduced CRN.
        _z_prep1 = gauss(0.0, 1.0)
        _z_prep2 = gauss(0.0, 1.0)
        u_pre_abort = rand()
        u_leg1_reject = rand()
        z_sub1 = gauss(0.0, 1.0)
        z_recheck2 = gauss(0.0, 1.0)
        z_cancel1 = gauss(0.0, 1.0)
        u_leg2_fail = rand()
        u_cancel_ok = rand()
        u_unhedged_mode = rand()
        z_rehedge_loss = gauss(0.0, 1.0)
        u_naked_win = rand()

        if u_pre_abort < p_pre_abort or u_leg1_reject < p_leg1_reject:
            continue

        dt = _safe_exp(mu_sub1 + sig_sub1 * z_sub1) + _safe_exp(mu_recheck2 + sig_recheck2 * z_recheck2)
        p_fail2 = 1.0 - one_minus_tech_reject * _safe_exp(-hazard * dt)
        sum_gap += dt
        sum_p_fail2 += p_fail2

        if online_cancel:
            t_cancel = _safe_exp(mu_cancel + sig_cancel * z_cancel1)
            within_window = cancel_deadline is None or (dt + t_cancel <= cancel_deadline)
            p_eff = p_cancel_active if within_window else 0.0
        else:
            p_eff = 0.0
        sum_p_fail2_x_cancel += p_fail2 * p_eff

        if not alloc_feasible:
            submitted_pnls.append(0.0)
            continue

        if u_leg2_fail >= p_fail2:
            pnl = hedged_pnl
            n_hedged += 1
        else:
            if p_eff > 0.0 and u_cancel_ok < p_eff:
                pnl = storno_ok_pnl
                n_storno_ok += 1
            else:
                n_unhedged += 1
                if u_unhedged_mode < 1.0 - p_naked_ride:
                    if rehedge_mu is not None:
                        loss_frac = min(1.0, _safe_exp(rehedge_mu + rehedge_sigma * z_rehedge_loss))
                    elif rehedge_mean_frac <= 0.0:
                        loss_frac = 0.0
                    elif rehedge_mean_frac >= 1.0:
                        loss_frac = 1.0
                    else:
                        loss_frac = rehedge_mean_frac
                    pnl = -s1 * loss_frac
                else:
                    pnl = naked_win_pnl if u_naked_win < q1 else naked_lose_pnl

        submitted_pnls.append(pnl)
        if pnl > 0.0:
            n_profit += 1
        elif pnl < 0.0:
            n_loss += 1

    l_u = expected_unhedged_loss_frac(
        params.p_naked_ride,
        params.rehedge_loss_mean_frac,
        params.vig_frac,
        params.adverse_edge_frac,
    )

    m = len(submitted_pnls)
    if m == 0:
        p_eff_fallback = p_cancel_active if online_cancel else 0.0
        a_ev = analytical_ev_per_submitted(
            roi_frac,
            params.stake_eur,
            params.leg1_stake_share,
            p_leg2_tech_reject,
            p_eff_fallback,
            params.storno_slippage_frac,
            params.storno_fixed_cost_eur,
            l_u,
        )
        a_be_pct = 100.0 * analytical_breakeven_roi_frac(
            params.leg1_stake_share,
            p_leg2_tech_reject,
            p_eff_fallback,
            params.storno_slippage_frac,
            params.storno_fixed_cost_eur,
            l_u,
            params.stake_eur,
        )
        return SimResult(
            n_paths=n_paths,
            seed=seed,
            roi_pct=params.roi_pct,
            stake_eur=params.stake_eur,
            ev_per_attempt_eur=0.0,
            ev_per_submitted_eur=0.0,
            ev_bps_per_submitted=0.0,
            std_per_submitted_eur=0.0,
            se_ev_eur=0.0,
            sharpe_per_submitted=0.0,
            var_95_eur=0.0,
            cvar_95_eur=0.0,
            cvar_99_eur=0.0,
            worst_case_eur=0.0,
            p_profit=0.0,
            p_loss=0.0,
            p_hedged=0.0,
            p_storno_ok=0.0,
            p_unhedged=0.0,
            mean_leg2_gap_sec=0.0,
            mean_p_leg2_fail=0.0,
            mean_p_cancel_effective=0.0,
            breakeven_roi_pct=a_be_pct,
            analytical_ev_per_submitted_eur=a_ev,
            analytical_breakeven_roi_pct=a_be_pct,
            whole_euro_drag_eur=whole_euro_drag_eur,
        )

    total_pnl = math.fsum(submitted_pnls)
    ev_sub = total_pnl / m
    ev_att = total_pnl / n_paths
    ev_bps = (ev_sub / params.stake_eur) * 10_000.0

    if m > 1:
        var_sub = math.fsum((x - ev_sub) ** 2 for x in submitted_pnls) / (m - 1)
        std_sub = math.sqrt(var_sub)
    else:
        std_sub = 0.0
    se_ev = std_sub / math.sqrt(m)
    sharpe = (ev_sub / std_sub) if std_sub > 0.0 else 0.0

    s_pnls = sorted(submitted_pnls)
    k95 = max(1, math.floor(0.05 * m))
    k99 = max(1, math.floor(0.01 * m))
    worst_case = s_pnls[0]
    cvar_99 = math.fsum(s_pnls[:k99]) / k99
    cvar_95 = math.fsum(s_pnls[:k95]) / k95
    var_95 = s_pnls[k95 - 1]

    mean_gap = sum_gap / m
    mean_p_fail2 = sum_p_fail2 / m
    mean_p_cancel_eff = (
        (sum_p_fail2_x_cancel / sum_p_fail2)
        if sum_p_fail2 > 0.0
        else (p_cancel_active if online_cancel else 0.0)
    )

    a_ev = analytical_ev_per_submitted(
        roi_frac,
        params.stake_eur,
        params.leg1_stake_share,
        mean_p_fail2,
        mean_p_cancel_eff,
        params.storno_slippage_frac,
        params.storno_fixed_cost_eur,
        l_u,
    )
    a_be_pct = 100.0 * analytical_breakeven_roi_frac(
        params.leg1_stake_share,
        mean_p_fail2,
        mean_p_cancel_eff,
        params.storno_slippage_frac,
        params.storno_fixed_cost_eur,
        l_u,
        params.stake_eur,
    )

    if use_discrete:
        be_pct = _whole_euro_breakeven_roi_pct(params, cap_eur, mean_p_fail2, mean_p_cancel_eff, l_u)
    else:
        be_pct = a_be_pct

    return SimResult(
        n_paths=n_paths,
        seed=seed,
        roi_pct=params.roi_pct,
        stake_eur=params.stake_eur,
        ev_per_attempt_eur=ev_att,
        ev_per_submitted_eur=ev_sub,
        ev_bps_per_submitted=ev_bps,
        std_per_submitted_eur=std_sub,
        se_ev_eur=se_ev,
        sharpe_per_submitted=sharpe,
        var_95_eur=var_95,
        cvar_95_eur=cvar_95,
        cvar_99_eur=cvar_99,
        worst_case_eur=worst_case,
        p_profit=n_profit / m,
        p_loss=n_loss / m,
        p_hedged=n_hedged / m,
        p_storno_ok=n_storno_ok / m,
        p_unhedged=n_unhedged / m,
        mean_leg2_gap_sec=mean_gap,
        mean_p_leg2_fail=mean_p_fail2,
        mean_p_cancel_effective=mean_p_cancel_eff,
        breakeven_roi_pct=be_pct,
        analytical_ev_per_submitted_eur=a_ev,
        analytical_breakeven_roi_pct=a_be_pct,
        whole_euro_drag_eur=whole_euro_drag_eur,
    )


def _profile_median_ms(snapshot: TelemetrySnapshot, book: str) -> float | None:
    prof = snapshot.bookmaker_latencies.get(book)
    if prof is None:
        return None
    if prof.warm_ready_prep_ms.p50 is not None and prof.warm_ready_prep_ms.p50 > 0.0:
        return prof.warm_ready_prep_ms.p50
    if prof.warm_all_prep_ms.p50 is not None and prof.warm_all_prep_ms.p50 > 0.0:
        return prof.warm_all_prep_ms.p50
    return _safe_exp(prof.lognormal_mu_sec) * 1000.0


def _median_of(values: list[float], default: float) -> float:
    if not values:
        return default
    s = sorted(values)
    mid = len(s) // 2
    if len(s) % 2 == 1:
        return s[mid]
    return 0.5 * (s[mid - 1] + s[mid])


def _lognormal_mu_from_mean(mean_sec: float, sigma: float) -> float:
    return math.log(max(1e-3, mean_sec)) - 0.5 * sigma * sigma


def _bookmaker_hazard_per_sec(snapshot: TelemetrySnapshot, book: str, pair_hazard: float) -> float:
    """Blend pair lifespan hazard with Beta(1, 20)-smoothed bookmaker odds-shift posterior.

    Prior mean is ``1 / 21 ~= 0.0476`` over a 4 s sequential gap reference horizon,
    corresponding to ``-ln(1 - 1/21) / 4 ~= 0.0122 / s`` (matching ``SimParams`` default).
    Result is deterministically bounded to ``[0.001, 0.25]`` per second.
    """
    prof = snapshot.bookmaker_latencies.get(book)
    if prof is not None:
        n_shift = max(0, prof.odds_shifted_rate.n)
        k_shift = _clamp(float(prof.odds_shifted_rate.k), 0.0, float(n_shift))
        n_down = max(0, prof.arb_history_odds_down_rate.n)
        k_down = _clamp(float(prof.arb_history_odds_down_rate.k), 0.0, float(n_down))

        p_shift_post = (1.0 + k_shift) / (21.0 + n_shift)
        p_down_post = (1.0 + k_down) / (21.0 + n_down)
        if n_shift > 0 and n_down > 0:
            p_move = 0.6 * p_shift_post + 0.4 * p_down_post
        elif n_shift > 0:
            p_move = p_shift_post
        elif n_down > 0:
            p_move = p_down_post
        else:
            p_move = 1.0 / 21.0
    else:
        p_move = 1.0 / 21.0

    book_h = -math.log(max(1e-6, 1.0 - min(0.95, p_move))) / 4.0
    return _clamp(0.5 * pair_hazard + 0.5 * book_h, 0.001, 0.25)


def build_sim_params_for_direction(
    leg1: str,
    leg2: str,
    snapshot: TelemetrySnapshot,
    *,
    roi_pct: float = 2.0,
    stake_eur: float = 10.0,
    p_cancel_base: float = 0.92,
    p_conditional_active: float = 0.90,
    storno_slippage_frac: float = 0.0,
    storno_fixed_cost_eur: float = 0.0,
    rehedge_loss_mean_frac: float = 0.10,
    p_naked_ride: float = 0.20,
    use_whole_euro_alloc: bool = False,
    leg2_hazard_multiplier: float = 1.0,
) -> SimParams:
    """Scenario only. Preparation is directional; submit rates and costs are assumptions.

    Neither a DRY completion nor a waterfall rejection is a provider receipt.
    Legacy pooled observations cannot calibrate either direction. A simulated
    profit (including default zero slippage) is never an L7 net certificate.
    """
    pair = planning_pair(leg1, leg2)
    caps = get_bookmaker_capabilities()
    cap1 = caps[leg1]

    prof1 = snapshot.bookmaker_latencies.get(leg1)
    prof2 = snapshot.bookmaker_latencies.get(leg2)
    pstats = snapshot.pair_stats.get(pair)

    leg1_prep_mu = prof1.lognormal_mu_sec if prof1 is not None else 0.85
    leg1_prep_sig = _clamp(prof1.lognormal_sigma_sec, 0.05, 1.5) if prof1 is not None else 0.35
    leg2_prep_mu = prof2.lognormal_mu_sec if prof2 is not None else 0.85
    leg2_prep_sig = _clamp(prof2.lognormal_sigma_sec, 0.05, 1.5) if prof2 is not None else 0.35

    all_meds = [
        m for b in snapshot.bookmaker_latencies if (m := _profile_median_ms(snapshot, b)) is not None
    ]
    ref_med_ms = _median_of(all_meds, 2500.0)
    med1 = _profile_median_ms(snapshot, leg1)
    med2 = _profile_median_ms(snapshot, leg2)
    ratio1 = _clamp(med1 / ref_med_ms, 0.5, 2.0) if med1 is not None and ref_med_ms > 0.0 else 1.0
    ratio2 = _clamp(med2 / ref_med_ms, 0.5, 2.0) if med2 is not None and ref_med_ms > 0.0 else 1.0

    sub1_base = prof1.submit_latency_sec_param if prof1 is not None else DEFAULT_SUBMIT_LATENCY_SEC
    recheck2_base = prof2.recheck_submit_sec_param if prof2 is not None else DEFAULT_RECHECK_SUBMIT_SEC
    cancel1_base = prof1.cancel_latency_sec_param if prof1 is not None else DEFAULT_CANCEL_LATENCY_SEC

    sub1_mean = _clamp(sub1_base * ratio1, 0.7, 2.2)
    recheck2_mean = _clamp(recheck2_base * ratio2, 0.7, 2.2)
    cancel1_mean = _clamp(cancel1_base * ratio1, 0.7, 2.2)

    sub1_sig = 0.25
    recheck2_sig = 0.25
    cancel1_sig = 0.30

    # No supported survival ratio means a stress scenario, including for
    # legacy snapshots whose numeric field held a silent prior of 0.012.
    if pstats is None or pstats.cond_survive_leg2_gap is None or not pstats.hazard_per_sec > 0.0:
        base_h2 = 0.25
    else:
        base_h2 = _bookmaker_hazard_per_sec(snapshot, leg2, pstats.hazard_per_sec)
    leg2_hazard = _clamp(base_h2 * max(0.0, leg2_hazard_multiplier), 0.001, 0.25)

    directed = snapshot.failure_breakdown.get("by_direction", {}).get(f"{leg1}__{leg2}", {})
    dry = directed.get("DRY_RUN", {})
    n_att, done = dry.get("finished"), dry.get("dry_run_complete", 0)
    p_pre_abort = 0.25
    if type(n_att) is int and type(done) is int and 0 <= done <= n_att:
        p_pre_abort = _clamp((1.0 + n_att - done) / (4.0 + n_att), 0.02, 0.85)
    if pstats is not None:
        raw_w1 = pstats.avg_leg1_stake_share if leg1 == pair[0] else (1.0 - pstats.avg_leg1_stake_share)
        w1 = _clamp(raw_w1, 0.05, 0.95)
    else:
        w1 = 0.5

    odds1 = max(1.01, (1.0 + roi_pct / 100.0) / w1)

    return SimParams(
        leg1_bookmaker=leg1,
        leg2_bookmaker=leg2,
        roi_pct=float(roi_pct),
        stake_eur=float(stake_eur),
        leg1_stake_share=w1,
        odds1=odds1,
        leg1_prep_mu_sec=leg1_prep_mu,
        leg1_prep_sigma_sec=leg1_prep_sig,
        leg2_prep_mu_sec=leg2_prep_mu,
        leg2_prep_sigma_sec=leg2_prep_sig,
        leg1_submit_mu_sec=_lognormal_mu_from_mean(sub1_mean, sub1_sig),
        leg1_submit_sigma_sec=sub1_sig,
        leg2_recheck_submit_mu_sec=_lognormal_mu_from_mean(recheck2_mean, recheck2_sig),
        leg2_recheck_submit_sigma_sec=recheck2_sig,
        leg1_cancel_mu_sec=_lognormal_mu_from_mean(cancel1_mean, cancel1_sig),
        leg1_cancel_sigma_sec=cancel1_sig,
        p_pre_abort=p_pre_abort,
        p_leg1_reject=0.05,
        p_leg2_tech_reject=0.03,
        leg2_hazard_per_sec=leg2_hazard,
        leg1_online_cancel_supported=cap1.online_cancel_supported,
        leg1_cancel_window_sec=(
            float(cap1.effective_window_sec) if cap1.effective_window_sec is not None else None
        ),
        leg1_cancel_conditional=cap1.cancel_conditional,
        p_cancel_base=float(p_cancel_base),
        p_conditional_active=float(p_conditional_active),
        storno_slippage_frac=float(storno_slippage_frac),
        storno_fixed_cost_eur=float(storno_fixed_cost_eur),
        rehedge_loss_mean_frac=float(rehedge_loss_mean_frac),
        p_naked_ride=float(p_naked_ride),
        use_whole_euro_alloc=bool(use_whole_euro_alloc),
    )


def sweep_roi_thresholds(
    base_params: SimParams,
    *,
    roi_pcts: Sequence[float] = (0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0),
    stakes: Sequence[float] = (5.0, 10.0, 15.0),
    cancel_probs: Sequence[float] = (0.75, 0.85, 0.90, 0.95, 0.98),
    n_paths: int = 10_000,
    seed: int = 20261223,
) -> list[SweepPoint]:
    """Sweep ROI% x stake x cancel-reliability grid using identical CRN seed."""
    out: list[SweepPoint] = []
    w1 = base_params.leg1_stake_share
    for stake_eur in stakes:
        for p_cancel in cancel_probs:
            for roi_pct in roi_pcts:
                odds1 = max(1.01, (1.0 + roi_pct / 100.0) / w1)
                params = replace(
                    base_params,
                    roi_pct=float(roi_pct),
                    stake_eur=float(stake_eur),
                    p_cancel_base=float(p_cancel),
                    odds1=odds1,
                )
                res = simulate_execution(params, n_paths=n_paths, seed=seed)
                out.append(
                    SweepPoint(
                        roi_pct=float(roi_pct),
                        stake_eur=float(stake_eur),
                        p_cancel_base=float(p_cancel),
                        ev_per_submitted_eur=res.ev_per_submitted_eur,
                        ev_bps_per_submitted=res.ev_bps_per_submitted,
                        ev_per_attempt_eur=res.ev_per_attempt_eur,
                        cvar_95_eur=res.cvar_95_eur,
                        var_95_eur=res.var_95_eur,
                        sharpe_per_submitted=res.sharpe_per_submitted,
                        breakeven_roi_pct=res.breakeven_roi_pct,
                        p_unhedged=res.p_unhedged,
                        whole_euro_drag_eur=res.whole_euro_drag_eur,
                    )
                )
    return out


def compute_pair_breakeven_table(
    snapshot: TelemetrySnapshot,
    *,
    stakes: Sequence[float] = (10.0, 15.0),
    p_cancel_base: float = 0.92,
    p_conditional_active: float = 0.90,
    reference_roi_pct: float = 2.0,
    ordered_pairs: Sequence[tuple[str, str]] | None = None,
    use_whole_euro_alloc: bool = False,
    n_paths: int = 10_000,
    seed: int = 20261223,
) -> list[dict[str, Any]]:
    """Compute breakeven ROI and EV metrics for approved SK pairs."""
    if ordered_pairs is None:
        pairs_to_run: list[tuple[str, str]] = []
        for a, b in SK_PAIRS_15:
            ordered = select_leg_order([{"bookmaker": a}, {"bookmaker": b}])
            pairs_to_run.append((ordered[0].canonical_bookmaker, ordered[1].canonical_bookmaker))
    else:
        pairs_to_run = [(leg1, leg2) for leg1, leg2 in ordered_pairs]

    rows: list[dict[str, Any]] = []
    for leg1, leg2 in pairs_to_run:
        pair = planning_pair(leg1, leg2)
        if not permits_leg(leg1, first=True) or not permits_leg(leg2, first=False):
            raise ValueError("Requested leg order is not permitted")
        for stake_eur in stakes:
            params = build_sim_params_for_direction(
                leg1,
                leg2,
                snapshot,
                roi_pct=reference_roi_pct,
                stake_eur=stake_eur,
                p_cancel_base=p_cancel_base,
                p_conditional_active=p_conditional_active,
                use_whole_euro_alloc=use_whole_euro_alloc,
            )
            res = simulate_execution(params, n_paths=n_paths, seed=seed)
            rows.append(
                {
                    "pair": list(pair),
                    "pair_key": pair_key_str(pair),
                    "leg1": leg1,
                    "leg2": leg2,
                    "stake_eur": float(stake_eur),
                    "reference_roi_pct": float(reference_roi_pct),
                    "breakeven_roi_pct": res.breakeven_roi_pct,
                    "analytical_breakeven_roi_pct": res.analytical_breakeven_roi_pct,
                    "ev_per_submitted_eur": res.ev_per_submitted_eur,
                    "ev_bps_per_submitted": res.ev_bps_per_submitted,
                    "ev_per_attempt_eur": res.ev_per_attempt_eur,
                    "cvar_95_eur": res.cvar_95_eur,
                    "var_95_eur": res.var_95_eur,
                    "p_hedged": res.p_hedged,
                    "p_storno_ok": res.p_storno_ok,
                    "p_unhedged": res.p_unhedged,
                    "mean_leg2_gap_sec": res.mean_leg2_gap_sec,
                    "mean_p_leg2_fail": res.mean_p_leg2_fail,
                    "mean_p_cancel_effective": res.mean_p_cancel_effective,
                    "leg1_online_cancel_supported": params.leg1_online_cancel_supported,
                    "leg1_cancel_window_sec": params.leg1_cancel_window_sec,
                    "leg1_cancel_conditional": params.leg1_cancel_conditional,
                    "leg2_hazard_per_sec": params.leg2_hazard_per_sec,
                    "p_cancel_base": float(p_cancel_base),
                    "p_conditional_active": float(p_conditional_active),
                    "whole_euro_drag_eur": res.whole_euro_drag_eur,
                }
            )
    return rows
