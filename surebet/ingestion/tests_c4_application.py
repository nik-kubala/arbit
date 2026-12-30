"""C4: an independent Tm receipt must not stand in for the requested T1 detail."""
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from json import dumps, loads
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import patch

import requests

from .. import config, main, publication
from ..bookmakers.tipos.adapter import TiposAdapter, _PrematchHTTP
from ..bookmakers.tipos.tests import Clock, _tree
from ..identity import exact_name
from ..inspector.arb import ArbSearch, Lane
from ..inspector.fleet import PROTOCOL, Fleet
from ..inspector.hub import Endpoint, Hub, enabled_from_config
from ..inspector.revalidator import ArbRevalidator
from ..match_store import MatchStore, evidence_snapshot
from ..publication_tests import NOW, START, _case, _duo
from . import bridge, contract as c, registry, runtime, wire
from .refresh import NativeReceipt, RefreshCoordinator, RefreshRequest, RefreshResult, call_adapter_refresh, native_status
from .registry import infos
from .store import OddsStore
from .transport.http import PaidStart, Result

T0, TM, T1 = NOW - 20, NOW + .1, NOW + .2
PATH = ({"Id": 2}, {"Id": "atp-1", "Name": "ATP"})
REQUEST = RefreshRequest("Tipos", "1", market_ids=("31",), selection_ids=("11",), force_fresh=True)


def event(change="same"):
    home = {"TipID": 11, "Name": "1", "Rate": 1.5 if change in ("cut", "missing") else 2.1,
            "State": 3 if change == "suspend" else 0}
    away = {"TipID": 12, "Name": "2", "Rate": 1.8}
    detail = {"ID": 32 if change == "missing" else 31,
              "OddsList": [away] if change == "remove" else [home, away]}
    game = {"ID": 2, "Name": "Víťaz zápasu", "Details": [detail]}
    return {"Id": 1, "Name": "Alpha One - Alpha Two", "Date": {"Value": int(START * 1000)},
            "GameGroups": [{"Games": [game]}]}


class Race:
    def __init__(self, change="same", *, fail=False, interleave=True):
        self.clock = Clock(NOW)
        self.change, self.fail, self.interleave = change, fail, interleave
        self.calls = 0
        self.adapter = TiposAdapter(self, live_sec=0, clock=self.clock, threads=False)
        self.collect = self.adapter.collect
        self.adapter._passes, self.adapter._pass_at = 1, NOW
        self.store = OddsStore(self.clock, identity_index=True)
        self.runner = runtime.Runner(self.adapter, self.store)
        self.put(T0)
        self.runner.pump()
        self.fx = self.store.find_fixture("Tipos", "1")
        assert self.fx.confirmed_at == T0

    def put(self, at, change="same"):
        with self.adapter._lock:
            self.adapter._put_prematch("1", "2", PATH, event(change), at, req_started=at - .25,
                                       authoritative=True, transport="rest:events")

    def event(self, fid):
        assert fid == "1"
        self.calls += 1
        if self.interleave:
            self.clock.t = TM
            self.put(TM)
            self.runner.pump()
            assert self.store.find_fixture("Tipos", fid).confirmed_at == TM
        self.clock.t = T1
        if self.fail:
            self.adapter.collect = self.broken
        return {"Event": {"EventTree": _tree([(PATH, event(self.change))])}}, T1

    @staticmethod
    def broken():
        raise ValueError("injected collect failure")

    def pair(self):
        other = _duo()["BetaSK"]
        at = NOW - 1
        m = replace(other.markets[0], name="Víťaz zápasu", type_id="367", confirmed_at=at, observed_at=at,
                    selections=tuple(replace(s, extra={"confirmed_at": at}) for s in other.markets[0].selections))
        other = replace(other, complete=True, confirmed_at=at, observed_at=at, markets=(m,))
        b = c.Batch("NikeSK", "prematch", "beta", 1, "snapshot", NOW, c.Health(True, "ok"), fixtures=(other,))
        assert self.store.apply(b).status == "applied"
        return {"Tipos": self.fx, "NikeSK": other}


class Loopback:
    """Only transport is synthetic. Use the real C4 producer, deltas and wire decoders."""
    drop = False
    fault = None

    def __init__(self, race):
        self.race = race

    def post(self, url, *, json, **kw):
        if url.endswith("boost"):
            return SimpleNamespace(close=lambda: None)
        req = RefreshRequest.from_json(json)
        assert req.bookmaker == self.race.adapter.info.bookmaker
        with patch.dict(runtime._RUNNERS, {self.race.adapter.info.key: self.race.runner}, clear=True):
            res = runtime.refresh_local(req)
        response = requests.Response()
        response.status_code = 200
        response._content = dumps(res.to_json()).encode()
        return response

    def get(self, url, *, params, **kw):
        if self.drop and url.endswith("changes"):
            raise requests.Timeout()
        code, data = wire.respond(self.race.store, wire.PREFIX + url.split("/")[-1], params)
        assert code == 200
        return SimpleNamespace(status_code=200, json=lambda: data, content=dumps(data).encode(),
                               raise_for_status=lambda: None)

    def reader(self):
        adapter = wire.RemoteAdapter(self.race.adapter.info, "offline", clock=self.race.clock, http=self)
        adapter.boost = lambda ids: None
        runner = runtime.Runner(adapter, OddsStore(self.race.clock, identity_index=True))
        runner.pump()
        return runner


def offered(fx, sid="11"):
    return fx is not None and fx.status == c.OPEN and any(
        m.id == "31" and m.status == c.OPEN and any(s.id == sid and s.offered and s.price == 2.1
                                                   for s in m.selections) for m in fx.markets)


class PaidSource(unittest.TestCase):
    """Local only: real native queues and adapters, synthetic authority and provider."""
    ticket = "d"*32

    def setUp(self):
        self.starts, self.completed, self.missed = [], [], []
        self.env = {"SUREBET_COOP_SOCKET": "/offline", "SUREBET_NATIVE_STOP_FILE": "offline.stop"}
        self.enterContext(patch("surebet.coop.protocol.local_permit", side_effect=self.permit))

    def permit(self, path, book, *, op, ticket=None, fence=None, paid=None):
        if op == "valid":
            if paid is not None:
                (self.completed if paid.outcome == "ok" else self.missed).append(paid)
            return fence == "f"*32
        self.assertEqual(op, "begin")
        start = PaidStart(f"{len(self.starts)+1:032x}", book, "proxmox2", "b"*32, "f"*32,
                          "collect" if ticket is None else "verify", ticket, self.clock(), self.clock())
        self.starts.append(start)
        return start

    def bound(self, runner, req, ticket):
        import inspect
        self.assertIn("ticket", inspect.signature(runner.refresh).parameters, "no local dispatch context")
        return runner.refresh(req, ticket=ticket)

    def check_detail(self, req, result):
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.status, "refreshed")
        self.assertIs(result.binding.request, req)
        self.assertIs(result.binding.receipt, result.receipt)
        self.assertIs(result.binding.paid, self.completed[-1])
        self.assertIs(result.binding.paid.start, self.starts[-1])
        self.assertEqual(result.binding.paid.start.ticket, self.ticket)
        self.assertEqual(result.receipt.at, result.binding.paid.finished_at)
        body = dumps(result.to_json())
        self.assertNotIn(self.ticket, body)
        self.assertNotIn(self.starts[-1].id, body)
        restored = RefreshResult.from_json(loads(body))
        self.assertIsNone(restored.binding)
        self.assertEqual(restored.receipt.scope, result.receipt.scope)

    def fortuna(self):
        from ..bookmakers.fortuna.adapter import _PriorityFortunaHTTP
        self.clock, fake, engine, runner, req = Application.fortuna(self)
        fake.clock, fake.tick = self.clock, .03125
        with patch.dict(os.environ, self.env, clear=True):
            engine.http = _PriorityFortunaHTTP(engine.http.base, min_interval=0., session=fake, clock=self.clock,
                                               rate_wait=lambda *a: None)
        return fake, engine, runner, req

    def test_fortuna_detail(self):
        _, _, runner, req = self.fortuna()
        result = self.bound(runner, req, self.ticket)
        self.check_detail(req, result)
        self.assertTrue(result.receipt.scope.complete)
        self.assertEqual(len(self.starts), 1)

    def test_fortuna_404_overview_has_its_own_paid_start(self):
        fake, _, runner, req = self.fortuna()
        fake.overview[req.fixture_id] = fake.detail.pop(req.fixture_id)
        result = self.bound(runner, req, self.ticket)
        self.check_detail(req, result)
        self.assertEqual([s.ticket for s in self.starts], [self.ticket, self.ticket])
        self.assertEqual(len(self.completed), 1)
        self.assertEqual([p.start for p in self.missed], self.starts[:1])
        self.assertFalse(result.receipt.scope.complete)

    def tipos(self, *, retry=False):
        from ..bookmakers.tipos import api
        race = Race(interleave=False)
        self.clock = race.clock
        with patch.dict(os.environ, self.env, clear=True):
            http = _PrematchHTTP("offline", {}, "tipos", min_interval=0., clock=self.clock,
                                 session=SimpleNamespace(headers={}))
        client = race.adapter.client = api.TiposClient(http)
        self.enterContext(patch("surebet.bookmakers.tipos.adapter.RateLimiter.wait", lambda *a: None))
        self.enterContext(patch.object(client, "_token", return_value=object()))
        self.sent = []

        def send(send, endpoint, started, *args, **kwargs):
            self.sent.append(endpoint)
            self.clock.t += .03125
            code = api.SESSION_EXPIRED if retry and len(self.sent) == 1 else api.SUCCESS
            return Result(True, 200, {"Result": code}, started_at=started, finished_at=self.clock(),
                          payload_hash=f"{len(self.sent):064x}")

        def decoded(data, kind):
            tree = _tree([(PATH, event())])
            if kind == "Events":
                return {"EventTree": tree, "UnpaginatedEventCount": 1}, 1
            return {"Event": {"EventTree": tree}}, 1

        self.enterContext(patch.object(http, "_send", side_effect=send))
        self.enterContext(patch.object(api, "decode_with_size", side_effect=decoded))
        return race, http

    def test_tipos_retry_uses_only_the_decoded_response(self):
        race, _ = self.tipos(retry=True)
        result = self.bound(race.runner, REQUEST, self.ticket)
        self.check_detail(REQUEST, result)
        self.assertEqual(self.sent, ["event", "event"])
        self.assertEqual([s.ticket for s in self.starts], [self.ticket, self.ticket])
        self.assertEqual(len(self.completed), 2)

    def check_collection(self, runner, req, *, compact):
        req = replace(req, force_fresh=False)
        self.assertTrue(hasattr(runner, "collection_evidence"), "ordinary collection lost its original evidence")
        self.assertIsNone(runner.collection_evidence(req))
        batch, = runner.adapter.collect()
        self.assertTrue(batch.health.usable)
        self.assertEqual(bool(batch.selection_confirmed and not batch.fixtures), compact)
        observation, = batch.observations
        self.assertIs(observation.paid, self.completed[-1])
        self.assertIsNone(observation.paid.start.ticket)
        self.assertEqual(observation.paid.start.purpose, "collect")
        self.assertTrue(observation.receipt.scope.complete)
        self.assertNotIn(observation.paid.start.id, dumps(c.to_json(batch)))
        self.assertFalse(hasattr(replace(batch), "observations"))
        with patch.object(runner.adapter, "collect", return_value=[batch]):
            runner.pump()
        hit = runner.collection_evidence(req)
        self.assertIsNotNone(hit)
        self.assertIs(hit.observation, observation)
        self.assertEqual(hit.read.cursor, (batch.epoch, batch.seq))
        self.assertEqual(hit.receipt.at, self.completed[-1].finished_at)
        self.assertEqual([x[:2] for x in hit.receipt.cells], [(req.market_ids[0], req.selection_ids[0])])
        self.assertIs(hit.receipt.scope, observation.receipt.scope)
        runner.pump()
        self.assertIs(runner.collection_evidence(req).observation, observation)
        self.assertIsNone(runner.collection_evidence(replace(req, selection_ids=("absent",))))
        self.assertIsNone(runner.collection_evidence(replace(req, force_fresh=True)))
        self.assertEqual(len(self.starts), 1)
        self.clock.t += 16
        self.assertIsNone(runner.collection_evidence(req))

    def test_tipos_ordinary_page_to_compact_receipt(self):
        race, _ = self.tipos()
        self.assertTrue(race.adapter._fetch_sport_pages("2", [2], deferred=[]))
        self.assertEqual(self.sent, ["events"])
        self.check_collection(race.runner, REQUEST, compact=True)

    def test_resync_cannot_reattach_the_previous_collection_to_a_new_snapshot(self):
        race, _ = self.tipos()
        req = replace(REQUEST, force_fresh=False)
        self.assertTrue(race.adapter._fetch_sport_pages("2", [2], deferred=[]))
        race.runner.pump()
        self.assertIsNotNone(race.runner.collection_evidence(req))
        race.adapter.resync("prematch")
        race.runner.pump()
        self.assertIsNone(race.runner.collection_evidence(req))
        self.assertEqual(self.sent, ["events"])

    def test_late_tipos_follower_needs_a_distinct_send(self):
        race, http = self.tipos()
        sent, release = threading.Event(), threading.Event()
        send = http._send

        def held(*args, **kwargs):
            result = send(*args, **kwargs)
            if len(self.sent) == 1:
                sent.set()
                self.assertTrue(release.wait(2))
            return result

        with patch.object(http, "_send", held), ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.bound, race.runner, REQUEST, self.ticket)
            try:
                self.assertTrue(sent.wait(1))
                self.clock.t += .25
                later = self.bound(race.runner, replace(REQUEST, request_id="later"), "e"*32)
            finally:
                release.set()
            old = first.result()
        self.assertFalse(old.ok or old.binding)
        self.assertTrue(later.ok, later.error)
        self.assertIs(later.binding.paid.start, self.starts[1])
        self.assertEqual([s.ticket for s in self.starts], [self.ticket, "e"*32])
        self.assertEqual(self.sent, ["event", "event"])

    def test_fortuna_ordinary_detail_to_fixture(self):
        _, engine, runner, req = self.fortuna()
        outcomes = engine._fetch_detail(req.fixture_id)
        self.assertEqual(engine._apply_outcomes(outcomes)[0], 1)
        self.check_collection(runner, req, compact=False)

    def test_unpaid_or_undelivered_batch_cannot_create_collection_evidence(self):
        race, _ = self.tipos()
        req = replace(REQUEST, force_fresh=False)
        self.assertTrue(hasattr(race.runner, "collection_evidence"))
        self.assertTrue(race.adapter._fetch_sport_pages("2", [2], deferred=[]))
        batch, = race.collect()
        self.assertTrue(batch.observations)
        for fault in ("stripped", "missing", "stale"):
            with self.subTest(fault=fault):
                if fault == "stripped":
                    batches = [replace(batch)]
                elif fault == "missing":
                    batches = []
                else:
                    batches = [batch]  # duplicate after the stripped batch was applied
                with patch.object(race.adapter, "collect", return_value=batches):
                    race.runner.pump()
                self.assertIsNone(race.runner.collection_evidence(req))
        self.assertEqual(self.sent, ["events"])

    def test_tipos_waiter_does_not_inherit_owner_grant(self):
        race, http = self.tipos()
        ready, release = threading.Event(), threading.Event()
        fetch = race.adapter.client.event

        def hold(*args, **kwargs):
            ready.set()
            self.assertTrue(release.wait(2))
            return fetch(*args, **kwargs)

        with patch.object(race.adapter.client, "event", hold), ThreadPoolExecutor(2) as pool:
            owner = pool.submit(self.bound, race.runner, REQUEST, self.ticket)
            try:
                if not ready.wait(.5):
                    owner.result()
                    self.fail("owner did not dispatch")
                follower = pool.submit(self.bound, race.runner, replace(REQUEST, request_id="other"), "e"*32)
                with http._turn:
                    self.assertTrue(http._turn.wait_for(lambda: http._stats["joined"] == 1, 1))
            finally:
                release.set()
            first, second = owner.result(), follower.result()
        self.check_detail(REQUEST, first)
        self.assertFalse(second.ok or second.markets or second.binding)
        self.assertEqual(self.sent, ["event"])

    def test_no_downgrade_to_legacy_or_unpaid_response(self):
        race = Race(interleave=False)
        result = self.bound(race.runner, REQUEST, self.ticket)
        self.assertFalse(result.ok or result.markets or result.binding)
        self.assertEqual(race.calls, 0)
        race, http = self.tipos()
        post = http.post
        with patch.object(http, "post", side_effect=lambda *a, **k: replace(post(*a, **k), paid=None)):
            result = self.bound(race.runner, REQUEST, self.ticket)
        self.assertEqual(self.sent, ["event"])
        self.assertFalse(result.ok or result.markets or result.binding)

    def test_worker_binds_only_the_verified_invocation(self):
        import tempfile
        from ..coop.authority import Authority, BACKSTOP, PRIMARY
        from ..coop.markets import project
        from ..coop.worker import Producer, Worker

        for fault in ("", "receipt", "binding", "request", "scope", "older", "newer", "heartbeat"):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as root:
                race, _ = self.tipos()
                self.clock.t -= 22
                cap = {"tipos": 5.}.get
                authority = Authority(Path(root), cap, clock=self.clock, monotonic=self.clock)
                self.clock.t += 21.75
                owner = dict(book="tipos", instance="b"*32, lag_ms=0, status="ready", ceiling=5.)
                fence = authority.call(BACKSTOP, "lease", owner)["fence"]
                self.assertTrue(authority.call(BACKSTOP, "permit", dict(book="tipos", fence=fence))["ok"])
                self.clock.t += .25
                race.put(NOW)
                race.runner.pump()
                fx = race.store.refresh_fixture("Tipos", "1")
                authority.catalogue("tipos", fx)
                row = project(replace(fx, confirmed_at=NOW), fx.markets[0])
                self.assertTrue(authority.call(BACKSTOP, "ingest", dict(
                    book="tipos", fence=fence, seq=1, ticket=None, rows=[row]))["ok"])
                producer = Producer.__new__(Producer)
                producer.info, producer.source, producer.cursor = infos()["tipos"], "prematch", {}
                producer.url, producer.http, producer.headers = "offline", None, {}
                producer._native = OddsStore(self.clock)
                producer.coop_info = lambda: (200, wire.coop_info("Tipos"))
                worker = Worker("tipos", cap, lambda op, body: authority.call(BACKSTOP, op, body),
                                producer, authority=authority, clock=self.clock, monotonic=self.clock)
                worker.instance = owner["instance"]
                worker.heartbeat()
                worker.catalogue.add(fx)
                seen = []

                def permit(path, book, *, op, ticket=None, fence=None, paid=None):
                    if op == "valid":
                        return worker.valid(fence, paid=paid)
                    return worker.begin(ticket)

                def dispatch(req, *, ticket=None):
                    seen.append(ticket)
                    if fault == "heartbeat":
                        worker.heartbeat()
                    out = race.runner.refresh(req, ticket=ticket)
                    if fault in ("older", "newer"):
                        # Race.put models a 250 ms request. A late reply can still predate the detail.
                        self.clock.t += .03125 if fault == "older" else .3125
                        race.put(self.clock())
                        race.runner.pump()
                        self.assertEqual(race.store.refresh_fixture("Tipos", "1").confirmed_at,
                                         out.receipt.at if fault == "older" else self.clock())
                    if fault in ("receipt", "binding"):
                        return replace(out, **{fault: None})
                    if fault == "scope":
                        return replace(out, receipt=replace(out.receipt, scope=replace(out.receipt.scope, complete=False)))
                    if fault == "request" and out.binding:
                        return replace(out, binding=replace(out.binding, request=replace(req)))
                    return out

                producer.adapter = SimpleNamespace(refresh_request=dispatch)
                with patch.object(wire, "read_changes", side_effect=lambda http, url, params, *args: (
                        race.store.changes(**params), 0)), patch("surebet.coop.protocol.local_permit", permit):
                    producer.changes()
                    self.clock.t += .25
                    ticket = dict(id=self.ticket, fixture=row["fixture"], market=row["market"],
                                  selections=[row["cells"][0]["id"]], deadline=self.clock()+2)
                    self.assertTrue(authority.call(PRIMARY, "verify", dict(
                        book="tipos", fence=worker.lease["fence"], ticket=ticket))["ok"])
                    self.clock.t += .25
                    worker.heartbeat()
                    worker.pump()
                self.assertEqual(seen, [self.ticket])
                job = authority._tickets[self.ticket]
                entry, = authority._lanes["tipos"].starts.values()
                self.assertIsNotNone(entry.completion)
                self.assertEqual(entry.binding is not None, fault in ("", "older", "heartbeat"))
                self.assertFalse(job.closed or job.proof)
                self.assertEqual(authority._lanes["tipos"].paid, 2)
                self.assertEqual(self.sent, ["event"])
            self.doCleanups()


