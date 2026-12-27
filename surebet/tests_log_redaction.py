"""Offline regresie: výnimka, telo odpovede ani identita nepatria do logu."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import requests

from . import alerts, notifier, telegram_calc as calc
from .providers.the_odds_api import TheOddsAPI


MARK = "private-marker"


def transport_error(category=requests.ConnectionError):
    cause = OSError(f"https://{MARK}/request")
    cause.__context__ = TimeoutError(f"https://{MARK}/request?key={MARK}")
    error = category(MARK)
    error.__cause__ = cause
    return error


def rate_limit(body):
    response = requests.Response()
    response.status_code = 429
    response._content = (body if isinstance(body, str) else json.dumps(body)).encode()
    return response


class LogRedaction(unittest.TestCase):
    def assert_clean(self, captured):
        # Pri regresii nevypisuj obsah zachytených záznamov ani traceback.
        self.assertFalse(any(MARK in line for line in captured.output))
        self.assertFalse(any(record.exc_info for record in captured.records))
        self.assertFalse(any(MARK in repr(record.args) for record in captured.records))

    def test_notifier_transport_and_refusal(self):
        sender = notifier.TelegramNotifier(MARK, MARK)
        sender.calc_button = False
        denied = Mock(ok=False, status_code=400, text=MARK)
        with patch.object(requests, "post", side_effect=[transport_error(requests.Timeout), denied, denied]), \
                patch.object(notifier.time, "sleep"), self.assertLogs(notifier.log, "ERROR") as logs:
            self.assertFalse(sender.send(MARK))
        self.assert_clean(logs)
        self.assertTrue(any("Timeout" in line for line in logs.output))
        self.assertTrue(any("400" in line for line in logs.output))

    def test_notifier_malformed_429_does_not_escape_to_caller(self):
        sender = notifier.TelegramNotifier(MARK, MARK)
        sender.calc_button = False
        accepted = Mock(ok=True)
        accepted.json.return_value = {"result": {"message_id": 17}}
        invalid = (MARK, {"parameters": {"retry_after": MARK}}, [MARK], {"parameters": {"retry_after": -1}})
        for case, body in enumerate(invalid):
            with self.subTest(case=case), patch.object(requests, "post", side_effect=[rate_limit(body), accepted]), \
                    patch.object(notifier.time, "sleep") as sleep, self.assertLogs(notifier.log) as logs:
                self.assertEqual(notifier.send_checked(sender, MARK, lambda: True), 17)
                sleep.assert_called_once_with(3)
                self.assert_clean(logs)
                self.assertTrue(any("HTTP 429" in line for line in logs.output))

    def test_notifier_edit_rechecks_permission_after_429(self):
        sender = notifier.TelegramNotifier(MARK, MARK)
        sender.calc_button = False
        for raw, delay in ((45, 30), ("7", 7)):
            limited = rate_limit({"parameters": {"retry_after": raw}})
            allowed = iter([True, False])
            with self.subTest(delay=delay), patch.object(requests, "post", side_effect=[limited, Mock(ok=True)]), \
                    patch.object(notifier.time, "sleep") as sleep:
                self.assertFalse(notifier.send_checked(sender, MARK, lambda: next(allowed), message_id=17))
                sleep.assert_called_once_with(delay)

    def test_calc_poll_and_send(self):
        denied = Mock(ok=False, status_code=403, text=MARK)
        with patch.object(requests, "post", side_effect=transport_error()), \
                patch.object(calc._SESSION, "post", side_effect=[denied, transport_error()]), \
                self.assertLogs(calc.log) as logs:
            self.assertIsNone(calc._api(MARK, "getUpdates"))
            self.assertIs(calc._api(MARK, "sendMessage"), denied)
            self.assertIsNone(calc._api(MARK, "editMessageText", text=MARK))
        self.assert_clean(logs)
        for method in ("getUpdates", "editMessageText"):
            self.assertTrue(any(method in line and "ConnectionError" in line for line in logs.output))
        self.assertTrue(any("sendMessage" in line and "HTTP 403" in line for line in logs.output))

    def test_calc_edit_handles_malformed_and_capped_429(self):
        tip = {"chat": MARK, "mid": 17, "parts": {}}
        for body, delay in (({"parameters": [MARK]}, 3), ({"parameters": {"retry_after": 45}}, 20)):
            with self.subTest(delay=delay), patch.object(calc, "_current_tip", return_value=True), \
                    patch.object(calc, "render", return_value=MARK), patch.object(calc.time, "sleep") as sleep, \
                    patch.object(calc._SESSION, "post", side_effect=[rate_limit(body), Mock(ok=True)]), \
                    self.assertLogs("surebet") as logs:
                self.assertTrue(calc._edit(MARK, tip, 10))
                sleep.assert_called_once_with(delay)
                self.assert_clean(logs)
                self.assertTrue(any("editMessageText" in line and "HTTP 429" in line for line in logs.output))

    def test_calc_button_cleanup_survives_malformed_429(self):
        with TemporaryDirectory() as tmp, patch.object(calc, "TIPS_FILE", Path(tmp) / "tips"), \
                patch.object(calc, "OLD_V1_TIPS", Path(tmp) / "old"), patch.object(calc, "_TIPS", None), \
                patch.object(calc._SESSION, "post", side_effect=[rate_limit(None), Mock(ok=True)]), \
                patch.object(calc.time, "sleep") as sleep, self.assertLogs("surebet") as logs:
            calc.OLD_V1_TIPS.write_text(json.dumps({f"{MARK}:17": {}}), encoding="utf-8")
            self.assertEqual(calc.strip_old_buttons([MARK], before=0, pause=0), 1)
            sleep.assert_any_call(5)
        self.assert_clean(logs)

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
        for line, category in zip(logs.output, ("FileNotFoundError", "ValueError", "RuntimeError", "RuntimeError")):
            self.assertIn(category, line)

    def test_alerts_missing_and_failing_target(self):
        target = Mock(chat_id=MARK)
        target.send.side_effect = RuntimeError(MARK)
        delivered = []
        other = Mock(send=delivered.append)
        with patch.object(alerts, "_targets", side_effect=[[], [target, other]]), \
                self.assertLogs("surebet.alerts") as logs:
            alerts._deliver(MARK)
            alerts._deliver(MARK)
        self.assert_clean(logs)
        self.assertEqual(len(logs.records), 2)
        self.assertIn("RuntimeError", logs.output[1])
        self.assertEqual(delivered, [MARK])

    def test_odds_api_http_error_keeps_status_only(self):
        api = TheOddsAPI(MARK, ["soccer"])
        denied = requests.Response()
        denied.status_code = 401
        denied.url = f"https://{MARK}/odds?apiKey={MARK}"
        with patch.object(api.session, "get", return_value=denied), \
                self.assertLogs("surebet.providers.the_odds_api") as logs:
            self.assertEqual(api.fetch(), [])
        self.assert_clean(logs)
        self.assertTrue(any("HTTPError" in line and "HTTP 401" in line for line in logs.output))

    def test_odds_api_no_response_does_not_break_next_sport(self):
        api = TheOddsAPI(MARK, ["soccer", "tennis"])
        empty = Mock(headers={})
        empty.json.return_value = []
        with patch.object(api.session, "get", side_effect=[requests.Timeout(MARK), empty]) as get, \
                self.assertLogs("surebet.providers.the_odds_api", "WARNING") as logs:
            self.assertEqual(api.fetch(), [])
        self.assert_clean(logs)
        self.assertTrue(any("Timeout" in line and "HTTP –" in line for line in logs.output))
        self.assertEqual(get.call_count, 2)

    def test_odds_api_public_sport_distinguishes_failures(self):
        api = TheOddsAPI(MARK, ["soccer_epl", "soccer_germany_bundesliga"])
        with patch.object(api.session, "get", side_effect=[transport_error(), transport_error()]), \
                self.assertLogs("surebet.providers.the_odds_api", "WARNING") as logs:
            self.assertEqual(api.fetch(), [])
        self.assert_clean(logs)
        self.assertIn("soccer_epl", logs.output[0])
        self.assertIn("soccer_germany_bundesliga", logs.output[1])
        self.assertTrue(all("ConnectionError" in line for line in logs.output))

    def test_odds_api_unknown_key_and_header_are_private_even_on_success(self):
        api = TheOddsAPI(MARK, [f"soccer_epl_{MARK}", "soccer_unlisted"])
        for header in (MARK, None):
            ok = Mock(headers={"x-requests-remaining": header})
            ok.json.return_value = [{"id": "event", "sport_key": "soccer_epl", "home_team": "A", "away_team": "B",
                                     "commence_time": "2030-01-01T18:00:00Z"}]
            with self.subTest(missing=header is None), \
                    patch.object(api.session, "get", side_effect=[transport_error(), ok]), \
                    self.assertLogs("surebet.providers.the_odds_api") as logs:
                self.assertEqual([event.id for event in api.fetch()], ["event"])
                self.assert_clean(logs)
                self.assertFalse(any("soccer_" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
