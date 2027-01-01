"""Read-only empirical telemetry extraction, survival analysis, and latency profiling.

The KM endpoint is loss of the original usable offer. The subset counted in
``native_price_offer_lost`` includes missing or invalid prices on a matched
selection. It does not establish a numeric move or any replacement price.
An unknown gap survival is reported as None. Its numeric hazard uses the
simulator's stress ceiling and is counted in ``hazard_stress_pairs``.

Pure Python stdlib + ``surebet.analytics.{schemas,privacy}`` +
``surebet.execution.pilot_outcome``. Strict 6-bookmaker Slovak scope (``Stake`` excluded).
Opens SQLite databases strictly with ``?mode=ro`` and never queries ``pilot_sessions``,
``ledger.sqlite``, balances, credentials, cookies, match names, ticket IDs, or audit paths.
"""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import subprocess
import urllib.parse
import zlib
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from surebet.analytics.privacy import (
    require_zero_pii_text,
    sanitize_analytics_text,
)
from surebet.analytics.schemas import (
    DEFAULT_CANCEL_LATENCY_SEC,
    DEFAULT_LATENCY_STAGES,
    DEFAULT_QUOTE_AGE_AT_DETECT_SEC,
    DEFAULT_RECHECK_SUBMIT_SEC,
    DEFAULT_SETTLEMENT_LAG_HOURS,
    DEFAULT_SUBMIT_LATENCY_SEC,
    LOW_SAMPLE_THRESHOLD,
    ROI_THRESHOLD_KEYS,
    SK_BOOKMAKERS,
    SK_BOOKMAKERS_SET,
    SK_PAIRS_15,
    SPORT_MATCH_DURATION_HOURS,
    BookmakerLatencyProfile,
    GroupEmpiricalStats,
    PairEmpiricalStats,
    ProportionCI,
    QuantileSummary,
    TelemetrySnapshot,
    canonical_pair,
    pair_key_str,
)
from surebet.execution.pilot_outcome import classify_attempt, summarize_outcomes

_Z_95: float = 1.959963984540054
_STRESS_HAZARD_PER_SEC: float = 0.25
_AUDIT_DIR_WORD_RE = re.compile(r"(?i)\baudit_dir\b")
_VNC_URL_PRE_RE = re.compile(r"(?i)\bvnc://[^\s\"'<>]+")
_NON_EXECUTED_LEG_OUTCOMES: frozenset[str] = frozenset(
    {"", "NOT_RUN", "SKIPPED", "DRY_RUN_HALT"}
)
_PRICE_LOSS = ("price_changed", "quote_price_changed", "below_threshold", "price_moved_unprofitable")
_FEED_GAP = ("stream_unavailable", "native_unavailable", "confirmation_time_unavailable",
             "fixture_not_observed", "market_not_observed", "selection_not_observed")

_EPISODE_SELECT_SQL = (
    "SELECT producer, origin, state, end_kind, end_cause, since, last, ended, "
    "seen_count, first_profit, profit, best, sport, books, identity_verified, "
    "was_verified, publication_verified, first_summary, latest_summary, {native_exit} AS native_exit "
    "FROM episodes"
)
# The producer uses the same rejection code before admission and during
# revalidation. Verified active admission precedes asynchronous publication
# proof. Requiring the latter would systematically exclude short episodes.
# Transition ids order ties. A callback can advance last beyond the actual
# end, so the stop can be written at last but prior admission must predate
# (or tie) ended. Duration always uses ended.
# Read only a verdict, never transition payloads or free-form reason text.
_NATIVE_EPISODE_COLUMNS = ("id", "lane", "key", "group_key", "reason")
_TRANSITION_COLUMNS = (
    "id", "episode_id", "producer", "lane", "key", "group_key", "at", "kind", "state",
    "reason", "censored", "provisional",
    "identity_verified", "publication_verified", "end_kind", "end_cause",
)
_NATIVE_EXIT_SQL = """
CASE WHEN producer='inspector' AND state='invalid'
          AND end_kind='rejected' AND end_cause='native_price' THEN (
    SELECT CASE WHEN stop.censored=1 THEN 'censored'
                WHEN episodes.identity_verified=1 AND COALESCE(episodes.publication_verified, 0)=0
                     AND COALESCE(episodes.reason, '') NOT LIKE 'blocked:%'
                     AND stop.censored=0 AND stop.identity_verified=1 AND stop.provisional=0
                     AND COALESCE(stop.publication_verified, 0)=0
                     AND COALESCE(stop.reason, '') NOT LIKE 'blocked:%'
                     AND EXISTS (
                         SELECT 1 FROM transitions AS prior
                         WHERE prior.episode_id=episodes.id AND prior.id<stop.id
                           AND prior.producer=stop.producer AND prior.lane=stop.lane AND prior.key=stop.key
                           AND prior.group_key=stop.group_key AND prior.state='active'
                           AND prior.kind IN ('appeared', 'revalidated', 'profit_changed', 'state_changed')
                           AND prior.end_kind IS NULL AND prior.end_cause IS NULL
                           AND prior.at BETWEEN episodes.since AND episodes.ended
                           AND prior.identity_verified=1 AND prior.provisional=0 AND prior.censored=0
                           AND COALESCE(prior.publication_verified, 0) IN (0,1)
                           AND COALESCE(prior.reason, '') NOT LIKE 'blocked:%'
                     ) THEN 'lost' END
    FROM transitions AS stop
    WHERE stop.episode_id=episodes.id
      AND stop.id=(SELECT MAX(t.id) FROM transitions AS t WHERE t.episode_id=episodes.id)
      AND stop.producer=episodes.producer AND stop.lane=episodes.lane AND stop.key=episodes.key
      AND stop.group_key=episodes.group_key AND stop.group_key<>''
      AND (stop.at=episodes.ended OR (stop.at=episodes.last AND episodes.last>=episodes.ended))
      AND stop.kind='invalidated' AND stop.state='invalid'
      AND stop.end_kind='rejected' AND stop.end_cause='native_price'
) END
"""
_PILOT_ATTEMPT_SELECT_SQL = (
    "SELECT mode, status, started_at, finished_at, bratislava_date, sport, market, "
    "leg1_bookmaker, leg2_bookmaker, reason, anomaly_code, meta_json "
    "FROM pilot_attempts"
)
_PILOT_SKIP_SELECT_SQL = (
    "SELECT skipped_at, sport, market, roi_pct, mode, reason_code "
    "FROM pilot_skips"
)


# ---------------------------------------------------------------------------
# Pure Statistical Primitives
# ---------------------------------------------------------------------------

def normalize_market_family(raw_market: str | None) -> str:
    """Map canonical market strings (including ``~`` composites) to a stable family."""
    if not raw_market:
        return "other"
    head = str(raw_market).split("~", 1)[0].strip().lower()
    if not head:
        return "other"
    if head.startswith("pts_ah"):
        return "pts_ah"
    if head.startswith(("pts_ou", "pts_total")):
        return "pts_totals"
    if head.startswith(("h2h", "rt_h2h", "dc=")):
        return "h2h"
    if head.startswith(("ah", "eh")):
        return "ah"
    if head.startswith(("totals", "ou")):
        return "totals"
    if head.startswith(("home_", "away_")):
        return "team_totals"
    if head.startswith("btts"):
        return "btts"
    if head.startswith(("set1", "sets", "1h_", "2h_", "q1_", "q2_", "p1_", "p2_", "p3_")):
        return "sets_periods"
    return "other"


def _normalize_sport(raw_sport: str | None) -> str:
    s = str(raw_sport or "").strip().lower()
    if not s:
        return "unknown"
    compact = s.replace("-", "_").replace(" ", "_")
    aliases = {
        "ice_hockey": "icehockey",
        "table_tennis": "tabletennis",
        "e_sports": "esports",
        "football": "soccer",
    }
    return aliases.get(compact, compact)


def _opt_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if math.isfinite(f) else None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            f = float(s)
        except ValueError:
            return None
        return f if math.isfinite(f) else None
    return None


def _opt_pos_float(val: Any) -> float | None:
    f = _opt_float(val)
    return f if (f is not None and f > 0.0) else None


def _opt_nonneg_float(val: Any) -> float | None:
    f = _opt_float(val)
    return f if (f is not None and f >= 0.0) else None


def _parse_epoch_ts(val: Any) -> float | None:
    f = _opt_pos_float(val)
    if f is not None:
        return f / 1000.0 if f > 1e12 else f
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ts = dt.timestamp()
        return ts if (math.isfinite(ts) and ts > 0.0) else None
    return None


def _clamp01(x: float) -> float:
    if x < 0.0:
        return 0.0
    if x > 1.0:
        return 1.0
    return x


def _sanitize_reason(text: str | None) -> str:
    if not text:
        return ""
    cleaned = _VNC_URL_PRE_RE.sub("<REDACTED_VNC_URL>", str(text))
    cleaned = sanitize_analytics_text(cleaned)
    cleaned = _AUDIT_DIR_WORD_RE.sub("<REDACTED_KEY>", cleaned)
    return cleaned[:200]


def wilson_ci(k: int, n: int, z: float = _Z_95) -> ProportionCI:
    """Exact Wilson score confidence interval clamped to ``[0, 1]``."""
    k_i = int(k)
    n_i = int(n)
    if n_i < 0 or k_i < 0 or k_i > n_i:
        raise ValueError(f"Invalid binomial counts k={k_i}, n={n_i}")
    if n_i == 0:
        return ProportionCI(
            k=0,
            n=0,
            rate=None,
            ci_low=None,
            ci_high=None,
            low_sample=True,
        )
    p = k_i / n_i
    z2 = z * z
    denom = 1.0 + z2 / n_i
    center = (p + z2 / (2.0 * n_i)) / denom
    half = (z / denom) * math.sqrt(max(0.0, (p * (1.0 - p) + z2 / (4.0 * n_i)) / n_i))
    return ProportionCI(
        k=k_i,
        n=n_i,
        rate=p,
        ci_low=_clamp01(center - half),
        ci_high=_clamp01(center + half),
        low_sample=(n_i < LOW_SAMPLE_THRESHOLD),
    )


def _linear_quantile(sorted_vals: Sequence[float], q: float) -> float:
    n = len(sorted_vals)
    if n == 1:
        return float(sorted_vals[0])
    pos = q * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - lo
    return float(sorted_vals[lo] + frac * (sorted_vals[hi] - sorted_vals[lo]))


def summarize_quantiles(values: Sequence[float]) -> QuantileSummary:
    """Summarize finite numeric values using Type-7 linear interpolation quantiles."""
    xs = sorted(
        float(v)
        for v in values
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))
    )
    n = len(xs)
    if n == 0:
        return QuantileSummary(
            n=0,
            mean=None,
            p10=None,
            p25=None,
            p50=None,
            p75=None,
            p90=None,
            p95=None,
            min_val=None,
            max_val=None,
            low_sample=True,
        )
    return QuantileSummary(
        n=n,
        mean=sum(xs) / n,
        p10=_linear_quantile(xs, 0.10),
        p25=_linear_quantile(xs, 0.25),
        p50=_linear_quantile(xs, 0.50),
        p75=_linear_quantile(xs, 0.75),
        p90=_linear_quantile(xs, 0.90),
        p95=_linear_quantile(xs, 0.95),
        min_val=xs[0],
        max_val=xs[-1],
        low_sample=(n < LOW_SAMPLE_THRESHOLD),
    )


