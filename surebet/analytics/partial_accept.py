"""Closed-form continuous and discrete whole-euro PARTIAL_ACCEPT policy solver.

Determines when a partial fill (fraction ``alpha`` of planned Leg 1 stake)
should be hedged via Leg 2 vs immediately cancelled (storno) on Leg 1.
Uses exact rational/integer-cent arithmetic from ``surebet.execution.calculator``
for whole-euro discrete decisions, plus Common-Random-Numbers Monte Carlo
dominance verification across ``ALWAYS_STORNO``, ``ALWAYS_HEDGE``, and
``THRESHOLD_POLICY``.

Pure Python stdlib + ``surebet.analytics.schemas`` + read-only
``surebet.execution.calculator``.
"""
from __future__ import annotations

import math
import random
from decimal import Decimal
from fractions import Fraction

from surebet.analytics.schemas import (
    PartialAcceptDecision,
    PartialAcceptParams,
    PartialAcceptPolicy,
    PartialAcceptVerification,
    TelemetrySnapshot,
)
from surebet.execution.calculator import (
    CapSpec,
    fit_fixed,
    parse_price_fraction,
    worst_net_cents,
)


def _validate_odds(params: PartialAcceptParams) -> tuple[Fraction, Fraction]:
    f_o1 = parse_price_fraction(params.odds1)
    f_o2 = parse_price_fraction(params.odds2)
    if f_o1 is None or f_o2 is None:
        raise ValueError(
            f"Invalid odds in PartialAcceptParams: odds1={params.odds1!r}, odds2={params.odds2!r}"
        )
    return f_o1, f_o2


def _validate_prob(value: float, name: str) -> float:
    v = float(value)
    if not math.isfinite(v) or v < 0.0 or v > 1.0:
        raise ValueError(f"{name} must be finite in [0, 1], got {value!r}")
    return v


def _validate_nonneg(value: float, name: str) -> float:
    v = float(value)
    if not math.isfinite(v) or v < 0.0:
        raise ValueError(f"{name} must be finite and >= 0, got {value!r}")
    return v


def _validate_params(params: PartialAcceptParams) -> tuple[Fraction, Fraction]:
    f_o1, f_o2 = _validate_odds(params)
    s1 = float(params.planned_leg1_eur)
    if not math.isfinite(s1) or s1 <= 0.0:
        raise ValueError(f"planned_leg1_eur must be finite and > 0, got {params.planned_leg1_eur!r}")
    _validate_nonneg(params.planned_leg2_eur, "planned_leg2_eur")
    _validate_nonneg(params.min_leg2_stake_eur, "min_leg2_stake_eur")
    _validate_nonneg(params.max_total_exposure_eur, "max_total_exposure_eur")
    _validate_nonneg(params.max_leg2_exposure_eur, "max_leg2_exposure_eur")
    _validate_prob(params.p_leg2_fail, "p_leg2_fail")
    _validate_prob(params.p_cancel_immediate, "p_cancel_immediate")
    _validate_prob(params.p_cancel_after_leg2, "p_cancel_after_leg2")
    _validate_nonneg(params.storno_slippage_frac, "storno_slippage_frac")
    _validate_nonneg(params.storno_fixed_cost_eur, "storno_fixed_cost_eur")
    _validate_nonneg(params.leg2_submit_cost_eur, "leg2_submit_cost_eur")
    _validate_nonneg(params.unhedged_expected_loss_frac, "unhedged_expected_loss_frac")
    return f_o1, f_o2


def _effective_cancel_probs(params: PartialAcceptParams) -> tuple[float, float]:
    if not params.leg1_online_cancel_supported:
        return 0.0, 0.0
    return float(params.p_cancel_immediate), float(params.p_cancel_after_leg2)


def _loss_fractions(params: PartialAcceptParams) -> tuple[float, float]:
    p_c0, p_c1 = _effective_cancel_probs(params)
    c_s = float(params.storno_slippage_frac)
    l_u = float(params.unhedged_expected_loss_frac)
    l0 = p_c0 * c_s + (1.0 - p_c0) * l_u
    l1 = p_c1 * c_s + (1.0 - p_c1) * l_u
    return l0, l1


