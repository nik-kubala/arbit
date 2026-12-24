"""Collection metrics at the Inspector boundary; never observations from export timestamps."""
from __future__ import annotations

import json
import math
import os
import sqlite3
import zlib
from bisect import bisect_left
from collections import Counter, deque
from contextlib import closing
from dataclasses import dataclass, field

from ..ingestion import bridge
from ..ingestion.contract import CLOCK_AHEAD_SEC, OPEN, market_confirmed_at

AGE_BANDS = (30, 120, 600)
BAND_KEYS = ("age_lt_30", "age_lt_120", "age_lt_600", "age_gte_600")
# Fine to 10 minutes; bounded approximation thereafter. Freshness/expiration counts remain exact.
TERMINAL = {"denied", "rate_limited", "auth_required", "blocked", "disabled", "off", "stopped"}
BOUNDS = tuple(range(1, 601, 2)) + (600,) + tuple(range(630, 3601, 30)) + tuple(range(3660, 86401, 60))
COUNTS = ("price", "unchanged", "event_new", "market_new", "selection_new", "market_removed",
          "market_suspended", "selection_removed", "selection_suspended", "refreshed", "confirmed_selections")
WINDOWS = (1, 5, 60)
SAMPLE_SEC = 60
MAX_ROWS = 300
MAX_POINT_BYTES = 32768   # at most 1440 compressed aggregate-only records, no price or event history


def number(value):
    return value if type(value) in (int, float) and math.isfinite(value) else None


def market_time(fixture, market):
    # Nula je pre históriu aj histogram neznámy čas, nie čerstvá hlavička.
    return market_confirmed_at(fixture, market)[0] or 0.0


def pct(n, denominator):
    return 100 * n / denominator if denominator else None


@dataclass(slots=True)
class Ages:
    bins: Counter = field(default_factory=Counter)
    bands: list = field(default_factory=lambda: [0] * 4)
    fresh: int = 0
    expired: int = 0
    unknown: int = 0
    max: float | None = None

    def add(self, age, expired, n=1):
        if age is None:
            self.unknown += n
            return
        self.fresh += 0 if expired else n
        self.expired += n if expired else 0
        self.max = age if self.max is None else max(self.max, age)
        self.bands[(age >= 30) + (age >= 120) + (age >= 600)] += n
        self.bins[bisect_left(BOUNDS, age)] += n

    def view(self):
        known = self.fresh + self.expired
        quantile = dict.fromkeys(("p50", "p90", "p95", "p99"))
        if known:
            ranks = deque((math.ceil(known * q), key) for key, q in
                          (("p50", .50), ("p90", .90), ("p95", .95), ("p99", .99)))
            total = 0
            for i, count in sorted(self.bins.items()):
                total += count
                while ranks and ranks[0][0] <= total:
                    _, key = ranks.popleft()
                    quantile[key] = min(BOUNDS[i], self.max) if i < len(BOUNDS) else self.max
        return {**quantile, "max": self.max, "fresh": self.fresh, "expired": self.expired, "unknown": self.unknown,
                "fresh_pct": pct(self.fresh, known), "expired_pct": pct(self.expired, known),
                "bands": dict(zip(BAND_KEYS, self.bands))}