class KaplanMeierCurve:
    """Product-limit survival estimator with right-censoring and Greenwood/Wilson CIs."""

    def __init__(self, observations: Sequence[tuple[float, bool]]) -> None:
        cleaned: list[tuple[float, bool]] = []
        for dur, observed in observations:
            d = _opt_float(dur)
            if d is None or d < 0 or (d == 0 and not observed):
                continue
            cleaned.append((d, bool(observed)))
        cleaned.sort(key=lambda item: item[0])

        self._all_durs: list[float] = [d for d, _ in cleaned]
        self._censor_durs = [d for d, event in cleaned if not event]
        self.n_total: int = len(cleaned)
        self.n_events: int = sum(1 for _, obs in cleaned if obs)
        self.n_censored: int = self.n_total - self.n_events

        self.times: list[float] = []
        self.survival: list[float] = []
        self.gw_sums: list[float] = []

        n_at_risk = self.n_total
        s = 1.0
        gw = 0.0
        i = 0
        while i < self.n_total:
            t_cur = cleaned[i][0]
            d_i = 0
            c_i = 0
            while i < self.n_total and cleaned[i][0] == t_cur:
                if cleaned[i][1]:
                    d_i += 1
                else:
                    c_i += 1
                i += 1
            if d_i > 0 and n_at_risk > 0:
                s = _clamp01(s * (1.0 - d_i / n_at_risk))
                if n_at_risk > d_i:
                    gw += d_i / (n_at_risk * (n_at_risk - d_i))
                self.times.append(t_cur)
                self.survival.append(s)
                self.gw_sums.append(gw)
            n_at_risk -= d_i + c_i

    def n_at_risk_at(self, t: float) -> int:
        """Return count of subjects with duration >= ``t``."""
        t_val = max(0.0, float(t))
        return self.n_total - bisect_left(self._all_durs, t_val)

    def survival_at(self, t: float) -> float:
        """Return right-continuous KM survival probability ``S(t)``."""
        if self.n_total == 0 or not self.times:
            return 1.0
        t_val = max(0.0, float(t))
        idx = bisect_right(self.times, t_val) - 1
        if idx < 0:
            return 1.0
        return self.survival[idx]

    def supported_survival_at(self, t: float) -> float | None:
        """A positive plateau after the last censor has no support at this horizon."""
        s = self.survival_at(t)
        return s if s == 0.0 or self.n_at_risk_at(t) else None

    def survival_ci_at(self, t: float, z: float = _Z_95) -> ProportionCI:
        """Greenwood in the interior, Wilson on known outcomes at the edges.

        Earlier censors contribute to risk sets up to their censor time but
        cannot increase the number of known outcomes at this horizon.
        """
        if self.n_total == 0:
            return wilson_ci(0, 0, z=z)
        t_val = max(0.0, float(t))
        s = self.supported_survival_at(t_val)
        if s is None:
            return wilson_ci(0, 0, z=z)
        if s == 0.0:
            return wilson_ci(0, self.n_events, z=z)
        if s == 1.0:
            risk = self.n_at_risk_at(t_val)
            return wilson_ci(risk, risk, z=z)
        supported = self.n_total - bisect_left(self._censor_durs, t_val)
        k_est = int(round(s * supported))
        idx = bisect_right(self.times, t_val) - 1

        se = s * math.sqrt(self.gw_sums[idx])
        ci_low = _clamp01(s - z * se)
        ci_high = _clamp01(s + z * se)

        return ProportionCI(
            k=max(0, min(supported, k_est)),
            n=supported,
            rate=s,
            ci_low=ci_low,
            ci_high=ci_high,
            low_sample=(supported < LOW_SAMPLE_THRESHOLD),
        )

    def expected_survival_against_samples(self, exec_times: Sequence[float]) -> float | None:
        """Mean survival probability ``E[S(T_exec)]`` across execution-time samples."""
        if self.n_total == 0:
            return None
        valid = [
            max(0.0, float(t))
            for t in exec_times
            if isinstance(t, (int, float)) and not isinstance(t, bool) and math.isfinite(float(t))
        ]
        if not valid:
            return None
        rates = [self.supported_survival_at(t) for t in valid]
        return None if None in rates else sum(rates) / len(rates)


def fit_lognormal_sec(ms_values: Sequence[float]) -> tuple[float, float]:
    """Fit lognormal ``(mu, sigma)`` in seconds from positive millisecond samples."""
    secs = [
        float(v) / 1000.0
        for v in ms_values
        if isinstance(v, (int, float)) and not isinstance(v, bool)
        and math.isfinite(float(v)) and float(v) > 0.0
    ]
    if not secs:
        return (0.85, 0.35)
    logs = [math.log(s) for s in secs]
    if len(logs) == 1:
        return (logs[0], 0.35)
    mu = sum(logs) / len(logs)
    var = sum((x - mu) ** 2 for x in logs) / (len(logs) - 1)
    if var <= 0.0 or not math.isfinite(var):
        return (mu, 0.35)
    sigma = max(0.10, min(1.50, math.sqrt(var)))
    return (mu, sigma)


# ---------------------------------------------------------------------------
# Read-Only SQLite & Summary Helpers
# ---------------------------------------------------------------------------

def _connect_sqlite_ro(path: Path) -> sqlite3.Connection:
    resolved = os.path.abspath(os.fspath(path))
    uri = "file:" + urllib.parse.quote(resolved, safe="/") + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=15.0)
    con.row_factory = sqlite3.Row
    return con


def _parse_books(raw_books: Any) -> list[str]:
    if not raw_books:
        return []
    return sorted({tok.strip() for tok in str(raw_books).split("|") if tok.strip()})


def _decode_summary_blob(blob: Any) -> dict[str, Any]:
    """Safely decompress summary JSON retaining ONLY non-PII scalar/leg fields."""
    if not blob:
        return {"market": "", "event_start": None, "settlement": "unknown", "legs": []}
    try:
        if isinstance(blob, (bytes, bytearray, memoryview)):
            raw_bytes = bytes(blob)
            try:
                decoded_bytes = zlib.decompress(raw_bytes)
            except zlib.error:
                decoded_bytes = raw_bytes
            data = json.loads(decoded_bytes.decode("utf-8"))
        else:
            data = json.loads(str(blob))
    except (ValueError, TypeError, UnicodeDecodeError):
        return {"market": "", "event_start": None, "settlement": "unknown", "legs": []}
    if not isinstance(data, Mapping):
        return {"market": "", "event_start": None, "settlement": "unknown", "legs": []}

    ev = data.get("event") if isinstance(data.get("event"), Mapping) else {}
    stamp = data.get("last_pair_confirmed_at")
    legs_out: list[dict[str, Any]] = []
    raw_legs = data.get("legs")
    if isinstance(raw_legs, list):
        for leg in raw_legs:
            if not isinstance(leg, Mapping):
                continue
            legs_out.append(
                {
                    "bookmaker": str(leg.get("bookmaker") or "").strip(),
                    "outcome": str(leg.get("outcome") or "").strip(),
                    "price": _opt_pos_float(leg.get("price")),
                    "stake": _opt_pos_float(leg.get("stake")),
                }
            )
    return {
        "market": str(data.get("market") or "").strip(),
        "censored": bool(data.get("censored")),
        "last_pair_confirmed_at": _opt_pos_float(stamp) if isinstance(stamp, (int, float)) else None,
        "event_start": _parse_epoch_ts(ev.get("start")),
        "settlement": str(data.get("settlement") or "unknown").strip(),
        "legs": legs_out,
    }


def _extract_waterfall(meta_json: Any) -> dict[str, Any] | None:
    if not meta_json:
        return None
    try:
        meta = json.loads(meta_json) if isinstance(meta_json, (str, bytes, bytearray)) else meta_json
    except (ValueError, TypeError):
        return None
    if not isinstance(meta, Mapping):
        return None
    wf = meta.get("latency_waterfall")
    return dict(wf) if isinstance(wf, Mapping) else None


def _summarize_seen_jsonl(seen_jsonl: Path | None) -> dict[str, Any]:
    if seen_jsonl is None or not Path(seen_jsonl).is_file():
        return {
            "present": False,
            "line_count": 0,
            "parse_errors": 0,
            "sk_2leg_count": 0,
            "median_dur_sec": None,
            "median_max_roi_pct": None,
            "pair_counts": {},
            "note": "Excluded from inspector funnel to prevent double-counting.",
        }
    line_count = 0
    parse_errors = 0
    durs: list[float] = []
    rois: list[float] = []
    pair_counts: Counter[str] = Counter()
    with Path(seen_jsonl).open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip():
                continue
            line_count += 1
            try:
                rec = json.loads(line)
            except ValueError:
                parse_errors += 1
                continue
            if not isinstance(rec, Mapping):
                parse_errors += 1
                continue
            legs = rec.get("legs")
            if not isinstance(legs, list) or len(legs) != 2:
                continue
            bks = sorted({str((l or {}).get("b") or "").strip() for l in legs if isinstance(l, Mapping)})
            if len(bks) != 2 or not (bks[0] in SK_BOOKMAKERS_SET and bks[1] in SK_BOOKMAKERS_SET):
                continue
            pair_counts[pair_key_str((bks[0], bks[1]))] += 1
            dur = _opt_nonneg_float(rec.get("dur"))
            if dur is None:
                first_ts = _opt_pos_float(rec.get("first"))
                last_ts = _opt_pos_float(rec.get("last"))
                if first_ts is not None and last_ts is not None:
                    dur = max(0.0, last_ts - first_ts)
            if dur is not None:
                durs.append(dur)
            max_roi = _opt_float(rec.get("max"))
            if max_roi is not None:
                rois.append(max_roi)
    return {
        "present": True,
        "line_count": line_count,
        "parse_errors": parse_errors,
        "sk_2leg_count": sum(pair_counts.values()),
        "median_dur_sec": summarize_quantiles(durs).p50,
        "median_max_roi_pct": summarize_quantiles(rois).p50,
        "pair_counts": dict(sorted(pair_counts.items())),
        "note": "Excluded from inspector funnel to prevent double-counting.",
    }


def _compute_bookmaker_prep_p50_sec(prof: BookmakerLatencyProfile) -> float:
    if prof.warm_ready_prep_ms.p50 is not None and prof.warm_ready_prep_ms.p50 > 0.0:
        return prof.warm_ready_prep_ms.p50 / 1000.0
    if prof.warm_all_prep_ms.p50 is not None and prof.warm_all_prep_ms.p50 > 0.0:
        return prof.warm_all_prep_ms.p50 / 1000.0
    return math.exp(prof.lognormal_mu_sec)


def _pair_survival_metrics(
    km_obs: list[tuple[float, bool]],
    lb_durs: list[float],
    exec_prep_latency_sec: float,
    exec_total_horizon_sec: float,
    gap_sec: float,
) -> tuple[ProportionCI, ProportionCI, float | None, float | None, float]:
    km = KaplanMeierCurve(km_obs)
    surv_prep = km.survival_ci_at(exec_prep_latency_sec)
    surv_horizon = km.survival_ci_at(exec_total_horizon_sec)
    # A bound computed only on rows retaining a confirmation can exceed the
    # estimate for the full cohort when legacy price exits lack that timestamp.
    surv_lb = None
    if surv_prep.rate is not None and lb_durs and len(lb_durs) == km.n_total:
        surv_lb = KaplanMeierCurve([(d, True) for d in lb_durs]).survival_at(exec_prep_latency_sec)
    s_t0 = km.supported_survival_at(max(0.0, exec_prep_latency_sec - gap_sec))
    if km.n_events and s_t0 and surv_prep.rate is not None:
        cond_surv = _clamp01(surv_prep.rate / s_t0)
        hazard = max(
            0.001,
            min(0.25, -math.log(max(0.01, cond_surv)) / max(0.5, gap_sec)),
        )
    else:
        cond_surv = None
        hazard = _STRESS_HAZARD_PER_SEC
    return surv_prep, surv_horizon, surv_lb, cond_surv, hazard


def _record_direction(buckets, direction, mode, family, code, start, finish):
    """Keep ordered attempts separate from undirected market episodes. No IDs leave SQLite."""
    mode = mode if mode in ("DRY_RUN", "LIVE") else "unknown"
    bucket = buckets.setdefault(direction, {}).setdefault(mode, {"by_market": {}})
    for group in (bucket, bucket["by_market"].setdefault(family, {})):
        group[code] = group.get(code, 0) + 1
        if code != "in_progress":
            group["finished"] = group.get("finished", 0) + 1
            if start is not None and finish is not None and finish >= start:
                group.setdefault("times", []).append(finish - start)


def _direction_summary(buckets):
    for modes in buckets.values():
        for mode, bucket in modes.items():
            for group in (bucket, *bucket["by_market"].values()):
                values = sorted(group.pop("times", []))
                group["elapsed_sec"] = {"n": len(values), **{
                    f"p{q}": _linear_quantile(values, q / 100) if values else None for q in (50, 95, 99)
                }}
                if mode == "DRY_RUN":
                    group["prep_completion"] = wilson_ci(
                        group.get("dry_run_complete", 0), group.get("finished", 0)
                    ).to_dict()
    return buckets


# ---------------------------------------------------------------------------
# Local Read-Only SQLite Extraction
# ---------------------------------------------------------------------------

