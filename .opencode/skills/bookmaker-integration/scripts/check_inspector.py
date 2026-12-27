#!/usr/bin/env python3
"""Odds Inspector compatibility check for a bookmaker integration (offline, deterministic, no bookmaker traffic).

Run from the repository root with the project interpreter:
    python .opencode/skills/bookmaker-integration/scripts/check_inspector.py <key> [--inspector <worktree>]

Part 1 – contract (always): the fixtures of `tests.recorded()` travel exactly the way the inspector reads them
(collector OddsStore -> `/odds/v1` JSON via wire.respond -> reader OddsStore) and must arrive lossless (ids,
names, extra, every market incl. unclassified), keep continuity (no-op delta, duplicate, out-of-order, gap,
collector restart, unusable health) and give the arbitrage bridge only markets with Semantics that are open,
fresh and from a usable source.
Part 2 – inspector E2E (when `surebet/inspector` exists in --root or in --inspector <worktree>): starts the real
inspector against a local export of the same fixtures plus a control bookmaker and drives the lifecycle over its
HTTP API: discovery and family, sources, tree, event detail, price move, suspension/reopening, redefinition,
stale, removal, unusable source, burst of updates, export outage, collector restart, inspector restart with
persistent history, and zero outbound connections. Without an inspector in --root it prints
`Inspector E2E: NOT PERFORMED` – VERIFICATION.md must then say so. An explicit --inspector without per-bookmaker
lanes and history (e.g. the first dashboard version) is a FAIL, not NOT PERFORMED.

Exit 0 = every performed check passed. Times in recordings are shifted to "now"; prices are mutated
deterministically – this proves compatibility, not the correctness of the bookmaker's odds.
"""
from __future__ import annotations

import argparse
import http.client
import importlib
import json
import os
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
from contextlib import ExitStack
from dataclasses import asdict, replace
from pathlib import Path

CONTROL = "InspectorCheckControl"           # independent bookmaker in the same export (isolation check)
WAIT_SEC = 20.0
BOOT = """import os, socket, sys, threading
channel = socket.socket(fileno=int(sys.argv.pop(1)))

# The checker keeps its end open through normal shutdown. If killed, it cannot
# reap us; exit this offline child only, without looking up or signalling any PID.
def watch_owner():
    try:
        channel.recv(1)
    finally:
        os._exit(1)

threading.Thread(target=watch_owner, daemon=True).start()
extra = sys.argv.pop(1)
import surebet.bookmakers as b
if extra:
    b.__path__.insert(0, extra)   # the adapter under test, before anything reads the registry
from surebet.inspector import __main__ as inspector

# Report the two real listeners only after both factories have succeeded.
listeners = {}
def report(name, factory):
    def bind(*args, **kwargs):
        server = factory(*args, **kwargs)
        listeners[name] = server.fileno()
        if len(listeners) == 2:
            socket.send_fds(channel, [b"R"], [listeners["api"], listeners["ingest"]])
        return server
    return bind

inspector.make_server = report("api", inspector.make_server)
inspector.make_ingest_server = report("ingest", inspector.make_ingest_server)
sys.exit(inspector.main(sys.argv[1:]))
"""


class Fail(Exception):
    pass


def _shift(fx, d):
    ts = lambda v: None if v is None else v + d                     # noqa: E731
    return replace(fx, confirmed_at=fx.confirmed_at + d, observed_at=fx.observed_at + d if fx.observed_at else 0.0,
                   source_ts=ts(fx.source_ts), start=ts(fx.start),
                   markets=tuple(replace(m, observed_at=m.observed_at + d if m.observed_at else 0.0,
                                         source_ts=ts(m.source_ts), confirmed_at=ts(m.confirmed_at))
                                 for m in fx.markets))


def _plain(fx) -> str:
    """Everything incl. extra (asdict ignores compare=False); confirmed_at is set by the collector at publish."""
    return json.dumps(asdict(replace(fx, confirmed_at=0.0)), sort_keys=True, default=str)


def _priced(s) -> bool:
    return s.price is not None and s.price > 1


