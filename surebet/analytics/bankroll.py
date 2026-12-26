"""Parametric normalized bankroll allocation & turnover modeling for eligible SK books.

Operates strictly on abstract normalized bankroll ``B`` (e.g. 500, 1000, 2000 EUR).
Zero real balances, credentials, or PII anywhere. ``Stake`` is strictly excluded.

Pure Python stdlib + ``surebet.analytics.schemas``.
"""
from __future__ import annotations

import math
from collections.abc import Mapping

from surebet.analytics.schemas import (
    ELIGIBLE_SK_BOOKMAKERS,
    SK_BOOKMAKERS,
    SK_PAIRS_15,
    BankrollAllocation,
    BankrollReport,
    ParametricBankrollPlan,
    TelemetrySnapshot,
    planning_pair,
)

DEFAULT_BURST_Z: float = 1.6448536269514722  # Phi^{-1}(0.95)
DEFAULT_LOCKUP_HOURS: float = 2.5
DEFAULT_PHASE1_BOOKS: tuple[str, ...] = tuple(
    b for b in ("FortunaSK", "NikeSK", "Tipos", "Synottip") if b in ELIGIBLE_SK_BOOKMAKERS
)


def _normalize_active_books(active_books: tuple[str, ...]) -> tuple[str, ...]:
    if not active_books:
        raise ValueError("active_books must be non-empty")
    seen: set[str] = set()
    for b in active_books:
        if b not in ELIGIBLE_SK_BOOKMAKERS:
            raise ValueError("Bookmaker not eligible for allocation")
        seen.add(b)
    if len(seen) > 1 and not any(a in seen and b in seen for a, b in SK_PAIRS_15):
        raise ValueError("No approved pair in requested allocation")
    return tuple(b for b in ELIGIBLE_SK_BOOKMAKERS if b in seen)


def _validate_weights(weights: Mapping[str, float]) -> None:
    # Full telemetry-shaped maps include zero entries for ineligible books.
    if any(b not in ELIGIBLE_SK_BOOKMAKERS and float(w) != 0 for b, w in weights.items()):
        raise ValueError("Weight assigned to an ineligible bookmaker")


def _canonicalize_pair_floats(
    mapping: Mapping[tuple[str, str], float],
    *,
    nonneg: bool = False,
) -> dict[tuple[str, str], float]:
    out: dict[tuple[str, str], float] = {}
    for pair, val in mapping.items():
        cp = planning_pair(pair[0], pair[1])
        fv = float(val)
        if not math.isfinite(fv):
            raise ValueError(f"Non-finite value for pair {pair!r}: {val!r}")
        if nonneg and fv < 0.0:
            raise ValueError(f"Negative value for pair {pair!r}: {val!r}")
        out[cp] = fv
    return out


def _canonicalize_leg_shares(
    pair_leg_shares: Mapping[tuple[str, str], tuple[float, float]] | None,
) -> dict[tuple[str, str], tuple[float, float]]:
    out: dict[tuple[str, str], tuple[float, float]] = {}
    if not pair_leg_shares:
        return out
    for pair, shares in pair_leg_shares.items():
        a, b = pair[0], pair[1]
        cp = planning_pair(a, b)
        wa, wb = float(shares[0]), float(shares[1])
        if not (math.isfinite(wa) and math.isfinite(wb)) or wa < 0.0 or wb < 0.0:
            raise ValueError(f"Invalid leg shares for pair {pair!r}: {shares!r}")
        total = wa + wb
        if total <= 0.0:
            wa, wb = 0.5, 0.5
        else:
            wa, wb = wa / total, wb / total
        out[cp] = (wa, wb) if cp == (a, b) else (wb, wa)
    return out


