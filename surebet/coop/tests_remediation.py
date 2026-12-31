"""Offline regressions for the two local PREMATCH views."""
import errno
import json
import os
import socket
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ..ingestion import wire
from ..ingestion.contract import Batch, Health, selection_stamp
from ..ingestion.refresh import RefreshRequest
from ..ingestion.store import OddsStore
from .authority import Authority, BACKSTOP, Mirror
from .markets import project
from .protocol import Channel
from .tests import BOOK, MAC, Harness, fixture
from .tests_pair import Loopback
from .worker import Gate, Worker


class OperationalBoundaries(Harness):
    def test_tcp_listener_rebind_after_server_closes_first(self):
        from . import protocol
        # Exercise only the TCP base on ephemeral loopback. No VPN setup or
        # mock of address validation, interface pinning or peer restrictions.
        listener = protocol._TCPServer
        with listener(("127.0.0.1", 0), None) as first:
            address = first.server_address
            with socket.create_connection(address, timeout=1) as client:
                conn, _ = first.get_request()
                with conn:
                    conn.shutdown(socket.SHUT_WR)
                    self.assertEqual(client.recv(1), b"")
                client.shutdown(socket.SHUT_WR)
            with self.assertRaises(OSError):
                listener(address, None)
        with listener(address, None) as restarted:
            self.assertTrue(restarted.allow_reuse_address)
            self.assertFalse(restarted.allow_reuse_port)

    def test_clock_jump_is_visible_once_and_remains_closed(self):
        tick = self.t
        self.auth = Authority(self.root, self.cap.get, clock=lambda: self.t, monotonic=lambda: tick)
        self.t += 22
        tick += 22
        lease = self.lease()
        self.assertTrue(self.permit(lease))
        self.t += .3
        with self.assertLogs("surebet.coop.authority", level="WARNING") as log:
            self.assertFalse(self.permit(lease))
            self.assertFalse(self.lease()["fence"])
            self.assertFalse(self.lease(BACKSTOP)["fence"])
        self.assertEqual([r.getMessage() for r in log.records], ["coop: clock_drift"])
        self.assertFalse((self.root / (BOOK + ".stop")).exists())

    def test_failed_ticket_cannot_starve_the_next_or_be_retried(self):
        fx = fixture(self.t)
        row = project(fx, fx.markets[0])
        self.auth.catalogue(BOOK, fx)
        attempts = []

        def changes():
            return Batch("TipsportSK", "prematch", "a", 1, "snapshot", self.t,
                         Health(True, "connected"), fixtures=(fx,))

        def refresh(ticket, *_):
            attempts.append(ticket["id"])
            return None

        worker = Worker(BOOK, self.cap.get, lambda op, body: self.auth.call(MAC, op, body),
                        SimpleNamespace(changes=changes, refresh=refresh), clock=lambda: self.t)
        worker.heartbeat()
        self.assertTrue(worker.permit())
        self.assertEqual(worker.pump(), 1)
        for key in ("1"*32, "2"*32):
            ticket = dict(id=key, fixture=row["fixture"], market=row["market"],
                          selections=[row["cells"][0]["id"]], deadline=self.t + 5)
            self.assertTrue(self.auth.call(MAC, "verify", dict(book=BOOK, ticket=ticket,
                                                              fence=worker.lease["fence"]))["ok"])
        for _ in range(5):
            self.t += .25
            worker.heartbeat()
            worker.pump()
        self.assertEqual(attempts, ["1"*32, "2"*32])
        self.assertEqual(self.auth._lanes[BOOK].paid, 1)
        self.assertFalse(worker.lease.get("verify"))


