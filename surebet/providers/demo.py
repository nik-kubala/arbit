"""Ukážka bez siete; prechádza rovnakým ingestom, registrom a bránou ako scanner."""
from __future__ import annotations

import time
from pathlib import Path

from ..ingestion import bridge, runtime
from ..ingestion.contract import NOT_APPLICABLE, SNAPSHOT, WINNER, Batch, Fixture, Health, Market, Selection, Semantics
from ..identity import exact_name

SOURCE = "offline-demo"
COMPETITION = "demo-itf-gubbio"
START = (int(time.time()) // 60) * 60 + 3 * 3600


def configure_registry(directory: str) -> str:
    from ..match_store import MatchStore

    path = str(Path(directory) / "identity.sqlite3")
    store = MatchStore(path)
    try:
        for book in ("Bet365", "Tipsport"):
            store.record_verified_binding("competition", book, SOURCE, "tennis", COMPETITION,
                                          COMPETITION, author="offline-demo", provenance="Syntetická ukážka")
            for name in ("Sardo, Gabriel", "Alfano, Filippo"):
                native = exact_name(name)
                store.record_verified_binding("participant", book, SOURCE, "tennis", native, native,
                                              author="offline-demo", provenance="Syntetická ukážka")
    finally:
        store.close()
    return path


class DemoSource:
    def __init__(self, book: str, home: str, away: str, home_price: float, away_price: float):
        self.name, self.home, self.away = book, home, away
        self.market = Market("winner", "Víťaz zápasu", (
            Selection("1", home, home_price, role="home"),
            Selection("2", away, away_price, role="away"),
        ), semantics=Semantics(WINNER, 2, scope=NOT_APPLICABLE))

    def fetch(self):
        now = time.time()
        fx = Fixture("gubbio-1", f"{self.home} – {self.away}", "tennis", now, 120, (self.market,),
                     sport="tennis", competition="ITF Gubbio", competition_id=COMPETITION,
                     home=self.home, away=self.away, start=START,
                     url=f"https://example.com/{self.name.lower()}/gubbio-1")
        runtime.STORE.apply(Batch(self.name, SOURCE, SOURCE, 0, SNAPSHOT, now,
                                  Health(True, "connected", ttl=120), fixtures=(fx,)))
        return bridge.export(runtime.STORE, self.name, False, now)[0]


class DemoSourceA(DemoSource):
    _log_service = "Demo A"

    def __init__(self):
        super().__init__("Bet365", "Sardo, Gabriel", "Alfano, Filippo", 2.375, 1.55)


class DemoSourceB(DemoSource):
    _log_service = "Demo B"

    def __init__(self):
        super().__init__("Tipsport", "Alfano, Filippo", "Sardo, Gabriel", 1.86, 2.10)
