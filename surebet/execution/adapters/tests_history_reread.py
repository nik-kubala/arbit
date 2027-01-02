"""Offline tests for adapter history re-read capability and reread_accepted_ticket_once.

Synthetic drivers and receipts only. Zero real browser navigation, clicks, bets, or network.
Audience: operator and diagnostic telemetry verification.
"""
from __future__ import annotations

import json
import unittest
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from ..adapter import TicketStatus
from ..pilot_contracts import PilotTicketStatusResult
from ..readers.tests_accepted_ticket_reread import _accepted_case
from .base import AnomalyCode, BaseBrowserExecutionAdapter, SessionHealthResult, SessionHealthStatus
from .fortuna import FortunaSKAdapter
from .history_reread import (
    AcceptedTicketRereadResult,
    RereadStatus,
    reread_accepted_ticket_once,
)
from .monacobet import MonacoBetSKAdapter
from .nike import NikeSKAdapter
from .provider_receipts import ProviderReceipt, provider_proof
from .stake import StakeAdapter
from .synottip import SynottipAdapter
from .tests_adapters import _build_fortuna_match_driver, _build_nike_match_driver
from .tipos import TiposAdapter
from .tipsport import TipsportSKAdapter


_ALL_ADAPTER_CLASSES = (
    FortunaSKAdapter,
    NikeSKAdapter,
    TiposAdapter,
    TipsportSKAdapter,
    SynottipAdapter,
    MonacoBetSKAdapter,
    StakeAdapter,
)


class _RecordingAudit:
    def __init__(self) -> None:
        self.steps: list[dict] = []

    def record_step(self, **kwargs):
        self.steps.append(dict(kwargs))
        return len(self.steps)


