"""Offline simulations: virtual clocks; no provider, account or production state."""
import json
import math
import os
import secrets
import socket
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from surebet.ingestion.contract import Batch, Fixture, Health, Market, Selection, Semantics, selection_stamp
from surebet.ingestion.store import OddsStore
from surebet.ingestion import wire
from surebet.ingestion.refresh import RefreshRequest, RefreshResult, STATUS_REFRESHED, extract_market_confirmations
from surebet.ingestion.transport.http import PoliteHTTP

MAC, BACK = "mac-mini", "proxmox2"
BOOK = "tipsport"


class Harness(unittest.TestCase):
    def setUp(self):
        from surebet import coop
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.t = 1000.
        self.cap = {BOOK: 10., "nike": 20.}
        self.reset = lambda: coop.Authority(self.root, self.cap.get, clock=lambda: self.t,
                                            monotonic=lambda: self.t)
        self.auth = self.reset()
        self.t += 22

    def lease(self, node=MAC, book=BOOK, lag=0, status="ready", instance=None):
        return self.auth.call(node, "lease", {
            "book": book, "instance": instance or ("a" if node == MAC else "b") * 32,
            "lag_ms": lag, "status": status, "ceiling": self.cap.get(book, 10.),
        })

    def permit(self, lease, node=MAC, book=BOOK):
        return self.auth.call(node, "permit", {"book": book, "fence": lease["fence"]})["ok"]


class Simulation(Harness):
    def test_paid_work_survives_lag_and_crash_within_ceiling(self):
        from .simulation import simulate
        result = simulate()
        self.assertGreater(result["cooperative"], result["primary_only"])
        self.assertLessEqual(result["peak_1s"], 10)
        self.assertGreater(result["backstop"], 0)
        self.assertLessEqual(result["recovery_ms"], 3200)

    def test_primary_and_lagging_book_only(self):
        first = self.lease()
        self.assertTrue(first["fence"])
        self.assertFalse(self.lease(BACK)["fence"])
        nike = self.lease(book="nike")
        self.assertTrue(nike["fence"])
        self.assertFalse(self.lease(instance="c"*32)["fence"])
        self.assertFalse(self.permit(first, BACK))
        self.assertFalse(self.permit(nike, book=BOOK))
        self.lease(lag=9000)
        self.t += 3.1
        self.lease(lag=9000)
        backup = self.lease(BACK)
        self.assertTrue(self.permit(backup, BACK))
        self.assertFalse(self.permit(first))
        self.assertTrue(self.permit(self.lease(book="nike"), book="nike"))

    def test_failover_recovery_and_crash_fence(self):
        dead = self.lease()
        self.t += 3.1
        backup = self.lease(BACK)
        self.assertTrue(self.permit(backup, BACK))
        self.assertFalse(self.permit(dead))
        self.t += 4
        new = self.lease()
        self.assertNotEqual(dead["fence"], new["fence"])
        self.assertTrue(self.permit(new))
        self.auth = self.reset()
        self.assertFalse(self.lease()["fence"])
        self.t += 22
        self.assertFalse(self.permit(new))
        self.assertTrue(self.lease()["fence"])

    def test_two_nodes_one_rolling_budget(self):
        grants = []
        for n in range(600):
            self.t += .025
            for node in (MAC, BACK):
                if 100 <= n < 300 and node == MAC:
                    continue
                owner = self.lease(node)
                if owner["fence"] and self.permit(owner, node):
                    grants.append((self.t, node))
        self.assertEqual({MAC, BACK}, {node for _, node in grants})
        self.assertLessEqual(max(sum(t <= x < t + 1.15 for x, _ in grants) for t, _ in grants), 10)
        self.assertGreater(len(grants), 70)

    def test_small_wall_adjustment_cannot_refill_budget_early(self):
        mono = [0.]
        from surebet.coop import Authority
        self.cap[BOOK] = 1.
        self.auth = Authority(self.root, self.cap.get, clock=lambda: self.t, monotonic=lambda: mono[0])
        self.t += 22
        mono[0] += 22
        first = self.lease()
        self.assertTrue(self.permit(first))
        self.t += 1.16
        mono[0] += .96
        self.assertFalse(self.permit(first))

    def test_silent_primary_cannot_repeatedly_displace_healthy_peer(self):
        from surebet.coop import Worker

        class Healthy:
            def changes(producer):
                return Batch("TipsportSK", "prematch-cdp", "initial", 1, "snapshot", self.t,
                             Health(True, "connected"), fixtures=(fixture(self.t),))

        mac = Worker(BOOK, self.cap.get, lambda op, body: self.auth.call(MAC, op, body),
                     None, clock=lambda: self.t)
        backup = Worker(BOOK, self.cap.get, lambda op, body: self.auth.call(BACK, op, body),
                        Healthy(), authority=self.auth, clock=lambda: self.t)
        work = []
        for i in range(56):
            self.t += .25
            mac.heartbeat()  # control plane alive, but the Mac producer never delivers
            backup.heartbeat()
            if backup.permit() and backup.pump():
                work.append(i)
        self.assertTrue(work)
        self.assertLessEqual(work[0], 21)
        self.assertEqual(work, list(range(work[0], 56)))

    def test_veto_and_denial_stay_closed_after_restart(self):
        for book in ("chance", "monacobet", "tipsport-live", "unknown"):
            self.cap[book] = 1.
            with self.assertRaises(ValueError):
                self.lease(book=book)
        lease = self.lease()
        self.lease(BACK, status="stop")
        self.assertFalse(self.permit(lease))
        self.t += 30
        self.auth = self.reset()
        self.t += 22
        self.assertFalse(self.lease()["fence"])
        other = self.lease(book="nike")
        self.cap["nike"] = None
        self.assertFalse(self.permit(other, book="nike"))

    def test_strict_health(self):
        for bad in (True, -1, 0.1, math.nan, math.inf, {}, "0"):
            with self.assertRaises(ValueError):
                self.lease(lag=bad)
        with self.assertRaises(ValueError):
            self.lease(status="unexpected")
        with self.assertRaises(ValueError):
            self.lease(instance="not-an-instance")
        self.assertFalse(self.lease(status="offline")["fence"])

    def test_clock_jump_and_disabled_source_revoke_existing_lease(self):
        mono = [0.]
        from surebet.coop import Authority
        self.auth = Authority(self.root, self.cap.get, clock=lambda: self.t, monotonic=lambda: mono[0])
        self.t += 22
        mono[0] += 22
        first = self.lease()
        self.assertTrue(self.permit(first))
        self.t += .5
        self.assertFalse(self.permit(first))
        mono[0] += .5
        self.assertFalse(self.permit(first))


