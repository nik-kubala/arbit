"""R36: button amount, odds-change choice and network evidence around the submit. Offline, 0 bets."""
from __future__ import annotations

from collections import deque
from decimal import Decimal
from itertools import product
import json
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from surebet.execution.adapters import (
    AdapterSubmitStatus as S, AnomalyCode, FortunaSKAdapter, NikeSKAdapter, PilotArmGuard, SubmitLegResult,
)
from surebet.execution.adapters import submit_evidence as ev
from surebet.execution.adapters.driver import ActiveCdpClient
from surebet.execution.adapters.tests_adapters import FakeElement, _build_fortuna_match_driver, _build_nike_match_driver
from surebet.execution.adapters.tests_r27_dryrun_adapters import _FakeCdpDriver

BOOKS = {
    "FortunaSK": (_build_fortuna_match_driver, FortunaSKAdapter, "https://www.ifortuna.sk/match/1", "Slovan",
                  Decimal("2.10"), {"selection_id": "ufo:opt:m1-k1-1"}),
    "NikeSK": (_build_nike_match_driver, NikeSKAdapter, "https://www.nike.sk/tipovanie/futbal/slovan-trnava", "Trnava",
               Decimal("1.90"), {"selection_id": "777", "market_id": "555"}),
}
POLICY = "#combine-betslip-odds-policy .fortuna-smart-dropdown__trigger-label"


def leg(book, label=None):
    build, cls, url, selection, odds, ids = BOOKS[book]
    drv, state = build()
    guard = PilotArmGuard.armed(arm_token="arm-r36", env={"PHASE_B_LIVE_EXECUTION": "1"})
    adapter = cls(drv, pilot_guard=guard, poll_interval_s=0.01)
    if label is not None:
        state["submit_btn"].inner_text = lambda: label
    return drv, state, adapter, adapter.prepare_leg(url, "Zápas", selection, 5, odds, **ids)


@patch.dict("os.environ", PHASE_B_LIVE_EXECUTION="0")
class DryPaymentTests(unittest.TestCase):
    label = "ZAPLATIŤ A STAVIŤ\n9,00\u00a0€"

    def prepare(self, label, *, dry=True, book="FortunaSK", guard=None):
        build, cls, url, selection, odds, ids = BOOKS[book]
        driver, state = build()
        adapter = cls(driver, pilot_guard=guard)
        state["submit_btn"].inner_text = lambda: label
        prepared = adapter.prepare_leg(url, "Zápas", selection, 9, odds, **ids, allow_balance_below_stake=dry)
        self.addCleanup(lambda: self.assertEqual(state["submit_clicks"], 0))
        return adapter, state["submit_btn"], prepared

    def test_dry_payment_stops_before_press_and_cannot_be_reused_live(self):
        adapter, button, prepared = self.prepare(self.label)
        self.assertTrue(prepared.ready, prepared.reason)
        again = adapter.recheck_prepared_leg(prepared)
        self.assertTrue(again.ready, again.reason)
        self.assertEqual(adapter.submit_leg(again, dry_run=True).status, S.DRY_RUN_HALT)
        # A later repaint to the normal label must not turn a rehearsal into a live ticket.
        button.inner_text = lambda: "STAVIŤ 9,00 €"
        guard = PilotArmGuard.armed(arm_token="arm-r36", env={"PHASE_B_LIVE_EXECUTION": "1"})
        adapter.receipt_binding_verified = True
        with patch.object(adapter, "_odds_policy", return_value=None):
            for result in (prepared, again):
                sub = adapter.submit_leg(result, dry_run=False, pilot_guard=guard)
                self.assertEqual((sub.status, sub.reason), (S.ABORTED, "dry_run_only_preparation"))

    def test_payment_still_requires_exact_amount_at_every_read(self):
        for label in ("ZAPLATIŤ A STAVIŤ 90,00 €", "ZAPLATIŤ A STAVIŤ 9,00 € 9 €",
                      "ZAPLATIŤ A STAVIŤ 9,00 CZK", "ZAPLATIŤ A STAVIŤ 9,000 €", "ZAPLATIŤ 9 €"):
            with self.subTest(label=label):
                self.assertEqual(self.prepare(label)[2].reason, "submit_amount_mismatch")
        adapter, button, prepared = self.prepare(self.label)
        self.assertTrue(prepared.ready, prepared.reason)
        labels = deque([self.label])
        button.inner_text = lambda: labels.popleft() if labels else "ZAPLATIŤ A STAVIŤ 5,00 €"
        self.assertEqual(adapter.submit_leg(prepared).reason, "pre_submit_stake_amount_mismatch")
        self.assertEqual(adapter.recheck_prepared_leg(prepared).reason, "recheck_submit_amount_mismatch")

    def test_payment_requires_disarmed_fortuna_rehearsal(self):
        guard = PilotArmGuard.armed(arm_token="arm-r36", env={"PHASE_B_LIVE_EXECUTION": "1"})
        for options in ({"dry": False}, {"book": "NikeSK"}, {"guard": guard}):
            with self.subTest(keys=list(options)):
                self.assertEqual(self.prepare(self.label, **options)[2].reason, "submit_amount_mismatch")
        with patch.dict("os.environ", PHASE_B_LIVE_EXECUTION="1"):
            self.assertEqual(self.prepare(self.label)[2].reason, "submit_amount_mismatch")
        adapter, _, prepared = self.prepare(self.label)
        self.assertTrue(prepared.ready, prepared.reason)
        self.assertEqual(adapter.submit_leg(prepared, dry_run=True, pilot_guard=guard).status, S.ABORTED)
        with patch.dict("os.environ", PHASE_B_LIVE_EXECUTION="1"):
            self.assertEqual(adapter.recheck_prepared_leg(prepared).reason, "recheck_submit_amount_mismatch")
            self.assertEqual(adapter.submit_leg(prepared, dry_run=True).status, S.ABORTED)


