"""Strictly read-only Bookmaker Practical Performance Scorecard over `arb_history.sqlite3`.

Computes per-bookmaker and per-(bookmaker, market_family) operational metrics
from production PREMATCH history (`lane IN ('A', 'scanner')`, `live` 0/NULL;
shadow lane `B`, LIVE, and foreign lanes are counted separately in `excluded`
and never enter scorecard aggregates).

Read-only guarantees:
- Opens SQLite files exclusively via URI `file:<abs>?mode=ro` (`uri=True`) with
  `PRAGMA query_only = ON`, adding `&immutable=1` when no `-wal`/`-shm`
  sidecars exist so closed or `0444` snapshots never create `-wal`/`-shm` files,
  never acquire write/table locks, and leave file mtime/size byte-identical.
- Never mutates `arb_history.sqlite3`, never creates side effects on `/api/arb`.
- Accepts optional BetTracker realized metrics ONLY when BetTracker is already
  unlocked; locked or unavailable BetTracker degrades cleanly to
  `bettracker.included = False` and `realized = None` without failing or
  prompting for unlock.
- Every rate, latency, and group carries an explicit sample size (`n` /
  `sample_size`) and `low_sample_warning` (`n < low_sample_threshold`, default
  20); missing values are `None`, never fabricated as `0`.
"""
from __future__ import annotations

import copy
import functools
import json
import math
import os
import sqlite3
import threading
import time
import unicodedata
import urllib.parse
import zlib
from collections import OrderedDict, defaultdict
from typing import Any

from .. import markets as markets_mod
from .arb_history import PRICE_MOVED_CAUSE, _read_cause, _safe_decode

DEFAULT_LOW_SAMPLE_THRESHOLD = 20
DEFAULT_CACHE_TTL_SEC = 60.0
DEFAULT_CACHE_MAX_ENTRIES = 32

SCOPE_LABEL = "prematch production (lane A+scanner, nie B/LIVE)"

_BASE_SQL = "(lane = 'A' OR lane = 'scanner')"
_PREMATCH_SQL = " AND (live IS NULL OR live = 0)"
_REQUIRED_EPISODE_COLS = frozenset({"id", "lane", "state", "since", "last", "books"})

_INACTIVE_REVAL_STATUSES = frozenset({"", "detected", "refreshing"})
_OK_LEG_STATUSES = frozenset({"refreshed", "fresh_enough", "ok"})

PRICE_CHANGE_KILL_CAUSES = frozenset({
    PRICE_MOVED_CAUSE,
    "price_changed",
    "quote_price_changed",
    "below_threshold",
    "profit_dropped",
})

_BOOK_ALIASES = {
    "fortuna": "fortuna",
    "fortunask": "fortuna",
    "fortunacz": "fortuna",
    "nike": "nike",
    "nikesk": "nike",
    "tipos": "tipos",
    "etipos": "tipos",
    "synottip": "synottip",
    "synottipsk": "synottip",
    "stake": "stake",
    "tipsport": "tipsport",
    "tipsportsk": "tipsport",
    "tipsportcz": "tipsport",
    "monacobet": "monacobet",
    "monacobetsk": "monacobet",
}


def _normalize_threshold(value: Any) -> int:
    if isinstance(value, bool):
        return DEFAULT_LOW_SAMPLE_THRESHOLD
    try:
        n = int(value)
    except (TypeError, ValueError):
        return DEFAULT_LOW_SAMPLE_THRESHOLD
    return n if n >= 1 else DEFAULT_LOW_SAMPLE_THRESHOLD


def _finite_num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if math.isfinite(f) else None


def _r4(value: float | None) -> float | None:
    f = _finite_num(value)
    return None if f is None else round(f, 4)


def _pct(num: int, den: int) -> float | None:
    if den <= 0:
        return None
    return round(100.0 * num / den, 4)


def _percentile(values: list[float], q: float) -> float | None:
    """Deterministic R-7 linear interpolation percentile (matches median at q=0.5)."""
    if not values:
        return None
    xs = sorted(values)
    n = len(xs)
    if n == 1:
        return round(xs[0], 4)
    pos = max(0.0, min(1.0, q)) * (n - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return round(xs[lo], 4)
    return round(xs[lo] + (xs[hi] - xs[lo]) * (pos - lo), 4)


def _avg(values: list[float]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 4)


def _sorted_counts(counts: dict[str, int]) -> dict[str, int]:
    return {k: v for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])) if v > 0}


@functools.lru_cache(maxsize=256)
def _canonical_book_key_str(name: str) -> str:
    folded = unicodedata.normalize("NFKD", name)
    letters = "".join(c for c in folded.lower() if "a" <= c <= "z")
    return _BOOK_ALIASES.get(letters, letters)


def canonical_book_key(name: Any) -> str:
    """Normalize display/alias bookmaker names to canonical lowercase key for joins."""
    if not isinstance(name, str):
        return ""
    return _canonical_book_key_str(name)


@functools.lru_cache(maxsize=2048)
def _single_market_family(key: str) -> str:
    k = key.strip()
    if not k:
        return "unknown"
    if k.startswith("x:") and markets_mod.combo_parts(k) is not None:
        return "combo"
    mk = markets_mod.parse(k)
    if mk.way > 0:
        if mk.family.startswith(("cross_", "crossot_")):
            return "cross"
        if mk.family.startswith("dnb_"):
            return "dnb"
        return mk.family
    return mk.family or "unknown"


@functools.lru_cache(maxsize=2048)
def _extract_market_family_str(key: str) -> str:
    k = key.strip()
    if not k:
        return "unknown"
    if "~" in k:
        parts = [p.rpartition("=")[0] or p for p in k.split("~") if p.strip()]
        fams = {_single_market_family(p) for p in parts}
        if len(fams) == 1:
            return next(iter(fams))
        return "cross" if fams else "unknown"
    return _single_market_family(k)


def extract_market_family(raw_market: Any) -> str:
    """Map a canonical market key (e.g. `rt_totals_5.5`, `1h_h2h`) to its market family."""
    if not isinstance(raw_market, str):
        return "unknown"
    return _extract_market_family_str(raw_market)


def _market_from_group_key(group_key_val: Any) -> str | None:
    if not isinstance(group_key_val, str) or not group_key_val.startswith("["):
        return None
    try:
        parsed = json.loads(group_key_val)
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, list) or len(parsed) < 2:
        return None
    if parsed[0] == "fallback":
        if len(parsed) >= 3 and isinstance(parsed[2], str) and parsed[2].strip():
            return parsed[2].strip()
        return None
    if isinstance(parsed[0], str) and parsed[0].strip():
        return parsed[0].strip()
    return None


def _market_from_blobs(*blobs: Any) -> str | None:
    for blob in blobs:
        if not blob:
            continue
        rec = _safe_decode(blob)
        if not isinstance(rec, dict):
            continue
        for field in ("market_key", "canonical_market", "market"):
            val = rec.get(field)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _parse_books(raw_books: Any) -> list[str]:
    if not isinstance(raw_books, str) or not raw_books or raw_books == "||":
        return []
    seen: set[str] = set()
    out: list[str] = []
    for part in raw_books.strip("|").split("|"):
        name = part.strip()
        if name and name not in seen:
            seen.add(name)
            out.append(name)
    return out


def _extract_reval_from_blob(blob: Any) -> dict[str, Any] | None:
    """Decode only the `revalidation` dict from a transition snapshot blob."""
    if not blob:
        return None
    try:
        raw = zlib.decompress(blob) if isinstance(blob, bytes) else blob
        if isinstance(raw, bytes):
            if b"revalidation" not in raw and b"\\u" not in raw:
                return None
            rec = json.loads(raw)
        elif isinstance(raw, str):
            if "revalidation" not in raw and "\\u" not in raw:
                return None
            rec = json.loads(raw)
        else:
            return None
    except Exception:
        return None
    if not isinstance(rec, dict):
        return None
    rv = rec.get("revalidation")
    return rv if isinstance(rv, dict) else None