class CollectionResync(unittest.TestCase):
    ticket, setUp, permit = PaidSource.ticket, PaidSource.setUp, PaidSource.permit
    fortuna, tipos = PaidSource.fortuna, PaidSource.tipos

    def test_fortuna_snapshot_cannot_reattach_the_previous_collection(self):
        _, engine, runner, req = self.fortuna()
        req = replace(req, force_fresh=False)
        self.assertEqual(engine._apply_outcomes(engine._fetch_detail(req.fixture_id))[0], 1)
        runner.pump()
        self.assertIsNotNone(runner.collection_evidence(req))
        runner.adapter.resync("prematch")
        runner.pump()
        self.assertIsNone(runner.collection_evidence(req))
        self.assertEqual(len(self.starts), 1)

    def test_fresh_tipos_response_after_resync_has_its_own_evidence(self):
        race, _ = self.tipos()
        req = replace(REQUEST, force_fresh=False)
        for resync_after_fetch in (False, True):
            with self.subTest(resync_after_fetch=resync_after_fetch):
                self.assertTrue(race.adapter._fetch_sport_pages("2", [2], deferred=[]))
                race.runner.pump()
                self.assertIsNotNone(race.runner.collection_evidence(req))
                self.clock.t += .25
                if not resync_after_fetch:
                    race.adapter.resync("prematch")
                    race.runner.pump()
                    self.assertIsNone(race.runner.collection_evidence(req))
                self.assertTrue(race.adapter._fetch_sport_pages("2", [2], deferred=[]))
                if resync_after_fetch:
                    race.adapter.resync("prematch")
                race.runner.pump()
                hit = race.runner.collection_evidence(req)
                self.assertIsNotNone(hit)
                self.assertIs(hit.observation.paid.start, self.starts[-1])
                self.clock.t += .25
        self.assertEqual(self.sent, ["events"] * 4)

    def test_fresh_fortuna_response_after_resync_has_its_own_evidence(self):
        _, engine, runner, req = self.fortuna()
        req = replace(req, force_fresh=False)
        for resync_after_fetch in (False, True):
            with self.subTest(resync_after_fetch=resync_after_fetch):
                self.assertEqual(engine._apply_outcomes(engine._fetch_detail(req.fixture_id))[0], 1)
                self.assertIsNotNone(engine.view(req.fixture_id).observation)
                runner.pump()
                self.assertIsNone(engine.view(req.fixture_id).observation)
                first = runner.collection_evidence(req)
                self.assertIsNotNone(first)
                self.assertIs(first.observation.paid.start, self.starts[-1])
                self.clock.t += .25
                if not resync_after_fetch:
                    runner.adapter.resync("prematch")
                    runner.pump()
                    self.assertIsNone(runner.collection_evidence(req))
                # Fresh detail with identical prices must still emit and bind its own grant.
                self.assertEqual(engine._apply_outcomes(engine._fetch_detail(req.fixture_id))[0], 1)
                if resync_after_fetch:
                    runner.adapter.resync("prematch")
                runner.pump()
                hit = runner.collection_evidence(req)
                self.assertIsNotNone(hit)
                self.assertIs(hit.observation.paid.start, self.starts[-1])
                self.assertIsNot(hit.observation.paid.start, first.observation.paid.start)
                self.assertIsNone(engine.view(req.fixture_id).observation)
                runner.adapter.resync("prematch")
                runner.pump()
                self.assertIsNone(runner.collection_evidence(req))
                self.clock.t += .25
        self.assertEqual(len(self.starts), 4)

    def test_fortuna_unusable_and_noop_batches_preserve_unbound_proof(self):
        _, engine, runner, req = self.fortuna()
        req = replace(req, force_fresh=False)
        self.assertEqual(engine._apply_outcomes(engine._fetch_detail(req.fixture_id))[0], 1)
        pending = engine.view(req.fixture_id).observation
        self.assertIsNotNone(pending)
        # Unusable batch cannot attach or consume the pending observation.
        engine.http.paused_until = self.clock() + 10
        runner.pump()
        self.assertIsNone(runner.collection_evidence(req))
        self.assertIs(engine.view(req.fixture_id).observation, pending)
        # Healthy empty/no-op delta and market_confirmed-only batch neither propagate nor consume it.
        engine.http.paused_until = 0.0
        noop, = runner.adapter.collect()
        self.assertTrue(noop.health.usable)
        self.assertEqual(noop.fixtures, ())
        self.assertEqual(noop.selection_confirmed, ())
        self.assertFalse(hasattr(noop, "observations"))
        self.assertIs(engine.view(req.fixture_id).observation, pending)
        mc_only = replace(noop, market_confirmed=((req.fixture_id, "m1", self.clock()),))
        with patch.object(runner.adapter._prematch, "build", return_value=mc_only):
            out, = runner.adapter.collect()
        self.assertFalse(hasattr(out, "observations"))
        self.assertIs(engine.view(req.fixture_id).observation, pending)
        runner.pump()
        self.assertIsNone(runner.collection_evidence(req))
        self.assertIs(engine.view(req.fixture_id).observation, pending)
        # First actual usable attachment via resync claims and releases the pending proof once.
        runner.adapter.resync("prematch")
        runner.pump()
        self.assertIsNone(engine.view(req.fixture_id).observation)
        hit = runner.collection_evidence(req)
        self.assertIsNotNone(hit)
        self.assertIs(hit.observation, pending)
        self.assertIs(hit.observation.paid.start, self.starts[-1])
        runner.pump()
        self.assertIs(runner.collection_evidence(req).observation, pending)
        runner.adapter.resync("prematch")
        runner.pump()
        self.assertIsNone(runner.collection_evidence(req))
        self.assertEqual(len(self.starts), 1)

    def test_fortuna_eviction_reappearance_and_overwrite_drop_old_proof(self):
        from ..fortuna import tests_prematch as f
        _, engine, runner, req = self.fortuna()
        req = replace(req, force_fresh=False)
        tid, fid = "ufo:tour:test-c4", req.fixture_id
        # A verify overwrite replaces the cached view and drops an uncollected collect observation.
        self.assertEqual(engine._apply_outcomes(engine._fetch_detail(fid))[0], 1)
        self.assertIsNotNone(engine.view(fid).observation)
        self.clock.t += .25
        self.assertEqual(engine._apply_outcomes(engine._fetch_detail(fid, ticket=self.ticket))[0], 1)
        self.assertIsNone(engine.view(fid).observation)
        runner.pump()
        self.assertIsNone(runner.collection_evidence(req))
        # Eviction and reappearance with identical ID/prices cannot revive an older pending proof.
        self.clock.t += .25
        self.assertEqual(engine._apply_outcomes(engine._fetch_detail(fid))[0], 1)
        self.assertIsNotNone(engine.view(fid).observation)
        self.clock.t += .25
        with engine._lock:
            self.assertTrue(engine._apply_listing(
                "matches", tid, Result(True, 200, f._matches_payload(tid, []),
                                       started_at=self.clock(), finished_at=self.clock())))
        self.assertIsNone(engine.view(fid))
        runner.pump()
        self.assertIsNone(runner.collection_evidence(req))
        self.clock.t += .25
        fx_row = f._fixture(fid, "A - B", "A", "B", int(START * 1000), tid)
        with engine._lock:
            self.assertTrue(engine._apply_listing(
                "matches", tid, Result(True, 200, f._matches_payload(tid, [fx_row]),
                                       started_at=self.clock(), finished_at=self.clock())))
        self.assertIsNone(engine.view(fid).observation)
        self.clock.t += .25
        unpaid = [replace(o, paid=None) for o in engine._fetch_detail(fid)]
        self.assertEqual(engine._apply_outcomes(unpaid)[0], 1)
        self.assertIsNone(engine.view(fid).observation)
        runner.pump()
        self.assertIsNone(runner.collection_evidence(req))
        # A genuine fresh collect after reappearance binds its own grant.
        self.clock.t += .25
        self.assertEqual(engine._apply_outcomes(engine._fetch_detail(fid))[0], 1)
        runner.pump()
        hit = runner.collection_evidence(req)
        self.assertIsNotNone(hit)
        self.assertIs(hit.observation.paid.start, self.starts[-1])
        self.assertIsNone(engine.view(fid).observation)
        self.assertEqual(len(self.starts), 5)

    def test_fortuna_observation_slot_concurrent_claim_and_replacement_lifetime(self):
        from ..bookmakers.fortuna.adapter import FortunaAdapter
        _, engine, runner, req = self.fortuna()
        req = replace(req, force_fresh=False)
        self.assertEqual(engine._apply_outcomes(engine._fetch_detail(req.fixture_id))[0], 1)
        view = engine.view(req.fixture_id)
        obs = view.observation
        self.assertIsNotNone(obs)
        before_hash = hash(view)
        barrier = threading.Barrier(8)

        def claim():
            barrier.wait(timeout=2)
            return view.claim_observation()

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: claim(), range(8)))
        winners = [r for r in results if r is not None]
        self.assertEqual(len(winners), 1)
        self.assertIs(winners[0], obs)
        self.assertIsNone(view.observation)
        self.assertIsNone(view._observation._observation)
        self.assertEqual(hash(view), before_hash)
        self.assertEqual(view, replace(view, _observation=None))

        # Newer capture gets an independent slot; claiming an old view snapshot cannot affect it.
        self.clock.t += .25
        self.assertEqual(engine._apply_outcomes(engine._fetch_detail(req.fixture_id))[0], 1)
        old_view = engine.view(req.fixture_id)
        old_obs = old_view.observation
        self.assertIsNotNone(old_obs)
        self.clock.t += .25
        self.assertEqual(engine._apply_outcomes(engine._fetch_detail(req.fixture_id))[0], 1)
        new_view = engine.view(req.fixture_id)
        self.assertIsNot(old_view, new_view)
        self.assertIsNot(old_view._observation, new_view._observation)
        self.assertIs(old_view.claim_observation(), old_obs)
        self.assertIsNone(old_view.observation)
        self.assertIsNotNone(new_view.observation)
        runner.pump()
        self.assertIsNone(new_view.observation)
        hit = runner.collection_evidence(req)
        self.assertIsNotNone(hit)
        self.assertIs(hit.observation.paid.start, self.starts[-1])

        # Concurrent collect() across two adapters reading the same cached view delivers at most once.
        self.clock.t += .25
        self.assertEqual(engine._apply_outcomes(engine._fetch_detail(req.fixture_id))[0], 1)
        shared_obs = engine.view(req.fixture_id).observation
        self.assertIsNotNone(shared_obs)
        peer = FortunaAdapter(engine, clock=self.clock, threads=False)
        peer.start()
        self.addCleanup(peer.stop)
        gate = threading.Barrier(2)

        def collect(adapter):
            gate.wait(timeout=2)
            batch, = adapter.collect()
            return batch

        with ThreadPoolExecutor(max_workers=2) as pool:
            b1, b2 = list(pool.map(collect, (runner.adapter, peer)))
        attached = [b.observations for b in (b1, b2) if hasattr(b, "observations")]
        self.assertEqual(attached, [(shared_obs,)])
        self.assertIsNone(engine.view(req.fixture_id).observation)
        self.assertEqual(len(self.starts), 4)


