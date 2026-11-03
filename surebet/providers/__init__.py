"""Zdroje kurzov. Každý provider má metódu fetch() -> list[Event].

Nový zdroj pridáš tak, že napíšeš triedu s rovnakou metódou fetch()
a zaregistruješ ju v build_providers() v main.py.
"""
from __future__ import annotations

import logging
import time

log = logging.getLogger(__name__)


class Throttled:
    """Obal pre platené/free API s limitom: reálne sa pýta najviac raz za `interval` sekúnd,
    medzitým vracia posledné stiahnuté dáta. Šetrí mesačné requesty."""

    def __init__(self, provider, interval: int, name: str, group: str | None = None):
        self.provider, self.interval, self.name = provider, interval, name
        # Zdroje s rovnakou skupinou zdieľajú limit (napr. 1 req/s na Bet365) -> idú za sebou
        self.group = group or name
        self._last = 0.0
        self._cache: list = []

    def fetch(self):
        if time.time() - self._last >= self.interval:
            self._cache = self.provider.fetch()
            # Keď nič neprišlo (chyba), skús znova o 5 min namiesto čakania na celý interval
            wait = self.interval if self._cache else min(self.interval, 300)
            self._last = time.time() - (self.interval - wait)
            log.info("%s: stiahnuté %d zápasov (ďalšie o %d s)", self.name, len(self._cache), wait)
        return self._cache
