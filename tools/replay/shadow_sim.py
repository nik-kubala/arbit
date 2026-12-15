#!/usr/bin/env python3
"""Deterministic multi-day R16 Shadow-Execution Replay Simulator for surebet-scanner.

CALIBRATED OFFLINE SIMULATION DISCLAIMER
----------------------------------------
This simulator is a deterministic, strictly offline discrete-event model designed
to prove internal R16 policy compliance and measure sensitivity to operational
assumptions (reaction latency, odds drift, bookmaker rejection rates, stake caps,
and storno mechanics). It NEVER contacts live bookmakers, remote servers, Telegram,
or Chrome profiles, and it CANNOT predict whether a real bookmaker will accept,
limit, or cancel any live bet. All financial numbers are calibrated offline
simulation outputs, NOT live financial guarantees.

CLI examples:
    python3 tools/replay/shadow_sim.py --days 30 --seed 20261215 --sweep --out-dir tools/replay/results
    python3 tools/replay/shadow_sim.py --fast --seed 20261215 --out-dir /tmp/replay-fast
"""
from __future__ import annotations

import argparse
import heapq
import json
import math
import random
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.replay.market_stream import (  # noqa: E402
    BookmakerProfile,
    EpisodeSpec,
    TWO_LEG_PAIR_WEIGHTS,
    build_bookmaker_profiles,
    generate_market_stream,
)
from tools.replay.r16_bridge import (  # noqa: E402
    SimBetTrackerLedger,
    allocation_presentation,
    alternative,
    best_counterpart_whole,
    build_validated_policy,
    calc_stakes,
    caps_whole,
    classify_opportunities,
    compute_arb_analytics_for_episodes,
    consistency,
    load_assisted_storno_rules,
    make_freshness_policy,
    order_indices_storno,
    owner_policy_file_env,
    pair_storno_risk,
    parse_pair_books,
    scenario_nets_cents,
    settlement_tiers,
)
from tools.replay.snapshot_replay import (  # noqa: E402
    DEFAULT_LOW_SAMPLE_THRESHOLD,
    DEFAULT_MAX_EPISODES,
    build_low_sample_info,
    run_snapshot_sweeps,
)

SIMULATION_DISCLAIMER = (
    "CALIBRATED OFFLINE SIMULATION — NOT A LIVE FINANCIAL GUARANTEE. "
    "This simulator executes the real surebet-scanner R16 policy, whole-euro allocation, "
    "storno ordering, freshness, and same-direction modules against a synthetic calibrated "
    "7-bookmaker market stream. It proves internal policy compliance and measures sensitivity "
    "to reaction latency, odds drift, rejection rates, stake caps, and storno mechanics; it "
    "cannot predict whether a real bookmaker will accept, limit, or cancel any live bet."
)

# Cap regimes (pre-trade account cap reduction after N accepted tickets + mid-exec surprise cap)
CAP_REGIMES: dict[str, dict[str, Any]] = {
    "none": {
        "description": "Baseline bookmaker caps only; no account cap drops or surprise leg-2 caps.",
        "drops": {},
        "surprise_leg2_cap_prob": 0.0,
        "surprise_cap_cents_by_book": {},
    },
    "mild": {
        "description": "Tipos drops 20 EUR -> 10 EUR after 8 accepted tickets; 4% surprise leg-2 cap.",
        "drops": {"Tipos": {"after_accepted": 8, "new_cap_cents": 1000}},
        "surprise_leg2_cap_prob": 0.04,
        "surprise_cap_cents_by_book": {"Tipos": 1013, "MonacoBetSK": 1000, "Synottip": 1200},
    },
    "tipos_drop": {
        "description": "Tipos drops 20 EUR -> 4.13 EUR (floored to 4 EUR whole) after 6 accepted tickets; 8% surprise leg-2 cap on soft books.",
        "drops": {"Tipos": {"after_accepted": 6, "new_cap_cents": 413}},
        "surprise_leg2_cap_prob": 0.08,
        "surprise_cap_cents_by_book": {"Tipos": 413, "MonacoBetSK": 613, "Synottip": 813},
    },
    "severe": {
        "description": "Severe multi-book limiting: Tipos 20->4.13 EUR, Synottip 30->6.13 EUR, MonacoBetSK 25->5.13 EUR, NikeSK 40->10.13 EUR; 14% surprise leg-2 cap.",
        "drops": {
            "Tipos": {"after_accepted": 4, "new_cap_cents": 413},
            "Synottip": {"after_accepted": 5, "new_cap_cents": 613},
            "MonacoBetSK": {"after_accepted": 4, "new_cap_cents": 513},
            "NikeSK": {"after_accepted": 10, "new_cap_cents": 1013},
        },
        "surprise_leg2_cap_prob": 0.14,
        "surprise_cap_cents_by_book": {
            "Tipos": 413,
            "Synottip": 613,
            "MonacoBetSK": 513,
            "NikeSK": 1013,
            "FortunaSK": 1213,
        },
    },
}


@dataclass(frozen=True)
class SimConfig:
    label: str = "r16_baseline"
    # R16 execution policy parameters (validated through surebet.execution_policy.validate)
    stake_eur: float = 25.0
    leg_limit_eur: float = 15.0
    daily_limit: int = 4
    daily_cap_eur: float = 0.0
    start_hm: str = "08:00"
    end_hm: str = "22:00"
    spacing_min: int = 0
    two_only: bool = True
    min_profit_pct: float = 0.5
    # Operational & market microstructure parameters
    reaction_latency_sec: float = 5.0
    leg_ordering: str = "storno"  # 'storno' | 'naive_outcome' | 'naive_worst_first'
    leg2_reject_rate: float = 0.15
    cap_regime: str = "tipos_drop"
    drift_mult: float = 1.0
    allow_rescue_hedge: bool = True
    verify_owner_stake_file: bool = False  # set True on baseline/tests to exercise owner_stake IO


@dataclass
class PairBucket:
    detected: int = 0
    eligible: int = 0
    leg1_accepted: int = 0
    filled: int = 0
    storno_triggered: int = 0
    storno_succeeded: int = 0
    phone_storno_incidents: int = 0
    no_storno_incidents: int = 0
    unhedged: int = 0
    rescue_hedged: int = 0
    nominal_roi_sum: float = 0.0
    attempted_nominal_roi_sum: float = 0.0
    turnover_cents: int = 0
    realized_pnl_cents: int = 0
    expected_pnl_cents: float = 0.0
    equity_cents: int = 0
    peak_equity_cents: int = 0
    max_drawdown_cents: int = 0

    def record_pnl(self, realized_c: int, expected_c: float) -> None:
        self.realized_pnl_cents += realized_c
        self.expected_pnl_cents += expected_c
        self.equity_cents += realized_c
        if self.equity_cents > self.peak_equity_cents:
            self.peak_equity_cents = self.equity_cents
        dd = self.peak_equity_cents - self.equity_cents
        if dd > self.max_drawdown_cents:
            self.max_drawdown_cents = dd

    def to_summary(self) -> dict[str, Any]:
        turnover_eur = self.turnover_cents / 100.0
        realized_pnl_eur = self.realized_pnl_cents / 100.0
        expected_pnl_eur = self.expected_pnl_cents / 100.0
        nom_roi = (
            (self.attempted_nominal_roi_sum / self.leg1_accepted)
            if self.leg1_accepted
            else ((self.nominal_roi_sum / self.eligible) if self.eligible else 0.0)
        )
        realized_roi = (100.0 * self.realized_pnl_cents / self.turnover_cents) if self.turnover_cents else 0.0
        expected_roi = (100.0 * self.expected_pnl_cents / self.turnover_cents) if self.turnover_cents else 0.0
        capture = (expected_roi / nom_roi) if nom_roi > 1e-9 else 0.0
        return {
            "detected": self.detected,
            "eligible": self.eligible,
            "leg1_accepted": self.leg1_accepted,
            "filled": self.filled,
            "fill_rate_pct": round(100.0 * self.filled / self.eligible, 2) if self.eligible else 0.0,
            "nominal_roi_pct": round(nom_roi, 3),
            "realized_roi_pct": round(realized_roi, 3),
            "expected_net_roi_pct": round(expected_roi, 3),
            "roi_capture_ratio": round(capture, 4),
            "turnover_eur": round(turnover_eur, 2),
            "net_pnl_eur": round(realized_pnl_eur, 2),
            "expected_net_pnl_eur": round(expected_pnl_eur, 2),
            "worst_drawdown_eur": round(self.max_drawdown_cents / 100.0, 2),
            "storno_triggered": self.storno_triggered,
            "storno_succeeded": self.storno_succeeded,
            "storno_trigger_rate_pct": round(100.0 * self.storno_triggered / self.leg1_accepted, 2)
            if self.leg1_accepted
            else 0.0,
            "storno_success_rate_pct": round(100.0 * self.storno_succeeded / self.storno_triggered, 2)
            if self.storno_triggered
            else 0.0,
            "phone_storno_incidents": self.phone_storno_incidents,
            "phone_only_storno_rate_pct": round(100.0 * self.phone_storno_incidents / self.storno_triggered, 2)
            if self.storno_triggered
            else 0.0,
            "no_storno_incidents": self.no_storno_incidents,
            "unhedged": self.unhedged,
            "unhedged_exposure_rate_pct": round(100.0 * self.unhedged / self.leg1_accepted, 2)
            if self.leg1_accepted
            else 0.0,
            "rescue_hedged": self.rescue_hedged,
        }


def _pair_group(books: list[str]) -> str:
    bset = set(books)
    online_core = {"FortunaSK", "NikeSK", "Tipos"}
    if "Stake" in bset and (bset & online_core):
        return "Stake x {FortunaSK,NikeSK,Tipos}"
    if "Synottip" in bset and (bset & online_core):
        return "Synottip x {FortunaSK,NikeSK,Tipos}"
    if "Stake" in bset or "Synottip" in bset:
        return "Other_NonOnline_Storno"
    return "OnlineStorno x OnlineStorno"


def _evolve_leg_price(
    price: float,
    fair_prob: float,
    prof: BookmakerProfile,
    is_soft: bool,
    base_tau_s: float,
    dt_sec: float,
    drift_mult: float,
    rng: random.Random,
) -> tuple[float, bool]:
    """Continuous-time exponential hazard drift + micro-tick evolution over dt_sec.

    Returns (new_price, jumped_correction).
    """
    if dt_sec <= 0.0:
        return price, False
    # Fair market price with normal vig on this bookmaker
    target_price = max(1.04, 1.0 / (fair_prob * (1.0 + prof.vig_rate * 0.85)))
    # Soft/mispriced leg has much higher hazard rate of snapping back toward fair value
    soft_factor = 1.0 if is_soft else 0.16
    hazard = (soft_factor * prof.drift_speed_mult * drift_mult) / max(1.0, base_tau_s)
    p_jump = 1.0 - math.exp(-hazard * dt_sec)
    jumped = False
    new_price = price
    if rng.random() < p_jump:
        jumped = True
        if new_price > target_price:
            # Pull 65% to 105% of the mispricing gap back toward vig-adjusted fair price
            pull = rng.uniform(0.65, 1.05)
            new_price = new_price - pull * (new_price - target_price)
        else:
            # Small adverse move even on non-soft legs
            new_price = new_price * rng.uniform(0.955, 0.992)
    else:
        # Subtle continuous micro-drift proportional to sqrt(dt)
        sigma = 0.0022 * math.sqrt(dt_sec) * (1.3 if is_soft else 0.6)
        drift_bias = -0.0005 * dt_sec if (is_soft and new_price > target_price) else 0.0
        new_price = new_price * (1.0 + drift_bias + rng.gauss(0.0, sigma))
    new_price = round(max(1.03, new_price), 2)
    return new_price, jumped


def _choose_exec_order(
    leg_dicts: list[dict[str, Any]],
    mode: str,
) -> list[int]:
    if mode == "storno":
        return order_indices_storno(leg_dicts)
    if mode == "naive_outcome":
        return list(range(len(leg_dicts)))
    if mode == "naive_worst_first":
        return list(reversed(order_indices_storno(leg_dicts)))
    raise ValueError(f"Unknown leg_ordering mode: {mode!r}")


