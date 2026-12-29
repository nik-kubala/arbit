"""POST C4: skutočný HTTP handler nad BytesIO, kontrolované poradie udalostí bez siete."""
from __future__ import annotations

import io
import json
import time
import unittest
from dataclasses import replace
from socketserver import BaseServer
from threading import Event
from unittest.mock import patch

from .. import config
from ..bookmakers.fortuna import INFO as FORTUNA
from ..bookmakers.tipos import INFO as TIPOS
from ..ingestion import refresh
from ..ingestion.contract import to_json
from ..ingestion.tests import delta, fix, snap
from ..review_queue import ReviewQueue
from ..test_esport_publication import NOW, _ProfileCase
from . import arb, server
from .arb_history import ArbHistory
from .devsource import _totals
from .hub import Endpoint, Hub
from .tests_compare import _guard


class ResponseTests(_ProfileCase):
    def setUp(self):
        super().setUp()
        self.profiles.set_shadow("B", self.profiles.state["production"]["params"])
        self.profiles.set_compare(enabled=True)
        listed = {(book.bookmaker, "prematch") for book in (FORTUNA, TIPOS)}
        self.hub = Hub([Endpoint("offline", "", listed=listed)], {}, clock=time.time)
        self.addCleanup(self.hub.close)
        self.hub._refresh_fn = lambda *_: self.fail("force=false, čerstvé kurzy")
        history = ArbHistory("history.sqlite3", clock=time.time)
        self.addCleanup(history.close)
        queue = ReviewQueue("review.sqlite3", registry_path=config.MATCH_STORE_FILE)
        self.search = arb.ArbSearch(self.hub, time.time, profiles=self.profiles, history=history,
                                    review_queue=queue, guard=_guard(time.time))
        self.search.revalidator.auto_enabled = False
        self.addCleanup(self.search.revalidator.close)
        self.addCleanup(self.search.stop)
        with patch.object(server, "ThreadingHTTPServer", BaseServer):
            self.http = server.make_server(self.hub, self.search)
        self.addCleanup(self.http.server_close)

    def start(self, *, provisional=False):
        self.fixtures = {}
        for info, fid in ((FORTUNA, "f"), (TIPOS, "t")):
            left = info == FORTUNA
            m = _totals(2.5, 2.08 if left else 1.86, 1.86 if left else 2.08)
            labels = ("Viac ako 2.5", "Menej ako 2.5") if left else ("Nad (2.5)", "Pod (2.5)")
            m = replace(m, type_id="ufo:mtyp:00-0u" if left else "25", confirmed_at=NOW, observed_at=NOW,
                        name=m.name if left else "Celkový počet gólov",
                        selections=tuple(replace(s, name=n, extra={"confirmed_at": NOW})
                                         for s, n in zip(m.selections, labels)))
            fx = fix(fid, [m], NOW, "Coral Falcons", "Silver Pines", refs={} if provisional else {"sportradar": "853331"})
            self.fixtures[info.bookmaker] = fx
            batch = snap([fx], NOW, book=info.bookmaker)
            self.assertEqual(self.hub.push(info.bookmaker, "prematch", to_json(batch)).status, "applied")
        self.search.running = True
        self.search.run_once()
        self.key, = self.search.lanes["A"]._active
        self.assertIn(self.key, self.search.lanes["B"]._active)
        self.now += .25

    def post(self, path="revalidate", **fields):
        body = json.dumps(dict(key=self.key, **fields)).encode()
        req = (f"POST /api/arb/{path} HTTP/1.1\r\nHost: localhost\r\nOrigin: http://localhost\r\n"
               f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n")
        h = object.__new__(self.http.RequestHandlerClass)
        h.server = self.http
        h.rfile, h.wfile = io.BytesIO(req.encode() + body), io.BytesIO()
        h.handle_one_request()
        header, data = h.wfile.getvalue().split(b"\r\n\r\n", 1)
        self.assertEqual(header.split()[1], b"200")
        return json.loads(data)

    def check(self, change, *, after=False, status="confirmed"):
        state = self.search.state
        calls = []

        def snapshot():
            self.assertFalse(self.search._lock.locked())
            calls.append(1)
            if after:
                view = state()
            self.assertEqual(self.search.revalidator.state_for(self.key)["status"], status)
            change()
            return view if after else state()

        with patch.object(self.search, "state", snapshot):
            result = self.post(force=False)
        self.assertEqual(calls, [1])
        self.assertEqual(set(result), {"ok", "key", "revalidation", "state"})
        self.assertTrue(result["ok"])
        proof = result["revalidation"]
        self.assertEqual((result["key"], proof["key"], proof["opp_key"]), (self.key,) * 3)
        return proof, result["state"]

    def refused(self, proof):
        self.assertEqual(proof["status"], "invalidated")
        self.assertTrue(proof["reason"])
        self.assertIs(proof["quotes_fresh"], False)
        self.assertIs(proof["guarantee_verified"], False)
        for field in ("allocation", "confirmed_profit", "estimated_profit"):
            self.assertIsNone(proof[field])

    def veto(self):
        ack = self.post("incorrect-match", episode_since=NOW)
        self.assertEqual(ack["status"], "complete")
        self.assertTrue(ack["archived"] and ack["override_recorded"])

    def test_veto_before_snapshot(self):
        self.start()
        proof, state = self.check(self.veto)
        self.assertEqual(state["opportunities"][0]["end_cause"], "operator_incorrect_match")
        self.refused(proof)

    def test_veto_before_provisional_snapshot(self):
        self.start(provisional=True)
        proof, state = self.check(self.veto, status="estimated")
        self.assertEqual(state["opportunities"][0]["state"], "invalid")
        self.refused(proof)

    def test_veto_after_provisional_snapshot(self):
        self.start(provisional=True)
        proof, state = self.check(self.veto, after=True, status="estimated")
        row, = state["opportunities"]
        self.assertEqual(proof, row["revalidation"])
        self.assertTrue(proof["quotes_fresh"] and proof["allocation"]["preliminary"])
        self.assertFalse(row["actionable"] or proof["guarantee_verified"])
        self.assertNotIn(self.key, self.search.lanes["A"]._active)

    def test_stop_before_snapshot(self):
        self.start()
        proof, state = self.check(self.search.stop)
        self.assertFalse(state["running"])
        self.refused(proof)

    def test_stop_after_snapshot(self):
        self.start()
        proof, state = self.check(self.search.stop, after=True)
        self.assertTrue(state["running"] and proof["guarantee_verified"])
        self.assertEqual(proof, state["opportunities"][0]["revalidation"])

    def test_worker_replaced_even_at_same_time(self):
        self.start()
        proof, state = self.check(lambda: self.search._set_worker_owner(None))
        self.assertTrue(state["opportunities"][0]["actionable"])
        self.refused(proof)

    def test_cached_proof_for_b_cannot_replace_a(self):
        self.start()
        old = self.post(force=False)["revalidation"]
        params = self.profiles.snapshot()["production"]["params"]
        proof, state = self.check(lambda: self.search.set_profile("A", "A2", dict(params, min_confidence=90)))
        self.assertEqual(state["opportunities"], [])
        self.assertEqual(state["lanes"]["B"]["opportunities"][0]["revalidation"], old)
        self.refused(proof)
        self.assertEqual(self.post(force=False)["revalidation"], old)

    def test_change_in_other_lane_keeps_original_proof(self):
        self.start()
        proof, state = self.check(lambda: self.search.set_compare(enabled=False))
        self.assertNotEqual(proof["run_id"], state["comparison"]["id"])
        self.assertTrue(proof["quotes_fresh"] and proof["guarantee_verified"])
        self.assertEqual(proof, state["opportunities"][0]["revalidation"])

    def test_new_generation_with_same_timestamp(self):
        self.start()
        self.now = NOW
        self.hub._refresh_fn = lambda book, source, req: refresh.RefreshResult(
            req.request_id, req.candidate_id, book, req.fixture_id, refresh.STATUS_REFRESHED,
            matched_requested_markets=True, matched_requested_selections=True)
        proof, state = self.check(lambda: self.search.revalidate_opportunity(self.key))
        newer = state["opportunities"][0]["revalidation"]
        self.assertNotEqual(proof["generation"], newer["generation"])
        self.assertEqual(proof["completed_at"], newer["completed_at"])
        self.assertTrue(newer["quotes_fresh"])
        self.refused(proof)

    def test_generation_changes_between_lane_projections(self):
        self.start()
        lane = self.search.lanes["B"]
        view = lane.view
        release = Event()

        def refreshing(book, source, req):
            release.wait(5)
            return refresh.RefreshResult(req.request_id, req.candidate_id, book, req.fixture_id,
                                         refresh.STATUS_TIMEOUT)

        def project_b(*args, **kwargs):
            self.search.revalidator.trigger(lane.opps[self.key], lane._active[self.key][0], force=True)
            return view(*args, **kwargs)

        self.hub._refresh_fn = refreshing
        try:
            with patch.object(lane, "view", project_b):
                result = self.post(force=False)
        finally:
            release.set()
        a, = result["state"]["opportunities"]
        b, = result["state"]["lanes"]["B"]["opportunities"]
        self.assertTrue(a["actionable"])
        self.assertGreater(b["revalidation"]["generation"], a["revalidation"]["generation"])
        self.assertEqual(b["revalidation"]["status"], "refreshing")
        self.refused(result["revalidation"])

    def test_later_confirmation_cannot_upgrade_failure(self):
        self.start()
        self.now = NOW
        self.hub._refresh_fn = lambda book, source, req: refresh.RefreshResult(
            req.request_id, req.candidate_id, book, req.fixture_id, refresh.STATUS_TIMEOUT)
        state = self.search.state

        def recover():
            self.hub._refresh_fn = lambda book, source, req: refresh.RefreshResult(
                req.request_id, req.candidate_id, book, req.fixture_id, refresh.STATUS_REFRESHED,
                matched_requested_markets=True, matched_requested_selections=True)
            self.search.revalidate_opportunity(self.key)
            return state()

        with patch.object(self.search, "state", recover):
            result = self.post(force=True)
        self.assertTrue(result["state"]["opportunities"][0]["actionable"])
        self.refused(result["revalidation"])
        self.assertIn("timeout", result["revalidation"]["reason"])

    def reopen(self):
        self.now += 1
        for lane in self.search.lanes.values():
            lane.close_all(self.now, "offline")
        self.search.run_once()

    def test_new_episode_same_key_and_prices(self):
        self.start()
        proof, state = self.check(self.reopen)
        row, = state["opportunities"]
        self.assertEqual(row["state"], "active")
        self.assertGreater(row["active_since"], proof["episode_since"])
        self.refused(proof)

    def test_source_change_with_unchanged_fingerprint(self):
        self.start()
        leg = self.search.opps[self.key]["legs"][0]
        proof, _ = self.check(lambda: leg.update(source="other"))
        self.refused(proof)

    def test_selected_allocation_is_independent_of_cache(self):
        self.start()

        def change():
            alloc = self.search.revalidator.state_for(self.key)["allocation"]
            alloc["legs"][0]["stake"] += 1

        proof, state = self.check(change)
        self.assertTrue(state["opportunities"][0]["actionable"])
        self.refused(proof)

    def test_cached_proof_must_match_native_role_and_allocated_outcome(self):
        self.start()
        self.assertTrue(self.post(force=False)["revalidation"]["guarantee_verified"])
        cached = self.search.revalidator.state_for(self.key)
        for leg, field in ((cached["legs"][0], "native_role"), (cached["allocation"]["legs"][0], "outcome")):
            with self.subTest(field=field), patch.dict(leg, {field: "other"}):
                self.refused(self.post(force=False)["revalidation"])

    def test_scan_adopts_exact_refresh_with_new_timestamps(self):
        self.start()
        state = self.search.state

        def update(book, source, req):
            self.assertFalse(self.search._lock.locked())
            fx = self.fixtures[book]
            market, = fx.markets
            market = replace(market, observed_at=self.now, confirmed_at=self.now,
                             selections=tuple(replace(s, extra={"confirmed_at": self.now})
                                              for s in market.selections))
            fx = replace(fx, markets=(market,), confirmed_at=self.now)
            batch = delta(self.now, 2, 1, [fx], book=book)
            self.assertEqual(self.hub.push(book, source, to_json(batch)).status, "applied")
            return refresh.RefreshResult(req.request_id, req.candidate_id, book, req.fixture_id,
                                         refresh.STATUS_REFRESHED, matched_requested_markets=True,
                                         matched_requested_selections=True)

        def rescan():
            self.search.run_once()
            return state()

        self.hub._refresh_fn = update
        with patch.object(self.search, "state", rescan):
            result = self.post(force=True)
        row, = result["state"]["opportunities"]
        proof = result["revalidation"]
        self.assertTrue(row["actionable"] and proof["guarantee_verified"])
        self.assertNotEqual(proof["fingerprint"], arb._opp_fingerprint(row))
        self.assertTrue(arb._proof_matches(row, proof))
        self.assertEqual(proof, row["revalidation"])

    def test_stopped_request_is_not_a_positive_notice(self):
        self.start()
        self.search.stop()
        self.refused(self.post(force=False)["revalidation"])

    def change_price(self):
        self.now += 1
        left = self.fixtures[FORTUNA.bookmaker]
        market, = left.markets
        over, under = market.selections
        market = replace(market, selections=(replace(over, price=2.10), under))
        fx = replace(left, markets=(market,))
        batch = delta(self.now, 2, 1, [fx], book=FORTUNA.bookmaker)
        self.assertEqual(self.hub.push(FORTUNA.bookmaker, "prematch", to_json(batch)).status, "applied")

    def test_updated_price_without_next_scan(self):
        self.start()
        proof, state = self.check(self.change_price)
        self.assertEqual(state["opportunities"][0]["end_cause"], "native_price")
        self.refused(proof)

    def test_price_after_snapshot(self):
        self.start()
        proof, state = self.check(self.change_price, after=True)
        self.assertTrue(proof["guarantee_verified"])
        self.assertEqual(proof, state["opportunities"][0]["revalidation"])
        self.assertEqual(self.search.state()["opportunities"][0]["end_cause"], "native_price")

    def test_episode_after_snapshot(self):
        self.start()
        proof, state = self.check(self.reopen, after=True)
        self.assertGreater(self.search.opps[self.key]["active_since"], proof["episode_since"])
        self.assertTrue(proof["guarantee_verified"])
        self.assertEqual(proof, state["opportunities"][0]["revalidation"])


def run():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(ResponseTests)
    result = unittest.TextTestRunner().run(suite)
    if not result.wasSuccessful() or not result.testsRun:
        raise AssertionError("C4 response tests")


if __name__ == "__main__":
    unittest.main()
