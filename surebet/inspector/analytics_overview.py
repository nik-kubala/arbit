"""Small projections for the operator UI. Never return event, account or decision data."""
from __future__ import annotations

import logging
import math
import sqlite3
import time
from collections import Counter
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import parse_qsl

from ..bookmaker_registry import BOOK_KEYS, DISPLAY_NAMES, SK_BOOKS
from ..ingestion.contract import CLOCK_AHEAD_SEC
from .quality import TERMINAL as _QUALITY_TERMINAL

log = logging.getLogger("surebet.inspector.analytics_overview")

WINDOWS = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}


def window_from_query(query: str) -> str:
    if not query:
        return "24h"
    pairs = parse_qsl(query, strict_parsing=True, keep_blank_values=True, max_num_fields=1)
    if len(pairs) != 1 or pairs[0][0] != "window" or pairs[0][1] not in WINDOWS:
        raise ValueError("invalid_window")
    return pairs[0][1]


@contextmanager
def _snapshot(path):
    if not path or path == ":memory:":
        raise ValueError("unavailable")
    uri = Path(path).absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        deadline = time.monotonic() + 2
        db.set_progress_handler(lambda: time.monotonic() > deadline, 10000)
        db.execute("BEGIN")
        yield db


def _roi(value):
    return round(value, 4) if type(value) in (int, float) and math.isfinite(value) else None


def _opportunities(path, start, now):
    where = """lane IN ('A','scanner') AND (live IS NULL OR live=0)
               AND since BETWEEN ? AND ?"""
    with _snapshot(path) as db:
        total, n, mean, best = db.execute(
            f"SELECT count(*), count(profit), avg(profit), max(profit) FROM episodes WHERE {where}",
            (start, now)).fetchone()
        pairs = []
        # Filter before ranking. A malformed stored key must never become UI text.
        for key, count, roi in db.execute(f"""
                SELECT books, count(*), avg(profit) FROM episodes WHERE {where}
                AND length(books)-length(replace(books,'|',''))=3
                GROUP BY books ORDER BY count(*) DESC, books""", (start, now)):
            if not isinstance(key, str):
                continue
            books = key.strip("|").split("|")
            if len(set(books)) == len(books) == 2 and all(b in DISPLAY_NAMES for b in books):
                pairs.append(dict(books=[DISPLAY_NAMES[b] for b in books], count=count, roi=_roi(roi)))
                if len(pairs) == 5:
                    break
        return dict(count=total, roi_count=n, roi=_roi(mean), best_roi=_roi(best), pairs=pairs)


def _book_map(hub):
    fn = getattr(hub, "books", None)
    if not callable(fn):
        return {}
    try:
        payload = fn()
    except Exception as exc:  # noqa: BLE001 — optional diagnostic source must never fail overview
        log.warning("analytics overview books unavailable (%s)", type(exc).__name__)
        return {}
    rows = payload.get("books") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return {}
    return {
        r["bookmaker"]: r
        for r in rows
        if isinstance(r, dict) and isinstance(r.get("bookmaker"), str)
    }


def _is_prematch_source(src):
    if not isinstance(src, dict):
        return False
    native = src.get("native")
    raw = str(native if isinstance(native, str) and native else src.get("source") or "")
    tail = raw.rsplit("/", 1)[-1]
    if tail == "live" or tail.endswith((":live", "-live")):
        return type(src.get("prematch")) is int and src["prematch"] > 0
    return True


