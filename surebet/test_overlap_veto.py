"""C3 musí zohľadniť operátorský zákaz uložený medzi výpočtom a kontrolou skenu."""
from __future__ import annotations

import time
from contextlib import closing
from unittest.mock import patch

from . import config, match_store
from .bookmakers.fortuna import INFO as FORTUNA
from .bookmakers.nike import INFO as NIKE
from .bookmakers.tipos import INFO as TIPOS
from .fortuna.parse import parse_fixture
from .fortuna.prematch import PrematchConfig, PrematchEngine
from .ingestion.contract import Market, Selection, to_json
from .ingestion.overlap import OverlapConsumer
from .ingestion.tests import W2, fix, snap
from .inspector import arb
from .inspector.hub import Endpoint, Hub
from .inspector.overlap_export import OverlapProducer
from .review_queue import ReviewQueue
from .test_esport_publication import _ProfileCase


class OverlapVetoTests(_ProfileCase):
    def setUp(self):
        super().setUp()
        listed = {(info.bookmaker, "prematch") for info in (FORTUNA, NIKE, TIPOS)}
        self.hub = Hub([Endpoint("offline", "fixture", listed=listed)], {}, clock=time.time)
        self.addCleanup(self.hub.close)
        self.queue = ReviewQueue("review.sqlite3", registry_path=config.MATCH_STORE_FILE)
        self.producer = OverlapProducer(clock=time.time)
        self.search = arb.ArbSearch(self.hub, clock=time.time, profiles=self.profiles,
                                    overlap_producer=self.producer, review_queue=self.queue)
        self.search.revalidator.auto_enabled = False
        self.addCleanup(self.search.revalidator.close)
        self.addCleanup(self.search.stop)
        self.lane = self.search.lanes["A"]
        self.consumer = OverlapConsumer(clock=time.time)
        self.engine = PrematchEngine(None, PrematchConfig(tiers=((None, 100),), fit=False),
                                     clock=time.time, overlap=self.consumer)
        self.fixture = parse_fixture({"id": "f", "kind": "PREMATCH"}, "REST", self.now)

    def _push(self, info, fid, *, dt=0, anchor=True, profitable=True, control=False, sport="tennis"):
        ns = "nike-betradar" if info == NIKE else "sportradar"

        def fixture(key, home, away, start, ref):
            market = Market("winner", "Zápas", (
                Selection("1", home, 2.08 if profitable and info == FORTUNA else 1.86,
                          role="home", extra={"confirmed_at": self.now}),
                Selection("2", away, 2.08 if profitable and info != FORTUNA else 1.86,
                          role="away", extra={"confirmed_at": self.now})),
                semantics=W2, observed_at=self.now, confirmed_at=self.now)
            return fix(key, [market], self.now, home, away, sport, start=self.now + start,
                       refs={ns: ref} if ref else {})

        items = [fixture(fid, "Coral Falcons", "Silver Pines", 3600 + dt, "853331" if anchor else None)]
        if control:
            items.append(fixture(fid + "2", "Alder Bay", "Copper Glen", 7200, "853332"))
        batch = snap(items, self.now, book=info.bookmaker)
        result = self.hub.push(info.bookmaker, "prematch", to_json(batch), arrived=self.now)
        self.assertEqual(result.status, "applied")

    def _scan(self, change=None):
        compute = self.lane.compute

        def compute_then_change(inp):
            comp = compute(inp)
            if change:
                change()
                self.assertNotEqual(inp.evidence.revision, match_store.evidence_snapshot(now=self.now).revision)
            return comp

        with patch.object(self.lane, "compute", compute_then_change):
            self.search.run_once()
        snapshot = self.producer.latest()
        self.assertTrue(self.consumer.apply(snapshot))
        self.assertEqual(self.engine.refresh_interval(self.fixture, self.now, "detail", hot=False), 100)
        return snapshot

    def _report(self, pair):
        row, = [r for r in self.lane.view(True) if r["state"] == "active"
                and any(leg["fixture"] == "f" for leg in r["legs"])]
        result = self.search.report_incorrect_match(row["key"])
        self.assertTrue(result["ok"] and result["override_recorded"] and result["review_done"])
        self.assertIn(pair, match_store.evidence_snapshot(now=self.now).denied)
        self.assertEqual(self.lane.opps[row["key"]]["state"], "invalid")

    def _deny(self, pair):
        with closing(match_store.MatchStore(config.MATCH_STORE_FILE, panel=True)) as store:
            store.add_override("pair", pair, "different")

    def _pair(self, dt):
        self._push(FORTUNA, "f", control=True)
        self._push(NIKE, "n", dt=dt, control=True)
        before = self._scan()
        self.assertEqual(self.engine.refresh_interval(self.fixture, self.now, "detail"), 35)
        for book, fid in ((FORTUNA.bookmaker, "f"), (NIKE.bookmaker, "n")):
            entry = before["books"][book][fid]
            self.assertEqual(entry["identity_provenance"], "verified_anchor")
            self.assertTrue(entry["active_arb_candidate"])
        pair = "FortunaSK:f|NikeSK:n"
        after = self._scan(lambda: self._report(pair))
        proposal, = self.queue.list_proposals(category="identity")
        self.assertEqual(proposal["native_identifiers"]["pair_key"], pair)
        active, = [r for r in self.lane.view(True) if r["state"] == "active"]
        self.assertCountEqual([leg["fixture"] for leg in active["legs"]], ["f2", "n2"])
        self.assertTrue(active["identity_verified"])
        self.assertGreater(after["version"], before["version"])
        self.assertEqual(self.engine.refresh_interval(self.fixture, self.now, "detail"), 100)
        self.assertEqual(after["revoked_ids"], pair.split("|"))
        self.assertEqual(after["books"], {b: {fid: before["books"][b][fid]}
                                          for b, fid in ((FORTUNA.bookmaker, "f2"), (NIKE.bookmaker, "n2"))})
        self.assertEqual(self._scan()["books"], after["books"])

    def test_operator_veto_same_start(self):
        self._pair(0)

    def test_operator_veto_anchor_bridge(self):
        self._pair(60)

    def test_nonfounder_pair_revokes_whole_group_without_opportunity(self):
        self._push(FORTUNA, "f", profitable=False)
        self._push(NIKE, "n", profitable=False)
        self._push(TIPOS, "t", profitable=False)
        before = self._scan()
        self.assertEqual(before["stats"]["verified_entries"], 3)
        self.assertFalse(self.lane.opps)

        after = self._scan(lambda: self._deny("NikeSK:n|Tipos:t"))
        self.assertEqual(after["revoked_ids"], ["FortunaSK:f", "NikeSK:n", "Tipos:t"])
        self.assertFalse(after["books"])

    def test_veto_without_identity_proof_removes_only_diagnostic_hint(self):
        self._push(FORTUNA, "f", anchor=False, profitable=False, sport="volleyball")
        self._push(NIKE, "n", anchor=False, profitable=False, sport="volleyball")
        before = self._scan()
        self.assertEqual(before["stats"]["diagnostic_entries"], 2)
        self.assertEqual(self.engine.refresh_interval(self.fixture, self.now, "detail"), 100)
        after = self._scan(lambda: self._deny("FortunaSK:f|NikeSK:n"))
        self.assertFalse(after["books"])
        self.assertEqual(after["revoked_ids"], ["FortunaSK:f", "NikeSK:n"])

    def test_vetoed_diagnostic_cannot_boost_unrelated_verified_pair(self):
        self._push(FORTUNA, "f")
        self._push(NIKE, "n", profitable=False)
        self._push(TIPOS, "t", dt=30, anchor=False)
        before = self._scan()
        self.assertEqual(before["stats"]["diagnostic_entries"], 1)
        after = self._scan(lambda: self._report("FortunaSK:f|Tipos:t"))
        self.assertEqual(after["stats"]["verified_entries"], 2)
        self.assertEqual(after["revoked_ids"], ["Tipos:t"])
        self.assertEqual(self.engine.refresh_interval(self.fixture, self.now, "detail"), 70)
        for rows in after["books"].values():
            for entry in rows.values():
                self.assertFalse(entry["active_arb_candidate"])
                self.assertIsNone(entry["best_profit_pct"])

    def test_missing_registry_revokes_identity_without_opportunity(self):
        self._push(FORTUNA, "f", profitable=False)
        self._push(NIKE, "n", profitable=False)
        self._scan()
        self.assertEqual(self.engine.refresh_interval(self.fixture, self.now, "detail"), 70)
        after = self._scan(lambda: self.enterContext(patch.object(config, "MATCH_STORE_FILE", "absent.sqlite3")))
        self.assertEqual(self.engine.refresh_interval(self.fixture, self.now, "detail"), 100)
        self.assertEqual(after["revoked_ids"], ["FortunaSK:f", "NikeSK:n"])

    def test_withdrawn_evidence_drops_only_affected_identity(self):
        binding = (config.MATCH_STORE_FILE, "external", NIKE.bookmaker, "prematch", "tennis",
                   "nike-betradar:853331")
        match_store.record_verified_binding(*binding, "fixture-1", provenance="test", author="offline")
        self._push(FORTUNA, "f", profitable=False, control=True)
        self._push(NIKE, "n", profitable=False, control=True)
        before = self._scan()
        self.assertEqual(before["stats"]["verified_entries"], 4)
        after = self._scan(lambda: match_store.revoke_verified_binding(*binding, author="offline"))
        self.assertEqual(after["revoked_ids"], ["FortunaSK:f", "NikeSK:n"])
        self.assertEqual(after["stats"]["verified_entries"], 2)

    def test_no_extra_proof_or_cohort_lookup_for_unaffected_groups(self):
        self._push(FORTUNA, "f", profitable=False)
        self._push(NIKE, "n", profitable=False)

        with patch.object(arb, "current_cohort", wraps=arb.current_cohort) as lookup, \
                patch.object(arb, "verify_event_group", wraps=arb.verify_event_group) as verify:
            before = self._scan()
            self.assertEqual(before["stats"]["verified_entries"], 2)
            after = self._scan(lambda: self._deny("FortunaSK:other|NikeSK:other"))
            self.assertEqual(after["books"], before["books"])
            unrelated = self._scan(lambda: match_store.record_verified_binding(
                config.MATCH_STORE_FILE, "external", TIPOS.bookmaker, "prematch", "tennis",
                "sportradar:853331", "other", provenance="test", author="offline"))
            self.assertEqual(unrelated["books"], before["books"])
        lookup.assert_not_called()
        verify.assert_not_called()