@dataclass(slots=True)
class Scope:
    fixtures: int = 0
    markets: int = 0
    selections: int = 0
    complete: int = 0
    partial: int = 0
    unknown: int = 0
    eligible: int = 0
    priced: int = 0
    expired_classified: int = 0
    started_prematch: int = 0
    sports: set = field(default_factory=set)
    mapped_sports: set = field(default_factory=set)
    competitions: set = field(default_factory=set)
    fixture_age: Ages = field(default_factory=Ages)
    market_age: Ages = field(default_factory=Ages)
    selection_age: Ages = field(default_factory=Ages)
    newest_at: float | None = None       # najnovšie potvrdenie ponúkaného trhu (nie príjem dávky)

    def add(self, f, now, validate_eligible, cache, rejected_markets, passive):
        self.fixtures += 1
        self.markets += len(f.markets)
        self.sports.add(f.sport_raw)
        if f.sport:
            self.mapped_sports.add(f.sport)
        competition = f.competition_id or f.competition
        if competition:
            self.competitions.add((f.sport_raw, competition))
        if f.complete and (f.declared_markets == len(f.markets) or
                           f.declared_markets is None and not rejected_markets):
            self.complete += 1
        elif (not passive and not f.complete and f.markets or
              f.declared_markets is not None and f.declared_markets > len(f.markets)):
            self.partial += 1
        else:
            self.unknown += 1
        oldest = None
        expired = unknown = priced = eligible = False
        # Retained prematch rows still count towards coverage, not the age of refreshable prices.
        started = not f.live and f.start is not None and f.start <= now
        self.started_prematch += started
        opened = f.status == OPEN and not started
        for m in f.markets:
            self.selections += len(m.selections)
            if not opened or m.status != OPEN:
                continue
            offered = sum(s.offered for s in m.selections)
            if not offered:
                continue
            stamp = market_time(f, m)
            ttl = f.max_age if m.max_age is None else m.max_age
            raw_age = now - stamp
            age = max(0.0, raw_age) if stamp > 0 and raw_age >= -CLOCK_AHEAD_SEC else None
            late = raw_age > ttl
            key = (age, late)
            # Most bulk replies share the same age/TTL. Keep current sample's common groups only.
            counter = cache.get(key)
            if counter is None:
                counter = [0, 0]
                if len(cache) < 4096:
                    cache[key] = counter
                else:
                    self.market_age.add(age, late)
                    self.selection_age.add(age, late, offered)
            counter[0] += 1
            counter[1] += offered
            if age is None:
                unknown = True
                continue
            oldest = age if oldest is None else max(oldest, age)
            if self.newest_at is None or stamp > self.newest_at:
                self.newest_at = stamp
            expired |= late
            if late and m.semantics is not None:
                self.expired_classified += 1
            priced |= not late
            if validate_eligible and not eligible and not late and m.semantics is not None:
                eligible = bridge._availability(f, m, now) is None
        if oldest is not None or unknown:
            self.fixture_age.add(None if unknown else oldest, expired)
        self.priced += priced
        self.eligible += eligible

    def view(self):
        return {"coverage": {"received": self.fixtures, "complete": self.complete, "partial": self.partial,
                             "unknown": self.unknown, "sports": len(self.sports),
                             "competitions": len(self.competitions), "markets": self.markets,
                             "selections": self.selections},
                "freshness": {"started_prematch": self.started_prematch, "fixture": self.fixture_age.view(),
                              "market": {**self.market_age.view(), "expired_classified": self.expired_classified,
                                         "newest_at": self.newest_at},
                              "selection": self.selection_age.view()},
                "priced": self.priced, "eligible": self.eligible, "mapped_sports": sorted(self.mapped_sports)}


def summarize(fixtures, now, eligible=False, rejected_markets=False, passive=False):
    """One streaming pass over current immutable fixtures; no copied odds or per-odds index."""
    scopes = {}
    caches = {}
    for f in fixtures:
        if f.live not in scopes:
            scopes[f.live], caches[f.live] = Scope(), {}
        scopes[f.live].add(f, now, eligible, caches[f.live], rejected_markets, passive)
    for live, scope in scopes.items():
        for (age, late), (markets, selections) in caches[live].items():
            scope.market_age.add(age, late, markets)
            scope.selection_age.add(age, late, selections)
    return {live: scope.view() for live, scope in scopes.items()}


