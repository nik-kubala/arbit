"""Two independent PREMATCH producers and consumers; all HTTP stays on loopback."""
import json
import os
import secrets
import socket
import threading
import time
from contextlib import ExitStack
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from ..ingestion import bridge, wire
from ..ingestion.contract import Batch, Health
from ..ingestion.refresh import NativeReceipt, RefreshRequest, RefreshResult, STATUS_REFRESHED, extract_market_confirmations
from ..ingestion.registry import infos
from ..ingestion.store import APPLIED, OddsStore
from ..ingestion.transport.http import PaidResponse, PoliteHTTP, Result
from . import Authority, Channel, Worker
from .tests import BACK, BOOK, MAC, Harness, fixture
from .markets import Catalogue, project
from .worker import Producer


class NativeEvidence(Harness):
    """Only the fixed producer HTTP boundary is synthetic; both stores are independent."""
    def setUp(self):
        super().setUp()
        self.fx = fixture(self.t)
        self.source = OddsStore(lambda: self.t)
        self.catalogue = Catalogue()
        self.catalogue.add(self.fx)
        row = project(self.fx, self.fx.markets[0])
        self.ticket = dict(id="c"*32, fixture=row["fixture"], market=row["market"],
                           selections=[row["cells"][0]["id"]], deadline=self.t+2)
        p = self.producer = Producer.__new__(Producer)
        p.info, p.source, p.cursor = infos()["tipos"], "prematch", {}
        p.url, p.http, p.headers = "offline", None, {}
        p._native = OddsStore(lambda: self.t)
        p.adapter = SimpleNamespace(refresh_request=self.respond)
        self.apply(self.fx)
        read = patch.object(wire, "read_changes", side_effect=lambda http, url, params, *args: (
            self.source.changes(**params), 0))
        read.start()
        self.addCleanup(read.stop)
        p.changes()
        self.fault = ""

    def apply(self, fx):
        cursor = self.source.cursor("Tipos", "prematch")
        prev = cursor[1] if cursor else None
        batch = Batch("Tipos", "prematch", "test", (prev or 0)+1, "delta" if prev else "snapshot",
                      self.t, Health(True, "ok"), after=prev, fixtures=(fx,))
        self.assertEqual(self.source.apply(batch).status, APPLIED)

    def respond(self, req, *, ticket=None):
        self.assertEqual(ticket, self.ticket["id"])
        self.t += .25
        fx = fixture(self.t)
        self.original = proof = NativeReceipt.capture(req, fx, self.t, full_detail=self.fault != "partial")
        self.apply(fx)
        if self.fault == "missing":
            proof = None
        elif self.fault == "other":
            proof = NativeReceipt.capture(replace(req, selection_ids=("12",)), fx, self.t)
        elif self.fault == "scope":
            proof = replace(proof, scope=None)
        elif self.fault == "retained":
            proof = NativeReceipt.capture(req, fx, self.t, retained={"2"})
        elif self.fault == "preapplied":
            self.producer.changes()
        elif self.fault == "newer":
            self.t += .25
            self.apply(fixture(self.t))
        self.claims, _, _ = extract_market_confirmations(fx, market_ids=("2",), selection_ids=("11",))
        return RefreshResult(req.request_id, "wrong" if self.fault == "correlation" else None,
                             "Tipos", "1", STATUS_REFRESHED, markets=self.claims,
                             fixture_confirmed_at=fx.confirmed_at, matched_requested_markets=True,
                             matched_requested_selections=True, receipt=proof)

    def attempt(self):
        attempt = self.producer.refresh(self.ticket, self.catalogue, 2.)
        self.assertTrue(hasattr(attempt, "response"), "Producer discarded original C4 response")
        return attempt

    def test_exact_preapplied_and_filtered_observations(self):
        for fault in ("preapplied", "partial"):
            with self.subTest(fault=fault):
                self.fault = fault
                attempt = self.attempt()
                self.claims["2"]["prices"]["11"] = 9.
                self.assertEqual(attempt.response.receipt.scope, self.original.scope)
                self.assertEqual(attempt.response.receipt.scope.complete, fault != "partial")
                with self.assertRaises(TypeError):
                    attempt.response.markets["2"]["prices"]["11"] = 8.
                batch, result = self.producer.read_native(attempt)
                self.assertTrue(result.ok, result.error)
                self.assertEqual(result.markets["2"]["prices"], {"11": 2.1})
                self.assertEqual(result.receipt.cells, self.original.cells)
                if fault == "preapplied":
                    self.assertFalse(batch.fixtures or batch.selection_confirmed)

    def test_same_price_or_different_observation_never_replaces_proof(self):
        for fault, reason in (("missing", "missing_native_receipt"), ("other", "native_receipt_mismatch"),
                              ("scope", "missing_native_scope"), ("retained", "native_receipt_not_applied"),
                              ("newer", "native_receipt_not_applied"), ("correlation", "response_mismatch")):
            with self.subTest(fault=fault):
                self.fault = fault
                attempt = self.attempt()
                _, result = self.producer.read_native(attempt)
                self.assertFalse(result.ok)
                self.assertEqual(result.error, reason)
                self.assertFalse(result.markets)

    def test_compact_selection_and_failed_read(self):
        attempt = self.attempt()
        p = self.producer
        after = p.cursor["after"]
        compact = Batch("Tipos", "prematch", p.cursor["epoch"], after+1, "delta", self.t, Health(True, "ok"),
                        after=after, confirmed=(("1", self.t),), market_confirmed=(("1", "2", self.t),),
                        selection_confirmed=(("1", "2", "11", 2.1, "home", self.t),))
        with patch.object(wire, "read_changes", return_value=(compact, 0)):
            batch, result = p.read_native(attempt)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(len(batch.fixtures), 1)
        self.assertLess(batch.fixtures[0].markets[0].selections[1].extra["confirmed_at"], self.t)
        attempt = self.attempt()
        with patch.object(wire, "read_changes", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                self.producer.read_native(attempt)
        self.assertFalse(self.producer.cursor)
        self.assertFalse(self.producer.read_native(attempt)[1].ok)

    def test_legacy_wire_does_not_send_a_bound_request(self):
        calls = []
        http = SimpleNamespace(post=lambda *a, **k: calls.append(True) or SimpleNamespace(status_code=404))
        self.producer.adapter = wire.RemoteAdapter(self.producer.info, "offline", http=http)
        attempt = self.attempt()
        self.assertFalse(attempt.response.ok)
        self.assertEqual(calls, [])


class NativeOwner(Harness):
    def owner(self, node):
        self.cap["tipos"] = 5.
        self.auth = self.reset()
        self.t += 22.
        lease = self.lease(node, "tipos")
        self.fence = lease["fence"]
        self.lane = self.auth._lanes["tipos"]
        self.assertTrue(self.permit(lease, node, "tipos"))
        self.t += .25
        fx = fixture(self.t)
        self.auth.catalogue("tipos", fx)
        row = project(fx, fx.markets[0])
        self.assertTrue(self.auth.call(node, "ingest", dict(book="tipos", fence=self.fence, seq=1,
                                                             ticket=None, rows=[row]))["ok"])
        self.ticket = dict(id="d"*32, fixture=row["fixture"], market=row["market"],
                           selections=[row["cells"][0]["id"]], deadline=self.t+2.)
        self.assertTrue(self.auth.call(MAC, "verify", dict(book="tipos", fence=self.fence,
                                                          ticket=self.ticket))["ok"])
        self.t += .25


class PaidAttribution(NativeOwner):
    def test_retired_start_does_not_close_ticket_or_allow_id_reuse(self):
        self.owner(BACK)
        grant = self.auth.begin(BACK, "tipos", self.lane.instance, self.fence, self.ticket["id"])
        self.assertTrue(self.auth.consume(grant))
        self.assertFalse(self.auth._tickets[self.ticket["id"]].closed)
        self.assertFalse(self.auth.complete(PaidResponse(grant, self.t, self.t)))
        self.t += .25
        with patch("surebet.coop.authority.secrets.token_hex", return_value=grant.id):
            self.assertIsNone(self.auth.begin(BACK, "tipos", self.lane.instance, self.fence))
        self.assertEqual(self.lane.paid, 2)

    def test_local_lease_does_not_expose_the_pending_targets_to_mutation(self):
        self.owner(BACK)
        lease = self.lease(BACK, "tipos")
        lease["verify"]["selections"].clear()
        self.assertEqual(self.lease(BACK, "tipos")["verify"], self.ticket)

    def test_only_the_registered_success_can_close_once(self):
        for node in (MAC, BACK):
            for first in (True, False):
                with self.subTest(node=node, first=first):
                    self.owner(node)
                    self.assertTrue(hasattr(self.auth, "complete"), "no binding to successful transport")
                    starts = {}
                    for verify in (first, not first):
                        starts[verify] = self.auth.begin(node, "tipos", self.lane.instance, self.fence,
                                                         self.ticket["id"] if verify else None)
                        self.t += .25
                    detail, bulk = starts[True], starts[False]
                    success = PaidResponse(detail, detail.at, self.t)
                    other = PaidResponse(bulk, bulk.at, self.t)
                    self.assertFalse(self.auth.consume_response(success, self.ticket))
                    self.assertFalse(self.auth.complete(replace(success, started_at=detail.at-.25)))
                    self.assertFalse(self.auth.complete(replace(success, finished_at=self.t+.25)))
                    self.assertTrue(self.auth.complete(success))
                    self.assertTrue(self.auth.complete(other))
                    self.assertFalse(self.auth.complete(success))
                    self.assertFalse(self.auth.consume_response(other, self.ticket))
                    self.assertFalse(self.auth.consume_response(success, dict(self.ticket, selections=[])))
                    self.assertFalse(self.auth.consume_response(replace(success), self.ticket))
                    self.assertFalse(self.auth.consume_response(replace(other, start=detail), self.ticket))
                    self.assertTrue(self.auth.consume_response(success, self.ticket))
                    self.assertFalse(self.auth.consume_response(success, self.ticket))
                    self.assertTrue(self.auth.consume_response(other, None))
                    self.assertEqual(self.lane.paid, 3)

    def test_expired_or_replaced_owner_cannot_close_a_success(self):
        for lose in (False, True):
            with self.subTest(lose=lose):
                self.owner(BACK)
                self.assertTrue(hasattr(self.auth, "complete"))
                start = self.auth.begin(BACK, "tipos", self.lane.instance, self.fence, self.ticket["id"])
                response = PaidResponse(start, self.t, self.t)
                self.assertTrue(self.auth.complete(response))
                self.t = self.ticket["deadline"]
                if lose:
                    self.t += 4
                    self.assertTrue(self.lease(MAC, "tipos")["fence"])
                self.assertFalse(self.auth.consume_response(response, self.ticket))
                self.assertEqual(self.lane.paid, 2)

    def test_counter_only_cannot_assign_a_bulk_send_to_native_ticket(self):
        for node in (MAC, BACK):
            with self.subTest(node=node):
                self.owner(node)
                self.assertTrue(self.permit({"fence": self.fence}, node, "tipos"))
                self.t += .1
                fx = fixture(self.t)
                body = dict(book="tipos", fence=self.fence, seq=2, ticket=self.ticket["id"],
                            rows=[project(fx, fx.markets[0])])
                self.assertFalse(self.auth.call(node, "ingest", body)["ok"], "bulk permit credited to verification")
                self.assertEqual(self.lane.seq, 1)

    def test_native_fresh_enough_requires_original_bulk_proof(self):
        self.owner(BACK)
        req = RefreshRequest("Tipos", "1", market_ids=("2",), selection_ids=("11",))
        paid = self.lane.paid
        out = self.auth.refresh(req)
        self.assertFalse(out.ok, "the public projection cannot issue a native refresh")
        self.assertEqual(out.error, "missing_native_receipt")
        self.assertFalse(out.markets)
        self.assertEqual(self.lane.paid, paid)

    def test_distinct_starts_survive_both_orders_without_refund(self):
        for node in (MAC, BACK):
            for first in (True, False):
                with self.subTest(node=node, first=first):
                    self.owner(node)
                    self.assertTrue(hasattr(self.auth, "begin"), "no per-start identity")
                    starts = {}
                    for verify in (first, not first):
                        starts[verify] = self.auth.begin(node, "tipos", self.lane.instance, self.fence,
                                                        self.ticket["id"] if verify else None)
                        self.t += .28125
                    detail, bulk = starts[True], starts[False]
                    self.assertNotEqual(detail.id, bulk.id)
                    self.assertEqual((detail.purpose, detail.ticket), ("verify", self.ticket["id"]))
                    self.assertEqual((bulk.purpose, bulk.ticket), ("collect", None))
                    self.assertEqual(self.lane.paid, 3)
                    self.assertFalse(self.auth.consume(replace(bulk, ticket=detail.ticket, purpose="verify")))
                    self.assertFalse(self.auth.consume(replace(detail, id=bulk.id)))
                    self.assertFalse(self.auth.consume(replace(detail, node=BACK if node == MAC else MAC)))
                    self.assertFalse(self.auth.consume(replace(detail, ticket="a"*32)))
                    self.assertTrue(self.auth.consume(detail))
                    self.assertFalse(self.auth.consume(detail))
                    self.assertTrue(self.auth.consume(bulk))
                    self.assertEqual(self.lane.paid, 3)

    def test_wrong_owner_refusal_deadline_and_lost_lease(self):
        self.owner(BACK)
        self.assertTrue(hasattr(self.auth, "begin"), "no exact admission for begin")
        def begin(node=BACK, ticket=self.ticket["id"]):
            return self.auth.begin(node, "tipos", self.lane.instance, self.fence, ticket)
        self.assertIsNone(begin(MAC))
        self.assertIsNone(begin(ticket="a"*32))
        self.assertIsNone(self.auth.begin(BACK, "tipos", "a"*32, self.fence, None))
        grant = begin()
        self.assertIsNotNone(grant)
        self.assertIsNone(begin())
        self.t = self.ticket["deadline"]
        self.assertIsNone(begin())
        self.assertFalse(self.auth.consume(grant))
        bulk = begin(ticket=None)
        self.assertIsNotNone(bulk)
        self.t += 4
        self.assertTrue(self.lease(MAC, "tipos")["fence"])
        self.assertFalse(self.auth.consume(bulk))
        self.assertEqual(self.lane.paid, 3)


class RetiredGrant(NativeOwner):
    def begin(self, ticket=None):
        return self.auth.begin(BACK, "tipos", self.lane.instance, self.fence, ticket)

    def test_pending_ticket_needs_a_new_start_and_never_the_retired_id(self):
        self.owner(BACK)
        old = self.begin(self.ticket["id"])
        self.assertTrue(self.auth.consume(old))
        self.t += .25
        for ticket in (None, self.ticket["id"]):
            with self.subTest(ticket=ticket), \
                    patch("surebet.coop.authority.secrets.token_hex", return_value=old.id):
                self.assertIsNone(self.begin(ticket))
        self.assertEqual(self.lane.paid, 2)
        new = self.begin(self.ticket["id"])
        self.assertNotEqual(new.id, old.id)
        self.assertFalse(self.auth.complete(PaidResponse(old, self.t, self.t)))
        response = PaidResponse(new, self.t, self.t)
        self.assertTrue(self.auth.complete(response))
        self.assertTrue(self.auth.consume_response(response, self.ticket))
        self.assertTrue(self.auth._tickets[self.ticket["id"]].closed)
        self.assertEqual(self.lane.paid, 3)

    def test_retired_ids_are_dropped_after_expiry(self):
        self.owner(BACK)
        old = self.begin()
        self.assertTrue(self.auth.consume(old))
        for _ in range(16):
            self.t += 2
            self.assertEqual(self.lease(BACK, "tipos")["fence"], self.fence)
        new = self.begin()
        self.assertEqual(list(self.lane.starts), [new.id])
        self.assertFalse(self.auth.consume(old))


class PaidTransport(NativeOwner):
    def setUp(self):
        super().setUp()
        self.owner(BACK)
        self.worker = Worker("tipos", self.cap.get, lambda op, body: self.auth.call(BACK, op, body),
                             SimpleNamespace(coop_info=lambda: (200, wire.coop_info("Tipos"))),
                             authority=self.auth, clock=lambda: self.t, monotonic=lambda: self.t)
        self.worker.instance = self.lane.instance
        self.worker.heartbeat()
        with patch.dict(os.environ, {"SUREBET_COOP_SOCKET": str(self.root / "offline"),
                                     "SUREBET_NATIVE_STOP_FILE": str(self.root / "stop")}, clear=True):
            self.http = PoliteHTTP("", {}, "tipos", clock=lambda: self.t, min_interval=.2,
                                   rate_wait=lambda *a: self.steps.append("wait"))
        self.addCleanup(self.http.session.close)
        self.steps = []
        self.ticket_id = self.ticket["id"]
        self.status = 200
        self.lose = False

    def send(self, send, endpoint, started, *args, **kwargs):
        self.steps.append("send")
        self.t += 4 if self.lose else .03125
        ok = self.status == 200
        return Result(ok, self.status, error=None if ok else "not_found", started_at=started, finished_at=self.t,
                      payload_hash="a"*64 if ok else None)

    def admit(self, path, book, *, op, fence=None, ticket=None, paid=None):
        self.steps.append(op)
        if op == "valid":
            return self.worker.valid(fence, **({"paid": paid} if paid else {}))
        self.assertEqual(op, "begin")
        return self.worker.begin(ticket)

    def request(self, ticket):
        self.assertTrue(hasattr(self.worker, "begin"), "no per-request local paid admission")
        with patch("surebet.coop.protocol.local_permit", side_effect=self.admit), \
                patch.object(self.http, "_send", side_effect=self.send):
            return self.http.post("", {}, "event", ticket=ticket)

    def test_only_success_closes_the_exact_start(self):
        result = self.request(self.ticket_id)
        self.assertEqual(self.steps, ["wait", "begin", "send", "valid"])
        self.assertTrue(result.ok)
        self.assertEqual(result.paid.start.ticket, self.ticket_id)
        self.assertEqual((result.paid.started_at, result.paid.finished_at), (result.started_at, result.finished_at))
        self.t += .25
        bulk = self.request(None)
        self.assertEqual(bulk.paid.start.purpose, "collect")
        self.assertNotEqual(bulk.paid.start.id, result.paid.start.id)
        self.assertEqual(self.lane.paid, 3)
        for paid in (result.paid, bulk.paid):
            entry = self.lane.starts[paid.start.id]
            self.assertEqual((entry.completion.started_at, entry.completion.finished_at, entry.completion.payload_hash),
                             (paid.started_at, paid.finished_at, paid.payload_hash))
            self.assertFalse(self.worker.valid(self.fence, paid=paid))
            # A completed transport is not proof of the applied receipt and cannot retire the ticket.
            self.assertIsNone(entry.binding)
        self.assertFalse(self.auth.consume_response(result.paid, self.ticket))
        self.assertFalse(self.auth._tickets[self.ticket_id].closed)

    def test_refused_or_foreign_ticket_never_sends(self):
        for ticket in ("e"*32, ""):
            with self.subTest(ticket=ticket):
                self.steps.clear()
                self.assertTrue(self.request(ticket).coop_refused)
                self.assertEqual(self.steps, ["wait", "begin"])
        self.assertEqual(self.lane.paid, 1)

    def test_delayed_or_malformed_admission_never_sends(self):
        grant = self.worker.begin(self.ticket_id)
        for bad in (replace(grant, at=self.t-.25), replace(grant, at=self.t+.25),
                    replace(grant, instance=""), replace(grant, node="unknown")):
            with self.subTest(), patch("surebet.coop.protocol.local_permit", return_value=bad), \
                    patch.object(self.http, "_send", side_effect=self.send):
                self.steps.clear()
                self.assertTrue(self.http.post("", {}, "event", ticket=self.ticket_id).coop_refused)
                self.assertEqual(self.steps, ["wait"])
        self.assertEqual(self.lane.paid, 2)

    def test_stalled_worker_withdraws_before_admission(self):
        self.t += 22.
        self.worker.heartbeat()
        self.assertIsNone(self.worker.lease["fence"])
        self.assertTrue(self.request(self.ticket_id).coop_refused)
        self.assertEqual(self.steps, ["wait", "begin"])
        self.assertEqual(self.lane.paid, 1)

    def failed_response(self, status, lose):
        self.status, self.lose = status, lose
        self.t = self.ticket["deadline"] - 1.5
        result = self.request(self.ticket_id)
        self.assertEqual(self.steps, ["wait", "begin", "send", "valid"])
        self.assertFalse(result.ok)
        self.assertEqual(result.coop_refused, self.lose)
        self.assertIsNone(result.paid)
        self.assertEqual(self.lane.paid, 2)

    def test_no_proof_for_404_or_lost_reply_and_no_refund(self):
        self.failed_response(404, False)

    def test_lease_lost_during_success(self):
        self.failed_response(200, True)

    def test_lease_lost_during_not_found(self):
        self.failed_response(404, True)

    def test_legacy_or_incomplete_admission_never_proves_a_ticket(self):
        with patch("surebet.coop.protocol.local_permit", return_value=self.fence), \
                patch.object(self.http, "_send", side_effect=self.send):
            self.assertTrue(hasattr(self.worker, "begin"), "fence alone is not a paid start")
            self.assertTrue(self.http.post("", {}, "event", ticket=self.ticket_id).coop_refused)
            self.assertNotIn("send", self.steps)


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
        producer.coop_info = lambda: (200, wire.coop_info("Tipos"))
        cap = {"tipos": 1.}.get
        auth = Authority(self.root, cap, clock=clock, monotonic=clock)
        worker = Worker("tipos", cap, lambda op, body: auth.call(BACK, op, body), producer,
                        authority=auth, clock=clock, monotonic=clock)
        marker = self.root / "tipos.stop"

        def pump(state):
            batch = next(b for b in adapter.collect() if b.source == "prematch")
            self.assertEqual(batch.health.state, state)
            self.assertEqual(store.apply(batch).status, APPLIED)
            worker.heartbeat()
            return worker.pump()

        self.assertEqual(pump("syncing"), 0)
        self.assertFalse(marker.exists())
        self.assertIsNone(worker.begin(None))
        clock.t += 22
        worker.heartbeat()
        self.assertIsNotNone(worker.begin(None))
        adapter.cycle()
        self.assertEqual(pump("ok"), 0)
        self.assertTrue(producer.cursor)
        self.assertFalse(auth.store.sources("Tipos", clock()))
        clock.t += adapter.prematch_max_age + 1
        self.assertEqual(pump("stale"), 0)
        self.assertFalse(marker.exists())
        clock.t += 16
        worker.heartbeat()
        self.assertIsNotNone(worker.begin(None))
        adapter.cycle()
        self.assertEqual(pump("ok"), 0)
        self.assertTrue(producer.cursor)
        self.assertFalse(auth.store.sources("Tipos", clock()))
        self.assertFalse(marker.exists())
        adapter._blocked = "denied"
        self.assertEqual(pump("blocked"), 0)
        self.assertTrue(marker.exists())
        auth = Authority(self.root, cap, clock=clock, monotonic=clock)
        clock.t += 22
        for node in (MAC, BACK):
            restarted = Worker("tipos", cap, lambda op, body: auth.call(node, op, body), producer, clock=clock,
                               monotonic=clock)
            restarted.heartbeat()
            self.assertIsNone(restarted.begin(None))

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


class Step3NegotiationAndGrantLifecycle(NativeOwner):
    """Step 3 RED slice + CDP/direct controls: pre-projection negotiation, grants, and bind."""

    class _FakeConn:
        def __init__(self, data=b""):
            self._buf = bytearray(data)
            self.sent = bytearray()

        def settimeout(self, timeout):
            pass

        def recv(self, n):
            chunk = bytes(self._buf[:n])
            del self._buf[:n]
            return chunk

        def sendall(self, data):
            self.sent.extend(data)

    @staticmethod
    def _fake_unix_socket_cls(worker_map):
        from .worker import admit

        class _FakeUnixSock:
            def __init__(self, *args, **kwargs):
                self._reply = bytearray()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def settimeout(self, timeout):
                pass

            def connect(self, path):
                pass

            def sendall(self, data):
                conn = Step3NegotiationAndGrantLifecycle._FakeConn(data)
                admit(conn, worker_map)
                self._reply = bytearray(conn.sent)

            def recv(self, n):
                chunk = bytes(self._reply[:n])
                del self._reply[:n]
                return chunk

        return _FakeUnixSock

    def _call_compat(self, node, op, body):
        return self.auth.call(node, op, body)

    def test_coop3_channel_rejects_coop2_before_any_paid_start(self):
        import hmac

        self.cap["tipos"] = 5.
        self.auth = self.reset()
        self.t += 22.
        key = secrets.token_bytes(32)
        channel = Channel(key, lambda: self.t)
        legacy_msg = {
            "op": "lease",
            "body": {
                "book": "tipos", "instance": "b" * 32, "status": "ready",
                "lag_ms": 0, "ceiling": 5.,
            },
            "at": self.t,
            "nonce": secrets.token_hex(16),
        }
        raw = json.dumps(legacy_msg, separators=(",", ":"), allow_nan=False).encode("utf-8")
        legacy_frame = hmac.digest(key, b"coop/2/request" + raw, "sha256") + raw
        with self.assertRaises(ValueError):
            channel.receive(legacy_frame, self.auth)
        lane = self.auth._lanes.get("tipos")
        self.assertEqual(lane.paid if lane else 0, 0)

        req = channel.request("lease", {
            "book": "tipos", "instance": "b" * 32, "status": "ready",
            "lag_ms": 0, "ceiling": 5., "handled": None,
        })
        self.assertEqual(req[:32], hmac.digest(key, b"coop/3/request" + req[32:], "sha256"))
        self.assertNotEqual(req[:32], hmac.digest(key, b"coop/2/request" + req[32:], "sha256"))

    def test_native_pre_dispatch_compat_and_v3_socket_block_mixed_versions_pre_spend(self):
        import re
        from .worker import admit

        store = OddsStore(clock=lambda: self.t)
        with self.subTest(check="coop_info_endpoint"):
            code, info = wire._response(store, wire.PREFIX + "coop/info", {"bookmaker": "Tipos"})
            self.assertEqual(code, 200)
            self.assertEqual(info, {
                "schema": "surebet-coop-local/3",
                "bookmaker": "Tipos",
                "source": "prematch",
                "collector_mode": "native",
                "endpoints": ["changes", "refresh"],
            })

        with self.subTest(check="incompatible_producer_holds_pre_spend"):
            self.cap["tipos"] = 5.
            self.auth = self.reset()
            self.t += 22.

            class IncompatibleProducer:
                info = infos()["tipos"]
                url = "offline"
                headers = {}

                def coop_info(self):
                    return 404, {"error": "not_found"}

            worker = Worker("tipos", self.cap.get, lambda op, body: self.auth.call(BACK, op, body),
                            IncompatibleProducer(), authority=self.auth, clock=lambda: self.t)
            worker.heartbeat()
            self.assertIsNone(worker.lease["fence"])
            lane = self.auth._lanes.get("tipos")
            self.assertEqual(lane.paid if lane else 0, 0)

        with self.subTest(check="v3_socket_rejects_legacy_and_allows_v3"):
            self.owner(BACK)
            worker = Worker("tipos", self.cap.get, lambda op, body: self.auth.call(BACK, op, body),
                            SimpleNamespace(info=infos()["tipos"], coop_info=lambda: wire._response(
                                store, wire.PREFIX + "coop/info", {"bookmaker": "Tipos"})),
                            authority=self.auth, clock=lambda: self.t)
            worker.instance = self.lane.instance
            worker.heartbeat()
            paid0 = self.lane.paid
            for legacy in (b"begin tipos\n", b"permit tipos\n"):
                conn = self._FakeConn(legacy)
                admit(conn, {"tipos": worker})
                self.assertEqual(conn.sent, b"")
                self.assertEqual(self.lane.paid, paid0)
            ready = self._FakeConn(b"v3 ready tipos\n")
            admit(ready, {"tipos": worker})
            self.assertEqual(ready.sent, b"v3 ok\n")
            self.assertEqual(self.lane.paid, paid0)
            began = self._FakeConn(b"v3 begin tipos -\n")
            admit(began, {"tipos": worker})
            self.assertRegex(
                bytes(began.sent),
                rb"^v3 ok [0-9a-f]{32} (mac-mini|proxmox2) [0-9a-f]{32} [0-9a-f]{32} \S+ \S+\n$",
            )
            self.assertEqual(self.lane.paid, paid0 + 1)

    def test_native_rpc_permit_valid_404_regrant_same_ticket_and_oneshot(self):
        for node in (MAC, BACK):
            with self.subTest(node=node):
                self.owner(node)
                inst = self.lane.instance
                paid0 = self.lane.paid
                p1 = self._call_compat(node, "permit", {
                    "book": "tipos", "instance": inst, "fence": self.fence,
                    "purpose": "verify", "ticket": self.ticket["id"],
                })
                self.assertIs(p1["ok"], True)
                g1 = p1["grant_id"]
                self.assertRegex(g1, r"^[0-9a-f]{32}$")
                self.assertEqual(self.lane.paid, paid0 + 1)

                admitted = self.t
                self.t += .02
                started = self.t
                self.t += .03
                finished = self.t
                nf = self._call_compat(node, "valid", {
                    "book": "tipos", "instance": inst, "fence": self.fence, "grant_id": g1,
                    "admitted_at": admitted, "started_at": started, "finished_at": finished,
                    "outcome": "not_found", "payload_hash": None,
                })
                self.assertEqual(nf, {"ok": True})
                self.assertEqual(self.lane.paid, paid0 + 1)
                self.assertFalse(self._call_compat(node, "valid", {
                    "book": "tipos", "instance": inst, "fence": self.fence, "grant_id": g1,
                    "admitted_at": admitted, "started_at": started, "finished_at": finished,
                    "outcome": "ok", "payload_hash": "a" * 64,
                })["ok"])

                self.t += .25
                p2 = self._call_compat(node, "permit", {
                    "book": "tipos", "instance": inst, "fence": self.fence,
                    "purpose": "verify", "ticket": self.ticket["id"],
                })
                self.assertIs(p2["ok"], True)
                g2 = p2["grant_id"]
                self.assertNotEqual(g2, g1)
                self.assertEqual(self.lane.paid, paid0 + 2)

                admitted2 = self.t
                self.t += .02
                started2 = self.t
                self.t += .03
                finished2 = self.t
                ok_v = {
                    "book": "tipos", "instance": inst, "fence": self.fence, "grant_id": g2,
                    "admitted_at": admitted2, "started_at": started2, "finished_at": finished2,
                    "outcome": "ok", "payload_hash": "a" * 64,
                }
                self.assertEqual(self._call_compat(node, "valid", ok_v), {"ok": True})
                self.assertFalse(self._call_compat(node, "valid", ok_v)["ok"])
                self.assertFalse(self._call_compat(node, "valid", dict(ok_v, payload_hash="c" * 64))["ok"])
                self.assertEqual(self._call_compat(node, "valid", {
                    "book": "tipos", "instance": inst, "fence": self.fence,
                    "grant_id": None, "outcome": None,
                }), {"ok": True})
                self.assertEqual(self.lane.paid, paid0 + 2)

    def test_semantic_authority_binding_rejects_swapped_identical_price_evidence(self):
        import hashlib

        self.owner(BACK)
        inst = self.lane.instance
        paid0 = self.lane.paid
        same_payload = "b" * 64
        read_epoch = hashlib.blake2s(b"epoch-1", digest_size=16).hexdigest()

        p_ver = self._call_compat(BACK, "permit", {
            "book": "tipos", "instance": inst, "fence": self.fence,
            "purpose": "verify", "ticket": self.ticket["id"],
        })
        self.t += .02
        adm_v = self.t
        self.t += .01
        st_v = self.t
        self.t += .02
        fin_v = self.t
        self.t += .25
        p_col = self._call_compat(BACK, "permit", {
            "book": "tipos", "instance": inst, "fence": self.fence,
            "purpose": "collect", "ticket": None,
        })
        self.t += .02
        adm_c = self.t
        self.t += .01
        st_c = self.t
        self.t += .02
        fin_c = self.t
        self.assertIs(p_ver["ok"], True)
        self.assertIs(p_col["ok"], True)
        g_ver, g_col = p_ver["grant_id"], p_col["grant_id"]
        self.assertNotEqual(g_ver, g_col)
        self.assertEqual(self.lane.paid, paid0 + 2)

        obs_v = hashlib.sha256(b"verify:price=2.1:" + g_ver.encode()).hexdigest()
        cov_v = hashlib.sha256(b"cov:target_only:price=2.1").hexdigest()
        obs_c = hashlib.sha256(b"collect:price=2.1:" + g_col.encode()).hexdigest()
        cov_c = hashlib.sha256(b"cov:full_fixture:price=2.1").hexdigest()

        # Bind before valid(outcome="ok") must fail closed (transport hash alone is insufficient).
        self.assertFalse(self._call_compat(BACK, "bind", {
            "book": "tipos", "instance": inst, "fence": self.fence, "grant_id": g_ver,
            "obs_hash": obs_v, "cov_hash": cov_v, "read_epoch": read_epoch,
            "read_seq": 2, "delivery_mode": "applied",
        })["ok"])

        self.assertEqual(self._call_compat(BACK, "valid", {
            "book": "tipos", "instance": inst, "fence": self.fence, "grant_id": g_ver,
            "admitted_at": adm_v, "started_at": st_v, "finished_at": fin_v,
            "outcome": "ok", "payload_hash": same_payload,
        }), {"ok": True})
        self.assertEqual(self._call_compat(BACK, "valid", {
            "book": "tipos", "instance": inst, "fence": self.fence, "grant_id": g_col,
            "admitted_at": adm_c, "started_at": st_c, "finished_at": fin_c,
            "outcome": "ok", "payload_hash": same_payload,
        }), {"ok": True})

        self.assertEqual(self._call_compat(BACK, "bind", {
            "book": "tipos", "instance": inst, "fence": self.fence, "grant_id": g_ver,
            "obs_hash": obs_v, "cov_hash": cov_v, "read_epoch": read_epoch,
            "read_seq": 2, "delivery_mode": "applied",
        }), {"ok": True})
        self.assertEqual(self.lane.paid, paid0 + 2)
        # Re-bind with swapped identical-price evidence must fail (one-shot).
        self.assertFalse(self._call_compat(BACK, "bind", {
            "book": "tipos", "instance": inst, "fence": self.fence, "grant_id": g_ver,
            "obs_hash": obs_c, "cov_hash": cov_c, "read_epoch": read_epoch,
            "read_seq": 3, "delivery_mode": "applied",
        })["ok"])
        # Wrong-purpose bind carrying verify evidence on collect grant must fail.
        self.assertFalse(self._call_compat(BACK, "bind", {
            "book": "tipos", "instance": inst, "fence": self.fence, "grant_id": g_col,
            "obs_hash": obs_v, "cov_hash": cov_v, "read_epoch": read_epoch,
            "read_seq": 2, "delivery_mode": "applied",
        })["ok"])
        self.assertEqual(self.lane.paid, paid0 + 2)

    def test_stray_expired_repeated_and_other_purpose_grants_rejected(self):
        import hashlib

        self.owner(BACK)
        inst = self.lane.instance
        paid0 = self.lane.paid
        for bad_purpose, bad_ticket in (("collect", self.ticket["id"]), ("verify", None)):
            with self.assertRaises(ValueError):
                self._call_compat(BACK, "permit", {
                    "book": "tipos", "instance": inst, "fence": self.fence,
                    "purpose": bad_purpose, "ticket": bad_ticket,
                })
        self.assertEqual(self.lane.paid, paid0)

        read_epoch = hashlib.blake2s(b"epoch-stray", digest_size=16).hexdigest()
        stray = "e" * 32
        self.assertFalse(self._call_compat(BACK, "valid", {
            "book": "tipos", "instance": inst, "fence": self.fence, "grant_id": stray,
            "admitted_at": self.t, "started_at": self.t, "finished_at": self.t,
            "outcome": "ok", "payload_hash": "d" * 64,
        })["ok"])
        self.assertFalse(self._call_compat(BACK, "bind", {
            "book": "tipos", "instance": inst, "fence": self.fence, "grant_id": stray,
            "obs_hash": "d" * 64, "cov_hash": "d" * 64, "read_epoch": read_epoch,
            "read_seq": 2, "delivery_mode": "applied",
        })["ok"])

        p = self._call_compat(BACK, "permit", {
            "book": "tipos", "instance": inst, "fence": self.fence,
            "purpose": "verify", "ticket": self.ticket["id"],
        })
        self.assertIs(p["ok"], True)
        gid = p["grant_id"]
        admitted = self.t
        # SEND_WINDOW violation and inverted completion times fail closed.
        self.assertFalse(self._call_compat(BACK, "valid", {
            "book": "tipos", "instance": inst, "fence": self.fence, "grant_id": gid,
            "admitted_at": admitted, "started_at": admitted + .2, "finished_at": admitted + .21,
            "outcome": "ok", "payload_hash": "a" * 64,
        })["ok"])
        self.assertFalse(self._call_compat(BACK, "valid", {
            "book": "tipos", "instance": inst, "fence": self.fence, "grant_id": gid,
            "admitted_at": admitted, "started_at": admitted + .05, "finished_at": admitted + .01,
            "outcome": "ok", "payload_hash": "a" * 64,
        })["ok"])
        # Wrong holder / instance cannot touch the grant.
        self.assertFalse(self._call_compat(MAC, "valid", {
            "book": "tipos", "instance": inst, "fence": self.fence, "grant_id": gid,
            "admitted_at": admitted, "started_at": admitted, "finished_at": admitted,
            "outcome": "ok", "payload_hash": "a" * 64,
        })["ok"])
        self.assertFalse(self._call_compat(BACK, "valid", {
            "book": "tipos", "instance": "f" * 32, "fence": self.fence, "grant_id": gid,
            "admitted_at": admitted, "started_at": admitted, "finished_at": admitted,
            "outcome": "ok", "payload_hash": "a" * 64,
        })["ok"])
        # Ticket expiry, >31 s grant expiry, and retired fence never revive or refund.
        self.t = self.ticket["deadline"]
        self.assertFalse(self._call_compat(BACK, "valid", {
            "book": "tipos", "instance": inst, "fence": self.fence, "grant_id": gid,
            "admitted_at": admitted, "started_at": admitted, "finished_at": admitted,
            "outcome": "ok", "payload_hash": "a" * 64,
        })["ok"])
        self.t += 32.
        self.assertTrue(self.lease(MAC, "tipos")["fence"])
        self.assertFalse(self._call_compat(BACK, "valid", {
            "book": "tipos", "instance": inst, "fence": self.fence, "grant_id": gid,
            "admitted_at": admitted, "started_at": admitted, "finished_at": admitted,
            "outcome": "ok", "payload_hash": "a" * 64,
        })["ok"])
        self.assertEqual(self.lane.paid, paid0 + 1)

    def test_cdp_permit_anchor_and_direct_native_controls_intact(self):
        from ..ingestion.refresh import SourceRead, reconcile_remote, remote_target
        from .protocol import local_permit

        # CDP control (tipsport): zero real sockets, unchanged permit/ready + anchor + pull stamps.
        channel = Channel(secrets.token_bytes(32), lambda: self.t)

        def rpc(op, body):
            raw = channel.request(op, body)
            return channel.reply(raw, channel.receive(raw, self.auth))

        worker = Worker(BOOK, self.cap.get, rpc, SimpleNamespace(), clock=lambda: self.t)
        worker.heartbeat()
        lane = self.auth._lanes[BOOK]
        paid0 = lane.paid
        fake_sock = self._fake_unix_socket_cls({BOOK: worker})
        with patch("surebet.coop.protocol.socket.socket", fake_sock):
            self.assertTrue(local_permit("/offline/permit.sock", BOOK, op="ready"))
            self.assertEqual(lane.paid, paid0)
            self.assertTrue(local_permit("/offline/permit.sock", BOOK, op="permit"))
            self.assertEqual(lane.paid, paid0 + 1)
        self.t += .25
        fx = fixture(self.t)
        self.auth.catalogue(BOOK, fx)
        row = project(fx, fx.markets[0])
        self.assertTrue(rpc("ingest", {
            "book": BOOK, "fence": worker.lease["fence"], "seq": 1, "ticket": None, "rows": [row],
        })["ok"])
        pulled = rpc("pull", {"book": BOOK, "fence": None, "after": 0})
        self.assertEqual(len(pulled["changes"]), 1)
        self.assertEqual(pulled["changes"][0]["rows"][0]["at"], self.t)

        # Direct native C4 control (Tipos, no cooperative grant or supervisor).
        store = OddsStore(clock=lambda: self.t)
        self.assertEqual(store.apply(Batch(
            "Tipos", "prematch", "direct", 1, "snapshot", self.t, Health(True, "ok"), fixtures=(fx,),
        )).status, APPLIED)
        req = RefreshRequest("Tipos", "1", market_ids=("2",), selection_ids=("11",),
                             force_fresh=True, deadline_ms=2000)
        target, before = remote_target(store, "prematch", req)
        self.assertIsNotNone(target)
        started = self.t
        self.t += .25
        fx1 = fixture(self.t)
        receipt = NativeReceipt.capture(req, fx1, self.t, full_detail=True)
        claims, _, _ = extract_market_confirmations(fx1, market_ids=("2",), selection_ids=("11",))
        res = RefreshResult(
            req.request_id, None, "Tipos", "1", STATUS_REFRESHED, source_state="HEALTHY",
            markets=claims, fixture_confirmed_at=fx1.confirmed_at,
            matched_requested_markets=True, matched_requested_selections=True, receipt=receipt,
        )
        self.assertEqual(store.apply(Batch(
            "Tipos", "prematch", "direct", 2, "delta", self.t, Health(True, "ok"),
            after=1, fixtures=(fx1,),
        )).status, APPLIED)
        out = reconcile_remote(
            store, "prematch", req, res, started,
            lambda: SourceRead("Tipos", "prematch", ("direct", 2)), before=before,
        )
        self.assertTrue(out.ok, out.error)
        self.assertEqual(out.markets["2"]["prices"], {"11": 2.1})

    def test_native_missing_coop_info_refuses_even_with_unexpired_lease(self):
        from .worker import admit

        self.owner(BACK)
        store = OddsStore(clock=lambda: self.t)
        producer = SimpleNamespace(info=infos()["tipos"])
        producer.coop_info = lambda: wire._response(store, wire.PREFIX + "coop/info", {"bookmaker": "Tipos"})
        worker = Worker("tipos", self.cap.get, lambda op, body: self.auth.call(BACK, op, body),
                        producer, authority=self.auth, clock=lambda: self.t)
        worker.instance = self.lane.instance
        worker.heartbeat()
        self.assertEqual(worker.lease["fence"], self.fence)
        paid = self.lane.paid
        self.assertTrue(self.root.is_absolute() and not self.root.is_symlink())
        root_stat = self.root.lstat()
        self.assertEqual(root_stat.st_uid, os.getuid())
        hold = self.root / f"tipos.{BACK}.hold"
        with self.assertRaises(FileNotFoundError):
            hold.lstat()

        del producer.coop_info
        self.assertIsNone(worker.begin(self.ticket["id"]))
        self.assertFalse(hold.is_symlink())
        self.assertTrue(hold.is_file())
        created = hold.lstat()

        # Check that BACK's hold survives every refusal, then remove it before temp.cleanup.
        def remove_fixture_hold():
            self.assertTrue(os.path.samestat(root_stat, hold.parent.lstat()))
            current = hold.lstat()
            self.assertTrue(os.path.samestat(created, current))
            self.assertEqual((current.st_uid, current.st_nlink, current.st_size), (root_stat.st_uid, 1, 0))
            hold.unlink()

        self.addCleanup(remove_fixture_hold)
        self.assertFalse(worker.permit())
        for command in (b"v3 ready tipos\n", b"v3 begin tipos -\n"):
            conn = self._FakeConn(command)
            admit(conn, {"tipos": worker})
            self.assertEqual(conn.sent, b"")
        worker.heartbeat()
        self.assertIsNone(worker.lease["fence"])
        self.assertFalse(self.lease(MAC, "tipos")["fence"])
        self.assertEqual(self.lane.paid, paid)


class Step3ProducerBinding(NativeOwner):
    """Offline native decoder inputs and loopback delivery; real grants, refresh, stores and pump."""

    def _open(self, case, *, collect=False):
        from ..ingestion.runtime import Runner

        self.case = case
        if collect:
            self.cap["tipos"] = 5.
            self.auth = self.reset()
            self.t += 22.
        else:
            self.owner(BACK)
            self.job = self.auth._tickets[self.ticket["id"]]
        self.clock = lambda: self.t
        self.binds, self.events, self.responses = [], [], {}
        self.initial = self.t
        self.outgoing = self.queued = Batch("Tipos", "prematch", "native", 1, "snapshot", self.t,
                                            Health(True, "ok"), fixtures=(fixture(self.t),))

        def drain():
            batch, self.queued = self.queued, None
            return [batch] if batch else []

        adapter = SimpleNamespace(info=infos()["tipos"], start=lambda: None, status=lambda: {},
                                  collect=drain, refresh=self._detail)
        self.runner = Runner(adapter, OddsStore(self.clock))
        first = self.runner.pump(read_source="prematch")
        self.assertIsNotNone(first)
        self.assertEqual(first.cursor, ("native", 1))
        p = self.producer = Producer.__new__(Producer)
        p.info, p.source, p.cursor = adapter.info, "prematch", {}
        p.url, p.http, p.headers = "offline", None, {}
        p._native = OddsStore(self.clock)
        p.coop_info = lambda: wire._response(self.runner.store, wire.COOP_INFO, {"bookmaker": "Tipos"})
        p.adapter = SimpleNamespace(refresh_request=self._refresh)
        if case == "other_selection":
            # Deliver a valid refresh of the other equal-price cell, keeping the issued target intact.
            from .markets import cell_key

            refresh = p.refresh
            other = cell_key(fixture(self.t).markets[0].selections[1])
            p.refresh = lambda job, catalogue, left: refresh(dict(job, selections=[other]), catalogue, left)
        read_native = p.read_native

        def read(attempt):
            self.attempt = attempt
            self.batch, self.result = read_native(attempt)
            self.events.append("reconciled" if self.result.ok else "rejected")
            return self.batch, self.result

        p.read_native = read
        with patch.object(wire, "read_changes", self._read_changes):
            p.changes()
        self.worker = Worker("tipos", self.cap.get, self._rpc, p, authority=self.auth,
                             clock=self.clock, monotonic=self.clock)
        if not collect:
            self.worker.instance = self.lane.instance
        self.worker.heartbeat()
        self.lane = self.auth._lanes["tipos"]
        self.assertEqual(self.worker.lease["fence"], self.lane.fence)
        self.assertTrue(self.lane.fence)
        self.worker.catalogue.add(fixture(self.t))
        self.paid0 = self.lane.paid

    def _rpc(self, op, body):
        if op == "bind":
            # Inspect the state at dispatch, before even an unsuccessful bind or projection.
            self.binds.append((body.copy(), self.producer._native.cursor("Tipos", "prematch"),
                               tuple(self.events)))
        self.events.append(op)
        return self.auth.call(BACK, op, body)

    def _read_changes(self, http, url, params, headers, timeout):
        batch, self.outgoing = self.outgoing, None
        self.assertIsNotNone(batch)
        self.assertEqual((params.get("epoch"), params.get("after")),
                         (batch.epoch if batch.after is not None else None, batch.after))
        self.events.append("read")
        return batch, 0

    def _requests(self, purposes):
        import hashlib

        # Nest a second send while the first is outstanding. Both finish at exactly the same instant.
        raw = b'{"1":{"2":{"11":2.1,"12":2.1}}}'
        if self.case == "negative":
            raw = b'{"1":{"2":{"11":2.1,"12":2.1}},"suspended":["12"]}'
        if self.case in ("partial", "empty", "wrong_cell"):
            raw = b'{"1":{"2":{"11":2.1}}}'
        if self.case == "full":
            raw = b'{"1":{"2":{"11":2.1,"12":2.1},"3":{"11":2.1,"12":2.1}}}'
        pending = iter(purposes)

        def send(path, **kwargs):
            self.assertFalse(kwargs["allow_redirects"])
            next_purpose = next(pending, None)
            if next_purpose:
                self.t += .25
                request(next_purpose)
            else:
                self.t += .03125
            return SimpleNamespace(status_code=200, headers={}, iter_content=lambda size: (raw,))

        def request(purpose):
            result = http.post("/offline", {}, ticket=self.ticket["id"] if purpose == "verify" else None)
            self.assertTrue(result.ok, result.error)
            self.assertIsNotNone(result.paid)
            paid = result.paid
            self.assertEqual(paid.start.purpose, purpose)
            self.assertEqual(paid.payload_hash, hashlib.sha256(raw).hexdigest())
            entry = self.lane.starts[paid.start.id]
            self.assertEqual(entry.completion.payload_hash, paid.payload_hash)
            self.assertIsNone(entry.binding)
            self.responses[purpose] = paid
            self.data = result.data

        http = PoliteHTTP("", {}, "tipos", min_interval=.2, redirects=False, clock=self.clock,
                          session=SimpleNamespace(headers={}, post=send), rate_wait=lambda *args: None)
        # Configure only this offline transport, without changing the process environment.
        http._coop, http._stop_file = str(self.root / "offline"), self.root / "stop"
        socket_cls = Step3NegotiationAndGrantLifecycle._fake_unix_socket_cls({"tipos": self.worker})
        with patch("surebet.coop.protocol.socket.socket", socket_cls):
            request(next(pending))
        self.assertEqual(tuple(self.responses), tuple(reversed(purposes)))
        self.assertEqual(self.lane.paid, self.paid0 + len(purposes))
        self.assertFalse(self.binds)

    def _fixture(self):
        from ..ingestion.contract import SUSPENDED

        fx = fixture(self.t)
        m, = fx.markets
        if not self.responses:
            return fx
        markets = []
        for mid, prices in self.data[fx.id].items():
            cells = []
            for s in m.selections:
                if s.id not in prices:
                    s.extra["confirmed_at"] = self.initial
                cells.append(replace(s, price=prices.get(s.id, s.price),
                                     status=SUSPENDED if s.id in self.data.get("suspended", ()) else s.status))
            markets.append(replace(m, id=mid, selections=tuple(cells),
                                   type_id="changed" if self.case == "other_market" else m.type_id))
        return replace(fx, markets=tuple(markets))

    def _detail(self, fid, *, market_ids, force_fresh, deadline_ms, capture, ticket=None):
        from ..ingestion.refresh import CollectionObservation, bind_collection

        self.assertEqual((fid, tuple(market_ids), force_fresh), ("1", ("2",), True))
        if ticket is None:
            self.t += .03125
        else:
            self.assertEqual(ticket, self.ticket["id"])
            order = {"bulk_first": ("collect", "verify"), "detail_first": ("verify", "collect"),
                     "foreign_write": ("collect", "verify")}
            self._requests(order.get(self.case, ("verify",)))
        decoded = self._fixture()
        compact = self.case in ("empty", "wrong_cell")
        capture(decoded, self.t, full_detail=not compact and self.case != "partial",
                paid=self.responses.get("verify"))
        self.events.append("decoded")
        if compact:
            batch = Batch("Tipos", "prematch", "native", 2, "delta", self.t, Health(True, "ok"), after=1,
                          confirmed=(("1", self.t),), market_confirmed=(("1", "2", self.t),),
                          selection_confirmed=(("1", "2", "11", 2.1, "home", self.t),))
        else:
            delivered = self._fixture()
            if self.case == "partial":
                # The merged batch includes a concurrent observation of 12. It must not enter this
                # grant's coverage even though the price, market and observation time all match.
                delivered.markets[0].selections[1].extra["confirmed_at"] = self.t
            batch = Batch("Tipos", "prematch", "native", 2, "delta", self.t, Health(True, "ok"), after=1,
                          fixtures=(delivered,))
        if "collect" in self.responses:
            bulk = CollectionObservation.capture(self.producer.info, decoded, self.responses["collect"],
                                                  full_detail=True)
            self.assertIsNotNone(bulk)
            self.delivered = bulk if self.case == "foreign_write" else replace(bulk, paid=self.responses["verify"])
            batch = bind_collection(batch, {"1": self.delivered})
            self.assertIs(batch.observations[0], self.delivered)
        # The adapter can recycle its mutable metadata after capture. Delivery has its own objects.
        decoded.markets[0].selections[0].extra["confirmed_at"] = self.initial
        self.outgoing = self.queued = batch
        return True

    def _refresh(self, req, *, ticket):
        res = self.original = self.runner.refresh(req, ticket=ticket)
        self.assertTrue(res.ok, res.error)
        self.assertIs(res.binding.request, req)
        self.assertIs(res.binding.receipt, res.receipt)
        self.assertIs(res.binding.paid, self.responses["verify"])
        self.assertEqual(self.runner.store.cursor("Tipos", "prematch"), ("native", 2))
        self.events.append("applied")
        if self.case in ("bulk_first", "detail_first"):
            return replace(res, binding=replace(res.binding, paid=self.responses["collect"]))
        if self.case == "missing":
            return replace(res, receipt=None, binding=None)
        if self.case == "unbound":
            return replace(res, binding=None)
        if self.case == "payload":
            changed = replace(res.binding.paid, payload_hash="f"*64)
            self.assertNotEqual(changed.payload_hash, res.binding.paid.payload_hash)
            return replace(res, binding=replace(res.binding, paid=changed))
        if self.case in ("digest", "scope", "no_scope"):
            receipt = res.receipt
            if self.case == "digest":
                receipt = replace(receipt, cells=(("2", "11", "0"*64),))
            elif self.case == "no_scope":
                receipt = replace(receipt, scope=None)
            else:
                # NativeReceipt.__eq__ deliberately ignores scope. Change only the original coverage.
                mid, _, offers = receipt.scope.markets[0]
                scope = replace(receipt.scope, complete=False, markets=((mid, "partial", offers),))
                receipt = replace(receipt, scope=scope)
                self.assertEqual(receipt, res.receipt)
                self.assertNotEqual(receipt.scope, res.receipt.scope)
                self.assertEqual(NativeReceipt.parse(receipt.to_json()).scope, scope)
            return replace(res, receipt=receipt, binding=replace(res.binding, receipt=receipt))
        if self.case == "readd":
            self.outgoing = replace(self.outgoing, removed=("1",))
        if self.case == "cursor":
            self.outgoing = replace(self.outgoing, seq=3)
        if self.case == "no_write":
            self.outgoing = Batch("Tipos", "prematch", "native", 1, "delta", self.t, Health(True, "ok"), after=1)
        if self.case in ("empty", "wrong_cell", "foreign_write"):
            if self.case == "wrong_cell":
                self.outgoing = replace(self.outgoing, selection_confirmed=(("1", "2", "12", 2.1, "away", self.t),))
            self.producer.changes()
            self.assertEqual(self.producer._native.cursor("Tipos", "prematch"), ("native", 2))
            self.assertFalse(self.binds)
            self.outgoing = Batch("Tipos", "prematch", "native", 2, "delta", self.t, Health(True, "ok"), after=2)
        if self.case == "expired":
            self.t = self.lane.until
        return res

    def _pump(self):
        with patch.object(wire, "read_changes", self._read_changes), \
                patch("surebet.coop.worker.project", side_effect=AssertionError("premature projection")):
            self.worker.pump()
        self.assertIsNone(self.outgoing)
        self.assertNotIn("ingest", self.events)
        self.assertEqual(self.lane.paid, self.paid0 + len(self.responses))
        if "verify" in self.responses:
            self.assertFalse(self.job.closed or self.job.proof)
            if self.t < self.ticket["deadline"]:
                self.assertIs(self.auth._tickets[self.ticket["id"]], self.job)

    def _check_binding(self, paid, receipt, mode):
        import hashlib
        from ..ingestion.refresh import offer_digest
        from .markets import cell_key, fixture_key, market_key

        def digest(value):
            return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False,
                                             separators=(",", ":")).encode()).hexdigest()

        # Rev2 native inputs only. No public rows or later store state enter the oracle.
        start = paid.start
        fx = self._fixture()
        m = fx.markets[0]
        cells = []
        for s in m.selections:
            if s.extra["confirmed_at"] != paid.finished_at:
                continue
            cells.append(dict(id=cell_key(s), prior_id=None, state="open" if s.offered else "suspended",
                              at=paid.finished_at if s.offered else None, offer_hash=offer_digest(m, s),
                              provenance="selection" if s.offered else "none"))
        market = dict(market=market_key(m), prior_market=None, at=paid.finished_at, provenance="market",
                      state="full" if receipt.scope.complete else "partial", cells=sorted(cells, key=lambda x: x["id"]))
        coverage = [dict(fixture=fixture_key(fx), source_complete=receipt.scope.complete, markets=[market],
                         projected_scope="target_only" if start.ticket else "full_fixture")]
        native = receipt.to_json()
        scope = native.pop("scope")
        obs = digest([start.book, start.id, paid.payload_hash, start.purpose, start.ticket,
                      paid.started_at, paid.finished_at, native, scope])
        body, cursor, stages = self.binds[0]
        self.assertEqual(cursor, ("native", 2))
        self.assertIn("reconciled" if start.ticket else "read", stages)
        if start.ticket:
            self.assertLess(stages.index("decoded"), stages.index("applied"))
            self.assertLess(stages.index("applied"), stages.index("reconciled"))
        self.assertEqual(body, dict(book="tipos", instance=start.instance, fence=start.fence, grant_id=start.id,
                                    obs_hash=obs, cov_hash=digest(coverage), delivery_mode=mode, read_seq=2,
                                    read_epoch=hashlib.blake2s(b"native", digest_size=16).hexdigest()))
        self.assertIsNotNone(self.lane.starts[start.id].binding)
        self.assertFalse(self.auth.call(BACK, "bind", body)["ok"])
        self.assertFalse(self.worker.valid(start.fence, paid=paid))
        self.assertEqual(self.lane.paid, self.paid0 + 1)

    def test_cdp_anchor_and_pull_keep_original_stamp(self):
        channel = Channel(secrets.token_bytes(32), lambda: self.t)

        def rpc(op, body):
            raw = channel.request(op, body)
            return channel.reply(raw, channel.receive(raw, self.auth))

        worker = Worker(BOOK, self.cap.get, rpc, SimpleNamespace(), clock=lambda: self.t)
        worker.heartbeat()
        self.assertTrue(worker.permit())
        anchor = self.t
        self.t += .25
        fx = fixture(self.t)
        self.auth.catalogue(BOOK, fx)
        row = project(fx, fx.markets[0])
        self.assertTrue(rpc("ingest", dict(book=BOOK, fence=worker.lease["fence"], seq=1,
                                           rows=[row], ticket=None))["ok"])
        pulled = rpc("pull", dict(book=BOOK, fence=None, after=0))
        self.assertEqual((pulled["since"], pulled["changes"][0]["rows"]), (anchor, [row]))
        self.assertEqual(self.auth._lanes[BOOK].paid, 1)

    def _collect(self):
        from ..ingestion.refresh import CollectionObservation, bind_collection

        self._open("collect", collect=True)
        self._requests(("collect",))
        paid = self.responses["collect"]
        decoded = self._fixture()
        original = CollectionObservation.capture(self.producer.info, decoded, paid, full_detail=True)
        self.assertIsNotNone(original)
        batch = Batch("Tipos", "prematch", "native", 2, "delta", self.t, Health(True, "ok"),
                      after=1, fixtures=(self._fixture(),))
        self.queued = self.outgoing = bind_collection(batch, {"1": original})
        decoded.markets[0].selections[0].extra["confirmed_at"] = self.initial
        read = self.runner.pump(read_source="prematch")
        req = RefreshRequest("Tipos", "1", market_ids=("2",), selection_ids=("11",))
        proof = self.runner.collection_evidence(req)
        self.assertIsNotNone(proof)
        self.assertIs(proof.observation, original)
        self.assertEqual(proof.read, read)
        self.assertEqual(read.cursor, ("native", 2))
        self.assertFalse(self.binds)
        return original

    def test_collect_binds_only_the_applied_original(self):
        original = self._collect()
        self._pump()
        self.assertEqual(self.producer._native.cursor("Tipos", "prematch"), ("native", 2))
        self.assertEqual(len(self.binds), 1)
        self._check_binding(original.paid, original.receipt, "applied")

    def test_direct_original_scope_and_replay_controls(self):
        from ..ingestion.refresh import SourceRead, reconcile_remote, remote_target

        self._open("direct", collect=True)
        req = RefreshRequest("Tipos", "1", market_ids=("2",), selection_ids=("11",), force_fresh=True)
        store = self.producer._native
        _, before = remote_target(store, "prematch", req)
        direct = self.runner.refresh(req)
        self.assertTrue(direct.ok, direct.error)
        self.assertIsNone(direct.binding)
        self.assertTrue(direct.receipt.scope.complete)
        self.assertEqual(direct.receipt.scope.markets[0][:2], ("2", "full"))
        self.assertEqual(direct.markets["2"]["prices"], {"11": 2.1})
        self.assertEqual(self.lane.paid, 0)
        def pull():
            batch = self.producer.changes()
            return SourceRead(batch.bookmaker, batch.source, (batch.epoch, batch.seq))

        with patch.object(wire, "read_changes", self._read_changes):
            checked = reconcile_remote(store, "prematch", req, direct, self.initial, pull, before=before)
        self.assertIs(checked, direct)
        self.assertIs(checked.receipt.scope, direct.receipt.scope)
        self.assertEqual(RefreshResult.from_json(direct.to_json()).receipt.scope, direct.receipt.scope)
        self._open("partial")
        self._pump()
        self.assertIs(self.result, self.attempt.response)
        self.assertIs(self.result.receipt, self.original.receipt)
        self.assertIs(self.result.receipt.scope, self.original.receipt.scope)
        self.assertFalse(self.result.receipt.scope.complete)
        self.assertEqual(self.result.receipt.scope.markets[0][:2], ("2", "partial"))
        self.assertEqual(self.result.markets["2"]["prices"], {"11": 2.1})
        self.outgoing = Batch("Tipos", "prematch", "native", 2, "delta", self.t, Health(True, "ok"), after=2)
        with patch.object(wire, "read_changes", self._read_changes):
            self.assertFalse(self.producer.read_native(self.attempt)[1].ok)

    def test_empty_delta_needs_exact_preapplied_selection(self):
        self._open("empty")
        self._pump()
        self.assertTrue(self.result.ok, self.result.error)
        self.assertEqual((self.batch.kind, self.batch.after, self.batch.seq), ("delta", 2, 2))
        self.assertTrue(self.batch.health.usable)
        self.assertFalse(self.batch.fixtures or self.batch.selection_confirmed or self.batch.market_confirmed
                         or self.batch.confirmed or self.batch.removed)
        fx = self.producer._native.refresh_fixture("Tipos", "1")
        a, b = fx.markets[0].selections
        self.assertEqual((a.extra["confirmed_at"], b.extra["confirmed_at"]), (self.t, self.initial))
        self.assertEqual(self.result.markets["2"]["prices"], {"11": 2.1})
        self.assertEqual(len(self.binds), 1)
        self._check_binding(self.responses["verify"], self.original.receipt, "preapplied_empty_delta")

    def test_invalid_receipt_continuity_cursor_and_lease_never_bind(self):
        for case in ("missing", "no_scope", "digest", "unbound", "payload", "readd", "wrong_cell", "no_write",
                     "cursor", "other_market", "other_selection", "expired"):
            with self.subTest(case=case):
                self._open(case)
                self._pump()
                if case not in ("unbound", "payload", "cursor", "other_selection"):
                    self.assertFalse(self.result.ok)
                if case == "cursor":
                    self.assertEqual(self.producer._native.cursor("Tipos", "prematch"), ("native", 3))
                if case == "other_selection":
                    self.assertEqual(self.original.markets["2"]["prices"], {"12": 2.1})
                    self.assertNotEqual(self.attempt.ticket["selections"], tuple(self.job.ticket["selections"]))
                if case == "no_write":
                    self.assertEqual(self.producer._native.cursor("Tipos", "prematch"), ("native", 1))
                self.assertFalse(self.binds)
                self.assertIsNone(self.lane.starts[self.responses["verify"].start.id].binding)

    def test_preapplied_collect_cannot_prove_an_identical_verify(self):
        self._open("foreign_write")
        self._pump()
        v, c = self.responses["verify"], self.responses["collect"]
        self.assertIs(self.delivered.paid, c)
        self.assertIs(self.original.binding.paid, v)
        self.assertEqual((v.finished_at, v.payload_hash), (c.finished_at, c.payload_hash))
        self.assertEqual((self.batch.after, self.batch.seq, self.batch.fixtures), (2, 2, ()))
        self.assertEqual(self.producer._native.cursor("Tipos", "prematch"), ("native", 2))
        self.assertFalse(self.binds)
        self.assertIsNone(self.lane.starts[v.start.id].binding)

    def test_stale_collect_lease_blocks_binding_even_with_a_healthy_read(self):
        original = self._collect()
        self.t = self.lane.until
        self._pump()
        self.assertEqual(self.producer._native.cursor("Tipos", "prematch"), ("native", 2))
        self.assertFalse(self.binds)
        self.assertIsNone(self.lane.starts[original.paid.start.id].binding)

    def test_swapped_identical_completions_in_both_orders(self):
        accepted = 0
        for order in ("bulk_first", "detail_first"):
            self._open(order)
            self._pump()
            v, c = self.responses["verify"], self.responses["collect"]
            self.assertNotEqual(v.start.id, c.start.id)
            self.assertEqual((v.finished_at, v.payload_hash), (c.finished_at, c.payload_hash))
            self.assertEqual(v.started_at < c.started_at, order == "detail_first")
            self.assertIs(self.attempt.response.binding.paid, c)
            self.assertIs(self.delivered.paid, v)
            self.assertEqual(self.delivered.receipt.cells[0], self.original.receipt.cells[0])
            self.assertEqual(self.delivered.receipt.scope, self.original.receipt.scope)
            self.assertEqual(self.original.markets["2"]["prices"], {"11": 2.1})
            req = replace(self.attempt.request, force_fresh=False)
            accepted += int(self.result.ok) + int(self.runner.collection_evidence(req) is not None)
            self.assertFalse(self.binds)
        self.assertEqual(accepted, 0)

    def test_tampered_scope_cannot_relabel_the_same_receipt(self):
        self._open("scope")
        self._pump()
        self.assertFalse(self.binds)
        self.assertFalse(self.result.ok)

    def test_verify_binds_before_projection_with_original_coverage(self):
        verified = 0
        for case in ("partial", "negative", "full"):
            self._open(case)
            self._pump()
            self.assertTrue(self.result.ok, self.result.error)
            self.assertIs(self.result.receipt, self.original.binding.receipt)
            self.assertEqual(self.result.receipt.scope.complete, case != "partial")
            self.assertEqual(self.result.markets["2"]["prices"], {"11": 2.1})
            if case == "negative":
                a, b = self.producer._native.refresh_fixture("Tipos", "1").markets[0].selections
                self.assertTrue(a.offered)
                self.assertFalse(b.offered)
            elif case == "full":
                self.assertEqual([m[0] for m in self.original.receipt.scope.markets], ["2", "3"])
                self.assertEqual(list(self.result.markets), ["2"])
            else:
                sibling = self.producer._native.refresh_fixture("Tipos", "1").markets[0].selections[1]
                self.assertEqual(sibling.extra["confirmed_at"], self.t)
            if self.binds:
                self.assertEqual(len(self.binds), 1)
                self._check_binding(self.responses["verify"], self.original.receipt, "applied")
                verified += 1
        self.assertEqual(verified, 3)

    def _peer(self, lease_time):
        # Two channels, one synthetic key. The server alone knows the authority's clock.
        self.cap["tipos"] = 5.
        self.remote, self.drift = 1., 0.
        self.auth = Authority(self.root, self.cap.get, clock=lambda: self.remote,
                              monotonic=lambda: self.remote + self.drift)
        key = secrets.token_bytes(32)
        self.client = Channel(key, lambda: self.t)
        self.server = Channel(key, lambda: self.remote)
        self.t = self.remote = lease_time

    def _exchange(self, op, body):
        request = self.client.request(op, body)
        return self.client.reply(request, self.server.receive(request, self.auth))

    def _timed(self, rp, ep, begin, rv, *, lease_time=31., drift=0., at_expiry=False, strict=False):
        self._peer(lease_time)
        owner = dict(book="tipos", instance="b"*32)
        lease = self._exchange("lease", dict(owner, status="ready", lag_ms=0, ceiling=5., handled=None))
        owner["fence"] = lease["fence"]
        self.assertTrue(owner["fence"])
        lane = self.auth._lanes["tipos"]
        self.assertTrue(lane.peer)
        # Independent millisecond vectors relative to S_p = 32 s. Use strict comparisons throughout.
        self.t, self.remote = 32., 32. + rp / 1000
        permit = self.client.request("permit", dict(owner, purpose="collect", ticket=None))
        reply = self.server.receive(permit, self.auth)
        self.assertEqual(lane.paid, 1)
        gid, = lane.starts
        entry = lane.starts[gid]
        self.t = 32. + ep / 1000
        if strict:
            with self.assertRaises(ValueError):
                self.client.reply(permit, reply)
            # Also check the server independently, even when the client refused the late reply.
        else:
            grant = self.client.reply(permit, reply)
            self.assertEqual(grant, dict(ok=True, grant_id=gid, granted_at=self.remote))
        body = dict(owner, grant_id=gid, admitted_at=self.t, started_at=32. + begin / 1000,
                    finished_at=32.25 if at_expiry else 32.18, outcome="ok", payload_hash="a"*64)
        self.t = 32.25 if at_expiry else 32.2
        self.remote, self.drift = 32. + rv / 1000, drift
        ok = self._exchange("valid", body)["ok"]
        self.assertIs(ok, entry.completion is not None)
        self.assertIsNone(entry.binding)
        self.assertFalse(self._exchange("valid", body)["ok"])
        self.assertEqual(lane.paid, 1)
        return entry.completion

    def test_remote_strict_send_and_combined_clock_bounds(self):
        for vector in ((475, 150, 150, 675), (-325, 150, 150, -125)):
            self.assertIsNone(self._timed(*vector, strict=True))
        # RTT is legal; skew + RTT is independently 501 and 580 ms.
        for vector in ((411, 90, 100, 630), (-380, 100, 110, -170)):
            self.assertIsNone(self._timed(*vector))
        # R_v - S_v clips U to +400 ms. Exactly 500 ms including RTT must pass.
        accepted = self._timed(450, 100, 110, 600)
        self.assertIsNotNone(accepted)
        self.assertEqual((accepted.delta_min, accepted.delta_max), (32.45 - 32.1, 32.6 - 32.2))
        self.assertEqual(accepted.delta_max + (32.1 - 32.), .5)
        self.assertEqual((accepted.valid_sent, accepted.received_at), (32.2, 32.6))

    def test_remote_expiry_and_authority_drift_are_independent(self):
        # Hold all four timestamps constant. Only the lease or the monotonic offset changes.
        vector = (0, 62.5, 62.5, 250)
        self.assertIsNotNone(self._timed(*vector, lease_time=29.25 + 1/1024, at_expiry=True))
        self.assertIsNone(self._timed(*vector, lease_time=29.25, at_expiry=True))
        self.assertIsNotNone(self._timed(*vector, drift=.25, at_expiry=True))
        self.assertIsNone(self._timed(*vector, drift=.25 + 1/1024, at_expiry=True))

    def test_remote_worker_drift_stops_before_valid(self):
        for drift, allowed in ((.25, True), (.25 + 1/1024, False)):
            self._peer(32.)
            offset = 0.
            producer = SimpleNamespace(coop_info=lambda: (200, wire.coop_info("Tipos")))
            worker = Worker("tipos", self.cap.get, self._exchange, producer, clock=lambda: self.t,
                            monotonic=lambda: self.t + offset)
            worker.heartbeat()
            start = worker.begin(None)
            self.assertIsNotNone(start)
            lane = self.auth._lanes["tipos"]
            entry = lane.starts[start.id]
            self.t = self.remote = 32.25
            offset = drift
            paid = PaidResponse(start, start.at, self.t, "c"*64)
            root = self.root.lstat()
            hold = self.root / f"tipos.{MAC}.hold"
            self.assertTrue(self.root.is_absolute() and not self.root.is_symlink())
            self.assertEqual(root.st_uid, os.getuid())
            with self.assertRaises(FileNotFoundError):
                hold.lstat()
            ok = worker.valid(start.fence, paid=paid)
            if not allowed:
                # Absolute, owned synthetic hold only; TemporaryDirectory must be empty on cleanup.
                self.assertTrue(hold.is_file() and not hold.is_symlink())
                created = hold.lstat()
                self.assertTrue(os.path.samestat(root, hold.parent.lstat()))
                self.assertEqual((created.st_uid, created.st_nlink, created.st_size), (root.st_uid, 1, 0))
                self.assertTrue(os.path.samestat(created, hold.lstat()))
                hold.unlink()
                self.assertIsNone(worker.lease["fence"])
                self.assertFalse(lane.fence)
            self.assertIs(ok, allowed)
            self.assertIs(entry.completion is not None, allowed)
            self.assertEqual(lane.paid, 1)


