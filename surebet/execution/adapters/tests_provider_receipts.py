"""Synthetic provider evidence only. No driver, clock, account or transport."""
import json
import unittest
from dataclasses import FrozenInstanceError, asdict, replace
from decimal import Decimal

from ..adapter import LegRole
from ..pilot_contracts import PilotSubmitRequest, PilotSubmitResult, PilotSubmitStatus
from .provider_receipts import ProviderReceipt, ReceiptError, bind_provider_receipt


def _case(leg=1, rejected=False):
    book, role, outcome = (("FortunaSK", LegRole.LEG1, "over") if leg == 1
                           else ("NikeSK", LegRole.LEG2, "under"))
    request = PilotSubmitRequest("attempt", "exec", "intent", "cmd", role, book, 200,
                                 Decimal("2.10"), 1000, fixture="event", market_id="total",
                                 selection_id="pick", outcome=outcome)
    row = dict(schema="provider_receipt/v1", bookmaker=book, leg=leg, fixture="event",
               market_id="total", selection_id="pick", outcome=outcome, intent_id="intent",
               status="rejected" if rejected else "accepted", proof_ref="proof",
               provider_at=1003, observed_at=1004)
    values = {}
    if not rejected:
        row.update(ticket_id="ticket", accepted_cents=200, accepted_odds="2.100",
                   accepted_at=1002, storno_activated=True if leg == 1 else None,
                   ticket_storno_deadline_at=1050 if leg == 1 else None)
        values = dict(ticket_id="ticket", accepted_cents=200, accepted_odds=Decimal("2.10"),
                      accepted_at=1002, storno_activated=True if leg == 1 else None,
                      ticket_storno_deadline_at=1050 if leg == 1 else None)
    status = PilotSubmitStatus.REJECTED if rejected else PilotSubmitStatus.ACCEPTED
    result = PilotSubmitResult(status, book, 1004, fixture="event", market_id="total",
                               selection_id="pick", outcome=outcome, intent_id="intent", **values)
    return row, dict(request=request, result=result, press_times=(1001,), received_at=1005)


