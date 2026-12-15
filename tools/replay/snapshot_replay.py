"""Strictly read-only anonymized replay of real `arb_history.sqlite3` snapshots.

Reads historical PREMATCH arbitrage episodes from a local SQLite snapshot using
strictly read-only URI mode (`?mode=ro&immutable=1` for closed snapshots so SQLite
NEVER creates `-wal`/`-shm`/`-journal` sidecars beside the file, or `?mode=ro` when
an active non-empty WAL already exists) plus `PRAGMA query_only = ON`.

All raw event, team, league, fixture, market/selection ID, run, reason, and file-path
identifiers are deterministically anonymized before entering the simulator or outputs.
Unknown/unclassified markets are NEVER promoted into arbitrage ("Collect all, classify few").
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import sqlite3
import statistics
import urllib.parse
import zlib
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from surebet.arbitrage import allocation_presentation, required_outcomes
from surebet.markets import parse as parse_market

from .market_stream import BookmakerProfile, EpisodeSpec, build_bookmaker_profiles
from .r16_bridge import (
    BRATISLAVA_TZ,
    CANONICAL_BOOK_SLUGS,
    Event,
    Quote,
    book_family,
    build_validated_policy,
    load_assisted_storno_rules,
    pair_storno_risk,
)

DEFAULT_LOW_SAMPLE_THRESHOLD = 20
DEFAULT_MAX_EPISODES = 2000

SNAPSHOT_SIMULATION_DISCLAIMER = (
    "CALIBRATED OFFLINE SIMULATION (ANONYMIZED SNAPSHOT REPLAY) — NOT A LIVE FINANCIAL GUARANTEE. "
    "This simulator replays anonymized historical prematch episodes from a local read-only "
    "arb_history snapshot through the real surebet-scanner R16 policy, whole-euro allocation, "
    "storno ordering, freshness, and same-direction modules using calibrated drift/rejection/storno "
    "assumptions. It NEVER contacts live bookmakers or mutates the snapshot database, and it cannot "
    "predict whether a real bookmaker will accept, limit, or cancel any live bet."
)

# Canonical R16 bookmaker name normalization (display names, slugs, and common aliases)
_BOOKMAKER_ALIASES: dict[str, str] = {
    **{k.lower(): v for k, v in CANONICAL_BOOK_SLUGS.items()},
    **{v.lower(): v for v in CANONICAL_BOOK_SLUGS.values()},
    "fortuna": "FortunaSK",
    "fortunask": "FortunaSK",
    "nike": "NikeSK",
    "niké": "NikeSK",
    "nikesk": "NikeSK",
    "tipos": "Tipos",
    "tipossk": "Tipos",
    "synottip": "Synottip",
    "synottipsk": "Synottip",
    "stake": "Stake",
    "tipsport": "TipsportSK",
    "tipsportsk": "TipsportSK",
    "monacobet": "MonacoBetSK",
    "monacobetsk": "MonacoBetSK",
}

_SAFE_SPORTS: frozenset[str] = frozenset(
    {
        "soccer",
        "football",
        "basketball",
        "tennis",
        "hockey",
        "icehockey",
        "handball",
        "volleyball",
        "tabletennis",
        "esports",
        "baseball",
        "rugby",
        "futsal",
        "floorball",
        "americanfootball",
        "cricket",
        "mma",
        "boxing",
        "darts",
        "snooker",
        "badminton",
    }
)


@dataclass
class SnapshotLoadResult:
    available: bool
    schema_ok: bool
    episodes: list[EpisodeSpec]
    snapshot_fingerprint: str
    span_days: int
    latest_episode_at: float | None
    snapshot_stats: dict[str, Any]
    error: str | None = None


def anonymize_token(raw: Any, namespace: str, salt: str, length: int = 10) -> str:
    """Deterministic one-way SHA-256 anonymization token (never leaks raw strings)."""
    text = "" if raw is None else str(raw)
    digest = hashlib.sha256(f"{salt}|{namespace}|{text}".encode("utf-8")).hexdigest()
    return digest[:length]


def normalize_bookmaker(raw: Any) -> str | None:
    """Map bookmaker display/slug/alias to canonical R16 display name, or None if unsupported."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().lower()
    if not cleaned:
        return None
    return _BOOKMAKER_ALIASES.get(cleaned)


def _normalize_sport(raw: Any) -> str:
    if not isinstance(raw, str):
        return "other"
    s = raw.strip().lower().replace("-", "").replace("_", "").replace(" ", "")
    if s == "football":
        return "soccer"
    if s == "icehockey":
        return "hockey"
    return s if s in _SAFE_SPORTS else "other"


