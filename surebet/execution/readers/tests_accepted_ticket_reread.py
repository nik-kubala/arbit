"""Offline tests for post-accept provider_receipt/v1 history re-read verification.

Synthetic evidence only. Zero browser, network, account, or production state.
Audience: operator and diagnostic telemetry verification.
"""
from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import FrozenInstanceError, replace
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from ..adapter import (
    DualProofCancellationEvidence,
    LegRole,
    ProviderOutcomeProof,
    TicketStatus,
    TicketStatusRequest,
    TicketStatusResult,
)
from ..adapters.base import AnomalyCode, SessionHealthResult, SessionHealthStatus, TicketQueryResult
from ..adapters.provider_receipts import (
    ProviderReceipt,
    ReceiptError,
    bind_accepted_history_receipt,
    proof_receipt,
    proof_wire,
    provider_proof,
)
from ..adapters.submit_trace import PressDeadline
from ..pilot_contracts import (
    PilotAnomalyCode,
    PilotSubmitRequest,
    PilotSubmitResult,
    PilotSubmitStatus,
    PilotTicketStatusResult,
)
from ..state_machine import (
    CancellationProof,
    Leg1ReceiptProof,
    SubmissionProof,
)
from .accepted_ticket_reread import (
    AcceptedTicketRereadRequest,
    AcceptedTicketRereadResult,
    REREAD_REASON_CODES,
    RereadStatus,
    verify_accepted_ticket_reread,
    verify_ticket_status_reread,
)
from .historical_receipts import HistoryCheck


def _accepted_case(leg: int = 1, *, capped: bool = False, storno_activated: bool | None = None):
    book, role, outcome = (
        ("FortunaSK", LegRole.LEG1, "over") if leg == 1 else ("NikeSK", LegRole.LEG2, "under")
    )
    req_cents = 500
    acc_cents = 300 if capped else 500
    if storno_activated is None:
        storno_activated = True if leg == 1 else None
    deadline = 1090.0 if (leg == 1 or storno_activated is True) else None
    request = PilotSubmitRequest(
        "attempt-1",
        "exec-1",
        f"exec-1:LEG{leg}",
        f"cmd-submit-{leg}",
        role,
        book,
        req_cents,
        Decimal("2.10"),
        1000.0,
        fixture="fix-secret-1",
        market_id="mkt-secret-1",
        selection_id="sel-secret-1",
        outcome=outcome,
    )
    orig_row = dict(
        schema="provider_receipt/v1",
        bookmaker=book,
        leg=leg,
        fixture="fix-secret-1",
        market_id="mkt-secret-1",
        selection_id="sel-secret-1",
        outcome=outcome,
        intent_id=f"exec-1:LEG{leg}",
        status="accepted",
        proof_ref="orig-proof-secret",
        provider_at=1003.0,
        observed_at=1004.0,
        ticket_id="TKT-SECRET-001",
        accepted_cents=acc_cents,
        accepted_odds="2.100",
        accepted_at=1002.0,
        storno_activated=storno_activated,
        ticket_storno_deadline_at=deadline,
    )
    orig_receipt = ProviderReceipt(**orig_row)
    orig_proof = provider_proof(orig_receipt)
    accepted_result = PilotSubmitResult(
        PilotSubmitStatus.CAPPED if capped else PilotSubmitStatus.ACCEPTED,
        book,
        1004.0,
        ticket_id="TKT-SECRET-001",
        accepted_cents=acc_cents,
        accepted_odds=Decimal("2.10"),
        accepted_at=1002.0,
        storno_activated=storno_activated,
        ticket_storno_deadline_at=deadline,
        fixture="fix-secret-1",
        market_id="mkt-secret-1",
        selection_id="sel-secret-1",
        outcome=outcome,
        intent_id=f"exec-1:LEG{leg}",
        provider_proof=orig_proof,
        pressed_at=1001.0,
    )
    hist_row = dict(
        orig_row,
        proof_ref="hist-proof-secret",
        provider_at=1006.0,
        observed_at=1007.0,
    )
    press_deadline = (
        PressDeadline(1, None, None, 1020.0, 1000.0)
        if leg == 1
        else PressDeadline(2, 1080.0, 1070.0, 1070.0, 1000.0)
    )
    reread_req = AcceptedTicketRereadRequest(
        request=request,
        accepted_result=accepted_result,
        press_times=(1001.0,),
        original_received_at=1005.0,
        queried_at=1006.0,
        original_receipt=None,
        press_deadline=press_deadline,
        deadline_at=1050.0,
    )
    return orig_row, hist_row, reread_req


