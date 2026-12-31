"""Two independent supervisors, authenticated frames and virtual time. No external I/O."""
import errno
import itertools
import json
import os
import random
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import requests
from urllib3.exceptions import NewConnectionError

from ..bookmaker_config import load_source_budgets
from ..ingestion import bridge, wire
from ..ingestion.contract import Batch, Health
from ..ingestion.refresh import RefreshRequest, extract_market_confirmations
from ..ingestion.registry import infos
from ..ingestion.store import APPLIED, OddsStore
from . import Channel, Worker
from .peer import Peer
from .protocol import REQUEST
from .schema import native, registered
from .tests import BACK, MAC, fixture as sample
from .worker import Gate, Producer, admit


def fixture(at):
    fx = sample(at)
    market, = fx.markets
    return replace(fx, start=1_000_000., sport="tennis", home="North", away="South",
                   markets=(replace(market, semantics=replace(market.semantics, scope="na")),))


class Source:
    def __init__(self, book, clock):
        self.book, self.clock = book, clock

    def coop_info(self):
        return 200, wire.coop_info(infos()[self.book].bookmaker)

    def collected(self):
        return []

    def changes(self):
        now = self.clock()
        return Batch(infos()[self.book].bookmaker, "prematch", "local", 1, "snapshot",
                     now, Health(True, "connected"), fixtures=(fixture(now),))

    def refresh(self, ticket, catalogue, remaining):
        if self.admit():
            return extract_market_confirmations(fixture(self.clock()), market_ids=("2",),
                                                selection_ids=("12",))[0]["2"]


class DelayedSource(Source):
    """One outstanding request; older fences cannot complete into a new lease."""
    pending = completed = None

    def coop_info(self):
        # The current native producer deliberately does not advertise v3 evidence.
        return 503, {"error": "unavailable"}

    def changes(self):
        batch = super().changes()
        if self.completed == self.clock():
            return batch
        return replace(batch, kind="delta", after=0, fixtures=())

    def advance(self, worker):
        if self.pending and self.clock() >= self.pending[0]:
            if worker.valid(self.pending[1]):
                self.completed = self.clock()
            self.pending = None
        if not self.pending and admit_start(worker):
            delay = 9. if self.completed is None else .75
            self.pending = self.clock() + delay, worker.lease["fence"]
            return True
        return False


def admit_start(worker):
    return worker.begin(None) if native(worker.book) else worker.permit()


class PairHarness(unittest.TestCase):
    primary = "doxxbet"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.new_pair(Path(temp.name))

    def new_pair(self, root):
        self.root = root
        self.now = 1000.
        self.skew = {MAC: 0., BACK: 0.}
        self.limits = {self.primary: 6., "nike": 4., "synottip": 1.}
        self.gates = {n: dict(self.limits) for n in (MAC, BACK)}
        self.key = secrets.token_bytes(32)
        self.channels, self.peers, self.workers = {}, {}, {}
        self.traffic, self.starts = [], []
        self.link = "up"
        for node in (MAC, BACK):
            self.boot(node)
        self.now += 23

    def boot(self, node, source=Source, **options):
        state = self.root / node
        state.mkdir(exist_ok=True)
        clock = lambda: self.now + self.skew[node]
        self.channels[node] = Channel(self.key, clock, failover=True)
        gate = self.gates[node]
        if isinstance(gate, dict):
            gate = gate.get
        self.peers[node] = peer = Peer(
            node, self.limits, state, gate, clock=clock,
            monotonic=lambda: self.now, rpc=self.rpc if node == MAC else None, **options)
        self.workers[node] = {book: Worker(book, gate, peer.local, source(book, clock), clock=clock,
                                          monotonic=lambda: self.now, authority=peer.view,
                                          state=state, budget_wait=peer.budget_wait)
                              for book in self.limits}
        for book in self.limits:
            peer.view.catalogue(book, fixture(clock() - 1))

    def rpc(self, op, body, **kwargs):
        channel = self.channels[MAC]
        raw = channel.request(op, body, **kwargs)
        self.traffic.append((op, raw))
        if self.link == "down":
            raise ConnectionError
        reply = self.channels[BACK].receive(raw, self.peers[BACK])
        if self.link == "one-way":
            raise TimeoutError
        return channel.reply(raw, reply)

    def step(self, nodes=(MAC, BACK), *, skip=()):
        self.now += .25
        if MAC in nodes:
            self.peers[MAC].discover()
        owners = {}
        for node in nodes:
            for book, worker in self.workers[node].items():
                worker.heartbeat()
                if book not in skip and admit_start(worker):
                    owners.setdefault(book, set()).add(node)
                    self.starts.append((self.now, node, book))
                    self.assertEqual(worker.pump(), 0 if native(book) else 1)
        return owners

    def owners(self, book):
        return {node for node, group in self.workers.items()
                if (fence := group[book].lease.get("fence")) and group[book].valid(fence)}

    def paired(self):
        for _ in range(28):
            self.step()
        self.assertEqual(self.owners(self.primary), {MAC})
        self.assertEqual(self.owners("nike"), {BACK})

    def guarded_pair(self):
        self.limits[self.primary] = load_source_budgets()[self.primary].legacy_operating_rps
        for node in (MAC, BACK):
            path = self.root / node
            gate = self.gates[node] = Gate(path / "policy", path / "guard", path / "sites", path / "denials",
                                           {book: path / f"{book}.access" for book in self.limits})
            gate.config.write_text(json.dumps({"schema": "surebet-bookmakers-config/1",
                "bookmakers": {k: {"enabled": True, "desired_max_rps": v} for k, v in self.limits.items()}}))
            gate.approval.touch()
            gate.sites.write_text('{"version":1,"sites":{}}')
            gate.denials.write_text("{}")
            self.boot(node)
        self.now += 23
        self.paired()

    def budget(self, books=None):
        for book in self.limits if books is None else books:
            cap = self.limits[book]
            stamps = [at for at, _, key in self.starts if key == book]
            self.assertTrue(stamps)
            for at in stamps:
                self.assertLessEqual(sum(at <= t < at + 1.15 for t in stamps), cap, book)

    @contextmanager
    def marker_disk_full(self, node, stage, suffix=".pause.tmp"):
        """Fail only the selected marker operation on one peer."""
        original = getattr(Path, stage)
        faults = []

        def fail(path, *args, **kwargs):
            if path.parent == self.root / node and path.name.endswith(suffix):
                faults.append(path)
                raise OSError(errno.ENOSPC, "full")
            return original(path, *args, **kwargs)

        with patch.object(Path, stage, fail):
            yield
        self.assertTrue(faults)

    def assert_no_stop(self, book):
        for node, peer in self.peers.items():
            self.assertNotIn(book, peer._halted)
            self.assertFalse((self.root / node / f"{book}.stop").exists())
            self.assertFalse(self.workers[node][book]._stop.is_set())

    def connect_store(self, worker, store):
        token = secrets.token_hex(24)
        server = wire.serve(store, port=0, token=token)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        worker.producer = Producer(worker.book, server.server_port, "prematch", token, pauses=True)
        self.addCleanup(worker.producer.close)
        if native(worker.book):
            worker.producer.coop_info = Source(worker.book, worker.clock).coop_info

    def connect_error(self, cause=None):
        """Let urllib3 and requests build their own exception chain, without DNS or a socket."""
        if cause is None:
            cause = ConnectionRefusedError(errno.ECONNREFUSED, "refused")
        with requests.Session() as session, \
                patch("urllib3.util.connection.create_connection", side_effect=cause), \
                patch("socket.getaddrinfo", side_effect=AssertionError("unexpected DNS")):
            session.trust_env = False
            with self.assertRaises(requests.ConnectionError) as caught:
                session.get("https://offline.invalid/", stream=True)
        return caught.exception


class TerminalStop(PairHarness):
    def deny(self, node, book):
        self.gates[node].sites.write_text(json.dumps({"version": 1, "sites": {book: {"state": "denied_403"}}}))
        self.assertEqual(self.gates[node].decision(book), ("stop", None))

    @contextmanager
    def stop_disk_full(self, book, *nodes):
        original = Path.touch
        failed = set()

        def touch(path, *args, **kwargs):
            if path in targets:
                node = path.parent.name
                # The writer must already have cancelled its lease before any failed write.
                self.assertIn(book, self.peers[node]._halted)
                lane = self.peers[node]._lanes.get(book)
                self.assertFalse(lane and lane.fence)
                failed.add(path)
                raise OSError(errno.ENOSPC, "full")
            return original(path, *args, **kwargs)

        targets = {self.root / node / f"{book}.stop" for node in nodes}
        with patch.object(Path, "touch", touch):
            yield
        self.assertEqual(failed, targets)
        self.assertFalse(any(path.exists() for path in targets))

    def paid_permit(self, node, book):
        def paid():
            return sum(p._lanes[book].paid for p in self.peers.values() if book in p._lanes)

        before = paid()
        client, server = socket.socketpair()
        with client, server:
            client.sendall(f"permit {book}\n".encode())
            admit(server, self.workers[node])
            server.shutdown(socket.SHUT_WR)
            reply = client.recv(16)
        self.assertIn(reply, (b"ok\n", b""))
        self.assertEqual(paid() - before, int(bool(reply)))
        return bool(reply)

    def test_hello_hold_enospc_isolates_stop_in_both_orders_and_directions(self):
        root = self.root
        nodes = (MAC, BACK)
        for receiver, origin, (held, stopped) in itertools.product(
                nodes, nodes, ((self.primary, "nike"), ("nike", self.primary))):
            with self.subTest(receiver=receiver, stop_origin=origin, held=held, stopped=stopped):
                self.new_pair(Path(tempfile.mkdtemp(dir=root)))
                self.guarded_pair()
                reporter = BACK if receiver == MAC else MAC
                session = self.peers[MAC]._session
                self.assertTrue(session)
                config = self.gates[reporter].config
                original = config.read_text()
                policy = json.loads(original)
                policy["bookmakers"][held]["enabled"] = False
                config.write_text(json.dumps(policy))
                self.assertEqual(self.gates[reporter].decision(held), ("hold", None))
                self.deny(origin, stopped)

                with self.marker_disk_full(receiver, "touch", f"{held}.{reporter}.hold"):
                    # No lease or heartbeat can carry STOP on behalf of this exchange.
                    self.now += .25
                    try:
                        self.peers[MAC].discover()
                    except OSError as exc:
                        self.fail(f"hold I/O escaped hello: errno={exc.errno}")
                    self.assertTrue(self.peers[MAC]._challenge, "hello did not return a challenge")
                    for node in nodes:
                        self.assertTrue((self.root / node / f"{stopped}.stop").is_file())
                    self.gates[origin].sites.write_text('{"version":1,"sites":{}}')
                    for _ in range(20):  # beyond session expiry and the solo takeover delay
                        for node, book in itertools.product(nodes, (held, stopped)):
                            self.assertFalse(self.paid_permit(node, book))
                        self.assertFalse(self.step().keys() & {held, stopped})
                        self.assertTrue(all(p._session == session for p in self.peers.values()))
                    self.assert_no_stop(held)
                    self.link = "down"
                    self.boot(receiver)
                    self.now += 25
                    grants = set()
                    for _ in range(28):
                        grants.update(self.step((receiver,)))
                    self.assertEqual(grants, {"synottip"})

                # Disk recovery and an unconfirmed probe cannot lift the remote hold.
                config.write_text(original)
                self.link = "up"
                self.peers[MAC].discover()
                self.workers[receiver][held].heartbeat()
                self.assertFalse(self.paid_permit(receiver, held))
                grants = set()
                for _ in range(32):
                    grants.update(self.step())
                self.assertIn(held, grants)
                self.assertNotIn(stopped, grants)
                self.assert_no_stop(held)

    def test_failed_hold_release_does_not_interrupt_hello_or_release_early(self):
        self.guarded_pair()
        held, stopped = self.primary, "nike"
        gate = self.gates[MAC]
        original = gate.config.read_text()
        gate.config.write_text("{}")
        self.peers[MAC].discover()
        gate.config.write_text(original)
        marker = f"{held}.{MAC}.hold"
        self.assertTrue((self.root / BACK / marker).is_file())
        self.deny(BACK, stopped)
        with self.marker_disk_full(BACK, "unlink", marker):
            self.peers[MAC].discover()
            self.assertTrue((self.root / MAC / f"{stopped}.stop").is_file())
            for _ in range(20):
                self.assertFalse(self.step().keys() & {held, stopped})
        grants = set()
        for _ in range(24):
            grants.update(self.step())
        self.assertIn(held, grants)
        self.assertNotIn(stopped, grants)

    def test_unknown_hold_journal_blocks_only_one_book_and_cannot_mask_stop(self):
        self.guarded_pair()
        held, stopped = self.primary, "nike"
        journal = self.root / BACK / f"{held}.{MAC}.hold.pending"
        journal.write_bytes(b"?")
        self.boot(BACK)
        self.now += 25
        self.deny(BACK, stopped)
        grants = set()
        for _ in range(32):
            grants.update(self.step())
        self.assertEqual(grants, {"synottip"})
        self.assertTrue((self.root / MAC / f"{stopped}.stop").is_file())
        self.assertEqual(journal.read_bytes(), b"?")
        self.assert_no_stop(held)

    def test_denial_fences_paid_partner_with_and_without_stop_disk_full(self):
        root = self.root
        for origin, book, full in itertools.product((MAC, BACK), (self.primary, "nike"), (True, False)):
            with self.subTest(origin=origin, book=book, full=full):
                self.new_pair(Path(tempfile.mkdtemp(dir=root)))
                self.guarded_pair()
                partner = BACK if origin == MAC else MAC
                owner, = self.owners(book)
                old = self.workers[owner][book].lease["fence"]
                self.assertTrue(any(key == book and node == owner for _, node, key in self.starts))
                self.deny(origin, book)
                self.assertEqual(self.gates[partner].decision(book)[0], "ready")
                tasks = (self.peers[MAC].discover, self.workers[MAC][book].heartbeat,
                         self.workers[BACK][book].heartbeat)
                retry, grants, errors = {}, [], 0
                failed_nodes = (origin,) if full else ()
                with self.stop_disk_full(book, *failed_nodes):
                    # Independent supervisor retries: a failing task must not hide a solo grant.
                    for tick in range(64):
                        self.now += .25
                        for i, task in enumerate(tasks):
                            if tick >= retry.get(i, 0):
                                try:
                                    task()
                                except OSError as exc:
                                    self.assertEqual(exc.errno, errno.ENOSPC)
                                    errors += 1
                                    retry[i] = tick + 5
                        self.assertEqual(self.link, "up")
                        self.assertFalse(self.paid_permit(origin, book))
                        if self.paid_permit(partner, book):
                            grants.append((tick + 1) * .25)
                            self.workers[partner][book].pump()
                    self.assertEqual(grants, [])
                    self.assertEqual(errors, 0)
                    self.assertTrue((self.root / partner / f"{book}.stop").is_file())
                    self.assertFalse(self.workers[owner][book].valid(old))
                    for peer in self.peers.values():
                        self.assertTrue(peer._session)
                        self.assertEqual(peer._states()[book]["status"], "stop")
                self.gates[origin].sites.write_text('{"version":1,"sites":{}}')
                self.assertNotIn(book, self.step())
                self.assertTrue((self.root / origin / f"{book}.stop").is_file())

    def test_lease_delivers_stop_between_probes_and_retries_without_gate_or_partner(self):
        self.guarded_pair()
        book = "nike"
        worker = self.workers[BACK][book]
        old = worker.lease["fence"]
        self.deny(MAC, book)
        with self.stop_disk_full(book, MAC, BACK):
            self.workers[MAC][book].heartbeat()
            self.assertFalse(worker.valid(old))
            self.assertFalse(self.paid_permit(BACK, book))
            self.gates[MAC].sites.write_text('{"version":1,"sites":{}}')
            self.link = "down"
            self.now += 25
            for peer in self.peers.values():
                self.assertEqual(peer._states()[book]["status"], "stop")
        # The receiver has never seen a local denial. Only its latch can force this retry.
        self.assertNotIn(book, self.step((BACK,)))
        self.assertTrue((self.root / BACK / "nike.stop").is_file())

    def test_restart_in_partition_with_both_stop_writes_still_failing(self):
        self.guarded_pair()
        book = "nike"
        self.peers[MAC].local("pause", dict(book=book, seconds=2))
        self.deny(BACK, book)
        with self.stop_disk_full(book, MAC, BACK):
            self.peers[MAC].discover()
            for peer in self.peers.values():
                self.assertEqual(peer._states()[book]["status"], "stop")
            self.link = "down"
            self.gates[BACK].sites.write_text('{"version":1,"sites":{}}')
            for node in (MAC, BACK):
                self.boot(node)
            self.now += 25
            other = set()
            for _ in range(32):
                grants = self.step()
                self.assertNotIn(book, grants)
                other.update(grants)
            self.assertIn(self.primary, other)
            for peer in self.peers.values():
                self.assertEqual(peer._states()[book]["status"], "stop")
        self.assertNotIn(book, self.step())
        for node in (MAC, BACK):
            self.assertTrue((self.root / node / "nike.stop").is_file())
            self.boot(node)
        self.now += 25
        self.link = "up"
        for _ in range(12):
            self.assertNotIn(book, self.step())

    def test_dangling_stop_marker_is_a_veto_without_following_it(self):
        self.paired()
        marker = self.root / BACK / "nike.stop"
        marker.symlink_to("missing")
        self.boot(BACK)
        self.now += 25
        for _ in range(12):
            self.assertNotIn("nike", self.step())
        self.assertTrue(marker.is_symlink())
        self.assertFalse(marker.exists())
        self.assertTrue((self.root / MAC / "nike.stop").is_file())

    def test_interrupted_fallback_cannot_hide_stop_or_allow_solo_after_restart(self):
        self.guarded_pair()
        book = "nike"
        self.deny(BACK, book)
        with self.stop_disk_full(book, BACK), patch.object(os, "pwrite", side_effect=OSError(errno.ENOSPC, "full")):
            self.peers[MAC].discover()
            self.assertTrue((self.root / MAC / "nike.stop").is_file())
            self.assertEqual(self.peers[BACK]._states()[book]["status"], "stop")
        # Neither the original gate nor the peer is available to recover the lost bytes.
        self.gates[BACK].sites.write_text('{"version":1,"sites":{}}')
        self.link = "down"
        self.boot(BACK)
        self.now += 25
        for _ in range(16):
            self.assertNotIn(book, self.step((BACK,)))
        self.link = "up"
        for _ in range(4):
            self.assertNotIn(book, self.step())
        self.assertTrue((self.root / BACK / "nike.stop").is_file())

    def test_unknown_stop_journal_isolated_and_real_denial_still_wins(self):
        self.guarded_pair()
        path = self.root / MAC / "nike.stop.pending"
        path.write_bytes(b"st")
        self.boot(MAC)
        self.now += 25
        other = set()
        for _ in range(16):
            grants = self.step()
            self.assertNotIn("nike", grants)
            other.update(grants)
        self.assertIn(self.primary, other)
        self.assertEqual(self.peers[MAC]._states()["nike"]["status"], "hold")
        self.assert_no_stop("nike")
        self.deny(MAC, "nike")
        with self.stop_disk_full("nike", MAC):
            self.peers[MAC].discover()
            self.assertTrue((self.root / BACK / "nike.stop").is_file())
        self.assertEqual(path.read_bytes(), b"st")