class ClockBoundary(Harness):
    def setUp(self):
        super().setUp()
        self.skew, self.delay = .2, .007
        self.client_time = lambda: self.t + self.skew
        self.sender = Channel(bytes(32), self.client_time)
        self.receiver = Channel(bytes(32), lambda: self.t)
        self.mirror = Mirror(self.cap.get, self.link, clock=self.client_time)

    def link(self, op, body):
        raw = self.sender.request(op, body)
        self.t += self.delay
        reply = self.receiver.receive(raw, self.auth)
        self.t += self.delay
        return self.sender.reply(raw, reply)

    def roundtrip(self):
        def changes():
            return Batch("TipsportSK", "prematch-cdp", "initial", 1, "snapshot", self.client_time(),
                         Health(True, "connected"), fixtures=(fx,))
        self.auth.catalogue(BOOK, fixture(self.t - 1))
        worker = Worker(BOOK, self.cap.get, self.link, SimpleNamespace(changes=changes),
                        authority=self.mirror, clock=self.client_time)
        worker.heartbeat()
        self.assertLessEqual(worker.lease["until"], self.auth._lanes[BOOK].until + self.skew)
        self.assertTrue(worker.permit())
        fx = fixture(self.client_time())
        self.assertEqual(worker.pump(), 1)
        received = self.auth.store.find_fixture("TipsportSK", "1")
        self.assertLessEqual(received.confirmed_at, fx.confirmed_at - self.skew + 1e-10)
        self.assertAlmostEqual(received.confirmed_at, self.auth._lanes[BOOK].first_send)
        self.mirror.sync(BOOK)
        local = self.mirror.store.find_fixture("TipsportSK", "1")
        self.assertEqual(selection_stamp(local.markets[0].selections[0]), fx.confirmed_at)
        self.assertLessEqual(self.mirror._lanes[BOOK].until, self.auth._lanes[BOOK].data_until + self.skew)
        self.t += 3.
        self.assertFalse(worker.permit())
        self.assertIsNone(self.mirror.store.find_fixture("TipsportSK", "1"))

    def test_primary_ahead(self):
        self.roundtrip()

    def test_primary_behind(self):
        self.skew = -.2
        self.roundtrip()

    def test_pre_admission_row_does_not_discard_valid_neighbour(self):
        def changes():
            return Batch("TipsportSK", "prematch-cdp", "initial", 1, "snapshot", self.client_time(),
                         Health(True, "connected"), fixtures=(old, fresh))
        worker = Worker(BOOK, self.cap.get, self.link, SimpleNamespace(changes=changes),
                        clock=self.client_time)
        worker.heartbeat()
        old = fixture(self.client_time())
        self.t += .2
        self.assertTrue(worker.permit())
        fresh = replace(fixture(self.client_time()), id="2")
        self.auth.catalogue(BOOK, replace(fixture(self.t - 1), id="2"))
        self.assertEqual(worker.pump(), 1)
        self.assertIsNotNone(self.auth.store.find_fixture("TipsportSK", "2"))

    def test_reverse_backstop_skew_never_extends_data_or_cell_life(self):
        from ..ingestion.store import _confirmation_current
        self.skew = -.2
        lease = self.lease(BACKSTOP)
        self.assertTrue(self.permit(lease, BACKSTOP))
        fx = fixture(self.t)
        self.mirror.catalogue(BOOK, fixture(self.client_time() - 1))
        row = dict(project(fx, fx.markets[0]), ttl=.1)
        self.assertTrue(self.auth.call(BACKSTOP, "ingest", dict(book=BOOK, fence=lease["fence"],
                            seq=1, ticket=None, rows=[row]))["ok"])
        self.mirror.sync(BOOK)
        stored = self.mirror.store.find_fixture("TipsportSK", "1")
        self.assertLessEqual(stored.confirmed_at, fx.confirmed_at + self.skew)
        self.assertLessEqual(self.mirror._lanes[BOOK].until, lease["until"] + self.skew)
        self.assertTrue(_confirmation_current(stored, self.client_time()))
        self.t += .1
        self.assertFalse(_confirmation_current(stored, self.client_time()))
        self.mirror = Mirror(self.cap.get, self.link, clock=self.client_time)
        self.mirror.catalogue(BOOK, fixture(self.client_time() - 1))
        self.mirror.sync(BOOK)
        self.assertIsNone(self.mirror.store.find_fixture("TipsportSK", "1"))

    def test_invalid_clock_or_missing_permit_must_fail(self):
        self.skew = .7
        with self.assertRaises(ValueError):
            self.mirror.sync(BOOK)
        self.skew = .1
        self.delay = .27
        with self.assertRaises(ValueError):
            self.mirror.sync(BOOK)
        self.delay = .005
        lease = self.link("lease", dict(book=BOOK, instance="a"*32, status="ready", lag_ms=0, ceiling=10))
        fx = fixture(self.client_time())
        body = dict(book=BOOK, fence=lease["fence"], seq=1, ticket=None, rows=[project(fx, fx.markets[0])])
        with self.assertRaises(ValueError):
            self.link("ingest", body)
        self.assertTrue(self.link("permit", dict(book=BOOK, fence=lease["fence"]))["ok"])
        with self.assertRaises(ValueError):
            self.link("ingest", body)
        self.assertEqual(self.auth._lanes[BOOK].seq, 0)


