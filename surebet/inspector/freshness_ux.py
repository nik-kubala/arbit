"""R20 Freshness & Reaction-Window Clarity helper (pure Python, strictly additive).

Cleanly separates two distinct PREMATCH clocks without loosening any backend TTL
(300 s candidate TTL, 30 s publishable ceiling, 15 s fresh-enough / ROI >= 10 %,
>= 20 % mandatory post-request reconfirmation):

  A. Passive catalog quote age (`passive_*`, "vek kurzu v ponuke"):
     Measured from `leg["updated"]` against the 300 s candidate TTL. Neutral /
     informational waiting state pre-revalidation — NEVER triggers a critical
     post-revalidation reaction-window alarm.

  B. Post-revalidation confirmation age / execution reaction window
     (`confirmed_*` / `reaction_*`, "vek potvrdeného kurzu / reakčné okno"):
     Measured strictly from post-revalidation `confirmed_at` once revalidation
     has genuinely confirmed current quotes:
       - <= soft (default 10 s): optimal ("ok")
       - soft < age <= hard (default 10–15 s): elevated ("warn")
       - > hard (default > 15 s) or expired TTL: expired ("critical")
"""
from __future__ import annotations

import copy
import math
from typing import Any

from .. import execution_policy
from ..ingestion import freshness as ingestion_freshness
from .revalidator import _leg_key, _num

SCHEMA_VERSION = 1

DEFAULT_REACTION_SOFT_SEC = float(execution_policy.OPTIONAL_DEFAULTS["latency_warn_soft_sec"])
DEFAULT_REACTION_HARD_SEC = float(execution_policy.OPTIONAL_DEFAULTS["latency_warn_hard_sec"])

_CONFIRMED_LEG_STATUSES = frozenset({"fresh_enough", "refreshed"})
_FAILED_LEG_STATUSES = frozenset({
    "timeout",
    "error",
    "unavailable",
    "rate_limited",
    "market_suspended",
    "selection_removed",
    "fixture_removed",
    "source_silent",
    "refresh_market_mismatch",
    "refresh_selection_mismatch",
    "missing_native_ids",
    "invalid_legs",
})


