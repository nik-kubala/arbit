"""Two independent PREMATCH producers and consumers; all HTTP stays on loopback."""
import json
import os
import secrets
import socket
import threading
import time
from contextlib import ExitStack
from dataclasses import replace
from unittest.mock import patch

from ..ingestion import bridge, wire
from ..ingestion.contract import Batch, Health
from ..ingestion.refresh import RefreshRequest, RefreshResult, STATUS_REFRESHED, extract_market_confirmations
from ..ingestion.store import APPLIED, OddsStore
from . import Authority, Channel, Worker
from .tests import BACK, BOOK, MAC, Harness, fixture
from .worker import Producer


class Loopback(Harness):
    def endpoint(self, book, store, source, refresh=None):
        key = secrets.token_hex(24)
        srv = wire.serve(store, port=0, token=key, refresh=refresh)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        client = Producer(book, srv.server_port, source, key)
        self.addCleanup(client.close)
        return client


class Supervisor(Loopback):
    def test_opt_in_mac_exports_only_authorized_local_wire(self):
        from . import __main__ as supervisor
        from .protocol import local_permit
        token = secrets.token_hex(24)
        key = secrets.token_bytes(32)
        data = {"schema": "surebet-bookmakers-config/1",
                "bookmakers": {BOOK: {"enabled": True, "desired_max_rps": 5}}}
        paths = {}
        for field, raw in (("approval_file", b""), ("bookmakers_file", json.dumps(data).encode()),
                           ("sites_file", b'{"version":1,"sites":{}}'), ("denials_file", b"{}"),
                           ("key_file", key), ("wire_key_file", token.encode())):
            path = self.root / field
            path.write_bytes(raw)
            path.chmod(0o600)
            paths[field] = str(path)
        store = OddsStore()
        upstream = wire.serve(store, port=0, token=token)
        self.addCleanup(upstream.server_close)
        self.addCleanup(upstream.shutdown)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        cfg = dict(paths, enabled=True, node=MAC, state=str(self.root), export_port=port,
                   local="10.0.0.1", peer="10.0.0.2", port=port, interface="utun0",
                   sources={BOOK: dict(port=upstream.server_port, stream="prematch-cdp",
                                       stop_file=str(self.root / "stop"))})
        stop, leased, pulled = threading.Event(), threading.Event(), threading.Event()
        errors = []
        offset = 22.
        clock = lambda: time.time() - offset
        auth = Authority(self.root, self.cap.get, clock=clock, monotonic=clock)
        offset = 0.
        receiver = Channel(key)

        def client(local, peer, port, channel, **kwargs):
            previous = None

            def rpc(op, body):
                nonlocal previous
                raw = channel.request(op, body)
                reply = channel.reply(raw, receiver.receive(raw, auth))
                if op == "lease":
                    if previous and reply["fence"] == previous:
                        leased.set()  # worker has already installed the previous reply
                    previous = reply["fence"]
                if op == "pull" and body["after"]:
                    pulled.set()
                return reply
            return rpc

        def run():
            try:
                with ExitStack() as stack:
                    supervisor._serve(cfg, stack, stop)
            except Exception as exc:
                errors.append(type(exc).__name__)
                leased.set()

        with patch.object(supervisor, "client", client):
            job = threading.Thread(target=run)
            job.start()
            try:
                self.assertTrue(leased.wait(3))
                self.assertFalse(errors, errors)
                self.assertTrue(local_permit(str(self.root / "permit.sock"), BOOK))
                now = time.time()
                fx = replace(fixture(now), start=now + 7200)
                store.apply(Batch("TipsportSK", "prematch-cdp", "initial", 1, "snapshot", now,
                                  Health(True, "connected"), fixtures=(fx,)))
                self.assertTrue(pulled.wait(3))
                reader = Producer(BOOK, port, "prematch", token)
                self.addCleanup(reader.close)
                self.assertEqual(reader.changes().fixtures[0].id, "1")
                with reader.http.get(reader.url + wire.PREFIX + "sources", timeout=1) as response:
                    self.assertEqual(response.status_code, 403)
            finally:
                stop.set()
                job.join(5)
        self.assertFalse(job.is_alive())
        self.assertFalse(errors, errors)
        self.assertFalse((self.root / "permit.sock").exists())