def extract_from_local_sqlite(
    arb_history_db: Path,
    pilot_state_db: Path,
    *,
    seen_jsonl: Path | None = None,
    submit_latency_sec: float = DEFAULT_SUBMIT_LATENCY_SEC,
    recheck_submit_sec: float = DEFAULT_RECHECK_SUBMIT_SEC,
    cancel_latency_sec: float = DEFAULT_CANCEL_LATENCY_SEC,
) -> TelemetrySnapshot:
    """Extract a zero-PII ``TelemetrySnapshot`` from local SQLite DBs in ``mode=ro``."""
    extracted_at_utc = datetime.now(timezone.utc).isoformat()
    gap_sec = float(submit_latency_sec) + float(recheck_submit_sec)

    # Accumulators
    funnel_counts: Counter[str] = Counter()
    by_origin: Counter[str] = Counter()
    by_end_kind: Counter[str] = Counter()
    by_state: Counter[str] = Counter()

    scanner_total = 0
    scanner_two_book = 0
    scanner_strict_2leg = 0
    scanner_ended = 0
    scanner_censored = 0
    scanner_dur_ended: list[float] = []
    scanner_first_profit: list[float] = []

    bk_min_since: dict[str, float] = {}
    bk_max_last: dict[str, float] = {}
    bk_ep_count: Counter[str] = Counter()
    global_min_since: float | None = None
    global_max_last: float | None = None

    odds_cmp_total: Counter[str] = Counter()
    odds_cmp_down: Counter[str] = Counter()

    # Historical observations still count towards per-book, sport and market
    # totals. Only SK_PAIRS_15 is projected into the pair estimates below.
    pair_buckets: dict[tuple[str, str], dict[str, Any]] = defaultdict(
        lambda: {
            "n_all_2leg": 0,
            "n_market_ended": 0,
            "n_right_censored": 0,
            "n_instant_rejected_or_stale": 0,
            "n_identity_verified": 0,
            "roi_all": [],
            "roi_market": [],
            "dur_ended": [],
            "dur_lb": [],
            "dur_all": [],
            "km_obs": [],
            "lockup_hours": [],
            "leg1_shares": [],
        }
    )
    sport_buckets: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "n_all_2leg": 0,
            "n_market_ended": 0,
            "n_identity_verified": 0,
            "roi_market": [],
            "dur_ended": [],
            "km_obs": [],
            "lockup_hours": [],
            "pilot_attempts_n": 0,
            "pilot_completed_n": 0,
            "pilot_odds_dropped_n": 0,
            "pilot_technical_n": 0,
            "pilot_guard_n": 0,
        }
    )
    market_buckets: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "n_all_2leg": 0,
            "n_market_ended": 0,
            "n_identity_verified": 0,
            "roi_market": [],
            "dur_ended": [],
            "km_obs": [],
            "lockup_hours": [],
            "pilot_attempts_n": 0,
            "pilot_completed_n": 0,
            "pilot_odds_dropped_n": 0,
            "pilot_technical_n": 0,
            "pilot_guard_n": 0,
        }
    )

    arb_con = _connect_sqlite_ro(Path(arb_history_db))
    try:
        columns = {r[1] for r in arb_con.execute("PRAGMA table_info(transitions)")}
        episode_columns = {r[1] for r in arb_con.execute("PRAGMA table_info(episodes)")}
        native_sql = (_NATIVE_EXIT_SQL if columns.issuperset(_TRANSITION_COLUMNS)
                      and episode_columns.issuperset(_NATIVE_EPISODE_COLUMNS) else "NULL")
        cur = arb_con.execute(_EPISODE_SELECT_SQL.format(native_exit=native_sql))
        for row in cur:
            producer = str(row["producer"] or "").strip().lower()
            origin = str(row["origin"] or "").strip().lower()
            state = str(row["state"] or "").strip().lower()
            end_kind = str(row["end_kind"] or "").strip().lower() if row["end_kind"] is not None else ""
            cause = str(row["end_cause"] or "").strip().lower()
            since = _opt_pos_float(row["since"])
            last = _opt_pos_float(row["last"])
            ended = _opt_pos_float(row["ended"])
            first_profit = _opt_float(row["first_profit"])
            sport = _normalize_sport(row["sport"])
            books = _parse_books(row["books"])
            is_two_book_sk = (
                len(books) == 2 and books[0] in SK_BOOKMAKERS_SET and books[1] in SK_BOOKMAKERS_SET
            )
            id_verified = bool(int(row["identity_verified"] or 0) == 1)
            was_verified = bool(int(row["was_verified"] or 0) == 1)
            pub_verified = bool(int(row["publication_verified"] or 0) == 1)
            ls = _decode_summary_blob(row["latest_summary"]) if is_two_book_sk else {}
            # An administrative close, feed gap or unknown cause is not a price observation.
            is_right_censored = (state in ("active", "interrupted") or ls.get("censored")
                                 or row["native_exit"] == "censored"
                                 or cause == "censored_close" or (end_kind == "ended" and
                                 (cause not in _PRICE_LOSS or not since or not ended or ended < since)))
            native_loss = (row["native_exit"] == "lost" and since is not None
                           and ended is not None and ended >= since)
            is_market_ended = (end_kind == "ended" or native_loss) and not is_right_censored

            if producer == "scanner":
                scanner_total += 1
                if not is_two_book_sk:
                    continue
                scanner_two_book += 1
                fs = _decode_summary_blob(row["first_summary"])
                legs = fs["legs"] if fs["legs"] else ls["legs"]
                leg_bks = {l["bookmaker"] for l in legs if l["bookmaker"]}
                if len(legs) != 2 or leg_bks != set(books):
                    continue
                scanner_strict_2leg += 1
                if first_profit is not None:
                    scanner_first_profit.append(first_profit)
                if is_market_ended:
                    scanner_ended += 1
                    if since is not None and ended is not None:
                        scanner_dur_ended.append(max(0.0, ended - since))
                elif is_right_censored:
                    scanner_censored += 1
                continue

            if producer != "inspector":
                continue

            funnel_counts["total_inspector_episodes"] += 1
            by_origin[origin or "unknown"] += 1
            by_state[state or "unknown"] += 1
            by_end_kind[end_kind or "none"] += 1

            if since is not None and last is not None:
                global_min_since = since if global_min_since is None else min(global_min_since, since)
                global_max_last = last if global_max_last is None else max(global_max_last, last)
                for bk in books:
                    if bk in SK_BOOKMAKERS_SET:
                        bk_ep_count[bk] += 1
                        bk_min_since[bk] = (
                            since if bk not in bk_min_since else min(bk_min_since[bk], since)
                        )
                        bk_max_last[bk] = (
                            last if bk not in bk_max_last else max(bk_max_last[bk], last)
                        )

            if not is_two_book_sk:
                continue
            funnel_counts["two_book_sk_episodes"] += 1

            fs = _decode_summary_blob(row["first_summary"])
            legs = fs["legs"] if fs["legs"] else ls["legs"]
            leg_bks = {l["bookmaker"] for l in legs if l["bookmaker"]}
            if len(legs) != 2 or leg_bks != set(books):
                continue

            funnel_counts["strict_2leg_sk_episodes"] += 1
            pair = canonical_pair(books[0], books[1])
            pb = pair_buckets[pair]
            pb["n_all_2leg"] += 1

            raw_market = fs["market"] or ls["market"]
            m_fam = normalize_market_family(raw_market)
            sb = sport_buckets[sport]
            mb = market_buckets[m_fam]
            sb["n_all_2leg"] += 1
            mb["n_all_2leg"] += 1

            if id_verified:
                funnel_counts["identity_verified_2leg"] += 1
                pb["n_identity_verified"] += 1
                sb["n_identity_verified"] += 1
                mb["n_identity_verified"] += 1
            if was_verified:
                funnel_counts["was_verified_2leg"] += 1
            if pub_verified:
                funnel_counts["publication_verified_2leg"] += 1
            settlement = fs["settlement"] if fs["settlement"] != "unknown" else ls["settlement"]
            if settlement == "verified":
                funnel_counts["settlement_verified_2leg"] += 1

            # A native_price stop carries the old legs. It does not supply
            # a second price, even when both summaries contain the same odds.
            if cause != "native_price" and fs["legs"] and ls["legs"]:
                f_idx: dict[tuple[str, str], list[float]] = defaultdict(list)
                l_idx: dict[tuple[str, str], list[float]] = defaultdict(list)
                for l in fs["legs"]:
                    if l["bookmaker"] in SK_BOOKMAKERS_SET and l["outcome"] and l["price"] is not None:
                        f_idx[(l["bookmaker"], l["outcome"])].append(l["price"])
                for l in ls["legs"]:
                    if l["bookmaker"] in SK_BOOKMAKERS_SET and l["outcome"] and l["price"] is not None:
                        l_idx[(l["bookmaker"], l["outcome"])].append(l["price"])
                for key, f_prices in f_idx.items():
                    l_prices = l_idx.get(key)
                    if len(f_prices) == 1 and l_prices is not None and len(l_prices) == 1:
                        bk = key[0]
                        odds_cmp_total[bk] += 1
                        if l_prices[0] < f_prices[0] - 1e-9:
                            odds_cmp_down[bk] += 1

            # Leg1 stake share relative to canonical pair[0]
            l_by_bk = {l["bookmaker"]: l for l in legs}
            s0 = l_by_bk[pair[0]]["stake"]
            s1 = l_by_bk[pair[1]]["stake"]
            if s0 is not None and s1 is not None and (s0 + s1) > 0.0:
                pb["leg1_shares"].append(s0 / (s0 + s1))

            if first_profit is not None:
                pb["roi_all"].append(first_profit)

            # Scans, callbacks and administrative closes can all advance last
            # without observing a selection. Only a bound source stamp counts.
            observed = ls.get("last_pair_confirmed_at")
            if observed and (len(ls["legs"]) != 2 or not all(l["outcome"] for l in legs) or
                             {(l["bookmaker"], l["outcome"]) for l in ls["legs"]} !=
                             {(l["bookmaker"], l["outcome"]) for l in legs}):
                observed = None
            dur_last = (observed - since if since and observed and last and since < observed <= last
                        and (not ended or observed <= ended) else None)
            dur_end = max(0.0, ended - since) if (since is not None and ended is not None) else None

            is_instant_rej_exp = (not is_market_ended) and (not is_right_censored) and (
                end_kind in ("rejected", "expired")
            )

            if is_market_ended:
                funnel_counts["market_ended"] += 1
                if native_loss:
                    funnel_counts["native_price_offer_lost"] += 1
                pb["n_market_ended"] += 1
                sb["n_market_ended"] += 1
                mb["n_market_ended"] += 1
                if dur_end is not None:
                    pb["dur_ended"].append(dur_end)
                    pb["dur_all"].append(dur_end)
                    sb["dur_ended"].append(dur_end)
                    mb["dur_ended"].append(dur_end)
                elif dur_last is not None:
                    pb["dur_all"].append(dur_last)
                if first_profit is not None:
                    pb["roi_market"].append(first_profit)
                    sb["roi_market"].append(first_profit)
                    mb["roi_market"].append(first_profit)
            elif is_right_censored:
                funnel_counts["right_censored"] += 1
                if cause in _FEED_GAP:
                    funnel_counts["feed_gap"] += 1
                pb["n_right_censored"] += 1
                if dur_last is not None:
                    pb["dur_all"].append(dur_last)
                if first_profit is not None:
                    pb["roi_market"].append(first_profit)
                    sb["roi_market"].append(first_profit)
                    mb["roi_market"].append(first_profit)
            elif is_instant_rej_exp:
                funnel_counts["instant_rejected_or_stale"] += 1
                pb["n_instant_rejected_or_stale"] += 1
                if dur_last is not None:
                    pb["dur_all"].append(dur_last)
            else:
                funnel_counts["other_ended"] += 1
                if dur_last is not None:
                    pb["dur_all"].append(dur_last)

            if is_market_ended or is_right_censored:
                # Detection establishes entry. A proved price loss establishes
                # exit even at t=0. Only censors require positive follow-up.
                duration = dur_end if is_market_ended else dur_last
                if duration is None:
                    funnel_counts["km_excluded"] += 1
                else:
                    if dur_last is not None:
                        pb["dur_lb"].append(dur_last)
                    for bucket in (pb, sb, mb):
                        bucket["km_obs"].append((duration, is_market_ended))

                ev_start = fs["event_start"] if fs["event_start"] is not None else ls["event_start"]
                if ev_start is not None and since is not None and ev_start >= since:
                    match_h = SPORT_MATCH_DURATION_HOURS.get(
                        sport, SPORT_MATCH_DURATION_HOURS["default"]
                    )
                    lockup_h = max(0.0, (ev_start - since) / 3600.0) + match_h + DEFAULT_SETTLEMENT_LAG_HOURS
                    pb["lockup_hours"].append(lockup_h)
                    sb["lockup_hours"].append(lockup_h)
                    mb["lockup_hours"].append(lockup_h)
    finally:
        arb_con.close()

    # Pilot attempts & skips (strictly non-PII columns)
    warm_ready_ms: dict[str, list[float]] = {b: [] for b in SK_BOOKMAKERS}
    warm_all_ms: dict[str, list[float]] = {b: [] for b in SK_BOOKMAKERS}
    warm_stage_ms: dict[str, dict[str, list[float]]] = {
        b: {st: [] for st in DEFAULT_LATENCY_STAGES} for b in SK_BOOKMAKERS
    }
    wf_leg_total: Counter[str] = Counter()
    wf_leg_ready: Counter[str] = Counter()
    wf_leg_shifted: Counter[str] = Counter()
    wf_leg_rejected: Counter[str] = Counter()
    wf_leg_uncertain: Counter[str] = Counter()

    gw_parallel_wall: list[float] = []
    gw_detected_ready: list[float] = []
    gw_oldest_ready: list[float] = []
    gw_quote_age_detect: list[float] = []

    classified_outcomes: list[dict[str, Any]] = []
    excluded_non_sk_attempts = 0
    by_code: Counter[str] = Counter()
    sanitized_reason_counts: Counter[str] = Counter()
    by_bookmaker_cat: dict[str, Counter[str]] = {b: Counter() for b in SK_BOOKMAKERS}
    by_pair_cat: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    dry_by_pair: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    by_direction = {}
    by_pair_odds_dropped: Counter[tuple[str, str]] = Counter()
    pilot_min_ts: float | None = None
    pilot_max_ts: float | None = None

    skip_total = 0
    skip_by_reason: Counter[str] = Counter()
    skip_by_sport: Counter[str] = Counter()
    skip_by_market: Counter[str] = Counter()
    skip_by_mode: Counter[str] = Counter()
    skip_rois: list[float] = []

    pilot_con = _connect_sqlite_ro(Path(pilot_state_db))
    try:
        for row in pilot_con.execute(_PILOT_ATTEMPT_SELECT_SQL):
            b1 = str(row["leg1_bookmaker"] or "").strip()
            b2 = str(row["leg2_bookmaker"] or "").strip()
            t_start = _opt_pos_float(row["started_at"])
            t_fin = _opt_pos_float(row["finished_at"])
            if t_start is not None:
                pilot_min_ts = t_start if pilot_min_ts is None else min(pilot_min_ts, t_start)
                t_end = t_fin if t_fin is not None else t_start
                pilot_max_ts = t_end if pilot_max_ts is None else max(pilot_max_ts, t_end)

            if b1 not in SK_BOOKMAKERS_SET or b2 not in SK_BOOKMAKERS_SET or b1 == b2:
                excluded_non_sk_attempts += 1
                continue

            wf = _extract_waterfall(row["meta_json"])
            row_for_cls = {
                "mode": row["mode"],
                "anomaly_code": row["anomaly_code"],
                "status": row["status"],
                "reason": row["reason"],
                "leg1_bookmaker": b1,
                "leg2_bookmaker": b2,
            }
            outcome = classify_attempt(row_for_cls, wf)
            cat = str(outcome["category"])
            code = str(outcome["code"])
            classified_outcomes.append(outcome)
            pair = canonical_pair(b1, b2)
            m_fam = normalize_market_family(row["market"])
            if pair in SK_PAIRS_15:
                _record_direction(by_direction, f"{b1}__{b2}", row["mode"], m_fam, code, t_start, t_fin)

            # Only DRY attempts feed preparation profiles and failure breakdowns.
            if row["mode"] != "DRY_RUN":
                continue
            by_code[code] += 1
            san_reason = _sanitize_reason(row["reason"])
            if san_reason:
                sanitized_reason_counts[san_reason] += 1

            by_pair_cat[pair][cat] += 1
            if outcome.get("bookmaker") in SK_BOOKMAKERS_SET:
                by_bookmaker_cat[str(outcome["bookmaker"])][cat] += 1

            if cat != "running":
                sport = _normalize_sport(row["sport"])
                dry_by_pair[pair][cat] += 1
                if code == "odds_dropped":
                    by_pair_odds_dropped[pair] += 1
                for grp in (sport_buckets[sport], market_buckets[m_fam]):
                    grp["pilot_attempts_n"] += 1
                    if cat == "success":
                        grp["pilot_completed_n"] += 1
                    elif code == "odds_dropped":
                        grp["pilot_odds_dropped_n"] += 1
                    elif cat == "technical":
                        grp["pilot_technical_n"] += 1
                    elif cat == "guard":
                        grp["pilot_guard_n"] += 1

            if wf is not None:
                if str(wf.get("browser_mode") or "").strip().lower() == "warm":
                    pw = _opt_nonneg_float(wf.get("parallel_prep_wall_ms"))
                    dr = _opt_nonneg_float(wf.get("detected_to_ready_ms"))
                    oor = _opt_nonneg_float(wf.get("oldest_odds_to_ready_ms"))
                    if pw is not None:
                        gw_parallel_wall.append(pw)
                    if dr is not None:
                        gw_detected_ready.append(dr)
                    if oor is not None:
                        gw_oldest_ready.append(oor)
                    if oor is not None and pw is not None:
                        gw_quote_age_detect.append(max(0.0, oor - pw))

                wf_legs = wf.get("legs")
                if isinstance(wf_legs, Mapping):
                    for bk in (b1, b2):
                        leg_data = wf_legs.get(bk)
                        if not isinstance(leg_data, Mapping):
                            continue
                        leg_out = str(leg_data.get("outcome") or "").strip().upper()
                        if leg_out not in _NON_EXECUTED_LEG_OUTCOMES:
                            wf_leg_total[bk] += 1
                            if leg_out == "READY":
                                wf_leg_ready[bk] += 1
                            elif leg_out.startswith("ODDS_SHIFTED"):
                                wf_leg_shifted[bk] += 1
                            elif leg_out == "REJECTED":
                                wf_leg_rejected[bk] += 1
                            elif leg_out == "UNCERTAIN":
                                wf_leg_uncertain[bk] += 1

                        if str(leg_data.get("browser_mode") or "").strip().lower() == "warm":
                            tp = _opt_pos_float(leg_data.get("total_prep_ms"))
                            if tp is not None:
                                warm_all_ms[bk].append(tp)
                                if leg_out == "READY":
                                    warm_ready_ms[bk].append(tp)
                            for st in DEFAULT_LATENCY_STAGES:
                                sv = _opt_nonneg_float(leg_data.get(st))
                                if sv is not None:
                                    warm_stage_ms[bk][st].append(sv)

        for row in pilot_con.execute(_PILOT_SKIP_SELECT_SQL):
            skip_total += 1
            skip_by_reason[_sanitize_reason(row["reason_code"]) or "unknown"] += 1
            skip_by_sport[_normalize_sport(row["sport"])] += 1
            skip_by_market[normalize_market_family(row["market"])] += 1
            skip_by_mode[str(row["mode"] or "unknown").strip().upper()] += 1
            roi = _opt_float(row["roi_pct"])
            if roi is not None:
                skip_rois.append(roi)
    finally:
        pilot_con.close()

    # Span calculations
    arb_span_days = (
        max(0.0, (global_max_last - global_min_since) / 86400.0)
        if (global_min_since is not None and global_max_last is not None)
        else 0.0
    )
    pilot_span_days = (
        max(0.0, (pilot_max_ts - pilot_min_ts) / 86400.0)
        if (pilot_min_ts is not None and pilot_max_ts is not None)
        else 0.0
    )

    bookmaker_windows: dict[str, dict[str, Any]] = {}
    for bk in SK_BOOKMAKERS:
        mn = bk_min_since.get(bk)
        mx = bk_max_last.get(bk)
        span = max(0.0, (mx - mn) / 86400.0) if (mn is not None and mx is not None) else 0.0
        bookmaker_windows[bk] = {
            "min_since": mn,
            "max_last": mx,
            "span_days": span,
            "episode_count": int(bk_ep_count[bk]),
        }

    # Global waterfall quantiles
    global_waterfall_ms = {
        "parallel_prep_wall_ms": summarize_quantiles(gw_parallel_wall),
        "detected_to_ready_ms": summarize_quantiles(gw_detected_ready),
        "oldest_odds_to_ready_ms": summarize_quantiles(gw_oldest_ready),
        "quote_age_at_detect_ms": summarize_quantiles(gw_quote_age_detect),
    }
    median_quote_age_sec = (
        global_waterfall_ms["quote_age_at_detect_ms"].p50 / 1000.0
        if global_waterfall_ms["quote_age_at_detect_ms"].p50 is not None
        else DEFAULT_QUOTE_AGE_AT_DETECT_SEC
    )

    # Bookmaker latency profiles (all 6 SK bookmakers)
    bookmaker_latencies: dict[str, BookmakerLatencyProfile] = {}
    for bk in SK_BOOKMAKERS:
        w_ready_q = summarize_quantiles(warm_ready_ms[bk])
        w_all_q = summarize_quantiles(warm_all_ms[bk])
        fit_vals = warm_ready_ms[bk] if len(warm_ready_ms[bk]) >= 3 else warm_all_ms[bk]
        mu, sigma = fit_lognormal_sec(fit_vals)
        stage_medians = {
            st: summarize_quantiles(warm_stage_ms[bk][st]).p50
            for st in DEFAULT_LATENCY_STAGES
        }
        n_wf = int(wf_leg_total[bk])
        bookmaker_latencies[bk] = BookmakerLatencyProfile(
            bookmaker=bk,
            warm_ready_prep_ms=w_ready_q,
            warm_all_prep_ms=w_all_q,
            stage_medians_ms=stage_medians,
            lognormal_mu_sec=mu,
            lognormal_sigma_sec=sigma,
            ready_rate=wilson_ci(int(wf_leg_ready[bk]), n_wf),
            odds_shifted_rate=wilson_ci(int(wf_leg_shifted[bk]), n_wf),
            rejected_rate=wilson_ci(int(wf_leg_rejected[bk]), n_wf),
            uncertain_rate=wilson_ci(int(wf_leg_uncertain[bk]), n_wf),
            arb_history_odds_down_rate=wilson_ci(
                int(odds_cmp_down[bk]), int(odds_cmp_total[bk])
            ),
            submit_latency_sec_param=float(submit_latency_sec),
            recheck_submit_sec_param=float(recheck_submit_sec),
            cancel_latency_sec_param=float(cancel_latency_sec),
        )

    # Pair empirical stats for approved pairs, including those with no samples.
    pair_stats: dict[tuple[str, str], PairEmpiricalStats] = {}
    for pair in SK_PAIRS_15:
        a, b = pair
        pb = pair_buckets[pair]
        a_min, a_max = bk_min_since.get(a), bk_max_last.get(a)
        b_min, b_max = bk_min_since.get(b), bk_max_last.get(b)
        if a_min is not None and b_min is not None and a_max is not None and b_max is not None:
            overlap_days = max(0.0, (min(a_max, b_max) - max(a_min, b_min)) / 86400.0)
        else:
            overlap_days = 0.0

        n_all = int(pb["n_all_2leg"])
        n_mkt = int(pb["n_market_ended"])
        n_ver = int(pb["n_identity_verified"])
        freq_all = (n_all / overlap_days) if overlap_days > 0.0 else 0.0
        freq_mkt = (n_mkt / overlap_days) if overlap_days > 0.0 else 0.0
        freq_ver = (n_ver / overlap_days) if overlap_days > 0.0 else 0.0

        p50_a = _compute_bookmaker_prep_p50_sec(bookmaker_latencies[a])
        p50_b = _compute_bookmaker_prep_p50_sec(bookmaker_latencies[b])
        exec_prep_sec = max(p50_a, p50_b) + gap_sec
        exec_total_sec = median_quote_age_sec + exec_prep_sec
        surv_prep, surv_horizon, surv_lb, cond_surv, hazard = _pair_survival_metrics(
            pb["km_obs"], pb["dur_lb"], exec_prep_sec, exec_total_sec, gap_sec
        )

        pc = dry_by_pair[pair]
        p_attempts = sum(v for k, v in pc.items() if k != "running")
        shares = pb["leg1_shares"]
        avg_share = (sum(shares) / len(shares)) if shares else 0.5
        roi_market_vals: list[float] = pb["roi_market"]
        roi_thresholds = {
            f"{t:.1f}": sum(1 for r in roi_market_vals if r >= t)
            for t in ROI_THRESHOLD_KEYS
        }

        pair_stats[pair] = PairEmpiricalStats(
            pair=pair,
            overlap_days=overlap_days,
            n_all_2leg=n_all,
            n_market_ended=n_mkt,
            n_right_censored=int(pb["n_right_censored"]),
            n_instant_rejected_or_stale=int(pb["n_instant_rejected_or_stale"]),
            n_identity_verified=n_ver,
            freq_per_day_all=freq_all,
            freq_per_day_market=freq_mkt,
            freq_per_day_verified=freq_ver,
            roi_pct_all=summarize_quantiles(pb["roi_all"]),
            roi_pct_market=summarize_quantiles(roi_market_vals),
            roi_above_thresholds=roi_thresholds,
            lifespan_ended_sec=summarize_quantiles(pb["dur_ended"]),
            lifespan_lower_bound_sec=summarize_quantiles(pb["dur_lb"]),
            lifespan_all_sec=summarize_quantiles(pb["dur_all"]),
            lockup_hours=summarize_quantiles(pb["lockup_hours"]),
            exec_prep_latency_sec=exec_prep_sec,
            exec_total_horizon_sec=exec_total_sec,
            survival_at_prep_exec=surv_prep,
            survival_at_total_horizon=surv_horizon,
            survival_lower_bound_at_prep=surv_lb,
            cond_survive_leg2_gap=cond_surv,
            hazard_per_sec=hazard,
            pilot_attempts_n=p_attempts,
            pilot_completed_n=int(pc["success"]),
            pilot_odds_dropped_n=int(by_pair_odds_dropped[pair]),
            pilot_technical_n=int(pc["technical"]),
            pilot_guard_n=int(pc["guard"]),
            pilot_access_n=int(pc["access"]),
            avg_leg1_stake_share=avg_share,
        )

    # Build sport & market-family group stats
    def _build_group_list(buckets: dict[str, dict[str, Any]]) -> list[GroupEmpiricalStats]:
        out: list[GroupEmpiricalStats] = []
        for grp, b in buckets.items():
            km = KaplanMeierCurve(b["km_obs"])
            s6 = km.supported_survival_at(6.0)
            s12 = km.supported_survival_at(12.0)
            n_mkt = int(b["n_market_ended"])
            out.append(
                GroupEmpiricalStats(
                    group=grp,
                    n_all_2leg=int(b["n_all_2leg"]),
                    n_market_ended=n_mkt,
                    n_identity_verified=int(b["n_identity_verified"]),
                    freq_per_day_market=(n_mkt / arb_span_days) if arb_span_days > 0.0 else 0.0,
                    roi_pct_market=summarize_quantiles(b["roi_market"]),
                    lifespan_ended_sec=summarize_quantiles(b["dur_ended"]),
                    lockup_hours=summarize_quantiles(b["lockup_hours"]),
                    survival_at_6s=s6,
                    survival_at_12s=s12,
                    pilot_attempts_n=int(b["pilot_attempts_n"]),
                    pilot_completed_n=int(b["pilot_completed_n"]),
                    pilot_odds_dropped_n=int(b["pilot_odds_dropped_n"]),
                    pilot_technical_n=int(b["pilot_technical_n"]),
                    pilot_guard_n=int(b["pilot_guard_n"]),
                )
            )
        out.sort(key=lambda g: (-g.n_all_2leg, g.group))
        return out

    sport_stats = _build_group_list(sport_buckets)
    market_family_stats = _build_group_list(market_buckets)

    outcome_summary = summarize_outcomes(classified_outcomes)
    failure_breakdown = {
        "summary": outcome_summary,
        "by_direction": _direction_summary(by_direction),
        "excluded_non_sk_attempts": excluded_non_sk_attempts,
        "by_code": dict(by_code.most_common()),
        "top_sanitized_reasons": [
            {"reason": reason, "count": count}
            for reason, count in sanitized_reason_counts.most_common(20)
        ],
        "by_bookmaker": {
            bk: dict(sorted(by_bookmaker_cat[bk].items())) for bk in SK_BOOKMAKERS
        },
        "by_pair": {
            pair_key_str(pair): dict(sorted(by_pair_cat[pair].items()))
            for pair in SK_PAIRS_15
            if by_pair_cat[pair]
        },
    }

    pilot_skips_summary = {
        "total_skips": skip_total,
        "by_reason_code": dict(skip_by_reason.most_common()),
        "by_sport": dict(skip_by_sport.most_common()),
        "by_market_family": dict(skip_by_market.most_common()),
        "by_mode": dict(skip_by_mode.most_common()),
        "roi_pct": summarize_quantiles(skip_rois).to_dict(),
    }

    filter_funnel = {
        "total_inspector_episodes": int(funnel_counts["total_inspector_episodes"]),
        "two_book_sk_episodes": int(funnel_counts["two_book_sk_episodes"]),
        "strict_2leg_sk_episodes": int(funnel_counts["strict_2leg_sk_episodes"]),
        "market_ended": int(funnel_counts["market_ended"]),
        "native_price_offer_lost": int(funnel_counts["native_price_offer_lost"]),
        "hazard_stress_pairs": sum(p.cond_survive_leg2_gap is None for p in pair_stats.values()),
        "right_censored": int(funnel_counts["right_censored"]),
        "km_excluded": int(funnel_counts["km_excluded"]),
        "feed_gap": int(funnel_counts["feed_gap"]),
        "instant_rejected_or_stale": int(funnel_counts["instant_rejected_or_stale"]),
        "other_ended": int(funnel_counts["other_ended"]),
        "identity_verified_2leg": int(funnel_counts["identity_verified_2leg"]),
        "was_verified_2leg": int(funnel_counts["was_verified_2leg"]),
        "publication_verified_2leg": int(funnel_counts["publication_verified_2leg"]),
        "settlement_verified_2leg": int(funnel_counts["settlement_verified_2leg"]),
        "by_origin": dict(by_origin.most_common()),
        "by_end_kind": dict(by_end_kind.most_common()),
        "by_state": dict(by_state.most_common()),
    }

    scanner_crosscheck = {
        "total_scanner_episodes": scanner_total,
        "two_book_sk_episodes": scanner_two_book,
        "strict_2leg_sk_episodes": scanner_strict_2leg,
        "market_ended": scanner_ended,
        "right_censored": scanner_censored,
        "median_dur_ended_sec": summarize_quantiles(scanner_dur_ended).p50,
        "median_first_profit_pct": summarize_quantiles(scanner_first_profit).p50,
        "note": "Excluded from inspector funnel to prevent double-counting.",
    }

    seen_crosscheck = _summarize_seen_jsonl(seen_jsonl)

    snapshot = TelemetrySnapshot(
        extracted_at_utc=extracted_at_utc,
        source_mode="local_sqlite_ro",
        arb_history_span_days=arb_span_days,
        pilot_attempts_span_days=pilot_span_days,
        filter_funnel=filter_funnel,
        scanner_crosscheck=scanner_crosscheck,
        seen_jsonl_crosscheck=seen_crosscheck,
        bookmaker_windows=bookmaker_windows,
        bookmaker_latencies=bookmaker_latencies,
        pair_stats=pair_stats,
        sport_stats=sport_stats,
        market_family_stats=market_family_stats,
        failure_breakdown=failure_breakdown,
        pilot_skips_summary=pilot_skips_summary,
        global_waterfall_ms=global_waterfall_ms,
    )
    require_zero_pii_text(
        json.dumps(snapshot.to_dict(), ensure_ascii=False),
        context="extract_from_local_sqlite",
    )
    return snapshot


