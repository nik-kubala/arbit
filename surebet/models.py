"""Dátové modely: zápas, trh, kurz."""
from __future__ import annotations

import hashlib
import json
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
    continuity: tuple[str, int, int] | None = None   # token spojitosti: (store, prúd, zápas) – removal/re-add, medzera, epócha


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
    identity_source: tuple[str, str] | None = None   # (stávkovka, zdrojový prúd) – presná natívna identita mosta
    identity_proof: object | None = None             # dôkaz overenej skupiny (matcher.EventIdentityProof)
    identity_conflict: bool = False   # stávkovka uvádza viac rôznych externých ID – natívna identita je nejednoznačná
    participant_ids: tuple[str | None, str | None] | None = None  # v poradí tohto natívneho prúdu
    identity_extra_refs: tuple[tuple[str, str, str], ...] = ()  # šport, namespace, ID; iba veto
    identity_extra_headers: tuple[tuple[str, float, str, str, str], ...] = ()
    native_start: float | None = None  # presný Unix čas zo zdroja, datetime má iba mikrosekundy
    esport_game: str | None = None     # kanonický herný titul pre sport=="esports" (napr. "cs", "lol", "dota")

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
    quote: Quote | None = None     # presný kurz, z ktorého noha vznikla (publikačná brána ho overuje)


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
    identity_verified: bool = False   # publication.validate overil celú skupinu aj natívne kurzy nôh
    identity_valid_until: float | None = None   # dokedy overenie platí (najbližší zdroj/register/začiatok)

    @property
    def key(self) -> str:
        """Identifikátor na deduplikáciu (aby bot neposielal to isté stále dookola).
        Triedy majú oddelený menný priestor: prov kľúč nikdy nie je potvrdený kľúč (plán 8.6);
        overený tip má vlastný priestor `ver:` postavený na presných natívnych ID nôh, takže nezávisí
        od toho, ktorý člen skupiny je zakladateľ (poradie strán sa môže prehodiť)."""
        parts = "|".join(f"{l.outcome}@{l.bookmaker}" for l in self.legs)
        if self.identity_verified:
            verified = _verified_key(self)
            if verified is not None:
                return verified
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


def _strategy(market: str) -> str:
    """Druh hľadania nezávislý od poradia strán: jeden trh, dve čiary, reťaz osi alebo kríženie."""
    if "~" in market:
        return "axis" if "=" in market else "lines"
    if market.startswith(("crossot_", "cross_", "dnb_")):
        return "cross"
    return "market"


def _verified_key(sb: Surebet) -> str | None:
    """Kľúč overeného tipu: stabilná inštancia + druh hľadania + presné natívne ID zvolených kurzov.
    ID trhu a výberu u stávkovky sú nezávislé od poradia strán, takže kľúč prežije zmenu zakladateľa
    skupiny (a nezmieša sa s historickými ani provizórnymi kľúčmi – prefix `ver:`)."""
    from .arbitrage import book_family
    instance = getattr(sb.event.identity_proof, "instance", None)
    if not isinstance(instance, str) or not instance:
        return None
    prefix = "verp:" if sb.klass == PROVISIONAL else "ver:"     # provizórna trieda má vlastný priestor
    legs = []
    for leg in sb.legs:
        q = leg.quote
        raw = (q.trace or "").split("|") if q is not None else ()
        if q is None or not q.ref or len(raw) != 3 or not all(raw):
            return None
        legs.append((book_family(leg.bookmaker), leg.bookmaker, raw[0], q.ref, raw[1], raw[2]))
    return prefix + json.dumps((instance, _strategy(sb.market), sorted(legs)), separators=(",", ":"))