def _open_readonly_sqlite(path: str | os.PathLike | None) -> sqlite3.Connection | None:
    """Open an existing SQLite file strictly read-only without creating WAL/SHM sidecars."""
    if not path:
        return None
    try:
        fs_path = os.fspath(path)
    except TypeError:
        return None
    if not isinstance(fs_path, str) or not fs_path or not os.path.isfile(fs_path):
        return None
    abs_path = os.path.abspath(fs_path)
    quoted = urllib.parse.quote(abs_path, safe="/")
    has_sidecars = os.path.exists(abs_path + "-wal") or os.path.exists(abs_path + "-shm")
    uri = f"file:{quoted}?mode=ro" if has_sidecars else f"file:{quoted}?mode=ro&immutable=1"
    try:
        con = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5.0)
    except sqlite3.Error:
        return None
    try:
        con.execute("PRAGMA query_only = ON")
        con.execute("PRAGMA busy_timeout = 5000")
        return con
    except sqlite3.Error:
        con.close()
        return None


def _empty(low_sample_threshold: int, bt_status: str = "unavailable") -> dict[str, Any]:
    return {
        "available": False,
        "scope": SCOPE_LABEL,
        "low_sample_threshold": low_sample_threshold,
        "episodes_total": 0,
        "excluded": {"shadow_B": 0, "live": 0, "other_lane": 0},
        "bettracker": {"included": False, "status": bt_status},
        "summary": {
            "unique_opportunities": 0,
            "episodes_total": 0,
            "verified_opportunities": 0,
            "verification_rate_pct": None,
            "verification_n": 0,
            "low_sample_warning": True,
        },
        "bookmakers": [],
        "by_bookmaker_market_family": [],
    }


def _normalize_reval_reason(reason: Any, cause: Any = None) -> str:
    if isinstance(cause, str) and cause.strip():
        c = cause.strip()
        return "profit_dropped" if c.startswith("profit_dropped") else c
    if not isinstance(reason, str) or not reason.strip():
        return "invalidated"
    text = reason.strip()
    if text.startswith("profit_dropped"):
        return "profit_dropped"
    if ":" in text:
        prefix, rest = text.split(":", 1)
        if rest.strip() and prefix.strip() not in ("error", "invalid_legs", "missing_native_ids"):
            return rest.strip()
    return text


def _price_kill_cause_from_reval(rv: dict[str, Any] | None) -> str | None:
    if not isinstance(rv, dict):
        return None
    status = str(rv.get("status") or "").strip().lower()
    if status != "invalidated":
        return None
    cause = str(rv.get("cause") or "").strip()
    if cause in PRICE_CHANGE_KILL_CAUSES:
        return cause
    reason = str(rv.get("reason") or "").strip()
    if reason.startswith("profit_dropped"):
        return "profit_dropped"
    if reason in PRICE_CHANGE_KILL_CAUSES:
        return reason
    return None


def _extract_episode_reval_latency_sec(
    rv: dict[str, Any] | None,
    reval_at: float | None,
    prev_refreshing_at: float | None,
) -> float | None:
    if isinstance(rv, dict):
        timings = rv.get("timings")
        if isinstance(timings, dict):
            total_ms = _finite_num(timings.get("total_ms"))
            if total_ms is not None and total_ms >= 0.0:
                return total_ms / 1000.0
            t_req = _finite_num(timings.get("requested_at"))
            t_comp = _finite_num(timings.get("completed_at"))
            if t_req is not None and t_comp is not None and t_comp >= t_req:
                return t_comp - t_req
        comp = _finite_num(rv.get("completed_at"))
        if comp is None:
            comp = reval_at
        for start_key in ("requested_at", "started_at"):
            start = _finite_num(rv.get(start_key))
            if start is not None and comp is not None and comp >= start:
                return comp - start
    if prev_refreshing_at is not None and reval_at is not None and reval_at >= prev_refreshing_at:
        return reval_at - prev_refreshing_at
    return None


def _extract_per_book_reval_info(
    rv: dict[str, Any] | None,
    books: list[str],
    ep_latency_sec: float | None,
) -> tuple[dict[str, float], dict[str, str]]:
    """Return (per_book_latency_sec, per_book_leg_failure_status) from revalidation legs."""
    leg_latencies: dict[str, list[float]] = defaultdict(list)
    leg_statuses_by_book: dict[str, list[str]] = defaultdict(list)

    book_lookup = {canonical_book_key(b): b for b in books}
    raw_legs = []
    if isinstance(rv, dict):
        for field in ("legs", "post_refresh_legs"):
            cand = rv.get(field)
            if isinstance(cand, list) and cand:
                raw_legs = cand
                break

    for leg in raw_legs:
        if not isinstance(leg, dict):
            continue
        raw_bk = leg.get("bookmaker")
        if not isinstance(raw_bk, str) or not raw_bk.strip():
            continue
        bk = raw_bk.strip()
        if bk not in books:
            bk = book_lookup.get(canonical_book_key(bk), bk)
        if bk not in books:
            continue
        st = leg.get("status")
        if isinstance(st, str) and st.strip():
            leg_statuses_by_book[bk].append(st.strip())

        lat_sec: float | None = None
        rt_ms = _finite_num(leg.get("collector_roundtrip_ms"))
        if rt_ms is not None and rt_ms >= 0.0:
            lat_sec = rt_ms / 1000.0
        else:
            el_ms = _finite_num(leg.get("refresh_elapsed_ms"))
            s_at = _finite_num(leg.get("started_at"))
            c_at = _finite_num(leg.get("completed_at"))
            tot_ms = _finite_num(leg.get("total_ms"))
            if el_ms is not None and el_ms > 0.0:
                lat_sec = el_ms / 1000.0
            elif s_at is not None and c_at is not None and c_at >= s_at:
                lat_sec = c_at - s_at
            elif tot_ms is not None and tot_ms >= 0.0:
                lat_sec = tot_ms / 1000.0
            elif el_ms is not None and el_ms >= 0.0:
                lat_sec = el_ms / 1000.0
        if lat_sec is not None:
            leg_latencies[bk].append(lat_sec)

    per_book_lat: dict[str, float] = {}
    for bk in books:
        if leg_latencies.get(bk):
            per_book_lat[bk] = max(leg_latencies[bk])
        elif ep_latency_sec is not None:
            per_book_lat[bk] = ep_latency_sec

    per_book_fail: dict[str, str] = {}
    for bk, statuses in leg_statuses_by_book.items():
        for st in statuses:
            if st.lower() not in _OK_LEG_STATUSES:
                per_book_fail[bk] = st
                break

    return per_book_lat, per_book_fail


# ------------------------------------------------------------------ Optional BetTracker (read-only)

def _is_explicitly_locked(obj: Any) -> bool:
    if isinstance(obj, dict):
        if obj.get("status") == "locked" or obj.get("locked") is True or obj.get("unlocked") is False:
            return True
        return False
    for attr, locked_val in (("unlocked", False), ("is_unlocked", False), ("is_locked", True)):
        val = getattr(obj, attr, None)
        if isinstance(val, bool) and val is locked_val:
            return True
        if callable(val):
            try:
                res = val()
            except Exception:
                return True
            if isinstance(res, bool) and res is locked_val:
                return True
    locked_attr = getattr(obj, "locked", None)
    if isinstance(locked_attr, bool) and locked_attr is True:
        return True
    return False


def _is_explicitly_unlocked(obj: Any) -> bool:
    """Fail-closed unlock attestation for Coordinator/wrapper objects.

    Raw `bettracker.Coordinator` instances have no `.locked`/`.unlocked` attribute
    because v2 authorization is per-request Bearer auth; missing lock metadata MUST
    be treated as locked rather than implicitly unlocked.
    """
    if obj is None or _is_explicitly_locked(obj):
        return False
    if isinstance(obj, dict):
        return obj.get("status") == "unlocked" or obj.get("unlocked") is True or obj.get("locked") is False
    if getattr(obj, "unlocked", None) is True or getattr(obj, "locked", None) is False:
        return True
    is_un = getattr(obj, "is_unlocked", None)
    if is_un is True:
        return True
    if callable(is_un):
        try:
            if is_un() is True:
                return True
        except Exception:
            return False
    is_lk = getattr(obj, "is_locked", None)
    if is_lk is False:
        return True
    if callable(is_lk):
        try:
            if is_lk() is False:
                return True
        except Exception:
            return False
    return False