def fixture(at):
    cells = tuple(Selection(s, "local-only", 2.1, role=role,
                            extra={"confirmed_at": at, "other": "local-only"})
                  for s, role in (("11", "home"), ("12", "away")))
    market = Market("2", "local-only", cells, semantics=Semantics("winner", 2),
                    observed_at=at, confirmed_at=at, extra={"other": "local-only"})
    return Fixture("1", "local-only", "local-only", at, 300., (market,), start=2000.,
                   home="local-only", away="b", extra={"other": "local-only"})


class Ingest(Harness):
    def setUp(self):
        super().setUp()
        from surebet import coop
        self.project = coop.project
        self.owner = self.lease()
        self.assertTrue(self.permit(self.owner))
        self.t += .5
        self.fx = fixture(self.t)
        self.frame = self.project(self.fx, self.fx.markets[0])

    def put(self, rows, seq=1, ticket=None):
        return self.auth.call(MAC, "ingest", {"book": BOOK, "fence": self.owner["fence"],
                              "rows": rows, "seq": seq, "ticket": ticket})["ok"]

    def test_strict_atomic_ingest_and_replay(self):
        self.assertNotIn("local-only", json.dumps(self.frame))
        for bad in (dict(self.frame, extra={}), dict(self.frame, start=self.t),
                    dict(self.frame, cells=[]), dict(self.frame, market="bad")):
            with self.assertRaises(ValueError):
                self.put([self.frame, bad])
        for bad in ({"price": True}, {"at": self.t+1}, {"at": self.t-1},
                    {"other": 1}, {"price": math.nan}, {"price": math.inf}):
            cells = self.frame["cells"]
            with self.assertRaises(ValueError):
                self.put([dict(self.frame, cells=[dict(cells[0], **bad), cells[1]])])
        self.assertTrue(self.put([self.frame]))
        self.assertFalse(self.put([self.frame]))
        self.assertFalse(self.put([self.frame], 2))
        self.t += 4
        self.assertFalse(self.put([self.frame], 2))
        self.assertIsNone(self.auth.store.find_fixture("TipsportSK", self.frame["fixture"]))

    def test_exact_native_prices_can_never_roll_back_local_observation(self):
        self.auth.catalogue(BOOK, fixture(self.t + .1))
        self.t += .2
        self.assertFalse(self.put([self.frame]))
        self.assertIsNone(self.auth.store.find_fixture("TipsportSK", "1"))

    def test_market_ages_out_while_other_prices_keep_coming(self):
        self.assertTrue(self.put([self.frame]))
        for i in range(1, 18):
            self.t += 1
            self.lease()
            self.assertTrue(self.permit(self.owner))
            fx = replace(fixture(self.t), id="new")
            self.assertTrue(self.put([self.project(fx, fx.markets[0])], i+1))
        self.assertIsNone(self.auth.store.find_fixture("TipsportSK", self.frame["fixture"]))

    def test_unmatched_rows_remain_unclassified(self):
        self.assertTrue(self.put([self.frame]))
        fx = self.auth.store.find_fixture("TipsportSK", self.frame["fixture"])
        self.assertIsNone(fx.markets[0].semantics)
        self.assertEqual(selection_stamp(fx.markets[0].selections[0]), self.t)
        self.assertIsNone(fx.home)
        req = RefreshRequest("TipsportSK", fx.id, market_ids=(fx.markets[0].id,),
                             selection_ids=(fx.markets[0].selections[0].id,), deadline_ms=100)
        self.assertFalse(self.auth.refresh(req).ok)

    def test_tipsport_detail_reaches_scanner_with_exact_native_stamps(self):
        from surebet.bookmakers.tipsport.tests_cdp_source import CaptureSource, _detail
        from surebet.ingestion import bridge
        from surebet.ingestion.contract import from_json, to_json

        src = CaptureSource(clock=lambda: self.t)
        at = self.t - .25
        self.assertIsNone(src.accept(_detail(self.t, started=at, start=self.t + 7200)))
        batch, = src.collect()
        fx, = from_json(to_json(batch)).fixtures
        self.auth.local_batch(BOOK, batch)
        rows = [self.project(fx, m) for m in fx.markets]
        self.assertTrue(self.put(rows))
        shared = self.auth.store.find_fixture("TipsportSK", fx.id)
        self.assertIsNotNone(bridge.one(self.auth.store, "TipsportSK", fx.id, False, self.t))
        self.assertEqual({(m.id, s.id, s.price, selection_stamp(s)) for m in shared.markets for s in m.selections},
                         {(m.id, s.id, s.price, at) for m in fx.markets for s in m.selections if s.offered})

    def test_native_mapping_cannot_refresh_other_market_or_rollback(self):
        m = self.fx.markets[0]
        self.auth.catalogue(BOOK, replace(self.fx, markets=(m, replace(m, id="3"))))
        self.assertTrue(self.put([self.frame]))
        fx = self.auth.store.find_fixture("TipsportSK", "1")
        self.assertEqual([x.id for x in fx.markets], ["2"])
        self.assertEqual(fx.markets[0].selections[0].role, "home")
        self.assertEqual(fx.markets[0].selections[0].id, "11")
        self.t += .4
        new = fixture(self.t)
        updated = self.project(new, new.markets[0])
        self.assertTrue(self.put([updated], 2))
        self.assertFalse(self.put([self.frame], 3))
        self.assertEqual(self.auth.store.find_fixture("TipsportSK", "1").markets[0].confirmed_at, self.t)

    def test_no_header_or_sibling_proof(self):
        m = self.fx.markets[0]
        for fx, market in ((replace(self.fx, live=True), m),
                           (self.fx, replace(m, confirmed_at=None)),
                           (self.fx, replace(m, selections=(m.selections[0], replace(m.selections[1], extra={}))))):
            with self.assertRaises(ValueError):
                self.project(fx, market)

    def test_revocation_removes_export_and_blocks_stale_ack(self):
        self.auth.catalogue(BOOK, self.fx)
        self.assertTrue(self.put([self.frame]))
        self.cap.clear()
        self.assertFalse(self.permit(self.owner))
        self.assertIsNone(self.auth.store.find_fixture("TipsportSK", "1"))
        self.cap[BOOK] = 10
        self.assertFalse(self.permit(self.owner))

    def test_local_suspension_withdraws_previously_open_prices(self):
        self.auth.catalogue(BOOK, self.fx)
        self.assertTrue(self.put([self.frame]))
        closed = replace(self.fx, markets=(replace(self.fx.markets[0], status="suspended"),))
        self.auth.local_batch(BOOK, Batch("TipsportSK", "prematch-cdp", "initial", 2, "delta",
                                         self.t, Health(True, "connected"), after=1, fixtures=(closed,)))
        self.assertIsNone(self.auth.store.find_fixture("TipsportSK", "1"))
        self.assertFalse(self.put([self.frame], 2))

    def test_template_lost_during_verify_cannot_confirm_old_prices(self):
        self.auth.catalogue(BOOK, self.fx)
        self.assertTrue(self.put([self.frame]))
        self.t += .1
        req = RefreshRequest("TipsportSK", "1", market_ids=("2",), selection_ids=("11",),
                             force_fresh=True, deadline_ms=200)
        done = []
        job = threading.Thread(target=lambda: done.append(self.auth.refresh(req)))
        job.start()
        self.addCleanup(job.join, 1)
        self.assertTrue(self.auth.pending.wait(1))
        ticket = self.lease()["verify"]
        self.assertTrue(self.permit(self.owner))
        self.auth.local_batch(BOOK, Batch("TipsportSK", "prematch-cdp", "new", 1, "snapshot",
                                          self.t, Health(True, "connected")))
        self.t += .1
        fx = fixture(self.t)
        frame = self.project(fx, fx.markets[0])
        self.put([frame], 2, ticket["id"])
        job.join(1)
        self.assertFalse(done[0].ok)

    def test_suspended_or_conflicting_template_never_reopens(self):
        for fx in (replace(self.fx, status="suspended"), replace(self.fx, identity_conflict=True),
                   replace(self.fx, extra={"reschedule_pending": True})):
            self.auth.catalogue(BOOK, fx)
            self.assertTrue(self.put([self.frame], self.lease()["seq"]+1))
            self.assertIsNone(self.auth.store.find_fixture("TipsportSK", "1"))
            self.t += .05
            newer = fixture(self.t)
            self.frame = self.project(newer, newer.markets[0])

    def test_cold_catalogue_uses_backstop_then_hands_back(self):
        self.assertTrue(self.put([self.frame]))
        for _ in range(7):
            self.t += .5
            self.lease()
            local = self.lease(BACK)
        self.assertTrue(local["fence"])
        self.auth.catalogue(BOOK, self.fx)
        self.t += 3.1
        self.assertTrue(self.lease()["fence"])

    def test_exact_revalidation_requires_new_paid_round(self):
        self.auth.catalogue(BOOK, self.fx)
        self.assertTrue(self.put([self.frame]))
        self.t += .1
        req = RefreshRequest("TipsportSK", "1", market_ids=("2",), selection_ids=("11",), force_fresh=True)
        done = []
        job = threading.Thread(target=lambda: done.append(self.auth.refresh(req)))
        job.start()
        self.addCleanup(job.join, 5)
        self.assertTrue(self.auth.pending.wait(1))
        ticket = self.lease()["verify"]
        self.assertNotIn("local-only", json.dumps(ticket))
        self.assertEqual(ticket["selections"], [self.frame["cells"][0]["id"]])
        self.assertFalse(self.put([self.frame], 2, ticket["id"]))
        self.assertTrue(self.permit(self.owner))
        self.t += .2
        fx = fixture(self.t)
        frame = self.project(fx, fx.markets[0])
        self.assertTrue(self.put([frame], 2, ticket["id"]))
        job.join(1)
        self.assertTrue(done[0].ok)
        self.assertEqual(done[0].markets["2"]["selection_confirmed_at"], {"11": self.t})


