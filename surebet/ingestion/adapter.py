"""Hranica adaptéra stávkovky.

Adaptér vlastní všetko, čo je špecifické pre jednu stávkovku (objavovanie, protokol, parsovanie, význam
trhov) a von odovzdáva iba dávky kontraktu. Nič iné v scanneri o stávkovke nevie.

Adaptér si riadi vlastné vlákna; `collect()` nikdy neblokuje – vráti dávky pripravené od posledného
volania. Kontinuitu (epoch/seq, snapshot vs. delta, potvrdenia, zrušenia) za adaptér skladá `BatchBuilder`:
adaptér mu pri každom volaní dá celý svoj aktuálny stav ako lacné `Item` a builder z neho odvodí rozdiel.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, replace
from typing import Any, Callable, Iterable

from .contract import DELTA, SNAPSHOT, Batch, Coverage, Fixture, Health


@dataclass(frozen=True, slots=True)
class BookmakerInfo:
    key: str                        # názov balíka v surebet/bookmakers a hodnota v BOOKMAKERS
    bookmaker: str                  # identita v scanneri (Quote.bookmaker), napr. FortunaSK
    family: str                     # rovnaká rodina = tá istá stávkovka, arbitráž ich nikdy nedá proti sebe
    site: str
    prematch: bool = True
    live: bool = True
    replaces: tuple[str, ...] = ()  # staršie zdroje tej istej identity, ktoré adaptér nahrádza
                                    # ("provider:fortuna", "ext:fortuna", "pulsescore:fortuna-sk")


class Adapter:
    """Základ adaptéra. Povinné: `info`, `collect()`, `resync()`."""
    info: BookmakerInfo

    def start(self) -> None:
        """Spustí zber (vlákna, spojenia). Volá sa raz pred prvým collect()."""

    def stop(self) -> None:
        """Zastaví zber a uvoľní spojenia."""

    def collect(self) -> Iterable[Batch]:
        """Dávky pripravené od posledného volania. Nesmie blokovať na sieti."""
        raise NotImplementedError

    def resync(self, source: str) -> None:
        """Store stratil kontinuitu zdroja – ďalšia dávka tohto zdroja musí byť snapshot."""
        raise NotImplementedError

    def ready(self, live: bool) -> bool:
        """Prvý úplný prechod zberu (PREMATCH alebo LIVE) je hotový – jednorazový sken čaká na True."""
        return True

    def refresh(self, fixture_id: str, *, market_ids: Iterable[str] | None = None,
                deadline_ms: int | None = None, force_fresh: bool = False) -> bool:
        """Okamžite znovu overí jeden zápas u stávkovky (pred odoslaním upozornenia).
        True = čerstvý stav bude v ďalšom collect(); False = adaptér to nevie alebo sa nepodarilo."""
        return False

    def boost(self, fixture_ids: Iterable[str]) -> None:
        """Zápasy, o ktoré má scanner práve záujem – adaptér ich môže obnovovať častejšie."""

    def capabilities(self):
        """Voliteľná deklarácia akvizičných schopností (`transport.pool.SourceCapabilities`)."""
        return None

    def deep_link_capabilities(self):
        """Voliteľná deklarácia schopností priamych odkazov (`deeplink.DeepLinkCapabilities`)."""
        return None

    def review_evidence(self, *, limit: int = 200) -> list[dict[str, Any]]:
        """Zoskupené dôkazy neklasifikovaných trhov pre zdieľanú Review Queue (C10)."""
        return []

    def status(self) -> dict:
        """Diagnostika špecifická pre stávkovku (ide do ingest_status.json)."""
        return {}


class Same:
    """Lacný token pre `Item`: rovná sa, keď sú `objects` tie isté objekty (identita, nie obsah) a `values`
    sa rovnajú. Adaptér s nemennými objektmi stavu tak nemusí pri každom collect() porovnávať tisíce trhov."""
    __slots__ = ("objects", "values")
    __hash__ = None

    def __init__(self, objects: Iterable[Any], values: Any = ()):
        self.objects, self.values = tuple(objects), values

    def __eq__(self, other: Any) -> bool:
        return (isinstance(other, Same) and len(self.objects) == len(other.objects)
                and all(a is b for a, b in zip(self.objects, other.objects)) and self.values == other.values)


@dataclass(frozen=True, slots=True)
class Item:
    """Jeden zápas aktuálneho stavu adaptéra. `token` sa zmení práve vtedy, keď sa zmení čokoľvek okrem
    `confirmed_at`; `make` postaví Fixture až keď ho treba poslať."""
    id: str
    token: Any
    confirmed_at: float
    make: Callable[[], Fixture]

    @classmethod
    def of(cls, fx: Fixture) -> "Item":
        return cls(fx.id, replace(fx, confirmed_at=0.0), fx.confirmed_at, lambda: fx)


class BatchBuilder:
    def __init__(self, bookmaker: str, source: str, clock=time.time):
        self.bookmaker, self.source, self._clock = bookmaker, source, clock
        self.epoch = uuid.uuid4().hex[:12]
        self.seq = 0
        self._sent: dict[str, tuple[Any, float]] | None = None

    def reset(self) -> None:
        """Ďalšia dávka bude snapshot."""
        self._sent = None

    def build(self, items: Iterable[Item], health: Health, coverage: Coverage | None = None) -> Batch:
        snapshot, prev = self._sent is None, self._sent or {}
        cur: dict[str, tuple[Any, float]] = {}
        fixtures: list[Fixture] = []
        confirmed: list[tuple[str, float]] = []
        for it in items:
            old = prev.get(it.id)
            if snapshot or old is None or old[0] != it.token:
                fx = it.make()
                fixtures.append(fx)
                cur[it.id] = (it.token, fx.confirmed_at)
            elif it.confirmed_at > old[1]:
                confirmed.append((it.id, it.confirmed_at))
                cur[it.id] = (it.token, it.confirmed_at)
            else:
                cur[it.id] = old
        removed = () if snapshot else tuple(i for i in prev if i not in cur)
        self._sent = cur
        base = dict(bookmaker=self.bookmaker, source=self.source, epoch=self.epoch, at=self._clock(),
                    health=health, coverage=coverage)
        if snapshot:
            self.seq += 1
            return Batch(seq=self.seq, kind=SNAPSHOT, fixtures=tuple(fixtures), **base)
        after = self.seq
        if fixtures or confirmed or removed:
            self.seq += 1
        return Batch(seq=self.seq, kind=DELTA, after=after, fixtures=tuple(fixtures), removed=removed,
                     confirmed=tuple(confirmed), **base)
