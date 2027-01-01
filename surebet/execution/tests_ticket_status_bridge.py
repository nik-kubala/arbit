"""Offline reconciliation with a mock broker and simulated execution legs."""
import importlib.machinery
import importlib.util
import json
import socket
import time
import unittest
from dataclasses import replace
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from .adapter import CancelTicketRequest, DualProofCancellationEvidence, KillSwitch, LegRole, TicketStatus, TicketStatusRequest
from .adapters.base import AnomalyCode, CoreExecutionAdapterBridge, PilotArmGuard, StornoStatus
from .adapters.driver import ActiveCdpPageDriver, BrowserDriverError, PlaywrightPageDriver
from .adapters.fortuna import FortunaSKAdapter
from .adapters.nike import NikeSKAdapter
from .adapters.tests_adapters import FakeElement, _build_storno_driver
from .journal import StornoConfirmationError
from .pilot_contracts import (
    CRITICAL_HALT_ANOMALIES, PILOT_LEG1_BOOKMAKER, PILOT_LEG2_BOOKMAKER,
    KwargPilotAdapterWrapper,
    MockPilotAdapter, PilotAnomalyCode, PilotAttemptStatus, PilotCancelStatus, PilotSubmitStatus, PilotUnavailableError,
)
from .pilot_exec_bridge import UnixSocketBookmakerAdapter
from .readers.models import (
    RefundNodeDetached, TicketReadStatus, refund_nodes, refund_selector, refund_text, refund_ticket_rows, refund_visible,
)
from .readers.fixtures import bookmaker_pages, launch_headless_chromium
from .readers.registry import get_readonly_reader
from .state_machine import CancellationProof, CreditFinality, LedgerRefundConfirmation, credit_finality
from .tests_pilot_engine import T0, _make_opp, _setup_live_engine, _tmp_root


def _fixture_statuses():
    return patch("surebet.execution.state_machine._FINAL_CREDIT_STATUSES", frozenset(
        (book, source, "fixture_final") for book in ("FortunaSK", "NikeSK")
        for source in ("ledger_payment", "ledger_credit")))


def _wire_final(at):
    return dict(schema="refund_credit/v1", provider_status="fixture_final", observed_at=at,
                credit_finality="final", metadata={})


def _credit_times(ledger):
    with ledger.locked() as db:
        return [r[0] for r in db.execute("SELECT effective_us FROM events WHERE kind='credit'")]


def _offline_broker():
    path = Path(__file__).resolve().parents[2] / "deploy/phase-b/pilot-broker/phaseb-exec-broker"
    loader = importlib.machinery.SourceFileLoader("refund_broker", str(path))
    broker = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(broker)
    # Keep the broker's clock independent of the adapter and the host's calendar.
    broker.time = Mock(wraps=broker.time)
    broker.time.time.return_value = T0 + 5
    return broker


class ProductionFinality(unittest.TestCase):
    def test_no_production_or_wire_simulator_status_is_trusted(self):
        from .state_machine import _FINAL_CREDIT_STATUSES
        self.assertFalse(_FINAL_CREDIT_STATUSES)
        for status in ("fixture_final", "posted", "final", "simulated_refund", None):
            self.assertIs(credit_finality("FortunaSK", "ledger_credit", status), CreditFinality.UNKNOWN)


class TicketStatusBridge(unittest.TestCase):
    def setUp(self):
        self.enterContext(_fixture_statuses())
        self.request = TicketStatusRequest(
            execution_id="exec", intent_id="intent", bookmaker="FortunaSK",
            queried_at=5.0, ticket_id="ticket", leg_role=LegRole.LEG1,
            for_cancellation=True, expected_stake_cents=175, accepted_at=2.0,
        )
        self.identity = {"bookmaker": "FortunaSK", "ticket_id": "ticket"}
        self.receipt = {**self.identity, "cancellation_ref": "receipt", "cancelled_at": 3.0,
                        "evidence_type": "provider_cancellation_receipt"}
        # Synthetic fully evidenced credit, independent of the observation clock.
        self.credit = {**self.identity, **_wire_final(5.0), "ledger_entry_id": "credit", "refunded_cents": 175,
                       "direction": "credit", "entry_type": "storno_refund",
                       "confirmed_at": 4.0, "currency": "EUR", "source": "ledger_payment"}
        self.accepted = {"accepted_stake_cents": 175, "accepted_odds": "2.10", "accepted_at": 2.0}

    def query(self, raw):
        client = Mock()
        client.call.return_value = {"ok": True, "result": raw}
        result = UnixSocketBookmakerAdapter("FortunaSK", client).query_ticket_status(self.request)
        self.assertEqual([call.args[0]["op"] for call in client.call.call_args_list], ["query_ticket_status"])
        return result

    def test_invalid_request_never_queries_another_bookmaker_or_an_unspecified_ticket(self):
        client = Mock()
        adapter = UnixSocketBookmakerAdapter("FortunaSK", client)
        for request in (replace(self.request, bookmaker="NikeSK"), replace(self.request, ticket_id=None)):
            with self.assertRaises(PilotUnavailableError):
                adapter.query_ticket_status(request)
        client.call.assert_not_called()
        inner = Mock()
        wrapper = KwargPilotAdapterWrapper(inner, bookmaker="FortunaSK", clock=lambda: 5.0)
        with self.assertRaises(PilotUnavailableError):
            wrapper.query_ticket_status(replace(self.request, bookmaker="NikeSK"))
        with self.assertRaises(PilotUnavailableError):
            wrapper.cancel_leg_online(CancelTicketRequest(
                bookmaker="NikeSK", ticket_id="ticket", execution_id="e", intent_id="i", command_id="c",
                expected_refund_cents=175, accepted_at=2.0, requested_at=3.0,
            ))
        self.assertEqual(inner.mock_calls, [])

    def test_matching_confirmed_reply_keeps_acceptance(self):
        result = self.query({**self.identity, **self.accepted, "status": "CONFIRMED"})
        self.assertEqual(result.status, TicketStatus.CONFIRMED)
        self.assertEqual((result.bookmaker, result.ticket_id), ("FortunaSK", "ticket"))
        self.assertEqual((result.accepted_cents, result.accepted_odds, result.accepted_at), (175, Decimal("2.10"), 2.0))

    def test_refund_failure_codes_survive_both_bridges_without_untrusted_details(self):
        for reason in ("refund_conflict", "refund_nonfinal", "refund_reversed", "refund_time_invalid",
                       "refund_unbound", "refund_conflict untrusted detail"):
            raw = {**self.identity, "status": "CANCELLED", "observed_at": 5.0,
                   "anomaly_code": "STORNO_UNVERIFIED", "reason": reason}
            local = KwargPilotAdapterWrapper(
                SimpleNamespace(query_ticket_status=lambda request: raw), bookmaker="FortunaSK", clock=lambda: 5.0)
            for path, query in (("typed", lambda: local.query_ticket_status(self.request)),
                                ("socket", lambda: self.query(raw))):
                with self.subTest(path=path, reason=reason):
                    result = query()
                    self.assertIs(result.status, TicketStatus.UNKNOWN)
                    self.assertIsNone(result.dual_proof)
                    self.assertIs(result.anomaly_code, PilotAnomalyCode.UNCERTAIN)
                    expected = "invalid_ticket_status_evidence" if " " in reason else reason
                    self.assertEqual(result.reason, expected)

    def test_final_status_alone_cannot_identify_a_ticket(self):
        for status in ("CONFIRMED", "CAPPED", "CANCELLED", "REJECTED"):
            with self.subTest(status=status):
                result = self.query({"status": status})
                self.assertEqual(result.status, TicketStatus.UNKNOWN)
                self.assertEqual(result.anomaly_code, PilotAnomalyCode.UNCERTAIN)

    def test_wrong_or_missing_identity_cannot_relabel_success_or_release_evidence(self):
        evidence = {"cancellation_proof": self.receipt, "ledger_refund": self.credit}
        for status in ("CONFIRMED", "CANCELLED"):
            for key, value in (("ticket_id", "other"), ("bookmaker", "NikeSK"),
                               ("ticket_id", None), ("bookmaker", ""), ("ticket_id", ""), ("bookmaker", None)):
                with self.subTest(status=status, key=key, missing=value is None):
                    raw = {**self.identity, **self.accepted, "status": status, "observed_at": 9.0,
                           "reason": "untrusted", "evidence": evidence, "dual_proof_confirmed": True}
                    if value is None:
                        del raw[key]
                    else:
                        raw[key] = value
                    result = self.query(raw)
                    self.assertEqual(result.status, TicketStatus.UNKNOWN)
                    self.assertIn(result.anomaly_code, CRITICAL_HALT_ANOMALIES)
                    self.assertIsNone(result.ticket_id)
                    self.assertIsNone(result.dual_proof)
                    self.assertIsNone(result.accepted_cents)
                    self.assertIsNone(result.accepted_odds)
                    self.assertIsNone(result.accepted_at)
                    self.assertEqual(result.observed_at, self.request.queried_at)
                    self.assertNotIn("untrusted", result.reason)

    def test_unbound_pending_cannot_carry_acceptance_or_contradict_the_query(self):
        for fields in ({"ticket_id": "other"}, {"bookmaker": None}, self.accepted,
                       {"evidence": {"ledger_refund": self.credit}}):
            with self.subTest(fields=tuple(fields)):
                result = self.query({"status": "PENDING", **fields})
                self.assertEqual(result.status, TicketStatus.UNKNOWN)
                self.assertEqual(result.anomaly_code, PilotAnomalyCode.UNCERTAIN)
                self.assertIsNone(result.accepted_cents)
                self.assertIsNone(result.dual_proof)

    def test_cancelled_evidence_requires_two_independent_matching_fresh_proofs(self):
        for case, receipt, credit, complete in (
            ("valid", self.receipt, self.credit, True),
            ("old receipt", {**self.receipt, "cancelled_at": 1.0}, self.credit, False),
            ("old credit", self.receipt, {**self.credit, "confirmed_at": 1.0}, False),
            ("wrong ticket", {**self.receipt, "ticket_id": "other"}, self.credit, False),
            ("wrong book", self.receipt, {**self.credit, "bookmaker": "NikeSK"}, False),
            ("wrong amount", self.receipt, {**self.credit, "refunded_cents": 174}, False),
            ("same reference", self.receipt, {**self.credit, "ledger_entry_id": "receipt"}, False),
            ("no credit", self.receipt, None, False),
            ("no receipt", None, self.credit, False),
        ):
            with self.subTest(case=case):
                result = self.query({
                    **self.identity, "status": "CANCELLED", "dual_proof_confirmed": complete, "observed_at": 5.0,
                    "evidence": {"cancellation_proof": receipt, "ledger_refund": credit},
                })
                if receipt and credit and not complete:
                    self.assertEqual(result.status, TicketStatus.UNKNOWN)
                    self.assertIsNone(result.dual_proof)
                    self.assertIn(result.anomaly_code, CRITICAL_HALT_ANOMALIES)
                    continue
                self.assertEqual(result.status, TicketStatus.CANCELLED)
                self.assertIsNotNone(result.dual_proof)
                self.assertEqual(result.dual_proof.has_cancellation_proof, receipt is not None)
                self.assertEqual(result.dual_proof.has_ledger_refund, credit is not None)
                self.assertEqual(result.dual_proof.is_complete_for(
                    ticket_id="ticket", bookmaker="FortunaSK", expected_refund_cents=175, accepted_at=2.0, received_at=5.0,
                ), complete)

    def test_malformed_proof_cannot_release_either_half_of_the_pair(self):
        for field, value in (
            ("refunded_cents", True), ("refunded_cents", 0), ("refunded_cents", -1),
            ("refunded_cents", 175.0), ("refunded_cents", "175"), ("ticket_id", 123),
            ("bookmaker", True), ("ledger_entry_id", 123), ("confirmed_at", "4.0"),
            ("source", ""), ("currency", None),
            ("schema", "refund_credit/v2"), ("credit_finality", "pending"), ("provider_status", "reversed"),
            ("provider_status", "posted"), ("provider_status", "simulated_refund"), ("observed_at", True),
            ("observed_at", 6), ("observed_at", 3), ("metadata", {"direction": "debit"}), ("unexpected", None),
        ):
            with self.subTest(field=field, value=value):
                result = self.query({
                    **self.identity, "status": "CANCELLED", "observed_at": 5.0,
                    "evidence": {"cancellation_proof": self.receipt, "ledger_refund": {**self.credit, field: value}},
                })
                self.assertEqual(result.status, TicketStatus.UNKNOWN)
                self.assertEqual(result.anomaly_code, PilotAnomalyCode.UNCERTAIN)
                self.assertIsNone(result.dual_proof)

    def test_receipt_and_credit_are_bounded_by_independent_response_time(self):
        request = CancelTicketRequest(
            **self.identity, execution_id="exec", intent_id="intent", command_id="cancel",
            expected_refund_cents=175, accepted_at=2.0, requested_at=3.0,
        )
        for case, receipt, credit, obs, completed in (
            ("full", self.receipt, self.credit, 5, 5),
            ("future receipt", {**self.receipt, "cancelled_at": 6}, self.credit, 5, 5),
            ("future credit", self.receipt, {**self.credit, "confirmed_at": 6}, 5, 5),
            ("milliseconds", {**self.receipt, "cancelled_at": 3000}, self.credit, 5, 5),
            ("future observation", self.receipt, self.credit, 6, 5),
            ("missing observation", self.receipt, self.credit, None, 5),
            ("non-numeric", self.receipt, self.credit, "5", 5),
            ("untrusted clock", self.receipt, self.credit, 5, float("inf")),
            ("unit conflict", self.receipt, {**self.credit, "unit": "EUR"}, 5, 5),
            ("original incomplete", self.receipt, {k: v for k, v in self.credit.items()
                                                   if k not in ("direction", "entry_type")}, None, 5),
        ):
            with self.subTest(case=case):
                client = Mock()
                client.call.return_value = {"ok": True, "result": {
                    **self.identity, "status": "CANCELLED", "verified": True, "observed_at": obs,
                    "evidence": {"cancellation_proof": receipt, "ledger_refund": credit},
                }}
                adapter = UnixSocketBookmakerAdapter("FortunaSK", client, clock=lambda: completed)
                res = adapter.cancel_leg_online(request, dry_run=False)
                query = adapter.query_ticket_status(self.request)
                self.assertEqual(res.status, PilotCancelStatus.CANCELLED if case == "full" else PilotCancelStatus.STORNO_UNVERIFIED)
                self.assertEqual(query.status, TicketStatus.CANCELLED if case == "full" else TicketStatus.UNKNOWN)
                if case != "full":
                    self.assertIsNone(query.dual_proof)
                    self.assertFalse(res.evidence.has_cancellation_proof or res.evidence.has_ledger_refund)

    def test_initial_cancel_also_rejects_malformed_evidence_despite_verified_flag(self):
        request = CancelTicketRequest(
            **self.identity, execution_id="exec", intent_id="intent", command_id="cancel",
            expected_refund_cents=175, accepted_at=2.0, requested_at=3.0,
        )
        for case, receipt, credit in (
            ("missing receipt type", {k: v for k, v in self.receipt.items() if k != "evidence_type"}, self.credit),
            ("non-text receipt", {**self.receipt, "cancellation_ref": 123}, self.credit),
            ("fractional cents", self.receipt, {**self.credit, "refunded_cents": 175.9}),
        ):
            with self.subTest(case=case):
                client = Mock()
                client.call.return_value = {"ok": True, "result": {
                    **self.identity, "status": "CANCELLED", "verified": True, "observed_at": 5.0,
                    "evidence": {"cancellation_proof": receipt, "ledger_refund": credit},
                }}
                result = UnixSocketBookmakerAdapter("FortunaSK", client).cancel_leg_online(request)
                self.assertEqual(result.status, PilotCancelStatus.STORNO_UNVERIFIED)
                self.assertFalse(result.evidence.has_cancellation_proof)
                self.assertFalse(result.evidence.has_ledger_refund)

    def test_query_sends_stake_as_refund_expectation_without_inventing_an_amount(self):
        for expected in (175, None):
            with self.subTest(has_expectation=expected is not None):
                client = Mock()
                client.call.return_value = {"ok": True, "result": {"status": "PENDING"}}
                adapter = UnixSocketBookmakerAdapter("FortunaSK", client)
                request = replace(self.request, expected_stake_cents=expected, accepted_at=None)
                result = adapter.query_ticket_status(request)
                self.assertEqual(result.status, TicketStatus.PENDING)
                self.assertIsNone(result.dual_proof)
                self.assertEqual(client.call.call_count, 1)
                payload = client.call.call_args.args[0]
                self.assertEqual(payload["op"], "query_ticket_status")
                self.assertEqual(payload["request"], {
                    "ticket_id": "ticket", "leg": "LEG1",
                    "expected_refund_cents": expected, "expected_stake_cents": expected,
                })