class Failover(PairHarness):
    def test_loss_of_either_peer_solo_all_books_then_rejoin(self):
        self.paired()
        for dead, alive in ((BACK, MAC), (MAC, BACK)):
            old = {book: w.lease.get("fence") for book, w in self.workers[alive].items()}
            self.link = "down"
            outage = self.now
            for _ in range(40):
                self.step((alive,))
            for book in self.limits:
                first = min(t for t, n, key in self.starts if n == alive and key == book and t > outage)
                self.assertLessEqual(first - outage, 9.)
                if old[book]:
                    self.assertFalse(self.workers[alive][book].valid(old[book]))
            self.boot(dead)
            self.link = "up"
            for _ in range(96):
                self.step()
            self.paired()
        self.budget()

    def test_partition_and_lost_replies_do_not_multiply_budget(self):
        self.paired()
        for fault in ("down", "one-way"):
            self.link = fault
            cut = len(self.starts)
            for _ in range(68):
                self.step()
            for node in (MAC, BACK):
                self.assertEqual({key for _, n, key in self.starts[cut:] if n == node}, set(self.limits))
            self.link = "up"
            self.paired()
        self.budget()

    def test_six_sources_delayed_starts_cut_restarts_and_both_scanners(self):
        self.limits = {k: row.legacy_operating_rps for k, row in load_source_budgets().items()
                       if registered(k) and k != "tipsport" and not row.active_restriction}
        self.assertEqual(len(self.limits), 6)
        publishing = {book for book in self.limits if not native(book)}
        self.assertEqual(self.limits.keys() - publishing, {"fortuna", "tipos"})
        self.skew = {MAC: .125, BACK: -.125}
        both = (MAC, BACK)
        for node in both:
            self.gates[node] = dict(self.limits)
            self.boot(node, DelayedSource)
        self.now += 23

        def run(nodes, steps):
            accepted = {n: set() for n in nodes}
            visible = {n: set() for n in nodes}
            for i in range(steps):
                self.now += .25
                if MAC in nodes:
                    self.peers[MAC].discover()
                for n in nodes:
                    for book, worker in self.workers[n].items():
                        worker.heartbeat()
                        if worker.producer.advance(worker):
                            self.starts.append((self.now, n, book))
                        if worker.pump():
                            accepted[n].add(book)
                for n in nodes:
                    peer = self.peers[n]
                    for book in self.limits:
                        if n == MAC:
                            peer.view.sync(book)
                        if (i >= steps - 40 and bridge.one(peer.view.store, infos()[book].bookmaker,
                                                         "1", False, peer.clock())):
                            visible[n].add(book)
            for n in nodes:
                self.assertEqual(visible[n], publishing, (self.link, n))
                for book in self.limits.keys() - publishing:
                    self.assertFalse(self.workers[n][book].lease.get("fence"))
                    lane = self.peers[n]._lanes.get(book)
                    self.assertFalse(lane and lane.paid)
            if self.link == "up":
                self.assertTrue(self.peers[MAC]._session)
                self.assertEqual(self.peers[MAC]._session, self.peers[BACK]._session)
                for k, home in self.peers[BACK]._homes.items():
                    self.assertEqual(self.owners(k), {home} if k in publishing else set(), k)
            else:
                for n in nodes:
                    self.assertEqual(accepted[n], publishing)

        run(both, 96)
        for dead, alive in (both, both[::-1]):
            self.link = "down"
            run((alive,), 124)
            self.boot(dead, DelayedSource)
            self.link = "up"
            run(both, 192)
        self.link = "one-way"
        run(both, 124)
        self.link = "up"
        run(both, 96)
        self.assertEqual({book for _, _, book in self.starts}, publishing)
        self.budget(publishing)

    def test_slowest_budget_wait_is_not_producer_lag(self):
        self.limits = {"synottip": .05}
        for node in (MAC, BACK):
            self.boot(node)
        self.now += 23
        for _ in range(220):
            self.step()
        self.link = "down"
        cut = len(self.starts)
        for _ in range(600):
            self.step()
        for node in (MAC, BACK):
            self.assertGreaterEqual(sum(n == node for _, n, _ in self.starts[cut:]), 2)
        times = [at for at, _, _ in self.starts]
        self.assertTrue(all(b - a >= 20.15 for a, b in zip(times, times[1:])))

    def test_no_unpaired_bootstrap_or_wrong_key_and_no_legacy_downgrade(self):
        self.channels[MAC] = Channel(secrets.token_bytes(32), lambda: self.now, failover=True)
        for _ in range(20):
            self.step()
        self.assertFalse(self.starts)
        legacy = Channel(self.key, lambda: self.now)
        raw = legacy.request("lease", dict(book="nike", instance=secrets.token_hex(16),
                             status="ready", lag_ms=0, ceiling=4))
        with self.assertRaises(ValueError):
            self.channels[BACK].receive(raw, self.peers[BACK])

    def test_replay_and_crash_cannot_restore_previous_grants(self):
        self.paired()
        frames = [next(raw for op, raw in reversed(self.traffic) if op == target)
                  for target in ("hello", "permit")]
        for raw in frames:
            with self.assertRaises(ValueError):
                self.channels[BACK].receive(raw, self.peers[BACK])
        self.boot(BACK)
        for raw in frames:
            with self.assertRaises(ValueError):
                self.channels[BACK].receive(raw, self.peers[BACK])
        prior = self.workers[MAC]["doxxbet"].lease["fence"]
        self.assertFalse(self.workers[MAC]["doxxbet"].valid(prior))
        self.step()
        self.assertFalse(self.workers[BACK]["nike"].permit())

    def test_remote_hold_and_stop_survive_partition_and_restart(self):
        self.paired()
        self.gates[BACK]["doxxbet"] = None
        self.workers[MAC]["nike"]._stop.set()
        for _ in range(5):
            self.step()
        self.link = "down"
        self.boot(MAC)
        self.boot(BACK)
        self.now += 25
        cut = len(self.starts)
        for _ in range(28):
            self.step()
        self.assertEqual({key for _, _, key in self.starts[cut:]}, {"synottip"})
        self.gates[BACK]["doxxbet"] = 6.
        self.link = "up"
        cut = len(self.starts)
        for _ in range(36):
            self.step()
        self.assertEqual({key for _, _, key in self.starts[cut:]}, {"doxxbet", "synottip"})

    def test_veto_between_discovery_ticks_block_both_owners_immediately(self):
        self.paired()
        book = "nike"
        worker = self.workers[BACK][book]
        old = worker.lease["fence"]
        mac = self.peers[MAC].view
        mac.sync(book)
        name = infos()[book].bookmaker
        self.assertIsNotNone(mac.store.find_fixture(name, "1"))
        self.gates[MAC][book] = None
        self.workers[MAC][book].heartbeat()
        self.assertFalse(worker.valid(old))
        self.assertIsNone(mac.store.find_fixture(name, "1"))
        self.gates[MAC][book] = 4.
        self.link = "down"
        for _ in range(20):
            self.step((BACK,))
        self.assertFalse(worker.permit())

    def test_budget_under_dense_attempts_and_short_reconnections(self):
        self.paired()
        for mode, ticks in (("down", 24), ("up", 2), ("one-way", 25), ("up", 26)):
            self.link = mode
            for _ in range(ticks):
                self.step()
                for _ in range(4):
                    self.now += .025
                    for node in (MAC, BACK):
                        for key, worker in self.workers[node].items():
                            if worker.permit():
                                self.starts.append((self.now, node, key))
                                self.assertEqual(worker.pump(), 1)
        self.budget()

    def test_drift_fences_each_node_and_current_lease(self):
        self.paired()
        for node, book in ((MAC, "doxxbet"), (BACK, "nike")):
            worker = self.workers[node][book]
            before = worker.lease["fence"]
            self.skew[node] += .35
            self.assertFalse(worker.valid(before))
            self.assertFalse(worker.permit())
            self.link = "down"
            self.now += 6
            self.assertFalse(self.step((node,)))

    def test_isolated_small_step_drains_then_only_integer_shares_restart(self):
        self.paired()
        self.link = "down"
        for node in (MAC, BACK):
            self.skew[node] += .4
            for _ in range(84):
                self.assertFalse(self.step((node,)))
            for restart in (False, True):
                if restart:
                    self.boot(node)
                    self.now += 3600
                cut = len(self.starts)
                for _ in range(36):
                    self.step((node,))
                self.assertEqual({book for _, _, book in self.starts[cut:]}, {"doxxbet", "nike"})
        self.link = "up"
        self.paired()
        self.budget()

    def test_isolated_slew_cannot_rebase_sparse_slots_on_restart(self):
        self.paired()
        self.link = "down"
        for _ in range(720):
            self.now += 60
            self.skew[MAC] += 60 * .000007
            self.peers[MAC].discover()
        for restart in (False, True):
            if restart:
                self.boot(MAC)
                self.now += 23
            cut = len(self.starts)
            for _ in range(32):
                self.step((MAC,))
            self.assertEqual({b for _, _, b in self.starts[cut:]}, {"doxxbet", "nike"})
        self.link = "up"
        self.paired()
        self.budget()

    def test_slow_slew_for_twelve_hours_then_cut(self):
        self.paired()
        for _ in range(726):
            self.now += 60
            self.skew[MAC] += 60 * .000007
            # Sparse samples; keep exchanging signed challenges throughout.
            self.peers[MAC].discover()
            self.now += .25
            self.peers[MAC].discover()
        self.assertIsNotNone(self.peers[MAC]._session)
        self.link = "down"
        cut = len(self.starts)
        for _ in range(60):
            self.step((MAC,))
        self.assertEqual({key for _, _, key in self.starts[cut:]}, set(self.limits))
        self.link = "up"
        self.paired()
        self.budget()

    def test_slew_during_a_single_lease_never_advances_evidence(self):
        self.paired()
        book = "doxxbet"
        worker = self.workers[MAC][book]
        old = worker.lease["fence"]
        name = infos()[book].bookmaker
        for ppm in (7, -7):
            for _ in range(24):
                self.skew[MAC] += .25 * ppm / 1_000_000
                self.assertIn(MAC, self.step()[book])
                self.assertEqual(worker.lease["fence"], old)
                self.peers[MAC].view.sync(book)
                for node in (MAC, BACK):
                    peer = self.peers[node]
                    fx = peer.view.store.find_fixture(name, "1")
                    self.assertLessEqual(fx.confirmed_at, peer.clock())
                    self.assertGreater(fx.confirmed_at, peer.clock() - .01)
        self.budget()

    def test_suspended_solo_fences_export_and_rejoins_without_restart(self):
        self.paired()
        self.link = "down"
        for _ in range(28):
            self.step((MAC,))
        peer = self.peers[MAC]
        peer.view.sync("doxxbet")
        name = infos()["doxxbet"].bookmaker
        self.assertIsNotNone(peer.view.store.find_fixture(name, "1"))
        fence = self.workers[MAC]["doxxbet"].lease["fence"]
        self.skew[MAC] += 60
        peer.discover()
        self.assertIsNone(peer.view.store.find_fixture(name, "1"))
        self.assertFalse(peer.local("valid", dict(book="doxxbet", fence=fence))["ok"])
        self.link = "up"
        for _ in range(100):
            self.assertFalse(self.step().get("doxxbet", set()) & {MAC})
        self.skew[MAC] = 0.
        for _ in range(80):
            self.assertFalse(self.step().get("doxxbet", set()) & {MAC})
        for _ in range(20):
            self.step()
        self.paired()
        self.assertFalse(self.workers[MAC]["doxxbet"].valid(fence))
        self.budget()

    def test_sleep_on_backstop_cancels_challenge_then_recovers(self):
        self.paired()
        old = self.peers[BACK]._session
        self.skew[BACK] += 60
        self.skew[MAC] += 60
        for _ in range(80):
            self.assertFalse(self.step())
        for _ in range(12):
            self.step()
        self.paired()
        self.assertNotEqual(old, self.peers[BACK]._session)
        self.budget()

    def test_isolated_wake_needs_independent_elapsed_time_or_handshake(self):
        slept = 0.
        self.boot(MAC, continuous=lambda: self.now + slept)
        self.now += 23
        self.paired()
        self.link = "down"
        slept += 60
        self.skew[MAC] += 60
        for _ in range(84):
            self.assertFalse(self.step((MAC,)))
        cut = len(self.starts)
        for _ in range(48):
            self.step((MAC,))
        self.assertEqual({key for _, _, key in self.starts[cut:]}, set(self.limits))
        self.skew[MAC] += 60  # wall clock jumped; elapsed clock did not
        self.assertFalse(self.step((MAC,)))
        self.boot(MAC)
        self.now += 23
        for _ in range(48):
            self.assertFalse(self.step((MAC,)))

    def test_validated_wake_still_drains_before_using_remote_writer(self):
        slept = 0.
        self.boot(MAC, continuous=lambda: self.now + slept)
        self.now += 23
        self.paired()
        slept += 60
        self.skew[MAC] += 60
        self.peers[BACK]._mono = lambda: self.now + slept
        self.skew[BACK] += 60
        for _ in range(84):
            grants = self.step()
            self.assertFalse(any(MAC in nodes for nodes in grants.values()))
        self.paired()

    def test_missing_local_guard_before_death_and_after_return(self):
        self.guarded_pair()
        for dead, alive in ((BACK, MAC), (MAC, BACK)):
            gate = self.gates[dead]
            gate.approval.unlink()
            for _ in range(4):
                self.step()
            self.link = "down"
            for nodes in ((alive,), (MAC, BACK)):
                cut = len(self.starts)
                for _ in range(60):
                    self.step(nodes)
                self.assertEqual({(node, k) for _, node, k in self.starts[cut:]},
                                 {(alive, k) for k in self.limits})
                self.assertFalse(gate.approval.exists())
                if self.link == "down":
                    self.boot(dead)
                    self.link = "up"
                    self.now += 23
            for book in self.limits:
                self.assertEqual(self.owners(book), {alive})
            gate.approval.touch()  # simulated independent operator authorization
            self.paired()
        self.budget()

    def test_missing_guard_cannot_hide_other_veto_or_restore_approval(self):
        self.guarded_pair()
        mac, back = self.gates[MAC], self.gates[BACK]
        mac.approval.unlink()
        mac.stops["doxxbet"].touch()
        mac.sites.write_text('{"version":1,"sites":{"nike":{"state":"challenge"}}}')
        mac.denials.write_text('{"synottip":{}}')
        for _ in range(4):
            self.step()
        self.link = "down"
        self.boot(BACK)
        self.now += 25
        for _ in range(20):
            self.assertFalse(self.step((BACK,)))
        self.assertFalse(mac.approval.exists())
        self.assertTrue(back.approval.is_file())
        for book in self.limits:
            self.assertTrue((self.root / BACK / (book + ".stop")).exists())

    def test_exact_check_on_approved_mac_through_unapproved_backstop(self):
        self.guarded_pair()
        book = "nike"
        mac, back = self.peers[MAC], self.peers[BACK]
        self.gates[BACK].approval.unlink()
        for _ in range(28):
            self.step()
        self.assertEqual(self.owners(book), {MAC})
        mac.view.sync(book)
        worker = self.workers[MAC][book]
        worker.producer.admit = worker.permit

        def request():
            return RefreshRequest(infos()[book].bookmaker, "1", market_ids=("2",),
                                  selection_ids=("12",), force_fresh=True, deadline_ms=2000)

        self.now += .5
        results = []
        job = threading.Thread(target=lambda: results.append(mac.view.refresh(request())))
        job.start()
        self.addCleanup(job.join, 3)
        self.assertTrue(back.pending.wait(1))
        self.now += .02
        worker.heartbeat()
        self.assertEqual(worker.pump(), 1)
        mac.view.sync(book)
        job.join(2)
        self.assertEqual([r.ok for r in results], [True])
        self.assertFalse(back.view.refresh(request()).ok)
        self.assertFalse(self.gates[BACK].approval.exists())

        # The backstop's other refresh vetoes and the Mac's own approval still apply.
        config = self.gates[BACK].config
        policy = json.loads(config.read_text())
        denied = json.loads(config.read_text())
        denied["bookmakers"][book]["revalidation"] = {"enabled": False}
        config.write_text(json.dumps(denied))
        self.step()
        self.assertFalse(mac.view.refresh(request()).ok)
        config.write_text(json.dumps(policy))
        self.gates[MAC].approval.unlink()
        self.step()
        self.assertFalse(mac.view.refresh(request()).ok)
        self.assertFalse(back.pending.is_set())

    def test_ambiguous_guard_or_invalid_policy_remains_shared(self):
        self.guarded_pair()
        gate = self.gates[BACK]
        gate.approval.unlink()
        gate.approval.symlink_to(self.root / "missing")
        for _ in range(8):
            self.assertFalse(self.step())
        gate.approval.unlink()
        gate.denials.write_text("[]")
        for _ in range(8):
            self.assertFalse(self.step())
        self.link = "down"
        self.now += 30
        for _ in range(20):
            self.assertFalse(self.step((MAC,)))

    def test_pause_without_retry_deadline_survives_cut_and_restart(self):
        self.paired()
        w = self.workers[MAC]["nike"]
        with patch.object(w.producer, "changes", return_value=replace(
                w.producer.changes(), health=Health(False, "backoff", ttl=1.))):
            w.pump()
        self.step()
        self.link = "down"
        self.boot(BACK)
        self.now += 600
        for _ in range(24):
            self.assertNotIn("nike", self.step((BACK,)))
        self.link = "up"
        w.pump()  # current producer clears the pause, followed by confirmed exchange
        for _ in range(28):
            self.step()
        self.assertEqual(self.owners("nike"), {BACK})

    def test_stale_producer_cannot_release_an_unbounded_pause(self):
        self.paired()
        worker = self.workers[MAC]["nike"]
        report = worker.producer.changes()
        for state in ("backoff", "stale", "syncing"):
            batch = replace(report, at=self.now, health=Health(False, state))
            with patch.object(worker.producer, "changes", return_value=batch):
                worker.pump()
            for _ in range(12):
                self.assertNotIn("nike", self.step())
            self.assertTrue((self.root / MAC / "nike.backoff").exists())

    def nike_reports(self, node):
        from ..bookmakers.nike.tests import upload_items
        from ..cdp_gateway.gateway import Gateway
        gateway = Gateway(["nike"], self.root / node, clock=lambda: self.now)
        site = gateway.sites["nike"]
        for item in upload_items(self.now):
            self.assertIsNone(site.source.accept(item))
        worker = self.workers[node]["nike"]
        self.connect_store(worker, gateway.store)
        script = """
            import {NikeCollector} from './nike.mjs';
            let t = Number(process.argv[1]);
            const c = new NikeCollector({now:()=>t, cfg:{}, load:()=>({}), plan:()=>({})});
            c.adaptive.brake(t, 'latency');
            const paused = c.state();
            t += 5;
            console.log(JSON.stringify([paused, c.state()]));
        """
        reports = json.loads(subprocess.check_output(
            ["node", "--input-type=module", "-e", script, str(self.now)],
            cwd=Path(__file__).resolve().parents[2] / "tools/bet365-cdp"))
        self.assertEqual([r["nike_lifecycle"] for r in reports], ["paused", "recovering"])

        def publish(report):
            gateway._marker("nike", "/__surebet_state", report, self.now, "offline", self.now,
                            gen=gateway.states.generation("nike"))
            gateway._pump_site_locked("nike", site, self.now)
            batch = gateway.store.changes(infos()["nike"].bookmaker, "prematch", coop_health=True)
            self.assertFalse(batch.health.usable)
            self.assertEqual(batch.health.reasons, ())
            self.assertEqual(batch.health.state, "backoff" if report["nike_lifecycle"] == "paused" else "stale")
            self.assertEqual(worker.pump(), 0)
        return publish, *reports

    def test_nike_real_latency_recovery_can_pay_for_first_new_observation(self):
        self.paired()
        publish, paused, recovering = self.nike_reports(BACK)
        worker = self.workers[BACK]["nike"]
        old = worker.lease["fence"]
        publish(paused)
        self.assertFalse(worker.valid(old))
        for _ in range(19):
            self.assertNotIn("nike", self.step())
        self.now += .25
        publish(recovering)
        for _ in range(16):
            self.step(skip={"nike"})
            if worker.permit():
                self.assertNotEqual(old, worker.lease["fence"])
                self.assertEqual(worker.pump(), 0)
                return
        self.fail("recovering cannot get a paid start after the five-second adaptive brake")

    def test_lost_nike_producer_after_bounded_brake_does_not_deadlock_partner(self):
        self.paired()
        publish, paused, _ = self.nike_reports(MAC)
        publish(paused)
        self.link = "down"
        for _ in range(19):
            self.assertNotIn("nike", self.step((BACK,)))
        self.assertTrue(any("nike" in self.step((BACK,)) for _ in range(16)))

    def test_nike_unknown_pause_followed_by_timed_one_and_recovering_stays_held(self):
        self.paired()
        publish, paused, recovering = self.nike_reports(BACK)
        publish(dict(paused, last_status="unknown"))
        publish(paused)
        self.step()
        self.now += 6
        publish(recovering)
        self.link = "down"
        self.boot(MAC)
        self.now += 60
        for _ in range(24):
            self.assertNotIn("nike", self.step())

    def test_nike_extension_cannot_be_shortened_or_restarted_by_polling(self):
        self.paired()
        publish, paused, _ = self.nike_reports(BACK)
        publish(paused)
        self.step()
        extended = dict(paused, adaptive_rate=dict(paused["adaptive_rate"], backoff_until=self.now + 40))
        publish(extended)
        self.step()
        self.now += 2
        publish(extended)
        publish(paused)
        self.link = "down"
        self.now += 36
        self.assertNotIn("nike", self.step((MAC,)))
        self.now += 2
        self.assertIn("nike", self.step((MAC,)))

    def test_nike_denial_during_brake_latches_stop_on_both_hosts(self):
        self.paired()
        publish, paused, _ = self.nike_reports(BACK)
        publish(paused)
        publish(dict(paused, last_status=403, blocked_for=1800))
        self.step()
        for node in (MAC, BACK):
            self.assertTrue((self.root / node / "nike.stop").exists())


