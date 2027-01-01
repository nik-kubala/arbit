"""Dry prepare replay fences. Real broker.handle, fake slots, no socket or submit driver."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal
from itertools import product
import json
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock, patch

from surebet.execution import tests_pilot_warm_parallel as warm
from surebet.execution.adapters import tests_adapters as dom
from surebet.execution.adapters.base import AdapterPrepareStatus as Status
from surebet.execution.adapters.driver import BrowserDriverError
from surebet.execution.pilot_contracts import LegRole, PilotPrepareRequest, PilotUnavailableError
from surebet.execution.pilot_exec_bridge import DEFER_BROKER_ERROR_CODES
from surebet.execution.tests_pilot_exit import _during


NIKE, FORTUNA = "NikeSK", "FortunaSK"
A, B = "20261217T221500Z_veto_a", "20261217T221501Z_veto_b"
BLOCKED, BUSY = "prepare_retry_blocked", "bookmaker_operation_busy"
NOW = 1797418800.0


class _LocalClient(warm.UnixSocketExecClient):
    def __init__(self, handler):
        self.handler = handler
        self.ops = []

    def call(self, payload, *, timeout_sec=None):
        self.ops.append(payload["op"])
        if payload["op"] == "start_attempt" and payload.get("dry_run") is not True:
            raise AssertionError("dry run only")
        if payload["op"] in ("submit_leg", "cancel_leg"):
            raise AssertionError("unexpected engine operation")
        return self.handler.handle(payload)


def _uncertain_pick(*, totals=False):
    driver, counters = dom._build_nike_match_driver(odds="2.15", submit_mode="timeout")
    row = driver.elements['[data-game-state="PREMATCH"]'][0]
    box = row.children['a[data-atid="n1-bet-box"]'][0]
    if totals:  # Match the two-book engine fixture rather than the single-book Zápas fixture.
        row.attrs["title"] = "Počet gólov v zápase | Bet ID: 555"
        row.text = "Počet gólov v zápase | Menej ako 2.5 2.15"
        box.text = "Menej ako 2.5\n2.15"
        box.children[".bet-left"][0].text = "Menej ako 2.5"
        driver.elements["body"][0].text = "Slovan Bratislava - Spartak Trnava\n" + row.text
    slip = driver.elements['[data-atid="te-slip"]'][0]
    empty_text, empty_children = slip.text, dict(slip.children)
    empty = driver.elements[".te-empty .te-empty-text"]
    clear_selector = '[data-atid="te-clear-button"]'
    original_pick = box.on_click
    events = []

    def clear(_):
        events.append("clear")
        slip.text, slip.children = empty_text, dict(empty_children)
        driver.elements[".te-empty .te-empty-text"] = empty
        driver.elements[clear_selector] = []

    def pick(el):
        original_pick(el)  # Mutate the slip before the driver loses its acknowledgement.
        events.append("pick")
        driver.elements[clear_selector] = [dom.FakeElement(text="Vymazať", on_click=clear)]
        if counters["selection_clicks"] == 1:
            raise BrowserDriverError("Click delivery uncertain")

    box.on_click = pick
    return dom.NikeSKAdapter(driver, poll_interval_s=0.01), events, driver.url


def _slip_book(book):
    """Real adapter on a slip offering both the row's own remove control and a whole-slip clear."""
    fortuna = book == FORTUNA
    driver, counters = (dom._build_fortuna_match_driver() if fortuna else dom._build_nike_match_driver(odds="2.15"))
    if fortuna:
        slip, leg_key = driver.elements['[data-test="betslip"]'][0], '[data-test="betslip-leg"]'
        empty_key, remove_key, clear_key = (
            '[data-test="betslip-empty"]', '[data-test="betslip-leg-remove-button"]', '[data-test="betslip-clear"]')
        box = counters["pick_btn"]
        fields = dict(selection="Slovan", selection_id="ufo:opt:m1-k1-1", market_id="ufo:mkt:m1-k1")
        adapter = dom.FortunaSKAdapter(driver, poll_interval_s=0.01)
    else:
        slip, leg_key = driver.elements['[data-atid="te-slip"]'][0], '[data-atid="ts-pick-view"]'
        empty_key, remove_key, clear_key = (
            ".te-empty .te-empty-text", '[data-atid="te-pick-close-button"]', '[data-atid="te-clear-button"]')
        box = driver.elements['[data-game-state="PREMATCH"]'][0].children['a[data-atid="n1-bet-box"]'][0]
        fields = dict(selection="Trnava", selection_id="777", market_id="555")
        adapter = dom.NikeSKAdapter(driver, poll_interval_s=0.01)
    empty_text, empty_children, empty = slip.text, dict(slip.children), driver.elements[empty_key]
    removed = []
    pick = box.on_click

    def clear(_):
        removed.append(slip.children[leg_key][0].text)
        slip.text, slip.children = empty_text, dict(empty_children)
        driver.elements[empty_key], driver.elements[clear_key] = empty, []

    def put(el):
        pick(el)
        slip.children[leg_key][0].children[remove_key] = [dom.FakeElement(text="x", on_click=clear)]
        driver.elements[clear_key] = [dom.FakeElement(text="Vymazať", on_click=clear)]

    def foreign(beside=False):
        """The owner's own pick from another match, alone or beside ours."""
        ours = list(slip.children[leg_key]) if beside else []
        put(box)
        leg = slip.children[leg_key][0]
        leg.text = leg.text.replace("Slovan", "Košice").replace("Trnava", "Žilina")
        leg.attrs = {"data-selection-id": "ufo:opt:other"} if fortuna else {"id": "te-pick-simple-901-902"}
        for child in leg.children.get("[data-selection-id]", ()):
            child.attrs = dict(leg.attrs)
        slip.children[leg_key] = [*ours, leg]

    driver.elements[clear_key] = []
    box.on_click = put
    fields.update(match_url=driver.url, market="Zápas", event_name="Slovan - Trnava")
    return adapter, fields, foreign, lambda: len(slip.children[leg_key]), removed, counters