def project_simplex_with_floor(
    raw_weights: dict[str, float],
    active_books: tuple[str, ...],
    min_weight: float = 0.0,
) -> dict[str, float]:
    """Normalize non-negative weights over ``active_books`` with per-book floor.

    Returns a dict keyed by all ``SK_BOOKMAKERS`` where inactive books are
    exactly ``0.0``, every active book is ``>= min_weight``, and weights sum to
    ``1.0`` within ``1e-12``. Uses proportional water-filling so relative ratios
    of unconstrained active books are preserved.
    """
    active = _normalize_active_books(active_books)
    _validate_weights(raw_weights)
    mw = float(min_weight)
    if not math.isfinite(mw) or mw < 0.0:
        raise ValueError(f"min_weight must be finite and >= 0, got {min_weight!r}")
    n = len(active)
    if mw * n > 1.0 + 1e-12:
        raise ValueError(
            f"min_weight={mw} is infeasible for {n} active books (sum {mw * n} > 1.0)"
        )
    if mw * n >= 1.0 - 1e-12:
        eq = 1.0 / n
        return {b: (eq if b in active else 0.0) for b in SK_BOOKMAKERS}

    vals: dict[str, float] = {}
    for b in active:
        v = float(raw_weights.get(b, 0.0))
        if not math.isfinite(v):
            raise ValueError(f"Non-finite raw weight for {b!r}: {raw_weights.get(b)!r}")
        vals[b] = max(0.0, v)

    total = sum(vals.values())
    if total <= 0.0:
        eq = 1.0 / n
        return {b: (eq if b in active else 0.0) for b in SK_BOOKMAKERS}

    fixed: dict[str, float] = {}
    free = list(active)
    while free:
        rem_mass = 1.0 - sum(fixed.values())
        free_sum = sum(vals[b] for b in free)
        if free_sum <= 0.0:
            eq = rem_mass / len(free)
            if eq >= mw - 1e-15:
                for b in free:
                    fixed[b] = eq
                break
            for b in free:
                fixed[b] = mw
            break
        newly_fixed = [b for b in free if rem_mass * (vals[b] / free_sum) < mw]
        if not newly_fixed:
            for b in free:
                fixed[b] = rem_mass * (vals[b] / free_sum)
            break
        for b in newly_fixed:
            fixed[b] = mw
        free = [b for b in free if b not in fixed]

    out = {b: (fixed[b] if b in fixed else 0.0) for b in SK_BOOKMAKERS}
    # Absorb tiny IEEE-754 drift into the largest active weight.
    drift = 1.0 - sum(out.values())
    if drift != 0.0:
        anchor = max(active, key=lambda b: out[b])
        out[anchor] = max(mw, out[anchor] + drift)
    return out


def round_bankroll_exact_cents(
    total_bankroll_eur: float,
    weights: dict[str, float],
) -> dict[str, float]:
    """Largest-remainder exact-cent split summing to ``round(total_bankroll_eur, 2)``."""
    _validate_weights(weights)
    b_total = float(total_bankroll_eur)
    if not math.isfinite(b_total) or b_total < 0.0:
        raise ValueError(f"total_bankroll_eur must be finite and >= 0, got {total_bankroll_eur!r}")
    total_cents = int(round(b_total * 100.0))
    if total_cents == 0:
        return {b: 0.0 for b in SK_BOOKMAKERS}

    clean: dict[str, float] = {}
    for b in SK_BOOKMAKERS:
        w = float(weights.get(b, 0.0))
        if not math.isfinite(w) or w < 0.0:
            raise ValueError(f"Invalid weight for {b!r}: {weights.get(b)!r}")
        clean[b] = w

    w_sum = sum(clean.values())
    if w_sum <= 0.0:
        return {b: 0.0 for b in SK_BOOKMAKERS}

    norm = {b: clean[b] / w_sum for b in SK_BOOKMAKERS}
    floors: dict[str, int] = {}
    fracs: list[tuple[float, float, int, str]] = []
    for idx, b in enumerate(SK_BOOKMAKERS):
        if norm[b] <= 0.0:
            floors[b] = 0
            continue
        raw = total_cents * norm[b]
        fl = int(math.floor(raw))
        floors[b] = fl
        fracs.append((raw - fl, norm[b], -idx, b))

    remainder = total_cents - sum(floors.values())
    fracs.sort(reverse=True)
    for i in range(remainder):
        _, _, _, book = fracs[i]
        floors[book] += 1

    return {b: floors[b] / 100.0 for b in SK_BOOKMAKERS}


