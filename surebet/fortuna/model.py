"""Surové, ale štruktúrované dáta Fortuny. Nezahadzuje sa nič: neznáme polia idú do `extra`.

Objekty sú nemenné (frozen) – aktualizácia = nový objekt. Čitateľ tak nikdy neuvidí
polovičnú zmenu trhu (mix starých a nových kurzov).
"""
from __future__ import annotations

import re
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

# Skutočné e-športy Fortuny (CS2, LoL, Dota 2, Overwatch, Valorant) – pri nich sa token „SRL“ v názve
# tímu/turnaja nesmie zameniť za Simulated Reality League.
ESPORT_SPORT_IDS = frozenset(("ufo:sprt:02", "ufo:sprt:03", "ufo:sprt:04", "ufo:sprt:08", "ufo:sprt:23"))
_SRL_PHRASE = re.compile(r"\bsimulated[\s_-]+reality\b", re.I)
_SRL_TOKEN = re.compile(r"(?<![A-Za-z0-9])srl(?![A-Za-z0-9])", re.I)
_SRL_LEGAL = re.compile(r"\bs\.r\.l\.?\b", re.I)


def _has_srl_marker(text: str | None, *, allow_token: bool) -> bool:
    if not text:
        return False
    if _SRL_PHRASE.search(text):
        return True
    if not allow_token:
        return False
    cleaned = _SRL_LEGAL.sub("", text)
    return _SRL_TOKEN.search(cleaned) is not None


def _extra_srl_flag(extra: dict | None) -> bool:
    if not isinstance(extra, dict):
        return False
    return bool(extra.get("srl") is True or extra.get("isSrl") is True
                or extra.get("isSimulatedReality") is True)


def is_srl_tournament(tournament: Tournament, *, sport_id: str | None = None,
                      category_name: str | None = None, category_seo: str | None = None) -> bool:
    """Spoľahlivá detekcia Simulated Reality League turnaja bez falošných pozitív na e-športoch/S.r.l."""
    if _extra_srl_flag(tournament.extra):
        return True
    sid = sport_id or tournament.sport_id or ""
    allow_token = sid not in ESPORT_SPORT_IDS
    extra_cat = tournament.extra.get("categoryName") if isinstance(tournament.extra, dict) else None
    extra_cat_seo = tournament.extra.get("categorySeoName") if isinstance(tournament.extra, dict) else None
    for field_val in (tournament.name, tournament.seo, category_name, category_seo, extra_cat, extra_cat_seo):
        if isinstance(field_val, str) and _has_srl_marker(field_val, allow_token=allow_token):
            return True
    return False


def is_srl_fixture(fixture: Fixture, *, league: str | None = None) -> bool:
    """Spoľahlivá detekcia SRL udalosti z metadát turnaja, kategórie, SEO a účastníkov.

    Chráni skutočné e-športy (ESPORT_SPORT_IDS), právne formy „S.r.l.“ a náhodné podreťazce („Isrl“).
    """
    if _extra_srl_flag(fixture.extra):
        return True
    allow_token = (fixture.sport_id or "") not in ESPORT_SPORT_IDS
    for field_val in (league, fixture.tournament_seo, fixture.category_seo, fixture.seo, fixture.name):
        if _has_srl_marker(field_val, allow_token=allow_token):
            return True
    for p in fixture.participants:
        if _has_srl_marker(p.name, allow_token=allow_token):
            return True
    return False
