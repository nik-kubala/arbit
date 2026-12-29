"""Project only public price evidence. Meaning and identity come from a local producer."""
from __future__ import annotations

import hashlib
import json
from collections import OrderedDict
from dataclasses import astuple, replace

from ..ingestion.contract import (
    OPEN, SUSPENDED, Batch, Fixture, Health, Market, Selection, bad_markets,
    fixture_problems, is_srl_fixture, market_confirmed_at, market_min_multiple, selection_min_multiple, selection_stamp,
)
from ..ingestion.refresh import offer_digest
from ..ingestion.registry import infos
from ..ingestion.store import APPLIED, OddsStore
from .schema import check_row, number, require

SOURCE = "prematch"
MAX_AGE = 15.


def _key(*parts):
    return hashlib.blake2s(json.dumps(parts, separators=(",", ":"), allow_nan=False).encode(),
                           digest_size=16).hexdigest()


def fixture_key(fx):
    return _key(fx.id, float(fx.start), fx.sport_raw, fx.sport, fx.competition_id, fx.competition,
                fx.home, fx.away, fx.participant_ids, sorted(fx.refs.items()),
                astuple(fx.squad) if fx.squad else None)


def market_key(m):
    return _key(m.id, m.type_id, m.name, astuple(m.semantics) if m.semantics else None,
                market_min_multiple(m), sorted((s.id, s.role, selection_min_multiple(s))
                                               for s in m.selections))


def cell_key(s):
    return _key(s.id, s.role)


def bounds(row):
    times = [row["at"], *(c["at"] for c in row["cells"])]
    return min(times), max(times)


def translate(row, origin, target):
    """Translate evidence clocks only. Kickoff is an absolute event identity."""
    def at(item):
        return target + (item["at"] - origin)

    translated = dict(row, at=at(row), cells=[dict(c, at=at(c)) for c in row["cells"]])
    check_row(translated)
    return translated


def conflicts(local, row):
    if local is None:
        return False
    if (local.confirmed_at or 0) > row["at"]:
        return True
    by_id = {c["id"]: c for c in row["cells"]}
    for s in local.selections:
        c, stamp = by_id.get(cell_key(s)), selection_stamp(s)
        if c and stamp and (stamp > c["at"] or (stamp == c["at"] and s.price != c["price"])):
            return True
    return False


def project(fx: Fixture, m: Market) -> dict:
    require(fx.live is False and not fx.identity_conflict and not is_srl_fixture(fx) and number(fx.start))
    require(not fx.extra.get("reschedule_pending"))
    at, provenance = market_confirmed_at(fx, m, strict=True)
    require(number(at) and at > 0)
    opened = fx.status == m.status == OPEN and all(s.offered for s in m.selections)
    cells = [{"id": cell_key(s), "price": s.price, "at": selection_stamp(s)}
             for s in m.selections] if opened else []
    if provenance != "market":
        # A complete Tipos pass can omit the market clock. A header or
        # individually retained sibling price is never a full new round.
        require(fx.complete is True and number(m.observed_at) and number(fx.observed_at)
                and m.observed_at == fx.observed_at > 0
                and cells and all(c["at"] == at for c in cells))
        if fx.declared_markets is not None:
            require(type(fx.declared_markets) is int
                    and fx.declared_markets == len(fx.markets) == len({x.id for x in fx.markets}))
    row = {"fixture": fixture_key(fx), "market": market_key(m), "start": fx.start,
           "at": at, "ttl": min(300., fx.max_age, m.max_age or fx.max_age),
           "open": opened, "cells": cells}
    check_row(row)
    return row


