"""Strictly read-only Inspector service for offline Shadow-Execution Replay reports.

Loads pre-generated shadow-simulator JSON reports from disk OR executes a bounded,
strictly read-only in-memory replay of an anonymized `arb_history.sqlite3` snapshot.
Never writes to disk, never mutates any SQLite file, never creates WAL/SHM sidecars,
never contacts live bookmakers, and never leaks raw event/team/path identifiers.
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_LOW_SAMPLE_THRESHOLD = 20
DEFAULT_SNAPSHOT_MAX_EPISODES = 400
MAX_REPORT_BYTES = 16 * 1024 * 1024

CALIBRATED_SIMULATION_DISCLAIMER = (
    "CALIBRATED OFFLINE SIMULATION — NOT A LIVE FINANCIAL GUARANTEE. "
    "Results are produced offline by replaying calibrated synthetic or anonymized historical "
    "prematch opportunities through R16 policy, whole-euro allocation, storno ordering, "
    "freshness, and same-direction rules. They do NOT predict live bookmaker acceptance, "
    "limiting, storno approval, or guaranteed future profit."
)

_ASSISTED_JS_PATH = Path(__file__).with_name("static") / "assisted.js"
_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_REPORT_REL = Path("tools") / "replay" / "results" / "summary.json"
_ASSISTED_RULES_CACHE: dict[str, dict[str, Any]] | None = None

_STORNO_MODE_MAP: dict[str, tuple[str, str]] = {
    "storno": ("storno_first", "Storno-first (assisted.js)"),
    "naive_outcome": ("baseline_outcome", "Baseline (outcome order)"),
    "naive_worst_first": ("worst_order", "Worst-order (no-storno first)"),
}

_POLICY_PROFILE_MAP: dict[str, tuple[str, str]] = {
    "baseline_25_15_d4_08_22_sp0_2leg": ("conservative_default", "Default / Conservative (4/day, 0m)"),
    "spacing_15m": ("conservative_4_day_15m", "Conservative (4/day, 15m spacing)"),
    "spacing_30m": ("conservative_4_day_30m", "Conservative (4/day, 30m spacing)"),
    "spacing_45m": ("conservative_4_day_45m", "Conservative (4/day, 45m spacing)"),
    "daily_limit_8": ("unspaced_8_day", "Unspaced (8/day, 0m)"),
    "spacing_45m_d8": ("balanced_8_day_45m", "Balanced (8/day, 45m spacing)"),
    "daily_limit_16": ("high_limit_16_day", "High Limit (16/day, 0m)"),
    "stake_25_leg_15_dailycap_50": ("daily_cap_50_eur", "Daily Cap 50 EUR (4/day)"),
    "stake_25_leg_15_dailycap_100": ("daily_cap_100_eur", "Daily Cap 100 EUR (4/day)"),
    "two_plus_three_leg": ("two_plus_three_leg", "2+3-Leg Markets (4/day)"),
    "two_plus_three_leg_d8": ("two_plus_three_leg_d8", "2+3-Leg Markets (8/day)"),
    "hours_24h_d4": ("hours_24h_d4", "24h Window 00:00-23:59 (4/day)"),
    "hours_24h_d8": ("hours_24h_d8", "24h Window 00:00-23:59 (8/day)"),
    "stake_15_leg_10": ("stake_15_leg_10", "Lower Stake 15/10 EUR (4/day)"),
    "stake_25_leg_25": ("stake_25_leg_25", "Relaxed Leg Cap 25/25 EUR (4/day)"),
    "stake_50_leg_30": ("stake_50_leg_30", "Higher Stake 50/30 EUR (4/day)"),
}


def _load_assisted_storno_rules() -> dict[str, dict[str, Any]]:
    global _ASSISTED_RULES_CACHE
    if _ASSISTED_RULES_CACHE is not None:
        return {k: dict(v) for k, v in _ASSISTED_RULES_CACHE.items()}
    try:
        text = _ASSISTED_JS_PATH.read_text(encoding="utf-8")
        match = re.search(r"const\s+rules\s*=\s*(\{.*?\});\s*\n\s*function\s+ordered", text, re.DOTALL)
        if match:
            parsed = json.loads(match.group(1))
            if isinstance(parsed, dict) and parsed:
                _ASSISTED_RULES_CACHE = parsed
                return {k: dict(v) for k, v in parsed.items()}
    except Exception:
        pass
    # Safe canonical fallback mirroring assisted.js
    return {
        "FortunaSK": {"online": "verified", "minutes": 10, "rank": 1},
        "NikeSK": {"online": "verified", "minutes": 5, "rank": 2},
        "Tipos": {"online": "verified", "minutes": 1, "rank": 3},
        "TipsportSK": {"online": "verified", "minutes": None, "rank": 4},
        "MonacoBetSK": {"online": "verified", "minutes": None, "rank": 4},
        "Synottip": {"online": "unavailable", "minutes": None, "rank": 5},
        "Stake": {"online": "unavailable", "minutes": None, "rank": 6},
    }


def _safe_float(value: Any, ndigits: int | None = None) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    if not math.isfinite(f):
        return None
    return round(f, ndigits) if ndigits is not None else f


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return int(round(value))
    return default


def _clamp_threshold(value: Any) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return DEFAULT_LOW_SAMPLE_THRESHOLD
    return max(1, min(n, 100_000))


def _latency_cutoff_zone(latency_sec: float) -> str:
    if latency_sec <= 5.0:
        return "target"
    if latency_sec < 10.0:
        return "watch"
    if latency_sec < 15.0:
        return "soft_warn"
    return "hard_warn"


def _parse_pair_books(pair: str, raw_books: Any = None) -> list[str]:
    if isinstance(raw_books, list) and raw_books:
        cleaned = [str(b).strip() for b in raw_books if isinstance(b, str) and b.strip()]
        if cleaned:
            return sorted(cleaned)
    raw = str(pair or "")
    if " × " in raw:
        parts = [p.strip() for p in raw.split(" × ") if p.strip()]
    elif " x " in raw:
        parts = [p.strip() for p in raw.split(" x ") if p.strip()]
    else:
        parts = [raw.strip()] if raw.strip() else []
    return sorted(parts)


def _pair_storno_flags(books: list[str]) -> tuple[bool, str | None]:
    rules = _load_assisted_storno_rules()
    if len(books) < 2:
        return False, None
    online_count = sum(
        1 for b in books if isinstance(rules.get(b), dict) and rules[b].get("online") == "verified"
    )
    if online_count == 0:
        return True, "double_no_online_storno"
    if online_count < len(books):
        return False, "single_no_online_storno"
    return False, None


def _ensure_disclaimer(raw_disclaimer: Any) -> str:
    if isinstance(raw_disclaimer, str):
        text = raw_disclaimer.strip()
        upper = text.upper()
        if text and "SIMULATION" in upper and "GUARANTEE" in upper:
            return text
    return CALIBRATED_SIMULATION_DISCLAIMER


def _sanitize_baseline_policy(raw_policy: Any, fallback_cfg: Any = None) -> dict[str, Any]:
    src = raw_policy if isinstance(raw_policy, dict) else {}
    cfg = fallback_cfg if isinstance(fallback_cfg, dict) else {}
    out: dict[str, Any] = {}
    stake = _safe_float(src.get("stake", cfg.get("stake_eur")), 2)
    if stake is not None:
        out["stake_eur"] = stake
    leg_limit = _safe_float(src.get("leg_limit", cfg.get("leg_limit_eur")), 2)
    if leg_limit is not None:
        out["leg_limit_eur"] = leg_limit
    daily_limit = src.get("daily_limit", cfg.get("daily_limit"))
    if isinstance(daily_limit, int) and not isinstance(daily_limit, bool):
        out["daily_limit"] = daily_limit
    daily_cap = _safe_float(src.get("daily_cap", cfg.get("daily_cap_eur")), 2)
    if daily_cap is not None:
        out["daily_cap_eur"] = daily_cap
    spacing = src.get("spacing", cfg.get("spacing_min"))
    if isinstance(spacing, int) and not isinstance(spacing, bool):
        out["spacing_min"] = spacing
    start = src.get("start", cfg.get("start_hm"))
    end = src.get("end", cfg.get("end_hm"))
    if isinstance(start, str) and re.fullmatch(r"\d{2}:\d{2}", start):
        out["start"] = start
    if isinstance(end, str) and re.fullmatch(r"\d{2}:\d{2}", end):
        out["end"] = end
    two_only = src.get("two_only", cfg.get("two_only"))
    if isinstance(two_only, bool):
        out["two_only"] = two_only
    lat = _safe_float(cfg.get("reaction_latency_sec"), 2)
    if lat is not None:
        out["reaction_latency_sec"] = lat
    rej = _safe_float(cfg.get("leg2_reject_rate"), 4)
    if rej is not None:
        out["leg2_reject_rate"] = rej
    cap_reg = cfg.get("cap_regime")
    if isinstance(cap_reg, str) and re.fullmatch(r"[a-z0-9_]+", cap_reg):
        out["cap_regime"] = cap_reg
    return out


def _unavailable_payload(
    *,
    source_kind: str = "unavailable",
    low_sample_threshold: int = DEFAULT_LOW_SAMPLE_THRESHOLD,
    reason: str | None = None,
    disclaimer: str | None = None,
    extra_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    thr = _clamp_threshold(low_sample_threshold)
    meta: dict[str, Any] = {
        "generated_at": None,
        "horizon_days": None,
        "seeds": [],
        "seed_count": 0,
        "baseline_policy": {},
        "sample_size": 0,
        "low_sample_warning": True,
        "low_sample_threshold": thr,
        "breakeven_latency_sec": {"r16": None, "unconstrained": None},
    }
    if reason:
        meta["reason"] = reason
    if isinstance(extra_meta, dict):
        for k, v in extra_meta.items():
            if k not in meta or meta[k] is None:
                meta[k] = v
    return {
        "available": False,
        "source_kind": source_kind,
        "calibrated_simulation_disclaimer": _ensure_disclaimer(disclaimer),
        "is_simulated": True,
        "anonymized": True,
        "metadata": meta,
        "latency_sweep": [],
        "storno_ordering": [],
        "cap_spacing_sensitivity": [],
        "pair_realizable_pl": [],
    }


def _normalize_latency_rows(
    raw_rows: Any,
    *,
    low_sample_threshold: int,
    overall_low_sample: bool,
) -> list[dict[str, Any]]:
    if not isinstance(raw_rows, list):
        return []
    out: list[dict[str, Any]] = []
    for row in raw_rows:
        if not isinstance(row, dict):
            continue
        cfg = row.get("config") if isinstance(row.get("config"), dict) else {}
        lat = _safe_float(cfg.get("reaction_latency_sec", row.get("latency_sec")), 3)
        if lat is None or lat < 0:
            continue
        elig_raw = _safe_float(row.get("eligible_per_run"))
        n_val = _safe_int(elig_raw if elig_raw is not None else row.get("n", 0), 0)
        l1 = _safe_float(row.get("leg1_accepted_per_run")) or 0.0
        turnover = _safe_float(row.get("turnover_eur_per_run")) or 0.0
        has_elig = n_val > 0
        has_turn = turnover > 0.0
        has_l1 = l1 > 0.0
        out.append(
            {
                "latency_sec": lat,
                "cutoff_zone": _latency_cutoff_zone(lat),
                "n": n_val,
                "filled_per_run": _safe_float(row.get("filled_per_run"), 2) or 0.0,
                "fill_rate_pct": _safe_float(row.get("fill_rate_pct"), 2) if has_elig else None,
                "nominal_roi_pct": _safe_float(row.get("nominal_roi_pct"), 3) if has_elig else None,
                "expected_net_roi_pct": _safe_float(row.get("expected_net_roi_pct"), 3) if has_turn else None,
                "realized_roi_pct": _safe_float(row.get("realized_roi_pct"), 3) if has_turn else None,
                "roi_capture": _safe_float(row.get("roi_capture_ratio", row.get("roi_capture")), 4)
                if has_turn
                else None,
                "expected_pl_eur": _safe_float(row.get("expected_net_pnl_eur", row.get("expected_pl_eur")), 2)
                if has_turn
                else None,
                "realized_pl_eur": _safe_float(row.get("net_pnl_eur", row.get("realized_pl_eur")), 2)
                if has_turn
                else None,
                "unhedged_pct": _safe_float(row.get("unhedged_exposure_rate_pct", row.get("unhedged_pct")), 2)
                if has_l1
                else None,
                "max_drawdown_eur": _safe_float(row.get("worst_drawdown_max_eur", row.get("max_drawdown_eur")), 2)
                if has_turn
                else None,
                "low_sample_warning": bool(overall_low_sample or n_val < low_sample_threshold),
            }
        )
    out.sort(key=lambda item: item["latency_sec"])
    return out


def _normalize_storno_rows(
    raw_rows: Any,
    *,
    low_sample_threshold: int,
    overall_low_sample: bool,
) -> list[dict[str, Any]]:
    if not isinstance(raw_rows, list):
        return []
    out: list[dict[str, Any]] = []
    for row in raw_rows:
        if not isinstance(row, dict):
            continue
        cfg = row.get("config") if isinstance(row.get("config"), dict) else {}
        raw_mode = str(cfg.get("leg_ordering") or row.get("mode") or "").strip()
        if raw_mode in _STORNO_MODE_MAP:
            mode, label = _STORNO_MODE_MAP[raw_mode]
        else:
            raw_lbl = str(row.get("label") or raw_mode or "unknown")
            if "worst" in raw_lbl:
                mode, label = _STORNO_MODE_MAP["naive_worst_first"]
            elif "naive" in raw_lbl or "outcome" in raw_lbl:
                mode, label = _STORNO_MODE_MAP["naive_outcome"]
            else:
                mode, label = _STORNO_MODE_MAP["storno"]
        elig_raw = _safe_float(row.get("eligible_per_run"))
        n_val = _safe_int(elig_raw if elig_raw is not None else row.get("n", 0), 0)
        l1 = _safe_float(row.get("leg1_accepted_per_run")) or 0.0
        turnover = _safe_float(row.get("turnover_eur_per_run")) or 0.0
        trig_pct = _safe_float(row.get("storno_trigger_rate_pct", row.get("storno_trigger_pct")), 2)
        has_turn = turnover > 0.0
        has_l1 = l1 > 0.0
        has_trig = has_l1 and trig_pct is not None and trig_pct > 0.0
        out.append(
            {
                "mode": mode,
                "label": label,
                "n": n_val,
                "filled_per_run": _safe_float(row.get("filled_per_run"), 2) or 0.0,
                "expected_net_roi_pct": _safe_float(row.get("expected_net_roi_pct"), 3) if has_turn else None,
                "expected_pl_eur": _safe_float(row.get("expected_net_pnl_eur", row.get("expected_pl_eur")), 2)
                if has_turn
                else None,
                "storno_trigger_pct": trig_pct if has_l1 else None,
                "storno_ok_pct": _safe_float(row.get("storno_success_rate_pct", row.get("storno_ok_pct")), 2)
                if has_trig
                else None,
                "phone_storno_pct": _safe_float(row.get("phone_only_storno_rate_pct", row.get("phone_storno_pct")), 2)
                if has_trig
                else None,
                "unhedged_pct": _safe_float(row.get("unhedged_exposure_rate_pct", row.get("unhedged_pct")), 2)
                if has_l1
                else None,
                "max_drawdown_eur": _safe_float(row.get("worst_drawdown_max_eur", row.get("max_drawdown_eur")), 2)
                if has_turn
                else None,
                "low_sample_warning": bool(overall_low_sample or n_val < low_sample_threshold),
            }
        )
    return out


def _normalize_cap_spacing_rows(
    raw_rows: Any,
    *,
    low_sample_threshold: int,
    overall_low_sample: bool,
) -> list[dict[str, Any]]:
    if not isinstance(raw_rows, list):
        return []
    out: list[dict[str, Any]] = []
    for row in raw_rows:
        if not isinstance(row, dict):
            continue
        cfg = row.get("config") if isinstance(row.get("config"), dict) else {}
        raw_label = str(row.get("label") or row.get("profile") or "").strip()
        daily_limit = _safe_int(cfg.get("daily_limit", row.get("daily_limit", 4)), 4)
        spacing_min = _safe_int(cfg.get("spacing_min", row.get("spacing_min", 0)), 0)
        daily_cap_eur = _safe_float(cfg.get("daily_cap_eur", row.get("daily_cap_eur", 0.0)), 2) or 0.0
        if raw_label in _POLICY_PROFILE_MAP:
            profile, label = _POLICY_PROFILE_MAP[raw_label]
        else:
            safe_key = re.sub(r"[^a-z0-9_]+", "_", raw_label.lower()).strip("_")
            profile = safe_key or f"d{daily_limit}_sp{spacing_min}"
            cap_txt = f", cap {daily_cap_eur:.0f} EUR" if daily_cap_eur > 0 else ""
            label = f"Policy ({daily_limit}/day, {spacing_min}m{cap_txt})"
        elig_raw = _safe_float(row.get("eligible_per_run"))
        n_val = _safe_int(elig_raw if elig_raw is not None else row.get("n", 0), 0)
        l1 = _safe_float(row.get("leg1_accepted_per_run")) or 0.0
        turnover = _safe_float(row.get("turnover_eur_per_run", row.get("turnover_eur")), 2) or 0.0
        has_turn = turnover > 0.0
        has_l1 = l1 > 0.0
        out.append(
            {
                "profile": profile,
                "label": label,
                "daily_limit": daily_limit,
                "spacing_min": spacing_min,
                "daily_cap_eur": daily_cap_eur,
                "n": n_val,
                "filled_per_run": _safe_float(row.get("filled_per_run"), 2) or 0.0,
                "turnover_eur": turnover,
                "expected_net_roi_pct": _safe_float(row.get("expected_net_roi_pct"), 3) if has_turn else None,
                "expected_pl_eur": _safe_float(row.get("expected_net_pnl_eur", row.get("expected_pl_eur")), 2)
                if has_turn
                else None,
                "max_drawdown_eur": _safe_float(row.get("worst_drawdown_max_eur", row.get("max_drawdown_eur")), 2)
                if has_turn
                else None,
                "unhedged_pct": _safe_float(row.get("unhedged_exposure_rate_pct", row.get("unhedged_pct")), 2)
                if has_l1
                else None,
                "low_sample_warning": bool(overall_low_sample or n_val < low_sample_threshold),
            }
        )
    return out


def _normalize_pair_rows(
    raw_rows: Any,
    *,
    low_sample_threshold: int,
    overall_low_sample: bool,
) -> list[dict[str, Any]]:
    if not isinstance(raw_rows, list):
        return []
    out: list[dict[str, Any]] = []
    for row in raw_rows:
        if not isinstance(row, dict):
            continue
        books = _parse_pair_books(str(row.get("pair") or ""), row.get("bookmakers"))
        if not books:
            continue
        pair_display = " × ".join(books)
        double_no_online, risk_flag = _pair_storno_flags(books)
        det = _safe_float(row.get("detected_per_run"), 2) or 0.0
        elig = _safe_float(row.get("eligible_per_run"), 2) or 0.0
        l1 = _safe_float(row.get("leg1_accepted_per_run"), 2) or 0.0
        turnover = _safe_float(row.get("turnover_eur_per_run"), 2) or 0.0
        n_val = _safe_int(det if det > 0 else row.get("n", 0), 0)
        has_elig = elig > 0.0
        has_turn = turnover > 0.0
        has_l1 = l1 > 0.0
        low_n = bool(
            overall_low_sample
            or n_val < low_sample_threshold
            or _safe_int(l1, 0) < min(5, low_sample_threshold)
        )
        out.append(
            {
                "pair": pair_display,
                "bookmakers": books,
                "double_no_online_storno": double_no_online,
                "risk_flag": risk_flag,
                "n": n_val,
                "detected_per_run": det,
                "filled_per_run": _safe_float(row.get("filled_per_run"), 2) or 0.0,
                "nominal_roi_pct": _safe_float(row.get("nominal_roi_pct"), 3) if has_elig else None,
                "expected_net_roi_pct": _safe_float(row.get("expected_net_roi_pct"), 3) if has_turn else None,
                "expected_pl_eur": _safe_float(
                    row.get("expected_net_pnl_eur_per_run", row.get("expected_pl_eur")), 2
                )
                if has_turn
                else None,
                "realized_pl_eur": _safe_float(row.get("net_pnl_eur_per_run", row.get("realized_pl_eur")), 2)
                if has_turn
                else None,
                "roi_capture": _safe_float(row.get("roi_capture_ratio", row.get("roi_capture")), 4)
                if has_turn
                else None,
                "unhedged_pct": _safe_float(row.get("unhedged_exposure_rate_pct", row.get("unhedged_pct")), 2)
                if has_l1
                else None,
                "low_sample_warning": low_n,
            }
        )
    return out


def normalize_shadow_report(
    raw: dict[str, Any],
    *,
    low_sample_threshold: int = DEFAULT_LOW_SAMPLE_THRESHOLD,
    source_kind: str = "report_file",
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Validate and normalize a raw shadow-simulator report dict for the Inspector UI."""
    thr = _clamp_threshold(low_sample_threshold)
    if not isinstance(raw, dict):
        return _unavailable_payload(
            source_kind="unavailable",
            low_sample_threshold=thr,
            reason="invalid_report_payload",
        )

    sweeps = raw.get("sweeps")
    baseline = raw.get("baseline")
    meta_raw = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
    sample_raw = raw.get("sample_summary") if isinstance(raw.get("sample_summary"), dict) else {}
    cal_raw = raw.get("calibration_assumptions") if isinstance(raw.get("calibration_assumptions"), dict) else {}
    disclaimer = _ensure_disclaimer(
        raw.get("calibrated_simulation_disclaimer") or raw.get("disclaimer")
    )

    if not isinstance(sweeps, dict) or not isinstance(baseline, dict):
        return _unavailable_payload(
            source_kind="unavailable",
            low_sample_threshold=thr,
            reason="missing_report_sections",
            disclaimer=disclaimer,
        )

    # Determine honest sample size n (never multiplied by ensemble seeds)
    if "n" in sample_raw and _safe_float(sample_raw.get("n")) is not None:
        sample_size = max(0, _safe_int(sample_raw.get("n"), 0))
    elif "n" in meta_raw and _safe_float(meta_raw.get("n")) is not None:
        sample_size = max(0, _safe_int(meta_raw.get("n"), 0))
    else:
        det = _safe_float(baseline.get("detected_per_run"))
        sample_size = max(0, _safe_int(det, 0)) if det is not None else 0

    seeds_raw = meta_raw.get("seeds")
    seeds = (
        [int(s) for s in seeds_raw if isinstance(s, int) and not isinstance(s, bool)]
        if isinstance(seeds_raw, list)
        else []
    )
    seed_count = _safe_int(meta_raw.get("n_seeds"), len(seeds))
    horizon_days = _safe_int(meta_raw.get("days"), 0) if meta_raw.get("days") is not None else None
    mode = str(meta_raw.get("mode") or sample_raw.get("mode") or ("snapshot" if source_kind == "snapshot_replay" else "synthetic"))
    if mode not in ("synthetic", "snapshot"):
        mode = "snapshot" if source_kind == "snapshot_replay" else "synthetic"

    lat_r16 = sweeps.get("latency_r16") if isinstance(sweeps.get("latency_r16"), dict) else {}
    lat_unlim = sweeps.get("latency_unconstrained") if isinstance(sweeps.get("latency_unconstrained"), dict) else {}
    breakeven = {
        "r16": _safe_float(lat_r16.get("breakeven_latency_sec"), 2),
        "unconstrained": _safe_float(lat_unlim.get("breakeven_latency_sec"), 2),
    }

    baseline_policy = _sanitize_baseline_policy(
        meta_raw.get("r16_policy_defaults"),
        baseline.get("config"),
    )
    gen_at: str | None = None
    for cand in (meta_raw.get("generated_at"), meta_raw.get("snapshot_latest_at"), generated_at):
        if isinstance(cand, str) and cand.strip():
            gen_at = cand.strip()
            break

    snap_stats = cal_raw.get("snapshot_real_arb_analytics")
    excluded_counts = (
        dict(snap_stats["excluded"])
        if isinstance(snap_stats, dict) and isinstance(snap_stats.get("excluded"), dict)
        else None
    )

    # Empty snapshot / 0 episodes -> graceful unavailable with full metadata & disclaimer
    if sample_size <= 0:
        extra: dict[str, Any] = {
            "generated_at": gen_at,
            "horizon_days": horizon_days,
            "seeds": seeds,
            "seed_count": seed_count,
            "baseline_policy": baseline_policy,
            "mode": mode,
            "low_sample_message": (
                f"LOW SAMPLE WARNING (n=0 < {thr}): no usable prematch episodes available."
            ),
        }
        if excluded_counts is not None:
            extra["excluded"] = excluded_counts
        return _unavailable_payload(
            source_kind=source_kind,
            low_sample_threshold=thr,
            reason="empty_snapshot",
            disclaimer=disclaimer,
            extra_meta=extra,
        )

    elig_base = _safe_float(baseline.get("eligible_per_run")) or 0.0
    overall_low_sample = bool(sample_size < thr or _safe_int(elig_base, 0) < min(10, thr))
    low_msg: str | None = None
    if sample_size < thr:
        low_msg = (
            f"LOW SAMPLE WARNING (n={sample_size} < {thr}): small sample size; "
            "simulated metrics carry high variance."
        )
    elif overall_low_sample:
        low_msg = (
            f"LOW SAMPLE WARNING (n={sample_size}, eligible={_safe_int(elig_base, 0)}): "
            "few episodes passed policy filters under baseline defaults."
        )

    latency_sweep = _normalize_latency_rows(
        lat_r16.get("rows"),
        low_sample_threshold=thr,
        overall_low_sample=overall_low_sample,
    )
    storno_raw = sweeps.get("storno_vs_naive_r16") or sweeps.get("storno_vs_naive_unconstrained")
    storno_ordering = _normalize_storno_rows(
        storno_raw,
        low_sample_threshold=thr,
        overall_low_sample=overall_low_sample,
    )
    cap_spacing = _normalize_cap_spacing_rows(
        sweeps.get("policy_levers"),
        low_sample_threshold=thr,
        overall_low_sample=overall_low_sample,
    )
    pair_raw = sweeps.get("pair_ranking_r16")
    if not isinstance(pair_raw, list) or not pair_raw:
        pair_raw = sweeps.get("pair_ranking_unconstrained")
    pair_realizable_pl = _normalize_pair_rows(
        pair_raw,
        low_sample_threshold=thr,
        overall_low_sample=overall_low_sample,
    )

    metadata: dict[str, Any] = {
        "generated_at": gen_at,
        "horizon_days": horizon_days,
        "seeds": seeds,
        "seed_count": seed_count,
        "baseline_policy": baseline_policy,
        "sample_size": sample_size,
        "low_sample_warning": overall_low_sample,
        "low_sample_threshold": thr,
        "breakeven_latency_sec": breakeven,
        "mode": mode,
    }
    if low_msg is not None:
        metadata["low_sample_message"] = low_msg
    if excluded_counts is not None:
        metadata["excluded"] = excluded_counts
    if isinstance(meta_raw.get("snapshot_fingerprint"), str):
        metadata["snapshot_fingerprint"] = meta_raw["snapshot_fingerprint"]

    return {
        "available": True,
        "source_kind": source_kind,
        "calibrated_simulation_disclaimer": disclaimer,
        "is_simulated": True,
        "anonymized": True,
        "metadata": metadata,
        "latency_sweep": latency_sweep,
        "storno_ordering": storno_ordering,
        "cap_spacing_sensitivity": cap_spacing,
        "pair_realizable_pl": pair_realizable_pl,
    }


