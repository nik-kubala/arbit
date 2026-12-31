"""Veto prijaté počas skenu: živý worker A/B, lokálny HTTP handler a skutočný archív."""
from __future__ import annotations

import io
import json
import time
import unittest
from contextlib import closing
from threading import Event
from unittest.mock import patch

from .. import config, match_store
from ..bookmakers.fortuna import INFO as FORTUNA
from ..bookmakers.nike import INFO as NIKE
from ..bookmakers.tipos import INFO as TIPOS
from ..ingestion.contract import Market, Selection, Semantics, TOTALS, to_json
from ..ingestion.overlap import OverlapConsumer
from ..ingestion.tests import fix, snap
from ..review_queue import ReviewQueue
from ..test_esport_publication import _ProfileCase
from . import arb, server
from .arb_history import ArbHistory
from .archive_writer import ArchiveWriter
from .hub import Endpoint, Hub
from .overlap_export import OverlapProducer
from .tests_compare import _guard


class _LocalServer:
    def __init__(self, addr, handler):
        self.handler = handler

    def server_close(self):
        pass


class InflightVetoTests(_ProfileCase):
    def setUp(self):
        super().setUp()
        self.profiles.set_shadow("B", self.profiles.state["production"]["params"])
        self.profiles.set_compare(enabled=True)
        listed = {(info.bookmaker, "prematch") for info in (FORTUNA, TIPOS, NIKE)}
        self.hub = Hub([Endpoint("offline", "", listed=listed)], {}, clock=time.time)
        self.addCleanup(self.hub.close)
        self.hub._refresh_fn = lambda *_: self.fail("čerstvé výbery nepotrebujú sieť")
        self.history = ArbHistory("history.sqlite3", clock=time.time)
        self.addCleanup(self.history.close)
        writer = ArchiveWriter(self.history, "pending.sqlite3", clock=time.time)
        self.addCleanup(writer.close)
        self.overlap = OverlapProducer(clock=time.time)
        queue = ReviewQueue("review.sqlite3", registry_path=config.MATCH_STORE_FILE)
        self.search = arb.ArbSearch(self.hub, clock=time.time, profiles=self.profiles, interval=300,
                                    history=self.history, archive_writer=writer, guard=_guard(time.time),
                                    overlap_producer=self.overlap, review_queue=queue)
        self.rv = self.search.revalidator
        self.rv.auto_enabled = False
        self.addCleanup(self.rv.close)
        self.addCleanup(self.search.stop)
        with patch.object(server, "ThreadingHTTPServer", _LocalServer):
            self.local = server.make_server(self.hub, self.search)
        self.addCleanup(self.local.server_close)

    def _push(self, *, shared=False, second_market=False):
        for info, fid in ((FORTUNA, "f"), (TIPOS, "t"), (NIKE, "n")):
            if info == NIKE and not shared:
                continue

            def market(line):
                over, under = (2.08, 1.86) if info == FORTUNA else (1.86, 2.08 if info == TIPOS else 1.86)
                labels = (f"Viac ako {line}", f"Menej ako {line}") if info == FORTUNA else (
                    f"Nad ({line})", f"Pod ({line})")
                selections = tuple(Selection(role, label, price, role=role, extra={"confirmed_at": self.now})
                                   for role, label, price in zip(("over", "under"), labels, (over, under)))
                return Market(f"ou{line}", f"Počet gólov {line}" if info == FORTUNA else "Celkový počet gólov",
                              selections, type_id="ufo:mtyp:00-0u" if info == FORTUNA else "25",
                              semantics=Semantics(TOTALS, 2, unit="goals", line=line),
                              observed_at=self.now, confirmed_at=self.now)

            ns = "nike-betradar" if info == NIKE else "sportradar"
            diagnostic = shared and info == TIPOS
            markets = [market(2.5), market(3.5)] if second_market else [market(2.5)]
            items = [fix(fid, markets, self.now, "Coral Falcons", "Silver Pines",
                         start=self.now + (3630 if diagnostic else 3600), refs={} if diagnostic else {ns: "853331"})]
            if info != NIKE:
                items.append(fix(fid + "2", [market(2.5)], self.now, "Alder Bay", "Copper Glen",
                                 start=self.now + 7200, refs={ns: "853332"}))
            batch = snap(items, self.now, book=info.bookmaker)
            self.assertEqual(self.hub.push(info.bookmaker, "prematch", to_json(batch), arrived=self.now).status,
                             "applied")

    def _request_report(self, row, code=200):
        body = json.dumps({"key": row["key"], "episode_since": row["active_since"]}).encode()
        req = ("POST /api/arb/incorrect-match HTTP/1.1\r\nHost: localhost\r\nOrigin: http://localhost\r\n"
               f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n")
        handler = object.__new__(self.local.handler)
        handler.server = self.local
        handler.rfile, handler.wfile = io.BytesIO(req.encode() + body), io.BytesIO()
        handler.handle_one_request()
        header, data = handler.wfile.getvalue().split(b"\r\n\r\n", 1)
        self.assertEqual(int(header.split()[1]), code)
        return json.loads(data)

    def _post(self, row):
        ack = self._request_report(row)
        self.assertEqual(ack["status"], "complete")
        self.assertTrue(ack["override_recorded"] and ack["archived"] and ack["review_done"])
        self.assertEqual(ack["pair_key"], "FortunaSK:f|Tipos:t")
        self.assertIn(ack["pair_key"], match_store.evidence_snapshot().denied)

    def _start_worker(self, stage, seq=2):
        first, advance, paused, release, finished = (Event() for _ in range(5))
        search = self.search
        wait, lane_run = search._wait_for_next_scan, search._lane_run

        def between_scans(spent):
            if search.runs == 1:
                first.set()
                self.assertTrue(advance.wait(10))
            else:
                finished.set()
                wait(spent)

        def scan(lane, inp, check, run_id, mark=None):
            def step(name):
                if mark:
                    mark(name)
                if inp.seq == seq and (lane.key, name) == ("A", stage):
                    paused.set()
                    self.assertTrue(release.wait(10))
            return lane_run(lane, inp, check, run_id, step)

        self.enterContext(patch.object(search, "_wait_for_next_scan", between_scans))
        self.enterContext(patch.object(search, "_lane_run", scan))
        self.addCleanup(advance.set)
        self.addCleanup(release.set)
        self.assertTrue(search.start()[0])
        self.assertTrue(first.wait(10))
        return advance, paused, release, finished

    def _race(self, stage="native_snapshot", *, shared=False, recover=False):
        self._push(shared=shared, second_market=stage == "apply")
        search = self.search
        advance, paused, release, finished = self._start_worker(stage)
        target = [r for r in search.opps.values() if any(l["fixture"] == "t" for l in r["legs"])]
        control, = [r for r in search.opps.values() if any(l["fixture"] == "t2" for l in r["legs"])]
        if stage == "apply":
            self.assertGreaterEqual(len(target), 2)  # aj kombinácie naprieč hranicami
        else:
            self.assertEqual(len(target), 1)
        self.assertEqual(target[0]["identity_provisional"], shared)
        key = target[0]["key"]
        self.assertTrue(all(key in lane._active for lane in search.lanes.values()))
        before = self.overlap.latest()
        self.assertIn("t", before["books"]["Tipos"])
        self.now += 1
        self.rv.auto_enabled = True
        advance.set()
        self.assertTrue(paused.wait(10))
        self.assertFalse(search._lock.locked())
        if recover:
            # Pád po trvalom zápise zámeru, pred fázou A. Zákaz zapíše až obnova.
            with patch.object(search, "_im_drive", side_effect=InterruptedError):
                with self.assertRaises(InterruptedError):
                    search.report_incorrect_match(key)
            self.assertFalse(match_store.evidence_snapshot().denied)
            search._im_drain_pending()
        self._post(target[0])
        self.assertIsNone(search.opportunity_snapshot(key))
        terminal = self.history.episodes()["rows"]
        record, recorded = search._record, []

        def capture(sb, *args):
            recorded.append(sb.key)
            return record(sb, *args)

        self.enterContext(patch.object(search, "_record", capture))
        self.now += .125
        release.set()
        self.assertTrue(finished.wait(10))
        self.assertIsNone(search.error)
        # Pred čítaním state(): GET sám odvoláva niektoré neplatné identity.
        self.assertTrue(search.opportunity_snapshot(key) is None, "starý sken znovu otvoril zamietnutú príležitosť")
        self.assertEqual(self.rv.stats()["triggered"], 1)
        self.assertEqual(recorded, [control["key"]] * (1 if stage == "apply" else 2))
        manual = search.revalidate_opportunity(key, force=False)["revalidation"]
        self.assertEqual(manual["status"], "invalidated")
        self.assertIsNone(manual["allocation"])
        self.rv.close()
        self.assertEqual(self.rv.state_for(control["key"])["status"], "confirmed")
        for lane in search.lanes.values():
            self.assertEqual(lane.runs, 2)
            self.assertNotIn(key, lane._active)
            self.assertEqual(lane.opps[key]["end_cause"], "operator_incorrect_match")
            self.assertEqual(lane.opps[control["key"]]["active_since"], control["active_since"])
            self.assertIn(control["key"], lane._active)

        def episodes(rows):
            return [e for g in rows for e in g["episodes"] if e["key"] == key]

        self.assertEqual(len(episodes(terminal)), 2)
        self.assertEqual(episodes(self.history.episodes()["rows"]), episodes(terminal))
        if stage != "apply":
            after = self.overlap.latest()
            self.assertTrue(OverlapConsumer(clock=time.time).apply(after))
            self.assertEqual(after["version"], before["version"] + 1)
            self.assertEqual(after["revoked_ids"], ["Tipos:t"] if shared else ["FortunaSK:f", "Tipos:t"])
            self.assertEqual(after["books"]["Tipos"], {"t2": before["books"]["Tipos"]["t2"]})
            if shared:
                entry = after["books"]["FortunaSK"]["f"]
                self.assertFalse(entry["active_arb_candidate"])
                self.assertIsNone(entry["best_profit_pct"])

    def test_checked_input_cannot_reopen_rejected_episode(self):
        self._race()
        self.assertTrue(self.search.stop())
        with closing(match_store.MatchStore(config.MATCH_STORE_FILE, panel=True)) as store:
            self.assertTrue(store.revoke_override("pair", "FortunaSK:f|Tipos:t"))
        self.now += 1
        self.search.run_once()
        for lane in self.search.lanes.values():
            self.assertEqual(len(lane._active), 2)

    def test_diagnostic_veto_preserves_shared_verified_pair_without_its_profit(self):
        self._race(shared=True)

    def test_journal_recovery_fences_the_checked_input(self):
        self._race(recover=True)

    def test_veto_during_compute_skips_preliminary_history_too(self):
        self._race("compute")

    def test_veto_after_apply_fences_other_market_before_deferred_trigger(self):
        self._race("apply")

    def _replay_after_revoke(self, stage, *, reban=False):
        self._push(second_market=True)
        search = self.search
        advance, paused, release, finished = self._start_worker(stage, seq=3)
        target = {k for k, r in search.opps.items() if any(l["fixture"] == "t" for l in r["legs"])}
        self.assertGreaterEqual(len(target), 2)
        control, = set(search.opps) - target
        key, = [k for k in target if all(l["market_id"] == "ou2.5" for l in search.opps[k]["legs"])]
        pin = dict(search.opps[key])
        with self.assertLogs(arb.log, "WARNING"), patch.object(search, "_im_finish_rows", side_effect=OSError):
            old = self._request_report(pin, 503)
            self.assertTrue(old["override_recorded"] and not old["archived"])
            pair = old["pair_key"]
            self.assertIn(pair, match_store.evidence_snapshot().denied)
            with closing(match_store.MatchStore(config.MATCH_STORE_FILE, panel=True)) as store:
                self.assertTrue(store.revoke_override("pair", pair))
            self.now += 1
            search.run_once()  # worker čaká medzi skenmi; archív je stále nedostupný
            self.assertTrue(search.im_has_unarchived())
            since = search.opps[key]["active_since"]
            self.assertGreater(since, old["episode_since"])
            for lane in search.lanes.values():
                self.assertEqual(set(lane._active), target | {control})
            self.now += 1
            self.rv.auto_enabled = True
            advance.set()
            self.assertTrue(paused.wait(10))

        # Tretí sken už overil povolený pár. Medzitým môže vzniknúť nový zákaz.
        self.assertNotIn(pair, match_store.evidence_snapshot().denied)
        if reban:
            with closing(match_store.MatchStore(config.MATCH_STORE_FILE, panel=True)) as store:
                self.assertTrue(store.add_override("pair", pair, "different"))
        if stage == "apply":
            search._im_drain_pending()
            self.assertFalse(search.im_has_unarchived())
        ack = self._request_report(pin)
        self.assertTrue(ack["ok"] and ack["replayed"] and ack["archived"])
        self.assertEqual(ack["report_id"], old["report_id"])
        self.assertEqual(self._request_report(pin)["review_id"], ack["review_id"])
        self.assertEqual(search._imj().list_incomplete(), [])
        self.assertEqual([r["observation_count"] for r in search.review_queue.list_proposals()
                          if r["proposal_id"] == ack["review_id"]], [1])
        self.assertEqual(pair in match_store.evidence_snapshot().denied, reban)
        release.set()
        self.assertTrue(finished.wait(10))
        self.assertIsNone(search.error)
        expected = {control} if reban else target | {control}
        self.assertEqual(self.rv.stats()["triggered"], len(expected))
        for lane in search.lanes.values():
            self.assertEqual(lane.runs, 3)
            self.assertEqual(set(lane._active), expected)
            self.assertEqual(lane.opps[key]["active_since"], since)
        overlap = self.overlap.latest()
        self.assertEqual(overlap["version"], 3)
        self.assertEqual(set(overlap["books"]["Tipos"]), {"t2"} if reban else {"t", "t2"})

    def test_archive_replay_keeps_new_markets_after_revoke(self):
        self._replay_after_revoke("native_snapshot")

    def test_archive_drain_after_revoke_keeps_deferred_triggers_and_shadow(self):
        self._replay_after_revoke("apply")

    def test_archive_replay_respects_new_denial_after_check(self):
        self._replay_after_revoke("native_snapshot", reban=True)

    def test_overlapping_scans_keep_original_veto_only_on_older_input(self):
        self._push()
        search = self.search
        advance, paused, release, finished = self._start_worker("native_snapshot")
        pin, = [dict(r) for r in search.opps.values() if any(l["fixture"] == "t" for l in r["legs"])]
        self.now += 1
        advance.set()
        self.assertTrue(paused.wait(10))
        finish, check = search._im_finish_rows, search._check
        recovered = Event()

        def archive(row):
            return recovered.is_set() and finish(row)

        def after_check(inp):
            proof = check(inp)
            self.assertNotIn(old["pair_key"], proof.evidence.denied)
            recovered.set()
            search._im_drain_pending()
            self.assertFalse(search.im_has_unarchived())
            release.set()
            self.assertTrue(finished.wait(10))
            for lane in search.lanes.values():
                self.assertNotIn(pin["key"], lane._active)
            self.assertNotIn("t", self.overlap.latest()["books"]["Tipos"])
            self.rv.auto_enabled = True
            return proof

        with patch.object(search, "_im_finish_rows", archive), patch.object(search, "_check", after_check):
            old = self._request_report(pin, 503)
            with closing(match_store.MatchStore(config.MATCH_STORE_FILE, panel=True)) as store:
                self.assertTrue(store.revoke_override("pair", old["pair_key"]))
            self.now += 1
            search.run_once()
        self.assertIsNone(search.error)
        for lane in search.lanes.values():
            self.assertIn(pin["key"], set(lane._active))
        self.assertIn("t", self.overlap.latest()["books"]["Tipos"])
        self.assertEqual(self.rv.stats()["triggered"], 2)


def run():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(InflightVetoTests)
    result = unittest.TextTestRunner().run(suite)
    if not result.wasSuccessful() or not result.testsRun:
        raise AssertionError("in-flight veto tests")


if __name__ == "__main__":
    unittest.main()