def _format_realized_entry(raw: dict[str, Any], low_sample_threshold: int) -> dict[str, Any]:
    accepted = int(raw.get("accepted") or 0)
    rejected = int(raw.get("rejected") or 0)
    cancelled = int(raw.get("cancelled", raw.get("cancelled_count")) or 0)
    unknown = int(raw.get("unknown", raw.get("unknown_count")) or 0)
    explicit_n = raw.get("n")
    if isinstance(explicit_n, int) and not isinstance(explicit_n, bool) and explicit_n >= 0:
        n = explicit_n
    else:
        n = accepted + rejected + cancelled + unknown
    turnover = _r4(raw.get("turnover_eur"))
    pnl = _r4(raw.get("pnl_eur"))
    roi = _r4(raw.get("roi_pct"))
    if roi is None and pnl is not None:
        settled = _finite_num(raw.get("settled_cost_eur"))
        denom = settled if (settled is not None and settled > 0) else turnover
        if denom is not None and denom > 0:
            roi = round(100.0 * pnl / denom, 4)
    return {
        "n": n,
        "accepted": accepted,
        "rejected": rejected,
        "cancelled": cancelled,
        "unknown": unknown,
        "turnover_eur": turnover,
        "pnl_eur": pnl,
        "roi_pct": roi,
        "low_sample_warning": n < low_sample_threshold,
    }


def _parse_bettracker_report_buckets(buckets: list[Any], low_sample_threshold: int) -> dict[str, dict[str, Any]]:
    acc: dict[str, dict[str, Any]] = {}
    for bucket in buckets:
        if not isinstance(bucket, dict):
            continue
        for row in bucket.get("accounts") or ():
            if not isinstance(row, dict):
                continue
            bkey = canonical_book_key(row.get("book"))
            if not bkey:
                continue
            cur = acc.setdefault(bkey, {
                "accepted": 0, "rejected": 0, "cancelled": 0, "unknown": 0,
                "turnover_eur": 0.0, "settled_cost_eur": 0.0, "pnl_eur": 0.0,
                "has_eur": False,
            })
            cur["accepted"] += int(row.get("accepted") or 0)
            cur["rejected"] += int(row.get("rejected") or 0)
            cur["cancelled"] += int(row.get("cancelled_count") or 0)
            cur["unknown"] += int(row.get("unknown_count") or 0)
            if str(row.get("currency") or "EUR").upper() == "EUR":
                scale = int(row.get("scale") if row.get("scale") is not None else 2)
                div = float(10 ** max(0, scale))
                cur["turnover_eur"] += float(row.get("turnover") or 0) / div
                cur["settled_cost_eur"] += float(row.get("settled_cost") or 0) / div
                cur["pnl_eur"] += float(row.get("pnl") or 0) / div
                cur["has_eur"] = True
    out: dict[str, dict[str, Any]] = {}
    for bkey, item in acc.items():
        # In BetTracker v2 reports, `cancelled_count` is a settlement outcome on
        # already-accepted tickets (overlapping, not mutually exclusive with `accepted`).
        # `max(accepted, cancelled)` avoids double-counting while still handling cross-period carry-over.
        unique_n = max(item["accepted"], item["cancelled"]) + item["rejected"] + item["unknown"]
        raw = {
            "n": unique_n,
            "accepted": item["accepted"],
            "rejected": item["rejected"],
            "cancelled": item["cancelled"],
            "unknown": item["unknown"],
            "turnover_eur": item["turnover_eur"] if item["has_eur"] else None,
            "settled_cost_eur": item["settled_cost_eur"] if item["has_eur"] else None,
            "pnl_eur": item["pnl_eur"] if item["has_eur"] else None,
        }
        out[bkey] = _format_realized_entry(raw, low_sample_threshold)
    return out


def _parse_bettracker_metrics_dict(
    metrics: dict[str, Any],
    low_sample_threshold: int,
) -> tuple[dict[str, dict[str, Any]], str]:
    if _is_explicitly_locked(metrics):
        return {}, "locked"
    if metrics.get("status") == "unavailable":
        return {}, "unavailable"
    if isinstance(metrics.get("buckets"), list):
        return _parse_bettracker_report_buckets(metrics["buckets"], low_sample_threshold), "unlocked"
    mapping = None
    for wrapper in ("by_bookmaker", "bookmakers", "metrics"):
        cand = metrics.get(wrapper)
        if isinstance(cand, dict):
            mapping = cand
            break
    if mapping is None:
        meta_keys = {"unlocked", "locked", "status", "included", "as_of_us", "as_of_seq"}
        mapping = {k: v for k, v in metrics.items() if k not in meta_keys and isinstance(v, dict)}
    parsed: dict[str, dict[str, Any]] = {}
    for raw_book, val in mapping.items():
        if not isinstance(val, dict):
            continue
        bkey = canonical_book_key(raw_book)
        if not bkey:
            continue
        parsed[bkey] = _format_realized_entry(val, low_sample_threshold)
    return parsed, "unlocked"


def _read_bettracker_v2_con(con: sqlite3.Connection, low_sample_threshold: int) -> dict[str, dict[str, Any]]:
    accounts = {
        r[0]: {"book": canonical_book_key(r[1]), "currency": str(r[2] or "EUR").upper(),
               "scale": int(r[3] if r[3] is not None else 2)}
        for r in con.execute("SELECT id, book, currency, scale FROM accounts").fetchall()
    }
    if not accounts:
        return {}

    agg: dict[str, dict[str, Any]] = {}

    def _bucket(bkey: str) -> dict[str, Any]:
        return agg.setdefault(bkey, {
            "accepted": 0, "rejected": 0, "cancelled": 0, "unknown": 0,
            "ticket_ids": set(),
            "turnover_eur": 0.0, "settled_cost_eur": 0.0, "pnl_eur": 0.0,
            "has_eur": False,
        })

    # Active (non-reversed) events and accounting entries
    active_sql = (
        "e.reverses IS NULL AND NOT EXISTS "
        "(SELECT 1 FROM events r WHERE r.reverses = e.seq)"
    )
    events = con.execute(
        f"SELECT e.seq, e.kind, e.ticket, e.account, e.data FROM events e WHERE {active_sql} ORDER BY e.seq"
    ).fetchall()

    ticket_verdict: dict[str, tuple[str, str]] = {}
    cancelled_tickets: set[tuple[str, str]] = set()
    for _seq, kind, ticket_id, account_id, raw_data in events:
        if not ticket_id or account_id not in accounts:
            continue
        bkey = accounts[account_id]["book"]
        if not bkey:
            continue
        try:
            data = json.loads(raw_data) if isinstance(raw_data, str) else {}
        except ValueError:
            data = {}
        if kind in ("accept", "legacy_confirm", "record_external"):
            if data.get("incomplete") or data.get("legacy_internal") or data.get("identity_unverified"):
                verdict = "unknown"
            elif kind == "record_external":
                verdict = str(data.get("submission") or "unknown")
                if verdict == "accepted" and data.get("accepted_minor") is None:
                    verdict = "unknown"
            else:
                verdict = "accepted" if data.get("accepted_minor") is not None else "unknown"
            ticket_verdict[ticket_id] = (bkey, verdict)
        elif kind == "reject":
            ticket_verdict[ticket_id] = (bkey, "rejected")
        elif kind == "unknown":
            ticket_verdict[ticket_id] = (bkey, "unknown")
        elif kind in ("decision", "credit") and data.get("result") == "cancelled":
            cancelled_tickets.add((bkey, ticket_id))

    if ticket_verdict or cancelled_tickets:
        for tid, (bkey, verdict) in ticket_verdict.items():
            b = _bucket(bkey)
            if verdict in ("accepted", "rejected", "unknown"):
                b[verdict] += 1
                b["ticket_ids"].add(tid)
        for bkey, tid in cancelled_tickets:
            b = _bucket(bkey)
            b["cancelled"] += 1
            b["ticket_ids"].add(tid)
    else:
        # Fallback if a minimal fixture populated tickets directly without event rows
        for tid, account_id, submission, result in con.execute(
            "SELECT id, account, submission, result FROM tickets"
        ).fetchall():
            if account_id not in accounts:
                continue
            bkey = accounts[account_id]["book"]
            if not bkey:
                continue
            b = _bucket(bkey)
            counted = False
            if submission == "accepted":
                b["accepted"] += 1
                counted = True
            elif submission == "rejected":
                b["rejected"] += 1
                counted = True
            elif submission == "unknown":
                b["unknown"] += 1
                counted = True
            if result == "cancelled":
                b["cancelled"] += 1
                counted = True
            if counted:
                b["ticket_ids"].add(str(tid))

    for account_id, turnover, settled_cost, pnl in con.execute(
        f"SELECT x.account, COALESCE(SUM(x.turnover), 0), COALESCE(SUM(x.settled_cost), 0), COALESCE(SUM(x.pnl), 0) "
        f"FROM entries x JOIN events e ON e.seq = x.seq WHERE {active_sql} GROUP BY x.account"
    ).fetchall():
        info = accounts.get(account_id)
        if not info or not info["book"]:
            continue
        if info["currency"] != "EUR":
            continue
        b = _bucket(info["book"])
        div = float(10 ** max(0, info["scale"]))
        b["turnover_eur"] += float(turnover or 0) / div
        b["settled_cost_eur"] += float(settled_cost or 0) / div
        b["pnl_eur"] += float(pnl or 0) / div
        b["has_eur"] = True

    out: dict[str, dict[str, Any]] = {}
    for bkey, item in agg.items():
        distinct_n = len(item["ticket_ids"])
        if distinct_n == 0 and not item["has_eur"]:
            continue
        out[bkey] = _format_realized_entry({
            "n": distinct_n,
            "accepted": item["accepted"],
            "rejected": item["rejected"],
            "cancelled": item["cancelled"],
            "unknown": item["unknown"],
            "turnover_eur": item["turnover_eur"] if item["has_eur"] else None,
            "settled_cost_eur": item["settled_cost_eur"] if item["has_eur"] else None,
            "pnl_eur": item["pnl_eur"] if item["has_eur"] else None,
        }, low_sample_threshold)
    return out


