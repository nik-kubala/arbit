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

from .contract import DELTA, OPEN, SNAPSHOT, Batch, Coverage, Fixture, Health, Selection, _Stamp, selection_stamp
from .registry import BookmakerInfo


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


class BaseHttpAdapter(Adapter):
    """Native collector with independent PREMATCH and optional in-play continuity.

    Pass effective INFO (only modes actually produced). The source owns its HTTP
    client, pacing, lifecycle and mapping; the builders never perform I/O.
    """

    def __init__(self, info: BookmakerInfo, *, clock: Callable[[], float] = time.time):
        self.info = info
        self.clock = clock
        self._prematch = BatchBuilder(info.bookmaker, "prematch", clock)
        self._live_batches = BatchBuilder(info.bookmaker, "live", clock) if info.live else None

    def resync(self, source: str) -> None:
        if source == "prematch":
            self._prematch.reset()
        elif source == "live" and self._live_batches is not None:
            self._live_batches.reset()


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
    `confirmed_at`; `make` postaví Fixture až keď ho treba poslať.
    `markets` (voliteľné) = (ID trhu, confirmed_at) trhov s vlastným časom potvrdenia: adaptér, ktorého
    token tieto časy nezahŕňa, tak posiela posun potvrdenia trhu bez celého zápasu (`market_confirmed`)."""
    id: str
    token: Any
    confirmed_at: float
    make: Callable[[], Fixture]
    markets: tuple[tuple[str, float], ...] | None = None
    evidence: Fixture | None = None  # pre-mapped immutable fixture, never invoke lazy make on heartbeats

    @classmethod
    def of(cls, fx: Fixture) -> "Item":
        return cls(fx.id, replace(fx, confirmed_at=0.0), fx.confirmed_at, lambda: fx)


def market_times(fx: Fixture) -> tuple[tuple[str, float], ...]:
    """Vlastné časy potvrdenia trhov zápasu (trh bez vlastného času dedí čas zápasu a nemá tu riadok)."""
    return tuple((str(m.id), m.confirmed_at) for m in fx.markets if m.confirmed_at is not None)


def same_selection_metadata(a, b):
    if a.extra == b.extra:
        return True
    return ({k: v for k, v in a.extra.items() if k != "confirmed_at"}
            == {k: v for k, v in b.extra.items() if k != "confirmed_at"})


def restamp_identical(market, at, *, share=False, stamp=None):
    """Only for a byte-identical native response, never a partial merge or heartbeat."""
    if share and (type(stamp) is not _Stamp or stamp.confirmed_at is not at):
        stamp = _Stamp(at)
    out = None
    for i, s in enumerate(market.selections):
        if not s.offered or "confirmed_at" not in s.extra:
            continue
        if out is None:
            out = list(market.selections)
        if share and len(s.extra) == 1 and type(s) is Selection:
            out[i] = Selection(s.id, s.name, s.price, s.status, s.role, stamp)
        else:
            out[i] = replace(s, extra={**s.extra, "confirmed_at": at})
    return tuple(out) if out is not None else market.selections


def _receipt_changes(old, fx, rows, hints):
    if old is fx or old is None or fx is None or fx.status != OPEN or fx.live:
        return
    # Stable content token guarantees the same ordered prices and roles.
    for before, m in zip(old.markets, fx.markets):
        if before is m or m.status != OPEN or before.id != m.id:
            continue
        hinted = False
        for prev, s in zip(before.selections, m.selections):
            if prev is s or not s.offered or prev != s:
                continue
            at = selection_stamp(s)
            if at is not None and at > (selection_stamp(prev) or 0):
                rows.append((fx.id, m.id, s.id, s.price, s.role, at))
                if not hinted and type(s.extra) is _Stamp:
                    hints[fx.id, m.id] = m.selections
                    hinted = True


class BatchBuilder:
    def __init__(self, bookmaker: str, source: str, clock=time.time):
        self.bookmaker, self.source, self._clock = bookmaker, source, clock
        self.epoch = uuid.uuid4().hex[:12]
        self.seq = 0
        # id -> (token, confirmed_at, časy trhov naposledy odoslané; None = adaptér ich nesleduje)
        self._sent: dict[str, tuple[Any, float, Any, Fixture | None]] | None = None

    def reset(self) -> None:
        """Ďalšia dávka bude snapshot."""
        self._sent = None

    def build(self, items: Iterable[Item], health: Health, coverage: Coverage | None = None) -> Batch:
        snapshot, prev = self._sent is None, self._sent or {}
        cur: dict[str, tuple[Any, float, Any, Fixture | None]] = {}
        receipts, hints = [], {}
        fixtures: list[Fixture] = []
        confirmed: list[tuple[str, float]] = []
        market_confirmed: list[tuple[str, str, float]] = []
        for it in items:
            old = prev.get(it.id)
            moved: list[tuple[str, str, float]] | None = []
            sent: dict[str, float] | None = None
            regressed = False
            if not (snapshot or old is None or old[0] != it.token) and it.markets is not None \
                    and it.markets is not old[2] and it.markets != old[2]:
                sent = dict(old[2] or ())
                for mid, t in it.markets:
                    prev_t = sent.get(mid)
                    if prev_t is None:          # trh, ktorý čitateľ nepozná: pošle sa celý zápas
                        moved = None
                        break
                    if t > prev_t:              # len posun dopredu; oneskorený starší čas nič nevracia
                        moved.append((it.id, mid, t))
                        sent[mid] = t
                    elif t != prev_t:
                        regressed = True
            if snapshot or old is None or old[0] != it.token or moved is None:
                fx = it.make()
                fixtures.append(fx)
                cur[it.id] = (it.token, fx.confirmed_at, it.markets, it.evidence)
                continue
            if it.evidence is not old[3]:
                _receipt_changes(old[3], it.evidence, receipts, hints)
            at = old[1]
            if it.confirmed_at > at:
                confirmed.append((it.id, it.confirmed_at))
                at = it.confirmed_at
            if moved:
                market_confirmed.extend(moved)
                if (not regressed and type(it.markets) is tuple and len(it.markets) == len(sent)
                        and len({mid for mid, _ in it.markets}) == len(sent)):
                    tracked_markets = it.markets
                else:
                    tracked_markets = tuple(sent.items())
            else:
                tracked_markets = old[2]
            cur[it.id] = (it.token, at, tracked_markets, it.evidence)
        removed = () if snapshot else tuple(i for i in prev if i not in cur)
        self._sent = cur
        base = dict(bookmaker=self.bookmaker, source=self.source, epoch=self.epoch, at=self._clock(),
                    health=health, coverage=coverage)
        if snapshot:
            self.seq += 1
            return Batch(seq=self.seq, kind=SNAPSHOT, fixtures=tuple(fixtures), **base)
        after = self.seq
        if fixtures or confirmed or removed or market_confirmed or receipts:
            self.seq += 1
        batch = Batch(seq=self.seq, kind=DELTA, after=after, fixtures=tuple(fixtures), removed=removed,
                      confirmed=tuple(confirmed), market_confirmed=tuple(market_confirmed),
                      selection_confirmed=tuple(receipts), **base)
        if hints:
            object.__setattr__(batch, "_local_selections", hints)
        return batch