class EsportIdentity(unittest.TestCase):
    req = replace(REQUEST, bookmaker="FortunaSK")

    @staticmethod
    def fixture(at, extra, league="Series"):
        selections = tuple(c.Selection(sid, role, price, role=role, extra={"confirmed_at": at})
                           for sid, role, price in (("11", "home", 2.1), ("12", "away", 1.8)))
        m = c.Market("31", "Winner", selections, confirmed_at=at,
                     semantics=c.Semantics(c.WINNER, 2, scope=c.NOT_APPLICABLE))
        return c.Fixture("1", "Blue - Gold", "fixed", at, 300., (m,), sport="esports",
                         home="Blue", away="Gold", start=START, competition=league, extra=extra,
                         refs={"sportradar": "a"})

    def test_receipt_uses_bridge_title_and_only_identity_metadata(self):
        fx = self.fixture(T1, {"esport_game": "cs", "note": "opaque-test-marker"})
        proof = NativeReceipt.capture(self.req, fx, T1)
        ack = RefreshResult("r", None, self.req.bookmaker, "1", "refreshed", receipt=proof)
        body = dumps(ack.to_json())
        self.assertNotIn("opaque-test-marker", body)
        self.assertNotIn("esport_game", body)
        self.assertNotIn('"cs"', body)
        self.assertEqual(RefreshResult.from_json(loads(body)).receipt, proof)
        for extra, title in (({"game": " CS:GO "}, "cs"), ({"esport_game": "cs2", "game": "lol"}, "cs"),
                             ({"esport_game": "lol"}, "lol"), ({"game": "League of Legends"}, "lol"),
                             ({}, None), ({"esport_game": "other"}, "other")):
            with self.subTest(extra=extra):
                other = replace(fx, extra=MappingProxyType({**extra, "unrelated": object()}))
                self.assertEqual(bridge.native_event(other, self.req.bookmaker, "prematch").esport_game, title)
                self.assertEqual(NativeReceipt.capture(self.req, other, T1) == proof, title == "cs")
        league = self.fixture(T1, {}, "ESL Pro League CS2")
        self.assertEqual(NativeReceipt.capture(self.req, league, T1),
                         NativeReceipt.capture(self.req, replace(league, extra={"game": "csgo"}), T1))
        ordinary = replace(fx, sport="tennis")
        self.assertEqual(NativeReceipt.capture(self.req, ordinary, T1),
                         NativeReceipt.capture(self.req, replace(ordinary, extra={"game": "lol"}), T1))
        fx.extra["esport_game"] = "lol"
        self.assertNotEqual(proof, NativeReceipt.capture(self.req, fx, T1))

    def test_conflicting_or_malformed_external_ids_cannot_prove_their_own_price(self):
        for ids, valid in ((["a"], True), (("a",), True), (["a", "b"], False), ("a", False),
                           ([{"unrelated": "opaque-test-marker"}], False)):
            with self.subTest(ids=ids):
                fx = self.fixture(T1, {"game": "cs", "sportradar_ids": ids})
                self.assertEqual(bridge.native_event(fx, self.req.bookmaker, "prematch").identity_conflict,
                                 not valid)
                proof = NativeReceipt.capture(self.req, fx, T1)
                self.assertEqual(native_status(self.req, fx, T1, receipt=proof, cutoff=NOW),
                                 "refreshed" if valid else "error")
                if not valid:
                    self.assertEqual(native_status(self.req, fx, T1), "error")

    def test_receipt_requires_same_single_bet_availability_for_the_requested_cell(self):
        fx = self.fixture(T1, {"game": "cs"})
        m, = fx.markets
        home, away = m.selections

        def combo(s, minimum):
            return replace(s, extra={**s.extra, "min_multiple": minimum})

        for field, detail, accepted in (
            ("srl", replace(fx, extra={**fx.extra, "srl": True}), False),
            ("reschedule", replace(fx, extra={**fx.extra, "reschedule_pending": True}), False),
            ("market", replace(fx, markets=(replace(m, extra={"min_multiple": 2}),)), False),
            ("home", replace(fx, markets=(replace(m, selections=(combo(home, "2"), away)),)), False),
            ("away", replace(fx, markets=(replace(m, selections=(home, combo(away, 2))),)), True),
            ("defaults", replace(fx, extra={**fx.extra, "srl": False, "reschedule_pending": False},
                                 markets=(replace(m, extra={"min_multiple": 1},
                                                  selections=(combo(home, "1"), away)),)), True),
        ):
            with self.subTest(field=field):
                proof = NativeReceipt.capture(self.req, detail, T1)
                store = OddsStore(Clock(T1))
                batch = c.Batch(self.req.bookmaker, "prematch", "test", 1, "snapshot", T1,
                                c.Health(True, "ok"), fixtures=(fx,))
                self.assertEqual(store.apply(batch).status, "applied")
                store.await_receipt(self.req, proof)
                visible = store.refresh_fixture(self.req.bookmaker, fx.id)
                self.assertEqual(offered(visible), accepted)
                self.assertEqual(visible.markets[0].selections[1].offered, field in ("home", "defaults"))
                self.assertEqual(native_status(self.req, fx, T1, receipt=proof, cutoff=NOW),
                                 "refreshed" if accepted else "error")
                self.assertEqual(native_status(self.req, detail, T1, receipt=proof, cutoff=NOW),
                                 "refreshed" if accepted else "error")

    def test_native_waiter_must_match_its_own_original_identity(self):
        for game, external, expected in (("cs2", ["a"], True), ("lol", ["a"], False), ("cs", [], False)):
            with self.subTest(game=game, external=external):
                clock = Clock(NOW)
                coord = RefreshCoordinator(clock=clock)
                ready, release = threading.Event(), threading.Event()
                old = self.fixture(T0, {"game": game, "sportradar_ids": list(external)})
                current = self.fixture(T0, {"game": "cs", "sportradar_ids": ["a"]})

                def perform(req):
                    nonlocal current
                    ready.set()
                    self.assertTrue(release.wait(2))
                    clock.t = T1
                    current = self.fixture(T1, {"esport_game": "cs", "sportradar_ids": ["a"]})
                    return RefreshResult(req.request_id, None, req.bookmaker, req.fixture_id, "refreshed",
                                         receipt=NativeReceipt.capture(req, current, T1))

                def wait(done):
                    old.extra["game"] = "cs"
                    old.extra["sportradar_ids"][:] = ["a"]
                    release.set()
                    return done.wait(2)

                def invoke():
                    return coord.execute(replace(self.req, force_fresh=False), native=True, get_current=lambda: current,
                                         get_source_state=lambda: ("HEALTHY", True),
                                         perform_refresh=perform, wait_inflight=wait)

                with ThreadPoolExecutor(1) as pool:
                    owner = pool.submit(invoke)
                    self.assertTrue(ready.wait(2))
                    current = old
                    follower = invoke()
                    self.assertTrue(owner.result().ok)
                self.assertTrue(follower.deduplicated)
                self.assertEqual(follower.ok, expected)

    def test_fixed_raw_sport_different_title_never_proves_the_store_price(self):
        from .tests import FakeAdapter
        for path in ("local", "remote", "hub"):
            for title, mutate in (("cs2", False), ("lol", False), ("lol", True)):
                with self.subTest(path=path, title=title, mutate=mutate):
                    clock = Clock(NOW)
                    adapter = FakeAdapter(self.req.bookmaker, clock)
                    adapter.info = infos()["fortuna"]
                    store = OddsStore(clock)
                    runner = runtime.Runner(adapter, store)
                    self.addCleanup(runner.stop)
                    adapter.put(self.fixture(T0, {"game": "cs" if path == "local" else title}))
                    runner.pump()

                    def refresh(fid, *, capture, **kwargs):
                        clock.t = T1
                        if mutate:
                            # The underlying Mapping may still be shared with the adapter.
                            prior = target.entry_fixture(self.req.bookmaker, "prematch", fid)
                            prior.extra["game"] = title
                        detail = self.fixture(T1, {"esport_game": title})
                        capture(detail, T1)
                        adapter.put(replace(detail, extra={"game": "cs"}) if path == "local" and not mutate else detail)
                        return True

                    adapter.refresh = refresh
                    loop = Loopback(SimpleNamespace(adapter=adapter, clock=clock, runner=runner, store=store))
                    original = loop.get

                    def changes(url, **kwargs):
                        response = original(url, **kwargs)
                        if url.endswith("changes"):
                            data = response.json()
                            for row in data["fixtures"]:
                                row["extra"] = {"game": title if mutate and row["confirmed_at"] == T1 else "cs"}
                            response.content = dumps(data).encode()
                        return response

                    loop.get = changes
                    with patch.object(runtime, "_REFRESH_COORDINATOR", RefreshCoordinator(clock=clock)):
                        if path == "hub":
                            ep = Endpoint("offline", "fixture")
                            hub = Hub([ep], {self.req.bookmaker: adapter.info}, clock=clock, http=loop)
                            self.addCleanup(hub.close)
                            hub.poll(ep)
                            target = hub.lane(self.req.bookmaker).store
                            result = hub.refresh_market(self.req.bookmaker, "prematch", self.req)
                        else:
                            reader = runner if path == "local" else loop.reader()
                            if reader is not runner:
                                self.addCleanup(reader.stop)
                            target = reader.store
                            result = reader.refresh(self.req)
                    self.assertEqual(runner.errors, 0)
                    visible = target.refresh_fixture(self.req.bookmaker, "1")
                    self.assertEqual(visible.confirmed_at, T1)
                    self.assertTrue(visible.markets[0].selections[1].offered)
                    if title == "cs2":
                        self.assertEqual(result.status, "refreshed")
                        self.assertTrue(offered(visible))
                    else:
                        self.assertEqual(result.error, "native_receipt_not_applied")
                        self.assertFalse(result.ok or result.markets)
                        if mutate:
                            self.assertEqual(bridge.native_event(visible, self.req.bookmaker, "prematch").esport_game,
                                             "lol")
                        else:
                            self.assertFalse(offered(visible))


class HubRouting(unittest.TestCase):
    def hub(self, key, *, source="prematch", export_only=False):
        info = infos().get(key)
        book = info.bookmaker if info else key
        clock = Clock(NOW)
        store = OddsStore(clock)
        fx = EsportIdentity.fixture(NOW - 1, {"game": "cs"})
        batch = c.Batch(book, source, "routing", 1, "snapshot", NOW, c.Health(True, "ok"), fixtures=(fx,))
        self.assertEqual(store.apply(batch).status, "applied")
        http = Loopback(SimpleNamespace(store=store))
        posts = []

        def receiptless(url, *, json, **kwargs):
            req = RefreshRequest.from_json(json)
            posts.append(req.bookmaker)
            response = requests.Response()
            response.status_code = 200
            response._content = dumps(RefreshResult(req.request_id, req.candidate_id, req.bookmaker,
                                                    req.fixture_id, "refreshed").to_json()).encode()
            return response

        http.post = receiptless
        ep = Endpoint("offline", "fixture")
        with patch.object(config, "BOOKMAKERS", (key,)):
            enabled = enabled_from_config(central_only=export_only)
        hub = Hub([ep], enabled, clock=clock, http=http)
        self.addCleanup(hub.close)
        hub.poll(ep)
        lane = hub.lane(book, create=False)
        self.assertTrue(offered(lane.store.find_fixture(book, "1")))
        return hub, lane.store, posts, replace(REQUEST, bookmaker=book)

    def test_native_variants_cannot_post_or_mask_another_lane(self):
        for key in ("fortuna", "tipos", "monacobet"):
            hub, store, posts, req = self.hub(key)
            book = req.bookmaker
            for route, src, body in ((book.lower(), "prematch", book), (book.upper(), "prematch", book.upper()),
                                     (book.lower(), "live", book.lower()), (book.lower(), "prematch", book.lower()),
                                     (key, "prematch", key), (book, "prematch", key), (book, "prematch", "NikeSK"),
                                     (book, "live", book), (book, "", book)):
                with self.subTest(route=route, source=src, body=body):
                    posts.clear()
                    result = hub.refresh_market(route, src, replace(req, bookmaker=body))
                    self.assertEqual((result.ok, posts), (False, []))
                    self.assertTrue(offered(store.refresh_fixture(book, "1")))
            self.assertEqual(hub.refresh_market(book, "prematch", req).error, "missing_native_receipt")
            self.assertFalse(offered(store.refresh_fixture(book, "1")))
            self.assertTrue(store.refresh_fixture(book, "1").markets[0].selections[1].offered)

    def test_export_only_uses_registered_native_contract_and_cdp_keeps_its_own(self):
        hub, store, posts, req = self.hub("fortuna", export_only=True)
        self.assertEqual(hub.refresh_market("FortunaSK", "prematch", req).error, "missing_native_receipt")
        self.assertEqual(posts, ["FortunaSK"])
        self.assertFalse(offered(store.refresh_fixture("FortunaSK", "1")))
        hub, store, posts, req = self.hub("nike", source="prematch-cdp", export_only=True)
        self.assertTrue(hub.refresh_market("NikeSK", "prematch", req).ok)
        self.assertEqual(posts, ["NikeSK"])
        self.assertTrue(offered(store.find_fixture("NikeSK", "1")))

    def test_unknown_config_key_does_not_grant_receiptless_refresh(self):
        for export_only in (True, False):
            with self.subTest(export_only=export_only):
                hub, store, posts, req = self.hub("unregistered", export_only=export_only)
                result = hub.refresh_market(req.bookmaker, "prematch", req)
                self.assertEqual((result.ok, posts), (False, []))
                self.assertTrue(offered(store.find_fixture(req.bookmaker, "1")))

    def test_bad_mode_or_disabled_prematch_is_not_an_absent_export_entry(self):
        for key in ("tipos", "nike"):
            info = infos()[key]
            for bad in (None, replace(info, collector_mode="invalid"), replace(info, prematch=False),
                        replace(info, collector_mode="native" if key == "nike" else "cdp")):
                with self.subTest(key=key, mode=getattr(bad, "collector_mode", None)):
                    hub, _, posts, req = self.hub(key)
                    hub.enabled[req.bookmaker] = bad
                    result = hub.refresh_market(req.bookmaker, "prematch", req)
                    self.assertEqual((result.ok, posts), (False, []))

    def test_inconsistent_metadata_or_ambiguous_source_blocks_before_post(self):
        for kind in ("missing_mode", "wrong_mode", "wrong_book", "wrong_key", "duplicate", "unlisted", "second_source",
                     "missing_fixture", "non_prematch"):
            with self.subTest(kind=kind):
                source = "live" if kind == "non_prematch" else "prematch"
                hub, store, posts, req = self.hub("tipos", source=source)
                if kind == "missing_mode":
                    hub.enabled["Tipos"] = SimpleNamespace(bookmaker="Tipos", key="tipos")
                elif kind == "wrong_mode":
                    hub.enabled["Tipos"] = replace(infos()["tipos"], collector_mode="cdp")
                elif kind == "wrong_book":
                    hub.enabled["Tipos"] = infos()["nike"]
                elif kind == "wrong_key":
                    hub.enabled["Tipos"] = replace(infos()["tipos"], key="other")
                elif kind == "duplicate":
                    ep = Endpoint("mirror", "fixture")
                    hub.endpoints.append(ep)
                    hub.poll(ep)
                elif kind == "unlisted":
                    hub.endpoints[0].listed.clear()
                elif kind == "second_source":
                    store.apply(replace(store.changes("Tipos", source), source="other"))
                elif kind == "missing_fixture":
                    req = replace(req, fixture_id="absent")
                res = hub.refresh_market("Tipos", source, req)
                self.assertEqual((res.ok, posts), (False, []))
                self.assertTrue(offered(store.find_fixture("Tipos", "1")))

    def test_producer_and_scanner_reject_foreign_requests_without_a_fetch(self):
        race = Race()
        self.addCleanup(race.runner.stop)
        reader = Loopback(race).reader()
        self.addCleanup(reader.stop)
        with patch.dict(runtime._RUNNERS, {"tipos": race.runner}, clear=True):
            for book in ("tipos", "etipos", "tipossk", "FortunaSK"):
                req = replace(REQUEST, bookmaker=book)
                self.assertFalse(runtime.refresh_local(req).ok or reader.refresh(req).ok)
        self.assertEqual(race.calls, 0)
        self.assertTrue(offered(race.store.refresh_fixture("Tipos", "1")))