def resolve_default_report_path() -> Path | None:
    """Resolve pre-generated shadow-sim report path from env or default repo path (read-only)."""
    env_path = os.environ.get("SUREBET_SHADOW_REPORT_PATH")
    if env_path:
        p = Path(env_path)
        return p if p.is_file() else None
    default_p = _REPO_ROOT / _DEFAULT_REPORT_REL
    return default_p if default_p.is_file() else None


def _read_report_file(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Strictly read-only bounded JSON file reader (rejects NaN/Infinity)."""
    try:
        if not path.is_file():
            return None, None
        st = path.stat()
        if st.st_size <= 0 or st.st_size > MAX_REPORT_BYTES:
            return None, None
        raw_bytes = path.read_bytes()

        def _reject_const(c: str) -> Any:
            raise ValueError(f"invalid_json_constant:{c}")

        obj = json.loads(raw_bytes.decode("utf-8"), parse_constant=_reject_const)
        if not isinstance(obj, dict):
            return None, None
        mtime_iso = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return obj, mtime_iso
    except Exception:
        return None, None


def _run_bounded_snapshot_replay(
    snapshot_db_path: Path,
    *,
    low_sample_threshold: int,
    max_episodes: int,
    seed: int,
    n_seeds: int,
) -> dict[str, Any] | None:
    """Run strictly read-only bounded offline snapshot replay in memory."""
    if not snapshot_db_path.is_file():
        return None
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    try:
        from tools.replay.snapshot_replay import run_snapshot_sweeps

        bounded_max = max(1, min(int(max_episodes), 2000))
        bounded_seeds = max(1, min(int(n_seeds), 3))
        return run_snapshot_sweeps(
            snapshot_db_path,
            seed=int(seed),
            n_seeds=bounded_seeds,
            max_episodes=bounded_max,
            low_sample_threshold=low_sample_threshold,
            fast=True,
        )
    except Exception:
        return None


def load_shadow_report(
    report_path: str | Path | None = None,
    *,
    snapshot_db_path: str | Path | None = None,
    allow_snapshot_replay: bool = False,
    low_sample_threshold: int = DEFAULT_LOW_SAMPLE_THRESHOLD,
    max_episodes: int = DEFAULT_SNAPSHOT_MAX_EPISODES,
    seed: int = 20261215,
    n_seeds: int = 1,
) -> dict[str, Any]:
    """Strictly read-only loader for Inspector's Shadow-Execution Report view.

    1. When `report_path` is provided and readable, loads & normalizes the pre-generated
       JSON report (`source_kind="report_file"`).
    2. Otherwise, when `allow_snapshot_replay=True` and `snapshot_db_path` points to an
       existing local `arb_history.sqlite3` file, runs a bounded strictly read-only
       in-memory anonymized replay (`source_kind="snapshot_replay"`).
    3. Gracefully returns `{available: False, source_kind: "unavailable", ...}` on
       missing/corrupt files or empty snapshots without raising or writing to disk.
    """
    thr = _clamp_threshold(low_sample_threshold)

    if report_path is not None and str(report_path).strip():
        raw, mtime_iso = _read_report_file(Path(report_path))
        if raw is not None:
            normalized = normalize_shadow_report(
                raw,
                low_sample_threshold=thr,
                source_kind="report_file",
                generated_at=mtime_iso,
            )
            if normalized.get("available") is True:
                return normalized
            if not (allow_snapshot_replay and snapshot_db_path):
                return normalized

    if allow_snapshot_replay and snapshot_db_path is not None and str(snapshot_db_path).strip():
        snap_p = Path(snapshot_db_path)
        if snap_p.is_file():
            raw_snap = _run_bounded_snapshot_replay(
                snap_p,
                low_sample_threshold=thr,
                max_episodes=max_episodes,
                seed=seed,
                n_seeds=n_seeds,
            )
            if raw_snap is not None:
                snap_meta = raw_snap.get("meta") if isinstance(raw_snap.get("meta"), dict) else {}
                if snap_meta.get("snapshot_available") is False:
                    return _unavailable_payload(
                        source_kind="unavailable",
                        low_sample_threshold=thr,
                        reason=str(snap_meta.get("snapshot_error") or "snapshot_unavailable"),
                        disclaimer=raw_snap.get("calibrated_simulation_disclaimer"),
                    )
                return normalize_shadow_report(
                    raw_snap,
                    low_sample_threshold=thr,
                    source_kind="snapshot_replay",
                )

    return _unavailable_payload(
        source_kind="unavailable",
        low_sample_threshold=thr,
        reason="report_not_found",
    )


__all__ = [
    "CALIBRATED_SIMULATION_DISCLAIMER",
    "DEFAULT_LOW_SAMPLE_THRESHOLD",
    "DEFAULT_SNAPSHOT_MAX_EPISODES",
    "load_shadow_report",
    "normalize_shadow_report",
    "resolve_default_report_path",
]
