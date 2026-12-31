"""Local PREMATCH sidecar: permissions and public evidence only."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import stat
import threading
import time
from collections import Counter, OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, replace
from itertools import islice
from pathlib import Path
from types import MappingProxyType

import requests

from ..bookmaker_config import load_bookmaker_config
from ..ingestion import wire
from ..ingestion.refresh import (
    RefreshRequest, RefreshResult, SourceRead, STATUS_REFRESHED, extract_market_confirmations,
    reconcile_remote, refresh_mode, remote_target, unproven,
)
from ..ingestion.registry import infos
from ..ingestion.store import APPLIED, OddsStore
from ..ingestion.transport.http import PaidResponse, PaidStart
from ..ingestion.transport.rate import pause_covers
from .authority import (
    Authority, BACKSTOP, GRANT_TTL, LEASE, MAX_LAG_MS, MAX_STARTS, PRIMARY, PRIMARY_ADVANTAGE_MS, SEND_WINDOW, policy,
)
from .health import READY, clear_evidence, generation, identified, pause_evidence, public_state
from .markets import Catalogue, MAX_AGE, cell_key, coverage_hash, fixture_key, market_key, project
from .protocol import _unique, socket_time
from .schema import identifier, native, number, registered, require, validate


class Gate:
    """Re-read local vetoes before every grant. No legacy fallback, writes or recovery."""
    def __init__(self, config: Path, approval: Path, sites: Path, denials: Path, stops: dict):
        self.config, self.approval = config, approval
        self.sites, self.denials, self.stops = sites, denials, stops

    def can_refresh(self, book):
        return bool(self(book, refresh=True))

    def __call__(self, book, *, refresh=False):
        status, cap = self.decision(book, refresh=refresh)
        return cap if status == "ready" else None

    def decision(self, book, *, refresh=False):
        """Only positive evidence of an access restriction latches a STOP.

        Check independent vetoes even if another input is unreadable. Only
        absence of the local approval in an existing directory is host-local.
        """
        if not registered(book) or book not in self.stops:
            return "hold", None
        stop = self.stops[book]
        valid = False
        try:
            valid = stop.parent.is_dir()
            stop.lstat()
            return "stop", None
        except FileNotFoundError:
            pass
        except OSError:
            valid = False
        approved = False
        try:
            approved = stat.S_ISREG(self.approval.lstat().st_mode)
            valid = valid and approved
        except FileNotFoundError:
            valid = valid and self.approval.parent.is_dir()
        except OSError:
            valid = False
        try:
            denied = json.loads(self.denials.read_bytes())
            if type(denied) is dict and book in denied:
                return "stop", None
            valid = valid and type(denied) is dict
        except (OSError, ValueError, RecursionError):
            valid = False
        try:
            states = json.loads(self.sites.read_bytes())
            state = states["sites"].get(book, {"state": "enabled"})["state"]
            if state in ("denied", "auth_required", "rate_limited", "challenge", "denied_403",
                         "stop", "stopped", "access_stop", "manual_stop"):
                return "stop", None
            valid = valid and type(states["version"]) is int and states["version"] == 1 and state == "enabled"
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            valid = False
        try:
            central = load_bookmaker_config(self.config, env={})
            row = central.get(book)
            if row and row.source_authorization.active_restriction:
                return "stop", None
            if (valid and central.authoritative_source == "bookmakers.json" and central.permits(book)
                    and row.enabled and (not refresh or row.revalidation_enabled and row.revalidation_max_per_scan)):
                return ("ready" if approved else "unapproved"), row.effective_ceiling_rps
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            pass
        return "hold", None


class _Loopback(requests.Session):
    def __init__(self):
        super().__init__()
        self.trust_env = False

    def request(self, *args, **kwargs):
        kwargs["allow_redirects"] = False
        return super().request(*args, **kwargs)


def _freeze(value):
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, (tuple, list)):
        return tuple(_freeze(v) for v in value)
    return value


@dataclass(frozen=True, slots=True, repr=False)
class NativeAttempt:
    """Local only. Never infer the producer's response from a later projected price."""
    request: RefreshRequest
    response: RefreshResult
    before: tuple
    started: float
    ticket: Mapping


@dataclass(frozen=True, slots=True, repr=False)
class _Write:
    """The last content applied to the local store. An empty delta keeps it as the preapplied write."""
    read: SourceRead
    fixtures: frozenset
    selections: tuple
    observations: tuple

    def delivered(self, req, at):
        fid = req.fixture_id
        if fid in self.fixtures:
            return True
        rows = {(mid, sid) for f, mid, sid, _, _, stamp in self.selections if f == fid and stamp == at}
        return bool(req.selection_ids) and all((req.market_ids[0], sid) in rows for sid in req.selection_ids)