class TicketStatusEngine(unittest.TestCase):
    def setUp(self):
        self.enterContext(_fixture_statuses())

    def test_direct_typed_conflict_never_persists_a_half_or_credits(self):
        for fault in ("wrong envelope", "future", "implicit", "contradiction", "credit before receipt"):
            with self.subTest(fault=fault), _tmp_root() as tmp:
                first = MockPilotAdapter(PILOT_LEG1_BOOKMAKER)
                second = MockPilotAdapter(PILOT_LEG2_BOOKMAKER, submit_status=PilotSubmitStatus.REJECTED)
                original = first.cancel_leg_online
                now = [T0]

                def corrupt(request, *, dry_run, audit):
                    res = original(request, dry_run=dry_run, audit=audit)
                    now[0] = T0 + 5
                    if fault == "wrong envelope":
                        return replace(res, ticket_id="other")
                    if fault == "future":
                        return replace(res, observed_at=T0 + 6)
                    lr = res.evidence.ledger_refund
                    if fault == "implicit":
                        lr = LedgerRefundConfirmation(lr.ticket_id, lr.bookmaker, lr.ledger_entry_id,
                                                      lr.refunded_cents, lr.confirmed_at)
                    if fault == "contradiction":
                        lr = replace(lr, metadata={"raw_description": "Refund reversed"})
                    cp = res.evidence.cancellation_proof
                    if fault == "credit before receipt":
                        cp = replace(cp, cancelled_at=T0 + 4)
                    return replace(res, observed_at=T0 + 5, evidence=replace(
                        res.evidence, ledger_refund=lr, cancellation_proof=cp))

                first.cancel_leg_online = corrupt
                engine, store, journal, _, _, ledger = _setup_live_engine(
                    tmp, fortuna=first, nike=second, now_ref=now)
                try:
                    result = engine.execute_opportunity(_make_opp(), now_ts=T0)
                    self.assertTrue(result.halt_triggered)
                    self.assertFalse(result.storno_confirmed)
                    self.assertEqual(len(first.cancel_calls), 1)
                    self.assertFalse(first.query_calls)
                    rt = journal.get_execution(result.execution_id).runtime
                    self.assertIsNone(rt["cancellation_proof"])
                    self.assertIsNone(rt["ledger_refund_confirmation"])
                    self.assertEqual(_credit_times(ledger), [])
                    self.assertEqual(ledger.read("operations", {})["items"][0]["state"], "recovery_required")
                    self.assertEqual(store.get_today_live_count(now_ts=now[0]), 1)
                finally:
                    store.close()
                    journal.close()
                    ledger.close()

    def _after_receipt(self, *, change_credit=None, receipt=None, envelope=None, outage=False, elapsed=5):
        now = [T0]
        first = MockPilotAdapter(PILOT_LEG1_BOOKMAKER, cancel_mode="split_then_dual_proof")
        second = MockPilotAdapter(PILOT_LEG2_BOOKMAKER, submit_status=PilotSubmitStatus.REJECTED)

        def reply(payload, *, timeout_sec):
            now[0] = T0 + elapsed
            if outage:
                raise TimeoutError
            cancel, _ = first.cancel_calls[0]
            identity = {"bookmaker": PILOT_LEG1_BOOKMAKER, "ticket_id": cancel.ticket_id}
            credit = {
                **identity, "ledger_entry_id": "delayed-credit", "refunded_cents": cancel.expected_refund_cents,
                "confirmed_at": T0 + 5, "currency": "EUR", "source": "ledger_credit",
                "direction": "credit", "entry_type": "storno_refund", **_wire_final(T0 + 5),
            }
            if change_credit is not None:
                change_credit(credit)
            return {"ok": True, "result": {
                **identity, "status": "CANCELLED", "observed_at": T0 + 5,
                "evidence": {"cancellation_proof": receipt, "ledger_refund": credit, "balance_delta": None},
                **(envelope or {}),
            }}

        client = Mock()
        client.call.side_effect = reply
        first.query_ticket_status = UnixSocketBookmakerAdapter(
            PILOT_LEG1_BOOKMAKER, client, clock=lambda: T0 + 5,
        ).query_ticket_status
        with _tmp_root() as tmp:
            engine, store, journal, _, _, ledger = _setup_live_engine(tmp, fortuna=first, nike=second, now_ref=now)
            try:
                result = engine.execute_opportunity(_make_opp(), now_ts=T0)
                self.assertEqual((len(first.submit_calls), len(second.submit_calls)), (1, 1))
                self.assertEqual((len(first.cancel_calls), len(second.cancel_calls)), (1, 0))
                self.assertEqual([call.args[0]["op"] for call in client.call.call_args_list], ["query_ticket_status"])
                query = client.call.call_args.args[0]["request"]
                cancel, _ = first.cancel_calls[0]
                self.assertEqual(query["ticket_id"], cancel.ticket_id)
                self.assertEqual(query["expected_refund_cents"], cancel.expected_refund_cents)
                self.assertEqual(query["accepted_at"], cancel.accepted_at)
                if result.storno_confirmed:
                    self.assertEqual(store.get_attempt(result.attempt_id)["finished_at"], T0 + 5)
                    self.assertEqual(_credit_times(ledger), [int((T0 + 5) * 1_000_000)])
                    self.assertEqual(journal.list_entries(result.execution_id)[-1].recorded_at, T0 + 5)
                else:
                    self.assertEqual(_credit_times(ledger), [])
                    self.assertEqual(ledger.read("operations", {})["items"][0]["state"], "recovery_required")
                    self.assertEqual(store.get_today_live_count(now_ts=now[0]), 1)
                return result, engine.get_status(now_ts=T0)
            finally:
                store.close()
                journal.close()
                ledger.close()

    def test_delayed_ledger_credit_completes_the_stored_receipt(self):
        result, _ = self._after_receipt()
        self.assertEqual(result.status, PilotAttemptStatus.STORNO_CONFIRMED)
        self.assertTrue(result.storno_confirmed)
        self.assertFalse(result.halt_triggered)

    def test_delayed_failure_keeps_only_bounded_refund_codes(self):
        for reason in ("refund_conflict", "refund_nonfinal", "refund_reversed", "refund_time_invalid",
                       "refund_unbound", "refund_conflict untrusted detail"):
            with self.subTest(reason=reason):
                result, status = self._after_receipt(envelope={"anomaly_code": "UNCERTAIN", "reason": reason})
                self.assertFalse(result.storno_confirmed)
                self.assertTrue(result.halt_triggered)
                self.assertEqual(status["mode"], "halted")
                self.assertEqual(result.reason, reason if " " not in reason else "delayed_ledger_proof_invalid")

    def test_bad_refund_or_identity_latches_halt_without_retry(self):
        for case, options in (
            ("read failed", {"outage": True}), ("deadline", {"elapsed": 15}),
            ("pending", {"change_credit": lambda c: c.update(provider_status="pending")}),
            ("reversed", {"change_credit": lambda c: c.update(provider_status="reversed")}),
            ("false finality", {"change_credit": lambda c: c.update(credit_finality="reversed")}),
            ("fractional cents", {"change_credit": lambda c: c.update(refunded_cents=c["refunded_cents"] + 0.9)}),
            ("whole float", {"change_credit": lambda c: c.update(refunded_cents=float(c["refunded_cents"]))}),
            ("string", {"change_credit": lambda c: c.update(refunded_cents=str(c["refunded_cents"]))}),
            ("bool", {"change_credit": lambda c: c.update(refunded_cents=True)}),
            ("missing source", {"change_credit": lambda c: c.pop("source")}),
            ("missing currency", {"change_credit": lambda c: c.pop("currency")}),
            ("missing direction", {"change_credit": lambda c: c.pop("direction")}),
            ("missing type", {"change_credit": lambda c: c.pop("entry_type")}),
            ("debit", {"change_credit": lambda c: c.update(direction="debit")}),
            ("bonus", {"change_credit": lambda c: c.update(entry_type="bonus")}),
            ("milliseconds", {"change_credit": lambda c: c.update(confirmed_at=int(T0 * 1000))}),
            ("future", {"change_credit": lambda c: c.update(confirmed_at=T0 + 6)}),
            ("unbounded", {"envelope": {"observed_at": None}}),
            ("forged observation", {"envelope": {"observed_at": T0 + 6}}),
            ("contradictory balance flag", {"envelope": {"balance_delta_only": 1}}),
            ("invalid observation", {"envelope": {"observed_at": 10**400}}),
            ("invalid source", {"change_credit": lambda c: c.update(source="balance_delta")}),
            ("wrong currency", {"change_credit": lambda c: c.update(currency="USD")}),
            ("invalid reference", {"change_credit": lambda c: c.update(ledger_entry_id=42)}),
            ("other credit ticket", {"change_credit": lambda c: c.update(ticket_id="other")}),
            ("other credit bookmaker", {"change_credit": lambda c: c.update(bookmaker=PILOT_LEG2_BOOKMAKER)}),
            ("noncanonical proof identity", {"change_credit": lambda c: c.update(bookmaker="fortuna")}),
            ("malformed receipt", {"receipt": {}}),
            ("other reply ticket", {"envelope": {"ticket_id": "other"}}),
            ("other reply bookmaker", {"envelope": {"bookmaker": PILOT_LEG2_BOOKMAKER}}),
        ):
            with self.subTest(case=case):
                result, status = self._after_receipt(**options)
                self.assertEqual(result.status, PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED)
                self.assertFalse(result.storno_confirmed)
                self.assertTrue(result.halt_triggered)
                self.assertEqual(status["mode"], "halted")
                self.assertFalse(status["live_enabled"])


class _ReaderElement(FakeElement):
    """Same synthetic DOM as the driver, exposed through the reader's locator API."""

    def locator(self, selector):
        elements = self.query_all(selector)
        return SimpleNamespace(count=lambda: len(elements), nth=elements.__getitem__,
                               first=elements[0] if elements else None)


def _synthetic_refund(book, ticket, cents, cancelled_at, case):
    """Explicit test controls only. These attributes are not evidence of provider support."""
    drv, state = _build_storno_driver(bookmaker=book, ticket_id=ticket, stake_cents=cents)
    key = "data-test" if book == "FortunaSK" else "data-atid"
    row = drv.elements[f'[{key}="open-ticket-row"]'][1]
    row.attrs.update({"data-ticket-status": "stornovaný", "data-cancellation-ref": "CREF-" + ticket, "data-bookmaker": book,
                      "data-cancelled-at": str(cancelled_at), "data-evidence-type": "provider_storno_receipt"})
    attrs = {"data-ticket-id": ticket, "data-ledger-entry-id": "credit-A", "data-refunded-cents": str(cents),
             "data-currency": "EUR", "data-ledger-source": "ledger_credit", "data-confirmed-at": str(T0 + 5),
             "data-direction": "credit", "data-entry-type": "storno_refund", "data-bookmaker": book,
             "data-status": "fixture_final", "data-ledger-complete": "true"}
    if case.startswith("missing "):
        field = "data-" + case.removeprefix("missing ")
        (attrs if field in attrs else row.attrs).pop(field)
    if case == "status conflict":
        row.attrs["data-status"] = "not cancelled"
    if case == "receipt ticket conflict":
        row.children['[data-field="ticket-id"]'] = [FakeElement(text="other")]
    if case in ("future receipt", "milliseconds receipt", "invalid receipt"):
        row.attrs["data-cancelled-at"] = {"future receipt": str(T0 + 6), "milliseconds receipt": str(int(T0 * 1000)),
                                         "invalid receipt": "unknown"}[case]
    attrs.update({
        "debit": {"data-direction": "debit"}, "bonus": {"data-entry-type": "bonus"},
        "conflict": {"data-tx-type": "bonus"}, "debit marker": {"class": "ledger-entry tx-debit"},
        "currency": {"data-currency": "USD"}, "source": {"data-ledger-source": "balance_delta"},
        "wrong amount": {"data-refunded-cents": str(cents + 1)}, "units": {"data-amount": "USD 7.00"},
        "amount conflict": {"data-amount-cents": str(cents + 1)}, "fraction": {"data-refunded-cents": str(cents) + ".9"},
        "milliseconds": {"data-confirmed-at": str(int(T0 * 1000))}, "future": {"data-confirmed-at": str(T0 + 6)},
        "invalid time": {"data-confirmed-at": "unknown"}, "no time": {"data-confirmed-at": "0"},
    }.get(case, {}))
    amount = {"USD": "USD 7.00", "fraction": "EUR 7,009", "fraction text": "7,009 €",
              "mismatch": "7,01 €", "negative": "−7,00 €"}.get(case)
    desc = {"bonus text": "Bonus", "debit text": "Storno debit", "USD row": "Refund USD 7.00",
            "mixed currency": "Refund +7,00 € USD"}.get(case, "Vrátenie storno")
    credit = _ReaderElement(text=f"{desc} {ticket}", attrs=attrs,
                            children={'[data-field="amount"]': [FakeElement(text=amount)]} if amount else {})
    drv.elements[".ledger-entry"] = [credit]
    if case in ("revoked first", "revoked last"):
        revoked = _ReaderElement(text="Refund reversed", attrs={
            "data-ticket-id": "different-ticket", "data-ledger-entry-id": attrs["data-ledger-entry-id"],
            "data-status": "reversed",
        })
        drv.elements[".ledger-entry"].insert(int(case == "revoked last"), revoked)
    adapter = (FortunaSKAdapter if book == "FortunaSK" else NikeSKAdapter)(drv, clock=lambda: T0 + 5)
    return adapter, drv, state, _ReaderElement(attrs=row.attrs, children=row.children), _ReaderElement(children=drv.elements)


