"""C4: odstránenie a návrat zápasu medzi dvoma skenmi Inspectora."""
import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from ..ingestion import contract, refresh
from ..match_store import EvidenceSnapshot
from . import arb
from .arb_history import ArbHistory, _decode
from .devsource import _totals
from .hub import Endpoint, Hub
from .revalidator import ArbRevalidator, _proof_matches
from .tests import _Clock, _manual_arb_run
from .tests_compare import _guard

NOW = 1_800_000_000.0
BOOKS = ("FortunaSK", "Tipos")


def _offer(book, stamp):
    over = book == BOOKS[0]
    m = _totals(2.5, 2.1 if over else 1.8, 1.8 if over else 2.1)
    names = ("Viac ako 2.5", "Menej ako 2.5") if over else ("Nad (2.5)", "Pod (2.5)")
    m = replace(m, confirmed_at=stamp, observed_at=stamp, type_id="ufo:mtyp:00-0u" if over else "25",
                name=m.name if over else "Celkový počet gólov",
                selections=tuple(replace(s, name=name, extra={"confirmed_at": stamp})
                                 for s, name in zip(m.selections, names)))
    return contract.Fixture("1", "Alfa FC - Beta United", "soccer", stamp, 300.0, (m,), sport="soccer",
                            competition="Liga", home="Alfa FC", away="Beta United", start=NOW + 3600,
                            refs={"sportradar": "999"})


