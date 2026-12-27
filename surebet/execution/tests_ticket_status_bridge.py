"""Reconciliation through the execution broker; no submit, cancellation or network."""
import unittest
from unittest.mock import Mock

from .adapter import LegRole, TicketStatus, TicketStatusRequest
from .pilot_exec_bridge import UnixSocketBookmakerAdapter


class TicketStatusBridge(unittest.TestCase):
    def test_query_sends_stake_as_refund_expectation_without_inventing_an_amount(self):
        for expected in (175, None):
            with self.subTest(has_expectation=expected is not None):
                client = Mock()
                client.call.return_value = {"ok": True, "result": {"status": "PENDING"}}
                adapter = UnixSocketBookmakerAdapter("FortunaSK", client)
                request = TicketStatusRequest(
                    execution_id="exec", intent_id="intent", bookmaker="FortunaSK",
                    queried_at=5.0, ticket_id="ticket", leg_role=LegRole.LEG1,
                    for_cancellation=True, expected_stake_cents=expected,
                )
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
