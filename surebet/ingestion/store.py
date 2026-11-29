"""Stav kurzov všetkých zdrojov v pamäti + stráženie kontinuity dávok.

Pravidlá (jediné miesto, kde sa rozhoduje, či sa zdroju dá veriť):
  snapshot  nahradí stav zdroja; zápas, ktorý v ňom chýba, zanikne
  delta     platí len ak `epoch` sedí a `after` == seq poslednej prijatej dávky; staršia = duplicita
            (ignoruje sa), iná = MEDZERA -> zdroj je nepoužiteľný, kým nepríde nový snapshot
  zdroj je použiteľný, ak nemá medzeru, adaptér hlási `health.usable` a posledná dávka nie je staršia
  než `health.ttl` (mlčiaci adaptér = stale, nie „bez zmien“)
Chybný zápas sa odmietne celý, chybný trh sa vyradí zo zápasu; oboje sa počíta a posledné prípady sú
v `rejects` – nič nezmizne potichu.

Každá zmena dostane číslo revízie; `changes()` z nich skladá snapshot/deltu pre ďalší proces alebo stroj
(`wire.py`), takže čitateľ za sieťou má rovnaké záruky ako čitateľ v procese.
"""
from __future__ import annotations

import threading
import time
import uuid
from collections import Counter, deque
from dataclasses import dataclass, replace

from .contract import (DELTA, SNAPSHOT, Batch, Coverage, Fixture, Health, bad_markets, batch_problems,
                       fixture_problems)

APPLIED, DUPLICATE, GAP, REJECTED = "applied", "duplicate", "gap", "rejected"
NO_SNAPSHOT = "no_snapshot"


@dataclass(frozen=True, slots=True)
class Applied:
    status: str
    detail: str = ""

    @property
    def resync(self) -> bool:
        """Zdroj musí poslať nový snapshot (stratená alebo odmietnutá dávka)."""
        return self.status in (GAP, REJECTED)


@dataclass(slots=True)
class _Entry:
    fixture: Fixture
    rev: int        # revízia poslednej zmeny obsahu
    crev: int       # revízia posledného potvrdenia (>= rev)


class _Source:
    __slots__ = ("bookmaker", "source", "epoch", "seq", "health", "at", "received", "gap", "ahead", "entries",
                 "tombs", "tomb_floor", "coverage", "counters", "rejects", "base_rev")

    def __init__(self, bookmaker: str, source: str):
        self.bookmaker, self.source = bookmaker, source
        self.base_rev = 0       # revízia pri vzniku: kurzor starší = iná inkarnácia zdroja (drop + recreate)
        self.epoch: str | None = None
        self.seq = -1
        self.health = Health(False, "no_data")
        self.at = self.received = 0.0
        self.gap: str | None = NO_SNAPSHOT
        self.entries: dict[str, _Entry] = {}
        self.tombs: dict[str, int] = {}         # zrušený zápas -> revízia zrušenia (pre delty čitateľom)
        self.ahead: tuple[str, int] | None = None   # (epocha, seq) najnovšej dávky videnej počas medzery
        self.tomb_floor = 0                     # najvyššia revízia, ktorú sme z tombs už zahodili
        self.coverage: Coverage | None = None
        self.counters: Counter = Counter()
        self.rejects: deque = deque(maxlen=50)  # (čas, čo, dôvod)


@dataclass(frozen=True, slots=True)
class SourceView:
    bookmaker: str
    source: str
    usable: bool
    state: str
    reasons: tuple[str, ...]
    age: float | None               # sekundy od poslednej prijatej dávky
    fixtures: tuple[Fixture, ...]
    coverage: Coverage | None
    counters: dict
    rejects: tuple
    epoch: str | None
    seq: int
    deadline: float | None = None   # dokedy je zdroj použiteľný bez ďalšej dávky (prijatie + health.ttl)


