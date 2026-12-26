"""Offline regressions for the two local PREMATCH views."""
import threading
from dataclasses import replace
from unittest.mock import patch

from ..ingestion.contract import Batch, Health
from ..ingestion.refresh import RefreshRequest
from .authority import Mirror
from .markets import project
from .tests import BOOK, MAC, Harness, fixture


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
