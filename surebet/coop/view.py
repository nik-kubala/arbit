"""Local Scanner boundary shared by the authority and the read-only mirror."""
from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass, replace

from ..ingestion.contract import OPEN, selection_stamp
from ..ingestion.refresh import RefreshCoordinator, RefreshResult, STATUS_ERROR, STATUS_REFRESHED, STATUS_TIMEOUT, unproven
from ..ingestion.registry import infos
from .markets import MAX_AGE, Catalogue, PublicFeed, _materialize, bounds, cell_key, fixture_key, market_key


@dataclass
class Check:
    fence: str
    ticket: dict
    started: float
    paid: int
    done: threading.Event | None  # Remote checks have no waiting thread on the authority.
    proof: dict | None = None
    attempted: bool = False
    closed: bool = False
    book: str | None = None

    def finish(self, row):
        if self.done and not self.done.is_set():
            self.proof = row
            self.done.set()


class LocalView:
    def __init__(self, ceiling, clock, can_refresh):
        self.ceiling, self.clock = ceiling, clock
        self.can_refresh = can_refresh or ceiling
        self._lanes = {}
        self._lock = threading.RLock()
        self.feed = PublicFeed(clock)
        self.store = self.feed.store
        self._refresh = RefreshCoordinator(clock=clock)
        self.pending = threading.Event()
        self._tickets: dict[str, Check] = {}

    def catalogue(self, book, fx):
        with self._lock:
            retired = self.feed.templates.setdefault(book, Catalogue()).add(fx)
            self.feed.withdraw(book, retired, self.clock())

    def local_batch(self, book, batch):
        with self._lock:
            retired = self.feed.templates.setdefault(book, Catalogue()).update(batch)
            self.feed.withdraw(book, retired, self.clock())

    def _remove(self, key):
        del self._tickets[key]
        if not self._tickets:
            self.pending.clear()

    def _cancel(self, fence):
        for key, check in tuple(self._tickets.items()):
            if check.fence == fence:
                if check.done is None:
                    self._remove(key)
                else:
                    check.done.set()  # refresh owns removal and checks the fence under the lock

    def _submit(self, book, check):
        self.pending.set()
        return True

    def _prepare(self, book):
        """Only remote views need a round trip before the fresh-enough shortcut."""

    def refresh(self, req):
        """Local C4 boundary. Never send request IDs, reasons or candidate data to a peer."""
        budget = req.deadline_ms / 1000
        deadline, end = self.clock() + budget, time.monotonic() + budget
        book = next((k for k, info in infos().items() if info.bookmaker == req.bookmaker), None)
        if book:
            self._prepare(book)

        def remaining():
            return max(0., min(deadline - self.clock(), end - time.monotonic()))

        def current():
            # Even the coordinator's fresh-enough shortcut needs a native target.
            with self._lock:
                fx = self.store.find_fixture(req.bookmaker, req.fixture_id)
                templates = self.feed.templates.get(book)
                if fx and templates and fx.start > self.clock() and req.selection_ids:
                    for m in fx.markets:
                        if ((m.id,) == req.market_ids and m.status == OPEN and m.semantics
                                and templates.lookup(fixture_key(fx), market_key(m))[1]):
                            return fx
                return None

        def health():
            with self._lock:
                lane = self._lanes.get(book)
                now = self.clock()
                if (remaining() and lane and lane.until > now and self._active(book, now)
                        and self.can_refresh(book) and current()):
                    return "HEALTHY", True
                return "UNAVAILABLE", False

        def perform(r):
            with self._lock:
                fx = current()
                m = next((m for m in fx.markets if (m.id,) == r.market_ids), None) if fx else None
                if not m or not r.selection_ids or len(self._tickets) >= 32:
                    return STATUS_ERROR, None, "unsupported_target"
                keys = [cell_key(s) for s in m.selections if s.id in r.selection_ids]
                if len(keys) != len(r.selection_ids) or len(keys) > 64:
                    return STATUS_ERROR, None, "unknown_selection"
                if infos()[book].collector_mode != "cdp":
                    # coop/2 cannot carry a bound native proof. Do not spend a detail on it.
                    return unproven(r, "missing_native_receipt")
                lane = self._lanes[book]
                start = self.clock()
                left = remaining()
                if not left:
                    return None
                ticket = {"id": secrets.token_hex(16), "fixture": fixture_key(fx), "market": market_key(m),
                          "selections": keys, "deadline": min(deadline, start + left)}
                done = threading.Event()
                check = Check(lane.fence, ticket, start, lane.paid, done, book=book)
                self._tickets[ticket["id"]] = check
            try:
                if self._submit(book, check):
                    done.wait(remaining())
            finally:
                with self._lock:
                    self._remove(ticket["id"])
            with self._lock:
                if (not done.is_set() or self.clock() >= ticket["deadline"] or
                        check.fence != self._lanes[book].fence or not health()[1]):
                    return STATUS_TIMEOUT, None, "unconfirmed"
                updated = current()
                fresh = next((x for x in updated.markets if x.id == m.id), None) if updated else None
                if (not fresh or fresh.status != OPEN or not fresh.confirmed_at or fresh.confirmed_at <= start
                        or fixture_key(updated) != ticket["fixture"] or market_key(fresh) != ticket["market"]
                        or not set(keys) <= {cell_key(s) for s in fresh.selections
                                             if s.offered and (selection_stamp(s) or 0) > start}):
                    return STATUS_ERROR, None, "unconfirmed"
                # Another ticket or bulk update may have won the store in the
                # meantime. Never issue its prices or timestamps on this receipt.
                proof = check.proof
                if (not proof or (proof["fixture"], proof["market"]) != (ticket["fixture"], ticket["market"])
                        or not proof["open"] or bounds(proof)[0] <= start):
                    return STATUS_ERROR, None, "unconfirmed"
                _, exact = _materialize(proof, self.feed.templates[book])
                offered = {cell_key(s): s.price for s in fresh.selections if s.offered}
                if (self.clock() - exact.confirmed_at >= min(MAX_AGE, exact.max_age)
                        or any(offered.get(c["id"]) != c["price"] for c in proof["cells"] if c["id"] in keys)
                        or not set(keys) <= {c["id"] for c in proof["cells"]}):
                    return STATUS_ERROR, None, "superseded"
                return STATUS_REFRESHED, replace(updated, markets=(exact,), confirmed_at=exact.confirmed_at), None

        result = self._refresh.execute(req, get_current=current, get_source_state=health,
                                       perform_refresh=perform, wait_inflight=lambda event: event.wait(remaining()))
        if not remaining():
            return RefreshResult(req.request_id, req.candidate_id, req.bookmaker, req.fixture_id,
                                 STATUS_TIMEOUT, error="deadline_exceeded")
        if result.ok and infos()[book].collector_mode != "cdp":
            # The fresh-enough shortcut also needs the original paid collection.
            return unproven(req, "missing_native_receipt")
        return result