class AmountTests(unittest.TestCase):
    def test_prepare_refuses_any_other_amount(self):
        for book in BOOKS:
            for label in ("Staviť 50,00 €", "Staviť", "", "Staviť 5,00 € 5,00 €", "Staviť 5,00 CZK", "Staviť 5,00",
                          "Staviť 5,00 5,00 €", "Staviť 5 00 €", "Staviť 5,000 €", "Staviť 0 005 €",
                          "Staviť 5,00 € z 9,00 €"):
                with self.subTest(book=book, label=label):
                    _, state, _, prep = leg(book, label)
                    self.assertEqual((prep.ready, prep.reason), (False, "submit_amount_mismatch"))
                    self.assertEqual(state["submit_clicks"], 0)
            for label in ("STAVIŤ 5,00 €", "Staviť 5.00 €"):
                self.assertTrue(leg(book, label)[3].ready, (book, label))
            adapter = leg(book)[2]
            self.assertTrue(adapter._submit_label_matches("Staviť 1\xa0000,50 €", 100050))

    def test_recheck_and_submit_read_the_amount_again(self):
        for book in BOOKS:
            with self.subTest(book=book), patch.object(FortunaSKAdapter, "_odds_policy", lambda self: None):
                _, state, adapter, prep = leg(book)
                adapter.receipt_binding_verified = True
                self.assertTrue(prep.ready, prep.reason)
                # Right on the first read inside submit_leg, wrong just before the click.
                for dry in (True, False):
                    reads = deque(["Staviť 5,00 €"])
                    state["submit_btn"].inner_text = lambda: reads.popleft() if reads else "Staviť 50,00 €"
                    result = adapter.submit_leg(prep, dry_run=dry)
                    self.assertEqual((result.status, result.reason), (S.ABORTED, "pre_submit_stake_amount_mismatch"))
                again = adapter.recheck_prepared_leg(prep)
                self.assertEqual((again.ready, again.reason), (False, "recheck_submit_amount_mismatch"))
                self.assertEqual(state["submit_clicks"], 0)

    def test_wrong_amount_on_leg_2_means_no_click_on_either_leg(self):
        from surebet.execution.adapter import PrepareStatus
        from surebet.execution.pilot_contracts import MockPilotAdapter, PilotPrepareResult
        from surebet.execution.tests_pilot_engine import T0, _make_opp, _setup_live_engine

        core = leg("NikeSK", "Staviť 50,00 €")[3].to_core_result()
        self.assertNotEqual(core.status, PrepareStatus.READY)
        with tempfile.TemporaryDirectory() as tmp:
            fortuna, nike = MockPilotAdapter("FortunaSK"), MockPilotAdapter("NikeSK", prepare_status=core.status)
            engine, store, journal, _, _, ledger = _setup_live_engine(tmp, fortuna=fortuna, nike=nike)
            self.addCleanup(ledger.close)
            self.addCleanup(store.close)
            self.addCleanup(journal.close)
            engine.execute_opportunity(_make_opp(), now_ts=T0)
            self.assertEqual((fortuna.submit_calls, nike.submit_calls), ([], []))
            self.assertTrue(nike.prepare_calls)