def _safe_float(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def _decode_blob(data: Any) -> dict[str, Any]:
    if data is None:
        return {}
    try:
        raw = zlib.decompress(data) if isinstance(data, (bytes, bytearray)) else data
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def open_readonly_snapshot(path: str | Path) -> sqlite3.Connection:
    """Open SQLite snapshot STRICTLY read-only with zero sidecar creation on closed files.

    Uses `?mode=ro&immutable=1` whenever no non-empty `-wal` or `-journal` exists beside the
    snapshot DB (preventing SQLite from creating `-wal`/`-shm` files on WAL-mode files, even
    in writable directories or on `chmod 0444` files), and `?mode=ro` when a non-empty active
    WAL/journal is already present. Always sets `PRAGMA query_only = ON`.
    """
    abs_path = os.path.abspath(str(path))
    if not os.path.isfile(abs_path):
        raise FileNotFoundError("Snapshot database file not found.")
    has_active_wal = (
        os.path.exists(abs_path + "-wal") and os.path.getsize(abs_path + "-wal") > 0
    ) or (
        os.path.exists(abs_path + "-journal") and os.path.getsize(abs_path + "-journal") > 0
    )
    quoted = urllib.parse.quote(abs_path, safe="/:")
    uri = f"file:{quoted}?mode=ro" if has_active_wal else f"file:{quoted}?mode=ro&immutable=1"
    con = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5.0)
    try:
        con.execute("PRAGMA query_only = ON")
        if has_active_wal:
            con.execute("PRAGMA busy_timeout = 5000")
    except Exception:
        con.close()
        raise
    return con


def _semantics_for_market(market_key: str, outcomes: tuple[str, ...]) -> dict[str, Any]:
    mk = parse_market(market_key)
    fam = mk.family
    if fam == "h2h":
        sem_fam = "winner"
    elif fam == "ah":
        sem_fam = "handicap"
    elif fam == "eh":
        sem_fam = "handicap"
    elif fam == "dc":
        sem_fam = "double_chance"
    elif fam == "dnb":
        sem_fam = "draw_no_bet"
    else:
        sem_fam = fam
    return {
        "family": sem_fam,
        "way": len(outcomes),
        "period": mk.period or "match",
        "scope": "regulation" if mk.period in ("regtime", "half1", "half2") else "match",
        "unit": mk.unit or None,
        "line": mk.line,
        "side": mk.side or None,
        "parts": [],
    }


def _resolve_canonical_market(
    raw_market: str,
    sport: str,
    outcomes: tuple[str, ...],
    legs_for_check: list[dict[str, Any]],
) -> str | None:
    """Resolve canonical classified market key without promoting unclassified markets.

    Strict 'Collect all, classify few' invariant: unknown/unclassified markets return None.
    """
    cand = (raw_market or "").strip()
    if cand.lower() == "1x2" and set(outcomes) == {"home", "draw", "away"}:
        cand = "h2h"
    if not cand:
        return None
    quote_map = {o: [Quote("FortunaSK", 2.0)] for o in outcomes}
    req = required_outcomes(cand, quote_map)
    if req is None or set(req) != set(outcomes):
        return None
    pres = allocation_presentation(
        legs_for_check,
        None,
        market=cand,
        sport=sport if sport != "other" else None,
        settlement="verified",
        klass="confirmed",
    )
    if not isinstance(pres, dict) or pres.get("valid") is not True or pres.get("payout_basis") == "legs_only":
        return None
    return cand


def _snapshot_empty_stats() -> dict[str, Any]:
    return {
        "raw_episodes_total": 0,
        "replayed_episodes_n": 0,
        "excluded": {"shadow_B": 0, "live": 0, "other_lane": 0},
        "skipped": {},
        "roi": {"n": 0, "avg_pct": None, "median_pct": None},
        "pairs_most": None,
        "pairs_top5": [],
        "end_kinds": {},
        "revalidation": {"episodes_with_any": 0, "latest_status": {}},
    }