class MatchContinuity(unittest.TestCase):
    def setUp(self):
        self.clock = _Clock(NOW)
        self.enterContext(patch.object(arb, "evidence_snapshot", return_value=EvidenceSnapshot(NOW, True, (), frozenset())))
        ep = Endpoint("offline", "synthetic")
        self.hub = self.enterContext(closing(Hub([ep], {}, self.clock)))
        self.batches, self.requests = {}, []
        for book in BOOKS:
            ep.listed.add((book, "prematch"))
            self.push(book, _offer(book, NOW))
        self.hub._refresh_fn = self.refresh
        path = str(Path(self.hub.history_dir) / "episodes.sqlite3")
        hist = self.enterContext(closing(ArbHistory(path, clock=self.clock)))
        self.db = self.enterContext(closing(sqlite3.connect(path)))
        self.rev = self.enterContext(closing(ArbRevalidator(self.hub, clock=self.clock, max_workers=1)))
        self.search = arb.ArbSearch(self.hub, self.clock, revalidator=self.rev, history=hist, guard=_guard(self.clock))
        self.search._hub_computing = True  # ručné skeny bez plánovania zobudení
        self.search.set_compare(enabled=True)
        self.enterContext(_manual_arb_run(self.search))
        self.scan()
        self.key, = self.search.opps
        self.original = self.rev.state_for(self.key)
        self.assertTrue(self.search.opps[self.key]["publication_verified"])
        self.assertEqual(self.requests, [])

    def push(self, book, fx=None, *, remove=False):
        prev = self.batches.get(book)
        b = contract.Batch(book, "prematch", "test", prev.seq + 1 if prev else 1,
                           contract.DELTA if prev else contract.SNAPSHOT, self.clock(), contract.Health(True, "ok"),
                           after=prev.seq if prev else None, fixtures=(fx,) if fx else (), removed=("1",) if remove else ())
        self.assertEqual(self.hub.push(book, b.source, contract.to_json(b)).status, "applied")
        self.batches[book] = b

    def refresh(self, book, source, req):
        self.requests.append(book)
        fx = _offer(book, self.clock())
        self.push(book, fx)
        markets, _, _ = refresh.extract_market_confirmations(
            fx, market_ids=req.market_ids, selection_ids=req.selection_ids)
        return refresh.RefreshResult(req.request_id, req.candidate_id, book, "1", refresh.STATUS_REFRESHED,
                                     markets=markets, matched_requested_markets=True, matched_requested_selections=True)

    def scan(self):
        # Spusti skutočný C4 job až po prvom zápise oboch dráh. Inak B môže
        # oprávnene prevziať už nový dôkaz A počas svojho prvého zápisu.
        jobs = []
        with patch.object(self.rev._pool, "submit", lambda fn, *args: jobs.append((fn, args))):
            self.search.run_once()
        for fn, args in jobs:
            fn(*args)
        self.assertIsNone(self.search.error)
        self.assertIsNone(self.search.lanes["B"].error)

    def check_return(self, book=BOOKS[0]):
        self.scan()
        current = self.hub.current_fixture(book, "prematch", "1", self.clock(), market_id="ou2.5")[2]
        proof = self.rev.state_for(self.key)
        self.assertEqual(proof["completed_at"], self.clock())
        self.assertEqual(next(p["continuity"] for p in proof["legs"] if p["bookmaker"] == book), current)
        for lane in ("A", "B"):
            row = self.search.lanes[lane].opps[self.key]
            old, new = self.db.execute(
                "SELECT state,end_cause,publication_verified,identity_verified,first_data FROM episodes "
                "WHERE lane=? AND key=? ORDER BY id", (lane, self.key)).fetchall()
            self.assertEqual(old[:4], ("invalid", "continuity_changed", 0, 0))
            first = _decode(new[4])
            self.assertEqual(new[0], "active")
            self.assertGreater(row["active_since"], NOW)
            self.assertEqual(first["active_since"], row["active_since"])
            self.assertEqual(first["first_seen"], row["active_since"])
            self.assertEqual(first["detected_at"], self.clock())
            self.assertEqual(first["verified_at"], self.clock())
            self.assertFalse(first["publication_verified"])
            self.assertIsNone(first["confirmed_at"])
            self.assertEqual(first["revalidation"]["status"], "detected")
        self.assertEqual(self.db.execute(
            "SELECT state,publication_verified FROM transitions WHERE lane='A' ORDER BY id DESC LIMIT 3"
        ).fetchall(), [("active", 1), ("active", 0), ("invalid", 0)])
        for _ in range(2):
            state = self.search.state()
            for rows in (state["opportunities"], state["lanes"]["B"]["opportunities"]):
                view, = rows
                self.assertTrue(view["publication_verified"] and view["actionable"])
                self.assertEqual(view["revalidation"]["completed_at"], self.clock())

    def test_combined_same_price_and_stamp(self):
        self.clock.t += .75
        self.push(BOOKS[0], _offer(BOOKS[0], NOW), remove=True)
        self.check_return()
        self.assertEqual(self.requests, [])

    def test_split_other_leg_at_local_limit(self):
        self.clock.t += .25
        self.push(BOOKS[1], remove=True)
        self.clock.t = NOW + 5
        self.push(BOOKS[1], _offer(BOOKS[1], NOW))
        self.check_return(BOOKS[1])
        self.assertEqual(self.requests, [])

    def test_reader_before_scan(self):
        self.clock.t += .5
        self.push(BOOKS[0], _offer(BOOKS[0], NOW), remove=True)
        self.assertEqual(self.search.state()["opportunities"][0]["end_cause"], "continuity_changed")
        self.clock.t += .25
        self.check_return()
        self.assertEqual(self.requests, [])

    def test_clock_collision_and_late_result(self):
        self.push(BOOKS[0], _offer(BOOKS[0], NOW), remove=True)
        self.check_return()
        fresh = self.rev.state_for(self.key)
        # Aj keby po prune kolidovala generácia aj čas, dôkaz patrí pôvodnému zápasu.
        late = dict(self.original, episode_since=fresh["episode_since"], generation=fresh["generation"],
                    confirmed_profit=1.0)
        before = self.db.execute("SELECT seen_count FROM episodes ORDER BY id").fetchall()
        self.search._on_revalidation_transition(late)
        self.assertEqual(self.db.execute("SELECT seen_count FROM episodes ORDER BY id").fetchall(), before)
        self.scan()
        for lane in self.search.lanes.values():
            row = lane.opps[self.key]
            self.assertGreaterEqual(row["last_seen"], row["active_since"])
            self.assertTrue(row["publication_verified"])
        self.push(BOOKS[0], _offer(BOOKS[0], NOW), remove=True)
        self.search.state()
        self.scan()
        for lane in self.search.lanes.values():
            rows = self.db.execute("SELECT since,ended FROM episodes WHERE lane=? ORDER BY id", (lane.key,)).fetchall()
            self.assertEqual(len(rows), 3)
            for (start, end), (following, _) in zip(rows, rows[1:]):
                self.assertLessEqual(start, end)
                self.assertLessEqual(end, following)
                self.assertLess(start, following)

    def test_old_failure_during_scan_cannot_hide_new_archive_row(self):
        self.clock.t += .5
        self.push(BOOKS[0], _offer(BOOKS[0], NOW), remove=True)
        inp = self.search._input()
        check = self.search._check(inp)
        self.clock.t += .25
        with patch.object(self.hub, "_refresh_fn", None):
            proof = self.search.revalidate_opportunity(self.key)["revalidation"]
        self.assertEqual(proof["status"], "invalidated")
        # Zamietnutie má čas zápisu, no neposkytuje nové pozorovanie pôvodnej ponuky.
        self.assertEqual(self.search.opps[self.key]["last_seen"], NOW)
        self.assertEqual(self.db.execute("SELECT last FROM episodes WHERE lane='A'").fetchone(), (self.clock(),))
        self.rev.auto_enabled = False
        for lane in self.search.lanes.values():
            self.search._lane_run(lane, inp, check, self.search.compare.run["id"])
            self.assertEqual(self.db.execute(
                "SELECT state,publication_verified FROM episodes WHERE lane=? ORDER BY id", (lane.key,)
            ).fetchall(), [("invalid", 0), ("active", 0)])
        fresh = self.search.revalidate_opportunity(self.key, force=False)["revalidation"]
        self.assertTrue(fresh["quotes_fresh"])
        self.assertTrue(all(lane.view(True)[0]["publication_verified"] for lane in self.search.lanes.values()))

    def test_beyond_local_limit_and_followup_scan(self):
        self.clock.t += 5.0625
        self.push(BOOKS[0], _offer(BOOKS[0], NOW), remove=True)
        self.check_return()
        self.scan()
        self.assertCountEqual(self.requests, BOOKS)
        self.assertEqual(self.rev.stats()["triggered"], 2)

    def test_unavailable_after_return_cannot_inherit_old_confirmation(self):
        self.clock.t += 6
        self.hub._refresh_fn = None  # bez vlastníka: Hub vráti source_unavailable
        self.push(BOOKS[0], _offer(BOOKS[0], NOW), remove=True)
        self.scan()
        view, = self.search.state()["opportunities"]
        self.assertFalse(view["publication_verified"] or view["actionable"])
        self.assertIsNone(view["confirmed_at"])
        self.assertEqual(view["revalidation"]["status"], "invalidated")
        self.assertTrue(all(not p.get("confirmed_at") for p in view["revalidation"]["legs"]))
        self.scan()
        self.assertEqual(self.rev.stats()["refresh_calls"], 2)

    def test_exact_refresh_without_intermediate_scan(self):
        self.clock.t += .5
        proof = self.search.revalidate_opportunity(self.key)["revalidation"]
        self.assertEqual(proof["status"], "confirmed")
        self.clock.t += .25
        self.push(BOOKS[0], _offer(BOOKS[0], NOW + .5), remove=True)
        self.check_return()
        row = self.search.opps[self.key]
        self.assertFalse(_proof_matches(row, dict(proof, episode_since=row["active_since"])))
        self.assertCountEqual(self.requests, BOOKS)

    def test_uninterrupted_refresh_and_choice_only_return(self):
        self.clock.t += .5
        proof = self.search.revalidate_opportunity(self.key)["revalidation"]
        fx, = self.batches[BOOKS[0]].fixtures
        market, = fx.markets
        self.push(BOOKS[0], replace(fx, markets=(replace(market, selections=market.selections[1:]),)))
        self.push(BOOKS[0], fx)
        for _ in range(2):
            self.clock.t += .25
            self.scan()
            row = self.search.opps[self.key]
            self.assertEqual(row["active_since"], NOW)
            self.assertTrue(row["publication_verified"])
            self.assertEqual(row["revalidation"], proof)
        self.assertEqual(self.rev.stats()["triggered"], 2)
        self.assertCountEqual(self.requests, BOOKS)

    def test_missing_continuity_cannot_authorize_or_block_another_check(self):
        # Starší záznam bez tokenu, cena, čas, generácia aj odtlačok sedia.
        self.rev._records[self.key].legs[0].pop("continuity")
        view, = self.search.state()["opportunities"]
        self.assertFalse(view["publication_verified"] or view["actionable"])
        self.clock.t += .25
        self.scan()
        self.assertEqual(self.rev.state_for(self.key)["completed_at"], self.clock())
        self.assertEqual(self.requests, [])

    def test_uninterrupted_result_arrives_during_scan(self):
        self.clock.t += .5
        inp = self.search._input()
        check = self.search._check(inp)
        self.clock.t += .25
        proof = self.search.revalidate_opportunity(self.key)["revalidation"]
        self.search._lane_run(self.search.lanes["A"], inp, check, self.search.compare.run["id"])
        row = self.search.opps[self.key]
        self.assertEqual(row["revalidation"], proof)
        self.assertTrue(row["publication_verified"])
        self.assertEqual(self.rev.stats()["triggered"], 2)


def run():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(MatchContinuity)
    result = unittest.TextTestRunner().run(suite)
    if not result.testsRun or not result.wasSuccessful():
        raise AssertionError("C4 continuity")


if __name__ == "__main__":
    unittest.main()