def _status_envelope(hist_row: dict, kind: str = "pilot", *, capped: bool = False):
    receipt = ProviderReceipt(**hist_row)
    proof = provider_proof(receipt)
    status = TicketStatus.CAPPED if capped else TicketStatus.CONFIRMED
    if kind == "pilot":
        return PilotTicketStatusResult(
            status=status,
            bookmaker=hist_row["bookmaker"],
            observed_at=hist_row["observed_at"],
            ticket_id=hist_row["ticket_id"],
            accepted_cents=hist_row["accepted_cents"],
            accepted_odds=Decimal(hist_row["accepted_odds"]),
            accepted_at=hist_row["accepted_at"],
            provider_proof=proof,
        )
    if kind == "query":
        return TicketQueryResult(
            status=status,
            bookmaker=hist_row["bookmaker"],
            ticket_id=hist_row["ticket_id"],
            observed_at=hist_row["observed_at"],
            accepted_stake_cents=hist_row["accepted_cents"],
            accepted_odds=Decimal(hist_row["accepted_odds"]),
            accepted_at=hist_row["accepted_at"],
            provider_proof=proof,
        )
    if kind == "core":
        return TicketStatusResult(
            status=status,
            bookmaker=hist_row["bookmaker"],
            observed_at=hist_row["observed_at"],
            ticket_id=hist_row["ticket_id"],
            accepted_cents=hist_row["accepted_cents"],
            accepted_odds=Decimal(hist_row["accepted_odds"]),
            accepted_at=hist_row["accepted_at"],
            provider_proof=proof,
        )
    if kind == "wire":
        return {
            "bookmaker": hist_row["bookmaker"],
            "ticket_id": hist_row["ticket_id"],
            "status": status.value,
            "observed_at": hist_row["observed_at"],
            "accepted_stake_cents": hist_row["accepted_cents"],
            "accepted_odds": hist_row["accepted_odds"],
            "accepted_at": hist_row["accepted_at"],
            "provider_proof": proof_wire(proof),
            "anomaly_code": "NONE",
            "reason": "",
            "dual_proof_confirmed": False,
            "balance_delta_only": False,
            "evidence": None,
        }
    raise AssertionError(kind)