def _eur_to_cents_ceil(value: float) -> int:
    frac = Fraction(Decimal(str(float(value))))
    return math.ceil(frac * 100)


def _eur_to_cents_floor(value: float) -> int:
    frac = Fraction(Decimal(str(float(value))))
    return math.floor(frac * 100)


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _fit_leg2_cents(
    s1_cents: int,
    f_o1: Fraction,
    f_o2: Fraction,
    params: PartialAcceptParams,
    *,
    max_leg2_cents: int,
    max_total_cents: int,
) -> int:
    """Compute optimal Leg 2 stake in cents within exposure caps."""
    if max_leg2_cents <= 0 or s1_cents >= max_total_cents:
        return 0

    if params.whole_euro_leg2:
        cap = CapSpec(
            leg_cap_euros=max_leg2_cents // 100,
            total_cap_cents=max_total_cents,
            total_cap_euros=max_total_cents // 100,
        )
        _, s2_cents = fit_fixed(0, s1_cents, (f_o1, f_o2), cap)
        return s2_cents

    max_allowed = min(max_leg2_cents, max_total_cents - s1_cents)
    if max_allowed < 1:
        return 0
    exact = (Fraction(s1_cents) * f_o1) / f_o2
    raw_cands = [math.floor(exact), math.ceil(exact), 1, max_allowed]
    seen: set[int] = set()
    best_c = 0
    best_w: int | None = None
    best_dist: Fraction | None = None
    for cand in raw_cands:
        c = max(1, min(max_allowed, cand))
        if c in seen:
            continue
        seen.add(c)
        w = worst_net_cents(s1_cents, f_o1, c, f_o2)
        if w is None:
            continue
        dist = abs(Fraction(c) - exact)
        if best_w is None or w > best_w or (w == best_w and best_dist is not None and dist < best_dist):
            best_c = c
            best_w = w
            best_dist = dist
    return best_c


def _worst_loss_storno(s1_eur: float, params: PartialAcceptParams) -> float:
    p_c0, _ = _effective_cancel_probs(params)
    c_s = float(params.storno_slippage_frac)
    c_fixed = float(params.storno_fixed_cost_eur)
    if p_c0 >= 1.0:
        return -(s1_eur * c_s + c_fixed)
    return -s1_eur - c_fixed


def _worst_loss_post_leg2_fail(s1_eur: float, params: PartialAcceptParams) -> float:
    _, p_c1 = _effective_cancel_probs(params)
    c_s = float(params.storno_slippage_frac)
    c_fixed = float(params.storno_fixed_cost_eur)
    c_sub2 = float(params.leg2_submit_cost_eur)
    if p_c1 >= 1.0:
        return -(s1_eur * c_s + c_fixed + c_sub2)
    return -s1_eur - c_fixed - c_sub2


def eval_storno_ev(alpha: float, params: PartialAcceptParams) -> float:
    """Continuous closed-form EV of immediate Leg 1 storno at accepted fraction ``alpha``."""
    _validate_params(params)
    a = float(alpha)
    if not math.isfinite(a) or a < 0.0 or a > 1.0:
        raise ValueError(f"alpha must be finite in [0, 1], got {alpha!r}")
    s1 = float(params.planned_leg1_eur)
    l0, _ = _loss_fractions(params)
    c_fixed = float(params.storno_fixed_cost_eur)
    return -(a * s1 * l0 + c_fixed)