class FortunaTransport(PairHarness):
    primary = "fortuna"

    def fortuna_adapter(self, http):
        from ..bookmakers.fortuna.adapter import FortunaAdapter

        adapter = FortunaAdapter(SimpleNamespace(http=http), threads=False, clock=http.clock)
        adapter.start()
        self.addCleanup(adapter.stop)
        return adapter

    def test_first_retry_after_before_sync_holds_both_peers_until_clear(self):
        self.paired()
        worker = self.workers[MAC]["fortuna"]
        http = self.fortuna_transport(MAC, [], rate_initial_rps=2.)
        adapter = self.fortuna_adapter(http)
        store = OddsStore(clock=worker.clock)
        self.connect_store(worker, store)
        name = infos()["fortuna"].bookmaker
        marker = self.root / MAC / "fortuna.backoff"
        sync = http._sync_rate

        def publish(seq, state):
            health = adapter._prematch_health({"state": state, "http": http.stats()})
            batch = Batch(name, "prematch", "a", seq, "snapshot", self.now, health)
            self.assertEqual(store.apply(batch).status, APPLIED)
            self.assertEqual(worker.pump(), 0)
            return store.changes(name, "prematch", coop_health=True, coop_pause=2).health

        def read_before_sync(**kwargs):
            # First ever brake: AdaptiveRate has committed, HTTP has not mirrored it yet.
            until, pause = http.rate.pause()
            self.assertEqual(until, self.now + 12.)
            self.assertIsNotNone(pause)
            self.assertIsNone(http.pause_reason)
            health = publish(1, "PAUSED")
            self.assertFalse(worker._stop.is_set())
            self.assertEqual((health.usable, health.state, health.reasons), (False, "backoff", ("hold", pause)))
            self.assertEqual(json.loads(marker.read_text()), [self.now, pause])
            sync(**kwargs)

        response = SimpleNamespace(status_code=503, headers={"Retry-After": "12"})
        with patch.object(http, "_sync_rate", read_before_sync):
            http._handle(response, "sports", self.now, "discovery", False, (0., None))
        self.assertTrue(marker.exists())
        self.assertEqual(publish(2, "PAUSED").reasons[0], "pair")
        for _ in range(49):
            self.assertNotIn("fortuna", self.step())
        self.assertTrue(marker.exists())
        self.assertEqual(publish(3, "ERROR").reasons[0], "clear")
        self.assertFalse(marker.exists())
        for node in (MAC, BACK):
            self.assertFalse((self.root / node / "fortuna.stop").exists())
        self.assertTrue(any("fortuna" in self.step() for _ in range(20)))

    def check_repeated_backoff(self, restart):
        self.paired()
        worker = self.workers[MAC]["fortuna"]
        rate_file = self.root / "rate.json"
        http = self.fortuna_transport(MAC, [], rate_state=rate_file, rate_initial_rps=2.)
        adapter = self.fortuna_adapter(http)
        store = OddsStore(clock=worker.clock)
        self.connect_store(worker, store)
        name = infos()["fortuna"].bookmaker
        marker = self.root / MAC / "fortuna.backoff"
        http.rate.observe(self.now, "transient", "discovery", retry=12.)
        until, pause = http.rate.pause()
        self.assertEqual(until, self.now + 12.)
        self.assertIsNone(http.pause_reason)
        health = adapter._prematch_health({"state": "PAUSED", "http": http.stats()})
        batch = Batch(name, "prematch", "a", 1, "snapshot", self.now, health)
        self.assertEqual(store.apply(batch).status, APPLIED)
        worker.pump()
        self.assertEqual(json.loads(marker.read_text()), [batch.at, pause])
        self.assertNotIn("fortuna", self.step())
        self.now = until + .25
        worker.pump()  # No collect: the export still contains the original backoff.
        self.assertNotIn("fortuna", self.step())
        self.assertTrue(marker.exists())
        self.assertEqual(store.changes(name, "prematch", coop_health=True).at, self.now)
        self.assertEqual(store.changes(name, "prematch", coop_health=True, coop_pause=1).at, self.now)
        if restart:
            http = self.fortuna_transport(MAC, [], rate_state=rate_file, rate_initial_rps=2.)
            adapter = self.fortuna_adapter(http)
        else:
            http._sync_rate(scope="pair")
        self.assertEqual(http.coop_unpaused(http.stats()), (until, pause))
        end = adapter._prematch_health({"state": "ERROR", "http": http.stats()})
        for seq, proof in enumerate((replace(end, started=batch.at - 1.),
                                     replace(end, generation="b" * 32 + ".1"), end), 2):
            self.assertEqual(store.apply(replace(batch, seq=seq, at=self.now, health=proof)).status, APPLIED)
            worker.pump()
            self.assertEqual(marker.exists(), proof is not end)
        self.assert_no_stop("fortuna")
        worker.producer = Source("fortuna", worker.clock)
        self.assertTrue(any("fortuna" in self.step() for _ in range(20)))

    def test_repeated_backoff_after_expiry_before_late_sync(self):
        self.check_repeated_backoff(restart=False)

    def test_repeated_backoff_after_expiry_before_producer_restart(self):
        self.check_repeated_backoff(restart=True)

    def test_first_rate_pause_never_masks_a_denial_or_unknown_pause(self):
        from .health import public_state

        for status in (302, 401, 403, 407, 429, 503):
            with self.subTest(status=status):
                http = self.fortuna_transport(BACK, [], rate_initial_rps=2.)
                adapter = self.fortuna_adapter(http)
                self.assertEqual(public_state(adapter._prematch_health({"state": "PAUSED"})), "stopped")
                http.rate.observe(self.now, "transient", "discovery", retry=12.)
                previous = {"state": "PAUSED", "http": http.stats()}
                headers = {"cf-mitigated": "challenge"} if status == 503 else {}
                http._handle(SimpleNamespace(status_code=status, headers=headers), "sports", self.now,
                             "discovery", False, (0., None))
                self.assertTrue(http._stop_file.exists())
                self.assertEqual(public_state(adapter._prematch_health(previous)), "stopped")

    def test_first_brake_with_stale_http_stats_and_concurrent_stop_marker(self):
        from .health import public_state

        http = self.fortuna_transport(BACK, [], rate_initial_rps=2.)
        adapter = self.fortuna_adapter(http)
        status = {"state": "OK", "http": http.stats()}
        for _ in range(3):
            http.rate.observe(self.now, "transient", "refresh")
        self.assertEqual(public_state(adapter._prematch_health(status)), "backoff")
        denied = {"state": "PAUSED", "http": dict(status["http"], pause_reason="HTTP 403")}
        self.assertEqual(public_state(adapter._prematch_health(denied)), "stopped")
        snapshot = http.coop_pause_snapshot

        def stop_during_read(*args, **kwargs):
            result = snapshot(*args, **kwargs)
            http._stop_file.touch()
            return result

        with patch.object(http, "coop_pause_snapshot", stop_during_read):
            self.assertEqual(public_state(adapter._prematch_health(status)), "stopped")

    def test_first_latency_brake_can_expire_during_collection_but_cannot_explain_a_later_pause(self):
        from .health import public_state

        http = self.fortuna_transport(MAC, [])
        adapter = self.fortuna_adapter(http)
        # Engine reads HTTP stats before it checks paused(); mapping can outlive the brake.
        started = self.now
        status = {"state": "PAUSED", "http": http.stats()}
        http.rate.brake("latency")
        http._sync_rate()
        self.now += 6.
        self.assertFalse(http.paused())
        self.assertEqual(public_state(adapter._prematch_health(status, started)), "backoff")
        self.assertEqual(public_state(adapter._prematch_health(status, self.now)), "stopped")

    def test_pause_generation_is_captured_before_unlock(self):
        from ..bookmakers.fortuna.adapter import FortunaAdapter

        http = self.fortuna_transport(MAC, [])
        adapter = FortunaAdapter(SimpleNamespace(http=http), threads=False, clock=http.clock)
        adapter.start()
        self.addCleanup(adapter.stop)
        http._pause(5., "HTTP 503", scope="pair")
        status = {"state": "PAUSED", "http": http.stats()}
        until, first = http.rate.pause()
        lock = http._lock

        @contextmanager
        def extend_on_unlock():
            # Schedule a second response exactly between the two former reads.
            with lock:
                yield
            http._lock = lock
            http._pause(90000., "HTTP 503")

        with patch.object(http, "_lock", extend_on_unlock()):
            health = adapter._prematch_health(status)
        self.assertNotEqual(first, http.rate.pause()[1])
        self.assertEqual((health.scope, health.until, health.generation), ("pair", until, first))
        latest = adapter._prematch_health(status)
        self.assertEqual((latest.scope, latest.generation), ("hold", http.rate.pause()[1]))

    def test_rate_extension_cannot_borrow_old_scope_or_clear(self):
        from ..bookmakers.fortuna.adapter import FortunaAdapter

        for active in (True, False):
            with self.subTest(active=active):
                http = self.fortuna_transport(MAC, [])
                adapter = FortunaAdapter(SimpleNamespace(http=http), threads=False, clock=http.clock)
                adapter.start()
                self.addCleanup(adapter.stop)
                http._pause(5., "HTTP 503", scope="pair")
                if not active:
                    self.now += 6.
                status = {"state": "PAUSED" if active else "ERROR", "http": http.stats()}
                pause = http.rate.pause

                def extend_before_sample():
                    # AdaptiveRate can brake before the transport mirrors it in _sync_rate.
                    http.rate.note_pause(self.now + 90.)
                    return pause()

                with patch.object(http.rate, "pause", side_effect=extend_before_sample) as read:
                    health = adapter._prematch_health(status)
                read.assert_called_once_with()
                if active:
                    self.assertEqual((health.scope, health.generation), ("hold", pause()[1]))
                else:
                    self.assertNotEqual(getattr(health, "scope", None), "clear")

    def test_native_export_without_evidence_blocks_both_peers(self):
        self.paired()
        worker = self.workers[MAC]["fortuna"]
        token = secrets.token_hex(24)
        server = wire.serve(OddsStore(worker.clock), port=0, token=token)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        worker.producer = Producer("fortuna", server.server_port, "prematch", token, pauses=True)
        self.addCleanup(worker.producer.close)
        paid = self.peers[BACK]._lanes["fortuna"].paid
        with patch.dict(os.environ, {"SUREBET_COOP_SOCKET": str(self.root / "socket")}, clear=True):
            self.assertFalse(worker._compatible())
            for _ in range(16):
                self.assertNotIn("fortuna", self.step())
            self.assertFalse(worker.producer.cursor)
        self.assertEqual(self.peers[BACK]._lanes["fortuna"].paid, paid)

    def fortuna_transport(self, node, outcomes, **options):
        from ..ingestion.transport.http import PaidStart, PoliteHTTP
        worker = self.workers[node]["fortuna"]
        state = Path(tempfile.mkdtemp(dir=self.root / node))
        env = {"SUREBET_COOP_SOCKET": str(state / "socket"), "SUREBET_NATIVE_STOP_FILE": str(state / "stop")}
        with patch.dict(os.environ, env, clear=True):
            http = PoliteHTTP("", {}, "fortuna", clock=worker.clock, rate_wait=lambda *_: None, **options)
        self.addCleanup(http.session.close)

        def grant(*args, **kwargs):
            return PaidStart(secrets.token_hex(16), "fortuna", node, worker.instance,
                             secrets.token_hex(16), "collect", None, worker.clock(), worker.clock())

        with patch.object(http.session, "get", side_effect=outcomes), \
                patch("surebet.coop.protocol.local_permit", side_effect=grant), \
                patch("surebet.ingestion.transport.http.random.uniform", return_value=1.):
            for _ in outcomes:
                self.assertFalse(http.get("/offline", endpoint="sports").ok)
        return http

    def fortuna_report(self, node, outcomes, *, after=None, **options):
        from ..bookmakers.fortuna.adapter import FortunaAdapter
        worker = self.workers[node]["fortuna"]
        http = self.fortuna_transport(node, outcomes, **options)
        adapter = FortunaAdapter(SimpleNamespace(http=http), threads=False, clock=worker.clock)
        adapter.start()
        self.addCleanup(adapter.stop)
        if after:
            after(http)
        self.assertTrue(http.paused())
        store = OddsStore(clock=worker.clock)
        health = adapter._prematch_health({"state": "PAUSED", "http": http.stats()})
        name = infos()["fortuna"].bookmaker
        self.assertEqual(store.apply(Batch(name, "prematch", "a", 1, "snapshot", self.now, health)).status, APPLIED)
        self.connect_store(worker, store)
        self.assertEqual(worker.pump(), 0)
        return store.changes(name, "prematch", coop_health=True).health.state

    def test_fortuna_local_connection_streak_does_not_stop_healthy_survivor(self):
        self.paired()
        self.assertEqual(self.fortuna_report(MAC, [self.connect_error() for _ in range(5)]), "backoff")
        for _ in range(16):
            self.assertNotIn(MAC, self.step().get("fortuna", ()))
        self.assertEqual(self.owners("fortuna"), {BACK})
        self.link = "down"
        self.boot(BACK)
        self.now += 30
        self.assertIn("fortuna", self.step((BACK,)))
        self.budget()

    def test_fortuna_authorized_connection_streak_on_backstop_allows_mac(self):
        self.paired()
        errors = [self.connect_error(OSError(errno.ENETUNREACH, "unreachable")) for _ in range(3)]
        self.assertEqual(self.fortuna_report(BACK, errors, rate_initial_rps=2.), "backoff")
        for _ in range(8):
            self.step()
        self.link = "down"
        self.now += 4
        self.assertIn("fortuna", self.step((MAC,)))
        self.budget()

    def test_local_transport_still_waits_its_full_pause_before_a_retry(self):
        self.paired()
        self.assertEqual(self.fortuna_report(MAC, [self.connect_error() for _ in range(5)]), "backoff")
        self.link = "down"
        worker = self.workers[MAC]["fortuna"]
        self.now += 4
        fresh = Source("fortuna", worker.clock)
        with patch.object(worker.producer, "changes", side_effect=fresh.changes):
            worker.pump()
            worker.heartbeat()
            self.assertFalse(worker.begin(None))
            self.now += 2
            worker.pump()
            worker.heartbeat()
            self.assertTrue(worker.begin(None))

    def test_fortuna_bare_connection_errors_hold_both_hosts(self):
        self.paired()
        self.assertEqual(self.fortuna_report(MAC, [requests.ConnectionError()] * 5), "backoff")
        self.link = "down"
        self.now += 30
        for _ in range(16):
            self.assertNotIn("fortuna", self.step((BACK,)))

    def assert_backstop_hold(self, errors):
        self.paired()
        self.assertEqual(self.fortuna_report(BACK, errors, rate_initial_rps=2.), "backoff")
        self.step()
        self.link = "down"
        self.now += 30
        for _ in range(16):
            self.assertNotIn("fortuna", self.step((MAC,)))

    def test_fortuna_authorized_bare_errors_cannot_release_mac(self):
        self.assert_backstop_hold([requests.ConnectionError()] * 3)

    def test_fortuna_connection_message_cannot_release_mac(self):
        self.assert_backstop_hold([requests.ConnectionError("Failed to establish a new connection")] * 3)

    def test_fortuna_unproven_transport_pauses_never_become_local(self):
        missing = self.connect_error()
        missing.args[0].reason.__cause__ = None
        missing.args[0].reason.__context__ = None
        incomplete = self.connect_error()
        incomplete.args[0].__cause__ = None
        conflict = self.connect_error()
        conflict.__cause__ = requests.exceptions.ProxyError()
        nested = self.connect_error()
        nested.args[0].reason.__context__ = requests.exceptions.SSLError()
        indirect = self.connect_error()
        indirect.args[0].pool.proxy = object()
        attached = self.connect_error()
        attached.response = requests.Response()
        attached.response.status_code = 503
        interrupted = SimpleNamespace(status_code=200, headers={},
                                      iter_content=MagicMock(side_effect=requests.ConnectionError()))
        for label, failure in (
            ("no cause", requests.ConnectionError(NewConnectionError(None, "unknown"))),
            ("missing OS cause", missing),
            ("missing retry cause", incomplete),
            ("conflicting cause", conflict),
            ("conflicting context", nested),
            ("proxy pool", indirect),
            ("response", attached),
            ("TLS", requests.exceptions.SSLError()),
            ("proxy", requests.exceptions.ProxyError()),
            ("body", interrupted),
            ("DNS", self.connect_error(socket.gaierror(socket.EAI_AGAIN, "DNS"))),
            ("timeout", self.connect_error(TimeoutError())),
            ("reset during connect", self.connect_error(ConnectionResetError(errno.ECONNRESET, "reset"))),
            ("unknown OS error", self.connect_error(OSError("unknown"))),
        ):
            with self.subTest(label=label):
                http = self.fortuna_transport(MAC, [failure] * 5)
                self.assertTrue(http.paused())
                self.assertIsNone(http.coop_pause())

    def test_fortuna_indirect_route_cannot_prove_a_local_connection_failure(self):
        for ambient in (True, False):
            with self.subTest(ambient=ambient):
                session = requests.Session()
                session.trust_env = ambient
                if not ambient:
                    session.proxies = {"https": "unused"}
                http = self.fortuna_transport(MAC, [self.connect_error() for _ in range(5)], session=session)
                self.assertTrue(http.paused())
                self.assertIsNone(http.coop_pause())

    def test_fortuna_direct_failures_do_not_override_provider_evidence(self):
        for status in (401, 403, 407, 429, 500):
            with self.subTest(status=status):
                failure = SimpleNamespace(status_code=status, headers={})
                http = self.fortuna_transport(MAC, [failure] + [self.connect_error() for _ in range(4)])
                self.assertTrue(http.paused())
                self.assertEqual(http.total, 5 if status == 500 else 1)
                self.assertEqual(http._access_stopped(), status != 500)
                self.assertIsNone(http.coop_pause())

    def test_fortuna_response_attached_to_exception_cannot_prove_local_failure(self):
        self.paired()
        response = requests.Response()
        response.status_code = 503
        self.assertEqual(self.fortuna_report(MAC, [requests.ConnectionError(response=response)] * 5), "backoff")
        self.link = "down"
        for _ in range(16):
            self.assertNotIn("fortuna", self.step((BACK,)))

    def test_fortuna_ambiguous_reset_is_not_a_proven_local_failure(self):
        self.paired()
        failures = [requests.ConnectionError(ConnectionResetError())] * 5
        self.assertEqual(self.fortuna_report(MAC, failures), "backoff")
        self.link = "down"
        for _ in range(16):
            self.assertNotIn("fortuna", self.step((BACK,)))

    def test_fortuna_challenge_dominates_503_and_survives_restart(self):
        self.paired()
        response = SimpleNamespace(status_code=503, headers={"Retry-After": "5", "cf-mitigated": "challenge"})
        self.assertEqual(self.fortuna_report(MAC, [response]), "stopped")
        self.link = "down"
        self.boot(BACK)
        self.now += 30
        self.assertNotIn("fortuna", self.step((BACK,)))
        self.assertTrue((self.root / BACK / "fortuna.stop").exists())

    def test_fortuna_retry_after_survives_cut_and_restart_then_expires(self):
        self.paired()
        response = SimpleNamespace(status_code=503, headers={"Retry-After": "7200"})
        self.assertEqual(self.fortuna_report(MAC, [response]), "backoff")
        self.link = "down"
        self.boot(BACK)
        self.now += 7199
        self.assertNotIn("fortuna", self.step((BACK,)))
        self.now += 2
        self.assertIn("fortuna", self.step((BACK,)))

    def test_pause_disk_full_on_either_peer_during_retry_after(self):
        book = "fortuna"
        root = self.root
        for origin, failed, stage in itertools.product((MAC, BACK), (MAC, BACK), ("open", "replace")):
            with self.subTest(origin=origin, failed=failed, stage=stage):
                self.new_pair(Path(tempfile.mkdtemp(dir=root)))
                self.paired()
                old = self.workers[MAC][book].lease["fence"]
                started = self.now
                response = SimpleNamespace(status_code=503, headers={"Retry-After": "12"})
                with self.marker_disk_full(failed, stage):
                    self.assertEqual(self.fortuna_report(origin, [response]), "backoff")
                    for _ in range(8):
                        self.assertNotIn(book, self.step())
                        self.assertFalse(self.owners(book))
                        self.assert_no_stop(book)
                    for node, peer in self.peers.items():
                        row = peer._states()[book]
                        self.assertEqual(row.get("pause"), 10. if node == origin else None)
                        if node == failed:
                            self.assertEqual(row["status"], "hold")
                worker = self.workers[origin][book]
                worker.producer = Source(book, worker.clock)
                while self.now < started + 11.75:
                    worker.pump()
                    self.assertNotIn(book, self.step())
                self.assertTrue((self.root / failed / f"{book}.{origin}.pause").is_file())
                self.now = started + 12.
                worker.pump()
                self.assertTrue(any(book in self.step() for _ in range(12)))
                self.assertFalse(self.workers[MAC][book].valid(old))
                self.assert_no_stop(book)
                self.budget()

    def test_pause_disk_failure_cannot_mask_native_denial(self):
        self.guarded_pair()
        book = "fortuna"
        http = self.fortuna_transport(MAC, [])
        self.gates[MAC].stops[book] = http._stop_file
        with self.marker_disk_full(BACK, "replace"):
            self.peers[MAC].local("pause", dict(book=book, seconds=60))
            self.assertNotIn(book, self.step())
            self.assert_no_stop(book)
            denied = SimpleNamespace(status_code=403, headers={})
            http._handle(denied, "sports", self.now, "discovery", False, (0., None))
            self.assertTrue(http._stop_file.is_file())
            self.assertNotIn(book, self.step())
        for node in (MAC, BACK):
            self.assertTrue((self.root / node / f"{book}.stop").is_file())
            self.boot(node)
        self.now += 90
        for _ in range(8):
            self.assertNotIn(book, self.step())

    def test_fortuna_mixed_failure_streak_is_never_local(self):
        self.paired()
        failures = [SimpleNamespace(status_code=500, headers={})] + [requests.ConnectionError()] * 4
        self.assertEqual(self.fortuna_report(MAC, failures), "backoff")
        self.link = "down"
        for _ in range(16):
            self.assertNotIn("fortuna", self.step((BACK,)))

    def test_native_latency_brake_is_a_bounded_shared_pause(self):
        self.paired()

        def brake(http):
            http.rate.brake("latency")
            http._sync_rate()

        self.assertEqual(self.fortuna_report(MAC, [], after=brake), "backoff")
        self.link = "down"
        for _ in range(19):
            self.assertNotIn("fortuna", self.step((BACK,)))
        self.assertTrue(any("fortuna" in self.step((BACK,)) for _ in range(12)))

    def test_shorter_late_provider_wait_cannot_hide_behind_connection_pause(self):
        self.paired()

        def late(http):
            response = SimpleNamespace(status_code=503, headers={"Retry-After": "3"})
            http._handle(response, "sports", self.now, "discovery", False, (0., None))

        self.assertEqual(self.fortuna_report(MAC, [self.connect_error() for _ in range(5)], after=late), "backoff")
        self.link = "down"
        for _ in range(11):
            self.assertNotIn("fortuna", self.step((BACK,)))