class AdapterHistoryRereadTests(unittest.TestCase):
    def test_all_adapters_default_both_capabilities_false(self):
        for cls in _ALL_ADAPTER_CLASSES:
            with self.subTest(adapter=cls.__name__):
                self.assertIs(cls.receipt_binding_verified, False)
                self.assertIs(cls.history_reread_verified, False)

    def test_dom_attributes_and_partial_capabilities_fail_closed_with_zero_clicks(self):
        for book, builder, cls in (
            ("FortunaSK", _build_fortuna_match_driver, FortunaSKAdapter),
            ("NikeSK", _build_nike_match_driver, NikeSKAdapter),
        ):
            leg = 1 if book == "FortunaSK" else 2
            _, _, req = _accepted_case(leg)
            driver, state = builder()
            driver.elements["body"][0].attrs["data-receipt-binding-verified"] = "true"
            driver.elements["body"][0].attrs["data-history-reread-verified"] = "true"
            audit = _RecordingAudit()
            adapter = cls(driver, audit=audit, clock=lambda: 1008.0)
            self.assertIs(adapter.receipt_binding_verified, False)
            self.assertIs(adapter.history_reread_verified, False)

            for r_flag, h_flag in ((False, False), (True, False), (False, True)):
                with self.subTest(book=book, receipt=r_flag, history=h_flag):
                    adapter.receipt_binding_verified = r_flag
                    adapter.history_reread_verified = h_flag
                    with patch.object(adapter, "_read_accepted_ticket_history_receipts", side_effect=AssertionError("must not read")), \
                         patch.object(adapter, "submit_leg", side_effect=AssertionError("must not submit")), \
                         patch.object(adapter, "cancel_leg_online", side_effect=AssertionError("must not cancel")):
                        res = adapter.reread_accepted_ticket(req, audit=audit)
                    self.assertIs(res.status, RereadStatus.UNCERTAIN_HALT)
                    self.assertIs(res.halt_required, True)
                    self.assertEqual(res.reason_code, "history_reread_unverified")
                    self.assertIs(res.second_submit_attempted, False)
                    self.assertEqual(state["submit_clicks"], 0)
                    self.assertEqual(state["submit_btn"].click_count, 0)
                    if "pick_btn" in state:
                        self.assertEqual(state["pick_btn"].click_count, 0)

    def test_stake_adapter_always_fails_closed_even_if_flags_patched(self):
        _, _, req = _accepted_case(2)
        adapter = StakeAdapter.__new__(StakeAdapter)
        adapter.receipt_binding_verified = True
        adapter.history_reread_verified = True
        res = adapter.reread_accepted_ticket(req)
        self.assertIs(res.status, RereadStatus.UNCERTAIN_HALT)
        self.assertIs(res.halt_required, True)
        self.assertEqual(res.reason_code, "history_reread_unverified")

    def test_default_read_hook_returns_empty_and_halts_missing(self):
        _, _, req = _accepted_case(1)
        driver, state = _build_fortuna_match_driver()
        adapter = FortunaSKAdapter(driver, clock=lambda: 1008.0)
        adapter.receipt_binding_verified = True
        adapter.history_reread_verified = True
        res = adapter.reread_accepted_ticket(req)
        self.assertIs(res.status, RereadStatus.UNCERTAIN_HALT)
        self.assertIs(res.halt_required, True)
        self.assertEqual(res.reason_code, "history_receipt_missing")
        self.assertEqual(state["submit_clicks"], 0)

    def test_unhealthy_session_and_read_exception_halt_without_secret_leak(self):
        _, _, req = _accepted_case(1)
        driver, state = _build_fortuna_match_driver()
        audit = _RecordingAudit()
        adapter = FortunaSKAdapter(driver, audit=audit, clock=lambda: 1008.0)
        adapter.receipt_binding_verified = True
        adapter.history_reread_verified = True

        bad_health = SessionHealthResult(
            bookmaker="FortunaSK",
            status=SessionHealthStatus.LOGGED_OUT,
            logged_in=False,
            healthy=False,
            checked_at=1007.0,
            detail="logged_out_secret",
            anomaly_code=AnomalyCode.LOGGED_OUT,
        )
        with patch.object(adapter, "check_session_health", return_value=bad_health), \
             patch.object(adapter, "_read_accepted_ticket_history_receipts", side_effect=AssertionError("must not read")):
            res = adapter.reread_accepted_ticket(req, audit=audit)
        self.assertIs(res.status, RereadStatus.UNCERTAIN_HALT)
        self.assertIs(res.halt_required, True)
        self.assertEqual(res.reason_code, "history_read_failed")
        self.assertNotIn("logged_out_secret", repr(res) + repr(audit.steps))

        with patch.object(adapter, "_read_accepted_ticket_history_receipts", side_effect=RuntimeError("SECRET_TOKEN_XYZ")):
            res_exc = adapter.reread_accepted_ticket(req, audit=audit)
        self.assertIs(res_exc.status, RereadStatus.UNCERTAIN_HALT)
        self.assertIs(res_exc.halt_required, True)
        self.assertEqual(res_exc.reason_code, "history_read_failed")
        self.assertNotIn("SECRET_TOKEN_XYZ", repr(res_exc) + repr(audit.steps))
        self.assertEqual(state["submit_clicks"], 0)

    def test_verified_test_adapter_confirms_and_records_codes_only_audit(self):
        _, hist_row, req = _accepted_case(1)
        driver, state = _build_fortuna_match_driver()
        audit = _RecordingAudit()
        adapter = FortunaSKAdapter(driver, audit=audit, clock=lambda: 1008.0)
        adapter.receipt_binding_verified = True
        adapter.history_reread_verified = True
        with patch.object(adapter, "_read_accepted_ticket_history_receipts", return_value=json.dumps([hist_row])), \
             patch("socket.create_connection", side_effect=AssertionError("network forbidden")), \
             patch("urllib.request.urlopen", side_effect=AssertionError("network forbidden")):
            res = adapter.reread_accepted_ticket(req, audit=audit)
        self.assertIs(res.status, RereadStatus.CONFIRMED)
        self.assertIs(res.halt_required, False)
        self.assertIs(res.confirmed, True)
        self.assertEqual(res.reason_code, "history_reread_confirmed")
        self.assertEqual(state["submit_clicks"], 0)
        self.assertEqual(state["pick_btn"].click_count, 0)
        matching = [s for s in audit.steps if s.get("state") == "REREAD_ACCEPTED" and s.get("action") == "read_receipt"]
        self.assertEqual(len(matching), 1)
        for redacted_field in (
            "ticket_id", "dom_snapshot", "element_text", "frame_url",
            "stake_cents", "expected_odds", "observed_odds", "selector",
        ):
            self.assertIsNone(matching[0].get(redacted_field))
        self.assertEqual(
            matching[0].get("meta"),
            {"halt_required": False, "second_submit_attempted": False},
        )
        self.assertNotIn("TKT-SECRET-001", repr(audit.steps))

    def test_reread_once_rechecks_forged_confirmed_and_invalid_request(self):
        _, hist_row, req = _accepted_case(1)
        other_row = dict(hist_row, proof_ref="orig-proof-secret")
        forged_receipt = ProviderReceipt(**other_row)
        forged = AcceptedTicketRereadResult(
            status=RereadStatus.CONFIRMED,
            halt_required=False,
            reason_code="history_reread_confirmed",
            bookmaker="FortunaSK",
            leg=1,
            observed_at=1007.0,
            received_at=1008.0,
            history_receipt=forged_receipt,
            provider_proof=provider_proof(forged_receipt),
        )
        calls = []

        class ForgingAdapter:
            bookmaker = "FortunaSK"
            receipt_binding_verified = True
            history_reread_verified = True

            def reread_accepted_ticket(self, reread_request, *, audit=None):
                calls.append(reread_request)
                return forged

        # Forged CONFIRMED (replayed proof_ref) must be downgraded to UNCERTAIN_HALT
        res = reread_accepted_ticket_once(ForgingAdapter(), req, clock=lambda: 1008.0)
        self.assertEqual(len(calls), 1)
        self.assertIs(res.status, RereadStatus.UNCERTAIN_HALT)
        self.assertIs(res.halt_required, True)
        self.assertEqual(res.reason_code, "history_receipt_not_fresh")

        # Invalid pre-request (2 press times) must not call adapter
        calls.clear()
        bad_req = replace(req, press_times=(1001.0, 1001.5))
        res_bad = reread_accepted_ticket_once(ForgingAdapter(), bad_req, clock=lambda: 1008.0)
        self.assertEqual(calls, [])
        self.assertIs(res_bad.status, RereadStatus.UNCERTAIN_HALT)
        self.assertEqual(res_bad.reason_code, "receipt_press_count")

        # Unverified capability must not call adapter
        class UnverifiedAdapter(ForgingAdapter):
            history_reread_verified = False

        res_unv = reread_accepted_ticket_once(UnverifiedAdapter(), req, clock=lambda: 1008.0)
        self.assertEqual(calls, [])
        self.assertEqual(res_unv.reason_code, "history_reread_unverified")

    def test_reread_once_query_ticket_status_fallback_signatures_and_errors(self):
        _, hist_row, req = _accepted_case(2)
        receipt = ProviderReceipt(**hist_row)
        good_status = PilotTicketStatusResult(
            status=TicketStatus.CONFIRMED,
            bookmaker="NikeSK",
            observed_at=1007.0,
            ticket_id=hist_row["ticket_id"],
            accepted_cents=hist_row["accepted_cents"],
            accepted_odds=Decimal(hist_row["accepted_odds"]),
            accepted_at=hist_row["accepted_at"],
            provider_proof=provider_proof(receipt),
        )
        # PilotBookmakerAdapter signature (request, *, audit=None)
        pilot_calls = []

        class PilotQueryOnly:
            bookmaker = "NikeSK"
            receipt_binding_verified = True
            history_reread_verified = True

            def query_ticket_status(self, request, *, audit=None):
                pilot_calls.append((request, audit))
                return good_status

        marker = object()
        res_pilot = reread_accepted_ticket_once(PilotQueryOnly(), req, clock=lambda: 1008.0, audit=marker)
        self.assertEqual(len(pilot_calls), 1)
        self.assertIs(pilot_calls[0][1], marker)
        self.assertIs(res_pilot.status, RereadStatus.CONFIRMED)

        # CoreExecutionAdapterBridge signature (request) without audit kwarg
        core_calls = []

        class CoreQueryOnly:
            bookmaker = "NikeSK"
            receipt_binding_verified = False
            history_reread_verified = False

            def query_ticket_status(self, request):
                core_calls.append(request)
                return good_status

        # Blocked by default when capability is required
        self.assertEqual(
            reread_accepted_ticket_once(CoreQueryOnly(), req, clock=lambda: 1008.0).reason_code,
            "history_reread_unverified",
        )
        self.assertEqual(core_calls, [])
        # Allowed when engine verified capability via broker metadata
        res_core = reread_accepted_ticket_once(
            CoreQueryOnly(), req, clock=lambda: 1008.0, require_adapter_capability=False
        )
        self.assertEqual(len(core_calls), 1)
        self.assertIs(res_core.status, RereadStatus.CONFIRMED)

        # Exception in query_ticket_status or clock -> history_read_failed
        class FailingQuery(PilotQueryOnly):
            def query_ticket_status(self, request, *, audit=None):
                raise RuntimeError("socket-secret-fail")

        res_exc = reread_accepted_ticket_once(FailingQuery(), req, clock=lambda: 1008.0)
        self.assertIs(res_exc.status, RereadStatus.UNCERTAIN_HALT)
        self.assertEqual(res_exc.reason_code, "history_read_failed")
        self.assertNotIn("socket-secret-fail", repr(res_exc))

        res_clock = reread_accepted_ticket_once(
            PilotQueryOnly(), req, clock=lambda: (_ for _ in ()).throw(RuntimeError("clock-fail"))
        )
        self.assertIs(res_clock.status, RereadStatus.UNCERTAIN_HALT)
        self.assertEqual(res_clock.reason_code, "history_read_failed")

        # Adapter with neither reread_accepted_ticket nor query_ticket_status
        res_none = reread_accepted_ticket_once(
            SimpleNamespace(bookmaker="NikeSK", receipt_binding_verified=True, history_reread_verified=True),
            req,
            clock=lambda: 1008.0,
        )
        self.assertEqual(res_none.reason_code, "history_reread_unverified")

        # Verify BaseBrowserExecutionAdapter exposes reread_accepted_ticket
        self.assertTrue(callable(BaseBrowserExecutionAdapter.reread_accepted_ticket))


if __name__ == "__main__":
    unittest.main()