def _finite_nonneg(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    if not math.isfinite(val) or val < 0.0:
        return None
    return val


def _cutoff_sec(value: Any, default: float) -> float:
    parsed = _finite_nonneg(value)
    return parsed if parsed is not None else float(default)


def _age_from_ts(ts: Any, now: float | None, *, clock_ahead: float) -> tuple[float | None, float | None]:
    """Return (valid_ts, exact_age_sec) bounded by clock-ahead tolerance (never pre-rounded)."""
    t = _num(ts)
    if t is None or t <= 0.0:
        return None, None
    if now is None or not math.isfinite(now):
        return t, None
    raw = float(now) - t
    if raw < -clock_ahead:
        return t, None
    return t, max(0.0, raw)


def _age_1dp(age: float | None) -> float | None:
    return round(age, 1) if age is not None else None


def _round_half_up(val: float) -> int:
    """Round non-negative float half-up (10.5 -> 11), matching JS Math.round."""
    return int(math.floor(float(val) + 0.5))


def format_age_sk(sec: float | int | None) -> str | None:
    """Format a non-negative duration in seconds into clean Slovak text.

    Examples: 0 -> "0 s", 4.2 -> "4 s", 10.5 -> "11 s", 59.5 -> "1 m", 90 -> "1 m 30 s",
    150.34 -> "2 m 30 s", 3900 -> "1 h 5 m", 86400 -> "1 d". Never emits raw floats.
    """
    val = _finite_nonneg(sec)
    if val is None:
        return None
    total = _round_half_up(val)
    if total < 60:
        return f"{total} s"
    if total < 3600:
        minutes, rem = divmod(total, 60)
        return f"{minutes} m" if rem == 0 else f"{minutes} m {rem} s"
    if total < 86400:
        hours, rem = divmod(total, 3600)
        minutes = rem // 60
        return f"{hours} h" if minutes == 0 else f"{hours} h {minutes} m"
    days, rem = divmod(total, 86400)
    hours = rem // 3600
    return f"{days} d" if hours == 0 else f"{days} d {hours} h"


def format_threshold_sk(sec: float | int | None) -> str:
    """Format a threshold in seconds cleanly (e.g. 10.0 -> '10 s', 300.0 -> '5 m')."""
    val = _finite_nonneg(sec)
    if val is None:
        return "15 s"
    if val >= 60.0 and abs(val - round(val)) < 1e-9 and int(round(val)) % 60 == 0:
        return f"{int(round(val)) // 60} m"
    if abs(val - round(val)) < 1e-9:
        return f"{int(round(val))} s"
    return f"{val:g}".replace(".", ",") + " s"


def _evaluate_zone(
    age_sec: float | None,
    *,
    soft_sec: float,
    hard_sec: float,
    expired_override: bool = False,
) -> tuple[str, str]:
    """Return (reaction_zone, severity) for a post-revalidation confirmed age."""
    if expired_override or age_sec is None:
        return "expired", "critical"
    if hard_sec > 0.0 and age_sec > hard_sec:
        return "expired", "critical"
    if soft_sec > 0.0 and age_sec > soft_sec:
        return "elevated", "warn"
    return "optimal", "ok"


def _effective_hard_ref(hard_sec: float, publish_max_age_sec: float | None) -> float:
    """Return the binding hard cutoff: min(hard_sec, publish_max_age_sec) when both > 0."""
    pub = float(publish_max_age_sec) if (publish_max_age_sec is not None and publish_max_age_sec > 0.0) else 0.0
    if hard_sec > 0.0 and pub > 0.0:
        return min(hard_sec, pub)
    if hard_sec > 0.0:
        return hard_sec
    if pub > 0.0:
        return pub
    return 15.0


def _expired_copy(
    confirmed_age_sec: float | None,
    confirmed_age_label: str | None,
    *,
    hard_ref: float,
    hard_lbl: str,
) -> tuple[str, str, str]:
    """Build truthful expired copy — only cites `age > hard_lbl` when rounded age > hard_ref."""
    exceeded_hard = (
        confirmed_age_sec is not None
        and hard_ref > 0.0
        and confirmed_age_sec > hard_ref
    )
    rounded_exceeds = (
        exceeded_hard
        and confirmed_age_sec is not None
        and _round_half_up(confirmed_age_sec) > hard_ref
    )
    if confirmed_age_label is not None and rounded_exceeds:
        paren: str | None = f"{confirmed_age_label} > {hard_lbl}"
    elif exceeded_hard and hard_ref > 0.0:
        # Avoid tautological "15 s > 15 s" at boundary like 15.01 s
        paren = f"> {hard_lbl}"
    elif confirmed_age_label is not None:
        paren = confirmed_age_label
    elif hard_ref > 0.0:
        paren = f"> {hard_lbl}"
    else:
        paren = None

    status = (
        f"Potvrdenie vypršalo (> {hard_lbl}) — nutná nová kontrola"
        if (hard_ref > 0.0 and (exceeded_hard or confirmed_age_label is None))
        else "Potvrdenie vypršalo — nutná nová kontrola"
    )
    badge = (
        f"Potvrdenie vypršalo ({paren}) — nutná nová kontrola"
        if paren
        else "Potvrdenie vypršalo — nutná nová kontrola"
    )
    banner = (
        f"Potvrdenie vypršalo ({paren}) — nutná nová kontrola kurzu pred podaním."
        if paren
        else "Potvrdenie vypršalo — nutná nová kontrola kurzu pred podaním."
    )
    return status, badge, banner


def _copy_for_opportunity(
    *,
    phase: str,
    reaction_zone: str,
    passive_age_label: str | None,
    passive_within_ttl: bool | None,
    candidate_ttl_sec: float,
    confirmed_age_sec: float | None,
    confirmed_age_label: str | None,
    publish_max_age_sec: float | None,
    soft_sec: float,
    hard_sec: float,
    rv_reason: str | None,
    is_active: bool,
) -> tuple[str, str, str, str | None, str | None]:
    """Return (severity, status_sk, badge_sk, banner_sk, reason)."""
    soft_lbl = format_threshold_sk(soft_sec)
    hard_ref = _effective_hard_ref(hard_sec, publish_max_age_sec)
    hard_lbl = format_threshold_sk(hard_ref)
    ttl_lbl = format_threshold_sk(candidate_ttl_sec)
    rounded_exceeds_soft = (
        confirmed_age_sec is not None
        and soft_sec > 0.0
        and _round_half_up(confirmed_age_sec) > soft_sec
    )

    if phase == "live":
        status = f"LIVE kurz · {passive_age_label}" if passive_age_label else "LIVE kurz"
        sev = "info" if is_active else "neutral"
        return sev, status, status, None, None

    if phase == "invalidated":
        return (
            "critical",
            "Overenie kurzu zlyhalo",
            "Overenie kurzu zlyhalo — nutná nová kontrola",
            None,
            rv_reason or "revalidation_invalidated",
        )

    if phase == "revalidation_pending":
        badge = f"Overuje sa… · ponuka {passive_age_label}" if passive_age_label else "Overuje sa kurz…"
        return "info", "Overuje sa kurz…", badge, None, None

    if phase == "passive_catalog":
        if passive_within_ttl is False:
            stale_badge = (
                f"Starší kurz v ponuke · {passive_age_label}"
                if passive_age_label
                else "Starší kurz v ponuke"
            )
            return (
                "warn",
                "Starší kurz v ponuke",
                stale_badge,
                f"Starší kurz v ponuke (> {ttl_lbl}) — pred stávkou overte kurzy.",
                "passive_over_ttl",
            )
        badge = (
            f"Čaká na potvrdenie · vek v ponuke {passive_age_label}"
            if passive_age_label
            else "Čaká na potvrdenie"
        )
        return "neutral", "Čaká na potvrdenie", badge, None, None

    if phase == "confirmed_window":
        if reaction_zone == "optimal":
            txt = (
                f"Potvrdené pred {confirmed_age_label} · reakčné okno OK"
                if confirmed_age_label
                else "Potvrdené · reakčné okno OK"
            )
            return "ok", txt, txt, None, None
        if reaction_zone == "elevated":
            if confirmed_age_label and (rounded_exceeds_soft or soft_sec <= 0.0):
                txt = f"Potvrdené pred {confirmed_age_label} · spomaľuje sa"
                banner = f"{txt} (> {soft_lbl}) — sledujte zmenu kurzu alebo znova overte."
            else:
                txt = f"Potvrdené · spomaľuje sa (> {soft_lbl})"
                banner = f"{txt} — sledujte zmenu kurzu alebo znova overte."
            return "warn", txt, txt, banner, "reaction_window_elevated"
        status, badge, banner = _expired_copy(
            confirmed_age_sec, confirmed_age_label, hard_ref=hard_ref, hard_lbl=hard_lbl
        )
        return "critical", status, badge, banner, "reaction_window_exceeded"

    if phase == "estimated_window":
        if reaction_zone == "optimal":
            txt = (
                f"Overené pred {confirmed_age_label} · bez garancie"
                if confirmed_age_label
                else "Overené · bez garancie"
            )
            return "ok", txt, txt, None, None
        if reaction_zone == "elevated":
            if confirmed_age_label and (rounded_exceeds_soft or soft_sec <= 0.0):
                txt = f"Overené pred {confirmed_age_label} · spomaľuje sa (bez garancie)"
                banner = (
                    f"Overené pred {confirmed_age_label} · spomaľuje sa (> {soft_lbl}, bez garancie) — "
                    "sledujte zmenu kurzu alebo znova overte."
                )
            else:
                txt = f"Overené · spomaľuje sa (> {soft_lbl}, bez garancie)"
                banner = f"{txt} — sledujte zmenu kurzu alebo znova overte."
            return "warn", txt, txt, banner, "reaction_window_elevated"
        status, badge, banner = _expired_copy(
            confirmed_age_sec, confirmed_age_label, hard_ref=hard_ref, hard_lbl=hard_lbl
        )
        return "critical", status, badge, banner, "reaction_window_exceeded"

    # phase == "expired"
    status, badge, banner = _expired_copy(
        confirmed_age_sec, confirmed_age_label, hard_ref=hard_ref, hard_lbl=hard_lbl
    )
    reason = "opportunity_inactive" if not is_active else "confirmation_expired"
    return "critical", status, badge, banner, reason


def _leg_badge_sk(
    bookmaker: str,
    phase: str,
    reaction_zone: str,
    *,
    passive_age_label: str | None,
    confirmed_age_label: str | None,
) -> str:
    bk = bookmaker or "?"
    if phase == "live":
        return f"{bk} · LIVE {passive_age_label}" if passive_age_label else f"{bk} · LIVE"
    if phase == "confirmed":
        if reaction_zone == "expired":
            return f"{bk} · vypršalo ({confirmed_age_label})" if confirmed_age_label else f"{bk} · vypršalo"
        if reaction_zone == "elevated":
            return (
                f"{bk} · potvrdené {confirmed_age_label} (spomaľuje sa)"
                if confirmed_age_label
                else f"{bk} · spomaľuje sa"
            )
        return f"{bk} · potvrdené {confirmed_age_label}" if confirmed_age_label else f"{bk} · potvrdené"
    if phase == "estimated":
        if reaction_zone == "expired":
            return f"{bk} · vypršalo ({confirmed_age_label})" if confirmed_age_label else f"{bk} · vypršalo"
        if reaction_zone == "elevated":
            return (
                f"{bk} · overené {confirmed_age_label} (spomaľuje sa)"
                if confirmed_age_label
                else f"{bk} · spomaľuje sa"
            )
        return f"{bk} · overené {confirmed_age_label}" if confirmed_age_label else f"{bk} · overené"
    if phase == "revalidation_pending":
        return f"{bk} · overuje sa…"
    if phase == "stale":
        return f"{bk} · vypršalo ({confirmed_age_label})" if confirmed_age_label else f"{bk} · vypršalo"
    if phase == "invalidated":
        return f"{bk} · neoverené"
    if phase == "missing":
        return f"{bk} · bez času"
    # passive_catalog
    return f"{bk} · ponuka {passive_age_label}" if passive_age_label else f"{bk} · čaká"


def _same_episode(raw_row: dict, reval: dict | None, *, clock_ahead: float) -> bool:
    """True if `reval` belongs to the current active episode of `raw_row`."""
    if not isinstance(reval, dict):
        return False
    ep_raw = _num(raw_row.get("active_since"))
    if ep_raw is None:
        ep_raw = _num(raw_row.get("first_seen"))
    ep_tag = _num(reval.get("episode_since"))
    if ep_tag is not None and ep_raw is not None and ep_tag != ep_raw:
        return False
    completed = _num(reval.get("completed_at"))
    if ep_raw is not None and completed is not None and completed < ep_raw - clock_ahead:
        return False
    return True


def build_opportunity_freshness(
    *,
    raw_row: dict,
    view_legs: list[dict],
    reval: dict | None,
    now: float | None,
    proved: bool,
    est_live: bool,
    actionable: bool,
    actionable_until: float | None,
    manual_review_until: float | None,
    policy: Any = None,
    profit_pct: float | None = None,
    reaction_soft_sec: float = DEFAULT_REACTION_SOFT_SEC,
    reaction_hard_sec: float = DEFAULT_REACTION_HARD_SEC,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Compute strictly additive opportunity-level and per-leg freshness payloads."""
    default_pol = ingestion_freshness.DEFAULT_PREMATCH_POLICY
    pol = policy if policy is not None else default_pol
    clock_ahead = float(getattr(pol, "clock_ahead_sec", default_pol.clock_ahead_sec))
    soft_sec = _cutoff_sec(reaction_soft_sec, DEFAULT_REACTION_SOFT_SEC)
    hard_sec = _cutoff_sec(reaction_hard_sec, DEFAULT_REACTION_HARD_SEC)

    is_live = bool(raw_row.get("live"))
    is_active = raw_row.get("state") == "active"
    rv = reval if isinstance(reval, dict) else {}
    rv_status = str(rv.get("status") or "detected")
    rv_reason = rv.get("reason") if isinstance(rv.get("reason"), str) else None

    if is_live:
        live_ma = _num(raw_row.get("max_age"))
        candidate_ttl_sec = float(live_ma) if live_ma is not None else 30.0
        fresh_enough_sec = float(live_ma) if live_ma is not None else 15.0
        publish_max_age_sec: float | None = float(live_ma) if live_ma is not None else None
    else:
        candidate_ttl_sec = float(getattr(pol, "candidate_ttl_sec", default_pol.candidate_ttl_sec))
        fresh_enough_sec = float(
            getattr(pol, "publish_fresh_without_reval_sec", default_pol.publish_fresh_without_reval_sec)
        )
        try:
            publish_max_age_sec = float(pol.publish_age_limit(profit_pct))
        except Exception:
            publish_max_age_sec = float(default_pol.publish_age_limit(profit_pct))

    # Match revalidation legs ONLY when reval belongs to the same active episode
    # (NEVER trust stale `prev.legs` while `detected`/`refreshing` or from a prior episode).
    same_ep = _same_episode(raw_row, rv, clock_ahead=clock_ahead)
    eff_rv_status = rv_status if same_ep else "detected"
    eff_rv_reason = rv_reason if same_ep else None

    # Determine opportunity-level phase (strictly honoring backend verification verdicts)
    if is_live:
        opp_phase = "live"
    elif not is_active:
        opp_phase = "expired"
    elif eff_rv_status == "invalidated":
        opp_phase = "invalidated"
    elif proved and actionable_until is not None and (now is None or actionable_until > now):
        opp_phase = "confirmed_window"
    elif est_live and (manual_review_until is None or now is None or manual_review_until > now):
        opp_phase = "estimated_window"
    elif eff_rv_status == "confirmed":
        # Previously confirmed, now failed current proof / exceeded 30 s (or 15 s) publish window
        opp_phase = "expired"
    elif eff_rv_status == "estimated":
        opp_phase = "expired"
    elif eff_rv_status == "refreshing":
        opp_phase = "revalidation_pending"
    else:
        opp_phase = "passive_catalog"

    reval_legs_usable = (
        not is_live
        and same_ep
        and eff_rv_status not in ("detected", "refreshing")
    )
    rv_by_key: dict[tuple, dict] = {}
    if reval_legs_usable:
        for rl in rv.get("legs") or ():
            if isinstance(rl, dict):
                rv_by_key[_leg_key(rl, "fixture_id")] = rl

    per_leg_out: list[dict[str, Any]] = []
    passive_ts_list: list[tuple[float, str]] = []
    passive_ages: list[tuple[float, str]] = []
    confirmed_ts_list: list[tuple[float, str]] = []
    confirmed_ages: list[tuple[float, str]] = []

    raw_legs = raw_row.get("legs") or ()
    for idx, leg in enumerate(view_legs):
        bk = str(leg.get("bookmaker") or "")
        # Passive catalog timestamp is ALWAYS original scan-time `raw_row.legs[idx].updated`
        raw_leg = raw_legs[idx] if idx < len(raw_legs) and isinstance(raw_legs[idx], dict) else leg
        passive_ts, passive_age = _age_from_ts(raw_leg.get("updated"), now, clock_ahead=clock_ahead)
        passive_age_lbl = format_age_sk(passive_age)
        passive_within = (
            bool(passive_age <= candidate_ttl_sec)
            if passive_age is not None
            else None
        )
        if passive_ts is not None:
            passive_ts_list.append((passive_ts, bk))
        if passive_age is not None:
            passive_ages.append((passive_age, bk))

        rl = rv_by_key.get(_leg_key(leg, "fixture")) if rv_by_key else None
        rl_status = str(rl.get("status")) if (isinstance(rl, dict) and rl.get("status")) else None

        leg_confirmed_at: float | None = None
        leg_confirmed_age: float | None = None
        leg_confirmed_lbl: str | None = None

        if is_live:
            leg_phase = "live"
            leg_zone = "live"
            leg_sev = "info" if is_active else "neutral"
        elif opp_phase == "revalidation_pending":
            # Strictly ignore stale prev.legs during active refresh
            leg_phase = "revalidation_pending"
            leg_zone = "waiting"
            leg_sev = "info"
        elif opp_phase == "passive_catalog":
            # Check if an individual leg already carries an explicit current confirmation
            # (e.g. mixed partial state), otherwise stay pure passive_catalog.
            leg_phase = "passive_catalog" if passive_ts is not None else "missing"
            leg_zone = "waiting"
            leg_sev = "warn" if passive_within is False else "neutral"
        elif opp_phase in ("confirmed_window", "estimated_window"):
            cat_raw = rl.get("confirmed_at") if isinstance(rl, dict) else None
            leg_confirmed_at, leg_confirmed_age = _age_from_ts(cat_raw, now, clock_ahead=clock_ahead)
            leg_confirmed_lbl = format_age_sk(leg_confirmed_age)
            if leg_confirmed_at is not None:
                confirmed_ts_list.append((leg_confirmed_at, bk))
                if leg_confirmed_age is not None:
                    confirmed_ages.append((leg_confirmed_age, bk))
                leg_phase = "confirmed" if opp_phase == "confirmed_window" else "estimated"
                over_pub = bool(
                    publish_max_age_sec is not None
                    and leg_confirmed_age is not None
                    and leg_confirmed_age > publish_max_age_sec
                )
                leg_zone, leg_sev = _evaluate_zone(
                    leg_confirmed_age,
                    soft_sec=soft_sec,
                    hard_sec=hard_sec,
                    expired_override=over_pub,
                )
            else:
                leg_phase = "passive_catalog" if passive_ts is not None else "missing"
                leg_zone = "waiting"
                leg_sev = "warn" if passive_within is False else "neutral"
        elif opp_phase == "invalidated":
            # Per-leg honesty: distinguish a leg that refreshed OK vs the leg that failed or stayed passive!
            cat_raw = rl.get("confirmed_at") if isinstance(rl, dict) else None
            cand_cat, cand_age = _age_from_ts(cat_raw, now, clock_ahead=clock_ahead)
            within_pub = (
                cand_cat is not None
                and cand_age is not None
                and (publish_max_age_sec is None or cand_age <= publish_max_age_sec)
            )
            if rl_status in _CONFIRMED_LEG_STATUSES and within_pub:
                leg_confirmed_at = cand_cat
                leg_confirmed_age = cand_age
                leg_confirmed_lbl = format_age_sk(cand_age)
                leg_phase = "confirmed"
                leg_zone, leg_sev = _evaluate_zone(cand_age, soft_sec=soft_sec, hard_sec=hard_sec)
            elif rl_status == "stale_after_refresh":
                leg_confirmed_at = cand_cat
                leg_confirmed_age = cand_age
                leg_confirmed_lbl = format_age_sk(cand_age)
                leg_phase = "stale"
                leg_zone = "expired"
                leg_sev = "critical"
            elif rl_status in _FAILED_LEG_STATUSES:
                leg_phase = "invalidated"
                leg_zone = "invalidated"
                leg_sev = "critical"
            elif rl is None:
                leg_phase = "passive_catalog" if passive_ts is not None else "missing"
                leg_zone = "waiting"
                leg_sev = "warn" if passive_within is False else "neutral"
            else:
                leg_phase = "invalidated"
                leg_zone = "invalidated"
                leg_sev = "critical"
        else:
            # opp_phase == "expired"
            cat_raw = rl.get("confirmed_at") if isinstance(rl, dict) else None
            cand_cat, cand_age = _age_from_ts(cat_raw, now, clock_ahead=clock_ahead)
            if cand_cat is not None:
                leg_confirmed_at = cand_cat
                leg_confirmed_age = cand_age
                leg_confirmed_lbl = format_age_sk(cand_age)
                confirmed_ts_list.append((cand_cat, bk))
                if cand_age is not None:
                    confirmed_ages.append((cand_age, bk))
                within_pub = (
                    cand_age is not None
                    and is_active
                    and (publish_max_age_sec is None or cand_age <= publish_max_age_sec)
                )
                if within_pub and rl_status in _CONFIRMED_LEG_STATUSES:
                    leg_phase = "confirmed"
                    leg_zone, leg_sev = _evaluate_zone(cand_age, soft_sec=soft_sec, hard_sec=hard_sec)
                else:
                    leg_phase = "stale"
                    leg_zone = "expired"
                    leg_sev = "critical"
            else:
                leg_phase = "stale" if not is_active else ("passive_catalog" if passive_ts is not None else "missing")
                leg_zone = "expired" if not is_active else "waiting"
                leg_sev = "critical" if not is_active else ("warn" if passive_within is False else "neutral")

        per_leg_out.append({
            "bookmaker": bk,
            "phase": leg_phase,
            "passive_updated_at": passive_ts,
            "passive_age_sec": _age_1dp(passive_age),
            "passive_age_label": passive_age_lbl,
            "passive_within_ttl": passive_within,
            "confirmed_at": leg_confirmed_at,
            "confirmed_age_sec": _age_1dp(leg_confirmed_age),
            "confirmed_age_label": leg_confirmed_lbl,
            "reaction_zone": leg_zone,
            "severity": leg_sev,
            "badge_sk": _leg_badge_sk(
                bk,
                leg_phase,
                leg_zone,
                passive_age_label=passive_age_lbl,
                confirmed_age_label=leg_confirmed_lbl,
            ),
            "revalidation_status": rl_status if opp_phase not in ("passive_catalog", "revalidation_pending") else None,
        })

    # Aggregate passive catalog clock across legs
    passive_oldest_ts = min((t for t, _ in passive_ts_list), default=None)
    if passive_ages:
        passive_max_age, passive_bottleneck = max(passive_ages, key=lambda x: x[0])
    else:
        passive_max_age, passive_bottleneck = None, None
    passive_max_lbl = format_age_sk(passive_max_age)
    passive_within_ttl = (
        all(lf["passive_within_ttl"] is not False for lf in per_leg_out)
        if any(lf["passive_within_ttl"] is not None for lf in per_leg_out)
        else None
    )

    # Aggregate post-revalidation confirmation clock strictly for confirmed/estimated/expired phases
    opp_confirmed_at: float | None = None
    opp_confirmed_age: float | None = None
    opp_confirmed_lbl: str | None = None
    confirmed_bottleneck: str | None = None
    leg_missing_or_clock_ahead = False
    leg_expired_any = False

    if opp_phase in ("confirmed_window", "estimated_window"):
        bad_age_leg = next((lf for lf in per_leg_out if lf["confirmed_age_sec"] is None), None)
        leg_missing_or_clock_ahead = (not per_leg_out) or (bad_age_leg is not None)
        leg_expired_any = any(lf["reaction_zone"] == "expired" for lf in per_leg_out)
        if bad_age_leg is not None:
            # Fail-closed: never let another leg's fresh confirmation mask a missing/clock-ahead leg
            opp_confirmed_at = None
            opp_confirmed_age = None
            opp_confirmed_lbl = None
            confirmed_bottleneck = bad_age_leg.get("bookmaker") or None
        elif confirmed_ts_list:
            opp_confirmed_at, confirmed_bottleneck = min(confirmed_ts_list, key=lambda x: x[0])
            _, opp_confirmed_age = _age_from_ts(opp_confirmed_at, now, clock_ahead=clock_ahead)
            if confirmed_ages:
                max_c_age, max_c_bk = max(confirmed_ages, key=lambda x: x[0])
                if opp_confirmed_age is None or max_c_age >= opp_confirmed_age:
                    opp_confirmed_age = max_c_age
                    confirmed_bottleneck = max_c_bk
            opp_confirmed_lbl = format_age_sk(opp_confirmed_age)
        elif isinstance(rv, dict):
            opp_confirmed_at, opp_confirmed_age = _age_from_ts(rv.get("completed_at"), now, clock_ahead=clock_ahead)
            opp_confirmed_lbl = format_age_sk(opp_confirmed_age)
    elif opp_phase == "expired" and confirmed_ts_list:
        opp_confirmed_at, confirmed_bottleneck = min(confirmed_ts_list, key=lambda x: x[0])
        _, opp_confirmed_age = _age_from_ts(opp_confirmed_at, now, clock_ahead=clock_ahead)
        if confirmed_ages:
            max_c_age, max_c_bk = max(confirmed_ages, key=lambda x: x[0])
            if opp_confirmed_age is None or max_c_age >= opp_confirmed_age:
                opp_confirmed_age = max_c_age
                confirmed_bottleneck = max_c_bk
        opp_confirmed_lbl = format_age_sk(opp_confirmed_age)

    quotes_revalidated = opp_phase in ("confirmed_window", "estimated_window")
    guarantee_verified = opp_phase == "confirmed_window"
    reaction_applicable = opp_phase in ("confirmed_window", "estimated_window", "expired")

    if opp_phase == "live":
        opp_zone = "live"
    elif opp_phase in ("passive_catalog", "revalidation_pending"):
        opp_zone = "waiting"
    elif opp_phase == "invalidated":
        opp_zone = "invalidated"
    elif opp_phase == "expired":
        opp_zone = "expired"
    else:
        over_pub = bool(
            publish_max_age_sec is not None
            and opp_confirmed_age is not None
            and opp_confirmed_age > publish_max_age_sec
        )
        opp_zone, _ = _evaluate_zone(
            opp_confirmed_age,
            soft_sec=soft_sec,
            hard_sec=hard_sec,
            expired_override=(over_pub or leg_missing_or_clock_ahead or leg_expired_any),
        )

    opp_sev, status_sk, badge_sk, banner_sk, reason = _copy_for_opportunity(
        phase=opp_phase,
        reaction_zone=opp_zone,
        passive_age_label=passive_max_lbl,
        passive_within_ttl=passive_within_ttl,
        candidate_ttl_sec=candidate_ttl_sec,
        confirmed_age_sec=opp_confirmed_age,
        confirmed_age_label=opp_confirmed_lbl,
        publish_max_age_sec=publish_max_age_sec,
        soft_sec=soft_sec,
        hard_sec=hard_sec,
        rv_reason=eff_rv_reason,
        is_active=is_active,
    )

    bottleneck_bk = confirmed_bottleneck if reaction_applicable and confirmed_bottleneck else passive_bottleneck

    opp_freshness = {
        "schema_version": SCHEMA_VERSION,
        "as_of": float(now) if (now is not None and math.isfinite(now)) else None,
        "phase": opp_phase,
        "passive_oldest_updated_at": passive_oldest_ts,
        "passive_age_sec": _age_1dp(passive_max_age),
        "passive_age_label": passive_max_lbl,
        "passive_within_ttl": passive_within_ttl,
        "candidate_ttl_sec": candidate_ttl_sec,
        "confirmed_at": opp_confirmed_at,
        "confirmed_age_sec": _age_1dp(opp_confirmed_age),
        "confirmed_age_label": opp_confirmed_lbl,
        "quotes_revalidated": quotes_revalidated,
        "guarantee_verified": guarantee_verified,
        "publish_max_age_sec": publish_max_age_sec,
        "fresh_enough_sec": fresh_enough_sec,
        "reaction_soft_sec": soft_sec,
        "reaction_hard_sec": hard_sec,
        "reaction_window_applicable": reaction_applicable,
        "reaction_zone": opp_zone,
        "severity": opp_sev,
        "bottleneck_bookmaker": bottleneck_bk,
        "status_sk": status_sk,
        "badge_sk": badge_sk,
        "banner_sk": banner_sk,
        "reason": reason,
        "legs": copy.deepcopy(per_leg_out),
    }
    return opp_freshness, per_leg_out


def apply_latency_thresholds(opp_view: dict[str, Any], policy_dict: dict[str, Any] | None) -> dict[str, Any]:
    """Return a shallow-copied opportunity view with operator latency cutoffs applied.

    No-op (returns `opp_view`) when policy thresholds already match the view's
    `freshness` thresholds or when `freshness` is absent. Never mutates `opp_view`.
    """
    if not isinstance(opp_view, dict) or not isinstance(opp_view.get("freshness"), dict):
        return opp_view
    p = policy_dict if isinstance(policy_dict, dict) else {}
    soft_sec = _cutoff_sec(p.get("latency_warn_soft_sec"), DEFAULT_REACTION_SOFT_SEC)
    hard_sec = _cutoff_sec(p.get("latency_warn_hard_sec"), DEFAULT_REACTION_HARD_SEC)

    old_f = opp_view["freshness"]
    if old_f.get("reaction_soft_sec") == soft_sec and old_f.get("reaction_hard_sec") == hard_sec:
        return opp_view

    phase = str(old_f.get("phase") or "passive_catalog")
    publish_max = _num(old_f.get("publish_max_age_sec"))
    cand_ttl = float(_num(old_f.get("candidate_ttl_sec")) or 300.0)
    is_active = opp_view.get("state") == "active"
    as_of = _num(old_f.get("as_of"))
    clock_ahead = float(ingestion_freshness.DEFAULT_PREMATCH_POLICY.clock_ahead_sec)

    def _exact_or_stored_age(entry: dict[str, Any]) -> float | None:
        cat_val = _num(entry.get("confirmed_at"))
        if as_of is not None and cat_val is not None and cat_val > 0.0:
            _, exact = _age_from_ts(cat_val, as_of, clock_ahead=clock_ahead)
            return exact
        return _finite_nonneg(entry.get("confirmed_age_sec"))

    new_legs_f: list[dict[str, Any]] = []
    for lf in old_f.get("legs") or ():
        if not isinstance(lf, dict):
            continue
        lphase = str(lf.get("phase") or "passive_catalog")
        if lphase in ("confirmed", "estimated"):
            cage = _exact_or_stored_age(lf)
            over_pub = bool(publish_max is not None and cage is not None and cage > publish_max)
            lzone, lsev = _evaluate_zone(cage, soft_sec=soft_sec, hard_sec=hard_sec, expired_override=over_pub)
            new_legs_f.append({
                **lf,
                "reaction_zone": lzone,
                "severity": lsev,
                "badge_sk": _leg_badge_sk(
                    str(lf.get("bookmaker") or ""),
                    lphase,
                    lzone,
                    passive_age_label=lf.get("passive_age_label"),
                    confirmed_age_label=lf.get("confirmed_age_label"),
                ),
            })
        else:
            new_legs_f.append(dict(lf))

    opp_cage = _exact_or_stored_age(old_f)
    if phase in ("confirmed_window", "estimated_window"):
        any_leg_bad = (
            (not new_legs_f and opp_cage is None)
            or any(lf.get("confirmed_age_sec") is None or lf.get("reaction_zone") == "expired" for lf in new_legs_f)
        )
        over_pub_opp = bool(publish_max is not None and opp_cage is not None and opp_cage > publish_max)
        opp_zone, _ = _evaluate_zone(
            opp_cage,
            soft_sec=soft_sec,
            hard_sec=hard_sec,
            expired_override=(over_pub_opp or any_leg_bad),
        )
    else:
        opp_zone = str(old_f.get("reaction_zone") or "waiting")

    rv_reason = old_f.get("reason") if phase == "invalidated" else None
    opp_sev, status_sk, badge_sk, banner_sk, reason = _copy_for_opportunity(
        phase=phase,
        reaction_zone=opp_zone,
        passive_age_label=old_f.get("passive_age_label"),
        passive_within_ttl=old_f.get("passive_within_ttl"),
        candidate_ttl_sec=cand_ttl,
        confirmed_age_sec=opp_cage,
        confirmed_age_label=old_f.get("confirmed_age_label"),
        publish_max_age_sec=publish_max,
        soft_sec=soft_sec,
        hard_sec=hard_sec,
        rv_reason=rv_reason,
        is_active=is_active,
    )

    new_f = {
        **old_f,
        "reaction_soft_sec": soft_sec,
        "reaction_hard_sec": hard_sec,
        "reaction_zone": opp_zone,
        "severity": opp_sev,
        "status_sk": status_sk,
        "badge_sk": badge_sk,
        "banner_sk": banner_sk,
        "reason": reason,
        "legs": new_legs_f,
    }
    old_legs = opp_view.get("legs")
    new_legs = (
        [
            {**leg, "freshness": dict(new_legs_f[i])} if (isinstance(leg, dict) and i < len(new_legs_f)) else leg
            for i, leg in enumerate(old_legs)
        ]
        if isinstance(old_legs, list)
        else old_legs
    )
    return {
        **opp_view,
        "freshness": new_f,
        "legs": new_legs,
    }