def eval_continuous_hedge_ev(alpha: float, params: PartialAcceptParams) -> float:
    """Continuous closed-form EV of hedging accepted fraction ``alpha`` on Leg 2."""
    f_o1, f_o2 = _validate_params(params)
    a = float(alpha)
    if not math.isfinite(a) or a < 0.0 or a > 1.0:
        raise ValueError(f"alpha must be finite in [0, 1], got {alpha!r}")
    o1 = float(f_o1)
    o2 = float(f_o2)
    r1 = o1 - 1.0 - o1 / o2
    s1 = float(params.planned_leg1_eur)
    p2 = float(params.p_leg2_fail)
    _, l1 = _loss_fractions(params)
    c_fixed = float(params.storno_fixed_cost_eur)
    c_sub2 = float(params.leg2_submit_cost_eur)
    return a * s1 * ((1.0 - p2) * r1 - p2 * l1) - p2 * c_fixed - c_sub2


def _decide_at_s1_cents(
    alpha: float,
    s1_cents: int,
    f_o1: Fraction,
    f_o2: Fraction,
    params: PartialAcceptParams,
    *,
    min_leg2_cents: int,
    max_leg2_cents: int,
    max_total_cents: int,
    l0: float,
    l1: float,
) -> tuple[PartialAcceptDecision, bool]:
    """Return ``(decision, exposure_feasible)`` for an exact accepted ``s1_cents``."""
    s1_eur = s1_cents / 100.0
    p2 = float(params.p_leg2_fail)
    c_fixed = float(params.storno_fixed_cost_eur)
    c_sub2 = float(params.leg2_submit_cost_eur)

    ev_storno = -(s1_eur * l0 + c_fixed)
    worst_storno = _worst_loss_storno(s1_eur, params)

    s2_cents = _fit_leg2_cents(
        s1_cents,
        f_o1,
        f_o2,
        params,
        max_leg2_cents=max_leg2_cents,
        max_total_cents=max_total_cents,
    )
    min_required_cents = (
        math.ceil(min_leg2_cents / 100) * 100 if params.whole_euro_leg2 else min_leg2_cents
    )
    min_required_cents = max(100 if params.whole_euro_leg2 else 1, min_required_cents)
    exposure_feasible = (
        min_required_cents <= max_leg2_cents
        and s1_cents + min_required_cents <= max_total_cents
        and s2_cents <= max_leg2_cents
        and s1_cents + s2_cents <= max_total_cents
    )

    if s2_cents <= 0:
        if min_required_cents > max_leg2_cents:
            reason = "exceeds_leg2_exposure_cap"
        elif s1_cents + min_required_cents > max_total_cents:
            reason = "exceeds_total_exposure_cap"
        else:
            reason = "below_min_leg2_stake"
        return (
            PartialAcceptDecision(
                alpha=alpha,
                accepted_leg1_cents=s1_cents,
                hedge_leg2_cents=0,
                action="STORNO_LEG1",
                reason=reason,
                ev_storno_eur=ev_storno,
                ev_hedge_eur=ev_storno,
                worst_loss_storno_eur=worst_storno,
                worst_loss_hedge_eur=worst_storno,
                hedged_worst_net_cents=None,
            ),
            False,
        )

    w_cents = worst_net_cents(s1_cents, f_o1, s2_cents, f_o2) if s2_cents >= min_leg2_cents else None
    over_leg2 = s2_cents > max_leg2_cents
    over_total = s1_cents + s2_cents > max_total_cents

    if w_cents is None:
        return (
            PartialAcceptDecision(
                alpha=alpha,
                accepted_leg1_cents=s1_cents,
                hedge_leg2_cents=s2_cents,
                action="STORNO_LEG1",
                reason="below_min_leg2_stake",
                ev_storno_eur=ev_storno,
                ev_hedge_eur=ev_storno,
                worst_loss_storno_eur=worst_storno,
                worst_loss_hedge_eur=worst_storno,
                hedged_worst_net_cents=None,
            ),
            exposure_feasible,
        )

    ev_hedge = (1.0 - p2) * (w_cents / 100.0) - p2 * (s1_eur * l1 + c_fixed) - c_sub2
    worst_hedge = min(w_cents / 100.0 - c_sub2, _worst_loss_post_leg2_fail(s1_eur, params))

    if over_leg2:
        action = "STORNO_LEG1"
        reason = "exceeds_leg2_exposure_cap"
    elif over_total:
        action = "STORNO_LEG1"
        reason = "exceeds_total_exposure_cap"
    elif w_cents < 0:
        action = "STORNO_LEG1"
        reason = "negative_hedged_worst_net"
    elif ev_hedge <= ev_storno:
        action = "STORNO_LEG1"
        reason = "storno_ev_gte_hedge_ev"
    else:
        action = "HEDGE_LEG2"
        reason = "feasible_positive_net_hedge_dominates"

    return (
        PartialAcceptDecision(
            alpha=alpha,
            accepted_leg1_cents=s1_cents,
            hedge_leg2_cents=s2_cents,
            action=action,
            reason=reason,
            ev_storno_eur=ev_storno,
            ev_hedge_eur=ev_hedge,
            worst_loss_storno_eur=worst_storno,
            worst_loss_hedge_eur=worst_hedge,
            hedged_worst_net_cents=w_cents,
        ),
        exposure_feasible,
    )


