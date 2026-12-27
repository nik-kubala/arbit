"""Offline kontroly chybových hlásení scannera na hranici s externými dátami."""
import json
import sqlite3
import traceback
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from surebet import main, telegram_calc
from surebet.ingestion import runtime
from surebet.providers import demo, live_ws
from surebet.providers.live import Bet365Live, TipsportLive
from surebet.providers.the_odds_api import TheOddsAPI
from surebet.providers.tipsport import Tipsport
from surebet.providers.tipsport_sk_live import TipsportSKLive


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

    def _check_sources(self, cases):
        # Jedna skupina zachová poradie aj vo fetch_all. Na pozadí vykonaj jediný cyklus.
        providers = [provider for provider, _ in cases]
        for provider in providers:
            provider.group = "offline"
            provider.name = _MARKER
        with patch.object(main.threading, "Thread"):
            feed = main.BackgroundFeed(providers)
        for background in (False, True):
            with self.assertLogs("surebet", level="ERROR") as logs:
                if background:
                    with patch.object(main.time, "sleep", side_effect=StopIteration), self.assertRaises(StopIteration):
                        feed._run("offline", range(len(providers)))
                    self.assertTrue(feed._done["offline"].is_set())
                else:
                    self.assertEqual(main.fetch_all(providers), [[] for _ in providers])
            self.assert_safe(logs, "Zdroj", "ValueError")
            self.assertEqual(len(logs.output), len(cases))
            for i, (_, label) in enumerate(cases):
                with self.subTest(background=background, index=i):
                    line = logs.output[i]
                    expected = label or f"#{i}"
                    self.assertTrue(f"Zdroj {expected}:" in line, "wrong source label")
                    self.assertTrue("ValueError" in line and "sťahovanie" in line)
                    self.assertEqual("na pozadí" in line, background)

    def test_ingest_export_uses_registry_identity_across_reordering(self):
        cases = []
        for key, label in (("tipsport", "TipsportSK LIVE"), ("tipos", "Tipos LIVE"), ("bet365", "Bet365 LIVE")):
            info = SimpleNamespace(key=key, bookmaker=_MARKER)
            runner = SimpleNamespace(adapter=SimpleNamespace(info=info), kick=lambda wait: None,
                                     _started=True, _start_failed=False, store=object())
            cases.append((runtime.IngestProvider(runner, live=True), label))
        with patch.object(runtime.bridge, "export", side_effect=ValueError(_MARKER)):
            self._check_sources(cases)
            self._check_sources(cases[::-1])

    def test_websocket_bad_date_uses_known_book_across_reordering(self):
        raw = {"home": "A", "away": "B", "startTime": _MARKER}
        feed = SimpleNamespace(data=["soccer"], snapshot=lambda sport: [raw])
        with patch.object(live_ws, "WSRotator", return_value=feed):
            cases = [(live_ws.BookLiveWS("", slug, ["soccer"]), label)
                     for slug, label in (("ps3838", "Pinnacle (PS3838) LIVE (WS)"), ("stake", "Stake LIVE (WS)"))]
        for provider, _ in cases:
            provider.label = _MARKER
        self._check_sources(cases)
        self._check_sources(cases[::-1])

    def test_fixed_source_labels_in_both_fetch_paths(self):
        cases = []
        for cls, label in (
            (demo.DemoSourceA, "Demo A"), (demo.DemoSourceB, "Demo B"),
            (Tipsport, "Tipsport"), (TheOddsAPI, "The Odds API"),
            (TipsportSKLive, "Tipsport SK LIVE"), (TipsportLive, "Tipsport LIVE"), (Bet365Live, "Bet365 LIVE"),
            (live_ws.TipsportLiveWS, "Tipsport LIVE (WS)"), (live_ws.Bet365LiveWS, "Bet365 LIVE (WS)"),
        ):
            provider = object.__new__(cls)
            provider.fetch = Mock(side_effect=ValueError(_MARKER))
            cases.append((provider, label))
        self._check_sources(cases)

    def test_invalid_source_metadata_falls_back_to_index_and_never_masks_fetch_failure(self):
        class BrokenRunner:
            @property
            def adapter(self):
                raise RuntimeError(_MARKER)

        cases = []
        for cls, key in ((runtime.IngestProvider, "tipos"), (live_ws.BookLiveWS, "stake")):
            impostor = type(cls.__name__, (cls,), {})
            for kind, value in ((cls, None), (cls, _MARKER), (cls, []), (cls, type(_MARKER, (str,), {})(key)),
                                (impostor, key), (cls, BrokenRunner())):
                provider = object.__new__(kind)
                if value is not None:
                    info = SimpleNamespace(key=value, bookmaker=_MARKER)
                    provider.runner = value if isinstance(value, BrokenRunner) else SimpleNamespace(
                        adapter=SimpleNamespace(info=info))
                    provider.live = True
                    provider.book = value
                provider.fetch = Mock(side_effect=ValueError(_MARKER))
                cases.append((provider, None))
        self._check_sources(cases)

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