# ---------------------------------------------------------------------------
# Remote Read-Only SSH Extraction (proxmox2)
# ---------------------------------------------------------------------------

_REMOTE_EXTRACT_SCRIPT = r'''
import json, math, os, re, sqlite3, sys, urllib.parse, zlib
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

CFG = json.loads(sys.argv[1])
SK_BOOKS = tuple(CFG["sk_bookmakers"])
SK_SET = set(SK_BOOKS)
SK_PAIRS = [tuple(p) for p in CFG["sk_pairs"]]
SPORT_DUR = CFG["sport_match_duration_hours"]
SETTLE_LAG = float(CFG["settlement_lag_hours"])
LOW_N = int(CFG["low_sample_threshold"])
ROI_THRESH = [float(x) for x in CFG["roi_threshold_keys"]]
LAT_STAGES = tuple(CFG["latency_stages"])
SUBMIT_SEC = float(CFG["submit_latency_sec"])
RECHECK_SEC = float(CFG["recheck_submit_sec"])
CANCEL_SEC = float(CFG["cancel_latency_sec"])
DEF_QUOTE_AGE = float(CFG["default_quote_age_sec"])
GAP_SEC = SUBMIT_SEC + RECHECK_SEC
Z95 = 1.959963984540054
NON_EXEC = {"", "NOT_RUN", "SKIPPED", "DRY_RUN_HALT"}
LEG_OK = {"READY", "NOT_RUN", "SKIPPED", "DRY_RUN_HALT", "ACCEPTED", ""}

_RULES = [
    (re.compile(p, re.I), cat, code) for p, cat, code in [
        (r"captcha|turnstile", "access", "captcha"),
        (r"\b2fa|2fa_|two_factor|verification_input|challenge", "access", "challenge_2fa"),
        (r"cloudflare|\bwaf\b|waf_|http_40[137]\b|http_429|geo_block|access_denied|cf.mitigated", "access", "access_denied"),
        (r"exec-brokeri|single_flight_busy|bookmaker_operation_busy|broker_thread_exhausted", "guard", "exec_broker_busy"),
        (r"cpu psi|cpu_psi", "guard", "cpu_psi_guard"),
        (r"memavailable|mem_guard|mem_low", "guard", "mem_guard"),
        (r"insufficient_balance|balance below", "guard", "insufficient_balance"),
        (r"cleanup_incomplete|clear_betslip|betslip_clear|betslip_still_not_empty|broker_clear|adapter_clear", "technical", "clear_betslip_failed"),
        (r"betslip_has_existing_legs|betslip_has_remove_control|betslip_count_nonzero|betslip_not_empty", "technical", "betslip_not_empty"),
        (r"session_unhealthy:logged_out|session_logged_out|session_not_logged_in|not_logged_in", "guard", "session_logged_out"),
        (r"session_unhealthy|unconfirmed session", "guard", "session_unverified"),
        (r"leg_unverified", "technical", "betslip_leg_unverified"),
        (r"kickoff_too_close", "market", "kickoff_too_close"),
        (r"suspended|selection_locked", "market", "selection_suspended"),
        (r"live_odds_shift|barrier_combined_live_odds|odds_dropped|odds_shift|odds_unverified_before_click|reprepare_drift", "market", "odds_dropped"),
        (r"stake_cap|capped", "market", "stake_capped"),
        (r"oo_frame_invalidated|frame_chain|frame_changed", "technical", "oo_frame_invalidated"),
        (r"hit_target|unclickable|click target changed|occluded", "technical", "hit_target_blocked"),
        (r"betslip_leg_selection_mismatch|selection_ambiguous|identity_(?:mismatch|changed)|changed_before|leg_changed", "technical", "betslip_leg_selection_mismatch"),
        (r"match_detail_not_loaded", "technical", "match_detail_not_loaded"),
        (r"market_not_found", "technical", "market_not_found"),
        (r"selection_not_found", "technical", "selection_not_found"),
        (r"leg_count", "technical", "unexpected_leg_count"),
        (r"payout", "technical", "payout_mismatch"),
        (r"live_odds_missing", "technical", "odds_unreadable"),
        (r"stake_", "technical", "stake_input_failed"),
        (r"cdp|timed out|timeout", "technical", "cdp_timeout"),
        (r"navigation|http_5\d\d|transport", "technical", "navigation_failed"),
        (r"pilot_halted|kill_switch|dry_run_disabled|live_disabled|master_env|single_dry_run|reservation_day", "guard", "policy_stop"),
    ]
]

_REDACT_PATTERNS = [
    (re.compile(r"(?i)\b(?:https?|socks5h?|socks4a?|socks5|socks4|ftp|wss?)://[^\s/@\"'<>]+:[^\s/@\"'<>]+@[^\s\"'<>]+"), "<REDACTED_PROXY_URL>"),
    (re.compile(r"(?i)\bvnc://[^\s\"'<>]+"), "<REDACTED_VNC_URL>"),
    (re.compile(r"/var/lib/surebet-phase-b/audit/[A-Za-z0-9_.-]+"), "<REDACTED_AUDIT_PATH>"),
    (re.compile(r"(?i)\binsufficient_balance\s*:\s*[\d.,]+\s*[<>=]+\s*[\d.,]+"), "insufficient_balance:<REDACTED>"),
    (re.compile(r"(?i)\b(balance(?:_[a-z0-9]+)*)\s*([:=])\s*[\d.,]+(?:\s*(?:EUR|eur|€|cents))?"), r"\1\2<REDACTED>"),
    (re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9.-])"), "<REDACTED_EMAIL>"),
    (re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}(?![A-Za-z0-9_-])"), "<REDACTED_JWT>"),
    (re.compile(r"(?<![A-Za-z0-9_-])(?:bot)?\d{6,15}:[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])"), "<REDACTED_TG>"),
    (re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{6,}"), r"\1 <REDACTED>"),
    (re.compile(r"(?i)\b((?:set-)?cookie\s*[:=]\s*)[^\r\n;<\"']+"), r"\1<REDACTED>"),
    (re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])"), "<REDACTED_HEX64>"),
    (re.compile(r"(?i)\baudit_dir\b"), "<REDACTED_KEY>"),
]

def sanitize(txt):
    if not txt:
        return ""
    s = str(txt)
    for rx, rep in _REDACT_PATTERNS:
        s = rx.sub(rep, s)
    return s[:200]

def opt_float(v):
    if isinstance(v, bool) or v is None:
        return None
    try:
        f = float(v)
    except (ValueError, TypeError):
        return None
    return f if math.isfinite(f) else None

def opt_pos(v):
    f = opt_float(v)
    return f if (f is not None and f > 0.0) else None

def opt_nonneg(v):
    f = opt_float(v)
    return f if (f is not None and f >= 0.0) else None

def parse_ts(v):
    f = opt_pos(v)
    if f is not None:
        return f / 1000.0 if f > 1e12 else f
    if isinstance(v, str) and v.strip():
        try:
            dt = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            ts = dt.timestamp()
            return ts if (math.isfinite(ts) and ts > 0.0) else None
        except ValueError:
            return None
    return None

def norm_market(raw):
    if not raw:
        return "other"
    h = str(raw).split("~", 1)[0].strip().lower()
    if h.startswith("pts_ah"): return "pts_ah"
    if h.startswith(("pts_ou", "pts_total")): return "pts_totals"
    if h.startswith(("h2h", "rt_h2h", "dc=")): return "h2h"
    if h.startswith(("ah", "eh")): return "ah"
    if h.startswith(("totals", "ou")): return "totals"
    if h.startswith(("home_", "away_")): return "team_totals"
    if h.startswith("btts"): return "btts"
    if h.startswith(("set1", "sets", "1h_", "2h_", "q1_", "q2_", "p1_", "p2_", "p3_")): return "sets_periods"
    return "other"

def norm_sport(raw):
    s = str(raw or "").strip().lower()
    if not s: return "unknown"
    c = s.replace("-", "_").replace(" ", "_")
    return {"ice_hockey": "icehockey", "table_tennis": "tabletennis", "e_sports": "esports", "football": "soccer"}.get(c, c)

def clamp01(x):
    return 0.0 if x < 0.0 else (1.0 if x > 1.0 else x)

def wilson(k, n):
    if n <= 0:
        return {"k": 0, "n": 0, "rate": None, "ci_low": None, "ci_high": None, "low_sample": True}
    p = k / n
    z2 = Z95 * Z95
    den = 1.0 + z2 / n
    ctr = (p + z2 / (2.0 * n)) / den
    hlf = (Z95 / den) * math.sqrt(max(0.0, (p * (1.0 - p) + z2 / (4.0 * n)) / n))
    return {"k": int(k), "n": int(n), "rate": p, "ci_low": clamp01(ctr - hlf), "ci_high": clamp01(ctr + hlf), "low_sample": n < LOW_N}

def linq(xs, q):
    if len(xs) == 1: return xs[0]
    pos = q * (len(xs) - 1)
    lo, hi = int(math.floor(pos)), int(math.ceil(pos))
    return xs[lo] if lo == hi else xs[lo] + (pos - lo) * (xs[hi] - xs[lo])

def qsum(vals):
    xs = sorted(float(v) for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)))
    n = len(xs)
    if not n:
        return {"n": 0, "mean": None, "p10": None, "p25": None, "p50": None, "p75": None, "p90": None, "p95": None, "min_val": None, "max_val": None, "low_sample": True}
    return {"n": n, "mean": sum(xs) / n, "p10": linq(xs, 0.10), "p25": linq(xs, 0.25), "p50": linq(xs, 0.50),
            "p75": linq(xs, 0.75), "p90": linq(xs, 0.90), "p95": linq(xs, 0.95), "min_val": xs[0], "max_val": xs[-1], "low_sample": n < LOW_N}

def fit_ln(ms_vals):
    secs = [float(v) / 1000.0 for v in ms_vals if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) and float(v) > 0.0]
    if not secs: return (0.85, 0.35)
    logs = [math.log(s) for s in secs]
    if len(logs) == 1: return (logs[0], 0.35)
    mu = sum(logs) / len(logs)
    var = sum((x - mu) ** 2 for x in logs) / (len(logs) - 1)
    if var <= 0.0 or not math.isfinite(var): return (mu, 0.35)
    return (mu, max(0.10, min(1.50, math.sqrt(var))))

class KM:
    def __init__(self, obs):
        cl = sorted((d, bool(o)) for d, o in obs if opt_nonneg(d) is not None and (d > 0 or o))
        self.durs = [d for d, _ in cl]
        self.censor_durs = [d for d, event in cl if not event]
        self.n = len(cl)
        self.n_events = sum(1 for _, event in cl if event)
        self.times, self.surv, self.gws = [], [], []
        risk, s, gw, i = self.n, 1.0, 0.0, 0
        while i < self.n:
            tc = cl[i][0]
            di = ci = 0
            while i < self.n and cl[i][0] == tc:
                if cl[i][1]: di += 1
                else: ci += 1
                i += 1
            if di > 0 and risk > 0:
                s = clamp01(s * (1.0 - di / risk))
                if risk > di: gw += di / (risk * (risk - di))
                self.times.append(tc); self.surv.append(s); self.gws.append(gw)
            risk -= di + ci
    def s_at(self, t):
        if not self.n or not self.times: return 1.0
        idx = bisect_right(self.times, max(0.0, t)) - 1
        return 1.0 if idx < 0 else self.surv[idx]
    def supported_at(self, t):
        s = self.s_at(t)
        return s if s == 0.0 or (self.n and self.durs[-1] >= t) else None
    def ci_at(self, t):
        if not self.n: return wilson(0, 0)
        tv = max(0.0, t)
        s = self.supported_at(tv)
        if s is None:
            return wilson(0, 0)
        if s == 0.0:
            return wilson(0, self.n_events)
        if s == 1.0:
            ne = self.n - bisect_left(self.durs, tv)
            return wilson(ne, ne)
        idx = bisect_right(self.times, tv) - 1
        se = s * math.sqrt(self.gws[idx])
        lo, hi = clamp01(s - Z95 * se), clamp01(s + Z95 * se)
        n = self.n - bisect_left(self.censor_durs, tv)
        return {"k": max(0, min(n, int(round(s * n)))), "n": n, "rate": s, "ci_low": lo, "ci_high": hi, "low_sample": n < LOW_N}

def conn_ro(path):
    uri = "file:" + urllib.parse.quote(os.path.abspath(path), safe="/") + "?mode=ro"
    c = sqlite3.connect(uri, uri=True, timeout=15.0)
    c.row_factory = sqlite3.Row
    return c

def decode_sum(blob):
    if not blob: return {"market": "", "event_start": None, "settlement": "unknown", "legs": []}
    try:
        raw = blob.encode() if isinstance(blob, str) else bytes(blob)
        try: raw = zlib.decompress(raw)
        except zlib.error: pass
        d = json.loads(raw.decode("utf-8"))
    except Exception:
        return {"market": "", "event_start": None, "settlement": "unknown", "legs": []}
    if not isinstance(d, dict): return {"market": "", "event_start": None, "settlement": "unknown", "legs": []}
    ev = d.get("event") if isinstance(d.get("event"), dict) else {}
    stamp = d.get("last_pair_confirmed_at")
    raw_legs = d.get("legs") if isinstance(d.get("legs"), list) else []
    legs = [{"bookmaker": str(l.get("bookmaker") or "").strip(), "outcome": str(l.get("outcome") or "").strip(),
             "price": opt_pos(l.get("price")), "stake": opt_pos(l.get("stake"))}
            for l in raw_legs if isinstance(l, dict)]
    return {"market": str(d.get("market") or "").strip(), "event_start": parse_ts(ev.get("start")),
            "censored": bool(d.get("censored")),
            "last_pair_confirmed_at": opt_pos(stamp) if isinstance(stamp, (int, float)) else None,
            "settlement": str(d.get("settlement") or "unknown").strip(), "legs": legs}

def classify(row, wf):
    st = str(row.get("status") or "").upper()
    rs = str(row.get("reason") or "")
    cat, code = "technical", "unknown_failure"
    if row["mode"] == "LIVE" and row["anomaly_code"] == "leg2_unhedged_partial":
        code = "leg2_unhedged_partial"
    elif row["mode"] == "LIVE" and row["anomaly_code"] in ("uncertain", "crash_recovery_uncertain"):
        code = "uncertain"
    elif st in ("DRY_RUN_COMPLETE", "HEDGED"):
        if row.get("mode") != ("LIVE" if st == "HEDGED" else "DRY_RUN"):
            cat, code = "technical", "mode_mismatch"
        else:
            cat, code = ("hedged" if st == "HEDGED" else "success"), st.lower()
    elif st == "IN_PROGRESS": cat, code = "running", "in_progress"
    elif st == "STORNO_CONFIRMED": cat, code = "guard", "storno_confirmed"
    else:
        for rx, rc, rcode in _RULES:
            if rx.search(rs): cat, code = rc, rcode; break
    bk = None
    if cat not in ("success", "hedged", "running"):
        det = wf.get("legs") if (isinstance(wf, dict) and isinstance(wf.get("legs"), dict)) else {}
        legs = []
        for n in (1, 2):
            b = str(row.get(f"leg{n}_bookmaker") or "")
            lg = det.get(b) if isinstance(det.get(b), dict) else {}
            legs.append((n, b, str(lg.get("outcome") or "").upper(), str(lg.get("reason") or "")))
        pfx = re.match(r"leg([12])_", rs)
        moved = [x for x in legs if x[2] == "ODDS_SHIFTED"]
        failed = [x for x in legs if x[2] not in LEG_OK and not x[2].startswith("ODDS_SHIFTED")]
        exact = [x for x in legs if x[3] and x[3] == rs]
        named = [x for x in legs if pfx and x[0] == int(pfx[1])]
        hit = next(iter(exact or (moved if code == "odds_dropped" else failed) or named or failed), None)
        if hit and hit[1]: bk = hit[1]
    return {"category": cat, "code": code, "bookmaker": bk, "mode": row.get("mode")}

def pkey(p): return f"{p[0]}__{p[1]}"

funnel = Counter(); by_origin = Counter(); by_end_kind = Counter(); by_state = Counter()
sc_tot = sc_tb = sc_2l = sc_end = sc_cen = 0; sc_durs = []; sc_rois = []
bk_min = {}; bk_max = {}; bk_ep = Counter(); gmin = gmax = None
od_tot = Counter(); od_dn = Counter()
pb = defaultdict(lambda: {"n_all": 0, "n_mkt": 0, "n_cen": 0, "n_rej": 0, "n_ver": 0, "ra": [], "rm": [], "de": [], "dl": [], "da": [], "km": [], "lk": [], "sh": []})
sb = defaultdict(lambda: {"n_all": 0, "n_mkt": 0, "n_ver": 0, "rm": [], "de": [], "km": [], "lk": [], "pa": 0, "pc": 0, "po": 0, "pt": 0, "pg": 0})
mb = defaultdict(lambda: {"n_all": 0, "n_mkt": 0, "n_ver": 0, "rm": [], "de": [], "km": [], "lk": [], "pa": 0, "pc": 0, "po": 0, "pt": 0, "pg": 0})

c = conn_ro(CFG["arb_history_db"])
try:
    columns = {r[1] for r in c.execute("PRAGMA table_info(transitions)")}
    episode_columns = {r[1] for r in c.execute("PRAGMA table_info(episodes)")}
    native_sql = (__NATIVE_EXIT_SQL__ if columns.issuperset(__TRANSITION_COLUMNS__)
                  and episode_columns.issuperset(__NATIVE_EPISODE_COLUMNS__) else "NULL")
    for r in c.execute(__EPISODE_SELECT_SQL__.format(native_exit=native_sql)):
        prod = str(r["producer"] or "").strip().lower()
        orig = str(r["origin"] or "").strip().lower()
        st = str(r["state"] or "").strip().lower()
        ek = str(r["end_kind"] or "").strip().lower() if r["end_kind"] is not None else ""
        cause = str(r["end_cause"] or "").strip().lower()
        since, last, ended = opt_pos(r["since"]), opt_pos(r["last"]), opt_pos(r["ended"])
        fp = opt_float(r["first_profit"]); sp = norm_sport(r["sport"])
        bks = sorted({t.strip() for t in str(r["books"] or "").split("|") if t.strip()})
        two_sk = len(bks) == 2 and bks[0] in SK_SET and bks[1] in SK_SET
        ls = decode_sum(r["latest_summary"]) if two_sk else {}
        is_cen = (st in ("active", "interrupted") or ls.get("censored") or cause == "censored_close"
                  or r["native_exit"] == "censored"
                  or (ek == "ended" and (cause not in CFG["price_loss"] or not since or not ended or ended < since)))
        native_loss = (r["native_exit"] == "lost" and since is not None and ended is not None and ended >= since)
        is_end = (ek == "ended" or native_loss) and not is_cen
        if prod == "scanner":
            sc_tot += 1
            if not two_sk: continue
            sc_tb += 1
            fs = decode_sum(r["first_summary"])
            legs = fs["legs"] or ls["legs"]
            if len(legs) != 2 or {l["bookmaker"] for l in legs if l["bookmaker"]} != set(bks): continue
            sc_2l += 1
            if fp is not None: sc_rois.append(fp)
            if is_end:
                sc_end += 1
                if since and ended: sc_durs.append(max(0.0, ended - since))
            elif is_cen: sc_cen += 1
            continue
        if prod != "inspector": continue
        funnel["total_inspector_episodes"] += 1
        by_origin[orig or "unknown"] += 1; by_state[st or "unknown"] += 1; by_end_kind[ek or "none"] += 1
        if since and last:
            gmin = since if gmin is None else min(gmin, since)
            gmax = last if gmax is None else max(gmax, last)
            for bk in bks:
                if bk in SK_SET:
                    bk_ep[bk] += 1
                    bk_min[bk] = since if bk not in bk_min else min(bk_min[bk], since)
                    bk_max[bk] = last if bk not in bk_max else max(bk_max[bk], last)
        if not two_sk: continue
        funnel["two_book_sk_episodes"] += 1
        fs = decode_sum(r["first_summary"])
        legs = fs["legs"] or ls["legs"]
        if len(legs) != 2 or {l["bookmaker"] for l in legs if l["bookmaker"]} != set(bks): continue
        funnel["strict_2leg_sk_episodes"] += 1
        p = (bks[0], bks[1]); bkt = pb[p]; bkt["n_all"] += 1
        mf = norm_market(fs["market"] or ls["market"])
        sgrp, mgrp = sb[sp], mb[mf]; sgrp["n_all"] += 1; mgrp["n_all"] += 1
        if int(r["identity_verified"] or 0) == 1:
            funnel["identity_verified_2leg"] += 1; bkt["n_ver"] += 1; sgrp["n_ver"] += 1; mgrp["n_ver"] += 1
        if int(r["was_verified"] or 0) == 1: funnel["was_verified_2leg"] += 1
        if int(r["publication_verified"] or 0) == 1: funnel["publication_verified_2leg"] += 1
        sett = fs["settlement"] if fs["settlement"] != "unknown" else ls["settlement"]
        if sett == "verified": funnel["settlement_verified_2leg"] += 1
        if cause != "native_price" and fs["legs"] and ls["legs"]:
            fi = defaultdict(list); li = defaultdict(list)
            for l in fs["legs"]:
                if l["bookmaker"] in SK_SET and l["outcome"] and l["price"] is not None: fi[(l["bookmaker"], l["outcome"])].append(l["price"])
            for l in ls["legs"]:
                if l["bookmaker"] in SK_SET and l["outcome"] and l["price"] is not None: li[(l["bookmaker"], l["outcome"])].append(l["price"])
            for k, fps in fi.items():
                lps = li.get(k)
                if len(fps) == 1 and lps and len(lps) == 1:
                    od_tot[k[0]] += 1
                    if lps[0] < fps[0] - 1e-9: od_dn[k[0]] += 1
        lmap = {l["bookmaker"]: l for l in legs}
        s0, s1 = lmap[p[0]]["stake"], lmap[p[1]]["stake"]
        if s0 is not None and s1 is not None and (s0 + s1) > 0.0: bkt["sh"].append(s0 / (s0 + s1))
        if fp is not None: bkt["ra"].append(fp)
        observed = ls.get("last_pair_confirmed_at")
        if observed and (len(ls["legs"]) != 2 or not all(l["outcome"] for l in legs) or
                         {(l["bookmaker"], l["outcome"]) for l in ls["legs"]} !=
                         {(l["bookmaker"], l["outcome"]) for l in legs}):
            observed = None
        dl = observed - since if since and observed and last and since < observed <= last and (not ended or observed <= ended) else None
        de = max(0.0, ended - since) if (since and ended) else None
        is_rej = (not is_end) and (not is_cen) and ek in ("rejected", "expired")
        if is_end:
            funnel["market_ended"] += 1; bkt["n_mkt"] += 1; sgrp["n_mkt"] += 1; mgrp["n_mkt"] += 1
            if native_loss: funnel["native_price_offer_lost"] += 1
            if de is not None:
                bkt["de"].append(de); bkt["da"].append(de)
                sgrp["de"].append(de); mgrp["de"].append(de)
            elif dl is not None: bkt["da"].append(dl)
            if fp is not None: bkt["rm"].append(fp); sgrp["rm"].append(fp); mgrp["rm"].append(fp)
        elif is_cen:
            funnel["right_censored"] += 1; bkt["n_cen"] += 1
            if cause in CFG["feed_gap"]: funnel["feed_gap"] += 1
            if dl is not None: bkt["da"].append(dl)
            if fp is not None: bkt["rm"].append(fp); sgrp["rm"].append(fp); mgrp["rm"].append(fp)
        elif is_rej:
            funnel["instant_rejected_or_stale"] += 1; bkt["n_rej"] += 1
            if dl is not None: bkt["da"].append(dl)
        else:
            funnel["other_ended"] += 1
            if dl is not None: bkt["da"].append(dl)
        if is_end or is_cen:
            duration = de if is_end else dl
            if duration is None:
                funnel["km_excluded"] += 1
            else:
                if dl is not None: bkt["dl"].append(dl)
                for bucket in (bkt, sgrp, mgrp):
                    bucket["km"].append((duration, is_end))
            evs = fs["event_start"] if fs["event_start"] is not None else ls["event_start"]
            if evs is not None and since is not None and evs >= since:
                lk = max(0.0, (evs - since) / 3600.0) + float(SPORT_DUR.get(sp, SPORT_DUR.get("default", 2.0))) + SETTLE_LAG
                bkt["lk"].append(lk); sgrp["lk"].append(lk); mgrp["lk"].append(lk)
finally:
    c.close()

wr = {b: [] for b in SK_BOOKS}; wa = {b: [] for b in SK_BOOKS}
ws = {b: {st: [] for st in LAT_STAGES} for b in SK_BOOKS}
wtot = Counter(); wready = Counter(); wshift = Counter(); wrej = Counter(); wunc = Counter()
gpw, gdr, goor, gqad = [], [], [], []
outs = []; excl = 0; by_code = Counter(); top_rs = Counter()
by_bk_cat = {b: Counter() for b in SK_BOOKS}; by_p_cat = defaultdict(Counter); by_p_od = Counter()
dry_p = defaultdict(Counter); directed = {}
pmin = pmax = None
sk_tot = 0; sk_rs = Counter(); sk_sp = Counter(); sk_mf = Counter(); sk_md = Counter(); sk_rois = []

c = conn_ro(CFG["pilot_state_db"])
try:
    for r in c.execute("SELECT mode, status, started_at, finished_at, bratislava_date, sport, market, leg1_bookmaker, leg2_bookmaker, reason, anomaly_code, meta_json FROM pilot_attempts"):
        b1, b2 = str(r["leg1_bookmaker"] or "").strip(), str(r["leg2_bookmaker"] or "").strip()
        ts, tf = opt_pos(r["started_at"]), opt_pos(r["finished_at"])
        if ts:
            pmin = ts if pmin is None else min(pmin, ts)
            te = tf if tf else ts
            pmax = te if pmax is None else max(pmax, te)
        if b1 not in SK_SET or b2 not in SK_SET or b1 == b2:
            excl += 1; continue
        wf = None
        if r["meta_json"]:
            try:
                m = json.loads(r["meta_json"])
                if isinstance(m, dict) and isinstance(m.get("latency_waterfall"), dict): wf = m["latency_waterfall"]
            except Exception: pass
        out = classify({"mode": r["mode"], "anomaly_code": r["anomaly_code"], "status": r["status"],
                        "reason": r["reason"], "leg1_bookmaker": b1, "leg2_bookmaker": b2}, wf)
        outs.append(out); cat, code = out["category"], out["code"]
        pair = (b1, b2) if b1 < b2 else (b2, b1)
        mf = norm_market(r["market"])
        mode = r["mode"] if r["mode"] in ("DRY_RUN", "LIVE") else "unknown"
        if pair in SK_PAIRS:
            bucket = directed.setdefault(pkey((b1, b2)), {}).setdefault(mode, {"by_market": {}})
            for group in (bucket, bucket["by_market"].setdefault(mf, {})):
                group[code] = group.get(code, 0) + 1
                if code != "in_progress":
                    group["finished"] = group.get("finished", 0) + 1
                    if ts and tf and tf >= ts: group.setdefault("times", []).append(tf - ts)
        if mode != "DRY_RUN": continue
        by_code[code] += 1
        sr = sanitize(r["reason"])
        if sr: top_rs[sr] += 1
        by_p_cat[pair][cat] += 1
        if out["bookmaker"] in SK_SET: by_bk_cat[out["bookmaker"]][cat] += 1
        if cat != "running":
            sp = norm_sport(r["sport"])
            dry_p[pair][cat] += 1
            if code == "odds_dropped": by_p_od[pair] += 1
            for grp in (sb[sp], mb[mf]):
                grp["pa"] += 1
                if cat == "success": grp["pc"] += 1
                elif code == "odds_dropped": grp["po"] += 1
                elif cat == "technical": grp["pt"] += 1
                elif cat == "guard": grp["pg"] += 1
        if wf:
            if str(wf.get("browser_mode") or "").strip().lower() == "warm":
                pw, dr, oor = opt_nonneg(wf.get("parallel_prep_wall_ms")), opt_nonneg(wf.get("detected_to_ready_ms")), opt_nonneg(wf.get("oldest_odds_to_ready_ms"))
                if pw is not None: gpw.append(pw)
                if dr is not None: gdr.append(dr)
                if oor is not None: goor.append(oor)
                if oor is not None and pw is not None: gqad.append(max(0.0, oor - pw))
            wfl = wf.get("legs") if isinstance(wf.get("legs"), dict) else {}
            for bk in (b1, b2):
                ld = wfl.get(bk)
                if not isinstance(ld, dict): continue
                lo = str(ld.get("outcome") or "").strip().upper()
                if lo not in NON_EXEC:
                    wtot[bk] += 1
                    if lo == "READY": wready[bk] += 1
                    elif lo.startswith("ODDS_SHIFTED"): wshift[bk] += 1
                    elif lo == "REJECTED": wrej[bk] += 1
                    elif lo == "UNCERTAIN": wunc[bk] += 1
                if str(ld.get("browser_mode") or "").strip().lower() == "warm":
                    tp = opt_pos(ld.get("total_prep_ms"))
                    if tp is not None:
                        wa[bk].append(tp)
                        if lo == "READY": wr[bk].append(tp)
                    for stn in LAT_STAGES:
                        sv = opt_nonneg(ld.get(stn))
                        if sv is not None: ws[bk][stn].append(sv)
    for r in c.execute("SELECT skipped_at, sport, market, roi_pct, mode, reason_code FROM pilot_skips"):
        sk_tot += 1
        sk_rs[sanitize(r["reason_code"]) or "unknown"] += 1
        sk_sp[norm_sport(r["sport"])] += 1
        sk_mf[norm_market(r["market"])] += 1
        sk_md[str(r["mode"] or "unknown").strip().upper()] += 1
        rv = opt_float(r["roi_pct"])
        if rv is not None: sk_rois.append(rv)
finally:
    c.close()

seen_path = CFG.get("seen_jsonl")
seen = {"present": False, "line_count": 0, "parse_errors": 0, "sk_2leg_count": 0, "median_dur_sec": None, "median_max_roi_pct": None, "pair_counts": {}, "note": "Excluded from inspector funnel to prevent double-counting."}
if seen_path and Path(seen_path).is_file():
    lc = pe = 0; sd = []; sr_v = []; spc = Counter()
    with Path(seen_path).open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip(): continue
            lc += 1
            try: rec = json.loads(line)
            except Exception: pe += 1; continue
            if not isinstance(rec, dict): pe += 1; continue
            lgs = rec.get("legs")
            if not isinstance(lgs, list) or len(lgs) != 2: continue
            bs = sorted({str((l or {}).get("b") or "").strip() for l in lgs if isinstance(l, dict)})
            if len(bs) != 2 or not (bs[0] in SK_SET and bs[1] in SK_SET): continue
            spc[pkey(bs)] += 1
            dur = opt_nonneg(rec.get("dur"))
            if dur is None:
                f0, l0 = opt_pos(rec.get("first")), opt_pos(rec.get("last"))
                if f0 and l0: dur = max(0.0, l0 - f0)
            if dur is not None: sd.append(dur)
            mx = opt_float(rec.get("max"))
            if mx is not None: sr_v.append(mx)
    seen = {"present": True, "line_count": lc, "parse_errors": pe, "sk_2leg_count": sum(spc.values()),
            "median_dur_sec": qsum(sd)["p50"], "median_max_roi_pct": qsum(sr_v)["p50"],
            "pair_counts": dict(sorted(spc.items())), "note": "Excluded from inspector funnel to prevent double-counting."}

arb_span = max(0.0, (gmax - gmin) / 86400.0) if (gmin and gmax) else 0.0
pil_span = max(0.0, (pmax - pmin) / 86400.0) if (pmin and pmax) else 0.0
bw = {b: {"min_since": bk_min.get(b), "max_last": bk_max.get(b),
          "span_days": max(0.0, (bk_max[b] - bk_min[b]) / 86400.0) if (b in bk_min and b in bk_max) else 0.0,
          "episode_count": int(bk_ep[b])} for b in SK_BOOKS}
gwf = {"parallel_prep_wall_ms": qsum(gpw), "detected_to_ready_ms": qsum(gdr), "oldest_odds_to_ready_ms": qsum(goor), "quote_age_at_detect_ms": qsum(gqad)}
med_qa = (gwf["quote_age_at_detect_ms"]["p50"] / 1000.0) if gwf["quote_age_at_detect_ms"]["p50"] is not None else DEF_QUOTE_AGE

blat = {}
for b in SK_BOOKS:
    wrq, waq = qsum(wr[b]), qsum(wa[b])
    mu, sig = fit_ln(wr[b] if len(wr[b]) >= 3 else wa[b])
    nt = int(wtot[b])
    blat[b] = {"bookmaker": b, "warm_ready_prep_ms": wrq, "warm_all_prep_ms": waq,
               "stage_medians_ms": {stn: qsum(ws[b][stn])["p50"] for stn in LAT_STAGES},
               "lognormal_mu_sec": mu, "lognormal_sigma_sec": sig,
               "ready_rate": wilson(wready[b], nt), "odds_shifted_rate": wilson(wshift[b], nt),
               "rejected_rate": wilson(wrej[b], nt), "uncertain_rate": wilson(wunc[b], nt),
               "arb_history_odds_down_rate": wilson(od_dn[b], od_tot[b]),
               "submit_latency_sec_param": SUBMIT_SEC, "recheck_submit_sec_param": RECHECK_SEC, "cancel_latency_sec_param": CANCEL_SEC}

def p50_sec(b):
    lp = blat[b]
    if lp["warm_ready_prep_ms"]["p50"] and lp["warm_ready_prep_ms"]["p50"] > 0: return lp["warm_ready_prep_ms"]["p50"] / 1000.0
    if lp["warm_all_prep_ms"]["p50"] and lp["warm_all_prep_ms"]["p50"] > 0: return lp["warm_all_prep_ms"]["p50"] / 1000.0
    return math.exp(lp["lognormal_mu_sec"])

pstats = {}
for p in SK_PAIRS:
    a, b = p; bkt = pb[p]
    ov = max(0.0, (min(bk_max[a], bk_max[b]) - max(bk_min[a], bk_min[b])) / 86400.0) if (a in bk_min and b in bk_min and a in bk_max and b in bk_max) else 0.0
    ep_sec = max(p50_sec(a), p50_sec(b)) + GAP_SEC
    eh_sec = med_qa + ep_sec
    km = KM(bkt["km"]); kmlb = KM([(d, True) for d in bkt["dl"]])
    prep = km.ci_at(ep_sec)
    slb = kmlb.s_at(ep_sec) if prep["rate"] is not None and kmlb.n and kmlb.n == km.n else None
    s0 = km.supported_at(max(0.0, ep_sec - GAP_SEC))
    if km.n_events and s0 and prep["rate"] is not None:
        cs = clamp01(prep["rate"] / s0)
        hz = max(0.001, min(0.25, -math.log(max(0.01, cs)) / max(0.5, GAP_SEC)))
    else:
        cs = None; hz = __STRESS_HAZARD__
    pc = dry_p[p]; sh = bkt["sh"]
    pstats[pkey(p)] = {
        "pair": [a, b], "overlap_days": ov,
        "n_all_2leg": bkt["n_all"], "n_market_ended": bkt["n_mkt"], "n_right_censored": bkt["n_cen"],
        "n_instant_rejected_or_stale": bkt["n_rej"], "n_identity_verified": bkt["n_ver"],
        "freq_per_day_all": (bkt["n_all"] / ov) if ov > 0 else 0.0,
        "freq_per_day_market": (bkt["n_mkt"] / ov) if ov > 0 else 0.0,
        "freq_per_day_verified": (bkt["n_ver"] / ov) if ov > 0 else 0.0,
        "roi_pct_all": qsum(bkt["ra"]), "roi_pct_market": qsum(bkt["rm"]),
        "roi_above_thresholds": {f"{t:.1f}": sum(1 for v in bkt["rm"] if v >= t) for t in ROI_THRESH},
        "lifespan_ended_sec": qsum(bkt["de"]), "lifespan_lower_bound_sec": qsum(bkt["dl"]),
        "lifespan_all_sec": qsum(bkt["da"]), "lockup_hours": qsum(bkt["lk"]),
        "exec_prep_latency_sec": ep_sec, "exec_total_horizon_sec": eh_sec,
        "survival_at_prep_exec": prep, "survival_at_total_horizon": km.ci_at(eh_sec),
        "survival_lower_bound_at_prep": slb, "cond_survive_leg2_gap": cs, "hazard_per_sec": hz,
        "pilot_attempts_n": sum(v for k, v in pc.items() if k != "running"),
        "pilot_completed_n": int(pc["success"]), "pilot_odds_dropped_n": int(by_p_od[p]),
        "pilot_technical_n": int(pc["technical"]), "pilot_guard_n": int(pc["guard"]), "pilot_access_n": int(pc["access"]),
        "avg_leg1_stake_share": (sum(sh) / len(sh)) if sh else 0.5,
    }

def grp_list(bkts):
    out = []
    for g, b in bkts.items():
        km = KM(b["km"])
        out.append({"group": g, "n_all_2leg": b["n_all"], "n_market_ended": b["n_mkt"], "n_identity_verified": b["n_ver"],
                    "freq_per_day_market": (b["n_mkt"] / arb_span) if arb_span > 0 else 0.0,
                    "roi_pct_market": qsum(b["rm"]), "lifespan_ended_sec": qsum(b["de"]), "lockup_hours": qsum(b["lk"]),
                    "survival_at_6s": km.supported_at(6.0),
                    "survival_at_12s": km.supported_at(12.0),
                    "pilot_attempts_n": b["pa"], "pilot_completed_n": b["pc"],
                    "pilot_odds_dropped_n": b["po"], "pilot_technical_n": b["pt"], "pilot_guard_n": b["pg"]})
    out.sort(key=lambda x: (-x["n_all_2leg"], x["group"]))
    return out

for modes in directed.values():
    for mode, bucket in modes.items():
        for group in (bucket, *bucket["by_market"].values()):
            vals = sorted(group.pop("times", []))
            group["elapsed_sec"] = {"n": len(vals), **{f"p{q}": linq(vals, q / 100) if vals else None for q in (50, 95, 99)}}
            if mode == "DRY_RUN":
                group["prep_completion"] = wilson(group.get("dry_run_complete", 0), group.get("finished", 0))
cnt = Counter(o["category"] for o in outs if o["category"] != "running")
dry = Counter(o["category"] for o in outs if o["mode"] == "DRY_RUN" and o["category"] != "running")
tot_o = sum(dry.values()); done_o = dry["success"]; elig_o = done_o + dry["technical"]
snap = {
    "extracted_at_utc": datetime.now(timezone.utc).isoformat(),
    "source_mode": CFG.get("source_mode", "proxmox2_ssh_ro"),
    "arb_history_span_days": arb_span, "pilot_attempts_span_days": pil_span,
    "filter_funnel": {
        "total_inspector_episodes": int(funnel["total_inspector_episodes"]),
        "two_book_sk_episodes": int(funnel["two_book_sk_episodes"]),
        "strict_2leg_sk_episodes": int(funnel["strict_2leg_sk_episodes"]),
        "market_ended": int(funnel["market_ended"]),
        "native_price_offer_lost": int(funnel["native_price_offer_lost"]),
        "hazard_stress_pairs": sum(p["cond_survive_leg2_gap"] is None for p in pstats.values()),
        "right_censored": int(funnel["right_censored"]),
        "km_excluded": int(funnel["km_excluded"]),
        "feed_gap": int(funnel["feed_gap"]),
        "instant_rejected_or_stale": int(funnel["instant_rejected_or_stale"]),
        "other_ended": int(funnel["other_ended"]),
        "identity_verified_2leg": int(funnel["identity_verified_2leg"]),
        "was_verified_2leg": int(funnel["was_verified_2leg"]),
        "publication_verified_2leg": int(funnel["publication_verified_2leg"]),
        "settlement_verified_2leg": int(funnel["settlement_verified_2leg"]),
        "by_origin": dict(by_origin.most_common()), "by_end_kind": dict(by_end_kind.most_common()), "by_state": dict(by_state.most_common()),
    },
    "scanner_crosscheck": {"total_scanner_episodes": sc_tot, "two_book_sk_episodes": sc_tb, "strict_2leg_sk_episodes": sc_2l,
                           "market_ended": sc_end, "right_censored": sc_cen, "median_dur_ended_sec": qsum(sc_durs)["p50"],
                           "median_first_profit_pct": qsum(sc_rois)["p50"], "note": "Excluded from inspector funnel to prevent double-counting."},
    "seen_jsonl_crosscheck": seen,
    "bookmaker_windows": bw, "bookmaker_latencies": blat, "pair_stats": pstats,
    "sport_stats": grp_list(sb), "market_family_stats": grp_list(mb),
    "failure_breakdown": {
        "by_direction": directed,
        "summary": {"total": sum(cnt.values()), "dry_run_attempts": tot_o,
                    "by_category": {k: cnt[k] for k in ("success", "hedged", "market", "guard", "technical", "access")},
                    "dry_run_complete": cnt["success"], "hedged": cnt["hedged"],
                    "completed": done_o, "completion_pct": round(100.0 * done_o / tot_o, 1) if tot_o else None,
                    "reliability_eligible": elig_o, "technical_reliability_pct": round(100.0 * done_o / elig_o, 1) if elig_o else None},
        "excluded_non_sk_attempts": excl,
        "by_code": dict(by_code.most_common()),
        "top_sanitized_reasons": [{"reason": rs, "count": ct} for rs, ct in top_rs.most_common(20)],
        "by_bookmaker": {b: dict(sorted(by_bk_cat[b].items())) for b in SK_BOOKS},
        "by_pair": {pkey(p): dict(sorted(by_p_cat[p].items())) for p in SK_PAIRS if by_p_cat[p]},
    },
    "pilot_skips_summary": {"total_skips": sk_tot, "by_reason_code": dict(sk_rs.most_common()), "by_sport": dict(sk_sp.most_common()),
                            "by_market_family": dict(sk_mf.most_common()), "by_mode": dict(sk_md.most_common()), "roi_pct": qsum(sk_rois)},
    "global_waterfall_ms": gwf,
}
print(json.dumps(snap, ensure_ascii=False))
'''
# Embed only fixed local constants. No SQL comes from the caller or database.
_REMOTE_EXTRACT_SCRIPT = (
    _REMOTE_EXTRACT_SCRIPT.replace("__EPISODE_SELECT_SQL__", repr(_EPISODE_SELECT_SQL))
    .replace("__NATIVE_EXIT_SQL__", repr(_NATIVE_EXIT_SQL))
    .replace("__NATIVE_EPISODE_COLUMNS__", repr(_NATIVE_EPISODE_COLUMNS))
    .replace("__TRANSITION_COLUMNS__", repr(_TRANSITION_COLUMNS))
    .replace("__STRESS_HAZARD__", repr(_STRESS_HAZARD_PER_SEC))
)