class Standby(Harness):
    def native(self):
        from ..bookmakers.fortuna.adapter import _PriorityFortunaHTTP
        from ..fortuna.prematch import PrematchConfig, PrematchEngine
        env = {"SUREBET_COOP_SOCKET": str(self.root / "perm"),
               "SUREBET_NATIVE_STOP_FILE": str(self.root / "native-stop")}
        with patch.dict(os.environ, env, clear=True):
            http = _PriorityFortunaHTTP(base="", clock=lambda: self.t, min_interval=0.,
                                        rate_wait=lambda *a: None)
        self.addCleanup(http.session.close)
        engine = PrematchEngine(http, PrematchConfig(workers=1), clock=lambda: self.t)
        self.addCleanup(engine.close)
        return engine

    def start(self, digit):
        from ..ingestion.transport.http import PaidStart
        return PaidStart(digit*32, "fortuna", BACKSTOP, "b"*32, "f"*32, "collect", None, self.t, self.t)

    def test_native_standby_does_not_spoil_discovery_or_pay(self):
        from ..ingestion.transport.http import Result
        engine = self.native()
        http = engine.http

        def refuse(*args, **kwargs):
            self.t += .25  # a pre-fix retry must reach the bounded test deadline
            return False

        with patch("surebet.coop.protocol.local_permit", side_effect=refuse) as permit, \
                patch.object(http, "_send") as send:
            report = engine.run_cycle(self.t + .5, until_idle=False)
            send.assert_not_called()
            self.assertEqual(report["stopped"], "standby")
            self.assertFalse(report["paused"])
            self.assertEqual(permit.call_count, 1)
            self.assertEqual(http.total, 0)
            self.assertFalse(http.paused())
            self.assertIsNone(engine._sports_attempt_at)
            self.assertEqual(report["structure"]["failures"], 0)
            self.assertFalse(engine._inflight_structure)
            self.assertEqual(http._active, 0)
        # Discovery is still due on the very next turn.
        with patch("surebet.coop.protocol.local_permit", side_effect=[self.start("a"), True]) as permit, \
                patch.object(http, "_send", return_value=Result(True, 200, [], started_at=self.t,
                                                                 finished_at=self.t)) as send:
            engine.run_cycle(self.t + 1)
            send.assert_called_once()
            self.assertEqual([call.kwargs["op"] for call in permit.call_args_list], ["begin", "valid"])

    def test_native_market_standby_and_late_handoff(self):
        from ..fortuna.prematch import _Task
        from ..ingestion.transport.http import Result
        engine = self.native()
        for kind in ("detail", "overview"):
            task = _Task(kind, fixtures=("1",))
            with patch.object(engine, "_take_tasks", side_effect=[[task], []]), \
                    patch.object(engine.http, "_send") as send:
                report = engine.run_cycle(self.t + 1)
                send.assert_not_called()
                self.assertEqual(report["stopped"], "standby")
                self.assertEqual(report["markets"]["failed"], 0)
                self.assertFalse(engine._inflight_fx)
        with patch("surebet.coop.protocol.local_permit", side_effect=[self.start("b"), False]), \
                patch.object(engine.http, "_send", return_value=Result(True, 200, [], started_at=self.t,
                                                                       finished_at=self.t)):
            report = engine.run_cycle(self.t + 1)
            self.assertEqual(report["stopped"], "standby")
            self.assertIsNone(engine._sports_attempt_at)
            self.assertEqual(engine.http.total, 1)

    def test_native_wait_separates_standby_from_transport_pause(self):
        from ..bookmakers.fortuna.adapter import FortunaAdapter, PAUSED_PAUSE_SEC
        engine = self.native()
        adapter = FortunaAdapter(engine, threads=False, clock=lambda: self.t)
        for outcome, expected in (("standby", .5), ("paused", PAUSED_PAUSE_SEC)):
            with patch.object(engine, "run_cycle", side_effect=[{"stopped": outcome}, {"stopped": "closed"}]), \
                    patch.object(adapter._stop, "wait", return_value=True) as wait:
                adapter._prematch_loop()
                wait.assert_called_once_with(expected)
        engine.http._pause(1800, "HTTP 503")
        report = engine.run_cycle(self.t + .5)
        self.assertEqual(report["stopped"], "paused")
        self.assertGreaterEqual(engine.http.paused_until, self.t + 1800)

    def test_unix_preflight_is_never_permission_to_send(self):
        from .protocol import local_permit, server
        from .worker import admit
        worker = Worker(BOOK, self.cap.get, lambda op, body: self.auth.call(MAC, op, body),
                        None, clock=lambda: self.t)
        path = str(self.root / "perm")
        svc = server(path, lambda conn: admit(conn, {BOOK: worker}))
        self.addCleanup(svc.server_close)
        job = threading.Thread(target=svc.serve_forever)
        job.start()
        self.addCleanup(job.join)
        self.addCleanup(svc.shutdown)
        self.assertFalse(local_permit(path, BOOK, op="ready"))
        worker.heartbeat()
        self.assertTrue(local_permit(path, BOOK, op="ready"))
        self.assertEqual(self.auth._lanes[BOOK].paid, 0)
        self.assertTrue(local_permit(path, BOOK))
        self.assertTrue(local_permit(path, BOOK, op="ready"))
        self.assertFalse(local_permit(path, BOOK))
        self.t += 4
        self.assertFalse(local_permit(path, BOOK, op="ready"))
        self.assertEqual(self.auth._lanes[BOOK].paid, 1)