def decide_partial_accept(
    alpha: float,
    params: PartialAcceptParams,
    policy: PartialAcceptPolicy | None = None,
) -> PartialAcceptDecision:
    """Choose ``HEDGE_LEG2`` vs ``STORNO_LEG1`` for accepted fraction ``alpha``."""
    del policy  # Exact discrete evaluation uses params directly; accepted for API symmetry.
    f_o1, f_o2 = _validate_params(params)
    a = float(alpha)
    if not math.isfinite(a) or a <= 0.0 or a > 1.0:
        raise ValueError(f"alpha must be finite in (0, 1], got {alpha!r}")

    s1 = float(params.planned_leg1_eur)
    s1_cents = max(1, int(round(a * s1 * 100.0)))
    min_leg2_cents = _eur_to_cents_ceil(params.min_leg2_stake_eur)
    max_leg2_cents = _eur_to_cents_floor(params.max_leg2_exposure_eur)
    max_total_cents = _eur_to_cents_floor(params.max_total_exposure_eur)
    l0, l1 = _loss_fractions(params)

    decision, _ = _decide_at_s1_cents(
        a,
        s1_cents,
        f_o1,
        f_o2,
        params,
        min_leg2_cents=min_leg2_cents,
        max_leg2_cents=max_leg2_cents,
        max_total_cents=max_total_cents,
        l0=l0,
        l1=l1,
    )
    return decision


