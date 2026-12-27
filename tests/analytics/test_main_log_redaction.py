"""Offline kontroly chybových hlásení scannera na hranici s externými dátami."""
import json
import sqlite3
import traceback
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from surebet import main, telegram_calc
from surebet.providers.live import Bet365Live, TipsportLive
from surebet.providers.the_odds_api import TheOddsAPI


_MARKER = "synthetic_private_input"


def _response(status, payload):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(payload).encode()
    return response


class MainLogRedaction(unittest.TestCase):
    def assert_safe(self, captured, operation, category):
        # Ani zlyhanie testu nesmie vypísať zachytené dáta.
        self.assertFalse(any(_MARKER in line for line in captured.output), "marker present")
        self.assertFalse(any(r.exc_info or r.exc_text or r.stack_info for r in captured.records))
        self.assertTrue(any(operation in line and category in line for line in captured.output))

    def _failed_delivery(self, response):
        notifier = main.TelegramNotifier("", _MARKER)
        notifier.calc_button = False
        allowed = iter([True, False]).__next__
        with (patch.object(main, "_PROV_NOTIFIERS", {_MARKER: notifier}),
              patch("requests.post", return_value=response) as post, patch("time.sleep"),
              self.assertLogs("surebet", level="WARNING") as logs):
            self.assertIs(main._prov_deliver_chat(_MARKER, "tip", None, allowed), False)
        self.assertEqual(post.call_count, 1)
        return logs

    def test_unexpected_success_payload_does_not_expose_recipient(self):
        logs = self._failed_delivery(_response(200, []))
        self.assert_safe(logs, "Doručenie neistého tipu", "AttributeError")

    def test_malformed_rate_limit_does_not_expose_retry_value(self):
        logs = self._failed_delivery(_response(429, {"parameters": {"retry_after": _MARKER}}))
        # Novší notifikátor spracuje chybu sám a pred ďalším pokusom overí povolenie.
        operation = "HTTP 429" if logs.records[0].name == "surebet.notifier" else "Doručenie neistého tipu"
        self.assert_safe(logs, operation, "ValueError")

    def test_delivery_worker_continues_after_notifier_setup_error(self):
        queue = Mock()
        queue.get.side_effect = [("edit", "close|test", {_MARKER: 1}, "tip", 0, 0, 0), StopIteration]
        with (patch.object(main, "_prov_notifier", side_effect=RuntimeError(_MARKER)),
              self.assertLogs("surebet", level="ERROR") as logs, self.assertRaises(StopIteration)):
            main._prov_delivery_worker(queue)
        self.assert_safe(logs, "Doručenie neistého tipu", "RuntimeError")

    def test_registration_error_does_not_expose_chained_exception(self):
        def fail(*args):
            raise OSError("write failed") from ValueError(_MARKER)

        notifier = SimpleNamespace(calc_button=True, chat_id=_MARKER)
        with (patch.object(telegram_calc, "register", side_effect=fail),
              self.assertLogs("surebet", level="ERROR") as logs):
            self.assertIsNone(main._calc_register(notifier, 1, {}, None, live=True))
        self.assert_safe(logs, "Registrácia tipu", "OSError")

    def test_calculator_falls_back_without_logging_external_data(self):
        error = type(_MARKER, (ValueError,), {})(_MARKER)
        with (patch.object(telegram_calc, "make_parts", side_effect=error),
              patch.object(main, "format_message", return_value="tip"),
              self.assertLogs("surebet", level="ERROR") as logs):
            result = main._build_tip(None, [], False, "!", None, prefix="fallback: ")
        self.assertEqual(result, ("fallback: tip!", None))
        self.assert_safe(logs, "Zloženie tipu", "ValueError")

    def test_fallback_error_propagates_without_calculator_context(self):
        fallback = RuntimeError("formatting failed")
        with (patch.object(telegram_calc, "make_parts", side_effect=ValueError(_MARKER)),
              patch.object(main, "format_message", side_effect=fallback),
              self.assertLogs("surebet", level="ERROR") as logs, self.assertRaises(RuntimeError) as raised):
            main._build_tip(None, [], False, "", None)
        self.assert_safe(logs, "Zloženie tipu", "ValueError")
        self.assertTrue(raised.exception is fallback)
        self.assertFalse(_MARKER in "".join(traceback.format_exception(raised.exception)), "marker present")
        self.assertTrue(raised.exception.__context__ is None)

    def test_fetch_distinguishes_builtin_sources_without_trusting_names(self):
        providers = [TipsportLive("", ["soccer"]), Bet365Live("", ["soccer"])]
        for provider in providers:
            self.addCleanup(provider.session.close)
            provider.name = _MARKER
            self.enterContext(patch.object(provider, "_get", side_effect=ValueError(_MARKER)))
        with self.assertLogs("surebet", level="ERROR") as logs:
            self.assertEqual(main.fetch_all(providers), [[], []])
        self.assert_safe(logs, "Tipsport LIVE", "ValueError")
        self.assert_safe(logs, "Bet365 LIVE", "ValueError")

    def test_unknown_provider_cannot_claim_a_trusted_label(self):
        provider = SimpleNamespace(name="Tipsport LIVE", fetch=Mock(side_effect=RuntimeError(_MARKER)))
        with self.assertLogs("surebet", level="ERROR") as logs:
            self.assertEqual(main.fetch_all([provider]), [[]])
        self.assert_safe(logs, "Zdroj #0", "RuntimeError")
        self.assertFalse(any("Tipsport" in line for line in logs.output))

    def test_transport_and_database_categories_are_distinct_and_closed(self):
        for error, label in (
            (requests.Timeout, "requests.Timeout"),
            (requests.exceptions.ConnectTimeout, "requests.Timeout"),
            (requests.ConnectionError, "requests.ConnectionError"),
            (requests.HTTPError, "requests.HTTPError"),
            (sqlite3.OperationalError, "sqlite3.OperationalError"),
            (sqlite3.IntegrityError, "sqlite3.IntegrityError"),
            (sqlite3.DatabaseError, "sqlite3.DatabaseError"),
            (sqlite3.Error, "sqlite3.Error"),
        ):
            with self.subTest(category=label):
                failure = type(_MARKER, (error,), {})(_MARKER)
                provider = SimpleNamespace(name=_MARKER, fetch=Mock(side_effect=failure))
                with self.assertLogs("surebet", level="ERROR") as logs:
                    self.assertEqual(main.fetch_all([provider]), [[]])
                self.assert_safe(logs, "Zdroj #0", label)

    def _invalid_date_provider(self):
        provider = TheOddsAPI("", ["soccer"])
        self.addCleanup(provider.session.close)
        provider.name = _MARKER
        response = _response(200, [{"id": "test", "sport_key": "soccer", "home_team": "A",
                                    "away_team": "B", "commence_time": _MARKER}])
        self.enterContext(patch.object(provider.session, "get", return_value=response))
        return provider

    def test_fetch_skips_bad_date_and_continues_same_group(self):
        provider = self._invalid_date_provider()
        other = SimpleNamespace(group="0", fetch=lambda: ["ok"])
        with self.assertLogs("surebet", level="ERROR") as logs:
            self.assertEqual(main.fetch_all([provider, other]), [[], ["ok"]])
        self.assert_safe(logs, "Zdroj", "ValueError")

    def test_background_fetch_keeps_last_result_on_bad_date(self):
        provider = self._invalid_date_provider()
        with patch.object(main.threading, "Thread"):
            feed = main.BackgroundFeed([provider])
        feed.results[0] = ["previous"]
        with (patch.object(main.time, "sleep", side_effect=StopIteration),
              self.assertLogs("surebet", level="ERROR") as logs, self.assertRaises(StopIteration)):
            feed._run("0", [0])
        self.assertTrue(feed._done["0"].is_set())
        self.assertEqual(feed.results, [["previous"]])
        self.assert_safe(logs, "Zdroj", "ValueError")
        self.assertTrue(any("The Odds API" in line for line in logs.output))