def _read_bettracker_v1_con(con: sqlite3.Connection, low_sample_threshold: int) -> dict[str, dict[str, Any]]:
    agg: dict[str, dict[str, Any]] = {}
    for (raw,) in con.execute("SELECT data FROM bets").fetchall():
        try:
            bet = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if not isinstance(bet, dict):
            continue
        status = bet.get("status")
        for leg in bet.get("legs") or ():
            if not isinstance(leg, dict):
                continue
            bkey = canonical_book_key(leg.get("book") or leg.get("bookmaker"))
            if not bkey:
                continue
            cur = agg.setdefault(bkey, {
                "accepted": 0, "rejected": 0, "cancelled": 0, "unknown": 0,
                "turnover_eur": 0.0, "settled_cost_eur": 0.0, "pnl_eur": 0.0,
            })
            stake = _finite_num(leg.get("stake_eur")) or 0.0
            if status == "cancelled":
                cur["cancelled"] += 1
            elif status == "settled":
                cur["accepted"] += 1
                cur["turnover_eur"] += stake
                actual = _finite_num(leg.get("actual_payout_eur"))
                if actual is not None:
                    cur["pnl_eur"] += actual - stake
                if leg.get("result") != "void":
                    cur["settled_cost_eur"] += stake
            elif status == "pending":
                cur["accepted"] += 1
                cur["turnover_eur"] += stake
    return {bkey: _format_realized_entry(item, low_sample_threshold) for bkey, item in agg.items()}


def _read_bettracker_con(con: sqlite3.Connection, low_sample_threshold: int) -> tuple[dict[str, dict[str, Any]], str]:
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if {"accounts", "tickets", "events", "entries"}.issubset(tables):
            return _read_bettracker_v2_con(con, low_sample_threshold), "unlocked"
        if "bets" in tables:
            return _read_bettracker_v1_con(con, low_sample_threshold), "unlocked"
        return {}, "unavailable"
    except sqlite3.Error:
        return {}, "unavailable"


