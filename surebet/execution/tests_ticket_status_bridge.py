"""Offline reconciliation with a mock broker and simulated execution legs."""
import unittest
from dataclasses import replace
from decimal import Decimal
from unittest.mock import Mock

from .adapter import CancelTicketRequest, LegRole, TicketStatus, TicketStatusRequest
from .pilot_contracts import (
    CRITICAL_HALT_ANOMALIES, PILOT_LEG1_BOOKMAKER, PILOT_LEG2_BOOKMAKER,
    MockPilotAdapter, PilotAnomalyCode, PilotAttemptStatus, PilotCancelStatus, PilotSubmitStatus, PilotUnavailableError,
)
from .pilot_exec_bridge import UnixSocketBookmakerAdapter
from .tests_pilot_engine import T0, _make_opp, _setup_live_engine, _tmp_root


class TicketStatusBridge(unittest.TestCase):
    def setUp(self):
        self.request = TicketStatusRequest(
            execution_id="exec", intent_id="intent", bookmaker="FortunaSK",
            queried_at=5.0, ticket_id="ticket", leg_role=LegRole.LEG1,
            for_cancellation=True, expected_stake_cents=175,
        )
        self.identity = {"bookmaker": "FortunaSK", "ticket_id": "ticket"}
        self.receipt = {**self.identity, "cancellation_ref": "receipt", "cancelled_at": 3.0,
                        "evidence_type": "provider_cancellation_receipt"}
        self.credit = {**self.identity, "ledger_entry_id": "credit", "refunded_cents": 175,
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

    def test_matching_confirmed_reply_keeps_acceptance(self):
        result = self.query({**self.identity, **self.accepted, "status": "CONFIRMED"})
        self.assertEqual(result.status, TicketStatus.CONFIRMED)
        self.assertEqual((result.bookmaker, result.ticket_id), ("FortunaSK", "ticket"))
        self.assertEqual((result.accepted_cents, result.accepted_odds, result.accepted_at), (175, Decimal("2.10"), 2.0))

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
                    **self.identity, "status": "CANCELLED", "dual_proof_confirmed": True,
                    "evidence": {"cancellation_proof": receipt, "ledger_refund": credit},
                })
                self.assertEqual(result.status, TicketStatus.CANCELLED)
                self.assertIsNotNone(result.dual_proof)
                self.assertEqual(result.dual_proof.has_cancellation_proof, receipt is not None)
                self.assertEqual(result.dual_proof.has_ledger_refund, credit is not None)
                self.assertEqual(result.dual_proof.is_complete_for(
                    ticket_id="ticket", bookmaker="FortunaSK", expected_refund_cents=175, accepted_at=2.0,
                ), complete)

    def test_malformed_proof_cannot_release_either_half_of_the_pair(self):
        for field, value in (
            ("refunded_cents", True), ("refunded_cents", 0), ("refunded_cents", -1),
            ("refunded_cents", 175.0), ("refunded_cents", "175"), ("ticket_id", 123),
            ("bookmaker", True), ("ledger_entry_id", 123), ("confirmed_at", "4.0"),
            ("source", ""), ("currency", None),
        ):
            with self.subTest(field=field, value=value):
                result = self.query({
                    **self.identity, "status": "CANCELLED",
                    "evidence": {"cancellation_proof": self.receipt, "ledger_refund": {**self.credit, field: value}},
                })
                self.assertEqual(result.status, TicketStatus.UNKNOWN)
                self.assertEqual(result.anomaly_code, PilotAnomalyCode.UNCERTAIN)
                self.assertIsNone(result.dual_proof)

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
                    **self.identity, "status": "CANCELLED", "verified": True,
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
                request = replace(self.request, expected_stake_cents=expected)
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
    def _after_receipt(self, *, change_credit=None, receipt=None, envelope=None):
        first = MockPilotAdapter(PILOT_LEG1_BOOKMAKER, cancel_mode="split_then_dual_proof")
        second = MockPilotAdapter(PILOT_LEG2_BOOKMAKER, submit_status=PilotSubmitStatus.REJECTED)

        def reply(payload, *, timeout_sec):
            cancel, _ = first.cancel_calls[0]
            identity = {"bookmaker": PILOT_LEG1_BOOKMAKER, "ticket_id": cancel.ticket_id}
            credit = {
                **identity, "ledger_entry_id": "delayed-credit", "refunded_cents": cancel.expected_refund_cents,
                "confirmed_at": T0 + 5, "currency": "EUR", "source": "ledger_credit",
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
        first.query_ticket_status = UnixSocketBookmakerAdapter(PILOT_LEG1_BOOKMAKER, client).query_ticket_status
        with _tmp_root() as tmp:
            engine, store, journal, _, _, ledger = _setup_live_engine(tmp, fortuna=first, nike=second)
            try:
                result = engine.execute_opportunity(_make_opp(), now_ts=T0)
                self.assertEqual((len(first.submit_calls), len(second.submit_calls)), (1, 1))
                self.assertEqual((len(first.cancel_calls), len(second.cancel_calls)), (1, 0))
                self.assertEqual([call.args[0]["op"] for call in client.call.call_args_list], ["query_ticket_status"])
                query = client.call.call_args.args[0]["request"]
                cancel, _ = first.cancel_calls[0]
                self.assertEqual(query["ticket_id"], cancel.ticket_id)
                self.assertEqual(query["expected_refund_cents"], cancel.expected_refund_cents)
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

    def test_bad_refund_or_identity_latches_halt_without_retry(self):
        for case, options in (
            ("fractional cents", {"change_credit": lambda c: c.update(refunded_cents=c["refunded_cents"] + 0.9)}),
            ("whole float", {"change_credit": lambda c: c.update(refunded_cents=float(c["refunded_cents"]))}),
            ("string", {"change_credit": lambda c: c.update(refunded_cents=str(c["refunded_cents"]))}),
            ("bool", {"change_credit": lambda c: c.update(refunded_cents=True)}),
            ("missing source", {"change_credit": lambda c: c.pop("source")}),
            ("missing currency", {"change_credit": lambda c: c.pop("currency")}),
            ("invalid source", {"change_credit": lambda c: c.update(source="balance_delta")}),
            ("wrong currency", {"change_credit": lambda c: c.update(currency="USD")}),
            ("invalid reference", {"change_credit": lambda c: c.update(ledger_entry_id=42)}),
            ("other credit ticket", {"change_credit": lambda c: c.update(ticket_id="other")}),
            ("other credit bookmaker", {"change_credit": lambda c: c.update(bookmaker=PILOT_LEG2_BOOKMAKER)}),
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
