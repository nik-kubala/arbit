#!/usr/bin/env python3
"""Deterministic offline benchmark for Gateway, OddsStore, bridge, vectors, and refresh.

Exercises all 7 bookmakers (FortunaSK, NikeSK, Tipos, Synottip, Stake, TipsportSK,
MonacoBetSK) across sustained ingest/pump, export (store.sources, /odds/v1/sources,
store.changes, vectors, bridge.export), plan calculation (Gateway._compose_plan / wanted),
and refresh/verify roundtrips (request_refresh, pending_verifications, submit_verify_result)
to measure throughput, latencies, RSS slope, tracemalloc retention slope, allocation churn,
and a deterministic SHA-256 behavioral equivalence digest.

Strictly offline & local (no network, no SSH, no external configs).

Usage:
    python3 tools/benchmarks/bench_gateway.py
    python3 tools/benchmarks/bench_gateway.py --events 1200 --cycles 220 --seed 42 --json /tmp/gw_bench.json
"""
from __future__ import annotations

import argparse
import gc
import hashlib
import json
import math
import os
import random
import resource
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
from collections import Counter
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.append(str(_REPO_ROOT))

from surebet.bookmakers.fortuna import INFO as FORTUNA_INFO  # noqa: E402
from surebet.bookmakers.monacobet import INFO as MONACO_INFO  # noqa: E402
from surebet.bookmakers.nike import INFO as NIKE_INFO  # noqa: E402
from surebet.bookmakers.stake import INFO as STAKE_INFO  # noqa: E402
from surebet.bookmakers.synottip import INFO as SYNOTTIP_INFO  # noqa: E402
from surebet.bookmakers.tipos import INFO as TIPOS_INFO  # noqa: E402
from surebet.bookmakers.tipsport import INFO as TIPSPORT_INFO  # noqa: E402
from surebet.cdp_gateway.gateway import ENABLED, Gateway  # noqa: E402
from surebet.ingestion import bridge, locks, vectors, wire  # noqa: E402
from surebet.ingestion.adapter import BatchBuilder, BookmakerInfo, Item, market_times  # noqa: E402
from surebet.ingestion.contract import (  # noqa: E402
    BTTS,
    DOUBLE_CHANCE,
    DRAW_NO_BET,
    HANDICAP,
    OPEN,
    SNAPSHOT,
    SUSPENDED,
    TOTALS,
    WINNER,
    Batch,
    Coverage,
    Fixture,
    Health,
    Market,
    Selection,
    Semantics,
    from_json,
)
from surebet.ingestion.overlap import OverlapConsumer  # noqa: E402
from surebet.ingestion.refresh import (  # noqa: E402
    STATUS_COOLDOWN,
    STATUS_FRESH_ENOUGH,
    STATUS_REFRESHED,
    RefreshRequest,
)
from surebet.ingestion.store import APPLIED, OddsStore  # noqa: E402

T0 = 1_800_000_000.0
MAX_AGE_SEC = 600.0
INGEST_CHUNK_SIZE = 150
_CONFIRMED_BY_FIXTURE = {"confirmed_by_fixture": True}
_MIN_MULTIPLE_1 = {"min_multiple": 1}
_EMPTY_DICT: dict[str, Any] = {}

SPORTS: tuple[tuple[str, float], ...] = (
    ("soccer", 0.55),
    ("tennis", 0.15),
    ("basketball", 0.10),
    ("icehockey", 0.10),
    ("volleyball", 0.05),
    ("esports", 0.05),
)

# (key, bookmaker, mode, source, host, info, coverage_prob, avg_markets)
BOOKMAKER_SPECS: tuple[tuple[str, str, str, str, str, BookmakerInfo, float, int], ...] = (
    ("fortuna", "FortunaSK", "native", "browser-prematch", "ifortuna.sk", FORTUNA_INFO, 0.88, 36),
    ("tipsport", "TipsportSK", "cdp", "prematch-cdp", "tipsport.sk", TIPSPORT_INFO, 0.90, 38),
    ("nike", "NikeSK", "cdp", "prematch", "nike.sk", NIKE_INFO, 0.85, 32),
    ("tipos", "Tipos", "native", "prematch", "etipos.sk", TIPOS_INFO, 0.80, 28),
    ("synottip", "Synottip", "cdp", "prematch", "synottip.sk", SYNOTTIP_INFO, 0.78, 25),
    ("stake", "Stake", "cdp", "prematch", "stake.com", STAKE_INFO, 0.72, 22),
    ("monacobet", "MonacoBetSK", "native", "prematch", "monacobet.sk", MONACO_INFO, 0.55, 17),
)

SYL = (
    "bo", "ra", "ka", "mi", "ta", "lo", "ve", "zu", "ne", "pa", "du", "ke",
    "si", "ga", "ha", "ju", "le", "mo", "na", "ti", "ro", "sa", "vi", "da",
)
SUFFIX = ("", "", " FC", " United", " City", " SK", " 1905")