def load_anonymized_snapshot(
    db_path: str | Path,
    *,
    seed: int = 20261215,
    max_episodes: int = DEFAULT_MAX_EPISODES,
    profiles: dict[str, BookmakerProfile] | None = None,
) -> SnapshotLoadResult:
    """Read, filter, validate, and anonymize PREMATCH episodes from an `arb_history.sqlite3` snapshot."""
    profs = profiles or build_bookmaker_profiles()
    salt = f"shadow-replay-anon-v1:{seed}"
    rng = random.Random(seed ^ 0x5A17D8)
    stats = _snapshot_empty_stats()

    try:
        con = open_readonly_snapshot(db_path)
    except (FileNotFoundError, OSError, sqlite3.Error) as exc:
        return SnapshotLoadResult(
            available=False,
            schema_ok=False,
            episodes=[],
            snapshot_fingerprint="unavailable",
            span_days=0,
            latest_episode_at=None,
            snapshot_stats=stats,
            error=type(exc).__name__,
        )

    try:
        tables = {
            r[0]
            for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        if "episodes" not in tables:
            return SnapshotLoadResult(
                available=False,
                schema_ok=False,
                episodes=[],
                snapshot_fingerprint="missing_episodes_table",
                span_days=0,
                latest_episode_at=None,
                snapshot_stats=stats,
                error="missing_episodes_table",
            )
        ep_cols = {r[1] for r in con.execute("PRAGMA table_info(episodes)").fetchall()}
        required_cols = {"id", "lane", "since", "last", "first_data"}
        if not required_cols.issubset(ep_cols):
            return SnapshotLoadResult(
                available=False,
                schema_ok=False,
                episodes=[],
                snapshot_fingerprint="incompatible_schema",
                span_days=0,
                latest_episode_at=None,
                snapshot_stats=stats,
                error="incompatible_schema",
            )

        has_live_col = "live" in ep_cols
        base_where = "(lane = 'A' OR lane = 'scanner')" + (
            " AND (live IS NULL OR live = 0)" if has_live_col else ""
        )

        def _count(sql: str) -> int:
            row = con.execute(sql).fetchone()
            return int(row[0]) if row and row[0] is not None else 0

        stats["excluded"] = {
            "shadow_B": _count("SELECT COUNT(*) FROM episodes WHERE lane = 'B'"),
            "live": _count("SELECT COUNT(*) FROM episodes WHERE live = 1 AND (lane = 'A' OR lane = 'scanner')")
            if has_live_col
            else 0,
            "other_lane": _count(
                "SELECT COUNT(*) FROM episodes WHERE NOT (lane = 'A' OR lane = 'scanner') AND lane != 'B'"
            ),
        }
        raw_total = _count(f"SELECT COUNT(*) FROM episodes WHERE {base_where}")
        stats["raw_episodes_total"] = raw_total

        if "end_kind" in ep_cols:
            stats["end_kinds"] = {
                str(r[0]): int(r[1])
                for r in con.execute(
                    f"SELECT end_kind, COUNT(*) FROM episodes WHERE {base_where} "
                    "AND end_kind IS NOT NULL GROUP BY end_kind ORDER BY end_kind"
                ).fetchall()
            }

        # Select only columns that exist in this snapshot schema
        opt_cols = [
            "id",
            "producer",
            "lane",
            "group_key",
            "since",
            "last",
            "ended",
            "state",
            "first_profit",
            "profit",
            "best",
            "sport",
            "books",
            "first_data",
            "latest_data",
            "end_kind",
            "end_cause",
            "identity_verified",
        ]
        sel_cols = [c for c in opt_cols if c in ep_cols]
        sql = f"SELECT {', '.join(sel_cols)} FROM episodes WHERE {base_where} ORDER BY since ASC, id ASC"
        params: tuple[Any, ...] = ()
        if max_episodes and max_episodes > 0:
            sql += " LIMIT ?"
            params = (int(max_episodes),)
        rows = con.execute(sql, params).fetchall()

        reval_by_ep: dict[int, tuple[str, float | None]] = {}
        if "transitions" in tables and rows:
            tr_cols = {r[1] for r in con.execute("PRAGMA table_info(transitions)").fetchall()}
            if {"episode_id", "reval_status", "reval_profit", "at", "id"}.issubset(tr_cols):
                tr_rows = con.execute(
                    "SELECT t.episode_id, t.reval_status, t.reval_profit FROM ("
                    "  SELECT t2.episode_id, t2.reval_status, t2.reval_profit, "
                    "    ROW_NUMBER() OVER (PARTITION BY t2.episode_id ORDER BY t2.at DESC, t2.id DESC) AS rn "
                    "  FROM transitions t2 JOIN episodes e ON e.id = t2.episode_id "
                    f"  WHERE {base_where.replace('lane', 'e.lane').replace('live', 'e.live')} "
                    "    AND t2.reval_status IS NOT NULL AND t2.reval_status != 'detected'"
                    ") t WHERE t.rn = 1"
                ).fetchall()
                status_counts: Counter[str] = Counter()
                for eid, rst, rprof in tr_rows:
                    st_str = str(rst)
                    reval_by_ep[int(eid)] = (st_str, _safe_float(rprof))
                    status_counts[st_str] += 1
                stats["revalidation"] = {
                    "episodes_with_any": int(sum(status_counts.values())),
                    "latest_status": dict(sorted(status_counts.items())),
                }
    except sqlite3.Error as exc:
        return SnapshotLoadResult(
            available=False,
            schema_ok=False,
            episodes=[],
            snapshot_fingerprint="sqlite_error",
            span_days=0,
            latest_episode_at=None,
            snapshot_stats=stats,
            error=type(exc).__name__,
        )
    finally:
        con.close()

    skipped: Counter[str] = Counter()
    if max_episodes and max_episodes > 0 and raw_total > len(rows):
        skipped["truncated_by_limit"] = raw_total - len(rows)

    episodes: list[EpisodeSpec] = []
    roi_samples: list[float] = []
    pair_roi_map: dict[str, list[float]] = defaultdict(list)
    pair_ep_counts: Counter[str] = Counter()
    fp_hasher = hashlib.sha256()
    seen_event_ids: set[str] = set()
    first_day_date = None
    latest_ts: float | None = None

    col_idx = {name: idx for idx, name in enumerate(sel_cols)}

    def _get(r: tuple[Any, ...], name: str, default: Any = None) -> Any:
        i = col_idx.get(name)
        return r[i] if i is not None else default

    for row_pos, r in enumerate(rows, start=1):
        ep_db_id = int(_get(r, "id", row_pos))
        since_val = _safe_float(_get(r, "since"))
        last_val = _safe_float(_get(r, "last"))
        if since_val is None or since_val <= 0:
            skipped["invalid_timestamp"] += 1
            continue
        if last_val is None or last_val < since_val:
            last_val = since_val

        end_kind = _get(r, "end_kind")
        end_cause = _get(r, "end_cause")
        id_ver_col = _get(r, "identity_verified")

        first_rec = _decode_blob(_get(r, "first_data"))
        latest_rec = _decode_blob(_get(r, "latest_data"))
        rec = first_rec if first_rec.get("legs") else latest_rec
        if not rec:
            skipped["unreadable_snapshot_blob"] += 1
            continue

        # Exclude explicitly rejected/incompatible records (never treat invalid matches as arbs)
        if (
            id_ver_col == 0
            or rec.get("identity_verified") is False
            or rec.get("settlement") == "incompatible"
            or rec.get("settlement_status") == "incompatible"
            or end_cause == "operator_incorrect_match"
        ):
            skipped["identity_or_settlement_rejected"] += 1
            continue

        raw_legs = rec.get("legs")
        if not isinstance(raw_legs, list) or len(raw_legs) < 2:
            skipped["invalid_legs_or_prices"] += 1
            continue

        parsed_legs: list[dict[str, Any]] = []
        unsupported_bk = False
        bad_leg = False
        seen_outcomes: set[str] = set()
        for leg in raw_legs:
            if not isinstance(leg, dict):
                bad_leg = True
                break
            bk = normalize_bookmaker(leg.get("bookmaker"))
            if bk is None or bk not in profs:
                unsupported_bk = True
                break
            price = _safe_float(leg.get("price"))
            outcome = str(leg.get("outcome") or "").strip()
            if price is None or price <= 1.0 or not outcome or outcome in seen_outcomes:
                bad_leg = True
                break
            seen_outcomes.add(outcome)
            leg_upd = _safe_float(leg.get("updated"))
            parsed_legs.append(
                {
                    "bookmaker": bk,
                    "outcome": outcome,
                    "price": round(price, 4),
                    "updated": leg_upd,
                    "raw_fixture": leg.get("fixture"),
                    "raw_market_id": leg.get("market_id"),
                    "raw_selection_id": leg.get("selection_id"),
                }
            )
        if unsupported_bk:
            skipped["unsupported_bookmaker"] += 1
            continue
        if bad_leg or len(parsed_legs) < 2:
            skipped["invalid_legs_or_prices"] += 1
            continue

        inv_sum = sum(1.0 / l["price"] for l in parsed_legs)
        if inv_sum >= 1.0 or inv_sum <= 0.0:
            skipped["non_arbitrage_prices"] += 1
            continue
        implied_roi_pct = ((1.0 / inv_sum) - 1.0) * 100.0

        ev_obj = rec.get("event") if isinstance(rec.get("event"), dict) else {}
        sport = _normalize_sport(ev_obj.get("sport") or rec.get("sport") or _get(r, "sport"))
        outcomes = tuple(l["outcome"] for l in parsed_legs)
        raw_market = str(
            rec.get("market_key") or rec.get("canonical_market") or rec.get("market") or ""
        ).strip()
        check_legs = [
            {"bookmaker": l["bookmaker"], "outcome": l["outcome"], "price": l["price"], "stake": 10.0}
            for l in parsed_legs
        ]
        market_key = _resolve_canonical_market(raw_market, sport, outcomes, check_legs)
        if market_key is None:
            skipped["unsupported_market"] += 1
            continue

        # Deterministic anonymization preserving event identity for same_direction_opposite checks
        raw_ev_id = ev_obj.get("id")
        if raw_ev_id:
            ev_identity_src = f"id:{raw_ev_id}"
        else:
            ev_identity_src = "|".join(
                str(x or "")
                for x in (
                    sport,
                    ev_obj.get("home") or rec.get("home"),
                    ev_obj.get("away") or rec.get("away"),
                    ev_obj.get("start") or rec.get("start"),
                )
            )
        anon_ev_hash = anonymize_token(ev_identity_src, "event", salt, length=12)
        event_id = f"anon-ev-{anon_ev_hash}"
        is_repeat = event_id in seen_event_ids
        seen_event_ids.add(event_id)

        home = f"TeamH_{anonymize_token(ev_obj.get('home') or rec.get('home') or ep_db_id, 'home', salt, 8)}"
        away = f"TeamA_{anonymize_token(ev_obj.get('away') or rec.get('away') or ep_db_id, 'away', salt, 8)}"
        if home == away:
            away = away + "_B"
        league = f"League_{anonymize_token(ev_obj.get('league') or rec.get('league') or sport, 'league', salt, 8)}"

        kickoff_raw = _safe_float(ev_obj.get("start") or rec.get("start"))
        if kickoff_raw is not None and kickoff_raw > since_val + 60.0:
            kickoff_ts = kickoff_raw
        else:
            kickoff_ts = since_val + 7200.0

        det_local = datetime.fromtimestamp(since_val, tz=BRATISLAVA_TZ).date()
        if first_day_date is None:
            first_day_date = det_local
        day_index = max(0, (det_local - first_day_date).days)
        latest_ts = since_val if latest_ts is None else max(latest_ts, since_val)

        # De-vigged proportional implied fair probabilities
        fair_probs = {l["outcome"]: (1.0 / l["price"]) / inv_sum for l in parsed_legs}
        # Deterministic soft-leg assignment biased toward softer bookmaker profile
        soft_leg = min(
            parsed_legs,
            key=lambda l: (
                profs[l["bookmaker"]].drift_speed_mult,
                anonymize_token(f"{ep_db_id}:{l['bookmaker']}:{l['outcome']}", "soft", salt, 8),
            ),
        )

        if implied_roi_pct >= 20.0:
            roi_regime = "anomaly_20_plus"
        elif implied_roi_pct >= 10.0:
            roi_regime = "high_10_20"
        else:
            roi_regime = "normal"

        # Anchor drift lifetime tau to observed archive episode lifetime when available
        obs_life_s = max(0.0, last_val - since_val)
        if roi_regime == "anomaly_20_plus":
            prior_tau = 4.2
        elif roi_regime == "high_10_20":
            prior_tau = 8.0
        else:
            prior_tau = 24.0 / (1.0 + 0.35 * max(0.0, implied_roi_pct - 1.0))
        if end_kind in ("ended", "expired") and obs_life_s > 0.0:
            base_tau = max(2.5, min(60.0, 0.5 * obs_life_s + 0.5 * prior_tau))
        else:
            base_tau = max(2.5, min(60.0, prior_tau))

        sem = _semantics_for_market(market_key, outcomes)
        start_dt = datetime.fromtimestamp(kickoff_ts, tz=timezone.utc)
        ev = Event(event_id, sport, league, home, away, start_dt, live=False)
        leg_meta: dict[tuple[str, str], dict[str, Any]] = {}

        for l in parsed_legs:
            bk = l["bookmaker"]
            prof = profs[bk]
            upd_ts = l["updated"]
            if upd_ts is None or upd_ts > since_val or (since_val - upd_ts) > 290.0:
                age_s = min(90.0, max(1.0, rng.expovariate(1.0 / prof.refresh_age_mean_s)))
                if roi_regime == "anomaly_20_plus":
                    age_s = min(180.0, max(16.0, age_s * 1.5))
                upd_ts = since_val - age_s
            bk_slug = bk.lower()
            fx_tok = anonymize_token(l["raw_fixture"] or f"{event_id}:{bk}", "fixture", salt, 10)
            mk_tok = anonymize_token(l["raw_market_id"] or f"{event_id}:{market_key}:{bk}", "market", salt, 10)
            sl_tok = anonymize_token(l["raw_selection_id"] or f"{event_id}:{l['outcome']}:{bk}", "sel", salt, 8)
            fid = f"anon-fx-{bk_slug}-{fx_tok}"
            mid = f"anon-mkt-{bk_slug}-{mk_tok}"
            sid = f"anon-sel-{sl_tok}"
            meta = {
                "bookmaker": bk,
                "family": book_family(bk),
                "source": prof.source,
                "fixture": fid,
                "market_id": mid,
                "selection_id": sid,
                "type_id": f"anon_{market_key}",
                "event_name": f"{home} - {away}",
                "market_name": market_key,
                "selection_name": l["outcome"],
                "outcome": l["outcome"],
                "semantics": dict(sem),
            }
            leg_meta[(l["outcome"], bk)] = meta
            ev.add_quote(
                market_key,
                l["outcome"],
                Quote(
                    bookmaker=bk,
                    price=float(l["price"]),
                    updated=float(upd_ts),
                    expires=float(upd_ts) + 300.0,
                    ref=fid,
                    trace=f"{prof.source}|{mid}|{sid}",
                ),
            )

        ep_id = f"snap-ep-{len(episodes) + 1:05d}"
        episodes.append(
            EpisodeSpec(
                episode_id=ep_id,
                day_index=day_index,
                detected_at=since_val,
                kickoff_at=kickoff_ts,
                event_id=event_id,
                sport=sport,
                league=league,
                home=home,
                away=away,
                market=market_key,
                outcomes=outcomes,
                semantics=sem,
                event=ev,
                nominal_roi_target_pct=round(implied_roi_pct, 3),
                roi_regime=roi_regime,
                fair_probs=fair_probs,
                soft_outcome=soft_leg["outcome"],
                soft_bookmaker=soft_leg["bookmaker"],
                has_duplicate_top=False,
                is_repeat_event=is_repeat,
                base_drift_tau_s=round(base_tau, 3),
                leg_native_meta=leg_meta,
            )
        )

        rec_roi = _safe_float(_get(r, "profit"))
        roi_val = rec_roi if rec_roi is not None else implied_roi_pct
        roi_samples.append(roi_val)
        if len(parsed_legs) == 2:
            p_label = " × ".join(sorted(l["bookmaker"] for l in parsed_legs))
            pair_ep_counts[p_label] += 1
            pair_roi_map[p_label].append(roi_val)

        fp_hasher.update(
            json.dumps(
                [
                    round(since_val, 3),
                    sport,
                    market_key,
                    sorted((l["bookmaker"], l["outcome"], l["price"]) for l in parsed_legs),
                ],
                separators=(",", ":"),
            ).encode("utf-8")
        )

    episodes.sort(key=lambda e: (e.detected_at, e.episode_id))
    span_days = (max(e.day_index for e in episodes) + 1) if episodes else 0

    stats["replayed_episodes_n"] = len(episodes)
    stats["skipped"] = dict(sorted(skipped.items()))
    if roi_samples:
        stats["roi"] = {
            "n": len(roi_samples),
            "avg_pct": round(statistics.fmean(roi_samples), 4),
            "median_pct": round(statistics.median(roi_samples), 4),
        }
    pair_rows = [
        {
            "pair": p,
            "episodes": int(cnt),
            "n": len(pair_roi_map[p]),
            "avg_roi_pct": round(statistics.fmean(pair_roi_map[p]), 4) if pair_roi_map[p] else None,
        }
        for p, cnt in sorted(pair_ep_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    if pair_rows:
        stats["pairs_most"] = pair_rows[0]
        stats["pairs_top5"] = pair_rows[:5]

    fingerprint = fp_hasher.hexdigest()[:16] if episodes else "empty_snapshot"
    return SnapshotLoadResult(
        available=True,
        schema_ok=True,
        episodes=episodes,
        snapshot_fingerprint=fingerprint,
        span_days=span_days,
        latest_episode_at=latest_ts,
        snapshot_stats=stats,
    )


def build_low_sample_info(
    sample_n: int,
    *,
    threshold: int = DEFAULT_LOW_SAMPLE_THRESHOLD,
    eligible_n: float | None = None,
) -> dict[str, Any]:
    """Compute honest sample-size & low-sample warning fields."""
    thr = max(1, int(threshold))
    n_int = max(0, int(round(sample_n)))
    elig_int = None if eligible_n is None else max(0, int(round(eligible_n)))
    low = n_int < thr or (elig_int is not None and elig_int < min(10, thr))
    if n_int == 0:
        msg: str | None = (
            f"LOW SAMPLE WARNING (n=0 < {thr}): no usable prematch episodes were available "
            "for offline shadow replay."
        )
    elif n_int < thr:
        msg = (
            f"LOW SAMPLE WARNING (n={n_int} < {thr}): small snapshot sample size; "
            "simulated ROI, P/L, and unhedged rates carry high variance."
        )
    elif elig_int is not None and elig_int < min(10, thr):
        msg = (
            f"LOW SAMPLE WARNING (n={n_int}, baseline eligible={elig_int}): few episodes "
            "passed policy gates under R16 defaults; treat sweep differences cautiously."
        )
    else:
        msg = None
    return {
        "n": n_int,
        "low_sample_threshold": thr,
        "low_sample_warning": low,
        "low_sample_message": msg,
    }


def _empty_run_summary(cfg: Any, n_seeds: int) -> dict[str, Any]:
    return {
        "label": cfg.label,
        "config": asdict(cfg),
        "n_seeds": n_seeds,
        "detected_per_run": 0.0,
        "eligible_per_run": 0.0,
        "leg1_accepted_per_run": 0.0,
        "filled_per_run": 0.0,
        "fill_rate_pct": 0.0,
        "nominal_roi_pct": 0.0,
        "realized_roi_pct": 0.0,
        "realized_roi_ci95_pct": 0.0,
        "expected_net_roi_pct": 0.0,
        "expected_net_roi_ci95_pct": 0.0,
        "roi_capture_ratio": 0.0,
        "turnover_eur_per_run": 0.0,
        "net_pnl_eur": 0.0,
        "net_pnl_ci95_eur": 0.0,
        "expected_net_pnl_eur": 0.0,
        "expected_net_pnl_ci95_eur": 0.0,
        "worst_drawdown_mean_eur": 0.0,
        "worst_drawdown_max_eur": 0.0,
        "storno_trigger_rate_pct": 0.0,
        "storno_success_rate_pct": 0.0,
        "phone_only_storno_rate_pct": 0.0,
        "phone_storno_incidents_per_run": 0.0,
        "no_storno_incidents_per_run": 0.0,
        "unhedged_exposure_rate_pct": 0.0,
        "unhedged_per_run": 0.0,
        "rescue_hedged_per_run": 0.0,
        "reval_fresh_enough_per_run": 0.0,
        "reval_network_called_per_run": 0.0,
        "reval_invalidated_per_run": 0.0,
        "high_roi_10_per_run": 0.0,
        "high_roi_20_review_per_run": 0.0,
        "duplicate_alt_triggered_per_run": 0.0,
        "duplicate_alt_resolved_per_run": 0.0,
        "alt_rescue_filled_per_run": 0.0,
        "policy_blocked_total_per_run": 0.0,
        "policy_blocked_counts": {},
        "by_pair_group": {},
        "by_pair": {},
        "seed0_cap_drop_events": [],
        "seed0_settlement_tiers": {},
    }


def run_snapshot_sweeps(
    db_path: str | Path,
    *,
    seed: int = 20261215,
    n_seeds: int = 3,
    max_episodes: int = DEFAULT_MAX_EPISODES,
    low_sample_threshold: int = DEFAULT_LOW_SAMPLE_THRESHOLD,
    fast: bool = False,
) -> dict[str, Any]:
    """Run all structured R16 sensitivity sweeps over an anonymized read-only snapshot DB."""
    # Deferred import avoids circular module import with shadow_sim
    from . import shadow_sim

    eff_seeds = max(1, min(int(n_seeds), 2) if fast else int(n_seeds))
    profiles = build_bookmaker_profiles()
    loaded = load_anonymized_snapshot(
        db_path,
        seed=seed,
        max_episodes=max_episodes,
        profiles=profiles,
    )

    seeds = [seed + i * 1009 for i in range(eff_seeds)]
    episodes = loaded.episodes
    streams = [(s, episodes) for s in seeds]

    cache: dict[tuple[Any, ...], dict[str, Any]] = {}
    step_a_cache: dict[tuple[int, float, float], list[dict[str, Any]]] = {}

    def _run_cached(cfg: shadow_sim.SimConfig) -> dict[str, Any]:
        if not episodes:
            return _empty_run_summary(cfg, eff_seeds)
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
        if key not in cache:
            res = shadow_sim.run_ensemble(streams, cfg, profiles=profiles, step_a_cache=step_a_cache)
            cache[key] = res
            return res
        cached = dict(cache[key])
        cached["label"] = cfg.label
        cached["config"] = asdict(cfg)
        return cached

    baseline = _run_cached(shadow_sim.SimConfig(label="r16_baseline"))

    # Sweep 1: Reaction Latency (guaranteed 2s / 5s / 10s / 15s + 20s)
    lat_grid = [2.0, 5.0, 10.0, 15.0, 20.0]
    latency_sweep = [
        _run_cached(shadow_sim.SimConfig(label=f"latency_{lat:g}s", reaction_latency_sec=lat))
        for lat in lat_grid
    ]
    latency_sweep_unlim = [
        _run_cached(
            shadow_sim.SimConfig(label=f"latency_unlim_{lat:g}s", reaction_latency_sec=lat, daily_limit=100)
        )
        for lat in lat_grid
    ]
    breakeven_r16 = shadow_sim._find_breakeven_latency(latency_sweep, "expected_net_roi_pct")
    breakeven_unlim = shadow_sim._find_breakeven_latency(latency_sweep_unlim, "expected_net_roi_pct")

    # Sweep 2: Storno ordering impact (storno-first vs baseline outcome order vs worst-first)
    storno_modes = [
        ("storno_ordered", "storno"),
        ("naive_outcome_order", "naive_outcome"),
        ("naive_worst_first", "naive_worst_first"),
    ]
    storno_sweep_r16 = [
        _run_cached(shadow_sim.SimConfig(label=f"r16_{lbl}", leg_ordering=mode))
        for lbl, mode in storno_modes
    ]
    storno_sweep_unlim = [
        _run_cached(shadow_sim.SimConfig(label=f"unlim_{lbl}", leg_ordering=mode, daily_limit=100))
        for lbl, mode in storno_modes
    ]

    # Sweep 3: Rejection x Cap Matrix (compact in fast/in-memory mode)
    reject_rates = [0.05, 0.15, 0.35] if fast else [0.05, 0.15, 0.25, 0.35]
    cap_regimes = ["none", "tipos_drop"] if fast else ["none", "tipos_drop", "severe"]
    reject_cap_matrix = [
        _run_cached(
            shadow_sim.SimConfig(
                label=f"rej_{int(round(rr * 100))}pct__cap_{cap_reg}",
                leg2_reject_rate=rr,
                cap_regime=cap_reg,
            )
        )
        for cap_reg in cap_regimes
        for rr in reject_rates
    ]

    # Sweep 4: Daily Cap & Spacing Sensitivity (Conservative 4/day, Balanced 8/day + 45m, etc.)
    policy_levers = [
        shadow_sim.SimConfig(label="baseline_25_15_d4_08_22_sp0_2leg"),
        shadow_sim.SimConfig(label="spacing_15m", daily_limit=4, spacing_min=15),
        shadow_sim.SimConfig(label="spacing_45m", daily_limit=4, spacing_min=45),
        shadow_sim.SimConfig(label="daily_limit_8", daily_limit=8, spacing_min=0),
        shadow_sim.SimConfig(label="spacing_45m_d8", daily_limit=8, spacing_min=45),
        shadow_sim.SimConfig(label="daily_limit_16", daily_limit=16, spacing_min=0),
        shadow_sim.SimConfig(label="stake_25_leg_15_dailycap_50", daily_cap_eur=50.0),
        shadow_sim.SimConfig(label="stake_25_leg_15_dailycap_100", daily_cap_eur=100.0),
        shadow_sim.SimConfig(label="two_plus_three_leg", two_only=False),
        shadow_sim.SimConfig(label="hours_24h_d8", start_hm="00:00", end_hm="23:59", daily_limit=8),
    ]
    policy_sweep = [_run_cached(c) for c in policy_levers]

    # Sweep 5: Pair-level realizable P/L & unhedged exposure (with double-no-online-storno flagging)
    unlim_baseline = storno_sweep_unlim[0]
    pair_ranking_r16 = shadow_sim._rank_two_leg_pairs(
        baseline["by_pair"], low_sample_threshold=low_sample_threshold
    )
    pair_ranking_unlim = shadow_sim._rank_two_leg_pairs(
        unlim_baseline["by_pair"], low_sample_threshold=low_sample_threshold
    )

    sample_n = len(episodes)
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

    latest_iso = (
        datetime.fromtimestamp(loaded.latest_episode_at, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if loaded.latest_episode_at is not None
        else None
    )

    return {
        "disclaimer": SNAPSHOT_SIMULATION_DISCLAIMER,
        "calibrated_simulation_disclaimer": SNAPSHOT_SIMULATION_DISCLAIMER,
        "anonymized": True,
        "is_simulated": True,
        "sample_summary": {
            "mode": "snapshot",
            "n": sample_n,
            "raw_episodes_total": loaded.snapshot_stats["raw_episodes_total"],
            "replayed_episodes_n": sample_n,
            "detected_n": baseline["detected_per_run"],
            "eligible_n": baseline["eligible_per_run"],
            "filled_n": baseline["filled_per_run"],
            "span_days": loaded.span_days,
            "n_seeds": eff_seeds,
            "low_sample_threshold": low_info["low_sample_threshold"],
            "low_sample_warning": low_info["low_sample_warning"],
            "low_sample_message": low_info["low_sample_message"],
        },
        "meta": {
            "mode": "snapshot",
            "snapshot_available": loaded.available and loaded.schema_ok,
            "snapshot_error": loaded.error,
            "snapshot_fingerprint": loaded.snapshot_fingerprint,
            "snapshot_latest_at": latest_iso,
            "max_episodes": int(max_episodes),
            "days": loaded.span_days,
            "base_seed": seed,
            "seeds": seeds,
            "n_seeds": eff_seeds,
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
            "source_mode": "anonymized_arb_history_snapshot",
            "bookmaker_profiles": {k: asdict(v) for k, v in profiles.items()},
            "assisted_storno_rules": load_assisted_storno_rules(),
            "cap_regimes": shadow_sim.CAP_REGIMES,
            "snapshot_real_arb_analytics": loaded.snapshot_stats,
            "stream_seed0_real_arb_analytics": {
                "episodes_total": loaded.snapshot_stats["replayed_episodes_n"],
                "roi": loaded.snapshot_stats["roi"],
                "pairs_most": loaded.snapshot_stats["pairs_most"],
                "pairs_top5": loaded.snapshot_stats["pairs_top5"],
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
                "rows": [_strip(r) for r in latency_sweep_unlim],
            },
            "storno_vs_naive_r16": [_strip(r, keep_groups=True) for r in storno_sweep_r16],
            "storno_vs_naive_unconstrained": [_strip(r, keep_groups=True) for r in storno_sweep_unlim],
            "rejection_x_cap_matrix": [_strip(r) for r in reject_cap_matrix],
            "policy_levers": [_strip(r) for r in policy_sweep],
            "pair_ranking_r16": pair_ranking_r16,
            "pair_ranking_unconstrained": pair_ranking_unlim,
        },
    }


__all__ = [
    "DEFAULT_LOW_SAMPLE_THRESHOLD",
    "DEFAULT_MAX_EPISODES",
    "SNAPSHOT_SIMULATION_DISCLAIMER",
    "SnapshotLoadResult",
    "anonymize_token",
    "build_low_sample_info",
    "load_anonymized_snapshot",
    "normalize_bookmaker",
    "open_readonly_snapshot",
    "run_snapshot_sweeps",
]
