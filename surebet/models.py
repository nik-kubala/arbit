"""Dátové modely: zápas, trh, kurz."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class Quote:
    """Jeden kurz od jednej stávkovky."""
    bookmaker: str
    price: float
    link: str | None = None
    updated: float | None = None   # kedy zdroj kurz naposledy obnovil (unix čas), ak to vie
    slip: str | None = None        # odkaz, ktorý otvorí tiket s týmto tipom (ak ho stávkovka podporuje)
    ref: str | None = None         # ID zápasu u zdroja (Bet365 FI) – na dodatočné overenie kurzu
    where: str | None = None       # kde na stránke stávkovky tip nájsť (napr. Alternatívne – Ázijský hendikep)
    origin: str | None = None      # prenos dát (pulsescore/chrome), identita stávkovky ostáva rovnaká
    expires: float | None = None   # po tomto čase kurz neplatí (ingestion: potvrdenie + max. vek zdroja); None = bez limitu
    trace: str | None = None       # pôvod kurzu: zdroj|ID trhu|ID výsledku u stávkovky (ladenie nesprávnych párov)


@dataclass
class Event:
    """Zápas so všetkými kurzami zo všetkých stávkoviek.

    markets = {
        "h2h":        {"home": [Quote...], "away": [...], "draw": [...]},
        "totals_2.5": {"over": [...], "under": [...]},
    }
    """
    id: str
    sport: str
    league: str
    home: str
    away: str
    start: datetime
    markets: dict[str, dict[str, list[Quote]]] = field(default_factory=dict)
    live: bool = False
    score: str | None = None      # "1-0" (futbal, esporty) – kontrola, že obe stávkovky majú rovnaký stav
    clock: str | None = None      # napr. "67'" alebo "3. mapa"

    def add_quote(self, market: str, outcome: str, quote: Quote) -> None:
        self.markets.setdefault(market, {}).setdefault(outcome, []).append(quote)


@dataclass
class Leg:
    outcome: str
    bookmaker: str
    price: float
    stake: float
    link: str | None = None
    updated: float | None = None
    slip: str | None = None
    where: str | None = None


@dataclass
class Surebet:
    event: Event
    market: str
    profit_pct: float          # napr. 4.31
    total_stake: float
    legs: list[Leg]

    @property
    def key(self) -> str:
        """Identifikátor na deduplikáciu (aby bot neposielal to isté stále dookola)."""
        parts = "|".join(f"{l.outcome}@{l.bookmaker}" for l in self.legs)
        return f"{self.event.id}|{self.market}|{parts}"