class OddsPolicyTests(unittest.TestCase):
    def test_fortuna_live_stops_until_a_safe_choice_is_proved(self):
        for text in (None, "Prijať všetky zmeny kurzov", "Neznáma voľba"):
            with self.subTest(text=text):
                drv, state, adapter, prep = leg("FortunaSK")
                adapter.receipt_binding_verified = True
                self.assertTrue(prep.ready, prep.reason)
                if text is not None:
                    drv.elements[POLICY] = [FakeElement(text=text)]
                result = adapter.submit_leg(prep, dry_run=False)
                self.assertEqual((result.status, result.reason), (S.ABORTED, "pre_submit_odds_policy_unproven"))
                self.assertEqual(adapter.submit_leg(prep, dry_run=True).status, S.DRY_RUN_HALT)
                self.assertEqual(state["submit_clicks"], 0)


class Socket:
    """Scripted CDP socket: answers commands, lets the test inject events and withhold bodies."""

    def __init__(self):
        self.queue, self.bodies, self.held = deque(), {}, []

    def send_text(self, text):
        msg = json.loads(text)
        if msg["method"] != "Network.getResponseBody":
            self.queue.append({"id": msg["id"], "result": {}})
            return
        body = self.bodies.get(msg["params"]["requestId"])
        if body == "error":
            self.queue.append({"id": msg["id"], "error": {"message": "No resource"}})
        elif body is None:
            self.held.append(msg["id"])
        else:
            self.queue.append({"id": msg["id"], "result": {"body": body, "base64Encoded": False}})

    def recv_text(self, timeout=None):
        if not self.queue:
            raise TimeoutError
        return json.dumps(self.queue.popleft())

    def close(self):
        pass

    def answer(self, request, url, body, session="top-sess"):
        self.receive(request, url, body, session)
        self.finish(request, session)

    def receive(self, request, url, body, session="top-sess"):
        self.bodies[request] = body if body in (None, "error") else json.dumps(body)
        self.queue.append({"method": "Network.responseReceived", "sessionId": session,
                           "params": {"requestId": request, "response": {"url": url, "status": 200}}})

    def finish(self, request, session="top-sess"):
        self.queue.append({"method": "Network.loadingFinished", "sessionId": session, "params": {"requestId": request}})


ID, OTHER = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
NIKE = "https://api.nike.sk/betslip/submit/"
FORTUNA = "https://api.ifortuna.sk/betslips/current/submit"


def nike(state, bid=ID):
    return {"evaluatedBetslipData": {"betslipId": bid}, "token": "SECRET-TOKEN", "submission": {"status": {"type": state}}}


