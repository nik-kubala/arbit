"""Single writer on proxmox2. The existing per-book scheduler still chooses the work."""
from __future__ import annotations

import math
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from ..ingestion.contract import OPEN, selection_stamp
from ..ingestion.refresh import RefreshCoordinator, STATUS_ERROR, STATUS_REFRESHED, STATUS_TIMEOUT
from ..ingestion.registry import infos
from .markets import Catalogue, PublicFeed, cell_key, fixture_key, market_key
from .schema import number, require, validate

PRIMARY, BACKSTOP = "mac-mini", "proxmox2"
LEASE = 3.0
SEND_WINDOW = .15  # maximum from starting a permit call to transport admission
MAX_LAG_MS = 8000
PRIMARY_ADVANTAGE_MS = 2000


@dataclass
class Lane:
    node: str = ""
    instance: str = ""
    fence: str = ""
    since: float = 0.
    until: float = 0.
    next_send: float = 0.
    first_send: float = math.inf
    paid: int = 0
    grants: deque = field(default_factory=deque)
    health: dict = field(default_factory=dict)
    seq: int = 0
    seed_after: float = 0.
    seed_until: float = 0.

    def preferred(self, now, missing):
        ready = {node: lag for node, (seen, lag, _) in self.health.items()
                 if now - seen < LEASE and lag < MAX_LAG_MS}
        # A cold receiver needs local discovery to classify foreign prices. Hand
        # it the whole book for a bounded turn, still under the same budget.
        if BACKSTOP in ready and missing and (now >= self.seed_after or now < self.seed_until):
            return BACKSTOP
        # A small head start for the primary keeps minor jitter from moving the book.
        return min(ready, key=lambda n: (ready[n] + (PRIMARY_ADVANTAGE_MS if n == BACKSTOP else 0), n),
                   default=None)

    def grant(self, now, tick, cap):
        # Local AdaptiveRate still paces each attempted send. Across owners reserve a
        # full delivery window too: even delayed permits cannot bunch across a handoff.
        while self.grants and self.grants[0] <= tick - 1 - SEND_WINDOW:
            self.grants.popleft()
        if (tick < self.next_send or now + SEND_WINDOW >= self.until
                or len(self.grants) >= max(1, int(cap))):
            return False
        self.grants.append(tick)
        self.next_send = tick + 1 / cap + (SEND_WINDOW if cap < 1 else 0)
        self.first_send = min(self.first_send, now)
        self.paid += 1
        return True


