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

from ..identity import exact_name, participant_parts
from .contract import (CLOCK_AHEAD_SEC, DELTA, OPEN, SNAPSHOT, Batch, Coverage, Fixture, Health, Market,
                       bad_markets, batch_problems, fixture_problems, market_confirmed_at)

APPLIED, DUPLICATE, GAP, REJECTED = "applied", "duplicate", "gap", "rejected"
NO_SNAPSHOT = "no_snapshot"


def _confirmation_current(fx: Fixture, now: float) -> bool:
    header_only = isinstance(fx.extra, dict) and fx.extra.get("header_only_confirm") is True
    # Prázdna katalógová hlavička nemá žiadnu cenu, ktorej platnosť by mohla predĺžiť.
    if (not header_only or not fx.markets) and now <= fx.confirmed_at + fx.max_age:
        return True
    # Zoznam môže potvrdzovať jednotlivé trhy nezávisle od detailu. Zachováme len
    # kontinuitu zápasu, nie platnosť ostatných trhov ani čas potvrdenia detailu.
    if fx.status == OPEN:
        for market in fx.markets:
            at, _ = market_confirmed_at(fx, market)
            if (market.status == OPEN and at is not None and at <= now + CLOCK_AHEAD_SEC
                    and now <= at + (market.max_age or fx.max_age)
                    and any(selection.offered for selection in market.selections)):
                return True
    return False


def identity_index_keys(bookmaker: str, fx: Fixture):
    yield ("native", bookmaker, fx.id)
    yield ("start", fx.sport, fx.live, fx.start)
    for side in (fx.home, fx.away):
        if isinstance(side, str):
            for person in participant_parts(side, fx.sport):
                yield ("participant", fx.sport, fx.live, fx.start, exact_name(person))
    for sport, start, home, away, _ in fx.identity_extra_headers:
        yield ("start", sport, fx.live, start)
        for side in (home, away):
            for person in participant_parts(side, sport):
                yield ("participant", sport, fx.live, start, exact_name(person))
    for native_id in fx.participant_ids or ():
        yield ("participant_id", fx.sport, fx.live, fx.start, native_id)
    for value in fx.refs.values():
        yield ("ref", fx.live, str(value))
    for _, _, value in fx.identity_extra_refs:
        yield ("ref", fx.live, value)
    if bookmaker == "FortunaSK":
        extra = fx.extra.get("sportradar_ids")
        if isinstance(extra, (tuple, list)):
            for value in extra:
                yield ("ref", fx.live, str(value))


def candidate_index_keys(sport, live, start, refs, native_ids, names):
    # Invertované mená zužujú IBA časový blok. Kotva a natívne zrkadlá musia nájsť aj úplne iné mená.
    if names:
        for kind, value in names:
            yield (kind, sport, live, start, value)
    else:
        yield ("start", sport, live, start)
    for value in refs:
        yield ("ref", live, value)
    for book, fid in native_ids:
        yield ("native", book, fid)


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
    continuity: int  # revízia vstupu tejto inštancie do súvislého použiteľného stavu
    revision: tuple[int, str, int]  # posledný zápis, epocha a seq producenta, nie heartbeat
    mrev: int = 0   # revízia posledného potvrdenia jednotlivého trhu (`market_confirmed`)
    mconf: dict[str, int] | None = None   # ID trhu -> revízia jeho posledného potvrdenia


class _Source:
    __slots__ = ("bookmaker", "source", "epoch", "seq", "health", "at", "received", "gap", "ahead", "entries",
                 "tombs", "tomb_floor", "coverage", "counters", "rejects", "base_rev", "continuity")

    def __init__(self, bookmaker: str, source: str):
        self.bookmaker, self.source = bookmaker, source
        self.base_rev = 0       # revízia pri vzniku: kurzor starší = iná inkarnácia zdroja (drop + recreate)
        self.continuity = 0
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
    fixture_tokens: dict[str, tuple[str, int, int]] | None = None
    batch_at: float | None = None   # čas producenta; na rozdiel od received sa neorezáva hodinami čitateľa
    fixture_revisions: dict[str, tuple[int, str, int]] | None = None