def _set_price(fx, mid, sid, price):
    return replace(fx, markets=tuple(
        replace(m, selections=tuple(replace(s, price=price) if s.id == sid else s for s in m.selections))
        if m.id == mid else m for m in fx.markets))


def _set_market(fx, mid, **kw):
    return replace(fx, markets=tuple(replace(m, **kw) if m.id == mid else m for m in fx.markets))


class Collector:
    """Collector side: OddsStore fed through BatchBuilder like a real adapter; `state` = what it publishes."""

    def __init__(self, bookmaker: str):
        from surebet.ingestion.store import OddsStore
        self.bookmaker, self.store, self.builders = bookmaker, OddsStore(), {}
        self.state: dict[str, dict] = {}

    def publish(self, source: str, health=None, coverage=None):
        from surebet.ingestion.adapter import BatchBuilder, Item
        from surebet.ingestion.contract import Health
        now = time.time()
        b = self.builders.setdefault(source, BatchBuilder(self.bookmaker, source))
        items = [Item(fx.id, replace(fx, confirmed_at=0.0), now, lambda fx=fx: replace(fx, confirmed_at=now))
                 for fx in self.state[source].values()]
        st = self.store.apply(b.build(items, health or Health(True, "connected", ttl=60), coverage))
        if st.resync:
            b.reset()
        return st


class Reader:
    """Reader side like the inspector/RemoteAdapter: cursor (epoch, after), JSON round trip, own OddsStore."""

    def __init__(self, bookmaker: str):
        from surebet.ingestion.store import OddsStore
        self.bookmaker, self.store, self.cursor = bookmaker, OddsStore(), {}

    def fetch(self, col: Collector, source: str):
        from surebet.ingestion import contract, wire
        epoch, after = self.cursor.get(source, (None, None))
        q = {"bookmaker": self.bookmaker, "source": source}
        if epoch:
            q.update(epoch=epoch, after=str(after))
        code, data = wire.respond(col.store, wire.PREFIX + "changes", q)
        if code != 200:
            raise Fail(f"/odds/v1/changes {source}: HTTP {code} {data}")
        return contract.from_json(json.loads(json.dumps(data, ensure_ascii=False)))

    def apply(self, b):
        st = self.store.apply(b)
        self.cursor[b.source] = (None, None) if st.resync else (b.epoch, b.seq)
        return st

    def read(self, col: Collector, source: str):
        b = self.fetch(col, source)
        return b, self.apply(b)

    def view(self, source: str):
        return next((v for v in self.store.sources(self.bookmaker) if v.source == source), None)


def load(key: str):
    from surebet.ingestion import registry
    info = registry.infos()[key]
    rows = importlib.import_module(f"surebet.bookmakers.{key}.tests").recorded()
    base = {}
    for _label, fixtures in rows:
        for fx in fixtures:
            base[fx.id] = fx                                    # later recording of the same fixture wins
    now = time.time()
    state: dict[str, dict] = {}
    for fid, fx in base.items():
        state.setdefault("live" if fx.live else "prematch", {})[fid] = _shift(fx, now - fx.confirmed_at)
    return info, state


def pick_target(state):
    """(source, fixture, market, selection): prefer an open classified market with a price."""
    from surebet.ingestion.contract import OPEN
    best = None
    for src, fxs in state.items():
        for fx in fxs.values():
            for m in fx.markets:
                for s in m.selections:
                    if not _priced(s):
                        continue
                    rank = (m.semantics is not None and m.status == OPEN and fx.status == OPEN, len(fx.markets))
                    if best is None or rank > best[0]:
                        best = (rank, src, fx, m, s)
    if best is None:
        raise Fail("recorded() has no selection with a price – nothing to observe")
    return best[1:]


