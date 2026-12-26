"""Offline regressions for the two local PREMATCH views."""
import threading
from dataclasses import replace
from unittest.mock import patch

from ..ingestion.contract import Batch, Health, selection_stamp
from ..ingestion.refresh import RefreshRequest
from ..ingestion.store import OddsStore
from .authority import Authority, BACKSTOP, Mirror
from .markets import project
from .tests import BOOK, MAC, Harness, fixture
from .tests_pair import Loopback
from .worker import Worker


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

        def capture(offsets):
            item = _item(detail=True, fid=AB)
            raw = next(f for f in item["data"]["fx"] if str(f["id"]) == AB)
            for _, _, m in _mk_rows(raw):
                for i, outcome in enumerate(m.get("outcomes") or ()):
                    if offsets and offsets[i % len(offsets)] is not None:
                        outcome["coop_observed_at"] = item["started_at"] + offsets[i % len(offsets)]
            src = CaptureSource(clock=lambda: DETAIL_AT)
            self.assertIsNone(src.accept(item))
            fx = next(f for f in src.collect()[0].fixtures if f.id == AB)
            m = next(m for m in fx.markets if m.semantics and m.status == "open"
                     and len(m.selections) >= 2 and all(s.offered for s in m.selections))
            return fx, m, item["started_at"]

        for offsets in ((), (0, None), (0, .1), (0, -1)):
            fx, m, _ = capture(offsets)
            self.assertIsNone(selection_stamp(m.selections[1]))
            with self.assertRaises(ValueError):
                project(fx, m)
        fx, m, at = capture((0,))
        self.assertEqual({selection_stamp(s) for s in m.selections}, {at})
        self.assertEqual({c["at"] for c in project(fx, m)["cells"]}, {at})

    def test_tipos_full_pass_unchanged_receipts_and_forced_c4_through_wire(self):
        from ..bookmakers.tipos.tests import CAPTURE_AT, Clock, FakeClient, adapter_for
        from ..ingestion.runtime import Runner

        clock = Clock(CAPTURE_AT)
        cap = {"tipos": 5.}.get
        auth = Authority(self.root, cap, clock=clock, monotonic=clock)
        clock.t += 22
        adapter = adapter_for(FakeClient(("31",), clock, live=None), clock, live_sec=0)
        self.addCleanup(adapter.stop)
        upstream = OddsStore(clock=clock)
        runner = Runner(adapter, upstream)

        def verify(req):
            self.assertTrue(worker.permit())
            clock.t += .01
            return runner.refresh(req)

        producer = self.endpoint("tipos", upstream, "prematch", verify)
        worker = Worker("tipos", cap, lambda op, body: auth.call(BACKSTOP, op, body),
                        producer, authority=auth, clock=clock)
        worker.heartbeat()
        self.assertTrue(worker.permit())
        adapter.cycle()
        runner.pump()
        self.assertGreater(worker.pump(), 0)
        fx, m = next((f, m) for f in upstream.sources("Tipos", clock())[0].fixtures
                     if f.start and f.start > clock() and f.complete and not f.identity_conflict
                     for m in f.markets if m.semantics and m.status == "open" and m.selections
                     and all(s.offered for s in m.selections))
        sid = m.selections[0].id
        self.assertIsNone(m.confirmed_at)
        self.assertIsNotNone(auth.store.find_fixture("Tipos", fx.id))
        clock.t += .25
        self.assertTrue(worker.permit())
        adapter.cycle()
        runner.pump()
        delta = upstream.changes("Tipos", "prematch", **producer.cursor)
        self.assertFalse(delta.fixtures)
        self.assertTrue(delta.selection_confirmed)
        self.assertGreater(worker.pump(), 0)
        current = auth.store.find_fixture("Tipos", fx.id)
        self.assertEqual(next(x for x in current.markets if x.id == m.id).confirmed_at, clock())
        clock.t += .25
        req = RefreshRequest("Tipos", fx.id, market_ids=(m.id,), selection_ids=(sid,),
                             force_fresh=True, deadline_ms=2500)
        out = []
        job = threading.Thread(target=lambda: out.append(auth.refresh(req)))
        job.start()
        self.addCleanup(job.join, 3)
        self.assertTrue(auth.pending.wait(1))
        worker.heartbeat()
        self.assertGreater(worker.pump(), 0)
        job.join(3)
        self.assertTrue(out[0].ok, out[0].status)
        self.assertEqual(out[0].markets[m.id]["selection_confirmed_at"], {sid: clock()})
        self.assertEqual(out[0].markets[m.id]["prices"], {sid: m.selections[0].price})

    def test_complete_market_needs_all_matching_native_cell_receipts(self):
        fx = replace(fixture(self.t), observed_at=self.t)
        m = replace(fx.markets[0], confirmed_at=None)
        self.assertEqual(project(fx, m)["at"], self.t)
        for bad in (replace(fx, complete=False), replace(fx, extra={"header_only_confirm": True}),
                    replace(fx, confirmed_at=self.t + 1), replace(fx, observed_at=self.t - 1)):
            with self.assertRaises(ValueError):
                project(bad, m)
        with self.assertRaises(ValueError):
            project(fx, replace(m, selections=(m.selections[0], replace(m.selections[1], extra={}))))