class Transport(Harness):
    def setUp(self):
        super().setUp()
        from surebet import coop
        self.channel = coop.Channel(secrets.token_bytes(32), clock=lambda: self.t)
        self.hello = {"book": BOOK, "instance": "f"*32, "lag_ms": 0, "ceiling": 10, "status": "ready"}

    def test_request_response_authentication_and_replay(self):
        raw = self.channel.request("lease", self.hello)
        exchange = lambda b: self.channel.receive(b, self.auth)
        reply = exchange(raw)
        self.assertTrue(self.channel.reply(raw, reply)["fence"])
        for bad in (raw, raw[:-1], bytes(32) + raw[32:], b"x"*131073):
            with self.assertRaises(ValueError):
                exchange(bad)
        new = self.channel.request("lease", self.hello)
        with self.assertRaises(ValueError):
            self.channel.reply(new, reply)
        self.t += 5
        with self.assertRaises(ValueError):
            exchange(new)

    def test_no_unknown_fields_even_outbound(self):
        for bad in (dict(self.hello, comment="local-only"), dict(self.hello, book="local-only"),
                    dict(self.hello, instance="local-only")):
            with self.assertRaises(ValueError):
                self.channel.request("lease", bad)
        with self.assertRaises(ValueError):
            self.channel.request("admin", {})

    def test_private_address_without_pinned_tunnel_is_insufficient(self):
        from surebet.coop.protocol import client
        with self.assertRaises(ValueError):
            client("10.0.0.1", "10.0.0.2", 12345, self.channel)

    def test_framed_roundtrip_and_closed_network(self):
        from surebet.coop.protocol import exchange, handle, overlay
        for pair in (("0.0.0.0", "127.0.0.1"), ("127.0.0.1", "127.0.0.1"),
                     ("example.invalid", "0.0.0.0"), ("192.0.2.1", "192.0.2.2")):
            with self.assertRaises(ValueError):
                overlay(*pair)
        a, b = socket.socketpair()
        with a, b:
            thread = threading.Thread(target=handle, args=(a, self.channel, self.auth))
            thread.start()
            raw = self.channel.request("lease", self.hello)
            reply = exchange(b, raw)
            self.assertTrue(self.channel.reply(raw, reply)["fence"])
            thread.join(1)
            self.assertFalse(thread.is_alive())