class Authority:
    def __init__(self, state: Path, ceiling: Callable[[str], float | None], *,
                 clock=time.time, monotonic=time.monotonic, can_refresh=None):
        self.state, self.ceiling, self.clock = state, ceiling, clock
        self.can_refresh = can_refresh or ceiling
        self._mono = monotonic
        self._boot, self._origin = monotonic(), clock()
        self._lanes: dict[str, Lane] = {}
        self._lock = threading.RLock()
        self._halted = set()
        self.feed = PublicFeed(clock)
        self.store = self.feed.store
        self._refresh = RefreshCoordinator(clock=clock)
        self.pending = threading.Event()
        self._tickets = {}

    def _active(self, book, now):
        cap = self.ceiling(book)
        elapsed = self._mono() - self._boot
        # Cold drain covers the smallest supported ceiling (.05/s), lease and replay TTL.
        if (elapsed < 21 or abs(now - self._origin - elapsed) > .25
                or book in self._halted or (self.state / (book + ".stop")).exists()
                or not number(cap) or not .05 <= cap <= 100):
            self._revoke(book)
            return None
        return cap

    def _revoke(self, book):
        lane = self._lanes.get(book)
        if lane and lane.until:
            lane.until = 0
            lane.fence = ""
            self.feed.clear(book)

    def _lease(self, lane, node, body, now, cap):
        book = body["book"]
        status, lag, instance = body["status"], body["lag_ms"], body["instance"]
        if status == "stop":
            self._halted.add(book)
            self._revoke(book)
            if not (self.state / (book + ".stop")).exists():
                (self.state / (book + ".stop")).touch(exist_ok=False)
            cap = None
        if not cap:
            return {"fence": None}
        if lane.until > now and node == lane.node and instance != lane.instance:
            return {"fence": None}
        lane.health[node] = now, lag if status == "ready" else MAX_LAG_MS, body["ceiling"]
        missing = book in self.feed.missing
        preferred = lane.preferred(now, missing)
        if lane.until > now and node != lane.node:
            return {"fence": None}
        if lane.health[node][1] >= MAX_LAG_MS or (lane.until <= now and node != preferred):
            return {"fence": None}
        if lane.until <= now:
            if node == BACKSTOP and missing and now >= lane.seed_after:
                lane.seed_after, lane.seed_until = now + 300, now + 10
            self.feed.clear(book)
            lane.node, lane.instance, lane.fence = node, instance, secrets.token_hex(16)
            lane.first_send, lane.since, lane.seq = math.inf, now, 0
        if node == preferred:
            lane.until = now + LEASE
        result = {"fence": lane.fence, "since": lane.since, "until": lane.until, "seq": lane.seq}
        if self.pending.is_set():
            for fence, ticket, _, _, _ in self._tickets.values():
                if fence == lane.fence and ticket["deadline"] > now:
                    result["verify"] = ticket
                    break
        return result

    def call(self, node: str, op: str, body: dict) -> dict:
        require(node in (PRIMARY, BACKSTOP))
        validate(op, body)
        book = body["book"]
        with self._lock:
            now = self.clock()
            lane = self._lanes.setdefault(book, Lane())
            cap = self._active(book, now)
            if op == "lease":
                return self._lease(lane, node, body, now, cap)
            if not (cap and node == lane.node and lane.fence == body["fence"]
                    and lane.since <= now < lane.until and lane.health[node][1] < MAX_LAG_MS):
                return {"ok": False}
            if op == "permit":
                return {"ok": lane.grant(now, self._mono(), min(cap, lane.health[node][2]))}
            if body["seq"] != lane.seq + 1:
                return {"ok": False}
            if op == "withdraw":
                self.feed.withdraw(book, set(body["fixtures"]), now)
                lane.seq += 1
                return {"ok": True}
            ticket_id, rows = body["ticket"], body["rows"]
            if ticket_id:
                job = self._tickets.get(ticket_id)
                if not job or job[0] != lane.fence or len(rows) != 1:
                    return {"ok": False}
                _, target, started, paid, done = job
                row = rows[0]
                if (done.is_set() or now >= target["deadline"] or lane.paid <= paid
                        or row["fixture"] != target["fixture"] or row["market"] != target["market"]
                        or not set(target["selections"]) <= {s["id"] for s in row["cells"]}
                        or min([row["at"], *(s["at"] for s in row["cells"])]) <= started):
                    return {"ok": False}
            ok = self.feed.ingest(book, lane, rows, now)
            if ok and ticket_id:
                done.set()
            return {"ok": ok}

    def catalogue(self, book, fx):
        with self._lock:
            retired = self.feed.templates.setdefault(book, Catalogue()).add(fx)
            self.feed.withdraw(book, retired, self.clock())
            if fx.markets:
                self.feed.missing.discard(book)

    def local_batch(self, book, batch):
        with self._lock:
            retired = self.feed.templates.setdefault(book, Catalogue()).update(batch)
            self.feed.withdraw(book, retired, self.clock())
            if any(fx.markets for fx in batch.fixtures):
                self.feed.missing.discard(book)

    def refresh(self, req):
        """Local C4 boundary. Never send request IDs, reasons or candidate data to a peer."""
        book = next((k for k, info in infos().items() if info.bookmaker == req.bookmaker), None)

        def current():
            # Even the coordinator's fresh-enough shortcut needs a native target.
            with self._lock:
                fx = self.store.find_fixture(req.bookmaker, req.fixture_id)
                templates = self.feed.templates.get(book)
                if fx and templates and fx.start > self.clock() and req.selection_ids:
                    for m in fx.markets:
                        if ((m.id,) == req.market_ids and m.status == OPEN
                                and templates.lookup(fixture_key(fx), market_key(m))[1]):
                            return fx
                return None

        def health():
            with self._lock:
                lane = self._lanes.get(book)
                now = self.clock()
                if (lane and lane.until > now and self._active(book, now)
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
                if len(keys) != len(r.selection_ids):
                    return STATUS_ERROR, None, "unknown_selection"
                lane = self._lanes[book]
                start = self.clock()
                ticket = {"id": secrets.token_hex(16), "fixture": fixture_key(fx), "market": market_key(m),
                          "selections": keys, "deadline": start + r.deadline_ms / 1000}
                done = threading.Event()
                fence = lane.fence
                self._tickets[ticket["id"]] = fence, ticket, start, lane.paid, done
                self.pending.set()
            done.wait(max(0., ticket["deadline"] - self.clock()))
            with self._lock:
                del self._tickets[ticket["id"]]
                if not self._tickets:
                    self.pending.clear()
                if (not done.is_set() or self.clock() >= ticket["deadline"] or
                        fence != lane.fence or not health()[1]):
                    return STATUS_TIMEOUT, None, "unconfirmed"
                updated = current()
                fresh = next((x for x in updated.markets if x.id == m.id), None) if updated else None
                if (not fresh or fresh.status != OPEN or not fresh.confirmed_at or fresh.confirmed_at <= start
                        or fixture_key(updated) != ticket["fixture"] or market_key(fresh) != ticket["market"]
                        or not set(keys) <= {cell_key(s) for s in fresh.selections
                                             if s.offered and (selection_stamp(s) or 0) > start}):
                    return STATUS_ERROR, None, "unconfirmed"
                return STATUS_REFRESHED, updated, None

        return self._refresh.execute(req, get_current=current, get_source_state=health,
                                     perform_refresh=perform)
