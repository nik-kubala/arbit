"""Reproducible virtual-clock comparison, run with python -m surebet.coop.simulation."""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

from ..ingestion.contract import Fixture, Market, Selection
from ..ingestion.registry import infos
from .authority import Authority, BACKSTOP, PRIMARY
from .markets import project


def _sample(at):
    cell = Selection("1", "", 2., extra={"confirmed_at": at})
    market = Market("2", "", (cell,), confirmed_at=at, observed_at=at)
    return Fixture("3", "", "", at, 300., (market,), start=2000.)


def _run(state, nodes):
    now = 1000.
    clock = lambda: now
    book = "tipsport"
    auth = Authority(state, {book: 10.}.get, clock=clock, monotonic=clock)
    auth.catalogue(book, _sample(now))
    work = []
    for step in range(180):
        now = 1022. + step / 5
        for node in nodes:
            if node == PRIMARY and 100 <= step < 140:
                continue  # crash
            lag = 9000 if node == PRIMARY and 20 <= step < 60 else 0
            lease = auth.call(node, "lease", {"book": book, "status": "ready", "ceiling": 10.,
                              "instance": ("a" if node == PRIMARY else "b") * 32, "lag_ms": lag})
            req = {"book": book, "fence": lease["fence"]}
            if not req["fence"] or not auth.call(node, "permit", req)["ok"]:
                continue
            fx = _sample(now)
            body = dict(req, seq=lease["seq"]+1, ticket=None, rows=[project(fx, fx.markets[0])])
            if auth.call(node, "ingest", body)["ok"]:
                actual = auth.store.find_fixture(infos()[book].bookmaker, fx.id)
                if actual and actual.markets[0].confirmed_at == now:
                    work.append((step, node))
    return work


def simulate():
    with tempfile.TemporaryDirectory() as state:
        base = _run(Path(state), (PRIMARY,))
        work = _run(Path(state), (PRIMARY, BACKSTOP))
    backup = [s for s, n in work if n == BACKSTOP]
    return {"primary_only": len(base), "cooperative": len(work), "backstop": len(backup),
            "peak_1s": max(sum(t <= s < t + 5 for s, _ in work) for t, _ in work),
            "recovery_ms": 200 * max(min(s - fault for s in backup if s >= fault) for fault in (20, 100))}


if __name__ == "__main__":
    print(json.dumps(simulate()))
