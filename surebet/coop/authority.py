"""One writer per grant. The existing per-book scheduler still chooses the work."""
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

from ..ingestion.registry import infos
from ..ingestion.transport.http import PaidResponse, PaidStart
from .markets import MAX_AGE, Catalogue, bounds, conflicts, translate
from .schema import identifier, native, number, registered, require, validate
from .stop import StopMarker
from .view import Check, LocalView

PRIMARY, BACKSTOP = "mac-mini", "proxmox2"
LEASE = 3.0
COLD_DRAIN = 21.
SEND_WINDOW = .15  # maximum from starting a permit call to transport admission
MAX_LAG_MS = 8000
PRIMARY_ADVANTAGE_MS = 2000
GRANT_TTL = 31.
MAX_STARTS = 4096


def policy(gate, book):
    decision = getattr(gate, "decision", None)
    return decision(book) if callable(decision) else ("ready", gate(book))


def _target(job):
    ticket = job.ticket
    return (job.book, job.fence, job.started, ticket["id"], ticket["fixture"], ticket["market"],
            tuple(ticket["selections"]), ticket["deadline"])


@dataclass(frozen=True, slots=True, repr=False)
class _Grant:
    # None denotes an in-process exchange on the authority's own clock.
    permit_sent: float | None
    target: tuple | None


@dataclass(frozen=True, slots=True, repr=False)
class _Completion:
    """Transport evidence only. Keep original producer stamps for subsequent binding."""
    admitted_at: float
    started_at: float
    finished_at: float
    payload_hash: str
    delta_min: float
    delta_max: float
    valid_sent: float | None
    received_at: float
    accepted_at: float
    accepted_tick: float


@dataclass(frozen=True, slots=True, repr=False)
class _Binding:
    """Pre-projection commitment from the holder. Does not authorize publication."""
    obs_hash: str
    cov_hash: str
    read_epoch: str
    read_seq: int
    delivery_mode: str


@dataclass(slots=True, repr=False)
class _Admission:
    start: PaidStart
    tick: float
    job: Check | None
    response: PaidResponse | None = None
    closed: bool = False
    rpc: _Grant | None = None
    completion: _Completion | None = None
    binding: _Binding | None = None


