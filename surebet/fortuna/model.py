"""Surové, ale štruktúrované dáta Fortuny. Nezahadzuje sa nič: neznáme polia idú do `extra`.

Objekty sú nemenné (frozen) – aktualizácia = nový objekt. Čitateľ tak nikdy neuvidí
polovičnú zmenu trhu (mix starých a nových kurzov).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

BOOKMAKER = "FortunaSK"
REST, WS = "REST", "WS"
OPEN = "OPEN"


@dataclass(frozen=True, slots=True)
class Outcome:
    id: str
    market_id: str
    name: str                      # normalizované medzery (NBSP -> medzera, strip)
    raw_name: str
    long_name: str | None
    odds: float | None             # None = chýba alebo neplatný kurz (<= 1.0, nie číslo)
    raw_odds: Any
    previous_odds: float | None
    display_type: str | None       # OPEN / SUSPENDED / … (neznáme hodnoty sa zachovajú)
    option_type_id: str | None     # REST áno, WebSocket nie
    specifiers: Any
    row_order: int | None
    column_order: int | None
    badges: tuple = ()
    params: dict = field(default_factory=dict, hash=False, compare=False)   # heuristika z názvu
    extra: dict = field(default_factory=dict, hash=False, compare=False)

    @property
    def available(self) -> bool:
        """Dá sa naň staviť: OPEN a platný kurz > 1.0. SUSPENDED (kurz 1.0) nie."""
        return self.display_type == OPEN and self.odds is not None and self.odds > 1.0


@dataclass(frozen=True, slots=True)
class Market:
    id: str
    fixture_id: str
    market_type_id: str | None
    market_type_name: str | None
    name: str
    raw_name: str
    kind: str | None               # PREMATCH / LIVE
    variant: str | None
    specifiers: Any
    synthetic_group_key: str | None
    outcomes: tuple[Outcome, ...]
    source: str                    # REST / WS
    endpoint: str                  # detail / overview / ws-market / ws-overview
    received_at: float             # kedy tento obsah prišiel (čas odpovede/správy)
    order: int | None = None
    overview: bool | None = None
    params: dict = field(default_factory=dict, hash=False, compare=False)
    extra: dict = field(default_factory=dict, hash=False, compare=False)
    overview_request: tuple[float, bool] | None = None  # začiatok požiadavky a bočný kanál; len PREMATCH prehľad

    def content_key(self) -> tuple:
        """Porovnanie obsahu bez času a zdroja (REST vs. WS toho istého stavu = rovnaké)."""
        return (self.market_type_id, self.name, self.variant, repr(self.specifiers),
                tuple((o.id, o.name, o.odds, o.display_type) for o in self.outcomes))


@dataclass(frozen=True)
class Participant:
    id: str | None
    name: str
    type: str | None               # HOME / AWAY / …


@dataclass(frozen=True)
class Fixture:
    id: str
    sport_id: str | None           # šport ZÁPASU (eHokej má iný ako turnaj, v ktorom je zaradený)
    category_id: str | None
    tournament_id: str | None
    kind: str | None               # PREMATCH / LIVE
    name: str
    participants: tuple[Participant, ...]
    start_ms: int | None
    status: str | None
    has_markets: bool | None
    total_market_count: int | None
    sport_seo: str | None
    category_seo: str | None
    tournament_seo: str | None
    seo: str | None
    features: tuple = ()
    market_type_ids: tuple = ()
    sportradar_ids: tuple = ()
    received_at: float = 0.0
    source: str = REST
    extra: dict = field(default_factory=dict, hash=False, compare=False)

    def side(self, kind: str) -> str | None:
        return next((p.name for p in self.participants if p.type == kind), None)

    @property
    def home(self) -> str | None:
        return self.side("HOME")

    @property
    def away(self) -> str | None:
        return self.side("AWAY")

    @property
    def link(self) -> str:
        parts = (self.sport_seo, self.category_seo, self.tournament_seo, self.seo)
        if all(parts):
            return "https://www.ifortuna.sk/stavkovanie/" + "/".join(parts)
        return f"https://www.ifortuna.sk/stavkovanie/{self.sport_seo}" if self.sport_seo else "https://www.ifortuna.sk"


@dataclass(frozen=True)
class Sport:
    id: str
    name: str
    type: str | None               # pozor: Kriket má "baseball", eHokej "unknown" – nepoužívať na mapovanie
    seo: str | None
    fixtures_count: int | None
    features: tuple = ()
    extra: dict = field(default_factory=dict, hash=False, compare=False)


@dataclass(frozen=True)
class Tournament:
    id: str
    sport_id: str | None           # šport, pod ktorým je turnaj zaradený (nie nutne šport zápasov)
    category_id: str | None
    name: str
    fixtures_count: int | None     # vrátane outright položiek (hypotéza z HAR: rozdiel = OUTRIGHTS)
    features: tuple = ()
    seo: str | None = None
    extra: dict = field(default_factory=dict, hash=False, compare=False)