class PairProtocol(PairHarness):
    def test_pause_persistence_failure_prevents_new_leases(self):
        self.paired()
        with self.marker_disk_full(BACK, "replace"):
            self.peers[BACK].local("pause", dict(book="nike", seconds=3))
            for _ in range(20):
                self.assertNotIn("nike", self.step())
                self.assertFalse(self.owners("nike"))
            self.assert_no_stop("nike")
        self.assertTrue(any("nike" in self.step() for _ in range(8)))
        self.assert_no_stop("nike")

    def test_pause_persistence_restart_cannot_restore_shorter_wait(self):
        root = self.root
        book = "nike"
        for failed, stage in itertools.product((MAC, BACK), ("open", "replace")):
            with self.subTest(failed=failed, stage=stage):
                self.new_pair(Path(tempfile.mkdtemp(dir=root)))
                self.paired()
                self.peers[MAC].local("pause", dict(book=book, seconds=3))
                with self.marker_disk_full(failed, stage):
                    self.peers[MAC].local("pause", dict(book=book, seconds=60))
                    self.assertNotIn(book, self.step())
                    self.assert_no_stop(book)
                    self.link = "down"
                    for node in (MAC, BACK):
                        self.boot(node)
                self.now += 23
                for _ in range(8):
                    self.assertNotIn(book, self.step())
                self.assertNotIn("pause", self.peers[BACK]._states()[book])
                self.link = "up"
                for _ in range(8):
                    self.assertNotIn(book, self.step())
                self.now += 32
                self.assertNotIn(book, self.step())
                self.assertTrue(any(book in self.step() for _ in range(16)))
                self.assert_no_stop(book)

    def test_pause_persistence_interrupted_journal_survives_restart_and_ready(self):
        self.paired()
        self.peers[MAC].local("pause", dict(book="nike", seconds=3))
        with self.marker_disk_full(MAC, "open", ".pending"):
            self.peers[MAC].local("pause", dict(book="nike", seconds=60))
            self.assertNotIn("nike", self.step())
        self.link = "down"
        self.boot(MAC)
        self.now += 25
        self.assertNotIn("nike", self.step((MAC,)))
        self.link = "up"
        self.now += 120
        for _ in range(16):
            self.assertNotIn("nike", self.step())
        self.assertEqual(self.peers[MAC]._states()["nike"]["status"], "hold")
        self.assert_no_stop("nike")

    def test_pause_persistence_cleanup_must_succeed_without_echoing_either_timer(self):
        self.paired()
        self.peers[MAC].local("pause", dict(book="nike", seconds=2))
        self.peers[BACK].local("pause", dict(book="nike", seconds=4))
        with self.marker_disk_full(BACK, "unlink", ".pause"):
            for tick in range(1, 21):
                self.assertNotIn("nike", self.step())
                for node, duration in ((MAC, 2), (BACK, 4)):
                    left = max(0., duration - tick * .25)
                    self.assertEqual(self.peers[node]._states()["nike"].get("pause", 0), left)
            self.assertEqual(self.peers[BACK]._states()["nike"]["status"], "hold")
        self.assertTrue(any("nike" in self.step() for _ in range(8)))
        self.assert_no_stop("nike")

    def test_pause_persistence_corrupt_record_isolated_until_manual_resolution(self):
        self.paired()
        path = self.root / MAC / f"nike.{BACK}.pause"
        for bad in (b"", b"{", b"false", b"-1", b"86401", b"NaN", b"\xff"):
            with self.subTest(content=bad):
                path.write_bytes(bad)
                self.boot(MAC)
                self.assertEqual(self.peers[MAC]._states()["nike"]["status"], "hold")
                self.peers[BACK].local("pause", dict(book="nike", seconds=2))
                self.assertNotIn("nike", self.step())
                self.now += 90
                other = set()
                for _ in range(16):
                    grants = self.step()
                    self.assertNotIn("nike", grants)
                    other.update(grants)
                self.assertIn("doxxbet", other)
                self.assertEqual(path.read_bytes(), bad)
                self.assert_no_stop("nike")
        self.link = "down"
        self.boot(BACK)
        self.now += 90
        self.assertNotIn("nike", self.step((BACK,)))

    def test_pause_frames_reject_malformed_or_legacy_waits(self):
        self.paired()
        channel = self.channels[MAC]
        session = self.peers[MAC]._session
        for wait in (True, 0, -1, 86401, float("nan"), "5"):
            with self.assertRaises(ValueError):
                channel.request("pause", dict(book="doxxbet", seconds=wait), session=session)
            states = self.peers[MAC]._states()
            states["doxxbet"]["pause"] = wait
            with self.assertRaises(ValueError):
                channel.request("hello", dict(instance=secrets.token_hex(16), challenge=None, states=states))
        with self.assertRaises(ValueError):
            Channel(self.key).request("pause", dict(book="doxxbet", seconds=5))

    def test_darwin_client_follows_only_unique_exact_overlay_address(self):
        from . import protocol
        local, peer = "10.0.0.1", "10.0.0.2"
        channel = MagicMock(failover=True)
        with patch.object(protocol.sys, "platform", "darwin"), \
                patch.object(socket, "if_nameindex", return_value=[(3, "en0"), (4, "utun0"), (8, "utun7")]), \
                patch.object(socket, "if_nametoindex", side_effect={"utun0": 4, "utun7": 8}.__getitem__), \
                patch.object(socket, "socket") as create, patch.object(protocol, "exchange"), \
                patch("fcntl.ioctl") as ioctl:
            sock = create.return_value.__enter__.return_value
            owner = {"utun7"}

            def address(fd, cmd, data):
                interface = data[:16].rstrip(b"\0").decode()
                ip = local if interface in owner else peer
                return data[:16] + bytes((16, socket.AF_INET, 0, 0)) + socket.inet_aton(ip) + bytes(8)

            ioctl.side_effect = address
            call = protocol.client(local, peer, 1024, channel, interface="utun0")
            call("hello", {})
            sock.setsockopt.assert_called_once_with(socket.IPPROTO_IP, getattr(socket, "IP_BOUND_IF", 25), 8)
            sock.bind.assert_called_once_with((local, 0))
            sock.connect.assert_called_once_with((peer, 1024))
            for owner in ({"en0"}, {"utun0", "utun7"}, set()):
                with self.assertRaises((ValueError, OSError)):
                    call("hello", {})
            with self.assertRaises(ValueError):
                protocol.client(local, peer, 1024, channel, interface="en0")
            with self.assertRaises(ValueError):
                protocol.client("192.0.2.1", peer, 1024, channel, interface="utun0")
            self.assertEqual(sock.connect.call_count, 1)

    def test_slow_loopback_producer_completes_under_the_same_solo_fence(self):
        self.paired()
        self.link = "down"
        self.now += 8
        worker = self.workers[MAC]["doxxbet"]
        store = OddsStore(clock=worker.clock)
        token = secrets.token_hex(24)
        server = wire.serve(store, port=0, token=token)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        worker.producer = Producer(worker.book, server.server_port, "prematch", token)
        self.addCleanup(worker.producer.close)
        name = infos()[worker.book].bookmaker
        seq = accepted = 0
        pending = None
        for _ in range(160):
            self.now += .25
            worker.heartbeat()
            if not pending and worker.permit():
                self.starts.append((self.now, MAC, worker.book))
                pending = self.now + 9, worker.lease["fence"]
            if pending and self.now >= pending[0]:
                if worker.valid(pending[1]):
                    seq += 1
                    batch = Batch(name, "prematch", "slow", seq, "snapshot", self.now,
                                  Health(True, "connected"), fixtures=(fixture(self.now),))
                    self.assertEqual(store.apply(batch).status, APPLIED)
                pending = None
            if seq:
                accepted += worker.pump()
                worker.authority.sync(worker.book)
                if self.now - batch.at > 3:
                    self.assertIsNone(bridge.one(worker.authority.store, name, "1", False, self.now))
        self.assertGreaterEqual(accepted, 3)
        self.budget()

    def test_mac_lag_moves_only_the_stalled_book(self):
        self.paired()
        for _ in range(24):
            self.step(skip={"doxxbet"})
        self.assertEqual(self.owners("doxxbet"), {BACK})
        self.assertEqual(self.owners("nike"), {BACK})

    def test_returning_backstop_does_not_take_mac_offline_during_cold_drain(self):
        self.paired()
        self.link = "down"
        for _ in range(24):
            self.step((MAC,))
        self.boot(BACK)
        self.link = "up"
        for _ in range(18):
            self.assertTrue(any([self.step().get("doxxbet") for _ in range(4)]))
        self.budget()

    def test_new_mac_process_invalidates_old_session_even_before_lease_expiry(self):
        self.paired()
        fence = self.workers[MAC]["doxxbet"].lease["fence"]
        session = self.peers[BACK]._session
        self.boot(MAC)
        self.step()
        self.step()
        raw = self.channels[MAC].request("valid", dict(book="doxxbet", fence=fence), session=session)
        with self.assertRaises(ValueError):
            self.channels[BACK].receive(raw, self.peers[BACK])

    def test_rediscovery_before_server_timeout_does_not_resurrect_a_fence(self):
        self.paired()
        mac = self.workers[MAC]["doxxbet"]
        old = mac.lease["fence"]
        self.now += 1
        self.step()  # client has expired; server still has the previous lease
        self.assertFalse(mac.valid(old))
        self.step()
        self.assertTrue(mac.lease.get("fence"))
        self.assertFalse(mac.valid(old))

    def test_isolated_reboot_with_untrusted_clock_cannot_enter_the_other_sparse_slot(self):
        self.paired()
        self.link = "down"
        self.skew[MAC] = 2.9
        self.boot(MAC)
        self.now += 24
        cut = len(self.starts)
        for _ in range(32):
            self.step()
        self.assertNotIn((MAC, "synottip"), {(n, k) for _, n, k in self.starts[cut:]})
        self.assertIn((BACK, "synottip"), {(n, k) for _, n, k in self.starts[cut:]})
        self.budget()

    def test_closed_hello_schema_and_reply_bound_to_the_probe(self):
        self.paired()
        client = self.channels[MAC]
        body = dict(instance=secrets.token_hex(16), challenge=None,
                    states={k: dict(status="ready", limit=v, seed=False) for k, v in self.limits.items()})
        request = client.request("hello", body)
        response = self.channels[BACK].receive(request, self.peers[BACK])
        with self.assertRaises(ValueError):
            client.reply(client.request("hello", body), response)
        for packet in (request, response):
            self.assertNotIn(b"local-only", packet)
        body["states"]["nike"]["extra"] = "local-only"
        with self.assertRaises(ValueError):
            client.request("hello", body)
        with self.assertRaises(ValueError):
            client.request("lease", {})

    def test_pre_revision_hello_cannot_negotiate_a_partial_session(self):
        client = self.channels[MAC]
        body = dict(instance=secrets.token_hex(16), challenge=None,
                    states={k: dict(status="ready", limit=v, seed=False) for k, v in self.limits.items()})
        for version in ({}, {"revision": 3}):
            old = client._pack(REQUEST, dict(op="hello", body=body, session=None, **version,
                                             at=self.now, nonce=secrets.token_hex(16)))
            with self.assertRaises(ValueError):
                self.channels[BACK].receive(old, self.peers[BACK])
        self.assertIsNone(self.peers[BACK]._challenge)
        self.assertFalse(self.peers[BACK]._paired_once)

    def test_exact_receipt_on_each_view_then_mac_solo_and_stale_export_drop(self):
        self.paired()
        mac, back = self.peers[MAC], self.peers[BACK]
        book = "doxxbet"
        mac.view.sync(book)

        def verify(view, writer):
            self.now += .5
            worker = self.workers[MAC][book]
            worker.producer.admit = worker.permit
            request = RefreshRequest(infos()[book].bookmaker, "1", market_ids=("2",),
                                     selection_ids=("12",), force_fresh=True, deadline_ms=2000)
            results = []
            job = threading.Thread(target=lambda: results.append(view.refresh(request)))
            job.start()
            self.addCleanup(job.join, 3)
            self.assertTrue(writer.pending.wait(1))
            self.now += .02
            worker.heartbeat()
            self.assertEqual(worker.pump(), 1)
            mac.view.sync(book)
            job.join(2)
            self.assertEqual(len(results), 1)
            self.assertTrue(results[0].ok)
            self.assertEqual(results[0].markets["2"]["selection_confirmed_at"], {"12": self.now})

        verify(mac.view, back)
        self.step()
        verify(back.view, back)
        self.link = "down"
        self.now += 4
        mac.discover()
        self.assertIsNone(mac.view.store.find_fixture(infos()[book].bookmaker, "1"))
        for _ in range(6):
            self.step((MAC,))
        mac.view.sync(book)
        verify(mac.view, mac)
        self.link = "up"
        self.step()
        self.step()
        self.assertIsNone(mac.view.store.find_fixture(infos()[book].bookmaker, "1"))

    def test_wrong_limits_and_marker_reuse_cannot_open_another_lane(self):
        self.paired()
        with self.assertRaises(ValueError):
            Peer(BACK, {"nike": 5.}, self.root / BACK, self.gates[BACK].get)
        self.gates[BACK]["nike"] = 2.
        for _ in range(5):
            self.step()
        self.link = "down"
        for _ in range(24):
            self.assertNotIn("nike", self.step())

    def test_authenticated_limit_mismatch_vetoes_both_sides_even_after_disconnect(self):
        self.paired()
        # A newly provisioned peer has a lower agreed ceiling in its local configuration.
        self.root = self.root / "replacement"
        self.root.mkdir()
        self.limits["nike"] = 2.
        self.boot(BACK)
        self.now += 23
        self.step()
        self.step()
        self.link = "down"
        for _ in range(100):
            self.assertFalse(self.step())

    def test_pending_exact_check_is_cancelled_at_partition(self):
        self.paired()
        book = "doxxbet"
        mac, back = self.peers[MAC], self.peers[BACK]
        mac.view.sync(book)
        req = RefreshRequest(infos()[book].bookmaker, "1", market_ids=("2",),
                             selection_ids=("12",), force_fresh=True, deadline_ms=10000)
        results = []
        job = threading.Thread(target=lambda: results.append(mac.view.refresh(req)))
        job.start()
        self.addCleanup(job.join, 11)
        self.assertTrue(back.pending.wait(1))
        self.link = "down"
        self.now += 4
        self.step()
        job.join(.5)
        self.assertFalse(job.is_alive())
        self.assertFalse(results[0].ok)
        self.assertFalse(back.pending.is_set())

    def test_supervisor_opt_in_starts_authenticated_discovery_without_vpn(self):
        from . import __main__ as supervisor
        state = self.root / "isolated"
        state.mkdir(mode=0o700)
        files = {}
        for name, value in (("key_file", self.key), ("wire_key_file", secrets.token_hex(24).encode())):
            path = state / name
            path.write_bytes(value)
            path.chmod(0o600)
            files[name] = str(path)
        cfg = dict(files, enabled=True, protocol="coop/3", pair_limits={"fortuna": 6.},
                   node=MAC, state=str(state), interface="utun0" if sys.platform == "darwin" else "wg0",
                   local="local", peer="peer", port=1024, export_port=None,
                   approval_file=str(state / "guard"), sites_file=str(state / "sites"),
                   bookmakers_file=str(state / "books"), denials_file=str(state / "denials"),
                   sources={"fortuna": dict(port=1025, stream="prematch", stop_file=str(state / "stop"))})
        stop, calls = threading.Event(), []

        def disconnected(local, peer, port, channel, **kwargs):
            def send(op, body):
                calls.append((op, channel.failover, body["states"]["fortuna"]["status"]))
                stop.set()
                raise ConnectionError
            return send

        timer = threading.Timer(3, stop.set)
        self.addCleanup(timer.cancel)
        timer.start()
        with patch.object(supervisor, "overlay"), patch.object(supervisor, "client", disconnected), ExitStack() as stack:
            supervisor._serve(cfg, stack, stop)
        self.assertEqual(calls, [("hello", True, "hold")])
        self.assertFalse((state / "permit.sock").exists())


