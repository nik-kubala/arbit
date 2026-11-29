"""Offline scanner test inputs with native IDs and an independent test registry."""
from __future__ import annotations

import time
from collections import defaultdict
from contextlib import closing
from unittest.mock import patch

from . import config, main
from .ingestion import bridge, runtime
from .ingestion.contract import (
    NOT_APPLICABLE, REGULATION, SNAPSHOT, TOTALS, WINNER, Batch, Fixture,
    Health, Market, Selection, Semantics,
)
from .ingestion.store import APPLIED, OddsStore
from .match_store import MatchStore
from .identity import exact_name


def scan_native(directory, events, notifier, sent, first_seen=None, *, live=False, registry=None):
    """Translate hand-built test inputs into single-source fixtures, never fake the gate."""
    path = str(directory / "test-identity.sqlite3")
    odds = OddsStore(identity_index=True)
    now = time.time()
    sources = defaultdict(list)
    with closing(MatchStore(path)) as store:
        competitions, participants = set(), set()
        for event in events:
            markets = defaultdict(list)
            for key, outcomes in event.markets.items():
                if key == "h2h":
                    size = 3 if event.sport == "soccer" else 2
                    meaning = Semantics(WINNER, size, scope=REGULATION if size == 3 else NOT_APPLICABLE)
                elif key.startswith("totals_"):
                    meaning = Semantics(TOTALS, 2, scope=NOT_APPLICABLE, unit="sets",
                                        line=float(key.split("_", 1)[1]))
                else:
                    raise AssertionError(f"Unsupported test market: {key}")
                by_book = defaultdict(list)
                for outcome, quotes in outcomes.items():
                    for quote in quotes:
                        by_book[quote.bookmaker].append(Selection(outcome, outcome, quote.price, role=outcome))
                for book, selections in by_book.items():
                    markets[book].append(Market(key, key, tuple(selections), semantics=meaning))
            for book, offered in markets.items():
                sources[book].append(Fixture(event.id, event.id, event.sport, now, 120, tuple(offered),
                                             sport=event.sport, competition=event.league,
                                             competition_id="test-" + event.league, home=event.home,
                                             away=event.away, start=event.start.timestamp(), live=live,
                                             score=event.score))
                competitions.add((book, event.sport, "test-" + event.league))
                participants.update((book, event.sport, exact_name(name)) for name in (event.home, event.away))
        for book, sport, native in sorted(participants):
            store.record_verified_binding("participant", book, "offline-test", sport, native, native,
                                          provenance="Independently labelled test fixture", author="test")
        for book, sport, comp in sorted(competitions):
            store.record_verified_binding("competition", book, "offline-test", sport, comp, comp,
                                          provenance="Independently labelled test fixture", author="test")
        if registry is not None:
            registry(store)
    for book, fixtures in sources.items():
        assert odds.apply(Batch(book, "offline-test", "test", 0, SNAPSHOT, now,
                                Health(True, "connected", ttl=120), fixtures=tuple(fixtures))).status == APPLIED
    exported = [bridge.export(odds, book, live, now)[0] for book in sources]
    with patch.object(config, "MATCH_STORE_FILE", path), patch.object(runtime, "STORE", odds), \
            patch.object(main, "fetch_all", return_value=exported):
        return main.scan_once([], notifier, sent, first_seen, live=live)
