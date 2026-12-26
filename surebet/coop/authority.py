"""Single writer on proxmox2. The existing per-book scheduler still chooses the work."""
from __future__ import annotations

import json
import logging
import math
import secrets
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .markets import MAX_AGE, Catalogue, bounds, conflicts, translate
from .schema import number, registered, require, validate
from .view import Check, LocalView

PRIMARY, BACKSTOP = "mac-mini", "proxmox2"
LEASE = 3.0
SEND_WINDOW = .15  # maximum from starting a permit call to transport admission
MAX_LAG_MS = 8000
PRIMARY_ADVANTAGE_MS = 2000


def policy(gate, book):
    decision = getattr(gate, "decision", None)
    return decision(book) if callable(decision) else ("ready", gate(book))


@dataclass
class Lane:
    node: str = ""
    instance: str = ""
    fence: str = ""
    since: float = 0.
    until: float = 0.
    next_send: float = 0.
    first_send: float = math.inf
    peer_anchor: float | None = None
    paid: int = 0
    grants: deque = field(default_factory=deque)
    health: dict = field(default_factory=dict)
    seq: int = 0
    missing: dict = field(default_factory=dict)
    retry: OrderedDict = field(default_factory=OrderedDict)
    seed_until: float = 0.
    history: deque = field(default_factory=deque)
    history_size: int = 0
    data_until: float = 0.

    def record(self, body):
        # A contiguous suffix that always fits in one authenticated reply. Only
        # accepted changes enter it; heartbeats/withdrawals cannot extend data TTL.
        change = {k: v for k, v in body.items() if k not in ("book", "fence")}
        raw = json.dumps(change, separators=(",", ":"), allow_nan=False).encode()
        self.history.append((self.seq, raw))
        self.history_size += len(raw)
        while self.history_size > 120 * 1024 or len(self.history) > 128:
            self.history_size -= len(self.history.popleft()[1])
        if "rows" in change:
            self.data_until = self.until

    def pull(self, body):
        after = body["after"] if body["fence"] == self.fence else 0
        require(after <= self.seq)
        return {"fence": self.fence, "since": self.peer_anchor or self.first_send, "until": self.data_until,
                "owner": self.node,
                "seq": self.seq, "changes": [json.loads(raw) for seq, raw in self.history if seq > after]}

    def discover(self, rows, catalogue, now):
        for row in rows:
            key = row["fixture"], row["market"]
            if not row["open"] or catalogue.lookup(*key)[1]:
                self.missing.pop(key, None)
            elif now >= self.retry.get(key, 0.) and len(self.missing) < 4096:
                self.missing[key] = min(row["start"], row["at"] + min(MAX_AGE, row["ttl"]))

    def needs_turn(self, now, catalogue):
        for key, deadline in tuple(self.missing.items()):
            if now >= deadline or catalogue.lookup(*key)[1]:
                del self.missing[key]
        if self.seed_until and now >= self.seed_until:
            self.missing.clear()
            self.seed_until = 0.
        return bool(self.missing)

    def start_turn(self, now):
        self.seed_until = now + 10
        for key in self.missing:
            self.retry[key] = now + 300
            self.retry.move_to_end(key)
        while len(self.retry) > 20000:
            self.retry.popitem(last=False)

    def preferred(self, now, missing):
        ready = {node: lag for node, (seen, lag, _) in self.health.items()
                 if now - seen < LEASE and lag < MAX_LAG_MS}
        # A cold receiver needs local discovery to classify foreign prices. Hand
        # it the whole book for a bounded turn, still under the same budget.
        if BACKSTOP in ready and missing:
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


