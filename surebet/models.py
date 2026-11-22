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
    competition_id: str | None = None   # ID súťaže u stávkovky (ak ho zdroj dáva)
    refs: dict[str, str] = field(default_factory=dict)  # ID zápasu u tretích strán, menný priestor -> ID (napr. sportradar)
    start_real: bool = False      # začiatok je skutočný čas výkopu, nie odhad ani čas stiahnutia (LIVE okno)
    members: list[str] = field(default_factory=list)   # ID zdrojových zápasov zlúčených do tohto (vypĺňa párovanie)
    canonical_id: str | None = None   # stabilné ID potvrdenej skupiny (nezávisí od poradia zdrojov)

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
    klass: str = "confirmed"   # CONFIRMED / PROVISIONAL / INVALID (plán, sekcia 8.3)
    reasons: list[str] = field(default_factory=list)   # dôvody neistoty alebo neplatnosti
    settlement: str = "unverified"   # verified / unverified / incompatible (D5)
    risks: list[str] = field(default_factory=list)     # otvorené riziká vyhodnotenia stávky

    @property
    def key(self) -> str:
        """Identifikátor na deduplikáciu (aby bot neposielal to isté stále dookola)."""
        parts = "|".join(f"{l.outcome}@{l.bookmaker}" for l in self.legs)
        return f"{self.event.id}|{self.market}|{parts}"


CONFIRMED, PROVISIONAL, INVALID = "confirmed", "provisional", "invalid"


@dataclass
class ProvisionalGroup:
    """Hypotetické zlúčenie, ktoré párovanie nevie potvrdiť (D2). Kópia – vstupné zápasy sa nemenia."""
    event: Event                 # zlúčená kópia (potvrdená skupina alebo jeden zápas + neistý zápas)
    reasons: list[str]           # ambiguous_event / ambiguous_orientation / override_conflict
    members: list[str]           # ID zdrojových zápasov v hypotéze
    evidence: dict = field(default_factory=dict)   # prečo neisté: skóre mien, čas, súťaž, triedy
    orientation_free: bool = False   # len trhy bez strán (totals, btts) – poradie strán nie je isté


@dataclass
class Resolution:
    """Výsledok párovania: potvrdené zápasy, neisté hypotézy, rozhodnutia o pároch."""
    confirmed: list[Event]
    provisional: list[ProvisionalGroup] = field(default_factory=list)
    decisions: list[dict] = field(default_factory=list)