def _simulate_storno(
    book: str,
    prof: BookmakerProfile,
    elapsed_since_accept_s: float,
    time_to_kickoff_s: float,
    market_jumped: bool,
    rng: random.Random,
) -> tuple[bool, str]:
    """Simulate R16 storno outcome grounded in assisted.js rules.

    Returns (succeeded, status_tag).
    """
    if book == "Stake":
        return False, "no_storno_stake"
    if book == "Synottip":
        # assisted.js: phone-only request, >=10 min before kickoff, >=10 min window
        if time_to_kickoff_s < 600.0:
            return False, "phone_storno_too_close_to_kickoff"
        prob = prof.phone_storno_prob * (0.75 if market_jumped else 1.0)
        return (rng.random() < prob), "phone_storno"
    # Online verified storno (FortunaSK 10m, NikeSK 5m, Tipos 60s, TipsportSK/MonacoBetSK 30s)
    if time_to_kickoff_s <= 0.0 or elapsed_since_accept_s > prof.storno_window_sec:
        return False, "online_storno_window_expired"
    # Closer to edge of short window or market jump reduces online cancellation success
    # (assisted.js: conditional online storno, unavailable when opportunity closes/suspends)
    window_ratio = elapsed_since_accept_s / max(1.0, prof.storno_window_sec)
    edge_penalty = 1.0 - 0.35 * max(0.0, window_ratio - 0.35) / 0.65
    jump_penalty = 0.62 if market_jumped else 1.0
    prob = max(0.05, min(0.96, prof.online_storno_prob * edge_penalty * jump_penalty))
    return (rng.random() < prob), "online_storno"


def _settle_due(
    pending_heap: list[tuple[float, int, dict[str, Any]]],
    now_ts: float,
    ledger: SimBetTrackerLedger,
) -> None:
    while pending_heap and pending_heap[0][0] <= now_ts:
        settle_ts, _, item = heapq.heappop(pending_heap)
        settle_us = int(settle_ts * 1_000_000)
        for leg_info in item["accepted_legs"]:
            ledger.settle_ticket(
                item["op_id"],
                leg_info["ticket_id"],
                leg_info["bookmaker"],
                leg_info["stake_cents"],
                leg_info["gross_cents"],
                leg_info["result"],
                settle_us,
            )
        ledger.close_operation(item["op_id"], settle_us + 2)


def _detect_step_a(
    ep: EpisodeSpec,
    stake_eur: float,
    min_profit_pct: float,
    fresh_policy: Any,
) -> dict[str, Any]:
    """Run real R16 Step-A detection (classify_opportunities, alternative, settlement_tiers,
    allocation_presentation, consistency.evaluate_price_anomalies) for one EpisodeSpec."""
    ops = classify_opportunities(
        [ep.event],
        total_stake=stake_eur,
        min_profit=min_profit_pct,
        max_age_sec=fresh_policy.candidate_ttl_sec,
        round_to=1.0,
        now=ep.detected_at,
    )
    found = ops.confirmed + ops.provisional
    if not found:
        return {"status": "skipped_stale_or_below_min"}
    sb = found[0]
    dup_triggered = False
    dup_resolved = False
    sb_books = [l.bookmaker for l in sb.legs]
    if len(set(sb_books)) != len(sb_books):
        dup_triggered = True
        alt = alternative(
            sb,
            total_stake=stake_eur,
            max_age_sec=fresh_policy.candidate_ttl_sec,
            round_to=1.0,
            min_profit=min_profit_pct,
            now=ep.detected_at,
        )
        if alt is None:
            return {"status": "duplicate_alt_none", "dup_triggered": True}
        dup_resolved = True
        sb = alt

    leg_dicts = [
        dict(
            ep.leg_native_meta[(l.outcome, l.bookmaker)],
            price=float(l.price),
            stake=float(l.stake),
            updated=float(l.updated) if l.updated is not None else ep.detected_at,
            market=sb.market,
        )
        for l in sb.legs
    ]
    tiers = settlement_tiers(ep.sport, sb.market, leg_dicts)
    pres_det = allocation_presentation(
        sb, total_stake=None, sport=ep.sport, settlement="verified", klass="confirmed"
    )
    if not pres_det.get("valid"):
        return {
            "status": "presentation_invalid",
            "dup_triggered": dup_triggered,
            "dup_resolved": dup_resolved,
            "tiers": tiers,
            "leg_dicts": leg_dicts,
        }
    anom = consistency.evaluate_price_anomalies(sb, now=ep.detected_at, policy=fresh_policy)
    return {
        "status": "ok",
        "sb": sb,
        "dup_triggered": dup_triggered,
        "dup_resolved": dup_resolved,
        "leg_dicts": leg_dicts,
        "tiers": tiers,
        "anom": anom,
    }