class GateBoundary(Harness):
    def setUp(self):
        super().setUp()
        self.config, self.guard, self.sites, self.denials, self.stop = (
            self.root / k for k in ("config", "guard", "sites", "denials", "native"))
        self.guard.touch()
        self.config.write_text(json.dumps({"schema": "surebet-bookmakers-config/1",
                                           "bookmakers": {BOOK: {"enabled": True, "desired_max_rps": 5}}}))
        self.sites.write_text('{"version":1,"sites":{}}')
        self.denials.write_text("{}")
        self.gate = Gate(self.config, self.guard, self.sites, self.denials, {BOOK: self.stop})
        self.worker = Worker(BOOK, self.gate, lambda op, body: self.auth.call(MAC, op, body),
                             None, clock=lambda: self.t)
        self.worker.heartbeat()
        self.assertTrue(self.worker.permit())

    def test_missing_peer_approval_blocks_takeover_without_access_stop(self):
        self.guard.unlink()
        self.worker.heartbeat()
        self.assertFalse(self.worker.permit())
        self.assertFalse((self.root / (BOOK + ".stop")).exists())
        self.t += 4
        self.assertFalse(self.lease(BACKSTOP)["fence"])
        self.guard.touch()
        self.t += 4
        self.worker.heartbeat()
        self.assertTrue(self.worker.permit())

    def test_remote_disabled_or_uncertain_holds_both_until_valid_policy(self):
        for path, data in ((self.config, self.config.read_text().replace("true", "false")),
                           (self.sites, '{"version":1,"sites":{"tipsport":{"state":"disabled"}}}'),
                           (self.denials, "[]"), (self.sites, "{")):
            original = path.read_text()
            path.write_text(data)
            self.worker.heartbeat()
            self.assertFalse(self.worker.permit())
            self.t += 4
            self.assertFalse(self.lease(BACKSTOP)["fence"])
            self.assertFalse((self.root / (BOOK + ".stop")).exists())
            self.auth = self.reset()
            self.t += 22
            self.assertFalse(self.lease(BACKSTOP)["fence"])
            path.write_text(original)
            self.worker.heartbeat()
            self.assertTrue(self.worker.permit())

    def test_denial_wins_over_concurrent_missing_approval_or_bad_config(self):
        self.guard.unlink()
        self.config.write_text("{")
        self.denials.write_text('{"tipsport":{}}')
        self.worker.heartbeat()
        self.assertTrue((self.root / (BOOK + ".stop")).exists())
        self.denials.write_text("{}")
        self.auth = self.reset()
        self.t += 22
        self.assertFalse(self.lease(BACKSTOP)["fence"])

    def test_authority_observing_denial_between_heartbeats_latches_stop(self):
        self.auth = Authority(self.root, self.gate, clock=lambda: self.t, monotonic=lambda: self.t)
        self.t += 22
        lease = self.lease()
        self.assertTrue(self.permit(lease))
        self.denials.write_text('{"tipsport":{}}')
        self.assertFalse(self.permit(lease))
        self.denials.write_text("{}")
        self.t += 4
        self.assertFalse(self.lease(BACKSTOP)["fence"])
        self.assertTrue((self.root / (BOOK + ".stop")).exists())

    def test_stop_retry_after_single_authority_loses_one_denial_signal(self):
        lease = self.worker.lease
        self.t += .5
        with patch.object(Path, "touch", side_effect=OSError(errno.ENOSPC, "full")):
            self.assertFalse(self.lease(BACKSTOP, status="stop")["fence"])
            self.assertFalse(self.permit(lease))
        self.t += 4
        self.assertFalse(self.lease()["fence"])
        self.assertTrue((self.root / (BOOK + ".stop")).is_file())
        self.auth = self.reset()
        self.t += 22
        self.assertFalse(self.lease(BACKSTOP)["fence"])

    def test_authority_approval_loss_blocks_both_without_permanent_access_stop(self):
        self.auth = Authority(self.root, self.gate, clock=lambda: self.t, monotonic=lambda: self.t)
        self.worker = Worker(BOOK, self.gate, lambda op, body: self.auth.call(MAC, op, body),
                             None, clock=lambda: self.t)
        back = Worker(BOOK, self.gate, lambda op, body: self.auth.call(BACKSTOP, op, body),
                      None, clock=lambda: self.t)
        self.t += 22
        self.worker.heartbeat()
        self.assertTrue(self.worker.permit())
        self.guard.unlink()
        back.heartbeat()
        self.worker.heartbeat()
        self.t += 4
        self.assertFalse(self.lease()["fence"])
        self.assertFalse(self.lease(BACKSTOP)["fence"])
        self.assertFalse((self.root / (BOOK + ".stop")).exists())
        self.guard.touch()
        back.heartbeat()
        self.t += 4
        self.worker.heartbeat()
        self.assertTrue(self.worker.permit())