class ScannerRouting(unittest.TestCase):
    def test_bad_native_metadata_cannot_bypass_proof_or_take_a_shortcut(self):
        for path in ("local", "producer", "remote"):
            for defect in ("missing", "invalid", "cdp", "foreign", "disabled"):
                with self.subTest(path=path, defect=defect):
                    race = Race("cut", fail=path != "remote")
                    self.addCleanup(race.runner.stop)
                    race.put(NOW - 1)
                    race.runner.pump()
                    loop = Loopback(race)
                    runner = loop.reader() if path == "remote" else race.runner
                    if path == "remote":
                        self.addCleanup(runner.stop)
                        loop.drop = True
                    info = runner.adapter.info
                    if defect == "missing":
                        bad = SimpleNamespace(key=info.key, bookmaker=info.bookmaker, prematch=True, live=False)
                    elif defect == "foreign":
                        bad = replace(info, key="nike")
                    elif defect == "disabled":
                        bad = replace(info, prematch=False)
                    else:
                        bad = replace(info, collector_mode=defect)
                    runner.adapter.info = bad
                    call = runtime.refresh_local if path == "producer" else runner.refresh
                    with (patch.dict(runtime._RUNNERS, {"tipos": runner}, clear=True),
                          patch.object(runtime, "_REFRESH_COORDINATOR", RefreshCoordinator(clock=race.clock))):
                        forced = call(REQUEST)
                        cached = call(replace(REQUEST, force_fresh=False))
                    self.assertEqual((forced.ok, cached.ok, race.calls), (False, False, 0))
                    self.assertTrue(offered(runner.store.refresh_fixture("Tipos", "1")))

    def test_registry_reader_requires_native_proof_but_preserves_gateway(self):
        for key in ("fortuna", "tipos", "monacobet", "nike"):
            with self.subTest(key=key):
                adapter = registry.build_remote(key, "offline", "")
                info = infos()[key]
                req = replace(REQUEST, bookmaker=info.bookmaker)
                clock = Clock(NOW)
                store = OddsStore(clock)
                batch = c.Batch(req.bookmaker, "prematch", "test", 1, "snapshot", NOW,
                                c.Health(True, "ok"), fixtures=(EsportIdentity.fixture(TM, {"game": "cs"}),))
                clock.t = TM
                self.assertEqual(store.apply(batch).status, "applied")
                loop = Loopback(SimpleNamespace(store=store))
                replies = []

                def post(url, *, json, **kwargs):
                    replies.append(RefreshRequest.from_json(json).bookmaker)
                    response = requests.Response()
                    response.status_code = 200
                    response._content = dumps(RefreshResult(req.request_id, req.candidate_id, req.bookmaker,
                                                            req.fixture_id, "refreshed").to_json()).encode()
                    return response

                loop.post = post
                adapter._clock, adapter._http = clock, loop
                reader = runtime.Runner(adapter, OddsStore(clock))
                self.addCleanup(reader.stop)
                reader.pump()
                self.assertTrue(offered(reader.store.find_fixture(req.bookmaker, "1")))
                result = reader.refresh(req)
                self.assertEqual(replies, [req.bookmaker])
                self.assertEqual(result.ok, key == "nike")
                self.assertEqual(offered(reader.store.find_fixture(req.bookmaker, "1")), key == "nike")


class ExportPublication(unittest.TestCase):
    """A fresh peer must not make an undelivered native detail publishable in the same episode."""

    def test_other_leg_reprice_after_lost_detail(self):
        for key in ("fortuna", "tipos", "monacobet"):
            for mode in ("empty", "partial", "populated", "receiptless", "delivered"):
                for resync in (False, True):
                    with self.subTest(key=key, mode=mode, resync=resync):
                        self.episode(key, mode, resync=resync)

    def episode(self, key, mode, *, resync):
        from .tests import FakeAdapter

        clock = Clock(NOW)
        info, peer = infos()[key], infos()["nike"]
        book = info.bookmaker
        enabled = enabled_from_config(central_only=True)
        self.assertEqual(enabled, {})
        if mode in ("partial", "populated"):
            enabled[peer.bookmaker] = peer
        if mode == "populated":
            enabled[book] = info
        store = OddsStore(clock)
        adapter = FakeAdapter(book, clock)
        adapter.info = info
        runner = runtime.Runner(adapter, store)
        self.addCleanup(runner.stop)
        loop = Loopback(SimpleNamespace(adapter=adapter, store=store, runner=runner, clock=clock))
        ep = Endpoint("offline", "fixture")
        hub = Hub([ep], enabled, clock=clock, http=loop)
        self.addCleanup(hub.close)
        rev = ArbRevalidator(hub, clock=clock, max_workers=1)
        self.addCleanup(rev.close)
        search = ArbSearch(hub, clock=clock, revalidator=rev)
        lane = search.lanes["A"]
        first, other = _duo().values()

        def quote(fx, at, home, away):
            m, = fx.markets
            kind = {"fortuna": "ufo:mtyp:0m-00", "tipos": "2", "monacobet": "1213"}[key] if fx is first else "366"
            labels = ("1", "2") if fx is first else (fx.home, fx.away)
            if kind == "1213":
                labels = ("$h vyhráva", "$a vyhráva")
            sels = tuple(replace(s, id=sid, name=name, price=p, extra={"confirmed_at": at})
                         for s, sid, name, p in zip(m.selections, ("1", "3"), labels, (home, away)))
            m = replace(m, id=kind + ":NULL", confirmed_at=at, observed_at=at, selections=sels,
                        name="Winner" if kind == "1213" else "Víťaz zápasu", type_id=kind)
            return replace(fx, sport="volleyball", sport_raw="volleyball", complete=True,
                           confirmed_at=at, observed_at=at, markets=(m,))

        def second(seq, price):
            fx = quote(other, clock(), 1.8, price)
            # A second snapshot emits removed + fixture to the reader. Only
            # a contiguous delta models repricing within the original episode.
            snapshot = seq == 1 or resync
            batch = c.Batch(peer.bookmaker, "prematch", "peer", seq, c.SNAPSHOT if snapshot else c.DELTA,
                            clock(), c.Health(True, "ok"), fixtures=(fx,), after=None if snapshot else seq - 1)
            self.assertEqual(store.apply(batch).status, "applied")
            return fx

        initial = quote(first, T0, 2.1, 1.8)
        adapter.put(initial)
        runner.pump()
        second(1, 2.1)
        path = str(Path(hub.history_dir) / "registry.sqlite3")
        bindings = MatchStore(path=path)
        try:
            for bk in (book, peer.bookmaker):
                for kind, name in (("competition", "atp-1"), ("participant", exact_name(first.home)),
                                   ("participant", exact_name(first.away))):
                    bindings.record_verified_binding(kind, bk, "prematch", "volleyball", name, name,
                                                     provenance="c4", author="test")
        finally:
            bindings.close()
        evidence = evidence_snapshot(path=path, now=NOW)
        hub.poll(ep)
        target = hub.lane(book).store
        pair = (book, "prematch")
        replies = []
        post = loop.post

        def refresh(fid, *, capture, force_fresh, **kw):
            self.assertTrue(force_fresh)
            clock.t = TM
            adapter.put(quote(first, TM, 2.1, 1.8))
            runner.pump()
            hub._pull(ep, pair)
            clock.t = T1
            detail = quote(first, T1, 2.1 if mode == "delivered" else 1.5, 1.8)
            capture(detail, T1)
            adapter.put(detail)
            return True

        def answer(url, **kw):
            response = post(url, **kw)
            replies.append(RefreshResult.from_json(response.json()))
            if mode == "receiptless":
                response._content = dumps(replace(replies[-1], receipt=None).to_json()).encode()
            loop.drop = mode != "delivered"
            return response

        def cycle():
            search._lane_run(lane, search._input(), None, None)
            # One worker: the preceding trigger and its transition have both finished.
            rev._pool.submit(lambda: None).result(timeout=3)

        adapter.refresh, loop.post = refresh, answer
        with (patch("time.time", clock), patch("surebet.inspector.arb.evidence_snapshot", return_value=evidence),
              patch.object(runtime, "_REFRESH_COORDINATOR", RefreshCoordinator(clock=clock))):
            cycle()
            row, = lane.opps.values()
            self.assertEqual((row["state"], row["active_since"]), ("active", NOW))
            self.assertEqual(row["settlement"], "verified")
            result, = replies
            self.assertTrue(result.ok and result.receipt)
            delivered = mode == "delivered"
            self.assertEqual(target.entry_fixture(book, "prematch", "1").confirmed_at, T1 if delivered else TM)
            state = rev.state_for(row["key"])
            self.assertEqual(lane._publication_proof(row, state, state["allocation"], now=clock()), delivered)
            cycle()
            self.assertEqual(lane.opps[row["key"]]["publication_verified"], delivered)
            loop.drop = False
            clock.t += .1
            repriced_at = clock()
            second(2, 2.12)
            hub._pull(ep, (peer.bookmaker, "prematch"))
            cycle()
            cycle()
            current = lane.opps[row["key"]]
            self.assertEqual(len(replies), 1)
            state = rev.state_for(row["key"])
            if current["publication_verified"]:
                self.assertEqual(current["active_since"], repriced_at if resync else NOW)
                self.assertEqual(current["revalidation"]["generation"], 2)
                self.assertEqual(current["revalidation"]["reason"], "fresh_enough")
            self.assertEqual(current["publication_verified"], delivered, (state["reason"], state["generation"]))
            if not delivered:
                self.assertEqual(len(lane._active), 0)
                hub._pull(ep, pair)
                self.assertEqual(target.entry_fixture(book, "prematch", "1").markets[0].selections[0].price, 1.5)
                cycle()
                self.assertEqual(len(lane._active), 0)