class Producer:
    """Talk to a fixed local wire export. Neither URLs nor its credentials leave this host."""
    pauses = False
    _write: _Write | None = None
    _fresh = False

    def __init__(self, book, port, source, token, *, pauses=False):
        require(registered(book) and type(port) is int and 0 < port < 65536)
        require(source in ("prematch", "prematch-cdp") and token)
        self.source = source
        self.pauses = pauses
        self.info = infos()[book]
        self.url = f"http://127.0.0.1:{port}"
        self.http = _Loopback()
        self.adapter = wire.RemoteAdapter(self.info, self.url, token=token, http=self.http)
        self.headers = {wire.TOKEN_HEADER: token}
        self.cursor = {}
        self._native = OddsStore()

    def coop_info(self):
        require(self.source == "prematch" and self.info.collector_mode == "native")
        # A fresh connection also covers producer restarts. Do not share the
        # data pump's session with heartbeat and concurrent permit handlers.
        with _Loopback() as http, http.get(
            self.url + wire.COOP_INFO, params={"bookmaker": self.info.bookmaker},
            headers={**self.headers, "Accept-Encoding": "identity"}, stream=True,
            timeout=(.04, .06),
        ) as response:
            require(response.status_code == 200 and not response.history)
            require(response.headers.get("Content-Type", "").partition(";")[0] == "application/json")
            require(response.headers.get("Content-Encoding", "identity") == "identity")
            raw = response.raw.read(1025)
            require(0 < len(raw) <= 1024)
            return response.status_code, json.loads(raw.decode("utf8"), object_pairs_hook=_unique)

    def changes(self):
        write, self._write, self._fresh = self._write, None, False
        params = dict(bookmaker=self.info.bookmaker, source=self.source, coop_health=1, **self.cursor)
        if self.pauses:
            params["coop_pause"] = 2
        self.cursor = {}  # on any loss the next read must start with a snapshot
        batch, _ = wire.read_changes(self.http, self.url + wire.PREFIX + "changes",
                                     params, self.headers, (.25, 2.))
        require(batch.bookmaker == self.info.bookmaker and batch.source == self.source)
        if batch.kind != "snapshot" and (batch.epoch != params.get("epoch") or batch.after != params.get("after")):
            raise ValueError("gap")
        if batch.health.usable:
            # Unchanged prices arrive as exact selection receipts without a
            # fixture. Reuse the native ID/role/price checks and merge order.
            require(self._native.apply(batch).status == APPLIED)
            if self.info.collector_mode == "native":
                read = SourceRead(batch.bookmaker, batch.source, (batch.epoch, batch.seq))
                if batch.kind == "delta" and batch.after == batch.seq:
                    self._write = write if write and write.read == read else None
                else:
                    self._write, self._fresh = _Write(read, frozenset(fx.id for fx in batch.fixtures),
                                                      batch.selection_confirmed,
                                                      getattr(batch, "observations", ())), True
            touched = dict.fromkeys(fid for fid, *_ in batch.selection_confirmed)
            if touched:
                complete = {fx.id for fx in batch.fixtures}
                extra = tuple(fx for fid in touched if fid not in complete
                              and (fx := self._native.entry_fixture(batch.bookmaker, self.source, fid)))
                batch = replace(batch, fixtures=batch.fixtures + extra)
            self.cursor = dict(epoch=batch.epoch, after=batch.seq)
        return batch

    def refresh(self, ticket, catalogue, remaining):
        self._pending = None
        fx, m = catalogue.lookup(ticket["fixture"], ticket["market"])
        if not m or remaining < .15:
            return False
        ids = tuple(s.id for s in m.selections if cell_key(s) in ticket["selections"])
        if len(ids) != len(ticket["selections"]):
            return False
        req = RefreshRequest(self.info.bookmaker, fx.id, market_ids=(m.id,), selection_ids=ids,
                             deadline_ms=min(30000, int(remaining * 1000)), force_fresh=True)
        mode = refresh_mode(req.bookmaker, self.info)
        if mode == "native":
            target, before = remote_target(self._native, self.source, req)
            if (not self.cursor or self.source != "prematch" or target is None
                    or fixture_key(target) != ticket["fixture"]
                    or not any(x.id == m.id and market_key(x) == ticket["market"] for x in target.markets)):
                return None
            frozen = _freeze(ticket)
            started = self._native.now()
            response = self.adapter.refresh_request(req, ticket=frozen["id"])
            self._pending = NativeAttempt(req, replace(response, markets=_freeze(response.markets)),
                                          before, started, frozen)
            return self._pending
        if mode != "cdp":
            return None
        receipt = self.adapter.refresh_request(req)
        if (receipt.status == STATUS_REFRESHED and receipt.request_id == req.request_id
                and receipt.bookmaker == req.bookmaker and receipt.fixture_id == fx.id
                and receipt.matched_requested_markets and receipt.matched_requested_selections):
            return receipt.markets.get(m.id)
        return None

    def read_native(self, attempt):
        """One read per native dispatch, including on failure (health and withdrawals still apply)."""
        req, res = attempt.request, attempt.response
        pending, self._pending = self._pending, None
        batch = self.changes()
        now = self._native.now()
        read = None
        if (attempt is pending and batch.health.usable and public_state(batch.health) in READY
                and 0 <= now - batch.at < batch.health.ttl and attempt.started <= now < attempt.ticket["deadline"]
                and now - attempt.started < req.deadline_ms / 1000):
            read = SourceRead(batch.bookmaker, batch.source, (batch.epoch, batch.seq))
        if res.binding and (res.binding.request is not req or res.binding.receipt is not res.receipt
                            or not res.binding.intact("verify", attempt.ticket["id"])):
            self._native.await_receipt(req, None)
            res = unproven(req, "native_binding_mismatch")
        elif res.ok and res.receipt and res.receipt.scope is None:
            self._native.await_receipt(req, None)
            res = unproven(req, "missing_native_scope")
        elif res.ok and (res.status != STATUS_REFRESHED or res.error):
            res = unproven(req, "native_receipt_mismatch")
        result = reconcile_remote(self._native, self.source, req, res, attempt.started,
                                  lambda: read, before=attempt.before)
        if result.ok:
            fx = self._native.refresh_fixture(req.bookmaker, req.fixture_id)
            market = next((m for m in fx.markets if (m.id,) == req.market_ids), None) if fx else None
            if (not market or not fx.start or fixture_key(fx) != attempt.ticket["fixture"]
                    or market_key(market) != attempt.ticket["market"]
                    or {cell_key(s) for s in market.selections if s.id in req.selection_ids}
                    != set(attempt.ticket["selections"])):
                result = unproven(req, "native_target_changed")
        # A compact update can have been materialized before await_receipt applied its vetoes.
        if any(f.id == req.fixture_id for f in batch.fixtures):
            current = self._native.refresh_fixture(req.bookmaker, req.fixture_id)
            batch = replace(batch, fixtures=tuple(f if f.id != req.fixture_id else current
                                                  for f in batch.fixtures if f.id != req.fixture_id or current))
        return batch, result

    def verified(self, attempt, result):
        """(original, read, delivery mode) if this result's own write reached the local store, else None.

        A collection that owns the same write has equal prices and times, but a different grant.
        The producer checked one exact cursor; a merged later read proves nothing about that write.
        """
        write, binding = self._write, result.binding
        if (not result.ok or result is not attempt.response or binding is None or binding.cov_hash is None
                or write is None or write.read not in binding.reads
                or not write.delivered(attempt.request, result.receipt.at)
                or any(o.fixture_id == attempt.request.fixture_id for o in write.observations)):
            return None
        return binding, write.read, "applied" if self._fresh else "preapplied_empty_delta"

    def collected(self):
        """Originals attached to the last read whose complete coverage is in the local store.

        One grant has one binding. Until a multi-fixture commitment exists, a shared page stays unbound.
        """
        write = self._write
        if not self._fresh or not write.observations:
            return []
        grants = Counter(o.paid.start.id for o in write.observations)
        out = []
        with self._native.read_lock():
            if self._native.cursor(write.read.bookmaker, write.read.source) != write.read.cursor:
                return []
            for o in write.observations:
                fx = self._native.refresh_fixture(write.read.bookmaker, o.fixture_id)
                if (grants[o.paid.start.id] == 1 and fx is not None and o.cov_hash is not None
                        and o.intact("collect") and coverage_hash(fx, o.receipt) == o.cov_hash):
                    out.append((o, write.read, "applied"))
        return out

    def close(self):
        self.http.close()


