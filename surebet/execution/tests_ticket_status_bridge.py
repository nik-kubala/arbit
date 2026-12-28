"""Offline reconciliation with a mock broker and simulated execution legs."""
import importlib.machinery
import importlib.util
import json
import unittest
from dataclasses import replace
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from .adapter import CancelTicketRequest, DualProofCancellationEvidence, LegRole, TicketStatus, TicketStatusRequest
from .adapters.fortuna import FortunaSKAdapter
from .adapters.nike import NikeSKAdapter
from .adapters.tests_adapters import FakeElement, _build_storno_driver
from .pilot_contracts import (
    CRITICAL_HALT_ANOMALIES, PILOT_LEG1_BOOKMAKER, PILOT_LEG2_BOOKMAKER,
    KwargPilotAdapterWrapper,
    MockPilotAdapter, PilotAnomalyCode, PilotAttemptStatus, PilotCancelStatus, PilotSubmitStatus, PilotUnavailableError,
)
from .pilot_exec_bridge import UnixSocketBookmakerAdapter
from .readers.models import TicketReadStatus
from .readers.fixtures import bookmaker_pages
from .readers.registry import get_readonly_reader
from .state_machine import CancellationProof, LedgerRefundConfirmation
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
        # Synthetic fully evidenced credit, independent of the observation clock.
        self.credit = {**self.identity, "ledger_entry_id": "credit", "refunded_cents": 175,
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
                    **self.identity, "status": "CANCELLED", "dual_proof_confirmed": True, "observed_at": 5.0,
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
                "direction": "credit", "entry_type": "storno_refund",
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
    row.attrs.update({"data-ticket-status": "stornovaný", "data-cancellation-ref": "CREF-" + ticket,
                      "data-cancelled-at": str(cancelled_at), "data-evidence-type": "provider_storno_receipt"})
    attrs = {"data-ticket-id": ticket, "data-ledger-entry-id": "credit-A", "data-refunded-cents": str(cents),
             "data-currency": "EUR", "data-ledger-source": "ledger_credit", "data-confirmed-at": str(T0 + 5),
             "data-direction": "credit", "data-entry-type": "storno_refund"}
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
    adapter = (FortunaSKAdapter if book == "FortunaSK" else NikeSKAdapter)(drv, clock=lambda: T0 + 5)
    return adapter, drv, state, _ReaderElement(attrs=row.attrs, children=row.children), _ReaderElement(children=drv.elements)


class NativeRefundEvidence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = Path(__file__).resolve().parents[2] / "deploy/phase-b/pilot-broker/phaseb-exec-broker"
        loader = importlib.machinery.SourceFileLoader("refund_broker", str(path))
        cls.broker = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(cls.broker)
        # Keep the broker's clock independent of the adapter and the host's calendar.
        cls.broker.time = Mock(wraps=cls.broker.time)
        cls.broker.time.time.return_value = T0 + 5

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
                attrs={**rows.credit, "data-currency": "EUR", "data-direction": "credit", "data-entry-type": "storno_refund"},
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
                        queried_at=start, for_cancellation=True, expected_stake_cents=700,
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
                    self.assertEqual(q.status, TicketStatus.CANCELLED)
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
        query = TicketStatusRequest(**identity, execution_id="e", intent_id="i", queried_at=T0, expected_stake_cents=700)
        fields = dict(**identity, ledger_entry_id="credit", refunded_cents=700, confirmed_at=T0+4)
        explicit = dict(currency="EUR", source="ledger_payment", direction="credit", entry_type="storno_refund")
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
                         "missing evidence-type", "future receipt", "untyped"):
                with self.subTest(path=path, case=case), _tmp_root() as tmp:
                    first = MockPilotAdapter("FortunaSK", cancel_mode="split_then_dual_proof")
                    second = MockPilotAdapter("NikeSK", submit_status=PilotSubmitStatus.REJECTED)
                    cancel = first.cancel_leg_online
                    polls = []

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
                            answer = adapter.query_ticket_status(req, audit=audit)
                            polls.append(answer)
                            self.assertEqual((state["storno_clicks"], state["confirm_clicks"]), (0, 0))
                            return answer

                        first.query_ticket_status = poll
                        return replace(res, evidence=DualProofCancellationEvidence(cancellation_proof=cp))

                    first.cancel_leg_online = initial
                    engine, store, journal, _, _, ledger = _setup_live_engine(tmp, fortuna=first, nike=second)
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
                    finally:
                        store.close()
                        journal.close()
                        ledger.close()