class Pair(Loopback):
    """Only the currently admitted producer can see an event or answer an exact request."""
    def setUp(self):
        super().setUp()
        self.clock = lambda: self.t
        key = secrets.token_bytes(32)
        sender, receiver = Channel(key, self.clock), Channel(key, self.clock)
        self.online = True
        self.receipt_error = None

        def link(op, body):
            if not self.online:
                raise ConnectionError
            raw = sender.request(op, body)
            reply = receiver.receive(raw, self.auth)
            for frame in (raw, reply):
                self.assertNotIn(b"local-only", frame)
                self.assertNotIn(b"private-setting", frame)
            return sender.reply(raw, reply)

        self.link = link
        self.sources, self.workers, self.seq, self.starts = {}, {}, {}, []
        for node in (MAC, BACK):
            self.sources[node] = store = OddsStore(clock=self.clock)
            self.seq[node] = 0
            self.publish(node, ())

            def revalidate(req, node=node):
                self.assertEqual(req.market_ids, ("2",))
                self.assertEqual(req.selection_ids, ("12",))
                self.assertIsNone(req.candidate_id)
                self.assertTrue(req.force_fresh)
                self.assertTrue(self.start(node))
                self.t += .01
                self.publish(node, (req.fixture_id,), price=2.3 if node == BACK else 2.4)
                markets, _, _ = extract_market_confirmations(
                    self.sources[node].find_fixture(req.bookmaker, req.fixture_id),
                    market_ids=req.market_ids, selection_ids=req.selection_ids)
                if self.receipt_error:
                    markets["2"].update(self.receipt_error)
                return RefreshResult(req.request_id, None, req.bookmaker, req.fixture_id, STATUS_REFRESHED,
                                     markets=markets,
                                     matched_requested_markets=True, matched_requested_selections=True)

            client = self.endpoint(BOOK, store, "prematch-cdp", revalidate)
            call = link if node == MAC else lambda op, body: self.auth.call(BACK, op, body)
            self.workers[node] = Worker(BOOK, self.cap.get, call, client, clock=self.clock,
                                        authority=self.auth if node == BACK else None)

    def publish(self, node, ids, *, price=2.1, at=None):
        previous = self.seq[node]
        self.seq[node] += 1
        fx = fixture(self.t if at is None else at)
        m, = fx.markets
        m = replace(m, semantics=replace(m.semantics, scope="na"),
                    selections=tuple(replace(s, price=price) for s in m.selections))
        events = tuple(replace(fx, id=fid, sport="tennis", home="North", away="South", markets=(m,),
                               extra={"private-setting": node}) for fid in ids)
        batch = Batch("TipsportSK", "prematch-cdp", node, previous + 1, "delta" if previous else "snapshot",
                      self.t, Health(True, "connected"), after=previous or None, fixtures=events)
        self.assertEqual(self.sources[node].apply(batch).status, APPLIED)

    def start(self, node):
        if not self.workers[node].permit():
            return False
        if self.starts:
            self.assertGreaterEqual(self.t - self.starts[-1][0], .099)
        self.starts.append((self.t, node))
        return True

    def step(self, ids, *, backup_ids=None, silent=None):
        self.t += .25
        for worker in self.workers.values():
            worker.heartbeat()
        owners = [node for node, worker in self.workers.items() if worker.lease.get("fence")]
        self.assertLessEqual(len(owners), 1)
        owner = owners[0] if owners else None
        if owner and owner != silent and self.start(owner):
            self.publish(owner, backup_ids if owner == BACK and backup_ids is not None else ids)
        for worker in self.workers.values():
            worker.pump()
        if hasattr(self, "mirror"):
            self.mirror.sync(BOOK)
        return owner

    def classified(self, store, fid):
        return bridge.one(store, "TipsportSK", fid, False, self.t) is not None

    def test_new_fixture_during_mac_lease_gets_fresh_exclusive_discovery(self):
        for fid, ids in (("1", ("1",)), ("2", ("1", "2"))):
            started = self.t
            self.assertEqual(self.step(ids), MAC)
            self.assertFalse(self.classified(self.auth.store, fid))
            for _ in range(80):
                # The first backup batch need not contain the new fixture.
                prior = sum(t > started and n == BACK for t, n in self.starts)
                self.step(ids, backup_ids=ids[:-1] if prior < 14 else ids)
                if self.classified(self.auth.store, fid):
                    break
            self.assertTrue(self.classified(self.auth.store, fid), f"unresolved fixture {fid}")
            self.assertEqual(self.starts[-1][1], BACK)
            for _ in range(80):
                if self.step(ids) == MAC and self.classified(self.auth.store, fid):
                    break
            self.assertEqual(self.starts[-1][1], MAC)
            self.assertTrue(self.classified(self.auth.store, fid))

    def mirror_on_mac(self):
        from .authority import Mirror
        self.mirror = Mirror(self.cap.get, self.link, clock=self.clock)
        self.workers[MAC].authority = self.mirror
        self.readers = {node: self.endpoint(BOOK, view.store, "prematch", view.refresh)
                        for node, view in ((MAC, self.mirror), (BACK, self.auth))}
        self.scanners = {node: OddsStore(clock=self.clock) for node in self.readers}
        for reader in self.readers.values():
            reader.adapter._clock = self.clock  # both sides of wire use the virtual clock

    def scan(self, node, fid):
        scanner = self.scanners[node]
        for batch in self.readers[node].adapter.collect():
            self.assertEqual(scanner.apply(batch).status, APPLIED)
        return self.classified(scanner, fid)

    def verify(self, node, fid, owner):
        self.t += .25
        req = RefreshRequest("TipsportSK", fid, market_ids=("2",), selection_ids=("12",),
                             candidate_id="private-setting", force_fresh=True, deadline_ms=1500)
        done = []
        job = threading.Thread(target=lambda: done.append(self.readers[node].adapter.refresh_request(req)))
        job.start()
        self.addCleanup(job.join, 3)
        self.assertTrue(self.auth.pending.wait(1))
        worker = self.workers[owner]
        worker.heartbeat()
        self.assertEqual(worker.pump(), 1)
        self.mirror.sync(BOOK)
        job.join(2)
        self.assertEqual(len(done), 1)
        self.assertTrue(done[0].ok)
        self.assertEqual(done[0].markets["2"]["selection_confirmed_at"], {"12": self.t})
        self.assertEqual(self.starts[-1][1], owner)
        for local in self.readers:
            self.assertTrue(self.scan(local, fid))
            fx = self.scanners[local].find_fixture("TipsportSK", fid)
            self.assertEqual(fx.extra["private-setting"], local)
            self.assertEqual(fx.markets[0].confirmed_at, self.t)
            self.assertEqual(fx.markets[0].selections[1].price, 2.3 if owner == BACK else 2.4)

    def test_two_scanners_cold_then_new_event_both_directions(self):
        self.mirror_on_mac()
        for fid, ids in (("1", ("1",)), ("2", ("1", "2"))):
            self.assertEqual(self.step(ids), MAC)
            started = self.t
            self.assertTrue(self.scan(MAC, fid))
            self.assertFalse(self.scan(BACK, fid))
            for _ in range(80):
                if self.step(ids) == BACK and self.classified(self.auth.store, fid):
                    break
            self.assertTrue(self.classified(self.auth.store, fid))
            self.assertTrue(self.classified(self.mirror.store, fid))
            self.assertLessEqual(self.t - started, 3.25)
            self.verify(MAC, fid, BACK)
            for _ in range(80):
                if self.step(ids) == MAC and self.classified(self.auth.store, fid):
                    break
            self.assertLessEqual(self.t - started, 6.5)
            self.verify(BACK, fid, MAC)
        self.assertLessEqual(max(sum(t <= x < t + 1 for x, _ in self.starts) for t, _ in self.starts), 10)

    def test_recorded_tipsport_detail_cold_classification_requires_each_paid_turn(self):
        from ..bookmakers.tipsport.tests_cdp_source import CaptureSource, EID, WIN_EVENT, WIN_OPPS, _detail
        self.mirror_on_mac()
        for node in (MAC, BACK):
            for _ in range(16):
                if self.step((), silent=MAC) == node:
                    break
            if node == MAC:
                self.assertTrue(self.start(node))
            else:
                self.assertEqual(self.starts[-1], (self.t, node))
            started = self.t
            self.t += .01
            src = CaptureSource(clock=self.clock)
            self.assertIsNone(src.accept(_detail(self.t, started=started, start=2000.)))
            batch, = src.collect()
            self.seq[node] += 1
            self.assertEqual(self.sources[node].apply(replace(batch, epoch=node, seq=self.seq[node])).status,
                             APPLIED)
            self.assertGreater(self.workers[node].pump(), 0)
            self.mirror.sync(BOOK)
            self.assertTrue(self.scan(MAC, EID))
            self.assertEqual(self.scan(BACK, EID), node == BACK)
        for scanner in self.scanners.values():
            fx = scanner.find_fixture("TipsportSK", EID)
            market = next(m for m in fx.markets if m.id == str(WIN_EVENT))
            self.assertEqual({s.id for s in market.selections}, set(map(str, WIN_OPPS.values())))
            self.assertEqual(market.confirmed_at, started)

    def test_paid_bulk_update_cannot_mask_an_inconsistent_exact_receipt(self):
        self.mirror_on_mac()
        self.step(("1",))
        for error in ({"selection_confirmed_at": {}}, {"prices": {"12": 2.9}},
                      {"selection_roles": {"12": "home"}}, {"confirmation_trusted": False}):
            with self.subTest(field=next(iter(error))):
                self.receipt_error = error
                self.t += .25
                req = RefreshRequest("TipsportSK", "1", market_ids=("2",), selection_ids=("12",),
                                     force_fresh=True, deadline_ms=350)
                done = []
                job = threading.Thread(target=lambda: done.append(self.mirror.refresh(req)))
                job.start()
                self.addCleanup(job.join, 1)
                self.assertTrue(self.auth.pending.wait(.25))
                mac = self.workers[MAC]
                mac.heartbeat()
                mac.pump()
                self.mirror.sync(BOOK)
                job.join(1)
                self.assertEqual(len(done), 1)
                self.assertFalse(done[0].ok)
                self.t += .4
                mac.heartbeat()

    def test_sport_conflict_never_inherits_a_local_template(self):
        self.mirror_on_mac()
        back = self.workers[BACK]
        back.heartbeat()
        self.assertTrue(self.start(BACK))
        self.publish(BACK, ("7",))
        fx = self.sources[BACK].find_fixture("TipsportSK", "7")
        self.mirror.catalogue(BOOK, replace(fx, sport="volleyball"))
        self.assertEqual(back.pump(), 1)
        self.mirror.sync(BOOK)
        self.assertIsNone(self.mirror.store.find_fixture("TipsportSK", "7"))

    def test_journal_gap_drops_old_prices_and_rejects_replayed_changes(self):
        self.mirror_on_mac()
        self.step(("1",))
        self.assertTrue(self.scan(MAC, "1"))
        raw = self.link("pull", {"book": BOOK, "fence": None, "after": 0})
        for seq in range(2, 132):
            self.assertTrue(self.link("withdraw", {"book": BOOK, "fence": raw["fence"], "seq": seq,
                                                   "fixtures": ["f"*32]})["ok"])
        self.mirror.sync(BOOK)
        self.assertFalse(self.scan(MAC, "1"))
        self.assertEqual(self.step(("1",)), MAC)
        self.assertTrue(self.scan(MAC, "1"))
        # A stale application reply fails closed even when the channel is replaced in-process.
        with patch.object(self.mirror, "call", return_value=raw), self.assertRaises(ValueError):
            self.mirror.sync(BOOK)
        self.assertFalse(self.scan(MAC, "1"))

    def test_no_fresh_enough_without_template_or_connection(self):
        self.mirror_on_mac()
        self.step(("1",))
        req = RefreshRequest("TipsportSK", "1", market_ids=("2",), selection_ids=("12",))
        self.assertTrue(self.mirror.refresh(req).ok)
        self.assertFalse(self.auth.refresh(req).ok)
        self.online = False
        self.assertFalse(self.mirror.refresh(req).ok)
        self.assertFalse(self.auth.pending.is_set())

    def test_delayed_pull_consumes_exact_request_deadline(self):
        self.mirror_on_mac()
        self.step(("1",))
        req = RefreshRequest("TipsportSK", "1", market_ids=("2",), selection_ids=("12",), deadline_ms=150)

        def delayed(op, body):
            reply = self.link(op, body)
            self.t += .25
            return reply

        with patch.object(self.mirror, "call", delayed):
            self.assertFalse(self.mirror.refresh(req).ok)
        self.assertFalse(self.auth.pending.is_set())

    def test_reverse_contract_rejects_extra_fields_and_wrong_cursor(self):
        self.mirror_on_mac()
        self.step(("1",))
        pull = dict(book=BOOK, fence=None, after=0)
        page = self.link("pull", pull)
        row = page["changes"][0]["rows"][0]
        ticket = dict(id="f"*32, fixture=row["fixture"], market=row["market"],
                      selections=[row["cells"][0]["id"]], deadline=self.t + 1)
        for op, body in (("pull", dict(pull, after=True)), ("pull", dict(pull, after=-1)),
                         ("pull", dict(pull, after=page["seq"]+1, fence=page["fence"])),
                         ("verify", dict(book=BOOK, fence=page["fence"], ticket=dict(ticket, reason="x")))):
            with self.assertRaises(ValueError):
                self.link(op, body)
        row["debug"] = "private-setting"
        with patch.object(self.auth, "call", return_value=page), self.assertRaises(ValueError):
            self.link("pull", pull)

    def test_backup_only_event_waits_for_mac_template_and_lagging_backup_yields(self):
        self.mirror_on_mac()
        back = self.workers[BACK]
        back.heartbeat()
        self.assertTrue(self.start(BACK))
        self.publish(BACK, ("7",))
        self.assertEqual(back.pump(), 1)
        self.mirror.sync(BOOK)
        self.assertTrue(self.classified(self.auth.store, "7"))
        self.assertFalse(self.classified(self.mirror.store, "7"))
        for _ in range(16):
            if self.step(("7",), silent=BACK) == MAC and self.classified(self.mirror.store, "7"):
                break
        self.assertTrue(self.classified(self.mirror.store, "7"))
        self.assertTrue(self.classified(self.auth.store, "7"))
        self.assertEqual(self.starts[-1][1], MAC)
        self.online = False
        with self.assertRaises(ConnectionError):
            self.mirror.sync(BOOK)
        self.assertFalse(self.classified(self.mirror.store, "7"))
        self.t += 4
        self.assertFalse(self.workers[MAC].permit())

    def test_ordered_reverse_removal_no_replay_or_renewal_on_heartbeat(self):
        self.mirror_on_mac()
        self.step(("1", "2"))
        for _ in range(24):
            if self.step(("1", "2")) == BACK:
                break
        self.assertTrue(self.classified(self.mirror.store, "1"))
        self.assertTrue(self.classified(self.mirror.store, "2"))
        self.t += 1
        back = self.workers[BACK]
        back.heartbeat()
        self.seq[BACK] += 1
        self.sources[BACK].apply(Batch("TipsportSK", "prematch-cdp", BACK, self.seq[BACK], "delta", self.t,
                                      Health(True, "connected"), after=self.seq[BACK]-1, removed=("1",)))
        back.pump()
        self.mirror.sync(BOOK)
        self.assertFalse(self.classified(self.mirror.store, "1"))
        self.assertTrue(self.classified(self.mirror.store, "2"))
        self.t += 2.1
        back.heartbeat()
        self.mirror.sync(BOOK)
        self.assertFalse(self.classified(self.mirror.store, "2"))

    def test_peer_denial_invalidates_both_consumers_and_survives_restart(self):
        self.mirror_on_mac()
        for _ in range(24):
            if self.step(("1",)) == BACK:
                break
        self.assertTrue(self.classified(self.mirror.store, "1"))
        self.assertTrue(self.classified(self.auth.store, "1"))
        self.seq[MAC] += 1
        self.sources[MAC].apply(Batch("TipsportSK", "prematch-cdp", MAC, self.seq[MAC], "snapshot",
                                     self.t, Health(False, "denied_403")))
        self.workers[MAC].pump()  # A non-owner can still signal a veto.
        self.mirror.sync(BOOK)
        self.assertFalse(self.classified(self.mirror.store, "1"))
        self.assertFalse(self.classified(self.auth.store, "1"))
        self.auth = self.reset()
        self.t += 22
        for worker in self.workers.values():
            worker.heartbeat()
            self.assertFalse(worker.permit())

    def test_no_late_cdp_or_legacy_confirmation_after_reacquiring(self):
        from ..bookmakers.tipsport.tests_cdp_source import CaptureSource, _detail
        mac = self.workers[MAC]
        mac.heartbeat()
        self.assertTrue(self.start(MAC))
        old = self.t
        self.t += 3.25
        self.workers[BACK].heartbeat()
        self.assertTrue(self.start(BACK))
        self.t += 3.25
        mac.heartbeat()
        self.assertTrue(self.start(MAC))
        for started in (old, None, self.t):
            src = CaptureSource(clock=self.clock)
            self.t += .01
            self.assertIsNone(src.accept(_detail(self.t, started=started, start=2000.)))
            batch, = src.collect()
            self.seq[MAC] += 1
            self.assertEqual(self.sources[MAC].apply(replace(batch, epoch=MAC, seq=self.seq[MAC],
                                                             health=Health(True, "connected"))).status, APPLIED)
            if started in (old, None):
                self.assertEqual(mac.pump(), 0)
            else:
                self.assertGreater(mac.pump(), 0)

    def test_late_http_cannot_survive_handoff_or_authority_restart(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from ..ingestion.transport.http import PoliteHTTP
        from .protocol import server
        from .worker import admit
        mac = self.workers[MAC]
        mac.heartbeat()
        path = str(self.root / "p")
        sock = server(path, lambda conn: admit(conn, {BOOK: mac}))
        starts = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(handler):
                starts.append(handler.path)
                if handler.path == "/handoff":
                    self.t += 3.2
                    self.workers[BACK].heartbeat()
                    self.assertTrue(self.start(BACK))
                elif handler.path == "/crash":
                    self.auth = self.reset()
                handler.send_response(200)
                handler.end_headers()
                handler.wfile.write(b"{}")

            def log_message(self, *args):
                pass

        http = HTTPServer(("127.0.0.1", 0), Handler)
        for srv in (sock, http):
            self.addCleanup(srv.server_close)
            job = threading.Thread(target=srv.serve_forever)
            job.start()
            self.addCleanup(job.join)
            self.addCleanup(srv.shutdown)
        with patch.dict(os.environ, {"SUREBET_COOP_SOCKET": path,
                                    "SUREBET_NATIVE_STOP_FILE": str(self.root / "stop")}, clear=True):
            client = PoliteHTTP(f"http://127.0.0.1:{http.server_port}", {}, name=BOOK,
                                clock=self.clock, rate_wait=lambda *a: None, timeout=1)
            self.assertTrue(client.get("/ok").ok)
            self.t += .25
            self.assertFalse(client.get("/handoff").ok)
            self.assertFalse(client.get("/old").ok)
            self.t += 4
            mac.heartbeat()
            self.assertFalse(client.get("/crash").ok)
            self.assertFalse(client.get("/restarted").ok)
            self.assertEqual(starts, ["/ok", "/handoff", "/crash"])


class HealthBoundary(Loopback):
    def test_numeric_age_and_diagnostic_words_are_not_denial_codes(self):
        from .health import public_state
        self.assertEqual(public_state(Health(False, "stale", ("posledný úplný prechod pred 403 s",))), "stale")
        self.assertEqual(public_state(Health(False, "syncing", ("waiting for challenge status",))), "syncing")
        for reason in ("ACCESS-STOP", "403", "rate_limited: retry later", "HTTP 401", "prístup odmietnutý: x"):
            self.assertEqual(public_state(Health(False, "stale", (reason,))), "stopped")

    def test_tipos_first_pass_stale_recovery_and_access_stop_through_wire(self):
        from ..bookmakers.tipos.tests import adapter_for, CAPTURE_AT, Clock, FakeClient
        clock = Clock(CAPTURE_AT + 60)
        adapter = adapter_for(FakeClient(("31",), clock), clock, live_sec=0)
        self.addCleanup(adapter.stop)
        store = OddsStore(clock=clock)
        producer = self.endpoint("tipos", store, "prematch")
        cap = {"tipos": 1.}.get
        auth = Authority(self.root, cap, clock=clock, monotonic=clock)
        worker = Worker("tipos", cap, lambda op, body: auth.call(BACK, op, body), producer,
                        authority=auth, clock=clock)
        marker = self.root / "tipos.stop"

        def pump(state):
            batch = next(b for b in adapter.collect() if b.source == "prematch")
            self.assertEqual(batch.health.state, state)
            self.assertEqual(store.apply(batch).status, APPLIED)
            worker.heartbeat()
            return worker.pump()

        self.assertEqual(pump("syncing"), 0)
        self.assertFalse(marker.exists())
        self.assertFalse(worker.permit())
        clock.t += 22
        worker.heartbeat()
        self.assertTrue(worker.permit())
        adapter.cycle()
        pump("ok")
        clock.t += adapter.prematch_max_age + 1
        self.assertEqual(pump("stale"), 0)
        self.assertFalse(marker.exists())
        clock.t += 16
        worker.heartbeat()
        self.assertTrue(worker.permit())
        adapter.cycle()
        pump("ok")
        self.assertFalse(marker.exists())
        adapter._blocked = "denied"
        self.assertEqual(pump("blocked"), 0)
        self.assertTrue(marker.exists())
        auth = Authority(self.root, cap, clock=clock, monotonic=clock)
        clock.t += 22
        for node in (MAC, BACK):
            restarted = Worker("tipos", cap, lambda op, body: auth.call(node, op, body), producer, clock=clock)
            restarted.heartbeat()
            self.assertFalse(restarted.permit())

    def test_structured_veto_wins_over_usable_and_transient_state(self):
        for i, health in enumerate((Health(True, "denied"), Health(True, "ok", ("access_stop",)),
                       Health(False, "stale", ("challenge: rejected",)),
                       Health(False, "syncing", ("auth_required",)),
                       Health(True, "ok", ("HTTP 403",)), Health(True, "unknown"),
                       Health(False, "unknown", ("syncing",)), Health(False, "unusable", ("silent",)))):
            with self.subTest(state=health.state, usable=health.usable):
                root = self.root / str(i)
                root.mkdir()
                auth = Authority(root, self.cap.get, clock=lambda: self.t, monotonic=lambda: self.t)
                self.t += 22

                class Source:
                    def changes(source):
                        return Batch("TipsportSK", "prematch-cdp", "initial", 1, "snapshot", self.t, health)

                worker = Worker(BOOK, self.cap.get, lambda op, body: auth.call(MAC, op, body),
                                Source(), clock=lambda: self.t)
                worker.heartbeat()
                self.assertEqual(worker.pump(), 0)
                self.assertFalse(worker.permit())
                self.assertTrue((root / (BOOK + ".stop")).exists())

    def test_unknown_health_cannot_hide_behind_wire_unusable(self):
        store = OddsStore(clock=lambda: self.t)
        producer = self.endpoint(BOOK, store, "prematch-cdp")
        store.apply(Batch("TipsportSK", "prematch-cdp", "e", 1, "snapshot", self.t,
                          Health(False, "stopped", ("syncing",))))
        self.assertEqual(store.changes("TipsportSK", "prematch-cdp").health.state, "unusable")
        self.assertEqual(producer.changes().health.state, "stopped")

    def test_wire_health_opt_in_orthogonal_to_market_deltas_and_expiry(self):
        store = OddsStore(clock=lambda: self.t)
        name, stream = "TipsportSK", "prematch-cdp"
        health = Health(True, "connected", ("local-only",), 2.)
        store.apply(Batch(name, stream, "e", 1, "snapshot", self.t, health, fixtures=(fixture(self.t),)))
        first = store.changes(name, stream)
        self.t += .5
        store.apply(Batch(name, stream, "e", 2, "delta", self.t, health, after=1,
                          market_confirmed=(("1", "2", self.t),)))
        for elapsed in (0., 2.5):
            self.t += elapsed
            for mc in (False, True):
                baseline = store.changes(name, stream, first.epoch, first.seq, market_level=mc)
                self.assertEqual(bool(baseline.market_confirmed), mc)
                for coop in (False, True):
                    query = dict(bookmaker=name, source=stream, epoch=first.epoch, after=str(first.seq),
                                 mc=str(int(mc)), coop_health=str(int(coop)))
                    _, result = wire._response(store, wire.PREFIX + "changes", query)
                    if not coop:
                        self.assertEqual(result, baseline)
                    else:
                        self.assertEqual(result.health, Health(not elapsed, "silent" if elapsed else "connected",
                                                               (), baseline.health.ttl))
                        self.assertEqual(replace(result, health=baseline.health), baseline)

    def test_legacy_unusable_does_not_authorize_automatic_recovery(self):
        inner = OddsStore(clock=lambda: self.t)
        inner.apply(Batch("TipsportSK", "prematch", "e", 1, "snapshot", self.t,
                          Health(False, "stopped", ("syncing",))))

        class OldExport:
            def changes(self, *args):
                return inner.changes(*args)

        producer = self.endpoint(BOOK, OldExport(), "prematch")
        worker = Worker(BOOK, self.cap.get, lambda op, body: self.auth.call(MAC, op, body), producer,
                        clock=lambda: self.t)
        worker.heartbeat()
        self.assertEqual(worker.pump(), 0)
        self.assertFalse(worker.permit())
        self.assertTrue((self.root / (BOOK + ".stop")).exists())
