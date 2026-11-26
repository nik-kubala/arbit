"""Dátové modely: zápas, trh, kurz."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .identity import SquadClass

@dataclass(slots=True)
class Quote:
    """Jeden kurz od jednej stávkovky. `slots`: kurzov sú v pamäti státisíce (bridge ich tvorí pri každom exporte)."""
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
    start_real: bool = False      # začiatok je skutočný čas výkopu, nie odhad ani čas stiahnutia (LIVE okno)
    squad: "SquadClass | None" = None      # trieda účastníka podľa adaptéra (WP2.0); None = adaptér nevie
    refs: dict[str, str] = field(default_factory=dict)  # ID zápasu u tretích strán, menný priestor -> ID (napr. sportradar)
    members: list[str] = field(default_factory=list)   # ID zdrojových zápasov zlúčených do tohto (vypĺňa párovanie)
    canonical_id: str | None = None   # stabilné ID potvrdenej skupiny (nezávisí od poradia zdrojov)
    orient: dict[str, str] = field(default_factory=dict)   # ID člena -> 'same'/'swapped' (párovanie, WP1.1/K8)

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
    basis: str = "unknown"     # strict / conditional / unknown podľa herných plánov (settlement_rules)
    assumptions: list[str] = field(default_factory=list)   # predpoklady, za ktorých zisk platí

    @property
    def key(self) -> str:
        """Identifikátor na deduplikáciu (aby bot neposielal to isté stále dookola).
        Triedy majú oddelený menný priestor: prov kľúč nikdy nie je potvrdený kľúč (plán 8.6)."""
        parts = "|".join(f"{l.outcome}@{l.bookmaker}" for l in self.legs)
        if self.klass == PROVISIONAL:
            members = getattr(self, "prov_members", None) or self.event.members or [self.event.id]
            return f"prov:{'+'.join(sorted(members))}|{self.market}|{parts}"
        return f"{self.event.canonical_id or self.event.id}|{self.market}|{parts}"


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


def canonical_event_id(members: list[str]) -> str:
    """Stabilné ID potvrdenej skupiny: \"ev:\" + 16 znakov sha1 zoradených ID členov (WP1.7).
    Nezávisí od poradia zdrojov ani od toho, ktorá stávkovka skupinu založila."""
    return "ev:" + hashlib.sha1("|".join(sorted(members)).encode()).hexdigest()[:16]
