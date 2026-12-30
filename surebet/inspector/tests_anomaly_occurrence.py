"""C2/C4: rovnaké ciele a ceny nepreukazujú rovnaký výskyt anomálie."""
import sqlite3
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ..ingestion import contract, refresh
from ..ingestion.tests import delta, snap
from ..match_store import EvidenceSnapshot
from . import arb
from .arb_history import ArbHistory
from .devsource import _totals
from .hub import Endpoint, Hub
from .revalidator import ArbRevalidator
from .telegram_alerts import alertable
from .tests import _Clock, _manual_arb_run
from .tests_compare import _guard

T = 1_800_000_000.0
LEFT, RIGHT = "FortunaSK", "Tipos"
LADDER, CROSS = "self_ladder_break", "cross_line_anomaly"


def _line(book, line, prices, at):
    market = _totals(line, *prices)
    if book == RIGHT:
        market = replace(market, name="Celkový počet gólov", type_id="25", selections=tuple(
            replace(s, name=f"{label} ({line})") for s, label in zip(market.selections, ("Nad", "Pod"))))
    else:
        market = replace(market, type_id="ufo:mtyp:00-0u")
    return replace(market, confirmed_at=at, observed_at=at, selections=tuple(
        replace(s, extra={"confirmed_at": at}) for s in market.selections))