def poisson_cdf_non_stockout(mean_open: float, max_concurrent: int) -> float:
    """Exact Poisson CDF ``P(X <= max_concurrent)`` using numerically safe sums."""
    if max_concurrent < 0:
        return 0.0
    lam = float(mean_open)
    if not math.isfinite(lam) or lam < 0.0:
        raise ValueError(f"mean_open must be finite and >= 0, got {mean_open!r}")
    if lam == 0.0:
        return 1.0

    if lam <= 500.0:
        term = math.exp(-lam)
        cdf = term
        for k in range(1, max_concurrent + 1):
            term *= lam / k
            cdf += term
            if cdf >= 1.0 - 1e-15:
                return 1.0
        return max(0.0, min(1.0, cdf))

    sd = math.sqrt(lam)
    if max_concurrent >= lam + 12.0 * sd + 50.0:
        return 1.0
    k_start = max(0, int(lam - 12.0 * sd - 50.0))
    k_end = min(max_concurrent, int(lam + 12.0 * sd + 50.0))
    if k_end < k_start:
        return 0.0
    log_lam = math.log(lam)
    cdf = 0.0
    for k in range(k_start, k_end + 1):
        log_p = k * log_lam - lam - math.lgamma(k + 1.0)
        if log_p > -740.0:
            cdf += math.exp(log_p)
    return max(0.0, min(1.0, cdf))


def smooth_non_stockout(mean_open: float, capacity_bets: float) -> float:
    """Continuous linear interpolation of arrival non-stockout ``P(X <= K - 1)``.

    Returns ``0.0`` at ``capacity_bets == 0`` (unfunded book cannot accept a bet),
    ``e^{-mean_open}`` at ``capacity_bets == 1``, and linearly interpolates between
    consecutive integer capacities for continuous simplex optimization.
    """
    cap = float(capacity_bets)
    if not math.isfinite(cap) or cap <= 0.0:
        return 0.0
    lo = int(math.floor(cap))
    frac = cap - lo
    p_lo = poisson_cdf_non_stockout(mean_open, lo - 1)
    if frac == 0.0:
        return p_lo
    p_hi = poisson_cdf_non_stockout(mean_open, lo)
    return p_lo + frac * (p_hi - p_lo)


def _compute_book_exposure_stats(
    rates: Mapping[tuple[str, str], float],
    lockups: Mapping[tuple[str, str], float],
    shares: Mapping[tuple[str, str], tuple[float, float]],
    active_set: frozenset[str],
    avg_stake_eur: float,
) -> tuple[
    dict[str, float],
    dict[str, float],
    dict[str, float],
    dict[str, float],
    dict[str, float],
    float,
]:
    """Compute per-book mean locked EUR, variance, mean open bets, avg leg stake, lockup, total rate."""
    mu_eur = {b: 0.0 for b in SK_BOOKMAKERS}
    var_eur = {b: 0.0 for b in SK_BOOKMAKERS}
    mu_bets = {b: 0.0 for b in SK_BOOKMAKERS}
    rate_sum = {b: 0.0 for b in SK_BOOKMAKERS}
    tau_rate_sum = {b: 0.0 for b in SK_BOOKMAKERS}
    stake_rate_sum = {b: 0.0 for b in SK_BOOKMAKERS}
    total_rate = 0.0

    for pair in SK_PAIRS_15:
        a, b = pair
        if a not in active_set or b not in active_set:
            continue
        r_ij = rates.get(pair, 0.0)
        if r_ij <= 0.0:
            continue
        tau_ij = lockups.get(pair, DEFAULT_LOCKUP_HOURS)
        t_days = tau_ij / 24.0
        w_a, w_b = shares.get(pair, (0.5, 0.5))
        s_a = avg_stake_eur * w_a
        s_b = avg_stake_eur * w_b

        total_rate += r_ij
        mu_eur[a] += r_ij * s_a * t_days
        var_eur[a] += r_ij * (s_a * s_a) * t_days
        mu_bets[a] += r_ij * t_days
        rate_sum[a] += r_ij
        tau_rate_sum[a] += r_ij * tau_ij
        stake_rate_sum[a] += r_ij * s_a

        mu_eur[b] += r_ij * s_b * t_days
        var_eur[b] += r_ij * (s_b * s_b) * t_days
        mu_bets[b] += r_ij * t_days
        rate_sum[b] += r_ij
        tau_rate_sum[b] += r_ij * tau_ij
        stake_rate_sum[b] += r_ij * s_b

    expected_lockup = {
        b: (tau_rate_sum[b] / rate_sum[b] if rate_sum[b] > 0.0 else 0.0) for b in SK_BOOKMAKERS
    }
    avg_leg_stake = {
        b: (stake_rate_sum[b] / rate_sum[b] if rate_sum[b] > 0.0 else avg_stake_eur * 0.5)
        for b in SK_BOOKMAKERS
    }
    return mu_eur, var_eur, mu_bets, avg_leg_stake, expected_lockup, total_rate


