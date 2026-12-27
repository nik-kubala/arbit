"""Offline regresie: výnimka, telo odpovede ani identita nepatria do logu."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import requests

from . import alerts, notifier, telegram_calc as calc
from .providers.the_odds_api import TheOddsAPI


MARK = "private-marker"


class LogRedaction(unittest.TestCase):
    def assert_clean(self, captured):
        # Pri regresii nevypisuj obsah zachytených záznamov ani traceback.
        self.assertFalse(any(MARK in line for line in captured.output))
        self.assertFalse(any(record.exc_info for record in captured.records))

    def test_notifier_transport_and_refusal(self):
        sender = notifier.TelegramNotifier(MARK, MARK)
        sender.calc_button = False
        denied = Mock(ok=False, status_code=400, text=MARK)
        with patch.object(requests, "post", side_effect=[requests.Timeout(MARK), denied, denied]), \
                patch.object(notifier.time, "sleep"), self.assertLogs(notifier.log, "ERROR") as logs:
            self.assertFalse(sender.send(MARK))
        self.assert_clean(logs)
        self.assertTrue(any("400" in line for line in logs.output))

    def test_calc_poll_and_send(self):
        denied = Mock(ok=False, status_code=403, text=MARK)
        with patch.object(requests, "post", side_effect=requests.ConnectionError(MARK)), \
                patch.object(calc._SESSION, "post", return_value=denied), self.assertLogs(calc.log) as logs:
            self.assertIsNone(calc._api(MARK, "getUpdates"))
            self.assertIs(calc._api(MARK, "sendMessage"), denied)
        self.assert_clean(logs)
        self.assertTrue(any("403" in line for line in logs.output))

    def test_callback_and_unauthorized_verdict(self):
        cb = {"from": {"id": MARK}, "message": {"chat": {"id": MARK}}, "data": MARK}
        with patch.object(calc, "_api"), patch.object(calc, "_tip", return_value=None), \
                patch.object(calc, "_review_parse", return_value=("item", "same")), \
                patch("surebet.review.allowed_chat", return_value=False), self.assertLogs(calc.log) as logs:
            calc.handle_update(MARK, {"callback_query": cb}, background=False)
        self.assert_clean(logs)
        self.assertEqual([r.levelname for r in logs.records], ["WARNING", "INFO"])

    def test_calc_failures_do_not_log_tracebacks_or_paths(self):
        with TemporaryDirectory() as tmp, self.assertLogs(calc.log, "ERROR") as logs:
            calc._atomic(Path(tmp) / MARK / "missing", b"")
            with patch.object(calc, "_current_tip", side_effect=ValueError(MARK)):
                self.assertFalse(calc._edit(MARK, {"mid": MARK}, 1))
            with patch.object(calc, "handle_update", side_effect=RuntimeError(MARK)):
                calc._safe_handle(MARK, {})
            with patch.object(calc, "CLEANUP_FLAG", Path(tmp) / "flag"), \
                    patch.object(calc, "strip_old_buttons", side_effect=RuntimeError(MARK)):
                calc._cleanup_once([], 0)
        self.assert_clean(logs)
        self.assertEqual(len(logs.records), 4)

    def test_alerts_missing_and_failing_target(self):
        target = Mock(chat_id=MARK)
        target.send.side_effect = RuntimeError(MARK)
        with patch.object(alerts, "_targets", side_effect=[[], [target]]), self.assertLogs("surebet.alerts") as logs:
            alerts._deliver(MARK)
            alerts._deliver(MARK)
        self.assert_clean(logs)
        self.assertEqual(len(logs.records), 2)

    def test_odds_api_http_error_keeps_status_only(self):
        api = TheOddsAPI(MARK, ["soccer"])
        denied = requests.Response()
        denied.status_code = 401
        denied.url = MARK
        with patch.object(api.session, "get", return_value=denied), self.assertLogs("surebet.providers.the_odds_api") as logs:
            self.assertEqual(api.fetch(), [])
        self.assert_clean(logs)
        self.assertTrue(any("401" in line for line in logs.output))

    def test_odds_api_no_response_does_not_break_next_sport(self):
        api = TheOddsAPI(MARK, ["soccer", "tennis"])
        empty = Mock(headers={})
        empty.json.return_value = []
        with patch.object(api.session, "get", side_effect=[requests.Timeout(MARK), empty]) as get, \
                self.assertLogs("surebet.providers.the_odds_api", "WARNING") as logs:
            self.assertEqual(api.fetch(), [])
        self.assert_clean(logs)
        self.assertEqual(get.call_count, 2)
