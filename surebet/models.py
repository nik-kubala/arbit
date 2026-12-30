"""Dátové modely: zápas, trh, kurz."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from itertools import count
from math import inf as _INF, isfinite as _isfinite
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
# Identita obsahu `_data` jedného natívneho pohľadu (heartbeat `reconfirm`/`retime` ju zdedí);
# natívne signatúry (`incremental._NativeSigMap`) podľa nej preskočia nezmenené časti.
_data_ids = count(1)
_materialize = RLock()


@lru_cache(maxsize=8192)
def _swapped_key(key: str) -> str:
    from .markets import swapped_key
    return swapped_key(key)


@lru_cache(maxsize=8192)
def _swapped_outcome(key: str, outcome: str) -> str:
    from .markets import swapped_outcome
    return swapped_outcome(key, outcome)


@dataclass(frozen=True, slots=True, repr=False)
class _SnapRef:
    """Ľahký interný odkaz na pozíciu kurzu pri hľadaní nad SnapshotMarkets bez alokácie _SnapshotQuote."""
    bookmaker: str
    price: float
    idx: int


def _uniq_sorted(seq: tuple) -> tuple:
    n = len(seq)
    if n <= 1:
        return seq
    first = seq[0]
    for x in seq:
        if x != first:
            return tuple(sorted(set(seq)))
    return (first,)


@dataclass(frozen=True, slots=True, weakref_slot=True, eq=False, repr=False)
class SnapshotMarkets(Mapping):
    """Ceny a ich pôvod sa nemenia po heartbeate. Deadline patrí konkrétnemu pohľadu.

    Každá nová projekcia (aj po vypršaní časti trhov) má vlastné poradové číslo.
    Skupina odkazuje na natívne pohľady v poradí zlúčenia, nikdy nekopíruje Quote.
    Materializácia `_SnapshotQuote` prebieha lenivo po jednotlivých trhoch až pri čítaní.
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
    _meta: tuple | None = None
    _data_id: int = 0
    _view: Mapping | None = field(default=None, init=False)
    _mcache: dict | None = field(default=None, init=False)
    _keys_cache: tuple | None = field(default=None, init=False)
    _swap_rev: dict | None = field(default=None, init=False)
    _flat_cache: tuple | None = field(default=None, init=False)

    @classmethod
    def native(cls, data, deadline, revision, expiries, updates, meta=None):
        rows = MappingProxyType({m: (qs if type(qs) is tuple else tuple(qs)) for m, qs in data.items()})
        return cls._timed(rows, deadline, revision, expiries, updates, meta, next(_data_ids))

    @classmethod
    def _timed(cls, rows, deadline, revision, expiries, updates, meta=None, data_id: int = 0):
        ends = expiries if type(expiries) is tuple else tuple(expiries)
        times = updates if type(updates) is tuple else tuple(updates)
        return cls((next(_projections), revision), (deadline,), _uniq_sorted(ends),
                   _uniq_sorted(times), rows, (), ends, times, meta, data_id)

    def reconfirm(self, deadline, revision, expiries, updates):
        assert self.single and len(updates) == len(expiries) == len(self._slot_updates)
        out = self._timed(self._data, deadline, revision, expiries, updates, self._meta, self._data_id)
        if self._swap_rev is not None:
            object.__setattr__(out, '_swap_rev', self._swap_rev)
        return out

    @property
    def single(self):
        return self._data is not None

    def retime(self, deadline):
        assert self.single
        if self.deadlines == (deadline,):
            return self
        out = SnapshotMarkets(self.revision, (deadline,), self.expiries, self.updates, self._data,
                              (), self._slot_expiries, self._slot_updates, self._meta, self._data_id)
        if self._swap_rev is not None:
            object.__setattr__(out, '_swap_rev', self._swap_rev)
        return out

    def join(self, member, swapped):
        parts = self._parts or ((self, False),)
        return SnapshotMarkets((self.revision, member.revision, swapped), self.deadlines + member.deadlines,
                               self.expiries + member.expiries, self.updates + member.updates,
                               None, parts + ((member, swapped),))

    def join_many(self, additions):
        rev = self.revision
        dls = list(self.deadlines)
        exps = list(self.expiries)
        upds = list(self.updates)
        parts = list(self._parts or ((self, False),))
        for member, swapped in additions:
            rev = (rev, member.revision, swapped)
            dls.extend(member.deadlines)
            exps.extend(member.expiries)
            upds.extend(member.updates)
            parts.append((member, swapped))
        return SnapshotMarkets(rev, tuple(dls), tuple(exps), tuple(upds), None, tuple(parts))

    def collect_book_ages(self, now, counts, ages) -> bool:
        """Diagnostika bez tvorby Quote. Pri premapovaní alebo novom poradí kníh použi zlúčený pohľad."""
        for src, swapped in self._parts:
            if swapped or not src.single:
                return False
            # Prvý výskyt knihy určuje poradie na paneli podľa trhu, nie podľa zdroja.
            book0 = src._meta[0] if src._meta is not None and any(src._data.values()) else next(
                (rows[0][1] for rows in src._data.values() if rows), None)
            if book0 not in counts:
                return False
        for src, _ in self._parts or ((self, False),):
            meta = src._meta
            updates = src._slot_updates
            for rows in src._data.values():
                if not rows:
                    continue
                if meta is not None and len(rows[0]) == 5:
                    book = meta[0]
                    counts[book] = counts.get(book, 0) + len(rows)
                    values = ages.get(book)
                    if values is None:
                        values = ages[book] = []
                    for row in rows:
                        if at := updates[row[2]]:
                            values.append(now - at)
                else:
                    book = rows[0][1]  # natívna projekcia patrí jednej stávkovke
                    counts[book] = counts.get(book, 0) + len(rows)
                    values = ages.get(book)
                    if values is None:
                        values = ages[book] = []
                    for row in rows:
                        if at := updates[row[4]]:
                            values.append(now - at)
        return True

    def diagnostic_parts(self) -> tuple | None:
        """Len celé natívne projekcie. Pri kolízii môže _get_market vynechať časť kurzov."""
        parts = self._parts or ((self, False),)
        for src, swapped in parts:
            if not src.single:
                return None
            if swapped:
                if len(src._swap_map()) != len(src._data):
                    return None
                for key, rows in src._data.items():
                    roles = {r[0] for r in rows}
                    if len({_swapped_outcome(key, o) for o in roles}) != len(roles):
                        return None
        return parts

    def diagnostic_ids(self, individual: set[int]) -> list[int]:
        """Natívne kurzy viditeľné po jednom už musia byť v cache. Nové čítania ju iba dopĺňajú."""
        assert self.single
        shared = []
        if individual and self._mcache:
            shared = [id(q) for outs in tuple(self._mcache.values())
                      for qs in outs.values() for q in qs if id(q) in individual]
        if shared:
            remaining = sum(map(len, self._data.values())) > len(shared)
        else:
            remaining = any(self._data.values())
        if remaining:
            shared.append(id(self))
        return shared

    def diagnostic_books(self, by_market: dict | None = None) -> set[str] | None:
        """Pokrytie bez kurzov. Voliteľne aj podľa kľúča v poradí zlúčenej ponuky."""
        parts = self.diagnostic_parts()
        if parts is None:
            return None
        books = set()
        if by_market is not None:
            by_market.update((key, set()) for key in self)
        for src, swapped in parts:
            for key, rows in src._data.items():
                if not rows:
                    continue
                target = by_market[_swapped_key(key) if swapped else key] if by_market is not None else books
                if src._meta is not None and len(rows[0]) == 5:
                    target.add(src._meta[0])
                else:
                    target.update(row[1] for row in rows)
                if by_market is not None:
                    books.update(target)
        return books

    def diagnostic_items(self, keys, parts):
        """Po jednom trhu v poradí _get_market, bez filtrov cien, veku alebo platnosti."""
        for key in keys:
            outs = {}
            for src, swapped in parts:
                orig = src._swap_map().get(key) if swapped else key
                rows = src._data.get(orig)
                if not rows:
                    continue
                compact = src._meta is not None and len(rows[0]) == 5
                for row in rows:
                    if compact:
                        role, price, slot, _, _ = row
                        book, ref = src._meta[0], src._meta[2]
                    else:
                        role, book, price, _, slot, ref, _, _ = row
                    outcome = _swapped_outcome(orig, role) if swapped else role
                    outs.setdefault(outcome, []).append((book, price, src._slot_updates[slot], ref))
            yield key, outs

    def _keys(self) -> tuple[str, ...]:
        if self.single:
            return tuple(self._data)
        kc = self._keys_cache
        if kc is not None:
            return kc
        seen = {}
        for i, (src, swapped) in enumerate(self._parts):
            if src.single:
                for m, rows in src._data.items():
                    if i and not rows:
                        continue
                    km = _swapped_key(m) if swapped else m
                    if km not in seen:
                        seen[km] = None
            else:
                for m in src._keys():
                    if i and not src._nonempty(m):
                        continue
                    km = _swapped_key(m) if swapped else m
                    if km not in seen:
                        seen[km] = None
        kc = tuple(seen)
        object.__setattr__(self, '_keys_cache', kc)
        return kc

    def _has_key(self, key: str) -> bool:
        if self.single:
            return key in self._data
        return key in self

    def _nonempty(self, key: str) -> bool:
        if self.single:
            return bool(self._data.get(key))
        return bool(self.get(key))

    def _swap_map(self) -> dict:
        sr = self._swap_rev
        if sr is None:
            with _materialize:
                sr = self._swap_rev
                if sr is None:
                    keys = self._data if self.single else self._keys()
                    sr = {_swapped_key(m): m for m in keys}
                    object.__setattr__(self, '_swap_rev', sr)
        return sr

    def _build_single_market(self, key: str) -> MappingProxyType:
        rows = self._data[key]
        dl = self.deadlines[0]
        meta = self._meta
        slot_updates = self._slot_updates
        slot_expiries = self._slot_expiries
        outs: dict = {}
        if meta is not None and rows and len(rows[0]) == 5:
            book, link, fid, src, token = meta
            for role, price, slot, mid, sid in rows:
                at, end = slot_updates[slot], slot_expiries[slot]
                q = _SnapshotQuote(book, price, link, at, fid, end if dl is None or end <= dl else dl,
                                   f"{src}|{mid}|{sid}", token)
                outs.setdefault(role, []).append(q)
        else:
            for role, book, price, link, slot, fid, trace, token in rows:
                at, end = slot_updates[slot], slot_expiries[slot]
                q = _SnapshotQuote(book, price, link, at, fid, end if dl is None or end <= dl else dl,
                                   trace, token)
                outs.setdefault(role, []).append(q)
        return MappingProxyType({o: tuple(qs) for o, qs in outs.items()})

    def _get_market(self, key: str) -> MappingProxyType:
        v = self._view
        if v is not None:
            return v[key]
        mc = self._mcache
        if mc is not None:
            hit = mc.get(key)
            if hit is not None:
                return hit
        with _materialize:
            v = self._view
            if v is not None:
                return v[key]
            mc = self._mcache
            if mc is None:
                mc = {}
                object.__setattr__(self, '_mcache', mc)
            elif key in mc:
                return mc[key]
            if self.single:
                res = self._build_single_market(key)
                mc[key] = res
                return res
            cur = None
            found_any = False
            for i, (src, swapped) in enumerate(self._parts):
                orig_m = src._swap_map().get(key) if swapped else (key if src._has_key(key) else None)
                if orig_m is None or not src._has_key(orig_m):
                    continue
                part_outs = src._get_market(orig_m)
                if not found_any:
                    if i == 0 or part_outs:
                        cur = part_outs if not swapped else MappingProxyType(
                            {_swapped_outcome(orig_m, o): qs for o, qs in part_outs.items()})
                        found_any = True
                elif part_outs:
                    joined = dict(cur)
                    for o, qs in part_outs.items():
                        so = _swapped_outcome(orig_m, o) if swapped else o
                        joined[so] = joined.get(so, ()) + qs
                    cur = MappingProxyType(joined)
            if not found_any:
                raise KeyError(key)
            mc[key] = cur
            return cur

    def _flat_parts(self) -> tuple:
        if self._data is not None:
            return ((self, False),)
        fc = self._flat_cache
        if fc is not None:
            return fc
        parts = self._parts
        all_single = True
        for src, _ in parts:
            if src._data is None:
                all_single = False
                break
        if all_single:
            res = parts
        else:
            flat = []
            def _walk(snap, sw_acc):
                if snap._data is not None:
                    flat.append((snap, sw_acc))
                    return
                for p, psw in snap._parts:
                    _walk(p, psw ^ sw_acc)
            _walk(self, False)
            res = tuple(flat)
        object.__setattr__(self, '_flat_cache', res)
        return res

    def _raw_ceiling_tops(self, key: str, needed: tuple[str, ...] | list[str]) -> list[float] | None:
        """Najvyššia platná cena na každý požadovaný výsledok trhu `key` bez tvorby Quote/MappingProxy."""
        tops: dict[str, float] = {}
        n_needed = len(needed)
        for src, swapped in self._flat_parts():
            orig_m = src._swap_map().get(key) if swapped else (key if key in src._data else None)
            if orig_m is None:
                continue
            rows = src._data.get(orig_m)
            if not rows:
                continue
            if len(rows[0]) == 5:
                for role, price, _, _, _ in rows:
                    if type(price) is float or type(price) is int:
                        if not (1 < price < _INF):
                            continue
                    elif isinstance(price, bool) or not isinstance(price, (int, float)) or not (1 < price < _INF):
                        continue
                    out_role = _swapped_outcome(orig_m, role) if swapped else role
                    prev = tops.get(out_role)
                    if prev is None or price > prev:
                        tops[out_role] = price
            else:
                for role, _, price, _, _, _, _, _ in rows:
                    if type(price) is float or type(price) is int:
                        if not (1 < price < _INF):
                            continue
                    elif isinstance(price, bool) or not isinstance(price, (int, float)) or not (1 < price < _INF):
                        continue
                    out_role = _swapped_outcome(orig_m, role) if swapped else role
                    prev = tops.get(out_role)
                    if prev is None or price > prev:
                        tops[out_role] = price
        out = []
        for o in needed:
            p = tops.get(o, 0.0)
            if p <= 1:
                return None
            out.append(p)
        return out if len(out) == n_needed else None

    def _raw_fresh(self, key: str, max_age_sec, now: float, books_t=None, excl_t=None,
                   book_ok_fn=None) -> dict[str, list[_SnapRef]]:
        """Filtrované _SnapRef odkazy pre trh `key` s presným indexom `idx` zhodným s `self[key][o]`."""
        out: dict[str, list[_SnapRef]] = {}
        idx_map: dict[str, int] = {}
        for src, swapped in self._flat_parts():
            orig_m = src._swap_map().get(key) if swapped else (key if key in src._data else None)
            if orig_m is None:
                continue
            rows = src._data.get(orig_m)
            if not rows:
                continue
            dl = src.deadlines[0]
            slot_updates = src._slot_updates
            slot_expiries = src._slot_expiries
            meta = src._meta
            compact = meta is not None and len(rows[0]) == 5
            default_book = meta[0] if compact else ""
            for row in rows:
                if compact:
                    role, price, slot, _, _ = row
                    book = default_book
                else:
                    role, book, price, _, slot, _, _, _ = row
                out_role = _swapped_outcome(orig_m, role) if swapped else role
                idx = idx_map.get(out_role, 0)
                idx_map[out_role] = idx + 1
                if not ((1 < price < _INF) if (type(price) is float or type(price) is int)
                        else (not isinstance(price, bool) and isinstance(price, (int, float)) and 1 < price < _INF)):
                    continue
                end = slot_expiries[slot]
                exp = end if dl is None or end <= dl else dl
                if exp is not None and now > exp:
                    continue
                if books_t is not None and not book_ok_fn(book, books_t):
                    continue
                if excl_t is not None and book_ok_fn(book, excl_t):
                    continue
                if max_age_sec:
                    at = slot_updates[slot]
                    if not (isinstance(at, (int, float)) and not isinstance(at, bool)
                            and _isfinite(at) and now - at <= max_age_sec):
                        continue
                out.setdefault(out_role, []).append(_SnapRef(book, price, idx))
        return out

    def _has_multi_family(self, family) -> bool:
        first_fam = None
        for src, _ in self._flat_parts():
            meta = src._meta
            if meta is not None:
                if not any(src._data.values()):
                    continue
                f = family(meta[0])
                if first_fam is None:
                    first_fam = f
                elif f != first_fam:
                    return True
            else:
                for rows in src._data.values():
                    if not rows:
                        continue
                    for r in rows:
                        f = family(r[1])
                        if first_fam is None:
                            first_fam = f
                        elif f != first_fam:
                            return True
        return False

    def _has_role(self, key: str, target_role: str) -> bool:
        for src, swapped in self._flat_parts():
            orig_m = src._swap_map().get(key) if swapped else (key if key in src._data else None)
            if orig_m is None:
                continue
            rows = src._data.get(orig_m)
            if not rows:
                continue
            if not swapped:
                for row in rows:
                    if row[0] == target_role:
                        return True
            else:
                for row in rows:
                    if _swapped_outcome(orig_m, row[0]) == target_role:
                        return True
        return False

    def _raw_line_tops(self, keys, up: str, down: str) -> tuple[dict[str, float], dict[str, float]]:
        top_up: dict[str, float] = {}
        top_down: dict[str, float] = {}
        parts = self._flat_parts()
        for k in keys:
            tu = 0.0
            td = 0.0
            for src, swapped in parts:
                orig_k = src._swap_map().get(k) if swapped else (k if k in src._data else None)
                if orig_k is None:
                    continue
                rows = src._data.get(orig_k)
                if not rows:
                    continue
                compact = len(rows[0]) == 5
                for row in rows:
                    role = row[0]
                    price = row[1] if compact else row[2]
                    if type(price) is float or type(price) is int:
                        if not (1 < price < _INF):
                            continue
                    elif isinstance(price, bool) or not isinstance(price, (int, float)) or not (1 < price < _INF):
                        continue
                    out_role = _swapped_outcome(orig_k, role) if swapped else role
                    if out_role == up:
                        if price > tu:
                            tu = price
                    elif out_role == down:
                        if price > td:
                            td = price
            top_up[k] = tu if tu > 0 else 0
            top_down[k] = td if td > 0 else 0
        return top_up, top_down

    def _raw_axis_groups(self, sport: str, axis_dim_fn, leg_interval_fn, markets=None, known_dim=None) -> dict:
        groups: dict = {}
        parts = self._flat_parts()
        iter_mk = (self._data if self._data is not None else self._keys()) if markets is None else markets
        any_swapped = False
        for _, sw in parts:
            if sw:
                any_swapped = True
                break
        if not any_swapped:
            datas = tuple(src._data for src, _ in parts)
            for market in iter_mk:
                dim = known_dim if known_dim is not None else axis_dim_fn(sport, market)
                if dim is None:
                    continue
                tops: dict[str, float] = {}
                for data in datas:
                    rows = data.get(market)
                    if not rows:
                        continue
                    if len(rows[0]) == 5:
                        for role, price, _, _, _ in rows:
                            prev = tops.get(role)
                            if prev is None:
                                tops[role] = 0.0
                                prev = 0.0
                            tp = type(price)
                            if tp is float:
                                if 1.0 < price < _INF and price > prev:
                                    tops[role] = price
                            elif tp is int:
                                if 1 < price and price > prev:
                                    tops[role] = price
                            elif not isinstance(price, bool) and isinstance(price, (int, float)) and 1 < price < _INF and price > prev:
                                tops[role] = price
                    else:
                        for role, _, price, _, _, _, _, _ in rows:
                            prev = tops.get(role)
                            if prev is None:
                                tops[role] = 0.0
                                prev = 0.0
                            tp = type(price)
                            if tp is float:
                                if 1.0 < price < _INF and price > prev:
                                    tops[role] = price
                            elif tp is int:
                                if 1 < price and price > prev:
                                    tops[role] = price
                            elif not isinstance(price, bool) and isinstance(price, (int, float)) and 1 < price < _INF and price > prev:
                                tops[role] = price
                if tops:
                    bucket = groups.get(dim)
                    for o, top in tops.items():
                        if top > 1:
                            iv = leg_interval_fn(market, o)
                            if iv:
                                if bucket is None:
                                    bucket = groups[dim] = []
                                bucket.append((market, o, iv, top))
            return groups
        part_maps = tuple((src._data, sw, src._swap_map() if sw else None) for src, sw in parts)
        for market in iter_mk:
            dim = known_dim if known_dim is not None else axis_dim_fn(sport, market)
            if dim is None:
                continue
            tops = {}
            for data, swapped, smap in part_maps:
                orig_m = smap.get(market) if swapped else market
                if orig_m is None:
                    continue
                rows = data.get(orig_m)
                if not rows:
                    continue
                compact = len(rows[0]) == 5
                for row in rows:
                    role = row[0]
                    out_role = _swapped_outcome(orig_m, role) if swapped else role
                    prev = tops.get(out_role)
                    if prev is None:
                        tops[out_role] = 0.0
                        prev = 0.0
                    price = row[1] if compact else row[2]
                    tp = type(price)
                    if tp is float:
                        if 1.0 < price < _INF and price > prev:
                            tops[out_role] = price
                    elif tp is int:
                        if 1 < price and price > prev:
                            tops[out_role] = price
                    elif not isinstance(price, bool) and isinstance(price, (int, float)) and 1 < price < _INF and price > prev:
                        tops[out_role] = price
            if tops:
                bucket = groups.get(dim)
                for o, top in tops.items():
                    if top > 1:
                        iv = leg_interval_fn(market, o)
                        if iv:
                            if bucket is None:
                                bucket = groups[dim] = []
                            bucket.append((market, o, iv, top))
        return groups

    def _raw_undated_count(self, now: float, books_t=None, excl_t=None, book_ok_fn=None) -> int:
        n = 0
        for src, _ in self._flat_parts():
            slot_updates = src._slot_updates
            # Rýchla cesta: ak všetky sloty majú konečný čas aktualizácie, nič nie je bez veku.
            if all(isinstance(u, (int, float)) and not isinstance(u, bool) and _isfinite(u) for u in slot_updates):
                continue
            dl = src.deadlines[0]
            slot_expiries = src._slot_expiries
            meta = src._meta
            for rows in src._data.values():
                if not rows:
                    continue
                compact = meta is not None and len(rows[0]) == 5
                default_book = meta[0] if compact else ""
                for row in rows:
                    if compact:
                        price, slot = row[1], row[2]
                        book = default_book
                    else:
                        book, price, slot = row[1], row[2], row[4]
                    if excl_t is not None and book_ok_fn(book, excl_t):
                        continue
                    if books_t is not None and not book_ok_fn(book, books_t):
                        continue
                    if not ((1 < price < _INF) if (type(price) is float or type(price) is int)
                            else (not isinstance(price, bool) and isinstance(price, (int, float)) and 1 < price < _INF)):
                        continue
                    end = slot_expiries[slot]
                    exp = end if dl is None or end <= dl else dl
                    if exp is not None and now > exp:
                        continue
                    at = slot_updates[slot]
                    if not (isinstance(at, (int, float)) and not isinstance(at, bool) and _isfinite(at)):
                        n += 1
        return n

    def _raw_outcome_prices(self, key: str) -> dict[str, list[tuple[str, float]]]:
        """Čítanie (bookmaker, valid_price) pre `flipped_books` bez materializácie _SnapshotQuote."""
        out: dict[str, list[tuple[str, float]]] = {}
        for src, swapped in self._flat_parts():
            orig_m = src._swap_map().get(key) if swapped else (key if key in src._data else None)
            if orig_m is None:
                continue
            rows = src._data.get(orig_m)
            if not rows:
                continue
            meta = src._meta
            compact = meta is not None and len(rows[0]) == 5
            default_book = meta[0] if compact else ""
            for row in rows:
                if compact:
                    role, price, _, _, _ = row
                    book = default_book
                else:
                    role, book, price, _, _, _, _, _ = row
                if not ((1 < price < _INF) if (type(price) is float or type(price) is int)
                        else (not isinstance(price, bool) and isinstance(price, (int, float)) and 1 < price < _INF)):
                    continue
                out_role = _swapped_outcome(orig_m, role) if swapped else role
                out.setdefault(out_role, []).append((book, price))
        return out

    def _build(self):
        if self.single:
            return MappingProxyType({k: self._get_market(k) for k in self._data})
        return MappingProxyType({k: self._get_market(k) for k in self._keys()})

    def _read(self):
        # Publikácia vyžaduje `leg.quote is native_quote`, aj pri súbežnom prvom čítaní.
        if self._view is None:
            with _materialize:
                if self._view is None:
                    object.__setattr__(self, '_view', self._build())
        return self._view

    def __contains__(self, key):
        if self._view is not None:
            return key in self._view
        if self.single:
            return key in self._data
        if self._keys_cache is not None:
            return key in self._keys_cache
        for i, (src, swapped) in enumerate(self._parts):
            orig_m = src._swap_map().get(key) if swapped else key
            if orig_m is not None and (src._has_key(orig_m) if i == 0 else src._nonempty(orig_m)):
                return True
        return False

    def __getitem__(self, key):
        return self._get_market(key)

    def get(self, key, default=None):
        v = self._view
        if v is not None:
            return v.get(key, default)
        mc = self._mcache
        if mc is not None:
            hit = mc.get(key)
            if hit is not None:
                return hit
        if key not in self:
            return default
        return self._get_market(key)

    def __iter__(self):
        return iter(self._view if self._view is not None else (self._data if self.single else self._keys()))

    def __len__(self):
        return len(self._view if self._view is not None else (self._data if self.single else self._keys()))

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


@lru_cache(maxsize=16384)
def _canonical_event_id_cached(joined: str) -> str:
    return "ev:" + hashlib.sha1(joined.encode()).hexdigest()[:16]


def canonical_event_id(members: list[str]) -> str:
    """Stabilné ID potvrdenej skupiny: \"ev:\" + 16 znakov sha1 zoradených ID členov (WP1.7).
    Nezávisí od poradia zdrojov ani od toho, ktorá stávkovka skupinu založila."""
    return _canonical_event_id_cached("|".join(sorted(members)))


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