class CollectionBinding(NativeOwner):
    """Several ordinary responses in one read, through the local call or the authenticated pair."""
    def _worker(self, node):
        self.cap["tipos"] = 5.
        self.auth = self.reset()
        self.t += 22.
        channel = Channel(secrets.token_bytes(32), lambda: self.t)
        self.bodies = []

        def rpc(op, body):
            if op == "bind":
                self.bodies.append(body)
            if node == BACK:
                return self.auth.call(BACK, op, body)
            raw = channel.request(op, body)
            return channel.reply(raw, channel.receive(raw, self.auth))

        p = self.producer = Producer.__new__(Producer)
        p.info, p.source, p.cursor = infos()["tipos"], "prematch", {}
        p.url, p.http, p.headers = "offline", None, {}
        p._native = OddsStore(lambda: self.t)
        p.coop_info = lambda: (200, wire.coop_info("Tipos"))
        self.worker = Worker("tipos", self.cap.get, rpc, p, authority=self.auth if node == BACK else None,
                             clock=lambda: self.t, monotonic=lambda: self.t)
        self.worker.heartbeat()
        self.lane = self.auth._lanes["tipos"]
        self.assertEqual(self.lane.node, node)

    def _response(self, *fids):
        from ..ingestion.refresh import CollectionObservation

        start = self.worker.begin(None)
        self.assertIsNotNone(start)
        self.t += .25
        paid = PaidResponse(start, start.at, self.t, "a"*64)
        self.assertTrue(self.worker.valid(start.fence, paid=paid))
        fixtures = [replace(fixture(self.t), id=fid) for fid in fids]
        return fixtures, [CollectionObservation.capture(infos()["tipos"], fx, paid, full_detail=True)
                          for fx in fixtures]

    def _pump(self, fixtures, observations):
        from ..ingestion.refresh import bind_collection

        batch = Batch("Tipos", "prematch", "native", 1, "snapshot", self.t, Health(True, "ok"),
                      fixtures=tuple(fixtures))
        batch = bind_collection(batch, {o.fixture_id: o for o in observations})
        self.assertEqual(len(batch.observations), len(observations))
        with patch.object(wire, "read_changes", return_value=(batch, 0)), \
                patch("surebet.coop.worker.project", side_effect=AssertionError("premature projection")):
            self.worker.pump()

    def _bound(self):
        return [e.binding is not None for e in self.lane.starts.values()]

    def test_each_grant_binds_its_own_response_on_both_nodes(self):
        for node in (MAC, BACK):
            with self.subTest(node=node):
                self._worker(node)
                (a,), (first,) = self._response("1")
                (b,), (second,) = self._response("2")
                self._pump((a, b), (first, second))
                self.assertEqual({(x["grant_id"], x["obs_hash"], x["cov_hash"]) for x in self.bodies},
                                 {(o.paid.start.id, o.obs_hash, o.cov_hash) for o in (first, second)})
                self.assertEqual(self._bound(), [True, True])
                self.assertEqual(self.lane.paid, 2)

    def test_swapped_collections_and_changed_delivery_never_bind(self):
        for node in (MAC, BACK):
            for fault in ("swap", "price", "time", "shared"):
                with self.subTest(node=node, fault=fault):
                    self._worker(node)
                    if fault == "shared":
                        fixtures, observations = self._response("1", "2")
                    else:
                        (a,), (first,) = self._response("1")
                        (b,), (second,) = self._response("2")
                        fixtures, observations = [a, b], [first, second]
                    if fault == "swap":
                        observations = [replace(first, paid=second.paid), replace(second, paid=first.paid)]
                    elif fault in ("price", "time"):
                        for i, fx in enumerate(fixtures):
                            m, = fx.markets
                            s = m.selections[0]
                            s = (replace(s, price=2.2) if fault == "price" else
                                 replace(s, extra={"confirmed_at": fx.confirmed_at - .125}))
                            fixtures[i] = replace(fx, markets=(replace(m, selections=(s, *m.selections[1:])),))
                    self._pump(fixtures, observations)
                    self.assertEqual(self.bodies, [])
                    self.assertFalse(any(self._bound()))

    def test_lost_bind_reply_keeps_the_batch_and_never_retries(self):
        self._worker(BACK)
        (fx,), (original,) = self._response("1")
        call = self.worker.call

        def lost(op, body):
            result = call(op, body)
            if op == "bind":
                raise TimeoutError
            return result

        self.worker.call = lost
        with self.assertRaises(TimeoutError):
            self._pump((fx,), (original,))
        row = project(fx, fx.markets[0])
        self.assertIsNotNone(self.worker.catalogue.lookup(row["fixture"], row["market"])[1])
        self.worker._bind(self.producer.collected())
        self.assertEqual(len(self.bodies), 1)
        self.assertEqual(self._bound(), [True])