class EvidenceTests(unittest.TestCase):
    def run_submit(self, answers, page=S.ACCEPTED, book="NikeSK", dry_run=False, finish=None):
        """``answers``: (url, body) pairs that arrive while the page result is being read.

        ``finish``: the order in which their bodies finish loading; one left out is still loading."""
        self.ws, self.steps = Socket(), []
        client = ActiveCdpClient.__new__(ActiveCdpClient)
        client._ws, client._next_id, client._events, client._default_timeout, client._broken = self.ws, 1, [], 1.0, False
        self.client = client

        def submit(_self, _leg, *, dry_run=True, **_kw):
            for n, answer in enumerate(answers):
                (self.ws.answer if finish is None else self.ws.receive)(f"r{n}", *answer)
            for n in finish or ():
                self.ws.finish(f"r{n}")
            for _ in range(4):
                client.send("Runtime.evaluate", {"expression": "1"})
            return SubmitLegResult(status=page, bookmaker=book, dry_run=dry_run, observed_at=1.0, ticket_id="T-1",
                                   accepted_stake_cents=500, accepted_odds=Decimal("2.10"), audit_step_seq=7)

        adapter = SimpleNamespace(_driver=_FakeCdpDriver("https://www.nike.sk/", client=client), bookmaker=book,
                                  _resolve_audit=lambda a: a, _record_audit=lambda **k: self.steps.append(k) or 8)
        with patch.object(ev, "SETTLE_S", 0.25):
            result = ev.with_submit_evidence(submit)(adapter, None, dry_run=dry_run)
        self.assertIsNone(client.observer)
        self.assertFalse(client.is_broken)
        self.assertEqual(client.send("Runtime.evaluate"), {})  # The storno path still has a working transport.
        self.assertNotIn("SECRET", repr(self.steps) + repr(result))
        return result

    def test_contradiction_only_ever_becomes_uncertain(self):
        for page, state, want in (
            (S.ACCEPTED, "Accepted", S.ACCEPTED), (S.ACCEPTED, "Rejected", S.UNCERTAIN),
            (S.CAPPED, "AwaitingClientDecision", S.UNCERTAIN), (S.ACCEPTED, "Brandnew", S.ACCEPTED),
            (S.REJECTED, "Rejected", S.REJECTED), (S.REJECTED, "Accepted", S.UNCERTAIN),
            (S.REJECTED, "Submitting", S.UNCERTAIN), (S.UNCERTAIN, "Accepted", S.UNCERTAIN),
            (S.UNCERTAIN, "Rejected", S.UNCERTAIN),
        ):
            with self.subTest(page=page, state=state):
                result = self.run_submit([(NIKE + ID, nike(state))], page)
                self.assertEqual(result.status, want)
                self.assertEqual(result.ticket_id, "T-1")
                if want is S.UNCERTAIN and page is not S.UNCERTAIN:
                    self.assertEqual(result.anomaly_code, AnomalyCode.UNCERTAIN)
                    self.assertEqual(set(self.steps[-1]["meta"]),
                                     {"network_state", "network_id_match", "network_status", "page_status"})

    def test_newest_state_wins_and_unattributable_answers_change_nothing(self):
        waiting = (NIKE + ID, nike("AwaitingBookmakerDecision"))
        for name, answers in {
            "awaiting then accepted": [waiting, (NIKE + ID, nike("Accepted"))],
            "no answer": [],
            "ids disagree": [(NIKE + ID, nike("Rejected", OTHER))],
            "no id": [("https://api.nike.sk/betslip/submit/", {"submission": {"status": {"type": "Rejected"}}})],
            "other host": [("https://nike.sk.evil.example/betslip/submit/" + ID, nike("Rejected"))],
            "other session": [(NIKE + ID, nike("Rejected"), "foreign")],
            "both submits accepted": [(NIKE + ID, nike("Accepted")), (NIKE + OTHER, nike("Accepted", OTHER))],
            "unknown then accepted": [waiting, (NIKE + ID, None), (NIKE + ID, nike("Accepted"))],
        }.items():
            with self.subTest(name):
                self.assertEqual(self.run_submit(answers).status, S.ACCEPTED)

    def check_contradiction_stays(self, first, newer, book="NikeSK", page=S.ACCEPTED, state=None):
        real, sent = ev.time.sleep, []

        def late(seconds):
            if not sent:
                sent.append(1)
                self.ws.answer("late", *newer)
            real(seconds)

        with self.subTest(arrives="before the first read"):
            self.assertEqual(self.run_submit([first, newer], page, book).status, S.UNCERTAIN)
            self.assertEqual(self.steps[-1]["meta"]["network_state"], state)
        with self.subTest(arrives="while settling"), patch.object(ev.time, "sleep", late):
            self.assertEqual(self.run_submit([first], page, book).status, S.UNCERTAIN)
            self.assertEqual(self.steps[-1]["meta"]["network_state"], state)

    def test_an_answer_of_unknown_origin_never_cancels_a_contradiction(self):
        rejected, bare = (NIKE + ID, nike("Rejected")), "https://api.nike.sk/betslip/submit/"
        for name, newer, state in (
            ("rejected, no id", (bare, nike("Rejected", None)), "rejected"),
            ("accepted, no id", (bare, nike("Accepted", None)), "rejected"),
            ("other submit rejected", (NIKE + OTHER, nike("Rejected", OTHER)), "rejected"),
            ("other submit accepted", (NIKE + OTHER, nike("Accepted", OTHER)), "mixed"),
            ("other submit, no body", (NIKE + OTHER, None), "rejected"),
        ):
            with self.subTest(name):
                self.check_contradiction_stays(rejected, newer, state=state)
                self.assertEqual(self.steps[-1]["meta"]["network_id_match"], OTHER not in newer[0])
        # The page says rejected, one of two submits went through.
        self.check_contradiction_stays((NIKE + ID, nike("Accepted")), (NIKE + OTHER, nike("Rejected", OTHER)),
                                       page=S.REJECTED, state="mixed")
        for body in ({"overaskStatus": "PENDING"}, {"betslipNumbers": ["N1"]}):
            with self.subTest(fortuna=body):
                self.check_contradiction_stays((FORTUNA, {"overaskStatusId": 9, "overaskStatus": "REJECTED"}),
                                               (FORTUNA, body), "FortunaSK", state="rejected")

    def test_only_a_newer_known_state_replaces_a_contradiction(self):
        bare = "https://api.nike.sk/betslip/submit/"
        for old in ("Rejected", "AwaitingBookmakerDecision"):
            first = (NIKE + ID, nike(old))
            for name, newer in {"body never came": (NIKE + ID, None), "body request failed": (NIKE + ID, "error"),
                                "unknown state": (NIKE + ID, nike("Brandnew")), "empty, no id": (bare, {}),
                                "body never came, no id": (bare, None)}.items():
                with self.subTest(name, old=old):
                    self.check_contradiction_stays(first, newer, state="rejected" if old == "Rejected" else "waiting")

    def test_answers_count_in_arrival_order_and_clashing_verdicts_are_mixed(self):
        def fortuna(status, numbers=()):
            return FORTUNA, {"overaskStatusId": 9, "overaskStatus": status, "betslipNumbers": list(numbers)}

        for book, wait, yes, no in (
            ("NikeSK", *((NIKE + ID, nike(s)) for s in ("AwaitingBookmakerDecision", "Accepted", "Rejected"))),
            ("FortunaSK", fortuna("PENDING"), fortuna("ACCEPTED", ["N1"]), fortuna("REJECTED")),
        ):
            for order in ((0, 1), (1, 0)):
                for answers in ([yes, no], [no, yes]):
                    for page in (S.ACCEPTED, S.CAPPED, S.REJECTED):
                        with self.subTest(book=book, order=order, first=answers[0][1], page=page):
                            self.assertEqual(self.run_submit(answers, page, book, finish=order).status, S.UNCERTAIN)
                            self.assertEqual(self.steps[-1]["meta"]["network_state"], "mixed")
                for answers, page, want, state in (
                    ([wait, yes], S.ACCEPTED, S.ACCEPTED, "accepted"), ([wait, no], S.REJECTED, S.REJECTED, "rejected"),
                    ([yes, wait], S.ACCEPTED, S.UNCERTAIN, "waiting"), ([no, wait], S.REJECTED, S.UNCERTAIN, "waiting"),
                ):
                    with self.subTest(book=book, order=order, page=page, state=state):
                        self.assertEqual(self.run_submit(answers, page, book, finish=order).status, want)
                        self.assertEqual(self.steps[-1]["meta"]["network_state"], state)
            # The middle body is still loading: it keeps its place and says nothing yet.
            for answers, want, state in (([wait, no, yes], S.ACCEPTED, "accepted"), ([wait, yes, no], S.UNCERTAIN, "rejected"),
                                         ([yes, wait, no], S.UNCERTAIN, "mixed")):
                with self.subTest(book=book, loading=1, state=state):
                    self.assertEqual(self.run_submit(answers, S.ACCEPTED, book, finish=(2, 0)).status, want)
                    self.assertEqual(self.steps[-1]["meta"]["network_state"], state)
            # An older body that finishes last must not become the newest state.
            real, sent = ev.time.sleep, []

            def late(seconds):
                if not sent:
                    sent.append(1)
                    self.ws.finish("r0")
                real(seconds)

            with self.subTest(book=book, late=0), patch.object(ev.time, "sleep", late):
                self.assertEqual(self.run_submit([wait, yes], S.REJECTED, book, finish=(1,)).status, S.UNCERTAIN)
                self.assertEqual(self.steps[-1]["meta"]["network_state"], "accepted")

    def test_every_short_sequence_of_answers(self):
        def fortuna(state, bid):
            return "/betslips/current/submit", {
                "overaskStatusId": bid, "overaskStatus": {"rejected": "REJECTED", "waiting": "PENDING"}.get(state),
                "betslipNumbers": ["N1"] if state == "accepted" else []}

        def nike_answer(state, bid):
            name = {"accepted": "Accepted", "rejected": "Rejected", "waiting": "Submitting"}.get(state, "Brandnew")
            return "/betslip/submit/", nike(name, bid)

        states = ("accepted", "rejected", "waiting", None)
        for book, make in (("NikeSK", nike_answer), ("FortunaSK", fortuna)):
            answer = {(s, i): make(s, i) for s in states for i in (ID, OTHER, None)}
            for seq in (q for n in range(1, 6) for q in product(states, repeat=n)):
                known = [s for s in seq if s]
                want = "mixed" if {"accepted", "rejected"} <= set(known) else known[-1] if known else None
                self.assertEqual(ev.latest_state(book, [answer[s, ID] for s in seq]), (want, True), (book, seq))
            for seq in (q for n in range(1, 5) for q in product(answer, repeat=n)):
                state, match = ev.latest_state(book, [answer[a] for a in seq])
                ours = [(s, i) for s, i in seq if i]
                known = {s for s, _ in ours if s}
                last = {i: s for s, i in ours if s}
                self.assertEqual(match, len({i for _, i in ours}) == 1, (book, seq))
                if not known:
                    self.assertIsNone(state, (book, seq))
                elif len(known) == 1:
                    self.assertEqual(state, *known, (book, seq))
                else:  # A verdict survives only without the opposite one and with no submit still waiting.
                    clean = "waiting" not in last.values() and not {"accepted", "rejected"} <= known
                    self.assertEqual(state in ("accepted", "rejected"), clean, (book, seq))
                    self.assertIsNotNone(state, (book, seq))

    def test_final_state_arriving_during_the_settle_time_lifts_the_doubt(self):
        real = ev.time.sleep
        for final, want in (("Accepted", S.ACCEPTED), ("Rejected", S.UNCERTAIN)):
            sent = []

            def late(seconds):
                if not sent:
                    sent.append(1)
                    self.ws.answer("late", NIKE + ID, nike(final))
                real(seconds)

            with self.subTest(final), patch.object(ev.time, "sleep", late):
                self.assertEqual(self.run_submit([(NIKE + ID, nike("Submitting"))]).status, want)
                self.assertEqual(self.steps[-1]["meta"]["network_state"], final.lower())

    def test_known_contradiction_survives_a_lost_connection(self):
        for page, late in ((S.ACCEPTED, False), (S.CAPPED, False), (S.ACCEPTED, True)):
            def lost(_seconds):
                if late:  # A newer answer is announced, but its body never comes.
                    self.ws.answer("late", NIKE + ID, None)
                    self.client.send("Runtime.evaluate")
                failure = patch.object(self.client, "send", side_effect=TimeoutError("lost"))
                failure.start()
                self.addCleanup(failure.stop)
                self.lost = failure

            stop = ActiveCdpClient.stop_observing

            def restored(client):
                self.lost.stop()
                stop(client)

            with (self.subTest(page=page, late=late), patch.object(ev.time, "sleep", lost),
                  patch.object(ActiveCdpClient, "stop_observing", restored)):
                self.assertEqual(self.run_submit([(NIKE + ID, nike("Rejected"))], page).status, S.UNCERTAIN)
                self.assertEqual(self.steps[-1]["meta"]["network_state"], "rejected")

    def test_fortuna_needs_a_ticket_number(self):
        def body(status, numbers=()):
            return {"overaskStatusId": 9, "overaskStatus": status, "betslipNumbers": list(numbers)}

        for page, status, numbers, want in (
            (S.ACCEPTED, "ACCEPTED", ["N1"], S.ACCEPTED), (S.REJECTED, "ACCEPTED", ["N1"], S.UNCERTAIN),
            (S.REJECTED, "ACCEPTED", [], S.REJECTED),  # No number: unknown, not a ticket.
            (S.ACCEPTED, "PENDING", [], S.UNCERTAIN), (S.ACCEPTED, "REJECTED", [], S.UNCERTAIN),
        ):
            with self.subTest(page=page, status=status, numbers=numbers):
                self.assertEqual(self.run_submit([(FORTUNA, body(status, numbers))], page, "FortunaSK").status, want)

    def test_events_stay_for_their_readers_and_dry_run_is_untouched(self):
        self.run_submit([(NIKE + ID, nike("Accepted"))])
        self.assertEqual([e["method"] for e in self.client.drain_events()],
                         ["Network.responseReceived", "Network.loadingFinished"])
        self.run_submit([(NIKE + ID, nike("Rejected"))], S.DRY_RUN_HALT, dry_run=True)
        self.assertEqual((self.steps, self.ws.held), ([], []))
        with self.assertRaises(ValueError):
            self.client.post_unawaited("Input.dispatchMouseEvent", {})


if __name__ == "__main__":
    unittest.main()