class RefundDOM(unittest.TestCase):
    """Run both real selector unions and synthetic storno on offline local HTML only."""

    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        pw = cls.enterClassContext(sync_playwright())
        browser = launch_headless_chromium(pw)
        cls.addClassCleanup(browser.close)
        context = browser.new_context(offline=True)
        cls.addClassCleanup(context.close)
        cls.page = context.new_page()
        cls.page.set_default_timeout(1000)
        cls.enterClassContext(_fixture_statuses())

    def _render(self, book, extra="", *, before=False, credit_extra="", receipt_extra="", empty=False):
        receipt = (f'<div class="ticket-receipt" data-bookmaker="{book}" data-ticket-id="TT-123456" '
                   f'data-cancelled-at="{T0+3}" data-cancellation-ref="CREF-TT" data-status="cancelled" '
                   f'data-stake-cents="700" data-evidence-type="provider_storno_receipt">Storno{receipt_extra}</div>')
        credit = (f'<div class="ledger-entry" data-bookmaker="{book}" data-ticket-id="TT-123456" '
                  f'data-ledger-entry-id="credit-A" data-confirmed-at="{T0+4}" data-ledger-source="ledger_credit" '
                  'data-currency="EUR" data-direction="credit" data-entry-type="storno_refund" '
                   'data-status="fixture_final" data-refunded-cents="700" data-ledger-complete="true" '
                   f'{credit_extra}>Refund</div>')
        if empty:
            credit = (f'<div data-bookmaker="{book}" data-ticket-id="TT-123456" data-ledger-empty="true" '
                      'data-ledger-complete="true">Empty</div>')
        self.page.set_content(receipt + (extra + credit if before else credit + extra))
        cls = FortunaSKAdapter if book == "FortunaSK" else NikeSKAdapter
        return cls(PlaywrightPageDriver(self.page), clock=lambda: T0+5), get_readonly_reader(book)

    def _credit(self, adapter, reader):
        return (adapter._extract_ledger_credit_proof("TT-123456", observed_at=T0+5) is not None,
                reader._extract_ledger_credit_proof(self.page, ticket_id="TT-123456", observed_at=T0+5) is not None)

    def _query_driver(self, book, html, playwright, **kwargs):
        native, reader = self._render(book, html, **kwargs)
        if not playwright:
            native = type(native)(self._active(protocol_errors=[]), clock=lambda: T0+5)
        self.enterContext(patch.object(native, "check_session_health", return_value=SimpleNamespace(healthy=True)))
        return native, reader

    def _assert_refund_blocked(self, result):
        self.assertIsNone(result.dual_proof)
        self.assertIsNone(result.ledger_credit_proof)
        self.assertIsNone(result.ticket_id_cancelled_proof)

    def test_final_delayed_and_typographic_matrix(self):
        for book in ("FortunaSK", "NikeSK"):
            for playwright in (False, True):
                for case, html in (
                    ("control", ""),
                    ("alert", '<div role="alert">Refund reversed</div>'),
                    ("storno", '<div class="storno-error">Refund pending</div>'),
                    ("ledger", '<style>.ledger-entry::after{content:"Refund reversed"}</style>'),
                    ("receipt", '<style>.ticket-receipt::before{content:"Refund reversed"}</style>'),
                ):
                    with self.subTest(book=book, playwright=playwright, case=case):
                        native, _ = self._query_driver(book, html, playwright)
                        q = native.query_ticket_status("TT-123456", accepted_at=T0, expected_stake_cents=700,
                                                       navigate=False)
                        self.assertEqual(q.dual_proof_confirmed, case == "control")
                        if case == "control":
                            self.assertEqual(q.dual_proof.ledger_refund.ledger_entry_id, "credit-A")
                        else:
                            self._assert_refund_blocked(q)
                            self.assertEqual(q.reason, "refund_conflict")
                            self.assertIsNone(q.to_core_result().provider_proof)
                for pseudo in ("first-line", "first-letter"):
                    html = (f'<style>[role=alert]::{pseudo}{{visibility:visible}}</style>'
                            '<div role="alert" style="visibility:hidden">Refund reversed</div>')
                    for late in (False, True):
                        with self.subTest(book=book, playwright=playwright, pseudo=pseudo, late=late):
                            driver = PlaywrightPageDriver(self.page) if playwright else None
                            presses, res = self._cancel_cdp(book, "" if late else html,
                                                            after_confirm=html if late else "", driver=driver)
                            self.assertEqual((presses, res.verified), ([1, int(late)], False))
                            self._assert_refund_blocked(res)

    def test_final_selected_alert_cannot_disappear_into_a_retry(self):
        for book in ("FortunaSK", "NikeSK"):
            for late in (False, True):
                for kind, body in (("visible", "Refund reversed"), ("passive", ""), ("hidden", "Error")):
                    with self.subTest(book=book, late=late, kind=kind):
                        driver = self._active(protocol_errors=[])
                        send, removed = driver._client.send, []
                        style = "visibility:hidden" if kind == "hidden" else ""
                        html = f'<div role="alert" id="toast" style="{style}">{body}</div>'

                        def dismiss(method, params=None, **kw):
                            reply = send(method, params, **kw)
                            if (not removed and method == "DOM.querySelectorAll" and 'role="alert"' in params["selector"]
                                    and reply["nodeIds"] and self.page.evaluate("window.presses[0]") == 1):
                                self.page.locator("#toast").evaluate("el => el.remove()")
                                removed.append(True)
                            return reply

                        with patch.object(driver._client, "send", dismiss):
                            presses, res = self._cancel_cdp(book, "" if late else html,
                                                            after_confirm=html if late else "", driver=driver)
                        self.assertEqual(removed, [True])
                        self.assertEqual((presses, res.verified), ([1, int(late)], False))
                        self._assert_refund_blocked(res)
                        self.assertEqual(res.reason, "refund_conflict")

    def test_final_stale_document_before_alert_selection_can_refresh(self):
        driver = self._active(protocol_errors=[])
        send, faults = driver._client.send, []

        def stale(method, params=None, **kw):
            # After both presses there is no unbound modal to invalidate on document refresh.
            if (not faults and method == "DOM.querySelectorAll" and params["selector"] == '[role="alert"]'
                    and self.page.evaluate("window.presses[1]") == 1):
                faults.append(True)
                raise BrowserDriverError(f"CDP {method} error: Could not find node with given id")
            return send(method, params, **kw)

        with patch.object(driver._client, "send", stale):
            presses, res = self._cancel_cdp("FortunaSK", "", driver=driver)
        self.assertEqual(faults, [True])
        self.assertEqual((presses, res.verified), ([1, 1], True), res.reason)

    def test_final_selected_native_alert_survives_driver_wrapping(self):
        self.page.set_content('<div data-test="storno-error">Refund reversed</div>')
        driver = self._active(protocol_errors=[])
        drv, state, cancel, *_ = self._cancel_fixture()
        query, send, lost = drv.query_all, driver._client.send, []

        def resolve(selector):
            if state["storno_clicks"] and selector == '[data-test="storno-error"]':
                return refund_nodes(driver, selector)
            return query(selector)

        def dismiss(method, params=None, **kw):
            if method == "DOM.getAttributes" and not lost:
                lost.append(True)
                self.page.locator("div").evaluate("el => el.remove()")
            return send(method, params, **kw)

        drv.query_all = resolve
        with patch.object(driver._client, "send", dismiss):
            result = cancel()
        self.assertEqual(lost, [True])
        self.assertEqual((state["storno_clicks"], state["confirm_clicks"], result.verified), (1, 0, False))
        self._assert_refund_blocked(result)

    def test_final_recheck_ancestor_and_typography_across_budget(self):
        for playwright in (False, True):
            for case, rule in (
                ("ancestor", "section{display:block!important}"),
                ("nested", "p::first-line{visibility:visible}"),
                ("letter", "p::first-letter{visibility:visible}"),
                ("parent", "section::first-line{visibility:visible}"),
                ("membership", ""),
            ):
                with self.subTest(playwright=playwright, case=case):
                    hidden = case in ("ancestor", "membership")
                    html = ('<section style="display:none"><div role="alert">' if hidden else
                            '<section><div role="alert" style="visibility:hidden">')
                    self.page.set_content(html + "<p>Refund reversed</p></div></section>")
                    driver = PlaywrightPageDriver(self.page) if playwright else self._active(protocol_errors=[])
                    changed = []

                    def reveal():
                        if not changed:
                            changed.append(True)
                            if rule:
                                self.page.add_style_tag(content=rule)
                            else:
                                self.page.locator("section").evaluate("el => el.after(el.cloneNode(true))")

                    with self.assertRaises(StornoConfirmationError) as caught:
                        FortunaSKAdapter(driver)._inspect_error_banner((), (), strict_refund=True, check_budget=reveal)
                    self.assertTrue(changed)
                    self.assertEqual(caught.exception.args, ("refund_conflict",))

    def test_final_matched_styles_require_complete_bounded_evidence(self):
        self.page.set_content('<div role="alert" style="visibility:hidden"><p>Refund reversed</p></div>')
        driver = self._active(protocol_errors=[])
        send = driver._client.send
        child, = refund_nodes(driver, "p")
        for fault in ("unavailable", "missing", "incomplete", "malformed", "oversize"):
            with self.subTest(fault=fault):
                def corrupt(method, params=None, **kw):
                    reply = send(method, params, **kw)
                    if method == "CSS.getMatchedStylesForNode" and params["nodeId"] == child._node_id:
                        if fault == "unavailable":
                            raise BrowserDriverError("untrusted style diagnostic")
                        if fault == "missing":
                            reply.pop("pseudoElements")
                        if fault == "incomplete":
                            reply["inheritedPseudoElements"].pop()
                        if fault == "malformed":
                            reply["inheritedPseudoElements"][0] = {}
                        if fault == "oversize":
                            reply["pseudoElements"] = [{"pseudoType": "before", "matches": []}] * 101
                    return reply

                with patch.object(driver._client, "send", corrupt), self.assertRaises(StornoConfirmationError) as caught:
                    FortunaSKAdapter(driver)._inspect_error_banner((), (), strict_refund=True)
                self.assertEqual(caught.exception.args, ("refund_conflict",))

    def test_final_proof_view_on_both_drivers_and_readonly(self):
        for playwright in (False, True):
            for case, html, valid in (
                ("hidden", '<div role="alert" style="visibility:hidden"><p>Refund reversed</p></div>', True),
                ("suppressed", '<style>p::first-line{visibility:visible}</style>'
                 '<section hidden><div role="alert"><p>Error</p></div></section>', True),
                ("passive", '<div role="alert"> \t</div>', True),
                ("provider", '<div data-test="storno-error">Refused</div>', False),
                ("storno", '<div class="storno-error">Refused</div>', False),
                ("alert", '<div role="alert">Refund pending</div>', False),
                ("nested", '<style>p::first-line{visibility:visible}</style>'
                 '<div role="alert" style="visibility:hidden"><p>Refund reversed</p></div>', False),
                ("child", '<style>.ticket-receipt i::after{content:"Refund reversed"}</style>', False),
                ("ledger", '<style>.ledger-entry::before{content:"Refund pending"}</style>', False),
                ("frame", '<iframe srcdoc="<div role=alert>Refund reversed</div>"></iframe>', False),
                ("shadow", '<aside></aside><script>document.querySelector("aside").attachShadow({mode:"closed"})'
                 '.innerHTML="<div role=alert>Refund reversed</div>"</script>', False),
                ("depth", '<section>' * 35 + 'x' + '</section>' * 35, False),
            ):
                with self.subTest(playwright=playwright, case=case):
                    native, reader = self._query_driver("FortunaSK", html, playwright, receipt_extra="<i></i>")
                    q = native.query_ticket_status("TT-123456", accepted_at=T0, expected_stake_cents=700, navigate=False)
                    page = self.page if playwright else native._driver.readonly_page_view()
                    snap = reader.inspect_ticket_receipt(page, ticket_id="TT-123456", observed_at=T0+5)
                    self.assertEqual((q.dual_proof_confirmed, snap.dual_proof_refund is not None), (valid, valid))
                    if not valid:
                        self._assert_refund_blocked(q)
                        self.assertIsNone(snap.ticket_id_cancelled_proof)
                        self.assertIsNone(snap.ledger_credit_proof)
                        self.assertIsNone(snap.to_provider_outcome_proof())

    def test_final_online_proof_blocks_generated_text_and_embedded_contexts(self):
        for playwright in (False, True):
            for html in (
                '<style>.ticket-receipt::after{content:"Refund reversed"}</style>',
                '<style>.ledger-entry::before{content:"Refund reversed"}</style>',
                '<iframe srcdoc="<div role=alert>Refund pending</div>"></iframe>',
                '<aside></aside><script>document.querySelector("aside").attachShadow({mode:"closed"})'
                '.innerHTML="<div role=alert>Refund reversed</div>"</script>',
            ):
                with self.subTest(playwright=playwright, html=html):
                    driver = PlaywrightPageDriver(self.page) if playwright else None
                    presses, res = self._cancel_cdp("NikeSK", html, driver=driver)
                    self.assertEqual(presses[0], 1)
                    self.assertLessEqual(presses[1], 1)
                    self.assertFalse(res.verified)
                    self._assert_refund_blocked(res)

    def test_final_conflict_before_navigation_after_ledger_or_before_release(self):
        for playwright in (False, True):
            for stage in ("initial", "ticket", "before ledger", "ledger", "release", "partial"):
                with self.subTest(playwright=playwright, stage=stage):
                    native, _ = self._query_driver("FortunaSK", "", playwright, empty=stage in ("before ledger", "partial"))
                    banner = '<div role="alert">Refund reversed</div>'
                    visits = []

                    def show():
                        self.page.locator("body").evaluate("(el, html) => el.insertAdjacentHTML('beforeend', html)", banner)

                    def navigate(url):
                        visits.append(url)
                        self.page.locator('[role="alert"]').evaluate_all("els => els.forEach(el => el.remove())")
                        return None, None

                    def ledger(url):
                        visits.append("ledger")
                        self._render("FortunaSK")
                        return True

                    if stage == "initial":
                        show()
                    method = {"ticket": "_pilot_cancelled_proof", "release": "_capture_dom_html",
                              "partial": "_complete_empty_ledger"}.get(stage, "_read_ledger_credit_proof")
                    original = getattr(native, method)

                    def with_reversal(*args, **kw):
                        value = original(*args, **kw)
                        if stage != "initial":
                            show()
                        return value

                    with patch.object(native, "_navigate_to_tickets_view", navigate), \
                            patch.object(native, "_navigate_to_ledger_view", ledger), patch.object(native, method, with_reversal):
                        q = native.query_ticket_status("TT-123456", accepted_at=T0, expected_stake_cents=700,
                                                       navigate=stage in ("initial", "before ledger"))
                    self.assertNotIn("ledger", visits)
                    if stage == "initial":
                        self.assertFalse(visits)
                    self.assertFalse(q.dual_proof_confirmed)
                    self._assert_refund_blocked(q)
                    self.assertEqual(q.reason, "refund_conflict")

    def test_final_stored_receipt_blocks_delayed_conflict_through_engine(self):
        broker = _offline_broker()
        for playwright in (False, True):
            for socket_path in (False, True):
                for conflict in (False, True):
                    with self.subTest(playwright=playwright, socket=socket_path, conflict=conflict), _tmp_root() as tmp:
                        now, polls = [T0], []
                        first = MockPilotAdapter("FortunaSK", cancel_mode="split_then_dual_proof")
                        second = MockPilotAdapter("NikeSK", submit_status=PilotSubmitStatus.REJECTED)
                        cancel = first.cancel_leg_online

                        def initial(request, *, dry_run, audit):
                            res = cancel(request, dry_run=dry_run, audit=audit)
                            native, _ = self._query_driver("FortunaSK", "", playwright)
                            self.page.evaluate("""([tid, cents, at]) => {
                                for (const el of document.querySelectorAll('[data-ticket-id]')) el.dataset.ticketId = tid;
                                Object.assign(document.querySelector('.ticket-receipt').dataset,
                                              {stakeCents:cents, cancelledAt:at});
                                document.querySelector('.ledger-entry').dataset.refundedCents = cents;
                                window.presses = 0; document.onclick = () => window.presses++;
                            }""", [request.ticket_id, request.expected_refund_cents, res.observed_at])
                            cp = native._extract_ticket_id_cancelled_proof(
                                request.ticket_id, observed_at=res.observed_at).to_cancellation_proof()
                            self.enterContext(patch.object(native, "_navigate_to_tickets_view", return_value=(None, None)))
                            if socket_path:
                                cp = replace(cp, metadata={})
                                handler = broker.ExecBrokerHandler(
                                    audit_dir=Path(tmp)/"broker", lock_file="", env={"PHASE_B_LIVE_EXECUTION": "0"},
                                    browser_manager=SimpleNamespace(ensure_adapter=lambda *a, **k: (native, native._driver)))

                                def call(payload, *, timeout_sec):
                                    reply = handler._run_bookmaker_op("query_ticket_status", payload, ("FortunaSK",),
                                                                      payload["attempt_id"], None)
                                    return json.loads(json.dumps(reply, allow_nan=False))

                                bridge = UnixSocketBookmakerAdapter("FortunaSK", SimpleNamespace(call=call),
                                                                   clock=lambda: T0+5)
                            else:
                                bridge = KwargPilotAdapterWrapper(native, bookmaker="FortunaSK", clock=lambda: T0+5)

                            def poll(req, *, audit):
                                now[0] = T0+5
                                if conflict:
                                    self.page.evaluate("""document.body.insertAdjacentHTML('beforeend',
                                                        '<div role="alert">Refund reversed</div>')""")
                                answer = bridge.query_ticket_status(req, audit=audit)
                                polls.append(answer)
                                return answer

                            first.query_ticket_status = poll
                            return replace(res, evidence=DualProofCancellationEvidence(cancellation_proof=cp))

                        first.cancel_leg_online = initial
                        engine, store, journal, _, _, ledger = _setup_live_engine(tmp, fortuna=first, nike=second, now_ref=now)
                        try:
                            res = engine.execute_opportunity(_make_opp(), now_ts=T0)
                            self.assertEqual((len(first.cancel_calls), len(polls), self.page.evaluate("window.presses")),
                                             (1, 1, 0))
                            self.assertEqual((res.storno_confirmed, res.halt_triggered), (not conflict, conflict), res.reason)
                            rt = journal.get_execution(res.execution_id).runtime
                            self.assertIsNotNone(rt["cancellation_proof"])
                            if conflict:
                                self.assertIsNone(polls[0].dual_proof)
                                self.assertIsNone(rt["ledger_refund_confirmation"])
                                self.assertEqual(engine.get_status(now_ts=T0+5)["mode"], "halted")
                                self.assertEqual(_credit_times(ledger), [])
                                self.assertEqual(ledger.read("operations", {})["items"][0]["state"], "recovery_required")
                                self.assertEqual(store.get_today_live_count(now_ts=T0+5), 1)
                            else:
                                self.assertEqual(len(_credit_times(ledger)), 1)
                        finally:
                            store.close()
                            journal.close()
                            ledger.close()

    def test_final_readonly_query_never_presses_navigation_controls(self):
        for playwright in (False, True):
            for view, marker in (("tickets", "my-tickets-link"), ("ledger", "ledger-link")):
                with self.subTest(playwright=playwright, view=view):
                    native, _ = self._query_driver("FortunaSK", f'<button data-test="{marker}">Open</button>',
                                                   playwright, empty=view == "ledger")
                    self.page.evaluate("() => {window.presses = 0; document.onclick = () => window.presses++}")
                    self.assertEqual(self.page.evaluate("window.presses"), 0)
                    with patch.object(native._driver, "goto", side_effect=AssertionError("unexpected navigation")):
                        q = native.query_ticket_status("TT-123456", accepted_at=T0, expected_stake_cents=700)
                    self.assertEqual(self.page.evaluate("window.presses"), 0)
                    self._assert_refund_blocked(q)

    def test_final_missing_document_evidence_and_unavailable_session_block_both_proofs(self):
        for fault in ("session", "missing", "incomplete", "invalid", "oversize"):
            with self.subTest(fault=fault):
                native, _ = self._query_driver("FortunaSK", "", fault == "session")
                if fault == "session":
                    broken = patch.object(self.page.context, "new_cdp_session", side_effect=RuntimeError("unsupported"))
                else:
                    send = native._driver._client.send

                    def corrupt(method, params=None, **kw):
                        reply = send(method, params, **kw)
                        if method == "DOM.describeNode" and reply["node"]["nodeType"] == 9:
                            root = reply["node"]
                            if fault == "missing":
                                root.pop("children")
                            elif fault == "invalid":
                                root["nodeId"] = False
                            elif fault == "incomplete":
                                root["children"].clear()
                            else:
                                root["children"] += [{"nodeType": 8}] * 4097
                                root["childNodeCount"] = len(root["children"])
                        return reply

                    broken = patch.object(native._driver._client, "send", corrupt)
                with broken:
                    q = native.query_ticket_status("TT-123456", accepted_at=T0, expected_stake_cents=700, navigate=False)
                self.assertFalse(q.dual_proof_confirmed)
                self._assert_refund_blocked(q)
                self.assertEqual(q.reason, "refund_conflict")

    def _active(self, fault=None, *, protocol_errors=None):
        from playwright.sync_api import Error

        session = self.page.context.new_cdp_session(self.page)
        self.addCleanup(session.detach)

        def send(method, params=None, **kwargs):
            if fault is not None:
                fault(method)
            try:
                return session.send(method, params or {})
            except Error as exc:
                # Strip only Playwright's transport prefix. ActiveCdpClient
                # receives the actual CDP error.message without that prefix.
                if protocol_errors is None:
                    raise
                message = exc.message.removeprefix("CDPSession.send: ")
                prefix = f"Protocol error ({method}): "
                if not message.startswith(prefix):
                    raise
                raw = message.removeprefix(prefix)
                protocol_errors.append((method, raw))
                raise BrowserDriverError(f"CDP {method} error: {raw}") from None

        return ActiveCdpPageDriver(SimpleNamespace(send=send), session_id="offline")

    def test_strict_cdp_ticket_limit_is_independent_of_session_limit(self):
        from .readers.cdp import ReadOnlyCdpFrame

        for count in (33, 100, 101):
            with self.subTest(count=count):
                self.page.set_content("".join(
                    f'<div class="open-ticket-row" data-ticket-id="other-{i}">Open</div>'
                    for i in range(count - 1)) + '<div class="open-ticket-row" data-ticket-id="TT-123456">Open</div>')
                driver = self._active()
                selector = ".open-ticket-row"
                with self.assertRaises(BrowserDriverError):
                    driver.session_nodes(selector)
                for adapter in (FortunaSKAdapter, NikeSKAdapter):
                    _, tickets = adapter(driver)._find_exact_ticket_rows("TT-123456")
                    self.assertEqual(len(tickets), int(count <= 100))
                readonly = ReadOnlyCdpFrame(driver._client, session_id="offline", url="about:blank")
                for scope in (driver, driver.readonly_page_view(), readonly):
                    with self.subTest(scope=type(scope).__name__):
                        if count > 100:
                            with self.assertRaises(StornoConfirmationError):
                                refund_ticket_rows(scope, selector, "FortunaSK", "TT-123456")
                        else:
                            rows = refund_ticket_rows(scope, selector, "FortunaSK", "TT-123456")
                            self.assertEqual(len(rows), 1)
                            self.assertEqual(rows[0].get_attribute("data-ticket-id"), "TT-123456")

    def test_cdp_incomplete_query_cannot_drop_a_row(self):
        self.page.set_content('<div class="open-ticket-row" data-ticket-id="TT-123456">Open</div>')
        driver = self._active()
        send = driver._client.send
        for bad in (None, False, -1, "bad", "duplicate", "absent"):
            with self.subTest(bad=bad):
                def broken(method, params=None, **kwargs):
                    reply = send(method, params, **kwargs)
                    if method == "DOM.querySelectorAll" and reply.get("nodeIds"):
                        if bad == "absent":
                            return {}
                        reply["nodeIds"].append(reply["nodeIds"][0] if bad == "duplicate" else bad)
                    return reply
                with patch.object(driver._client, "send", broken):
                    for scope in (driver, driver.readonly_page_view()):
                        with self.assertRaises(StornoConfirmationError):
                            refund_ticket_rows(scope, ".open-ticket-row", "FortunaSK", "TT-123456")

    def test_only_proven_foreign_malformed_fields_can_be_ignored(self):
        for book in ("FortunaSK", "NikeSK"):
            for identity, child, text, valid in (
                ('data-ticket-id="other"', "other", "", True),
                ('data-ticket-id="other"', "", "", True),
                ('data-ticket-id="other"', " TT-123456 ", "", False),
                ('data-ticket-id="other"', '<i data-ticket-id="TT-123456"></i>', "", False),
                ('data-ticket-id="other"', "other", "tt-123456", False),
                ('data-ticket-id="other" data-id="TT-123456"', "other", "", False),
                ('data-ticket-id="other" data-id="different"', "other", "", False),
                ('data-ticket-id="other"', "different", "", False),
                ('', "other", "", False),
            ):
                with self.subTest(book=book, identity=identity, child=child, text=text):
                    extra = (f'<div class="open-ticket-row" {identity}>{text} '
                             f'<span class="ticket-id">other</span> <span class="ticket-id">{child}</span></div>')
                    native, reader = self._render(book, extra)
                    with patch.object(native, "check_session_health", return_value=SimpleNamespace(healthy=True)):
                        q = native.query_ticket_status("TT-123456", accepted_at=T0, expected_stake_cents=700, navigate=False)
                        snap = reader.inspect_ticket_receipt(self.page, ticket_id="TT-123456", observed_at=T0+5)
                    self.assertEqual((q.dual_proof_confirmed, snap.dual_proof_refund is not None), (valid, valid))

    def test_child_alias_cannot_contradict_its_ticket_or_hide_credit(self):
        for book in ("FortunaSK", "NikeSK"):
            for case in ("target", "foreign", "button"):
                with self.subTest(book=book, case=case):
                    extra = {
                        "target": "",
                        "foreign": ('<div class="open-ticket-row" data-ticket-id="other">'
                                    'Reversed<span class="ledger-entry-id">CREDIT-A</span></div>'),
                        "button": '<button data-id="menu" data-state="revoked">Menu</button>',
                    }[case]
                    child = '<i class="ticket-id" data-ticket-id="other">TT-123456</i>' if case == "target" else ""
                    native, reader = self._render(book, extra, receipt_extra=child)
                    if case == "target":
                        with self.assertRaises(StornoConfirmationError):
                            refund_ticket_rows(self.page, ".ticket-receipt", book, "TT-123456")
                    with patch.object(native, "check_session_health", return_value=SimpleNamespace(healthy=True)):
                        q = native.query_ticket_status("TT-123456", accepted_at=T0, expected_stake_cents=700, navigate=False)
                        snap = reader.inspect_ticket_receipt(self.page, ticket_id="TT-123456", observed_at=T0+5)
                    self.assertIsNone(q.dual_proof)
                    self.assertIsNone(snap.dual_proof_refund)

    def test_status_and_ticket_text_can_only_veto_a_credit(self):
        for book in ("FortunaSK", "NikeSK"):
            for before in (False, True):
                for attrs in ('data-status=" revoked "', 'data-status="unexpected"',
                              'class="open-ticket-row" data-ticket-id="other"',
                              'class="ticket-receipt" data-ticket-id="other" data-status="unknown" hidden'):
                    with self.subTest(book=book, before=before, attrs=attrs):
                        extra = f'<div {attrs}>Reversed CREDIT-A</div>'
                        self.assertEqual(self._credit(*self._render(book, extra, before=before)), (False, False))
                for ui, valid in (('data-id="settings" data-state="expanded"', True),
                                  ('data-id=" CREDIT-A " data-state="expanded"', False)):
                    with self.subTest(book=book, before=before, ui=ui):
                        extra = f'<button {ui}>Menu</button>'
                        self.assertEqual(self._credit(*self._render(book, extra, before=before)), (valid, valid))

    def test_clean_native_rows_lose_both_proofs_on_serialization_or_child_count_error(self):
        from playwright.sync_api import Locator

        count, evaluate = Locator.count, Locator.evaluate
        for book in ("FortunaSK", "NikeSK"):
            for fault in ("serialization", "child count"):
                with self.subTest(book=book, fault=fault):
                    native, _ = self._render(book)
                    failed = []

                    def read_count(loc):
                        if fault == "child count" and "ledger-entry-id" in str(loc) and "data-field" in str(loc):
                            failed.append(fault)
                            raise RuntimeError("untrusted child diagnostic")
                        return count(loc)

                    def serialize(loc, expression, *args, **kwargs):
                        if fault == "serialization" and "outerHTML" in expression and "ledger-entry" in str(loc):
                            failed.append(fault)
                            raise RuntimeError("untrusted serialization diagnostic")
                        return evaluate(loc, expression, *args, **kwargs)

                    with patch.object(native, "check_session_health", return_value=SimpleNamespace(healthy=True)), \
                            patch.object(Locator, "evaluate", serialize), patch.object(Locator, "count", read_count):
                        q = native.query_ticket_status("TT-123456", accepted_at=T0, expected_stake_cents=700, navigate=False)
                    self.assertTrue(failed)
                    self.assertFalse(q.dual_proof_confirmed)
                    self.assertIsNone(q.dual_proof)
                    self.assertIsNone(q.ticket_id_cancelled_proof)
                    self.assertIsNone(q.ledger_credit_proof)
                    self.assertIsNone(q.to_core_result().provider_proof)
                    self.assertEqual(q.reason, "refund_conflict")

    def test_detachment_allows_only_bounded_fresh_reads_never_a_second_press(self):
        for phase in ("before", "after"):
            for fault in ("once", "permanent", "unknown", "wall", "rollback", "monotonic", "poll limit", "conflict"):
                with self.subTest(phase=phase, fault=fault):
                    self._observe_after_detachment(phase, fault)
        self._observe_after_detachment("before", "stop")

    def _cancel_fixture(self, *, stop=lambda: False):
        drv, state = _build_storno_driver(ticket_id="TT-123456", stake_cents=700,
                                          synthetic_proof=True, proof_at=str(T0+3))
        guard = PilotArmGuard.armed(arm_token="offline", env={"PHASE_B_LIVE_EXECUTION": "1"},
                                    kill_switch=KillSwitch(check_fn=stop))
        native = FortunaSKAdapter(drv, pilot_guard=guard, clock=lambda: T0+5, poll_interval_s=.01)
        spec = native.selectors
        state["elapsed"] = 0.
        drv.wait_ms = lambda ms: state.update(elapsed=state["elapsed"] + ms / 1000)

        def cancel():
            with patch("surebet.execution.adapters.base.time.monotonic", lambda: state["elapsed"]):
                return native.cancel_leg_online("TT-123456", accepted_at=T0, expected_refund_cents=700,
                    ticket_storno_deadline_at=T0+20, dry_run=False, confirm_timeout_s=5.)

        return (drv, state, cancel, ",".join((*spec.open_ticket_row, *spec.ticket_receipt)),
                ",".join(spec.storno_confirm_button), refund_selector(spec))

    def test_empty_cdp_placeholders_clear_only_the_rejection_scan(self):
        for html, selector, adapter in (
            ('<div role="alert"></div>', '[role="alert"]', FortunaSKAdapter),
            ('<div aria-live="assertive"></div>', '[aria-live="assertive"]', FortunaSKAdapter),
            ('<div role="alert" aria-live="assertive"></div>', '[role="alert"]', FortunaSKAdapter),
            ('<span class="error-message"></span>', '.error-message', FortunaSKAdapter),
            ('Text<span class="error-message"></span>', '.error-message', FortunaSKAdapter),
            ('<div data-test="storno-error"></div>', '[data-test="storno-error"]', FortunaSKAdapter),
            ('<div data-atid="storno-error"></div>', '[data-atid="storno-error"]', NikeSKAdapter),
            ('<div class="storno-error"></div>', '.storno-error', NikeSKAdapter),
        ):
            for refused in (False, True):
                with self.subTest(html=html, refused=refused):
                    self.page.set_content(html + (html.replace("></", ">refused</") if refused else ""))
                    driver = self._active(protocol_errors=[])
                    native = adapter(driver, clock=lambda: T0+5)
                    selectors = native.selectors.storno_error_banner if "storno-error" in selector else ()
                    row = refund_nodes(driver, selector)[0]
                    with self.assertRaises(StornoConfirmationError):
                        refund_visible(row)
                    try:
                        result = native._inspect_error_banner(selectors, ("refused",), strict_refund=True)
                    except StornoConfirmationError:
                        self.fail("An empty placeholder blocked inspection of the rest of the banners")
                    self.assertEqual(result, (selector, "refused") if refused else None)

    def _cancel_cdp(self, book, html, *, after_confirm="", driver=None):
        """Real CDP gestures and proof reads on about:blank; no account or navigation."""
        self._render(book, html)
        now = int(time.time())
        self.page.evaluate("""([at, late]) => {
            const receipt = document.querySelector('.ticket-receipt');
            const credit = document.querySelector('.ledger-entry');
            receipt.remove();
            credit.remove();
            receipt.dataset.cancelledAt = at - 2;
            credit.dataset.confirmedAt = at - 1;
            const ticket = document.createElement('div');
            ticket.className = 'open-ticket-row';
            Object.assign(ticket.dataset, {ticketId:'TT-123456', status:'open', stakeCents:'700'});
            ticket.innerHTML = '<span data-storno-countdown>00:20</span>' +
                               '<button type="button" data-storno-button>Storno</button>';
            document.body.append(ticket);
            window.presses = [0, 0];
            ticket.querySelector('button').onclick = () => {
                window.presses[0]++;
                const confirm = document.createElement('button');
                confirm.setAttribute('data-confirm-storno', '');
                confirm.textContent = 'Potvrdiť storno';
                document.body.append(confirm);
                confirm.onclick = () => {
                    window.presses[1]++;
                    confirm.remove();
                    ticket.replaceWith(receipt, credit);
                    document.body.insertAdjacentHTML('beforeend', late);
                };
            };
        }""", [now, after_confirm])
        guard = PilotArmGuard.armed(arm_token="offline", env={"PHASE_B_LIVE_EXECUTION": "1"},
                                    kill_switch=KillSwitch(check_fn=lambda: False))
        cls = FortunaSKAdapter if book == "FortunaSK" else NikeSKAdapter
        native = cls(driver or self._active(protocol_errors=[]), pilot_guard=guard)
        health = SimpleNamespace(healthy=True, balance_minor=None)
        with patch.object(native, "_navigate_to_tickets_view", return_value=(None, None)), \
                patch.object(native, "_navigate_to_ledger_view", return_value=False), \
                patch.object(native, "check_session_health", return_value=health):
            result = native.cancel_leg_online("TT-123456", accepted_at=now-5, expected_refund_cents=700,
                                             ticket_storno_deadline_at=now+20, dry_run=False, confirm_timeout_s=3.)
        return self.page.evaluate("window.presses"), result

    def test_passive_cdp_slots_allow_both_storno_presses_and_independent_proofs(self):
        for book, html in (
            ("FortunaSK", '<div role="alert"></div>'),
            ("NikeSK", '<div role="alert"></div>'),
            ("FortunaSK", '<div class="error-message" role="alert"></div>'),
            ("FortunaSK", '<div class="error-message" role="alert" style="height:5px"></div>'),
            ("FortunaSK", '<div role="alert" class="layout-X7 notice"></div>'),
            ("FortunaSK", '<div id="err" role="alert"></div>'),
            ("FortunaSK", '<div aria-atomic="true" role="alert"></div>'),
            ("FortunaSK", '<div role="alert" aria-relevant="additions text"></div>'),
            ("FortunaSK", '<div data-test="login-error"></div>'),
            ("NikeSK", '<div data-atid="inline-error-slot"></div>'),
            ("FortunaSK", '<style>div{display:flex}</style><div role="alert"></div>'),
            ("FortunaSK", '<style>div{display:grid}</style><div role="alert"></div>'),
            ("FortunaSK", '<style>div{margin:2px}</style><div role="alert"></div>'),
            ("FortunaSK", '<style>div{padding-inline:4px}</style><div role="alert"></div>'),
            ("FortunaSK", '<div role="alert"> </div>'),
            ("NikeSK", '<div data-atid="storno-error" class="storno-error">\n\t</div>'),
            ("FortunaSK", '<div role="alert" data-test="storno-error" class="alert-error slot" '
                          'style="display:grid;margin:3px;padding-left:4px"> \t\n</div>'),
        ):
            with self.subTest(book=book, html=html):
                presses, result = self._cancel_cdp(book, html)
                self.assertEqual(presses, [1, 1], result.reason)
                self.assertTrue(result.verified, result.reason)
                self.assertEqual(result.status, StornoStatus.STORNO_CONFIRMED)
                self.assertEqual(result.dual_proof.cancellation_proof.cancellation_ref, "CREF-TT")
                self.assertEqual(result.dual_proof.ledger_refund.ledger_entry_id, "credit-A")

    def test_cdp_storno_never_credits_meaningful_or_late_alerts(self):
        for book, alert, late in (
            ("FortunaSK", '<div role="alert">Storno failed</div>', False),
            ("FortunaSK", '<div data-test="login-error">Error</div>', False),
            ("NikeSK", '<div data-atid="storno-error">Refused</div>', True),
            ("FortunaSK", '<div role="alert">Refund reversed</div>', True),
            ("NikeSK", '<div class="error-message">Refund pending</div>', True),
            ("FortunaSK", '<div role="alert" aria-label="refused"> </div>', False),
            ("FortunaSK", '<div role="alert" title="refused"></div>', False),
            ("FortunaSK", '<div role="alert" class="notice pending"></div>', False),
            ("FortunaSK", '<div role="alert" data-status="reversed"></div>', False),
            ("FortunaSK", '<div class="error-message" role="alert" style="height:0">refused</div>', False),
            ("FortunaSK", '<div class="error-message" role="alert">refused</div>', False),
        ):
            with self.subTest(book=book, alert=alert, late=late):
                slot = '<div role="alert"></div>'
                presses, result = self._cancel_cdp(book, slot if late else slot + alert,
                                                   after_confirm=alert if late else "")
                self.assertEqual(presses, [1, int(late)])
                self.assertFalse(result.verified)
                self.assertIsNone(result.dual_proof)
                self.assertIsNone(result.ledger_credit_proof)

    def test_cdp_storno_keeps_passive_layout_and_stable_hidden_templates(self):
        for html in (
            '<div role="alert" style="height:5px"></div>',
            '<div data-test="storno-error" style="height:5px"> \t\n</div>',
            '<div role="alert" style="height:5px;opacity:0"></div>',
            '<div role="alert" hidden>Storno failed</div>',
            '<div role="alert" style="display:none"><b>Refund reversed</b></div>',
            '<div role="alert" style="visibility:hidden">Refund pending</div>',
        ):
            with self.subTest(html=html):
                presses, result = self._cancel_cdp("FortunaSK", html)
                self.assertEqual((presses, result.verified), ([1, 1], True), result.reason)
                self.assertEqual(result.dual_proof.cancellation_proof.cancellation_ref, "CREF-TT")
                self.assertEqual(result.dual_proof.ledger_refund.ledger_entry_id, "credit-A")

    def test_cdp_storno_blocks_nontext_and_transparent_alerts_at_both_stages(self):
        for late in (False, True):
            message = "Refund reversed" if late else "Storno failed"
            for book, html in (
                ("FortunaSK", f'<div role="alert" style="height:5px" aria-label="{message}"></div>'),
                ("NikeSK", f'<div data-atid="storno-error" style="height:5px" title="{message}"></div>'),
                ("FortunaSK", f'<style>[role=alert]::before{{content:"{message}"}}</style><div role="alert"></div>'),
                ("NikeSK", '<style>.storno-error::after{content:"Refund pending"}</style><div class="storno-error"></div>'),
                ("FortunaSK", f'<img role="alert" width="30" height="10" alt="{message}">'),
                ("NikeSK", f'<input role="alert" value="{message}">'),
                ("FortunaSK", '<div data-test="storno-error"><input value="Refund pending"></div>'),
                ("NikeSK", '<div role="alert" style="height:5px" data-status="pending"></div>'),
                ("FortunaSK", f'<div role="alert" style="opacity:0">{message}</div>'),
                ("NikeSK", '<div class="storno-error" style="opacity:0" aria-label="Refund pending"></div>'),
            ):
                with self.subTest(late=late, html=html):
                    presses, result = self._cancel_cdp(book, "" if late else html, after_confirm=html if late else "")
                    self.assertEqual((presses, result.verified), ([1, int(late)], False))
                    self.assertIsNone(result.dual_proof)
                    self.assertIsNone(result.ledger_credit_proof)

    def test_cdp_storno_rejects_visibility_changes_during_either_scan(self):
        for late in (False, True):
            for style in ("display:none", "visibility:hidden", "opacity:0", "opacity:0.5"):
                with self.subTest(late=late, style=style):
                    html = f'<div role="alert" style="height:5px;{style}"></div>'
                    driver = self._active(protocol_errors=[])
                    send, changed = driver._client.send, []
                    alert_id = None

                    def reveal(method, params=None, **kw):
                        nonlocal alert_id
                        reply = send(method, params, **kw)
                        if method == "DOM.querySelectorAll" and params["selector"] == '[role="alert"]':
                            if reply["nodeIds"] and self.page.evaluate("window.presses[0]"):
                                alert_id, = reply["nodeIds"]
                        if not changed and method == "CSS.getComputedStyleForNode" and params["nodeId"] == alert_id:
                            # Leave the pinned node and its attributes intact. Only the computed style changes.
                            self.page.add_style_tag(content="[role=alert]{display:block!important;"
                                                     "visibility:visible!important;opacity:1!important}")
                            changed.append(True)
                        return reply

                    with patch.object(driver._client, "send", reveal):
                        presses, result = self._cancel_cdp("FortunaSK", "" if late else html,
                                                           after_confirm=html if late else "", driver=driver)
                    self.assertTrue(changed)
                    self.assertEqual((presses, result.verified), ([1, int(late)], False))
                    self.assertIsNone(result.dual_proof)
                    self.assertIsNone(result.ledger_credit_proof)

    def test_strict_refund_never_assumes_empty_visible_text_is_passive(self):
        for selector in ('role="alert"', 'data-test="storno-error"'):
            with self.subTest(selector=selector):
                native, _ = self._render("FortunaSK", f'<div {selector} style="height:5px" title="Refused"></div>')
                with self.assertRaises(StornoConfirmationError):
                    native._inspect_error_banner(native.selectors.storno_error_banner, ("refused",), strict_refund=True)

    def test_visible_reversal_blocks_storno_regardless_of_alert_visibility(self):
        for book in ("FortunaSK", "NikeSK"):
            for late in (False, True):
                for visibility in ("visible", "hidden"):
                    with self.subTest(book=book, late=late, visibility=visibility):
                        html = (f'<div role="alert" style="visibility:{visibility}">'
                                '<b style="visibility:visible">Refund reversed</b></div>')
                        presses, result = self._cancel_cdp(book, "" if late else html, after_confirm=html if late else "")
                        self.assertTrue(self.page.locator('[role="alert"] b').is_visible())
                        self.assertEqual((presses, result.verified), ([1, int(late)], False))
                        self.assertIsNone(result.dual_proof)
                        self.assertIsNone(result.ledger_credit_proof)

    def test_storno_scans_content_inside_hidden_alerts_on_both_drivers(self):
        for playwright in (False, True):
            for late in (False, True):
                for html in (
                    '<div role="alert" style="visibility:collapse"><i><b style="visibility:visible">'
                    'Refund pending</b></i></div>',
                    '<div data-test="storno-error" style="visibility:hidden"><span style="visibility:visible">'
                    'Storno failed</span></div>',
                    '<style>.storno-error::before{content:"Refund reversed";visibility:visible}</style>'
                    '<div class="storno-error" style="visibility:hidden"></div>',
                    '<style>[role=alert] i::after{content:"Refund pending";visibility:visible}</style>'
                    '<div role="alert" style="visibility:hidden"><i></i></div>',
                    '<div role="alert" aria-label="Refund reversed"></div>',
                    '<div data-test="storno-error" title="Storno failed"></div>',
                    '<div role="alert" style="visibility:hidden"><i style="visibility:visible" '
                    'aria-label="Refund reversed"></i></div>',
                ):
                    with self.subTest(playwright=playwright, late=late, html=html):
                        driver = PlaywrightPageDriver(self.page) if playwright else None
                        presses, result = self._cancel_cdp("FortunaSK", "" if late else html,
                                                           after_confirm=html if late else "", driver=driver)
                        self.assertEqual((presses, result.verified), ([1, int(late)], False))
                        self.assertIsNone(result.dual_proof)
                        self.assertIsNone(result.ledger_credit_proof)

    def test_both_drivers_keep_nonrendered_templates_and_passive_slots(self):
        for playwright in (False, True):
            for html in (
                '<div role="alert" style="display:none"><b style="visibility:visible">Refund reversed</b></div>',
                '<section hidden><div role="alert" style="visibility:hidden">'
                '<b style="visibility:visible">Refund reversed</b></div></section>',
                '<div role="alert" style="visibility:hidden"><span>Refund pending</span>'
                '<i style="display:none"><b style="visibility:visible">Error</b></i></div>',
                '<style>.storno-error i::after{content:"Refund pending"}</style>'
                '<div class="storno-error" style="visibility:collapse"><i></i></div>',
                '<div role="alert"></div><div role="alert" style="height:5px"></div>',
            ):
                with self.subTest(playwright=playwright, html=html):
                    driver = PlaywrightPageDriver(self.page) if playwright else None
                    presses, result = self._cancel_cdp("FortunaSK", html, driver=driver)
                    self.assertEqual((presses, result.verified), ([1, 1], True), result.reason)
                    self.assertEqual(result.dual_proof.cancellation_proof.cancellation_ref, "CREF-TT")
                    self.assertEqual(result.dual_proof.ledger_refund.ledger_entry_id, "credit-A")

    def test_hidden_alert_rechecks_descendant_and_pseudo_styles_without_markup_changes(self):
        for playwright in (False, True):
            for target in ("i", "i::before", "[role=alert]::after"):
                with self.subTest(playwright=playwright, target=target):
                    self.page.set_content('<style>i::before,[role=alert]::after{content:"Refund reversed"}</style>'
                                          '<div role="alert" style="visibility:hidden"><i>Refund pending</i></div>')
                    driver = PlaywrightPageDriver(self.page) if playwright else self._active(protocol_errors=[])
                    native = FortunaSKAdapter(driver)
                    changed = []

                    def reveal():
                        if not changed:
                            self.page.add_style_tag(content=f"{target}{{visibility:visible}}")
                            changed.append(True)

                    with self.assertRaises(StornoConfirmationError) as caught:
                        native._inspect_error_banner((), (), strict_refund=True, check_budget=reveal)
                    self.assertTrue(changed)
                    self.assertEqual(caught.exception.args, ("refund_conflict",))

    def test_hidden_alert_requires_complete_bounded_evidence(self):
        for html in (
            '<div role="alert" style="visibility:hidden">' + '<i></i>' * 101 + '</div>',
            '<div role="alert" style="visibility:hidden"></div><script>'
            'document.querySelector("div").attachShadow({mode:"closed"}).innerHTML='
            '\'<b style="visibility:visible">Refund reversed</b>\'</script>',
        ):
            for playwright in (False, True):
                with self.subTest(playwright=playwright, shadow="attachShadow" in html):
                    self.page.set_content(html)
                    driver = PlaywrightPageDriver(self.page) if playwright else self._active(protocol_errors=[])
                    with self.assertRaises(StornoConfirmationError) as caught:
                        FortunaSKAdapter(driver)._inspect_error_banner((), (), strict_refund=True)
                    self.assertEqual(caught.exception.args, ("refund_conflict",))

    def test_incomplete_hidden_alert_reads_are_conflicts(self):
        self.page.set_content('<div role="alert" style="visibility:hidden"><i>Refund reversed</i></div>')
        driver = self._active(protocol_errors=[])
        child, = refund_nodes(driver, "i")
        send = driver._client.send
        for fault in ("style", "stale", "box", "subtree", "membership", "unsupported"):
            with self.subTest(fault=fault):
                def corrupt(method, params=None, **kw):
                    reply = send(method, params, **kw)
                    if method == "CSS.getComputedStyleForNode" and params["nodeId"] == child._node_id:
                        if fault == "style":
                            return {"computedStyle": []}
                        if fault == "stale":
                            raise BrowserDriverError(f"CDP {method} error: Could not find node with given id")
                    if fault == "box" and method == "DOM.getBoxModel":
                        return {}
                    if fault == "subtree" and method == "DOM.describeNode":
                        reply["node"].pop("children", None)
                    if fault == "membership" and method == "DOM.querySelectorAll" and params["selector"] == "*":
                        return {"nodeIds": []}
                    return reply

                with patch.object(driver._client, "send", corrupt), \
                        patch.object(self.page.context, "new_cdp_session", side_effect=RuntimeError("unavailable")), \
                        self.assertRaises(StornoConfirmationError) as caught:
                    scope = PlaywrightPageDriver(self.page) if fault == "unsupported" else driver
                    FortunaSKAdapter(scope)._inspect_error_banner((), (), strict_refund=True)
                self.assertEqual(caught.exception.args, ("refund_conflict",))

    def test_whitespace_corroboration_rejects_changes_and_expiry_before_either_decision(self):
        for phase in (0, 1):
            for change in ("whitespace", "text", "sibling", "expired"):
                with self.subTest(phase=phase, change=change):
                    self.page.set_content('<div role="alert"> </div>')
                    driver = self._active(protocol_errors=[])
                    slot, = refund_nodes(driver, '[role="alert"]')
                    drv, state, cancel, *_ = self._cancel_fixture()
                    query, send, changed = drv.query_all, driver._client.send, []

                    def resolve(sel):
                        if sel == '[role="alert"]' and state["storno_clicks"] and state["confirm_clicks"] == phase:
                            return refund_nodes(driver, sel)
                        return query(sel)

                    def mutate(method, params=None, **kw):
                        reply = send(method, params, **kw)
                        if not changed and method == "DOM.getOuterHTML" and params["nodeId"] == slot._node_id:
                            changed.append(True)
                            if change == "expired":
                                state["elapsed"] += 6.
                            elif change == "sibling":
                                self.page.evaluate("""document.body.insertAdjacentHTML('beforeend',
                                                      '<div role="alert">Refused</div>')""")
                            else:
                                self.page.locator("div").evaluate("(el, text) => el.textContent = text",
                                                                  "\t" if change == "whitespace" else "Refused")
                        return reply

                    drv.query_all = resolve
                    with patch.object(driver._client, "send", mutate):
                        result = cancel()
                    self.assertTrue(changed)
                    self.assertEqual((state["storno_clicks"], state["confirm_clicks"]), (1, phase))
                    self.assertFalse(result.verified)
                    self.assertIsNone(result.dual_proof)

    def test_cdp_slot_filled_during_ticket_or_credit_read_blocks_the_decision(self):
        for phase in (0, 1):
            with self.subTest(phase=phase):
                self.page.set_content('<div role="alert"></div>')
                driver = self._active(protocol_errors=[])
                drv, state, cancel, union, _, ledger = self._cancel_fixture()
                query, filled = drv.query_all, []

                def resolve(sel):
                    if state["storno_clicks"]:
                        if sel == '[role="alert"]':
                            return refund_nodes(driver, sel)
                        if not filled and state["confirm_clicks"] == phase and sel == (ledger if phase else union):
                            self.page.locator("div").evaluate("el => el.textContent = 'Storno failed'")
                            filled.append(True)
                    return query(sel)

                drv.query_all = resolve
                result = cancel()
                self.assertTrue(filled)
                self.assertEqual((state["storno_clicks"], state["confirm_clicks"]), (1, phase))
                self.assertFalse(result.verified)
                self.assertIsNone(result.dual_proof)

    def test_zero_area_cdp_banner_does_not_hide_content_or_controls(self):
        driver = self._active(protocol_errors=[])
        native = FortunaSKAdapter(driver)
        for html in (
            '<div role="alert" style="height:0">refused</div>',
            '<div role="alert" style="height:0"><b>refused</b></div>',
            '<style>div{height:0}</style><div role="alert">refused</div>',
            '<style>div{height:0}</style><div data-test="storno-error"><b>refused</b></div>',
            '<div role="alert"><b style="position:absolute">refused</b></div>',
            '<div role="alert"><span hidden>refused</span></div>',
            '<div role="alert"> </div>',
            '<div role="alert" aria-label="refused"></div>',
            '<div role="alert" data-status="refused"></div>',
            '<div role="alert" tabindex="0"></div>',
            '<div role="alert" data-confirm-storno></div>',
            '<button role="alert" style="padding:0;border:0;height:0"></button>',
            '<img role="alert" alt="refused" style="height:0;width:0">',
            '<style>div::before{content:"refused";position:absolute}</style><div role="alert"></div>',
            '<style>div::after{content:"refused";position:absolute}</style><div role="alert"></div>',
            '<style>div{content:url(data:,);height:0}</style><div role="alert"></div>',
            '<style>div{height:0.25px}</style><div role="alert"></div>',
            '<div role="alert"></div><script>document.querySelector("div").attachShadow({mode:"closed"})'
            '.innerHTML = "<b style=position:absolute>refused</b>"</script>',
        ):
            with self.subTest(html=html):
                self.page.set_content(html)
                driver._invalidate_doc_cache()
                with self.assertRaises(StornoConfirmationError) as caught:
                    native._inspect_error_banner(native.selectors.storno_error_banner, ("refused",), strict_refund=True)
                self.assertEqual(caught.exception.args, ("refund_conflict",))

    def test_cdp_placeholder_rejects_malformed_or_inconsistent_proof(self):
        self.page.set_content('<div role="alert"></div>')
        driver = self._active(protocol_errors=[])
        native, send = FortunaSKAdapter(driver), driver._client.send
        for method, change in (
            ("DOM.getBoxModel", {"height": -1}), ("DOM.getBoxModel", {"height": False}),
            ("DOM.getBoxModel", {"width": 0}), ("DOM.getBoxModel", {"height": 1}),
            ("DOM.getBoxModel", {"border": [8, 8, 1272, 8, 1272, 8.25, 8, 8.25]}),
            ("DOM.getBoxModel", {"content": [0] * 8}), ("DOM.getBoxModel", {"padding": None}),
            ("DOM.getBoxModel", {"margin": [float("nan")] * 8}),
            ("DOM.getBoxModel", {"border": [float("inf")] * 8}),
            ("DOM.getBoxModel", {"content": [8, 8, 1272, 8, 1272, 8, 8, True]}),
            ("DOM.describeNode", {"childNodeCount": False}), ("DOM.describeNode", {"children": None}),
            ("DOM.describeNode", {"nodeId": -1}), ("DOM.describeNode", {"backendNodeId": None}),
            ("DOM.describeNode", {"attributes": []}), ("DOM.describeNode", {"shadowRoots": None}),
            ("DOM.getOuterHTML", {"outerHTML": ""}), ("DOM.getOuterHTML", {"outerHTML": "<div>refused</div>"}),
            ("CSS.getComputedStyleForNode", None), ("DOM.describeNode", None),
        ):
            with self.subTest(method=method, change=change):
                seen = []

                def corrupt(name, params=None, **kw):
                    reply = send(name, params, **kw)
                    if name == method:
                        seen.append(True)
                        if change is None:
                            raise BrowserDriverError(f"CDP {name} error: untrusted diagnostic")
                        key = {"DOM.getBoxModel": "model", "DOM.describeNode": "node"}.get(name)
                        (reply[key] if key else reply).update(change)
                    return reply

                with patch.object(driver._client, "send", corrupt), self.assertRaises(StornoConfirmationError) as caught:
                    native._inspect_error_banner((), ("refused",), strict_refund=True)
                self.assertTrue(seen)
                self.assertEqual(caught.exception.args, ("refund_conflict",))

    def test_cdp_placeholder_cannot_survive_a_changed_or_detached_node(self):
        for change in ("text", "pseudo", "attributes", "sibling", "reparent", "detached", "document"):
            with self.subTest(change=change):
                self.page.set_content('<main><div role="alert"></div></main>')
                driver = self._active(protocol_errors=[])
                native, send, changed = FortunaSKAdapter(driver), driver._client.send, []

                def mutate(name, params=None, **kw):
                    reply = send(name, params, **kw)
                    if not changed and name == "DOM.describeNode":
                        changed.append(True)
                        if change == "document":
                            driver._invalidate_doc_cache()
                        elif change == "pseudo":
                            self.page.add_style_tag(content='div::after{content:"refused";position:absolute}')
                        else:
                            self.page.locator("div").evaluate({
                                "text": "el => el.textContent = 'refused'",
                                "attributes": "el => el.setAttribute('aria-label','refused')",
                                "sibling": """el => el.insertAdjacentHTML('afterend', '<div role="alert">refused</div>')""",
                                "reparent": "el => document.body.append(el)",
                                "detached": "el => el.remove()",
                            }[change])
                    return reply

                with patch.object(driver._client, "send", mutate), self.assertRaises(
                        (StornoConfirmationError, BrowserDriverError)) as caught:
                    native._inspect_error_banner((), ("refused",), strict_refund=True)
                self.assertEqual(changed, [True])
                if change == "detached":
                    self.assertIsInstance(caught.exception, RefundNodeDetached)

    def test_cdp_empty_alerts_never_supply_confirmation_or_dual_proof(self):
        self.page.set_content('<div role="alert"></div><div data-test="storno-error"></div>')
        driver = self._active(protocol_errors=[])
        alert, banner = driver.query_all('[role="alert"],[data-test="storno-error"]')
        for case in ("empty", "modal", "ticket", "credit", "rejection", "late rejection"):
            with self.subTest(case=case):
                self.page.locator('[data-test="storno-error"]').evaluate("el => el.textContent = ''")
                drv, state, cancel, union, modal, ledger = self._cancel_fixture()
                query, checked = drv.query_all, set()

                def resolve(sel):
                    if state["storno_clicks"]:
                        if sel == '[data-test="storno-error"]':
                            checked.add(state["confirm_clicks"])
                            if case == "rejection" or (case == "late rejection" and state["confirm_clicks"]):
                                self.page.locator(sel).evaluate("el => el.textContent = 'refused'")
                            return [banner]
                        if sel == '[role="alert"]':
                            return [alert]
                        if case == "modal" and sel == modal:
                            return [*query(sel), alert]
                        if (case == "ticket" and sel == union) or (case == "credit" and sel == ledger):
                            return [alert]
                    return query(sel)

                drv.query_all = resolve
                result = cancel()
                self.assertEqual((state["storno_clicks"], state["confirm_clicks"]),
                                 (1, int(case in ("empty", "late rejection", "credit"))))
                self.assertEqual(result.verified, case == "empty")
                self.assertEqual(result.dual_proof is not None, case == "empty")
                if case == "empty":
                    self.assertEqual(checked, {0, 1})

    def test_native_missing_box_requires_an_attached_hidden_ancestor(self):
        from .readers.cdp import ALLOWED_READONLY_CDP_METHODS, CdpProtocolError, ReadOnlyCdpFrame

        self.page.set_content(
            '<style>.gone {display:none}</style><div class="gone"><span><button id="hidden">Confirm</button></span>'
            '<div role="alert">Storno failed</div></div><button id="direct" style="display:none">A</button>'
            '<button id="visible">Confirm</button><div id="contents" style="display:contents"><b>Alert</b></div>'
            '<div id="override" hidden style="display:block">Storno failed</div>')
        for readonly in (False, True):
            errors = []
            driver = self._active(protocol_errors=errors)
            scope = driver
            if readonly:
                def send(method, params=None, **kw):
                    self.assertIn(method, ALLOWED_READONLY_CDP_METHODS)
                    try:
                        return driver._client.send(method, params, **kw)
                    except BrowserDriverError as exc:
                        raise CdpProtocolError(*exc.args) from None

                scope = ReadOnlyCdpFrame(SimpleNamespace(send=send), session_id="offline", url="about:blank")
            for selector in ("#hidden", "[role=alert]", "#direct", "#visible", "#contents", "#override"):
                with self.subTest(readonly=readonly, selector=selector):
                    row, = refund_nodes(scope, selector)
                    errors.clear()
                    if selector in ("#contents", "#override"):
                        self.assertTrue(self.page.locator(selector).is_visible())
                        with self.assertRaises(StornoConfirmationError) as caught:
                            refund_visible(row)
                        self.assertNotIsInstance(caught.exception, RefundNodeDetached)
                    else:
                        self.assertEqual(self.page.locator(selector).is_visible(), selector == "#visible")
                        try:
                            visible = refund_visible(row)
                        except StornoConfirmationError:
                            visible = None
                        self.assertIs(visible, selector == "#visible")
                    expected = [] if selector in ("#direct", "#visible", "#override") else [
                        ("DOM.getBoxModel", "Could not compute box model.")]
                    self.assertEqual(errors, expected)

    def test_real_detach_classification_is_specific_to_each_cdp_method(self):
        self.page.set_content('<div id="removed">Storno failed</div>')
        errors = []
        driver = self._active(protocol_errors=errors)
        node, = driver.query_all("#removed")
        self.page.locator("#removed").evaluate("el => el.remove()")
        for method in ("DOM.getOuterHTML", "DOM.getAttributes", "DOM.querySelectorAll",
                       "CSS.getComputedStyleForNode", "DOM.getBoxModel", "DOM.describeNode", "DOM.resolveNode"):
            with self.subTest(method=method):
                from .readers.models import _refund_dom_read
                message = ("No node with given id found" if method == "DOM.resolveNode"
                           else "Could not find node with given id")
                errors.clear()
                with self.assertRaises(StornoConfirmationError) as caught:
                    if method == "DOM.resolveNode":
                        refund_text(node, inner=True)
                    else:
                        params = {"selector": "*"} if method == "DOM.querySelectorAll" else {}
                        _refund_dom_read(driver, method, nodeId=node._node_id, **params)
                self.assertEqual(errors, [(method, message)])
                self.assertIsInstance(caught.exception, RefundNodeDetached)
                self.assertEqual(caught.exception.args, ("refund_unbound",))

    def test_geometry_and_protocol_failures_cannot_suppress_a_visible_conflict(self):
        self.page.set_content('<div id="visible">Storno failed</div><div style="display:none"><b>Hidden</b></div>')
        driver = self._active(protocol_errors=[])
        node, = driver.query_all("#visible")
        hidden, = driver.query_all("b")
        send = driver._client.send
        for method, reply in (
            ("DOM.getBoxModel", "Could not compute box model."),
            ("DOM.getBoxModel", "Could not compute box model. extra"),
            ("DOM.getBoxModel", "No node with given id found"),
            ("DOM.getBoxModel", "Session closed"),
            ("DOM.getBoxModel", {}),
            ("DOM.getBoxModel", {"model": {"border": [0] * 8, "width": 1, "height": 1}}),
            ("DOM.getBoxModel", {"model": {"border": [0, 0, 1, 1, 2, 2, 3, 3], "width": 3, "height": 3}}),
            ("DOM.getBoxModel", {"model": {"border": [0, 0, 3, 3, 0, 2, 3, 0], "width": 3, "height": 3}}),
            ("DOM.getBoxModel", {"model": {"border": [0, 0, 2, 0, 2, 2, 0, 2]}}),
            ("DOM.getBoxModel", {"model": {"border": [], "content": [0, 0, 2, 0, 2, 2, 0, 2]}}),
            ("DOM.getBoxModel", {"model": {"border": [1, 2, 3]}}),
            ("DOM.resolveNode", "Could not find node with given id"),
            ("DOM.resolveNode", "No node with given id found."),
            ("DOM.resolveNode", "Session closed"),
            ("DOM.resolveNode", {"object": {}}),
            ("DOM.describeNode", {}),
            ("DOM.describeNode", {"node": {"nodeId": driver._cached_root_id, "nodeType": 9, "children": None}}),
            ("DOM.describeNode", "untrusted diagnostic"),
        ):
            with self.subTest(method=method, reply=reply):
                def intercept(name, params=None, **kw):
                    if name == method:
                        if isinstance(reply, str):
                            raise BrowserDriverError(f"CDP {name} error: {reply}")
                        return reply
                    return send(name, params, **kw)

                with patch.object(driver._client, "send", intercept):
                    with self.assertRaises(StornoConfirmationError) as caught:
                        if method == "DOM.resolveNode":
                            refund_text(node, inner=True)
                        else:
                            refund_visible(hidden if method == "DOM.describeNode" else node)
                self.assertNotIsInstance(caught.exception, RefundNodeDetached)
                self.assertEqual(caught.exception.args, ("refund_conflict",))
        driver._invalidate_doc_cache()
        with self.assertRaises(BrowserDriverError):
            refund_visible(node)

    def test_hidden_credit_field_and_moved_target_cannot_use_an_old_ancestor(self):
        for case in ("visible", "credit", "field"):
            with self.subTest(case=case):
                extra = '<span style="display:none"><span class="status">cancelled</span></span>' if case == "field" else ""
                self._render("FortunaSK", receipt_extra=extra)
                if case == "credit":
                    self.page.locator(".ledger-entry").evaluate(
                        """el => { const p = document.createElement('div'); p.style.display='none';
                                   el.before(p); p.append(el); }""")
                errors = []
                driver = self._active(protocol_errors=errors)
                native = FortunaSKAdapter(driver, clock=lambda: T0+5)
                with patch.object(native, "check_session_health", return_value=SimpleNamespace(healthy=True)):
                    result = native.query_ticket_status("TT-123456", expected_stake_cents=700,
                                                        accepted_at=T0, navigate=False)
                self.assertEqual(result.dual_proof_confirmed, case == "visible")
                self.assertEqual(result.dual_proof is not None, case == "visible")
                if case != "visible":
                    self.assertIn(("DOM.getBoxModel", "Could not compute box model."), errors)
        for case in ("moved", "shown", "oversized"):
            with self.subTest(case=case):
                extra = "<i></i>" * 100 if case == "oversized" else ""
                self.page.set_content(f'<div id="hidden" style="display:none"><button>Confirm</button>{extra}</div>')
                driver = self._active(protocol_errors=[])
                parent, button = driver.query_all("#hidden,button")
                send, changed = driver._client.send, []

                def mutate(name, params=None, **kw):
                    reply = send(name, params, **kw)
                    if (not changed and name == "CSS.getComputedStyleForNode"
                            and params.get("nodeId") == parent._node_id):
                        if case == "moved":
                            self.page.locator("button").evaluate("el => document.body.append(el)")
                        elif case == "shown":
                            self.page.locator("#hidden").evaluate("el => el.style.display = 'block'")
                        changed.append(True)
                    return reply

                with patch.object(driver._client, "send", mutate), self.assertRaises(StornoConfirmationError):
                    refund_visible(button)
                self.assertEqual(changed, [True])
                self.assertEqual(self.page.locator("button").is_visible(), case != "oversized")

    def test_hidden_dialog_and_alert_do_not_block_but_visible_conflicts_do(self):
        self.page.set_content(
            '<div style="display:none"><button id="hidden">Confirm</button><div role="alert">Storno failed</div>'
            '<div class="open-ticket-row" data-ticket-id="TT-123456" data-status="open">Ticket</div></div>'
            '<button id="visible">Confirm</button><div id="error">Storno failed</div>')
        errors = []
        driver = self._active(protocol_errors=errors)
        hidden, alert, ticket, visible, error = driver.query_all("#hidden,[role=alert],.open-ticket-row,#visible,#error")
        for case in ("hidden", "second", "error", "after error", "hidden ticket"):
            with self.subTest(case=case):
                errors.clear()
                drv, state, cancel, union, modal, _ = self._cancel_fixture()
                query = drv.query_all
                checked = set()

                def resolve(sel):
                    if state["storno_clicks"]:
                        if sel == modal:
                            return [hidden, *query(sel), *([visible] if case == "second" else [])]
                        if sel == '[data-test="storno-error"]':
                            checked.add(state["confirm_clicks"])
                            if case == "error" or (case == "after error" and state["confirm_clicks"]):
                                return [alert, error]
                            return [alert]
                        if sel == union and case == "hidden ticket":
                            return [ticket]
                    return query(sel)

                drv.query_all = resolve
                result = cancel()
                self.assertIn(("DOM.getBoxModel", "Could not compute box model."), errors)
                self.assertEqual((state["storno_clicks"], state["confirm_clicks"]),
                                 (1, int(case in ("hidden", "after error"))))
                self.assertEqual(result.verified, case == "hidden")
                self.assertEqual(result.dual_proof is not None, case == "hidden")
                if case == "hidden":
                    self.assertEqual(checked, {0, 1})

    def test_native_resolve_detach_reacquires_observation_never_replays_input(self):
        for stage in ("modal", "banner", "receipt", "ledger", "prepared", "expired"):
            with self.subTest(stage=stage):
                self.page.set_content('<div id="old">Storno failed</div>')
                errors = []
                driver = self._active(protocol_errors=errors)
                old, = driver.query_all("#old")
                drv, state, cancel, _, modal, ledger = self._cancel_fixture()
                query = drv.query_all
                send = driver._client.send
                reads = []

                def detach(name, params=None, **kw):
                    if name == "DOM.resolveNode" and not errors:
                        self.page.locator("#old").evaluate("el => el.remove()")
                        if stage == "expired":
                            state["elapsed"] += 3.
                    return send(name, params, **kw)

                def resolve(sel):
                    if state["storno_clicks"] and not errors:
                        if sel == modal and stage in ("modal", "prepared"):
                            button, = query(sel)
                            original = button.inner_text

                            def label():
                                reads.append(True)
                                if len(reads) == (2 if stage == "prepared" else 1):
                                    button.inner_text = original
                                    return refund_text(old, inner=True)
                                return original()

                            button.inner_text = label
                            return [button]
                        if sel == '[data-test="storno-error"]' and stage in ("banner", "expired", "receipt"):
                            if state["confirm_clicks"] == int(stage == "receipt"):
                                return [old]
                        if sel == ledger and state["confirm_clicks"] and stage == "ledger":
                            return [old]
                    return query(sel)

                drv.query_all = resolve
                with patch.object(driver._client, "send", detach):
                    result = cancel()
                self.assertEqual(errors, [("DOM.resolveNode", "No node with given id found")])
                allowed = stage not in ("prepared", "expired")
                self.assertEqual((state["storno_clicks"], state["confirm_clicks"]), (1, int(allowed)))
                self.assertEqual(result.verified, allowed)
                self.assertEqual(result.dual_proof is not None, allowed)
                self.assertNotIn("No node", result.reason)

    def test_confirmation_id_latches_before_a_detached_child_read(self):
        for case in ("retained", "lost", "changed"):
            with self.subTest(case=case):
                drv, state, cancel, _, modal, _ = self._cancel_fixture()
                query, detached = drv.query_all, []

                def resolve(sel):
                    candidates = query(sel)
                    if sel == modal and candidates and not detached:
                        button, = candidates
                        button.attrs["data-ticket-id"] = "TT-123456"
                        children = button.query_all

                        def disappear(selector):
                            if ".ticket-id" in selector and not detached:
                                detached.append(True)
                                if case == "lost":
                                    button.attrs.pop("data-ticket-id")
                                if case == "changed":
                                    button.attrs["data-ticket-id"] = "other"
                                raise RefundNodeDetached("refund_unbound")
                            return children(selector)

                        button.query_all = disappear
                    return candidates

                drv.query_all = resolve
                result = cancel()
                self.assertEqual(len(detached), 1)
                self.assertEqual((state["storno_clicks"], state["confirm_clicks"]), (1, int(case == "retained")))
                self.assertEqual(result.verified, case == "retained")
                self.assertEqual(result.dual_proof is not None, case == "retained")

    def test_strict_cdp_reads_keep_the_reason_at_every_observation_depth(self):
        # Only read from local Chromium. Never route a trigger or confirmation to it.
        self.page.set_content(
            '<div class="open-ticket-row" data-ticket-id="other">other</div>'
            '<div class="open-ticket-row" data-ticket-id="TT-123456" data-ticket-status="open">'
            '<span class="ticket-id">TT-123456</span> <span class="status">open</span></div>')
        cdp = self._active()
        foreign, target = cdp.query_all(".open-ticket-row")
        child, status = cdp.query_all(".ticket-id, .status")
        send = cdp._client.send
        for node, method, nth in (
            (foreign, "DOM.getOuterHTML", 1), (foreign, "DOM.getOuterHTML", 2),
            (target, "DOM.getOuterHTML", 1), (target, "DOM.querySelectorAll", 2),
            (child, "DOM.getOuterHTML", 1), (child, "DOM.getOuterHTML", 2),
            (status, "DOM.getOuterHTML", 1), (status, "DOM.getBoxModel", 1),
            (child, "CSS.getComputedStyleForNode", 1), (target, "DOM.getAttributes", 1),
            (target, "CSS.getComputedStyleForNode", 1), (target, "DOM.getBoxModel", 1),
        ):
            for detached in (True, False):
                with self.subTest(node=node._node_id, method=method, nth=nth, detached=detached):
                    drv, state, cancel, union, _, _ = self._cancel_fixture()
                    query, hits, observed = drv.query_all, [], []

                    def intercept(name, params=None, **kw):
                        if name == method and params.get("nodeId") == node._node_id:
                            hits.append(name)
                            if len(hits) == nth:
                                msg = "Could not find node with given id" if detached else "untrusted diagnostic"
                                raise BrowserDriverError(f"CDP {name} error: {msg}")
                        return send(name, params, **kw)

                    def resolve(sel):
                        if sel == union and state["storno_clicks"] and not state["confirm_clicks"]:
                            observed.append(sel)
                            if len(observed) == 1:
                                return cdp.query_all(".open-ticket-row")
                        return query(sel)

                    drv.query_all = resolve
                    with patch.object(cdp._client, "send", intercept):
                        result = cancel()
                    self.assertGreaterEqual(len(hits), nth)
                    self.assertEqual((state["storno_clicks"], state["confirm_clicks"]), (1, int(detached)))
                    self.assertEqual(result.verified, detached)
                    self.assertEqual(result.dual_proof is not None, detached)
                    self.assertEqual(len(observed) > 1, detached)
                    self.assertNotIn("untrusted", result.reason)

    def test_modal_recovery_rechecks_identity_health_banners_and_original_phase(self):
        for case in ("empty", "empty twice", "empty always", "foreign only", "detached", "bound swap",
                     "unbound swap", "wrong swap", "wrong id", "ambiguous", "expired", "logout", "stop",
                     "banner", "late banner", "late conflict", "late swap", "uncertain press", "shared budget",
                     "rejected before detach", "wrong child", "contradictory child", "early swap"):
            with self.subTest(case=case):
                reads, pressed, dialogs = [], [], []
                drv, state, cancel, union, modal, _ = self._cancel_fixture(
                    stop=lambda: case == "stop" and bool(reads))
                query = drv.query_all
                modal_key = '[data-test="confirm-storno"]'
                error = '[data-test="storno-error"]'
                row = drv.elements['[data-test="open-ticket-row"]'][-1]

                def resolve(sel):
                    if not state["storno_clicks"]:
                        return query(sel)
                    if state["confirm_clicks"]:
                        if sel == union and case == "shared budget":
                            reads.append("proof")
                            raise RefundNodeDetached("refund_unbound")
                        return query(sel)
                    if sel == modal:
                        dialogs.append(len(reads))
                        if case == "rejected before detach" and not reads:
                            drv.elements[error] = [FakeElement(text="Storno failed")]
                            return []
                        if case == "early swap" and len(dialogs) == 1:
                            old = drv.elements[modal_key][0]
                            def removed():
                                drv.elements[modal_key] = [FakeElement(text=old.text, on_click=old.on_click)]
                                raise RefundNodeDetached("refund_unbound")
                            old.is_visible = removed
                    if sel != union:
                        return query(sel)
                    reads.append("ticket")
                    if len(reads) == 1:
                        old = drv.elements[modal_key][0]
                        confirm = old.on_click

                        def press(btn):
                            pressed.append("old" if btn is old else "new")
                            confirm(btn)
                            if case == "uncertain press":
                                raise RefundNodeDetached("refund_unbound")

                        old.on_click = press
                        attrs = {"data-ticket-id": "TT-123456"}
                        if case == "unbound swap":
                            attrs.clear()
                        if case == "wrong swap":
                            attrs["data-ticket-id"] = "other"
                        new = FakeElement(text=old.text, attrs=attrs, on_click=press)
                        if case in ("bound swap", "unbound swap", "wrong swap"):
                            drv.elements[modal_key] = [new]
                        elif case == "ambiguous":
                            drv.elements[modal_key].append(new)
                        elif case == "wrong id":
                            old.attrs["data-ticket-id"] = "other"
                        elif case == "wrong child":
                            old.children['.ticket-id'] = [FakeElement(text="other", visible=False)]
                        elif case == "contradictory child":
                            old.children['.ticket-id'] = [FakeElement(text="TT-123456", attrs={"data-ticket-id": "other"})]
                        elif case == "rejected before detach":
                            drv.elements.pop(error, None)
                        elif case == "logout":
                            drv.elements['[data-test="user-menu"]'] = []
                            drv.elements['[data-test="user-balance"]'] = []
                        elif case == "banner":
                            drv.elements[error] = [FakeElement(text="Storno failed")]
                        elif case.startswith("late "):
                            def change():
                                if case == "late banner":
                                    drv.elements[error] = [FakeElement(text="Storno failed")]
                                elif case == "late swap":
                                    drv.elements[modal_key] = [new]
                                else:
                                    row.attrs["data-status"] = "rejected"
                            old.scroll_into_view = change
                        if case == "foreign only":
                            return query(sel)[:1]
                        if not case.startswith("empty"):
                            raise RefundNodeDetached("refund_unbound")
                    if case == "empty always" or len(reads) <= (2 if case in ("empty twice", "shared budget") else 1):
                        return []
                    if case == "expired":
                        state["elapsed"] += 3.
                    return query(sel)

                drv.query_all = resolve
                result = cancel()
                ok = case in ("empty", "empty twice", "detached", "bound swap")
                dispatch = ok or case in ("uncertain press", "shared budget")
                self.assertEqual(state["storno_clicks"], 1)
                self.assertEqual(pressed, ["new" if case == "bound swap" else "old"] if dispatch else [])
                self.assertEqual(state["confirm_clicks"], int(dispatch))
                self.assertEqual(result.verified, ok)
                self.assertEqual(result.dual_proof is not None, ok)
                if case == "empty always":
                    self.assertEqual((len(reads), result.status), (3, StornoStatus.UNCERTAIN))
                if case == "foreign only":
                    self.assertEqual(reads, ["ticket"])
                if case == "shared budget":
                    # The final pre-press identity check is not a recovery.
                    # Both refreshes were used before the first receipt read.
                    self.assertEqual(reads.count("proof"), 1)
                    self.assertEqual(result.status, StornoStatus.UNCERTAIN)
                if dispatch:
                    self.assertIn(1, dialogs)
                if case == "uncertain press":
                    self.assertEqual(result.status, StornoStatus.UNCERTAIN)

    def test_detached_ledger_reenumerates_once_without_renavigation_or_stale_credit(self):
        self._render("FortunaSK")
        cdp = self._active()
        entry = cdp.query_all(".ledger-entry")[0]
        send = cdp._client.send
        for stage in ("tickets", "ledger"):
            for fault in ("once", "permanent", "unknown", "conflict", "expired", "banner"):
                with self.subTest(stage=stage, fault=fault):
                    drv, state, cancel, _, _, ledger = self._cancel_fixture()
                    reads, navigations = [], []
                    query, goto = drv.query_all, drv.goto

                    def navigate(url, **kw):
                        if state["confirm_clicks"]:
                            navigations.append(True)
                        return goto(url, **kw)

                    def resolve(sel):
                        if sel == ledger and state["confirm_clicks"] and (stage == "tickets" or navigations):
                            reads.append(sel)
                            if len(reads) == 1 or fault == "permanent":
                                return [entry]
                            if fault == "conflict":
                                return state["ledger_rows"] + [FakeElement(attrs={"data-status": "reversed"})]
                            return state["ledger_rows"]
                        return query(sel)

                    def intercept(name, params=None, **kw):
                        if name == "DOM.getOuterHTML" and params.get("nodeId") == entry._node_id:
                            if fault == "expired":
                                state["elapsed"] += 6.
                            if fault == "banner":
                                drv.elements['[data-test="storno-error"]'] = [FakeElement(text="Storno failed")]
                            if fault == "unknown":
                                raise BrowserDriverError("untrusted diagnostic")
                            raise BrowserDriverError("CDP DOM.getOuterHTML error: Could not find node with given id")
                        return send(name, params, **kw)

                    drv.query_all, drv.goto = resolve, navigate
                    with patch.object(cdp._client, "send", intercept):
                        result = cancel()
                    self.assertEqual((state["storno_clicks"], state["confirm_clicks"]), (1, 1))
                    self.assertEqual(len(navigations), int(stage == "ledger"))
                    self.assertGreater(len(reads), 0)
                    self.assertLessEqual(len(reads), 3)
                    if fault in ("unknown", "expired", "permanent"):
                        self.assertEqual(len(reads), 3 if fault == "permanent" else 1)
                    self.assertEqual(result.verified, fault == "once")
                    self.assertEqual(result.dual_proof is not None, fault == "once")
                    self.assertNotIn("untrusted", result.reason)

    def test_status_display_spaces_never_repair_identifiers_or_pending(self):
        for status, tid, valid in ((" \nopen\u00a0", "TT-123456", True), (" pending ", "TT-123456", False),
                                   ("open", " TT-123456", False), ("open rejected", "TT-123456", False)):
            with self.subTest(status=status, tid=tid):
                self.page.set_content('<div class="open-ticket-row" data-ticket-id="TT-123456" data-status="open">'
                                      f'<span class="ticket-id">{tid}</span><span class="status">{status}</span></div>')
                native = FortunaSKAdapter(PlaywrightPageDriver(self.page))
                self.assertEqual(bool(native._find_exact_ticket_rows("TT-123456", active_only=True)[1]), valid)
        for text, valid in ((" \ncancelled\u00a0", True), ("cancelled pending", False)):
            native, reader = self._render("FortunaSK", receipt_extra=f'<span class="status">{text}</span>')
            with patch.object(native, "check_session_health", return_value=SimpleNamespace(healthy=True)):
                q = native.query_ticket_status("TT-123456", accepted_at=T0, expected_stake_cents=700, navigate=False)
                snap = reader.inspect_ticket_receipt(self.page, ticket_id="TT-123456", observed_at=T0+5)
            self.assertEqual((q.dual_proof_confirmed, snap.dual_proof_refund is not None), (valid, valid))

    def test_hidden_child_alone_never_authorizes_a_press_or_proves_a_cancellation(self):
        self.page.set_content('<div class="open-ticket-row" data-ticket-id="TT-123456">Ticket'
                              '<span class="status" hidden>open</span></div>')
        for driver in (self._active(), PlaywrightPageDriver(self.page)):
            with self.subTest(driver=type(driver).__name__):
                self.assertFalse(FortunaSKAdapter(driver)._find_exact_ticket_rows("TT-123456", active_only=True)[1])
        native, reader = self._render("FortunaSK", receipt_extra='<span class="status" hidden>cancelled</span>')
        with patch.object(native, "check_session_health", return_value=SimpleNamespace(healthy=True)):
            q = native.query_ticket_status("TT-123456", accepted_at=T0, expected_stake_cents=700, navigate=False)
            snap = reader.inspect_ticket_receipt(self.page, ticket_id="TT-123456", observed_at=T0+5)
        self.assertEqual((q.dual_proof, snap.dual_proof_refund), (None, None))

    def test_navigation_anchor_cannot_hide_credit_or_ticket_collisions(self):
        for attrs, text, valid in (
            ('data-id="settings"', "Menu", True), ('data-id=" CREDIT-A " hidden', "Menu", False),
            ('data-id="tt-123456"', "Menu", False), ('data-id="menu" hidden', "Reversed CREDIT-A", False),
            ('data-id="menu"', '<span hidden>TT-123456</span>', False),
            ('data-id="menu" data-direction="debit"', "Menu", False),
            ('data-id="menu" aria-label="Reversed CREDIT-A"', "Menu", False),
            ('data-id="menu" data-state="pending"', "Menu", False),
            ('data-id="menu"', "Reversed", False),
        ):
            with self.subTest(attrs=attrs, text=text):
                extra = f'<a href="#settings" {attrs}>{text}</a>'
                self.assertEqual(self._credit(*self._render("FortunaSK", extra)), (valid, valid))

    def test_inconsistent_child_cannot_be_reread_as_cancelled_in_the_same_observation(self):
        for value in ("pending", "rejected", "cancelled"):
            with self.subTest(value=value):
                drv, state, cancel, _, _, _ = self._cancel_fixture()
                row = drv.elements['[data-test="open-ticket-row"]'][-1]
                query = row.query_all
                statuses = []

                def children(selector):
                    if ".ticket-status" in selector and state["confirm_clicks"]:
                        statuses.append("cancelled" if statuses else value)
                        return [FakeElement(text=statuses[-1])]
                    return query(selector)

                row.query_all = children
                result = cancel()
                self.assertEqual((state["storno_clicks"], state["confirm_clicks"]), (1, 1))
                self.assertEqual(result.verified, value == "cancelled")
                self.assertEqual(result.dual_proof is not None, value == "cancelled")
                self.assertEqual(statuses, [value])

    def test_standalone_negative_status_vetoes_credit_and_complete_empty_ledger(self):
        for empty in (False, True):
            for tag, attr in (("div", "data-status"), ("div", "data-state"), ("button", "data-state")):
                for value in (" revoked ", "\tReVersAL ", " REVERSED\n", "\u00a0Pending ", None):
                    with self.subTest(empty=empty, tag=tag, attr=attr, value=value):
                        # No ticket, entry, class or identifying text on the counter-entry.
                        extra = "" if value is None else f'<{tag} hidden {attr}="{value}"></{tag}>'
                        native, reader = self._render("NikeSK", extra, empty=empty)
                        with patch.object(native, "check_session_health", return_value=SimpleNamespace(healthy=True)):
                            q = native.query_ticket_status("TT-123456", accepted_at=T0, expected_stake_cents=700,
                                                           navigate=False)
                            snap = reader.inspect_ticket_receipt(self.page, ticket_id="TT-123456", observed_at=T0+5)
                        valid = value is None
                        self.assertEqual((q.dual_proof is not None, snap.dual_proof_refund is not None), (valid, valid))
                        self.assertEqual((q.ticket_id_cancelled_proof is not None, snap.ticket_id_cancelled_proof is not None),
                                         (valid, valid))
                        self.assertEqual((q.dual_proof_confirmed, snap.ledger_credit_proof is not None),
                                         (valid and not empty, valid and not empty))

    def test_fault_in_another_dialog_or_banner_never_makes_it_invisible(self):
        self.page.set_content("<div>Storno failed</div>")
        cdp = self._active()
        other = cdp.query_all("div")[0]
        send = cdp._client.send
        for source in ("modal", "banner"):
            for detached in (True, False):
                with self.subTest(source=source, detached=detached):
                    drv, state, cancel, _, modal, _ = self._cancel_fixture()
                    query, hits = drv.query_all, []

                    def resolve(sel):
                        if state["storno_clicks"] and not hits:
                            if source == "modal" and sel == modal:
                                return [*query(sel), other]
                            if source == "banner" and sel == '[data-test="storno-error"]':
                                return [other]
                        return query(sel)

                    def intercept(name, params=None, **kw):
                        if name == "DOM.getBoxModel" and params.get("nodeId") == other._node_id:
                            hits.append(name)
                            msg = "Could not find node with given id" if detached else "untrusted diagnostic"
                            raise BrowserDriverError(f"CDP {name} error: {msg}")
                        return send(name, params, **kw)

                    drv.query_all = resolve
                    with patch.object(cdp._client, "send", intercept):
                        result = cancel()
                    self.assertTrue(hits)
                    self.assertEqual((state["storno_clicks"], state["confirm_clicks"]), (1, int(detached)))
                    self.assertEqual(result.verified, detached)
                    self.assertNotIn("untrusted", result.reason)

    def _observe_after_detachment(self, phase, fault):
        # All presses stay on the in-memory driver. The stale observation is
        # read through ActiveCdpElement on a local document, with a CDP failure.
        self.page.set_content('<div class="open-ticket-row" data-ticket-id="TT-123456">Open</div>')
        drv, state = _build_storno_driver(ticket_id="TT-123456", stake_cents=700, synthetic_proof=True,
                                          proof_at=str(T0+3))
        wall, elapsed, failed = [T0+5], [0.], []

        def detach(method):
            if method == "DOM.getOuterHTML":
                failed.append(method)
                if fault == "wall":
                    wall[0] += 1
                if fault == "rollback":
                    wall[0] -= 1
                if fault == "monotonic":
                    elapsed[0] += 1
                if fault == "poll limit":
                    elapsed[0] += 0.3
                if fault == "unknown":
                    raise BrowserDriverError("untrusted CDP diagnostic")
                raise BrowserDriverError("CDP DOM.getOuterHTML error: Could not find node with given id")

        cdp = self._active(detach)
        guard = PilotArmGuard.armed(arm_token="offline", env={"PHASE_B_LIVE_EXECUTION": "1"},
            kill_switch=KillSwitch(check_fn=lambda: fault == "stop" and bool(failed)))
        native = FortunaSKAdapter(drv, pilot_guard=guard, clock=lambda: wall[0], poll_interval_s=0.01)
        union = ",".join((*native._selectors.open_ticket_row, *native._selectors.ticket_receipt))
        modal = ",".join(native._selectors.storno_confirm_button)
        query = drv.query_all

        def resolve(selector):
            if state["storno_clicks"] and state["confirm_clicks"] == int(phase == "after"):
                if selector == modal and not failed:
                    return []
                if selector == union:
                    if not failed or fault == "permanent":
                        return cdp.query_all(".open-ticket-row")
                    if fault == "conflict":
                        return query(selector) + [FakeElement(attrs={"data-ticket-id": "TT-123456"})]
            return query(selector)

        def advance(ms):
            elapsed[0] += ms / 1000

        drv.query_all = resolve
        drv.wait_ms = advance
        with patch("surebet.execution.adapters.base.time.monotonic", lambda: elapsed[0]):
            result = native.cancel_leg_online("TT-123456", accepted_at=T0, expected_refund_cents=700,
                ticket_storno_deadline_at=T0+6, dry_run=False, confirm_timeout_s=0.25)
        self.assertTrue(failed)
        self.assertLessEqual(len(failed), 3)
        self.assertEqual((state["storno_clicks"], state["confirm_clicks"]), (1, int(phase == "after" or fault == "once")))
        self.assertEqual(result.verified, fault == "once")
        if fault != "once":
            self.assertIsNone(result.dual_proof)
            self.assertNotIn("untrusted", result.reason)

    def test_invalid_ticket_status_blocks_each_press_and_conflict_is_terminal(self):
        guard = PilotArmGuard.armed(arm_token="offline", env={"PHASE_B_LIVE_EXECUTION": "1"})
        for phase in ("trigger", "confirm", "proof"):
            for fault in ("missing", "unknown", "pending", "conflict", "incomplete"):
                with self.subTest(phase=phase, fault=fault):
                    drv, state = _build_storno_driver(ticket_id="TT-123456", synthetic_proof=True, proof_at=str(T0+3))
                    row = drv.elements['[data-test="open-ticket-row"]'][-1]
                    original = row.outer_html
                    failures = []

                    def snapshot():
                        if (not failures and state["storno_clicks"] == int(phase != "trigger")
                                and state["confirm_clicks"] == int(phase == "proof")):
                            failures.append(fault)
                            attrs = dict(row.attrs)
                            if fault == "missing":
                                attrs.pop("data-ticket-status")
                            elif fault == "unknown":
                                attrs["data-ticket-status"] = "open unknown"
                            elif fault == "pending":
                                attrs["data-ticket-status"] = "pending"
                            elif fault == "conflict":
                                attrs["data-status"] = "rejected"
                            else:
                                attrs["data-ticket-status"] = "cancelled"
                                attrs.pop("data-cancellation-ref", None)
                            return FakeElement(attrs=attrs).outer_html()
                        return original()

                    row.outer_html = snapshot
                    native = FortunaSKAdapter(drv, pilot_guard=guard, clock=lambda: T0+5, poll_interval_s=0.01)
                    result = native.cancel_leg_online("TT-123456", accepted_at=T0, expected_refund_cents=500,
                                                       dry_run=False, confirm_timeout_s=0.05)
                    self.assertTrue(failures)
                    self.assertEqual((state["storno_clicks"], state["confirm_clicks"]),
                                     (int(phase != "trigger"), int(phase == "proof")))
                    self.assertFalse(result.verified)
                    self.assertIsNone(result.dual_proof)

    def test_css_aliases_and_veto_only_collisions(self):
        for book in ("FortunaSK", "NikeSK"):
            self.assertEqual(self._credit(*self._render(book)), (True, True))
            for before in (False, True):
                for alias in ('data-status="reversed"', 'data-status="reversal"', 'data-status="revoked"',
                              'data-status="pending"', 'data-state="PENDING"', 'data-pending="true"',
                              'data-reversed="true"', 'data-ledger-status="revoked"', 'data-credit-status="reversal"',
                              'data-status="unrecognized"', 'data-status="fixture_final" data-state="pending"',
                              'hidden data-state="revoked"', 'hidden data-status="pending"', ''):
                    with self.subTest(book=book, before=before, alias=alias):
                        other = f'<div data-id="credit-A" data-ticket-id="other" {alias}>Refund</div>'
                        self.assertEqual(self._credit(*self._render(book, other, before=before)), (False, False))
                for attrs, text in (
                    ('data-ledger-entry-id="CREDIT-A"', 'Reversed'),
                    ('data-entry-id=" credit-A "', 'Reversed'),
                    ('data-id=" CREDIT-a " data-status="reversed"', 'Reversed'),
                    ('class="ledger-entry" hidden', 'Reversed CREDIT-A'),
                    ('class="ledger-entry"', '<span data-field="ledger-entry-id"> CREDIT-A </span>'),
                    ('data-status="revoked"', 'Reversed CREDIT-A'),
                    ('', 'Reversed CREDIT-A'),
                    ('data-ledger-entry-id="other"', 'Reversed tt-123456'),
                ):
                    with self.subTest(book=book, before=before, attrs=attrs, text=text):
                        other = f'<div data-ticket-id="other" {attrs}>{text}</div>'
                        self.assertEqual(self._credit(*self._render(book, other, before=before)), (False, False))
                with self.subTest(book=book, before=before, case="wager"):
                    wager = ('<div class="ledger-entry tx-debit" data-ticket-id="TT-123456" '
                             'data-entry-id=" CREDIT-A ">Podanie tiketu TT-123456 7,00 €</div>')
                    self.assertEqual(self._credit(*self._render(book, wager, before=before)), (False, False))
                with self.subTest(book=book, before=before, case="distinct identifiers"):
                    unrelated = ('<div data-ticket-id="TT-1234560" data-id="credit-A0" '
                                 'data-status="revoked">Reversed CREDIT-A0</div>')
                    self.assertEqual(self._credit(*self._render(book, unrelated, before=before)), (True, True))
            for attrs in ('data-id="CREDIT-A"', 'data-entry-id=" credit-A "', 'data-state="unknown"',
                          'data-pending="true"', 'hidden'):
                with self.subTest(book=book, attrs=attrs):
                    self.assertEqual(self._credit(*self._render(book, credit_extra=attrs)), (False, False))

    def test_both_halves_discarded_on_reversal_duplicate_or_failed_read(self):
        from playwright.sync_api import Locator

        get_attribute = Locator.get_attribute

        def partial_read(loc, name, **kwargs):
            if name in ("data-state", "data-storno-ref"):
                raise RuntimeError("untrusted DOM diagnostic")
            return get_attribute(loc, name, **kwargs)

        for book in ("FortunaSK", "NikeSK"):
            for case, extra in (
                ("valid", ""),
                ("duplicate", '<div class="open-ticket-row" data-ticket-id="TT-123456">Overview</div>'),
                ("revoked", '<div data-id="credit-A" data-ticket-id="other" data-status="revoked"></div>'),
                ("read error", ""),
            ):
                with self.subTest(book=book, case=case):
                    native, reader = self._render(book, extra, credit_extra='data-state="revoked"' if case == "read error" else "")
                    with patch.object(native, "check_session_health", return_value=SimpleNamespace(healthy=True)), \
                            patch.object(Locator, "get_attribute", partial_read if case == "read error" else get_attribute):
                        q = native.query_ticket_status("TT-123456", accepted_at=T0, expected_stake_cents=700, navigate=False)
                        snap = reader.inspect_ticket_receipt(self.page, ticket_id="TT-123456", observed_at=T0+5)
                    for result in (q, snap):
                        self.assertEqual(result.ticket_id_cancelled_proof is not None, case == "valid")
                        self.assertEqual(result.ledger_credit_proof is not None, case == "valid")
                    self.assertEqual(q.dual_proof_confirmed, case == "valid")
                    self.assertEqual(snap.dual_proof_refund is not None, case == "valid")
                    if case != "valid":
                        self.assertIsNone(q.to_core_result().provider_proof)
                        self.assertIsNone(snap.to_provider_outcome_proof())