@dataclass(frozen=True, slots=True, repr=False)
class _Issued:
    start: PaidStart
    tick: float
    target: Mapping | None
    submitted: bool = False
    completion: Mapping | None = None
    bound: bool = False


class Worker:
    """One heartbeat and a single ordered data pump per book; permits never wait on a batch."""
    def __init__(self, book, gate, call, producer, *, authority=None, clock=time.time, can_refresh=None,
                 state=None, budget_wait=None, monotonic=time.monotonic):
        require(registered(book))
        self.book, self.gate, self.call, self.clock = book, gate, call, clock
        self.producer, self.authority = producer, authority
        self._native = native(book)
        self._native_fence = None
        self._admission_lock = threading.RLock()
        self._mono = monotonic
        self._issued: OrderedDict[str, _Issued] = OrderedDict()
        if self._native:
            self._boot, self._origin = self._mono(), self.clock()
        self.can_refresh = can_refresh or gate
        self.instance = secrets.token_hex(16)
        self.catalogue = Catalogue()
        self.lease = {}
        self._admitted = (None, None)
        self._budget_wait, self._waiting = budget_wait, (None, None)
        self._stop = threading.Event()
        self._pause_file = state / f"{book}.backoff" if state else None
        self._backoff = bool(self._pause_file and self._pause_file.exists())
        self._backoff_at, self._pause_id = self._saved_backoff() if self._backoff else (0., None)
        self._saved = self._backoff_at, self._pause_id
        self._paused_until = 0.
        self._last_pause = None
        self._withdraw_until = self._last_data = 0.
        self._sent, self._handled = {}, None
        self._retired = set()
        self._epoch, self._seq = None, 0

    def _saved_backoff(self):
        """Last reported backoff and its pause. An unknown one outlasts every later report."""
        try:
            at, *pause = json.loads(self._pause_file.read_bytes())
            require(number(at) and at > 0 and len(pause) <= 1 and all(map(identified, pause)))
            if self._budget_wait and self.book == "fortuna":
                require(len(pause) == 1)
            return at, *(pause or (None,))
        except (OSError, ValueError, TypeError, RecursionError):
            return math.inf, None

    def _save_backoff(self):
        # Truncate in place: a failed write must leave an unknown time, never an older one.
        with self._pause_file.open("w") as f:
            json.dump([self._backoff_at, *([self._pause_id] if self._pause_id else [])], f)
            f.flush()
            os.fsync(f.fileno())
        self._saved = self._backoff_at, self._pause_id

    def _note_backoff(self, at, pause):
        """Hold for the latest pause. A report of an earlier one cannot replace it."""
        self._backoff_at = max(self._backoff_at, at)
        if not self._backoff or pause_covers(pause, self._pause_id):
            self._pause_id = pause
        elif pause != self._pause_id and not pause_covers(self._pause_id, pause):
            self._backoff_at = math.inf  # unrelated pauses: the end of one never proves the end of the other
        self._backoff = True
        if self._pause_file and (self._saved != (self._backoff_at, self._pause_id) or not self._pause_file.exists()):
            self._save_backoff()

    def _allowed(self, *, poll=False, decision=None):
        status, cap = decision or policy(self.gate, self.book)
        if status == "stop":
            self._stop.set()
        if (status == "ready" and not self._stop.is_set() and (poll or not (self._backoff or self._paused_until))
                and number(cap) and .05 <= cap <= 100):
            return cap
        return None

    def _compatible(self):
        try:
            reply = self.producer.coop_info()
            return (type(reply) is tuple and len(reply) == 2 and type(reply[0]) is int and reply[0] == 200
                    and type(reply[1]) is dict and reply[1] == wire.coop_info(infos()[self.book].bookmaker))
        except Exception:
            # Missing method, failed connection, unparseable or truncated reply.
            return False

    def heartbeat(self):
        with self._admission_lock:
            self._heartbeat()

    def _stable(self, now, tick):
        return number(now) and tick >= self._boot and abs((now - self._origin) - (tick - self._boot)) <= .25

    def _check_clock(self, now, tick, issued=None):
        if self._stable(now, tick) and (issued is None or
                abs((now - issued.start.at) - (tick - issued.tick)) <= .25):
            return True
        self._heartbeat(incompatible=True)
        return False

    def _heartbeat(self, *, incompatible=False):
        # A failed heartbeat must not leave the previous admission open.
        previous = self._native_fence
        self._native_fence = None
        decision = policy(self.gate, self.book)
        cap, now = self._allowed(decision=decision), self.clock()
        if self._native and (incompatible or not cap or not self._stable(now, self._mono())
                             or not self._compatible() or not self._stable(self.clock(), self._mono())):
            self._issued.clear()
            self.lease = {"fence": None}
            cap = None
        start = self._last_data
        leased = self.lease.get("fence")
        if self._budget_wait:
            # A clock correction or long sleep can leave a stale worker timer.
            # The authority separately fences all work and drains on clock faults.
            if self._withdraw_until > now + 15:
                self._withdraw_until = 0.
            if leased and not self.lease["since"] <= now <= self.lease["until"] + LEASE:
                leased = None
            if leased:
                wait, joined = self._budget_wait(self.book)
                start += wait
                if self._waiting[0] == leased:
                    start = min(start, self._waiting[1])
                    # A paid slow first response needs a chance to complete.
                    # Bound the grace to one outstanding interval; subsequent
                    # starts cannot reset it. No price or data TTL is extended.
                    if not joined or not self.lease["seq"]:
                        start += 8.
        lag = int(max(0, now - start) * 1000) if cap and leased else 0
        if lag >= MAX_LAG_MS:
            self._withdraw_until = now + 15
        status = "offline" if now < self._withdraw_until else "ready"
        if not cap:
            status = "stop" if self._stop.is_set() else "hold"
            if (self._budget_wait and status == "hold" and not self._backoff
                    and (decision[0] == "unapproved" or (decision[0] == "ready" and self._paused_until))):
                status = "offline"
        body = {"book": self.book, "instance": self.instance, "status": status,
                "ceiling": cap or 1., "lag_ms": min(lag, 3600000)}
        if self._native:
            body["handled"] = None
        if self._handled and self._epoch and self._epoch == self.lease.get("fence"):
            body["handled"] = self._handled
        lease = self.call("lease", body)
        if not lease["fence"] and lag >= PRIMARY_ADVANTAGE_MS:
            # Losing a stalled lease must not make the next idle heartbeat look healthy.
            self._withdraw_until = now + 15
        if lease["fence"] and self.lease.get("fence") != lease["fence"]:
            self._last_data = now
        self.lease = lease if status == "ready" else {"fence": None}
        if self._native:
            self._native_fence = self.lease.get("fence")
            if not self._native_fence or self._native_fence != previous:
                self._issued.clear()

    def permit(self):
        if self._native:
            return False
        lease = self.lease
        if (not lease.get("fence") or not self._allowed()
                or self.clock() + SEND_WINDOW >= lease["until"]):
            return False
        ok = self.call("permit", {"book": self.book, "fence": lease["fence"]})["ok"]
        if (ok is not True or not self._allowed() or self.lease.get("fence") != lease["fence"]
                or self.clock() >= lease["until"]):
            return False
        if self._admitted[0] != lease["fence"]:
            self._admitted = lease["fence"], self.clock()
        if self._budget_wait and self._waiting[0] != lease["fence"]:
            self._waiting = lease["fence"], self.clock()
        return True

    def _native_ready(self, fence):
        if (not self._native or not identifier(fence) or fence != self._native_fence
                or not self._check_clock(self.clock(), self._mono())
                or fence != self.lease.get("fence") or not self._allowed()
                or not number(self.lease.get("until")) or self.clock() + SEND_WINDOW >= self.lease["until"]):
            return False
        if not self._compatible():
            self._heartbeat(incompatible=True)
            return False
        return bool(self._allowed() and self._check_clock(self.clock(), self._mono())
                    and self.clock() + SEND_WINDOW < self.lease["until"])

    def begin(self, ticket, *, deadline=None):
        """Only Authority.begin can spend; recheck local compatibility on each start."""
        due = time.monotonic() + SEND_WINDOW if deadline is None else deadline
        with self._admission_lock:
            return self._begin(ticket, due)

    def _begin(self, ticket, deadline):
        lease = self.lease
        fence = lease.get("fence")
        if (not self._native_ready(fence)
                or ticket is not None and (not identifier(ticket) or not self.can_refresh(self.book)
                                           or ticket != (lease.get("verify") or {}).get("id")
                                           or self.clock() >= lease["verify"]["deadline"])
                or time.monotonic() >= deadline):
            return None
        sent, tick = self.clock(), self._mono()
        while self._issued and next(iter(self._issued.values())).tick <= tick - GRANT_TTL:
            self._issued.popitem(last=False)
        if len(self._issued) >= MAX_STARTS or not self._check_clock(sent, tick):
            return None
        purpose = "verify" if ticket else "collect"
        target = _freeze(lease["verify"]) if ticket else None
        result = self.call("permit", dict(book=self.book, instance=self.instance, fence=fence,
                                          purpose=purpose, ticket=ticket))
        admitted, received_tick = self.clock(), self._mono()
        if (not self._check_clock(admitted, received_tick)
                or not sent <= admitted < sent + SEND_WINDOW or not tick <= received_tick < tick + SEND_WINDOW
                or result.get("ok") is not True or not identifier(result.get("grant_id"))
                or result["grant_id"] in self._issued
                or not number(result.get("granted_at")) or abs(admitted - result["granted_at"]) > .5
                or not self._allowed() or fence != self.lease.get("fence")
                or ticket is not None and admitted >= lease["verify"]["deadline"]
                or admitted >= lease["until"] or time.monotonic() >= deadline):
            return None
        node = BACKSTOP if isinstance(self.authority, Authority) else PRIMARY
        if node == BACKSTOP and not sent <= result["granted_at"] <= admitted:
            return None
        start = PaidStart(result["grant_id"], self.book, node, self.instance, fence, purpose, ticket,
                          admitted, result["granted_at"])
        self._issued[start.id] = _Issued(start, received_tick, target)
        if self._budget_wait and self._waiting[0] != fence:
            self._waiting = fence, admitted
        return start

    def valid(self, fence, *, paid=None):
        if self._native:
            if not identifier(fence):
                return False
            if paid is None:
                return self.native_valid(fence, grant_id=None, outcome=None)
            if not isinstance(paid, PaidResponse) or not isinstance(paid.start, PaidStart):
                return False
            start = paid.start
            if (start.book, start.instance, start.fence) != (self.book, self.instance, fence):
                return False
            return self.native_valid(fence, original=start, grant_id=start.id, admitted_at=start.at,
                                     started_at=paid.started_at, finished_at=paid.finished_at,
                                     outcome=paid.outcome, payload_hash=paid.payload_hash)
        if (not fence or fence != self.lease.get("fence") or not self._allowed()
                or self.clock() >= self.lease["until"]
                or self.call("valid", {"book": self.book, "fence": fence})["ok"] is not True):
            return False
        return paid is None

    def native_valid(self, fence, *, original=None, **completion):
        body = dict(book=self.book, instance=self.instance, fence=fence, **completion)
        validate("valid", body)
        with self._admission_lock:
            if not self._native_ready(fence):
                return False
            gid = body["grant_id"]
            deadline = self.lease["until"]
            issued = None
            if gid is not None:
                issued = self._issued.get(gid)
                if not issued or issued.submitted:
                    return False
                start = issued.start
                if ((start.book, start.instance, start.fence, start.at)
                        != (self.book, self.instance, fence, body["admitted_at"])
                        or original is not None and original is not start):
                    return False
                # Retire before calling out, even on a lost reply. Replacing in
                # place preserves the original grant order for bounded eviction.
                issued = replace(issued, submitted=True)
                self._issued[gid] = issued
                if issued.target is not None:
                    deadline = min(deadline, issued.target["deadline"])
                    if not self.can_refresh(self.book):
                        return False
                now, current_tick = self.clock(), self._mono()
                if (not self._check_clock(now, current_tick, issued)
                        or not issued.tick <= current_tick < issued.tick + GRANT_TTL
                        or not start.at <= body["started_at"] < start.at + SEND_WINDOW
                        or not body["started_at"] <= body["finished_at"] <= now < deadline):
                    return False
            completed = _freeze(body) if body["outcome"] == "ok" else None
            ok = self.call("valid", body)["ok"]
            now, tick = self.clock(), self._mono()
            if (not self._check_clock(now, tick, issued) or ok is not True or not now < deadline
                    or not self._allowed() or fence != self._native_fence
                    or issued is not None and (self._issued.get(gid) is not issued
                                               or not issued.tick <= tick < issued.tick + GRANT_TTL)):
                return False
            if completed is not None:
                # Transport only. Do not send bind until the producer supplies
                # its original receipt, scope, decoder coverage and verified write cursor.
                self._issued[gid] = replace(issued, completion=completed)
            return True

    def _bind(self, originals, ticket=None):
        """Commit each original once, after its checked local write and before any projection."""
        with self._admission_lock:
            if not originals or not self._native_ready(self._epoch):
                return
            for original, read, mode in originals:
                paid, start = original.paid, original.paid.start
                issued = self._issued.get(start.id)
                if issued is None or issued.bound or issued.completion is None or issued.start != start:
                    continue
                done, target = issued.completion, issued.target
                if ((done["started_at"], done["finished_at"], done["payload_hash"])
                        != (paid.started_at, paid.finished_at, paid.payload_hash)
                        or (dict(target) if target else None) != (dict(ticket) if ticket else None)):
                    continue
                now, tick = self.clock(), self._mono()
                deadline = min(self.lease["until"], target["deadline"]) if target else self.lease["until"]
                if (not self._check_clock(now, tick, issued) or not paid.finished_at <= now < deadline
                        or not issued.tick <= tick < issued.tick + GRANT_TTL
                        or not self._allowed() or target and not self.can_refresh(self.book)):
                    return
                # Retire before calling out. A lost reply must not allow a second commitment.
                self._issued[start.id] = replace(issued, bound=True)
                self.call("bind", dict(
                    book=self.book, instance=self.instance, fence=start.fence, grant_id=start.id,
                    obs_hash=original.obs_hash, cov_hash=original.cov_hash, delivery_mode=mode,
                    read_epoch=hashlib.blake2s(read.cursor[0].encode(), digest_size=16).hexdigest(),
                    read_seq=read.cursor[1]))

    def _close_native(self, attempt, result):
        """Only reconcile_remote's unchanged successful response can retire this local grant."""
        binding = result.binding
        if (not self.authority or not result.ok or result is not attempt.response or not binding
                or not self._allowed() or not self.can_refresh(self.book)):
            return False
        paid = binding.paid
        start = paid.start
        if ((start.book, start.node, start.instance, start.fence, start.purpose, start.ticket)
                != (self.book, BACKSTOP, self.instance, self.lease.get("fence"), "verify", attempt.ticket["id"])
                or not attempt.started <= start.at <= paid.started_at <= paid.finished_at == result.receipt.at):
            return False
        return self.authority.consume_response(paid, attempt.ticket)

    def _upload(self, rows, ticket=None):
        if not self._allowed() or self._epoch != self.lease.get("fence"):
            return 0
        if self._native:
            return 0  # No native projection or downgrade to the CDP row interface.
        body = {"book": self.book, "fence": self._epoch, "seq": self._seq + 1,
                "rows": rows, "ticket": ticket}
        if self.call("ingest", body)["ok"] is not True:
            return 0
        self._seq += 1
        self._last_data = self.clock()
        self._waiting = (None, None)
        if len(self._sent) > 250000:
            self._sent = {key: at for key, at in self._sent.items() if self._last_data - at <= MAX_AGE}
        for r in rows:
            self._sent[r["fixture"], r["market"]] = max([r["at"], *(c["at"] for c in r["cells"])])
        return len(rows)

    def _withdraw(self):
        while self._retired:
            keys = list(islice(self._retired, 64))
            if not self._allowed() or self._epoch != self.lease.get("fence"):
                return False
            body = {"book": self.book, "fence": self._epoch, "seq": self._seq + 1, "fixtures": keys}
            if self.call("withdraw", body)["ok"] is not True:
                return False
            self._seq += 1
            self._retired.difference_update(keys)
        return True

    def pump(self):
        lease = self.lease
        if not self._allowed(poll=True) or not (lease.get("fence") or self.authority or self._backoff
                                                or self._paused_until):
            return 0
        if self._native:
            with self._admission_lock:
                if not self._compatible():
                    self._heartbeat(incompatible=True)
                    return 0
                if lease.get("fence") != self._native_fence:
                    return 0
        if self._epoch != lease.get("fence"):
            self._sent.clear()
            self._retired.clear()
            self._handled = None
            self._epoch = lease.get("fence")
            self._seq = 0
        self._seq = max(self._seq, lease.get("seq", 0))
        if not self._withdraw():
            return 0
        ticket = lease.get("verify") if not (self._backoff or self._paused_until) else None
        receipt = verified = asked = None
        if ticket and ticket["id"] != self._handled and self.can_refresh(self.book):
            if self._native and not self.valid(lease["fence"]):
                return 0
            try:
                receipt = self.producer.refresh(ticket, self.catalogue, ticket["deadline"] - self.clock())
                if isinstance(receipt, NativeAttempt):
                    batch, native = self.producer.read_native(receipt)
                    self._close_native(receipt, native)
                    verified = self.producer.verified(receipt, native)
                    asked = receipt.ticket
                    # A native attempt can never take the CDP receipt branch.
                    receipt = None
                else:
                    batch = self.producer.changes()
            finally:
                # Heartbeats during dispatch must not retire the ticket before begin or fallback.
                self._handled = ticket["id"]
        else:
            batch = self.producer.changes()
        now = self.clock()
        state = public_state(batch.health)
        if state == "backoff":
            proof = pause_evidence(self.book, batch.health) if self._budget_wait else None
            if proof:
                # The producer remains ineligible until it reports the end of
                # the pause. A pair timer is independent of every open-ended veto.
                scope, started, until = proof
                self._paused_until = max(self._paused_until, until)
                if self._backoff:
                    self._note_backoff(batch.at, generation(batch.health))
                if scope == "pair" and self._last_pause != (batch.epoch, proof):
                    self.call("pause", dict(book=self.book, seconds=until - started))
                    self._last_pause = batch.epoch, proof
                self.heartbeat()
                return 0
            try:
                self._note_backoff(batch.at, generation(batch.health))
            finally:
                self.heartbeat()
            return 0
        if (self._paused_until and self._paused_until <= batch.at and 0 <= now - batch.at < batch.health.ttl
                and state in READY | {"stale", "syncing"}):
            self._paused_until = 0.
        clear = clear_evidence(self.book, batch.health) if self._budget_wait else None
        cleared = bool(clear and not self._paused_until and self._backoff_at <= clear[0] <= batch.at
                       and clear[0] <= now < clear[1] <= batch.at + 300)
        if not self._budget_wait:
            recovered = state in READY | {"stale", "syncing"}
        elif self.book == "fortuna" or self._pause_id:
            # An unidentified Fortuna hold cannot be cleared by two missing identities.
            recovered = cleared and pause_covers(generation(batch.health), self._pause_id)
        else:
            recovered = state in READY and not generation(batch.health)
        if (self._backoff and recovered and self._backoff_at <= batch.at
                and 0 <= now - batch.at < batch.health.ttl):
            # Only a current producer report can end a transport pause.
            if self._pause_file:
                self._pause_file.unlink(missing_ok=True)
            self._backoff, self._pause_id = False, None
            return 0
        if state not in READY:
            if state == "stopped":
                self._stop.set()
                self.heartbeat()
            return 0
        if not 0 <= now - batch.at < batch.health.ttl:
            return 0
        retired = self.catalogue.update(batch)
        if self.authority:
            self.authority.local_batch(self.book, batch)
        if self._epoch and retired:
            self._retired.update(retired)
            if not self._withdraw():
                return 0
        # A lost reply must not discard the batch already read, so the catalogue comes first.
        if self._native and self._epoch:
            if verified:
                self._bind([verified], asked)
            self._bind(self.producer.collected())
        count, rows = 0, []
        fence, admitted = self._admitted
        if not fence or fence != self._epoch:
            return 0
        for fx in batch.fixtures:
            if not self._epoch or not fx.start or fx.start <= now:
                continue
            for m in fx.markets:
                try:
                    row = project(fx, m)
                except ValueError:
                    continue
                times = [row["at"], *(c["at"] for c in row["cells"])]
                key = row["fixture"], row["market"]
                if (min(times) < max(lease["since"], admitted) or max(times) > now
                        or now - min(times) >= min(MAX_AGE, row["ttl"])
                        or min(times) <= self._sent.get(key, 0)):
                    continue
                if receipt and key == (ticket["fixture"], ticket["market"]):
                    # A concurrent bulk update cannot stand in for the native C4 receipt.
                    ids = tuple(s.id for s in m.selections if cell_key(s) in ticket["selections"])
                    expected, _, offered = extract_market_confirmations(fx, market_ids=(m.id,), selection_ids=ids)
                    if (offered and receipt.get("confirmation_trusted") is True
                            and "selection_confirmed_at" in receipt and receipt == expected[m.id]):
                        count += self._upload([row], ticket["id"])
                        continue
                rows.append(row)
                if len(rows) == 16:
                    count += self._upload(rows)
                    rows = []
        return count + (self._upload(rows) if rows else 0)