class Native(Harness):
    def test_one_paid_request_no_redirect_or_unmarked_native(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from surebet.coop.protocol import server
        from surebet.coop.worker import admit
        from surebet.coop import Worker
        requests = []

        class Redirect(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                self.send_response(302 if self.path == "/one" else 200)
                self.send_header("Location", "/two")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args):
                pass

        worker = Worker(BOOK, self.cap.get, lambda op, body: self.auth.call(MAC, op, body),
                        None, clock=lambda: self.t)
        worker.heartbeat()
        path = str(self.root / "perm")
        sock = server(path, lambda conn: admit(conn, {BOOK: worker}))
        http = HTTPServer(("127.0.0.1", 0), Redirect)
        for srv in (sock, http):
            self.addCleanup(srv.server_close)
            thread = threading.Thread(target=srv.serve_forever)
            thread.start()
            self.addCleanup(thread.join)
            self.addCleanup(srv.shutdown)

        def client():
            return PoliteHTTP(f"http://127.0.0.1:{http.server_port}", {}, name=BOOK,
                              rate_wait=lambda *a: None, timeout=1)

        with patch.dict(os.environ, {"SUREBET_COOP_SOCKET": path}, clear=True):
            self.assertFalse(client().get("/two").ok)
            os.environ["SUREBET_NATIVE_STOP_FILE"] = str(self.root / "stop")
            self.t += .2
            self.assertFalse(client().get("/one").ok)
        self.assertEqual(requests, ["/one"])
        self.assertTrue((self.root / "stop").is_file())

    def test_disabled_parity_and_missing_socket_veto(self):
        requests = []
        from http.server import BaseHTTPRequestHandler, HTTPServer

        class FixtureHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), FixtureHandler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

        def client():
            return PoliteHTTP(f"http://127.0.0.1:{server.server_port}", {}, name="tipsport",
                              rate_wait=lambda *a: None, timeout=1)

        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(client().get("/normal").ok)
            os.environ["SUREBET_COOP_SOCKET"] = ""
            self.assertFalse(client().get("/forbidden").ok)
            os.environ["SUREBET_COOP_SOCKET"] = str(self.root / "absent")
            self.assertFalse(client().get("/forbidden").ok)
        self.assertEqual(requests, ["/normal"])