class AnomalyOccurrence(unittest.TestCase):
    def setUp(self):
        self.clock = _Clock(T)
        self.enterContext(patch.object(arb, "evidence_snapshot", return_value=EvidenceSnapshot(T, True, (), frozenset())))
        owner = Endpoint("local", "offline", listed={(b, "prematch") for b in (LEFT, RIGHT)})
        self.hub = self.enterContext(closing(Hub([owner], {}, self.clock)))
        self.seq, self.calls, self.jobs = {}, [], []
        self.prices = {LEFT: (2.1, 1.8), RIGHT: (1.8, 2.1)}
        self.target = {book: _line(book, 2.5, pair, T) for book, pair in self.prices.items()}
        self.neighbours = {LEFT: (1.45, 1.14), RIGHT: None}
        self.hub._refresh_fn = self.refresh
        self.after_first = None
        self.first_delay = .125
        self.push(LEFT)
        self.push(RIGHT)
        path = str(Path(self.hub.history_dir) / "anomalies.sqlite3")
        history = self.enterContext(closing(ArbHistory(path, clock=self.clock)))
        self.db = self.enterContext(closing(sqlite3.connect(path)))
        self.rv = ArbRevalidator(self.hub, clock=self.clock, max_workers=1)
        self.addCleanup(self.rv.close, wait=False)
        # Test riadi iba okamih prevzatia úlohy. Trigger, job aj callback sú skutočné.
        self.enterContext(patch.object(self.rv._pool, "submit", lambda fn, *args: self.jobs.append((fn, args))))
        self.search = arb.ArbSearch(self.hub, self.clock, guard=_guard(self.clock), history=history,
                                    revalidator=self.rv)
        self.search._hub_computing = True
        self.search.set_compare(enabled=True)
        self.enterContext(_manual_arb_run(self.search))

    def push(self, book):
        markets = [self.target[book]]
        if self.neighbours[book]:
            markets.append(_line(book, 3.5, self.neighbours[book], self.clock()))
        fx = contract.Fixture("8", "Javor - Topoľ", "soccer", self.clock(), 300., tuple(markets),
                              sport="soccer", competition="Liga", home="Javor", away="Topoľ",
                              start=T + 86400, refs={"sportradar": "123"})
        prev = self.seq.get(book, 0)
        self.seq[book] = prev + 1
        batch = (delta(self.clock(), prev + 1, prev, [fx], book=book) if prev
                 else snap([fx], self.clock(), book=book))
        self.assertEqual(self.hub.push(book, "prematch", contract.to_json(batch)).status, "applied")
        return fx

    def refresh(self, book, source, req):
        self.calls.append((book, req.market_ids, req.selection_ids, req.force_fresh, req.anomaly_reasons))
        self.clock.t += self.first_delay if len(self.calls) == 1 else .125
        self.target[book] = _line(book, 2.5, self.prices[book], self.clock())
        fx = self.push(book)
        markets, mm, ms = refresh.extract_market_confirmations(
            fx, market_ids=req.market_ids, selection_ids=req.selection_ids)
        if len(self.calls) == 1 and self.after_first:
            self.after_first()
        return refresh.RefreshResult(req.request_id, req.candidate_id, book, fx.id, refresh.STATUS_REFRESHED,
                                     markets=markets, matched_requested_markets=mm, matched_requested_selections=ms)

    def scan(self, *reasons):
        self.search.run_once()
        self.assertIsNone(self.search.error)
        self.assertIsNone(self.search.lanes["B"].error)
        self.key, = self.search.opps
        row = self.search.opps[self.key]
        self.assertEqual(row["state"], "active")
        self.assertEqual(row["anomalies"]["reasons"], list(reasons))
        return row

    def change(self, *reasons):
        self.neighbours = {LEFT: (1.06, 1.14) if LADDER in reasons else (1.45, 1.14),
                           RIGHT: (5.4, 1.03) if CROSS in reasons else None}
        self.push(LEFT)
        self.push(RIGHT)
        return self.scan(*reasons)

    def finish(self, *reasons):
        self.assertEqual(len(self.jobs), 1)
        fn, args = self.jobs.pop()
        before = len(self.calls)
        result = fn(*args)
        self.assertEqual(result["status"], "confirmed")
        expected = [(LEFT, ("ou2.5",), ("ou2.5-o",), True, reasons),
                    (RIGHT, ("ou2.5",), ("ou2.5-u",), True, reasons)] if reasons else []
        self.assertCountEqual(self.calls[before:], expected)

    def check_stored(self, expected):
        for lane in ("A", "B"):
            raw = self.search.lanes[lane].opps[self.key]
            saved, = self.db.execute("SELECT publication_verified FROM episodes WHERE lane=? AND state='active'",
                                     (lane,)).fetchone()
            self.assertEqual((raw["publication_verified"], saved), (expected, int(expected)), lane)

    def check_views(self, expected, *, telegram=None):
        if telegram is None:
            telegram = expected
        for _ in range(2):
            state = self.search.state()
            for view in (state["opportunities"][0], state["lanes"]["B"]["opportunities"][0]):
                self.assertEqual((view["publication_verified"], alertable(view, self.clock())), (expected, telegram))
        pilot, = self.search.lanes["A"].view(True, history_ctx={}, pilot_only=True)
        self.assertEqual(bool(pilot["revalidation"].get("pilot")), expected)

    def test_return_in_same_tick_and_first_write_when_due(self):
        self.change(LADDER)
        self.finish(LADDER)
        self.scan(LADDER)
        self.check_views(True)
        self.change()
        row = self.change(LADDER)
        self.check_stored(False)
        self.check_views(False)
        self.assertEqual((row["active_since"], row["detected_at"], row["confirmed_at"]), (T, T, T + .25))
        cached = self.search.revalidate_opportunity(self.key, force=False)["revalidation"]
        self.assertFalse(cached["quotes_fresh"])
        self.clock.t += 14.9375
        self.scan(LADDER)
        self.assertEqual((len(self.jobs), len(self.calls)), (0, 2))
        self.clock.t += .0625
        self.scan(LADDER)
        self.check_stored(False)
        self.finish(LADDER)
        self.check_views(True)
        self.scan(LADDER)
        self.check_stored(True)
        self.assertEqual((len(self.jobs), len(self.calls)), (0, 4))

    def test_first_signal_after_local_shortcut_respects_cooldown(self):
        self.scan()
        self.finish()
        self.clock.t += 1
        self.change(LADDER)
        self.check_views(False)
        self.assertEqual((len(self.jobs), len(self.calls)), (0, 0))
        self.clock.t = T + 15
        self.scan(LADDER)
        self.finish(LADDER)
        self.check_views(True)

    def test_first_signal_after_earlier_manual_pair_even_when_due(self):
        self.scan()
        self.finish()
        self.search.revalidate_opportunity(self.key)
        self.scan()
        self.clock.t += 15
        self.change(LADDER)
        self.check_stored(False)
        self.finish(LADDER)
        self.check_views(True)

    def test_changed_reason_and_subset_of_confirmed_reasons(self):
        self.change(LADDER, CROSS)
        self.finish(LADDER, CROSS)
        self.clock.t += 1
        self.change(LADDER)
        self.neighbours[LEFT] = (1.04, 1.14)
        self.push(LEFT)
        self.scan(LADDER)
        self.check_stored(True)
        self.check_views(True)
        self.change(LADDER, CROSS)
        self.check_stored(False)
        self.change(CROSS)
        self.check_views(False)
        self.assertEqual((len(self.jobs), len(self.calls)), (0, 2))
        self.search.revalidate_opportunity(self.key)
        self.scan(CROSS)
        self.check_views(True)
        self.change(LADDER)
        self.check_views(False)

    def test_equality_on_one_leg_at_actual_detection(self):
        check = self.search._check

        def delayed(inp):
            result = check(inp)
            self.clock.t += .25
            return result

        self.first_delay = 0
        with patch.object(self.search, "_check", delayed):
            self.change(LADDER)
        self.finish(LADDER)
        self.check_stored(False)
        self.scan(LADDER)
        self.check_views(False)
        self.assertEqual(len(self.jobs), 0)

    def test_old_automatic_job_across_clear_and_return_before_clock_advances(self):
        self.change(LADDER)
        self.change()
        self.change(LADDER)
        self.finish(LADDER)
        self.check_stored(False)
        self.check_views(False)
        self.scan(LADDER)
        self.check_views(False)
        self.assertEqual((len(self.jobs), len(self.calls)), (0, 2))

    def test_old_manual_job_straddles_detection_then_both_quotes_match(self):
        self.scan()
        self.finish()
        self.after_first = lambda: self.change(LADDER)
        self.search.revalidate_opportunity(self.key)
        self.assertEqual(self.search.opps[self.key]["anomalies"]["reasons"], [LADDER])
        self.check_stored(False)
        self.scan(LADDER)
        self.check_stored(False)
        self.check_views(False)
        self.assertEqual((len(self.jobs), len(self.calls)), (0, 2))

    def test_old_result_after_check_cannot_keep_sql_verified(self):
        self.scan()
        self.finish()
        check = self.search._check

        def delayed(inp):
            result = check(inp)
            self.search.revalidate_opportunity(self.key)
            self.clock.t += .25
            return result

        self.clock.t += 1
        with patch.object(self.search, "_check", delayed):
            row = self.change(LADDER)
        self.assertEqual(row["last_seen"], T + 1)
        self.check_stored(False)
        self.check_views(False)

    def test_uninterrupted_job_shared_and_adopted_after_shadow_gap(self):
        self.scan()
        self.finish()
        self.clock.t += .5
        self.target[LEFT] = _line(LEFT, 2.5, self.prices[LEFT], self.clock())
        self.search.guard.note_run(self.clock(), .31)
        self.change(LADDER)
        self.assertEqual(self.search.lanes["B"].last_input["seq"], 1)
        self.finish(LADDER)
        self.clock.t += 2.5
        self.scan(LADDER)
        self.check_stored(True)
        self.check_views(True)
        self.assertEqual((len(self.jobs), len(self.calls)), (0, 2))

    def test_old_inflight_leg_at_same_time_cannot_supply_a_new_job(self):
        entered, release = threading.Event(), threading.Event()

        def held(book, source, req):
            if req.candidate_id == "earlier":
                entered.set()
                self.assertTrue(release.wait(5))
            return self.refresh(book, source, req)

        self.hub._refresh_fn = held
        req = refresh.RefreshRequest(bookmaker=LEFT, fixture_id="8", candidate_id="earlier",
                                     market_ids=("ou2.5",), selection_ids=("ou2.5-o",),
                                     force_fresh=True, max_confirmed_age_sec=15)
        with ThreadPoolExecutor(1) as pool:
            previous = pool.submit(self.rv._call_leg_refresh, LEFT, "prematch", req, T)
            try:
                self.assertTrue(entered.wait(5))
                self.change(LADDER)
                done, _, _ = next(iter(self.rv._inflight_legs.values()))
                wait = done.wait

                def join(timeout):
                    release.set()
                    return wait(timeout)

                with patch.object(done, "wait", join):
                    fn, args = self.jobs.pop()
                    fn(*args)
            finally:
                release.set()
            self.assertTrue(previous.result(timeout=5).ok)
        self.assertEqual((len(self.calls), self.rv.stats()["deduped_leg"]), (2, 1))
        self.scan(LADDER)
        self.check_views(False)
        self.assertEqual(len(self.jobs), 0)

    def test_current_market_proof_keeps_telegram_gate_separate_from_publication_and_pilot(self):
        def partial(book, source, req):
            reply = self.refresh(book, source, req)
            if book == RIGHT:
                reply.markets["ou2.5"].pop("selection_confirmed_at")
            return reply

        self.hub._refresh_fn = partial
        self.change(LADDER)
        self.finish(LADDER)
        # Telegram má vlastnú kontrolu natívnej ponuky pred odoslaním.
        # Tu skúšame len vstupnú podmienku; chýbajúci ACK nedovolí publikáciu ani pilot.
        self.check_stored(False)
        self.check_views(False, telegram=True)
        self.scan(LADDER)
        self.check_views(False, telegram=True)
        self.change(LADDER, CROSS)
        self.check_views(False)

    def test_queued_alert_and_pilot_withdrawn_on_added_reason(self):
        alerts, snapshots = [], []

        def capture(row, *, refresh, **kwargs):
            alerts.append(refresh)

        def dispatch(rows, *, is_current, **kwargs):
            snapshots.append(is_current)

        self.search.telegram_alerter = SimpleNamespace(enabled=True, notify=capture)
        self.search.pilot_dispatcher = SimpleNamespace(notify_opportunities=dispatch, record_revalidation=lambda _: None)
        self.change(LADDER)
        self.finish(LADDER)
        self.scan(LADDER)
        refresh_view, = alerts
        current = snapshots[-1]
        self.assertTrue(alertable(refresh_view(self.key), self.clock()))
        self.assertTrue(current(self.key))
        self.change(LADDER, CROSS)
        self.assertFalse(alertable(refresh_view(self.key), self.clock()))
        self.assertFalse(current(self.key))
        self.assertFalse(snapshots[-1](self.key))
        self.assertEqual(len(alerts), 1)


def run():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(AnomalyOccurrence)
    result = unittest.TextTestRunner().run(suite)
    if not result.testsRun or not result.wasSuccessful():
        raise AssertionError("C2/C4 anomaly occurrence checks failed")


if __name__ == "__main__":
    run()