@dataclass
class Lane:
    node: str = ""
    instance: str = ""
    fence: str = ""
    local_only: bool = False
    peer: bool = False
    since: float = 0.
    until: float = 0.
    next_send: float = 0.
    first_send: float = math.inf
    peer_anchor: float | None = None
    paid: int = 0
    grants: deque = field(default_factory=deque)
    starts: OrderedDict[str, _Admission] = field(default_factory=OrderedDict)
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

    def preferred(self, now, missing, home=PRIMARY):
        ready = {node: lag for node, (seen, lag, _) in self.health.items()
                 if now - seen < LEASE and lag < MAX_LAG_MS}
        # A cold receiver needs local discovery to classify foreign prices. Hand
        # it the whole book for a bounded turn, still under the same budget.
        if BACKSTOP in ready and missing:
            return BACKSTOP
        # A small head start for the preferred node avoids handoffs on minor jitter.
        return min(ready, key=lambda n: (ready[n] + (PRIMARY_ADVANTAGE_MS if n != home else 0), n),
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
        self._stop_markers = {}
        self._holds = set()
        self._clock_fault = False

    def _held_by(self, book, node):
        if (book, node) not in self._holds:
            try:
                (self.state / f"{book}.{node}.hold").lstat()
            except FileNotFoundError:
                return False
            self._holds.add((book, node))
        return True

    def _held(self, book):
        return any(self._held_by(book, node) for node in (PRIMARY, BACKSTOP))

    def _active(self, book, now, node=None):
        return self._checked_cap(book, now, *policy(self.ceiling, book))

    def _checked_cap(self, book, now, status, cap):
        if self._stop_veto(book, status) or status != "ready":
            cap = None
        elapsed = self._mono() - self._boot
        drift = abs(now - self._origin - elapsed) > .25
        if drift and not self._clock_fault:
            logging.getLogger(__name__).warning("coop: clock_drift")
        self._clock_fault = drift
        # Cold drain covers the smallest supported ceiling (.05/s), lease and replay TTL.
        if (elapsed < COLD_DRAIN or drift or not number(cap) or not .05 <= cap <= 100 or self._held(book)):
            self._revoke(book)
            return None
        return cap

    def _revoke(self, book):
        lane = self._lanes.get(book)
        if lane and lane.until:
            self._cancel(lane.fence)
            lane.starts.clear()
            lane.until = 0
            lane.fence = ""
            self.feed.clear(book)

    def _stop_marker(self, book):
        if book not in self._stop_markers:
            self._stop_markers[book] = StopMarker(self.state, book)
        return self._stop_markers[book]

    def _stop_veto(self, book, status):
        if status != "stop" and book not in self._halted:
            veto = self._stop_marker(book).status()
            if veto != "stop":
                return veto
        self._stop_book(book)
        return "stop"

    def _stop_book(self, book):
        self._halted.add(book)
        self._revoke(book)
        self._stop_marker(book).persist(self._mono())

    def _veto(self, book, node, status):
        if status == "stop" or book in self._halted:
            self._stop_book(book)
        elif status == "hold":
            # A reported veto survives a disconnect and an authority restart.
            # Only the reporting node can attest its own inputs again.
            self._holds.add((book, node))
            self._revoke(book)
            path = self.state / f"{book}.{node}.hold"
            if not path.exists():
                path.touch(exist_ok=False)
        elif status == "ready" and (book, node) in self._holds:
            (self.state / f"{book}.{node}.hold").unlink(missing_ok=True)
            self._holds.remove((book, node))
            return True
        return False

    def _may_refresh(self, book, node):
        return self.can_refresh(book)

    def _preferred(self, book, lane, now, missing):
        return lane.preferred(now, missing)

    def _grant(self, book, lane, now, cap):
        return lane.grant(now, self._mono(), cap)

    def _lease(self, lane, node, body, now, cap, *, peer=False):
        book = body["book"]
        status, lag, instance = body["status"], body["lag_ms"], body["instance"]
        if self._veto(book, node, status):
            cap = self._active(book, now, node)
        if not cap or status in ("stop", "hold"):
            return {"fence": None}
        if lane.until > now and node == lane.node and (instance != lane.instance or peer != lane.peer):
            return {"fence": None}
        lane.health[node] = now, lag if status == "ready" else MAX_LAG_MS, body["ceiling"]
        missing = lane.needs_turn(now, self.feed.templates.get(book))
        preferred = self._preferred(book, lane, now, missing)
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
            # Only direct in-process callers can acquire an unversioned lease.
            # Channel validates the v3 envelope before reaching this API.
            lane.local_only = native(book) and "handled" not in body
            lane.peer = peer
            lane.first_send, lane.since, lane.seq = math.inf, now, 0
            lane.starts.clear()
            lane.peer_anchor = None
            lane.history.clear()
            lane.history_size = lane.data_until = 0
        if node == preferred:
            lane.until = now + LEASE
        if "handled" in body:
            lane.local_only = False
        result = {"fence": lane.fence, "since": lane.since, "until": lane.until, "seq": lane.seq}
        if native(book) and not lane.local_only:
            result["verify"] = None
        if self.pending.is_set():
            # Only the current owner gets this far. An attempted native check
            # remains eligible to deliver proof, but must not block other jobs.
            previous = self._tickets.get(body.get("handled"))
            if previous and previous.book == book and previous.fence == lane.fence:
                previous.attempted = True
            for check in self._tickets.values():
                if (check.book == book and check.fence == lane.fence and not check.attempted
                        and check.ticket["deadline"] > now
                        and not (check.done and check.done.is_set())):
                    result["verify"] = dict(check.ticket, selections=list(check.ticket["selections"]))
                    break
        return result

    def _holder(self, node, book, instance, fence, now):
        lane = self._lanes.get(book)
        cap = self._active(book, now, node)
        if (cap and lane and lane.since <= now < lane.until
                and (lane.node, lane.instance, lane.fence) == (node, instance, fence)
                and lane.health[node][1] < MAX_LAG_MS):
            return lane, min(cap, lane.health[node][2])
        return None, None

    def _pending_check(self, book, lane, ticket, now, *, issued=False):
        job = self._tickets.get(ticket)
        if (job and job.book == book and job.fence == lane.fence and job.ticket["id"] == ticket
                and not job.closed and (issued or not job.attempted)
                and not (job.done and job.done.is_set()) and self.can_refresh(book)
                and job.started < now < job.ticket["deadline"]):
            return job
        return None

    def begin(self, node, book, instance, fence, ticket=None, *, rpc=False, peer_sent=None):
        """One native admission ledger for local starts and authenticated grants."""
        if (node not in (PRIMARY, BACKSTOP) or not registered(book) or infos()[book].collector_mode != "native"
                or not identifier(instance) or not identifier(fence) or ticket is not None and not identifier(ticket)):
            return None
        with self._lock:
            now = self.clock()
            lane, cap = self._holder(node, book, instance, fence, now)
            if not lane or lane.peer != (peer_sent is not None) or (not rpc and not lane.local_only):
                return None
            job = self._pending_check(book, lane, ticket, now) if ticket else None
            if ticket and not job:
                return None
            tick = self._mono()
            while lane.starts and next(iter(lane.starts.values())).tick <= tick - GRANT_TTL:
                lane.starts.popitem(last=False)
            if rpc and job and any(e.job is job and not e.closed for e in lane.starts.values()):
                return None
            gid = secrets.token_hex(16)
            if gid in lane.starts or len(lane.starts) >= MAX_STARTS:
                return None
            grant = _Grant(peer_sent, _target(job) if job else None) if rpc else None
            # Sample the actual grant after the gate checks. A slow gate cannot
            # extend the lease or a verification deadline.
            now, tick = self.clock(), self._mono()
            if (not lane.since <= now < lane.until or job and not job.started < now < job.ticket["deadline"]
                    or abs((now - self._origin) - (tick - self._boot)) > .25
                    or peer_sent is not None and (not rpc or node != PRIMARY or not number(peer_sent)
                                                  or abs(now - peer_sent) > .5)):
                return None
            if not self._grant(book, lane, now, cap):
                return None
            start = PaidStart(gid, book, node, instance, fence, "verify" if ticket else "collect", ticket, now, now)
            lane.starts[gid] = _Admission(start, tick, job, rpc=grant)
            return start

    def _admission(self, start, now):
        if not isinstance(start, PaidStart) or not registered(start.book) or not identifier(start.id):
            return None
        lane, _ = self._holder(start.node, start.book, start.instance, start.fence, now)
        entry = lane.starts.get(start.id) if lane else None
        if (not entry or entry.rpc is not None or entry.start is not start or entry.closed
                or not (start.at <= now and 0 <= self._mono() - entry.tick < GRANT_TTL)
                or entry.job and self._pending_check(start.book, lane, start.ticket, now) is not entry.job):
            return None
        return entry

    def complete(self, response):
        """Register only the successful transport's original local completion at valid()."""
        if not isinstance(response, PaidResponse) or response.outcome != "ok":
            return False
        with self._lock:
            now = self.clock()
            entry = self._admission(response.start, now)
            if (not entry or entry.response is not None
                    or not number(response.started_at) or not number(response.finished_at)
                    or not entry.start.at <= response.started_at <= response.finished_at <= now
                    or response.started_at - entry.start.at >= SEND_WINDOW):
                return False
            entry.response = response
            return True

    def consume_response(self, response, ticket):
        """Consume the exact completed start, never an equivalent price, time or copied ID."""
        if not isinstance(response, PaidResponse):
            return False
        with self._lock:
            entry = self._admission(response.start, self.clock())
            if not entry or entry.response is not response:
                return False
            if entry.job:
                if (not ticket or not isinstance(ticket.get("selections"), (tuple, list))
                        or dict(ticket, selections=list(ticket["selections"])) != entry.job.ticket):
                    return False
            elif ticket is not None:
                return False
            if not self.consume(response.start):
                return False
            if entry.job:
                entry.job.closed = True
            return True

    def consume(self, start):
        """Retire only this admission. Keep its ID until expiry; the ticket stays pending."""
        with self._lock:
            entry = self._admission(start, self.clock())
            if not entry:
                return False
            entry.closed = True
            return True

    @staticmethod
    def _completion_bounds(entry, body, sent, received, tick):
        granted = entry.start.granted_at
        admitted, started, finished = body["admitted_at"], body["started_at"], body["finished_at"]
        elapsed = tick - entry.tick
        if (not admitted <= started < admitted + SEND_WINDOW or finished < started
                or not 0 <= elapsed < GRANT_TTL or not granted <= received < granted + GRANT_TTL
                or abs(elapsed - (received - granted)) > .25):
            return None

        permit_sent = entry.rpc.permit_sent
        if permit_sent is None:
            # A direct call shares the authority clock, regardless of the role.
            if sent is not None or admitted < granted:
                return None
            lower = upper = 0.
        else:
            # S_p and S_v are authenticated sends. E_p is the worker's actual
            # admission. R_p is the grant; R_v precedes waiting for our lock.
            if (sent is None or not permit_sent <= admitted <= started < permit_sent + SEND_WINDOW
                    or finished > sent or abs(received - sent) > .5):
                return None
            lower = granted - admitted
            upper = min(granted - permit_sent, received - sent)
            if (not -.5 <= lower <= upper <= .5 or upper - lower > .5
                    or max(abs(lower), abs(upper)) + (admitted - permit_sent) > .5
                    or abs(elapsed - (sent - admitted)) > .25 + (upper - lower)):
                return None

        if (started + lower < granted or started + upper >= granted + SEND_WINDOW
                or finished + upper > received):
            return None
        return lower, upper

    def _rpc_entry(self, node, body, sent):
        book, instance, fence = body["book"], body["instance"], body["fence"]
        lane, _ = self._holder(node, book, instance, fence, self.clock())
        if not lane or lane.local_only or lane.peer != (sent is not None):
            return None, None
        entry = lane.starts.get(body["grant_id"])
        if not entry or not entry.rpc or entry.closed:
            return None, None
        start = entry.start
        if ((start.book, start.node, start.instance, start.fence, start.id)
                != (book, node, instance, fence, body["grant_id"])
                or (entry.rpc.permit_sent is None) != (sent is None)):
            return None, None
        return lane, entry

    def _rpc_deadline(self, lane, entry, received, earliest_start):
        start = entry.start
        if start.purpose == "verify":
            job = self._pending_check(start.book, lane, start.ticket, received, issued=True)
            if (not job or job is not entry.job or _target(job) != entry.rpc.target
                    or start.granted_at <= job.started or earliest_start <= job.started):
                return None
            return min(lane.until, job.ticket["deadline"])
        if start.purpose == "collect" and start.ticket is None and entry.job is None and entry.rpc.target is None:
            return lane.until
        return None

    def _complete_rpc(self, node, body, sent, receipt):
        """One completion per issued RPC grant. Never spend, publish or acknowledge a ticket here."""
        received, tick = receipt
        lane, entry = self._rpc_entry(node, body, sent)
        if not entry or entry.completion is not None:
            return False
        start = entry.start

        # A matched attempt with invalid evidence burns this grant. Keep its ID
        # in the bounded ledger, including after a 404, to exclude replay.
        entry.closed = True
        interval = self._completion_bounds(entry, body, sent, received, tick)
        if interval is None:
            return False
        lower, upper = interval
        deadline = self._rpc_deadline(lane, entry, received, body["started_at"] + lower)
        if deadline is None:
            return False
        now, current_tick = self.clock(), self._mono()
        if (not received <= now < deadline or body["finished_at"] + upper >= deadline
                or not tick <= current_tick < entry.tick + GRANT_TTL or now >= start.granted_at + GRANT_TTL
                or abs((now - self._origin) - (current_tick - self._boot)) > .25):
            return False
        if body["outcome"] == "ok":
            # Market TTL is unavailable until ingestion; the global age limit
            # already rules out a delayed completion at its oldest possible time.
            if not 0 <= now - (body["finished_at"] + lower) < MAX_AGE:
                return False
            entry.completion = _Completion(body["admitted_at"], body["started_at"], body["finished_at"],
                                           body["payload_hash"], lower, upper, sent, received, now, current_tick)
            entry.closed = False  # Still requires a separate binding and verified ingestion.
        return True

    def _bind_rpc(self, node, body, sent, receipt):
        """Latch once under the grant lock. Only the producer can attest the original decode."""
        received, tick = receipt
        lane, entry = self._rpc_entry(node, body, sent)
        if not entry or entry.binding is not None or entry.completion is None:
            return False
        done = entry.completion
        if (received < done.accepted_at or tick < done.accepted_tick
                or type(body["delivery_mode"]) is not str
                or done.payload_hash in (body["obs_hash"], body["cov_hash"])):
            return False
        if sent is not None and (sent < done.valid_sent or abs(received - sent) > .5
                                 or sent + done.delta_max < done.accepted_at
                                 or sent + done.delta_min > received):
            return False
        deadline = self._rpc_deadline(lane, entry, received, done.started_at + done.delta_min)
        if deadline is None:
            return False

        # A batch may cover several grants. Only the original observation is
        # exclusive, even across books. Reuse the bounded ledgers for replay protection.
        binding = _Binding(body["obs_hash"], body["cov_hash"], body["read_epoch"],
                           body["read_seq"], body["delivery_mode"])
        if any(other.binding is not None and other.binding.obs_hash == binding.obs_hash
               and other.tick > tick - GRANT_TTL
               for owner in self._lanes.values() for other in owner.starts.values()):
            return False

        now, current_tick = self.clock(), self._mono()
        granted = entry.start.granted_at
        if (not received <= now < min(deadline, granted + GRANT_TTL)
                or not tick <= current_tick < entry.tick + GRANT_TTL
                or abs((now - self._origin) - (current_tick - self._boot)) > .25
                or abs((now - granted) - (current_tick - entry.tick)) > .25
                or not 0 <= now - (done.finished_at + done.delta_min) < MAX_AGE
                or done.finished_at + done.delta_max > done.received_at):
            return False
        entry.binding = binding
        return True

    def call(self, node: str, op: str, body: dict, *, peer_anchor=None, peer_offset=None, peer_sent=None) -> dict:
        require(node in (PRIMARY, BACKSTOP))
        require(type(body) is dict and registered(body.get("book")))
        if op in ("valid", "bind"):
            body = body.copy()  # Snapshot the scalar envelope before waiting on the ledger.
        book = body["book"]
        peer = peer_sent is not None
        require(not peer or (node == PRIMARY and native(book) and number(peer_sent) and peer_anchor is None))
        receipt = (self.clock(), self._mono()) if op in ("valid", "bind") and native(book) else None
        with self._lock:
            current = self._lanes.get(book)
            local = not peer and peer_anchor is None and (op == "lease" or (current is not None and current.local_only))
            validate(op, body, local=local)
            now = self.clock()
            for key, check in tuple(self._tickets.items()):
                if check.done is None and check.ticket["deadline"] <= now:
                    self._remove(key)
            lane = self._lanes.setdefault(book, Lane())
            if native(book) and op in ("permit", "valid", "bind", "ingest") and "instance" in body:
                require(peer_anchor is None)
                if op == "permit":
                    start = self.begin(node, book, body["instance"], body["fence"], body["ticket"],
                                       rpc=True, peer_sent=peer_sent)
                    if start:
                        lane.local_only = False
                    return {"ok": start is not None, "grant_id": start.id if start else None,
                            "granted_at": start.at if start else None}
                if op == "valid":
                    if body["grant_id"] is not None:
                        return {"ok": self._complete_rpc(node, body, peer_sent, receipt)}
                    holder, _ = self._holder(node, book, body["instance"], body["fence"], now)
                    return {"ok": holder is not None and holder.peer == peer}
                if op == "bind":
                    return {"ok": self._bind_rpc(node, body, peer_sent, receipt)}
                # Native ingest still requires projection validation and store readback.
                return {"ok": False}
            cap = self._active(book, now, node)
            if op == "lease":
                return self._lease(lane, node, body, now, cap, peer=peer)
            active = (cap and lane.since <= now < lane.until and lane.health[lane.node][1] < MAX_LAG_MS)
            if op == "pull":
                if node == PRIMARY and active and now < lane.data_until:
                    return lane.pull(body)
                return {"fence": None}
            if not active or lane.fence != body["fence"]:
                return {"ok": False}
            if op == "verify":
                ticket = body["ticket"]
                if (node != PRIMARY or not self._may_refresh(book, node) or now >= lane.data_until
                        or not now < ticket["deadline"] <= now + 30.5 or len(self._tickets) >= 32
                        or ticket["id"] in self._tickets
                        or not self.feed.observed(book, ticket["fixture"], ticket["market"])):
                    return {"ok": False}
                frozen = dict(ticket, selections=list(ticket["selections"]))
                self._tickets[ticket["id"]] = Check(lane.fence, frozen, now, lane.paid, None, book=book)
                self.pending.set()
                return {"ok": True}
            if node != lane.node:
                return {"ok": False}
            if op == "permit":
                return {"ok": self._grant(book, lane, now, min(cap, lane.health[node][2]))}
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
                # A faster Mac can gain time over a long lease. A subsequent
                # signed round trip may only age evidence, never rejuvenate it.
                origin, target = peer_anchor, lane.first_send
                if peer_offset is not None and peer_offset > peer_anchor - lane.first_send:
                    origin, target = peer_offset, 0.
                rows = [translate(r, origin, target) for r in rows]
            if ticket_id:
                # Only a CDP ticket can be confirmed using this row interface.
                if infos()[book].collector_mode != "cdp":
                    return {"ok": False}
                job = self._tickets.get(ticket_id)
                if not job or job.fence != lane.fence or len(rows) != 1 or not self._may_refresh(book, node):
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
    def __init__(self, ceiling, call, *, clock=time.time, can_refresh=None, lock=None):
        super().__init__(ceiling, clock, can_refresh)
        if lock is not None:
            self._lock = lock
        self.call = call
        self._readers = {}
        self._generation = {}

    def invalidate(self, book=None):
        with self._lock:
            for key, lane in self._lanes.items():
                if book is None or book == key:
                    self._generation[key] = self._generation.get(key, 0) + 1
                    self._cancel(lane.fence)
                    lane.missing.clear()
                    lane.seed_until = 0.
                    self._reset(key, lane)

    def needs_turn(self, book):
        with self._lock:
            lane = self._lanes.get(book)
            return bool(lane and lane.needs_turn(self.clock(), self.feed.templates.get(book)))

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
                with self._lock:
                    generation = self._generation.get(book, 0)
                    body = {"book": book, "fence": lane.fence or None, "after": lane.seq}
                reply = self.call("pull", body) if self.ceiling(book) else {"fence": None}
            except Exception:
                with self._lock:
                    self._reset(book, lane)
                raise
            # Keep the exported store and pull cursor atomic for local readers.
            with self._lock, self.store.read_lock():
                try:
                    if generation == self._generation.get(book, 0):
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
            if reply["owner"] == BACKSTOP:
                lane.discover(rows, catalogue, now)
            elif lane.missing and not lane.seed_until:
                lane.start_turn(now)
        lane.fence, lane.seq = staged.fence, reply["seq"]
        lane.first_send, lane.until = staged.first_send, staged.until
        for ticket, row in proofs.items():
            job = self._tickets.get(ticket)
            key = row["fixture"], row["market"]
            if (job and job.fence == lane.fence and key == (job.ticket["fixture"], job.ticket["market"])
                    and key[1] not in superseded.get(key[0], ())):
                job.finish(row)
