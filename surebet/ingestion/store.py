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

import math
import threading
import time
import uuid
from collections import Counter, deque
from collections.abc import Mapping
from dataclasses import dataclass, fields, replace

from ..identity import exact_name, participant_parts
from .contract import (CLOCK_AHEAD_SEC, DELTA, OPEN, SNAPSHOT, Batch, Coverage, Fixture, Health, Market,
                       Selection, _finite, _batch_problems, _ReceiptIndex, fixture_problems, market_confirmed_at,
                       market_problems, selection_stamp, _Stamp)

_INF = math.inf
_NEG_INF = -math.inf

APPLIED, DUPLICATE, GAP, REJECTED = "applied", "duplicate", "gap", "rejected"
NO_SNAPSHOT = "no_snapshot"
_TOMB_MIN_KEEP = 16
_TOMB_TTL_SEC = 100.0
_FIXTURE_SLOTS = Fixture.__slots__
# Raz pri importe over aj poradie pozičných argumentov. Nové voliteľné pole nesmie pri kópii zmiznúť.
_MARKET_FIELDS = ("id", "name", "selections", "type_id", "status", "semantics", "note", "observed_at",
                  "source_ts", "transport", "confirmed_at", "max_age", "extra")
_FAST_MARKET = Market if (
    tuple(f.name for f in fields(Market)) == _MARKET_FIELDS == getattr(Market, "__match_args__", ())
) else None
_SENTINEL = object()
_OBJ_NEW = object.__new__
_OBJ_SET = object.__setattr__


def _clone_fixture(fx: Fixture, *, confirmed_at=_SENTINEL, markets=_SENTINEL) -> Fixture:
    if type(fx) is not Fixture:
        kw = {}
        if confirmed_at is not _SENTINEL:
            kw["confirmed_at"] = confirmed_at
        if markets is not _SENTINEL:
            kw["markets"] = markets
        return replace(fx, **kw)
    out = _OBJ_NEW(Fixture)
    for slot in _FIXTURE_SLOTS:
        _OBJ_SET(out, slot, getattr(fx, slot))
    if confirmed_at is not _SENTINEL:
        _OBJ_SET(out, "confirmed_at", confirmed_at)
    if markets is not _SENTINEL:
        _OBJ_SET(out, "markets", markets)
    return out


def _clone_market(m: Market, selections: tuple[Selection, ...], confirmed_at: float | None) -> Market:
    """Pri známom type a rozložení neprechádzaj polia dataclass pre každý trh."""
    if type(m) is not _FAST_MARKET:
        return replace(m, selections=selections, confirmed_at=confirmed_at)
    return Market(m.id, m.name, selections, m.type_id, m.status, m.semantics, m.note, m.observed_at,
                  m.source_ts, m.transport, confirmed_at, m.max_age, m.extra)


def _matches_receipts(current, candidate, wanted):
    """A local tuple may only replace the exact result of applying this market's valid receipts."""
    if type(candidate) is not tuple or len(candidate) != len(current):
        return False
    remaining = len(wanted)
    for old, new in zip(current, candidate):
        change = wanted.get(old.id)
        if change is None:
            if old is not new:
                return False
            continue
        if (type(new) is not Selection or type(new.extra) is not _Stamp or not old.offered
                or old != new or len(old.extra) != 1 or "confirmed_at" not in old.extra
                or type(new.price) is not type(old.price) or change[3] != old.price
                or change[4] != old.role or type(change[5]) is not type(new.extra.confirmed_at)
                or change[5] != new.extra.confirmed_at):
            return False
        previous = selection_stamp(old)
        if previous is None or change[5] <= previous:
            return False
        remaining -= 1
    return not remaining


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
    # Rovnaký plný kľúč ako v EvidenceSnapshot.external_values; n-tica
    # nemôže kolidovať s textovým ID. Pôvodný index hodnôt slúži aj kotvám ref:.
    for ns, value in fx.refs.items():
        yield ("ref", fx.live, str(value))
        if ":" in ns:
            yield ("ref", fx.live, (bookmaker, fx.sport, f"{ns}:{value}"))
    for sport, ns, value in fx.identity_extra_refs:
        yield ("ref", fx.live, value)
        if ":" in ns:
            yield ("ref", fx.live, (bookmaker, sport, f"{ns}:{value}"))
    if bookmaker == "FortunaSK":
        extra = fx.extra.get("sportradar_ids")
        if isinstance(extra, (tuple, list)):
            for value in extra:
                yield ("ref", fx.live, str(value))


def _store_index_keys(bookmaker, fx):
    # Keep exact keys for verified cohorts. Diagnostic lookups also need
    # kickoffs between those timestamps, including alternate native headers.
    for key in identity_index_keys(bookmaker, fx):
        yield key
        if key[0] == "start" and key[3] is not None:
            yield ("minute", key[1], key[2], math.floor(key[3] / 60))


def candidate_index_keys(sport, live, start, refs, native_ids, names, *, window_sec=None):
    # Invertované mená zužujú IBA časový blok. Kotva a natívne zrkadlá musia nájsť aj úplne iné mená.
    if window_sec is not None:
        for minute in range(math.floor((start - window_sec) / 60), math.floor((start + window_sec) / 60) + 1):
            yield ("minute", sport, live, minute)
    elif names:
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
    safe_markets: bool = False  # True = tuple(Market) s tuple(Selection), hĺbkovo nemenné pre bad_markets
    # Počet trhov je v rámci revízie obsahu pevný. Nový obsah vždy dostane nový _Entry.
    receipts: dict[int, int] | None = None  # výber * počet trhov + trh -> revízia
    tracked_revision: tuple[int, str, int] | None = None  # lazy, survives only exact retransmissions