class MissingReceipt(unittest.TestCase):
    req = replace(REQUEST, market_ids=(), selection_ids=())

    @staticmethod
    def prices(fx):
        return tuple(s.price if s.offered else None for m in fx.markets for s in m.selections)

    def test_missing_all_market_ack_withholds_until_each_selection_returns(self):
        for path in ("local", "wire", "hub"):
            for defect in (("absent",) if path == "local" else ("absent", "malformed", "empty", "wrong_id", "foreign")):
                with self.subTest(path=path, defect=defect):
                    race = Race("cut", interleave=False)
                    self.addCleanup(race.runner.stop)
                    race.put(NOW)
                    race.runner.pump()
                    loop = Loopback(race)
                    if path == "local":
                        race.adapter.refresh = lambda fid, **kwargs: True
                        store, refresh = race.store, race.runner.refresh
                    else:
                        if path == "wire":
                            reader = loop.reader()
                            self.addCleanup(reader.stop)
                            store, refresh = reader.store, reader.refresh
                        else:
                            ep = Endpoint("offline", "fixture")
                            hub = Hub([ep], {"Tipos": race.adapter.info}, clock=race.clock, http=loop)
                            self.addCleanup(hub.close)
                            hub.poll(ep)
                            store = hub.lane("Tipos").store
                            refresh = lambda req: hub.refresh_market("Tipos", "prematch", req)
                        post = loop.post

                        def corrupt(*args, **kwargs):
                            response = post(*args, **kwargs)
                            body = response.json()
                            self.assertEqual(body["status"], "refreshed")
                            if defect == "absent":
                                del body["receipt"]
                            elif defect == "malformed":
                                body["receipt"] = "invalid"
                            elif defect == "empty":
                                body["receipt"]["cells"] = []
                            elif defect == "foreign":
                                del body["receipt"]["scope"]
                                body["receipt"]["cells"][0][0] = "other"
                            else:
                                body["request_id"] = "foreign"
                            response._content = dumps(body).encode()
                            return response

                        loop.post = corrupt
                        loop.drop = True
                    with patch.object(runtime, "_REFRESH_COORDINATOR", RefreshCoordinator(clock=race.clock)):
                        res = refresh(self.req)
                    self.assertFalse(res.ok or res.markets)
                    self.assertEqual(self.prices(store.refresh_fixture("Tipos", "1")), (None, None))
                    self.assertEqual(self.prices(store.changes("Tipos", "prematch").fixtures[0]), (None, None))
                    self.assertEqual(self.prices(store.entry_fixture("Tipos", "prematch", "1")), (2.1, 1.8))
                    epoch, seq = store.cursor("Tipos", "prematch")
                    for i in (1, 2):
                        race.clock.t += 1
                        at = race.clock()
                        batch = c.Batch("Tipos", "prematch", epoch, seq + i, "delta", at, c.Health(True, "ok"),
                                        after=seq + i - 1, confirmed=(("1", at),),
                                        selection_confirmed=(("1", "31", "12", 1.8, "away", at),) if i == 2 else ())
                        self.assertEqual(store.apply(batch).status, "applied")
                        self.assertEqual(self.prices(store.refresh_fixture("Tipos", "1")),
                                         (None, None if i == 1 else 1.8))
                    race.clock.t += 1
                    race.put(race.clock(), "cut")
                    # The reader missed the price change. A repeated compact confirmation
                    # cannot replace its old price; recover from the adapter's full snapshot.
                    race.adapter.resync("prematch")
                    recovery, = race.collect()
                    self.assertEqual(recovery.kind, "snapshot")
                    # Continue the reader's synthetic sequence after both deltas.
                    self.assertEqual(store.apply(replace(recovery, epoch=epoch, seq=seq + 3)).status, "applied")
                    self.assertEqual(self.prices(store.refresh_fixture("Tipos", "1")), (1.5, 1.8))
                self.doCleanups()

    def test_unknown_targets_use_only_current_prematch_offers(self):
        for mids, sids, expected in (((), (), (None, None, None, None)),
                                     ((), ("11",), (None, 1.8, None, 1.8)),
                                     (("31",), ("11",), (None, 1.8, 2.1, 1.8))):
            with self.subTest(markets=mids, selections=sids):
                clock = Clock(T1)
                store = OddsStore(clock)
                old = EsportIdentity.fixture(T0, {"game": "cs"})
                fresh = EsportIdentity.fixture(TM, {"game": "cs"})
                fx = replace(fresh, markets=old.markets + (replace(fresh.markets[0], id="32"),))
                batch = c.Batch("Tipos", "prematch", "markets", 1, "snapshot", T1, c.Health(True, "ok"),
                                fixtures=(fx,))
                store.await_receipt(self.req, None)
                for b in (batch, replace(batch, source="other"), replace(batch, bookmaker="FortunaSK")):
                    self.assertEqual(store.apply(b).status, "applied")
                store.await_receipt(replace(self.req, fixture_id="absent"), None)
                self.assertEqual(self.prices(store.changes("Tipos", "prematch").fixtures[0]), (2.1, 1.8) * 2)
                store.await_receipt(replace(self.req, market_ids=mids, selection_ids=sids), None)
                self.assertEqual(self.prices(store.changes("Tipos", "prematch").fixtures[0]), expected)
                for book, src in (("Tipos", "other"), ("FortunaSK", "prematch")):
                    self.assertEqual(self.prices(store.changes(book, src).fixtures[0]), (2.1, 1.8) * 2)

    def test_masked_prices_cannot_earn_fresh_enough_from_the_market_clock(self):
        race = Race("cut", interleave=False)
        self.addCleanup(race.runner.stop)
        race.put(NOW)
        race.runner.pump()
        with patch.object(race.adapter, "refresh", return_value=True):
            self.assertEqual(race.runner.refresh(self.req).error, "missing_native_receipt")
        for mids in ((), ("31",)):
            with self.subTest(markets=mids):
                result = race.runner.refresh(replace(self.req, market_ids=mids, force_fresh=False))
                self.assertFalse(result.ok or result.receipt)
        self.assertEqual(race.calls, 0)
        self.assertTrue(race.runner.refresh(self.req).ok)
        result = race.runner.refresh(replace(self.req, force_fresh=False))
        self.assertEqual(result.status, "fresh_enough")
        self.assertEqual(result.markets["31"]["prices"], {"11": 1.5, "12": 1.8})
        self.assertEqual(race.calls, 1)

    def test_missing_evidence_is_distinct_from_filtered_omission_and_transport_error(self):
        from .refresh import event_identity, reconcile_remote
        req = self.req
        for case in ("malformed", "lost_proof", "empty_legacy", "full", "partial", "transport"):
            with self.subTest(case=case):
                store = OddsStore(Clock(T1))
                old = EsportIdentity.fixture(TM, {"game": "cs"})
                batch = c.Batch("Tipos", "prematch", "negative", 1, "snapshot", TM, c.Health(True, "ok"),
                                fixtures=(old,))
                self.assertEqual(store.apply(batch).status, "applied")
                detail = replace(old, confirmed_at=T1, complete=case != "partial", markets=())
                proof = NativeReceipt.capture(req, detail, T1)
                ack = RefreshResult(req.request_id, None, req.bookmaker, "1", "not_found",
                                    fixture_confirmed_at=T1, receipt=proof).to_json()
                if case == "malformed":
                    ack.update(status="error", receipt="invalid", error="adapter_refresh_failed")
                elif case in ("transport", "lost_proof"):
                    del ack["receipt"]
                    ack.update(status="error", error="adapter_refresh_failed" if case == "transport"
                               else "native_receipt_not_applied")
                elif case == "empty_legacy":
                    del ack["receipt"]["scope"]
                result = reconcile_remote(store, "prematch", req, RefreshResult.from_json(ack), NOW,
                                          lambda: None, before=event_identity(old))
                self.assertFalse(result.ok)
                expected = (2.1, 1.8) if case in ("partial", "transport") else (None, None)
                self.assertEqual(self.prices(store.refresh_fixture("Tipos", "1")), expected)

    def test_only_complete_empty_detail_proves_absence(self):
        empty = replace(EsportIdentity.fixture(T1, {"game": "cs"}), markets=())
        for complete, full_detail in ((True, True), (False, True), (True, False)):
            with self.subTest(complete=complete, full_detail=full_detail):
                fx = replace(empty, complete=complete)
                proof = NativeReceipt.capture(self.req, fx, T1, full_detail=full_detail)
                self.assertEqual(native_status(self.req, fx, T1, receipt=proof, cutoff=NOW),
                                 "not_found" if complete and full_detail else "error")

    def test_untargeted_selection_request_never_reaches_native_transport(self):
        race = Race()
        self.addCleanup(race.runner.stop)
        loop = Loopback(race)
        reader = loop.reader()
        self.addCleanup(reader.stop)
        loop.post = lambda *a, **k: self.fail("ambiguous request reached transport")
        for runner in (race.runner, reader):
            res = runner.refresh(replace(self.req, selection_ids=("11",)))
            self.assertEqual(res.error, "selection_ids_require_one_market")
            self.assertEqual(self.prices(runner.store.refresh_fixture("Tipos", "1")), (2.1, 1.8))
        self.assertEqual(race.calls, 0)

    def test_receipt_limits_apply_before_dispatch_and_cross_product(self):
        from . import refresh
        race = Race()
        self.addCleanup(race.runner.stop)
        loop = Loopback(race)
        reader = loop.reader()
        self.addCleanup(reader.stop)
        ep = Endpoint("offline", "fixture")
        hub = Hub([ep], {"Tipos": race.adapter.info}, clock=race.clock, http=loop)
        self.addCleanup(hub.close)
        hub.poll(ep)
        loop.post = lambda *a, **k: self.fail("oversized request reached transport")
        req = replace(REQUEST, market_ids=("31",) * 3, selection_ids=("11", "12"))
        with patch.object(refresh, "MAX_RECEIPT_ROWS", 4):
            for fn in (race.runner.refresh, reader.refresh, lambda q: hub.refresh_market("Tipos", "prematch", q)):
                with self.subTest(fn=fn):
                    result = fn(req)
                    self.assertEqual(result.error, "receipt_too_large")
                    self.assertFalse(result.ok or result.markets or result.receipt)
            self.assertEqual(race.calls, 0)
            self.assertFalse(NativeReceipt.capture(REQUEST, race.fx, T0).targets(req))
            self.assertIsNone(NativeReceipt.capture(req, race.fx, T0))
            self.assertTrue(race.runner.refresh(replace(req, market_ids=("31",))).ok)

    def test_detail_can_outgrow_an_untargeted_request_without_leaking_prices(self):
        from . import refresh
        race = Race(fail=True, interleave=False)
        self.addCleanup(race.runner.stop)

        def expanded(fid):
            race.clock.t = T1
            race.adapter.collect = race.broken
            return {"Event": {"EventTree": _tree([(PATH, InvalidationScope.data("cut"))])}}, T1

        race.event = expanded
        with patch.object(refresh, "MAX_RECEIPT_ROWS", 2):
            result = race.runner.refresh(self.req)
        self.assertEqual(result.error, "receipt_too_large")
        self.assertFalse(result.ok or result.markets or result.receipt)
        self.assertEqual(self.prices(race.store.refresh_fixture("Tipos", "1")), (None, None))

    def test_local_success_requires_an_encodable_proof(self):
        from . import refresh
        race = Race("cut", interleave=False)
        self.addCleanup(race.runner.stop)
        # One requested cell fits, but the observation includes the market and both offers.
        with patch.object(refresh, "MAX_RECEIPT_ROWS", 2):
            result = race.runner.refresh(REQUEST)
        self.assertEqual(result.error, "receipt_too_large")
        self.assertFalse(result.ok or result.markets or result.receipt)
        self.assertEqual(self.prices(race.store.refresh_fixture("Tipos", "1")), (1.5, 1.8))
        with patch.object(refresh, "MAX_RECEIPT_BYTES", 128):
            cached = race.runner.refresh(replace(REQUEST, force_fresh=False))
        self.assertEqual(cached.error, "receipt_too_large")
        self.assertFalse(cached.ok or cached.markets or cached.receipt)
        self.assertEqual(race.calls, 1)


class WholeMarketReceipt(unittest.TestCase):
    def setUp(self):
        self.req = replace(EsportIdentity.req, selection_ids=())
        self.clock = Clock(T1)
        self.store = OddsStore(self.clock)
        self.fx = EsportIdentity.fixture(T1, {"game": "cs"})
        self.market, = self.fx.markets
        self.home, self.away = self.market.selections
        changed = replace(self.market, selections=(replace(self.home, price=1.5), self.away))
        self.detail = replace(self.fx, markets=(changed,))
        self.proof = NativeReceipt.capture(self.req, self.detail, T1)
        self.base = c.Batch(self.req.bookmaker, "prematch", "market", 1, "snapshot", T1,
                            c.Health(True, "ok"), fixtures=(self.fx,))
        self.assertEqual(self.store.apply(self.base).status, "applied")
        self.store.await_receipt(self.req, self.proof)
        self.assertEqual(self.prices(), (None, None))

    def prices(self):
        fx = self.store.refresh_fixture(self.req.bookmaker, self.fx.id)
        return tuple(s.price if s.offered else None for m in fx.markets if m.status == c.OPEN for s in m.selections)

    def advance(self, **updates):
        _, seq = self.store.cursor(self.req.bookmaker, "prematch")
        self.clock.t += 1
        batch = replace(self.base, kind="delta", seq=seq + 1, after=seq, at=self.clock(), fixtures=())
        self.assertEqual(self.store.apply(replace(batch, **updates)).status, "applied")

    def test_market_clock_and_one_new_selection_do_not_release_the_other(self):
        snapshot = self.store.changes(self.req.bookmaker, "prematch")
        self.advance(market_confirmed=(("1", "31", T1 + 1),))
        self.assertEqual(self.prices(), (None, None))
        self.advance(selection_confirmed=(("1", "31", "12", 1.8, "away", T1 + 2),))
        self.assertEqual(self.prices(), (None, 1.8))
        delta = self.store.changes(self.req.bookmaker, "prematch", snapshot.epoch, snapshot.seq, market_level=True)
        self.assertEqual([s.price for s in delta.fixtures[0].markets[0].selections], [None, 1.8])
        self.advance(selection_confirmed=(("1", "31", "11", 2.1, "home", T1 + 3),))
        self.assertEqual(self.prices(), (2.1, 1.8))

    def test_replacement_hides_only_unproven_prices_and_preserves_simultaneous_exact_delivery(self):
        newer = replace(self.market, confirmed_at=T1 + 1,
                        selections=(replace(self.home, extra={}), replace(self.away, extra={"confirmed_at": T1 + 1})))
        self.advance(fixtures=(replace(self.fx, markets=(newer,)),))
        self.assertEqual(self.prices(), (None, 1.8))
        self.advance(fixtures=(self.detail,))
        self.assertEqual(self.prices(), (1.5, 1.8))

    def test_partial_omission_cannot_release_an_old_market(self):
        self.advance(fixtures=(replace(self.fx, complete=False, markets=(), confirmed_at=T1 + 1),))
        self.assertEqual(self.prices(), ())
        self.advance(fixtures=(self.fx,))
        self.assertEqual(self.prices(), (None, None))
        self.advance(fixtures=(replace(self.fx, markets=(), confirmed_at=T1 + 3),))
        self.assertEqual(self.prices(), ())

    def test_partial_selection_omission_cannot_release_a_pending_cell(self):
        req = replace(self.req, selection_ids=("12",))
        self.store.await_receipt(req, NativeReceipt.capture(req, self.detail, T1))
        partial = replace(self.market, confirmed_at=T1 + 1, selections=(replace(
            self.home, extra={"confirmed_at": T1 + 1}),))
        self.advance(fixtures=(replace(self.fx, complete=False, markets=(partial,)),))
        self.assertEqual(self.prices(), (2.1,))
        self.advance(fixtures=(self.fx,))
        self.assertEqual(self.prices(), (None, None))
        self.advance(fixtures=(self.detail,))
        self.assertEqual(self.prices(), (1.5, 1.8))

    def test_newer_suspension_and_removal_do_not_hide_a_reconfirmed_peer(self):
        away = replace(self.away, extra={"confirmed_at": T1 + 1})
        m = replace(self.market, confirmed_at=T1 + 1,
                    selections=(replace(self.home, status=c.SUSPENDED), away))
        self.advance(fixtures=(replace(self.fx, markets=(m,)),))
        self.assertEqual(self.prices(), (None, 1.8))
        self.advance(fixtures=(replace(self.fx, markets=(replace(m, selections=(away,)),)),))
        self.assertEqual(self.prices(), (1.8,))


