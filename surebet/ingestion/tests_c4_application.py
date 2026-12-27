"""C4: an independent Tm receipt must not stand in for the requested T1 detail."""
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from json import dumps
from types import SimpleNamespace
from unittest.mock import patch

import requests

from .. import config, main, publication
from ..bookmakers.tipos.adapter import TiposAdapter, _PrematchHTTP
from ..bookmakers.tipos.tests import Clock, _tree
from ..inspector.arb import ArbSearch, Lane
from ..inspector.hub import Endpoint, Hub
from ..inspector.revalidator import ArbRevalidator
from ..publication_tests import NOW, START, _case, _duo
from . import contract as c, runtime, wire
from .refresh import RefreshCoordinator, RefreshRequest, RefreshResult, call_adapter_refresh
from .registry import infos
from .store import OddsStore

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

    def __init__(self, race):
        self.race = race

    def post(self, url, *, json, **kw):
        if url.endswith("boost"):
            return SimpleNamespace(close=lambda: None)
        req = RefreshRequest.from_json(json)
        assert req.bookmaker == "Tipos"
        with patch.dict(runtime._RUNNERS, {"tipos": self.race.runner}, clear=True):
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


class Application(unittest.TestCase):
    def scanner(self, race, remote, drop):
        fixtures = race.pair()
        loop = Loopback(race)
        runner = loop.reader() if remote else race.runner
        store = runner.store
        if remote:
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
            if race.fail or drop:
                self.assertFalse(allowed, "Scanner published the old price")
                self.assertFalse(main._publication_guard(None, {})(sb), "next cycle reused Tm")
                self.assertFalse(offered(store.find_fixture("Tipos", "1")))
            return allowed

    def inspector(self, race, drop):
        fixtures = race.pair()
        loop, ep = Loopback(race), Endpoint("offline", "fixture")
        hub = Hub([ep], {k: infos()[k.lower().replace("sk", "")] for k in fixtures}, clock=race.clock, http=loop)
        rev = ArbRevalidator(hub, clock=race.clock, auto_enabled=False, parallel_legs=False)
        try:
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
            if race.fail or drop:
                self.assertFalse(allowed, "Inspector confirmed the old price")
                self.assertNotEqual(result["status"], "confirmed")
                self.assertIsNotNone(search._block_reason(sb, evidence, race.clock(), 300., family))
            return allowed
        finally:
            rev.close()
            hub.close()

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

    def test_real_fortuna_detail_is_bound_to_engine_outcome(self):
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
        self.addCleanup(engine.close)
        engine.run_cycle(clock.t + 100)
        runner = runtime.Runner(FortunaAdapter(engine, clock=clock, threads=False), OddsStore(clock))
        runner.pump()
        req = RefreshRequest("FortunaSK", fid, market_ids=("m1",), selection_ids=("m1-1",), force_fresh=True)
        clock.tick()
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