class ProducerHealth(Harness):
    def exported(self, name, health):
        store = OddsStore(clock=lambda: self.t)
        store.apply(Batch(name, "prematch", "a", 1, "snapshot", self.t, health))
        return store.changes(name, "prematch", coop_health=True).health

    def test_gateway_lifecycle_never_grants_or_permanently_stops_nike(self):
        from ..cdp_gateway.gateway import Gateway, STALE_LIFECYCLE_PHASES
        gateway = SimpleNamespace(states=SimpleNamespace(generation=lambda _name: 1))
        for phase in STALE_LIFECYCLE_PHASES:
            site = SimpleNamespace(collector_state_gen=1, collector_state={"nike_lifecycle": phase})
            state, detail = Gateway._strict_health(gateway, "nike", site, self.t)
            health = Health(False, state, (f"{state}: {detail}",))
            expected = "backoff" if phase == "paused" else "stale"
            self.assertEqual(self.exported("Nike", health), Health(False, expected, (), health.ttl))
            denied = replace(health, reasons=(*health.reasons, "HTTP 403"))
            self.assertEqual(self.exported("Nike", denied).state, "stopped")
        self.assertEqual(self.exported("Nike", Health(False, "paused")).state, "stopped")
        unexpected = Health(False, "paused", ("paused: nike_lifecycle paused: unknown",))
        self.assertEqual(self.exported("Nike", unexpected).state, "stopped")

    def fortuna(self, opt_in=True):
        from ..bookmakers.fortuna.adapter import FortunaAdapter
        from ..ingestion.transport.http import PoliteHTTP
        env = {"SUREBET_COOP_SOCKET": str(self.root / "socket")} if opt_in else {}
        with patch.dict(os.environ, env, clear=True):
            http = PoliteHTTP("", {}, "fortuna", clock=lambda: self.t)
        adapter = FortunaAdapter(SimpleNamespace(http=http), threads=False, clock=lambda: self.t)
        adapter.start()
        self.addCleanup(adapter.stop)
        return adapter, http

    def test_fortuna_recoverable_discovery_and_real_terminal_are_distinct(self):
        adapter, http = self.fortuna()
        error = {"state": "ERROR", "http": {"terminal": False}}
        self.assertEqual(self.exported("Fortuna", adapter._prematch_health(error)).state, "stale")
        http._pause(30, "HTTP 503")
        health = adapter._prematch_health({"state": "PAUSED"})
        self.assertEqual(self.exported("Fortuna", health).state, "backoff")
        self.assertFalse(health.usable)
        http._terminal = True
        self.assertEqual(self.exported("Fortuna", adapter._prematch_health(error)).state, "stopped")
        # Engine status may have been collected just before the pause expired.
        released, _ = self.fortuna()
        paused = {"state": "PAUSED", "http": {"terminal": False, "pause_reason": "HTTP 503"}}
        self.assertEqual(self.exported("Fortuna", released._prematch_health(paused)).state, "backoff")
        paused["http"]["pause_reason"] = "HTTP 403"
        self.assertEqual(self.exported("Fortuna", released._prematch_health(paused)).state, "stopped")
        paused["http"]["pause_reason"] = "HTTP 503, HTTP 403"
        self.assertEqual(self.exported("Fortuna", released._prematch_health(paused)).state, "stopped")
        other, normal = self.fortuna(False)
        self.assertEqual(other._prematch_health(error).state, "error")
        normal._pause(30, "HTTP 503")
        self.assertEqual(other._prematch_health(error).state, "paused")

    def test_native_503_and_consecutive_failures_are_bounded_backoffs(self):
        adapter, http = self.fortuna()
        response = SimpleNamespace(status_code=503, headers={"Retry-After": "7200"})
        result = http._handle(response, "sports", self.t, "discovery", False, (0., None))
        self.assertFalse(result.ok)
        self.assertGreaterEqual(http.paused_until, self.t + 7200)
        self.assertEqual(self.exported("Fortuna", adapter._prematch_health({"state": "PAUSED"})).state,
                         "backoff")
        self.assertEqual(http.pause_reason, "HTTP 503")
        adapter, http = self.fortuna()
        http._fails = 4
        http._handle(SimpleNamespace(status_code=500, headers={}), "sports", self.t, "discovery", False, (0., None))
        self.assertTrue(http.paused())
        self.assertEqual(self.exported("Fortuna", adapter._prematch_health({"state": "PAUSED"})).state,
                         "backoff")

    def test_backoff_blocks_failover_and_waits_for_explicit_healthy_export(self):
        health = Health(False, "backoff")

        def changes():
            return Batch("Fortuna", "prematch", "a", 1, "snapshot", self.t, health)

        self.cap["fortuna"] = 5.
        def start():
            return Worker("fortuna", self.cap.get, lambda op, body: self.auth.call(MAC, op, body),
                          SimpleNamespace(changes=changes,
                                          coop_info=lambda: (200, wire.coop_info("FortunaSK"))),
                          clock=lambda: self.t, monotonic=lambda: self.t, state=self.root)
        worker = start()
        worker.heartbeat()
        self.assertIsNotNone(worker.begin(None))
        worker.pump()
        self.assertIsNone(worker.begin(None))
        self.t += 35
        worker = start()
        worker.heartbeat()
        self.assertIsNone(worker.begin(None))
        self.assertFalse(self.lease(BACKSTOP, "fortuna")["fence"])
        self.assertFalse((self.root / "fortuna.stop").exists())
        health = Health(True, "connected")
        worker.pump()
        worker.heartbeat()
        self.assertIsNotNone(worker.begin(None))