def contract_checks(key: str, info, state, notes: list[str]) -> None:
    from surebet.ingestion import bridge, registry
    from surebet.ingestion.contract import OPEN, SUSPENDED, Health
    from surebet.ingestion.store import DUPLICATE, GAP
    bk = info.bookmaker

    # 1. identity
    if not info.bookmaker or not info.family:
        raise Fail("INFO.bookmaker and INFO.family must be set (inspector tab + arbitrage family)")
    same_id = [k for k, i in registry.infos().items() if i.bookmaker == bk and k != key]
    if same_id:
        raise Fail(f"INFO.bookmaker {bk!r} also used by {same_id} – one identity per adapter")
    kin = sorted(i.bookmaker for k, i in registry.infos().items() if i.family == info.family and k != key)
    notes.append(f"identity {bk} family={info.family}" + (f" shared with {kin} (never arbitraged together)" if kin else ""))
    modes = {"prematch": info.prematch, "live": info.live}
    for mode, declared in modes.items():
        if declared and mode not in state:
            notes.append(f"INFO.{mode}=True but recorded() has no {mode} fixture – {mode} representation is "
                         f"NOT exercised; state it in VERIFICATION.md")
        if not declared:
            notes.append(f"{mode} not supported (INFO.{mode}=False) – the inspector shows no {mode} source")
        if mode in state and not declared:
            raise Fail(f"recorded() has {mode} fixtures but INFO.{mode}=False")

    # 2. lossless transport, all markets kept
    col, rd = Collector(bk), Reader(bk)
    col.state = {s: dict(f) for s, f in state.items()}
    for src in col.state:
        col.publish(src)
        b, st = rd.read(col, src)
        if b.kind != "snapshot" or st.status != "applied":
            raise Fail(f"{src}: first read must be an applied snapshot, got {b.kind}/{st.status} {st.detail}")
        got = {fx.id: fx for fx in rd.view(src).fixtures}
        bad = [fid for fid, fx in col.state[src].items() if fid not in got or _plain(got[fid]) != _plain(fx)]
        if bad:
            raise Fail(f"{src}: {len(bad)} fixture(s) differ after /odds/v1 round trip (lost market, id, name or "
                       f"extra), e.g. {bad[:5]}")
        markets = sum(len(fx.markets) for fx in got.values())
        unclassified = sum(m.semantics is None for fx in got.values() for m in fx.markets)
        notes.append(f"{src}: {len(got)} fixtures, {markets} markets ({unclassified} unclassified) lossless over /odds/v1")

    # 3. arbitrage sees only classified, open, fresh markets of usable sources
    def exported():
        now, out = time.time(), set()
        for live in (False, True):
            for ev in bridge.export(rd.store, bk, live, now)[0]:
                for outcomes in ev.markets.values():
                    for quotes in outcomes.values():
                        out.update(q.trace for q in quotes)
        return out

    index = {(src, m.id): (fx, m) for src, fxs in col.state.items() for fx in fxs.values() for m in fx.markets}
    traces = exported()
    for tr in traces:
        src, mid, sid = tr.split("|", 2)
        fx, m = index[(src, mid)]
        if m.semantics is None or m.status != OPEN:
            raise Fail(f"arbitrage export contains {tr} (semantics={m.semantics}, status={m.status})")
    if not traces:
        notes.append("bridge.export gave no quotes for the recordings (no classified market with a known sport?)")

    # 4. continuity
    src, fx, m, s = pick_target(col.state)
    col.publish(src)
    b, st = rd.read(col, src)
    if b.fixtures or b.removed:
        raise Fail(f"{src}: unchanged state produced a delta with {len(b.fixtures)} fixtures – artificial changes")
    new = round(s.price * 1.05 + 0.01, 2)
    col.state[src][fx.id] = _set_price(col.state[src][fx.id], m.id, s.id, new)
    col.publish(src)
    d1 = rd.fetch(col, src)
    if [f.id for f in d1.fixtures] != [fx.id]:
        raise Fail(f"{src}: price change of one selection must give a delta with exactly that fixture")
    rd.apply(d1)
    if rd.apply(d1).status != DUPLICATE:
        raise Fail(f"{src}: re-applied delta was not recognised as duplicate")
    col.state[src][fx.id] = _set_price(col.state[src][fx.id], m.id, s.id, round(new + 0.1, 2))
    col.publish(src)
    rd.read(col, src)
    rd.apply(d1)                                                # out of order: older delta after a newer one
    cur = {f.id: f for f in rd.view(src).fixtures}[fx.id]
    price = {(mm.id, ss.id): ss.price for mm in cur.markets for ss in mm.selections}[(m.id, s.id)]
    if price != round(new + 0.1, 2):
        raise Fail(f"{src}: out-of-order delta overwrote the newer price ({price})")
    col.state[src][fx.id] = _set_market(col.state[src][fx.id], m.id, status=SUSPENDED)
    col.publish(src)
    lost = rd.fetch(col, src)                                   # delivered, never applied (lost on the way)
    col.publish(src)
    keep, rd.cursor[src] = rd.cursor[src], (lost.epoch, lost.seq)
    nxt = rd.fetch(col, src)
    rd.cursor[src] = keep
    if rd.apply(nxt).status != GAP or rd.view(src).usable:
        raise Fail(f"{src}: a sequence gap must make the source unusable")
    if any(t.startswith(src + "|") for t in exported()):
        raise Fail(f"{src}: arbitrage still exports quotes of a source with a gap")
    b, st = rd.read(col, src)
    if b.kind != "snapshot" or not rd.view(src).usable:
        raise Fail(f"{src}: recovery after a gap must be a snapshot that makes the source usable again")
    if f"{src}|{m.id}|{s.id}" in exported():
        raise Fail(f"{src}: suspended market {m.id} reached the arbitrage export")
    restarted = Collector(bk)
    restarted.state = col.state
    restarted.publish(src)
    b, st = rd.read(restarted, src)
    if b.kind != "snapshot" or not st.resync and st.status != "applied":
        raise Fail(f"{src}: collector restart (new epoch) must be read as a snapshot, got {b.kind}/{st.status}")
    restarted.publish(src, Health(False, "stale", ("inspector check",)))
    rd.read(restarted, src)
    if rd.view(src).usable or any(t.startswith(src + "|") for t in exported()):
        raise Fail(f"{src}: Health.usable=False must stop the source and its quotes")
    notes.append("contract: no-op delta empty, duplicate/out-of-order ignored, gap -> unusable -> snapshot, "
                 "restart -> snapshot, suspended/unusable excluded from arbitrage")