def _remote_config(
    *,
    arb_history_db: str,
    pilot_state_db: str,
    seen_jsonl: str | None,
    submit_latency_sec: float,
    recheck_submit_sec: float,
    cancel_latency_sec: float,
    source_mode: str = "proxmox2_ssh_ro",
) -> dict[str, Any]:
    return {
        "arb_history_db": str(arb_history_db),
        "pilot_state_db": str(pilot_state_db),
        "seen_jsonl": str(seen_jsonl) if seen_jsonl else None,
        "sk_bookmakers": list(SK_BOOKMAKERS),
        "sk_pairs": [list(pair) for pair in SK_PAIRS_15],
        "price_loss": list(_PRICE_LOSS),
        "feed_gap": list(_FEED_GAP),
        "sport_match_duration_hours": dict(SPORT_MATCH_DURATION_HOURS),
        "settlement_lag_hours": float(DEFAULT_SETTLEMENT_LAG_HOURS),
        "low_sample_threshold": int(LOW_SAMPLE_THRESHOLD),
        "roi_threshold_keys": list(ROI_THRESHOLD_KEYS),
        "latency_stages": list(DEFAULT_LATENCY_STAGES),
        "submit_latency_sec": float(submit_latency_sec),
        "recheck_submit_sec": float(recheck_submit_sec),
        "cancel_latency_sec": float(cancel_latency_sec),
        "default_quote_age_sec": float(DEFAULT_QUOTE_AGE_AT_DETECT_SEC),
        "source_mode": source_mode,
    }


