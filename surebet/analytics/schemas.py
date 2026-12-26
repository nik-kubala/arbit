"""Canonical typed contracts and frozen DTOs for ``surebet.analytics``.

Pure Python stdlib + read-only references to ``surebet.execution`` contracts.
Scope: registered Slovak sessions only (``Stake`` is excluded everywhere).
Zero real balances, credentials, or PII in any DTO.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from typing import Any

from surebet.bookmaker_registry import SK_BOOKS
from surebet.execution.pilot_contracts import LIVE_CAPABILITIES, PILOT_DRY_PAIRS
from surebet.execution.storno import get_storno_rule

# ---------------------------------------------------------------------------
# Canonical Slovak scope (Stake strictly excluded)
# ---------------------------------------------------------------------------

SK_BOOKMAKERS = SK_BOOKS
SK_BOOKMAKERS_SET: frozenset[str] = frozenset(SK_BOOKMAKERS)

# Keep the public name and unordered keys. Only pairs with a feasible direction
# enter planning; per-book telemetry still covers every registered SK session.
SK_PAIRS_15: tuple[tuple[str, str], ...] = tuple(sorted(
    (a, b) if a < b else (b, a) for a, b in PILOT_DRY_PAIRS
))
ELIGIBLE_SK_BOOKMAKERS = tuple(b for b in SK_BOOKMAKERS if any(b in pair for pair in SK_PAIRS_15))

SPORT_MATCH_DURATION_HOURS: Mapping[str, float] = {
    "soccer": 2.0,
    "basketball": 2.25,
    "icehockey": 2.5,
    "handball": 1.75,
    "volleyball": 2.0,
    "tennis": 2.25,
    "tabletennis": 0.75,
    "esports": 1.5,
    "default": 2.0,
}
DEFAULT_SETTLEMENT_LAG_HOURS: float = 0.5
LOW_SAMPLE_THRESHOLD: int = 20

ROI_THRESHOLD_KEYS: tuple[float, ...] = (0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 4.0)
DEFAULT_LATENCY_STAGES: tuple[str, ...] = (
    "browser_ready_ms",
    "check_login_ms",
    "open_match_done_ms",
    "select_and_odds_ms",
    "fill_stake_ms",
)

# Parametric execution latency assumptions (N_LIVE == 0; explicitly tagged parametric).
DEFAULT_SUBMIT_LATENCY_SEC: float = 1.2
DEFAULT_RECHECK_SUBMIT_SEC: float = 1.5
DEFAULT_CANCEL_LATENCY_SEC: float = 1.0
DEFAULT_QUOTE_AGE_AT_DETECT_SEC: float = 7.9


def canonical_pair(book_a: str, book_b: str) -> tuple[str, str]:
    """Return canonical sorted SK pair ``(a, b)`` with ``a < b``; rejects non-SK books."""
    if book_a not in SK_BOOKMAKERS_SET or book_b not in SK_BOOKMAKERS_SET:
        raise ValueError(
            f"Unsupported bookmaker pair ({book_a!r}, {book_b!r}); allowed SK books: {SK_BOOKMAKERS}"
        )
    if book_a == book_b:
        raise ValueError(f"Pair bookmakers must be distinct, got {book_a!r}")
    return (book_a, book_b) if book_a < book_b else (book_b, book_a)


def planning_pair(book_a: str, book_b: str) -> tuple[str, str]:
    """Canonical pair with at least one approved order, unlike a historical pair key."""
    pair = canonical_pair(book_a, book_b)
    if pair not in SK_PAIRS_15:
        raise ValueError("No approved direction for this bookmaker pair")
    return pair


def pair_key_str(pair: tuple[str, str]) -> str:
    """Stable JSON-safe string key for a canonical pair."""
    a, b = canonical_pair(pair[0], pair[1])
    return f"{a}__{b}"


def parse_pair_key(key: str) -> tuple[str, str]:
    """Inverse of ``pair_key_str``."""
    parts = key.split("__")
    if len(parts) != 2:
        raise ValueError(f"Invalid pair key: {key!r}")
    return canonical_pair(parts[0], parts[1])


def _jsonable(value: Any) -> Any:
    if isinstance(value, tuple):
        return [_jsonable(v) for v in value]
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    return value


# ---------------------------------------------------------------------------
# Bookmaker Capability Snapshot (Read-Only from surebet.execution)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BookmakerCapability:
    """Immutable capability record combining R16 storno rules and LIVE_CAPABILITIES."""

    bookmaker: str
    online_cancel_supported: bool
    cancel_window_sec: int | None
    min_cancel_window_sec: int | None
    effective_window_sec: int | None
    cancel_conditional: bool
    storno_rank: int
    live_adapter_unlocked: bool
    max_leg_order_role: str

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


def get_bookmaker_capabilities() -> dict[str, BookmakerCapability]:
    """Include new SK sessions in telemetry without implying execution privileges."""
    out: dict[str, BookmakerCapability] = {}
    for book in SK_BOOKMAKERS:
        rule = get_storno_rule(book)
        cap = LIVE_CAPABILITIES.get(book)
        if cap is None:
            out[book] = BookmakerCapability(
                bookmaker=book, online_cancel_supported=False, cancel_window_sec=None,
                min_cancel_window_sec=None, effective_window_sec=None, cancel_conditional=False,
                storno_rank=int(rule.rank), live_adapter_unlocked=False, max_leg_order_role="FORBIDDEN",
            )
            continue
        eff_win: int | None = None
        if cap.online_cancel_supported:
            if rule.window_seconds is not None:
                eff_win = int(rule.window_seconds)
            elif rule.min_window_seconds is not None:
                eff_win = int(rule.min_window_seconds)
        out[book] = BookmakerCapability(
            bookmaker=book,
            online_cancel_supported=bool(cap.online_cancel_supported),
            cancel_window_sec=int(cap.cancel_window_sec) if cap.cancel_window_sec is not None else None,
            min_cancel_window_sec=int(rule.min_window_seconds) if rule.min_window_seconds is not None else None,
            effective_window_sec=eff_win,
            cancel_conditional=bool(cap.cancel_conditional),
            storno_rank=int(rule.rank),
            live_adapter_unlocked=bool(cap.live_adapter_unlocked),
            max_leg_order_role=str(cap.max_leg_order_role),
        )
    return out


# ---------------------------------------------------------------------------
# Summary Statistics DTOs
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class QuantileSummary:
    """Empirical quantile summary with explicit sample count and low-sample flag."""

    n: int
    mean: float | None
    p10: float | None
    p25: float | None
    p50: float | None
    p75: float | None
    p90: float | None
    p95: float | None
    min_val: float | None
    max_val: float | None
    low_sample: bool

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> QuantileSummary:
        return cls(
            n=int(data["n"]),
            mean=float(data["mean"]) if data.get("mean") is not None else None,
            p10=float(data["p10"]) if data.get("p10") is not None else None,
            p25=float(data["p25"]) if data.get("p25") is not None else None,
            p50=float(data["p50"]) if data.get("p50") is not None else None,
            p75=float(data["p75"]) if data.get("p75") is not None else None,
            p90=float(data["p90"]) if data.get("p90") is not None else None,
            p95=float(data["p95"]) if data.get("p95") is not None else None,
            min_val=float(data["min_val"]) if data.get("min_val") is not None else None,
            max_val=float(data["max_val"]) if data.get("max_val") is not None else None,
            low_sample=bool(data["low_sample"]),
        )


@dataclass(frozen=True)
class ProportionCI:
    """Binomial proportion with Wilson score 95% confidence interval."""

    k: int
    n: int
    rate: float | None
    ci_low: float | None
    ci_high: float | None
    low_sample: bool

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ProportionCI:
        return cls(
            k=int(data["k"]),
            n=int(data["n"]),
            rate=float(data["rate"]) if data.get("rate") is not None else None,
            ci_low=float(data["ci_low"]) if data.get("ci_low") is not None else None,
            ci_high=float(data["ci_high"]) if data.get("ci_high") is not None else None,
            low_sample=bool(data["low_sample"]),
        )


# ---------------------------------------------------------------------------
# Telemetry Snapshot DTOs
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BookmakerLatencyProfile:
    """Per-bookmaker WARM execution latency and outcome-rate profile."""

    bookmaker: str
    warm_ready_prep_ms: QuantileSummary
    warm_all_prep_ms: QuantileSummary
    stage_medians_ms: dict[str, float | None]
    lognormal_mu_sec: float
    lognormal_sigma_sec: float
    ready_rate: ProportionCI
    odds_shifted_rate: ProportionCI
    rejected_rate: ProportionCI
    uncertain_rate: ProportionCI
    arb_history_odds_down_rate: ProportionCI
    submit_latency_sec_param: float = DEFAULT_SUBMIT_LATENCY_SEC
    recheck_submit_sec_param: float = DEFAULT_RECHECK_SUBMIT_SEC
    cancel_latency_sec_param: float = DEFAULT_CANCEL_LATENCY_SEC

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BookmakerLatencyProfile:
        return cls(
            bookmaker=str(data["bookmaker"]),
            warm_ready_prep_ms=QuantileSummary.from_dict(data["warm_ready_prep_ms"]),
            warm_all_prep_ms=QuantileSummary.from_dict(data["warm_all_prep_ms"]),
            stage_medians_ms={
                str(k): (float(v) if v is not None else None)
                for k, v in (data.get("stage_medians_ms") or {}).items()
            },
            lognormal_mu_sec=float(data["lognormal_mu_sec"]),
            lognormal_sigma_sec=float(data["lognormal_sigma_sec"]),
            ready_rate=ProportionCI.from_dict(data["ready_rate"]),
            odds_shifted_rate=ProportionCI.from_dict(data["odds_shifted_rate"]),
            rejected_rate=ProportionCI.from_dict(data["rejected_rate"]),
            uncertain_rate=ProportionCI.from_dict(data["uncertain_rate"]),
            arb_history_odds_down_rate=ProportionCI.from_dict(data["arb_history_odds_down_rate"]),
            submit_latency_sec_param=float(data.get("submit_latency_sec_param", DEFAULT_SUBMIT_LATENCY_SEC)),
            recheck_submit_sec_param=float(data.get("recheck_submit_sec_param", DEFAULT_RECHECK_SUBMIT_SEC)),
            cancel_latency_sec_param=float(data.get("cancel_latency_sec_param", DEFAULT_CANCEL_LATENCY_SEC)),
        )


@dataclass(frozen=True)
class PairEmpiricalStats:
    """Empirical lifespan, ROI, latency survival, and pilot outcomes for one SK pair."""

    pair: tuple[str, str]
    overlap_days: float
    n_all_2leg: int
    n_market_ended: int
    n_right_censored: int
    n_instant_rejected_or_stale: int
    n_identity_verified: int
    freq_per_day_all: float
    freq_per_day_market: float
    freq_per_day_verified: float
    roi_pct_all: QuantileSummary
    roi_pct_market: QuantileSummary
    roi_above_thresholds: dict[str, int]
    lifespan_ended_sec: QuantileSummary
    lifespan_lower_bound_sec: QuantileSummary
    lifespan_all_sec: QuantileSummary
    lockup_hours: QuantileSummary
    exec_prep_latency_sec: float
    exec_total_horizon_sec: float
    survival_at_prep_exec: ProportionCI
    survival_at_total_horizon: ProportionCI
    survival_lower_bound_at_prep: float | None
    cond_survive_leg2_gap: float | None
    hazard_per_sec: float
    pilot_attempts_n: int
    pilot_completed_n: int
    pilot_odds_dropped_n: int
    pilot_technical_n: int
    pilot_guard_n: int
    pilot_access_n: int
    avg_leg1_stake_share: float

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PairEmpiricalStats:
        p_raw = data["pair"]
        pair = canonical_pair(str(p_raw[0]), str(p_raw[1]))
        return cls(
            pair=pair,
            overlap_days=float(data["overlap_days"]),
            n_all_2leg=int(data["n_all_2leg"]),
            n_market_ended=int(data["n_market_ended"]),
            n_right_censored=int(data["n_right_censored"]),
            n_instant_rejected_or_stale=int(data["n_instant_rejected_or_stale"]),
            n_identity_verified=int(data["n_identity_verified"]),
            freq_per_day_all=float(data["freq_per_day_all"]),
            freq_per_day_market=float(data["freq_per_day_market"]),
            freq_per_day_verified=float(data["freq_per_day_verified"]),
            roi_pct_all=QuantileSummary.from_dict(data["roi_pct_all"]),
            roi_pct_market=QuantileSummary.from_dict(data["roi_pct_market"]),
            roi_above_thresholds={str(k): int(v) for k, v in (data.get("roi_above_thresholds") or {}).items()},
            lifespan_ended_sec=QuantileSummary.from_dict(data["lifespan_ended_sec"]),
            lifespan_lower_bound_sec=QuantileSummary.from_dict(data["lifespan_lower_bound_sec"]),
            lifespan_all_sec=QuantileSummary.from_dict(data["lifespan_all_sec"]),
            lockup_hours=QuantileSummary.from_dict(data["lockup_hours"]),
            exec_prep_latency_sec=float(data["exec_prep_latency_sec"]),
            exec_total_horizon_sec=float(data["exec_total_horizon_sec"]),
            survival_at_prep_exec=ProportionCI.from_dict(data["survival_at_prep_exec"]),
            survival_at_total_horizon=ProportionCI.from_dict(data["survival_at_total_horizon"]),
            survival_lower_bound_at_prep=(
                float(data["survival_lower_bound_at_prep"])
                if data.get("survival_lower_bound_at_prep") is not None
                else None
            ),
            cond_survive_leg2_gap=(
                float(data["cond_survive_leg2_gap"])
                if data.get("cond_survive_leg2_gap") is not None
                else None
            ),
            hazard_per_sec=float(data["hazard_per_sec"]),
            pilot_attempts_n=int(data["pilot_attempts_n"]),
            pilot_completed_n=int(data["pilot_completed_n"]),
            pilot_odds_dropped_n=int(data["pilot_odds_dropped_n"]),
            pilot_technical_n=int(data["pilot_technical_n"]),
            pilot_guard_n=int(data["pilot_guard_n"]),
            pilot_access_n=int(data["pilot_access_n"]),
            avg_leg1_stake_share=float(data.get("avg_leg1_stake_share", 0.5)),
        )


@dataclass(frozen=True)
class GroupEmpiricalStats:
    """Empirical summary aggregated by sport or canonical market family."""

    group: str
    n_all_2leg: int
    n_market_ended: int
    n_identity_verified: int
    freq_per_day_market: float
    roi_pct_market: QuantileSummary
    lifespan_ended_sec: QuantileSummary
    lockup_hours: QuantileSummary
    survival_at_6s: float | None
    survival_at_12s: float | None
    pilot_attempts_n: int
    pilot_completed_n: int
    pilot_odds_dropped_n: int
    pilot_technical_n: int
    pilot_guard_n: int

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> GroupEmpiricalStats:
        return cls(
            group=str(data["group"]),
            n_all_2leg=int(data["n_all_2leg"]),
            n_market_ended=int(data["n_market_ended"]),
            n_identity_verified=int(data["n_identity_verified"]),
            freq_per_day_market=float(data["freq_per_day_market"]),
            roi_pct_market=QuantileSummary.from_dict(data["roi_pct_market"]),
            lifespan_ended_sec=QuantileSummary.from_dict(data["lifespan_ended_sec"]),
            lockup_hours=QuantileSummary.from_dict(data["lockup_hours"]),
            survival_at_6s=float(data["survival_at_6s"]) if data.get("survival_at_6s") is not None else None,
            survival_at_12s=float(data["survival_at_12s"]) if data.get("survival_at_12s") is not None else None,
            pilot_attempts_n=int(data["pilot_attempts_n"]),
            pilot_completed_n=int(data["pilot_completed_n"]),
            pilot_odds_dropped_n=int(data["pilot_odds_dropped_n"]),
            pilot_technical_n=int(data["pilot_technical_n"]),
            pilot_guard_n=int(data["pilot_guard_n"]),
        )


@dataclass(frozen=True)
class TelemetrySnapshot:
    """Anonymized read-only empirical snapshot extracted from proxmox2 or local SQLite."""

    extracted_at_utc: str
    source_mode: str
    arb_history_span_days: float
    pilot_attempts_span_days: float
    filter_funnel: dict[str, Any]
    scanner_crosscheck: dict[str, Any]
    seen_jsonl_crosscheck: dict[str, Any]
    bookmaker_windows: dict[str, dict[str, Any]]
    bookmaker_latencies: dict[str, BookmakerLatencyProfile]
    pair_stats: dict[tuple[str, str], PairEmpiricalStats]
    sport_stats: list[GroupEmpiricalStats]
    market_family_stats: list[GroupEmpiricalStats]
    failure_breakdown: dict[str, Any]
    pilot_skips_summary: dict[str, Any]
    global_waterfall_ms: dict[str, QuantileSummary]

    def to_dict(self) -> dict[str, Any]:
        return {
            "extracted_at_utc": self.extracted_at_utc,
            "source_mode": self.source_mode,
            "arb_history_span_days": self.arb_history_span_days,
            "pilot_attempts_span_days": self.pilot_attempts_span_days,
            "filter_funnel": _jsonable(self.filter_funnel),
            "scanner_crosscheck": _jsonable(self.scanner_crosscheck),
            "seen_jsonl_crosscheck": _jsonable(self.seen_jsonl_crosscheck),
            "bookmaker_windows": _jsonable(self.bookmaker_windows),
            "bookmaker_latencies": {k: v.to_dict() for k, v in self.bookmaker_latencies.items()},
            "pair_stats": {pair_key_str(k): v.to_dict() for k, v in sorted(self.pair_stats.items())},
            "sport_stats": [s.to_dict() for s in self.sport_stats],
            "market_family_stats": [m.to_dict() for m in self.market_family_stats],
            "failure_breakdown": _jsonable(self.failure_breakdown),
            "pilot_skips_summary": _jsonable(self.pilot_skips_summary),
            "global_waterfall_ms": {k: v.to_dict() for k, v in self.global_waterfall_ms.items()},
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TelemetrySnapshot:
        pair_map: dict[tuple[str, str], PairEmpiricalStats] = {}
        for k, v in (data.get("pair_stats") or {}).items():
            ps = PairEmpiricalStats.from_dict(v)
            pair_map[parse_pair_key(k) if "__" in str(k) else ps.pair] = ps
        return cls(
            extracted_at_utc=str(data["extracted_at_utc"]),
            source_mode=str(data["source_mode"]),
            arb_history_span_days=float(data["arb_history_span_days"]),
            pilot_attempts_span_days=float(data["pilot_attempts_span_days"]),
            filter_funnel=dict(data.get("filter_funnel") or {}),
            scanner_crosscheck=dict(data.get("scanner_crosscheck") or {}),
            seen_jsonl_crosscheck=dict(data.get("seen_jsonl_crosscheck") or {}),
            bookmaker_windows={str(k): dict(v) for k, v in (data.get("bookmaker_windows") or {}).items()},
            bookmaker_latencies={
                str(k): BookmakerLatencyProfile.from_dict(v)
                for k, v in (data.get("bookmaker_latencies") or {}).items()
            },
            pair_stats=pair_map,
            sport_stats=[GroupEmpiricalStats.from_dict(x) for x in (data.get("sport_stats") or ())],
            market_family_stats=[GroupEmpiricalStats.from_dict(x) for x in (data.get("market_family_stats") or ())],
            failure_breakdown=dict(data.get("failure_breakdown") or {}),
            pilot_skips_summary=dict(data.get("pilot_skips_summary") or {}),
            global_waterfall_ms={
                str(k): QuantileSummary.from_dict(v)
                for k, v in (data.get("global_waterfall_ms") or {}).items()
            },
        )


# ---------------------------------------------------------------------------
# Monte Carlo EV & Tail-Risk DTOs
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SimParams:
    """Parameters for two-leg sequential execution EV & tail-risk simulation."""

    leg1_bookmaker: str
    leg2_bookmaker: str
    roi_pct: float
    stake_eur: float = 10.0
    leg1_stake_share: float = 0.5
    odds1: float = 2.04
    leg1_prep_mu_sec: float = 0.85
    leg1_prep_sigma_sec: float = 0.35
    leg2_prep_mu_sec: float = 0.85
    leg2_prep_sigma_sec: float = 0.35
    leg1_submit_mu_sec: float = 0.12
    leg1_submit_sigma_sec: float = 0.25
    leg2_recheck_submit_mu_sec: float = 0.35
    leg2_recheck_submit_sigma_sec: float = 0.25
    leg1_cancel_mu_sec: float = -0.05
    leg1_cancel_sigma_sec: float = 0.30
    p_pre_abort: float = 0.25
    p_leg1_reject: float = 0.05
    p_leg2_tech_reject: float = 0.03
    leg2_hazard_per_sec: float = 0.012
    leg1_online_cancel_supported: bool = True
    leg1_cancel_window_sec: float | None = 600.0
    leg1_cancel_conditional: bool = False
    cancel_safety_margin_sec: float = 5.0
    p_cancel_base: float = 0.92
    p_conditional_active: float = 0.90
    storno_slippage_frac: float = 0.0
    storno_fixed_cost_eur: float = 0.0
    rehedge_loss_mean_frac: float = 0.10
    rehedge_loss_sigma: float = 0.55
    p_naked_ride: float = 0.20
    vig_frac: float = 0.05
    adverse_edge_frac: float = 0.04
    use_whole_euro_alloc: bool = False
    max_stake_eur: int = 15

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


@dataclass(frozen=True)
class SimResult:
    """Output of deterministic Monte Carlo simulation + analytical cross-check."""

    n_paths: int
    seed: int
    roi_pct: float
    stake_eur: float
    ev_per_attempt_eur: float
    ev_per_submitted_eur: float
    ev_bps_per_submitted: float
    std_per_submitted_eur: float
    se_ev_eur: float
    sharpe_per_submitted: float
    var_95_eur: float
    cvar_95_eur: float
    cvar_99_eur: float
    worst_case_eur: float
    p_profit: float
    p_loss: float
    p_hedged: float
    p_storno_ok: float
    p_unhedged: float
    mean_leg2_gap_sec: float
    mean_p_leg2_fail: float
    mean_p_cancel_effective: float
    breakeven_roi_pct: float
    analytical_ev_per_submitted_eur: float
    analytical_breakeven_roi_pct: float
    whole_euro_drag_eur: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


@dataclass(frozen=True)
class SweepPoint:
    """One grid cell of ROI x stake x cancel-reliability sweep."""

    roi_pct: float
    stake_eur: float
    p_cancel_base: float
    ev_per_submitted_eur: float
    ev_bps_per_submitted: float
    ev_per_attempt_eur: float
    cvar_95_eur: float
    var_95_eur: float
    sharpe_per_submitted: float
    breakeven_roi_pct: float
    p_unhedged: float
    whole_euro_drag_eur: float

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


# ---------------------------------------------------------------------------
# Leg-Ordering Matrix DTOs
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class LegOrderEvaluation:
    """Evaluation of one directed leg ordering ``(leg1 -> leg2)``."""

    leg1: str
    leg2: str
    feasible: bool
    infeasible_reason: str | None
    ev_per_submitted_eur: float
    ev_bps_per_submitted: float
    cvar_95_eur: float
    breakeven_roi_pct: float
    analytical_ev_eur: float
    analytical_breakeven_roi_pct: float
    mean_leg2_gap_sec: float
    mean_p_leg2_fail: float
    mean_p_cancel_effective: float
    leg1_window_sec: int | None
    leg1_conditional: bool
    leg2_hazard_per_sec: float
    risk_adjusted_utility: float

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


@dataclass(frozen=True)
class PairLegOrderDecision:
    """Optimal leg-ordering decision for one canonical SK pair."""

    pair: tuple[str, str]
    recommended_leg1: str
    recommended_leg2: str
    recommended: LegOrderEvaluation
    reverse: LegOrderEvaluation
    ev_advantage_eur: float
    ev_advantage_bps: float
    r16_static_order: tuple[str, str]
    agrees_with_r16_static: bool
    hard_constraint_enforced: bool
    sensitivity_stable: bool
    rationale: str

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


# ---------------------------------------------------------------------------
# PARTIAL_ACCEPT Policy DTOs
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PartialAcceptParams:
    """Parameters for closed-form and discrete whole-euro PARTIAL_ACCEPT analysis."""

    planned_leg1_eur: float
    planned_leg2_eur: float
    odds1: str
    odds2: str
    min_leg2_stake_eur: float = 1.0
    max_total_exposure_eur: float = 15.0
    max_leg2_exposure_eur: float = 14.0
    p_leg2_fail: float = 0.08
    p_cancel_immediate: float = 0.92
    p_cancel_after_leg2: float = 0.90
    storno_slippage_frac: float = 0.0
    storno_fixed_cost_eur: float = 0.0
    leg2_submit_cost_eur: float = 0.0
    unhedged_expected_loss_frac: float = 0.12
    leg1_online_cancel_supported: bool = True
    whole_euro_leg2: bool = True

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


@dataclass(frozen=True)
class PartialAcceptDecision:
    """Action decision for a specific accepted fraction alpha."""

    alpha: float
    accepted_leg1_cents: int
    hedge_leg2_cents: int
    action: str  # "STORNO_LEG1" | "HEDGE_LEG2"
    reason: str
    ev_storno_eur: float
    ev_hedge_eur: float
    worst_loss_storno_eur: float
    worst_loss_hedge_eur: float
    hedged_worst_net_cents: int | None

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


@dataclass(frozen=True)
class PartialAcceptPolicy:
    """Combined continuous closed-form and discrete whole-euro PARTIAL_ACCEPT cutoffs."""

    params: PartialAcceptParams
    r1_hedge_margin: float
    l0_storno_loss_frac: float
    l1_post_leg2_loss_frac: float
    marginal_gain_m: float
    fixed_cost_hurdle: float
    alpha_ev_indifference: float
    alpha_min_leg2_stake: float
    alpha_zero_loss_min_stake: float
    alpha_max_exposure: float
    alpha_continuous_cutoff: float
    alpha_discrete_cutoff: float
    always_storno_required: bool
    rounding_dead_bands: tuple[tuple[float, float], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


@dataclass(frozen=True)
class PartialAcceptVerification:
    """Monte Carlo dominance comparison across ALWAYS_STORNO, ALWAYS_HEDGE, THRESHOLD_POLICY."""

    policy: PartialAcceptPolicy
    n_paths: int
    seed: int
    alphas: tuple[float, ...]
    ev_always_storno: tuple[float, ...]
    ev_always_hedge: tuple[float, ...]
    ev_threshold: tuple[float, ...]
    worst_always_storno: tuple[float, ...]
    worst_always_hedge: tuple[float, ...]
    worst_threshold: tuple[float, ...]
    mean_ev_always_storno: float
    mean_ev_always_hedge: float
    mean_ev_threshold: float
    global_worst_always_storno: float
    global_worst_always_hedge: float
    global_worst_threshold: float
    ev_dominates: bool
    worst_case_dominates: bool

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


# ---------------------------------------------------------------------------
# Bankroll Allocation & Turnover DTOs
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BankrollAllocation:
    """Normalized capital weights across the 6 SK bookmakers (sums to 1.0)."""

    regime_name: str
    method: str
    active_bookmakers: tuple[str, ...]
    weights: dict[str, float]
    mean_locked_eur_per_unit_day: dict[str, float]
    expected_lockup_hours: dict[str, float]
    active_daily_rate_total: float
    avg_stake_eur: float
    burst_z: float
    objective_value: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


@dataclass(frozen=True)
class ParametricBankrollPlan:
    """Concrete parametric split for an abstract total bankroll B (never real balances)."""

    regime_name: str
    total_bankroll_eur: float
    allocations_eur: dict[str, float]
    weights_pct: dict[str, float]
    max_concurrent_bets: dict[str, int]
    expected_daily_volume_eur: float
    capital_turnover_multiple: float
    estimated_stockout_prob: dict[str, float]
    expected_daily_ev_eur: float

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


@dataclass(frozen=True)
class BankrollReport:
    """Complete multi-regime bankroll optimization output for all 6 SK books."""

    allocations: list[BankrollAllocation]
    parametric_plans: list[ParametricBankrollPlan]
    notes: list[str]

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))