class FortunaRecovery(PairHarness):
    primary = "fortuna"

    def test_unidentified_fortuna_hold_survives_healthy_and_unbound_clear(self):
        self.paired()
        marker = self.root / MAC / "fortuna.backoff"
        report = self.workers[MAC]["fortuna"].producer.changes()
        for restart, state in itertools.product((False, True), ("ok", "degraded", "syncing", "stale")):
            with self.subTest(restart=restart, state=state):
                marker.unlink(missing_ok=True)
                self.boot(MAC)
                worker = self.workers[MAC]["fortuna"]
                if restart:
                    marker.write_text(json.dumps([self.now]))
                    self.boot(MAC)
                    worker = self.workers[MAC]["fortuna"]
                else:
                    self.bound(worker, report, Health(False, "backoff"), "hold", None)
                self.assertTrue(marker.exists())
                reasons = () if state in ("ok", "degraded") else ("clear", str(self.now), str(self.now + 30.))
                health = Health(state != "stale", state, reasons, 30.)
                with patch.object(worker.producer, "changes", return_value=replace(report, at=self.now, health=health)):
                    worker.pump()
                self.assertTrue(marker.exists())
                self.assertTrue(worker._backoff)
                self.now += 23.
                for _ in range(12):
                    self.assertNotIn("fortuna", self.step())

    def _isolated_coop_pair(self, seq):
        """Fresh two-node coop/3 pair in its own directory (no leftover holds/backoffs)."""
        case_root = self.root / f"i{seq}"
        case_root.mkdir(exist_ok=True)
        now = [1000.]
        link = ["up"]
        limits = {"fortuna": 6., "nike": 4., "tipos": 1.}
        key = secrets.token_bytes(32)
        channels, peers, workers = {}, {}, {}
        starts = []
        paid = {MAC: 0, BACK: 0}
        orig_grant = Peer._grant

        def rpc(op, body, **kwargs):
            ch = channels[MAC]
            raw = ch.request(op, body, **kwargs)
            if link[0] == "down":
                raise ConnectionError
            reply = channels[BACK].receive(raw, peers[BACK])
            if link[0] == "one-way":
                raise TimeoutError
            return ch.reply(raw, reply)

        def boot(node):
            state = case_root / node
            state.mkdir(exist_ok=True)
            clock = lambda: now[0]
            channels[node] = Channel(key, clock, failover=True)
            gate = limits.get
            peer = Peer(node, limits, state, gate, clock=clock, monotonic=clock,
                        rpc=rpc if node == MAC else None)
            peers[node] = peer
            workers[node] = {
                book: Worker(book, gate, peer.local, Source(book, clock), clock=clock, monotonic=clock,
                             authority=peer.view, state=state, budget_wait=peer.budget_wait)
                for book in limits
            }
            for book in limits:
                peer.view.catalogue(book, fixture(clock() - 1))

        def step(nodes=(MAC, BACK), *, skip=()):
            now[0] += .25
            if MAC in nodes:
                peers[MAC].discover()
            owners = {}
            for node in nodes:
                for book, worker in workers[node].items():
                    worker.heartbeat()
                    if book not in skip and admit_start(worker):
                        owners.setdefault(book, set()).add(node)
                        starts.append((now[0], node, book))
                        self.assertEqual(worker.pump(), 0 if native(book) else 1)
            return owners

        def grant_spy(peer, book, lane, t, cap):
            ok = orig_grant(peer, book, lane, t, cap)
            if ok and book == "fortuna" and peer.state.parent == case_root:
                paid[peer.node] += 1
            return ok

        patcher = patch.object(Peer, "_grant", grant_spy)
        patcher.start()
        self.addCleanup(patcher.stop)
        for node in (MAC, BACK):
            boot(node)
        now[0] += 23
        for _ in range(28):
            step()
        return SimpleNamespace(root=case_root, now=now, link=link, limits=limits,
                               peers=peers, workers=workers, starts=starts, paid=paid,
                               boot=boot, step=step)

    @staticmethod
    def _fake_json_response(status, body=None, headers=None):
        raw = b"" if body is None else json.dumps(body).encode("utf-8")
        return SimpleNamespace(
            status_code=status,
            headers=dict(headers or {}),
            url="https://offline.invalid/",
            history=(),
            raw=None,
            iter_content=lambda chunk_size=65536: iter((raw,)) if raw else iter(()),
            json=lambda: body,
            close=lambda: None,
        )

    def _fortuna_offer_handler(self, clock):
        sport_id = "ufo:sprt:0w"
        tour_id = "ufo:tour:0w-001"
        fx_id = "ufo:mtch:cold-1"
        mk_id = "ufo:mkt:cold-1"

        def handle(url, params=None, **kwargs):
            path = requests.utils.urlparse(url).path
            if path == "/structure/api/v1_0/sports":
                return self._fake_json_response(200, [{
                    "id": sport_id, "name": "Hokej", "seoName": "hokej",
                    "type": "hockey", "fixturesCount": 1, "features": ["MATCHES"],
                }])
            if path == f"/structure/api/v1_0/sport/{sport_id}/tournaments":
                return self._fake_json_response(200, {
                    "sport": {"id": sport_id, "fixturesCount": 1},
                    "categories": [],
                    "tournaments": [{
                        "id": tour_id, "sportId": sport_id, "categoryId": None,
                        "name": "Test", "fixturesCount": 1, "features": ["MATCHES"], "seoName": "test",
                    }],
                })
            if path == f"/structure/api/v1_0/tournament/{tour_id}/matches":
                return self._fake_json_response(200, {
                    "tournament": {"id": tour_id, "sportId": sport_id, "name": "Test",
                                   "fixturesCount": 1, "features": ["MATCHES"]},
                    "fixtures": [{
                        "id": fx_id, "sportId": sport_id, "categoryId": "ufo:ctgr:test",
                        "tournamentId": tour_id, "kind": "PREMATCH", "name": "A - B",
                        "participants": [{"id": None, "name": "A", "type": "HOME"},
                                         {"id": None, "name": "B", "type": "AWAY"}],
                        "startDatetime": int((clock() + 7200) * 1000), "status": "ACTIVE",
                        "hasMarkets": True, "totalMarketCount": 1, "sportSeoName": "hokej",
                        "categorySeoName": "test", "tournamentSeoName": "test-t",
                        "seoName": "cold-1", "features": [], "marketTypeIds": [], "sportradarIds": [],
                    }],
                })
            if path == f"/markets/api/v1_0/fixture/{fx_id}/markets":
                rows = [
                    {"id": f"{mk_id}-{sel}", "marketId": mk_id, "name": sel, "odds": odds,
                     "displayType": "OPEN", "longName": None, "previousOdds": None,
                     "optionTypeId": None, "badges": None,
                     "order": {"rowOrder": i, "columnOrder": 0}, "specifiers": None}
                    for i, (sel, odds) in enumerate((("1", 1.8), ("0", 3.5), ("2", 2.4)))
                ]
                return self._fake_json_response(200, [{
                    "id": mk_id, "fixtureId": fx_id, "marketTypeId": "ufo:mtyp:0w-00",
                    "marketTypeName": "Výsledok zápasu", "name": "Výsledok zápasu",
                    "kind": "PREMATCH", "variant": "STANDARD", "specifiers": None,
                    "syntheticGroupKey": None, "order": 1, "overview": True, "outcomes": rows,
                }])
            if path == f"/markets/api/v1_0/codebook/sport/{sport_id}/overview-market-types":
                return self._fake_json_response(200, [])
            raise AssertionError(f"unexpected URL {url}")

        return handle

    def _fortuna_live_stack(self, stack, env, node, handler, *, rate_state=None, tag="", **options):
        from ..bookmakers.fortuna.adapter import FortunaAdapter
        from ..fortuna.prematch import PrematchConfig, PrematchEngine
        from ..ingestion.transport.http import PoliteHTTP
        from . import protocol
        from .worker import admit

        worker = env.workers[node]["fortuna"]
        sock_path = str(env.root / f"{node[0]}{tag}.p")
        srv = protocol.server(sock_path, lambda conn: admit(conn, env.workers[node]))
        stack.callback(srv.server_close)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        stack.callback(thread.join, 2)
        stack.callback(srv.shutdown)
        local_dir = env.root / f"{node[0]}{tag}d"
        local_dir.mkdir(exist_ok=True)
        stop_file = local_dir / "stop"
        proc_env = {"SUREBET_COOP_SOCKET": sock_path, "SUREBET_NATIVE_STOP_FILE": str(stop_file)}
        with patch.dict(os.environ, proc_env, clear=True):
            http = PoliteHTTP("https://offline.invalid", {}, "fortuna", clock=worker.clock,
                              rate_wait=lambda *_: None, rate_state=rate_state, **options)
        stack.callback(http.session.close)
        get_patch = patch.object(http.session, "get", side_effect=handler)
        get_patch.start()
        stack.callback(get_patch.stop)
        engine = PrematchEngine(http, PrematchConfig(workers=1, overview_refresh=False, fit=False),
                                clock=worker.clock)
        stack.callback(engine.close)
        adapter = FortunaAdapter(engine, threads=False, clock=worker.clock)
        adapter.start()
        stack.callback(adapter.stop)
        store = OddsStore(clock=worker.clock)
        token = secrets.token_hex(24)
        wire_srv = wire.serve(store, port=0, token=token)
        stack.callback(wire_srv.server_close)
        stack.callback(wire_srv.shutdown)
        worker.producer = Producer("fortuna", wire_srv.server_port, "prematch", token, pauses=True)
        stack.callback(worker.producer.close)
        # Simulate the future local capability only. The real changes export,
        # socket, paid v3 grants and fail-closed native ingest stay in the loop.
        worker.producer.coop_info = Source(worker.book, worker.clock).coop_info
        name = infos()["fortuna"].bookmaker

        def pump_adapter():
            batch = adapter.collect()[0]
            self.assertEqual(store.apply(batch).status, APPLIED)
            default_health = store.changes(name, "prematch", coop_health=True).health
            self.assertEqual(default_health.reasons, ())
            worker.pump()
            return store.changes(name, "prematch", coop_health=True, coop_pause=True).health

        return SimpleNamespace(http=http, engine=engine, adapter=adapter, store=store,
                               worker=worker, stop_file=stop_file, pump=pump_adapter)

    def test_fortuna_cold_start_restored_backoff_recovers_in_both_directions(self):
        for idx, (cold, healthy) in enumerate(((MAC, BACK), (BACK, MAC))):
            with self.subTest(cold=cold, healthy=healthy), ExitStack() as stack:
                env = self._isolated_coop_pair(idx)
                env.link[0] = "down"
                rate_file = env.root / f"rate_{idx}.json"
                rate_file.write_text(json.dumps({
                    "schema": "surebet-native-rates/1",
                    "rates": {"fortuna": {"prematch": {
                        "backoff": env.now[0] + 10.0, "current": 2.0, "ceiling": 2.0,
                        "strikes": 1, "baseline": 0.0, "adjustments": [], "lastChange": env.now[0],
                    }}},
                }))
                live = self._fortuna_live_stack(
                    stack, env, cold, self._fortuna_offer_handler(env.workers[cold]["fortuna"].clock),
                    rate_state=rate_file, tag=f"r{idx}",
                )
                paid_before = env.paid[cold]
                self.assertTrue(live.http.paused())
                self.assertIsNone(live.http.coop_pause())
                health = live.pump()
                self.assertEqual(health.state, "backoff")
                self.assertEqual(health.reasons, ())
                self.assertTrue((env.root / cold / "fortuna.backoff").exists())
                # Active restored backoff blocks permits and sends zero HTTP requests.
                env.step((cold,), skip={"fortuna"})
                self.assertFalse(live.worker.begin(None))
                live.engine.run_cycle(env.now[0] + 1.0, until_idle=True)
                self.assertEqual(live.http.total, 0)
                self.assertEqual(env.paid[cold], paid_before)
                # After the backoff expires, cold PrematchEngine still reports syncing.
                env.now[0] += 12.0
                self.assertFalse(live.http.paused())
                health = live.pump()
                self.assertEqual(health.state, "syncing")
                self.assertFalse((env.root / cold / "fortuna.backoff").exists(),
                                 f"cold-start restored backoff deadlocked on {cold}")
                # Cold node gets paid permits through admit and completes full discovery.
                for _ in range(24):
                    env.step((cold,), skip={"fortuna"})
                    if live.adapter.ready():
                        break
                    live.engine.run_cycle(env.now[0] + 1.0, until_idle=True)
                    live.pump()
                self.assertTrue(live.adapter.ready())
                self.assertEqual(live.pump().state, "ok")
                self.assertEqual(live.http.total, env.paid[cold] - paid_before)
                self.assertGreaterEqual(live.http.total, 4)
                # Reconnecting does not stop the healthy partner.
                env.link[0] = "up"
                for _ in range(28):
                    env.step(skip={"fortuna"})
                self.assertFalse((env.root / healthy / "fortuna.stop").exists())
                self.assertFalse((env.root / cold / "fortuna.stop").exists())
                self.assertEqual(env.workers[healthy]["fortuna"]._backoff, False)
                self.assertTrue(any(
                    (fence := env.workers[n]["fortuna"].lease.get("fence"))
                    and env.workers[n]["fortuna"].valid(fence)
                    for n in (MAC, BACK)
                ))

    def test_fortuna_cold_start_dns_tls_timeout_recovers_both_directions_and_reconnect(self):
        cases = (
            ("dns", lambda: self.connect_error(socket.gaierror(socket.EAI_AGAIN, "DNS"))),
            ("tls", lambda: requests.exceptions.SSLError()),
            ("timeout", lambda: requests.Timeout()),
        )
        seq = 10
        for cold, healthy in ((MAC, BACK), (BACK, MAC)):
            for label, make_exc in cases:
                for reconnect_during_pause in (False, True):
                    seq += 1
                    with self.subTest(cold=cold, fault=label, reconnect_during_pause=reconnect_during_pause), \
                            ExitStack() as stack:
                        env = self._isolated_coop_pair(seq)
                        env.link[0] = "down"
                        recover_now = [False]
                        good = self._fortuna_offer_handler(env.workers[cold]["fortuna"].clock)

                        def handler(url, params=None, **kwargs):
                            if not recover_now[0]:
                                raise make_exc()
                            return good(url, params=params, **kwargs)

                        live = self._fortuna_live_stack(
                            stack, env, cold, handler, rate_initial_rps=2., tag=f"f{seq}",
                        )
                        paid_before = env.paid[cold]
                        # Drive 3 real PrematchEngine /sports attempts through admit until AdaptiveRate pauses.
                        for attempt in range(3):
                            for _ in range(16):
                                env.step((cold,), skip={"fortuna"})
                                live.engine.run_cycle(env.now[0] + 1.0, until_idle=True)
                                if live.http.total > attempt or live.http.paused():
                                    break
                            self.assertEqual(live.http.total, attempt + 1)
                            if attempt < 2:
                                env.now[0] += 61.0
                        self.assertTrue(live.http.paused())
                        self.assertIsNone(live.http.coop_pause())
                        self.assertEqual(live.pump().state, "backoff")
                        self.assertTrue((env.root / cold / "fortuna.backoff").exists())
                        if reconnect_during_pause:
                            env.link[0] = "up"
                            for _ in range(8):
                                env.step(skip={"fortuna"})
                            # Healthy partner respects the active unproven pause (hold).
                            self.assertFalse(env.workers[healthy]["fortuna"].begin(None))
                        # Advance past the 5 s AdaptiveRate pause before any /sports success.
                        env.now[0] += 6.0
                        self.assertFalse(live.http.paused())
                        health = live.pump()
                        self.assertEqual(health.state, "stale")
                        self.assertFalse((env.root / cold / "fortuna.backoff").exists(),
                                         f"cold-start {label} stale deadlocked on {cold}")
                        if not reconnect_during_pause:
                            env.link[0] = "up"
                        for _ in range(28):
                            env.step(skip={"fortuna"})
                        self.assertFalse((env.root / healthy / "fortuna.stop").exists())
                        self.assertFalse((env.root / cold / "fortuna.stop").exists())
                        # Switch back solo if cold is BACK so cold's own PrematchEngine proves recovery.
                        recover_now[0] = True
                        env.link[0] = "down"
                        env.now[0] += 60.0
                        for _ in range(24):
                            env.step((cold,), skip={"fortuna"})
                            if live.adapter.ready():
                                break
                            live.engine.run_cycle(env.now[0] + 1.0, until_idle=True)
                            live.pump()
                        self.assertTrue(live.adapter.ready())
                        self.assertEqual(live.pump().state, "ok")
                        self.assertEqual(live.http.total, env.paid[cold] - paid_before)
                        env.link[0] = "up"
                        for _ in range(28):
                            env.step(skip={"fortuna"})
                        self.assertFalse((env.root / healthy / "fortuna.stop").exists())
                        self.assertEqual(live.http.total, env.paid[cold] - paid_before)

    def _fortuna_long_503(self, env, cold, rate_file, tag):
        """A real producer meets Retry-After over MAX_PAUSE, reports it, then its process ends."""
        env.link[0] = "down"
        with ExitStack() as stack:
            live = self._fortuna_live_stack(
                stack, env, cold,
                lambda url, **kw: self._fake_json_response(503, headers={"Retry-After": "90000"}),
                rate_state=rate_file, tag=tag)
            for _ in range(16):
                env.step((cold,), skip={"fortuna"})
                live.engine.run_cycle(env.now[0] + 1.0, until_idle=True)
                if live.http.total:
                    break
            self.assertEqual(live.http.total, 1)
            health = live.pump()
            self.assertEqual((health.state, health.reasons), ("backoff", ()))
        self.assertTrue((env.root / cold / "fortuna.backoff").exists())
        env.link[0] = "up"
        for _ in range(8):
            env.step(skip={"fortuna"})

    def test_fortuna_restarted_producer_without_pause_record_keeps_both_nodes_held(self):
        seq = 100
        for cold, partner in ((MAC, BACK), (BACK, MAC)):
            for record, sidecar_restart in itertools.product(("missing", "unreadable", "older"), (False, True)):
                seq += 1
                with self.subTest(cold=cold, record=record, sidecar_restart=sidecar_restart), ExitStack() as stack:
                    env = self._isolated_coop_pair(seq)
                    rate_file = env.root / "rate.json"
                    before = env.now[0]
                    self._fortuna_long_503(env, cold, rate_file, f"a{seq}")
                    if record == "missing":
                        rate_file.unlink()
                    elif record == "unreadable":
                        rate_file.write_text("{")
                    else:
                        # The long pause was never saved; an earlier, already finished one is still on disk.
                        saved = json.loads(rate_file.read_text())
                        saved["rates"]["fortuna"]["prematch"]["backoff"] = before - 5.0
                        rate_file.write_text(json.dumps(saved))
                    env.now[0] += 5.0
                    if sidecar_restart:
                        env.boot(cold)
                    live = self._fortuna_live_stack(
                        stack, env, cold, self._fortuna_offer_handler(env.workers[cold]["fortuna"].clock),
                        rate_state=rate_file, tag=f"b{seq}")
                    self.assertFalse(live.http.paused())
                    for _ in range(4):
                        live.pump()
                        self.assertTrue((env.root / cold / "fortuna.backoff").exists())
                        env.step(skip={"fortuna"})
                        for node in (MAC, BACK):
                            self.assertFalse(env.workers[node]["fortuna"].begin(None), node)
                        live.engine.run_cycle(env.now[0] + 1.0, until_idle=True)
                    self.assertEqual(live.http.total, 0)
                    # The partner keeps the shared hold across its own restart without a connection.
                    env.link[0] = "down"
                    env.boot(partner)
                    env.now[0] += 30.0
                    for _ in range(16):
                        self.assertNotIn("fortuna", env.step((partner,)))

    def test_fortuna_both_restarts_reject_a_deadline_older_than_the_last_backoff(self):
        for seq, (cold, age) in enumerate(itertools.product((MAC, BACK), (60., 3600.)), 120):
            with self.subTest(cold=cold, age=age), ExitStack() as stack:
                env = self._isolated_coop_pair(seq)
                rate_file = env.root / "rate.json"
                before = env.now[0]
                self._fortuna_long_503(env, cold, rate_file, f"a{seq}")
                saved = json.loads(rate_file.read_text())
                saved["rates"]["fortuna"]["prematch"]["backoff"] = before - 5.0
                rate_file.write_text(json.dumps(saved))
                env.link[0] = "down"
                env.now[0] = before - 5.0 + age
                env.boot(cold)
                live = self._fortuna_live_stack(
                    stack, env, cold, self._fortuna_offer_handler(env.workers[cold]["fortuna"].clock),
                    rate_state=rate_file, tag=f"b{seq}")
                self.assertFalse(live.http.paused())
                self.assertEqual(live.pump().state, "syncing")
                env.now[0] += 30.0
                for _ in range(16):
                    env.step((cold,), skip={"fortuna"})
                    self.assertFalse(live.worker.begin(None))
                    live.engine.run_cycle(env.now[0] + 1.0, until_idle=True)
                    live.pump()
                self.assertEqual(live.http.total, 0)
                self.assertTrue((env.root / cold / "fortuna.backoff").exists())

    def _fortuna_overlapping_503(self, stack, env, cold, rate_file, tag, *, lost):
        """Two paid requests are in flight together; the second answer extends the first one's pause.

        With `lost`, only the write of that extension fails. Returns the stack and the first answer's time.
        """
        env.link[0] = "down"
        entered, release = ([threading.Event() for _ in range(2)] for _ in range(2))
        waits, order = ("61", "90000.6"), itertools.count()

        def handler(url, **kwargs):
            i = next(order)
            entered[i].set()
            self.assertTrue(release[i].wait(10))
            return self._fake_json_response(503, headers={"Retry-After": waits[i]})

        live = self._fortuna_live_stack(stack, env, cold, handler, rate_state=rate_file, tag=tag)
        paid_before = env.paid[cold]
        for _ in range(40):
            env.step((cold,), skip={"fortuna"})
            if live.worker.lease.get("fence"):
                break
        threads, results = [], []
        for i in range(2):
            threads.append(threading.Thread(
                target=lambda: results.append(live.http.get("/structure/api/v1_0/sports", endpoint="sports")),
                daemon=True))
            threads[i].start()
            self.assertTrue(entered[i].wait(10))
            if not i:
                for _ in range(2):
                    env.step((cold,), skip={"fortuna"})
        self.assertEqual((live.http.in_flight, live.http.total, env.paid[cold] - paid_before), (2, 2, 2))
        with patch("surebet.ingestion.transport.http.retry_after", lambda value, now: float(value)):
            first = env.now[0]
            release[0].set()
            threads[0].join(10)
            saved = json.loads(rate_file.read_text())["rates"]["fortuna"]["prematch"]["backoff"]
            self.assertEqual(saved, first + 61.)
            env.now[0] = first + .6
            failing = patch("surebet.ingestion.transport.rate.tempfile.mkstemp", side_effect=OSError)
            with failing if lost else ExitStack():
                release[1].set()
                threads[1].join(10)
        self.assertEqual([r.status for r in results], [503, 503])
        self.assertAlmostEqual(live.http.paused_until, first + 90001.2)
        saved = json.loads(rate_file.read_text())["rates"]["fortuna"]["prematch"]["backoff"]
        self.assertAlmostEqual(saved, first + (61. if lost else 90001.2))
        env.now[0] = first + 2.
        health = live.pump()
        self.assertEqual((health.state, health.reasons), ("backoff", ()))
        self.assertTrue((env.root / cold / "fortuna.backoff").exists())
        return live, first

    def test_fortuna_lost_extension_of_an_overlapping_pause_stays_held_after_both_restarts(self):
        cases = itertools.product(((MAC, BACK), (BACK, MAC)), ((5., 62.), (90., 120.)))
        for seq, ((cold, partner), (restart, check)) in enumerate(cases, 130):
            with self.subTest(cold=cold, restart=restart), ExitStack() as stack:
                env = self._isolated_coop_pair(seq)
                rate_file = env.root / "rate.json"
                with ExitStack() as before:
                    _, first = self._fortuna_overlapping_503(before, env, cold, rate_file, f"a{seq}", lost=True)
                env.now[0] = first + restart
                env.boot(cold)
                live = self._fortuna_live_stack(
                    stack, env, cold, self._fortuna_offer_handler(env.workers[cold]["fortuna"].clock),
                    rate_state=rate_file, tag=f"b{seq}")
                live.pump()
                env.now[0] = first + check
                self.assertFalse(live.http.paused())
                self.assertEqual(live.pump().state, "syncing")
                self.assertTrue((env.root / cold / "fortuna.backoff").exists())
                for link in ("down", "up"):
                    env.link[0] = link
                    for _ in range(28):
                        env.step((cold,) if link == "down" else (MAC, BACK), skip={"fortuna"})
                        self.assertFalse(env.workers[cold]["fortuna"].begin(None))
                        live.engine.run_cycle(env.now[0] + 1.0, until_idle=True)
                        live.pump()
                    self.assertEqual(live.http.total, 0)
                self.assertFalse(env.workers[partner]["fortuna"].begin(None))
                env.link[0] = "down"
                env.boot(partner)
                env.now[0] += 30.
                for _ in range(16):
                    self.assertNotIn("fortuna", env.step((partner,)))

    def test_fortuna_overlapping_pause_still_expires_when_its_last_extension_is_known(self):
        # Saved by the producer, or lost on disk while the producer itself keeps running.
        for seq, (cold, saved) in enumerate(itertools.product((MAC, BACK), (True, False)), 140):
            with self.subTest(cold=cold, saved=saved), ExitStack() as stack:
                env = self._isolated_coop_pair(seq)
                rate_file = env.root / "rate.json"
                before = ExitStack()
                stack.callback(before.close)
                live, first = self._fortuna_overlapping_503(before, env, cold, rate_file, f"a{seq}", lost=not saved)
                producer = live.worker.producer
                env.boot(cold)
                if saved:
                    before.close()
                    live = self._fortuna_live_stack(
                        stack, env, cold, self._fortuna_offer_handler(env.workers[cold]["fortuna"].clock),
                        rate_state=rate_file, tag=f"b{seq}")
                else:
                    env.workers[cold]["fortuna"].producer = producer
                    live.worker = env.workers[cold]["fortuna"]

                def report():
                    self.assertEqual(live.store.apply(live.adapter.collect()[0]).status, APPLIED)
                    env.workers[cold]["fortuna"].pump()

                env.now[0] = first + 90001.
                report()
                self.assertTrue((env.root / cold / "fortuna.backoff").exists())
                env.now[0] = first + 90002.
                report()
                self.assertFalse((env.root / cold / "fortuna.backoff").exists())
                self.assertTrue(any(
                    env.step((cold,), skip={"fortuna"}) is not None and env.workers[cold]["fortuna"].begin(None)
                    for _ in range(40)))

    def bound(self, worker, report, health, scope, pause, *, started=None):
        """One report as projected by the real export for the sidecar."""
        from .health import TransportPause, project_health
        started = self.now if started is None else started
        health = TransportPause(health.usable, health.state, (), 30., scope, started, self.now + 30., pause)
        health = project_health(health, health.usable, 30., gap=False, pauses=2)
        with patch.object(worker.producer, "changes", return_value=replace(report, at=self.now, health=health)):
            worker.pump()

    def test_only_the_end_of_the_same_pause_releases_a_saved_backoff(self):
        self.paired()
        marker = self.root / MAC / "fortuna.backoff"
        report = self.workers[MAC]["fortuna"].producer.changes()
        process, other = "a" * 32, "b" * 32
        paused = Health(False, "backoff")
        cases = (
            ("same", [f"{process}.2"], f"{process}.2", False),
            ("extended later", [f"{process}.2"], f"{process}.10", False),
            ("extension reported", [f"{process}.1", f"{process}.2"], f"{process}.2", False),
            ("earlier", [f"{process}.2"], f"{process}.1", True),
            ("earlier reported last", [f"{process}.2", f"{process}.1"], f"{process}.1", True),
            ("other process", [f"{process}.2"], f"{other}.2", True),
            ("unrelated reports", [f"{process}.2", f"{other}.1"], f"{process}.2", True),
            ("unrelated reports, last", [f"{process}.2", f"{other}.1"], f"{other}.1", True),
            ("lost identity", [f"{process}.2", None], f"{process}.2", True),
            ("no identity", [f"{process}.2"], None, True),
            ("malformed", [f"{process}.2"], f"{process}.02", True),
            ("wrong type", [f"{process}.2"], 2, True),
        )
        ends = (Health(True, "syncing"), Health(False, "stale"), Health(True, "ok"), Health(True, "degraded"))
        for (label, holds, end, held), restart, health in itertools.product(cases, (False, True), ends):
            with self.subTest(label=label, restart=restart, state=health.state):
                marker.unlink(missing_ok=True)
                self.boot(MAC)
                for pause in holds:
                    self.now += 1.
                    self.bound(self.workers[MAC]["fortuna"], report, paused, "hold", pause)
                self.now += 1.
                if restart:
                    self.boot(MAC)
                self.bound(self.workers[MAC]["fortuna"], report, health, "clear", end)
                self.assertEqual(marker.exists(), held)

    def test_same_pause_never_releases_before_its_last_report(self):
        self.paired()
        marker = self.root / MAC / "fortuna.backoff"
        worker = self.workers[MAC]["fortuna"]
        report, pause = worker.producer.changes(), "a" * 32 + ".1"
        self.bound(worker, report, Health(False, "backoff"), "hold", pause)
        self.now += 1.
        for started, held in ((self.now - 1.1, True), (self.now - 1., False)):
            self.bound(worker, report, Health(True, "syncing"), "clear", pause, started=started)
            self.assertEqual(marker.exists(), held)

    def test_malformed_saved_pause_is_never_released(self):
        self.paired()
        marker = self.root / MAC / "fortuna.backoff"
        report, pause = self.workers[MAC]["fortuna"].producer.changes(), "a" * 32 + ".1"
        at = self.now
        for content in ([at, None], [at, ""], [at, 1], [at, pause + "x"], [at, pause, pause], [at, [pause]],
                        [pause], [at]):
            marker.write_text(json.dumps(content))
            self.boot(MAC)
            for state in ("syncing", "ok"):
                with self.subTest(content=content, state=state):
                    self.bound(self.workers[MAC]["fortuna"], report, Health(True, state), "clear", pause)
                    self.assertTrue(marker.exists())

    def test_failed_backoff_write_is_retried_until_the_latest_pause_is_saved(self):
        self.paired()
        marker = self.root / MAC / "fortuna.backoff"
        worker = self.workers[MAC]["fortuna"]
        report, paused, process = worker.producer.changes(), Health(False, "backoff"), "a" * 32
        self.bound(worker, report, paused, "hold", f"{process}.1")
        with patch.object(Path, "open", side_effect=OSError), self.assertRaises(OSError):
            self.bound(worker, report, paused, "hold", f"{process}.2")
        self.assertFalse(worker.begin(None))
        self.bound(worker, report, paused, "hold", f"{process}.2")
        self.assertEqual(json.loads(marker.read_text()), [self.now, f"{process}.2"])

    def test_native_pause_identity_is_saved_with_its_exact_deadline(self):
        from ..ingestion.transport.rate import AdaptiveRate, pause_covers
        path = self.root / "rate.json"

        def load(at=1000.):
            return AdaptiveRate("fortuna", "prematch", 2., initial_rps=2., state=path, clock=lambda: at)

        rate = load()
        self.assertEqual(rate.pause(), (0., None))
        rate.brake("transient_errors")
        first = rate.pause()
        self.assertEqual(load().pause(), first)
        rate.note_pause(1002.)  # shorter: still the same pause
        self.assertEqual(rate.pause(), first)
        rate.note_pause(1061.)
        last = rate.pause()
        self.assertTrue(pause_covers(last[1], first[1]))
        self.assertFalse(pause_covers(first[1], last[1]))
        restarted = load()
        self.assertEqual(restarted.pause(), last)
        restarted.identify_pause()
        self.assertEqual(restarted.pause(), last)
        restarted.note_pause(1100.)
        self.assertFalse(pause_covers(restarted.pause()[1], last[1]) or pause_covers(last[1], restarted.pause()[1]))
        saved = json.loads(path.read_text())
        entry = saved["rates"]["fortuna"]["prematch"]
        name, until = entry["pause"]
        for bad in (None, name, [], [name], [name, until - 1.], [name, str(until)], [name, True], [name + "x", until],
                    [1, until], [name, until, 1], {"id": name}):
            entry["pause"] = bad
            path.write_text(json.dumps(saved))
            with self.subTest(bad=bad):
                self.assertEqual(load().pause(), (1100., None))
                ended = load(1200.)
                ended.identify_pause()
                self.assertIsNone(ended.pause()[1])
        active = load()
        active.identify_pause()
        self.assertEqual(active.pause()[0], 1100.)
        self.assertNotIn(active.pause()[1], (None, name))
        self.assertEqual(load().pause(), active.pause())

    def test_unknown_backoff_time_is_never_cleared_automatically(self):
        self.paired()
        marker = self.root / MAC / "fortuna.backoff"
        for content in (b"", b"{", b"[1000", b"[]", b"[0]", b"[true]", b"[NaN]", b"[Infinity]", b"1000", b"\xff"):
            marker.write_bytes(content)
            self.boot(MAC)
            worker = self.workers[MAC]["fortuna"]
            report = worker.producer.changes()
            for health in (report.health,
                           Health(True, "syncing", ("clear", str(self.now - 1.), str(self.now + 29.)), 30.)):
                with self.subTest(content=content, state=health.state), \
                        patch.object(worker.producer, "changes", return_value=replace(report, health=health)):
                    worker.pump()
                    self.assertTrue(marker.exists())
                    self.assertFalse(worker.begin(None))

    def test_restarted_worker_compares_clear_with_the_latest_saved_backoff(self):
        self.paired()
        marker = self.root / MAC / "fortuna.backoff"
        worker = self.workers[MAC]["fortuna"]
        report = worker.producer.changes()
        pause = "a" * 32 + ".1"
        for _ in range(2):
            self.now += 10.
            self.bound(worker, report, Health(False, "backoff"), "hold", pause)
        last = self.now
        self.now += 5.
        self.boot(MAC)
        worker = self.workers[MAC]["fortuna"]
        for started, held in ((last - 1., True), (last, False)):
            self.bound(worker, report, Health(True, "syncing"), "clear", pause, started=started)
            self.assertEqual(marker.exists(), held)

    def test_fortuna_restored_deadline_that_ended_while_down_still_recovers(self):
        for seq, (cold, sidecar_restart) in enumerate(itertools.product((MAC, BACK), (False, True)), 110):
            with self.subTest(cold=cold, sidecar_restart=sidecar_restart), ExitStack() as stack:
                env = self._isolated_coop_pair(seq)
                rate_file = env.root / "rate.json"
                self._fortuna_long_503(env, cold, rate_file, f"a{seq}")
                env.link[0] = "down"
                if sidecar_restart:
                    env.boot(cold)
                env.now[0] += 90600.0
                live = self._fortuna_live_stack(
                    stack, env, cold, self._fortuna_offer_handler(env.workers[cold]["fortuna"].clock),
                    rate_state=rate_file, tag=f"b{seq}")
                self.assertFalse(live.http.paused())
                self.assertEqual(live.pump().state, "syncing")
                self.assertFalse((env.root / cold / "fortuna.backoff").exists())
                for _ in range(24):
                    env.step((cold,), skip={"fortuna"})
                    if live.adapter.ready():
                        break
                    live.engine.run_cycle(env.now[0] + 1.0, until_idle=True)
                    live.pump()
                self.assertTrue(live.adapter.ready())

    def test_fortuna_cold_start_preserves_stop_unknown_deadline_and_rejects_stale_clear(self):
        from .health import TransportPause, clear_evidence, project_health
        # 1. STOP after cold-start pause release latches STOP on both hosts.
        with ExitStack() as stack:
            env = self._isolated_coop_pair(90)
            env.link[0] = "down"
            rate_file = env.root / "rate_stop.json"
            rate_file.write_text(json.dumps({
                "schema": "surebet-native-rates/1",
                "rates": {"fortuna": {"prematch": {
                    "backoff": env.now[0] + 5.0, "current": 2.0, "ceiling": 2.0,
                    "strikes": 1, "baseline": 0.0, "adjustments": [], "lastChange": env.now[0],
                }}},
            }))
            live = self._fortuna_live_stack(
                stack, env, MAC,
                lambda url, **kw: self._fake_json_response(403, {}),
                rate_state=rate_file, tag="st",
            )
            self.assertEqual(live.pump().state, "backoff")
            env.now[0] += 7.0
            self.assertEqual(live.pump().state, "syncing")
            env.step((MAC,), skip={"fortuna"})
            live.engine.run_cycle(env.now[0] + 1.0, until_idle=True)
            self.assertTrue(live.http._access_stopped())
            self.assertEqual(live.pump().state, "stopped")
            env.link[0] = "up"
            for _ in range(28):
                env.step(skip={"fortuna"})
            for node in (MAC, BACK):
                self.assertTrue((env.root / node / "fortuna.stop").exists())
            env.now[0] += 60.0
            self.assertEqual(live.pump().state, "stopped")
            self.assertFalse(live.worker.begin(None))
            self.assertFalse(env.workers[BACK]["fortuna"].begin(None))

        # 2. Unknown / > MAX_PAUSE restored deadline stays held on both nodes and after disconnect.
        with ExitStack() as stack:
            env = self._isolated_coop_pair(91)
            rate_file = env.root / "rate_long.json"
            rate_file.write_text(json.dumps({
                "schema": "surebet-native-rates/1",
                "rates": {"fortuna": {"prematch": {
                    "backoff": env.now[0] + 90000.0, "current": 2.0, "ceiling": 2.0,
                    "strikes": 1, "baseline": 0.0, "adjustments": [], "lastChange": env.now[0],
                }}},
            }))
            live = self._fortuna_live_stack(
                stack, env, MAC, self._fortuna_offer_handler(env.workers[MAC]["fortuna"].clock),
                rate_state=rate_file, tag="lg",
            )
            self.assertEqual(live.pump().state, "backoff")
            self.assertTrue((env.root / MAC / "fortuna.backoff").exists())
            for _ in range(8):
                env.step(skip={"fortuna"})
            env.now[0] += 3600.0
            self.assertEqual(live.pump().state, "backoff")
            self.assertTrue((env.root / MAC / "fortuna.backoff").exists())
            self.assertFalse(env.workers[MAC]["fortuna"].begin(None))
            self.assertFalse(env.workers[BACK]["fortuna"].begin(None))
            env.link[0] = "down"
            env.now[0] += 30.0
            for _ in range(16):
                self.assertNotIn("fortuna", env.step((BACK,)))

        # 3. Fail-closed clear boundaries.
        env = self._isolated_coop_pair(92)
        worker = env.workers[MAC]["fortuna"]
        base_batch = worker.producer.changes()
        with patch.object(worker.producer, "changes",
                          return_value=replace(base_batch, at=env.now[0], health=Health(False, "backoff", ttl=30.))):
            worker.pump()
        backoff_at = env.now[0]
        self.assertTrue((env.root / MAC / "fortuna.backoff").exists())
        # Raw syncing/stale without clear proof never releases backoff.
        for bad_health in (
            Health(False, "stale", (), 30.),
            Health(True, "syncing", (), 30.),
            project_health(TransportPause(True, "syncing", (), 30., "clear", backoff_at, backoff_at + 30.),
                           True, 30., gap=False, pauses=False),
            project_health(TransportPause(True, "syncing", (), 30., "clear", backoff_at, backoff_at + 30.),
                           True, 30., gap=True, pauses=True),
            project_health(TransportPause(False, "stale", ("HTTP 403",), 30., "clear", backoff_at, backoff_at + 30.),
                           False, 30., gap=False, pauses=True),
            Health(True, "syncing", ("clear", str(backoff_at - 1.), str(backoff_at + 30.)), 30.),
        ):
            with patch.object(worker.producer, "changes",
                              return_value=replace(base_batch, at=env.now[0], health=bad_health)):
                worker.pump()
            self.assertTrue((env.root / MAC / "fortuna.backoff").exists(), bad_health)
        # clear for another bookmaker is rejected.
        self.assertIsNone(clear_evidence(
            "nike", Health(True, "syncing", ("clear", str(backoff_at), str(backoff_at + 30.)), 30.)))
        # Expired clear (frozen producer after 31 s) never releases backoff.
        env.now[0] += 31.0
        expired = Health(True, "syncing", ("clear", str(backoff_at), str(backoff_at + 30.)), 30.)
        with patch.object(worker.producer, "changes",
                          return_value=replace(base_batch, at=env.now[0], health=expired)):
            worker.pump()
        self.assertTrue((env.root / MAC / "fortuna.backoff").exists())


