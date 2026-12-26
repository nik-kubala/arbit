"""Offline meranie kontextu dráhy A a celého ArbSearch.state() vrátane JSON.

Spusti z prázdneho dočasného adresára s PYTHONPATH nastaveným na koreň projektu:
python -m tools.benchmarks.bench_active_context --episodes 16000 --cards 20
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sqlite3
import statistics
import tempfile
import time
from contextlib import closing
from pathlib import Path

from surebet.inspector.arb import ArbSearch
from surebet.inspector.arb_history import ArbHistory
from surebet.inspector.hub import Hub
from surebet.inspector.tests_feasibility_and_returns import _Clock, _make_row


def _row(clock, i, *, current=False):
    row = _make_row(clock, state="active" if current and i % 5 == 0 else "invalid",
                    event_url_a=None, event_url_b=None)
    row["event"]["id"] = f"event-{i}"
    legs = []
    for leg in row["legs"]:
        leg["fixture"] = f"{leg['fixture']}-{i}"
        legs.append([leg[k] for k in ("family", "bookmaker", "source", "fixture", "market_id", "selection_id")])
    row["key"] = "ver:" + json.dumps([row["event"]["id"], "market", sorted(legs)], separators=(",", ":"))
    return row


def seed(path, clock, episodes, cards):
    # Stará história: 3:1 Inspector/Scanner, každý piaty záznam opakuje kľúč.
    # Reálne zápisy vrátane komprimovaných dát, prechodov a všetkých indexov.
    with closing(ArbHistory(path, clock=clock)) as inspector, \
            closing(ArbHistory(path, clock=clock, producer="scanner")) as scanner:
        for start in range(0, episodes, 200):
            batch = {inspector: [], scanner: []}
            for i in range(start, min(start + 200, episodes)):
                source = scanner if i % 4 == 0 else inspector
                old = _Clock(clock.t - 3600 - (episodes - i) * 90)
                rec = _row(old, i - 4 if i % 5 == 4 else i)
                batch[source].append(("scanner" if source is scanner else "A", f"run{i // 500}", rec, {}))
            for history, rows in batch.items():
                history.write(rows)
        current = [_row(clock, i, current=True) for i in range(cards)]
        inspector.write([("A", "current", row, {}) for row in current])
        assert inspector._con.execute("SELECT COUNT(*) FROM episodes").fetchone()[0] == episodes + cards
        return current


def measure(path, clock, current, repeats):
    with closing(ArbHistory(path, clock=clock, defer_recovery=True)) as history, \
            closing(Hub([], {}, clock=clock)) as hub:
        search = ArbSearch(hub, clock=clock, history=history)
        search.running = True
        search.lanes["A"].opps = {r["key"]: r for r in current}
        read = history.active_episode_context
        contexts, totals = [], []
        latest = None

        def timed(*args, **kwargs):
            nonlocal latest
            start = time.perf_counter_ns()
            latest = read(*args, **kwargs)
            contexts.append((time.perf_counter_ns() - start) / 1e6)
            return latest

        history.active_episode_context = timed
        for _ in range(repeats + 1):
            start = time.perf_counter_ns()
            state = search.state()
            json.dumps(state, ensure_ascii=False, separators=(",", ":"), default=str).encode()
            totals.append((time.perf_counter_ns() - start) / 1e6)
            assert len(state["opportunities"]) == len(current)
        assert len(contexts) == len(totals) and not history.written
        for name, samples in (("context", contexts), ("state+JSON", totals)):
            warm = sorted(samples[1:])
            print(f"{name} ms: first={samples[0]:.3f} p50={statistics.median(warm):.3f} "
                  f"p95={warm[math.ceil(0.95 * repeats) - 1]:.3f}")
        digest = hashlib.sha256(repr(latest).encode()).hexdigest()
        print("context sha256:", digest)
        return digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--episodes", type=int, default=16000)
    parser.add_argument("--cards", type=int, default=20)
    parser.add_argument("--repeats", type=int, default=21)
    parser.add_argument("--compare-existing", action="store_true",
                        help="Zmerať dočasný archív pred výslovnou údržbou a po nej.")
    args = parser.parse_args()
    if min(args.episodes, args.cards) < 0 or args.repeats < 1:
        parser.error("Počty nesmú byť záporné a treba aspoň jedno opakovanie.")
    print("SQLite", sqlite3.sqlite_version, vars(args))
    with tempfile.TemporaryDirectory() as directory:
        path = str(Path(directory) / "history.db")
        clock = _Clock(1_800_000_000.0)
        if args.compare_existing:
            from surebet.inspector.arb_history import _SCHEMA, _SCHEMA2
            from surebet.inspector.history_indexes import maintain

            with closing(sqlite3.connect(path)) as con:
                con.executescript("PRAGMA auto_vacuum=INCREMENTAL; PRAGMA journal_mode=WAL;" + _SCHEMA + _SCHEMA2)
        current = seed(path, clock, args.episodes, args.cards)
        before = measure(path, clock, current, args.repeats)
        if args.compare_existing:
            db = Path(path)
            size = db.stat().st_size
            start = time.perf_counter_ns()
            created = maintain(db, apply=True)
            elapsed = (time.perf_counter_ns() - start) / 1e6
            assert len(created) == 2
            print(f"indexy: {elapsed:.3f} ms, zmena veľkosti DB: {db.stat().st_size - size} B")
            after = measure(path, clock, current, args.repeats)
            assert before == after


if __name__ == "__main__":
    main()