class TestPrepareVeto(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.fixture = warm.TestPilotWarmParallelAndWaterfall()
        self.nike = warm._FakeWarmAdapter(NIKE, clock=lambda: NOW)
        self.fortuna = warm._FakeWarmAdapter(FORTUNA, clock=lambda: NOW)
        self.payload = self.fixture._prepare_payload(NIKE)
        self.attempt = A

    def open(self, *, engine=False):
        adapters = {NIKE: self.nike, FORTUNA: self.fortuna}
        for adapter in adapters.values():
            adapter.submit_leg = Mock(side_effect=AssertionError("submit boundary reached"))
            self.addCleanup(adapter.submit_leg.assert_not_called)
        self.pool, self.handler = self.fixture._make_clear_pool_and_handler(self.root, adapters)
        self.addCleanup(self.handler.cleanup_all)
        self.pool.warm_sync(True, reason="mode_dry_run", blocking=True)
        self.client = _LocalClient(self.handler)
        if not engine:
            self.assertTrue(self.call("start_attempt", dry_run=True)["ok"])

    def call(self, op, **fields):
        return self.handler.handle({"op": op, "attempt_id": self.attempt, **fields})

    def prepare(self, book=NIKE, **fields):
        payload = self.payload if book == NIKE else self.fixture._prepare_payload(book)
        return self.call("prepare_leg", bookmaker=book, request={**payload, **fields})

    def pair(self):
        return self.call("prepare_parallel", legs={FORTUNA: self.fixture._prepare_payload(FORTUNA), NIKE: self.payload})

    def clear(self):
        return self.call("clear_betslips_and_park", bookmakers=[NIKE], park=False)

    def recheck(self):
        return self.call("recheck_prepared_leg", bookmaker=NIKE, request={"new_stake_eur": 3})

    def rejected(self, response, code=BLOCKED):
        self.assertEqual((response["ok"], response.get("http_status"), response.get("error")), (False, 409, code))
        self.assertNotIn(code, DEFER_BROKER_ERROR_CODES)

    def test_uncertain_click_is_neither_replayed_nor_cleared(self):
        self.nike, events, url = _uncertain_pick()
        self.payload.update(match_url=url, market="Zápas", selection="Trnava",
                            selection_id="777", market_id="555")
        self.open()
        failed = self.prepare()["result"]
        self.assertIn("Click delivery uncertain", failed["reason"])
        self.assertFalse(failed["ready"])
        # Nobody saw whose leg landed on the slip, so it stays and the browser is retired.
        self.assertFalse(self.pool.has_active_slot(NIKE))
        self.rejected(self.prepare())
        self.assertEqual(self.clear()["cleared"], [])
        self.rejected(self.pair())
        self.assertFalse(self.fortuna.prepare_calls)
        self.rejected(self.prepare())
        self.assertTrue(self.call("finish_attempt")["ok"])
        self.assertTrue(self.call("start_attempt", attempt_id=B, dry_run=True)["ok"])
        later = self.call("prepare_leg", attempt_id=B, bookmaker=NIKE, request=self.payload)["result"]
        self.assertEqual(later["status"], Status.BETSLIP_NOT_EMPTY.value)
        self.assertEqual(events, ["pick"])

    def test_engine_aborts_without_generating_a_replay(self):
        self.nike, events, _ = _uncertain_pick(totals=True)
        self.open(engine=True)
        env = {"PHASE_B_LIVE_EXECUTION": "0"}
        store = warm.PilotStore(self.root / "pilot.sqlite3", env=env, clock=lambda: NOW)
        self.addCleanup(store.close)
        journal = warm.ExecutionJournal(self.root / "journal.sqlite3")
        self.addCleanup(journal.close)
        warm._seed_logged_in_sessions(store, NOW)
        store.update_config({"mode": "dry_run"}, now_ts=NOW)
        engine = warm.PilotEngine(
            store=store, journal=journal, audit_store=warm.UnixSocketExecAuditStore(self.client),
            fortuna_adapter=warm.UnixSocketBookmakerAdapter(FORTUNA, self.client),
            nike_adapter=warm.UnixSocketBookmakerAdapter(NIKE, self.client),
            exec_client=self.client, env=env, clock=lambda: NOW,
        )
        raw = warm._make_arb_opp(NOW)
        raw["legs"][1].update(market_id="555", selection_id="777")
        from .tests_r38_receipts import synthetic_pair
        opp = warm.arb_opp_to_pilot_opportunity(synthetic_pair(raw, NOW - 1), now_ts=NOW)
        result = engine.execute_opportunity(opp, now_ts=NOW)
        self.assertEqual(result.status, warm.PilotAttemptStatus.ABORTED)
        self.assertIn("Click delivery uncertain", result.reason)
        self.assertEqual(events, ["pick"])
        self.assertEqual([op for op in self.client.ops if op.startswith("prepare")], ["prepare_parallel"])
        self.assertNotIn("submit_leg", self.client.ops)
        self.assertEqual(self.client.ops.count("finish_attempt"), 1)

    def test_entered_error_invalidates_ready_and_cannot_trigger_bridge_fallback(self):
        self.open()
        self.assertTrue(self.prepare()["result"]["ready"])
        with patch.object(self.nike, "prepare_leg", side_effect=BrowserDriverError("Click delivery uncertain")):
            failed = self.prepare()
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["error"], "prepare_failed")
        # A stale READY here would reach only the rejecting Mock installed by open().
        with self.subTest(operation="submit fence"):
            self.rejected(self.call("submit_leg", bookmaker=NIKE, dry_run=True))
        with self.subTest(operation="recheck fence"):
            self.rejected(self.recheck())
            self.assertFalse(self.nike.recheck_calls)
        self.assertTrue(self.clear()["ok"])
        request = PilotPrepareRequest(
            attempt_id=A, execution_id="veto", command_id="recheck", leg_role=LegRole.LEG1,
            bookmaker=NIKE, stake_cents=300, expected_odds=Decimal("2.10"), requested_at=NOW,
        )
        bridge = warm.UnixSocketBookmakerAdapter(NIKE, self.client)
        with self.assertRaises(PilotUnavailableError) as error:
            bridge.recheck_prepared_leg(request)
        self.assertEqual(error.exception.code, BLOCKED)
        self.rejected(self.prepare())
        self.assertTrue(self.prepare(FORTUNA)["result"]["ready"])

    def test_cleanup_removes_only_a_proven_own_leg(self):
        for live, book, end, scene in product((False, True), (NIKE, FORTUNA), ("clear_betslips_and_park", "finish_attempt"),
                                              ("foreign_before", "foreign_after_ready", "foreign_beside_own", "own", "own_recheck_raised", "proof_lost")):
            with self.subTest(live=live, book=book, end=end, scene=scene):
                self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
                adapter, fields, foreign, legs, removed, counters = _slip_book(book)
                adapter.receipt_binding_verified = True  # Simulated cleanup; submit raises unconditionally.
                self.nike, self.fortuna = ((adapter, warm._FakeWarmAdapter(FORTUNA)) if book == NIKE
                                           else (warm._FakeWarmAdapter(NIKE), adapter))
                if scene == "foreign_before":
                    foreign()
                self.open()
                self.handler._active_dry_run = not live  # The broker refuses a real LIVE start here; submit is mocked shut.
                self.enterContext(patch.object(self.handler, "_financial_check", return_value=None))
                request = {**self.fixture._prepare_payload(book), **fields}
                result = self.call("prepare_leg", bookmaker=book, request=request)["result"]
                if scene == "foreign_before":
                    self.assertEqual(result["status"], Status.BETSLIP_NOT_EMPTY.value)
                else:
                    self.assertTrue(result["ready"], result)
                if scene.startswith("foreign_") and scene != "foreign_before":
                    foreign(beside=scene == "foreign_beside_own")
                if scene == "own_recheck_raised":
                    with patch.object(adapter, "recheck_prepared_leg", side_effect=RuntimeError("lost")):
                        self.assertFalse(self.call("recheck_prepared_leg", bookmaker=book,
                                                   request={"new_stake_eur": 3})["ok"])
                if scene == "proof_lost":
                    self.handler._prepared_cache.clear()
                    self.handler._owned_cleanup_cache.clear()
                ended = self.call(end)
                self.assertTrue(ended["ok"])
                own = scene.startswith("own")
                kept = 2 if scene == "foreign_beside_own" else 1
                self.assertEqual((legs(), len(removed)), (0, 1) if own else (kept, 0))
                self.assertEqual(self.pool.has_active_slot(book), own, "an unproven slip must retire its browser")
                if end == "clear_betslips_and_park":
                    self.assertEqual((ended["cleared"], ended["failed"]), ([book], []) if own else ([], [book]))
                self.assertEqual(counters["submit_clicks"], 0)

    def test_repeated_prepare_replaces_only_its_own_leg(self):
        for live, book, foreign_pick in product((False, True), (NIKE, FORTUNA), (False, True)):
            with self.subTest(live=live, book=book, foreign_pick=foreign_pick):
                self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
                adapter, fields, foreign, legs, removed, counters = _slip_book(book)
                adapter.receipt_binding_verified = True
                self.nike, self.fortuna = ((adapter, warm._FakeWarmAdapter(FORTUNA)) if book == NIKE
                                           else (warm._FakeWarmAdapter(NIKE), adapter))
                self.open()
                self.handler._active_dry_run = not live
                self.enterContext(patch.object(self.handler, "_financial_check", return_value=None))
                request = {**self.fixture._prepare_payload(book), **fields}
                self.assertTrue(self.call("prepare_leg", bookmaker=book, request=request)["result"]["ready"])
                if foreign_pick:
                    foreign()
                again = self.call("prepare_leg", bookmaker=book, request=request)["result"]
                self.assertEqual(again["ready"], not foreign_pick, again)
                self.assertEqual((legs(), len(removed)), (1, 0 if foreign_pick else 1))
                if foreign_pick:
                    self.assertEqual(again["status"], Status.BETSLIP_NOT_EMPTY.value)
                self.assertEqual(counters["submit_clicks"], 0)

    def test_pre_entry_failures_preserve_ready_and_allow_retry(self):
        self.open()
        self.assertTrue(self.prepare()["result"]["ready"])
        self.assertEqual(self.prepare(stake_eur=0)["error"], "invalid_stake")
        self.assertTrue(self.recheck()["result"]["ready"])
        with patch.object(self.pool, "acquire_slot_adapter", side_effect=RuntimeError("cpu_psi_guard:fake")):
            self.assertEqual(self.prepare()["error"], "cpu_psi_guard")
        self.assertTrue(self.recheck()["result"]["ready"])
        self.assertTrue(self.prepare()["result"]["ready"])
        self.assertEqual(len(self.nike.prepare_calls), 2)

    def correction(self, status, *, recheck=False, selection_open=True, price=Decimal("1.95"), cap=300):
        method = "recheck_prepared_leg" if recheck else "prepare_leg"
        original = getattr(self.nike, method)

        def corrected(*args, **kwargs):
            return replace(original(*args, **kwargs), ready=False, status=status,
                           selection_open=selection_open, observed_odds=price,
                           max_stake_cents=cap if status == Status.STAKE_CAPPED else None,
                           prepare_token=None)

        with patch.object(self.nike, method, corrected):
            result = (self.recheck() if recheck else self.prepare())["result"]
        self.assertEqual(result["status"], status.value)
        self.assertFalse(result["ready"])

    def test_open_odds_and_cap_allow_recheck_and_corrected_prepare(self):
        self.open()
        for status in (Status.ODDS_DROPPED, Status.STAKE_CAPPED):
            with self.subTest(status=status):
                self.correction(status)
                fresh = self.recheck()["result"]
                self.assertTrue(fresh["ready"])
                self.assertEqual(fresh["stake_eur"], 3)
                self.correction(status)
                self.assertTrue(self.prepare(stake_eur=3)["result"]["ready"])
                self.correction(status, recheck=True)
                self.rejected(self.call("submit_leg", bookmaker=NIKE, dry_run=True), "not_prepared")
                self.assertTrue(self.recheck()["result"]["ready"])

    def test_closed_or_incomplete_correction_is_not_retryable(self):
        self.open()
        for index, (status, fields) in enumerate((
            (Status.ODDS_DROPPED, {"selection_open": False}),
            (Status.STAKE_CAPPED, {"selection_open": False}),
            (Status.ODDS_DROPPED, {"price": None}),
            (Status.STAKE_CAPPED, {"price": None}),
            (Status.STAKE_CAPPED, {"cap": None}),
        )):
            with self.subTest(status=status, fields=fields):
                if index:
                    self.assertTrue(self.call("finish_attempt")["ok"])
                    self.attempt = f"{A}_{index}"
                    self.assertTrue(self.call("start_attempt", dry_run=True)["ok"])
                self.correction(status, **fields)
                self.rejected(self.recheck())
                self.rejected(self.prepare())

    def test_single_owner_excludes_whole_pair_but_not_independent_book(self):
        self.open()
        with _during(self.nike, "prepare_leg", self.prepare) as owner:
            pair = self.pair()
            self.assertFalse(self.fortuna.prepare_calls, "peer started before the entire pair was reserved")
            self.rejected(pair, BUSY)
            self.rejected(self.prepare(), BUSY)
            self.rejected(self.recheck(), BUSY)
            self.rejected(self.call("submit_leg", bookmaker=NIKE, dry_run=True), BUSY)
            self.rejected(self.clear(), BUSY)
            self.assertTrue(self.prepare(FORTUNA)["result"]["ready"])
        self.assertTrue(owner.result()["result"]["ready"])
        self.assertEqual(len(self.nike.prepare_calls), 1)

    def test_pair_owner_excludes_single_before_adapter_io(self):
        self.open()
        with _during(self.nike, "prepare_leg", self.pair) as pair:
            self.rejected(self.prepare(), BUSY)
            self.rejected(self.clear(), BUSY)
        self.assertTrue(pair.result()["results"][NIKE]["ready"])
        self.assertEqual([len(a.prepare_calls) for a in (self.nike, self.fortuna)], [1, 1])

    def test_clear_owner_excludes_prepare_and_pair(self):
        self.open()
        self.assertTrue(self.prepare()["result"]["ready"])
        with _during(self.pool, "clear_prepared_slot", self.clear) as clearing:
            self.rejected(self.prepare(), BUSY)
            self.rejected(self.pair(), BUSY)
            self.assertFalse(self.fortuna.prepare_calls)
        self.assertEqual(clearing.result()["cleared"], [NIKE])
        self.assertTrue(self.prepare()["result"]["ready"])

    def test_idle_cannot_end_attempt_while_preparing(self):
        self.open()
        with _during(self.nike, "prepare_leg", self.prepare) as owner:
            with patch.object(warm.EXEC_BROKER, "DEFAULT_ATTEMPT_IDLE_SEC", -1):
                self.handler.check_idle_expiry()
            self.assertEqual(self.call("health")["active_attempt_id"], A)
            self.assertTrue(self.pool.has_active_slot(NIKE))
        self.assertTrue(owner.result()["result"]["ready"])
        self.assertTrue(self.recheck()["result"]["ready"])

    def test_finish_drains_pair_once_and_preserves_halt(self):
        self.open()
        summary = self.root / "audit" / A / "attempt.json"
        waiting = Event()
        wait = self.handler._ops_done.wait

        def observe_wait(*args, **kwargs):
            # The first finish still owns the state lock until Condition.wait releases it.
            waiting.set()
            return wait(*args, **kwargs)

        with patch.object(self.handler._ops_done, "wait", observe_wait), ThreadPoolExecutor(max_workers=1) as worker:
            with _during(self.nike, "prepare_leg", self.pair) as pair:
                finish = worker.submit(self.call, "finish_attempt", summary={"halt_triggered": False})
                self.assertTrue(waiting.wait(timeout=2))
                duplicate = self.call("finish_attempt", summary={"halt_triggered": True})
                self.assertEqual((duplicate.get("http_status"), duplicate.get("error")), (409, "single_flight_busy"))
                self.assertFalse(finish.done())
                self.assertFalse(summary.exists())
                self.assertEqual(self.call("health")["active_attempt_id"], A)
                self.assertTrue(self.pool.has_active_slot(NIKE))
                self.assertTrue(self.pool.has_active_slot(FORTUNA))
            self.assertTrue(pair.result()["results"][NIKE]["ready"])
            self.assertTrue(finish.result(timeout=3)["ok"])
        written = json.loads(summary.read_text(encoding="utf-8"))
        self.assertEqual(written["attempt_id"], A)
        self.assertIs(written["halt_triggered"], False)
        self.assertFalse(self.pool.desired_warm)
        self.assertFalse(self.pool.has_active_slot(NIKE))
        self.assertFalse(self.pool.has_active_slot(FORTUNA))
        self.assertTrue(self.call("start_attempt", attempt_id=B, dry_run=True)["ok"])
        response = self.call("recheck_prepared_leg", attempt_id=B, bookmaker=NIKE)
        self.assertEqual(response["error"], "not_prepared")