def optimize_bankroll_littles_law(
    pair_rates: Mapping[tuple[str, str], float],
    pair_lockup_hours: Mapping[tuple[str, str], float],
    *,
    active_books: tuple[str, ...] = ELIGIBLE_SK_BOOKMAKERS,
    pair_leg_shares: Mapping[tuple[str, str], tuple[float, float]] | None = None,
    avg_stake_eur: float = 10.0,
    burst_z: float = DEFAULT_BURST_Z,
    min_active_weight: float = 0.0,
    regime_name: str = "littles_law_all6",
) -> BankrollAllocation:
    """Allocate normalized capital proportional to Little's Law mean + burst demand."""
    active = _normalize_active_books(active_books)
    active_set = frozenset(active)
    stake = float(avg_stake_eur)
    if not math.isfinite(stake) or stake <= 0.0:
        raise ValueError(f"avg_stake_eur must be finite and > 0, got {avg_stake_eur!r}")
    z = float(burst_z)
    if not math.isfinite(z) or z < 0.0:
        raise ValueError(f"burst_z must be finite and >= 0, got {burst_z!r}")

    rates = _canonicalize_pair_floats(pair_rates, nonneg=True)
    lockups = _canonicalize_pair_floats(pair_lockup_hours, nonneg=True)
    shares = _canonicalize_leg_shares(pair_leg_shares)

    mu_eur, var_eur, _, _, expected_lockup, total_rate = _compute_book_exposure_stats(
        rates, lockups, shares, active_set, stake
    )
    demand = {
        b: (mu_eur[b] + z * math.sqrt(max(0.0, var_eur[b])) if b in active_set else 0.0)
        for b in SK_BOOKMAKERS
    }
    weights = project_simplex_with_floor(demand, active, min_weight=min_active_weight)

    return BankrollAllocation(
        regime_name=regime_name,
        method="littles_law_burst",
        active_bookmakers=active,
        weights=weights,
        mean_locked_eur_per_unit_day=mu_eur,
        expected_lockup_hours=expected_lockup,
        active_daily_rate_total=total_rate,
        avg_stake_eur=stake,
        burst_z=z,
        objective_value=None,
    )