def _same_extra(a, b):
    """Proof metadata distinguishes booleans from numbers, even inside CDP receipts."""
    if a is b:
        return True
    if type(a) is not type(b):
        return False
    if isinstance(a, Mapping):
        return len(a) == len(b) and all(k in b and _same_extra(v, b[k]) for k, v in a.items())
    if isinstance(a, (tuple, list)):
        return len(a) == len(b) and all(_same_extra(x, y) for x, y in zip(a, b))
    return a == b


def _identical_fixture(a, b):
    # Dataclass equality excludes `extra` at all three levels.
    return (a == b and _same_extra(a.extra, b.extra)
            and all(_same_extra(m.extra, n.extra)
                    and all(_same_extra(s.extra, t.extra) for s, t in zip(m.selections, n.selections))
                    for m, n in zip(a.markets, b.markets)))


def _bad_markets_inc(fx: Fixture, old: _Entry | None) -> tuple[dict[str, list[str]], bool]:
    """Ako `bad_markets(fx)`, ale preskočí re-validáciu nemenných už overených `Market` objektov."""
    if type(fx) is not Fixture and not isinstance(fx, Fixture):
        return {}, False
    mkts = fx.markets
    if type(mkts) is not tuple and not isinstance(mkts, (tuple, list)):
        return {}, False
    if old is not None and old.safe_markets:
        old_mkts = old.fixture.markets
        if mkts is old_mkts:
            return {}, True
        n_old = len(old_mkts)
        old_by_id: dict[str, Market] | None = None
        out: dict[str, list[str]] = {}
        seen: set[str] = set()
        all_safe = type(mkts) is tuple
        for i, m in enumerate(mkts):
            if i < n_old and old_mkts[i] is m:
                mid = m.id
                if mid in seen:
                    out.setdefault(mid, []).append("duplicitné ID trhu")
                else:
                    seen.add(mid)
                continue
            if type(m) is Market and type(m.id) is str and m.id:
                mid = m.id
                if old_by_id is None:
                    if i < n_old and old_mkts[i].id == mid:
                        om: Market | None = old_mkts[i]
                    else:
                        old_by_id = {x.id: x for x in old_mkts}
                        om = old_by_id.get(mid)
                else:
                    om = old_by_id.get(mid)
                if om is m:
                    if mid in seen:
                        out.setdefault(mid, []).append("duplicitné ID trhu")
                    else:
                        seen.add(mid)
                    continue
                if (om is not None and m.selections is om.selections and m.semantics is om.semantics
                        and m.status == om.status and m.extra is om.extra):
                    obs = m.observed_at
                    mc = m.confirmed_at
                    ma = m.max_age
                    if (((_NEG_INF < obs < _INF) if type(obs) is float else _finite(obs))
                            and (mc is None or ((0.0 < mc < _INF) if type(mc) is float else (_finite(mc) and mc > 0)))
                            and (ma is None or ((0.0 < ma < _INF) if type(ma) is float else (_finite(ma) and ma > 0)))):
                        if mid in seen:
                            out.setdefault(mid, []).append("duplicitné ID trhu")
                        else:
                            seen.add(mid)
                        continue
            bad = market_problems(m)
            mid_v = m.id if isinstance(m, Market) else None
            if isinstance(mid_v, str) and mid_v:
                if mid_v in seen:
                    bad = bad + ["duplicitné ID trhu"]
                seen.add(mid_v)
            if bad:
                out.setdefault(str(mid_v), []).extend(bad)
            elif all_safe:
                if (type(m) is not Market or type(m.selections) is not tuple
                        or not all(type(s) is Selection for s in m.selections)):
                    all_safe = False
        return out, (all_safe and not out)
    out = {}
    seen = set()
    all_safe = type(mkts) is tuple
    for m in mkts:
        bad = market_problems(m)
        mid_v = m.id if isinstance(m, Market) else None
        if isinstance(mid_v, str) and mid_v:
            if mid_v in seen:
                bad = bad + ["duplicitné ID trhu"]
            seen.add(mid_v)
        if bad:
            out.setdefault(str(mid_v), []).extend(bad)
        elif all_safe:
            if (type(m) is not Market or type(m.selections) is not tuple
                    or not all(type(s) is Selection for s in m.selections)):
                all_safe = False
    return out, (all_safe and not out)


class _Pending:
    """Positive proofs and independent vetoes have different release conditions."""

    def __init__(self):
        self.cells: dict[tuple[str, str], tuple[float, str]] = {}
        self.vetoes: dict[tuple[str, str], tuple[float, str | None]] = {}
        self.latest = None

    def observe(self, fx, at, scope):
        # Compare with this store's own raw offers, which may differ from both the
        # producer and the snapshot at dispatch. Never infer absence from an overview.
        from .refresh import offer_digest
        observed = {mid: (mode, dict(prices)) for mid, mode, prices in scope.markets}
        for m in fx.markets:
            mode, prices = observed.get(m.id, ("closed" if scope.complete else "retained", {}))
            if mode == "retained":
                continue
            for s in m.selections:
                if not s.offered or (mode == "partial" and s.id not in prices):
                    continue
                expected = prices.get(s.id)
                if expected is not None and expected == offer_digest(m, s):
                    continue
                key = (m.id, s.id)
                old = self.vetoes.get(key)
                if old is None or old[0] < at:
                    self.vetoes[key] = (at, expected)
                elif old[0] == at and old[1] != expected:
                    self.vetoes[key] = (at, None)