def coverage_hash(fx, receipt, *, target=None):
    """Commit public coverage of one decoded response; None when it cannot be expressed.

    Only cells stamped by this response count. Values merged from another response stay out,
    even with an identical price. The same call over a stored fixture checks the applied write.
    """
    scope, markets = receipt.scope, {m.id: m for m in fx.markets}
    if scope is None or fx.start is None or len(markets) != len(fx.markets):
        return None
    rows = []
    for mid, mode, _ in scope.markets:
        if target not in (None, mid):
            continue
        if (m := markets.get(mid)) is None:
            return None
        cells = []
        at, provenance = market_confirmed_at(fx, m, strict=True)
        if mode in ("full", "partial"):
            if at != receipt.at:
                return None
            for s in m.selections:
                if selection_stamp(s) == at:
                    cells.append({"id": cell_key(s), "prior_id": None, "state": "open" if s.offered else "suspended",
                                  "at": at if s.offered else None, "offer_hash": offer_digest(m, s),
                                  "provenance": "selection" if s.offered else "none"})
        elif mode == "closed" and at != receipt.at:
            return None
        rows.append({"market": market_key(m), "prior_market": None, "state": mode,
                     "at": None if mode == "retained" else at, "cells": sorted(cells, key=lambda c: c["id"]),
                     "provenance": ("none" if mode == "retained" else
                                    "market" if provenance == "market" else "tipos_full")})
    if target is not None and not rows:
        return None
    coverage = [{"fixture": fixture_key(fx), "source_complete": scope.complete,
                 "projected_scope": "full_fixture" if target is None else "target_only",
                 "markets": sorted(rows, key=lambda m: m["market"])}]
    return hashlib.sha256(json.dumps(coverage, sort_keys=True, allow_nan=False,
                                     separators=(",", ":")).encode()).hexdigest()


class Catalogue:
    """Bounded local native templates, never populated from peer data."""
    def __init__(self):
        self._by_key = OrderedDict()
        self._native = {}

    def add(self, fx):
        retired = set()
        prior = self._native.get(fx.id)
        old = self._by_key[prior][1] if prior else {}
        self.remove(fx.id)
        if (fx.live is not False or fx.status != OPEN or fx.identity_conflict or is_srl_fixture(fx)
                or fx.extra.get("reschedule_pending") or not fx.start
                or fixture_problems(fx) or bad_markets(fx)):
            return {prior} if prior else retired
        key = fixture_key(fx)
        markets = {market_key(m): m for m in fx.markets
                   if m.status == OPEN and all(s.offered for s in m.selections)}
        if prior and (prior != key or old.keys() - markets.keys()):
            retired.add(prior)
        self._by_key[key] = fx, markets
        self._native[fx.id] = key
        if len(self._native) > 20000:
            dropped, (prior_fx, _) = self._by_key.popitem(last=False)
            self._native.pop(prior_fx.id)
            retired.add(dropped)
        return retired

    def remove(self, fid):
        if key := self._native.pop(fid, None):
            self._by_key.pop(key)
            return key

    def update(self, batch):
        removed = set(batch.removed)
        if batch.kind == "snapshot":
            removed.update(self._native.keys() - {fx.id for fx in batch.fixtures})
        retired = {key for fid in removed if (key := self.remove(fid))}
        for fx in batch.fixtures:
            retired.update(self.add(fx))
        return retired

    def lookup(self, fid, mid):
        fx, markets = self._by_key.get(fid, (None, {}))
        return fx, markets.get(mid)


def _materialize(row, catalogue):
    fid, mid = row["fixture"], row["market"]
    fx, m = catalogue.lookup(fid, mid)
    at = min([row["at"], *(c["at"] for c in row["cells"])])
    if m is None:
        # A foreign row alone must never create a classified proposition.
        fx = Fixture(fid, "", "", at, row["ttl"], start=row["start"], complete=False)
        m = Market(mid, "", (), note="unclassified")
        cells = tuple(Selection(c["id"], "", c["price"], extra={"confirmed_at": c["at"]})
                      for c in row["cells"])
    else:
        require(fx.start == row["start"])
        prices = {c["id"]: c for c in row["cells"]}
        require(not row["open"] or prices.keys() == {cell_key(s) for s in m.selections})
        cells = tuple(replace(s, price=prices[cell_key(s)]["price"], status=OPEN,
                              extra={"confirmed_at": prices[cell_key(s)]["at"],
                                     "min_multiple": selection_min_multiple(s)})
                      for s in m.selections) if row["open"] else ()
    market = replace(m, status=OPEN if row["open"] else SUSPENDED, selections=cells,
                     confirmed_at=at, observed_at=at, source_ts=None, transport="coop",
                     max_age=min(MAX_AGE, fx.max_age, m.max_age or fx.max_age, row["ttl"]))
    return fx, market


