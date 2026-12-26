"""Local PREMATCH sidecar: permissions and public evidence only."""
from __future__ import annotations

import json
import re
import secrets
import threading
import time
from dataclasses import replace
from itertools import islice
from pathlib import Path

import requests

from ..bookmaker_config import load_bookmaker_config
from ..ingestion import wire
from ..ingestion.refresh import RefreshRequest, STATUS_REFRESHED, extract_market_confirmations
from ..ingestion.registry import infos
from ..ingestion.store import APPLIED, OddsStore
from .authority import MAX_LAG_MS, PRIMARY_ADVANTAGE_MS, SEND_WINDOW
from .health import READY, public_state
from .markets import Catalogue, MAX_AGE, cell_key, project
from .schema import number, registered, require


class Gate:
    """Re-read local vetoes before every grant. No legacy fallback, writes or recovery."""
    def __init__(self, config: Path, approval: Path, sites: Path, denials: Path, stops: dict):
        self.config, self.approval = config, approval
        self.sites, self.denials, self.stops = sites, denials, stops

    def can_refresh(self, book):
        return bool(self(book, refresh=True))

    def __call__(self, book, *, refresh=False):
        return self.decision(book, refresh=refresh)[1]

    def decision(self, book, *, refresh=False):
        """Only positive evidence of an access restriction latches a STOP.

        Check independent vetoes even if another input is unreadable. A missing
        guard or an uncertain policy must prevent *both* owners from starting.
        """
        if not registered(book) or book not in self.stops:
            return "hold", None
        stop = self.stops[book]
        valid = False
        try:
            valid = stop.parent.is_dir() and self.approval.is_file()
            stop.lstat()
            return "stop", None
        except FileNotFoundError:
            pass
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
            if state in ("denied", "auth_required", "rate_limited", "challenge", "denied_403"):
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
                return "ready", row.effective_ceiling_rps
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


class Producer:
    """Talk to a fixed local wire export. Neither URLs nor its credentials leave this host."""
    def __init__(self, book, port, source, token):
        require(registered(book) and type(port) is int and 0 < port < 65536)
        require(source in ("prematch", "prematch-cdp") and token)
        self.source = source
        self.info = infos()[book]
        self.url = f"http://127.0.0.1:{port}"
        self.http = _Loopback()
        self.adapter = wire.RemoteAdapter(self.info, self.url, token=token, http=self.http)
        self.headers = {wire.TOKEN_HEADER: token}
        self.cursor = {}
        self._native = OddsStore()

    def changes(self):
        params = dict(bookmaker=self.info.bookmaker, source=self.source, coop_health=1, **self.cursor)
        batch, _ = wire.read_changes(self.http, self.url + wire.PREFIX + "changes",
                                     params, self.headers, (.25, 2.))
        require(batch.bookmaker == self.info.bookmaker and batch.source == self.source)
        if batch.kind != "snapshot" and (batch.epoch != self.cursor.get("epoch")
                                         or batch.after != self.cursor.get("after")):
            self.cursor = {}
            raise ValueError("gap")
        self.cursor = {}
        if batch.health.usable:
            # Unchanged prices arrive as exact selection receipts without a
            # fixture. Reuse the native ID/role/price checks and merge order.
            require(self._native.apply(batch).status == APPLIED)
            touched = dict.fromkeys(fid for fid, *_ in batch.selection_confirmed)
            if touched:
                complete = {fx.id for fx in batch.fixtures}
                extra = tuple(fx for fid in touched if fid not in complete
                              and (fx := self._native.entry_fixture(batch.bookmaker, self.source, fid)))
                batch = replace(batch, fixtures=batch.fixtures + extra)
            self.cursor = dict(epoch=batch.epoch, after=batch.seq)
        return batch

    def refresh(self, ticket, catalogue, remaining):
        fx, m = catalogue.lookup(ticket["fixture"], ticket["market"])
        if not m or remaining < .15:
            return False
        ids = tuple(s.id for s in m.selections if cell_key(s) in ticket["selections"])
        if len(ids) != len(ticket["selections"]):
            return False
        req = RefreshRequest(self.info.bookmaker, fx.id, market_ids=(m.id,), selection_ids=ids,
                             deadline_ms=min(30000, int(remaining * 1000)), force_fresh=True)
        receipt = self.adapter.refresh_request(req)
        if (receipt.status == STATUS_REFRESHED and receipt.request_id == req.request_id
                and receipt.bookmaker == req.bookmaker and receipt.fixture_id == fx.id
                and receipt.matched_requested_markets and receipt.matched_requested_selections):
            return receipt.markets.get(m.id)
        return None

    def close(self):
        self.http.close()