class OddsStore:
    def __init__(self, clock=time.time, tombstones: int = 20000, *, identity_index: bool = False, lock=None):
        self.id = uuid.uuid4().hex[:12]         # epocha pre čitateľov `changes()`
        self._clock = clock
        # RLock: `read_lock()` dovolí čitateľovi zložiť viac volaní do jedného konzistentného obrazu;
        # `lock` = spoločný RLock viacerých store-ov (Inspector drží svoje lane-ové zámky).
        self._lock = lock if lock is not None else threading.RLock()
        self._sources: dict[tuple[str, str], _Source] = {}
        self._rev = 0
        self._tombstones = tombstones
        self._identity = {} if identity_index else None

    def read_lock(self):
        """Zámok čítania: `with store.read_lock():` = jeden konzistentný obraz cez viac volaní.
        Nikdy ho nedrž počas sieťovej I/O – blokuje zápis dávok."""
        return self._lock

    # ------------------------------------------------------------------ zápis

    def apply(self, b: Batch, *, validated: dict[str, Fixture | None] | None = None) -> Applied:
        """Voliteľný výstup pre históriu: posledný výsledok validácie každého zápasu v tejto dávke."""
        bad = batch_problems(b)
        if (not isinstance(b, Batch) or not isinstance(b.bookmaker, str) or not b.bookmaker
                or not isinstance(b.source, str) or not b.source):
            return Applied(REJECTED, "; ".join(bad))
        with self._lock:
            now = self._clock()
            src = self._source(b.bookmaker, b.source)
            if bad:
                return self._reject(src, now, "; ".join(bad))
            was_usable = self._usable(src, now)[0]
            had_entries = bool(src.entries)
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
                keep = {f.id for f in b.fixtures if isinstance(getattr(f, "id", None), str)}
                for fid in [i for i in src.entries if i not in keep]:
                    self._drop(src, fid)
                if src.entries:     # resync: snímka po predošlom stave nemusí znamenať ten istý stav zápasu
                    for fid in src.entries:     # delta čitateľovi pošle removed + zápas = reset spojitosti
                        self._tomb(src, fid)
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
                        if not _confirmation_current(e.fixture, now):
                            self._tomb(src, fid)
                            e.continuity = e.rev = self._bump()  # po prestávke treba poslať aj celý zápas
                        e.fixture, e.crev = replace(e.fixture, confirmed_at=at), self._bump()
                        e.revision = (e.crev, b.epoch, b.seq)
                if b.market_confirmed:
                    self._market_confirmed(src, b, now, validated)
            seen_in_batch: dict[str, float] = {}
            for fx in b.fixtures:
                fid = getattr(fx, "id", None)
                if isinstance(fid, str) and fid in seen_in_batch:
                    # Duplicitné ID v jednej dávke: staršia kópia nesmie prepísať novšiu z tej istej dávky.
                    if not fixture_problems(fx) and fx.confirmed_at < seen_in_batch[fid]:
                        src.counters["duplicate_fixtures_ignored"] += 1
                        continue
                stored = self._upsert(src, fx, now, b)
                if stored is not None and isinstance(fid, str):
                    seen_in_batch[fid] = stored.confirmed_at
                if validated is not None and isinstance(fid, str):
                    validated[fid] = stored
            if not was_usable or b.epoch != src.epoch or (b.kind == SNAPSHOT and had_entries):
                src.continuity = self._bump()
                if b.kind == DELTA and had_entries and not was_usable and b.health.usable:
                    src.base_rev = src.continuity  # čitateľ medzi výpadkom a obnovou potrebuje snapshot
            src.epoch, src.seq, src.health, src.at = b.epoch, b.seq, b.health, b.at
            # Vek sa ráta od času, ktorý dávke priradil producent (`at`), nie od chvíle, kedy ju sem
            # doniesol čitateľ: pomalé/visiace prúdy sa aplikujú neskôr a nesmú tým predĺžiť platnosť
            # (čitateľ dostáva len zvyšok lehoty, ktorú producent udelil). `min` = nikdy nie neskôr než
            # teraz, keby producentove hodiny utekali napred (rozdiel max. MAX_CLOCK_SKEW_SEC).
            src.received = min(now, b.at) if b.at > 0 else now
            if b.coverage is not None:
                src.coverage = b.coverage
            return Applied(APPLIED)

    def _market_confirmed(self, src: _Source, batch: Batch, now: float, validated: dict | None) -> None:
        """Posun času potvrdenia jednotlivých trhov; obsah ani ostatné trhy zápasu sa nemenia."""
        by_fixture: dict[str, list[tuple[str, float]]] = {}
        for fid, mid, at in batch.market_confirmed:
            by_fixture.setdefault(fid, []).append((mid, at))
        for fid, moves in by_fixture.items():
            e = src.entries.get(fid)
            if e is None:
                src.counters["market_confirmed_unknown"] += len(moves)
                continue
            markets = list(e.fixture.markets)
            index = {str(m.id): i for i, m in enumerate(markets)}
            moved = []
            for mid, at in moves:
                i = index.get(mid)
                current = None if i is None else markets[i].confirmed_at
                if current is None:      # neznámy trh alebo trh bez vlastného času: nič sa nedomýšľa
                    src.counters["market_confirmed_unknown"] += 1
                elif at > current:
                    # Aj 50-tisíc potvrdení v jednej dávke. Neskúmaj polia dataclass pre každý trh.
                    m = markets[i]
                    markets[i] = (Market(m.id, m.name, m.selections, m.type_id, m.status, m.semantics,
                                         m.note, m.observed_at, m.source_ts, m.transport, at, m.max_age, m.extra)
                                  if type(m) is Market else replace(m, confirmed_at=at))
                    moved.append(mid)
                else:
                    src.counters["market_confirmed_stale"] += 1
            if not moved:
                continue
            if not _confirmation_current(e.fixture, now):
                self._tomb(src, fid)
                e.continuity = e.rev = self._bump()  # po prestávke treba poslať aj celý zápas
            rev = self._bump()
            e.fixture, e.mrev = replace(e.fixture, markets=tuple(markets)), rev
            e.revision = (rev, batch.epoch, batch.seq)
            if e.mconf is None:
                e.mconf = {}
            for mid in moved:
                e.mconf[mid] = rev
            src.counters["market_confirmed"] += len(moved)
            if validated is not None:
                validated[fid] = e.fixture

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

    def _tomb(self, src: _Source, fid: str) -> None:
        src.tombs.pop(fid, None)
        src.tombs[fid] = self._bump()
        while len(src.tombs) > self._tombstones:
            src.tomb_floor = src.tombs.pop(next(iter(src.tombs)))

    def _drop(self, src: _Source, fid: str) -> None:
        entry = src.entries.pop(fid, None)
        if entry is None:
            return
        self._index_fixture(src, entry.fixture, False)
        self._tomb(src, fid)

    def _upsert(self, src: _Source, fx: Fixture, now: float, batch: Batch) -> Fixture | None:
        bad = fixture_problems(fx)
        if bad:
            src.counters["rejected_fixtures"] += 1
            fid = getattr(fx, "id", None)
            src.rejects.append((now, f"fixture {fid!r}", "; ".join(bad)))
            if isinstance(fid, str):
                self._drop(src, fid)               # starý stav nesmie prežiť ako platný
            return None
        bad = bad_markets(fx)
        if bad:
            src.counters["rejected_markets"] += len(bad)
            for mid, why in list(bad.items())[:5]:
                src.rejects.append((now, f"market {fx.id}/{mid}", "; ".join(why)))
            fx = replace(fx, markets=tuple(m for m in fx.markets if isinstance(m, Market) and str(m.id) not in bad))
        rev = self._bump()
        old = src.entries.get(fx.id)
        if self._identity is not None:
            if old is None:
                self._index_fixture(src, fx, True)
            elif (old.fixture.sport, old.fixture.start, old.fixture.live, old.fixture.refs, old.fixture.home,
                  old.fixture.away, old.fixture.participant_ids, old.fixture.identity_extra_refs,
                  old.fixture.identity_extra_headers, old.fixture.extra.get("sportradar_ids")) != (
                      fx.sport, fx.start, fx.live, fx.refs, fx.home, fx.away, fx.participant_ids,
                      fx.identity_extra_refs, fx.identity_extra_headers, fx.extra.get("sportradar_ids")):
                self._index_fixture(src, old.fixture, False)
                self._index_fixture(src, fx, True)
        continuity = rev
        if old is not None:
            a = old.fixture
            if (a.status == OPEN and fx.status == OPEN
                    and (a.sport, a.live, a.start, a.home, a.away, a.competition, a.competition_id,
                         a.refs, a.squad, a.participant_ids, a.identity_conflict,
                         a.identity_extra_refs, a.identity_extra_headers, a.extra.get("sportradar_ids")) ==
                        (fx.sport, fx.live, fx.start, fx.home, fx.away, fx.competition, fx.competition_id,
                         fx.refs, fx.squad, fx.participant_ids, fx.identity_conflict,
                         fx.identity_extra_refs, fx.identity_extra_headers, fx.extra.get("sportradar_ids"))
                    and _confirmation_current(a, now)):
                continuity = old.continuity
            else:
                self._tomb(src, fx.id)  # konflikt a oprava sa nesmú zliať do tej istej identity na drôte
        src.entries[fx.id] = _Entry(fx, rev, rev, continuity, (rev, batch.epoch, batch.seq))
        # Tomb po odstránení ostáva aj po opätovnom pridaní: delta ho pošle ako `removed` a čitateľ
        # zápas pridá nanovo (reset spojitosti). Starý producent ho mazal, takže re-add splynul s updatom.
        return fx

    def _index_fixture(self, src: _Source, fx: Fixture, add: bool) -> None:
        if self._identity is None:
            return
        key = (src.bookmaker, src.source, fx.id)
        for bucket in identity_index_keys(src.bookmaker, fx):
            if add:
                self._identity.setdefault(bucket, set()).add(key)
            elif (members := self._identity.get(bucket)) is not None:
                members.discard(key)
                if not members:
                    del self._identity[bucket]

    def identity_candidates(self, sport: str, live: bool, start: float, refs, now: float,
                            *, native_ids=(), names=()) -> list[tuple[str, str, Fixture]]:
        """Natívne hlavičky zo súbehu, externých ID a kópií natívneho ID v iných prúdoch.
        Zámerne bez filtra veku hlavičky: vypršaná hlavička nesmie skryť čerstvý trh ani rozpor
        v externom ID (konzervatívne – viac kandidátov, menej overení)."""
        with self._lock:
            if self._identity is None:
                return []
            keys = set()
            for key in candidate_index_keys(sport, live, start, refs, native_ids, names):
                keys.update(self._identity.get(key, ()))
            usable = {}
            out = []
            for book, source, fid in keys:
                pair = book, source
                src = self._sources[pair]
                if pair not in usable:
                    usable[pair] = self._usable(src, now)[0]
                if usable[pair]:
                    out.append((book, source, src.entries[fid].fixture))
            return out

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

    def fixture(self, bookmaker: str, source: str, fixture_id: str,
                now: float) -> tuple[Fixture, float, tuple[str, int, int]] | None:
        """Bodová kontrola pred publikovaním. Nepočíta export ani nekontaktuje adaptér."""
        with self._lock:
            src = self._sources.get((bookmaker, source))
            if src is None or not self._usable(src, now)[0]:
                return None
            entry = src.entries.get(fixture_id)
            if entry is None:
                return None
            if not entry.fixture.live and any(self._sources[book, key].entries[fid].fixture.live
                                              for book, key, fid in (self._identity or {}).get(
                                                  ("native", bookmaker, fixture_id), ())):
                return None
            return entry.fixture, src.received + src.health.ttl, self._token(src, entry)

    def authoritative_fixture(self, bookmaker: str, source: str, fixture_id: str, now: float, *,
                              market_id: str | None = None) -> tuple[Fixture, float, tuple[str, int, int]] | None:
        """Kópia, ktorú by pre tento zápas vybral export (`bridge._chosen`): spomedzi použiteľných
        prúdov stávkovky vyhrá LIVE a potom novšie potvrdenie; LIVE kópia v nepoužiteľnom prúde
        prematch stav zruší (`live_elsewhere`). Index natívneho ID drží len relevantné prúdy;
        pri zhode použije rovnaký stabilný kľúč ako `bridge._chosen`.
        `fixture()` ostáva surová kópia pre Inspector; toto je autorita pre scanner."""
        with self._lock:
            pairs = ((book, name) for book, name, _ in
                     self._identity.get(("native", bookmaker, fixture_id), ())) if self._identity is not None else (
                         pair for pair in self._sources if pair[0] == bookmaker)
            winner = None       # (zápas, zdroj, deadline, token)
            live_elsewhere = False
            for pair in pairs:
                _, name = pair
                src = self._sources[pair]
                entry = src.entries.get(fixture_id)
                if entry is None:
                    continue
                if not self._usable(src, now)[0]:
                    live_elsewhere = live_elsewhere or entry.fixture.live
                    continue
                fx = entry.fixture
                if winner is None or (fx.live, fx.confirmed_at, name) > (
                        winner[0].live, winner[0].confirmed_at, winner[1]):
                    winner = (fx, name, src.received + src.health.ttl, self._token(src, entry))
            if winner is not None and not winner[0].live and live_elsewhere:
                return None
            if winner is None or winner[1] != source:
                return None
            return winner[0], winner[2], winner[3]

    def _token(self, src: _Source, entry: _Entry) -> tuple[str, int, int]:
        return self.id, src.continuity, entry.continuity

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
                    src.received + src.health.ttl if src.received else None,
                    {fid: self._token(src, entry) for fid, entry in src.entries.items()}
                    if fixtures and self._identity is not None and usable else None,
                    src.at if src.received else None,
                    {fid: entry.revision for fid, entry in src.entries.items()}
                    if fixtures and self._identity is not None and usable else None))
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
            src = self._sources.pop((bookmaker, source), None)
            if src is not None and self._identity is not None:
                for entry in src.entries.values():
                    self._index_fixture(src, entry.fixture, False)
            dropped = src is not None
        if dropped:
            from . import coverage     # store <- coverage (SourceView), preto až tu
            coverage.forget(bookmaker, source)
        return dropped

    def changes(self, bookmaker: str, source: str, epoch: str | None = None, after: int | None = None,
                now: float | None = None, *, market_level: bool = False) -> Batch | None:
        """Dávka pre čitateľa s kurzorom (epoch, after): delta, ak sa dá nadviazať, inak snapshot.
        None = taký zdroj store nepozná.
        Odstránený a medzi dvoma odbermi znovu pridaný zápas delta nesie v `removed` aj vo `fixtures`
        (poradie: drop, potom upsert) – čitateľ tým stratí spojitosť namiesto tichého updatu.
        Starší producent (pred zavedením tohto pravidla) pošle iba nový zápas, takže jeho čitateľ
        re-add neodlíši; snímka po resynci je pre starého producenta tiež jediná záruka.
        `market_level`: čitateľ rozumie `market_confirmed`; inak dostane potvrdený trh ako celý zápas."""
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
            fixtures, confirmed, market_confirmed = [], [], []
            for fid, e in src.entries.items():
                if e.rev > after or (e.mrev > after and not market_level):
                    fixtures.append(e.fixture)
                    continue
                if e.crev > after:
                    confirmed.append((fid, e.fixture.confirmed_at))
                if e.mrev > after:
                    times = {str(m.id): m.confirmed_at for m in e.fixture.markets}
                    market_confirmed.extend((fid, mid, times[mid]) for mid, rev in e.mconf.items()
                                            if rev > after and times.get(mid) is not None)
            return Batch(bookmaker, source, self.id, self._rev, DELTA, now, health, after=after,
                         fixtures=tuple(fixtures), confirmed=tuple(confirmed),
                         removed=tuple(i for i, rev in src.tombs.items() if rev > after), coverage=src.coverage,
                         market_confirmed=tuple(market_confirmed))