def _load_optional_bettracker(
    bettracker_db: Any,
    bettracker_metrics: dict | None,
    low_sample_threshold: int,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Read optional BetTracker realized metrics ONLY when already unlocked."""
    if bettracker_metrics is not None:
        if not isinstance(bettracker_metrics, dict):
            return {}, {"included": False, "status": "unavailable"}
        parsed, status = _parse_bettracker_metrics_dict(bettracker_metrics, low_sample_threshold)
        return parsed, {"included": status == "unlocked", "status": status}

    if bettracker_db is None:
        return {}, {"included": False, "status": "unavailable"}

    if _is_explicitly_locked(bettracker_db):
        return {}, {"included": False, "status": "locked"}

    if isinstance(bettracker_db, sqlite3.Connection):
        parsed, status = _read_bettracker_con(bettracker_db, low_sample_threshold)
        return parsed, {"included": status == "unlocked", "status": status}

    if isinstance(bettracker_db, (str, os.PathLike)):
        try:
            fs_path = os.fspath(bettracker_db)
        except TypeError:
            return {}, {"included": False, "status": "unavailable"}
        if not fs_path or not os.path.isfile(fs_path):
            return {}, {"included": False, "status": "unavailable"}
        if not os.access(fs_path, os.R_OK):
            return {}, {"included": False, "status": "locked"}
        con = _open_readonly_sqlite(fs_path)
        if con is None:
            return {}, {"included": False, "status": "unavailable"}
        try:
            con.execute("BEGIN")
            parsed, status = _read_bettracker_con(con, low_sample_threshold)
            con.execute("ROLLBACK")
            return parsed, {"included": status == "unlocked", "status": status}
        except sqlite3.Error:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            return {}, {"included": False, "status": "unavailable"}
        finally:
            con.close()

    # Wrapper / Coordinator / session objects MUST explicitly attest unlocked state
    # (fail-closed: a raw Coordinator without .locked/.unlocked is treated as locked).
    if not _is_explicitly_unlocked(bettracker_db):
        return {}, {"included": False, "status": "locked"}

    # Unlocked Coordinator wrapping a Ledger/BetStore (check .store before .path,
    # because Coordinator.path is scanner_state_path JSON, not the BetTracker SQLite DB).
    store = getattr(bettracker_db, "store", None)
    if store is not None:
        if _is_explicitly_locked(store):
            return {}, {"included": False, "status": "locked"}
        for attr in ("path", "_path"):
            backing = getattr(store, attr, None)
            if isinstance(backing, (str, os.PathLike)):
                res = _load_optional_bettracker(backing, None, low_sample_threshold)
                if res[1]["status"] in ("unlocked", "locked"):
                    return res

    # Unlocked Ledger / BetStore wrapper: read its backing SQLite file strictly read-only
    for attr in ("path", "_path"):
        backing = getattr(bettracker_db, attr, None)
        if isinstance(backing, (str, os.PathLike)):
            res = _load_optional_bettracker(backing, None, low_sample_threshold)
            if res[1]["status"] in ("unlocked", "locked"):
                return res

    # Unlocked Coordinator-like reader exposing read("report", {})
    reader = getattr(bettracker_db, "read", None)
    if callable(reader):
        try:
            rep = reader("report", {})
        except Exception as exc:
            status_code = getattr(exc, "status", None)
            code = str(getattr(exc, "code", "") or "").lower()
            if status_code in (401, 403) or code in ("forbidden", "locked", "unauthorized"):
                return {}, {"included": False, "status": "locked"}
            return {}, {"included": False, "status": "unavailable"}
        if isinstance(rep, dict):
            parsed, status = _parse_bettracker_metrics_dict(rep, low_sample_threshold)
            return parsed, {"included": status == "unlocked", "status": status}

    return {}, {"included": False, "status": "unavailable"}


# ------------------------------------------------------------------ Scorecard accumulator

class _Bucket:
    __slots__ = (
        "episodes",
        "unique_groups",
        "verified_groups",
        "reval_n",
        "reval_confirmed",
        "reval_latencies",
        "reval_failure_reasons",
        "kill_eval_n",
        "kills",
        "kill_reasons",
        "expiry_n",
        "by_end_kind",
        "by_end_cause",
        "lock_in_durations",
        "time_to_confirm",
        "post_confirm_windows",
    )

    def __init__(self) -> None:
        self.episodes = 0
        self.unique_groups: set[str] = set()
        self.verified_groups: set[str] = set()
        self.reval_n = 0
        self.reval_confirmed = 0
        self.reval_latencies: list[float] = []
        self.reval_failure_reasons: dict[str, int] = defaultdict(int)
        self.kill_eval_n = 0
        self.kills = 0
        self.kill_reasons: dict[str, int] = defaultdict(int)
        self.expiry_n = 0
        self.by_end_kind: dict[str, int] = defaultdict(int)
        self.by_end_cause: dict[str, int] = defaultdict(int)
        self.lock_in_durations: list[float] = []
        self.time_to_confirm: list[float] = []
        self.post_confirm_windows: list[float] = []

    def to_metrics(self, low_sample_threshold: int) -> dict[str, Any]:
        uniq = len(self.unique_groups)
        ver = len(self.verified_groups)
        lat_n = len(self.reval_latencies)
        lock_n = len(self.lock_in_durations)
        return {
            "unique_opportunities": uniq,
            "episodes": self.episodes,
            "verified_opportunities": ver,
            "verification_rate_pct": _pct(ver, uniq),
            "verification_n": uniq,
            "revalidation": {
                "n": self.reval_n,
                "confirmed": self.reval_confirmed,
                "success_rate_pct": _pct(self.reval_confirmed, self.reval_n),
                "latency_n": lat_n,
                "latency_p50_sec": _percentile(self.reval_latencies, 0.50),
                "latency_p95_sec": _percentile(self.reval_latencies, 0.95),
                "latency_low_sample_warning": lat_n < low_sample_threshold,
                "failure_reasons": _sorted_counts(self.reval_failure_reasons),
                "low_sample_warning": (self.reval_n < low_sample_threshold)
                or (0 < lat_n < low_sample_threshold),
            },
            "price_change_kill": {
                "n": self.kill_eval_n,
                "kills": self.kills,
                "rate_pct": _pct(self.kills, self.kill_eval_n),
                "reasons": _sorted_counts(self.kill_reasons),
                "low_sample_warning": self.kill_eval_n < low_sample_threshold,
            },
            "expiry_breakdown": {
                "n": self.expiry_n,
                "by_end_kind": _sorted_counts(self.by_end_kind),
                "by_end_cause": _sorted_counts(self.by_end_cause),
                "low_sample_warning": self.expiry_n < low_sample_threshold,
            },
            "lock_in_time": {
                "n": lock_n,
                "avg_sec": _avg(self.lock_in_durations),
                "median_sec": _percentile(self.lock_in_durations, 0.50),
                "p95_sec": _percentile(self.lock_in_durations, 0.95),
                "basis": "episode_window_sec",
                "time_to_confirm_n": len(self.time_to_confirm),
                "time_to_confirm_avg_sec": _avg(self.time_to_confirm),
                "post_confirm_window_n": len(self.post_confirm_windows),
                "post_confirm_window_avg_sec": _avg(self.post_confirm_windows),
                "low_sample_warning": lock_n < low_sample_threshold,
            },
            "sample_size": uniq,
            "low_sample_warning": uniq < low_sample_threshold,
        }


def _record_episode_into_bucket(
    bucket: _Bucket,
    *,
    gk: str,
    verified: bool,
    book: str,
    reval_events: list[dict[str, Any]],
    is_closed: bool,
    end_kind: str | None,
    end_cause: str | None,
    price_kill_cause: str | None,
    duration_sec: float | None,
    ttc_sec: float | None,
    post_confirm_sec: float | None,
) -> None:
    bucket.episodes += 1
    bucket.unique_groups.add(gk)
    if verified:
        bucket.verified_groups.add(gk)

    for ev in reval_events:
        bucket.reval_n += 1
        if ev["status"] == "confirmed":
            bucket.reval_confirmed += 1
        else:
            per_book_fail = ev["per_book_fail"]
            if book in per_book_fail:
                bucket.reval_failure_reasons[per_book_fail[book]] += 1
            elif per_book_fail:
                bucket.reval_failure_reasons["counterparty_failure"] += 1
            else:
                bucket.reval_failure_reasons[ev["ep_fail_reason"]] += 1
        lat = ev["per_book_lat"].get(book)
        if lat is not None:
            bucket.reval_latencies.append(lat)

    if is_closed or price_kill_cause is not None:
        bucket.kill_eval_n += 1
        if price_kill_cause is not None:
            bucket.kills += 1
            bucket.kill_reasons[price_kill_cause] += 1

    if is_closed:
        bucket.expiry_n += 1
        bucket.by_end_kind[end_kind or "ended"] += 1
        bucket.by_end_cause[end_cause or "unspecified"] += 1

    if duration_sec is not None:
        bucket.lock_in_durations.append(duration_sec)
    if ttc_sec is not None:
        bucket.time_to_confirm.append(ttc_sec)
    if post_confirm_sec is not None:
        bucket.post_confirm_windows.append(post_confirm_sec)


def scorecard(
    history_path: str | os.PathLike | None,
    *,
    bettracker_db: Any = None,
    bettracker_metrics: dict[str, Any] | None = None,
    low_sample_threshold: int = DEFAULT_LOW_SAMPLE_THRESHOLD,
) -> dict[str, Any]:
    """Build a strictly read-only Bookmaker Practical Performance Scorecard.

    Parameters
    ----------
    history_path:
        Path to `arb_history.sqlite3`. Missing, unreadable, or schema-incomplete
        files return `{available: False, ...}` cleanly without creating files.
    bettracker_db:
        Optional already-unlocked BetTracker connection, path, or reader. If
        locked or unavailable, realized metrics are omitted without error.
    bettracker_metrics:
        Optional pre-extracted realized metrics dict from an already-unlocked
        BetTracker session (or a `{status: "locked"}` sentinel).
    low_sample_threshold:
        Minimum sample size `n` below which `low_sample_warning` is `True`
        (default: 20).
    """
    threshold = _normalize_threshold(low_sample_threshold)
    realized_by_book, bt_meta = _load_optional_bettracker(
        bettracker_db, bettracker_metrics, threshold
    )
    out = _empty(threshold, bt_status=bt_meta["status"])
    out["bettracker"] = bt_meta

    con = _open_readonly_sqlite(history_path)
    if con is None:
        return out

    try:
        con.execute("BEGIN")
        tables = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )}
        if "episodes" not in tables:
            con.execute("ROLLBACK")
            return out

        ep_cols = {r[1] for r in con.execute("PRAGMA table_info(episodes)")}
        if not _REQUIRED_EPISODE_COLS.issubset(ep_cols):
            con.execute("ROLLBACK")
            return out

        has_live = "live" in ep_cols
        base_where = _BASE_SQL + (_PREMATCH_SQL if has_live else "")

        shadow_b = 0
        live_cnt = 0
        other_lane = 0
        if has_live:
            for ln, lv, cnt in con.execute(
                "SELECT lane, live, COUNT(*) FROM episodes GROUP BY lane, live"
            ):
                if ln is None:
                    continue
                c = int(cnt or 0)
                if ln == "B":
                    shadow_b += c
                elif ln == "A" or ln == "scanner":
                    if lv == 1:
                        live_cnt += c
                else:
                    other_lane += c
        else:
            for ln, cnt in con.execute(
                "SELECT lane, COUNT(*) FROM episodes GROUP BY lane"
            ):
                if ln is None:
                    continue
                c = int(cnt or 0)
                if ln == "B":
                    shadow_b += c
                elif ln != "A" and ln != "scanner":
                    other_lane += c
        excluded = {
            "shadow_B": shadow_b,
            "live": live_cnt,
            "other_lane": other_lane,
        }

        def _opt(col: str) -> str:
            return col if col in ep_cols else f"NULL AS {col}"

        # Fetch lightweight episode metadata only (omit 4 BLOB columns and SQLite
        # ORDER BY temp B-tree; rare fallback blobs are batch-loaded below).
        ep_rows = con.execute(
            f"SELECT id, {_opt('group_key')}, {_opt('key')}, since, last, "
            f"{_opt('ended')}, {_opt('invalid_at')}, state, books, "
            f"{_opt('end_kind')}, {_opt('end_cause')}, {_opt('reason')}, "
            f"{_opt('publication_verified')} "
            f"FROM episodes WHERE {base_where}"
        ).fetchall()
        if len(ep_rows) > 1:
            ep_rows.sort(key=lambda r: (r[0] is not None, r[0] if r[0] is not None else 0))

        has_transitions = False
        tr_rows_by_ep: dict[int, list[tuple[Any, ...]]] = defaultdict(list)
        tr_blobs: dict[int, Any] = {}
        if "transitions" in tables:
            tr_cols = {r[1] for r in con.execute("PRAGMA table_info(transitions)")}
            if {"episode_id", "at", "reval_status"}.issubset(tr_cols):
                has_transitions = True
                tr_where = base_where.replace("lane", "e.lane").replace("live", "e.live")
                t_id_expr = "t.id" if "id" in tr_cols else "t.rowid"
                t_reval_at = "t.reval_at" if "reval_at" in tr_cols else "NULL"
                has_t_pub = "publication_verified" in tr_cols
                t_pub = "t.publication_verified" if has_t_pub else "NULL"
                has_t_data = "data" in tr_cols
                tr_filter = (
                    "(t.publication_verified = 1 OR "
                    "(t.reval_status IS NOT NULL AND t.reval_status NOT IN ('', 'detected')))"
                    if has_t_pub
                    else "(t.reval_status IS NOT NULL AND t.reval_status NOT IN ('', 'detected'))"
                )
                # Pass 1: covering-index scan over transitions metadata (zero BLOB reads,
                # zero SQLite ORDER BY temp B-tree; per-episode lists are tiny and sorted in RAM).
                for row in con.execute(
                    f"SELECT {t_id_expr}, t.episode_id, t.at, t.reval_status, {t_reval_at}, {t_pub} "
                    f"FROM transitions t JOIN episodes e ON e.id = t.episode_id "
                    f"WHERE {tr_where} AND {tr_filter}"
                ).fetchall():
                    t_id, t_ep, t_at, t_rstatus, t_rat, t_pv = row
                    tr_rows_by_ep[int(t_ep)].append((t_at, int(t_id), t_rstatus, t_rat, t_pv))

                # Deduplicate per episode first so Pass 2 fetches `t.data` BLOBs ONLY for
                # the first transition of each unique (reval_at, rstatus) event.
                needed_tr_ids: list[int] = []
                for rows in tr_rows_by_ep.values():
                    if len(rows) > 1:
                        rows.sort(key=lambda r: (r[0] is not None, r[0] if r[0] is not None else 0.0, r[1]))
                    if has_t_data:
                        seen_keys: set[tuple[Any, str]] = set()
                        for (_t_at, t_id, t_rstatus, t_rat, _t_pv) in rows:
                            rstatus = str(t_rstatus or "").strip().lower()
                            if rstatus in _INACTIVE_REVAL_STATUSES:
                                continue
                            dedup_key = (_finite_num(t_rat), rstatus)
                            if dedup_key in seen_keys:
                                continue
                            seen_keys.add(dedup_key)
                            needed_tr_ids.append(t_id)

                # Pass 2: batched PK lookup of deduplicated transition BLOBs only.
                if has_t_data and needed_tr_ids:
                    for off in range(0, len(needed_tr_ids), 500):
                        chunk = needed_tr_ids[off:off + 500]
                        ph = ",".join("?" * len(chunk))
                        for tid_b, blob_b in con.execute(
                            f"SELECT {t_id_expr}, t.data FROM transitions t WHERE {t_id_expr} IN ({ph})",
                            chunk,
                        ):
                            tr_blobs[int(tid_b)] = blob_b

        # Deferred episode BLOB fetch: only for episodes whose market cannot be
        # parsed from `group_key`, or when `transitions` table is absent.
        gk_market_cache: dict[Any, str | None] = {}
        ep_blobs: dict[int, tuple[Any, Any, Any, Any]] = {}
        has_any_ep_blob = any(
            c in ep_cols for c in ("first_summary", "latest_summary", "first_data", "latest_data")
        )
        if has_any_ep_blob and ep_rows:
            blob_ep_ids: list[int] = []
            if not has_transitions:
                blob_ep_ids = [int(r[0]) for r in ep_rows]
            else:
                for r in ep_rows:
                    raw_gk = r[1]
                    if raw_gk not in gk_market_cache:
                        gk_market_cache[raw_gk] = _market_from_group_key(raw_gk)
                    if not gk_market_cache[raw_gk]:
                        blob_ep_ids.append(int(r[0]))
            if blob_ep_ids:
                for off in range(0, len(blob_ep_ids), 500):
                    chunk = blob_ep_ids[off:off + 500]
                    ph = ",".join("?" * len(chunk))
                    for brow in con.execute(
                        f"SELECT id, {_opt('first_summary')}, {_opt('latest_summary')}, "
                        f"{_opt('first_data')}, {_opt('latest_data')} "
                        f"FROM episodes WHERE id IN ({ph})",
                        chunk,
                    ):
                        ep_blobs[int(brow[0])] = (brow[1], brow[2], brow[3], brow[4])

        con.execute("ROLLBACK")
    except sqlite3.Error:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        return out
    finally:
        con.close()

    # Pure in-memory aggregation outside any SQLite connection/transaction
    all_groups: set[str] = set()
    verified_groups: set[str] = set()
    book_buckets: dict[str, _Bucket] = defaultdict(_Bucket)
    family_buckets: dict[tuple[str, str], _Bucket] = defaultdict(_Bucket)
    books_cache: dict[Any, list[str]] = {}

    for (
        eid, raw_gk, raw_key, since_val, last_val, ended_val, invalid_at_val,
        state_val, raw_books, raw_end_kind, raw_end_cause, reason_val,
        pub_verified_val,
    ) in ep_rows:
        gk = str(raw_gk) if raw_gk else f"ep:{raw_key or ''}:{eid}"
        all_groups.add(gk)

        books = books_cache.get(raw_books)
        if books is None:
            books = _parse_books(raw_books)
            books_cache[raw_books] = books

        if raw_gk in gk_market_cache:
            raw_market = gk_market_cache[raw_gk]
        else:
            raw_market = _market_from_group_key(raw_gk)
            gk_market_cache[raw_gk] = raw_market

        ep_blob_tuple = ep_blobs.get(int(eid)) if ep_blobs else None
        if not raw_market and ep_blob_tuple is not None:
            raw_market = _market_from_blobs(*ep_blob_tuple)
        market_family = extract_market_family(raw_market)

        state = str(state_val or "active")
        is_closed = (state == "invalid") or (state != "interrupted" and raw_end_kind is not None)
        eff_end_kind = str(raw_end_kind) if raw_end_kind else ("ended" if is_closed else None)
        eff_end_cause_raw = _read_cause(raw_end_cause, reason_val, eff_end_kind) if is_closed else None
        eff_end_cause = str(eff_end_cause_raw) if eff_end_cause_raw else None

        since = _finite_num(since_val)
        end_ts: float | None = None
        if is_closed:
            for cand in (ended_val, invalid_at_val, last_val):
                cnum = _finite_num(cand)
                if cnum is not None:
                    end_ts = cnum
                    break
        duration_sec = (end_ts - since) if (is_closed and since is not None and end_ts is not None and end_ts >= since) else None

        ep_verified = (pub_verified_val == 1)
        first_confirm_at: float | None = None
        reval_events: list[dict[str, Any]] = []
        reval_price_kill: str | None = None

        if has_transitions:
            seen_reval_keys: set[tuple[Any, str]] = set()
            prev_refreshing_at: float | None = None
            for (t_at, t_id, t_rstatus, t_rat, t_pub) in tr_rows_by_ep.get(int(eid), ()):
                t_at_num = _finite_num(t_at)
                t_rat_num = _finite_num(t_rat)
                rstatus = str(t_rstatus or "").strip().lower()

                if t_pub == 1 or rstatus == "confirmed":
                    ep_verified = True
                    conf_ts = t_rat_num if (rstatus == "confirmed" and t_rat_num is not None) else t_at_num
                    if conf_ts is not None and (first_confirm_at is None or conf_ts < first_confirm_at):
                        first_confirm_at = conf_ts

                if rstatus == "refreshing":
                    if t_at_num is not None:
                        prev_refreshing_at = t_at_num
                    continue

                if rstatus in _INACTIVE_REVAL_STATUSES:
                    continue

                dedup_key = (t_rat_num, rstatus)
                if dedup_key in seen_reval_keys:
                    continue
                seen_reval_keys.add(dedup_key)

                t_blob = tr_blobs.get(t_id)
                rv = _extract_reval_from_blob(t_blob) if t_blob else None

                ep_lat = _extract_episode_reval_latency_sec(rv, t_rat_num or t_at_num, prev_refreshing_at)
                per_book_lat, per_book_fail = _extract_per_book_reval_info(rv, books, ep_lat)
                ep_fail_reason = (
                    _normalize_reval_reason(rv.get("reason") if rv else None, rv.get("cause") if rv else None)
                    if rstatus != "confirmed"
                    else ""
                )
                pk = _price_kill_cause_from_reval(rv)
                if pk is not None and reval_price_kill is None:
                    reval_price_kill = pk

                reval_events.append({
                    "status": rstatus,
                    "per_book_lat": per_book_lat,
                    "per_book_fail": per_book_fail,
                    "ep_fail_reason": ep_fail_reason or rstatus,
                })
                prev_refreshing_at = None
        else:
            # Minimal schema without `transitions` table: inspect latest snapshot if present
            latest_summary = ep_blob_tuple[1] if ep_blob_tuple is not None else None
            latest_data = ep_blob_tuple[3] if ep_blob_tuple is not None else None
            rec_latest = _safe_decode(latest_data) if latest_data else (
                _safe_decode(latest_summary) if latest_summary else {}
            )
            rv = rec_latest.get("revalidation") if isinstance(rec_latest, dict) else None
            if isinstance(rv, dict):
                rstatus = str(rv.get("status") or "").strip().lower()
                if rstatus == "confirmed":
                    ep_verified = True
                    conf_ts = _finite_num(rv.get("completed_at"))
                    if conf_ts is not None:
                        first_confirm_at = conf_ts
                if rstatus and rstatus not in _INACTIVE_REVAL_STATUSES:
                    ep_lat = _extract_episode_reval_latency_sec(rv, _finite_num(rv.get("completed_at")), None)
                    per_book_lat, per_book_fail = _extract_per_book_reval_info(rv, books, ep_lat)
                    pk = _price_kill_cause_from_reval(rv)
                    if pk is not None:
                        reval_price_kill = pk
                    reval_events.append({
                        "status": rstatus,
                        "per_book_lat": per_book_lat,
                        "per_book_fail": per_book_fail,
                        "ep_fail_reason": _normalize_reval_reason(rv.get("reason"), rv.get("cause"))
                        if rstatus != "confirmed" else "",
                    })

        if eff_end_cause == "operator_incorrect_match":
            ep_verified = False

        if ep_verified:
            verified_groups.add(gk)

        price_kill_cause: str | None = None
        if eff_end_cause in PRICE_CHANGE_KILL_CAUSES:
            price_kill_cause = eff_end_cause
        elif reval_price_kill is not None:
            price_kill_cause = reval_price_kill

        ttc_sec = (
            (first_confirm_at - since)
            if (since is not None and first_confirm_at is not None and first_confirm_at >= since)
            else None
        )
        post_confirm_sec = (
            (end_ts - first_confirm_at)
            if (is_closed and end_ts is not None and first_confirm_at is not None and end_ts >= first_confirm_at)
            else None
        )

        for bk in books:
            _record_episode_into_bucket(
                book_buckets[bk],
                gk=gk,
                verified=ep_verified,
                book=bk,
                reval_events=reval_events,
                is_closed=is_closed,
                end_kind=eff_end_kind,
                end_cause=eff_end_cause,
                price_kill_cause=price_kill_cause,
                duration_sec=duration_sec,
                ttc_sec=ttc_sec,
                post_confirm_sec=post_confirm_sec,
            )
            _record_episode_into_bucket(
                family_buckets[(bk, market_family)],
                gk=gk,
                verified=ep_verified,
                book=bk,
                reval_events=reval_events,
                is_closed=is_closed,
                end_kind=eff_end_kind,
                end_cause=eff_end_cause,
                price_kill_cause=price_kill_cause,
                duration_sec=duration_sec,
                ttc_sec=ttc_sec,
                post_confirm_sec=post_confirm_sec,
            )

    episodes_total = len(ep_rows)
    total_unique = len(all_groups)
    total_verified = len(verified_groups)

    bookmakers_out: list[dict[str, Any]] = []
    for bk, bucket in sorted(
        book_buckets.items(),
        key=lambda kv: (-kv[1].episodes, -len(kv[1].unique_groups), kv[0]),
    ):
        row = {"bookmaker": bk, **bucket.to_metrics(threshold)}
        row["realized"] = realized_by_book.get(canonical_book_key(bk)) if bt_meta["included"] else None
        bookmakers_out.append(row)

    by_family_out: list[dict[str, Any]] = []
    for (bk, fam), bucket in sorted(
        family_buckets.items(),
        key=lambda kv: (-kv[1].episodes, -len(kv[1].unique_groups), kv[0][0], kv[0][1]),
    ):
        by_family_out.append({
            "bookmaker": bk,
            "market_family": fam,
            **bucket.to_metrics(threshold),
        })

    return {
        "available": True,
        "scope": SCOPE_LABEL,
        "low_sample_threshold": threshold,
        "episodes_total": episodes_total,
        "excluded": excluded,
        "bettracker": bt_meta,
        "summary": {
            "unique_opportunities": total_unique,
            "episodes_total": episodes_total,
            "verified_opportunities": total_verified,
            "verification_rate_pct": _pct(total_verified, total_unique),
            "verification_n": total_unique,
            "low_sample_warning": total_unique < threshold,
        },
        "bookmakers": bookmakers_out,
        "by_bookmaker_market_family": by_family_out,
    }


def _encode_scorecard_json(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str).encode()


class _ScorecardCacheEntry:
    __slots__ = ("watermark", "expires_at", "base_payload", "json_unavailable", "json_locked")

    def __init__(
        self,
        watermark: tuple[Any, ...],
        expires_at: float,
        base_payload: dict[str, Any],
    ) -> None:
        self.watermark = watermark
        self.expires_at = expires_at
        self.base_payload = base_payload
        self.json_unavailable = _encode_scorecard_json(base_payload)
        locked_payload = {**base_payload, "bettracker": {"included": False, "status": "locked"}}
        self.json_locked = _encode_scorecard_json(locked_payload)


class ScorecardCache:
    """Thread-safe, strictly read-only TTL + multi-process SQLite watermark cache.

    Invalidation guarantees (zero stale reads):
    - Live WAL DBs (`-wal`/`-shm` present): checks `PRAGMA data_version` on a
      dedicated read-only (`?mode=ro`, `PRAGMA query_only = ON`, no open
      transaction) watcher connection + DB/WAL stat signature + in-process
      `ArbHistory.write_generation`. Any committed write — whether from the same
      process (`inspector`), another process (`scanner`), or an external SQLite
      client — immediately advances the watermark and invalidates the cache.
    - Closed or `0444` read-only DBs (no `-wal`/`-shm` sidecars): NEVER opens a
      non-immutable SQLite connection (zero `-wal`/`-shm`/`-journal` files ever
      created); checks `(st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns)` +
      the 20-byte SQLite header change-counter slice (`[24:44]`) + in-process
      `write_generation`.
    - Captures the watermark BEFORE querying and verifies it is unchanged AFTER
      querying so a concurrent write mid-scan can never be cached under a newer
      watermark.
    - BetTracker realized metrics are applied cleanly on top of the cached
      `arb_history` base so locked/unavailable responses return pre-encoded JSON
      bytes in sub-millisecond time while unlocked BetTracker metrics stay fresh.
    """

    def __init__(
        self,
        *,
        ttl_sec: float = DEFAULT_CACHE_TTL_SEC,
        max_entries: int = DEFAULT_CACHE_MAX_ENTRIES,
        clock=time.monotonic,
    ) -> None:
        self._ttl_sec = max(0.0, float(ttl_sec))
        self._max_entries = max(1, int(max_entries))
        self._clock = clock
        self._lock = threading.RLock()
        self._entries: OrderedDict[tuple[str | None, int], _ScorecardCacheEntry] = OrderedDict()
        self._watchers: dict[str, tuple[tuple[int, int], sqlite3.Connection]] = {}
        self._inflight: dict[tuple[str | None, int], threading.Event] = {}
        self.hits = 0
        self.misses = 0

    def invalidate(self) -> None:
        """Drop all cached scorecard entries immediately."""
        with self._lock:
            self._entries.clear()

    def close(self) -> None:
        """Close all read-only watcher connections and clear cached entries."""
        with self._lock:
            self._entries.clear()
            for _path, (_fid, con) in list(self._watchers.items()):
                try:
                    con.close()
                except sqlite3.Error:
                    pass
            self._watchers.clear()

    def _close_watcher_locked(self, abs_path: str) -> None:
        prev = self._watchers.pop(abs_path, None)
        if prev is not None:
            try:
                prev[1].close()
            except sqlite3.Error:
                pass

    def _read_data_version_locked(self, abs_path: str, file_id: tuple[int, int]) -> int | None:
        existing = self._watchers.get(abs_path)
        if existing is not None and existing[0] != file_id:
            self._close_watcher_locked(abs_path)
            existing = None
        if existing is None:
            quoted = urllib.parse.quote(abs_path, safe="/")
            try:
                con = sqlite3.connect(
                    f"file:{quoted}?mode=ro",
                    uri=True,
                    isolation_level=None,
                    check_same_thread=False,
                    timeout=1.0,
                )
            except sqlite3.Error:
                return None
            try:
                con.execute("PRAGMA query_only = ON")
                con.execute("PRAGMA busy_timeout = 1000")
            except sqlite3.Error:
                try:
                    con.close()
                except sqlite3.Error:
                    pass
                return None
            except BaseException:
                try:
                    con.close()
                except sqlite3.Error:
                    pass
                raise
            self._watchers[abs_path] = (file_id, con)
        else:
            con = existing[1]
        try:
            row = con.execute("PRAGMA data_version").fetchone()
            return int(row[0]) if row else None
        except sqlite3.Error:
            self._close_watcher_locked(abs_path)
            return None

    def _watermark_locked(self, abs_path: str | None, write_gen: int | None) -> tuple[Any, ...]:
        if not abs_path:
            return ("none", write_gen)
        try:
            st = os.stat(abs_path)
        except OSError:
            self._close_watcher_locked(abs_path)
            return ("missing", write_gen)
        file_id = (st.st_dev, st.st_ino)
        wal_path = abs_path + "-wal"
        shm_path = abs_path + "-shm"
        try:
            wst = os.stat(wal_path)
            wal_sig: tuple[int, int, int] | None = (wst.st_ino, wst.st_size, wst.st_mtime_ns)
        except OSError:
            wal_sig = None
        has_shm = os.path.exists(shm_path)
        if wal_sig is not None or has_shm:
            dv = self._read_data_version_locked(abs_path, file_id)
            if dv is None:
                return ("uncacheable", object())
            return ("wal", file_id, st.st_size, st.st_mtime_ns, wal_sig, dv, write_gen)
        self._close_watcher_locked(abs_path)
        try:
            with open(abs_path, "rb") as fh:
                hdr = fh.read(44)[24:44]
        except OSError:
            return ("uncacheable", object())
        return ("static", file_id, st.st_size, st.st_mtime_ns, st.st_ctime_ns, hdr, write_gen)

    @staticmethod
    def _normalize_path(history_path: str | os.PathLike | None) -> str | None:
        if not history_path:
            return None
        try:
            fs_path = os.fspath(history_path)
        except TypeError:
            return None
        if not isinstance(fs_path, str) or not fs_path or fs_path == ":memory:":
            return None
        return os.path.abspath(fs_path)

    @staticmethod
    def _write_gen(history_obj: Any) -> int | None:
        if history_obj is None:
            return None
        gen = getattr(history_obj, "write_generation", None)
        return int(gen) if isinstance(gen, int) and not isinstance(gen, bool) else None

    def _get_base_entry(
        self,
        history_path: str | os.PathLike | None,
        threshold: int,
        history_obj: Any = None,
    ) -> _ScorecardCacheEntry:
        abs_path = self._normalize_path(history_path)
        cache_key = (abs_path, threshold)

        for _attempt in range(2):
            with self._lock:
                now = float(self._clock())
                wm_before = self._watermark_locked(abs_path, self._write_gen(history_obj))
                entry = self._entries.get(cache_key)
                if (
                    entry is not None
                    and wm_before[0] != "uncacheable"
                    and entry.watermark == wm_before
                    and now < entry.expires_at
                ):
                    self._entries.move_to_end(cache_key)
                    self.hits += 1
                    return entry
                wait_ev = self._inflight.get(cache_key)
                if wait_ev is None:
                    own_ev = threading.Event()
                    self._inflight[cache_key] = own_ev
                    self.misses += 1
                    break
            # Another thread is computing this exact key; wait for it and re-check watermark.
            wait_ev.wait(timeout=30.0)
        else:
            with self._lock:
                now = float(self._clock())
                wm_before = self._watermark_locked(abs_path, self._write_gen(history_obj))
                entry = self._entries.get(cache_key)
                if (
                    entry is not None
                    and wm_before[0] != "uncacheable"
                    and entry.watermark == wm_before
                    and now < entry.expires_at
                ):
                    self._entries.move_to_end(cache_key)
                    self.hits += 1
                    return entry
                own_ev = threading.Event()
                self._inflight[cache_key] = own_ev
                self.misses += 1

        try:
            base_payload = scorecard(abs_path, low_sample_threshold=threshold)
            fresh_entry = _ScorecardCacheEntry(
                watermark=wm_before,
                expires_at=0.0,
                base_payload=base_payload,
            )
            with self._lock:
                wm_after = self._watermark_locked(abs_path, self._write_gen(history_obj))
                if (
                    self._ttl_sec > 0.0
                    and wm_before[0] != "uncacheable"
                    and wm_after == wm_before
                ):
                    fresh_entry.expires_at = float(self._clock()) + self._ttl_sec
                    self._entries[cache_key] = fresh_entry
                    self._entries.move_to_end(cache_key)
                    while len(self._entries) > self._max_entries:
                        self._entries.popitem(last=False)
            return fresh_entry
        finally:
            with self._lock:
                if self._inflight.get(cache_key) is own_ev:
                    self._inflight.pop(cache_key, None)
            own_ev.set()

    @staticmethod
    def _merge_bettracker(
        base_payload: dict[str, Any],
        realized_by_book: dict[str, dict[str, Any]],
        bt_meta: dict[str, Any],
    ) -> dict[str, Any]:
        merged = copy.deepcopy(base_payload)
        merged["bettracker"] = dict(bt_meta)
        if bt_meta.get("included"):
            for row in merged["bookmakers"]:
                row["realized"] = realized_by_book.get(canonical_book_key(row["bookmaker"]))
        return merged

    def get(
        self,
        history_path: str | os.PathLike | None,
        *,
        bettracker_db: Any = None,
        bettracker_metrics: dict[str, Any] | None = None,
        low_sample_threshold: int = DEFAULT_LOW_SAMPLE_THRESHOLD,
        history_obj: Any = None,
    ) -> dict[str, Any]:
        """Return a fresh scorecard dict (defensive copy) backed by the watermark cache."""
        threshold = _normalize_threshold(low_sample_threshold)
        realized_by_book, bt_meta = _load_optional_bettracker(
            bettracker_db, bettracker_metrics, threshold
        )
        entry = self._get_base_entry(history_path, threshold, history_obj=history_obj)
        return self._merge_bettracker(entry.base_payload, realized_by_book, bt_meta)

    def get_json_bytes(
        self,
        history_path: str | os.PathLike | None,
        *,
        bettracker_db: Any = None,
        bettracker_metrics: dict[str, Any] | None = None,
        low_sample_threshold: int = DEFAULT_LOW_SAMPLE_THRESHOLD,
        history_obj: Any = None,
    ) -> bytes:
        """Return UTF-8 JSON bytes identical to `json.dumps(scorecard(...))`.

        For locked or unavailable BetTracker (the common case), returns immutable
        pre-encoded UTF-8 JSON bytes directly without copying or re-serializing.
        """
        threshold = _normalize_threshold(low_sample_threshold)
        realized_by_book, bt_meta = _load_optional_bettracker(
            bettracker_db, bettracker_metrics, threshold
        )
        entry = self._get_base_entry(history_path, threshold, history_obj=history_obj)
        if not bt_meta["included"]:
            if bt_meta["status"] == "locked":
                return entry.json_locked
            if bt_meta["status"] == "unavailable":
                return entry.json_unavailable
        merged = {
            **entry.base_payload,
            "bettracker": bt_meta,
            "bookmakers": [
                {
                    **row,
                    "realized": realized_by_book.get(canonical_book_key(row["bookmaker"]))
                    if bt_meta["included"]
                    else None,
                }
                for row in entry.base_payload["bookmakers"]
            ],
        }
        return _encode_scorecard_json(merged)


__all__ = [
    "DEFAULT_CACHE_MAX_ENTRIES",
    "DEFAULT_CACHE_TTL_SEC",
    "DEFAULT_LOW_SAMPLE_THRESHOLD",
    "PRICE_CHANGE_KILL_CAUSES",
    "ScorecardCache",
    "canonical_book_key",
    "extract_market_family",
    "scorecard",
]