def optimize_bankroll_ev_weighted(
    pair_rates: Mapping[tuple[str, str], float],
    pair_lockup_hours: Mapping[tuple[str, str], float],
    pair_ev_eur: Mapping[tuple[str, str], float],
    *,
    total_bankroll_eur: float = 1000.0,
    active_books: tuple[str, ...] = ELIGIBLE_SK_BOOKMAKERS,
    pair_leg_shares: Mapping[tuple[str, str], tuple[float, float]] | None = None,
    avg_stake_eur: float = 10.0,
    burst_z: float = DEFAULT_BURST_Z,
    min_active_weight: float = 0.0,
    max_iters: int = 250,
    regime_name: str = "ev_weighted_all6",
) -> BankrollAllocation:
    """Maximize expected daily positive EV net of joint Poisson stockout on the simplex."""
    active = _normalize_active_books(active_books)
    active_set = frozenset(active)
    b_total = float(total_bankroll_eur)
    if not math.isfinite(b_total) or b_total <= 0.0:
        raise ValueError(f"total_bankroll_eur must be finite and > 0, got {total_bankroll_eur!r}")
    stake = float(avg_stake_eur)
    if not math.isfinite(stake) or stake <= 0.0:
        raise ValueError(f"avg_stake_eur must be finite and > 0, got {avg_stake_eur!r}")
    z = float(burst_z)
    if not math.isfinite(z) or z < 0.0:
        raise ValueError(f"burst_z must be finite and >= 0, got {burst_z!r}")
    if max_iters < 0:
        raise ValueError(f"max_iters must be >= 0, got {max_iters!r}")

    rates = _canonicalize_pair_floats(pair_rates, nonneg=True)
    lockups = _canonicalize_pair_floats(pair_lockup_hours, nonneg=True)
    evs = _canonicalize_pair_floats(pair_ev_eur, nonneg=False)
    shares = _canonicalize_leg_shares(pair_leg_shares)

    ll_all = optimize_bankroll_littles_law(
        rates,
        lockups,
        active_books=active,
        pair_leg_shares=shares,
        avg_stake_eur=stake,
        burst_z=z,
        min_active_weight=min_active_weight,
        regime_name=regime_name,
    )
    _, _, mu_bets, avg_leg_stake, expected_lockup, total_rate = _compute_book_exposure_stats(
        rates, lockups, shares, active_set, stake
    )

    pos_pairs: list[tuple[str, str, float, float]] = []
    pos_rates: dict[tuple[str, str], float] = {}
    for pair in SK_PAIRS_15:
        a, b = pair
        if a not in active_set or b not in active_set:
            continue
        r_ij = rates.get(pair, 0.0)
        ev_pos = max(0.0, evs.get(pair, 0.0))
        if r_ij > 0.0 and ev_pos > 0.0:
            pos_pairs.append((a, b, r_ij, ev_pos))
            pos_rates[pair] = r_ij

    if not pos_pairs:
        return BankrollAllocation(
            regime_name=regime_name,
            method="ev_weighted_fallback_littles_law",
            active_bookmakers=active,
            weights=ll_all.weights,
            mean_locked_eur_per_unit_day=ll_all.mean_locked_eur_per_unit_day,
            expected_lockup_hours=expected_lockup,
            active_daily_rate_total=total_rate,
            avg_stake_eur=stake,
            burst_z=z,
            objective_value=0.0,
        )

    def _objective(w: dict[str, float]) -> float:
        p_ok = {
            b: smooth_non_stockout(mu_bets[b], (w[b] * b_total) / avg_leg_stake[b])
            for b in active
        }
        return sum(r_ij * ev_pos * p_ok[a] * p_ok[b] for a, b, r_ij, ev_pos in pos_pairs)

    # Prefer positive-EV Little's Law warm start (breaks ties by giving 0 to non-+EV books).
    ll_pos = optimize_bankroll_littles_law(
        pos_rates,
        lockups,
        active_books=active,
        pair_leg_shares=shares,
        avg_stake_eur=stake,
        burst_z=z,
        min_active_weight=min_active_weight,
        regime_name=regime_name,
    )
    cand_w = dict(ll_pos.weights)
    cand_obj = _objective(cand_w)
    all_obj = _objective(ll_all.weights)
    if all_obj > cand_obj + 1e-12:
        cand_w = dict(ll_all.weights)
        cand_obj = all_obj

    # Deterministic pairwise coordinate ascent on the simplex preserving min_active_weight.
    steps = (0.20, 0.10, 0.05, 0.025, 0.01, 0.005, 0.002, 0.001, 0.0005)
    step_idx = 0
    iters_done = 0
    if len(active) > 1:
        while iters_done < max_iters and step_idx < len(steps):
            step = steps[step_idx]
            best_move: tuple[str, str, float] | None = None
            best_val = cand_obj
            for donor in active:
                slack = cand_w[donor] - min_active_weight
                if slack <= 1e-12:
                    continue
                delta = min(step, slack)
                for recv in active:
                    if recv == donor:
                        continue
                    cand_w[donor] -= delta
                    cand_w[recv] += delta
                    val = _objective(cand_w)
                    cand_w[donor] += delta
                    cand_w[recv] -= delta
                    if val > best_val + 1e-12:
                        best_val = val
                        best_move = (donor, recv, delta)
            iters_done += 1
            if best_move is None:
                step_idx += 1
            else:
                donor, recv, delta = best_move
                cand_w[donor] -= delta
                cand_w[recv] += delta
                cand_obj = best_val

    # Clean floating-point residual while keeping inactive books exact 0.0.
    weights = project_simplex_with_floor(cand_w, active, min_weight=min_active_weight)
    final_obj = _objective(weights)

    return BankrollAllocation(
        regime_name=regime_name,
        method="ev_weighted_poisson_simplex",
        active_bookmakers=active,
        weights=weights,
        mean_locked_eur_per_unit_day=ll_all.mean_locked_eur_per_unit_day,
        expected_lockup_hours=expected_lockup,
        active_daily_rate_total=total_rate,
        avg_stake_eur=stake,
        burst_z=z,
        objective_value=final_obj,
    )