def _native_reply(worker, command, args, deadline):
    fence = worker.lease.get("fence")
    if not fence:
        return
    if command == "ready" and not args:
        if worker.valid(fence):
            return b"v3 ok\n"
    elif command == "begin" and len(args) == 1:
        ticket = args[0]
        if ticket != "-" and not identifier(ticket):
            return
        start = worker.begin(None if ticket == "-" else ticket, deadline=deadline)
        if start and start.fence == fence:
            return (f"v3 ok {start.id} {start.node} {start.instance} {fence} "
                    f"{start.granted_at} {start.at}\n").encode("ascii")
    elif command == "valid" and len(args) == 7:
        owner, gid, admitted, started, finished, outcome, payload = args
        if owner == fence and worker.native_valid(
            fence, grant_id=gid, admitted_at=socket_time(admitted), started_at=socket_time(started),
            finished_at=socket_time(finished), outcome=outcome, payload_hash=None if payload == "-" else payload,
        ):
            return b"v3 ok\n"


def admit(conn, workers):
    deadline = time.monotonic() + SEND_WINDOW
    data = b""
    while len(data) < 320 and not data.endswith(b"\n"):
        conn.settimeout(max(0., deadline - time.monotonic()))
        part = conn.recv(320 - len(data))
        if not part:
            return
        data += part
    if time.monotonic() >= deadline:
        return
    if data.startswith(b"v3 "):
        if not re.fullmatch(rb"v3 [a-z]+ [a-z][a-z0-9_]{0,31}(?: [a-z0-9.-]+)*\n", data):
            return
        _, command, book, *args = data[:-1].decode("ascii").split(" ")
        worker = workers.get(book)
        if not worker or worker.book != book or not native(book):
            return
        try:
            reply = _native_reply(worker, command, args, deadline)
        except ValueError:
            return
        if reply and time.monotonic() < deadline:
            conn.settimeout(max(0., deadline - time.monotonic()))
            conn.sendall(reply)
        return
    match = re.fullmatch(rb"(permit|begin|valid|ready) ([a-z][a-z0-9_]{0,31})(?: ([a-f0-9]{32}))?\n", data)
    if not match or not (worker := workers.get(match[2].decode("ascii"))) or native(worker.book):
        return
    fence = worker.lease.get("fence")
    if match[1] == b"ready":
        if match[3] or not fence or not worker.valid(fence):
            return
    elif match[1] == b"valid":
        if not match[3] or not worker.valid(match[3].decode("ascii")):
            return
    elif match[3] or not fence or not worker.permit() or fence != worker.lease.get("fence"):
        return
    conn.settimeout(max(0., deadline - time.monotonic()))
    conn.sendall(fence.encode("ascii") + b"\n" if match[1] == b"begin" else b"ok\n")