class Worker:
    """One heartbeat and a single ordered data pump per book; permits never wait on a batch."""
    def __init__(self, book, gate, call, producer, *, authority=None, clock=time.time, can_refresh=None,
                 state=None):
        require(registered(book))
        self.book, self.gate, self.call, self.clock = book, gate, call, clock
        self.producer, self.authority = producer, authority
        self.can_refresh = can_refresh or gate
        self.instance = secrets.token_hex(16)
        self.catalogue = Catalogue()
        self.lease = {}
        self._admitted = (None, None)
        self._stop = threading.Event()
        self._pause_file = state / f"{book}.backoff" if state else None
        self._backoff = bool(self._pause_file and self._pause_file.exists())
        self._withdraw_until = self._last_data = 0.
        self._sent, self._handled = {}, None
        self._retired = set()
        self._epoch, self._seq = None, 0

    def _allowed(self, *, poll=False):
        status, cap = (self.gate.decision(self.book) if isinstance(self.gate, Gate)
                       else ("ready", self.gate(self.book)))
        if status == "stop":
            self._stop.set()
        if (status == "ready" and not self._stop.is_set() and (poll or not self._backoff)
                and number(cap) and .05 <= cap <= 100):
            return cap
        return None

    def heartbeat(self):
        cap, now = self._allowed(), self.clock()
        lag = int(max(0, now - self._last_data) * 1000) if cap and self.lease.get("fence") else 0
        if lag >= MAX_LAG_MS:
            self._withdraw_until = now + 15
        status = "offline" if now < self._withdraw_until else "ready"
        if not cap:
            status = "stop" if self._stop.is_set() else "hold"
        body = {"book": self.book, "instance": self.instance, "status": status,
                "ceiling": cap or 1., "lag_ms": min(lag, 3600000)}
        if self._handled and self._epoch and self._epoch == self.lease.get("fence"):
            body["handled"] = self._handled
        lease = self.call("lease", body)
        if not lease["fence"] and lag >= PRIMARY_ADVANTAGE_MS:
            # Losing a stalled lease must not make the next idle heartbeat look healthy.
            self._withdraw_until = now + 15
        if lease["fence"] and self.lease.get("fence") != lease["fence"]:
            self._last_data = now
        self.lease = lease

    def permit(self):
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
        return True

    def valid(self, fence):
        return (fence == self.lease.get("fence") and self._allowed()
                and self.clock() < self.lease["until"]
                and self.call("valid", {"book": self.book, "fence": fence})["ok"] is True)

    def _upload(self, rows, ticket=None):
        if not self._allowed() or self._epoch != self.lease.get("fence"):
            return 0
        body = {"book": self.book, "fence": self._epoch, "seq": self._seq + 1,
                "rows": rows, "ticket": ticket}
        if self.call("ingest", body)["ok"] is not True:
            return 0
        self._seq += 1
        self._last_data = self.clock()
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
        if not self._allowed(poll=True) or not (lease.get("fence") or self.authority or self._backoff):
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
        ticket = lease.get("verify") if not self._backoff else None
        receipt = None
        if ticket and ticket["id"] != self._handled and self.can_refresh(self.book):
            self._handled = ticket["id"]
            receipt = self.producer.refresh(ticket, self.catalogue, ticket["deadline"] - self.clock())
        batch = self.producer.changes()
        now = self.clock()
        state = public_state(batch.health)
        if state == "backoff":
            self._backoff = True
            try:
                if self._pause_file and not self._pause_file.exists():
                    self._pause_file.touch(exist_ok=False)
            finally:
                self.heartbeat()
            return 0
        if (self._backoff and state in READY | {"stale", "syncing"}
                and 0 <= now - batch.at < batch.health.ttl):
            # Only a current producer report can end a transport pause.
            if self._pause_file:
                self._pause_file.unlink(missing_ok=True)
            self._backoff = False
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


def admit(conn, workers):
    deadline = time.monotonic() + SEND_WINDOW
    data = b""
    while len(data) < 72 and not data.endswith(b"\n"):
        conn.settimeout(max(0., deadline - time.monotonic()))
        part = conn.recv(72 - len(data))
        require(part)
        data += part
    match = re.fullmatch(rb"(permit|begin|valid|ready) ([a-z][a-z0-9_]{0,31})(?: ([a-f0-9]{32}))?\n", data)
    if not match or not (worker := workers.get(match[2].decode("ascii"))):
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