# ---------------------------------------------------------------- inspector E2E

LOOPBACK = "127.0.0.1"


class Trap(socketserver.TCPServer):
    """Proxy that only counts connections: the inspector runs with HTTP(S)_PROXY pointing here and NO_PROXY for
    localhost, so any outbound HTTP attempt shows up as a hit."""

    def __init__(self):
        super().__init__((LOOPBACK, 0), socketserver.BaseRequestHandler)
        self.hits = 0
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def verify_request(self, request, client_address):
        self.hits += 1
        return False

    def close(self):
        self.shutdown()
        self.server_close()

    @property
    def url(self) -> str:
        return f"http://{LOOPBACK}:{self.server_address[1]}"


class Inspector:
    def __init__(self, inspector_root: Path, extra_path: str, export_url: str, workdir: str, trap: Trap):
        self.listeners = []
        self.owner = None
        self.args = [extra_path, "--only-export", "--export", export_url, "--host", LOOPBACK, "--port", "0",
                     "--ingest-host", LOOPBACK, "--ingest-port", "0", "--history-dir", os.path.join(workdir, "history")]
        self.env = {"HOME": workdir, "TMPDIR": tempfile.gettempdir(), "PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1",
                    "PHASE_B_LIVE_EXECUTION": "0", "live_enabled": "0",
                    "PYTHONPATH": str(inspector_root), "BOOKMAKERS": "", "INGEST_REMOTE": "",
                    "HTTP_PROXY": trap.url, "HTTPS_PROXY": trap.url, "ALL_PROXY": trap.url,
                    "http_proxy": trap.url, "https_proxy": trap.url, "NO_PROXY": f"{LOOPBACK},localhost",
                    "no_proxy": f"{LOOPBACK},localhost"}
        self.workdir, self.proc = workdir, None

    def start(self):
        if self.proc is not None:
            raise Fail("inspector already started")
        # Pin the child's actual sockets until stop(): even a crash cannot redirect a request
        # to an unrelated process that acquired a previously advertised port.
        deadline = time.monotonic() + 30
        self.owner, child = socket.socketpair()
        try:
            with child:
                cmd = [sys.executable, "-c", BOOT, str(child.fileno()), *self.args]
                self.proc = subprocess.Popen(cmd, cwd=self.workdir, env=self.env, pass_fds=(child.fileno(),),
                                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                child.close()
                self.owner.settimeout(max(0.001, deadline - time.monotonic()))
                ready, self.listeners, _, _ = socket.recv_fds(self.owner, 1, 2)
            if ready != b"R" or len(self.listeners) != 2:
                raise Fail("inspector did not start both listeners")
            self.port, self.ingest_port = map(self._port, self.listeners)

            def ready_api():
                remaining = deadline - time.monotonic()
                return remaining > 0 and self.get("/api/books", timeout=min(5, remaining))

            until(ready_api, "inspector HTTP API", deadline - time.monotonic())
        except BaseException:
            self.stop(check=False)
            raise

    @staticmethod
    def _port(fd):
        with socket.fromfd(fd, socket.AF_INET, socket.SOCK_STREAM) as listener:
            host, port = listener.getsockname()
            if (host != LOOPBACK or not port
                    or listener.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_STREAM):
                raise Fail("invalid inspector listener")
            return port

    def stop(self, *, check=True):
        try:
            if self.proc:
                try:
                    self.proc.terminate()
                    rc = self.proc.wait(15)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=5)
                    if check:
                        raise Fail("inspector shutdown timed out") from None
                    return
                except BaseException:
                    self.proc.kill()
                    self.proc.wait(timeout=5)
                    raise
                if check and rc:
                    raise Fail(f"inspector exited (rc {rc})")
        finally:
            self.proc = None
            if self.owner is not None:
                self.owner.close()
                self.owner = None
            while self.listeners:
                os.close(self.listeners.pop())

    def get(self, path: str, *, timeout=5, **params):
        if not self.listeners:
            raise Fail("inspector is not running")
        if self.proc.poll() is not None:
            raise Fail(f"inspector exited (rc {self.proc.returncode})")
        conn = http.client.HTTPConnection(LOOPBACK, self.port, timeout=timeout)
        try:
            conn.request("GET", f"{path}?{urllib.parse.urlencode(params)}")
            with conn.getresponse() as r:
                if r.status != 200:
                    raise Fail(f"inspector HTTP {r.status}")
                return json.loads(r.read())
        except OSError as exc:
            if self.proc.poll() is not None:
                raise Fail(f"inspector exited (rc {self.proc.returncode})") from exc
            raise
        finally:
            conn.close()

    def book(self, bk: str):
        d = self.get("/api/books") or {}
        return next((r for r in d.get("books", []) if r["bookmaker"] == bk), None)

    def feed(self, bk: str, **params):
        return (self.get("/api/feed", bk=bk, limit=2000, **params) or {}).get("entries", [])