def stress(seeds=60):
    """Longer offline check. Count charged grants, including lost replies."""
    total = 0
    grant = Peer._grant
    for seed in range(seeds):
        rng = random.Random(seed)
        case = Failover()
        case.setUp()
        try:
            paid = {book: [] for book in case.limits}
            case.limits.update(doxxbet=rng.choice((2., 3., 6., 9.5)), nike=rng.choice((2.5, 4., 8.)),
                               synottip=rng.choice((.05, .4, 1., 1.99)))
            for node in (MAC, BACK):
                case.skew[node] = rng.uniform(-.24, .24)
                case.gates[node] = dict(case.limits)
                case.boot(node)
            case.now += 23

            def charge(peer, book, lane, now, cap):
                if not grant(peer, book, lane, now, cap):
                    return False
                limit = case.limits[book]
                times = paid[book]
                if len(times) >= max(1, int(limit)):
                    case.assertGreaterEqual(case.now - times[-max(1, int(limit))], max(1., 1 / limit) + .15 - 1e-9,
                                            (seed, book, case.link, limit))
                times.append(case.now)
                return True

            with patch.object(Peer, "_grant", charge):
                for i in range(260):
                    if i in (60, 110, 150, 200):
                        case.link = rng.choice(("down", "one-way")) if i in (60, 150) else "up"
                    if i == 115 and seed % 3 == 0:
                        case.boot(rng.choice((MAC, BACK)))
                    case.now += rng.uniform(-.18, .16)  # step adds another .25
                    nodes = rng.sample((MAC, BACK), 1 if rng.random() < .18 else 2)
                    case.step(nodes)
            case.assertTrue(all(paid.values()), seed)
            total += sum(map(len, paid.values()))
        finally:
            case.doCleanups()
    print(f"coop/3: {seeds} seeds, {total} paid grants checked")


if __name__ == "__main__":
    stress()