class InvalidationScope(unittest.TestCase):
    """Only the requested cell earns confirmation; other observed contradictions veto old prices."""

    @staticmethod
    def data(change):
        data = event()
        details = data["GameGroups"][0]["Games"][0]["Details"]
        details.extend(dict(event()["GameGroups"][0]["Games"][0]["Details"][0], ID=mid)
                       for mid in (32, 33))
        if change == "market":
            del details[0]
        elif change == "other_market":
            del details[1]
        elif change == "remove":
            del details[0]["OddsList"][0]
        elif change == "suspend":
            details[0]["OddsList"][0]["State"] = 3
        elif change in ("cut", "other_cut"):
            details[int(change == "other_cut")]["OddsList"][0]["Rate"] = 1.5
        return data

    @staticmethod
    def prices(store):
        fx = store.refresh_fixture("Tipos", "1")
        return {(m.id, s.id): (s.price, c.selection_stamp(s)) for m in fx.markets for s in m.selections
                if m.status == c.OPEN and s.offered}

    def exercise(self, path, change, intermediate, failure):
        race = Race()
        self.addCleanup(race.runner.stop)
        loop = Loopback(race)
        start = NOW - 1

        def put(at, kind="same"):
            race.adapter._put_prematch("1", "2", PATH, self.data(kind), at, req_started=at - .25,
                                      authoritative=True, transport="rest:events")
            race.runner.pump()

        put(start)
        if path == "hub":
            ep = Endpoint("offline", "fixture")
            hub = Hub([ep], {"Tipos": race.adapter.info}, clock=race.clock, http=loop)
            self.addCleanup(hub.close)
            pull = lambda: hub.poll(ep)
            pull()
            store = hub.lane("Tipos").store
            refresh = lambda req: hub.refresh_market("Tipos", "prematch", req)
        else:
            reader = loop.reader() if path == "remote" else race.runner
            if path == "remote":
                self.addCleanup(reader.stop)
            store, refresh = reader.store, reader.refresh
            pull = reader.pump if path == "remote" else lambda: None
        self.assertEqual(len(self.prices(store)), 6)

        def detail(fid):
            if intermediate:
                race.clock.t = TM
                put(TM)
                pull()
            if failure == "collect":
                race.adapter.collect = race.broken
            loop.drop = failure == "delta"
            race.clock.t = T1
            return {"Event": {"EventTree": _tree([(PATH, self.data(change))])}}, T1

        race.event = detail
        request = (replace(REQUEST, market_ids=(), selection_ids=()) if change == "all" else
                   replace(REQUEST, selection_ids=("12",)))
        if change == "all":
            change = "market"
        with patch.object(runtime, "_REFRESH_COORDINATOR", RefreshCoordinator(clock=race.clock)):
            result = refresh(request)
        affected = "32" if change.startswith("other_") else "31"
        key = (affected, "11")
        if failure:
            self.assertFalse(result.ok)
            visible = self.prices(store)
            self.assertNotIn(key, visible)
            if change.endswith("market"):
                self.assertNotIn((affected, "12"), visible)
            if request.market_ids:
                prior = TM if intermediate else start
                self.assertEqual(visible["33", "11"], (2.1, prior))
                if change == "other_cut":
                    self.assertEqual(visible["32", "12"], (1.8, prior))
            if path == "local":
                self.assertFalse(refresh(replace(REQUEST, market_ids=(affected,), force_fresh=False)).ok)
            if failure == "collect":
                race.adapter.collect = race.collect
                race.runner.pump()
            loop.drop = False
            pull()
        else:
            self.assertEqual(result.status, "not_found" if change == "market" and request.market_ids else "refreshed")
            if result.ok and request.market_ids:
                self.assertEqual(set(result.markets), {"31"})
                self.assertEqual(result.markets["31"]["prices"], {"12": 1.8})
                self.assertEqual([row[:2] for row in result.receipt.cells], [("31", "12")])
        visible = self.prices(store)
        self.assertEqual(visible.get(key), (1.5, T1) if change.endswith("cut") else None)
        self.assertEqual(visible["33", "11"], (2.1, T1))
        race.clock.t += 1
        put(race.clock())
        pull()
        self.assertEqual(self.prices(store)[key], (2.1, T1 + 1))

    def cases(self, failure):
        for path in ("local", "remote", "hub"):
            if failure == "delta" and path == "local":
                continue
            for change in ("market", "all", "cut", "suspend", "remove", "other_market", "other_cut"):
                for tm in (False, True):
                    with self.subTest(path=path, change=change, tm=tm):
                        self.exercise(path, change, tm, failure)
                    self.doCleanups()

    def test_collection_failure_does_not_leave_contradicted_peers_actionable(self):
        self.cases("collect")

    def test_lost_delta_does_not_leave_contradicted_peers_actionable(self):
        self.cases("delta")

    def test_success_confirms_only_requested_cells_and_applies_other_changes(self):
        self.cases(None)

    def test_wire_scope_is_optional_strict_and_bounded(self):
        from . import refresh
        req = EsportIdentity.req
        fx = EsportIdentity.fixture(T1, {"game": "cs"})
        proof = NativeReceipt.capture(req, fx, T1)
        ack = RefreshResult(req.request_id, None, req.bookmaker, req.fixture_id, "refreshed", receipt=proof)
        data = loads(dumps(ack.to_json()))
        scope = data["receipt"].pop("scope")
        legacy = RefreshResult.from_json(data)
        self.assertEqual(legacy.receipt.cells, proof.cells)
        self.assertIsNone(legacy.receipt.scope)
        self.assertEqual(legacy.to_json()["receipt"].keys(), {"source", "at", "cells"})
        for bad in ({"complete": "false", "markets": []}, {"complete": False, "markets": scope["markets"]},
                    {"complete": True, "markets": scope["markets"] * 2}, {"complete": True, "markets": [None]}):
            self.assertIsNone(NativeReceipt.parse(dict(data["receipt"], scope=bad)))
        for limit, value in (("MAX_RECEIPT_BYTES", 128), ("MAX_RECEIPT_ROWS", 2)):
            with self.subTest(limit=limit), patch.object(refresh, limit, value):
                reply = ack.to_json()
                self.assertEqual(reply["status"], "error")
                self.assertFalse(reply.get("receipt") or reply["markets"])
                self.assertIsNone(NativeReceipt.parse(dict(data["receipt"], scope=scope)))

    def test_missing_peer_in_delayed_intermediate_batch_stays_hidden_until_new_confirmation(self):
        req = replace(EsportIdentity.req, selection_ids=("12",))
        clock = Clock(T1)
        store = OddsStore(clock)
        old = EsportIdentity.fixture(T0, {"game": "cs"})
        detail = EsportIdentity.fixture(T1, {"game": "cs"})
        base = c.Batch(req.bookmaker, "prematch", "delay", 1, "snapshot", T1, c.Health(True, "ok"), fixtures=(old,))
        self.assertEqual(store.apply(base).status, "applied")
        store.await_receipt(req, NativeReceipt.capture(req, detail, T1))
        self.assertTrue(offered(store.refresh_fixture(req.bookmaker, "1")))
        intermediate = EsportIdentity.fixture(TM, {"game": "cs"})
        m, = intermediate.markets
        extra = replace(m, id="32")
        self.assertEqual(store.apply(replace(base, seq=2, fixtures=(replace(intermediate, markets=(m, extra)),))).status,
                         "applied")
        visible = store.refresh_fixture(req.bookmaker, "1")
        self.assertTrue(offered(visible))
        self.assertFalse(any(s.offered for s in visible.markets[1].selections))
        clock.t += 1
        partial = replace(extra, selections=extra.selections[1:], confirmed_at=clock())
        self.assertEqual(store.apply(replace(base, seq=3, fixtures=(replace(
            detail, markets=detail.markets + (partial,), complete=False),))).status, "applied")
        self.assertEqual(store.apply(replace(base, seq=4, fixtures=(replace(detail, markets=detail.markets + (extra,)),))).status,
                         "applied")
        self.assertFalse(store.refresh_fixture(req.bookmaker, "1").markets[1].selections[0].offered)
        self.assertEqual(store.apply(replace(base, seq=5, fixtures=(detail,))).status, "applied")
        self.assertTrue(all(s.offered for s in store.refresh_fixture(req.bookmaker, "1").markets[0].selections))

    def test_suspended_fixture_delivers_a_negative_without_masking_the_matching_detail(self):
        req = EsportIdentity.req
        store = OddsStore(Clock(T1))
        old = EsportIdentity.fixture(T0, {"game": "cs"})
        suspended = replace(EsportIdentity.fixture(T1, {"game": "cs"}), status=c.SUSPENDED)
        base = c.Batch(req.bookmaker, "prematch", "closed", 1, "snapshot", T1, c.Health(True, "ok"), fixtures=(old,))
        self.assertEqual(store.apply(base).status, "applied")
        proof = NativeReceipt.capture(req, suspended, T1)
        store.await_receipt(req, proof)
        self.assertFalse(any(s.offered for s in store.refresh_fixture(req.bookmaker, "1").markets[0].selections))
        self.assertEqual(store.apply(replace(base, seq=2, fixtures=(suspended,))).status, "applied")
        current = store.refresh_fixture(req.bookmaker, "1")
        self.assertEqual(native_status(req, current, T1, receipt=proof, cutoff=NOW), "not_found")

    def test_partial_omission_is_not_removal_but_explicit_contradiction_still_blocks(self):
        req = replace(EsportIdentity.req, selection_ids=("12",))
        fx = EsportIdentity.fixture(T1, {"game": "cs"})
        m, = fx.markets
        home, away = m.selections
        for mode in ("partial", "filtered", "full"):
            for change in ("missing", "cut", "suspended", "same"):
                with self.subTest(mode=mode, change=change):
                    store = OddsStore(Clock(T1))
                    old = EsportIdentity.fixture(T0, {"game": "cs"})
                    old = replace(old, markets=old.markets + (replace(old.markets[0], id="32"),))
                    base = c.Batch(req.bookmaker, "prematch", "scope", 1, "snapshot", T1,
                                   c.Health(True, "ok"), fixtures=(old,))
                    self.assertEqual(store.apply(base).status, "applied")
                    selections = {"cut": (replace(home, price=1.5), away), "missing": (away,),
                                  "suspended": (replace(home, status=c.SUSPENDED), away),
                                  "same": (home, away)}[change]
                    detail = replace(fx, complete=mode != "partial", markets=(replace(m, selections=selections),),
                                     extra={**fx.extra, "partial_overview": mode == "filtered"})
                    proof = NativeReceipt.capture(req, detail, T1)
                    store.await_receipt(req, proof)
                    visible = store.refresh_fixture(req.bookmaker, "1")
                    self.assertFalse(visible.markets[0].selections[1].offered)
                    self.assertEqual(offered(visible), change == "same" or (change == "missing" and mode != "full"))
                    self.assertEqual(visible.markets[1].selections[0].offered, mode != "full")
                    if change == "missing":
                        missing = replace(req, selection_ids=("11",))
                        proof = NativeReceipt.capture(missing, detail, T1)
                        self.assertEqual(native_status(missing, detail, T1, receipt=proof, cutoff=NOW),
                                         "not_found" if mode == "full" else "error")

    def test_unobserved_target_neither_clears_a_previous_mask_nor_invents_a_withdrawal(self):
        req = EsportIdentity.req
        store = OddsStore(Clock(T1 + 1))
        old = EsportIdentity.fixture(TM, {"game": "cs"})
        base = c.Batch(req.bookmaker, "prematch", "prior", 1, "snapshot", TM, c.Health(True, "ok"), fixtures=(old,))
        self.assertEqual(store.apply(base).status, "applied")
        overview = replace(old, complete=False, markets=(), confirmed_at=T1)
        store.await_receipt(req, NativeReceipt.capture(req, overview, T1))
        self.assertTrue(offered(store.refresh_fixture(req.bookmaker, "1")))
        detail = EsportIdentity.fixture(T1, {"game": "cs"})
        store.await_receipt(req, NativeReceipt.capture(req, detail, T1))
        self.assertFalse(offered(store.refresh_fixture(req.bookmaker, "1")))
        store.await_receipt(req, NativeReceipt.capture(req, old, T1 + 1, retained={"31"}))
        self.assertFalse(offered(store.refresh_fixture(req.bookmaker, "1")))
        self.assertEqual(store.apply(replace(base, seq=2, at=T1, fixtures=(detail,))).status, "applied")
        self.assertTrue(offered(store.refresh_fixture(req.bookmaker, "1")))


class ReadLoop(Loopback):
    """Deliver the exact detail to a competing poller before the refresh ACK returns."""
    ack = poll = None
    missing = 0

    def __init__(self, race, fault):
        super().__init__(race)
        self.fault = fault

    def post(self, url, **kw):
        response = super().post(url, **kw)
        if url.endswith("refresh"):
            if self.poll:
                self.poll()
            self.ack = RefreshResult.from_json(response.json())
        return response

    def get(self, url, *, params, **kw):
        if self.ack is None:
            return super().get(url, params=params, **kw)
        if url.endswith("sources"):
            if self.fault == "catalogue":
                raise requests.Timeout()
            return super().get(url, params=params, **kw)
        store = self.race.store
        if self.fault == "gone":
            store.drop_source("Tipos", "prematch")
            code, data = wire.respond(store, wire.PREFIX + "changes", params)
            assert (code, data) == (404, {"error": "unknown_source"})
            self.missing += 1
            response = requests.Response()
            response.status_code = code
            response._content = dumps(data).encode()
            return response
        if self.fault == "timeout":
            raise requests.Timeout()
        if self.fault == "truncated":
            raise requests.exceptions.ChunkedEncodingError()
        response = super().get(url, params=params, **kw)
        if self.fault in ("epoch", "readd", "foreign", "duplicate", "gap"):
            batch = c.from_json(response.json())
            snapshot = store.changes("Tipos", "prematch")
            if self.fault == "epoch":
                batch = replace(snapshot, epoch="replacement")
            elif self.fault == "readd":
                batch = replace(batch, seq=batch.seq + 1, removed=("1",), fixtures=snapshot.fixtures)
            elif self.fault == "foreign":
                batch = replace(batch, source="other")
            elif self.fault == "duplicate":
                batch = replace(snapshot, seq=batch.seq - 1)
            else:
                batch = replace(batch, after=batch.seq + 1, seq=batch.seq + 2)
            data = c.to_json(batch)
            response.json, response.content = lambda: data, dumps(data).encode()
        return response


class RemoteRead(unittest.TestCase):
    def exercise(self, path, fault, mode):
        race = Race(interleave=False)
        self.addCleanup(race.runner.stop)
        race.put(NOW - 1)
        race.runner.pump()
        loop = ReadLoop(race, fault)
        if path == "hub":
            ep = Endpoint("offline", "fixture")
            hub = Hub([ep], {}, clock=race.clock, http=loop)
            self.addCleanup(hub.close)
            fleet = Fleet(hub, None, clock=race.clock)
            poll = lambda: hub.poll(ep)
            poll()
            store = hub.lane("Tipos").store
            refresh = lambda req: hub.refresh_market("Tipos", "prematch", req)
            if fault == "fleet":
                fleet.available = lambda *a: ("producer_removed", 0) if loop.ack else None
            if fault in ("unlisted", "relisted", "catalogue"):
                def unlist():
                    poll()
                    if fault == "catalogue":
                        with patch.object(loop, "get", side_effect=requests.Timeout()):
                            hub._list(ep)
                    else:
                        with patch.object(hub, "_get", return_value=([], 0)):
                            hub._list(ep)
                        if fault == "relisted":
                            hub._list(ep)
                loop.poll = unlist
        else:
            reader = loop.reader()
            self.addCleanup(reader.stop)
            store, refresh, poll = reader.store, reader.refresh, reader.pump
            if fault in ("partial", "resync"):
                stream = reader.adapter.stream
                retry = False

                def partial():
                    nonlocal retry
                    if retry:
                        return  # the resync pass delivers no PREMATCH batch
                    yield from stream()
                    if loop.ack and fault == "partial":
                        raise ValueError("failed after the target batch")
                    if loop.ack:
                        retry = True
                        yield c.Batch("Tipos", "other", "gap", 2, "delta", T1, c.Health(True, "ok"), after=1)

                reader.adapter.stream = partial
        if mode == "preapplied" and not loop.poll:
            loop.poll = poll
        req = replace(REQUEST, force_fresh=mode != "fresh")
        with patch.object(runtime, "_REFRESH_COORDINATOR", RefreshCoordinator(clock=race.clock)):
            result = refresh(req)
        self.assertEqual(loop.ack.status, "fresh_enough" if mode == "fresh" else "refreshed")
        self.assertEqual(race.calls, int(mode != "fresh"))
        self.assertEqual(loop.missing, int(fault == "gone"))
        fx = store.refresh_fixture("Tipos", "1")
        if not fault:
            self.assertEqual(result.status, loop.ack.status)
            self.assertEqual(result.markets["31"]["prices"], {"11": 2.1})
            self.assertTrue(result.matched_requested_selections and offered(fx))
            return
        self.assertFalse(result.ok or result.markets or result.matched_requested_selections)
        self.assertEqual((result.error, result.source_state), ("source_read_failed", "UNKNOWN"))
        self.assertFalse(offered(fx))
        if fault in ("gone", "timeout", "truncated", "partial", "catalogue"):
            self.assertTrue(fx.markets[0].selections[1].offered)
            self.assertFalse(offered(store.changes("Tipos", "prematch").fixtures[0]))
        if fault == "timeout":
            loop.fault = None
            poll()
            self.assertFalse(offered(store.refresh_fixture("Tipos", "1")))
            race.clock.t += 1
            race.put(race.clock())
            race.runner.pump()
            poll()
            self.assertTrue(offered(store.refresh_fixture("Tipos", "1")))

    def test_exact_delivery_and_healthy_empty_delta(self):
        for path in ("scanner", "hub"):
            for mode in ("fresh", "preapplied", "delivered"):
                with self.subTest(path=path, mode=mode):
                    self.exercise(path, None, mode)
                self.doCleanups()

    def test_cached_matches_cannot_survive_failed_read(self):
        for path in ("scanner", "hub"):
            for fault in ("gone", "timeout", "truncated", "epoch", "readd", "foreign", "duplicate", "gap"):
                for mode in ("fresh", "preapplied"):
                    with self.subTest(path=path, fault=fault, mode=mode):
                        self.exercise(path, fault, mode)
                    self.doCleanups()

    def test_target_yield_does_not_prove_a_complete_read_or_current_owner(self):
        for path, fault in (("scanner", "partial"), ("scanner", "resync"), ("scanner", "catalogue"), ("hub", "unlisted"),
                            ("hub", "relisted"), ("hub", "catalogue"), ("hub", "fleet")):
            with self.subTest(path=path, fault=fault):
                self.exercise(path, fault, "preapplied")
            self.doCleanups()

    def test_failed_read_cannot_hide_a_newer_independent_observation(self):
        race = Race(interleave=False)
        self.addCleanup(race.runner.stop)
        loop = ReadLoop(race, "timeout")
        reader = loop.reader()
        self.addCleanup(reader.stop)

        def newer():
            race.clock.t += 1
            race.put(race.clock())
            race.runner.pump()
            reader.pump()

        loop.poll = newer
        with patch.object(runtime, "_REFRESH_COORDINATOR", RefreshCoordinator(clock=race.clock)):
            result = reader.refresh(REQUEST)
        self.assertEqual(result.error, "source_read_failed")
        fx = reader.store.refresh_fixture("Tipos", "1")
        self.assertEqual(fx.confirmed_at, T1 + 1)
        self.assertTrue(offered(fx))

    def test_legacy_withdrawal_is_not_authoritative_after_a_lost_read(self):
        race = Race("remove", interleave=False)
        self.addCleanup(race.runner.stop)
        loop = ReadLoop(race, "gone")
        reader = loop.reader()
        self.addCleanup(reader.stop)
        post = loop.post

        def legacy(*args, **kwargs):
            response = post(*args, **kwargs)
            response._content = dumps(replace(loop.ack, receipt=None).to_json()).encode()
            return response

        loop.post = legacy
        with patch.object(runtime, "_REFRESH_COORDINATOR", RefreshCoordinator(clock=race.clock)):
            result = reader.refresh(REQUEST)
        self.assertEqual((loop.ack.status, loop.missing), ("not_found", 1))
        self.assertEqual((result.status, result.error), ("error", "source_read_failed"))
        self.assertFalse(result.markets or offered(reader.store.refresh_fixture("Tipos", "1")))

    def test_scanner_exports_the_veto_to_fleet_after_preapplication(self):
        for fault in (None, "gone", "timeout"):
            with self.subTest(fault=fault):
                race = Race(interleave=False)
                self.addCleanup(race.runner.stop)
                loop = ReadLoop(race, fault)
                reader = loop.reader()
                self.addCleanup(reader.stop)
                hub = Hub([], {}, clock=race.clock)
                self.addCleanup(hub.close)
                producers = SimpleNamespace(allowed=lambda *a: True, priority=lambda s: 0, producers=lambda: {"test"})
                fleet = Fleet(hub, producers, clock=race.clock)
                stream = "test/main/prematch"
                delivered = []

                def push():
                    cursor = hub.lane("Tipos").store.cursor("Tipos", stream)
                    batch = reader.store.changes("Tipos", "prematch", *(cursor or ()))
                    env = dict(protocol=PROTOCOL, instance="main", run="test", sent_at=race.clock(),
                               batches=[c.to_json(batch)])
                    code, response = fleet.receive("test", env)
                    self.assertEqual((code, response["results"][0]["status"]), (200, "applied"))
                    point = hub.current_fixture("Tipos", stream, "1", race.clock())
                    delivered.append(offered(point[0] if point else None))

                def preapply():
                    reader.pump()
                    push()

                loop.poll = preapply
                with patch.object(runtime, "_REFRESH_COORDINATOR", RefreshCoordinator(clock=race.clock)):
                    result = reader.refresh(REQUEST)
                push()
                self.assertEqual(delivered, [True, fault is None])
                self.assertEqual(result.ok, fault is None)
            self.doCleanups()


