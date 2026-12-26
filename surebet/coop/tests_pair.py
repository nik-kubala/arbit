"""Two independent PREMATCH producers and consumers; all HTTP stays on loopback."""
import secrets
from dataclasses import replace

from ..ingestion import wire
from ..ingestion.contract import Batch, Health
from ..ingestion.store import APPLIED, OddsStore
from . import Authority, Worker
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