class _Clock:
    def __init__(self, t: float = T0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def _pick_weighted(rng: random.Random, table: tuple[tuple[str, float], ...]) -> str:
    x = rng.random()
    for name, w in table:
        if x < w:
            return name
        x -= w
    return table[0][0]


def _team_name(rng: random.Random) -> str:
    return "".join(rng.choice(SYL) for _ in range(rng.choice((2, 2, 3)))).title() + rng.choice(SUFFIX)


# ---------------------------------------------------------------------------
# Precomputed market templates per sport (realistic Semantics + unclassified)
# ---------------------------------------------------------------------------

def _build_market_templates() -> dict[str, list[tuple[str, str, Semantics | None, tuple[tuple[str, str, str | None], ...]]]]:
    """Return per-sport list of (type_id, name, semantics, ((sel_id, sel_name, role), ...))."""
    templates: dict[str, list[tuple[str, str, Semantics | None, tuple[tuple[str, str, str | None], ...]]]] = {}
    unit_map = {
        "soccer": "goals",
        "icehockey": "goals",
        "basketball": "points",
        "tennis": "sets",
        "volleyball": "sets",
        "esports": "maps",
    }
    base_total = {
        "soccer": 0.5,
        "icehockey": 2.5,
        "basketball": 195.5,
        "tennis": 2.5,
        "volleyball": 3.5,
        "esports": 2.5,
    }
    for sport in ("soccer", "tennis", "basketball", "icehockey", "volleyball", "esports"):
        rows: list[tuple[str, str, Semantics | None, tuple[tuple[str, str, str | None], ...]]] = []
        unit = unit_map[sport]
        if sport in ("soccer", "icehockey", "basketball"):
            scope = "regulation"
            rows.append(("h2h", "Match Winner 1X2", Semantics(WINNER, 3, "match", scope),
                         (("1", "Home", "home"), ("x", "Draw", "draw"), ("2", "Away", "away"))))
            rows.append(("dc", "Double Chance", Semantics(DOUBLE_CHANCE, 3, "match", scope),
                         (("1x", "1X", "1X"), ("x2", "X2", "X2"), ("12", "12", "12"))))
            rows.append(("dnb", "Draw No Bet", Semantics(DRAW_NO_BET, 2, "match", scope),
                         (("1", "Home", "home"), ("2", "Away", "away"))))
            if sport == "soccer":
                rows.append(("btts", "Both Teams To Score", Semantics(BTTS, 2, "match", scope),
                             (("y", "Yes", "yes"), ("n", "No", "no"))))
                rows.append(("1h_h2h", "1st Half 1X2", Semantics(WINNER, 3, "half1", scope),
                             (("1", "Home", "home"), ("x", "Draw", "draw"), ("2", "Away", "away"))))
                rows.append(("1h_dc", "1st Half Double Chance", Semantics(DOUBLE_CHANCE, 3, "half1", scope),
                             (("1x", "1X", "1X"), ("x2", "X2", "X2"), ("12", "12", "12"))))
            if sport in ("icehockey", "basketball"):
                rows.append(("ot_h2h", "Winner Incl OT", Semantics(WINNER, 2, "match", "overtime"),
                             (("1", "Home", "home"), ("2", "Away", "away"))))
            # Totals lines
            t_unit = "points" if sport == "basketball" else "goals"
            step = 2.0 if sport == "basketball" else 1.0
            for idx in range(16):
                line = base_total[sport] + idx * step
                rows.append((f"tot_{line}", f"Total {line}",
                             Semantics(TOTALS, 2, "match", scope, t_unit, float(line)),
                             (("o", f"Over {line}", "over"), ("u", f"Under {line}", "under"))))
            # Handicap lines
            h_step = 2.0 if sport == "basketball" else 1.0
            for idx in range(14):
                line = -5.5 + idx * h_step if sport != "basketball" else -13.5 + idx * h_step
                rows.append((f"ah_{line:+.1f}", f"Handicap {line:+.1f}",
                             Semantics(HANDICAP, 2, "match", scope, t_unit, float(line)),
                             (("1", f"Home {line:+.1f}", "home"), ("2", f"Away {-line:+.1f}", "away"))))
        else:
            # Set / map sports: tennis, volleyball, esports
            rows.append(("h2h", "Match Winner", Semantics(WINNER, 2, "match", "na"),
                         (("1", "Home", "home"), ("2", "Away", "away"))))
            if sport in ("tennis", "volleyball"):
                for idx in range(3):
                    rows.append((f"set{idx + 1}_h2h", f"Set {idx + 1} Winner",
                                 Semantics(WINNER, 2, f"set{idx + 1}", "na"),
                                 (("1", "Home", "home"), ("2", "Away", "away"))))
                t_unit = "games" if sport == "tennis" else "points"
                base_g = 18.5 if sport == "tennis" else 135.5
                for idx in range(14):
                    line = base_g + idx * 1.0
                    rows.append((f"tot_{line}", f"Total {t_unit} {line}",
                                 Semantics(TOTALS, 2, "match", "na", t_unit, float(line)),
                                 (("o", f"Over {line}", "over"), ("u", f"Under {line}", "under"))))
                for idx in range(10):
                    line = -5.5 + idx * 1.0
                    rows.append((f"ah_{line:+.1f}", f"Handicap {line:+.1f}",
                                 Semantics(HANDICAP, 2, "match", "na", t_unit, float(line)),
                                 (("1", "Home", "home"), ("2", "Away", "away"))))
                rows.append(("sets_tot_2.5", "Total Sets 2.5",
                             Semantics(TOTALS, 2, "match", "na", "sets", 2.5),
                             (("o", "Over 2.5", "over"), ("u", "Under 2.5", "under"))))
            else:
                for idx in range(28):
                    rows.append((f"raw_esport_{idx}", f"Special Map {idx}", None,
                                 (("a", "Opt A", None), ("b", "Opt B", None), ("c", "Opt C", None))))
        # Add realistic unclassified markets (~15% of catalog)
        for u_idx in range(8):
            sels = tuple((f"u{j}", f"Unk {j}", None) for j in range(3 if u_idx % 2 == 0 else 2))
            rows.append((f"unclass_{u_idx}", f"Native Special {u_idx}", None, sels))
        templates[sport] = rows
    return templates


_TEMPLATES = _build_market_templates()


def _new_selection(sid: str, name: str, price: float | None, status: str, role: str | None, extra: dict) -> Selection:
    return Selection(id=sid, name=name, price=price, status=status, role=role, extra=extra)


def _new_market(
    mid: str,
    name: str,
    selections: tuple[Selection, ...],
    type_id: str | None,
    status: str,
    semantics: Semantics | None,
    note: str | None,
    observed_at: float,
    source_ts: float | None,
    transport: str,
    confirmed_at: float | None,
    max_age: float | None,
    extra: dict,
) -> Market:
    return Market(
        id=mid, name=name, selections=selections, type_id=type_id, status=status,
        semantics=semantics, note=note, observed_at=observed_at, source_ts=source_ts,
        transport=transport, confirmed_at=confirmed_at, max_age=max_age, extra=extra,
    )


def _new_fixture(
    fid: str,
    name: str,
    sport_raw: str,
    confirmed_at: float,
    max_age: float,
    markets: tuple[Market, ...],
    *,
    sport: str | None,
    competition: str,
    competition_id: str | None,
    home: str | None,
    away: str | None,
    start: float | None,
    live: bool,
    status: str,
    complete: bool,
    declared_markets: int | None,
    observed_at: float,
    url: str | None,
    refs: dict,
    participant_ids: tuple[str | None, str | None] | None,
) -> Fixture:
    return Fixture(
        id=fid, name=name, sport_raw=sport_raw, confirmed_at=confirmed_at, max_age=max_age,
        markets=markets, sport=sport, competition=competition, competition_id=competition_id,
        home=home, away=away, start=start, live=live, status=status, complete=complete,
        declared_markets=declared_markets, observed_at=observed_at, url=url,
        refs=refs, participant_ids=participant_ids,
    )


def _make_fixture(
    rng: random.Random,
    *,
    fid: str,
    event_meta: dict[str, Any],
    bookmaker: str,
    host: str,
    now: float,
    target_markets: int,
    transport: str,
) -> Fixture:
    sport = event_meta["sport"]
    catalog = _TEMPLATES[sport]
    n_mkts = min(len(catalog), max(4, int(target_markets * rng.uniform(0.85, 1.15))))
    markets: list[Market] = []
    for idx in range(n_mkts):
        type_id, name, sem, sel_specs = catalog[idx]
        mid = f"{fid}:m{idx}"
        sels: list[Selection] = []
        n_sel = len(sel_specs)
        base_prob = 1.06 / n_sel
        for s_idx, (sid_suf, s_name, role) in enumerate(sel_specs):
            suspended = rng.random() < 0.01
            price = None if suspended else round(max(1.02, min(15.0, (1.0 / base_prob) * rng.uniform(0.88, 1.16))), 2)
            sels.append(_new_selection(
                f"{mid}:s{s_idx}_{sid_suf}",
                s_name,
                price,
                SUSPENDED if suspended else OPEN,
                role,
                _MIN_MULTIPLE_1 if idx == 0 else _EMPTY_DICT,
            ))
        markets.append(_new_market(
            mid, name, tuple(sels), type_id, OPEN, sem,
            None if sem is not None else "unverified_native_market",
            now, None, transport, now, MAX_AGE_SEC, _CONFIRMED_BY_FIXTURE,
        ))
    refs = {"sportradar": event_meta["sr_id"]} if event_meta["sr_id"] else _EMPTY_DICT
    return _new_fixture(
        fid, f"{event_meta['home']} - {event_meta['away']}", sport.title(), now, MAX_AGE_SEC, tuple(markets),
        sport=sport, competition=event_meta["league"], competition_id=event_meta["league_id"],
        home=event_meta["home"], away=event_meta["away"], start=event_meta["start"],
        live=False, status=OPEN, complete=True, declared_markets=n_mkts, observed_at=now,
        url=f"https://{host}/event/{fid}", refs=refs, participant_ids=event_meta["participant_ids"],
    )


def _mutate_fixture_prices(fx: Fixture, rng: random.Random, now: float, num_markets: int = 3) -> Fixture:
    """Create a mutated Fixture updating prices and timestamps on a subset of markets."""
    if not fx.markets:
        return _new_fixture(
            fx.id, fx.name, fx.sport_raw, now, fx.max_age, (),
            sport=fx.sport, competition=fx.competition, competition_id=fx.competition_id,
            home=fx.home, away=fx.away, start=fx.start, live=fx.live, status=fx.status,
            complete=fx.complete, declared_markets=fx.declared_markets, observed_at=now,
            url=fx.url, refs=fx.refs, participant_ids=fx.participant_ids,
        )
    markets = list(fx.markets)
    count = min(len(markets), num_markets)
    chosen = rng.sample(range(len(markets)), count)
    for idx in chosen:
        m = markets[idx]
        new_sels = []
        for s in m.selections:
            if s.price is not None and s.status == OPEN:
                delta = rng.choice((-0.03, -0.02, -0.01, 0.01, 0.02, 0.03))
                new_price = round(max(1.02, s.price + delta), 2)
                new_sels.append(_new_selection(s.id, s.name, new_price, s.status, s.role, s.extra))
            else:
                new_sels.append(s)
        markets[idx] = _new_market(
            m.id, m.name, tuple(new_sels), m.type_id, m.status, m.semantics,
            m.note, now, m.source_ts, m.transport, now, m.max_age, m.extra,
        )
    return _new_fixture(
        fx.id, fx.name, fx.sport_raw, now, fx.max_age, tuple(markets),
        sport=fx.sport, competition=fx.competition, competition_id=fx.competition_id,
        home=fx.home, away=fx.away, start=fx.start, live=fx.live, status=fx.status,
        complete=fx.complete, declared_markets=fx.declared_markets, observed_at=now,
        url=fx.url, refs=fx.refs, participant_ids=fx.participant_ids,
    )


def _with_confirmed_at(fx: Fixture, now: float) -> Fixture:
    """Return copy of Fixture with updated confirmed_at without dataclasses.replace overhead."""
    return _new_fixture(
        fx.id, fx.name, fx.sport_raw, now, fx.max_age, fx.markets,
        sport=fx.sport, competition=fx.competition, competition_id=fx.competition_id,
        home=fx.home, away=fx.away, start=fx.start, live=fx.live, status=fx.status,
        complete=fx.complete, declared_markets=fx.declared_markets, observed_at=fx.observed_at,
        url=fx.url, refs=fx.refs, participant_ids=fx.participant_ids,
    )


def _confirm_fixture_markets(fx: Fixture, market_ids: tuple[str, ...], now: float) -> Fixture:
    """Update only confirmed_at on selected markets without altering prices/structure."""
    wanted = set(market_ids)
    markets = tuple(
        _new_market(m.id, m.name, m.selections, m.type_id, m.status, m.semantics,
                    m.note, m.observed_at, m.source_ts, m.transport, now, m.max_age, m.extra)
        if m.id in wanted else m
        for m in fx.markets
    )
    return _new_fixture(
        fx.id, fx.name, fx.sport_raw, fx.confirmed_at, fx.max_age, markets,
        sport=fx.sport, competition=fx.competition, competition_id=fx.competition_id,
        home=fx.home, away=fx.away, start=fx.start, live=fx.live, status=fx.status,
        complete=fx.complete, declared_markets=fx.declared_markets, observed_at=fx.observed_at,
        url=fx.url, refs=fx.refs, participant_ids=fx.participant_ids,
    )


# ---------------------------------------------------------------------------
# Synthetic CaptureSource & NativeSource using real BatchBuilder / Item
# ---------------------------------------------------------------------------

class _BenchSource:
    """Shared offline CaptureSource/NativeSource backed by real BatchBuilder + market_times."""

    def __init__(self, info: BookmakerInfo, source_name: str, clock: _Clock) -> None:
        self.info = info
        self._source_name = source_name
        self._clock = clock
        self._builder = BatchBuilder(info.bookmaker, source_name, clock)
        # fid -> [struct_version, Fixture, mtimes_tuple]
        self._entries: dict[str, list[Any]] = {}
        self._overlap: dict[str, dict[str, Any]] | None = None
        self._accepted = 0
        self._lock = threading.RLock()

    def set_overlap(self, entries: dict[str, dict[str, Any]] | None) -> None:
        with self._lock:
            self._overlap = entries

    def accept(self, item: dict[str, Any]) -> str | None:
        data = item.get("data")
        if not isinstance(data, dict):
            return "parse_error"
        op = data.get("op")
        with self._lock:
            if op == "upsert":
                fx = data["fixture"]
                mtimes = market_times(fx)
                prev = self._entries.get(fx.id)
                ver = (prev[0] + 1) if prev is not None else 1
                self._entries[fx.id] = [ver, fx, mtimes]
                self._accepted += 1
                return None
            if op == "market_confirm":
                fid = data["fid"]
                entry = self._entries.get(fid)
                if entry is None:
                    return None
                fx = _confirm_fixture_markets(entry[1], data["market_ids"], data["at"])
                entry[1] = fx
                entry[2] = market_times(fx)
                self._accepted += 1
                return None
            if op == "confirm":
                fid = data["fid"]
                entry = self._entries.get(fid)
                if entry is None:
                    return None
                entry[1] = _with_confirmed_at(entry[1], data["at"])
                self._accepted += 1
                return None
            if op == "remove":
                self._entries.pop(data["fid"], None)
                self._accepted += 1
                return None
            return "unknown_op"

    def collect(self) -> list[Batch]:
        with self._lock:
            if not self._entries:
                return []
            items = [
                Item(
                    fid,
                    entry[0],
                    entry[1].confirmed_at,
                    lambda fx=entry[1]: fx,
                    entry[2],
                )
                for fid, entry in self._entries.items()
            ]
            cov = Coverage({"fixtures": len(items)}, {"fixtures": 0}, True, ())
            return [self._builder.build(items, Health(True, "ok", (), 60.0), cov)]

    def resync(self, source: str) -> None:
        with self._lock:
            if source == self._source_name:
                self._builder.reset()

    def plan(self, now: float, peers: list[Fixture]) -> dict[str, Any]:
        with self._lock:
            overlap = self._overlap or {}
            # Scan peer fixture IDs realistically to determine cross-book overlap hints
            peer_refs = 0
            for pf in peers:
                if pf.refs:
                    peer_refs += 1
            scored: list[tuple[tuple[int, float, str], str]] = []
            for fid, entry in self._entries.items():
                fx: Fixture = entry[1]
                if fx.start is not None and fx.start <= now:
                    continue
                ov = overlap.get(fid)
                prio = 0 if (ov and ov.get("active_arb_candidate")) else (1 if ov else 2)
                scored.append(((prio, fx.start or math.inf, fid), fid))
            scored.sort()
            wanted = [fid for _, fid in scored[:400]]
            hot = [fid for (prio, _, _), fid in scored[:60] if prio <= 1] or wanted[:25]
            return {"wanted": wanted, "hot": hot, "peer_refs": peer_refs}

    def status(self) -> dict[str, Any]:
        with self._lock:
            review = [
                {"sport": entry[1].sport or "soccer", "type_id": m.type_id, "name": m.name, "count": 1}
                for entry in list(self._entries.values())[:5]
                for m in entry[1].markets[:2]
                if m.semantics is None
            ]
            return {
                "accepted": self._accepted,
                "fixtures": len(self._entries),
                "market_review": review,
            }


def _make_cdp_module(
    site: str,
    hosts: tuple[str, ...],
    source_name: str,
    info: BookmakerInfo,
    *,
    generation_fenced: bool = False,
) -> ModuleType:
    mod = ModuleType(f"bench_cdp_{site}")
    mod.SITE = site
    mod.HOSTS = hosts
    mod.SOURCE = source_name
    mod.INFO = info
    if generation_fenced:
        mod.REQUIRES_GENERATION = True
        mod.GENERATION_FENCED_MARKERS = True

    class CaptureSource(_BenchSource):
        def __init__(self, clock: _Clock = None) -> None:  # type: ignore[assignment]
            super().__init__(info, source_name, clock or _Clock())

    mod.CaptureSource = CaptureSource
    return mod


# ---------------------------------------------------------------------------
# Helpers: RSS, statistics, OLS linear regression, deterministic digest
# ---------------------------------------------------------------------------

def _rss_now_kib() -> int:
    out = subprocess.run(["ps", "-o", "rss=", "-p", str(os.getpid())], capture_output=True, text=True, check=True).stdout
    return int(out.strip() or 0)


def _peak_rss_mib() -> float:
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(r / (1024 * 1024) if sys.platform == "darwin" else r / 1024, 2)


def _ols_slope(xs: list[float], ys: list[float]) -> float:
    n = len(xs)
    if n < 2:
        return 0.0
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    den = sum((x - mx) ** 2 for x in xs)
    return (num / den) if den > 0 else 0.0


def _percentile(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    idx = (len(sorted_vals) - 1) * p
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return sorted_vals[lo]
    frac = idx - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _latency_stats(samples_ms: list[float]) -> dict[str, float]:
    s = sorted(samples_ms)
    return {
        "count": len(s),
        "p50_ms": round(_percentile(s, 0.50), 3),
        "p95_ms": round(_percentile(s, 0.95), 3),
        "max_ms": round(s[-1] if s else 0.0, 3),
        "mean_ms": round(sum(s) / len(s), 3) if s else 0.0,
        "total_ms": round(sum(s), 2),
    }


def _checkpoints_for(cycles: int) -> list[int]:
    if cycles == 220:
        return [20, 60, 120, 180, 220]
    if cycles >= 50:
        pts = sorted({max(5, round(cycles * frac)) for frac in (20 / 220, 60 / 220, 120 / 220, 180 / 220)} | {cycles})
        return pts
    pts = sorted({max(1, cycles // 4), max(2, cycles // 2), max(3, (3 * cycles) // 4), cycles})
    return pts


def _rel_site(filename: str) -> str:
    try:
        return str(Path(filename).resolve().relative_to(_REPO_ROOT))
    except ValueError:
        return filename


def _compute_digest(
    gw: Gateway,
    consumer_store: OddsStore,
    clock_now: float,
    final_plan: dict[str, Any],
    total_quotes_ingested: int,
    total_batches_applied: int,
    total_refreshes_ok: int,
) -> dict[str, Any]:
    """Build deterministic canonical summary + SHA-256 over store, exported counts, and plan targets."""
    store_views = gw.store.sources(now=clock_now)
    store_summary = []
    for v in sorted(store_views, key=lambda x: (x.bookmaker, x.source)):
        fxs = sorted(v.fixtures, key=lambda f: f.id)
        n_mkts = sum(len(f.markets) for f in fxs)
        n_sels = sum(len(m.selections) for f in fxs for m in f.markets)
        n_offered = sum(1 for f in fxs for m in f.markets for s in m.selections if s.offered)
        fx_rows = [
            [f.id, f.status, round(f.confirmed_at, 3), len(f.markets), sum(len(m.selections) for m in f.markets)]
            for f in fxs
        ]
        store_summary.append({
            "bookmaker": v.bookmaker,
            "source": v.source,
            "usable": v.usable,
            "state": v.state,
            "seq": v.seq,
            "fixtures": len(fxs),
            "markets": n_mkts,
            "selections": n_sels,
            "offered": n_offered,
            "fixture_hash": hashlib.sha256(json.dumps(fx_rows, separators=(",", ":")).encode()).hexdigest()[:16],
        })

    exported_summary = []
    for _, bookmaker, *_ in sorted(BOOKMAKER_SPECS, key=lambda s: s[1]):
        events, rep = bridge.export(consumer_store, bookmaker, False, clock_now)
        ev_rows = sorted((ev.id, len(ev.markets)) for ev in events)
        exported_summary.append({
            "bookmaker": bookmaker,
            "events": len(events),
            "fixtures": rep.fixtures,
            "markets": rep.markets,
            "markets_exported": rep.markets_exported,
            "quotes": rep.quotes,
            "fixture_rejections": dict(sorted(rep.fixture_rejections.items())),
            "market_rejections": dict(sorted(rep.market_rejections.items())),
            "event_hash": hashlib.sha256(json.dumps(ev_rows, separators=(",", ":")).encode()).hexdigest()[:16],
        })

    plan_summary = {
        "disabled": sorted(final_plan.get("disabled", [])),
        "sites": sorted(final_plan.get("sites", [])),
        "generation": dict(sorted((final_plan.get("generation") or {}).items())),
        "generation_claimed": dict(sorted((final_plan.get("generation_claimed") or {}).items())),
        "wanted": {k: list(v) for k, v in sorted((final_plan.get("wanted") or {}).items())},
        "hot": {k: list(v) for k, v in sorted((final_plan.get("hot") or {}).items())},
        "boost": {k: list(v) for k, v in sorted((final_plan.get("boost") or {}).items())},
        "overlap_counts": {k: len(v.get("fixtures") or ()) for k, v in sorted((final_plan.get("overlap") or {}).items())},
    }

    canonical = {
        "store": store_summary,
        "exported": exported_summary,
        "plan": plan_summary,
        "totals": {
            "quotes_ingested": total_quotes_ingested,
            "batches_applied": total_batches_applied,
            "refreshes_ok": total_refreshes_ok,
        },
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return {
        "sha256": hashlib.sha256(encoded).hexdigest(),
        "total_store_fixtures": sum(x["fixtures"] for x in store_summary),
        "total_store_markets": sum(x["markets"] for x in store_summary),
        "total_store_quotes": sum(x["selections"] for x in store_summary),
        "total_exported_events": sum(x["events"] for x in exported_summary),
        "total_exported_markets": sum(x["markets_exported"] for x in exported_summary),
        "total_exported_quotes": sum(x["quotes"] for x in exported_summary),
        "plan_wanted_counts": {k: len(v) for k, v in plan_summary["wanted"].items()},
    }


# ---------------------------------------------------------------------------
# Benchmark runner
# ---------------------------------------------------------------------------

def run_benchmark(events: int, cycles: int, seed: int, *, enable_tracemalloc: bool = False) -> dict[str, Any]:
    rng = random.Random(seed)
    clock = _Clock(T0)
    checkpoints = _checkpoints_for(cycles)
    checkpoint_set = set(checkpoints)

    # Isolate offline config from any ambient environment variable
    saved_env = os.environ.pop("SUREBET_BOOKMAKERS_CONFIG", None)
    bridge._STATIC.clear()
    locks.release_all()

    if enable_tracemalloc:
        tracemalloc.start(1)
    rss_before_load_kib = _rss_now_kib()

    with tempfile.TemporaryDirectory(prefix="gw_bench_") as tmp_dir:
        try:
            tmp_path = Path(tmp_dir)

            # 1. Build canonical synthetic events
            canonical_events: list[dict[str, Any]] = []
            for i in range(events):
                sport = _pick_weighted(rng, SPORTS)
                home = _team_name(rng)
                away = _team_name(rng)
                start = T0 + 7200.0 + (i % 672) * 900.0
                sr_id = str(10_000_000 + i) if rng.random() < 0.72 else None
                canonical_events.append({
                    "idx": i,
                    "sport": sport,
                    "home": home,
                    "away": away,
                    "league": f"League-{i % 24}",
                    "league_id": f"lg-{i % 24}",
                    "start": start,
                    "sr_id": sr_id,
                    "participant_ids": (f"p{i}h", f"p{i}a"),
                })

            # 2. Build overlap snapshot file
            overlap_books: dict[str, dict[str, Any]] = {}
            for _, bookmaker, *_ in BOOKMAKER_SPECS:
                entries = {}
                for i in range(0, events, 4):
                    entries[f"{bookmaker.lower()}-{i}"] = {
                        "bookmaker_count": 4,
                        "identity_confidence": 0.99,
                        "identity_provenance": "verified_anchor",
                        "compatible_market_families": 6,
                        "active_arb_candidate": (i % 16 == 0),
                        "best_profit_pct": 1.8 if (i % 16 == 0) else None,
                        "start_ts": canonical_events[i]["start"],
                    }
                overlap_books[bookmaker] = entries
            overlap_file = tmp_path / "overlap.json"
            overlap_version = 1
            overlap_file.write_text(json.dumps({
                "schema": "surebet-overlap/1",
                "version": overlap_version,
                "generated_at": T0,
                "ttl_sec": 1800.0,
                "producer": "bench_gateway",
                "epoch": f"ep-{seed}",
                "books": overlap_books,
            }), encoding="utf-8")
            overlap = OverlapConsumer(path=overlap_file, clock=clock)

            # 3. Create Gateway with CDP modules (Nike, Stake, Tipsport, Synottip) + NativeSources
            cdp_modules: dict[str, ModuleType] = {}
            cdp_specs: dict[str, tuple[str, str, str, str, int, bool]] = {}
            native_specs: list[tuple[str, str, str, str, _BenchSource]] = []
            for key, bookmaker, mode, source_name, host, info, cov_prob, avg_mkts in BOOKMAKER_SPECS:
                if mode == "cdp":
                    fenced = key in ("nike", "stake")
                    cdp_modules[key] = _make_cdp_module(key, (host,), source_name, info, generation_fenced=fenced)
                    cdp_specs[key] = (bookmaker, source_name, host, cov_prob, avg_mkts, fenced)
                else:
                    native_specs.append((key, bookmaker, source_name, host, _BenchSource(info, source_name, clock)))

            gw = Gateway(
                sites=list(cdp_modules.keys()),
                state_dir=tmp_path,
                clock=clock,
                lock_dir="",
                modules=cdp_modules,
                overlap=overlap,
            )

            # Register CAS generations for Nike & Stake deterministically
            generations: dict[str, int] = {}
            for fenced_site in ("nike", "stake"):
                assert gw.states.set(fenced_site, ENABLED, None, "operator")
                claim_uuid = f"00000000-0000-4000-8000-{seed:06x}{0 if fenced_site == 'nike' else 1:06x}"
                res = gw._claim_site_generation(fenced_site, 0, claim_uuid)
                assert res["ok"], res
                generations[fenced_site] = res["generation"]

            # Send initial Nike lifecycle marker
            gw.ingest([{
                "url": "https://nike.sk/__surebet_state",
                "captured_at": clock.t,
                "generation": generations["nike"],
                "data": {"nike_lifecycle": "ingesting"},
            }], "prematch-0")

            # 4. Populate initial corpus across all 7 bookmakers (~1,200 events, ~380k-420k quotes)
            active_fixtures: dict[str, dict[str, Fixture]] = {spec[1]: {} for spec in BOOKMAKER_SPECS}
            fixture_order: dict[str, list[str]] = {spec[1]: [] for spec in BOOKMAKER_SPECS}
            next_event_seq = events

            initial_quotes = 0
            for key, bookmaker, mode, source_name, host, info, cov_prob, avg_mkts in BOOKMAKER_SPECS:
                bk_rng = random.Random(f"{seed}:{bookmaker}")
                fxs_map = active_fixtures[bookmaker]
                fids_list = fixture_order[bookmaker]
                for ev_meta in canonical_events:
                    if bk_rng.random() >= cov_prob:
                        continue
                    fid = f"{key}-{ev_meta['idx']}"
                    fx = _make_fixture(
                        bk_rng,
                        fid=fid,
                        event_meta=ev_meta,
                        bookmaker=bookmaker,
                        host=host,
                        now=clock.t,
                        target_markets=avg_mkts,
                        transport="cdp" if mode == "cdp" else "rest",
                    )
                    fxs_map[fid] = fx
                    fids_list.append(fid)
                    initial_quotes += sum(len(m.selections) for m in fx.markets)

            # 5. Cold Cycle 0: ingest initial snapshots across all 7 bookmakers + initial export & plan
            total_quotes_ingested = 0
            total_batches_applied = 0
            total_exports = 0
            total_plans = 0
            total_refreshes = 0
            total_refreshes_ok = 0

            # Ingest CDP initial snapshots in realistic <=150-item chunks
            for key, (bookmaker, source_name, host, _cov, _avg, fenced) in cdp_specs.items():
                gen = generations.get(key)
                items = []
                for fid in fixture_order[bookmaker]:
                    fx = active_fixtures[bookmaker][fid]
                    item: dict[str, Any] = {
                        "url": f"https://{host}/api/odds/{fid}",
                        "captured_at": clock.t,
                        "data": {"op": "upsert", "fixture": fx},
                    }
                    if gen is not None:
                        item["generation"] = gen
                    items.append(item)
                for off in range(0, len(items), INGEST_CHUNK_SIZE):
                    r = gw.ingest(items[off : off + INGEST_CHUNK_SIZE], f"worker-{key}")
                    assert r["accepted"] == len(items[off : off + INGEST_CHUNK_SIZE]), r
                total_quotes_ingested += sum(len(m.selections) for fx in active_fixtures[bookmaker].values() for m in fx.markets)

            gw.pump()
            total_batches_applied += len(cdp_specs)

            # Apply Native initial snapshots
            for key, bookmaker, source_name, host, nsrc in native_specs:
                for fid in fixture_order[bookmaker]:
                    nsrc.accept({"data": {"op": "upsert", "fixture": active_fixtures[bookmaker][fid]}})
                batches = nsrc.collect()
                for b in batches:
                    assert gw.store.apply(b).status == APPLIED
                    total_batches_applied += 1
                    total_quotes_ingested += sum(len(m.selections) for f in b.fixtures for m in f.markets)

            # Consumer OddsStore (Inspector/Scanner side) + per-reader cursors
            consumer_store = OddsStore(clock, identity_index=True)
            probe_cursors: dict[tuple[str, str], tuple[str, int] | None] = {}
            consumer_cursors: dict[tuple[str, str], tuple[str, int] | None] = {}
            vector_cursors: dict[tuple[str, str], tuple[str, int] | None] = {}
            inspector_cursors: dict[tuple[str, str], tuple[str, int] | None] = {}
            enc_basis: dict[tuple[str, str], dict] = {}
            dec_basis: dict[tuple[str, str], dict] = {}

            def _export_cycle(cycle_idx: int, full_bridge: bool, *, skip_wire: bool = False) -> int:
                nonlocal total_exports
                code_s, _ = wire.respond(gw.store, "/odds/v1/sources", {})
                assert code_s == 200
                views = gw.store.sources(now=clock.t)
                assert len(views) == len(BOOKMAKER_SPECS)

                # Pull store.changes across all 7 bookmakers every cycle (per-cycle delta export)
                for _k, bookmaker, _m, source_name, *_ in BOOKMAKER_SPECS:
                    pair = (bookmaker, source_name)
                    ep, af = probe_cursors.get(pair) or (None, None)
                    batch = gw.store.changes(bookmaker, source_name, ep, af, now=clock.t, market_level=True)
                    assert batch is not None
                    total_exports += 1
                    probe_cursors[pair] = (batch.epoch, batch.seq)

                # Sync consumer OddsStore (identity_index=True) & run bridge.export
                if full_bridge:
                    sync_books = BOOKMAKER_SPECS
                elif cycle_idx % 4 == 0:
                    sync_books = (BOOKMAKER_SPECS[(cycle_idx // 4) % len(BOOKMAKER_SPECS)],)
                else:
                    sync_books = ()
                for _k, bookmaker, _m, source_name, *_ in sync_books:
                    pair = (bookmaker, source_name)
                    ep_c, af_c = consumer_cursors.get(pair) or (None, None)
                    cbatch = gw.store.changes(bookmaker, source_name, ep_c, af_c, now=clock.t, market_level=True)
                    assert cbatch is not None
                    consumer_cursors[pair] = (cbatch.epoch, cbatch.seq)
                    assert consumer_store.apply(cbatch).status == APPLIED
                    if not skip_wire:
                        bridge.export(consumer_store, bookmaker, False, clock.t)

                if not skip_wire:
                    # Exercise vectors.encode/decode (warm all 7 on cold, 1 rotating stream every 8th cycle)
                    if full_bridge:
                        vec_books = BOOKMAKER_SPECS
                    elif cycle_idx % 8 == 0:
                        vec_books = (BOOKMAKER_SPECS[(cycle_idx // 8) % len(BOOKMAKER_SPECS)],)
                    else:
                        vec_books = ()
                    for _k, bookmaker, _m, source_name, *_ in vec_books:
                        pair = (bookmaker, source_name)
                        ep_v, af_v = vector_cursors.get(pair) or (None, None)
                        vbatch = gw.store.changes(bookmaker, source_name, ep_v, af_v, now=clock.t, market_level=True)
                        assert vbatch is not None
                        vector_cursors[pair] = (vbatch.epoch, vbatch.seq)
                        if vbatch.kind == SNAPSHOT:
                            enc_basis[pair] = {}
                            dec_basis[pair] = {}
                        raw_chunks = list(vectors.encode(vbatch, enc_basis.setdefault(pair, {})))
                        hdr = json.loads(raw_chunks[0])
                        rows = [json.loads(line) for line in raw_chunks[1:]]
                        vectors.decode(hdr, rows, dec_basis.setdefault(pair, {}))
                        total_exports += 1

                    # Exercise /odds/v1/changes wire JSON path (1 stream on cold, 1 rotating stream every 8th cycle)
                    if full_bridge:
                        insp_books = (BOOKMAKER_SPECS[0],)
                    elif cycle_idx % 8 == 4:
                        insp_books = (BOOKMAKER_SPECS[((cycle_idx - 4) // 8) % len(BOOKMAKER_SPECS)],)
                    else:
                        insp_books = ()
                    for _, bookmaker, _, source_name, *_ in insp_books:
                        pair = (bookmaker, source_name)
                        ep_i, af_i = inspector_cursors.get(pair) or (None, None)
                        code_c, data_c = wire.respond(
                            gw.store,
                            "/odds/v1/changes",
                            {
                                "bookmaker": bookmaker,
                                "source": source_name,
                                "epoch": ep_i or "",
                                "after": "" if af_i is None else str(af_i),
                                "mc": "1",
                            },
                        )
                        assert code_c == 200
                        inspector_cursors[pair] = (data_c["epoch"], data_c["seq"])
                        total_exports += 1

                return len(views)

            _export_cycle(0, full_bridge=True)
            init_plan = gw.plan()
            assert len(init_plan["sites"]) == 4
            total_plans += 1
            rss_after_cold_kib = _rss_now_kib()

            # 6. Sustained Cycles 1 .. cycles
            ingest_ms: list[float] = []
            export_ms: list[float] = []
            plan_ms: list[float] = []
            refresh_ms: list[float] = []
            churn_kib_samples: list[float] = []
            churn_phase_kib: dict[str, list[float]] = {k: [] for k in ("ingest", "export", "plan", "refresh")}

            checkpoint_rows: list[dict[str, Any]] = []
            first_snap: tracemalloc.Snapshot | None = None
            last_snap: tracemalloc.Snapshot | None = None

            spec_by_key = {spec[0]: spec for spec in BOOKMAKER_SPECS}
            cdp_keys = tuple(cdp_specs.keys())
            native_by_key = {k: (bm, src, host, obj) for k, bm, src, host, obj in native_specs}

            rr_cursor: dict[str, int] = {spec[1]: 0 for spec in BOOKMAKER_SPECS}
            recent_fresh: dict[str, tuple[str, str]] = {}   # site_key -> (fid, mid) recently confirmed in ingest
            bad_seq = 0
            final_plan = init_plan

            work_t0 = time.perf_counter()
            work_pause_s = 0.0

            for cyc in range(1, cycles + 1):
                clock.t += 1.5
                now = clock.t
                cycle_churn_bytes = 0

                # ---------------- Stage 1: Ingest + Pump ----------------
                if enable_tracemalloc:
                    cur0, _ = tracemalloc.get_traced_memory()
                    tracemalloc.reset_peak()
                t_s = time.perf_counter()

                # Refresh overlap file every 30 cycles to trigger reload()
                if cyc % 30 == 0:
                    overlap_version += 1
                    overlap_file.write_text(json.dumps({
                        "schema": "surebet-overlap/1",
                        "version": overlap_version,
                        "generated_at": now,
                        "ttl_sec": 1800.0,
                        "producer": "bench_gateway",
                        "epoch": f"ep-{seed}",
                        "books": overlap_books,
                    }), encoding="utf-8")

                # Periodically resync one source mid-run (snapshot export + vector reset)
                if cyc == max(25, cycles // 2):
                    r_key, _, _, r_src, *_ = BOOKMAKER_SPECS[6]  # MonacoBetSK native resync
                    native_by_key[r_key][3].resync(r_src)

                # Mutate ~0.5% prices, ~1.5% market_confirmed, ~1.5% confirmed heartbeat, + ~0.25% fixture churn
                for spec in BOOKMAKER_SPECS:
                    key, bookmaker, mode, source_name, host, _info, _cov, avg_mkts = spec
                    fids = fixture_order[bookmaker]
                    fmap = active_fixtures[bookmaker]
                    n_active = len(fids)
                    n_price = max(1, int(n_active * 0.005))
                    n_mconf = max(1, int(n_active * 0.015))
                    n_hbeat = max(1, int(n_active * 0.015))
                    n_churn = max(1, int(n_active * 0.0025))

                    pos = rr_cursor[bookmaker] % max(1, n_active)
                    price_fids = [fids[(pos + j) % n_active] for j in range(n_price)]
                    mconf_fids = [fids[(pos + n_price + j) % n_active] for j in range(n_mconf)]
                    hbeat_fids = [fids[(pos + n_price + n_mconf + j) % n_active] for j in range(n_hbeat)]
                    rr_cursor[bookmaker] = (pos + n_price + n_mconf + n_hbeat) % max(1, n_active)

                    # Churn oldest fixtures (remove + add replacement)
                    remove_fids = [fids.pop(0) for _ in range(min(n_churn, max(0, len(fids) - 20)))]
                    added_fxs: list[Fixture] = []
                    for r_fid in remove_fids:
                        fmap.pop(r_fid, None)
                    for _ in remove_fids:
                        ev_idx = next_event_seq
                        next_event_seq += 1
                        ev_meta = {
                            "idx": ev_idx,
                            "sport": _pick_weighted(rng, SPORTS),
                            "home": _team_name(rng),
                            "away": _team_name(rng),
                            "league": f"League-{ev_idx % 24}",
                            "league_id": f"lg-{ev_idx % 24}",
                            "start": now + 7200.0 + (ev_idx % 400) * 900.0,
                            "sr_id": str(20_000_000 + ev_idx),
                            "participant_ids": (f"p{ev_idx}h", f"p{ev_idx}a"),
                        }
                        new_fid = f"{key}-dyn-{ev_idx}"
                        new_fx = _make_fixture(
                            rng,
                            fid=new_fid,
                            event_meta=ev_meta,
                            bookmaker=bookmaker,
                            host=host,
                            now=now,
                            target_markets=avg_mkts,
                            transport="cdp" if mode == "cdp" else "rest",
                        )
                        fmap[new_fid] = new_fx
                        fids.append(new_fid)
                        added_fxs.append(new_fx)

                    mutated_fxs: list[Fixture] = []
                    for fid in price_fids:
                        fx = fmap.get(fid)
                        if fx is not None:
                            nfx = _mutate_fixture_prices(fx, rng, now, num_markets=3)
                            fmap[fid] = nfx
                            mutated_fxs.append(nfx)

                    if mode == "cdp":
                        gen = generations.get(key)
                        items: list[dict[str, Any]] = []
                        for fid in remove_fids:
                            it: dict[str, Any] = {
                                "url": f"https://{host}/api/odds/{fid}",
                                "captured_at": now,
                                "data": {"op": "remove", "fid": fid},
                            }
                            if gen is not None:
                                it["generation"] = gen
                            items.append(it)
                        for fx in added_fxs + mutated_fxs:
                            it = {
                                "url": f"https://{host}/api/odds/{fx.id}",
                                "captured_at": now,
                                "data": {"op": "upsert", "fixture": fx},
                            }
                            if gen is not None:
                                it["generation"] = gen
                            items.append(it)
                            total_quotes_ingested += sum(len(m.selections) for m in fx.markets)
                        for fid in mconf_fids:
                            fx = fmap.get(fid)
                            if fx is not None and fx.markets:
                                valid_mids = [m.id for m in fx.markets[: min(4, len(fx.markets))]
                                              if m.status == OPEN and any(s.offered and s.role for s in m.selections)]
                                mids = tuple(valid_mids or [fx.markets[0].id])
                                fmap[fid] = _confirm_fixture_markets(fx, mids, now)
                                if valid_mids:
                                    recent_fresh[key] = (fid, valid_mids[0])
                                it = {
                                    "url": f"https://{host}/api/odds/{fid}",
                                    "captured_at": now,
                                    "data": {"op": "market_confirm", "fid": fid, "market_ids": mids, "at": now},
                                }
                                if gen is not None:
                                    it["generation"] = gen
                                items.append(it)
                        if mutated_fxs and key not in recent_fresh:
                            mfx = mutated_fxs[0]
                            for m in mfx.markets:
                                if m.status == OPEN and any(s.offered and s.role for s in m.selections):
                                    recent_fresh[key] = (mfx.id, m.id)
                                    break
                        for fid in hbeat_fids:
                            fx = fmap.get(fid)
                            if fx is not None:
                                fmap[fid] = _with_confirmed_at(fx, now)
                                it = {
                                    "url": f"https://{host}/api/odds/{fid}",
                                    "captured_at": now,
                                    "data": {"op": "confirm", "fid": fid, "at": now},
                                }
                                if gen is not None:
                                    it["generation"] = gen
                                items.append(it)
                        # Occasional invalid Nike fixture (tests store rejection + fresh_fixtures tomb retention)
                        if key == "nike" and cyc % 10 == 0:
                            bad_seq += 1
                            bad_fid = f"nike-bad-{bad_seq}"
                            bad_fx = Fixture(
                                bad_fid, "Bad - Bad", "Soccer", 0.0, 300.0, (),
                                sport="soccer", home="Bad", away="Bad", start=now + 3600.0,
                            )
                            items.append({
                                "url": f"https://{host}/api/odds/{bad_fid}",
                                "captured_at": now,
                                "generation": gen,
                                "data": {"op": "upsert", "fixture": bad_fx},
                            })
                        for off in range(0, len(items), INGEST_CHUNK_SIZE):
                            gw.ingest(items[off : off + INGEST_CHUNK_SIZE], f"worker-{key}")
                    else:
                        nsrc = native_by_key[key][3]
                        for fid in remove_fids:
                            nsrc.accept({"data": {"op": "remove", "fid": fid}})
                        for fx in added_fxs + mutated_fxs:
                            nsrc.accept({"data": {"op": "upsert", "fixture": fx}})
                        for fid in mconf_fids:
                            fx = fmap.get(fid)
                            if fx is not None and fx.markets:
                                mids = tuple(m.id for m in fx.markets[: min(4, len(fx.markets))])
                                fmap[fid] = _confirm_fixture_markets(fx, mids, now)
                                nsrc.accept({"data": {"op": "market_confirm", "fid": fid, "market_ids": mids, "at": now}})
                        for fid in hbeat_fids:
                            fx = fmap.get(fid)
                            if fx is not None:
                                fmap[fid] = _with_confirmed_at(fx, now)
                                nsrc.accept({"data": {"op": "confirm", "fid": fid, "at": now}})
                        for b in nsrc.collect():
                            assert gw.store.apply(b).status == APPLIED
                            total_batches_applied += 1
                            total_quotes_ingested += sum(len(m.selections) for f in b.fixtures for m in f.markets)

                # Periodic Nike collector state heartbeat
                if cyc % 5 == 0:
                    gw.ingest([{
                        "url": "https://nike.sk/__surebet_state",
                        "captured_at": now,
                        "generation": generations["nike"],
                        "data": {"nike_lifecycle": "ingesting", "cycle": cyc},
                    }], "worker-nike")

                gw.pump()
                total_batches_applied += len(cdp_specs)

                ingest_ms.append((time.perf_counter() - t_s) * 1000.0)
                if enable_tracemalloc:
                    _, pk0 = tracemalloc.get_traced_memory()
                    c0 = max(0, pk0 - cur0)
                    churn_phase_kib["ingest"].append(c0 / 1024.0)
                    cycle_churn_bytes += c0

                # ---------------- Stage 2: Export ----------------
                if enable_tracemalloc:
                    cur1, _ = tracemalloc.get_traced_memory()
                    tracemalloc.reset_peak()
                t_s = time.perf_counter()

                _export_cycle(cyc, full_bridge=False)

                export_ms.append((time.perf_counter() - t_s) * 1000.0)
                if enable_tracemalloc:
                    _, pk1 = tracemalloc.get_traced_memory()
                    c1 = max(0, pk1 - cur1)
                    churn_phase_kib["export"].append(c1 / 1024.0)
                    cycle_churn_bytes += c1

                # ---------------- Stage 3: Plan calculation ----------------
                if enable_tracemalloc:
                    cur2, _ = tracemalloc.get_traced_memory()
                    tracemalloc.reset_peak()
                t_s = time.perf_counter()

                boost_site = cdp_keys[cyc % len(cdp_keys)]
                boost_bm = cdp_specs[boost_site][0]
                boost_ids = fixture_order[boost_bm][:5]
                gw.accept_boost(boost_bm, boost_ids, ttl_sec=60.0)
                final_plan = gw.plan()
                total_plans += 1
                # Also exercise cache-hit path on every 4th cycle
                if cyc % 4 == 0:
                    gw.plan()
                    total_plans += 1

                plan_ms.append((time.perf_counter() - t_s) * 1000.0)
                if enable_tracemalloc:
                    _, pk2 = tracemalloc.get_traced_memory()
                    c2 = max(0, pk2 - cur2)
                    churn_phase_kib["plan"].append(c2 / 1024.0)
                    cycle_churn_bytes += c2

                # ---------------- Stage 4: Refresh / Verify ----------------
                if enable_tracemalloc:
                    cur3, _ = tracemalloc.get_traced_memory()
                    tracemalloc.reset_peak()
                t_s = time.perf_counter()

                # Rotate across all 4 CDP sites and rotating fixtures/markets:
                # 1 forced async verify roundtrip (STATUS_REFRESHED) + 1 alternating fresh_enough / cooldown check.
                refreshed_pair: tuple[str, str, str, str] | None = None
                for r_off in range(2):
                    s_key = cdp_keys[(cyc + r_off) % len(cdp_keys)]
                    bm, _src_n, host, _cov, _avg, fenced = cdp_specs[s_key]
                    fids = fixture_order[bm]
                    fmap = active_fixtures[bm]

                    if r_off == 0:
                        target_idx = (cyc * 3) % len(fids)
                        fid = fids[target_idx]
                        fx = fmap[fid]
                        target_mkt = next(
                            (m for m in fx.markets if m.status == OPEN and any(s.offered and s.role for s in m.selections)),
                            fx.markets[0],
                        )
                        target_sel = next((s for s in target_mkt.selections if s.offered), target_mkt.selections[0])
                        force_fresh = True
                        max_conf_age = 15.0
                    elif cyc % 2 == 0:
                        # Fresh-enough shortcut on a fixture/market updated in this cycle's ingest
                        fresh_hit = recent_fresh.get(s_key)
                        if fresh_hit and fresh_hit[0] in fmap:
                            fid, mid_want = fresh_hit
                            fx = fmap[fid]
                            target_mkt = next((m for m in fx.markets if m.id == mid_want), fx.markets[0])
                        else:
                            fid = next((k for k, v in fmap.items() if v.confirmed_at >= now - 14.0 and v.markets), fids[0])
                            fx = fmap[fid]
                            target_mkt = next(
                                (m for m in fx.markets if m.status == OPEN and any(s.offered and s.role for s in m.selections)),
                                fx.markets[0],
                            )
                        target_sel = next((s for s in target_mkt.selections if s.offered), target_mkt.selections[0])
                        force_fresh = False
                        max_conf_age = 15.0
                    else:
                        # Cooldown path on the fixture just refreshed in r_off==0
                        assert refreshed_pair is not None
                        clock.t += 0.02
                        s_key, bm, fid, mid_want = refreshed_pair
                        host = cdp_specs[s_key][2]
                        fx = active_fixtures[bm][fid]
                        target_mkt = next((m for m in fx.markets if m.id == mid_want), fx.markets[0])
                        target_sel = next((s for s in target_mkt.selections if s.offered), target_mkt.selections[0])
                        force_fresh = False
                        max_conf_age = 0.01

                    req_id = f"req-{cyc}-{r_off}"
                    req = RefreshRequest(
                        bookmaker=bm,
                        fixture_id=fid,
                        request_id=req_id,
                        market_ids=(target_mkt.id,),
                        selection_ids=(target_sel.id,) if target_sel.offered else (),
                        deadline_ms=10_000,
                        max_confirmed_age_sec=max_conf_age,
                        force_fresh=force_fresh,
                    )

                    if force_fresh:
                        out_box: list[Any] = []
                        th = threading.Thread(target=lambda r=req, box=out_box: box.append(gw.request_refresh(r)), daemon=True)
                        th.start()
                        # Wait deterministically for ticket registration in pending_verifications
                        rid_found = False
                        for _ in range(2000):
                            pv = gw.pending_verifications()
                            if any(row["request_id"] == req_id for row in pv["items"]):
                                rid_found = True
                                break
                            time.sleep(0.0002)
                        assert rid_found, f"pending_verifications missing {req_id}"
                        clock.t += 0.05
                        refreshed_fx = _mutate_fixture_prices(fx, rng, clock.t, num_markets=1)
                        # Ensure target market itself gets updated timestamp
                        refreshed_fx = _confirm_fixture_markets(refreshed_fx, (target_mkt.id,), clock.t)
                        fmap[fid] = refreshed_fx
                        total_quotes_ingested += sum(len(m.selections) for m in refreshed_fx.markets)
                        ing_item: dict[str, Any] = {
                            "url": f"https://{host}/api/odds/{fid}",
                            "captured_at": clock.t,
                            "data": {"op": "upsert", "fixture": refreshed_fx},
                        }
                        gen = generations.get(s_key)
                        if gen is not None:
                            ing_item["generation"] = gen
                        gw.ingest([ing_item], "verify-worker")
                        ack = gw.submit_verify_result(req_id, ok_flag=True, generation=gen)
                        assert ack is True, f"submit_verify_result failed: {ack}"
                        th.join(timeout=10.0)
                        assert out_box, f"refresh thread timed out for {req_id}"
                        res = out_box[0]
                        assert res.status == STATUS_REFRESHED, (s_key, fid, res.status, res.error)
                        total_refreshes_ok += 1
                        refreshed_pair = (s_key, bm, fid, target_mkt.id)
                    else:
                        res = gw.request_refresh(req)
                        expected = (STATUS_FRESH_ENOUGH,) if cyc % 2 == 0 else (STATUS_COOLDOWN,)
                        if res.status not in expected:
                            assert res.status in (STATUS_FRESH_ENOUGH, STATUS_COOLDOWN), (
                                s_key, fid, res.status, res.error
                            )
                        if res.ok:
                            total_refreshes_ok += 1
                    total_refreshes += 1

                refresh_ms.append((time.perf_counter() - t_s) * 1000.0)
                if enable_tracemalloc:
                    _, pk3 = tracemalloc.get_traced_memory()
                    c3 = max(0, pk3 - cur3)
                    churn_phase_kib["refresh"].append(c3 / 1024.0)
                    cycle_churn_bytes += c3
                    churn_kib_samples.append(cycle_churn_bytes / 1024.0)

                # ---------------- Checkpoints (excluded from work_s) ----------------
                if cyc in checkpoint_set:
                    pause_t0 = time.perf_counter()
                    if cyc % 20 == 0 or cyc == cycles:
                        st_snap = gw.status()
                        assert st_snap["schema"] == "surebet-collector-status/1"
                    gc.collect()
                    traced_bytes = 0
                    if enable_tracemalloc:
                        traced_bytes, _ = tracemalloc.get_traced_memory()
                        if cyc == checkpoints[0]:
                            first_snap = tracemalloc.take_snapshot()
                        elif cyc == checkpoints[-1]:
                            last_snap = tracemalloc.take_snapshot()
                        rss_kib = 0
                    else:
                        rss_kib = _rss_now_kib()
                    checkpoint_rows.append({
                        "cycle": cyc,
                        "rss_mib": round(rss_kib / 1024.0, 2),
                        "rss_kib": rss_kib,
                        "tracemalloc_retained_mib": round(traced_bytes / (1024.0 * 1024.0), 3),
                        "tracemalloc_retained_kib": round(traced_bytes / 1024.0, 2),
                        "store_tombs": sum(len(s.tombs) for s in gw.store._sources.values()),
                        "nike_fresh_fixtures": len(gw.sites["nike"].fresh_fixtures),
                        "refresh_last_done": len(gw._refresh_coordinator._last_done),
                        "bridge_static_entries": sum(len(m) for m in bridge._STATIC.values()),
                    })
                    work_pause_s += time.perf_counter() - pause_t0

            work_sec = max(1e-6, (time.perf_counter() - work_t0) - work_pause_s)
            total_wall_sec = max(1e-6, time.perf_counter() - work_t0)

            # Sync consumer_store with final post-refresh state before digest
            _export_cycle(cycles + 1, full_bridge=True, skip_wire=True)

            # Final deterministic digest
            digest = _compute_digest(
                gw,
                consumer_store,
                clock.t,
                final_plan,
                total_quotes_ingested,
                total_batches_applied,
                total_refreshes_ok,
            )

            # Memory slopes & top 5 retained allocation sites
            cp_cycles = [float(r["cycle"]) for r in checkpoint_rows]
            cp_rss_kib = [float(r["rss_kib"]) for r in checkpoint_rows]
            cp_tm_kib = [float(r["tracemalloc_retained_kib"]) for r in checkpoint_rows]

            rss_slope_kib = _ols_slope(cp_cycles, cp_rss_kib)
            tm_slope_kib = _ols_slope(cp_cycles, cp_tm_kib)

            top_sites: list[dict[str, Any]] = []
            if first_snap is not None and last_snap is not None:
                diffs = [d for d in last_snap.compare_to(first_snap, "lineno") if d.size_diff > 0]
                for stat in diffs[:5]:
                    frame = stat.traceback[0]
                    top_sites.append({
                        "site": f"{_rel_site(frame.filename)}:{frame.lineno}",
                        "growth_kib": round(stat.size_diff / 1024.0, 2),
                        "size_kib": round(stat.size / 1024.0, 2),
                        "count_diff": stat.count_diff,
                    })

            mid_row = checkpoint_rows[len(checkpoint_rows) // 2]
            start_row = checkpoint_rows[0]
            end_row = checkpoint_rows[-1]

            gw._refresh_workers.shutdown(wait=True)

            return {
                "config": {
                    "events": events,
                    "cycles": cycles,
                    "seed": seed,
                    "bookmakers": [s[1] for s in BOOKMAKER_SPECS],
                    "initial_fixtures": sum(len(v) for v in active_fixtures.values()),
                    "initial_quotes": initial_quotes,
                    "checkpoints": checkpoints,
                },
                "timing": {
                    "work_sec": round(work_sec, 3),
                    "total_wall_sec": round(total_wall_sec, 3),
                    "throughput": {
                        "cycles_per_sec": round(cycles / work_sec, 2),
                        "quotes_ingested_per_sec": round(total_quotes_ingested / work_sec, 1),
                        "ingest_phase_quotes_per_sec": round(
                            total_quotes_ingested / max(1e-6, sum(ingest_ms) / 1000.0), 1
                        ),
                        "exports_per_sec": round(total_exports / work_sec, 2),
                        "plans_per_sec": round(total_plans / work_sec, 2),
                        "refreshes_per_sec": round(total_refreshes / work_sec, 2),
                    },
                    "counts": {
                        "quotes_ingested": total_quotes_ingested,
                        "batches_applied": total_batches_applied,
                        "exports": total_exports,
                        "plans": total_plans,
                        "refreshes": total_refreshes,
                        "refreshes_ok": total_refreshes_ok,
                    },
                    "latency_ms": {
                        "ingest_pump": _latency_stats(ingest_ms),
                        "export": _latency_stats(export_ms),
                        "plan": _latency_stats(plan_ms),
                        "refresh": _latency_stats(refresh_ms),
                    },
                },
                "memory": {
                    "rss": {
                        "before_load_mib": round(rss_before_load_kib / 1024.0, 2),
                        "after_cold_mib": round(rss_after_cold_kib / 1024.0, 2),
                        "start_mib": start_row["rss_mib"],
                        "mid_mib": mid_row["rss_mib"],
                        "end_mib": end_row["rss_mib"],
                        "peak_mib": _peak_rss_mib(),
                        "slope_kib_per_cycle": round(rss_slope_kib, 3),
                    },
                    "tracemalloc": {
                        "start_retained_mib": start_row["tracemalloc_retained_mib"],
                        "mid_retained_mib": mid_row["tracemalloc_retained_mib"],
                        "end_retained_mib": end_row["tracemalloc_retained_mib"],
                        "retention_slope_kib_per_cycle": round(tm_slope_kib, 3),
                        "per_cycle_churn_kib": round(sum(churn_kib_samples) / len(churn_kib_samples), 2) if churn_kib_samples else 0.0,
                        "per_cycle_churn_p95_kib": round(_percentile(sorted(churn_kib_samples), 0.95), 2) if churn_kib_samples else 0.0,
                        "churn_by_phase_mean_kib": {
                            k: round(sum(v) / len(v), 2) if v else 0.0 for k, v in churn_phase_kib.items()
                        },
                        "checkpoints": checkpoint_rows,
                        "top_5_retained_sites": top_sites,
                    },
                },
                "digest": digest,
            }
        finally:
            if enable_tracemalloc:
                tracemalloc.stop()
            locks.release_all()
            bridge._STATIC.clear()
            if saved_env is not None:
                os.environ["SUREBET_BOOKMAKERS_CONFIG"] = saved_env


def _print_human_report(res: dict[str, Any]) -> None:
    cfg = res["config"]
    tm = res["timing"]
    tp = tm["throughput"]
    lat = tm["latency_ms"]
    mem = res["memory"]
    rss = mem["rss"]
    tr = mem["tracemalloc"]
    dig = res["digest"]

    print(
        f"Gateway + OddsStore Benchmark | events={cfg['events']} cycles={cfg['cycles']} "
        f"seed={cfg['seed']} books={len(cfg['bookmakers'])} "
        f"init_fixtures={cfg['initial_fixtures']} init_quotes={cfg['initial_quotes']:,}"
    )
    tm_extra = f", pass1={tm.get('pass1_wall_sec', tm['total_wall_sec']):.2f}s, tracemalloc_pass={tm['tracemalloc_pass_sec']:.2f}s, total={tm.get('total_bench_sec', tm['total_wall_sec']):.2f}s" if "tracemalloc_pass_sec" in tm else ""
    print(f"Runtime: work={tm['work_sec']:.2f}s (cycles_wall={tm['total_wall_sec']:.2f}s{tm_extra})")
    print()
    print("Throughput:")
    print(f"  cycles/sec            : {tp['cycles_per_sec']:.2f}")
    print(f"  quotes ingested/sec   : {tp['quotes_ingested_per_sec']:,.1f}  (ingest-only: {tp['ingest_phase_quotes_per_sec']:,.1f})")
    print(f"  exports/sec           : {tp['exports_per_sec']:.2f}  ({tm['counts']['exports']:,} stream exports)")
    print(f"  plans/sec             : {tp['plans_per_sec']:.2f}  ({tm['counts']['plans']:,} plans)")
    print(f"  refreshes/sec         : {tp['refreshes_per_sec']:.2f}  ({tm['counts']['refreshes_ok']}/{tm['counts']['refreshes']} ok)")
    print()
    print("Latency (ms):")
    print(f"  {'Stage':<16} {'p50':>9} {'p95':>9} {'max':>9} {'mean':>9} {'total':>11}")
    print(f"  {'-' * 65}")
    for key, label in (("ingest_pump", "ingest/pump"), ("export", "export"), ("plan", "plan"), ("refresh", "refresh")):
        row = lat[key]
        print(f"  {label:<16} {row['p50_ms']:>9.2f} {row['p95_ms']:>9.2f} {row['max_ms']:>9.2f} {row['mean_ms']:>9.2f} {row['total_ms']:>11.1f}")
    print()
    print("Memory & Retention:")
    print(
        f"  RSS (MiB)             : before={rss['before_load_mib']:.2f} cold={rss['after_cold_mib']:.2f} "
        f"start={rss['start_mib']:.2f} mid={rss['mid_mib']:.2f} end={rss['end_mib']:.2f} peak={rss['peak_mib']:.2f} "
        f"| slope={rss['slope_kib_per_cycle']:+.2f} KiB/cycle"
    )
    print(
        f"  tracemalloc (MiB)     : start={tr['start_retained_mib']:.3f} mid={tr['mid_retained_mib']:.3f} "
        f"end={tr['end_retained_mib']:.3f} | slope={tr['retention_slope_kib_per_cycle']:+.2f} KiB/cycle"
    )
    print(
        f"  Allocation churn      : mean={tr['per_cycle_churn_kib']:.1f} KiB/cycle  "
        f"p95={tr['per_cycle_churn_p95_kib']:.1f} KiB/cycle  "
        f"(ingest={tr['churn_by_phase_mean_kib']['ingest']:.1f}, export={tr['churn_by_phase_mean_kib']['export']:.1f}, "
        f"plan={tr['churn_by_phase_mean_kib']['plan']:.1f}, refresh={tr['churn_by_phase_mean_kib']['refresh']:.1f})"
    )
    print()
    print("Checkpoints (after forced gc.collect):")
    print(f"  {'Cycle':>6} {'RSS MiB':>9} {'Retained MiB':>13} {'Tombs':>8} {'NikeFresh':>10} {'RefreshMem':>11} {'BridgeStatic':>13}")
    print(f"  {'-' * 74}")
    for cp in tr["checkpoints"]:
        print(
            f"  {cp['cycle']:>6} {cp['rss_mib']:>9.2f} {cp['tracemalloc_retained_mib']:>13.3f} "
            f"{cp['store_tombs']:>8} {cp['nike_fresh_fixtures']:>10} {cp['refresh_last_done']:>11} {cp['bridge_static_entries']:>13}"
        )
    print()
    print("Top 5 Retained Allocation Sites (last vs first checkpoint):")
    for idx, site in enumerate(tr["top_5_retained_sites"], 1):
        print(f"  {idx}. {site['site']}  growth={site['growth_kib']:+.2f} KiB  total={site['size_kib']:.2f} KiB  ({site['count_diff']:+d} blocks)")
    print()
    print("Output Digest:")
    print(f"  sha256                : {dig['sha256']}")
    print(
        f"  store totals          : fixtures={dig['total_store_fixtures']:,} markets={dig['total_store_markets']:,} "
        f"quotes={dig['total_store_quotes']:,}"
    )
    print(
        f"  exported totals       : events={dig['total_exported_events']:,} markets={dig['total_exported_markets']:,} "
        f"quotes={dig['total_exported_quotes']:,}"
    )
    print(f"  plan wanted counts    : {dig['plan_wanted_counts']}")


def _merge_tracemalloc(perf_res: dict[str, Any], tm_res: dict[str, Any]) -> dict[str, Any]:
    assert perf_res["digest"]["sha256"] == tm_res["digest"]["sha256"], (
        f"Determinism mismatch between clean pass and tracemalloc pass: "
        f"{perf_res['digest']['sha256']} != {tm_res['digest']['sha256']}"
    )
    tm_data = tm_res["memory"]["tracemalloc"]
    merged_cps = []
    for p_cp, t_cp in zip(perf_res["memory"]["tracemalloc"]["checkpoints"], tm_data["checkpoints"]):
        assert p_cp["cycle"] == t_cp["cycle"]
        merged_cps.append({
            **p_cp,
            "tracemalloc_retained_mib": t_cp["tracemalloc_retained_mib"],
            "tracemalloc_retained_kib": t_cp["tracemalloc_retained_kib"],
        })
    tm_data["checkpoints"] = merged_cps
    perf_res["memory"]["tracemalloc"] = tm_data
    perf_res["timing"]["tracemalloc_pass_sec"] = tm_res["timing"]["total_wall_sec"]
    return perf_res


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--events", type=int, default=1200, help="Number of canonical synthetic events (default: 1200)")
    ap.add_argument("--cycles", type=int, default=220, help="Number of sustained benchmark cycles (default: 220)")
    ap.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed (default: 42)")
    ap.add_argument("--json", type=Path, default=None, help="Optional path to write JSON benchmark output")
    ap.add_argument("--tracemalloc-only", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.events < 10:
        ap.error("--events must be >= 10")
    if args.cycles < 10:
        ap.error("--cycles must be >= 10")

    if args.tracemalloc_only:
        tm_result = run_benchmark(args.events, args.cycles, args.seed, enable_tracemalloc=True)
        print(json.dumps(tm_result, ensure_ascii=False))
        return 0

    perf_t0 = time.perf_counter()
    perf_result = run_benchmark(args.events, args.cycles, args.seed, enable_tracemalloc=False)
    pass1_wall = time.perf_counter() - perf_t0
    child_cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--events", str(args.events),
        "--cycles", str(args.cycles),
        "--seed", str(args.seed),
        "--tracemalloc-only",
    ]
    tm_t0 = time.perf_counter()
    proc = subprocess.run(child_cmd, capture_output=True, text=True, check=True)
    tm_wall = time.perf_counter() - tm_t0
    tm_result = json.loads(proc.stdout)
    result = _merge_tracemalloc(perf_result, tm_result)
    result["timing"]["pass1_wall_sec"] = round(pass1_wall, 3)
    result["timing"]["tracemalloc_pass_sec"] = round(tm_wall, 3)
    result["timing"]["total_bench_sec"] = round(time.perf_counter() - perf_t0, 3)

    _print_human_report(result)
    if args.json is not None:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
