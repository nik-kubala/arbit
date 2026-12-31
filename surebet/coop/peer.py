"""Opt-in coop/3. Local writers share a budget, never account or execution state."""
from __future__ import annotations

import json
import logging
import secrets
import sys
import time

from .authority import Authority, BACKSTOP, COLD_DRAIN, Mirror, PRIMARY, SEND_WINDOW, policy
from .schema import MAX_PAUSE, check_hello, check_pause, number, registered, require, validate


# A challenge is timed from issue on the backstop. The Mac promises silence
# from *before* sending its answer, even when the answer's receipt is lost.
CHALLENGE_TTL = .8
SESSION_TTL = 2.
SKEW = .5
SLOT = .75
CLOCK_WINDOW = 60.
MAX_DRIFT = .25


def _continuous():
    # Separate from the uptime clock used to charge grants. On Darwin,
    # CLOCK_MONOTONIC includes sleep, mach_absolute_time (Python monotonic) does not.
    clock_id = time.CLOCK_MONOTONIC if sys.platform == "darwin" else getattr(time, "CLOCK_BOOTTIME", None)
    if clock_id is not None:
        return time.clock_gettime(clock_id)


def _gap(limit):
    return max(1., 1 / limit) + SEND_WINDOW


def _width(limit):
    return _gap(limit) + 2 * SKEW + SLOT


def _denied(op):
    return {"fence": None} if op in ("lease", "pull") else {"ok": False}