class Integration(Harness):
    def setUp(self):
        super().setUp()
        from surebet import coop
        self.coop = coop

    def test_local_guard_and_central_veto(self):
        from surebet.coop.worker import Gate
        data = {"schema": "surebet-bookmakers-config/1",
                "bookmakers": {BOOK: {"enabled": True, "desired_max_rps": 5}}}
        config = self.root / "central"
        approval, sites, denied, stop = (self.root / f for f in ("approved", "sites", "denied", "stop"))
        config.write_text(json.dumps(data))
        sites.write_text(json.dumps({"version": 1, "sites": {}}))
        denied.write_text("{}")
        gate = Gate(config, approval, sites, denied, {BOOK: stop})
        self.assertIsNone(gate(BOOK))
        approval.touch()
        self.assertEqual(gate(BOOK), 5.)
        data["bookmakers"][BOOK]["revalidation"] = {"enabled": False}
        config.write_text(json.dumps(data))
        self.assertFalse(gate.can_refresh(BOOK))
        self.assertEqual(gate(BOOK), 5.)
        for path, content in ((denied, '{"tipsport":{}}'), (sites, "[]"),
                              (sites, '{"version":1,"sites":{"tipsport":{"state":"denied"}}}'),
                              (config, "{}"), (config, json.dumps({**data, "bookmakers": {}}))):
            before = path.read_text()
            path.write_text(content)
            self.assertIsNone(gate(BOOK))
            path.write_text(before)
        stop.touch()
        self.assertIsNone(gate(BOOK))
        self.assertTrue(stop.exists())

    def test_live_socket_to_local_producer_to_authenticated_ingest(self):
        from surebet.coop.protocol import local_permit, server
        from surebet.coop.worker import admit, Producer
        clock = lambda: self.t
        channel = self.coop.Channel(secrets.token_bytes(32), clock)

        def rpc(op, body):
            raw = channel.request(op, body)
            return channel.reply(raw, channel.receive(raw, self.auth))

        upstream = OddsStore(clock=clock)
        key = secrets.token_hex(32)
        def revalidate(req):
            if not worker.permit():
                raise ValueError("unpaid")
            self.t += .1
            upstream.apply(Batch("TipsportSK", "prematch-cdp", "initial", 2, "delta", self.t,
                                 Health(True, "connected"), after=1, fixtures=(fixture(self.t),)))
            markets, _, _ = extract_market_confirmations(upstream.find_fixture(req.bookmaker, req.fixture_id),
                                                          market_ids=req.market_ids, selection_ids=req.selection_ids)
            return RefreshResult(req.request_id, None, req.bookmaker, req.fixture_id, STATUS_REFRESHED,
                                 markets=markets,
                                 matched_requested_markets=True, matched_requested_selections=True)

        http = wire.serve(upstream, port=0, token=key, refresh=revalidate)
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        producer = Producer(BOOK, http.server_port, "prematch-cdp", key)
        self.addCleanup(producer.close)
        worker = self.coop.Worker(BOOK, self.cap.get, rpc, producer, clock=clock)
        path = str(self.root / "p")
        # macOS UNIX paths are short. The test process already has an isolated cwd.
        if len(path.encode()) >= 104:
            path = str(Path.cwd() / "p")
        sock = server(path, lambda conn: admit(conn, {BOOK: worker}))
        self.addCleanup(Path(path).unlink, missing_ok=True)
        self.addCleanup(sock.server_close)
        thread = threading.Thread(target=sock.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(sock.shutdown)
        self.assertFalse(local_permit(path, BOOK))
        worker.heartbeat()
        self.assertTrue(local_permit(path, BOOK))
        self.assertFalse(local_permit(path, BOOK))
        self.t += .5
        fx = fixture(self.t)
        self.auth.catalogue(BOOK, fx)
        upstream.apply(Batch("TipsportSK", "prematch-cdp", "initial", 1, "snapshot", self.t,
                             Health(True, "connected"), fixtures=(fx,)))
        self.assertEqual(worker.pump(), 1)
        actual = self.auth.store.find_fixture("TipsportSK", "1")
        self.assertEqual(actual.markets[0].selections[0].price, 2.1)
        self.assertEqual(worker.pump(), 0)
        self.t += .1
        req = RefreshRequest("TipsportSK", "1", market_ids=("2",), selection_ids=("12",),
                             force_fresh=True, deadline_ms=1000)
        done = []
        job = threading.Thread(target=lambda: done.append(self.auth.refresh(req)))
        job.start()
        self.addCleanup(job.join, 2)
        self.assertTrue(self.auth.pending.wait(.5))
        worker.heartbeat()
        self.assertEqual(worker.pump(), 1)
        job.join(1)
        self.assertTrue(done[0].ok)
        self.assertEqual(done[0].markets["2"]["selection_confirmed_at"], {"12": self.t})
        self.cap.clear()
        self.assertFalse(local_permit(path, BOOK))
        worker.heartbeat()
        self.cap[BOOK] = 10
        self.t += 4
        self.assertFalse(self.lease(BACK)["fence"])

    def test_cli_stays_off(self):
        from surebet.coop.__main__ import main
        self.assertEqual(main([]), 0)
        conf = self.root / "empty"
        conf.write_text('{"enabled":false}')
        self.assertEqual(main([str(conf)]), 0)
        conf.write_text('{"enabled":true}')
        self.assertNotEqual(main([str(conf)]), 0)

    def test_disallowed_producer_health_halts_failover(self):
        class Suspended:
            def changes(producer):
                return Batch("TipsportSK", "prematch-cdp", "initial", 1, "snapshot", self.t,
                             Health(False, "unusable", ("blocked",)))

        worker = self.coop.Worker(BOOK, self.cap.get, lambda op, body: self.auth.call(MAC, op, body),
                                  Suspended(), clock=lambda: self.t)
        worker.heartbeat()
        self.assertEqual(worker.pump(), 0)
        self.assertFalse(worker.permit())
        self.t += 5
        self.assertFalse(self.lease(BACK)["fence"])

    def test_remote_removal_is_ordered_and_does_not_renew_other_prices(self):
        channel = self.coop.Channel(secrets.token_bytes(32), lambda: self.t)
        sent = []

        def rpc(op, body):
            raw = channel.request(op, body)
            sent.append((op, body))
            return channel.reply(raw, channel.receive(raw, self.auth))

        class Producer:
            def changes(producer):
                return batches.pop(0)

        worker = self.coop.Worker(BOOK, self.cap.get, rpc, Producer(), clock=lambda: self.t)
        worker.heartbeat()
        self.assertTrue(worker.permit())
        self.t += .1
        fx, other = fixture(self.t), replace(fixture(self.t), id="local-only")
        for item in (fx, other):
            self.auth.catalogue(BOOK, item)
        batches = [Batch("TipsportSK", "prematch-cdp", "a", 1, "snapshot", self.t,
                         Health(True, "connected"), fixtures=(fx, other))]
        self.assertEqual(worker.pump(), 2)
        self.t += 2
        worker.heartbeat()
        batches.append(Batch("TipsportSK", "prematch-cdp", "a", 2, "delta", self.t,
                             Health(True, "connected"), after=1, removed=("local-only",)))
        self.assertEqual(worker.pump(), 0)
        self.assertIsNone(self.auth.store.find_fixture("TipsportSK", "local-only"))
        self.assertIsNotNone(self.auth.store.find_fixture("TipsportSK", "1"))
        self.assertNotIn("local-only", json.dumps(sent))
        self.assertFalse(rpc(*sent[-1])["ok"])
        self.t += 1
        self.assertIsNone(self.auth.store.find_fixture("TipsportSK", "1"))


if __name__ == "__main__":
    unittest.main()
