"""Offline dispatch and transport boundaries; no broker, socket or worker is started."""
import errno
import socket
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from surebet.execution import pilot_exec_bridge as bridge
from surebet.execution.pilot_session_keeper import PilotSessionKeeper
from surebet.execution.tests_r38_receipts import dispatch_row


class TestDispatchOnce(unittest.TestCase):
    def setUp(self):
        now = 1797418800.0
        self.batch = [dispatch_row(now)]
        # Match PilotEngine's default: Mock would invent a keeper with an indeterminate veto.
        self.engine = Mock(session_keeper=None)
        self.hours = {"enabled": True, "in_window": True}
        self.engine.get_status.return_value = {"mode": "dry_run", "active_hours": self.hours}
        self.dispatcher = bridge.PilotArbDispatcher(self.engine, clock=lambda: now)

    def test_internal_type_error_after_effect_is_not_replayed(self):
        entered = []

        def execute(opp, *, now_ts, expected_mode, dispatch_claim, record_active_hours_skip=True):
            entered.append(opp.opportunity_id)
            raise TypeError("after entry")

        self.engine.execute_opportunity.side_effect = execute
        with self.assertRaisesRegex(TypeError, "after entry"):
            self.dispatcher.process_batch(self.batch)
        self.assertEqual(len(entered), 1)
        self.engine.execute_opportunity.assert_called_once()

    def test_active_once(self):
        result = SimpleNamespace(allowed=True, mode="DRY_RUN", attempt_id="fake",
                                 status=SimpleNamespace(value="ABORTED"), reason="offline")
        self.engine.execute_opportunity.return_value = result
        self.assertIs(self.dispatcher.process_batch(self.batch), result)
        self.engine.execute_opportunity.assert_called_once()
        self.assertIs(self.engine.execute_opportunity.call_args.kwargs["record_active_hours_skip"], False)
        self.engine.record_skip.assert_not_called()

    def test_indeterminate_access_stops_before_entry(self):
        # The keeper has a definite answer for the first leg only.
        stops = {self.batch[0]["legs"][0]["bookmaker"]: False}
        self.engine.session_keeper = PilotSessionKeeper(self.engine.store, object(), access_stopped=stops.get)
        self.assertIsNone(self.dispatcher.process_batch(self.batch))
        self.engine.execute_opportunity.assert_not_called()
        self.engine.record_skip.assert_called_once()
        self.assertEqual(self.engine.record_skip.call_args.kwargs["reason_code"], "access_stop")

    def test_outside_hours_skips_before_entry(self):
        self.hours["in_window"] = False
        self.assertIsNone(self.dispatcher.process_batch(self.batch))
        self.engine.execute_opportunity.assert_not_called()
        self.engine.record_skip.assert_called_once()
        self.assertEqual(self.engine.record_skip.call_args.kwargs["reason_code"], "outside_active_hours")


class TestTransportOnce(unittest.TestCase):
    def setUp(self):
        self.sock = MagicMock()
        self.sock.__enter__.return_value = self.sock
        self.sock.recv.side_effect = [b'{"ok":', b'true}\n']
        self.factory = self.enterContext(patch.object(bridge.socket, "socket", return_value=self.sock))
        self.client = bridge.UnixSocketExecClient("unused.sock")

    def request(self):
        return self.client.prepare_parallel("offline", {})

    def check_calls(self, sends=1):
        self.assertEqual(self.factory.call_count, 1)
        self.assertEqual(self.sock.connect.call_count, 1)
        self.assertEqual(self.sock.sendall.call_count, sends)

    def test_refused_before_send_defers(self):
        self.sock.connect.side_effect = ConnectionRefusedError(errno.ECONNREFUSED, "refused")
        with self.assertRaises(bridge.PilotDeferError) as caught:
            self.request()
        self.assertEqual(caught.exception.code, "exec_broker_unavailable")
        self.check_calls(sends=0)

    def test_possible_delivery_never_defers_or_retries(self):
        for phase in ("sendall", "recv", "__exit__"):
            with self.subTest(phase=phase):
                self.factory.reset_mock()
                self.sock.recv.side_effect = [b'{"ok":true}\n']
                # sendall cannot tell the caller how much reached the peer before EPIPE.
                code = errno.EPIPE if phase == "sendall" else errno.ECONNRESET
                failed = getattr(self.sock, phase)
                failed.side_effect = OSError(code, "private-marker")
                try:
                    with self.assertRaises(bridge.PilotUnavailableError) as caught:
                        self.request()
                finally:
                    failed.side_effect = None
                self.assertEqual(failed.call_count, 1)
                self.assertEqual(caught.exception.code, "exec_broker_delivery_uncertain")
                self.assertNotIn("private-marker", caught.exception.detail)
                self.check_calls()

    def test_timeout_and_bad_responses_remain_terminal(self):
        for reply, code in ((socket.timeout(), "exec_broker_timeout"),
                            (b"", "exec_broker_empty_reply"),
                            (b"{bad\n", "exec_broker_invalid_json")):
            with self.subTest(code=code):
                self.factory.reset_mock()
                self.sock.recv.side_effect = [reply]
                with self.assertRaises(bridge.PilotUnavailableError) as caught:
                    self.request()
                self.assertEqual(caught.exception.code, code)
                self.check_calls()

    def test_fragmented_success(self):
        self.assertEqual(self.request(), {"ok": True})
        self.check_calls()