class MinuteCounts:
    """Completed, contiguous UTC minutes only. Reconnects and gaps never imply measured zero."""
    def __init__(self):
        self.since = None
        self.generation = None
        self.buckets = deque(maxlen=max(WINDOWS) + 1)
        self.totals = Counter()

    def reset(self, now=None):
        self.since = None if now is None else int(now // 60) + 1
        self.generation = now
        self.buckets.clear()
        self.totals.clear()

    def add(self, now, key, n=1):
        if self.since is None or not n:
            return
        self.totals[key] += n
        minute = int(now // 60)
        if minute < self.since:
            return
        if not self.buckets or self.buckets[-1][0] != minute:
            self.buckets.append((minute, Counter()))
        self.buckets[-1][1][key] += n

    def view(self, now):
        end = int(now // 60)
        out = {}
        for n in WINDOWS:
            if self.since is None or self.since > end - n:
                out[str(n)] = None
                continue
            sums = Counter()
            for minute, counts in self.buckets:
                if end - n <= minute < end:
                    sums.update(counts)
            out[str(n)] = {k: round(sums[k] / n, 2) for k in COUNTS}
        return out


def native_inputs(body, name, at):
    """Whitelist existing native measurements. No payload, paths, HTTP headers or messages."""
    book = (body.get("bookmakers") or {}).get(name) or {}
    adapter = book.get("adapter") or {}
    result = {}
    for mode in ("prematch", "live"):
        lane = adapter.get(mode) or {}
        http = lane.get("http") or (adapter.get("http") or {}).get(mode) or {}
        c, f, t = (lane.get(k) or {} for k in ("coverage", "fixtures", "tournaments"))
        s = lane.get("sports") if isinstance(lane.get("sports"), dict) else {}
        st = s.get("tournaments") if isinstance(s.get("tournaments"), dict) else {}
        n, body_bytes = number(http.get("requests")), number(http.get("bytes_body"))
        if not (n is not None or c or f or t):
            continue
        eligible, detailed = number(c.get("eligible")), number(c.get("with_detail"))
        mm = t.get("count_mismatches")
        incomplete_mm = (sum(1 for item in mm if isinstance(item, dict) and (
            item.get("classification") == "incomplete" or (
                (decl := number(item.get("declared"))) is not None
                and (recv := number(item.get("received"))) is not None and recv < decl
            )
        )) if isinstance(mm, list) else None)
        result[mode] = {"at": at, "requests": n,
                        "bytes_per_request": body_bytes / n if n and body_bytes is not None else None,
                        "discovered": eligible,
                        "discovery_complete": c.get("discovery_complete"),
                        "discovery_done": number(t.get("fetched_ok")), "discovery_total": number(t.get("listed")),
                        "tournaments_failed": number(t.get("failed")),
                        "tournaments_pending": number(t.get("pending")),
                        "incomplete_mismatches": incomplete_mm,
                        "sports_ok": number(st.get("ok")), "sports_failed": number(st.get("failed")),
                        "sports_pending": number(st.get("pending")),
                        "sports_error": bool(s.get("error")) if "error" in s else False,
                        "consecutive_failures": number(http.get("consecutive_failures")),
                        "http_terminal": bool(http.get("terminal")) if "terminal" in http else False,
                        "http_paused_until": number(http.get("paused_until")),
                        "first_pending": (eligible - detailed if eligible is not None and detailed is not None
                                          and eligible >= detailed else None),
                        "overdue": number(f.get("overdue")),
                        "pass_at": number(adapter.get("last_pass_at")) if name == "tipos" and mode == "prematch" else None}
    return result


def row_state(
    v_state,
    *,
    available: bool,
    usable: bool,
    v_reasons=(),
    collector_state=None,
    freshness=None,
    coverage=None,
    rate=None,
    native=None,
    now: float | None = None,
):
    """Resolve `ops.quality.rows[].state` while preserving every genuine degradation signal.

    Terminal collector state always wins. A usable, available stream whose producer emitted
    `"degraded"` (e.g. Fortuna PrematchEngine minor catalogue-completeness drift) normalizes to
    `"ok"` ONLY when Inspector observes positive proof of healthy ingestion and zero genuine
    degradation signals (fresh quotes active, zero expired quotes, fresh rate without errors
    or backoff, no overdue backlog, no severe partial/empty catalogue, no systemic structure
    failures/stalls, no health reasons).
    """
    if collector_state in TERMINAL:
        return collector_state
    if v_state != "degraded":
        return v_state
    if not available or not usable or v_reasons:
        return "degraded"
    if not isinstance(freshness, dict):
        return "degraded"
    sel = freshness.get("selection") or {}
    mkt = freshness.get("market") or {}
    sel_fresh = number(sel.get("fresh")) or 0
    sel_expired = number(sel.get("expired")) or 0
    mkt_fresh = number(mkt.get("fresh")) or 0
    mkt_expired = number(mkt.get("expired")) or 0
    mkt_unknown = number(mkt.get("unknown")) or 0
    if sel_fresh <= 0 or mkt_fresh <= 0 or sel_expired > 0 or mkt_expired > 0:
        return "degraded"
    if mkt_unknown > 0 and (mkt_unknown / (mkt_fresh + mkt_unknown)) >= 0.10:
        return "degraded"
    if not isinstance(rate, dict) or rate.get("stale") is not False:
        return "degraded"
    obs_rps = number(rate.get("observed_rps"))
    if obs_rps is None or obs_rps <= 0:
        return "degraded"
    err_rate = number(rate.get("error_rate"))
    if err_rate is not None and err_rate >= 0.05:
        return "degraded"
    backoff_until = number(rate.get("backoff_until"))
    if backoff_until is not None and (now is None or backoff_until > now):
        return "degraded"
    cov = coverage if isinstance(coverage, dict) else {}
    overdue = number(cov.get("overdue"))
    received = number(cov.get("received")) or 0
    discovered = number(cov.get("discovered"))
    first_pending = number(cov.get("first_pending"))
    if discovered is not None and discovered > 0:
        if received <= 0:
            return "degraded"
        if first_pending is not None and first_pending >= 25 and (first_pending / discovered) >= 0.25:
            return "degraded"
    if overdue is not None and overdue > 0:
        if received <= 0 or overdue >= 25 or (overdue / received) >= 0.05:
            return "degraded"
    if isinstance(native, dict):
        if native.get("http_terminal") or native.get("sports_error"):
            return "degraded"
        paused_until = number(native.get("http_paused_until"))
        if paused_until is not None and (now is None or paused_until > now):
            return "degraded"
        consec = number(native.get("consecutive_failures"))
        if consec is not None and consec >= 5:
            return "degraded"
        t_fail = number(native.get("tournaments_failed"))
        t_ok = number(native.get("discovery_done"))
        t_pend = number(native.get("tournaments_pending"))
        t_listed = number(native.get("discovery_total"))
        if discovered is not None and discovered == 0 and (
            (t_listed or 0) > 0 or (t_ok or 0) > 0 or (t_pend or 0) > 0
        ):
            return "degraded"
        if t_fail is not None and t_fail > 0:
            t_total = (t_ok or 0) + t_fail
            if (t_ok or 0) == 0 or (t_fail / t_total) >= 0.25:
                return "degraded"
        if t_pend is not None and t_pend > 0:
            t_all = (t_ok or 0) + t_pend + (t_fail or 0)
            if (t_ok or 0) == 0 or (t_pend / t_all) >= 0.25:
                return "degraded"
        inc_mm = number(native.get("incomplete_mismatches"))
        if inc_mm is not None and inc_mm > 0:
            active_t = (t_ok or 0) + (t_pend or 0) + (t_fail or 0)
            t_denom = max(1, active_t if active_t > 0 else (t_listed or 0))
            if inc_mm >= max(10, 0.25 * t_denom):
                return "degraded"
        sp_fail = number(native.get("sports_failed"))
        sp_ok = number(native.get("sports_ok"))
        sp_pend = number(native.get("sports_pending"))
        if sp_fail is not None and sp_fail > 0:
            sp_total = (sp_ok or 0) + sp_fail
            if (sp_ok or 0) == 0 or (sp_fail / sp_total) >= 0.25:
                return "degraded"
        if sp_pend is not None and sp_pend > 0:
            sp_all = (sp_ok or 0) + sp_pend + (sp_fail or 0)
            if (sp_ok or 0) == 0 or (sp_pend / sp_all) >= 0.25:
                return "degraded"
    return "ok"


def passive_source(book, source):
    return (book == "Bet365" and source.startswith("capture-") and source.endswith((":prematch", ":live"))
            or book == "TipsportSK" and source == "live")

def request_rate(entries, book, mode, source, collector, *, native=None):
    matches = []
    for entry in entries:
        if entry["bookmaker"] != book or entry.get("auxiliary"):
            continue
        if (native and not collector and source == mode and entry["transport"] == "native"
                and entry["producer"] == native and mode in (entry.get("path") or "").split(".")):
            matches.append(entry)
        elif entry["transport"] == "browser" and collector and entry["producer"] == collector["site"] and (
                entry["source"] == collector["name"]):
            matches.append(entry)
        elif entry["transport"] == "passive" and entry["source"] == source:
            matches.append(entry)
    return matches[0] if len(matches) == 1 else None


def coverage_fields(v, cov, mode, native, collector, *, mixed):
    data = {**cov, "discovered": None, "first_pending": None, "refresh_pending": None, "overdue": None,
            "overdue_unit": None, "discovery_complete": None, "discovery_done": None, "discovery_total": None,
            "catalogue_at": None, "cycle_at": None, "complete_pct": None}
    coverage = v.coverage
    if coverage is not None and not mixed:
        declared = coverage.declared.get("fixtures")
        data["discovered"] = declared
        data["discovery_complete"] = coverage.complete
        if (coverage.complete and not any(coverage.pending.values()) and v.usable
                and declared == cov["received"] and not cov["unknown"]):
            data["complete_pct"] = pct(cov["complete"], declared)
    if native:
        for key in ("discovered", "discovery_complete", "discovery_done", "discovery_total", "first_pending", "overdue"):
            if native.get(key) is not None:
                data[key] = native[key]
        if native.get("overdue") is not None:
            data["overdue_unit"] = "fixtures"
        if native.get("pass_at") and v.usable and not v.reasons and data["discovery_complete"]:
            data["catalogue_at"] = data["cycle_at"] = native["pass_at"]
    if collector:
        state, pkg = collector.get("collector_state") or {}, collector.get("package") or {}
        work = (state.get("adaptive_rate") or {}).get("workload") or {}
        site = collector["site"]
        if site == "nike":
            data.update(first_pending=number(work.get("pending")), refresh_pending=number(work.get("due")),
                        overdue=number(work.get("overdue")), overdue_unit="fixtures",
                        discovered=number(pkg.get("listed")) if number(pkg.get("listed")) is not None
                        else data["discovered"],
                        discovery_done=number(pkg.get("chains")), discovery_total=number(pkg.get("chains_declared")))
        elif site == "stake":
            data.update(overdue=number(work.get("overdue")), overdue_unit="tournaments")
        elif site == "tipsport":
            data.update(overdue=number(work.get("overlap_overdue", work.get("overdue"))),
                        overdue_unit="prekryvy" if "overlap_overdue" in work else "zápasy")
    return data

def request_yield(earlier, sample, efficiency):
    """Cross-process estimate; aligned status observations, never divide RPS estimates."""
    at, requests, generation, measured = sample
    if earlier is not None:
        before, old_requests, old_generation, prev = earlier
        n = requests - old_requests
        if generation == old_generation and n > 0 and 45 <= at - before <= 75:
            for out, key in (("selections_per_request", "confirmed_selections"),
                             ("changes_per_request", "price"), ("refreshes_per_request", "refreshed")):
                if measured.get(key, 0) >= prev.get(key, 0):
                    efficiency[out] = (measured.get(key, 0) - prev.get(key, 0)) / n
    return sample


def history_point(report):
    rows = []
    for row in report["rows"]:
        rate = row.get("rate") or {}
        fresh = (row.get("freshness") or {}).get("selection") or {}
        cov = row.get("coverage") or {}
        window = (row.get("throughput") or {}).get("1") or {}
        active = not row["stale"]
        rows.append({**{k: row[k] for k in ("bookmaker", "source", "mode")},
                     "observed_rps": rate.get("observed_rps") if active and not rate.get("stale") else None,
                     "current_rps": rate.get("current_rps") if active and not rate.get("stale") else None,
                     "p50": fresh.get("p50") if active else None,
                     "p95": fresh.get("p95") if active else None,
                     "expired_pct": fresh.get("expired_pct") if active else None,
                     "complete_pct": cov.get("complete_pct") if active else None,
                     "changes": window.get("price") if active else None,
                     "overdue": cov.get("overdue") if active else None})
    host = report["resources"].get("host") or {}
    used = host["mem_total_mb"] - host["mem_available_mb"] if (
        host.get("mem_total_mb") is not None and host.get("mem_available_mb") is not None) else None
    return {"rows": rows, "resources": {"cpu_pct": host.get("cpu_pct"), "memory_mb": used}}


class QualityHistory:
    """Independent bounded series of minute aggregates, stored alongside existing Inspector history."""
    def __init__(self, directory):
        self.path = os.path.join(directory, "collection-quality.sqlite")

    def add(self, now, point):
        minute = int(now // SAMPLE_SEC)
        data = zlib.compress(json.dumps(point, separators=(",", ":"), allow_nan=False).encode(), 1)
        with closing(sqlite3.connect(self.path, timeout=.2)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS samples (minute INTEGER PRIMARY KEY, payload BLOB NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS start (id INTEGER PRIMARY KEY, minute INTEGER NOT NULL)")
            db.execute("DELETE FROM samples WHERE minute <= ? OR minute > ?", (minute - 1440, minute))
            if len(data) <= MAX_POINT_BYTES:
                db.execute("INSERT OR IGNORE INTO start VALUES (1, ?)", (minute,))
                db.execute("INSERT OR REPLACE INTO samples VALUES (?, ?)", (minute, data))

    def read(self, now, minutes):
        step = 10 if minutes > 360 else 3 if minutes > 60 else 1
        result = {"started_at": None, "points": [], "sample_sec": SAMPLE_SEC, "step_sec": step * SAMPLE_SEC,
                  "samples": 0, "expected": minutes}
        if not os.path.exists(self.path):
            return result
        hi = int(now // SAMPLE_SEC)
        with closing(sqlite3.connect(self.path, timeout=.2)) as db:
            tables = {r[0] for r in db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('start', 'samples')")}
            if tables != {"start", "samples"}:
                return result
            start = db.execute("SELECT minute FROM start WHERE id = 1").fetchone()
            if start:
                result["started_at"] = start[0] * SAMPLE_SEC
            result["samples"] = db.execute("SELECT COUNT(*) FROM samples WHERE minute BETWEEN ? AND ?",
                                           (hi - minutes + 1, hi)).fetchone()[0]
            rows = db.execute("SELECT minute, payload FROM samples WHERE minute IN ("
                              "SELECT MAX(minute) FROM samples WHERE minute BETWEEN ? AND ? GROUP BY minute / ?"
                              " UNION SELECT MIN(minute) FROM samples WHERE minute BETWEEN ? AND ?) ORDER BY minute",
                              (hi - minutes + 1, hi, step, hi - minutes + 1, hi))
            result["points"] = [{**json.loads(zlib.decompress(blob)), "at": minute * SAMPLE_SEC} for minute, blob in rows]
        return result
