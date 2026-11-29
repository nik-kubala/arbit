"""Benchmark overenej identity: plná historická cesta vs nová resolved cesta (cold/warm).

Reprezentatívna hustota: 100 kníh × 200 zápasov (20 000 natívnych zápasov, 60 000 kurzov).
V jednej časovej skupine je desať rôznych dvojíc. Meria wall/CPU/RSS vrátane exportu,
klasifikácie a kontroly aktuálnych natívnych nôh, bez I/O zberačov a Telegramu.

Nespúšťa sa v `python -m surebet.tests`; spusti `python -m surebet.verified_identity_bench`.
"""
from __future__ import annotations

import json
import resource
import tempfile
import time
from pathlib import Path

from . import arbitrage, matcher, publication
from .identity import exact_name
from .incremental import ArbMemo
from .incremental_match import MatchMemo
from .ingestion import bridge
from .ingestion.contract import REGULATION, SNAPSHOT, WINNER, Batch, Fixture, Health, Market, Selection, Semantics
from .ingestion.store import APPLIED, OddsStore
from .match_store import MatchStore, evidence_snapshot

BOOKS = tuple(f"Bench{i:03d}" for i in range(100))
EVENTS = 200
PAIRS = tuple((f"Alpha Team {i}", f"Beta Team {i}") for i in range(10))
SOURCE = "prematch"


def _rss_mb() -> float:
    # macOS: ru_maxrss v bajtoch, Linux v KiB
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(value / (1024 * 1024 if value > 10**7 else 1024), 1)


def _build(registry: Path, now: float) -> OddsStore:
    odds = OddsStore(identity_index=True)
    store = MatchStore(path=str(registry))
    semantics = Semantics(WINNER, 3, scope=REGULATION)
    try:
        for n, book in enumerate(BOOKS):
            fixtures = []
            for i in range(EVENTS):
                home, away = PAIRS[i % len(PAIRS)]
                prices = tuple(3.2 if j == n % 3 else 2.7 for j in range(3))
                picks = tuple(Selection(role, name, p, role=role) for role, name, p in
                              zip(("home", "draw", "away"), (home, "Draw", away), prices))
                market = Market(f"m{i}", "Winner", picks, semantics=semantics)
                fixtures.append(Fixture(str(i), f"{home} – {away}", "soccer", now, 600, (market,),
                                        sport="soccer", competition="Bench League", competition_id="bench",
                                        home=home, away=away, start=now + 3600 + i // len(PAIRS) * 900))
            assert odds.apply(Batch(book, SOURCE, "bench", 0, SNAPSHOT, now,
                                    Health(True, "connected", ttl=600),
                                    fixtures=tuple(fixtures))).status == APPLIED
            store.record_verified_binding("competition", book, SOURCE, "soccer", "bench",
                                          "bench-league", provenance="bench fixture", author="bench")
            for pair in PAIRS:
                for name in pair:
                    native = exact_name(name)
                    store.record_verified_binding("participant", book, SOURCE, "soccer", native, native,
                                                  provenance="bench fixture", author="bench")
    finally:
        store.close()
    return odds


def _timed(label: str, fn) -> tuple[object, dict]:
    w0, c0 = time.perf_counter(), time.process_time()
    result = fn()
    wall, cpu = time.perf_counter() - w0, time.process_time() - c0
    return result, {"label": label, "wall_s": round(wall, 3), "cpu_s": round(cpu, 3),
                    "rss_mb": _rss_mb()}


def run() -> dict:
    with tempfile.TemporaryDirectory(prefix="vi-bench-") as td:
        registry = Path(td) / "registry.sqlite3"
        now = time.time()
        odds, row = _timed("build + registry", lambda: _build(registry, now))
        rows = [row]
        sources, row = _timed("native export", lambda: [bridge.export(odds, b, False, now)[0] for b in BOOKS])
        rows.append(row)
        snap, row = _timed("registry snapshot", lambda: evidence_snapshot(registry, now=now))
        rows.append(row | {"bindings": len(snap.records)})
        memo, arb = MatchMemo(), ArbMemo()

        def classify(groups, engine):
            res = arbitrage.classify_opportunities(groups, min_profit=0.5, max_age_sec=600,
                                                   now=now, engine=engine)
            return res.confirmed + res.provisional

        for label, m, engine in (("legacy", None, None), ("verified full", None, None),
                                  ("verified cold", memo, arb), ("verified warm", memo, arb)):
            def match():
                if label == "legacy":
                    return matcher.merge_sources(sources)
                return matcher.resolve_verified(sources, evidence=snap, memo=m).confirmed

            groups, row = _timed(label + " / match", match)
            rows.append(row | {"groups": len(groups), "members": sum(len(e.members) for e in groups)})
            tips, row = _timed(label + " / classify", lambda: classify(groups, engine))
            rows.append(row | {"opportunities": len(tips)})
            if label != "legacy":
                def gate():
                    return sum(publication.validate_current((sb,), snap, 600, odds) for sb in tips)

                active, row = _timed(label + " / gate", gate)
                rows.append(row | {"active": active})
                assert len(groups) == EVENTS and len(tips) == active == EVENTS
            del groups, tips
        result = {"books": len(BOOKS), "events": len(BOOKS) * EVENTS,
                  "markets": len(BOOKS) * EVENTS, "quotes": len(BOOKS) * EVENTS * 3, "rows": rows}
        print(json.dumps(result, ensure_ascii=False))
        return result


if __name__ == "__main__":
    run()