class AcceptedTicketRereadTests(unittest.TestCase):
    def assertHalt(self, result: AcceptedTicketRereadResult, expected_code: str | None = None):
        self.assertIsInstance(result, AcceptedTicketRereadResult)
        self.assertIs(result.status, RereadStatus.UNCERTAIN_HALT)
        self.assertIs(result.halt_required, True)
        self.assertIs(result.confirmed, False)
        self.assertIs(result.second_submit_attempted, False)
        self.assertIsNone(result.history_receipt)
        self.assertIsNone(result.provider_proof)
        self.assertIn(result.reason_code, REREAD_REASON_CODES)
        if expected_code is not None:
            self.assertEqual(result.reason_code, expected_code)
        with self.assertRaises(TypeError):
            bool(result)
        with self.assertRaises(TypeError):
            bool(result.status)

    def test_valid_accepted_and_capped_rereads_leg1_and_leg2(self):
        for leg in (1, 2):
            for capped in (False, True):
                storno_opts = (True,) if leg == 1 else (None, False, True)
                for storno_act in storno_opts:
                    orig_row, hist_row, req = _accepted_case(
                        leg, capped=capped, storno_activated=storno_act
                    )
                    for wire in (
                        json.dumps([hist_row]),
                        [hist_row],
                        [ProviderReceipt(**hist_row)],
                    ):
                        with self.subTest(leg=leg, capped=capped, storno_act=storno_act, kind=type(wire).__name__):
                            res = verify_accepted_ticket_reread(req, history_receipts=wire, received_at=1008.0)
                            self.assertIs(res.status, RereadStatus.CONFIRMED)
                            self.assertIs(res.halt_required, False)
                            self.assertIs(res.confirmed, True)
                            self.assertEqual(res.reason_code, "history_reread_confirmed")
                            self.assertIs(res.second_submit_attempted, False)
                            self.assertEqual(res.bookmaker, hist_row["bookmaker"])
                            self.assertEqual(res.leg, leg)
                            self.assertEqual(res.observed_at, 1007.0)
                            self.assertEqual(res.received_at, 1008.0)
                            self.assertEqual(res.history_receipt, ProviderReceipt(**hist_row))
                            expected_cls = Leg1ReceiptProof if leg == 1 else SubmissionProof
                            self.assertIsInstance(res.provider_proof, expected_cls)
                            self.assertEqual(proof_receipt(proof_wire(res.provider_proof)), res.history_receipt)
                            with self.assertRaises(TypeError):
                                bool(res)
                            with self.assertRaises(TypeError):
                                bool(res.status)

                    # Also with explicit matching original_receipt raw JSON
                    req_with_orig = replace(req, original_receipt=json.dumps([orig_row]))
                    res_orig = verify_accepted_ticket_reread(
                        req_with_orig, history_receipts=json.dumps([hist_row]), received_at=1008.0
                    )
                    self.assertIs(res_orig.status, RereadStatus.CONFIRMED)
                    # Direct helper parity
                    bound = bind_accepted_history_receipt(
                        json.dumps([hist_row]),
                        request=req.request,
                        accepted_result=req.accepted_result,
                        press_times=req.press_times,
                        original_received_at=req.original_received_at,
                        queried_at=req.queried_at,
                        received_at=1008.0,
                        original_receipt=json.dumps([orig_row]),
                        press_deadline=req.press_deadline,
                        deadline_at=req.deadline_at,
                    )
                    self.assertEqual(bound, res_orig.history_receipt)

    def test_missing_empty_ambiguous_and_malformed_history_halt(self):
        _, hist_row, req = _accepted_case(1)
        for missing in (None, "", "[]", [], ()):
            with self.subTest(missing=missing):
                self.assertHalt(
                    verify_accepted_ticket_reread(req, history_receipts=missing, received_at=1008.0),
                    "history_receipt_missing",
                )
        for ambiguous in (
            [hist_row, hist_row],
            [hist_row, dict(hist_row, proof_ref="other")],
            [hist_row, {}],
            json.dumps([hist_row, hist_row]),
        ):
            with self.subTest(ambiguous=type(ambiguous).__name__):
                self.assertHalt(
                    verify_accepted_ticket_reread(req, history_receipts=ambiguous, received_at=1008.0),
                    "receipt_ambiguous",
                )
        hist_json = json.dumps([hist_row])
        historical_detail = dict(
            schema="historical_ticket/v1",
            status="accepted",
            leg=1,
            bookmaker="FortunaSK",
            account_ref="a" * 64,
            read_ref="detail-1",
            proof_ref="orig-proof-secret",
            ticket_id=hist_row["ticket_id"],
            intent_id=hist_row["intent_id"],
            fixture=hist_row["fixture"],
            market_id=hist_row["market_id"],
            selection_id=hist_row["selection_id"],
            outcome=hist_row["outcome"],
            accepted_cents=hist_row["accepted_cents"],
            accepted_odds=hist_row["accepted_odds"],
            currency="EUR",
            accepted_at=hist_row["accepted_at"],
            observed_at=1007.0,
        )
        malformed_cases = (
            hist_row,
            json.dumps(hist_row),
            "not-json",
            "[" + " " * 65536 + "]",
            hist_json.replace('"leg": 1', '"leg": 2, "leg": 1'),
            hist_json.replace("1002.0", "1002.00000000000000001"),
            hist_json.replace("1006.0", "NaN"),
            hist_json.replace("1007.0", "Infinity"),
            json.dumps([hist_row | {"accepted_stake_cents": 500}]),
            json.dumps([hist_row | {"storno_deadline_at": 1090.0}]),
            json.dumps([hist_row | {"receipt_binding_verified": True}]),
            json.dumps([hist_row | {"history_reread_verified": True}]),
            json.dumps([{k: v for k, v in hist_row.items() if k != "proof_ref"}]),
            json.dumps([historical_detail]),
            HistoryCheck.HISTORICAL_MATCH,
        )
        for bad in malformed_cases:
            with self.subTest(bad_type=type(bad).__name__, preview=str(bad)[:40]):
                self.assertHalt(
                    verify_accepted_ticket_reread(req, history_receipts=bad, received_at=1008.0),
                    "schema_invalid",
                )

    def test_identity_scope_and_terms_mismatches_halt(self):
        _, hist_row, req = _accepted_case(1)
        for field_name, bad_val in (
            ("bookmaker", "NikeSK"),
            ("bookmaker", "Stake"),
            ("bookmaker", "Tipos"),
            ("bookmaker", "Synottip"),
            ("leg", 2),
            ("fixture", "other-fix"),
            ("market_id", "other-mkt"),
            ("selection_id", "other-sel"),
            ("outcome", "under"),
            ("intent_id", "exec-1:LEG2"),
        ):
            with self.subTest(identity=field_name, val=bad_val):
                self.assertHalt(
                    verify_accepted_ticket_reread(
                        req, history_receipts=json.dumps([hist_row | {field_name: bad_val}]), received_at=1008.0
                    ),
                    "receipt_unbound",
                )

        # Status rejection or non-accepted statuses
        rejected_row = dict(
            hist_row,
            status="rejected",
            ticket_id=None,
            accepted_cents=None,
            accepted_odds=None,
            accepted_at=None,
            storno_activated=None,
            ticket_storno_deadline_at=None,
        )
        self.assertHalt(
            verify_accepted_ticket_reread(req, history_receipts=json.dumps([rejected_row]), received_at=1008.0),
            "history_receipt_mismatch",
        )
        for bad_status in ("open", "settled", "cancelled", "unknown"):
            self.assertHalt(
                verify_accepted_ticket_reread(
                    req, history_receipts=json.dumps([hist_row | {"status": bad_status}]), received_at=1008.0
                ),
                "schema_invalid",
            )

        # Terms mismatch (including trailing zero mismatch and deadline shortening/extension)
        for field_name, bad_val in (
            ("ticket_id", "TKT-OTHER-999"),
            ("accepted_cents", 499),
            ("accepted_cents", 501),
            ("accepted_odds", "2.10"),
            ("accepted_odds", "2.110"),
            ("accepted_at", 1002.5),
            ("ticket_storno_deadline_at", 1080.0),
            ("ticket_storno_deadline_at", 1120.0),
        ):
            with self.subTest(term=field_name, val=bad_val):
                self.assertHalt(
                    verify_accepted_ticket_reread(
                        req, history_receipts=json.dumps([hist_row | {field_name: bad_val}]), received_at=1008.0
                    ),
                    "history_receipt_mismatch",
                )
        for bad_schema_val in (("accepted_cents", 500.0), ("accepted_cents", True), ("storno_activated", False)):
            k, v = bad_schema_val
            self.assertHalt(
                verify_accepted_ticket_reread(
                    req, history_receipts=json.dumps([hist_row | {k: v}]), received_at=1008.0
                ),
                "receipt_terms_invalid",
            )

        # Leg 1 protection expired by received_at (with deadline_at unset so protection check triggers)
        self.assertHalt(
            verify_accepted_ticket_reread(
                replace(req, deadline_at=None),
                history_receipts=json.dumps([hist_row]),
                received_at=1090.0,
            ),
            "receipt_terms_invalid",
        )
        # Original external overfill rejected
        orig_over, hist_over, req_over = _accepted_case(1)
        orig_over = dict(orig_over, accepted_cents=501)
        over_res = replace(
            req_over.accepted_result,
            accepted_cents=501,
            provider_proof=provider_proof(ProviderReceipt(**orig_over)),
        )
        req_over = replace(req_over, accepted_result=over_res, original_receipt=json.dumps([orig_over]))
        self.assertHalt(
            verify_accepted_ticket_reread(
                req_over, history_receipts=json.dumps([hist_over | {"accepted_cents": 501}]), received_at=1008.0
            ),
            "receipt_terms_invalid",
        )

    def test_anti_replay_and_monotonic_timestamps(self):
        _, hist_row, req = _accepted_case(1)
        # Replayed proof_ref
        self.assertHalt(
            verify_accepted_ticket_reread(
                req, history_receipts=json.dumps([hist_row | {"proof_ref": "orig-proof-secret"}]), received_at=1008.0
            ),
            "history_receipt_not_fresh",
        )
        # Monotonic clock violations
        bad_time_cases = (
            (replace(req, queried_at=1004.9), hist_row, 1008.0),
            (req, hist_row, 1005.5),
            (req, hist_row | {"observed_at": 1005.9}, 1008.0),
            (req, hist_row | {"observed_at": 1008.1}, 1008.0),
            (req, hist_row | {"provider_at": 1002.9}, 1008.0),
            (req, hist_row | {"provider_at": 1007.1}, 1008.0),
            (replace(req, deadline_at=1008.0), hist_row, 1008.0),
            (replace(req, original_received_at=1015.0, queried_at=1016.0), hist_row | {"observed_at": 1017.0}, 1018.0),
            (req, hist_row, True),
            (req, hist_row, float("nan")),
            (req, hist_row, float("inf")),
            (req, hist_row, -1.0),
            (req, hist_row, 10 ** 400),
            (replace(req, deadline_at=float("nan")), hist_row, 1008.0),
        )
        for bad_req, bad_hist, rec_at in bad_time_cases:
            with self.subTest(queried=bad_req.queried_at, rec=rec_at, prov=bad_hist["provider_at"]):
                self.assertHalt(
                    verify_accepted_ticket_reread(bad_req, history_receipts=json.dumps([bad_hist]), received_at=rec_at),
                    "receipt_time_invalid",
                )

    def test_single_press_and_original_acceptance_invariants(self):
        orig_row, hist_row, req = _accepted_case(1)
        for bad_press in ((), (1001.0, 1002.0), (1001.0, 1001.0), None, 1):
            with self.subTest(press=bad_press):
                self.assertHalt(
                    verify_accepted_ticket_reread(
                        replace(req, press_times=bad_press),
                        history_receipts=json.dumps([hist_row]),
                        received_at=1008.0,
                    ),
                    "receipt_press_count",
                )
        self.assertHalt(
            verify_accepted_ticket_reread(
                replace(req, accepted_result=replace(req.accepted_result, pressed_at=1001.5)),
                history_receipts=json.dumps([hist_row]),
                received_at=1008.0,
            ),
            "receipt_press_count",
        )
        # Wrong press_deadline leg or out-of-window pressed_at
        self.assertHalt(
            verify_accepted_ticket_reread(
                replace(req, press_deadline=PressDeadline(2, 1080.0, 1070.0, 1070.0, 1000.0)),
                history_receipts=json.dumps([hist_row]),
                received_at=1008.0,
            ),
            "receipt_unbound",
        )
        self.assertHalt(
            verify_accepted_ticket_reread(
                replace(req, press_deadline=PressDeadline(1, None, None, 1001.0, 1000.0)),
                history_receipts=json.dumps([hist_row]),
                received_at=1008.0,
            ),
            "receipt_time_invalid",
        )
        self.assertHalt(
            verify_accepted_ticket_reread(
                replace(req, press_deadline=PressDeadline(1, None, None, 1020.0, 1001.5)),
                history_receipts=json.dumps([hist_row]),
                received_at=1008.0,
            ),
            "receipt_time_invalid",
        )
        # Invalid original accepted_result states
        other_proof = provider_proof(ProviderReceipt(**dict(orig_row, proof_ref="tampered")))
        for bad_res in (
            replace(req.accepted_result, status=PilotSubmitStatus.UNCERTAIN, anomaly_code=PilotAnomalyCode.UNCERTAIN),
            replace(req.accepted_result, status=PilotSubmitStatus.REJECTED, ticket_id=None,
                    accepted_cents=None, accepted_odds=None, accepted_at=None,
                    storno_activated=None, ticket_storno_deadline_at=None),
            replace(req.accepted_result, pending_delivery={"ticket_id": "TKT-SECRET-001"}),
            replace(req.accepted_result, missing_receipt_bookmaker=True),
            replace(req.accepted_result, anomaly_code=PilotAnomalyCode.UNCERTAIN),
            replace(req.accepted_result, provider_proof=None),
        ):
            with self.subTest(bad_res_status=bad_res.status, anom=bad_res.anomaly_code):
                self.assertHalt(
                    verify_accepted_ticket_reread(
                        replace(req, accepted_result=bad_res),
                        history_receipts=json.dumps([hist_row]),
                        received_at=1008.0,
                    ),
                    "receipt_unbound",
                )
        self.assertHalt(
            verify_accepted_ticket_reread(
                replace(req, original_receipt=json.dumps([orig_row]),
                        accepted_result=replace(req.accepted_result, provider_proof=other_proof)),
                history_receipts=json.dumps([hist_row]),
                received_at=1008.0,
            ),
            "receipt_unbound",
        )

    def test_verify_ticket_status_reread_envelopes(self):
        for leg in (1, 2):
            for capped in (False, True):
                _, hist_row, req = _accepted_case(leg, capped=capped)
                for kind in ("pilot", "query", "core", "wire"):
                    env = _status_envelope(hist_row, kind, capped=capped)
                    with self.subTest(leg=leg, capped=capped, kind=kind):
                        res = verify_ticket_status_reread(req, status_result=env, received_at=1008.0)
                        self.assertIs(res.status, RereadStatus.CONFIRMED)
                        self.assertIs(res.halt_required, False)
                        self.assertEqual(res.history_receipt, ProviderReceipt(**hist_row))

        _, hist_row, req = _accepted_case(1, capped=False)
        good_pilot = _status_envelope(hist_row, "pilot")
        good_query = _status_envelope(hist_row, "query")
        good_wire = _status_envelope(hist_row, "wire")
        cancel_ev = DualProofCancellationEvidence(
            cancellation_proof=CancellationProof(
                ticket_id=hist_row["ticket_id"],
                bookmaker="FortunaSK",
                cancellation_ref="canc-1",
                cancelled_at=1006.5,
                evidence_type="provider_cancellation_receipt",
            )
        )
        generic_proof = ProviderOutcomeProof(
            bookmaker="FortunaSK", proof_ref="generic", observed_at=1007.0, ticket_id=hist_row["ticket_id"]
        )
        bad_health = SessionHealthResult(
            bookmaker="FortunaSK",
            status=SessionHealthStatus.LOGGED_OUT,
            logged_in=False,
            healthy=False,
            checked_at=1007.0,
            detail="logged_out",
            anomaly_code=AnomalyCode.LOGGED_OUT,
        )
        for name, bad_env in (
            ("none", None),
            ("namespace", SimpleNamespace(
                status=good_pilot.status,
                bookmaker=good_pilot.bookmaker,
                observed_at=good_pilot.observed_at,
                ticket_id=good_pilot.ticket_id,
                accepted_cents=good_pilot.accepted_cents,
                accepted_odds=good_pilot.accepted_odds,
                accepted_at=good_pilot.accepted_at,
                provider_proof=good_pilot.provider_proof,
                dual_proof=None,
                anomaly_code=PilotAnomalyCode.NONE,
                reason="",
                metadata={},
            )),
            ("missing_proof", replace(good_pilot, provider_proof=None)),
            ("generic_proof", replace(good_pilot, provider_proof=generic_proof)),
            ("capped_mismatch", _status_envelope(hist_row, "pilot", capped=True)),
            ("pending", replace(good_pilot, status=TicketStatus.PENDING)),
            ("unknown", replace(good_pilot, status=TicketStatus.UNKNOWN)),
            ("rejected", replace(good_pilot, status=TicketStatus.REJECTED)),
            ("cancelled", replace(good_pilot, status=TicketStatus.CANCELLED)),
            ("anomaly", replace(good_pilot, anomaly_code=PilotAnomalyCode.UNCERTAIN)),
            ("dual_proof", replace(good_pilot, dual_proof=cancel_ev)),
            ("nonempty_meta", replace(good_pilot, metadata={"x": 1})),
            ("bad_ticket", replace(good_pilot, ticket_id="other")),
            ("bad_cents", replace(good_pilot, accepted_cents=499)),
            ("bad_odds", replace(good_pilot, accepted_odds=Decimal("2.11"))),
            ("bad_accepted_at", replace(good_pilot, accepted_at=1002.5)),
            ("bad_observed_at", replace(good_pilot, observed_at=1007.5)),
            ("bad_bookmaker", replace(good_pilot, bookmaker="NikeSK")),
            ("query_balance_delta_only", replace(good_query, balance_delta_only=True)),
            ("query_balance_delta_cents", replace(good_query, balance_delta_cents=500)),
            ("query_dual_confirmed", replace(good_query, dual_proof_confirmed=True)),
            ("query_unhealthy", replace(good_query, session_health=bad_health)),
            ("wire_dual_proof", good_wire | {"dual_proof_confirmed": True}),
            ("wire_balance_delta", good_wire | {"balance_delta_only": True}),
            ("wire_extra_key", good_wire | {"extra": True}),
        ):
            with self.subTest(bad_env=name):
                self.assertHalt(verify_ticket_status_reread(req, status_result=bad_env, received_at=1008.0))

    def test_result_invariants_redaction_and_to_ticket_status_request(self):
        _, hist_row, req = _accepted_case(1)
        receipt = ProviderReceipt(**hist_row)
        proof = provider_proof(receipt)
        # Valid confirmed result invariants
        with self.assertRaises(ValueError):
            AcceptedTicketRereadResult(
                status=RereadStatus.CONFIRMED, halt_required=True, reason_code="history_reread_confirmed",
                bookmaker="FortunaSK", leg=1, observed_at=1007.0, received_at=1008.0,
                history_receipt=receipt, provider_proof=proof,
            )
        with self.assertRaises(ValueError):
            AcceptedTicketRereadResult(
                status=RereadStatus.CONFIRMED, halt_required=False, reason_code="history_reread_confirmed",
                bookmaker="FortunaSK", leg=1, observed_at=1007.0, received_at=1008.0,
                history_receipt=receipt, provider_proof=proof, second_submit_attempted=True,
            )
        with self.assertRaises(ValueError):
            AcceptedTicketRereadResult(
                status=RereadStatus.CONFIRMED, halt_required=False, reason_code="receipt_unbound",
                bookmaker="FortunaSK", leg=1, observed_at=1007.0, received_at=1008.0,
                history_receipt=receipt, provider_proof=proof,
            )
        with self.assertRaises(ValueError):
            AcceptedTicketRereadResult(
                status=RereadStatus.UNCERTAIN_HALT, halt_required=False, reason_code="receipt_unbound",
            )
        with self.assertRaises(ValueError):
            AcceptedTicketRereadResult(
                status=RereadStatus.UNCERTAIN_HALT, halt_required=True, reason_code="receipt_unbound",
                history_receipt=receipt,
            )
        with self.assertRaises(ValueError):
            AcceptedTicketRereadResult(
                status=RereadStatus.UNCERTAIN_HALT, halt_required=True, reason_code="not_a_bounded_code",
            )

        # Immutable
        ok = verify_accepted_ticket_reread(req, history_receipts=json.dumps([hist_row]), received_at=1008.0)
        with self.assertRaises(FrozenInstanceError):
            ok.halt_required = True  # type: ignore[misc]

        # Redaction & zero stdout/stderr
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            fail = verify_accepted_ticket_reread(
                req, history_receipts='[{"ticket_id": "TKT-SECRET-001"', received_at=1008.0
            )
            rendered = repr(req) + repr(ok) + repr(fail)
        self.assertEqual(out.getvalue(), "")
        for secret in (
            "TKT-SECRET-001", "exec-1:LEG1", "orig-proof-secret", "hist-proof-secret",
            "fix-secret-1", "mkt-secret-1", "sel-secret-1",
        ):
            self.assertNotIn(secret, rendered)

        # to_ticket_status_request()
        ts_req = req.to_ticket_status_request()
        self.assertIsInstance(ts_req, TicketStatusRequest)
        self.assertIs(ts_req.for_cancellation, False)
        self.assertEqual(ts_req.ticket_id, "TKT-SECRET-001")
        self.assertEqual(ts_req.expected_stake_cents, 500)
        self.assertEqual(ts_req.accepted_at, 1002.0)
        self.assertEqual(ts_req.leg_role, LegRole.LEG1)
        self.assertEqual(ts_req.queried_at, 1006.0)
        bad_req = replace(
            req,
            accepted_result=replace(
                req.accepted_result,
                status=PilotSubmitStatus.REJECTED,
                ticket_id=None,
                accepted_cents=None,
                accepted_odds=None,
                accepted_at=None,
                storno_activated=None,
                ticket_storno_deadline_at=None,
            ),
        )
        with self.assertRaises(ReceiptError) as err:
            bad_req.to_ticket_status_request()
        self.assertEqual(err.exception.reason_code, "receipt_unbound")

    def test_no_network_io(self):
        _, hist_row, req = _accepted_case(1)
        with patch("socket.create_connection", side_effect=AssertionError("network forbidden")), \
             patch("urllib.request.urlopen", side_effect=AssertionError("network forbidden")):
            res = verify_accepted_ticket_reread(req, history_receipts=json.dumps([hist_row]), received_at=1008.0)
            self.assertIs(res.status, RereadStatus.CONFIRMED)


if __name__ == "__main__":
    unittest.main()