def build_parametric_plans(
    allocation: BankrollAllocation,
    pair_rates: Mapping[tuple[str, str], float],
    pair_lockup_hours: Mapping[tuple[str, str], float],
    pair_ev_eur: Mapping[tuple[str, str], float],
    *,
    bankrolls: tuple[float, ...] = (500.0, 1000.0, 2000.0),
    pair_leg_shares: Mapping[tuple[str, str], tuple[float, float]] | None = None,
) -> list[ParametricBankrollPlan]:
    """Instantiate exact-cent EUR splits, turnover, stockout, and EV for abstract ``B``."""
    active_set = frozenset(_normalize_active_books(allocation.active_bookmakers))
    _validate_weights(allocation.weights)
    rates = _canonicalize_pair_floats(pair_rates, nonneg=True)
    lockups = _canonicalize_pair_floats(pair_lockup_hours, nonneg=True)
    evs = _canonicalize_pair_floats(pair_ev_eur, nonneg=False)
    shares = _canonicalize_leg_shares(pair_leg_shares)

    _, _, mu_bets, avg_leg_stake, _, total_rate = _compute_book_exposure_stats(
        rates, lockups, shares, active_set, allocation.avg_stake_eur
    )
    expected_daily_vol = total_rate * allocation.avg_stake_eur

    plans: list[ParametricBankrollPlan] = []
    for b_raw in bankrolls:
        b_total = float(b_raw)
        if not math.isfinite(b_total) or b_total < 0.0:
            raise ValueError(f"Invalid bankroll value: {b_raw!r}")
        alloc_eur = round_bankroll_exact_cents(b_total, allocation.weights)
        weights_pct = {b: allocation.weights.get(b, 0.0) * 100.0 for b in SK_BOOKMAKERS}
        max_conc: dict[str, int] = {}
        stockout_prob: dict[str, float] = {}
        for b in SK_BOOKMAKERS:
            cap_k = (
                int(math.floor((alloc_eur[b] + 1e-9) / avg_leg_stake[b]))
                if avg_leg_stake[b] > 0.0
                else 0
            )
            max_conc[b] = cap_k
            if b not in active_set or cap_k <= 0:
                stockout_prob[b] = 1.0
            else:
                stockout_prob[b] = max(
                    0.0,
                    min(1.0, 1.0 - poisson_cdf_non_stockout(mu_bets[b], cap_k - 1)),
                )

        expected_daily_ev = 0.0
        for pair in SK_PAIRS_15:
            a, b = pair
            if a not in active_set or b not in active_set:
                continue
            r_ij = rates.get(pair, 0.0)
            ev_pos = max(0.0, evs.get(pair, 0.0))
            if r_ij > 0.0 and ev_pos > 0.0:
                expected_daily_ev += (
                    r_ij * ev_pos * (1.0 - stockout_prob[a]) * (1.0 - stockout_prob[b])
                )

        turnover = (expected_daily_vol / b_total) if b_total > 0.0 else 0.0
        plans.append(
            ParametricBankrollPlan(
                regime_name=allocation.regime_name,
                total_bankroll_eur=b_total,
                allocations_eur=alloc_eur,
                weights_pct=weights_pct,
                max_concurrent_bets=max_conc,
                expected_daily_volume_eur=expected_daily_vol,
                capital_turnover_multiple=turnover,
                estimated_stockout_prob=stockout_prob,
                expected_daily_ev_eur=expected_daily_ev,
            )
        )
    return plans