def extract_from_proxmox2(
    host: str = "proxmox2",
    *,
    arb_history_db: str = "/var/lib/surebet-server/arb-history/arb_history.sqlite3",
    pilot_state_db: str = "/var/lib/surebet-server/inspector/pilot/pilot_state.sqlite3",
    seen_jsonl: str = "/var/lib/surebet-server/scanner/surebets_seen.jsonl",
    submit_latency_sec: float = DEFAULT_SUBMIT_LATENCY_SEC,
    recheck_submit_sec: float = DEFAULT_RECHECK_SUBMIT_SEC,
    cancel_latency_sec: float = DEFAULT_CANCEL_LATENCY_SEC,
    timeout_sec: int = 120,
) -> TelemetrySnapshot:
    """Execute read-only aggregation over SSH and return a zero-PII ``TelemetrySnapshot``."""
    cfg_json = json.dumps(
        _remote_config(
            arb_history_db=arb_history_db,
            pilot_state_db=pilot_state_db,
            seen_jsonl=seen_jsonl,
            submit_latency_sec=submit_latency_sec,
            recheck_submit_sec=recheck_submit_sec,
            cancel_latency_sec=cancel_latency_sec,
            source_mode="proxmox2_ssh_ro",
        ),
        separators=(",", ":"),
    )
    import shlex

    remote_cmd = f"python3 - {shlex.quote(cfg_json)}"
    proc = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", host, remote_cmd],
        input=_REMOTE_EXTRACT_SCRIPT,
        text=True,
        capture_output=True,
        timeout=timeout_sec,
        check=False,
    )
    if proc.returncode != 0:
        err_safe = _sanitize_reason(proc.stderr or f"ssh exit {proc.returncode}")
        raise RuntimeError(f"extract_from_proxmox2 failed (rc={proc.returncode}): {err_safe}")
    stdout = proc.stdout.strip()
    if not stdout:
        raise RuntimeError("extract_from_proxmox2 returned empty stdout")
    require_zero_pii_text(stdout, context="extract_from_proxmox2.stdout")
    payload = json.loads(stdout)
    return TelemetrySnapshot.from_dict(payload)


# ---------------------------------------------------------------------------
# Persistence Helpers
# ---------------------------------------------------------------------------

def save_snapshot_json(snapshot: TelemetrySnapshot, path: Path) -> None:
    """Validate zero-PII and atomically write ``TelemetrySnapshot`` JSON."""
    payload = json.dumps(snapshot.to_dict(), indent=2, ensure_ascii=False)
    require_zero_pii_text(payload, context=f"save_snapshot_json({Path(path).name})")
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(payload + "\n", encoding="utf-8")
    os.replace(tmp, target)


def load_snapshot_json(path: Path) -> TelemetrySnapshot:
    """Read, validate zero-PII, and deserialize a ``TelemetrySnapshot`` JSON file."""
    target = Path(path)
    raw = target.read_text(encoding="utf-8")
    require_zero_pii_text(raw, context=f"load_snapshot_json({target.name})")
    return TelemetrySnapshot.from_dict(json.loads(raw))


__all__ = [
    "KaplanMeierCurve",
    "extract_from_local_sqlite",
    "extract_from_proxmox2",
    "fit_lognormal_sec",
    "load_snapshot_json",
    "normalize_market_family",
    "save_snapshot_json",
    "summarize_quantiles",
    "wilson_ci",
]