class ReverseJournal(Harness):
    def setUp(self):
        super().setUp()
        self.owner = self.lease()
        self.assertTrue(self.permit(self.owner))
        self.mirror = Mirror(self.cap.get, lambda op, body: self.auth.call(MAC, op, body),
                             clock=lambda: self.t)
        self.seq = 0

    def upload(self, *fixtures, ticket=None):
        self.seq += 1
        rows = [project(fx, m) for fx in fixtures for m in fx.markets]
        self.assertTrue(self.auth.call(MAC, "ingest", {
            "book": BOOK, "fence": self.owner["fence"], "seq": self.seq,
            "ticket": ticket, "rows": rows})["ok"])

    def current(self, fid="1"):
        return self.mirror.store.find_fixture("TipsportSK", fid)

    def test_pull_overtaken_by_local_batch_keeps_unrelated_markets(self):
        first = fixture(self.t)
        other = replace(first, id="other")
        sibling = replace(first.markets[0], id="3")
        first = replace(first, markets=(*first.markets, sibling))
        for fx in (first, other):
            self.mirror.catalogue(BOOK, fx)
        self.upload(first)
        self.mirror.sync(BOOK)
        self.t += .2
        self.upload(fixture(self.t), other)
        pull = self.mirror.call

        def overtaken(op, body):
            page = pull(op, body)
            self.t += .2
            new = replace(fixture(self.t), markets=(*fixture(self.t).markets, sibling))
            self.mirror.local_batch(BOOK, Batch("TipsportSK", "prematch", "a", 2, "delta", self.t,
                                               Health(True, "connected"), after=1, fixtures=(new,)))
            return page

        with patch.object(self.mirror, "call", overtaken):
            self.mirror.sync(BOOK)
        self.assertEqual([m.id for m in self.current().markets], ["3"])
        self.assertIsNotNone(self.current("other"))
        self.upload(fixture(self.t))
        self.mirror.sync(BOOK)
        self.assertEqual(self.current().confirmed_at, self.t)

    def test_failed_apply_and_disconnect_refetch_contiguous_history(self):
        fx = fixture(self.t)
        self.mirror.catalogue(BOOK, fx)
        self.upload(fx)
        with patch.object(self.mirror.feed, "ingest", return_value=False), self.assertRaises(ValueError):
            self.mirror.sync(BOOK)
        self.assertIsNone(self.current())
        self.mirror.sync(BOOK)
        self.assertIsNotNone(self.current())
        with patch.object(self.mirror, "call", side_effect=ConnectionError), self.assertRaises(ConnectionError):
            self.mirror.sync(BOOK)
        self.assertIsNone(self.current())
        self.mirror.sync(BOOK)
        self.assertIsNotNone(self.current())

    def queued(self, selection):
        req = RefreshRequest("TipsportSK", "1", market_ids=("2",), selection_ids=(selection,),
                             force_fresh=True, deadline_ms=1000)
        result = []
        job = threading.Thread(target=lambda: result.append(self.mirror.refresh(req)))
        job.start()
        self.addCleanup(job.join, 2)
        self.assertTrue(self.auth.pending.wait(.5))
        return job, result

    def test_two_tickets_then_bulk_return_only_own_exact_stamps(self):
        fx = fixture(self.t)
        self.mirror.catalogue(BOOK, fx)
        self.upload(fx)
        jobs = [self.queued("11")]
        # Both checks must be waiting before either proof can be pulled.
        queued = threading.Event()
        call = self.mirror.call

        def signal(op, body):
            reply = call(op, body)
            if op == "verify":
                queued.set()
            return reply

        with patch.object(self.mirror, "call", signal):
            jobs.append(self.queued("12"))
            self.assertTrue(queued.wait(.5))
        for _ in jobs:
            ticket = self.lease()["verify"]
            self.t += .25
            self.assertTrue(self.permit(self.owner))
            self.upload(fixture(self.t), ticket=ticket["id"])
        self.t += .25
        self.upload(fixture(self.t))
        self.mirror.sync(BOOK)
        for (job, result), expected in zip(jobs, ({"11": 1022.25}, {"12": 1022.5})):
            job.join(1.5)
            self.assertTrue(result[0].ok)
            self.assertEqual(result[0].markets["2"]["selection_confirmed_at"], expected)
        self.assertEqual(self.current().confirmed_at, 1022.75)

    def test_bulk_price_change_cannot_claim_ticket_confirmation(self):
        fx = fixture(self.t)
        self.mirror.catalogue(BOOK, fx)
        self.upload(fx)
        job, result = self.queued("11")
        ticket = self.lease()["verify"]
        self.t += .25
        self.assertTrue(self.permit(self.owner))
        self.upload(fixture(self.t), ticket=ticket["id"])
        self.t += .25
        fx = fixture(self.t)
        market, = fx.markets
        self.upload(replace(fx, markets=(replace(market, selections=tuple(
            replace(s, price=2.2) for s in market.selections)),)))
        self.mirror.sync(BOOK)
        job.join(.5)
        self.assertFalse(job.is_alive())
        self.assertFalse(result[0].ok)