class NativeRefundEvidence(unittest.TestCase):
    def setUp(self):
        self.enterContext(_fixture_statuses())

    @classmethod
    def setUpClass(cls):
        cls.broker = _offline_broker()

    def test_prior_acceptance_survives_core_bridge_without_redating_observation(self):
        for book in ("FortunaSK", "NikeSK"):
            for prior, valid in ((T0, True), (T0+4, False), (None, False)):
                with self.subTest(book=book, prior=prior):
                    native, *_ = _synthetic_refund(book, "TT-123456", 700, T0+3, "full")
                    result = CoreExecutionAdapterBridge(native).query_ticket_status(TicketStatusRequest(
                        execution_id="e", intent_id="i", bookmaker=book, ticket_id="TT-123456",
                        queried_at=T0+1, for_cancellation=True, expected_stake_cents=700, accepted_at=prior,
                    ))
                    self.assertEqual(result.observed_at, T0+5)
                    self.assertEqual(result.dual_proof is not None, valid)
                    self.assertEqual(result.metadata["dual_proof_confirmed"], valid)

    def test_partial_cancellation_requires_valid_prior_acceptance_at_adapter_boundary(self):
        for book in ("FortunaSK", "NikeSK"):
            for prior, reason in ((T0, None), (T0+3, None), (T0+4, "refund_time_invalid"), (None, "refund_unbound")):
                for bridge in (False, True):
                    with self.subTest(book=book, prior=prior, bridge=bridge):
                        native, drv, *_ = _synthetic_refund(book, "TT-123456", 700, T0+3, "full")
                        drv.elements.pop(".ledger-entry")
                        drv.elements['[data-ledger-empty="true"]'] = [FakeElement(attrs={
                            "data-ledger-empty": "true", "data-ledger-complete": "true",
                            "data-bookmaker": book, "data-ticket-id": "TT-123456"})]
                        request = TicketStatusRequest(execution_id="e", intent_id="i", bookmaker=book,
                            ticket_id="TT-123456", queried_at=T0+1, for_cancellation=True,
                            expected_stake_cents=700, accepted_at=prior)
                        if bridge:
                            result = CoreExecutionAdapterBridge(native).query_ticket_status(request)
                        else:
                            raw = native.query_ticket_status(request, navigate=False)
                            self.assertEqual(raw.ticket_id_cancelled_proof is not None, reason is None)
                            result = raw.to_core_result()
                        self.assertFalse(result.metadata["dual_proof_confirmed"])
                        self.assertEqual(result.dual_proof is not None, reason is None)
                        if reason:
                            self.assertIsNone(result.provider_proof)
                            self.assertEqual(result.reason, reason)
                        else:
                            self.assertFalse(result.dual_proof.has_ledger_refund)

    def test_redacted_failure_codes_survive_status_and_simulated_cancellation(self):
        guard = PilotArmGuard.armed(arm_token="offline", env={"PHASE_B_LIVE_EXECUTION": "1"})
        for status, reason in (("pending", "refund_nonfinal"), ("revoked", "refund_reversed"),
                               ("reversal", "refund_reversed"), ("unknown", "refund_nonfinal"),
                               ("alias", "refund_conflict")):
            for operation in ("query", "cancel"):
                with self.subTest(status=status, operation=operation):
                    native, drv, state, *_ = _synthetic_refund("FortunaSK", "TT-123456", 700, T0+3, "full")
                    entry = drv.elements[".ledger-entry"][0]
                    if status == "alias":
                        entry.attrs["data-id"] = "untrusted-label"
                    else:
                        entry.attrs["data-status"] = status
                    steps = []

                    def record_step(**fields):
                        steps.append(fields)
                        return len(steps)

                    audit = SimpleNamespace(record_step=record_step)
                    if operation == "query":
                        result = native.query_ticket_status("TT-123456", accepted_at=T0, expected_stake_cents=700,
                                                           navigate=False, audit=audit)
                        self.assertFalse(result.dual_proof_confirmed)
                        self.assertEqual((state["storno_clicks"], state["confirm_clicks"]), (0, 0))
                    else:
                        drv, state = _build_storno_driver(ticket_id="TT-123456", stake_cents=700, mode="cancel_only",
                                                         synthetic_proof=True, proof_at=str(T0+3))
                        drv.elements[".ledger-entry"] = [entry]
                        adapter = FortunaSKAdapter(drv, pilot_guard=guard, clock=lambda: T0+5)
                        result = adapter.cancel_leg_online("TT-123456", accepted_at=T0, expected_refund_cents=700,
                                                           dry_run=False, confirm_timeout_s=0.05, audit=audit)
                        self.assertEqual(result.status, StornoStatus.STORNO_UNVERIFIED)
                        self.assertFalse(result.verified)
                        self.assertEqual((state["storno_clicks"], state["confirm_clicks"]), (1, 1))
                    self.assertIsNone(result.dual_proof)
                    self.assertIsNone(result.ticket_id_cancelled_proof)
                    self.assertIsNone(result.ledger_credit_proof)
                    self.assertEqual(result.reason, reason)
                    self.assertEqual(result.audit_step_seq, len(steps))
                    self.assertEqual(steps[-1]["error"], reason)
                    for field in ("before_png", "after_png", "dom_html", "frame_url", "element_text", "ticket_id"):
                        self.assertIsNone(steps[-1].get(field))
                    self.assertNotIn("untrusted-label", repr(steps[-1]))

    def test_same_node_matching_two_selectors_counts_once(self):
        adapter, drv, _, _, scope = _synthetic_refund("FortunaSK", "TT-123456", 700, T0+3, "full")
        drv.elements["[data-ledger-entry-id]"] = drv.elements[".ledger-entry"]
        q = adapter.query_ticket_status("TT-123456", expected_refund_cents=700, accepted_at=T0, navigate=False)
        self.assertTrue(q.dual_proof_confirmed)
        self.assertIsNotNone(get_readonly_reader("FortunaSK")._extract_ledger_credit_proof(
            scope, ticket_id="TT-123456", observed_at=T0+5))

    def test_conflicting_entry_cannot_hide_behind_another_ticket_or_original_debit(self):
        for book in ("FortunaSK", "NikeSK"):
            for position in (0, 1):
                for identity in ("data-ledger-entry-id", "data-entry-id", "data-id", "visible", "text",
                                 "original debit", "unrelated"):
                    with self.subTest(book=book, position=position, identity=identity):
                        tid = "TT-123456"
                        adapter, drv, state, _, scope = _synthetic_refund(book, tid, 700, T0+3, "full")
                        rows = drv.elements[".ledger-entry"]
                        entry = rows[0].attrs["data-ledger-entry-id"]
                        other = _ReaderElement(text="Refund reversed", attrs={
                            "data-ticket-id": tid + "0", "data-status": "reversed", "data-ledger-entry-id": entry + "0",
                        })
                        if identity == "original debit":
                            other = _ReaderElement(text=f"Podanie tiketu {tid} 7,00 €", attrs={
                                "class": "ledger-entry tx-debit", "data-ticket-id": tid, "data-ledger-entry-id": entry,
                            })
                        elif identity == "visible":
                            other.children['[data-field="ledger-entry-id"]'] = [FakeElement(text=entry)]
                        elif identity == "text":
                            other.text += " " + entry
                        elif identity != "unrelated":
                            other.attrs[identity] = entry
                        rows.insert(position, other)
                        q = adapter.query_ticket_status(tid, expected_refund_cents=700, accepted_at=T0, navigate=False)
                        credit = get_readonly_reader(book)._extract_ledger_credit_proof(
                            scope, ticket_id=tid, observed_at=T0+5)
                        self.assertEqual((q.dual_proof_confirmed, credit is not None), (identity == "unrelated",) * 2)
                        if identity != "unrelated":
                            self.assertIsNone(q.dual_proof)
                            self.assertIsNone(q.ticket_id_cancelled_proof)
                            self.assertIsNone(q.ledger_credit_proof)
                        self.assertEqual((state["storno_clicks"], state["confirm_clicks"]), (0, 0))

    def test_broker_rejects_duplicate_fields_before_dispatch(self):
        for raw in (b'{"op":"a","op":"b"}', b'{"request":{"ticket_id":"a","ticket_id":"a"}}'):
            with self.subTest(raw=raw), patch.object(self.broker, "_check_peer_cred", return_value=(True, "")), \
                    patch.object(self.broker, "_recv_json_line", return_value=(raw, None)), \
                    patch.object(self.broker, "_sendall_bounded") as send:
                handler = Mock()
                self.broker._handle_client_conn(socket.socket(), handler, set())
                handler.handle.assert_not_called()
                self.assertEqual(json.loads(send.call_args.args[1])["error"], "invalid_json")

    def test_native_ticket_id_is_opaque_and_acceptance_time_is_typed(self):
        adapter, *_ = _synthetic_refund("FortunaSK", "TT-123456", 700, T0+3, "full")
        for ticket in ("idTT-123456", "#TT-123456", "ticket TT-123456"):
            with self.subTest(ticket=ticket):
                result = adapter.query_ticket_status(ticket, expected_refund_cents=700, accepted_at=T0, navigate=False)
                self.assertIsNone(result.dual_proof)
        for at in (True, str(T0)):
            with self.subTest(at=type(at).__name__), self.assertRaises(ValueError):
                adapter.query_ticket_status("TT-123456", expected_refund_cents=700, accepted_at=at, navigate=False)

    def test_native_first_receipt_and_bounded_reads_through_broker_codec(self):
        for case in ("delayed", "exhausted", "outage", "reversed", "revoked first", "revoked last"):
            with self.subTest(case=case), _tmp_root() as tmp:
                now = [T0]
                first = MockPilotAdapter("FortunaSK")
                second = MockPilotAdapter("NikeSK", submit_status=PilotSubmitStatus.REJECTED)
                actions, native_results = [], []
                guard = PilotArmGuard.armed(arm_token="offline", env={"PHASE_B_LIVE_EXECUTION": "1"})

                def call(payload, *, timeout_sec):
                    actions.append(payload["op"])
                    p = payload["request"]
                    tid, cents = p["ticket_id"], p["expected_stake_cents"]
                    if actions[-1] == "cancel_leg_online":
                        drv, counters = _build_storno_driver(bookmaker="FortunaSK", ticket_id=tid,
                            stake_cents=cents, mode="cancel_only", synthetic_proof=True, proof_at=str(T0))
                        drv.elements['[data-ledger-empty="true"]'] = [FakeElement(attrs={
                            "data-ledger-empty": "true", "data-ledger-complete": "true",
                            "data-bookmaker": "FortunaSK", "data-ticket-id": tid})]
                        native = FortunaSKAdapter(drv, pilot_guard=guard, clock=lambda: now[0], poll_interval_s=0.01)
                        res = native.cancel_leg_online(tid, accepted_at=p["accepted_at"], expected_refund_cents=cents,
                            ticket_storno_deadline_at=p["ticket_storno_deadline_at"], dry_run=payload["dry_run"],
                            confirm_timeout_s=0.05)
                        native_results.append((res, counters, native, drv))
                        reply = self.broker._serialize_cancel_result(res, request=p, bookmaker="FortunaSK")
                        return json.loads(json.dumps({"ok": True, "result": reply}, allow_nan=False))
                    if case == "outage":
                        raise TimeoutError
                    now[0] = T0 + 5
                    _, _, native, drv = native_results[0]
                    if case != "exhausted":
                        _, credit_drv, *_ = _synthetic_refund("FortunaSK", tid, cents, T0, case)
                        drv.elements.pop('[data-ledger-empty="true"]')
                        drv.elements[".ledger-entry"] = credit_drv.elements[".ledger-entry"]
                        if case == "reversed":
                            drv.elements[".ledger-entry"][0].attrs["data-status"] = "reversed"
                    handler = self.broker.ExecBrokerHandler(
                        audit_dir=Path(tmp)/"broker", lock_file="", env={"PHASE_B_LIVE_EXECUTION": "0"},
                        browser_manager=SimpleNamespace(ensure_adapter=lambda *a, **k: (native, drv)))
                    reply = handler._run_bookmaker_op("query_ticket_status", payload, ("FortunaSK",),
                                                       payload["attempt_id"], None)
                    return json.loads(json.dumps(reply, allow_nan=False))

                bridge = UnixSocketBookmakerAdapter("FortunaSK", SimpleNamespace(call=call), clock=lambda: now[0])
                first.cancel_leg_online = bridge.cancel_leg_online
                first.query_ticket_status = bridge.query_ticket_status
                engine, store, journal, _, _, ledger = _setup_live_engine(tmp, fortuna=first, nike=second, now_ref=now)
                try:
                    result = engine.execute_opportunity(_make_opp(), now_ts=T0)
                    self.assertEqual(len(native_results), 1)
                    initial, counters, _, _ = native_results[0]
                    self.assertEqual(initial.status, StornoStatus.CANCELLED)
                    self.assertFalse(initial.verified)
                    self.assertTrue(initial.dual_proof.has_cancellation_proof)
                    self.assertFalse(initial.dual_proof.has_ledger_refund)
                    self.assertEqual((counters["storno_clicks"], counters["confirm_clicks"]), (1, 1))
                    self.assertEqual(actions, ["cancel_leg_online"] + ["query_ticket_status"] * (2 if case == "exhausted" else 1))
                    self.assertEqual((len(first.submit_calls), len(second.submit_calls)), (1, 1))
                    self.assertEqual(result.storno_confirmed, case == "delayed")
                    self.assertEqual(result.halt_triggered, case != "delayed")
                    if case in ("reversed", "revoked first", "revoked last"):
                        self.assertEqual(result.reason, "refund_reversed" if case == "reversed" else "refund_conflict")
                    self.assertEqual(_credit_times(ledger), [int((T0 + 5) * 1_000_000)] if case == "delayed" else [])
                    self.assertEqual(store.get_today_live_count(now_ts=now[0]), int(case != "delayed"))
                    if case != "delayed":
                        self.assertEqual(result.status, PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED)
                        self.assertEqual(ledger.read("operations", {})["items"][0]["state"], "recovery_required")
                        self.assertIsNone(journal.get_execution(result.execution_id).runtime["ledger_refund_confirmation"])
                finally:
                    store.close()
                    journal.close()
                    ledger.close()

    def test_all_rows_must_agree_before_either_half_is_exposed(self):
        for case in ("pending", "reversed", "posted", "reversal first", "reversal last", "duplicate",
                     "text", "css", "partial page", "empty and credited", "missing status", "different credit"):
            with self.subTest(case=case):
                adapter, drv, _, _, scope = _synthetic_refund("FortunaSK", "TT-123456", 700, T0+3, "full")
                rows = drv.elements[".ledger-entry"]
                row = rows[0]
                if case in ("pending", "reversed", "posted"):
                    row.attrs["data-status"] = case
                    row.text = "Refund " + case
                elif case == "text":
                    row.text = "Refund reversed"
                elif case == "css":
                    row.attrs["class"] = "ledger-entry tx-reversed"
                elif case == "missing status":
                    row.attrs.pop("data-status", None)
                elif case == "partial page":
                    row.attrs["data-ledger-complete"] = "false"
                elif case == "empty and credited":
                    panels = [_ReaderElement(attrs={"data-ledger-empty": "true", "data-ticket-id": "TT-123456",
                                                    "data-ledger-complete": "true", "data-bookmaker": "FortunaSK"})]
                    drv.elements['[data-ledger-empty="true"]'] = scope.children['[data-ledger-empty="true"]'] = panels
                else:
                    other = _ReaderElement(text=row.text, attrs=dict(row.attrs))
                    if case.startswith("reversal"):
                        other.attrs["data-status"] = "reversed"
                    if case == "different credit":
                        other.attrs["data-ledger-entry-id"] = "credit-B"
                    rows.insert(int(case != "reversal first"), other)
                q = adapter.query_ticket_status("TT-123456", expected_refund_cents=700, accepted_at=T0, navigate=False)
                self.assertFalse(q.dual_proof_confirmed)
                self.assertIsNone(q.dual_proof)
                self.assertIsNone(get_readonly_reader("FortunaSK")._extract_ledger_credit_proof(
                    scope, ticket_id="TT-123456", observed_at=T0+5))

    def test_alias_conflict_never_reaches_native_query(self):
        with _tmp_root() as tmp:
            manager = Mock()
            handler = self.broker.ExecBrokerHandler(audit_dir=Path(tmp)/"broker", lock_file="",
                env={"PHASE_B_LIVE_EXECUTION": "0"}, browser_manager=manager)
            for other in (None, 701, 700.0, True):
                p = dict(ticket_id="TT-123456", expected_stake_cents=700, expected_refund_cents=other)
                reply = handler._run_bookmaker_op("query_ticket_status", {"request": p, "bookmaker": "FortunaSK"},
                                                 ("FortunaSK",), "offline", None)
                self.assertFalse(reply["ok"])
                self.assertIn("refund_alias_mismatch", str(reply))
                manager.ensure_adapter.assert_not_called()

    def test_original_fixture_rows_are_unverified_without_a_browser(self):
        class Rows(HTMLParser):
            def handle_starttag(self, name, attrs):
                data = dict(attrs)
                if "data-cancellation-ref" in data:
                    self.ticket = data
                if "data-ledger-entry-id" in data and "data-ticket-id" in data:
                    self.credit = data

        for book, html in (("FortunaSK", bookmaker_pages.fortuna_cancelled_dual_proof_page()),
                           ("FortunaSK", bookmaker_pages.fortuna_substring_collision_page()),
                           ("NikeSK", bookmaker_pages.nike_cancelled_dual_proof_page())):
            rows = Rows()
            rows.feed(html)
            reader = get_readonly_reader(book)
            tid = rows.ticket["data-ticket-id"]
            original = _ReaderElement(children={".ledger-entry": [_ReaderElement(attrs=rows.credit)]})
            self.assertIsNone(reader._extract_cancelled_proof(
                _ReaderElement(attrs=rows.ticket), ticket_id=tid, status=TicketReadStatus.CANCELLED,
                raw_status="Stornovaný", page_url="", observed_at=1700000130.0))
            self.assertIsNone(reader._extract_ledger_credit_proof(original, ticket_id=tid, observed_at=1700000130.0))
            # Fully evidenced synthetic control. Adjacent inline spans render without spaces.
            amount = {"1000": "+10,00 €", "1500": "+15,00 €", "2000": "+20,00 €"}[rows.credit["data-refunded-cents"]]
            visible = {"ledger-entry-id": rows.credit["data-ledger-entry-id"], "ticket-id": tid, "amount": amount,
                       "description": "Vrátenie vkladu - storno tiketu " + tid}
            synthetic = _ReaderElement(
                attrs={**rows.credit, "data-currency": "EUR", "data-direction": "credit", "data-entry-type": "storno_refund",
                       "data-bookmaker": book, "data-status": "fixture_final", "data-ledger-complete": "true"},
                text="".join(visible.values()),
                children={f'[data-field="{k}"]': [FakeElement(text=v)] for k, v in visible.items()},
            )
            scope = _ReaderElement(children={".ledger-entry": [synthetic]})
            self.assertIsNotNone(reader._extract_ledger_credit_proof(scope, ticket_id=tid, observed_at=1700000130.0))

    def test_request_start_is_not_the_native_observation_clock(self):
        for book in ("FortunaSK", "NikeSK"):
            for start, credit_at, valid in ((T0, T0+5, True), (T0+10, T0+6, False)):
                with self.subTest(book=book, valid=valid):
                    native, drv, *_ = _synthetic_refund(book, "TT-123456", 700, T0+3, "full")
                    drv.elements[".ledger-entry"][0].attrs["data-confirmed-at"] = str(credit_at)
                    result = native.query_ticket_status(TicketStatusRequest(
                        execution_id="e", intent_id="i", bookmaker=book, ticket_id="TT-123456",
                        queried_at=start, for_cancellation=True, expected_stake_cents=700, accepted_at=T0,
                    ), navigate=False)
                    self.assertEqual(result.dual_proof_confirmed, valid)
                    self.assertEqual(result.observed_at, T0+5)

    def test_native_and_read_only_require_explicit_consistent_evidence(self):
        for book in ("FortunaSK", "NikeSK"):
            reader = get_readonly_reader(book)
            for case in (
                "full", "missing ledger-source", "missing currency", "missing direction", "missing entry-type",
                "missing confirmed-at", "missing cancellation-ref", "missing evidence-type", "missing cancelled-at",
                "future receipt", "milliseconds receipt", "invalid receipt", "debit", "bonus", "conflict",
                "debit marker", "currency", "source", "units", "amount conflict", "fraction", "milliseconds",
                "future", "invalid time", "no time", "USD", "USD row", "fraction text", "mismatch", "negative",
                "bonus text", "debit text", "status conflict", "receipt ticket conflict", "mixed currency",
                "missing refunded-cents", "missing ledger-entry-id", "missing ticket-id",
            ):
                adapter, _, state, row, scope = _synthetic_refund(book, "TT-123456", 700, T0 + 3, case)
                with self.subTest(path="native", book=book, case=case):
                    q = adapter.query_ticket_status("TT-123456", expected_refund_cents=700, accepted_at=T0, navigate=False)
                    if case == "receipt ticket conflict":
                        self.assertEqual(q.status, TicketStatus.UNKNOWN)
                        self.assertEqual(q.anomaly_code, AnomalyCode.UNCERTAIN)
                        self.assertIsNone(q.accepted_stake_cents)
                        self.assertIsNone(q.accepted_odds)
                        self.assertIsNone(q.accepted_at)
                        self.assertIsNone(q.to_core_result().provider_proof)
                    else:
                        self.assertEqual(q.status, TicketStatus.CANCELLED)
                    if case != "full":
                        self.assertIsNone(q.dual_proof)
                        self.assertIsNone(q.ticket_id_cancelled_proof)
                        self.assertIsNone(q.ledger_credit_proof)
                    self.assertEqual(q.dual_proof_confirmed, case == "full")
                    self.assertEqual((state["storno_clicks"], state["confirm_clicks"]), (0, 0))
                with self.subTest(path="reader", book=book, case=case):
                    cp = reader._extract_cancelled_proof(row, ticket_id="TT-123456", status=TicketReadStatus.CANCELLED,
                                                         raw_status="stornovaný", page_url="", observed_at=T0 + 5)
                    lr = reader._extract_ledger_credit_proof(scope, ticket_id="TT-123456", observed_at=T0 + 5)
                    self.assertEqual(cp is not None and lr is not None, case == "full")

    def test_broker_cannot_upgrade_untyped_or_defaulted_proofs(self):
        fields = dict(bookmaker="FortunaSK", ticket_id="t")
        for proof in (
            SimpleNamespace(ledger_refund=SimpleNamespace(**fields, ledger_entry_id="l", refunded_cents=700,
                                                         confirmed_at=T0 + 4)),
            DualProofCancellationEvidence(cancellation_proof=CancellationProof(**fields, cancellation_ref="r", cancelled_at=T0)),
            DualProofCancellationEvidence(ledger_refund=LedgerRefundConfirmation(
                **fields, ledger_entry_id="l", refunded_cents=700, confirmed_at=T0 + 4)),
        ):
            with self.subTest(proof=type(proof).__name__):
                result = SimpleNamespace(**fields, observed_at=T0 + 5, dual_proof=proof)
                self.assertIsNone(self.broker._serialize_dual_proof(result))

    def test_typed_defaults_and_contradictions_are_rejected_before_both_transports(self):
        identity = dict(bookmaker="FortunaSK", ticket_id="TT-123456")
        query = TicketStatusRequest(**identity, execution_id="e", intent_id="i", queried_at=T0, expected_stake_cents=700,
                                    accepted_at=T0, for_cancellation=True)
        fields = dict(**identity, ledger_entry_id="credit", refunded_cents=700, confirmed_at=T0+4)
        explicit = dict(currency="EUR", source="ledger_payment", direction="credit", entry_type="storno_refund",
                        schema="refund_credit/v1", provider_status="fixture_final", credit_finality=CreditFinality.FINAL,
                        observed_at=T0+5)
        receipt = CancellationProof(**identity, cancellation_ref="receipt", cancelled_at=T0+3,
                                    evidence_type="provider_cancellation_receipt")
        for case in ("full", *explicit, "original warm credit", "late", "early observation", "wrong envelope",
                     "untyped", "conflict", "implicit receipt", "conflicting metadata", "bonus description",
                     "contradictory status"):
            with self.subTest(case=case):
                values = explicit.copy()
                if case in values:
                    del values[case]
                if case == "original warm credit":
                    values = dict(currency="EUR", source="ledger_payment")
                credit = LedgerRefundConfirmation(**fields, **values)
                cp = receipt
                if case == "implicit receipt":
                    cp = CancellationProof(**identity, cancellation_ref="receipt", cancelled_at=T0+3)
                if case == "conflicting metadata":
                    credit = replace(credit, metadata={"direction": "debit", "entry_type": "bonus"})
                if case == "bonus description":
                    credit = replace(credit, metadata={"raw_description": "Bonus"})
                if case == "contradictory status":
                    cp = replace(cp, metadata={"raw_status_text": "not cancelled"})
                evidence = DualProofCancellationEvidence(cancellation_proof=cp, ledger_refund=credit)
                raw = SimpleNamespace(**identity, status="CANCELLED", observed_at=T0+5, dual_proof=evidence)
                if case == "late":
                    raw.observed_at = T0+6
                if case == "early observation":
                    raw.observed_at = T0+3
                if case == "wrong envelope":
                    raw.ticket_id = "other"
                if case == "untyped":
                    raw.ledger_credit_proof = SimpleNamespace(**fields, **explicit)
                if case == "conflict":
                    raw.ledger_refund = credit
                    raw.ledger_credit_proof = replace(credit, direction="debit")
                    raw.cancellation_proof = cp
                wrapper = KwargPilotAdapterWrapper(
                    SimpleNamespace(query_ticket_status=lambda request: raw), bookmaker="FortunaSK", clock=lambda: T0+5)
                answer = wrapper.query_ticket_status(query)
                wire = self.broker._serialize_dual_proof(raw)
                self.assertEqual((wire is not None, answer.dual_proof is not None), (case == "full",)*2)
                if case != "full":
                    self.assertIn(answer.anomaly_code, CRITICAL_HALT_ANOMALIES)

    def test_delayed_native_credit_through_both_boundaries_and_engine(self):
        for path in ("socket", "kwargs"):
            for case in ("full", "missing ledger-source", "missing currency", "missing direction", "missing entry-type",
                         "missing confirmed-at", "bonus", "USD", "fraction", "milliseconds", "future", "wrong amount",
                         "missing evidence-type", "future receipt", "untyped", "revoked first", "revoked last"):
                with self.subTest(path=path, case=case), _tmp_root() as tmp:
                    first = MockPilotAdapter("FortunaSK", cancel_mode="split_then_dual_proof")
                    second = MockPilotAdapter("NikeSK", submit_status=PilotSubmitStatus.REJECTED)
                    cancel = first.cancel_leg_online
                    polls = []
                    now = [T0]

                    def initial(request, *, dry_run, audit):
                        # Synthetic stored receipt. Preserve native metadata for the direct wrapper.
                        res = cancel(request, dry_run=dry_run, audit=audit)
                        tid, cents = request.ticket_id, request.expected_refund_cents
                        good, *_ = _synthetic_refund("FortunaSK", tid, cents, res.observed_at, "full")
                        cp = good._extract_ticket_id_cancelled_proof(tid, observed_at=res.observed_at).to_cancellation_proof()
                        if path == "socket":
                            cp = replace(cp, metadata={})
                        native, drv, state, *_ = _synthetic_refund("FortunaSK", tid, cents, res.observed_at, case)
                        if case == "untyped":
                            identity = dict(bookmaker="FortunaSK", ticket_id=tid)
                            credit = SimpleNamespace(**identity, ledger_entry_id="l", refunded_cents=cents, confirmed_at=T0+5)
                            native = SimpleNamespace(query_ticket_status=lambda *args, **kw: SimpleNamespace(
                                **identity, status="CANCELLED", observed_at=T0+5, dual_proof=SimpleNamespace(ledger_refund=credit)))
                        if path == "socket":
                            handler = self.broker.ExecBrokerHandler(
                                audit_dir=Path(tmp)/"broker", lock_file="", env={"PHASE_B_LIVE_EXECUTION": "0"},
                                browser_manager=SimpleNamespace(ensure_adapter=lambda *a, **k: (native, drv)))

                            def call(payload, *, timeout_sec):
                                self.assertEqual(payload["op"], "query_ticket_status")
                                response = handler._run_bookmaker_op("query_ticket_status", payload, ("FortunaSK",),
                                                                    payload["attempt_id"], None)
                                self.assertTrue(response["ok"])
                                return json.loads(json.dumps(response, allow_nan=False))

                            adapter = UnixSocketBookmakerAdapter("FortunaSK", SimpleNamespace(call=call), clock=lambda: T0 + 5)
                        else:
                            adapter = KwargPilotAdapterWrapper(native, bookmaker="FortunaSK", clock=lambda: T0+5)

                        def poll(req, *, audit):
                            now[0] = T0 + 5
                            answer = adapter.query_ticket_status(req, audit=audit)
                            polls.append(answer)
                            self.assertEqual((state["storno_clicks"], state["confirm_clicks"]), (0, 0))
                            return answer

                        first.query_ticket_status = poll
                        return replace(res, evidence=DualProofCancellationEvidence(cancellation_proof=cp))

                    first.cancel_leg_online = initial
                    engine, store, journal, _, _, ledger = _setup_live_engine(tmp, fortuna=first, nike=second, now_ref=now)
                    try:
                        res = engine.execute_opportunity(_make_opp(), now_ts=T0)
                        self.assertEqual((len(first.submit_calls), len(second.submit_calls)), (1, 1))
                        self.assertEqual((len(first.cancel_calls), len(second.cancel_calls), len(polls)), (1, 0, 1))
                        self.assertEqual(res.storno_confirmed, case == "full")
                        self.assertEqual(res.halt_triggered, case != "full")
                        if case == "full":
                            self.assertEqual(res.status, PilotAttemptStatus.STORNO_CONFIRMED)
                        else:
                            self.assertEqual(res.status, PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED)
                            self.assertEqual(engine.get_status(now_ts=T0+5)["mode"], "halted")
                            self.assertEqual(_credit_times(ledger), [])
                            self.assertIsNone(journal.get_execution(res.execution_id).runtime["ledger_refund_confirmation"])
                    finally:
                        store.close()
                        journal.close()
                        ledger.close()
