"""Dátové modely: zápas, trh, kurz."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from itertools import count
from threading import RLock
from types import MappingProxyType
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


@dataclass(frozen=True, slots=True, repr=False)
class _SnapshotQuote:
    """Nemenný PREMATCH výber. Ostatné polia Quote most nikdy nenapĺňa."""
    bookmaker: str
    price: float
    link: str | None
    updated: float
    ref: str
    expires: float
    trace: str
    continuity: tuple[str, int, int]
    slip = where = origin = None

    def __repr__(self):
        return repr(Quote(self.bookmaker, self.price, self.link, self.updated, ref=self.ref,
                          expires=self.expires, trace=self.trace, continuity=self.continuity))


_projections = count(1)
_materialize = RLock()


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class SnapshotMarkets(Mapping):
    """Ceny a ich pôvod sa nemenia po heartbeate. Deadline patrí konkrétnemu pohľadu.

    Každá nová projekcia (aj po vypršaní časti trhov) má vlastné poradové číslo.
    Skupina odkazuje na natívne pohľady v poradí zlúčenia, nikdy nekopíruje Quote.
    """
    revision: tuple
    deadlines: tuple
    # Pre kľúč skupiny stačia rôzne časové hranice, nie čas každého trhu.
    expiries: tuple
    updates: tuple
    _data: Mapping | None
    _parts: tuple = ()
    _slot_expiries: tuple = ()
    _slot_updates: tuple = ()
    _view: Mapping | None = field(default=None, init=False)

    @classmethod
    def native(cls, data, deadline, revision, expiries, updates):
        rows = MappingProxyType({m: tuple(qs) for m, qs in data.items()})
        return cls._timed(rows, deadline, revision, expiries, updates)

    @classmethod
    def _timed(cls, rows, deadline, revision, expiries, updates):
        ends, times = tuple(expiries), tuple(updates)
        return cls((next(_projections), revision), (deadline,), tuple(sorted(set(ends))),
                   tuple(sorted(set(times))), rows, (), ends, times)

    def reconfirm(self, deadline, revision, expiries, updates):
        assert self.single and len(updates) == len(expiries) == len(self._slot_updates)
        return self._timed(self._data, deadline, revision, expiries, updates)

    @property
    def single(self):
        return self._data is not None

    def retime(self, deadline):
        assert self.single
        return SnapshotMarkets(self.revision, (deadline,), self.expiries, self.updates, self._data,
                               (), self._slot_expiries, self._slot_updates)

    def join(self, member, swapped):
        parts = self._parts or ((self, False),)
        return SnapshotMarkets((self.revision, member.revision, swapped), self.deadlines + member.deadlines,
                               self.expiries + member.expiries, self.updates + member.updates,
                               None, parts + ((member, swapped),))

    def collect_book_ages(self, now, counts, ages) -> bool:
        """Diagnostika bez tvorby Quote. Pri premapovaní alebo novom poradí kníh použi zlúčený pohľad."""
        for src, swapped in self._parts:
            if swapped or not src.single:
                return False
            # Prvý výskyt knihy určuje poradie na paneli podľa trhu, nie podľa zdroja.
            if next((rows[0][1] for rows in src._data.values() if rows), None) not in counts:
                return False
        for src, _ in self._parts or ((self, False),):
            for rows in src._data.values():
                if not rows:
                    continue
                book = rows[0][1]  # natívna projekcia patrí jednej stávkovke
                counts[book] = counts.get(book, 0) + len(rows)
                values = ages.get(book)
                if values is None:
                    values = ages[book] = []
                for row in rows:
                    if at := src._slot_updates[row[4]]:
                        values.append(now - at)
        return True

    def _build(self):
        markets = {}
        if self.single:
            dl = self.deadlines[0]
            for key, rows in self._data.items():
                outs = {}
                for role, book, price, link, slot, fid, trace, token in rows:
                    at, end = self._slot_updates[slot], self._slot_expiries[slot]
                    q = _SnapshotQuote(book, price, link, at, fid, end if dl is None or end <= dl else dl,
                                       trace, token)
                    outs.setdefault(role, []).append(q)
                markets[key] = MappingProxyType({o: tuple(qs) for o, qs in outs.items()})
        else:
            from .markets import swapped_key, swapped_outcome
            for i, (src, swapped) in enumerate(self._parts):
                part = src._read()
                if swapped:
                    part = {swapped_key(m): {swapped_outcome(m, o): qs for o, qs in outs.items()}
                            for m, outs in part.items()}
                for m, outs in part.items():
                    if not i or (m not in markets and outs):
                        markets[m] = outs if not swapped else MappingProxyType(outs)
                    elif outs:
                        joined = dict(markets[m])
                        for o, qs in outs.items():
                            joined[o] = joined.get(o, ()) + qs
                        markets[m] = MappingProxyType(joined)
        return MappingProxyType(markets)

    def _read(self):
        # Publikácia vyžaduje `leg.quote is native_quote`, aj pri súbežnom prvom čítaní.
        if self._view is None:
            with _materialize:
                if self._view is None:
                    object.__setattr__(self, '_view', self._build())
        return self._view

    def __getitem__(self, key):
        return self._read()[key]

    def __iter__(self):
        return iter(self._data if self.single else self._read())

    def __len__(self):
        return len(self._data if self.single else self._read())

    def values(self):
        return self._read().values()

    def items(self):
        return self._read().items()

    def mutable(self):
        return {m: {o: list(qs) for o, qs in outs.items()} for m, outs in self.items()}

    def __repr__(self):
        return repr(self.mutable())

    def __deepcopy__(self, memo):
        return self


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
    markets: dict[str, dict[str, list[Quote]]] | SnapshotMarkets = field(default_factory=dict)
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
    registry_revision: str | None = field(default=None, repr=False, compare=False)

    def detach_markets(self) -> None:
        if isinstance(self.markets, SnapshotMarkets):
            self.markets = self.markets.mutable()

    def add_quote(self, market: str, outcome: str, quote: Quote) -> None:
        self.detach_markets()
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