def build_bankroll_report(
    snapshot: TelemetrySnapshot,
    pair_ev_eur: Mapping[tuple[str, str], float],
    *,
    target_daily_attempts: float = 20.0,
    avg_stake_eur: float = 10.0,
    bankrolls: tuple[float, ...] = (500.0, 1000.0, 2000.0),
    phase1_books: tuple[str, ...] = DEFAULT_PHASE1_BOOKS,
) -> BankrollReport:
    """Build 3-regime parametric bankroll report from a ``TelemetrySnapshot``."""
    target = float(target_daily_attempts)
    if not math.isfinite(target) or target < 0.0:
        raise ValueError(f"target_daily_attempts must be finite and >= 0, got {target_daily_attempts!r}")
    phase1 = _normalize_active_books(phase1_books)

    raw_rates: dict[tuple[str, str], float] = {}
    lockups: dict[tuple[str, str], float] = {}
    leg_shares: dict[tuple[str, str], tuple[float, float]] = {}

    for pair in SK_PAIRS_15:
        ps = snapshot.pair_stats.get(pair)
        if ps is None:
            raw_rates[pair] = 0.0
            lockups[pair] = DEFAULT_LOCKUP_HOURS
            leg_shares[pair] = (0.5, 0.5)
            continue
        raw_rates[pair] = max(0.0, float(ps.freq_per_day_market))
        if ps.lockup_hours.mean is not None and ps.lockup_hours.mean > 0.0:
            lockups[pair] = float(ps.lockup_hours.mean)
        elif ps.lockup_hours.p50 is not None and ps.lockup_hours.p50 > 0.0:
            lockups[pair] = float(ps.lockup_hours.p50)
        else:
            lockups[pair] = DEFAULT_LOCKUP_HOURS
        s1_share = max(0.05, min(0.95, float(ps.avg_leg1_stake_share)))
        leg_shares[pair] = (s1_share, 1.0 - s1_share)

    total_raw_rate = sum(raw_rates.values())
    if total_raw_rate > 0.0 and target > 0.0:
        scale = target / total_raw_rate
        scaled_rates = {p: r * scale for p, r in raw_rates.items()}
        scaling_note = (
            f"Empirical freq_per_day_market summed to {total_raw_rate:.3f}/day; "
            f"scaled by {scale:.4f}x to target_daily_attempts={target:.1f}/day."
        )
    else:
        scaled_rates = dict(raw_rates)
        scaling_note = (
            f"Zero empirical rate sum ({total_raw_rate:.3f}/day) or target_daily_attempts={target:.1f}; "
            "no scaling applied (uniform fallback)."
        )

    alloc_ll = optimize_bankroll_littles_law(
        scaled_rates,
        lockups,
        active_books=ELIGIBLE_SK_BOOKMAKERS,
        pair_leg_shares=leg_shares,
        avg_stake_eur=avg_stake_eur,
        regime_name="all6_opportunity_littles_law",
    )
    alloc_ev = optimize_bankroll_ev_weighted(
        scaled_rates,
        lockups,
        pair_ev_eur,
        total_bankroll_eur=1000.0,
        active_books=ELIGIBLE_SK_BOOKMAKERS,
        pair_leg_shares=leg_shares,
        avg_stake_eur=avg_stake_eur,
        regime_name="all6_ev_weighted",
    )
    alloc_p1 = optimize_bankroll_ev_weighted(
        scaled_rates,
        lockups,
        pair_ev_eur,
        total_bankroll_eur=1000.0,
        active_books=phase1,
        pair_leg_shares=leg_shares,
        avg_stake_eur=avg_stake_eur,
        regime_name="phase1_micro_live_subset",
    )

    allocations = [alloc_ll, alloc_ev, alloc_p1]
    plans: list[ParametricBankrollPlan] = []
    for alloc in allocations:
        plans.extend(
            build_parametric_plans(
                alloc,
                scaled_rates,
                lockups,
                pair_ev_eur,
                bankrolls=bankrolls,
                pair_leg_shares=leg_shares,
            )
        )

    excluded = tuple(b for b in SK_BOOKMAKERS if b not in phase1)
    notes = [
        "Strictly abstract parametric bankroll B only; zero real account balances used.",
        f"Scope restricted to the {len(ELIGIBLE_SK_BOOKMAKERS)} SK bookmakers (Stake excluded everywhere).",
        scaling_note,
        "expected_daily_ev_eur counts positive-EV pairs only (negative-EV opportunities skipped), "
        "weighted by joint Poisson arrival non-stockout P(X_a <= K_a - 1) * P(X_b <= K_b - 1).",
        f"phase1_micro_live_subset restricts active books to {phase1}; excluded books {excluded} are exactly 0.0%.",
    ]
    return BankrollReport(allocations=allocations, parametric_plans=plans, notes=notes)