class ProviderReceiptTests(unittest.TestCase):
    def test_receipt_must_match_an_allowed_role_and_actual_intent(self):
        from ..pilot_contracts import LIVE_CAPABILITIES
        for leg in (1, 2):
            row, context = _case(leg)
            for book in (*LIVE_CAPABILITIES, "Stake"):
                with self.subTest(book=book, leg=leg):
                    rows = [dict(row, bookmaker=book)]
                    if book == "Stake" or (leg == 1 and book == "Synottip"):
                        with self.assertRaisesRegex(ReceiptError, "receipt_unbound"):
                            ProviderReceipt(**rows[0])
                    else:
                        bound = dict(context, request=replace(context["request"], bookmaker=book),
                                     result=replace(context["result"], bookmaker=book))
                        self.assertEqual(bind_provider_receipt(rows, **bound).bookmaker, book)
                    if book != row["bookmaker"]:
                        self.denied("receipt_unbound", rows, **context)

    def denied(self, code, rows, **context):
        with self.assertRaises(ReceiptError) as error:
            bind_provider_receipt(rows, **context)
        self.assertEqual(error.exception.reason_code, code)
        self.assertEqual(str(error.exception), code)

    def test_only_the_observed_terms_survive(self):
        for leg in (1, 2):
            for rejected in (False, True):
                row, context = _case(leg, rejected)
                proof = bind_provider_receipt(json.dumps([row]), **context)
                self.assertIsInstance(proof, ProviderReceipt)
                self.assertNotIn("ticket", repr(proof))
                self.assertEqual({k: asdict(proof)[k] for k in row}, row)
                self.assertEqual(bind_provider_receipt([proof], **context), proof)
                with self.assertRaises(FrozenInstanceError):
                    proof.leg = 2
                if rejected:
                    empty = dict(ticket_id=None, accepted_cents=None, accepted_odds=None, accepted_at=None,
                                 storno_activated=None, ticket_storno_deadline_at=None)
                    self.assertEqual(asdict(proof), row | empty)
                    self.assertEqual(bind_provider_receipt([row | empty], **context), proof)

    def test_exactly_one_press_and_one_record_before_filtering(self):
        for leg in (1, 2):
            for rejected in (False, True):
                row, context = _case(leg, rejected)
                other, _ = _case(leg, not rejected)
                for stamps in ((), (1001, 1001), (1001, 1002), None, True, 1):
                    self.denied("receipt_press_count", [row], **(context | dict(press_times=stamps)))
                for rows in ([], [row, row], [other, row], [row, other], [row, {}], [dict(row, intent_id="old"), row]):
                    self.denied("receipt_ambiguous", rows, **context)
                self.denied("receipt_ambiguous", [], **context, direct=False)

    def test_no_inference_from_local_or_legacy_fields(self):
        row, context = _case()
        for key in row:
            with self.subTest(key=key):
                self.denied("schema_invalid", [{k: v for k, v in row.items() if k != key}], **context)
        for extra in ("accepted_stake_cents", "storno_deadline_at", "receipt_binding_verified", "direct"):
            self.denied("schema_invalid", [row | {extra: True}], **context)
        for patch in (dict(schema="provider_receipt/v2"), dict(leg=True), dict(leg=1.0), dict(leg=0),
                      dict(status="ACCEPTED"), dict(status="open"), dict(status="not_found")):
            self.denied("schema_invalid", [row | patch], **context)
        duplicate = json.dumps([row]).replace('"leg": 1', '"leg": 1, "leg": 1')
        for wire in (duplicate, "not json", "{}", row, [None], [context["result"]]):
            self.denied("schema_invalid", wire, **context)
        self.denied("schema_invalid", [row], **context, direct=0)

    def test_typed_input_checks_scope_and_does_not_infer_first_leg_protection(self):
        row, context = _case()
        proof = bind_provider_receipt([row], **context)
        for change in (dict(bookmaker="NikeSK"), dict(leg=2)):
            self.denied("receipt_unbound", [replace(proof, **change)], **context)
        for patch, code in ((dict(bookmaker="Synottip"), "receipt_unbound"),
                            (dict(storno_activated=None, ticket_storno_deadline_at=None), "receipt_terms_invalid"),
                            (dict(storno_activated=False, ticket_storno_deadline_at=None), "receipt_terms_invalid"),
                            (dict(ticket_storno_deadline_at=1004), "receipt_terms_invalid"),
                            (dict(accepted_at=None), "receipt_time_invalid"),
                            (dict(accepted_odds="2.1e0"), "receipt_terms_invalid")):
            with self.subTest(field=next(iter(patch))):
                with self.assertRaises(ReceiptError) as error:
                    replace(proof, **patch)
                self.assertEqual(error.exception.reason_code, code)
        for patch in (dict(request=None), dict(result=None), dict(result=row)):
            self.denied("schema_invalid", [proof], **(context | patch))

    def test_bind_both_decisions_to_every_native_field_and_intent(self):
        for rejected in (False, True):
            row, context = _case(rejected=rejected)
            for key in ("bookmaker", "fixture", "market_id", "selection_id", "outcome", "intent_id", "proof_ref"):
                with self.subTest(key=key):
                    for bad in (None, 42, False, "", " ", " padded ", "line\nbreak"):
                        self.denied("receipt_unbound", [row | {key: bad}], **context)
                    if key == "proof_ref":
                        continue
                    other = "NikeSK" if key == "bookmaker" else "other"
                    self.denied("receipt_unbound", [row | {key: other}], **context)
                    for field in ("request", "result"):
                        altered = replace(context[field], **{key: other})
                        self.denied("receipt_unbound", [row], **(context | {field: altered}))
            for patch in (dict(missing_receipt_bookmaker=True), dict(intent_id=None),
                          dict(status=PilotSubmitStatus.UNCERTAIN)):
                altered = replace(context["result"], **patch)
                self.denied("receipt_unbound", [row], **(context | dict(result=altered)))

    def test_refusal_cannot_hide_any_terms_even_false_or_empty(self):
        for leg in (1, 2):
            row, context = _case(leg, True)
            for key in ("ticket_id", "accepted_cents", "accepted_odds", "accepted_at",
                        "storno_activated", "ticket_storno_deadline_at"):
                for value in ("", 0, False, "ticket", 1002):
                    self.denied("receipt_terms_invalid", [row | {key: value}], **context)
            result = replace(context["result"], storno_activated=False)
            self.denied("receipt_terms_invalid", [row], **(context | dict(result=result)))

    def test_exact_positive_fill_and_consistent_result(self):
        row, context = _case()
        for key, bad in (
            ("ticket_id", [None, "", " ", " ticket", 1, "other"]),
            ("accepted_cents", [None, True, "200", 200.0, 0, -1, 199, 201]),
            ("accepted_odds", [None, True, 2.1, 2, "2.1e0", "+2.1", "2,10", "٢.١", " 2.1", "2.1 ",
                               "NaN", "Infinity", "0", "1.00", "2.100000000000000000001"]),
            ("storno_activated", [None, False, 1, "true"]),
            ("ticket_storno_deadline_at", [None, 1002, 1004, 1005, 1051]),
        ):
            for value in bad:
                with self.subTest(key=key, kind=type(value).__name__):
                    self.denied("receipt_terms_invalid", [row | {key: value}], **context)
        for patch in (dict(ticket_id="other"), dict(accepted_cents=201), dict(accepted_odds=Decimal("2.11")),
                      dict(storno_activated=False), dict(ticket_storno_deadline_at=1051),
                      dict(status=PilotSubmitStatus.CAPPED)):
            result = replace(context["result"], **patch)
            self.denied("receipt_terms_invalid", [row], **(context | dict(result=result)))

    def test_no_repricing_or_truncation_of_actual_exposure(self):
        row, context = _case(2)
        for cents, status in ((199, PilotSubmitStatus.CAPPED), (201, PilotSubmitStatus.ACCEPTED)):
            result = replace(context["result"], accepted_cents=cents, status=status)
            proof = bind_provider_receipt([dict(row, accepted_cents=cents)], **(context | dict(result=result)))
            self.assertEqual(proof.accepted_cents, cents)
        result = replace(context["result"], accepted_odds=Decimal("2.09"))
        self.denied("receipt_terms_invalid", [dict(row, accepted_odds="2.09")], **(context | dict(result=result)))
        self.denied("receipt_terms_invalid", [dict(row, ticket_storno_deadline_at=1050)], **context)

    def test_order_and_strict_direct_window_no_synthetic_times(self):
        invalid = (None, True, 0, -1, "1002", float("inf"), float("nan"), 10 ** 400)
        for rejected in (False, True):
            row, context = _case(2, rejected)
            for bad in invalid:
                for key in (("provider_at", "observed_at") if rejected else ("provider_at", "observed_at", "accepted_at")):
                    self.denied("receipt_time_invalid", [row | {key: bad}], **context)
                for patch in (dict(received_at=bad), dict(press_times=(bad,))):
                    self.denied("receipt_time_invalid", [row], **(context | patch))
            for patch in (dict(press_times=(999,)), dict(press_times=(1004,)), dict(received_at=1003),
                          dict(received_at=1015), dict(result=replace(context["result"], observed_at=1005))):
                self.denied("receipt_time_invalid", [row], **(context | patch))
            for patch in (dict(provider_at=1000), dict(provider_at=1005), dict(observed_at=1002)):
                self.denied("receipt_time_invalid", [row | patch], **context)
            self.assertEqual(bind_provider_receipt([row], **(context | dict(received_at=1014.999))).observed_at, 1004)
            history = bind_provider_receipt([row], **(context | dict(received_at=1020)), direct=False)
            self.assertEqual(history.provider_at, 1003)
        row, context = _case()
        for accepted_at in (1000, 1003.1, 1001.5):
            self.denied("receipt_time_invalid", [dict(row, accepted_at=accepted_at)], **context)
        for bad in (True, float("inf"), float("nan"), "1050"):
            self.denied("receipt_time_invalid", [dict(row, ticket_storno_deadline_at=bad)], **context)