def _collector(book, ops, now, book_row=None):
    key = BOOK_KEYS[book]
    state = (ops.get("bookmaker_states") or {}).get(key) or {}
    rows = [r for r in (ops.get("quality") or {}).get("rows", [])
            if isinstance(r, dict) and r.get("bookmaker") == book and r.get("mode") == "prematch"]
    # Sources can overlap. Use the largest observed catalogue, never their sum.
    pm_sources = [s for s in (book_row.get("sources") or []) if _is_prematch_source(s)] \
        if isinstance(book_row, dict) else []
    active_pm = [s for s in pm_sources if s.get("available") is True and s.get("reachable") is not False]
    active_pm_healthy = [
        s for s in active_pm
        if type(s.get("prematch")) is int and s["prematch"] > 0
    ]
    terminal_sources = {r.get("source") for r in rows if r.get("state") in _QUALITY_TERMINAL}
    unblocked_active_pm = [
        s for s in active_pm_healthy
        if None not in terminal_sources and s.get("source") not in terminal_sources
    ]
    # A fresh quality sample can also establish a healthy source without hub.books().
    non_terminal = [r for r in rows if r.get("source") not in terminal_sources]
    has_fresh_coverage = any(
        r.get("stale") is False
        and type((r.get("coverage") or {}).get("received")) is int
        and r["coverage"]["received"] > 0
        for r in non_terminal
    )
    live_rows = non_terminal if unblocked_active_pm or has_fresh_coverage else rows
    timestamps = [((r.get("freshness") or {}).get("market") or {}).get("newest_at") for r in live_rows]
    newest = max((t for t in timestamps if type(t) in (float, int) and 0 < t <= now + CLOCK_AHEAD_SEC), default=None)
    counts = [(r.get("coverage") or {}).get("received") for r in live_rows]
    received = max((n for n in counts if type(n) is int and n >= 0), default=None)
    unblocked_counts = [s["prematch"] for s in unblocked_active_pm]
    active_pm_counts = [s["prematch"] for s in active_pm if type(s.get("prematch")) is int and s["prematch"] >= 0]
    pm_counts = [s["prematch"] for s in pm_sources if type(s.get("prematch")) is int and s["prematch"] >= 0]
    if not pm_counts and isinstance(book_row, dict) and pm_sources:
        cov_pm = (book_row.get("coverage") or {}).get("prematch")
        if type(cov_pm) is int and cov_pm >= 0:
            pm_counts = [cov_pm]
    if unblocked_counts:
        active_max = max(unblocked_counts)
        if received is None or received == 0 or all(r.get("stale") is not False for r in live_rows):
            received = active_max
    elif active_pm_counts:
        active_max = max(active_pm_counts)
        if received is None or (active_max > 0 and (received == 0 or all(r.get("stale") is not False for r in live_rows))):
            received = active_max
    elif received is None and pm_counts:
        received = max(pm_counts)
    raw_state = state.get("state")
    if state.get("access_state") == "access_stop":
        status = "access_stop"
    elif raw_state in ("blocked", "disabled", "stopped"):
        status = raw_state
    elif unblocked_active_pm:
        status = "available"
    elif raw_state == "unavailable":
        status = "available" if has_fresh_coverage else "unavailable"
    elif live_rows:
        status = "stale" if any(r.get("stale") is not False for r in live_rows) else "available"
    elif isinstance(book_row, dict) and (
        book_row.get("state") == "unreachable"
        or (pm_sources and all(s.get("reachable") is False for s in pm_sources))
    ):
        status = "unavailable"
    elif pm_sources:
        status = "stale"
    else:
        status = "unknown"
    return dict(bookmaker=book, name=DISPLAY_NAMES[book], state=status, events=received,
                age_seconds=max(0, int(now - newest)) if newest is not None else None)


def overview(path, hub, window, now):
    try:
        opportunities = _opportunities(path, now - WINDOWS[window], now)
    except (OSError, sqlite3.Error, ValueError):
        opportunities = None
    try:
        ops = hub.ops_view()
        if not isinstance(ops, dict):
            ops = {}
    except Exception as exc:  # noqa: BLE001 — optional diagnostic source must never fail overview
        log.warning("analytics overview ops unavailable (%s)", type(exc).__name__)
        ops = {}
    books = _book_map(hub)
    collectors = [_collector(book, ops, now, books.get(book)) for book in SK_BOOKS]
    return dict(window=window, opportunities=opportunities, collectors=collectors)


def _skip_label(reason):
    from ..execution.pilot_exec_bridge import SKIP_REASON_LABELS_SK, classify_skip_reason

    code, _ = classify_skip_reason(reason.split(","))
    # The classifier's fallback label can contain arbitrary input.
    return SKIP_REASON_LABELS_SK.get(code) or {
        "book_disabled": "Vypnutá stávkovka",
        "unsupported_pair": "Nepodporovaná dvojica",
        "rounded_roi_floor": "Nízky výnos po zaokrúhlení",
        "snapshot_superseded": "Medzitým sa zmenila ponuka",
        "selection_proof_missing": "Chýbajúce potvrdenie výberu",
    }.get(code, "Iné dôvody")


def automation(path, window, now):
    """Count successful attempts, deduplicated skip decisions and ended episodes.

    An ENDED receipt also follows successful submissions and dry runs, which record
    no submit intent. Exclude both, even if the attempt started before the window.
    """
    bounds = (now - WINDOWS[window], now)
    try:
        with _snapshot(path) as db:
            completed, = db.execute("""SELECT count(*) FROM pilot_attempts
                WHERE status IN ('HEDGED','DRY_RUN_COMPLETE') AND finished_at BETWEEN ? AND ?""",
                bounds).fetchone()
            ended, = db.execute("""WITH reached AS (
                SELECT attempt_id FROM pilot_submit_intents
                UNION SELECT attempt_id FROM pilot_attempts WHERE status IN ('HEDGED','DRY_RUN_COMPLETE'))
                SELECT count(DISTINCT episode_id) FROM pilot_decisions
                WHERE status IN ('ENDED','CENSORED','INTERRUPTED') AND last_at BETWEEN ? AND ?
                AND episode_id NOT IN (SELECT d.episode_id FROM pilot_decisions d
                                       JOIN reached r ON r.attempt_id=d.attempt_id)""", bounds).fetchone()
            reasons = Counter()
            for reason, count in db.execute("""SELECT reason, count(*) FROM pilot_decisions
                    WHERE status='SKIP' AND last_at BETWEEN ? AND ? GROUP BY reason ORDER BY reason""", bounds):
                reasons[_skip_label(reason)] += count
        return dict(window=window, available=True, completed=completed, skipped=sum(reasons.values()),
                    ended_before_submit=ended,
                    reasons=[dict(label=k, count=n) for k, n in reasons.most_common(5)])
    except (OSError, sqlite3.Error, ValueError):
        return dict(window=window, available=False)