class OddsStore:
    def __init__(self, clock=time.time, tombstones: int = 20000):
        self.id = uuid.uuid4().hex[:12]         # epocha pre čitateľov `changes()`
        self._clock = clock
        self._lock = threading.Lock()
        self._sources: dict[tuple[str, str], _Source] = {}
        self._rev = 0
        self._tombstones = tombstones

    # ------------------------------------------------------------------ zápis

    def apply(self, b: Batch, *, validated: dict[str, Fixture | None] | None = None) -> Applied:
        """Voliteľný výstup pre históriu: posledný výsledok validácie každého zápasu v tejto dávke."""
        bad = batch_problems(b)
        if not b.bookmaker or not b.source:
            return Applied(REJECTED, "; ".join(bad))
        with self._lock:
            now = self._clock()
            src = self._source(b.bookmaker, b.source)
            if bad:
                return self._reject(src, now, "; ".join(bad))
            if b.kind == SNAPSHOT:
                if b.epoch == src.epoch and b.seq < src.seq:      # rovnaké seq = opakovaná snímka po resyncu
                    src.counters["duplicates"] += 1
                    return Applied(DUPLICATE, f"snapshot seq {b.seq} < {src.seq}")
                # Snímka spred známej straty kontinuitu neobnoví: počas medzery sme už videli novšiu dávku
                # (vyššie seq tej istej epochy alebo inú epochu), takže táto snímka opisuje starší stav.
                if src.ahead and b.epoch == src.epoch and (src.ahead[0] != b.epoch or b.seq < src.ahead[1]):
                    src.counters["stale_snapshots"] += 1
                    return Applied(GAP, f"snapshot {b.epoch}/{b.seq} je starší než videná dávka "
                                        f"{src.ahead[0]}/{src.ahead[1]}")
                keep = {f.id for f in b.fixtures}
                for fid in [i for i in src.entries if i not in keep]:
                    self._drop(src, fid)
                src.gap = src.ahead = None
                src.counters["snapshots"] += 1
            else:
                if b.epoch == src.epoch and (b.seq < src.seq or (b.seq == src.seq and b.after != b.seq)):
                    src.counters["duplicates"] += 1
                    return Applied(DUPLICATE, f"delta seq {b.seq} <= {src.seq}")
                if src.gap:
                    self._ahead(src, b)
                    src.counters["dropped_in_gap"] += 1
                    return Applied(GAP, src.gap)
                if b.epoch != src.epoch or b.after != src.seq:
                    src.gap = f"seq_gap: po {src.epoch}/{src.seq} prišla delta {b.epoch}/{b.after}->{b.seq}"
                    self._ahead(src, b)
                    src.counters["gaps"] += 1
                    return Applied(GAP, src.gap)
                src.counters["deltas"] += 1
                for fid in b.removed:
                    self._drop(src, fid)
                for fid, at in b.confirmed:
                    e = src.entries.get(fid)
                    if e is None:
                        src.counters["confirmed_unknown"] += 1
                    elif at > e.fixture.confirmed_at:
                        e.fixture, e.crev = replace(e.fixture, confirmed_at=at), self._bump()
            for fx in b.fixtures:
                stored = self._upsert(src, fx, now)
                if validated is not None and isinstance(fx.id, str):
                    validated[fx.id] = stored
            src.epoch, src.seq, src.health, src.at = b.epoch, b.seq, b.health, b.at
            # Vek sa ráta od času, ktorý dávke priradil producent (`at`), nie od chvíle, kedy ju sem
            # doniesol čitateľ: pomalé/visiace prúdy sa aplikujú neskôr a nesmú tým predĺžiť platnosť
            # (čitateľ dostáva len zvyšok lehoty, ktorú producent udelil). `min` = nikdy nie neskôr než
            # teraz, keby producentove hodiny utekali napred (rozdiel max. MAX_CLOCK_SKEW_SEC).
            src.received = min(now, b.at) if b.at > 0 else now
            if b.coverage is not None:
                src.coverage = b.coverage
            return Applied(APPLIED)

    def _source(self, bookmaker: str, source: str) -> _Source:
        """Zdroj vzniká s revíziou, od ktorej platí; po `drop_source` je to nová inkarnácia a staré
        kurzory čitateľov (after < base_rev) sa odmietnu snímkou – inak by čitateľ držal zápasy,
        ktoré v novom zdroji už neexistujú (delta ich neuvádza ako zrušené)."""
        key = (bookmaker, source)
        src = self._sources.get(key)
        if src is None:
            src = self._sources[key] = _Source(bookmaker, source)
            src.base_rev = self._rev + 1    # prvá revízia, ktorá môže patriť tejto inkarnácii
        return src

    def _ahead(self, src: _Source, b: Batch) -> None:
        if src.ahead is None or src.ahead[0] != b.epoch or b.seq > src.ahead[1]:
            src.ahead = (b.epoch, b.seq)

    def _bump(self) -> int:
        self._rev += 1
        return self._rev

    def now(self) -> float:
        return self._clock()

    def _reject(self, src: _Source, now: float, why: str) -> Applied:
        src.counters["rejected_batches"] += 1
        src.rejects.append((now, "batch", why))
        if not src.gap:
            src.gap = f"rejected_batch: {why}"     # odmietnutá dávka = stratená dávka
        return Applied(REJECTED, why)

    def reject(self, bookmaker: str, source: str, why: str) -> Applied:
        """Dávka, ktorá sa nedala ani prečítať (príjem dashboardu): ako odmietnutá – zdroj čaká na snapshot."""
        with self._lock:
            src = self._source(bookmaker, source)
            return self._reject(src, self._clock(), why)

    def _drop(self, src: _Source, fid: str) -> None:
        if src.entries.pop(fid, None) is None:
            return
        src.tombs.pop(fid, None)
        src.tombs[fid] = self._bump()
        while len(src.tombs) > self._tombstones:
            src.tomb_floor = src.tombs.pop(next(iter(src.tombs)))

    def _upsert(self, src: _Source, fx: Fixture, now: float) -> Fixture | None:
        bad = fixture_problems(fx)
        if bad:
            src.counters["rejected_fixtures"] += 1
            src.rejects.append((now, f"fixture {getattr(fx, 'id', None)!r}", "; ".join(bad)))
            if isinstance(fx.id, str):
                self._drop(src, fx.id)             # starý stav nesmie prežiť ako platný
            return None
        bad = bad_markets(fx)
        if bad:
            src.counters["rejected_markets"] += len(bad)
            for mid, why in list(bad.items())[:5]:
                src.rejects.append((now, f"market {fx.id}/{mid}", "; ".join(why)))
            fx = replace(fx, markets=tuple(m for m in fx.markets if str(m.id) not in bad))
        rev = self._bump()
        src.entries[fx.id] = _Entry(fx, rev, rev)
        src.tombs.pop(fx.id, None)
        return fx

    # ------------------------------------------------------------------ čítanie

    def _usable(self, src: _Source, now: float) -> tuple[bool, tuple[str, ...]]:
        reasons = []
        if src.gap:
            reasons.append(src.gap)
        if not src.health.usable:
            reasons.extend(src.health.reasons or (src.health.state,))
        if src.received and now - src.received > src.health.ttl:
            reasons.append(f"silent: {now - src.received:.0f}s bez dávky (ttl {src.health.ttl:.0f}s)")
        return not reasons, tuple(reasons)

    def sources(self, bookmaker: str | None = None, now: float | None = None,
                *, fixtures: bool = True) -> list[SourceView]:
        with self._lock:
            now = self._clock() if now is None else now
            out = []
            for src in self._sources.values():
                if bookmaker is not None and src.bookmaker != bookmaker:
                    continue
                usable, reasons = self._usable(src, now)
                out.append(SourceView(
                    src.bookmaker, src.source, usable, src.health.state if usable or not src.gap else "gap",
                    reasons, now - src.received if src.received else None,
                    tuple(e.fixture for e in src.entries.values()) if fixtures else (),
                    src.coverage, dict(src.counters),
                    tuple(src.rejects), src.epoch, src.seq,
                    src.received + src.health.ttl if src.received else None))
            return out

    def needs_snapshot(self, bookmaker: str, source: str) -> bool:
        with self._lock:
            src = self._sources.get((bookmaker, source))
            return src is None or bool(src.gap)

    def cursor(self, bookmaker: str, source: str) -> tuple[str, int] | None:
        """Posledná prijatá dávka (epoch, seq), na ktorú sa dá deltou nadviazať; None = čaká sa snapshot."""
        with self._lock:
            src = self._sources.get((bookmaker, source))
            return None if src is None or src.gap or src.epoch is None else (src.epoch, src.seq)

    def catalogue(self) -> list[tuple[str, str]]:
        """(stávkovka, zdroj) pre katalóg `/odds/v1/sources`. Nezoskladá `SourceView` ani nespája zápasy:
        katalóg sa číta každé kolo a tuplovanie všetkých zápasov všetkých zdrojov pod zámkom je O(B²·E)."""
        with self._lock:
            return list(self._sources)

    def drop_source(self, bookmaker: str, source: str) -> bool:
        """Zabudne zdroj celý (dashboard: dlho mlčiaci prúd, ktorý už žiadny producent neposiela).
        Nová inkarnácia toho istého zdroja dostane vyššiu `base_rev`, takže staré kurzory čitateľov
        dostanú snímku namiesto delty."""
        with self._lock:
            dropped = self._sources.pop((bookmaker, source), None) is not None
        if dropped:
            from . import coverage     # store <- coverage (SourceView), preto až tu
            coverage.forget(bookmaker, source)
        return dropped

    def changes(self, bookmaker: str, source: str, epoch: str | None = None, after: int | None = None,
                now: float | None = None) -> Batch | None:
        """Dávka pre čitateľa s kurzorom (epoch, after): delta, ak sa dá nadviazať, inak snapshot.
        None = taký zdroj store nepozná."""
        with self._lock:
            src = self._sources.get((bookmaker, source))
            if src is None:
                return None
            now = self._clock() if now is None else now
            usable, reasons = self._usable(src, now)
            # Čitateľ dostane len ZVYŠOK platnosti zdroja: čítanie exportu nesmie mlčiacemu zdroju
            # predĺžiť život o ďalšie celé ttl (inak by scanner veril dátam dlhšie než zberač).
            ttl = max(0.1, src.health.ttl - (now - src.received)) if usable else src.health.ttl
            health = Health(usable, src.health.state if usable else "unusable", reasons, ttl)
            if (epoch != self.id or after is None
                    or not src.tomb_floor <= after <= self._rev or after < src.base_rev):
                return Batch(bookmaker, source, self.id, self._rev, SNAPSHOT, now, health,
                             fixtures=tuple(e.fixture for e in src.entries.values()), coverage=src.coverage)
            fixtures, confirmed = [], []
            for fid, e in src.entries.items():
                if e.rev > after:
                    fixtures.append(e.fixture)
                elif e.crev > after:
                    confirmed.append((fid, e.fixture.confirmed_at))
            return Batch(bookmaker, source, self.id, self._rev, DELTA, now, health, after=after,
                         fixtures=tuple(fixtures), confirmed=tuple(confirmed),
                         removed=tuple(i for i, rev in src.tombs.items() if rev > after), coverage=src.coverage)