class Application(unittest.TestCase):
    def scanner(self, race, remote, drop, *, loop=None):
        fixtures = race.pair()
        loop = loop or Loopback(race)
        runner = loop.reader() if remote else race.runner
        store = runner.store
        if remote:
            loop.poll = runner.pump
            self.assertEqual(store.apply(race.store.changes("NikeSK", "prematch")).status, "applied")
        loop.drop = drop
        tokens = {bk: store.authoritative_fixture(bk, "prematch", fx.id, NOW)[2] for bk, fx in fixtures.items()}
        _, evidence, _, group, _ = _case(fixtures, tokens=tokens)

        def compute():
            return main.classify_opportunities([group]).confirmed

        sb, = compute()
        self.assertTrue(publication.validate_current([sb], evidence, None, store))
        with (patch.dict(runtime._RUNNERS, {"tipos": runner}, clear=True), patch.object(runtime, "STORE", store),
              patch.object(config, "BOOKMAKERS", ("tipos", "nike")), patch.object(config, "INGEST_VERIFY_MAX", 2),
              patch.object(config, "INGEST_VERIFY_AGE_SEC", 15), patch.object(main, "_INGEST_VERIFY_COOLDOWN", {}),
              patch.object(main, "evidence_snapshot", return_value=evidence)):
            proofs = {}
            out = main._verify_ingest([sb], compute, proofs)
            allowed = bool(out) and main._publication_guard(None, proofs)(*out)
            if race.fail or drop or loop.fault:
                self.assertFalse(allowed, "Scanner published the old price")
                self.assertFalse(main._publication_guard(None, {})(sb), "next cycle reused Tm")
                self.assertFalse(offered(store.find_fixture("Tipos", "1")))
            return allowed

    def inspector(self, race, drop, *, loop=None):
        fixtures = race.pair()
        loop, ep = loop or Loopback(race), Endpoint("offline", "fixture")
        hub = Hub([ep], {k: infos()[k.lower().replace("sk", "")] for k in fixtures}, clock=race.clock, http=loop)
        rev = ArbRevalidator(hub, clock=race.clock, auto_enabled=False, parallel_legs=False)
        try:
            loop.poll = lambda: hub.poll(ep)
            hub.poll(ep)
            loop.drop = drop
            tokens = {bk: hub.current_fixture(bk, "prematch", fx.id, NOW)[2] for bk, fx in fixtures.items()}
            _, evidence, _, group, _ = _case(fixtures, tokens=tokens)
            sb, = main.classify_opportunities([group]).confirmed
            search = ArbSearch.__new__(ArbSearch)
            search.hub, search.revalidator = hub, rev
            family = {bk: hub.family(bk)["family"] for bk in fixtures}
            self.assertIsNone(search._block_reason(sb, evidence, NOW, 300., family))
            row = search._record(sb, False, 300., NOW, family, search._verified_confidence(sb), False)
            self.assertEqual(row["settlement"], "verified")
            lane = Lane.__new__(Lane)
            lane.search = search
            result = rev.revalidate_sync(row, sb, now=NOW)
            allowed = lane._publication_proof(row, result, result["allocation"], now=race.clock())
            if race.fail or drop or loop.fault:
                self.assertFalse(allowed, "Inspector confirmed the old price")
                self.assertNotEqual(result["status"], "confirmed")
                self.assertIsNotNone(search._block_reason(sb, evidence, race.clock(), 300., family))
            return allowed
        finally:
            rev.close()
            hub.close()

    def test_preapplied_publication(self):
        for path in ("scanner", "inspector"):
            for fault in (None, "gone", "timeout"):
                with self.subTest(path=path, fault=fault):
                    race = Race(interleave=False)
                    self.addCleanup(race.runner.stop)
                    loop = ReadLoop(race, fault)
                    with (patch("time.time", race.clock),
                          patch.object(runtime, "_REFRESH_COORDINATOR", RefreshCoordinator(clock=race.clock))):
                        allowed = (self.inspector(race, False, loop=loop) if path == "inspector"
                                   else self.scanner(race, True, False, loop=loop))
                    self.assertTrue(loop.ack.ok and loop.ack.receipt)
                    self.assertEqual((race.calls, loop.missing), (1, int(fault == "gone")))
                    self.assertEqual(allowed, fault is None)
                self.doCleanups()

    def paths(self, changes, *, fail=False, drop=False, interleave=True):
        for path in ("local", "remote", "inspector"):
            if path == "local" and drop:
                continue
            for change in changes:
                with self.subTest(path=path, change=change):
                    race = Race(change, fail=fail, interleave=interleave)
                    with (patch("time.time", race.clock),
                          patch.object(runtime, "_REFRESH_COORDINATOR", RefreshCoordinator(clock=race.clock))):
                        ok = (self.inspector(race, drop) if path == "inspector" else
                              self.scanner(race, path == "remote", drop))
                    self.assertEqual(race.calls, 1)
                    self.assertEqual(race.adapter._prematch_state["1"].last_auth_at, T1)
                    self.assertEqual(ok, change == "same" and not fail and not drop)

    def test_interleaved_price_is_never_actionable_after_failed_pump(self):
        self.paths(("cut", "suspend", "remove"), fail=True)

    def test_exact_receipt_delivery_after_failure_restores_only_current_price(self):
        for change in ("same", "cut", "suspend", "remove", "missing"):
            with self.subTest(change=change):
                race = Race(change, fail=True)
                loop = Loopback(race)
                reader = loop.reader()
                with patch.object(runtime, "_REFRESH_COORDINATOR", RefreshCoordinator(clock=race.clock)):
                    res = reader.refresh(REQUEST)
                self.assertFalse(res.ok or res.markets)
                self.assertEqual(race.runner.errors, 1)
                for _ in range(2):
                    reader.pump()
                    self.assertFalse(offered(reader.store.find_fixture("Tipos", "1")))
                race.adapter.collect = race.collect
                race.runner.pump()
                reader.pump()
                fx = reader.store.find_fixture("Tipos", "1")
                self.assertEqual(fx.confirmed_at, T1)
                self.assertEqual(offered(fx), change == "same")
                if change == "cut":
                    self.assertEqual(fx.markets[0].selections[0].price, 1.5)

    def test_applied_detail_and_authoritative_removal(self):
        self.paths(("same", "cut", "suspend", "remove", "missing"))

    def test_no_intervening_observation(self):
        self.paths(("same",), interleave=False)
        self.paths(("same",), interleave=False, fail=True)

    def test_dropped_consumer_delta_cannot_leave_actionable_selection(self):
        self.paths(("cut", "suspend", "remove"), drop=True)

    def test_partial_receipt_cannot_confirm_or_unblock_sibling(self):
        for local in (True, False):
            with self.subTest(local=local):
                race = Race(interleave=False)

                def partial():
                    b, = race.collect()
                    assert b.confirmed and len(b.selection_confirmed) == 2
                    return [replace(b, selection_confirmed=tuple(r for r in b.selection_confirmed if r[2] == "12"))]

                race.adapter.collect = partial
                with (patch.dict(runtime._RUNNERS, {"tipos": race.runner}, clear=True),
                      patch.object(runtime, "_REFRESH_COORDINATOR", RefreshCoordinator(clock=race.clock))):
                    call = runtime.refresh_local if local else race.runner.refresh
                    result = call(REQUEST)
                    self.assertFalse(result.ok)
                    self.assertFalse(result.markets or result.matched_requested_selections)
                    self.assertFalse(call(replace(REQUEST, force_fresh=False)).ok)
                    peer = call(replace(REQUEST, selection_ids=("12",), force_fresh=False))
                    self.assertEqual(peer.status, "fresh_enough")
                    self.assertEqual(peer.markets["31"]["selection_confirmed_at"], {"12": T1})
                self.assertFalse(offered(race.store.find_fixture("Tipos", "1")))
                race.adapter.collect = race.collect
                race.clock.t += 1
                race.put(race.clock())
                race.runner.pump()
                self.assertTrue(offered(race.store.find_fixture("Tipos", "1")))

    def test_same_time_wrong_content_does_not_match_detail(self):
        for change in ("price", "role", "fixture", "source", "stamp", "duplicate"):
            with self.subTest(change=change):
                race = Race("cut", interleave=False)

                def corrupt():
                    b, = race.collect()
                    fx, = b.fixtures
                    m, = fx.markets
                    home, away = m.selections
                    if change == "price":
                        home = replace(home, price=2.1)
                    if change == "role":
                        home, away = replace(home, role="away"), replace(away, role="home")
                    if change == "fixture":
                        fx = replace(fx, home="Someone Else")
                    if change == "source":
                        return [replace(b, source="other", kind="snapshot", after=None)]
                    if change == "stamp":
                        home = replace(home, extra={"confirmed_at": TM})
                    if change == "duplicate":
                        away = replace(away, id=home.id)
                    return [replace(b, fixtures=(replace(fx, markets=(replace(m, selections=(home, away)),)),))]

                race.adapter.collect = corrupt
                result = race.runner.refresh(REQUEST)
                self.assertFalse(result.ok)
                self.assertFalse(result.matched_requested_selections or result.markets)

    def test_adapter_ack_alone_cannot_confirm_an_independent_pump(self):
        for key in ("tipos", "fortuna", "monacobet"):
            with self.subTest(key=key):
                race = Race()
                race.adapter.info = infos()[key]
                book = race.adapter.info.bookmaker
                if key != "tipos":
                    race.store.apply(replace(race.store.changes("Tipos", "prematch"), bookmaker=book))

                def ack(fid, **kwargs):
                    race.clock.t = TM
                    race.put(TM)
                    race.clock.t = T1
                    if key == "tipos":
                        return True
                    return RefreshResult("", None, book, fid, "refreshed")

                race.adapter.refresh = ack
                race.adapter.collect = lambda: [replace(b, bookmaker=book) for b in race.collect()]
                result = race.runner.refresh(replace(REQUEST, bookmaker=book))
                self.assertFalse(result.ok)
                self.assertFalse(result.markets)
                self.assertFalse(offered(race.store.find_fixture(book, "1")))

    def test_clock_cutoff_and_exact_already_applied_detail(self):
        for at, accepted in ((NOW - .1, False), (NOW, True), (T1, True), (T1 + 1, False)):
            with self.subTest(at=at):
                race = Race(interleave=False)
                race.event = lambda fid: ({"Event": {"EventTree": _tree([(PATH, event())])}}, at)
                race.clock.t = NOW

                def applied_before_pump():
                    race.clock.t = T1
                    for batch in race.collect():
                        race.store.apply(batch)
                    return []

                race.adapter.collect = applied_before_pump
                self.assertEqual(race.runner.refresh(REQUEST).ok, accepted)

    def test_newer_result_wins_while_old_owner_is_awaiting_application(self):
        race = Race("cut", interleave=False)
        ready, release = threading.Event(), threading.Event()
        original = race.runner.pump

        def delayed():
            ready.set()
            self.assertTrue(release.wait(2))
            original()

        with ThreadPoolExecutor(1) as pool, patch.object(race.runner, "pump", delayed):
            first = pool.submit(race.runner.refresh, REQUEST)
            self.assertTrue(ready.wait(2))
            race.clock.t = T1 + 1
            race.put(race.clock())
            original()
            release.set()
            self.assertFalse(first.result().ok)
        self.assertTrue(offered(race.store.find_fixture("Tipos", "1")))

    def test_dropped_delta_recovery_and_unrelated_heartbeat(self):
        race = Race("cut")
        loop = Loopback(race)
        reader = loop.reader()
        loop.drop = True
        with patch.object(runtime, "_REFRESH_COORDINATOR", RefreshCoordinator(clock=race.clock)):
            result = reader.refresh(REQUEST)
        self.assertEqual(reader.errors, 0)
        self.assertFalse(result.ok)
        self.assertFalse(offered(reader.store.find_fixture("Tipos", "1")))
        before = reader.store.changes("Tipos", "prematch")
        for _ in range(2):
            epoch, seq = reader.store.cursor("Tipos", "prematch")
            heartbeat = c.Batch("Tipos", "prematch", epoch, seq, "delta", T1, c.Health(True, "ok"), after=seq)
            self.assertEqual(reader.store.apply(heartbeat).status, "applied")
            self.assertFalse(offered(reader.store.find_fixture("Tipos", "1")))
        self.assertEqual(reader.store.changes("Tipos", "prematch", before.epoch, before.seq).fixtures, ())
        loop.drop = False
        reader.pump()
        home, peer = reader.store.find_fixture("Tipos", "1").markets[0].selections
        self.assertTrue(home.offered and peer.offered)
        self.assertEqual((home.price, c.selection_stamp(home)), (1.5, T1))

    def test_remote_fresh_enough_requires_delivery_and_no_additional_http(self):
        race = Race("cut", interleave=False)
        loop = Loopback(race)
        reader = loop.reader()
        self.assertTrue(race.runner.refresh(REQUEST).ok)
        loop.drop = True
        req = replace(REQUEST, force_fresh=False)
        with patch.object(runtime, "_REFRESH_COORDINATOR", RefreshCoordinator(clock=race.clock)):
            self.assertFalse(reader.refresh(req).ok)
            self.assertFalse(offered(reader.store.find_fixture("Tipos", "1")))
            loop.drop = False
            res = reader.refresh(req)
        self.assertEqual(res.status, "fresh_enough")
        self.assertEqual(res.markets["31"]["prices"], {"11": 1.5})
        self.assertEqual(race.calls, 1)

    def test_partial_stream_without_target_and_recovery_via_normal_delta(self):
        race = Race("cut", interleave=False)
        loop = Loopback(race)
        reader = loop.reader()
        original = race.store.changes("Tipos", "prematch")

        def partial():
            yield c.Batch("Tipos", "prematch", original.epoch, original.seq, "snapshot", T1,
                          c.Health(True, "ok"), fixtures=(race.fx,))
            raise ValueError("partial stream")

        race.adapter.collect = partial
        self.assertFalse(race.runner.refresh(REQUEST).ok)
        reader.pump()
        self.assertFalse(offered(reader.store.find_fixture("Tipos", "1")))
        self.assertTrue(reader.store.find_fixture("Tipos", "1").markets[0].selections[1].offered)
        race.adapter.collect = race.collect
        race.adapter.resync("prematch")
        race.runner.pump()
        reader.pump()
        home, peer = reader.store.find_fixture("Tipos", "1").markets[0].selections
        self.assertTrue(home.offered and peer.offered)
        self.assertEqual((home.price, c.selection_stamp(home)), (1.5, T1))

    def test_resync_cannot_resurrect_a_superseded_price(self):
        race = Race("cut", fail=True)
        self.assertFalse(race.runner.refresh(REQUEST).ok)
        stale = race.store.entry_fixture("Tipos", "prematch", "1")
        self.assertEqual(stale.confirmed_at, TM)
        for seq, fixtures in enumerate(((), (stale,)), 1):
            batch = c.Batch("Tipos", "prematch", "new", seq, "snapshot", T1, c.Health(True, "ok"),
                            fixtures=fixtures)
            self.assertEqual(race.store.apply(batch).status, "applied")
            self.assertFalse(offered(race.store.find_fixture("Tipos", "1")))
        race.adapter.collect = race.collect
        race.adapter.resync("prematch")
        race.runner.pump()
        self.assertEqual(race.store.find_fixture("Tipos", "1").markets[0].selections[0].price, 1.5)

    def test_same_fixture_id_cannot_cross_runner_or_source(self):
        race = Race()
        self.assertFalse(race.runner.refresh(replace(REQUEST, bookmaker="NikeSK")).ok)
        with patch.dict(runtime._RUNNERS, {"first": race.runner, "second": Race().runner}, clear=True):
            self.assertFalse(runtime.refresh_local(REQUEST).ok)
        self.assertEqual(race.calls, 0)

    def test_pre_send_tipos_waiters_share_http_not_selection_proof(self):
        race = Race("remove", interleave=False)
        http = race.http = _PrematchHTTP("offline", {}, name="test", session=SimpleNamespace(headers={}))
        ready, release = threading.Event(), threading.Event()
        original = race.event

        def held(fid):
            ready.set()
            self.assertTrue(release.wait(2))
            with http._turn:
                http._seal()
            return original(fid)

        race.event = held
        with ThreadPoolExecutor(2) as pool:
            owner = pool.submit(race.runner.refresh, REQUEST)
            self.assertTrue(ready.wait(2))
            peer = pool.submit(race.runner.refresh, replace(REQUEST, selection_ids=("12",)))
            with http._turn:
                self.assertTrue(http._turn.wait_for(lambda: http._stats["joined"] == 1, 1))
            release.set()
            self.assertEqual(owner.result().status, "not_found")
            self.assertEqual(peer.result().status, "refreshed")
            self.assertEqual(peer.result().markets["31"]["selection_confirmed_at"], {"12": T1})
        self.assertEqual(race.calls, 1)

    def test_native_source_collision_and_ambiguous_raw_selection(self):
        race = Race()
        race.store.apply(replace(race.store.changes("Tipos", "prematch"), source="second"))
        self.assertFalse(race.runner.refresh(REQUEST).ok)
        self.assertEqual(race.calls, 0)
        race = Race(interleave=False)
        data = event()
        odds = data["GameGroups"][0]["Games"][0]["Details"][0]["OddsList"]
        odds.append(dict(odds[0], Rate=1.5))
        race.event = lambda fid: ({"Event": {"EventTree": _tree([(PATH, data)])}}, NOW)
        self.assertFalse(race.runner.refresh(REQUEST).ok)

    def test_shortcut_rejects_stale_sibling_and_post_request_access_stop(self):
        race = Race(interleave=False)
        race.clock.t = NOW
        race.put(NOW)
        batch, = race.collect()
        race.store.apply(replace(batch, selection_confirmed=tuple(r for r in batch.selection_confirmed if r[2] == "12")))
        req = replace(REQUEST, force_fresh=False)
        self.assertEqual(race.runner.refresh(req).status, "refreshed")
        self.assertEqual(race.calls, 1)
        self.assertEqual(race.runner.refresh(req).status, "fresh_enough")
        self.assertEqual(race.calls, 1)
        race = Race()
        original = race.collect

        def stopped():
            batches = original()
            if race.clock() == T1:
                race.adapter._stop.set()
            return batches

        race.adapter.collect = stopped
        self.assertEqual(race.runner.refresh(REQUEST).status, "source_unavailable")

    def test_reject_foreign_or_missing_ack_evidence_after_successful_poll(self):
        for field in ("bookmaker", "fixture_id", "candidate_id", "request_id", "receipt", "markets"):
            with self.subTest(field=field):
                race = Race()
                loop = Loopback(race)
                reader = loop.reader()
                post = loop.post

                def tamper(*args, **kwargs):
                    response = post(*args, **kwargs)
                    response._content = dumps({**response.json(), field: "foreign"}).encode()
                    return response

                loop.post = tamper
                with patch.object(runtime, "_REFRESH_COORDINATOR", RefreshCoordinator(clock=race.clock)):
                    res = reader.refresh(REQUEST)
                self.assertFalse(res.ok or res.matched_requested_markets or res.markets)

    def test_bad_ack_cannot_leave_the_prior_price_actionable_when_the_delta_is_lost(self):
        for field in ("request_id", "empty", "wrong_cell", "legacy_removal"):
            with self.subTest(field=field):
                race = Race("remove" if field == "legacy_removal" else "cut")
                loop = Loopback(race)
                reader = loop.reader()
                loop.drop = True
                post = loop.post

                def tamper(*args, **kwargs):
                    response = post(*args, **kwargs)
                    body = response.json()
                    if field == "request_id":
                        body[field] = "foreign"
                    elif field == "legacy_removal":
                        del body["receipt"]
                    elif field == "empty":
                        body["receipt"]["cells"] = []
                    else:
                        body["receipt"]["cells"][0][1] = "12"
                    response._content = dumps(body).encode()
                    return response

                loop.post = tamper
                with patch.object(runtime, "_REFRESH_COORDINATOR", RefreshCoordinator(clock=race.clock)):
                    self.assertFalse(reader.refresh(REQUEST).ok)
                reader.pump()
                fx = reader.store.find_fixture("Tipos", "1")
                self.assertFalse(offered(fx))
                self.assertTrue(fx.markets[0].selections[1].offered)

    def test_adapter_cannot_contradict_its_own_receipt(self):
        race = Race()
        original = race.adapter.refresh

        def wrong_claim(fid, *, capture, **kwargs):
            self.assertTrue(original(fid, capture=capture, **kwargs))
            return RefreshResult("", None, "Tipos", fid, "refreshed", fixture_confirmed_at=TM,
                                 markets={"31": {"prices": {"11": 1.5}}})

        race.adapter.refresh = wrong_claim
        result = race.runner.refresh(REQUEST)
        self.assertFalse(result.ok or result.markets or result.matched_requested_selections)
        self.assertEqual(race.calls, 1)

    def test_native_market_only_and_untargeted_requests_keep_their_contract(self):
        for mids in (("31",), ()):
            with self.subTest(markets=mids):
                race = Race()
                req = replace(REQUEST, selection_ids=(), market_ids=mids)
                self.assertTrue(race.runner.refresh(req).ok)
                self.assertEqual(race.runner.refresh(replace(req, force_fresh=False)).status, "fresh_enough")
                self.assertEqual(race.calls, 1)

    def test_event_refresh_with_unrelated_suspended_market(self):
        race = Race(interleave=False)
        data = event()
        details = data["GameGroups"][0]["Games"][0]["Details"]
        details.append(dict(details[0], ID=32, Suspended=True))
        race.event = lambda fid: ({"Event": {"EventTree": _tree([(PATH, data)])}}, T1)
        race.clock.t = T1
        result = race.runner.refresh(replace(REQUEST, market_ids=(), selection_ids=()))
        self.assertEqual(result.status, "refreshed")
        self.assertEqual(result.markets["32"]["status"], c.SUSPENDED)

    def fortuna(self):
        from ..bookmakers.fortuna.adapter import FortunaAdapter
        from ..fortuna import tests_prematch as f

        tid, fid = "ufo:tour:test-c4", "ufo:mtch:test"
        clock = f.Clock(NOW)
        fake = f.FakeFortuna(
            sports=f._sports_only_hockey(1),
            tournaments={f.HOCKEY: f._tournaments_payload([(tid, "Test", 1, ("MATCHES",), f.HOCKEY)])},
            matches={tid: f._matches_payload(tid, [
                f._fixture(fid, "A - B", "A", "B", int(START * 1000), tid)])},
            detail={fid: [f._market("m1", fid)]})
        engine = f.engine_for(fake, clock, f.PrematchConfig(markets="detail", workers=1))
        engine.run_cycle(clock.t + 100)
        runner = runtime.Runner(FortunaAdapter(engine, clock=clock, threads=False), OddsStore(clock))
        self.addCleanup(runner.stop)
        runner.pump()
        req = RefreshRequest("FortunaSK", fid, market_ids=("m1",), selection_ids=("m1-1",), force_fresh=True)
        clock.tick()
        return clock, fake, engine, runner, req

    def test_real_fortuna_detail_is_bound_to_engine_outcome(self):
        clock, fake, engine, runner, req = self.fortuna()
        fid = req.fixture_id
        hit = runner.refresh(req)
        self.assertEqual(hit.status, "refreshed", hit.error)
        self.assertEqual(hit.markets["m1"]["selection_confirmed_at"], {"m1-1": clock()})
        # A partial overview may retain the detail at exactly the same timestamp.
        # That retained market was absent from the source response to this request.
        from ..fortuna.prematch import _FetchOutcome
        partial = _FetchOutcome(fid, True, (), "overview", clock(), clock(), typed=True, side=True)
        with patch.object(engine, "_fetch_unit", return_value=([partial], [])):
            self.assertFalse(runner.refresh(req).ok)
        clock.tick()
        with patch.object(runner.adapter, "collect", return_value=[]):
            self.assertFalse(runner.refresh(req).ok)
        runner.pump()
        self.assertTrue(runner.store.find_fixture("FortunaSK", fid).markets[0].selections[0].offered)

    def test_fortuna_waiters_share_only_observed_selections_within_their_cutoff(self):
        for scenario in ("same", "other", "absent", "late", "invalid"):
            with self.subTest(scenario=scenario):
                clock, fake, engine, runner, req = self.fortuna()
                req = replace(req, force_fresh=False, max_confirmed_age_sec=.5)
                other = "m1-1" if scenario == "same" else "absent" if scenario == "absent" else "m1-2"
                if scenario == "invalid":
                    fake.detail[req.fixture_id][0]["outcomes"] = None
                sent, release = threading.Event(), threading.Event()
                fetch = engine._fetch_unit
                before = engine.http.total

                def hold(*args, **kwargs):
                    outcome = fetch(*args, **kwargs)
                    sent.set()
                    self.assertTrue(release.wait(3))
                    return outcome

                with patch.object(engine, "_fetch_unit", hold), ThreadPoolExecutor(1) as pool:
                    first = pool.submit(runner.refresh, req)
                    self.assertTrue(sent.wait(2))
                    if scenario == "late":
                        clock.tick(.1)
                    if scenario == "same":
                        done, _ = next(iter(runner._refresh_coord._inflight.values()))
                    else:
                        _, done, _ = engine._refresh_inflight[req.fixture_id]
                    wait = done.wait
                    with patch.object(done, "wait", lambda timeout: release.set() or wait(timeout)):
                        second = runner.refresh(replace(req, request_id="second", selection_ids=(other,)))
                    owner = first.result()
                self.assertEqual(engine.http.total - before, 1)
                self.assertEqual(owner.ok, scenario != "invalid")
                self.assertEqual(second.request_id, "second")
                if scenario in ("late", "invalid"):
                    self.assertFalse(second.ok or second.markets)
                else:
                    self.assertEqual(second.status, "not_found" if scenario == "absent" else "refreshed")
                    self.assertEqual(second.receipt.at, NOW + 1)
                    self.assertEqual(second.receipt.cells[0][:2], ("m1", other))
                    if second.ok:
                        self.assertEqual(second.markets["m1"]["selection_confirmed_at"], {other: NOW + 1})
            self.doCleanups()

    def test_forced_fortuna_waiter_cannot_borrow_a_request_already_sent(self):
        clock, fake, engine, runner, req = self.fortuna()
        send = fake.get
        entered, release = threading.Event(), threading.Event()
        starts = []

        def held(*args, **kwargs):
            starts.append(clock())
            if len(starts) == 1:
                entered.set()
                self.assertTrue(release.wait(3))
            return send(*args, **kwargs)

        with patch.object(fake, "get", held), ThreadPoolExecutor(1) as pool:
            owner = pool.submit(runner.refresh, req)
            self.assertTrue(entered.wait(2))
            clock.tick(.1)
            done, _ = next(iter(runner._refresh_coord._inflight.values()))
            wait = done.wait
            try:
                with patch.object(done, "wait", lambda timeout: release.set() or wait(timeout)):
                    follower = runner.refresh(replace(req, request_id="later"))
            finally:
                release.set()
            first = owner.result()
        self.assertEqual(starts, [NOW + 1, clock()])
        self.assertTrue(follower.ok and not follower.deduplicated)
        self.assertFalse(first.ok)  # late response predates the applied request

    def test_fortuna_filtered_overview_cannot_withdraw_a_retained_market(self):
        clock, fake, engine, runner, req = self.fortuna()
        from ..fortuna.prematch import _FetchOutcome
        self.assertTrue(runner.refresh(req).ok)  # same clock as the following filtered response
        m = engine.view(req.fixture_id).markets[0]
        partial = _FetchOutcome(req.fixture_id, True, (replace(m, id="m2", received_at=clock()),),
                                "overview", clock(), clock(), typed=True, side=True)
        with patch.object(engine, "_fetch_unit", return_value=([partial], [])):
            result = runner.refresh(replace(req, market_ids=("m2",)))
        self.assertTrue(result.ok, result.error)
        self.assertFalse(result.receipt.scope.complete)
        self.assertEqual([row[0] for row in result.receipt.scope.markets], ["m2"])
        kept = next(m for m in runner.store.refresh_fixture(req.bookmaker, req.fixture_id).markets if m.id == "m1")
        self.assertTrue(kept.selections[0].offered)

    def test_internal_type_error_is_not_a_legacy_signature(self):
        calls = []

        def broken(fid, **kwargs):
            calls.append(fid)
            raise TypeError("inside adapter")

        with self.assertRaises(TypeError):
            call_adapter_refresh(SimpleNamespace(refresh=broken), REQUEST)
        self.assertEqual(calls, ["1"])
        self.assertTrue(call_adapter_refresh(SimpleNamespace(refresh=lambda fid: fid == "1"), REQUEST))

    def test_follower_cannot_borrow_pre_waiter_receipt(self):
        race = Race(interleave=False)
        coord = RefreshCoordinator(clock=race.clock)
        ready, release = threading.Event(), threading.Event()
        pump = race.runner.pump

        def delayed():
            ready.set()
            self.assertTrue(release.wait(2))
            pump()

        def invoke():
            return coord.execute(replace(REQUEST, force_fresh=False), native=True,
                                 get_current=lambda: race.store.find_fixture("Tipos", "1"),
                                 get_source_state=lambda: ("HEALTHY", True), perform_refresh=race.runner.refresh,
                                 wait_inflight=lambda e: release.set() or e.wait(2))

        with ThreadPoolExecutor(1) as pool, patch.object(race.runner, "pump", delayed):
            owner = pool.submit(invoke)
            self.assertTrue(ready.wait(2))
            race.clock.t = T1 + .1
            follower = invoke()
            self.assertTrue(owner.result().ok)
        self.assertEqual(race.calls, 1)
        self.assertTrue(follower.deduplicated)
        self.assertFalse(follower.ok)
