"""Normalizovaný model Tipsport LIVE dát a správy prúdiace do parsera.

Identita je vždy zo stabilných ID v hodnotách (matchId, eventId, oppId), nikdy z pozície v poli.
Časy sú unix sekundy podľa hodín prijímajúceho klienta (server čas zmeny neposiela).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterator


@dataclass(frozen=True)
class FeedMessage:
    """Jedna Socket.IO udalosť, napr. LE alebo LMEG s payloadom {"version", "patch"}."""
    event: str
    payload: Any
    received_at: float | None = None
    namespace: str | None = None      # v zázname "LEIsk"/"LMEGIsk"; parser podľa neho nesmeruje
    socket_id: str | None = None      # transportná identita; parser ju nemení ani nevyhodnocuje


@dataclass(frozen=True)
class SnapshotBundle:
    """Počiatočné REST odpovede (telá JSON) a čas ich prijatia."""
    entities: dict                    # GET /rest/offer/v1/live/in-play/entities
    odds: dict                        # GET /rest/offer/v1/live/in-play/event-groups/odds
    catalog: dict | None = None       # POST /rest/offer/v1/live/event-groups/matches (názvy trhov)
    entities_received_at: float | None = None
    odds_received_at: float | None = None


@dataclass(frozen=True)
class SnapshotMessage:
    """REST snapshot zachytený uprostred prúdu udalostí (napr. po obnovení stránky v prehliadači)."""
    kind: str                         # "entities" | "odds" | "catalog"
    body: Any
    received_at: float | None = None


@dataclass(frozen=True)
class TransportEvent:
    """Stav transportu živého zdroja (spojenie, ping, karta…); parser ho nespracúva, len receiver."""
    kind: str
    received_at: float | None = None
    detail: dict = field(default_factory=dict)


@dataclass(frozen=True)
class TipsportSelection:
    """Jedna stávková príležitosť (bunka kurzu)."""
    opp_id: int
    event_id: int
    match_id: int
    event_group_id: str
    label: str                        # "1", "0", "2", "- 2.5", "+ 2.5", "Nikto"…
    name: str                         # oppName, napr. "Sydney Olympic FC", "Menej ako 2.5"
    odd: float
    betting_enabled: bool             # príznak servera
    available: bool                   # betting_enabled a kurzy nie sú stale
    date_closed: str | None           # surové; pri live je to začiatok zápasu, nie uzávierka (neisté)
    odd_change: str | None            # posledný smer zmeny podľa servera: "UP"/"DOWN"
    updated_at: float | None          # kedy prišla posledná zmena odd/betting_enabled
    version: int                      # verzia LMEG s poslednou zmenou odd/betting_enabled


@dataclass(frozen=True)
class TipsportMarket:
    """Stávková udalosť (eventId) jedného typu trhu (eventGroupId) v zápase."""
    event_id: int
    match_id: int
    event_group_id: str               # typ trhu, napr. WINNER_3W_2W_2W_3U, ASIAN_TOTAL_SET_GAMS
    name: str | None                  # z katalógu event-groups/matches, napr. "Víťaz setu"
    label: str | None                 # skupina v kurzoch, napr. "1.s"
    long_label: str | None            # napr. "Víťaz 1. setu"
    selections: tuple[TipsportSelection, ...]


@dataclass(frozen=True)
class TipsportMatch:
    match_id: int
    name: str                         # nameFull, napr. "Sydney Olympic FC - Oakleigh Cannons"
    short_name: str | None
    competition_id: int | None
    competition: str | None
    sport_id: int | None
    sport: str | None
    super_sport_id: int | None
    super_sport: str | None
    start: datetime | None
    score: str | None                 # score.scoreOffer, napr. "1:0"
    status: str | None                # score.statusOffer, napr. "2.pol. - 63.min (1:2, 0:0)"
    not_started: bool | None
    ended: bool | None
    url: str | None                   # relatívna cesta na tipsport.sk
    declared_markets: int | None = None   # countEventTables: koľko trhov (event tables) stávkovka uvádza
    markets: tuple[TipsportMarket, ...] = ()


@dataclass(frozen=True)
class OddsChange:
    """Zmena príležitosti medzi dvoma stavmi LMEG: added / changed / removed."""
    kind: str
    opp_id: int
    match_id: int
    event_id: int
    event_group_id: str
    label: str
    name: str
    old_odd: float | None
    new_odd: float | None
    old_enabled: bool | None
    new_enabled: bool | None
    version: int
    received_at: float | None


@dataclass(frozen=True)
class UpdateResult:
    """Výsledok spracovania snapshotu alebo udalosti.

    status: snapshot | applied | outdated | buffered | gap | invalid | ignored
    """
    stream: str | None
    version: int | None
    status: str
    detail: str = ""
    changes: tuple[OddsChange, ...] = ()


@dataclass(frozen=True)
class StreamStatus:
    name: str
    version: int | None               # verzia posledného aplikovaného snapshotu/patchu
    stale: bool                       # stav sa nedá považovať za aktuálny (čaká na snapshot)
    stale_reason: str | None
    updated_at: float | None          # čas prijatia poslednej aplikovanej správy
    gaps: tuple[tuple[int, int], ...]  # (očakávaná, prijatá) verzia pri každej zistenej medzere


@dataclass(frozen=True)
class FeedSnapshot:
    matches: dict[int, TipsportMatch]
    orphan_markets: tuple[TipsportMarket, ...]   # kurzy k zápasu, ktorý LE (zatiaľ) nemá
    entities: StreamStatus
    odds: StreamStatus

    def selections(self) -> Iterator[TipsportSelection]:
        for match in self.matches.values():
            for market in match.markets:
                yield from market.selections
        for market in self.orphan_markets:
            yield from market.selections