class PublicFeed:
    def __init__(self, clock):
        self.store = OddsStore(clock=clock)
        self.templates = {}
        self._seen = {}
        self._active = {}

    def clear(self, book):
        self.store.drop_source(infos()[book].bookmaker, SOURCE)
        self._seen.pop(book, None)
        self._active.pop(book, None)

    def observed(self, book, fixture, market):
        return (fixture, market) in self._seen.get(book, {})

    def withdraw(self, book, keys, now, superseded=()):
        """Invalidate both classified and unresolved copies, preserving replay and TTL fences."""
        active = self._active.get(book)
        if not active or not (keys or superseded):
            return
        name = infos()[book].bookmaker
        removed, changed = [], []
        for fid, (_, digest) in active.items():
            if digest in keys:
                removed.append(fid)
            elif digest in superseded:
                fx = self.store.entry_fixture(name, SOURCE, fid)
                if fx:
                    keep = tuple(m for m in fx.markets if market_key(m) not in superseded[digest])
                    if not keep:
                        removed.append(fid)
                    elif len(keep) < len(fx.markets):
                        changed.append(replace(fx, markets=keep, confirmed_at=max(m.confirmed_at for m in keep)))
        if not removed and not changed:
            return
        source, = self.store.sources(name, now, fixtures=False)
        left = source.deadline - now
        health = Health(True, "connected", ttl=left) if source.usable and left > 0 else Health(False, "stale")
        batch = Batch(name, SOURCE, source.epoch, source.seq + 1, "delta", now, health,
                      after=source.seq, removed=tuple(removed), fixtures=tuple(changed))
        require(self.store.apply(batch).status == APPLIED)
        for fid in removed:
            active.pop(fid)

    def ingest(self, book, lane, rows, now):
        name = infos()[book].bookmaker
        catalogue = self.templates.setdefault(book, Catalogue())
        seen = self._seen.setdefault(book, {})
        active = self._active.setdefault(book, OrderedDict())
        changes, stamps, digests = {}, {}, {}
        for row in rows:
            key = row["fixture"], row["market"]
            require(key not in stamps and row["start"] > now)
            oldest, newest = bounds(row)
            require(lane.first_send <= oldest and newest <= now)
            require(now - oldest < min(MAX_AGE, row["ttl"]))
            # A partial cell update cannot advance its siblings. Conservatively wait
            # for a full new round before replacing this exact market.
            if oldest <= seen.get(key, 0):
                return False
            _, local = catalogue.lookup(*key)
            if conflicts(local, row):
                return False
            stamps[key] = newest
            fx, market = _materialize(row, catalogue)
            digests[fx.id] = key[0]
            old = changes.get(fx.id) or self.store.entry_fixture(name, SOURCE, fx.id)
            markets = {}
            if old and fixture_key(old) == fixture_key(fx):
                markets = {m.id: m for m in old.markets if now - m.confirmed_at < m.max_age}
            markets[market.id] = market
            changes[fx.id] = replace(fx, markets=tuple(markets.values()), complete=False,
                                     confirmed_at=max(m.confirmed_at for m in markets.values()),
                                     observed_at=now, source_ts=None, extra={**fx.extra, "header_only_confirm": True})
        if len(seen) + len(stamps) > 250000:
            seen = self._seen[book] = {k: at for k, at in seen.items() if now - at <= MAX_AGE}
            require(len(seen) + len(stamps) <= 250000)
        expired = []
        while active and next(iter(active.values()))[0] <= now - MAX_AGE:
            fid, _ = active.popitem(last=False)
            expired.append(fid)
        require(len(active) + len(changes) <= 20000)
        # Local template invalidations can also advance the store between two peer uploads.
        cursor = self.store.cursor(name, SOURCE)
        after = cursor[1] if cursor else None
        batch = Batch(name, SOURCE, lane.fence, (after or 0) + 1, "delta" if cursor else "snapshot",
                      now, Health(True, "connected", ttl=lane.until - now),
                      after=after, fixtures=tuple(changes.values()), removed=tuple(expired))
        require(self.store.apply(batch).status == APPLIED)
        for fid in changes:
            active[fid] = now, digests[fid]
            active.move_to_end(fid)
        seen.update(stamps)
        return True