def until(fn, what: str, timeout: float = WAIT_SEC):
    end = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < end:
        try:
            v = fn()
            if v:
                return v
        except OSError as exc:
            last_error = exc
        time.sleep(max(0, min(0.2, end - time.monotonic())))
    raise Fail(f"inspector: timed out waiting for {what}") from last_error


def control_fixture():
    from surebet.ingestion.contract import Fixture, Market, Selection
    now = time.time()
    sels = (Selection("1", "1", 2.0), Selection("X", "X", 3.4), Selection("2", "2", 3.6))
    return Fixture("ctl-1", "Control A – Control B", "check", now, 3600, (Market("ctl-m", "check market", sels),),
                   competition="check", home="Control A", away="Control B", start=now + 7200)


def inspector_checks(key: str, info, state, inspector_root: Path, root: Path, notes: list[str]) -> None:
    with tempfile.TemporaryDirectory(prefix="inspector-check-") as work:
        _run_inspector(key, info, state, inspector_root, root, notes, work)


def _run_inspector(key, info, state, inspector_root, root, notes, work):
    from surebet.ingestion import wire
    from surebet.ingestion.contract import Coverage, Health, OPEN, SUSPENDED
    bk = info.bookmaker
    extra = ""
    if inspector_root.resolve() != root.resolve():              # adapter lives elsewhere: expose only its package
        extra = os.path.join(work, "pkgs")
        os.makedirs(extra)
        os.symlink(root / "surebet" / "bookmakers" / key, os.path.join(extra, key))
    col, ctl = Collector(bk), Collector(CONTROL)
    col.state = {s: dict(f) for s, f in state.items()}
    ctl.state = {"prematch": {"ctl-1": control_fixture()}}

    class Both:                                                  # one export serving both collectors
        def __init__(self):
            self.cur = col

        def sources(self, *a, **k):
            return col.store.sources(*a, **k) + ctl.store.sources(*a, **k)

        def changes(self, bookmaker, *a, **k):
            return (ctl.store if bookmaker == CONTROL else self.cur.store).changes(bookmaker, *a, **k)

    both = Both()
    with ExitStack() as stack:
        export = stack.enter_context(wire.serve(both, port=0))
        stack.callback(export.shutdown)
        trap = Trap()
        stack.callback(trap.close)
        insp = Inspector(inspector_root, extra, f"http://{LOOPBACK}:{export.server_port}", work, trap)
        stack.push(lambda exc_type, *_: insp.stop(check=exc_type is None))
        declared = {src: len(f) for src, f in col.state.items()}
        for src in col.state:
            col.publish(src, coverage=Coverage(declared={"fixtures": declared[src]}, complete=True))
        ctl.publish("prematch")
        insp.start()

        # discovery, family, sources
        row = until(lambda: (r := insp.book(bk)) and len(r["sources"]) == len(col.state) and r["state"] == "ok" and r,
                    f"tab {bk} with {len(col.state)} usable source(s)")
        if row["family"] != info.family:
            raise Fail(f"inspector family {row['family']!r} != INFO.family {info.family!r}")
        for s in row["sources"]:
            if s["fixtures"] != declared[s["source"]]:
                raise Fail(f"inspector source {s['source']}: {s['fixtures']} fixtures, published {declared[s['source']]}")
            if s["live"] != (declared[s["source"]] if s["source"] == "live" else 0):
                raise Fail(f"inspector source {s['source']}: PREMATCH/LIVE split wrong ({s['live']} live)")
        if until(lambda: insp.book(CONTROL), "control bookmaker tab")["family"] == row["family"]:
            raise Fail("control bookmaker got the adapter's family")

        # tree and event detail
        tree = insp.get("/api/tree", bk=bk)
        want = {(src, fid) for src, f in col.state.items() for fid in f}
        if {(e["src"], e["id"]) for e in tree["events"]} != want:
            raise Fail("inspector tree differs from published fixtures")
        for e in tree["events"]:
            fx = col.state[e["src"]][e["id"]]
            if (e["sport"], e["comp"], e["markets"], e["live"]) != (fx.sport, fx.competition, len(fx.markets), fx.live):
                raise Fail(f"inspector tree row {e['id']} differs (sport/competition/markets/live)")
        src, fx, m, s = pick_target(col.state)
        ev = insp.get("/api/event", bk=bk, src=src, fid=fx.id)
        if [x["id"] for x in ev["markets"]] != [x.id for x in fx.markets]:
            raise Fail(f"event {fx.id}: inspector markets differ from the contract (all markets must be kept)")
        for got, mk in zip(ev["markets"], fx.markets):
            if [(x["id"], x["price"]) for x in got["selections"]] != [(x.id, x.price) for x in mk.selections]:
                raise Fail(f"event {fx.id} market {mk.id}: selections/prices differ")
            if mk.semantics is None and (got["key"] is not None or got["why"] != "unclassified"):
                raise Fail(f"event {fx.id} market {mk.id}: unclassified market shown as arbitrage-eligible")
        if json.loads(json.dumps(dict(fx.extra), default=str)) != ev["extra"]:
            raise Fail(f"event {fx.id}: Fixture.extra (native ids/provenance) not preserved")
        unclassified = sum(mk.semantics is None for mk in fx.markets)
        ctl_seq = insp.book(CONTROL)["feed"]["seq"]

        # lifecycle
        def publish():
            col.publish(src)

        def entry(kind, **match):
            return until(lambda: next((e for e in insp.feed(bk, kinds=kind, fid=fx.id)
                                       if all(e.get(k) == v for k, v in match.items())), None), f"feed {kind} {match}")

        old, new = s.price, round(s.price * 1.05 + 0.01, 2)
        col.state[src][fx.id] = _set_price(col.state[src][fx.id], m.id, s.id, new)
        publish()
        first = entry("price_up", si=s.id, o=old, n=new)
        sel = lambda: next(x for x in next(x for x in insp.get("/api/event", bk=bk, src=src, fid=fx.id)["markets"]  # noqa: E731
                                           if x["id"] == m.id)["selections"] if x["id"] == s.id)
        if sel()["move"][:2] != [old, new]:
            raise Fail("event detail does not show the observed previous/current price")
        col.state[src][fx.id] = _set_market(col.state[src][fx.id], m.id, status=SUSPENDED)
        publish()
        entry("market_suspended", m=m.id)
        col.state[src][fx.id] = _set_market(col.state[src][fx.id], m.id, status=OPEN)
        publish()
        entry("market_reopened", m=m.id)
        col.state[src][fx.id] = _set_market(col.state[src][fx.id], m.id, name=m.name + " (check)")
        publish()
        entry("market_redefined", m=m.id)
        if sel()["move"] is not None:
            raise Fail("redefined market still shows a price move from its previous meaning")
        col.state[src][fx.id] = _set_market(col.state[src][fx.id], m.id, confirmed_at=time.time() - 3600, max_age=60)
        publish()
        until(lambda: next(x for x in insp.get("/api/event", bk=bk, src=src, fid=fx.id)["markets"]
                           if x["id"] == m.id)["expires"] < time.time(), "stale market (expires in the past)")
        col.state[src][fx.id] = _set_market(col.state[src][fx.id], m.id, confirmed_at=None, max_age=None)
        publish()
        other = next(((sr, fid) for sr, f in col.state.items() for fid in f if fid != fx.id), None)
        if other:
            del col.state[other[0]][other[1]]
            col.publish(other[0])
            until(lambda: any(e["f"] == other[1] for e in insp.feed(bk, kinds="event_removed")), "event_removed")
        else:
            notes.append("only one recorded fixture – removal not exercised")
        col.publish(src, Health(False, "stale", ("inspector check",)))
        until(lambda: any(not x["usable"] for x in insp.book(bk)["sources"] if x["source"] == src), "unusable source")
        until(lambda: insp.feed(bk, kinds="src_unusable"), "feed src_unusable")
        publish()
        until(lambda: all(x["usable"] for x in insp.book(bk)["sources"]), "source usable again")

        # burst: every fixture's first price moves 40 times, back to back
        firsts = {(sr, f.id): next(((mk.id, se.id, se.price) for mk in f.markets for se in mk.selections
                                    if _priced(se)), None) for sr, fs in col.state.items() for f in fs.values()}
        firsts = {k: v for k, v in firsts.items() if v}
        t0 = time.monotonic()
        for i in range(40):
            for (sr, fid), (mid, sid, p) in firsts.items():
                col.state[sr][fid] = _set_price(col.state[sr][fid], mid, sid, round(p + 0.01 * (i % 7 + 1), 2))
            for sr in col.state:
                col.publish(sr)
        last = {k: round(p + 0.01 * (39 % 7 + 1), 2) for k, (_m, _s, p) in firsts.items()}
        sample = list(firsts)[:25]

        def settled():
            for sr, fid in sample:
                mid, sid, _p = firsts[(sr, fid)]
                d = insp.get("/api/event", bk=bk, src=sr, fid=fid)
                got = next(x for x in next(x for x in d["markets"] if x["id"] == mid)["selections"] if x["id"] == sid)
                if got["price"] != last[(sr, fid)]:
                    return False
            return True
        until(settled, "final prices after the burst", 60)
        notes.append(f"burst: 40 rounds x {len(firsts)} fixtures settled in {time.monotonic() - t0:.1f} s")
        if insp.book(CONTROL)["feed"]["seq"] != ctl_seq:
            raise Fail("control bookmaker's history changed while only the adapter's data changed (lanes not isolated)")

        # export outage, collector restart, inspector restart
        # Reject TCP connections during the outage without releasing the export port.
        accept = export.verify_request
        export.verify_request = lambda *_: False
        until(lambda: insp.feed(bk, kinds="src_unreachable"), "src_unreachable after export outage")
        export.verify_request = accept
        until(lambda: insp.feed(bk, kinds="src_reachable"), "src_reachable after export is back")
        moves = len(insp.feed(bk, kinds="price_up,price_down"))
        restarted = Collector(bk)
        restarted.state = col.state
        for sr in restarted.state:
            restarted.publish(sr)
        both.cur = restarted
        until(lambda: insp.feed(bk, kinds="src_resync"), "src_resync after collector restart")
        time.sleep(2)
        if len(insp.feed(bk, kinds="price_up,price_down")) != moves:
            raise Fail("collector restart with unchanged prices produced price moves")
        epoch = insp.book(bk)["feed"]["epoch"]
        insp.stop()
        insp.start()
        until(lambda: (r := insp.book(bk)) and r["feed"] and r["feed"]["epoch"] == epoch, "same history epoch after restart")
        if not any(e["q"] == first["q"] for e in insp.feed(bk, kinds="price_up", fid=fx.id)):
            raise Fail("history before the inspector restart was not kept")
        diag = insp.get("/api/diag", bk=bk)
        if not diag.get("resources") or not diag["resources"]["history"]["rows"]:
            raise Fail("diagnostics do not report the bookmaker's own history")
        if trap.hits:
            raise Fail(f"inspector attempted {trap.hits} outbound connection(s)")
        notes.append(f"inspector E2E: tab/family/sources/tree/event ({len(fx.markets)} markets, {unclassified} "
                     f"unclassified) ok; price move, suspend, reopen, redefine, stale, removal, unusable, burst, "
                     f"outage, collector restart, inspector restart with history, 0 outbound connections")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("key")
    ap.add_argument("--root", type=Path, default=Path.cwd())
    ap.add_argument("--inspector", type=Path, help="worktree with surebet/inspector")
    ap.add_argument("--contract-only", action="store_true", help="skip the inspector E2E (reported as NOT PERFORMED)")
    a = ap.parse_args()
    root = a.root.resolve()
    sys.path.insert(0, str(root))
    notes: list[str] = []
    try:
        info, state = load(a.key)
        if not state:
            raise Fail("recorded() returned no fixtures")
        contract_checks(a.key, info, state, notes)
        insp = (a.inspector or root).resolve()
        lanes = insp / "surebet" / "inspector" / "history.py"
        if a.inspector and not a.contract_only and not lanes.exists():
            raise Fail(f"--inspector {insp} is not a compatible Odds Inspector (no {lanes.relative_to(insp)}: "
                       f"needs per-bookmaker lanes and persistent history)")
        if a.contract_only or not lanes.exists():
            why = "--contract-only" if a.contract_only else f"no surebet/inspector with history in {insp}"
            print("\n".join(f"note: {n}" for n in notes))
            print(f"\nOK (contract only): {a.key} is compatible with /odds/v1 as the inspector reads it.\n"
                  f"Inspector E2E: NOT PERFORMED ({why}). Run with --inspector <compatible worktree> "
                  f"or record the reason in VERIFICATION.md.")
            return 0
        inspector_checks(a.key, info, state, insp, root, notes)
    except Exception as exc:                                      # noqa: BLE001 – any crash is a failed check
        print("\n".join(f"note: {n}" for n in notes))
        # A failed check may contain response data. Report the assertion site, never the payload.
        site = traceback.extract_tb(exc.__traceback__)[-1]
        print(f"\nFAIL: {type(exc).__name__} in {site.name} at line {site.lineno}")
        return 1
    print("\n".join(f"note: {n}" for n in notes))
    print(f"\nOK: {a.key} passes the Odds Inspector compatibility check (contract + inspector E2E, {insp})")
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda sig, _: sys.exit(128 + sig))
    signal.signal(signal.SIGHUP, lambda sig, _: sys.exit(128 + sig))
    sys.exit(main())