class _Source:
    __slots__ = ("bookmaker", "source", "epoch", "seq", "health", "at", "received", "gap", "ahead", "entries",
                 "tombs", "tomb_floor", "coverage", "counters", "rejects", "base_rev", "continuity",
                 "_tomb_at", "_changed", "_mconf_entries", "_last_rev", "_entries_ver", "_fixtures_cache",
                 "_fixtures_ver", "_tokens_cache", "_revisions_cache", "_ident_cache_key", "_rejects_ver",
                  "_rejects_cache", "_rejects_cache_ver", "pending", "masked")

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
        self.pending: dict[str, _Pending] = {}
        self.masked: dict[str, Fixture] = {}
        self.tombs: dict[str, int] = {}         # zrušený zápas -> revízia zrušenia (pre delty čitateľom)
        self.ahead: tuple[str, int] | None = None   # (epocha, seq) najnovšej dávky videnej počas medzery
        self.tomb_floor = 0                     # najvyššia revízia, ktorú sme z tombs už zahodili
        self.coverage: Coverage | None = None
        self.counters: Counter = Counter()
        self.rejects: deque = deque(maxlen=50)  # (čas, čo, dôvod)
        self._tomb_at: dict[str, float] = {}
        self._changed: dict[str, int] = {}
        self._mconf_entries: dict[str, int] = {}
        self._last_rev = 0
        self._entries_ver = 0
        self._fixtures_cache: tuple[Fixture, ...] = ()
        self._fixtures_ver = -1
        self._tokens_cache: dict[str, tuple[str, int, int]] | None = None
        self._revisions_cache: dict[str, tuple[int, str, int]] | None = None
        self._ident_cache_key: tuple[int, int] | None = None
        self._rejects_ver = 0
        self._rejects_cache: tuple = ()
        self._rejects_cache_ver = -1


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
        receipts = _ReceiptIndex()
        bad = _batch_problems(b, receipts)
        if (not isinstance(b, Batch) or not isinstance(b.bookmaker, str) or not b.bookmaker
                or not isinstance(b.source, str) or not b.source):
            return Applied(REJECTED, "; ".join(bad))
        with self._lock:
            now = self._clock()
            src = self._source(b.bookmaker, b.source)
            if bad:
                return self._reject(src, now, "; ".join(bad))
            was_usable = self._usable(src, now)[0]
            previous_revision = self._rev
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
                    self._drop(src, fid, now)
                if src.entries:     # resync: snímka po predošlom stave nemusí znamenať ten istý stav zápasu
                    for fid in src.entries:     # delta čitateľovi pošle removed + zápas = reset spojitosti
                        self._tomb(src, fid, now)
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
                    self._drop(src, fid, now)
                for fid, at in b.confirmed:
                    e = src.entries.get(fid)
                    if e is None:
                        src.counters["confirmed_unknown"] += 1
                    elif at > e.fixture.confirmed_at:
                        if not _confirmation_current(e.fixture, now):
                            self._tomb(src, fid, now)
                            e.continuity = e.rev = self._bump()  # po prestávke treba poslať aj celý zápas
                        crev = self._bump()
                        e.fixture, e.crev = _clone_fixture(e.fixture, confirmed_at=at), crev
                        e.revision = (crev, b.epoch, b.seq)
                        e.tracked_revision = None
                        src._changed.pop(fid, None)
                        src._changed[fid] = crev
                        src._last_rev = crev
                        self._dirty(src)
                if b.market_confirmed:
                    self._market_confirmed(src, b, now, validated)
                if receipts.by_fixture:
                    self._selection_confirmed(src, b, receipts.current(now, b.at))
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
            if src.pending:
                for fid in tuple(src.pending):
                    # Preserve a missing cell across resync, bounded by the existing tombstone.
                    entry = src.entries.get(fid)
                    if entry is None and fid not in src.tombs:
                        del src.pending[fid]
                    elif entry and entry.revision[0] > previous_revision:
                        self._project_pending(src, fid, now)
            if len(src.tombs) > _TOMB_MIN_KEEP:
                self._prune_tombs(src, now)
            return Applied(APPLIED)

    def await_receipt(self, req, receipt):
        """Hide superseded prices from point reads, exports and downstream deltas.

        Keep the raw entry intact: a later compact receipt must still match its original
        price and role. Never advance the producer cursor, health or confirmation clocks.
        """
        from .refresh import native_request_error
        with self._lock:
            src = self._sources.get((req.bookmaker, "prematch"))
            fid = req.fixture_id
            if not src or (fid not in src.entries and fid not in src.tombs):
                return
            now = self._clock()
            waiting = src.pending.setdefault(fid, _Pending())
            pending = waiting.cells
            mids, sids = set(req.market_ids), set(req.selection_ids or ("",))
            if receipt is not None:
                cells = receipt.cells
            elif mids and not native_request_error(req):
                cells = ((mid, sid, "") for mid in mids for sid in sids)
            else:
                # Without an exact proof an untargeted request covers the raw
                # PREMATCH offers here. Never expand an invalid ID cross product.
                entry = src.entries.get(fid)
                markets = entry.fixture.markets if entry else ()
                if req.selection_ids:
                    cells = ((m.id, s.id, "") for m in markets for s in m.selections if s.id in sids)
                else:
                    cells = ((m.id, "", "") for m in markets)
            at = receipt.at if receipt and receipt.at <= now + CLOCK_AHEAD_SEC else now
            if receipt and receipt.scope and at == receipt.at:
                cells = receipt.scope.covered_cells(cells)
                if waiting.latest is None or at >= waiting.latest[0]:
                    waiting.latest = (at, receipt.scope)
                elif fid in src.entries:
                    waiting.observe(src.entries[fid].fixture, at, receipt.scope)
            for mid, sid, digest in cells:
                if (mids and mid not in mids) or sid not in sids:
                    continue
                old = pending.get((mid, sid))
                if not old or old[0] < at:
                    pending[mid, sid] = (at, digest)
                elif old[0] == at and old[1] != digest:
                    pending[mid, sid] = (old[0], "")  # conflicting receipts require a later observation
            if fid in src.entries:
                self._project_pending(src, fid, now)

    def _project_pending(self, src, fid, now):
        from .refresh import cell_digest, full_market_list, offer_digest
        e = src.entries[fid]
        fx = e.fixture
        waiting = src.pending[fid]
        pending = waiting.cells
        markets = {m.id: m for m in fx.markets}
        blocked = set()
        if waiting.latest:
            # A delayed reader can receive Tm after the ACK but before the corresponding delta.
            waiting.observe(fx, *waiting.latest)
        if waiting.vetoes:
            selections = {(m.id, s.id): s for m in fx.markets for s in m.selections}
            for key, (at, expected) in tuple(waiting.vetoes.items()):
                m, s = markets.get(key[0]), selections.get(key)
                stamp = market_confirmed_at(fx, m, strict=True)[0] if m else None
                if m is None:
                    resolved = full_market_list(fx) and at <= fx.confirmed_at <= now
                elif stamp is None or not at <= stamp <= now:
                    resolved = False
                elif fx.status != OPEN or m.status != OPEN or (s is not None and not s.offered):
                    resolved = True
                elif s is None:
                    resolved = full_market_list(fx) and m.extra.get("partial_source") is None
                else:
                    seen = selection_stamp(s) or 0
                    resolved = (at < stamp and at < seen <= now) or (
                        stamp == seen == at and expected == offer_digest(m, s))
                if resolved:
                    del waiting.vetoes[key]
                else:
                    blocked.add(key)
        for (mid, sid), (at, digest) in tuple(pending.items()):
            m = markets.get(mid)
            stamp = market_confirmed_at(fx, m, strict=True)[0] if m else None
            newer = stamp is not None and at < stamp <= now
            if newer:
                # A market tick cannot renew its siblings. Keep the original whole-market
                # digest for exact delivery, but expose independently reconfirmed cells.
                stale = {(mid, s.id) for s in m.selections if (not sid or s.id == sid)
                         and s.offered and not at < (selection_stamp(s) or 0) <= now}
                complete = full_market_list(fx) and m.extra.get("partial_source") is None
                if not stale and (complete or m.status != OPEN or (sid and any(s.id == sid for s in m.selections))):
                    del pending[mid, sid]
                    continue
            else:
                stale = {(mid, sid)}
            if ((not m and full_market_list(fx) and at < fx.confirmed_at <= now)
                    or (digest and cell_digest(src.bookmaker, src.source, fx, mid, sid, m) == digest)):
                del pending[mid, sid]
            else:
                blocked.update(stale)
        was_masked = src.masked.get(fid)
        if not pending and not waiting.vetoes:
            del src.pending[fid]
            if was_masked is None:
                return
            del src.masked[fid]
        else:
            masked = []
            for m in fx.markets:
                whole = (m.id, "") in blocked
                if whole or any((m.id, s.id) in blocked for s in m.selections):
                    m = replace(m, selections=tuple(
                        replace(s, price=None) if whole or (m.id, s.id) in blocked else s for s in m.selections))
                masked.append(m)
            src.masked[fid] = replace(fx, markets=tuple(masked))
        # Send full content on both transitions; a price-less reader cannot apply a compact delta.
        rev = self._bump()
        e.rev = rev
        e.revision = (rev, src.epoch, src.seq)
        src._changed.pop(fid, None)
        src._changed[fid] = src._last_rev = rev
        self._dirty(src)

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
            mkts = e.fixture.markets
            if len(moves) <= 4:
                wanted = {mid for mid, _ in moves}
                index: dict[str, int] = {}
                for i, m in enumerate(mkts):
                    mid_s = m.id if type(m.id) is str else str(m.id)
                    if mid_s in wanted:
                        index[mid_s] = i
                        if len(index) == len(wanted):
                            break
            else:
                index = {m.id if type(m.id) is str else str(m.id): i for i, m in enumerate(mkts)}
            markets = None
            moved = []
            for mid, at in moves:
                i = index.get(mid)
                m = None if i is None else (markets[i] if markets is not None else mkts[i])
                current = None if m is None else m.confirmed_at
                if current is None:      # neznámy trh alebo trh bez vlastného času: nič sa nedomýšľa
                    src.counters["market_confirmed_unknown"] += 1
                elif at > current:
                    if markets is None:
                        markets = list(mkts)
                    markets[i] = _clone_market(m, m.selections, at)
                    if type(m) is not Market:
                        e.safe_markets = False
                    moved.append(mid)
                else:
                    src.counters["market_confirmed_stale"] += 1
            if not moved:
                continue
            if not _confirmation_current(e.fixture, now):
                self._tomb(src, fid, now)
                e.continuity = e.rev = self._bump()  # po prestávke treba poslať aj celý zápas
            rev = self._bump()
            e.fixture, e.mrev = _clone_fixture(e.fixture, markets=tuple(markets)), rev
            e.revision = (rev, batch.epoch, batch.seq)
            e.tracked_revision = None
            mconf = e.mconf
            if mconf is None:
                mconf = e.mconf = {}
            for mid in moved:
                mconf.pop(mid, None)
                mconf[mid] = rev
            if src.tomb_floor and len(mconf) > 1:
                floor = src.tomb_floor
                while mconf:
                    k0 = next(iter(mconf))
                    if mconf[k0] <= floor:
                        del mconf[k0]
                    else:
                        break
            src._mconf_entries.pop(fid, None)
            src._mconf_entries[fid] = rev
            src._changed.pop(fid, None)
            src._changed[fid] = rev
            src._last_rev = rev
            self._dirty(src)
            src.counters["market_confirmed"] += len(moved)
            if validated is not None:
                validated[fid] = e.fixture

    def _selection_confirmed(self, src, batch, updates):
        """Overlay native evidence only. No market/fixture clock, price, continuity or TTL change."""
        hints = getattr(batch, "_local_selections", None)
        for fid, by_market in updates.items():
            entry = src.entries.get(fid)
            if not entry or entry.fixture.live or entry.fixture.status != OPEN:
                continue
            fx = entry.fixture
            width = len(fx.markets)
            markets = None
            for i, m in enumerate(fx.markets):
                wanted = by_market.get(m.id)
                if not wanted or m.status != OPEN:
                    continue
                candidate = hints.get((fid, m.id)) if hints else None
                shared = candidate is not None and _matches_receipts(m.selections, candidate, wanted)
                sels = candidate if shared else None
                for j, s in enumerate(m.selections):
                    change = wanted.get(s.id)
                    if not change:
                        continue
                    if not shared:
                        if not s.offered or change[3] != s.price or change[4] != s.role:
                            continue
                        at = change[5]
                        metadata = s.extra
                        if (type(metadata) is dict and len(metadata) == 1
                                and type(stamp := metadata.get("confirmed_at")) is float):
                            if not 0.0 < stamp < _INF or at <= stamp:
                                continue
                            extra = {"confirmed_at": at}
                        else:
                            stamp = selection_stamp(s)
                            if stamp is None or at <= stamp:
                                continue
                            extra = dict(metadata)
                            if "cdp" in extra:
                                extra["cdp"] = {**extra["cdp"], "confirmed_at": at}
                            if "confirmed_at" in extra:
                                extra["confirmed_at"] = at
                        if sels is None:
                            sels = list(m.selections)
                        sels[j] = Selection(s.id, s.name, s.price, s.status, s.role, extra)
                    if markets is None:
                        markets = list(fx.markets)
                        rev = self._bump()
                        if entry.receipts is None:
                            entry.receipts = {}
                    entry.receipts[j * width + i] = rev
                if sels is not None:
                    markets[i] = _clone_market(m, tuple(sels), m.confirmed_at)
            if markets is not None:
                entry.fixture = _clone_fixture(fx, markets=tuple(markets))
                entry.revision = (rev, batch.epoch, batch.seq)
                entry.tracked_revision = None
                src._changed.pop(fid, None)
                src._changed[fid] = src._last_rev = rev
                self._dirty(src)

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

    def _dirty(self, src: _Source) -> None:
        src._entries_ver += 1
        src._fixtures_cache = ()
        src._tokens_cache = None
        src._revisions_cache = None

    def _bump(self) -> int:
        self._rev += 1
        return self._rev

    def now(self) -> float:
        return self._clock()

    def _reject(self, src: _Source, now: float, why: str) -> Applied:
        src.counters["rejected_batches"] += 1
        src.rejects.append((now, "batch", why))
        src._rejects_ver += 1
        if not src.gap:
            src.gap = f"rejected_batch: {why}"     # odmietnutá dávka = stratená dávka
        return Applied(REJECTED, why)

    def reject(self, bookmaker: str, source: str, why: str) -> Applied:
        """Dávka, ktorá sa nedala ani prečíť (príjem dashboardu): ako odmietnutá – zdroj čaká na snapshot."""
        with self._lock:
            src = self._source(bookmaker, source)
            return self._reject(src, self._clock(), why)

    def _trim_changed_to_floor(self, src: _Source) -> None:
        floor = src.tomb_floor
        changed = src._changed
        while changed:
            fid = next(iter(changed))
            if changed[fid] <= floor:
                del changed[fid]
            else:
                break
        mconfs = src._mconf_entries
        entries = src.entries
        while mconfs:
            fid = next(iter(mconfs))
            if mconfs[fid] <= floor:
                del mconfs[fid]
                e = entries.get(fid)
                if e is not None and e.mrev <= floor:
                    e.mconf = None
            else:
                break

    def _prune_tombs(self, src: _Source, now: float) -> None:
        cutoff = now - _TOMB_TTL_SEC
        tombs = src.tombs
        tomb_at = src._tomb_at
        trimmed = False
        while len(tombs) > _TOMB_MIN_KEEP:
            oldest_fid = next(iter(tombs))
            if tomb_at.get(oldest_fid, now) >= cutoff:
                break
            src.tomb_floor = tombs.pop(oldest_fid)
            tomb_at.pop(oldest_fid, None)
            trimmed = True
        if trimmed:
            self._trim_changed_to_floor(src)

    def _tomb(self, src: _Source, fid: str, now: float | None = None) -> None:
        rev = self._bump()
        src.tombs.pop(fid, None)
        src.tombs[fid] = rev
        src._tomb_at.pop(fid, None)
        src._tomb_at[fid] = self._clock() if now is None else now
        src._last_rev = rev
        trimmed = False
        while len(src.tombs) > self._tombstones:
            oldest_fid = next(iter(src.tombs))
            src.tomb_floor = src.tombs.pop(oldest_fid)
            src._tomb_at.pop(oldest_fid, None)
            trimmed = True
        if trimmed:
            self._trim_changed_to_floor(src)

    def _drop(self, src: _Source, fid: str, now: float | None = None) -> None:
        entry = src.entries.pop(fid, None)
        src.masked.pop(fid, None)
        if entry is None:
            return
        src._changed.pop(fid, None)
        src._mconf_entries.pop(fid, None)
        self._dirty(src)
        self._index_fixture(src, entry.fixture, False)
        self._tomb(src, fid, now)

    def _upsert(self, src: _Source, fx: Fixture, now: float, batch: Batch) -> Fixture | None:
        bad = fixture_problems(fx)
        if bad:
            src.counters["rejected_fixtures"] += 1
            fid = getattr(fx, "id", None)
            src.rejects.append((now, f"fixture {fid!r}", "; ".join(bad)))
            src._rejects_ver += 1
            if isinstance(fid, str):
                self._drop(src, fid, now)               # starý stav nesmie prežiť ako platný
            return None
        old = src.entries.get(fx.id)
        bad, safe_markets = _bad_markets_inc(fx, old)
        if bad:
            src.counters["rejected_markets"] += len(bad)
            for mid, why in list(bad.items())[:5]:
                src.rejects.append((now, f"market {fx.id}/{mid}", "; ".join(why)))
            src._rejects_ver += 1
            fx = _clone_fixture(fx, markets=tuple(m for m in fx.markets if isinstance(m, Market) and str(m.id) not in bad))
            safe_markets = False
        rev = self._bump()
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
                self._tomb(src, fx.id, now)  # konflikt a oprava sa nesmú zliať do tej istej identity na drôte
        entry = _Entry(fx, rev, rev, continuity, (rev, batch.epoch, batch.seq), safe_markets=safe_markets)
        if old is not None and old.tracked_revision is not None and _identical_fixture(old.fixture, fx):
            entry.tracked_revision = old.tracked_revision
        src.entries[fx.id] = entry
        src._mconf_entries.pop(fx.id, None)
        src._changed.pop(fx.id, None)
        src._changed[fx.id] = rev
        if rev > src._last_rev:
            src._last_rev = rev
        self._dirty(src)
        # Tomb po odstránení ostáva aj po opätovnom pridaní: delta ho pošle ako `removed` a čitateľ
        # zápas pridá nanovo (reset spojitosti). Starý producent ho mazal, takže re-add splynul s updatom.
        return fx

    def _index_fixture(self, src: _Source, fx: Fixture, add: bool) -> None:
        ident = self._identity
        if ident is None:
            return
        key = (src.bookmaker, src.source, fx.id)
        if add:
            for bucket in _store_index_keys(src.bookmaker, fx):
                cur = ident.get(bucket)
                if cur is None:
                    ident[bucket] = key
                elif type(cur) is tuple:
                    if cur != key:
                        ident[bucket] = {cur, key}
                else:
                    cur.add(key)
        else:
            for bucket in _store_index_keys(src.bookmaker, fx):
                cur = ident.get(bucket)
                if cur is None:
                    continue
                if type(cur) is tuple:
                    if cur == key:
                        del ident[bucket]
                else:
                    cur.discard(key)
                    n = len(cur)
                    if n == 1:
                        ident[bucket] = next(iter(cur))
                    elif n == 0:
                        del ident[bucket]

    def identity_candidates(self, sport: str, live: bool, start: float, refs, now: float,
                            *, native_ids=(), names=(), window_sec=None) -> list[tuple[str, str, Fixture]]:
        """Natívne hlavičky zo súbehu, externých ID a kópií natívneho ID v iných prúdoch.
        Zámerne bez filtra veku hlavičky: vypršaná hlavička nesmie skryť čerstvý trh ani rozpor
        v externom ID (konzervatívne – viac kandidátov, menej overení)."""
        with self._lock:
            ident = self._identity
            if ident is None:
                return []
            keys = set()
            for key in candidate_index_keys(sport, live, start, refs, native_ids, names, window_sec=window_sec):
                cur = ident.get(key)
                if cur is not None:
                    if type(cur) is tuple:
                        keys.add(cur)
                    else:
                        keys.update(cur)
            usable = {}
            out = []
            for book, source, fid in keys:
                pair = book, source
                src = self._sources[pair]
                if pair not in usable:
                    usable[pair] = self._usable(src, now)[0]
                if usable[pair]:
                    out.append((book, source, src.masked.get(fid, src.entries[fid].fixture)))
            return out

    # ------------------------------------------------------------------ čítanie

    def _usable(self, src: _Source, now: float) -> tuple[bool, tuple[str, ...]]:
        if not src.gap and src.health.usable and (not src.received or now - src.received <= src.health.ttl):
            return True, ()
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
            if not entry.fixture.live and self._identity is not None:
                cur = self._identity.get(("native", bookmaker, fixture_id))
                if cur is not None:
                    if type(cur) is tuple:
                        book, key, fid = cur
                        if self._sources[book, key].entries[fid].fixture.live:
                            return None
                    else:
                        for book, key, fid in cur:
                            if self._sources[book, key].entries[fid].fixture.live:
                                return None
            return src.masked.get(fixture_id, entry.fixture), src.received + src.health.ttl, self._token(src, entry)

    def authoritative_fixture(self, bookmaker: str, source: str, fixture_id: str, now: float, *,
                              market_id: str | None = None) -> tuple[Fixture, float, tuple[str, int, int]] | None:
        """Kópia, ktorú by pre tento zápas vybral export (`bridge._chosen`): spomedzi použiteľných
        prúdov stávkovky vyhrá LIVE a potom novšie potvrdenie; LIVE kópia v nepoužiteľnom prúde
        prematch stav zruší (`live_elsewhere`). Index natívneho ID drží len relevantné prúdy;
        pri zhode použije rovnaký stabilný kľúč ako `bridge._chosen`.
        `fixture()` ostáva surová kópia pre Inspector; toto je autorita pre scanner."""
        with self._lock:
            if self._identity is not None:
                cur = self._identity.get(("native", bookmaker, fixture_id))
                if cur is None:
                    pairs = ()
                elif type(cur) is tuple:
                    pairs = ((cur[0], cur[1]),)
                else:
                    pairs = ((book, name) for book, name, _ in cur)
            else:
                pairs = (pair for pair in self._sources if pair[0] == bookmaker)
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
                fx = src.masked.get(fixture_id, entry.fixture)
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

    def _src_fixtures(self, src: _Source) -> tuple[Fixture, ...]:
        if src._fixtures_ver != src._entries_ver:
            src._fixtures_cache = (tuple(src.masked.get(fid, e.fixture) for fid, e in src.entries.items())
                                   if src.masked else tuple(e.fixture for e in src.entries.values()))
            src._fixtures_ver = src._entries_ver
        return src._fixtures_cache

    def fixtures_by_bookmaker(self) -> list[tuple[str, tuple[Fixture, ...]]]:
        """Ľahký pohľad (stávkovka, n-tica zápasov) pre plánovač brány bez stavania SourceView."""
        with self._lock:
            return [(src.bookmaker, self._src_fixtures(src)) for src in self._sources.values()]

    def find_fixture(self, bookmaker: str, fixture_id: str, now: float | None = None) -> Fixture | None:
        """O(1) vyhľadanie aktuálneho zápasu v použiteľnom prúde stávkovky."""
        with self._lock:
            now = self._clock() if now is None else now
            for (bk, _), src in self._sources.items():
                if bk == bookmaker and self._usable(src, now)[0]:
                    entry = src.entries.get(fixture_id)
                    if entry is not None:
                        return src.masked.get(fixture_id, entry.fixture)
            return None

    def refresh_fixture(self, bookmaker, fid):
        """C4 native observations belong to exactly one PREMATCH source."""
        with self._lock:
            if any(bk == bookmaker and name != "prematch" and fid in src.entries
                   for (bk, name), src in self._sources.items()):
                return None
            return self.find_fixture(bookmaker, fid)

    def entry_fixture(self, bookmaker: str, source: str, fixture_id: str) -> Fixture | None:
        """Aktuálny uložený zápas konkrétneho prúdu bez ohľadu na použiteľnosť (interné zosúladenie)."""
        with self._lock:
            src = self._sources.get((bookmaker, source))
            if src is None:
                return None
            entry = src.entries.get(fixture_id)
            return None if entry is None else entry.fixture

    def track_content(self, bookmaker: str, source: str, fixture_id: str) -> tuple[int, str, int]:
        """Under read_lock, pin the revision until content or confirmation changes.

        A change followed by a restoration must still invalidate the reader.
        Normal store/wire revisions advance even for identical replacements.
        """
        with self._lock:
            entry = self._sources[bookmaker, source].entries[fixture_id]
            if entry.tracked_revision is None:
                entry.tracked_revision = entry.revision
            return entry.tracked_revision

    def source_health(self, bookmaker: str, now: float | None = None) -> tuple[bool, str] | None:
        """Stav použiteľnosti stávkovky bez kopírovania zápasov a počítadiel."""
        with self._lock:
            now = self._clock() if now is None else now
            first_state: str | None = None
            for (bk, _), src in self._sources.items():
                if bk != bookmaker:
                    continue
                usable, _ = self._usable(src, now)
                if usable:
                    return True, "HEALTHY"
                if first_state is None:
                    st = "gap" if src.gap else src.health.state
                    first_state = (st or "STALE").upper()
            if first_state is None:
                return None
            return False, first_state

    def sources(self, bookmaker: str | None = None, now: float | None = None,
                *, fixtures: bool = True) -> list[SourceView]:
        with self._lock:
            now = self._clock() if now is None else now
            out = []
            ident = self._identity is not None
            cid = self.id
            for src in self._sources.values():
                if bookmaker is not None and src.bookmaker != bookmaker:
                    continue
                usable, reasons = self._usable(src, now)
                if fixtures:
                    fx_tuple = self._src_fixtures(src)
                    if ident and usable:
                        ckey = (src.continuity, src._entries_ver)
                        if src._ident_cache_key != ckey:
                            scont = src.continuity
                            src._tokens_cache = {fid: (cid, scont, entry.continuity) for fid, entry in src.entries.items()}
                            src._revisions_cache = {fid: entry.revision for fid, entry in src.entries.items()}
                            src._ident_cache_key = ckey
                        tokens_val, revs_val = src._tokens_cache, src._revisions_cache
                    else:
                        tokens_val = revs_val = None
                else:
                    fx_tuple = ()
                    tokens_val = revs_val = None
                if src._rejects_cache_ver != src._rejects_ver:
                    src._rejects_cache = tuple(src.rejects)
                    src._rejects_cache_ver = src._rejects_ver
                out.append(SourceView(
                    src.bookmaker, src.source, usable, src.health.state if usable or not src.gap else "gap",
                    reasons, now - src.received if src.received else None,
                    fx_tuple, src.coverage, dict(src.counters),
                    src._rejects_cache, src.epoch, src.seq,
                    src.received + src.health.ttl if src.received else None,
                    tokens_val,
                    src.at if src.received else None,
                    revs_val))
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

    def export_cursor(self, bookmaker: str, source: str) -> tuple[str, int] | None:
        """Kurzor, ktorý by teraz niesla dávka z `changes()`; na rozdiel od `cursor()` patrí tomuto store."""
        with self._lock:
            return None if self.cursor(bookmaker, source) is None else (self.id, self._rev)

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
                now: float | None = None, *, market_level: bool = False, coop_health: bool = False,
                coop_pause: int = 0) -> Batch | None:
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
            if coop_health:
                from ..coop.health import generation, project_health
                health = project_health(src.health, usable, ttl, gap=bool(src.gap), pauses=coop_pause)
                if coop_pause == 2 and health.state == "backoff" and generation(health) and src.at > 0:
                    # Rereading the same veto after expiry is not a newer producer
                    # observation. A restored clear is dated by the actual deadline.
                    now = src.at
            else:
                health = Health(usable, src.health.state if usable else "unusable", reasons, ttl)
            if (epoch != self.id or after is None
                    or not src.tomb_floor <= after <= self._rev or after < src.base_rev):
                return Batch(bookmaker, source, self.id, self._rev, SNAPSHOT, now, health,
                             fixtures=self._src_fixtures(src), coverage=src.coverage)
            if after >= src._last_rev:
                return Batch(bookmaker, source, self.id, self._rev, DELTA, now, health, after=after,
                             coverage=src.coverage)
            fixtures, confirmed, market_confirmed, receipts = [], [], [], []
            entries = src.entries
            for fid, max_rev in reversed(src._changed.items()):
                if max_rev <= after:
                    break
                e = entries[fid]
                if e.rev > after or (e.mrev > after and not market_level):
                    fixtures.append(src.masked.get(fid, e.fixture))
                    continue
                if e.receipts:
                    width = len(e.fixture.markets)
                    for position, rev in e.receipts.items():
                        if rev > after:
                            j, i = divmod(position, width)
                            m = e.fixture.markets[i]
                            s = m.selections[j]
                            receipts.append((fid, m.id, s.id, s.price, s.role, selection_stamp(s)))
                if e.crev > after:
                    confirmed.append((fid, e.fixture.confirmed_at))
                if e.mrev > after and e.mconf:
                    moved_mids = []
                    for mid, m_rev in reversed(e.mconf.items()):
                        if m_rev <= after:
                            break
                        moved_mids.append(mid)
                    if moved_mids:
                        if len(moved_mids) <= 4:
                            wanted = set(moved_mids)
                            found_times: dict[str, float] = {}
                            for m in e.fixture.markets:
                                mid_s = m.id if type(m.id) is str else str(m.id)
                                if mid_s in wanted and m.confirmed_at is not None:
                                    found_times[mid_s] = m.confirmed_at
                                    if len(found_times) == len(wanted):
                                        break
                            for mid in reversed(moved_mids):
                                if (at := found_times.get(mid)) is not None:
                                    market_confirmed.append((fid, mid, at))
                        else:
                            times = {m.id if type(m.id) is str else str(m.id): m.confirmed_at for m in e.fixture.markets}
                            for mid in reversed(moved_mids):
                                if (at := times.get(mid)) is not None:
                                    market_confirmed.append((fid, mid, at))
            if len(fixtures) > 1:
                fixtures.reverse()
            if len(confirmed) > 1:
                confirmed.reverse()
            removed = []
            for fid, rev in reversed(src.tombs.items()):
                if rev <= after:
                    break
                removed.append(fid)
            if len(removed) > 1:
                removed.reverse()
            return Batch(bookmaker, source, self.id, self._rev, DELTA, now, health, after=after,
                         fixtures=tuple(fixtures), confirmed=tuple(confirmed),
                         removed=tuple(removed), coverage=src.coverage,
                         market_confirmed=tuple(market_confirmed), selection_confirmed=tuple(receipts))