def solve_partial_accept_policy(params: PartialAcceptParams) -> PartialAcceptPolicy:
    """Solve closed-form continuous and exact discrete whole-euro PARTIAL_ACCEPT cutoffs."""
    f_o1, f_o2 = _validate_params(params)
    o1 = float(f_o1)
    o2 = float(f_o2)
    s1 = float(params.planned_leg1_eur)
    s2_min = float(params.min_leg2_stake_eur)
    p2 = float(params.p_leg2_fail)
    c_fixed = float(params.storno_fixed_cost_eur)
    c_sub2 = float(params.leg2_submit_cost_eur)
    e_max2 = float(params.max_leg2_exposure_eur)
    e_max_total = float(params.max_total_exposure_eur)

    r1 = o1 - 1.0 - o1 / o2
    l0, l1 = _loss_fractions(params)
    m = (1.0 - p2) * r1 + (l0 - p2 * l1)
    c0 = c_sub2 - (1.0 - p2) * c_fixed

    alpha_min_stake = (s2_min * o2) / (s1 * o1)
    alpha_zero_loss = s2_min / (s1 * (o1 - 1.0))
    alpha_max_exp = max(
        0.0,
        min(
            1.0,
            (e_max2 * o2) / (s1 * o1),
            e_max_total / (s1 * (1.0 + o1 / o2)),
        ),
    )

    if r1 <= 0.0 or m <= 0.0:
        alpha_ev = 1.0
        alpha_cont_cutoff = 1.0
        always_storno_cont = True
    else:
        raw_ev = c0 / (s1 * m)
        alpha_ev = _clamp(raw_ev, 0.0, 1.0)
        cand_cutoff = max(alpha_ev, alpha_min_stake)
        if raw_ev >= 1.0 or cand_cutoff > alpha_max_exp:
            alpha_cont_cutoff = 1.0
            always_storno_cont = True
        else:
            alpha_cont_cutoff = cand_cutoff
            always_storno_cont = False

    # Exact cent grid sweep (1-cent resolution up to planned_leg1_eur == 50 EUR).
    s1_total_cents = max(1, int(round(s1 * 100.0)))
    step_cents = 1 if s1_total_cents <= 5000 else max(1, s1_total_cents // 2000)
    grid_cents = list(range(1, s1_total_cents + 1, step_cents))
    if grid_cents[-1] != s1_total_cents:
        grid_cents.append(s1_total_cents)

    min_leg2_cents = _eur_to_cents_ceil(params.min_leg2_stake_eur)
    max_leg2_cents = _eur_to_cents_floor(params.max_leg2_exposure_eur)
    max_total_cents = _eur_to_cents_floor(params.max_total_exposure_eur)

    grid_results: list[tuple[float, PartialAcceptDecision, bool]] = []
    for c1 in grid_cents:
        a = c1 / s1_total_cents
        dec, exp_ok = _decide_at_s1_cents(
            a,
            c1,
            f_o1,
            f_o2,
            params,
            min_leg2_cents=min_leg2_cents,
            max_leg2_cents=max_leg2_cents,
            max_total_cents=max_total_cents,
            l0=l0,
            l1=l1,
        )
        grid_results.append((a, dec, exp_ok))

    hedge_indices = [i for i, (_, dec, _) in enumerate(grid_results) if dec.action == "HEDGE_LEG2"]
    exp_feasible_indices = [i for i, (_, _, exp_ok) in enumerate(grid_results) if exp_ok]

    dead_bands: list[tuple[float, float]] = []
    if not hedge_indices:
        alpha_discrete_cutoff = 1.0
        always_storno_required = True
    else:
        first_hedge_idx = hedge_indices[0]
        last_exp_idx = exp_feasible_indices[-1] if exp_feasible_indices else hedge_indices[-1]

        # Record contiguous rounding dead bands strictly after first feasible hedge.
        band_start: float | None = None
        band_end: float | None = None
        for idx in range(first_hedge_idx + 1, last_exp_idx + 1):
            a, dec, exp_ok = grid_results[idx]
            if exp_ok and dec.reason == "negative_hedged_worst_net":
                if band_start is None:
                    band_start = a
                band_end = a
            elif band_start is not None and band_end is not None:
                dead_bands.append((band_start, band_end))
                band_start = None
                band_end = None
        if band_start is not None and band_end is not None:
            dead_bands.append((band_start, band_end))

        # Discrete cutoff: lowest alpha above which all remaining exposure-feasible alphas stay HEDGE_LEG2.
        if last_exp_idx in hedge_indices:
            tail_start = last_exp_idx
            while tail_start > 0:
                prev_idx = tail_start - 1
                _, prev_dec, prev_exp_ok = grid_results[prev_idx]
                if not prev_exp_ok or prev_dec.action == "HEDGE_LEG2":
                    tail_start = prev_idx
                else:
                    break
            # Advance to the first actual HEDGE_LEG2 at or after tail_start.
            while tail_start <= last_exp_idx and grid_results[tail_start][1].action != "HEDGE_LEG2":
                tail_start += 1
            alpha_discrete_cutoff = grid_results[tail_start][0]
            always_storno_required = False
        else:
            # Exposure-feasible boundary itself ends inside a rounding dead band or EV loss region.
            alpha_discrete_cutoff = 1.0
            always_storno_required = always_storno_cont

    return PartialAcceptPolicy(
        params=params,
        r1_hedge_margin=r1,
        l0_storno_loss_frac=l0,
        l1_post_leg2_loss_frac=l1,
        marginal_gain_m=m,
        fixed_cost_hurdle=c0,
        alpha_ev_indifference=alpha_ev,
        alpha_min_leg2_stake=alpha_min_stake,
        alpha_zero_loss_min_stake=alpha_zero_loss,
        alpha_max_exposure=alpha_max_exp,
        alpha_continuous_cutoff=alpha_cont_cutoff,
        alpha_discrete_cutoff=alpha_discrete_cutoff,
        always_storno_required=always_storno_required,
        rounding_dead_bands=tuple(dead_bands),
    )


def verify_partial_accept_dominance(
    params: PartialAcceptParams,
    *,
    alphas: tuple[float, ...] = (
        0.05,
        0.10,
        0.15,
        0.20,
        0.25,
        0.30,
        0.40,
        0.50,
        0.60,
        0.70,
        0.80,
        0.90,
        0.95,
    ),
    n_paths: int = 10_000,
    seed: int = 20261223,
) -> PartialAcceptVerification:
    """Compare ALWAYS_STORNO, ALWAYS_HEDGE, and THRESHOLD_POLICY using CRN Monte Carlo."""
    if n_paths < 1:
        raise ValueError(f"n_paths must be >= 1, got {n_paths!r}")
    if not alphas:
        raise ValueError("alphas must be non-empty")
    for a in alphas:
        af = float(a)
        if not math.isfinite(af) or af <= 0.0 or af > 1.0:
            raise ValueError(f"Each alpha must be finite in (0, 1], got {a!r}")

    f_o1, f_o2 = _validate_params(params)
    policy = solve_partial_accept_policy(params)

    p2 = float(params.p_leg2_fail)
    p_c0, p_c1 = _effective_cancel_probs(params)
    c_s = float(params.storno_slippage_frac)
    l_u = float(params.unhedged_expected_loss_frac)
    p_unhedged_loss = min(1.0, max(0.0, l_u))
    loss_mult_unhedged = 1.0 if l_u <= 1.0 else l_u
    c_fixed = float(params.storno_fixed_cost_eur)
    c_sub2 = float(params.leg2_submit_cost_eur)

    min_leg2_cents = _eur_to_cents_ceil(params.min_leg2_stake_eur)
    max_leg2_cents = _eur_to_cents_floor(params.max_leg2_exposure_eur)
    max_total_cents = _eur_to_cents_floor(params.max_total_exposure_eur)
    forced_min_cents = (
        math.ceil(min_leg2_cents / 100) * 100 if params.whole_euro_leg2 else min_leg2_cents
    )
    forced_min_cents = max(100 if params.whole_euro_leg2 else 1, forced_min_cents)

    # Pre-draw Common Random Numbers so all 3 policies and all alphas see identical shocks.
    rng = random.Random(seed)
    leg2_failed = [rng.random() < p2 for _ in range(n_paths)]
    cancel0_ok = [rng.random() < p_c0 for _ in range(n_paths)]
    cancel1_ok = [rng.random() < p_c1 for _ in range(n_paths)]
    naked_lost = [rng.random() < p_unhedged_loss for _ in range(n_paths)]

    ev_storno_list: list[float] = []
    ev_hedge_list: list[float] = []
    ev_thresh_list: list[float] = []
    worst_storno_list: list[float] = []
    worst_hedge_list: list[float] = []
    worst_thresh_list: list[float] = []

    s1_plan = float(params.planned_leg1_eur)
    for alpha in alphas:
        a = float(alpha)
        dec = decide_partial_accept(a, params, policy)
        s1_cents = max(1, int(round(a * s1_plan * 100.0)))
        s1_eur = s1_cents / 100.0

        # ALWAYS_HEDGE places max(fit_fixed, min_leg2) whenever exposure caps allow it.
        s2_fit = _fit_leg2_cents(
            s1_cents,
            f_o1,
            f_o2,
            params,
            max_leg2_cents=max_leg2_cents,
            max_total_cents=max_total_cents,
        )
        s2_always = max(s2_fit, forced_min_cents)
        always_hedge_executable = (
            s2_always <= max_leg2_cents and s1_cents + s2_always <= max_total_cents
        )
        if always_hedge_executable:
            w_always = worst_net_cents(s1_cents, f_o1, s2_always, f_o2)
            assert w_always is not None
            hedged_pay_always = w_always / 100.0 - c_sub2
        else:
            hedged_pay_always = 0.0

        storno_cancel_pay = -(s1_eur * c_s + c_fixed)
        storno_fail_loss_pay = -(s1_eur * loss_mult_unhedged + c_fixed)
        storno_fail_win_pay = -c_fixed

        hedge_fail_cancel_pay = -(s1_eur * c_s + c_fixed + c_sub2)
        hedge_fail_loss_pay = -(s1_eur * loss_mult_unhedged + c_fixed + c_sub2)
        hedge_fail_win_pay = -(c_fixed + c_sub2)

        use_thresh_hedge = dec.action == "HEDGE_LEG2" and dec.hedged_worst_net_cents is not None
        hedged_pay_thresh = (
            dec.hedged_worst_net_cents / 100.0 - c_sub2
            if use_thresh_hedge and dec.hedged_worst_net_cents is not None
            else 0.0
        )

        sum_s = 0.0
        sum_h = 0.0
        sum_t = 0.0
        min_s = math.inf
        min_h = math.inf
        min_t = math.inf

        for i in range(n_paths):
            if cancel0_ok[i]:
                pay_s = storno_cancel_pay
            elif naked_lost[i]:
                pay_s = storno_fail_loss_pay
            else:
                pay_s = storno_fail_win_pay

            if leg2_failed[i]:
                if cancel1_ok[i]:
                    pay_fail_h = hedge_fail_cancel_pay
                elif naked_lost[i]:
                    pay_fail_h = hedge_fail_loss_pay
                else:
                    pay_fail_h = hedge_fail_win_pay
                pay_h = pay_fail_h if always_hedge_executable else pay_s
                pay_t = pay_fail_h if use_thresh_hedge else pay_s
            else:
                pay_h = hedged_pay_always if always_hedge_executable else pay_s
                pay_t = hedged_pay_thresh if use_thresh_hedge else pay_s

            sum_s += pay_s
            sum_h += pay_h
            sum_t += pay_t
            if pay_s < min_s:
                min_s = pay_s
            if pay_h < min_h:
                min_h = pay_h
            if pay_t < min_t:
                min_t = pay_t

        inv_n = 1.0 / n_paths
        ev_storno_list.append(sum_s * inv_n)
        ev_hedge_list.append(sum_h * inv_n)
        ev_thresh_list.append(sum_t * inv_n)
        worst_storno_list.append(min_s)
        worst_hedge_list.append(min_h)
        worst_thresh_list.append(min_t)

    n_a = len(alphas)
    mean_s = sum(ev_storno_list) / n_a
    mean_h = sum(ev_hedge_list) / n_a
    mean_t = sum(ev_thresh_list) / n_a
    gw_s = min(worst_storno_list)
    gw_h = min(worst_hedge_list)
    gw_t = min(worst_thresh_list)

    return PartialAcceptVerification(
        policy=policy,
        n_paths=n_paths,
        seed=seed,
        alphas=tuple(float(a) for a in alphas),
        ev_always_storno=tuple(ev_storno_list),
        ev_always_hedge=tuple(ev_hedge_list),
        ev_threshold=tuple(ev_thresh_list),
        worst_always_storno=tuple(worst_storno_list),
        worst_always_hedge=tuple(worst_hedge_list),
        worst_threshold=tuple(worst_thresh_list),
        mean_ev_always_storno=mean_s,
        mean_ev_always_hedge=mean_h,
        mean_ev_threshold=mean_t,
        global_worst_always_storno=gw_s,
        global_worst_always_hedge=gw_h,
        global_worst_threshold=gw_t,
        ev_dominates=mean_t >= max(mean_s, mean_h) - 1e-2,
        worst_case_dominates=gw_t >= max(gw_s, gw_h) - 1e-9,
    )


def build_standard_partial_accept_scenarios(
    snapshot: TelemetrySnapshot | None = None,
) -> list[PartialAcceptPolicy]:
    """Build standard SK micro-pilot PARTIAL_ACCEPT policies across odds & stakes.

    Covers ``S1 in {5, 7, 10} EUR`` for symmetric ``2.04 / 2.04`` (~2.0% ROI),
    asymmetric favorite-first ``1.50 / 3.20`` (~2.13% ROI), and asymmetric
    underdog-first ``3.00 / 1.55`` (~2.20% ROI), plus non-cancellable
    ``Synottip`` Leg 1 cases (``leg1_online_cancel_supported=False``).
    """
    p_leg2_fail = 0.08
    if snapshot is not None and snapshot.pair_stats:
        fail_probs = [
            _clamp(1.0 - ps.cond_survive_leg2_gap, 0.01, 0.95)
            for ps in snapshot.pair_stats.values()
            if ps.cond_survive_leg2_gap is not None and math.isfinite(ps.cond_survive_leg2_gap)
        ]
        if fail_probs:
            fail_probs.sort()
            mid = len(fail_probs) // 2
            if len(fail_probs) % 2 == 1:
                p_leg2_fail = fail_probs[mid]
            else:
                p_leg2_fail = 0.5 * (fail_probs[mid - 1] + fail_probs[mid])

    odds_profiles = (
        ("2.04", "2.04"),
        ("1.50", "3.20"),
        ("3.00", "1.55"),
    )
    policies: list[PartialAcceptPolicy] = []

    for s1 in (5.0, 7.0, 10.0):
        for odds1, odds2 in odds_profiles:
            o1 = float(odds1)
            o2 = float(odds2)
            planned_leg2 = round(s1 * o1 / o2, 2)
            max_leg2 = max(14.0, float(math.ceil(planned_leg2)))
            max_total = max(15.0, float(math.ceil(s1 + planned_leg2)))
            params = PartialAcceptParams(
                planned_leg1_eur=s1,
                planned_leg2_eur=planned_leg2,
                odds1=odds1,
                odds2=odds2,
                min_leg2_stake_eur=1.0,
                max_total_exposure_eur=max_total,
                max_leg2_exposure_eur=max_leg2,
                p_leg2_fail=p_leg2_fail,
                p_cancel_immediate=0.92,
                p_cancel_after_leg2=0.90,
                storno_slippage_frac=0.0,
                storno_fixed_cost_eur=0.0,
                leg2_submit_cost_eur=0.0,
                unhedged_expected_loss_frac=0.12,
                leg1_online_cancel_supported=True,
                whole_euro_leg2=True,
            )
            policies.append(solve_partial_accept_policy(params))

    # Non-cancellable Leg 1 scenarios (e.g. Synottip — zero online storno).
    for s1 in (5.0, 10.0):
        max_total = 15.0 if s1 <= 7.0 else 20.0
        params = PartialAcceptParams(
            planned_leg1_eur=s1,
            planned_leg2_eur=s1,
            odds1="2.04",
            odds2="2.04",
            min_leg2_stake_eur=1.0,
            max_total_exposure_eur=max_total,
            max_leg2_exposure_eur=14.0,
            p_leg2_fail=p_leg2_fail,
            p_cancel_immediate=0.0,
            p_cancel_after_leg2=0.0,
            storno_slippage_frac=0.0,
            storno_fixed_cost_eur=0.0,
            leg2_submit_cost_eur=0.0,
            unhedged_expected_loss_frac=0.12,
            leg1_online_cancel_supported=False,
            whole_euro_leg2=True,
        )
        policies.append(solve_partial_accept_policy(params))

    return policies
