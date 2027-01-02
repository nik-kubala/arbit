"""Synthetic, independently specified history and receipt. No browser or account."""
import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from unittest.mock import patch

from ..adapters.tests_provider_receipts import _case
from ..adapters.provider_receipts import ProviderReceipt, ReceiptError, provider_proof, proof_receipt
from ..adapters import ACTIVE_ADAPTER_CLASSES
from .historical_receipts import HistoryCheck, check_historical_receipt


def _detail(leg=1):
    return dict(schema="historical_ticket/v1", status="settled", leg=leg,
                bookmaker="FortunaSK" if leg == 1 else "NikeSK",
                account_ref="a" * 64, read_ref="detail", proof_ref="proof",
                ticket_id="ticket", intent_id="intent", fixture="event", market_id="total",
                selection_id="pick", outcome="over" if leg == 1 else "under",
                accepted_cents=200, accepted_odds="2.100", currency="EUR",
                accepted_at=1002, observed_at=5000)


class HistoricalReceiptTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, PHASE_B_READONLY_ONLY="1"))

    def check(self, leg=1, *, original=None, history=None, **changes):
        row, context = _case(leg)
        return check_historical_receipt(
            original=json.dumps([row]) if original is None else original,
            history=json.dumps([_detail(leg)]) if history is None else history,
            **({"account_ref": "a" * 64, **context, **changes}),
        )

    def test_exact_accepted_or_settled_after_protection_expired_is_only_history(self):
        for leg in (1, 2):
            for status in ("accepted", "settled"):
                history = json.dumps([dict(_detail(leg), status=status)])
                result = self.check(leg, history=history)
                self.assertIs(result, HistoryCheck.HISTORICAL_MATCH)
                with self.assertRaises(ReceiptError):
                    proof_receipt(result)
                with self.assertRaises(TypeError):
                    bool(result)
        for adapter in ACTIVE_ADAPTER_CLASSES.values():
            self.assertIs(adapter.receipt_binding_verified, False)

    def test_every_field_is_required_and_no_alias_or_cross_account_match(self):
        detail = _detail()
        for key in detail:
            with self.subTest(key=key):
                partial = {k: v for k, v in detail.items() if k != key}
                self.assertIs(self.check(history=json.dumps([partial])), HistoryCheck.UNVERIFIED)
        for key, bad in (
            ("schema", "provider_receipt/v1"), ("bookmaker", "NikeSK"), ("leg", True),
            ("leg", 1.0), ("account_ref", "b" * 64), ("proof_ref", "other"),
            ("intent_id", "other"), ("ticket_id", "ticket-2"), ("market_id", "other"),
            ("fixture", "Event"), ("outcome", "under"), ("selection_id", "pick "),
            ("currency", "USD"), ("accepted_cents", 199), ("accepted_cents", 200.0),
            ("accepted_odds", "2.10"), ("accepted_odds", 2.1), ("accepted_at", 1003),
            ("read_ref", "proof"), ("read_ref", ""), ("read_ref", " bad"),
            ("observed_at", 1005), ("observed_at", True), ("observed_at", float("inf")),
            ("status", "rejected"), ("status", "open"), ("status", "unknown"),
            ("status", "cancelled"), ("balance_delta_only", True), ("receipt_binding_verified", True),
        ):
            with self.subTest(key=key):
                history = json.dumps([detail | {key: bad}])
                self.assertIs(self.check(history=history), HistoryCheck.UNVERIFIED)
        for ref in (None, "", "redacted", "x" * 64):
            history = json.dumps([dict(detail, account_ref=ref)])
            self.assertIs(self.check(history=history, account_ref=ref), HistoryCheck.UNVERIFIED)

    def test_missing_ambiguous_malformed_or_rounded_evidence_never_decides_submission(self):
        for side, row in (("original", _case()[0]), ("history", _detail())):
            wire = json.dumps([row])
            for invalid in ("[]", "{}", [row], "", json.dumps([row, row]),
                            json.dumps([{}, row]), json.dumps([row, {}]),
                            wire.replace('"leg": 1', '"leg": 2, "leg": 1'),
                            wire.replace("1002", "1002.00000000000000001")):
                with self.subTest(side=side):
                    self.assertIs(self.check(**{side: invalid}), HistoryCheck.UNVERIFIED)

    def test_original_must_remain_bound_to_one_delivery_and_its_own_terms(self):
        row, context = _case()
        result = context["result"]
        other = provider_proof(ProviderReceipt(**dict(row, proof_ref="other")))
        for change in (
            dict(press_times=()), dict(press_times=(1001, 1001)), dict(received_at=1015),
            dict(request=replace(context["request"], intent_id="other")),
            dict(result=replace(result, pressed_at=1000)), dict(result=replace(result, provider_proof=other)),
            dict(result=replace(result, pending_delivery={})), dict(result=replace(result, accepted_cents=201)),
            dict(original=json.dumps([dict(row, ticket_storno_deadline_at=1005)])),
        ):
            self.assertIs(self.check(**change), HistoryCheck.UNVERIFIED)
        refusal, ctx = _case(rejected=True)
        self.assertIs(self.check(original=json.dumps([refusal]), **ctx), HistoryCheck.UNVERIFIED)

    def test_journaled_proof_must_validate_even_when_python_equality_would_match(self):
        for leg in (1, 2):
            row, context = _case(leg)
            proof = provider_proof(ProviderReceipt(**row))
            result = replace(context["result"], provider_proof=proof, pressed_at=1001)
            self.assertIs(self.check(leg, result=result), HistoryCheck.HISTORICAL_MATCH)
            malformed = replace(proof, accepted_cents=200.0)
            self.assertIs(self.check(leg, result=replace(result, provider_proof=malformed)),
                          HistoryCheck.UNVERIFIED)

    def test_no_output_and_no_identifiers_in_diagnostic_even_on_failure(self):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            for wire in ('[{"private-marker":', json.dumps([dict(_detail(), ticket_id="private-marker")])):
                result = self.check(history=wire)
                self.assertIs(result, HistoryCheck.UNVERIFIED)
                self.assertNotIn("private-marker", repr(result))
        self.assertEqual(out.getvalue(), "")

    def test_missing_readonly_lock_fails_closed(self):
        with patch.dict(os.environ, PHASE_B_READONLY_ONLY="0"):
            self.assertIs(self.check(), HistoryCheck.OFFLINE_LOCK_REQUIRED)