class NativeEvidence(Loopback):
    def test_stake_requires_each_returned_outcome_and_rejects_mixed_stamps(self):
        from ..bookmakers.stake.tests import AB, DETAIL_AT, CaptureSource, _item, _mk_rows

        def capture(offsets, enabled=True):
            item = _item(detail=True, fid=AB)
            raw = next(f for f in item["data"]["fx"] if str(f["id"]) == AB)
            for _, _, m in _mk_rows(raw):
                for i, outcome in enumerate(m.get("outcomes") or ()):
                    if offsets and offsets[i % len(offsets)] is not None:
                        outcome["coop_observed_at"] = item["started_at"] + offsets[i % len(offsets)]
            env = {"SUREBET_COOP_SOCKET": str(self.root / "perm")} if enabled else {}
            with patch.dict(os.environ, env, clear=True):
                src = CaptureSource(clock=lambda: DETAIL_AT)
            self.assertIsNone(src.accept(item))
            fx = next(f for f in src.collect()[0].fixtures if f.id == AB)
            m = next(m for m in fx.markets if m.semantics and m.status == "open"
                     and len(m.selections) >= 2 and all(s.offered for s in m.selections))
            return fx, m, item["started_at"]

        fx, m, _ = capture((0,), False)
        self.assertTrue(all(selection_stamp(s) is None for s in m.selections))
        for offsets in ((), (0, None), (0, .1), (0, -1), (0, float("nan"))):
            fx, m, _ = capture(offsets)
            self.assertIsNone(selection_stamp(m.selections[1]))
            with self.assertRaises(ValueError):
                project(fx, m)
        fx, m, at = capture((0,))
        self.assertEqual({selection_stamp(s) for s in m.selections}, {at})
        self.assertEqual({c["at"] for c in project(fx, m)["cells"]}, {at})

    def test_stake_untrusted_time_does_not_change_default_mapping(self):
        from ..bookmakers.stake.tests import AB, _full_rows, _mk_rows, mapping

        raw = _full_rows(AB)
        for _, _, m in _mk_rows(raw):
            for outcome in m.get("outcomes") or ():
                outcome["coop_observed_at"] = 100
        for enabled, at, seen in ((False, 100, 101), (True, None, 101), (True, 100, None),
                                  (True, float("nan"), 101), (True, 100, 99)):
            markets = mapping.fixture_markets(AB, "soccer", raw, confirmed_at=at, observed_at=seen,
                                              transport="cdp", max_age=300., cooperative=enabled)
            self.assertTrue(markets)
            self.assertTrue(all(selection_stamp(s) is None for m in markets for s in m.selections))

    def test_header_delta_without_any_receipts_does_not_republish(self):
        upstream = OddsStore(clock=lambda: self.t)
        producer = self.endpoint(BOOK, upstream, "prematch")
        worker = Worker(BOOK, self.cap.get, lambda op, body: self.auth.call(BACKSTOP, op, body),
                        producer, authority=self.auth, clock=lambda: self.t)
        worker.heartbeat()
        self.assertTrue(worker.permit())
        first = fixture(self.t)
        upstream.apply(Batch("TipsportSK", "prematch", "a", 1, "snapshot", self.t,
                             Health(True, "connected"), fixtures=(first,)))
        self.assertEqual(worker.pump(), 1)
        self.t += .5
        upstream.apply(Batch("TipsportSK", "prematch", "a", 2, "delta", self.t,
                             Health(True, "connected"), after=1, confirmed=(("1", self.t),)))
        self.assertEqual(worker.pump(), 0)
        stored = self.auth.store.find_fixture("TipsportSK", "1")
        self.assertEqual(stored.markets[0].confirmed_at, first.confirmed_at)

    def test_tipos_full_pass_unchanged_receipts_and_forced_c4_through_wire(self):
        """Exact native receipts cross the wire to a Scanner. Native coop/3 stays closed: it may read, never publish."""
        from ..bookmakers.tipos.tests import CAPTURE_AT, Clock, FakeClient, adapter_for
        from ..ingestion.registry import infos
        from ..ingestion.runtime import Runner

        clock = Clock(CAPTURE_AT)
        cap = {"tipos": 5.}.get
        auth = Authority(self.root, cap, clock=clock, monotonic=clock)
        clock.t += 22
        client = FakeClient(("31",), clock, live=None)
        adapter = adapter_for(client, clock, live_sec=0)
        self.addCleanup(adapter.stop)
        upstream = OddsStore(clock=clock)
        runner = Runner(adapter, upstream)

        def verify(req):
            clock.t += .01
            return runner.refresh(req)

        producer = self.endpoint("tipos", upstream, "prematch", verify)
        ops = []

        def call(op, body):
            ops.append(op)
            return auth.call(BACKSTOP, op, body)

        worker = Worker("tipos", cap, call, producer, authority=auth, clock=clock, monotonic=clock)
        # The real export does not attest native v3 support, so no lease, start or read can happen.
        self.assertFalse(worker._compatible())
        worker.heartbeat()
        self.assertIsNone(worker.lease["fence"])
        self.assertIsNone(worker.begin(None))
        self.assertEqual(worker.pump(), 0)
        self.assertFalse(producer.cursor)
        self.assertFalse(client.calls)
        # Even an attested producer with a paid start has no native projection.
        producer.coop_info = lambda: (200, wire.coop_info("Tipos"))
        worker.heartbeat()
        self.assertFalse(worker.permit(), "a counter-only permit is not a native start")
        self.assertIsNotNone(worker.begin(None))
        lane = auth._lanes["tipos"]

        def closed():
            self.assertEqual(worker.pump(), 0)
            self.assertFalse(auth.store.sources("Tipos", clock()))
            self.assertNotIn("ingest", ops)
            self.assertNotIn("bind", ops)
            self.assertEqual(lane.data_until, 0)

        adapter.cycle()
        runner.pump()
        closed()
        fx, m = next((f, m) for f in upstream.sources("Tipos", clock())[0].fixtures
                     if f.start and f.start > clock() and f.complete and not f.identity_conflict
                     for m in f.markets if m.semantics and m.status == "open" and m.selections
                     and all(s.offered for s in m.selections))
        sid = m.selections[0].id
        self.assertIsNone(m.confirmed_at)

        def local():
            current = producer._native.entry_fixture("Tipos", "prematch", fx.id)
            return next(x for x in current.markets if x.id == m.id)

        self.assertEqual({selection_stamp(s) for s in local().selections}, {clock()})
        clock.t += .25
        worker.heartbeat()
        self.assertIsNotNone(worker.begin(None))
        adapter.cycle()
        runner.pump()
        delta = upstream.changes("Tipos", "prematch", **producer.cursor)
        self.assertFalse(delta.fixtures)
        self.assertTrue(delta.selection_confirmed)
        closed()
        self.assertEqual({selection_stamp(s) for s in local().selections}, {clock()})
        clock.t += .25
        req = RefreshRequest("Tipos", fx.id, market_ids=(m.id,), selection_ids=(sid,),
                             force_fresh=True, deadline_ms=2500)
        paid, calls = lane.paid, len(client.calls)
        refused = auth.refresh(req)
        self.assertEqual(refused.status, "source_unavailable")
        self.assertFalse(refused.ok or refused.markets)
        self.assertFalse(auth.pending.is_set())
        self.assertEqual((lane.paid, len(client.calls)), (paid, calls))
        reader = Runner(wire.RemoteAdapter(infos()["tipos"], producer.url, clock=clock,
                                           token=producer.headers[wire.TOKEN_HEADER]), OddsStore(clock=clock))
        self.addCleanup(reader.stop)
        reader.pump()
        out = reader.refresh(req)
        self.assertEqual(out.status, "refreshed", out.error)
        self.assertGreater(len(client.calls), calls)
        self.assertTrue(out.receipt.targets(req))
        self.assertEqual(out.markets[m.id]["selection_confirmed_at"], {sid: clock()})
        self.assertEqual(out.markets[m.id]["prices"], {sid: m.selections[0].price})
        self.assertEqual(out.receipt.at, clock())
        self.assertIsNone(out.binding)
        closed()
        # A targeted response can still claim completeness after omitting
        # the requested market. Nothing else in this detail can fulfil C4.
        partial, _ = client.event(fx.id)
        from ..bookmakers.tipos import api
        (_, event), = api.walk(partial["Event"]["EventTree"])
        removed = 0
        for group in event["GameGroups"]:
            for game in group["Games"]:
                old = game["Details"]
                game["Details"] = [d for d in old if str(d["ID"]) != m.id]
                removed += len(old) - len(game["Details"])
        self.assertGreater(removed, 0)
        client.details[fx.id] = partial
        clock.t += .25
        calls = len(client.calls)
        out = reader.refresh(req)
        self.assertGreater(len(client.calls), calls)
        self.assertFalse(out.ok)
        self.assertNotIn(m.id, out.markets)
        current = reader.store.find_fixture("Tipos", fx.id)
        self.assertFalse(current and any(market.id == m.id for market in current.markets))
        closed()

    def test_complete_market_needs_all_matching_native_cell_receipts(self):
        fx = replace(fixture(self.t), observed_at=self.t)
        m = replace(fx.markets[0], confirmed_at=None)
        self.assertEqual(project(fx, m)["at"], self.t)
        for bad in (replace(fx, complete="false"), replace(fx, complete=1), replace(fx, live=0),
                    replace(fx, live=None), replace(fx, declared_markets=2)):
            with self.subTest(complete=bad.complete, live=bad.live, declared=bad.declared_markets):
                with self.assertRaises(ValueError):
                    project(bad, m)
        for bad in (replace(fx, complete=False), replace(fx, extra={"header_only_confirm": True}),
                    replace(fx, confirmed_at=self.t + 1), replace(fx, observed_at=self.t - 1)):
            with self.assertRaises(ValueError):
                project(bad, m)
        with self.assertRaises(ValueError):
            project(fx, replace(m, selections=(m.selections[0], replace(m.selections[1], extra={}))))