def simulate_single_run(
    episodes: list[EpisodeSpec],
    cfg: SimConfig,
    *,
    exec_seed: int,
    profiles: dict[str, BookmakerProfile] | None = None,
    compact_closed_days: bool = True,
    precomputed_step_a: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run one deterministic discrete-event shadow replay over `episodes`."""
    rng = random.Random(exec_seed)
    profs = profiles or build_bookmaker_profiles()
    fresh_policy = make_freshness_policy()
    assisted_rules = load_assisted_storno_rules()
    cap_spec = CAP_REGIMES[cfg.cap_regime]

    policy_raw = build_validated_policy(
        stake=cfg.stake_eur,
        leg_limit=cfg.leg_limit_eur,
        daily_limit=cfg.daily_limit,
        daily_cap=cfg.daily_cap_eur,
        start=cfg.start_hm,
        end=cfg.end_hm,
        spacing=cfg.spacing_min,
        two_only=cfg.two_only,
    )
    if cfg.verify_owner_stake_file:
        with owner_policy_file_env(policy_raw) as loaded:
            policy = dict(loaded)
    else:
        policy = dict(policy_raw)

    ledger = SimBetTrackerLedger(
        {bk: p.base_cap_eur for bk, p in profs.items()},
        compact_closed_days=compact_closed_days,
    )
    live_caps_cents: dict[str, int] = {
        bk: int(round(p.base_cap_eur * 100)) for bk, p in profs.items()
    }
    accepted_by_book: Counter[str] = Counter()
    cap_drop_triggered: set[str] = set()
    cap_drop_events: list[dict[str, Any]] = []

    pending_settlements: list[tuple[float, int, dict[str, Any]]] = []
    settle_seq = 0
    op_counter = 0

    # Aggregate counters
    counts: Counter[str] = Counter()
    policy_blocks: Counter[str] = Counter()
    reval_reasons: Counter[str] = Counter()
    tier_counts: Counter[str] = Counter()
    storno_detail: Counter[str] = Counter()

    overall = PairBucket()
    by_pair: dict[str, PairBucket] = defaultdict(PairBucket)
    by_group: dict[str, PairBucket] = defaultdict(PairBucket)

    try:
        for ep_idx, ep in enumerate(episodes):
            _settle_due(pending_settlements, ep.detected_at, ledger)
            counts["stream_episodes"] += 1

            # --- Step A: Real R16 arbitrage detection & classification ---
            step_a = (
                precomputed_step_a[ep_idx]
                if precomputed_step_a is not None
                else _detect_step_a(ep, policy["stake"], cfg.min_profit_pct, fresh_policy)
            )
            status_a = step_a["status"]
            if status_a == "skipped_stale_or_below_min":
                counts["skipped_stale_or_below_min"] += 1
                continue
            counts["detected"] += 1
            if step_a.get("dup_triggered"):
                counts["duplicate_alt_triggered"] += 1
            if status_a == "duplicate_alt_none":
                counts["duplicate_alt_none"] += 1
                continue
            if step_a.get("dup_resolved"):
                counts["duplicate_alt_resolved"] += 1

            leg_dicts = [dict(ld) for ld in step_a["leg_dicts"]]
            tiers = step_a["tiers"]
            tier_counts[f"{tiers['completed']}/{tiers['postponement']}"] += 1

            pair_key = (
                " x ".join(sorted(l["bookmaker"] for l in leg_dicts))
                if len(leg_dicts) == 2
                else f"3-way:{'+'.join(sorted(l['bookmaker'] for l in leg_dicts))}"
            )
            grp_key = _pair_group([l["bookmaker"] for l in leg_dicts])

            overall.detected += 1
            by_pair[pair_key].detected += 1
            by_group[grp_key].detected += 1

            if status_a == "presentation_invalid":
                counts["presentation_invalid"] += 1
                continue

            sb = step_a["sb"]
            anom = step_a["anom"]
            if sb.profit_pct >= fresh_policy.high_profit_threshold_pct:
                counts["high_roi_10_count"] += 1
            if fresh_policy.requires_high_roi_review(sb.profit_pct) or anom.requires_review:
                counts["high_roi_20_review_count"] += 1

            needs_reval_flags = []
            for ld in leg_dicts:
                age_s = ep.detected_at - ld["updated"]
                needs_reval_flags.append(
                    fresh_policy.requires_fresh_confirmation(
                        age_s,
                        force_fresh=anom.requires_recheck,
                        profit_pct=sb.profit_pct,
                    )
                )

            cur_prices = [float(ld["price"]) for ld in leg_dicts]
            cur_updated = [float(ld["updated"]) for ld in leg_dicts]
            cur_ts = ep.detected_at

            if any(needs_reval_flags):
                counts["reval_network_called"] += 1
                delays = []
                for idx, need in enumerate(needs_reval_flags):
                    if not need:
                        continue
                    prof = profs[leg_dicts[idx]["bookmaker"]]
                    d = rng.uniform(prof.reval_delay_min_s, prof.reval_delay_max_s)
                    if rng.random() < 0.04:
                        d = rng.uniform(7.0, 10.6)
                    delays.append(d)
                reval_delay = max(delays)
                if reval_delay > 10.0:
                    counts["reval_invalidated"] += 1
                    reval_reasons["reval_timeout"] += 1
                    continue
                cur_ts += reval_delay
                for idx, ld in enumerate(leg_dicts):
                    prof = profs[ld["bookmaker"]]
                    is_soft = ld["outcome"] == ep.soft_outcome and ld["bookmaker"] == ep.soft_bookmaker
                    new_p, _ = _evolve_leg_price(
                        cur_prices[idx],
                        ep.fair_probs[ld["outcome"]],
                        prof,
                        is_soft,
                        ep.base_drift_tau_s,
                        reval_delay,
                        cfg.drift_mult,
                        rng,
                    )
                    cur_prices[idx] = new_p
                    if needs_reval_flags[idx]:
                        cur_updated[idx] = cur_ts

                # Recompute post-revalidation profitability via real calc_stakes
                inv_sum = sum(1.0 / p for p in cur_prices)
                if inv_sum >= 1.0:
                    counts["reval_invalidated"] += 1
                    reval_reasons["reval_price_drifted"] += 1
                    continue
                try:
                    reval_profit, _ = calc_stakes(cur_prices, policy["stake"], round_to=1.0)
                except ValueError:
                    counts["reval_invalidated"] += 1
                    reval_reasons["reval_invalid_calc"] += 1
                    continue
                if reval_profit < cfg.min_profit_pct:
                    counts["reval_invalidated"] += 1
                    reval_reasons["reval_below_min_profit"] += 1
                    continue

                # Check real PrematchFreshnessPolicy.check_publish_freshness() on every leg
                fresh_ok = True
                for idx in range(len(leg_dicts)):
                    ok_f, f_reason = fresh_policy.check_publish_freshness(
                        cur_ts - cur_updated[idx],
                        trusted_confirmation=True,
                        profit_pct=reval_profit,
                    )
                    if not ok_f:
                        fresh_ok = False
                        reval_reasons[f"reval_{f_reason}"] += 1
                        break
                    # ROI >= 20% requires post-detection confirmation
                    if fresh_policy.requires_high_roi_review(reval_profit) and cur_updated[idx] < ep.detected_at:
                        fresh_ok = False
                        reval_reasons["reval_high_roi_not_post_detection"] += 1
                        break
                if not fresh_ok:
                    counts["reval_invalidated"] += 1
                    continue
                counts["reval_confirmed"] += 1
                nominal_roi_post_reval = reval_profit
            else:
                counts["reval_fresh_enough"] += 1
                fresh_ok = True
                for idx in range(len(leg_dicts)):
                    ok_f, f_reason = fresh_policy.check_publish_freshness(
                        cur_ts - cur_updated[idx],
                        trusted_confirmation=True,
                        profit_pct=sb.profit_pct,
                    )
                    if not ok_f:
                        fresh_ok = False
                        counts["reval_invalidated"] += 1
                        reval_reasons[f"fresh_{f_reason}"] += 1
                        break
                if not fresh_ok:
                    continue
                nominal_roi_post_reval = sb.profit_pct

            # Update leg dicts with post-revalidation confirmed prices
            for idx, ld in enumerate(leg_dicts):
                ld["price"] = cur_prices[idx]

            # --- Step C: Real R16 Policy & Whole-Euro Allocation Gate ---
            exec_order = _choose_exec_order(leg_dicts, cfg.leg_ordering)
            now_us = int(cur_ts * 1_000_000)
            row = {
                "event_id": ep.event_id,
                "canonical_market": sb.market,
                "sport": ep.sport,
                "home": ep.home,
                "away": ep.away,
                "start": int(ep.kickoff_at),
                "settlement": "verified",
                "klass": "confirmed",
                "event": {"sport": ep.sport},
                "legs": leg_dicts,
            }
            gate = ledger.allocate_and_check_policy(
                row,
                now_us,
                policy,
                live_caps_cents,
                order=exec_order,
                min_profit_pct=cfg.min_profit_pct,
                step_cents=100,
            )
            if not gate["allowed"]:
                counts["policy_or_alloc_blocked"] += 1
                seen_fields = {str(b.get("field", "unknown")) for b in gate["blocks"]}
                for fld in sorted(seen_fields):
                    policy_blocks[fld] += 1
                continue

            variant = gate["variant"]
            planned_stakes = list(variant["stakes_minor"])
            # Theoretical continuous nominal ROI at confirmation (apples-to-apples pre-rounding/pre-execution)
            cont_inv = sum(1.0 / p for p in cur_prices)
            nominal_cont_roi = ((1.0 / cont_inv) - 1.0) * 100.0 if cont_inv < 1.0 else nominal_roi_post_reval

            counts["eligible_attempts"] += 1
            overall.eligible += 1
            overall.nominal_roi_sum += nominal_cont_roi
            by_pair[pair_key].eligible += 1
            by_pair[pair_key].nominal_roi_sum += nominal_cont_roi
            by_group[grp_key].eligible += 1
            by_group[grp_key].nominal_roi_sum += nominal_cont_roi

            # --- Step D: Realistic Two-Tab Sequential Leg Execution (Leg 1 -> Leg 2 [-> Leg 3]) ---
            first_idx = exec_order[0]
            first_leg = leg_dicts[first_idx]
            first_prof = profs[first_leg["bookmaker"]]
            t_confirm_ts = cur_ts

            # D1: Pre-Leg-1 reaction & slip submission on Tab 1.
            # Human operator sees Leg 1's CURRENT price on Tab 1 before clicking Submit;
            # Leg 2 on Tab 2 drifts unobserved until the operator switches tabs after Leg 1 acceptance!
            leg1_submit_delay = rng.uniform(0.55, 1.35)
            dt_tab1 = 0.55 * cfg.reaction_latency_sec + leg1_submit_delay
            cur_ts += dt_tab1
            is_soft_1 = first_leg["outcome"] == ep.soft_outcome and first_leg["bookmaker"] == ep.soft_bookmaker
            new_p1, jumped_1 = _evolve_leg_price(
                cur_prices[first_idx],
                ep.fair_probs[first_leg["outcome"]],
                first_prof,
                is_soft_1,
                ep.base_drift_tau_s,
                dt_tab1,
                cfg.drift_mult,
                rng,
            )
            cur_prices[first_idx] = new_p1

            # Operator checks Tab 1 visible price against HUD snapshot of other leg(s) BEFORE clicking Bet:
            if sum(1.0 / p for p in cur_prices) >= 1.0:
                counts["aborted_pre_leg1_drift"] += 1
                continue
            try:
                pre_profit, _ = calc_stakes(cur_prices, sum(planned_stakes) / 100.0, round_to=1.0)
            except ValueError:
                counts["aborted_pre_leg1_drift"] += 1
                continue
            if pre_profit < cfg.min_profit_pct:
                counts["aborted_pre_leg1_drift"] += 1
                continue

            # Check surprise cap on Leg 1 too (harmless pre-execution scale-down if hit on Leg 1!)
            eff_cap1_cents = live_caps_cents[first_leg["bookmaker"]]
            surprise_cap1 = cap_spec["surprise_cap_cents_by_book"].get(first_leg["bookmaker"])
            if surprise_cap1 and surprise_cap1 < eff_cap1_cents and rng.random() < cap_spec["surprise_leg2_cap_prob"]:
                eff_cap1_cents = surprise_cap1
                counts["surprise_leg1_cap_events"] += 1

            # Recompute Leg 1 planned stake if Leg 1 shifted or hit a surprise cap before submission
            if len(leg_dicts) == 2:
                sec_idx = exec_order[1]
                cap0 = caps_whole(policy, live_caps_cents[leg_dicts[sec_idx]["bookmaker"]])
                max_s1_eur = min(
                    int(caps_whole(policy, eff_cap1_cents)["leg_cap_euros"]),
                    planned_stakes[first_idx] // 100,
                )
                if max_s1_eur < 1:
                    counts["aborted_pre_leg1_cap"] += 1
                    continue
                s2_eur, w_pre = best_counterpart_whole(
                    max_s1_eur * 100, cur_prices[first_idx], cur_prices[sec_idx], cap0
                )
                if s2_eur < 1 or w_pre is None or w_pre <= 0:
                    counts["aborted_pre_leg1_drift"] += 1
                    continue
                stake1_cents = max_s1_eur * 100
            else:
                max_s1_eur = min(
                    int(caps_whole(policy, eff_cap1_cents)["leg_cap_euros"]),
                    planned_stakes[first_idx] // 100,
                )
                if max_s1_eur < 1:
                    counts["aborted_pre_leg1_cap"] += 1
                    continue
                stake1_cents = max_s1_eur * 100

            # Leg 1 acceptance check (rejection before Leg 1 opens = harmless!)
            soft_bonus_1 = 1.25 if is_soft_1 else 0.80
            anom_bonus_1 = 2.0 if ep.roi_regime == "anomaly_20_plus" else (1.35 if ep.roi_regime == "high_10_20" else 1.0)
            p_rej_1 = min(0.88, 0.80 * cfg.leg2_reject_rate * first_prof.reject_mult * soft_bonus_1 * anom_bonus_1)
            if jumped_1:
                p_rej_1 = min(0.94, p_rej_1 + 0.22)
            op_counter += 1
            op_id = f"sim-op-{op_counter:06d}"

            if rng.random() < p_rej_1:
                counts["leg1_rejected"] += 1
                ledger.open_operation(op_id, row, int(cur_ts * 1_000_000))
                ledger.record_ticket_rejected(
                    op_id,
                    f"{op_id}-t0",
                    first_idx,
                    first_leg,
                    stake1_cents,
                    cur_prices[first_idx],
                    int(cur_ts * 1_000_000),
                )
                ledger.close_operation(op_id, int(cur_ts * 1_000_000) + 1)
                continue

            # --- Leg 1 ACCEPTED! Operation is now LIVE & EXPOSED ---
            leg1_acc_ts = cur_ts
            leg1_price = cur_prices[first_idx]
            ledger.open_operation(op_id, row, int(leg1_acc_ts * 1_000_000))
            ledger.record_ticket_accepted(
                op_id,
                f"{op_id}-t0",
                first_idx,
                first_leg,
                stake1_cents,
                leg1_price,
                int(leg1_acc_ts * 1_000_000),
            )
            accepted_legs: list[dict[str, Any]] = [
                {
                    "orig_idx": first_idx,
                    "ticket_id": f"{op_id}-t0",
                    "bookmaker": first_leg["bookmaker"],
                    "outcome": first_leg["outcome"],
                    "stake_cents": stake1_cents,
                    "price": leg1_price,
                    "accepted_ts": leg1_acc_ts,
                }
            ]
            _record_book_accept_and_maybe_drop_cap(
                first_leg["bookmaker"],
                accepted_by_book,
                cap_spec,
                live_caps_cents,
                cap_drop_triggered,
                cap_drop_events,
                ep.day_index,
                leg1_acc_ts,
            )

            counts["leg1_accepted"] += 1
            for bucket in (overall, by_pair[pair_key], by_group[grp_key]):
                bucket.leg1_accepted += 1
                bucket.attempted_nominal_roi_sum += nominal_cont_roi

            # --- Phase D2: Sequential execution of remaining leg(s) ---
            remaining_ok = True
            last_leg_jumped = False
            leg2_was_hard_rejected = False
            drifted_leg2_price: float | None = None
            drifted_leg2_book: str | None = None
            drifted_leg2_outcome: str | None = None

            for step_pos, next_idx in enumerate(exec_order[1:], start=1):
                next_leg = leg_dicts[next_idx]
                next_bk = next_leg["bookmaker"]
                next_prof = profs[next_bk]
                submit_delay = rng.uniform(0.60, 1.55)
                dt_switch = 0.45 * cfg.reaction_latency_sec + submit_delay
                cur_ts += dt_switch
                # Remaining leg on Tab 2 has been drifting unobserved since t_confirm_ts!
                dt_unobserved = cur_ts - t_confirm_ts

                is_soft_next = (
                    next_leg["outcome"] == ep.soft_outcome and next_bk == ep.soft_bookmaker
                )
                new_p, jumped = _evolve_leg_price(
                    cur_prices[next_idx],
                    ep.fair_probs[next_leg["outcome"]],
                    next_prof,
                    is_soft_next,
                    ep.base_drift_tau_s,
                    dt_unobserved,
                    cfg.drift_mult,
                    rng,
                )
                cur_prices[next_idx] = new_p
                last_leg_jumped = last_leg_jumped or jumped

                # Check surprise mid-execution stake cap drop (e.g. Tipos 4.13 EUR -> 4 EUR)
                eff_cap_cents = live_caps_cents[next_bk]
                surprise_cap = cap_spec["surprise_cap_cents_by_book"].get(next_bk)
                if surprise_cap and surprise_cap < eff_cap_cents and rng.random() < cap_spec["surprise_leg2_cap_prob"]:
                    eff_cap_cents = surprise_cap
                    counts["surprise_leg2_cap_events"] += 1

                # Re-calculate whole-euro counterpart stake for next leg against already-fixed Leg 1
                if len(leg_dicts) == 2:
                    cap_n = caps_whole(policy, eff_cap_cents)
                    s2_eur, w_net = best_counterpart_whole(
                        stake1_cents, leg1_price, new_p, cap_n
                    )
                    next_stake_cents = s2_eur * 100
                    still_surebet = (s2_eur >= 1 and w_net is not None and w_net > 0)
                else:
                    # 3-leg: match target payout from accepted Leg 1 in whole euros
                    target_payout = stake1_cents * leg1_price
                    ideal_eur = max(1, round((target_payout / new_p) / 100.0))
                    max_leg_eur = int(caps_whole(policy, eff_cap_cents)["leg_cap_euros"])
                    next_stake_cents = min(max_leg_eur, ideal_eur) * 100
                    # Check prospective 3-leg profitability using current prices
                    tentative_stakes = [0] * len(leg_dicts)
                    for al in accepted_legs:
                        tentative_stakes[al["orig_idx"]] = al["stake_cents"]
                    tentative_stakes[next_idx] = next_stake_cents
                    # Estimate remaining legs if step_pos == 1 of 2
                    for rem_i in exec_order[step_pos + 1 :]:
                        rem_eur = max(1, round((target_payout / cur_prices[rem_i]) / 100.0))
                        tentative_stakes[rem_i] = min(
                            int(caps_whole(policy, live_caps_cents[leg_dicts[rem_i]["bookmaker"]])["leg_cap_euros"]),
                            rem_eur,
                        ) * 100
                    tot_tent = sum(tentative_stakes)
                    min_pay_tent = min(
                        int(math.floor(tentative_stakes[i] * cur_prices[i] + 1e-6))
                        for i in range(len(leg_dicts))
                    )
                    still_surebet = (
                        next_stake_cents >= 100
                        and tot_tent <= int(round(policy["stake"] * 100))
                        and min_pay_tent > tot_tent
                    )

                drifted_leg2_price = new_p
                drifted_leg2_book = next_bk
                drifted_leg2_outcome = next_leg["outcome"]

                if not still_surebet:
                    counts["leg2_drifted_or_capped_unprofitable"] += 1
                    remaining_ok = False
                    break

                # Bookmaker rejection probability on Leg 2+
                soft_bonus = 1.25 if is_soft_next else 0.80
                anom_bonus = 2.0 if ep.roi_regime == "anomaly_20_plus" else (1.35 if ep.roi_regime == "high_10_20" else 1.0)
                p_rej = min(0.92, cfg.leg2_reject_rate * next_prof.reject_mult * soft_bonus * anom_bonus)
                if jumped:
                    p_rej = min(0.95, p_rej + 0.20)

                if rng.random() < p_rej:
                    counts["leg2_rejected"] += 1
                    ledger.record_ticket_rejected(
                        op_id,
                        f"{op_id}-t{step_pos}",
                        next_idx,
                        next_leg,
                        next_stake_cents,
                        new_p,
                        int(cur_ts * 1_000_000),
                    )
                    # Try REAL arbitrage.alternative() rescue on distinct bookmaker (for 2-leg)
                    rescued = False
                    if len(leg_dicts) == 2 and cfg.allow_rescue_hedge:
                        alt_sb = alternative(
                            sb,
                            total_stake=policy["stake"],
                            max_age_sec=fresh_policy.candidate_ttl_sec,
                            round_to=1.0,
                            min_profit=0.01,
                            now=ep.detected_at,
                        )
                        if alt_sb is not None:
                            alt_leg2 = next(
                                (
                                    l
                                    for l in alt_sb.legs
                                    if l.outcome == next_leg["outcome"]
                                    and l.bookmaker != first_leg["bookmaker"]
                                    and l.bookmaker != next_bk
                                ),
                                None,
                            )
                            if alt_leg2 is not None:
                                alt_prof = profs[alt_leg2.bookmaker]
                                alt_cap = caps_whole(policy, live_caps_cents[alt_leg2.bookmaker])
                                alt_s2_eur, alt_w = best_counterpart_whole(
                                    stake1_cents, leg1_price, alt_leg2.price, alt_cap
                                )
                                if alt_s2_eur >= 1 and alt_w is not None and alt_w > 0:
                                    cur_ts += 2.0
                                    if rng.random() >= min(0.85, cfg.leg2_reject_rate * alt_prof.reject_mult):
                                        alt_ld = dict(
                                            ep.leg_native_meta[(alt_leg2.outcome, alt_leg2.bookmaker)],
                                            price=float(alt_leg2.price),
                                        )
                                        ledger.record_ticket_accepted(
                                            op_id,
                                            f"{op_id}-t{step_pos}-alt",
                                            len(leg_dicts) + step_pos,
                                            alt_ld,
                                            alt_s2_eur * 100,
                                            float(alt_leg2.price),
                                            int(cur_ts * 1_000_000),
                                        )
                                        accepted_legs.append(
                                            {
                                                "orig_idx": next_idx,
                                                "ticket_id": f"{op_id}-t{step_pos}-alt",
                                                "bookmaker": alt_leg2.bookmaker,
                                                "outcome": alt_leg2.outcome,
                                                "stake_cents": alt_s2_eur * 100,
                                                "price": float(alt_leg2.price),
                                                "accepted_ts": cur_ts,
                                            }
                                        )
                                        _record_book_accept_and_maybe_drop_cap(
                                            alt_leg2.bookmaker,
                                            accepted_by_book,
                                            cap_spec,
                                            live_caps_cents,
                                            cap_drop_triggered,
                                            cap_drop_events,
                                            ep.day_index,
                                            cur_ts,
                                        )
                                        counts["alt_rescue_filled"] += 1
                                        rescued = True
                    if not rescued:
                        leg2_was_hard_rejected = True
                        remaining_ok = False
                        break
                    continue

                # Leg 2+ ACCEPTED!
                ledger.record_ticket_accepted(
                    op_id,
                    f"{op_id}-t{step_pos}",
                    next_idx,
                    next_leg,
                    next_stake_cents,
                    new_p,
                    int(cur_ts * 1_000_000),
                )
                accepted_legs.append(
                    {
                        "orig_idx": next_idx,
                        "ticket_id": f"{op_id}-t{step_pos}",
                        "bookmaker": next_bk,
                        "outcome": next_leg["outcome"],
                        "stake_cents": next_stake_cents,
                        "price": new_p,
                        "accepted_ts": cur_ts,
                    }
                )
                _record_book_accept_and_maybe_drop_cap(
                    next_bk,
                    accepted_by_book,
                    cap_spec,
                    live_caps_cents,
                    cap_drop_triggered,
                    cap_drop_events,
                    ep.day_index,
                    cur_ts,
                )

            # --- Phase D3: Complete Fill vs Storno / Unhedged Resolution ---
            if remaining_ok and len(accepted_legs) == len(leg_dicts):
                # Draw true match winning outcome from ep.fair_probs
                winning_outcome = _draw_outcome(rng, ep.outcomes, ep.fair_probs)
                total_stake_c = sum(al["stake_cents"] for al in accepted_legs)
                gross_total_c = 0
                expected_gross_c = 0.0
                for al in accepted_legs:
                    p_win = ep.fair_probs[al["outcome"]]
                    payout_if_win = int(math.floor(al["stake_cents"] * al["price"] + 1e-6))
                    expected_gross_c += p_win * payout_if_win
                    if al["outcome"] == winning_outcome:
                        al["gross_cents"] = payout_if_win
                        al["result"] = "won"
                        gross_total_c += payout_if_win
                    else:
                        al["gross_cents"] = 0
                        al["result"] = "lost"
                realized_pnl_c = gross_total_c - total_stake_c
                expected_pnl_c = expected_gross_c - total_stake_c

                counts["filled"] += 1
                for bucket in (overall, by_pair[pair_key], by_group[grp_key]):
                    bucket.filled += 1
                    bucket.turnover_cents += total_stake_c
                    bucket.record_pnl(realized_pnl_c, expected_pnl_c)

                settle_seq += 1
                heapq.heappush(
                    pending_settlements,
                    (ep.kickoff_at + 7200.0, settle_seq, {"op_id": op_id, "accepted_legs": accepted_legs}),
                )
                continue

            # --- Partial Fill -> Storno Attempt on Already-Accepted Leg(s)! ---
            storno_reaction_s = 2.5 + 0.35 * cfg.reaction_latency_sec
            storno_ts = cur_ts + storno_reaction_s

            counts["storno_triggered"] += 1
            for bucket in (overall, by_pair[pair_key], by_group[grp_key]):
                bucket.storno_triggered += 1

            all_cancelled = True
            unhedged_legs: list[dict[str, Any]] = []
            for al in accepted_legs:
                bk = al["bookmaker"]
                prof = profs[bk]
                elapsed_s = storno_ts - al["accepted_ts"]
                to_kickoff_s = ep.kickoff_at - storno_ts

                if bk == "Synottip":
                    counts["phone_storno_incidents"] += 1
                    for bucket in (overall, by_pair[pair_key], by_group[grp_key]):
                        bucket.phone_storno_incidents += 1
                elif bk == "Stake":
                    counts["no_storno_incidents"] += 1
                    for bucket in (overall, by_pair[pair_key], by_group[grp_key]):
                        bucket.no_storno_incidents += 1

                # Check if Leg 1's OWN bookmaker market suspended/jumped during elapsed_s
                # (assisted.js: Leg 1's bookmaker only disables online storno on its own market move/close,
                # plus a small correlated match-wide shock probability when Leg 2 jumped sharply).
                is_soft_al = al["outcome"] == ep.soft_outcome and bk == ep.soft_bookmaker
                own_hazard = ((1.0 if is_soft_al else 0.16) * prof.drift_speed_mult * cfg.drift_mult) / max(1.0, ep.base_drift_tau_s)
                own_market_moved = (rng.random() < (1.0 - math.exp(-own_hazard * max(0.0, elapsed_s)))) or (
                    last_leg_jumped and rng.random() < 0.12
                )
                ok_storno, tag = _simulate_storno(
                    bk, prof, elapsed_s, to_kickoff_s, own_market_moved, rng
                )
                storno_detail[f"{tag}_{'ok' if ok_storno else 'fail'}"] += 1
                if ok_storno:
                    # Immediate cancellation refund (0 P/L, open_cost released)
                    ledger.settle_ticket(
                        op_id,
                        al["ticket_id"],
                        bk,
                        al["stake_cents"],
                        al["stake_cents"],
                        "cancelled",
                        int(storno_ts * 1_000_000),
                    )
                else:
                    all_cancelled = False
                    unhedged_legs.append(al)

            if all_cancelled:
                counts["storno_succeeded"] += 1
                for bucket in (overall, by_pair[pair_key], by_group[grp_key]):
                    bucket.storno_succeeded += 1
                ledger.close_operation(op_id, int(storno_ts * 1_000_000) + 2)
                continue

            # --- Storno FAILED -> Unhedged Exposure! Rescue-Hedge or Ride Out ---
            counts["unhedged_exposures"] += 1
            for bucket in (overall, by_pair[pair_key], by_group[grp_key]):
                bucket.unhedged += 1

            # Check if a rescue hedge at worse (drifted or alternate-book) odds is available
            did_rescue_hedge = False
            if (
                cfg.allow_rescue_hedge
                and len(leg_dicts) == 2
                and len(unhedged_legs) == 1
                and drifted_leg2_outcome is not None
            ):
                u_leg = unhedged_legs[0]
                rescue_bk = None
                rescue_price = None
                if not leg2_was_hard_rejected and drifted_leg2_price is not None and drifted_leg2_book is not None:
                    rescue_bk = drifted_leg2_book
                    rescue_price = drifted_leg2_price
                else:
                    # Pick best alternative background quote on another bookmaker from ep.event
                    bg_quotes = [
                        q
                        for q in (ep.event.markets.get(sb.market, {}).get(drifted_leg2_outcome) or [])
                        if q.bookmaker != u_leg["bookmaker"] and q.bookmaker != drifted_leg2_book
                    ]
                    if bg_quotes:
                        best_bg = max(bg_quotes, key=lambda q: q.price)
                        rescue_bk = best_bg.bookmaker
                        rescue_price = float(best_bg.price)

                if rescue_bk is not None and rescue_price is not None:
                    cap_r = caps_whole(policy, live_caps_cents[rescue_bk])
                    r_eur, r_worst = best_counterpart_whole(
                        u_leg["stake_cents"], u_leg["price"], rescue_price, cap_r
                    )
                    # Take rescue hedge if worst loss is bounded within -12% of unhedged stake and book accepts
                    if (
                        r_eur >= 1
                        and r_worst is not None
                        and r_worst < 0
                        and r_worst >= -int(round(0.12 * u_leg["stake_cents"]))
                        and rng.random() < 0.55
                    ):
                        r_stake_c = r_eur * 100
                        r_ld = dict(
                            ep.leg_native_meta[(drifted_leg2_outcome, rescue_bk)],
                            price=rescue_price,
                        )
                        ledger.record_ticket_accepted(
                            op_id,
                            f"{op_id}-rescue",
                            len(leg_dicts) + 10,
                            r_ld,
                            r_stake_c,
                            rescue_price,
                            int(storno_ts * 1_000_000),
                        )
                        pair_legs = [
                            u_leg,
                            {
                                "orig_idx": exec_order[1],
                                "ticket_id": f"{op_id}-rescue",
                                "bookmaker": rescue_bk,
                                "outcome": drifted_leg2_outcome,
                                "stake_cents": r_stake_c,
                                "price": rescue_price,
                                "accepted_ts": storno_ts,
                            },
                        ]
                        winning_outcome = _draw_outcome(rng, ep.outcomes, ep.fair_probs)
                        tot_c = sum(x["stake_cents"] for x in pair_legs)
                        gross_c = 0
                        exp_gross_c = 0.0
                        for x in pair_legs:
                            pay = int(math.floor(x["stake_cents"] * x["price"] + 1e-6))
                            exp_gross_c += ep.fair_probs[x["outcome"]] * pay
                            if x["outcome"] == winning_outcome:
                                x["gross_cents"] = pay
                                x["result"] = "won"
                                gross_c += pay
                            else:
                                x["gross_cents"] = 0
                                x["result"] = "lost"
                        realized_pnl_c = gross_c - tot_c
                        # Rescue hedge crosses spread after adverse move -> EV never positive
                        expected_pnl_c = min(float(r_worst), exp_gross_c - tot_c)
                        did_rescue_hedge = True
                        counts["rescue_hedged"] += 1
                        for bucket in (overall, by_pair[pair_key], by_group[grp_key]):
                            bucket.rescue_hedged += 1
                            bucket.turnover_cents += tot_c
                            bucket.record_pnl(realized_pnl_c, expected_pnl_c)
                        settle_seq += 1
                        heapq.heappush(
                            pending_settlements,
                            (ep.kickoff_at + 7200.0, settle_seq, {"op_id": op_id, "accepted_legs": pair_legs}),
                        )

            if not did_rescue_hedge:
                # Ride out unhedged leg(s) after failed Leg 2 & failed storno:
                # incorporates bookmaker vig + adverse-selection line-movement shock (when the
                # counterparty moved/rejected, closing-line fair value has shifted against Leg 1).
                winning_outcome = _draw_outcome(rng, ep.outcomes, ep.fair_probs)
                tot_u_c = sum(x["stake_cents"] for x in unhedged_legs)
                gross_u_c = 0
                exp_gross_u_c = 0.0
                for x in unhedged_legs:
                    prof_x = profs[x["bookmaker"]]
                    p_fair = ep.fair_probs[x["outcome"]]
                    # Effective post-failure win probability reflects vig + adverse-selection shock
                    p_vig_adj = (1.0 - prof_x.vig_rate) / x["price"]
                    adverse_shock = 0.945 if last_leg_jumped else 0.965
                    p_eff = max(0.04, min(0.95, min(p_fair * 0.95, p_vig_adj) * adverse_shock))
                    pay = int(math.floor(x["stake_cents"] * x["price"] + 1e-6))
                    exp_gross_u_c += p_eff * pay
                    if len(unhedged_legs) == 1:
                        won = rng.random() < p_eff
                    else:
                        won = x["outcome"] == winning_outcome
                    if won:
                        x["gross_cents"] = pay
                        x["result"] = "won"
                        gross_u_c += pay
                    else:
                        x["gross_cents"] = 0
                        x["result"] = "lost"
                realized_pnl_c = gross_u_c - tot_u_c
                expected_pnl_c = exp_gross_u_c - tot_u_c
                counts["unhedged_ridden_out"] += 1
                for bucket in (overall, by_pair[pair_key], by_group[grp_key]):
                    bucket.turnover_cents += tot_u_c
                    bucket.record_pnl(realized_pnl_c, expected_pnl_c)
                settle_seq += 1
                heapq.heappush(
                    pending_settlements,
                    (ep.kickoff_at + 7200.0, settle_seq, {"op_id": op_id, "accepted_legs": unhedged_legs}),
                )

        # Drain all remaining open settlements at end of simulation window
        _settle_due(pending_settlements, float("inf"), ledger)

    finally:
        ledger.close()

    summary = overall.to_summary()
    summary.update(
        {
            "label": cfg.label,
            "stream_episodes": counts["stream_episodes"],
            "detected_episodes": counts["detected"],
            "reval_fresh_enough": counts["reval_fresh_enough"],
            "reval_network_called": counts["reval_network_called"],
            "reval_confirmed": counts["reval_confirmed"],
            "reval_invalidated": counts["reval_invalidated"],
            "reval_reasons": dict(sorted(reval_reasons.items())),
            "high_roi_10_count": counts["high_roi_10_count"],
            "high_roi_20_review_count": counts["high_roi_20_review_count"],
            "duplicate_alt_triggered": counts["duplicate_alt_triggered"],
            "duplicate_alt_resolved": counts["duplicate_alt_resolved"],
            "alt_rescue_filled": counts["alt_rescue_filled"],
            "aborted_pre_leg1_drift": counts["aborted_pre_leg1_drift"],
            "leg1_rejected": counts["leg1_rejected"],
            "leg2_rejected": counts["leg2_rejected"],
            "leg2_drifted_or_capped_unprofitable": counts["leg2_drifted_or_capped_unprofitable"],
            "surprise_leg2_cap_events": counts["surprise_leg2_cap_events"],
            "unhedged_ridden_out": counts["unhedged_ridden_out"],
            "policy_blocked_total": counts["policy_or_alloc_blocked"],
            "policy_blocked_counts": dict(sorted(policy_blocks.items())),
            "settlement_tiers_counts": dict(sorted(tier_counts.items())),
            "storno_detail": dict(sorted(storno_detail.items())),
            "cap_drop_events": cap_drop_events,
            "by_pair_group": {k: v.to_summary() for k, v in sorted(by_group.items())},
            "by_pair": {k: v.to_summary() for k, v in sorted(by_pair.items())},
            "assisted_storno_ranks": {k: v.get("rank") for k, v in assisted_rules.items()},
        }
    )
    return summary


def _record_book_accept_and_maybe_drop_cap(
    book: str,
    accepted_by_book: Counter[str],
    cap_spec: dict[str, Any],
    live_caps_cents: dict[str, int],
    cap_drop_triggered: set[str],
    cap_drop_events: list[dict[str, Any]],
    day_index: int,
    at_ts: float,
) -> None:
    accepted_by_book[book] += 1
    drop_rule = cap_spec["drops"].get(book)
    if drop_rule and book not in cap_drop_triggered:
        if accepted_by_book[book] >= int(drop_rule["after_accepted"]):
            old_cap = live_caps_cents[book]
            new_cap = int(drop_rule["new_cap_cents"])
            live_caps_cents[book] = min(old_cap, new_cap)
            cap_drop_triggered.add(book)
            cap_drop_events.append(
                {
                    "bookmaker": book,
                    "day_index": day_index,
                    "after_accepted_tickets": accepted_by_book[book],
                    "old_cap_eur": round(old_cap / 100.0, 2),
                    "new_cap_eur": round(new_cap / 100.0, 2),
                    "effective_whole_eur": new_cap // 100,
                    "at_ts": round(at_ts, 2),
                }
            )


def _draw_outcome(rng: random.Random, outcomes: tuple[str, ...], fair_probs: dict[str, float]) -> str:
    r = rng.random()
    acc = 0.0
    for o in outcomes:
        acc += fair_probs[o]
        if r <= acc:
            return o
    return outcomes[-1]


# ---------------------------------------------------------------------------
# Multi-seed ensemble runner (Common Random Numbers across sweep points)
# ---------------------------------------------------------------------------
def _mean_ci95(values: list[float]) -> tuple[float, float]:
    if not values:
        return 0.0, 0.0
    m = statistics.fmean(values)
    if len(values) < 2:
        return m, 0.0
    sd = statistics.stdev(values)
    return m, 1.96 * sd / math.sqrt(len(values))


def run_ensemble(
    streams: list[tuple[int, list[EpisodeSpec]]],
    cfg: SimConfig,
    *,
    profiles: dict[str, BookmakerProfile] | None = None,
    step_a_cache: dict[tuple[int, float, float], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Run `cfg` across all `(seed, episodes)` streams and aggregate deterministically."""
    fresh_policy = make_freshness_policy()
    runs = []
    for seed, eps in streams:
        pre_a = None
        if step_a_cache is not None:
            ck = (seed, float(cfg.stake_eur), float(cfg.min_profit_pct))
            if ck not in step_a_cache:
                step_a_cache[ck] = [
                    _detect_step_a(ep, float(cfg.stake_eur), float(cfg.min_profit_pct), fresh_policy)
                    for ep in eps
                ]
            pre_a = step_a_cache[ck]
        runs.append(
            simulate_single_run(
                eps,
                cfg,
                exec_seed=seed * 31 + 7,
                profiles=profiles,
                precomputed_step_a=pre_a,
            )
        )
    n_seeds = len(runs)

    def avg(key: str, ndigits: int = 2) -> float:
        return round(statistics.fmean(float(r[key]) for r in runs), ndigits)

    net_pnl_vals = [float(r["net_pnl_eur"]) for r in runs]
    exp_pnl_vals = [float(r["expected_net_pnl_eur"]) for r in runs]
    dd_vals = [float(r["worst_drawdown_eur"]) for r in runs]
    exp_roi_vals = [float(r["expected_net_roi_pct"]) for r in runs]
    real_roi_vals = [float(r["realized_roi_pct"]) for r in runs]

    net_pnl_m, net_pnl_ci = _mean_ci95(net_pnl_vals)
    exp_pnl_m, exp_pnl_ci = _mean_ci95(exp_pnl_vals)
    exp_roi_m, exp_roi_ci = _mean_ci95(exp_roi_vals)
    real_roi_m, real_roi_ci = _mean_ci95(real_roi_vals)

    # Aggregate policy blocks (mean per 30-day run)
    all_block_keys = sorted({k for r in runs for k in r["policy_blocked_counts"]})
    avg_blocks = {
        k: round(statistics.fmean(r["policy_blocked_counts"].get(k, 0) for r in runs), 1)
        for k in all_block_keys
    }

    # Aggregate pair groups across seeds (pooling totals for crisp rate estimates)
    all_groups = sorted({g for r in runs for g in r["by_pair_group"]})
    pooled_groups: dict[str, dict[str, Any]] = {}
    for g in all_groups:
        pooled_groups[g] = _pool_bucket_dicts([r["by_pair_group"][g] for r in runs if g in r["by_pair_group"]], n_seeds)

    all_pairs = sorted({p for r in runs for p in r["by_pair"]})
    pooled_pairs: dict[str, dict[str, Any]] = {}
    for p in all_pairs:
        pooled_pairs[p] = _pool_bucket_dicts([r["by_pair"][p] for r in runs if p in r["by_pair"]], n_seeds)

    # Pooled ratio metrics (avoiding small-n ratio-of-averages distortion)
    tot_elig = sum(r["eligible"] for r in runs)
    tot_l1 = sum(r["leg1_accepted"] for r in runs)
    tot_fill = sum(r["filled"] for r in runs)
    tot_st_trig = sum(r["storno_triggered"] for r in runs)
    tot_st_ok = sum(r["storno_succeeded"] for r in runs)
    tot_phone = sum(r["phone_storno_incidents"] for r in runs)
    tot_nostorno = sum(r["no_storno_incidents"] for r in runs)
    tot_unhedged = sum(r["unhedged"] for r in runs)
    tot_turnover = sum(r["turnover_eur"] for r in runs)
    tot_real_pnl = sum(r["net_pnl_eur"] for r in runs)
    tot_exp_pnl = sum(r["expected_net_pnl_eur"] for r in runs)
    nom_roi = avg("nominal_roi_pct", 3)
    pooled_real_roi = (100.0 * tot_real_pnl / tot_turnover) if tot_turnover > 0 else 0.0
    pooled_exp_roi = (100.0 * tot_exp_pnl / tot_turnover) if tot_turnover > 0 else 0.0
    roi_capture = (pooled_exp_roi / nom_roi) if nom_roi > 1e-9 else 0.0

    return {
        "label": cfg.label,
        "config": asdict(cfg),
        "n_seeds": n_seeds,
        "detected_per_run": avg("detected_episodes", 1),
        "eligible_per_run": avg("eligible", 1),
        "leg1_accepted_per_run": avg("leg1_accepted", 1),
        "filled_per_run": avg("filled", 1),
        "fill_rate_pct": round(100.0 * tot_fill / tot_elig, 2) if tot_elig else 0.0,
        "nominal_roi_pct": nom_roi,
        "realized_roi_pct": round(pooled_real_roi, 3),
        "realized_roi_ci95_pct": round(real_roi_ci, 3),
        "expected_net_roi_pct": round(pooled_exp_roi, 3),
        "expected_net_roi_ci95_pct": round(exp_roi_ci, 3),
        "roi_capture_ratio": round(roi_capture, 4),
        "turnover_eur_per_run": round(tot_turnover / n_seeds, 2),
        "net_pnl_eur": round(net_pnl_m, 2),
        "net_pnl_ci95_eur": round(net_pnl_ci, 2),
        "expected_net_pnl_eur": round(exp_pnl_m, 2),
        "expected_net_pnl_ci95_eur": round(exp_pnl_ci, 2),
        "worst_drawdown_mean_eur": round(statistics.fmean(dd_vals), 2),
        "worst_drawdown_max_eur": round(max(dd_vals), 2),
        "storno_trigger_rate_pct": round(100.0 * tot_st_trig / tot_l1, 2) if tot_l1 else 0.0,
        "storno_success_rate_pct": round(100.0 * tot_st_ok / tot_st_trig, 2) if tot_st_trig else 0.0,
        "phone_only_storno_rate_pct": round(100.0 * tot_phone / tot_st_trig, 2) if tot_st_trig else 0.0,
        "phone_storno_incidents_per_run": round(tot_phone / n_seeds, 2),
        "no_storno_incidents_per_run": round(tot_nostorno / n_seeds, 2),
        "unhedged_exposure_rate_pct": round(100.0 * tot_unhedged / tot_l1, 2) if tot_l1 else 0.0,
        "unhedged_per_run": round(tot_unhedged / n_seeds, 2),
        "rescue_hedged_per_run": avg("rescue_hedged", 2),
        "reval_fresh_enough_per_run": avg("reval_fresh_enough", 1),
        "reval_network_called_per_run": avg("reval_network_called", 1),
        "reval_invalidated_per_run": avg("reval_invalidated", 1),
        "high_roi_10_per_run": avg("high_roi_10_count", 1),
        "high_roi_20_review_per_run": avg("high_roi_20_review_count", 1),
        "duplicate_alt_triggered_per_run": avg("duplicate_alt_triggered", 1),
        "duplicate_alt_resolved_per_run": avg("duplicate_alt_resolved", 1),
        "alt_rescue_filled_per_run": avg("alt_rescue_filled", 2),
        "policy_blocked_total_per_run": avg("policy_blocked_total", 1),
        "policy_blocked_counts": avg_blocks,
        "by_pair_group": pooled_groups,
        "by_pair": pooled_pairs,
        "seed0_cap_drop_events": runs[0]["cap_drop_events"],
        "seed0_settlement_tiers": runs[0]["settlement_tiers_counts"],
    }


def _pool_bucket_dicts(items: list[dict[str, Any]], n_seeds: int) -> dict[str, Any]:
    if not items:
        return {}
    det = sum(x["detected"] for x in items)
    elig = sum(x["eligible"] for x in items)
    l1 = sum(x["leg1_accepted"] for x in items)
    filled = sum(x["filled"] for x in items)
    st_trig = sum(x["storno_triggered"] for x in items)
    st_ok = sum(x["storno_succeeded"] for x in items)
    phone = sum(x["phone_storno_incidents"] for x in items)
    nostorno = sum(x["no_storno_incidents"] for x in items)
    unhedged = sum(x["unhedged"] for x in items)
    rescue = sum(x["rescue_hedged"] for x in items)
    turnover = sum(x["turnover_eur"] for x in items)
    real_pnl = sum(x["net_pnl_eur"] for x in items)
    exp_pnl = sum(x["expected_net_pnl_eur"] for x in items)
    nom_roi = (
        sum(x["nominal_roi_pct"] * x["eligible"] for x in items) / elig if elig else 0.0
    )
    real_roi = (100.0 * real_pnl / turnover) if turnover > 0 else 0.0
    exp_roi = (100.0 * exp_pnl / turnover) if turnover > 0 else 0.0
    capture = (exp_roi / nom_roi) if nom_roi > 1e-9 else 0.0
    return {
        "detected_per_run": round(det / n_seeds, 1),
        "eligible_per_run": round(elig / n_seeds, 1),
        "leg1_accepted_per_run": round(l1 / n_seeds, 1),
        "filled_per_run": round(filled / n_seeds, 1),
        "fill_rate_pct": round(100.0 * filled / elig, 2) if elig else 0.0,
        "nominal_roi_pct": round(nom_roi, 3),
        "realized_roi_pct": round(real_roi, 3),
        "expected_net_roi_pct": round(exp_roi, 3),
        "roi_capture_ratio": round(capture, 4),
        "turnover_eur_per_run": round(turnover / n_seeds, 2),
        "net_pnl_eur_per_run": round(real_pnl / n_seeds, 2),
        "expected_net_pnl_eur_per_run": round(exp_pnl / n_seeds, 2),
        "worst_drawdown_mean_eur": round(statistics.fmean(x["worst_drawdown_eur"] for x in items), 2),
        "worst_drawdown_max_eur": round(max(x["worst_drawdown_eur"] for x in items), 2),
        "storno_trigger_rate_pct": round(100.0 * st_trig / l1, 2) if l1 else 0.0,
        "storno_success_rate_pct": round(100.0 * st_ok / st_trig, 2) if st_trig else 0.0,
        "phone_storno_incidents_per_run": round(phone / n_seeds, 2),
        "phone_only_storno_rate_pct": round(100.0 * phone / st_trig, 2) if st_trig else 0.0,
        "no_storno_incidents_per_run": round(nostorno / n_seeds, 2),
        "unhedged_exposure_rate_pct": round(100.0 * unhedged / l1, 2) if l1 else 0.0,
        "rescue_hedged_per_run": round(rescue / n_seeds, 2),
    }


def _find_breakeven_latency(latency_rows: list[dict[str, Any]], key: str = "expected_net_roi_pct") -> float | None:
    """Linearly interpolate exact latency (sec) where net ROI crosses 0.0% from positive to negative."""
    pts = sorted(
        ((float(r["config"]["reaction_latency_sec"]), float(r[key])) for r in latency_rows),
        key=lambda x: x[0],
    )
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if y0 >= 0.0 and y1 < 0.0:
            if abs(y0 - y1) < 1e-12:
                return round(x0, 2)
            frac = y0 / (y0 - y1)
            return round(x0 + frac * (x1 - x0), 2)
    return None


# ---------------------------------------------------------------------------
# Full Structured R16 Sensitivity Sweeps
# ---------------------------------------------------------------------------
def run_all_sweeps(
    *,
    days: int = 30,
    seed: int = 20261215,
    n_seeds: int = 5,
    fast: bool = False,
    low_sample_threshold: int = DEFAULT_LOW_SAMPLE_THRESHOLD,
) -> dict[str, Any]:
    """Execute baseline + all 5 required structured R16 sensitivity sweeps deterministically."""
    if fast:
        days = min(days, 10)
        n_seeds = min(n_seeds, 2)

    profiles = build_bookmaker_profiles()
    seeds = [seed + i * 1009 for i in range(n_seeds)]
    streams = [(s, generate_market_stream(days=days, seed=s, profiles=profiles)) for s in seeds]

    # Verify seed-0 stream calibration with REAL surebet.inspector.arb_analytics.analytics()
    seed0_analytics_input = _build_analytics_input(streams[0][1])
    stream_analytics = compute_arb_analytics_for_episodes(seed0_analytics_input)

    # Deduplicate identical parameterizations + cache lossless Step-A detection per (seed, stake, min_profit)
    cache: dict[tuple[Any, ...], dict[str, Any]] = {}
    step_a_cache: dict[tuple[int, float, float], list[dict[str, Any]]] = {}

    def _run_cached(cfg: SimConfig) -> dict[str, Any]:
        key = (
            cfg.stake_eur,
            cfg.leg_limit_eur,
            cfg.daily_limit,
            cfg.daily_cap_eur,
            cfg.start_hm,
            cfg.end_hm,
            cfg.spacing_min,
            cfg.two_only,
            cfg.min_profit_pct,
            cfg.reaction_latency_sec,
            cfg.leg_ordering,
            cfg.leg2_reject_rate,
            cfg.cap_regime,
            cfg.drift_mult,
            cfg.allow_rescue_hedge,
        )
        if key not in cache or cfg.verify_owner_stake_file:
            res = run_ensemble(streams, cfg, profiles=profiles, step_a_cache=step_a_cache)
            cache[key] = res
            return res
        cached = dict(cache[key])
        cached["label"] = cfg.label
        cached["config"] = asdict(cfg)
        return cached

    # Baseline R16 defaults (verifies real owner_stake.total_stake() & execution_policy.policy())
    baseline_cfg = SimConfig(label="r16_baseline", verify_owner_stake_file=True)
    baseline = _run_cached(baseline_cfg)

    # Sweep A: Reaction / Execution Latency Sweep (explicitly includes 2s, 5s, 10s, 15s + break-even grid)
    lat_grid = (
        [2.0, 5.0, 10.0, 15.0, 20.0]
        if fast
        else [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0, 12.0, 14.0, 15.0, 16.0, 20.0, 25.0]
    )
    latency_sweep = [
        _run_cached(SimConfig(label=f"latency_{lat:g}s", reaction_latency_sec=lat))
        for lat in lat_grid
    ]
    # Also sweep latency at unconstrained daily_limit=100 so daily cap doesn't mask high-latency degradation
    latency_sweep_unconstrained = [
        _run_cached(SimConfig(label=f"latency_unlim_{lat:g}s", reaction_latency_sec=lat, daily_limit=100))
        for lat in lat_grid
    ]
    breakeven_r16 = _find_breakeven_latency(latency_sweep, "expected_net_roi_pct")
    breakeven_unlim = _find_breakeven_latency(latency_sweep_unconstrained, "expected_net_roi_pct")

    # Sweep B: Storno-ordered vs Naive unordered execution (both R16 default & high-throughput daily_limit=100)
    storno_modes = [
        ("storno_ordered", "storno"),
        ("naive_outcome_order", "naive_outcome"),
        ("naive_worst_first", "naive_worst_first"),
    ]
    storno_sweep_r16 = [
        _run_cached(SimConfig(label=f"r16_{lbl}", leg_ordering=mode))
        for lbl, mode in storno_modes
    ]
    storno_sweep_unlim = [
        _run_cached(SimConfig(label=f"unlim_{lbl}", leg_ordering=mode, daily_limit=100))
        for lbl, mode in storno_modes
    ]

    # Sweep C: Leg-2 rejection rate x stake-cap severity matrix (4 x 3 = 12 cells)
    reject_rates = [0.05, 0.15, 0.25, 0.35]
    cap_regimes = ["none", "tipos_drop", "severe"]
    reject_cap_matrix = []
    for cap_reg in cap_regimes:
        for rr in reject_rates:
            reject_cap_matrix.append(
                _run_cached(
                    SimConfig(
                        label=f"rej_{int(round(rr * 100))}pct__cap_{cap_reg}",
                        leg2_reject_rate=rr,
                        cap_regime=cap_reg,
                    )
                )
            )

    # Sweep D: Policy Lever Comparisons (each compared directly against R16 defaults)
    policy_levers = [
        # Baseline
        SimConfig(label="baseline_25_15_d4_08_22_sp0_2leg"),
        # 2-leg only vs 2+3-leg
        SimConfig(label="two_plus_three_leg", two_only=False),
        SimConfig(label="two_plus_three_leg_d8", two_only=False, daily_limit=8),
        # Stake / leg caps
        SimConfig(label="stake_15_leg_10", stake_eur=15.0, leg_limit_eur=10.0),
        SimConfig(label="stake_25_leg_25", stake_eur=25.0, leg_limit_eur=25.0),
        SimConfig(label="stake_50_leg_30", stake_eur=50.0, leg_limit_eur=30.0),
        SimConfig(label="stake_25_leg_15_dailycap_50", daily_cap_eur=50.0),
        # Daily ticket limit
        SimConfig(label="daily_limit_8", daily_limit=8),
        SimConfig(label="daily_limit_16", daily_limit=16),
        # Ticket spacing
        SimConfig(label="spacing_15m", spacing_min=15),
        SimConfig(label="spacing_30m", spacing_min=30),
        SimConfig(label="spacing_45m", spacing_min=45),
        SimConfig(label="spacing_45m_d8", spacing_min=45, daily_limit=8),
        # Active hours (widest valid execution_policy window is 00:00-23:59 since start!=end)
        SimConfig(label="hours_24h_d4", start_hm="00:00", end_hm="23:59", daily_limit=4),
        SimConfig(label="hours_24h_d8", start_hm="00:00", end_hm="23:59", daily_limit=8),
    ]
    policy_sweep = [_run_cached(c) for c in policy_levers]

    # Sweep E: Bookmaker-Pair Realizable Net P/L Ranking
    # Use both R16 default (daily_limit=4) and unconstrained throughput (daily_limit=100)
    # so even lower-share pairs have large sample sizes for reliable efficiency ranking.
    unlim_baseline = storno_sweep_unlim[0]  # already computed above!
    pair_ranking_r16 = _rank_two_leg_pairs(
        baseline["by_pair"], low_sample_threshold=low_sample_threshold
    )
    pair_ranking_unconstrained = _rank_two_leg_pairs(
        unlim_baseline["by_pair"], low_sample_threshold=low_sample_threshold
    )

    sample_n = int(round(baseline["detected_per_run"]))
    low_info = build_low_sample_info(
        sample_n,
        threshold=low_sample_threshold,
        eligible_n=baseline["eligible_per_run"],
    )

    def _strip(row: dict[str, Any], *, keep_groups: bool = False) -> dict[str, Any]:
        out = {k: v for k, v in row.items() if k not in ("by_pair", "by_pair_group")}
        if keep_groups:
            out["by_pair_group"] = row["by_pair_group"]
        return out

    return {
        "disclaimer": SIMULATION_DISCLAIMER,
        "calibrated_simulation_disclaimer": SIMULATION_DISCLAIMER,
        "anonymized": True,
        "is_simulated": True,
        "sample_summary": {
            "mode": "synthetic",
            "n": sample_n,
            "raw_episodes_total": stream_analytics["episodes_total"],
            "replayed_episodes_n": sample_n,
            "detected_n": baseline["detected_per_run"],
            "eligible_n": baseline["eligible_per_run"],
            "filled_n": baseline["filled_per_run"],
            "span_days": days,
            "n_seeds": n_seeds,
            "low_sample_threshold": low_info["low_sample_threshold"],
            "low_sample_warning": low_info["low_sample_warning"],
            "low_sample_message": low_info["low_sample_message"],
        },
        "meta": {
            "mode": "synthetic",
            "days": days,
            "base_seed": seed,
            "seeds": seeds,
            "n_seeds": n_seeds,
            "fast_mode": fast,
            "anonymized": True,
            "n": sample_n,
            "low_sample_threshold": low_info["low_sample_threshold"],
            "low_sample_warning": low_info["low_sample_warning"],
            "low_sample_message": low_info["low_sample_message"],
            "r16_policy_defaults": build_validated_policy(),
            "active_hours_24h_note": (
                "surebet.execution_policy.validate() enforces start != end; "
                "therefore the widest valid R16 active-hours policy is 00:00-23:59 Europe/Bratislava (1439/1440 min)."
            ),
            "bettracker_schema_note": (
                "surebet.server.collection_ops.BOOKS and assisted.js cover 7 bookmakers including MonacoBetSK; "
                "BetTracker v2 schema BOOK_KEYS currently constrains accounts.book to 6 books (MonacoBet HUD on HOLD). "
                "The simulator tracks MonacoBetSK under its own distinct account_id and native.bookmaker so policy_check "
                "enforces daily_limit, daily_cap, spacing, and same_direction_opposite across all 7 books."
            ),
        },
        "calibration_assumptions": {
            "target_nominal_roi_pct": 2.25,
            "pair_weights_2leg": [{"pair": f"{a} x {b}", "weight": w} for (a, b), w in TWO_LEG_PAIR_WEIGHTS],
            "bookmaker_profiles": {k: asdict(v) for k, v in profiles.items()},
            "assisted_storno_rules": load_assisted_storno_rules(),
            "cap_regimes": CAP_REGIMES,
            "stream_seed0_real_arb_analytics": {
                "episodes_total": stream_analytics["episodes_total"],
                "roi": stream_analytics["roi"],
                "pairs_most": stream_analytics["pairs_most"],
                "pairs_top5": stream_analytics["pairs"][:5],
            },
        },
        "baseline": baseline,
        "sweeps": {
            "latency_r16": {
                "breakeven_latency_sec": breakeven_r16,
                "soft_warning_cutoff_sec": 10.0,
                "hard_warning_cutoff_sec": 15.0,
                "key_latencies_sec": [2.0, 5.0, 10.0, 15.0],
                "rows": [_strip(r) for r in latency_sweep],
            },
            "latency_unconstrained": {
                "breakeven_latency_sec": breakeven_unlim,
                "soft_warning_cutoff_sec": 10.0,
                "hard_warning_cutoff_sec": 15.0,
                "key_latencies_sec": [2.0, 5.0, 10.0, 15.0],
                "rows": [_strip(r) for r in latency_sweep_unconstrained],
            },
            "storno_vs_naive_r16": [_strip(r, keep_groups=True) for r in storno_sweep_r16],
            "storno_vs_naive_unconstrained": [_strip(r, keep_groups=True) for r in storno_sweep_unlim],
            "rejection_x_cap_matrix": [_strip(r) for r in reject_cap_matrix],
            "policy_levers": [_strip(r) for r in policy_sweep],
            "pair_ranking_r16": pair_ranking_r16,
            "pair_ranking_unconstrained": pair_ranking_unconstrained,
        },
    }


def _build_analytics_input(episodes: list[EpisodeSpec]) -> list[dict[str, Any]]:
    fp = make_freshness_policy()
    rows: list[dict[str, Any]] = []
    for ep in episodes:
        ops = classify_opportunities(
            [ep.event],
            total_stake=25.0,
            min_profit=0.5,
            max_age_sec=fp.candidate_ttl_sec,
            round_to=1.0,
            now=ep.detected_at,
        )
        sbs = ops.confirmed + ops.provisional
        if not sbs:
            continue
        sb = sbs[0]
        books = [l.bookmaker for l in sb.legs]
        if len(set(books)) != len(books):
            alt = alternative(
                sb,
                total_stake=25.0,
                max_age_sec=fp.candidate_ttl_sec,
                round_to=1.0,
                min_profit=0.5,
                now=ep.detected_at,
            )
            if alt is not None:
                sb = alt
        leg_dicts = [
            dict(ep.leg_native_meta[(l.outcome, l.bookmaker)], price=l.price, stake=l.stake)
            for l in sb.legs
        ]
        rows.append(
            {
                "key": f"ver:{ep.episode_id}",
                "detected_at": ep.detected_at,
                "kickoff_at": ep.kickoff_at,
                "nominal_roi_pct": sb.profit_pct,
                "market": sb.market,
                "event_id": ep.event_id,
                "sport": ep.sport,
                "league": ep.league,
                "home": ep.home,
                "away": ep.away,
                "legs": leg_dicts,
            }
        )
    return rows


def _rank_two_leg_pairs(
    by_pair: dict[str, dict[str, Any]],
    *,
    low_sample_threshold: int = DEFAULT_LOW_SAMPLE_THRESHOLD,
) -> list[dict[str, Any]]:
    rows = []
    thr = max(1, int(low_sample_threshold))
    for pair, stats in by_pair.items():
        if pair.startswith("3-way:"):
            continue
        books = parse_pair_books(pair)
        risk = pair_storno_risk(books)
        n_det = int(round(float(stats.get("detected_per_run", 0.0))))
        n_l1 = int(round(float(stats.get("leg1_accepted_per_run", 0.0))))
        low_n = n_det < thr or n_l1 < min(5, thr)
        rows.append(
            {
                "pair": pair,
                "n": n_det,
                "low_sample_warning": low_n,
                **risk,
                **stats,
            }
        )
    rows.sort(
        key=lambda r: (
            -float(r.get("expected_net_pnl_eur_per_run", 0.0)),
            -float(r.get("expected_net_roi_pct", 0.0)),
            r["pair"],
        )
    )
    return rows


# ---------------------------------------------------------------------------
# Reproducible Markdown Report Generator
# ---------------------------------------------------------------------------
def _fmt_opt_num(val: Any, fmt: str = ".2f", suffix: str = "") -> str:
    if val is None or isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
        return "N/A"
    return f"{float(val):{fmt}}{suffix}"


def render_markdown_report(report: dict[str, Any]) -> str:
    meta = report["meta"]
    cal = report["calibration_assumptions"]
    sa = cal.get("stream_seed0_real_arb_analytics") or {}
    base = report["baseline"]
    sw = report["sweeps"]
    sample_summary = report.get("sample_summary") or {}
    disclaimer = report.get("calibrated_simulation_disclaimer") or report.get("disclaimer") or SIMULATION_DISCLAIMER
    mode = str(meta.get("mode") or sample_summary.get("mode") or "synthetic")
    sample_n = sample_summary.get("n", meta.get("n", sa.get("episodes_total", 0)))
    low_warn = bool(sample_summary.get("low_sample_warning", meta.get("low_sample_warning", False)))
    low_msg = sample_summary.get("low_sample_message") or meta.get("low_sample_message")

    roi_meta = sa.get("roi") or {}
    top_pair = sa.get("pairs_most")
    if isinstance(top_pair, dict) and top_pair.get("pair"):
        top_pair_str = (
            f"top pair `{top_pair['pair']}` (`{top_pair.get('episodes', 0)}` episodes, "
            f"avg ROI `{_fmt_opt_num(top_pair.get('avg_roi_pct'), '.2f', '%')}`)"
        )
    else:
        top_pair_str = "top pair `N/A`"

    stream_label = (
        "Anonymized Snapshot Stream Check"
        if mode == "snapshot"
        else "Calibrated Stream Check (seed 0 via real `arb_analytics.analytics()`)"
    )

    lines: list[str] = [
        "# R16 Shadow-Execution Replay Simulator — Sensitivity Analysis",
        "",
        f"> **SIMULATION DISCLAIMER:** {disclaimer}",
        "",
    ]
    if low_warn and low_msg:
        lines += [
            f"> **LOW SAMPLE WARNING:** {low_msg}",
            "",
        ]
    lines += [
        "## Simulation Setup & Calibration",
        "",
        f"- **Mode:** `{mode}` (anonymized=`{bool(meta.get('anonymized', True))}`, sample size `n={sample_n}`, low-sample warning=`{low_warn}`)",
    ]
    if mode == "snapshot":
        lines.append(
            f"- **Snapshot Fingerprint (anonymized, no raw path/identifiers):** "
            f"`{meta.get('snapshot_fingerprint', 'unknown')}`"
        )
    lines += [
        f"- **Horizon:** `{meta['days']}` days × `{meta['n_seeds']}` deterministic seeds (`base_seed={meta['base_seed']}`, seeds `{meta['seeds']}`)",
        f"- **R16 Baseline Policy (validated via `surebet.execution_policy.validate`):** "
        f"`stake={base['config']['stake_eur']:.0f} €`, `leg_limit={base['config']['leg_limit_eur']:.0f} €`, "
        f"`daily_limit={base['config']['daily_limit']}` tickets/day, "
        f"`hours={base['config']['start_hm']}–{base['config']['end_hm']}` Europe/Bratislava, "
        f"`spacing={base['config']['spacing_min']} min`, `two_only={base['config']['two_only']}`, "
        f"`reaction_latency={base['config']['reaction_latency_sec']:g} s`, "
        f"`leg2_reject_rate={base['config']['leg2_reject_rate']*100:.0f}%`, "
        f"`cap_regime={base['config']['cap_regime']}`",
        f"- **{stream_label}:** "
        f"`n={sa.get('episodes_total', 0)}` prematch episodes, "
        f"mean nominal ROI `{_fmt_opt_num(roi_meta.get('avg_pct'), '.2f', '%')}` "
        f"(median `{_fmt_opt_num(roi_meta.get('median_pct'), '.2f', '%')}`), {top_pair_str}",
        f"- **Baseline Pipeline Diagnostics (per {meta['days']}-day run):** "
        f"detected `{base['detected_per_run']}`, reval fresh-enough `{base['reval_fresh_enough_per_run']}`, "
        f"reval network `{base['reval_network_called_per_run']}`, reval invalidated `{base['reval_invalidated_per_run']}`, "
        f"ROI≥10% `{base['high_roi_10_per_run']}`, ROI≥20% review `{base['high_roi_20_review_per_run']}`, "
        f"dup-book alt resolved `{base['duplicate_alt_resolved_per_run']}/{base['duplicate_alt_triggered_per_run']}`, "
        f"policy/alloc blocked `{base['policy_blocked_total_per_run']}`",
        f"- **Baseline Policy Blocks by Reason (mean/run):** `{json.dumps(base['policy_blocked_counts'], sort_keys=True)}`",
        f"- **Active-hours 24h note:** {meta['active_hours_24h_note']}",
        "",
        "---",
        "",
        "## 1. Reaction / Execution Latency Sweep",
        "",
        f"- **R16 Default (`daily_limit=4`) Break-Even Latency (expected net ROI = 0%):** "
        f"`{_fmt_opt_num(sw['latency_r16']['breakeven_latency_sec'], '.2f', ' s')}`",
        f"- **Unconstrained Throughput (`daily_limit=100`) Break-Even Latency (expected net ROI = 0%):** "
        f"`{_fmt_opt_num(sw['latency_unconstrained']['breakeven_latency_sec'], '.2f', ' s')}`",
        "- **Operational Cutoffs:** target `<= 5s`, soft warn `>= 10s`, hard warn `>= 15s`.",
        "",
        "### 1a. R16 Default Policy (`daily_limit=4`, `25 €/15 €`, `08:00–22:00`)",
        "",
        "| Latency (s) | Filled / Run | Fill Rate (%) | Nominal ROI (%) | Realized ROI (%) | Expected Net ROI (%) | ROI Capture | Net P/L (€ ± 95% CI) | Expected P/L (€) | Worst DD Mean/Max (€) | Storno Trig (%) | Storno OK (%) | Phone Storno (%) | Unhedged (%) |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in sw["latency_r16"]["rows"]:
        lines.append(_fmt_sweep_row(f"{r['config']['reaction_latency_sec']:g}", r))

    lines += [
        "",
        "### 1b. Unconstrained Throughput (`daily_limit=100`, pure microstructure latency decay)",
        "",
        "| Latency (s) | Filled / Run | Fill Rate (%) | Nominal ROI (%) | Realized ROI (%) | Expected Net ROI (%) | ROI Capture | Net P/L (€ ± 95% CI) | Expected P/L (€) | Worst DD Mean/Max (€) | Storno Trig (%) | Storno OK (%) | Phone Storno (%) | Unhedged (%) |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in sw["latency_unconstrained"]["rows"]:
        lines.append(_fmt_sweep_row(f"{r['config']['reaction_latency_sec']:g}", r))

    lines += [
        "",
        "---",
        "",
        "## 2. Storno-Ordered Execution (`assisted.js`) vs. Naive Unordered Execution",
        "",
        "### 2a. Overall Portfolio Comparison (R16 Default & High-Throughput)",
        "",
        "| Mode | Filled / Run | Fill Rate (%) | Nominal ROI (%) | Realized ROI (%) | Expected Net ROI (%) | ROI Capture | Net P/L (€ ± 95% CI) | Expected P/L (€) | Worst DD Mean/Max (€) | Storno Trig (%) | Storno OK (%) | Phone Storno (%) | Unhedged (%) |",
        "|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in sw["storno_vs_naive_r16"] + sw["storno_vs_naive_unconstrained"]:
        lines.append(_fmt_sweep_row(r["label"], r))

    lines += [
        "",
        "### 2b. Pair-Group Breakout (`Synottip` / `Stake` paired with `FortunaSK` / `NikeSK` / `Tipos`, `daily_limit=100` for high sample size)",
        "",
        "| Mode | Pair Group | Leg-1 Acc / Run | Filled / Run | Expected Net ROI (%) | Expected P/L (€) | Realized P/L (€) | Worst DD Max (€) | Storno Trig (%) | Storno OK (%) | Phone Storno / Run | No-Storno / Run | Unhedged (%) |",
        "|:---|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in sw["storno_vs_naive_unconstrained"]:
        for grp in (
            "Synottip x {FortunaSK,NikeSK,Tipos}",
            "Stake x {FortunaSK,NikeSK,Tipos}",
            "OnlineStorno x OnlineStorno",
        ):
            g = (r.get("by_pair_group") or {}).get(grp)
            if not g:
                continue
            lines.append(
                f"| `{r['label']}` | {grp} | {g['leg1_accepted_per_run']:.1f} | {g['filled_per_run']:.1f} | "
                f"{g['expected_net_roi_pct']:.2f} | {g['expected_net_pnl_eur_per_run']:+.2f} | "
                f"{g['net_pnl_eur_per_run']:+.2f} | {g['worst_drawdown_max_eur']:.2f} | "
                f"{g['storno_trigger_rate_pct']:.1f} | {g['storno_success_rate_pct']:.1f} | "
                f"{g['phone_storno_incidents_per_run']:.2f} | {g['no_storno_incidents_per_run']:.2f} | "
                f"{g['unhedged_exposure_rate_pct']:.2f} |"
            )

    lines += [
        "",
        "---",
        "",
        "## 3. Leg-2 Rejection Rate × Stake-Cap Severity Matrix",
        "",
        "| Cap Regime | Leg-2 Reject (%) | Filled / Run | Fill Rate (%) | Nominal ROI (%) | Realized ROI (%) | Expected Net ROI (%) | ROI Capture | Net P/L (€ ± 95% CI) | Expected P/L (€) | Worst DD Mean/Max (€) | Storno Trig (%) | Storno OK (%) | Unhedged (%) |",
        "|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in sw["rejection_x_cap_matrix"]:
        lines.append(
            f"| `{r['config']['cap_regime']}` | {r['config']['leg2_reject_rate']*100:.0f}% | "
            f"{r['filled_per_run']:.1f} | {r['fill_rate_pct']:.1f} | {r['nominal_roi_pct']:.2f} | "
            f"{r['realized_roi_pct']:.2f} | {r['expected_net_roi_pct']:.2f} | {r['roi_capture_ratio']:.3f} | "
            f"{r['net_pnl_eur']:+.2f} ± {r['net_pnl_ci95_eur']:.2f} | {r['expected_net_pnl_eur']:+.2f} | "
            f"{r['worst_drawdown_mean_eur']:.2f} / {r['worst_drawdown_max_eur']:.2f} | "
            f"{r['storno_trigger_rate_pct']:.1f} | {r['storno_success_rate_pct']:.1f} | "
            f"{r['unhedged_exposure_rate_pct']:.2f} |"
        )

    lines += [
        "",
        "---",
        "",
        "## 4. R16 Policy Lever Comparisons",
        "",
        "| Scenario | Policy Summary | Filled / Run | Fill Rate (%) | Turnover (€) | Expected Net ROI (%) | ROI Capture | Net P/L (€ ± 95% CI) | Expected P/L (€) | Worst DD Max (€) | Unhedged (%) | Top Policy Blocks |",
        "|:---|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|:---|",
    ]
    for r in sw["policy_levers"]:
        c = r["config"]
        ps = (
            f"{c['stake_eur']:.0f}€/{c['leg_limit_eur']:.0f}€ d={c['daily_limit']} "
            f"{c['start_hm']}-{c['end_hm']} sp={c['spacing_min']}m "
            f"{'2-leg' if c['two_only'] else '2+3-leg'}"
            + (f" cap={c['daily_cap_eur']:.0f}€" if c["daily_cap_eur"] > 0 else "")
        )
        top_b = sorted(r["policy_blocked_counts"].items(), key=lambda kv: -kv[1])[:3]
        b_str = ", ".join(f"{k}:{v:.0f}" for k, v in top_b) if top_b else "—"
        lines.append(
            f"| `{r['label']}` | {ps} | {r['filled_per_run']:.1f} | {r['fill_rate_pct']:.1f} | "
            f"{r['turnover_eur_per_run']:.0f} | {r['expected_net_roi_pct']:.2f} | {r['roi_capture_ratio']:.3f} | "
            f"{r['net_pnl_eur']:+.2f} ± {r['net_pnl_ci95_eur']:.2f} | {r['expected_net_pnl_eur']:+.2f} | "
            f"{r['worst_drawdown_max_eur']:.2f} | {r['unhedged_exposure_rate_pct']:.2f} | {b_str} |"
        )

    lines += [
        "",
        "---",
        "",
        "## 5. Bookmaker-Pair Realizable Net P/L Ranking",
        "",
        "### 5a. R16 Baseline (`daily_limit=4`, `tipos_drop` cap regime)",
        "",
        "| Rank | Bookmaker Pair | Risk Flag | n (Det) | Filled / Run | Fill Rate (%) | Nominal ROI (%) | Expected Net ROI (%) | Realized ROI (%) | ROI Capture | Expected Net P/L (€) | Realized P/L (€) | Storno Trig (%) | Unhedged (%) |",
        "|---:|:---|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    if sw["pair_ranking_r16"]:
        for idx, p in enumerate(sw["pair_ranking_r16"], start=1):
            lines.append(_fmt_pair_row(idx, p))
    else:
        lines.append("| — | No 2-leg pairs available | — | 0 | 0.0 | 0.0 | 0.00 | 0.00 | 0.00 | 0.000 | +0.00 | +0.00 | 0.0 | 0.00 |")

    lines += [
        "",
        "### 5b. Unconstrained Throughput (`daily_limit=100`, isolating pair execution quality & storno/cap drag)",
        "",
        "| Rank | Bookmaker Pair | Risk Flag | n (Det) | Filled / Run | Fill Rate (%) | Nominal ROI (%) | Expected Net ROI (%) | Realized ROI (%) | ROI Capture | Expected Net P/L (€) | Realized P/L (€) | Storno Trig (%) | Unhedged (%) |",
        "|---:|:---|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    if sw["pair_ranking_unconstrained"]:
        for idx, p in enumerate(sw["pair_ranking_unconstrained"], start=1):
            lines.append(_fmt_pair_row(idx, p))
    else:
        lines.append("| — | No 2-leg pairs available | — | 0 | 0.0 | 0.0 | 0.00 | 0.00 | 0.00 | 0.000 | +0.00 | +0.00 | 0.0 | 0.00 |")

    lines += [
        "",
        "---",
        "",
        "## Methodological Notes & Uncertainty Honesty",
        "",
        "1. **What this simulator proves:** Internal R16 execution-policy enforcement (`execution_policy.validate`, "
        "`owner_stake.total_stake`, `bettracker_policy.policy_check` / `filter_variants`), whole-euro allocation "
        "(`allocation.allocate`, `arbitrage.calc_stakes`, `execution.js` counterpart re-hedging), duplicate-bookmaker "
        "alternative resolution (`arbitrage.alternative`), two-tier settlement assessment (`settlement_tiers`), "
        "PREMATCH freshness & high-ROI review gates (`PrematchFreshnessPolicy`, `consistency.evaluate_price_anomalies`), "
        "and canonical `assisted.js` storno leg ordering.",
        "2. **What this simulator does NOT prove:** Live bookmaker acceptance probability, real-world personal account "
        "gubbing/limiting timelines, actual customer-support phone storno willingness at SYNOTtip, or future real-money P/L.",
        "3. **Why both Expected Net P/L and Realized Net P/L are reported:** Complete filled arbs earn deterministic "
        "locked margins, whereas unhedged Leg-1 exposures carry ±100% single-bet outcome variance. Expected Net P/L "
        "(analytical EV under latent fair probabilities with adverse selection) isolates systematic parameter sensitivity "
        "cleanly, while Realized Net P/L (± 95% CI across seeds) and Worst-Case Drawdown expose true tail-risk variance.",
        "",
    ]
    return "\n".join(lines)


def _fmt_sweep_row(first_col: str, r: dict[str, Any]) -> str:
    return (
        f"| `{first_col}` | {r['filled_per_run']:.1f} | {r['fill_rate_pct']:.1f} | "
        f"{r['nominal_roi_pct']:.2f} | {r['realized_roi_pct']:.2f} | {r['expected_net_roi_pct']:.2f} | "
        f"{r['roi_capture_ratio']:.3f} | {r['net_pnl_eur']:+.2f} ± {r['net_pnl_ci95_eur']:.2f} | "
        f"{r['expected_net_pnl_eur']:+.2f} | "
        f"{r['worst_drawdown_mean_eur']:.2f} / {r['worst_drawdown_max_eur']:.2f} | "
        f"{r['storno_trigger_rate_pct']:.1f} | {r['storno_success_rate_pct']:.1f} | "
        f"{r['phone_only_storno_rate_pct']:.1f} | {r['unhedged_exposure_rate_pct']:.2f} |"
    )


def _fmt_pair_row(rank: int, p: dict[str, Any]) -> str:
    if p.get("double_no_online_storno"):
        flag = "DOUBLE NO-ONLINE-STORNO"
    elif p.get("risk_flag") == "single_no_online_storno":
        flag = "1 no-online-storno"
    else:
        flag = "online storno"
    if p.get("low_sample_warning"):
        flag += " (low-n)"
    return (
        f"| {rank} | {p['pair']} | {flag} | {p['detected_per_run']:.1f} | {p['filled_per_run']:.1f} | "
        f"{p['fill_rate_pct']:.1f} | {p['nominal_roi_pct']:.2f} | {p['expected_net_roi_pct']:.2f} | "
        f"{p['realized_roi_pct']:.2f} | {p['roi_capture_ratio']:.3f} | "
        f"{p['expected_net_pnl_eur_per_run']:+.2f} | {p['net_pnl_eur_per_run']:+.2f} | "
        f"{p['storno_trigger_rate_pct']:.1f} | {p['unhedged_exposure_rate_pct']:.2f} |"
    )


def write_results(report: dict[str, Any], out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "summary.json"
    md_path = out_dir / "sensitivity_tables.md"
    json_bytes = json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    json_path.write_text(json_bytes, encoding="utf-8")
    md_path.write_text(render_markdown_report(report), encoding="utf-8")
    return json_path, md_path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Deterministic R16 Shadow-Execution Replay Simulator (offline, stdlib-only)."
    )
    parser.add_argument("--days", type=int, default=30, help="Number of simulated calendar days (default: 30).")
    parser.add_argument("--seed", type=int, default=20261215, help="Deterministic RNG base seed.")
    parser.add_argument("--seeds", type=int, default=5, help="Number of ensemble seeds for sweeps (default: 5).")
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=REPO_ROOT / "tools" / "replay" / "results",
        help="Output directory for reproducible JSON + Markdown results.",
    )
    parser.add_argument("--fast", action="store_true", help="Fast mode (fewer days/seeds for quick checks).")
    parser.add_argument(
        "--sweep",
        action="store_true",
        help="Run all structured sensitivity sweeps (default behavior when writing full results).",
    )
    parser.add_argument(
        "--snapshot-db",
        type=Path,
        default=None,
        help="Optional local arb_history.sqlite3 snapshot path to replay strictly read-only & anonymized.",
    )
    parser.add_argument(
        "--max-episodes",
        type=int,
        default=DEFAULT_MAX_EPISODES,
        help=f"Maximum episodes loaded from --snapshot-db (default: {DEFAULT_MAX_EPISODES}; 0 = unbounded).",
    )
    parser.add_argument(
        "--low-sample-threshold",
        type=int,
        default=DEFAULT_LOW_SAMPLE_THRESHOLD,
        help=f"Threshold for low_sample_warning (default: {DEFAULT_LOW_SAMPLE_THRESHOLD}).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    n_seeds = args.seeds if args.sweep else (1 if args.fast else args.seeds)
    if args.snapshot_db is not None:
        report = run_snapshot_sweeps(
            args.snapshot_db,
            seed=args.seed,
            n_seeds=n_seeds,
            max_episodes=args.max_episodes,
            low_sample_threshold=args.low_sample_threshold,
            fast=args.fast,
        )
    else:
        report = run_all_sweeps(
            days=args.days,
            seed=args.seed,
            n_seeds=n_seeds,
            fast=args.fast,
            low_sample_threshold=args.low_sample_threshold,
        )
    json_path, md_path = write_results(report, args.out_dir)
    base = report["baseline"]
    sw = report["sweeps"]
    mode = report["meta"].get("mode", "synthetic")
    sample_n = report.get("sample_summary", {}).get("n", 0)
    print(f"[shadow_sim] Wrote {json_path} and {md_path}")
    print(
        f"[shadow_sim] Baseline ({mode}, n={sample_n}, {report['meta']['days']}d x {report['meta']['n_seeds']} seeds): "
        f"filled={base['filled_per_run']:.1f}, fill_rate={base['fill_rate_pct']:.1f}%, "
        f"nom_roi={base['nominal_roi_pct']:.2f}%, exp_net_roi={base['expected_net_roi_pct']:.2f}%, "
        f"exp_pnl={base['expected_net_pnl_eur']:+.2f} EUR, real_pnl={base['net_pnl_eur']:+.2f} EUR, "
        f"unhedged={base['unhedged_exposure_rate_pct']:.2f}%"
    )
    be_r16 = sw["latency_r16"]["breakeven_latency_sec"]
    be_unlim = sw["latency_unconstrained"]["breakeven_latency_sec"]
    print(
        f"[shadow_sim] Break-even latency: R16={f'{be_r16}s' if be_r16 is not None else 'N/A'}, "
        f"unconstrained={f'{be_unlim}s' if be_unlim is not None else 'N/A'}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