class Peer(Authority):
    """Local permission endpoint on either host. Only the Mac initiates VPN RPCs.

    While joined, both workers use one writer (the backstop). Otherwise
    each writer can spend only its own non-transferable share, including
    during a one-way partition. No timeout grants the entire budget.
    """
    def __init__(self, node, limits, state, ceiling, *, rpc=None, clock=time.time,
                 monotonic=time.monotonic, can_refresh=None, continuous=None):
        require(node in (PRIMARY, BACKSTOP) and (node == PRIMARY) == callable(rpc))
        require(type(limits) is dict and 1 <= len(limits) <= 16)
        require(all(registered(k) and number(v) and .05 <= v <= 100 for k, v in limits.items()))
        super().__init__(state, ceiling, clock=clock, monotonic=monotonic, can_refresh=can_refresh)
        self.node, self.rpc = node, rpc
        self.limits = {k: float(limits[k]) for k in sorted(limits)}
        self._pauses = {}
        for book in self.limits:
            for owner in (PRIMARY, BACKSTOP):
                try:
                    seconds = json.loads((state / f"{book}.{owner}.pause").read_bytes())
                except FileNotFoundError:
                    continue
                check_pause(dict(book=book, seconds=seconds))
                # Restart cannot establish how much time elapsed. Wait in full.
                self._pauses[book, owner] = self._boot + seconds, seconds
        self._homes = {k: (BACKSTOP if i % 3 == 1 else PRIMARY) for i, k in enumerate(self.limits)}
        self._instance = secrets.token_hex(16)
        self._challenge = self._remote = self._partner = self._session = None
        self._issued = self._expires = self._joined = 0.
        self._silent_until = self._boot + SESSION_TTL
        self._drain_until = 0.
        self._unsafe_clock = False
        self._continuous = continuous or (_continuous if monotonic is time.monotonic else lambda: None)
        self._sample = self._window = (self._boot, self._origin, self._continuous())
        self._seed = set()
        self._marker = state / "coop3.pair"
        self._paired_once = self._marker.exists()
        self._epoch = self._origin - self._boot
        self._slot_epoch = None
        if self._paired_once:
            host, prior, epoch = json.loads(self._marker.read_bytes())
            require(host == node and prior == self.limits and (epoch in (None, "integer") or number(epoch)))
            self._unsafe_clock = epoch is None
            if not number(epoch):
                self._drain_until = self._boot + COLD_DRAIN
            elif abs(epoch - self._epoch) <= MAX_DRIFT:
                self._slot_epoch = epoch
        self.view = self
        if node == PRIMARY:
            # A change of writer must also fence the cursor, C4 and the export.
            self.view = Mirror(ceiling, self.local, clock=clock, can_refresh=can_refresh, lock=self._lock)

    def _switch(self, session, tick, *, force=False):
        if self._session == session and not force:
            return
        self._session, self._joined = session, tick
        self._seed.clear()
        for book, lane in self._lanes.items():
            self._revoke(book)
            lane.health.clear()
            lane.missing.clear()
            # Keep next_send and the rolling window, including abandoned permits.
        if self.view is not self:
            self.view.invalidate()

    def _revoke(self, book):
        super()._revoke(book)
        if self.view is not self:
            self.view.invalidate(book)

    def _save_epoch(self, epoch):
        tmp = self._marker.with_suffix(".tmp")
        tmp.write_text(json.dumps([self.node, self.limits, epoch]))
        tmp.replace(self._marker)
        self._slot_epoch = epoch if number(epoch) else None
        self._paired_once = True

    def _tick(self):
        tick, wall, elapsed = sample = self._mono(), self.clock(), self._continuous()
        require(number(tick) and number(wall) and (elapsed is None or number(elapsed)))
        self._epoch = wall - tick
        last, previous, continuous = self._sample
        # Compare adjacent samples as well as a bounded baseline: never absorb
        # a step on a window boundary, never integrate ordinary slew since boot.
        if (tick < last or any(abs((wall - w) - (tick - t)) > MAX_DRIFT
                              for t, w, _ in (self._sample, self._window))):
            slept = (tick >= last and elapsed is not None and continuous is not None
                     and elapsed - continuous > tick - last + MAX_DRIFT
                     and abs((wall - previous) - (elapsed - continuous)) <= MAX_DRIFT)
            anchored = self._slot_epoch is not None and abs(previous - last - self._slot_epoch) <= MAX_DRIFT
            trusted = slept and anchored and not self._unsafe_clock
            # A bounded wall step leaves the monotonic accounting intact.
            # Lose UTC slots even across restart; do not upgrade a prior fault.
            integer_only = (tick >= last and anchored and not self._unsafe_clock
                            and abs(self._epoch - self._slot_epoch) <= SKEW
                            and abs((wall - previous) - (tick - last)) <= SKEW)
            self._unsafe_clock = True
            self._switch(None, tick, force=True)
            self._challenge = self._remote = self._partner = None
            self._instance = secrets.token_hex(16)
            self._expires = self._issued = 0.
            self._boot = tick
            self._drain_until = tick + COLD_DRAIN
            self._silent_until = tick + SESSION_TTL
            self._slot_epoch = None
            if self._paired_once:
                self._save_epoch(self._epoch if trusted else "integer" if integer_only else None)
            self._unsafe_clock = not (trusted or integer_only)
            self._window = sample
            logging.getLogger(__name__).warning("coop: clock_drift")
        elif tick - self._window[0] >= CLOCK_WINDOW:
            self._window = sample
        self._sample = sample
        # Authority's elapsed/cold-drain check still uses the original boot
        # tick, but its wall reference follows the same bounded baseline.
        self._origin = self._window[1] - (self._window[0] - self._boot)
        if tick >= self._expires:
            self._switch(None, tick)
        return tick

    def _status(self, book):
        status, cap = policy(self.ceiling, book)
        if status == "stop" or book in self._halted or (self.state / (book + ".stop")).exists():
            self._stop_book(book)
            return "stop"
        if (status not in ("ready", "unapproved") or not number(cap) or not self.limits[book] <= cap <= 100
                or self._held_by(book, self.node) or (self.state / f"{book}.backoff").exists()):
            return "hold"
        if status == "unapproved":
            self._offline(book, self.node)
            return "offline"
        return "ready"

    def _offline(self, book, node):
        lane = self._lanes.get(book)
        if lane:
            lane.health.pop(node, None)
            if lane.node == node:
                self._revoke(book)
        if self.view is not self and node == self.node:
            self.view.invalidate(book)

    def _pause(self, book, owner, seconds):
        until = self._mono() + seconds
        prior, stored = self._pauses.get((book, owner), (0., 0.))
        if until <= prior:
            return
        self._revoke(book)
        if seconds > stored:
            path = self.state / f"{book}.{owner}.pause"
            tmp = path.with_suffix(".pause.tmp")
            try:
                tmp.write_text(json.dumps(seconds))
                tmp.replace(path)
            except OSError:
                # The supervisor retries failed tasks. Never let the next
                # heartbeat issue a new lease after a failed safety write.
                self._stop_book(book)
                raise
        self._pauses[book, owner] = until, max(stored, seconds)

    def _remaining(self, book, owner):
        pause = self._pauses.get((book, owner))
        if not pause:
            return 0.
        left = pause[0] - self._mono()
        if left > 0:
            return min(MAX_PAUSE, left)
        (self.state / f"{book}.{owner}.pause").unlink(missing_ok=True)
        del self._pauses[book, owner]
        return 0.

    def _held(self, book):
        return super()._held(book) or any(self._remaining(book, owner) for owner in (PRIMARY, BACKSTOP))

    def _states(self):
        states = {}
        for book, limit in self.limits.items():
            row = states[book] = dict(status=self._status(book), limit=limit)
            # Never echo the partner's timer back and prolong it indefinitely.
            if left := self._remaining(book, self.node):
                row["pause"] = left
            if self.node == PRIMARY:
                row["seed"] = self.view.needs_turn(book)
        return states

    def _reconcile(self, states, confirmed):
        other = BACKSTOP if self.node == PRIMARY else PRIMARY
        matches = {k: row["limit"] for k, row in states.items()} == self.limits
        for book in self.limits:
            status = states.get(book, {}).get("status")
            if left := states.get(book, {}).get("pause"):
                self._pause(book, other, left)
            if status == "stop":
                self._stop_book(book)
            elif not matches or status == "hold":
                self._veto(book, other, "hold")
            elif status == "offline":
                self._offline(book, other)
            elif confirmed and self._held_by(book, other):
                self._veto(book, other, "ready")
        if not matches:
            self._switch(None, self._mono())
            self._challenge = None
            return False
        if confirmed and (self._slot_epoch is None or abs(self._epoch - self._slot_epoch) > MAX_DRIFT / 2):
            self._save_epoch(self._epoch)
            self._unsafe_clock = False
        return True

    def _hello(self, body):
        check_hello(body)
        tick = self._tick()
        confirmed = body["challenge"] is not None
        if confirmed:
            require(body["challenge"] == self._challenge and body["instance"] == self._remote
                    and 0 <= tick - self._issued <= CHALLENGE_TTL)
        matched = self._reconcile(body["states"], confirmed)
        if not matched or tick - self._boot < COLD_DRAIN:
            # Report vetoes immediately; do not ask a working Mac to yield yet.
            return dict(challenge=None, session=None, states=self._states())
        if confirmed:
            session = self._session if self._partner == body["instance"] else None
            self._switch(session or secrets.token_hex(16), tick)
            self._partner = body["instance"]
            self._expires = self._issued + SESSION_TTL
            self._seed = {book for book, row in body["states"].items() if row["seed"]}
        else:
            # A broken challenge chain may mean the client has already fenced
            # this writer. Rotate on confirmation even if our timer is still live.
            self._partner = None
        self._challenge, self._remote, self._issued = secrets.token_hex(16), body["instance"], tick
        return dict(challenge=self._challenge, session=self._session if confirmed else None, states=self._states())

    def discover(self):
        """One probe per tick, independent of all local workers and permit paths."""
        require(self.node == PRIMARY)
        with self._lock:
            sent = self._tick()
            challenge, self._challenge = self._challenge, None
            # Keep sending vetoes during drain, never accept a session yet.
            if sent < self._drain_until or sent - self._issued > CHALLENGE_TTL:
                challenge = None
            if challenge:
                self._silent_until = sent + SESSION_TTL + .25
                if not self._session:
                    for book in self.limits:
                        self._revoke(book)
            body = dict(instance=self._instance, challenge=challenge, states=self._states())
        try:
            reply = self.rpc("hello", body)
        except (OSError, ValueError):
            return
        with self._lock:
            tick = self._tick()
            check_hello(reply, reply=True)
            require(body["instance"] == self._instance and 0 <= tick - sent <= .5)
            if not self._reconcile(reply["states"], bool(challenge and reply["session"])):
                return
            require(bool(challenge) == bool(reply["session"]))
            self._challenge, self._issued = reply["challenge"], sent
            if challenge:
                self._switch(reply["session"], tick)
                self._expires = sent + SESSION_TTL - CHALLENGE_TTL

    def _active(self, book, now, node=None):
        tick = self._tick()
        status, cap = policy(self.ceiling, book)
        local_missing = status == "unapproved"
        if local_missing:
            self._offline(book, self.node)
        cap = self._checked_cap(book, now, "ready" if local_missing else status, cap)
        if (self._unsafe_clock or not self._paired_once or not cap or cap < self.limits[book]
                or (self.limits[book] < 2 and (self._slot_epoch is None
                                              or abs(self._epoch - self._slot_epoch) > MAX_DRIFT))
                or (self.state / f"{book}.backoff").exists()
                or (self.node == PRIMARY and tick < self._silent_until + _gap(self.limits[book]))):
            self._revoke(book)
            return None
        # A backstop without its local guard may still account for an
        # independently approved Mac. It cannot grant local work or refresh.
        if local_missing and not (self.node == BACKSTOP and node == PRIMARY and self._session):
            return None
        return self.limits[book]

    def _may_refresh(self, book, node):
        if self.can_refresh(book):
            return True
        # Same exception as in _active: the joined Mac has its own approval.
        # Every other refresh veto on this host still applies.
        decision = getattr(self.ceiling, "decision", None)
        return bool(self.node == BACKSTOP and node == PRIMARY and self._session and callable(decision)
                    and decision(book, refresh=True)[0] == "unapproved")

    def _grant(self, book, lane, now, cap):
        tick = self._tick()
        if not lane.fence or self._unsafe_clock:
            return False
        limit = self.limits[book]
        if self._session and tick - self._joined >= _gap(limit):
            return lane.grant(now, tick, cap)
        # No joint writer yet. Integer shards preserve even the worst sliding
        # window independent of the phases of the two monotonic clocks.
        if limit >= 2:
            return lane.grant(now, tick, min(cap, int(limit) // 2))
        # A one-start budget cannot be split into two one-start buckets.
        # Alternate disjoint UTC windows, allowing for both clocks and delivery.
        slot, offset = divmod(self._slot_epoch + tick, _width(limit))
        if int(slot) % 2 != int(self.node == BACKSTOP) or offset >= SLOT:
            return False
        return lane.grant(now, tick, cap)

    def budget_wait(self, book):
        """Return the maximum budget delay and whether a second producer can take over."""
        limit = self.limits[book]
        with self._lock:
            joined = bool(self._session)
            if limit >= 2:
                return 0., joined
            joint_budget = joined and self._mono() - self._joined >= _gap(limit)
            return _gap(limit) if joint_budget else 2 * _width(limit), joined

    def _preferred(self, book, lane, now, missing):
        home = self._homes[book] if self._session and book not in self._seed else PRIMARY
        return lane.preferred(now, missing, home)

    def call(self, node, op, body, *, session, peer_anchor=None, peer_offset=None, peer_sent=None):
        """VPN endpoint. Neither solo writer accepts remote grants or uploads."""
        require(self.node == BACKSTOP and node == PRIMARY)
        with self._lock:
            if op == "hello":
                require(session is None)
                return self._hello(body)
            self._tick()
            require(self._session and session == self._session and body["book"] in self.limits)
            if op == "pause":
                check_pause(body)
                self._pause(body["book"], node, body["seconds"])
                return {"ok": True}
            if op == "lease":
                if body["status"] == "ready" and self._held_by(body["book"], PRIMARY):
                    return _denied(op)  # only a challenge response can lift a remote veto
                if body["status"] == "hold" and not self._held_by(body["book"], PRIMARY):
                    self._challenge = None  # an in-flight older ready must not remove this hold
            return super().call(node, op, body, peer_anchor=peer_anchor, peer_offset=peer_offset,
                                peer_sent=peer_sent)

    def local(self, op, body):
        if op == "pause":
            check_pause(body)
            with self._lock:
                self._tick()
                require(body["book"] in self.limits)
                self._pause(body["book"], self.node, body["seconds"])
                session = self._session
            if self.node == PRIMARY and session:
                try:
                    return self.rpc(op, body, session=session)
                except (OSError, ValueError):
                    return _denied(op)  # discovery continues to send the remaining wait
            return {"ok": True}
        validate(op, body)
        book = body["book"]
        require(book in self.limits)
        with self._lock:
            self._tick()
            session = self._session
            if self.node == BACKSTOP or not session:
                return super().call(self.node, op, body)
            if op == "lease":
                self._veto(book, self.node, body["status"])
            status = self._status(book)
            if op == "lease" and status != "ready":
                body = dict(body, status=status)  # deliver a local veto without waiting for discovery
            elif status != "ready" or self._held(book):
                return _denied(op)
        try:
            result = self.rpc(op, body, session=session)
        except (OSError, ValueError):
            return _denied(op)
        with self._lock:
            self._tick()
            if session != self._session or self._status(book) != "ready" or self._held(book):
                return _denied(op)
            return result