class Authority(LocalView):
    def __init__(self, state: Path, ceiling: Callable[[str], float | None], *,
                 clock=time.time, monotonic=time.monotonic, can_refresh=None):
        super().__init__(ceiling, clock, can_refresh)
        self.state = state
        self._mono = monotonic
        self._boot, self._origin = monotonic(), clock()
        self._halted = set()
        self._holds = set()
        self._clock_fault = False

    def _held(self, book):
        for node in (PRIMARY, BACKSTOP):
            if (book, node) in self._holds:
                return True
            try:
                (self.state / f"{book}.{node}.hold").lstat()
                self._holds.add((book, node))
                return True
            except FileNotFoundError:
                pass
        return False

    def _active(self, book, now):
        status, cap = policy(self.ceiling, book)
        if status == "stop":
            self._stop_book(book)
        if status != "ready":
            cap = None
        elapsed = self._mono() - self._boot
        drift = abs(now - self._origin - elapsed) > .25
        if drift and not self._clock_fault:
            logging.getLogger(__name__).warning("coop: clock_drift")
        self._clock_fault = drift
        # Cold drain covers the smallest supported ceiling (.05/s), lease and replay TTL.
        if (elapsed < 21 or drift
                or book in self._halted or (self.state / (book + ".stop")).exists() or self._held(book)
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

    def _stop_book(self, book):
        self._halted.add(book)
        self._revoke(book)
        path = self.state / (book + ".stop")
        if not path.exists():
            path.touch(exist_ok=False)

    def _lease(self, lane, node, body, now, cap):
        book = body["book"]
        status, lag, instance = body["status"], body["lag_ms"], body["instance"]
        if status == "stop":
            self._stop_book(book)
            cap = None
        elif status == "hold":
            # A reported veto survives a disconnect and an authority restart.
            # Only the reporting node can attest its own inputs again.
            self._holds.add((book, node))
            self._revoke(book)
            path = self.state / f"{book}.{node}.hold"
            if not path.exists():
                path.touch(exist_ok=False)
            cap = None
        elif status == "ready" and (book, node) in self._holds:
            (self.state / f"{book}.{node}.hold").unlink(missing_ok=True)
            self._holds.remove((book, node))
            cap = self._active(book, now)
        if not cap:
            return {"fence": None}
        if lane.until > now and node == lane.node and instance != lane.instance:
            return {"fence": None}
        lane.health[node] = now, lag if status == "ready" else MAX_LAG_MS, body["ceiling"]
        missing = lane.needs_turn(now, self.feed.templates.get(book))
        preferred = lane.preferred(now, missing)
        if lane.until > now and node != lane.node:
            return {"fence": None}
        if lane.health[node][1] >= MAX_LAG_MS or (lane.until <= now and node != preferred):
            return {"fence": None}
        if lane.until <= now:
            if node == BACKSTOP and missing:
                lane.start_turn(now)
            else:
                lane.seed_until = 0.
            self.feed.clear(book)
            lane.node, lane.instance, lane.fence = node, instance, secrets.token_hex(16)
            lane.first_send, lane.since, lane.seq = math.inf, now, 0
            lane.peer_anchor = None
            lane.history.clear()
            lane.history_size = lane.data_until = 0
        if node == preferred:
            lane.until = now + LEASE
        result = {"fence": lane.fence, "since": lane.since, "until": lane.until, "seq": lane.seq}
        if self.pending.is_set():
            # Only the current owner gets this far. An attempted native check
            # remains eligible to deliver proof, but must not block other jobs.
            previous = self._tickets.get(body.get("handled"))
            if previous and previous.fence == lane.fence:
                previous.attempted = True
            for check in self._tickets.values():
                if (check.fence == lane.fence and not check.attempted and check.ticket["deadline"] > now
                        and not (check.done and check.done.is_set())):
                    result["verify"] = check.ticket
                    break
        return result

    def call(self, node: str, op: str, body: dict, *, peer_anchor=None) -> dict:
        require(node in (PRIMARY, BACKSTOP))
        validate(op, body)
        book = body["book"]
        with self._lock:
            now = self.clock()
            for key, check in tuple(self._tickets.items()):
                if check.done is None and check.ticket["deadline"] <= now:
                    self._remove(key)
            lane = self._lanes.setdefault(book, Lane())
            cap = self._active(book, now)
            if op == "lease":
                return self._lease(lane, node, body, now, cap)
            active = (cap and lane.since <= now < lane.until and lane.health[lane.node][1] < MAX_LAG_MS)
            if op == "pull":
                if node == PRIMARY and active and now < lane.data_until:
                    return lane.pull(body)
                return {"fence": None}
            if not active or lane.fence != body["fence"]:
                return {"ok": False}
            if op == "verify":
                ticket = body["ticket"]
                if (node != PRIMARY or not self.can_refresh(book) or now >= lane.data_until
                        or not now < ticket["deadline"] <= now + 30.5 or len(self._tickets) >= 32
                        or ticket["id"] in self._tickets
                        or not self.feed.observed(book, ticket["fixture"], ticket["market"])):
                    return {"ok": False}
                self._tickets[ticket["id"]] = Check(lane.fence, ticket, now, lane.paid, None)
                self.pending.set()
                return {"ok": True}
            if node != lane.node:
                return {"ok": False}
            if op == "permit":
                return {"ok": lane.grant(now, self._mono(), min(cap, lane.health[node][2]))}
            if op == "valid":
                return {"ok": True}
            if body["seq"] != lane.seq + 1:
                return {"ok": False}
            if op == "withdraw":
                keys = set(body["fixtures"])
                self.feed.withdraw(book, keys, now)
                lane.missing = {k: v for k, v in lane.missing.items() if k[0] not in keys}
                lane.seq += 1
                lane.record(body)
                return {"ok": True}
            ticket_id, rows = body["ticket"], body["rows"]
            if peer_anchor is not None:
                # The first paid reply can only arrive AFTER the grant. Anchoring
                # its local receipt to that grant rounds down by the return delay.
                require(node == PRIMARY and number(peer_anchor) and abs(peer_anchor - lane.first_send) <= .5)
                require(lane.peer_anchor in (None, peer_anchor))
                require(all(bounds(r)[0] >= peer_anchor for r in rows))
                rows = [translate(r, peer_anchor, lane.first_send) for r in rows]
            if ticket_id:
                job = self._tickets.get(ticket_id)
                if not job or job.fence != lane.fence or len(rows) != 1 or not self.can_refresh(book):
                    return {"ok": False}
                target = job.ticket
                row = rows[0]
                if ((job.done and job.done.is_set()) or now >= target["deadline"] or lane.paid <= job.paid
                        or row["fixture"] != target["fixture"] or row["market"] != target["market"]
                        or not set(target["selections"]) <= {s["id"] for s in row["cells"]}
                        or min([row["at"], *(s["at"] for s in row["cells"])]) <= job.started):
                    return {"ok": False}
            ok = self.feed.ingest(book, lane, rows, now)
            if ok:
                lane.peer_anchor = peer_anchor
                lane.seq += 1
                # Journal the producer's exact stamps for its own local mirror.
                lane.record(body)
            if ok and node == PRIMARY:
                lane.discover(rows, self.feed.templates[book], now)
            if ok and ticket_id:
                if job.done is None:
                    self._remove(ticket_id)
                else:
                    job.finish(row)
            return {"ok": ok}


class Mirror(LocalView):
    """The Mac can read accepted evidence and request a check. It cannot grant work."""
    def __init__(self, ceiling, call, *, clock=time.time, can_refresh=None):
        super().__init__(ceiling, clock, can_refresh)
        self.call = call
        self._readers = {}

    def _active(self, book, now):
        return self.ceiling(book)

    def _submit(self, book, check):
        body = {"book": book, "fence": check.fence, "ticket": check.ticket}
        try:
            return self.call("verify", body)["ok"] is True
        except (ValueError, OSError):
            return False

    def _prepare(self, book):
        try:
            self.sync(book)
        except (ValueError, OSError):
            pass  # sync already invalidated the local copy

    def sync(self, book):
        require(registered(book))
        with self._lock:
            reader = self._readers.setdefault(book, threading.Lock())
            lane = self._lanes.setdefault(book, Lane())
        with reader:
            try:
                body = {"book": book, "fence": lane.fence or None, "after": lane.seq}
                reply = self.call("pull", body) if self.ceiling(book) else {"fence": None}
            except Exception:
                with self._lock:
                    self._reset(book, lane)
                raise
            # Keep the exported store and pull cursor atomic for local readers.
            with self._lock, self.store.read_lock():
                try:
                    self._apply(book, lane, reply)
                except Exception:
                    self._reset(book, lane)
                    raise

    def _reset(self, book, lane):
        lane.fence, lane.seq, lane.until, lane.first_send = "", 0, 0., math.inf
        self.feed.clear(book)

    def _apply(self, book, lane, reply):
        now = self.clock()
        if not reply["fence"] or not self.ceiling(book):
            self._reset(book, lane)
            return
        require(reply["since"] <= now < reply["until"] <= now + LEASE + .5)
        changes = reply["changes"]
        after = reply["seq"] - len(changes)
        same = lane.fence == reply["fence"]
        require(not same or after >= lane.seq)
        if not same or after != lane.seq:
            self.feed.clear(book)  # gap: never merge a truncated suffix with old odds
        staged = Lane(fence=reply["fence"], first_send=reply["since"], until=reply["until"])
        latest, retired, proofs = {}, set(), {}
        for change in changes:
            if "fixtures" in change:
                retired.update(change["fixtures"])
                latest = {k: v for k, v in latest.items() if k[0] not in change["fixtures"]}
                proofs = {k: v for k, v in proofs.items() if v["fixture"] not in change["fixtures"]}
            else:
                for row in change["rows"]:
                    latest[row["fixture"], row["market"]] = row
                    if ticket := change["ticket"]:
                        require(len(change["rows"]) == 1 and ticket not in proofs)
                        proofs[ticket] = row
        rows, superseded = [], {}
        catalogue = self.feed.templates.setdefault(book, Catalogue())
        for key, row in latest.items():
            oldest, newest = bounds(row)
            require(staged.first_send <= oldest and newest <= now)
            if (row["start"] <= now or now - oldest >= min(MAX_AGE, row["ttl"])
                    or conflicts(catalogue.lookup(*key)[1], row)):
                superseded.setdefault(key[0], set()).add(key[1])
            else:
                rows.append(row)
        self.feed.withdraw(book, retired, now, superseded)
        if rows:
            require(self.feed.ingest(book, staged, rows, now))
        lane.fence, lane.seq = staged.fence, reply["seq"]
        lane.first_send, lane.until = staged.first_send, staged.until
        for ticket, row in proofs.items():
            job = self._tickets.get(ticket)
            key = row["fixture"], row["market"]
            if (job and job.fence == lane.fence and key == (job.ticket["fixture"], job.ticket["market"])
                    and key[1] not in superseded.get(key[0], ())):
                job.finish(row)
