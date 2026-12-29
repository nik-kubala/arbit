"""Offline kontroly chybových hlásení scannera na hranici s externými dátami."""
import builtins
import json
import sqlite3
import tempfile
import traceback
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from surebet import alerts, bookmaker_config, config, identity_recorder, main, providers as prov, scan_capture, telegram_calc
from surebet import notifier
from surebet.ingestion import registry, runtime
from surebet.providers import Throttled, demo, extension, fortuna, live_ws, oddspapi, polymarket, pulsescore
from surebet.providers import bet365_pulsescore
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

    def test_labels_snapshot_registry_before_fetch_including_legacy_aliases(self):
        info = registry.BookmakerInfo("local", "LocalBook", "Local", "",
                                      replaces=("ext:old", "pulsescore:alternate"))
        cases = []
        for cls, slug in ((runtime.IngestProvider, "local"), (extension.ExtensionFeed, "old"),
                          (pulsescore.PulseScoreBook, "alternate"), (live_ws.BookLiveWS, "alternate")):
            source = object.__new__(cls)
            source.book = slug
            source.runner = SimpleNamespace(adapter=SimpleNamespace(info=SimpleNamespace(key=slug)))
            source.live = False
            source.group = "offline"
            source.name = _MARKER
            def fail(p=source):
                p.book = _MARKER
                p.runner = None
                raise ValueError(_MARKER)
            source.fetch = fail
            cases.append(source)
        with patch.object(registry, "infos", return_value={"local": info}), patch.object(main.threading, "Thread"):
            feed = main.BackgroundFeed(cases)
        with (patch.object(registry, "infos", side_effect=AssertionError("late discovery")),
              patch.object(main.time, "sleep", side_effect=StopIteration),
              self.assertLogs("surebet", "ERROR") as logs, self.assertRaises(StopIteration)):
            feed._run("offline", range(len(cases)))
        for suffix in (" PREMATCH", " (rozšírenie)", "", " LIVE (WS)"):
            self.assert_safe(logs, f"Zdroj LocalBook{suffix}:", "ValueError")

    def test_throttled_success_log_ignores_external_names(self):
        provider = pulsescore.PulseScoreBook("", _MARKER, [])
        self.addCleanup(provider.session.close)
        with self.assertLogs("surebet", "INFO") as logs:
            self.assertEqual(main.fetch_all([Throttled(provider, 2, _MARKER)]), [[]])
        self.assert_safe(logs, "stiahnuté", "0 zápasov")

    def test_unknown_wrapped_provider_uses_index_without_reading_name(self):
        reads = []

        class Unknown:
            @property
            def name(self):
                reads.append(True)
                raise ValueError(_MARKER)

            def fetch(self):
                raise RuntimeError(_MARKER)

        with self.assertLogs("surebet", "ERROR") as logs:
            self.assertEqual(main.fetch_all([Throttled(Unknown(), 2, _MARKER)]), [[]])
        self.assertFalse(reads)
        self.assert_safe(logs, "Zdroj #0", "RuntimeError")

    def test_runner_error_uses_original_registry_key(self):
        adapter = SimpleNamespace(info=registry.infos()["tipos"])
        runner = runtime.Runner(adapter, SimpleNamespace(now=lambda: 0.0))
        adapter.info = SimpleNamespace(key=_MARKER)
        with (patch.object(runner, "pump", side_effect=RuntimeError(_MARKER)),
              patch.object(registry, "infos", side_effect=AssertionError("late discovery")),
              self.assertLogs("surebet.ingestion", "ERROR") as logs):
            runner._pump_worker()
        self.assert_safe(logs, "tipos: zber na pozadí zlyhal", "RuntimeError")

    def test_pulsescore_get_redacts_transport_body_and_repeated_429(self):
        self.enterContext(patch.object(prov.PulseScorePause, "wait"))
        self.enterContext(patch.object(prov.RateLimiter, "wait"))
        self.enterContext(patch.object(pulsescore.time, "sleep"))
        failure = type(_MARKER, (requests.Timeout,), {})(_MARKER)
        for source in (pulsescore.PulseScoreTipsport(""), pulsescore.PulseScoreBook("", _MARKER, [])):
            self.addCleanup(source.session.close)
            for replies, expected in (([failure], "Timeout"), ([_response(403, _MARKER)], "403"),
                                      ([_response(429, _MARKER)] * 4, "429")):
                with self.subTest(source=type(source).__name__, expected=expected):
                    with (patch.object(source.session, "get", side_effect=replies) as get,
                          self.assertLogs(pulsescore.log, "WARNING") as logs):
                        self.assertIsNone(source._get("/" + _MARKER, page=_MARKER))
                        self.assertEqual(get.call_count, len(replies))
                    self.assert_safe(logs, "PulseScore", expected)

    def test_pulsescore_fetch_redacts_league_sport_and_invalid_pages(self):
        tips = pulsescore.PulseScoreTipsport("", [_MARKER], detail_leagues=[_MARKER])
        self.addCleanup(tips.session.close)
        with patch.object(tips, "_get", return_value={}), self.assertLogs(pulsescore.log, "DEBUG") as logs:
            self.assertEqual(tips.fetch(), [])
        with self.subTest(source="leagues"):
            self.assert_safe(logs, "detail", "zápasov")
        for status, data, expected in ((404, None, "404"), (200, {"events": _MARKER}, "štruktúra"),
                                       (200, {"events": [{}]}, "záznam")):
            with self.subTest(expected=expected):
                source = pulsescore.PulseScoreBook("", _MARKER, ["soccer"])
                self.addCleanup(source.session.close)
                def page(*args, **kwargs):
                    source._last_status = status
                    return data
                with (patch.object(source, "_get", side_effect=page), patch("surebet.tap.due", return_value=False),
                      self.assertLogs(pulsescore.log, "INFO") as logs):
                    self.assertEqual(source.fetch(), [])
                self.assert_safe(logs, "PulseScore", expected)
                self.assert_safe(logs, "PulseScore", "posledné známe")

    def test_internal_handlers_never_log_custom_exception_names(self):
        error = type(_MARKER, (requests.ConnectionError,), {})(_MARKER)
        odds = TheOddsAPI("", [_MARKER])
        self.addCleanup(odds.session.close)
        with self.subTest(handler="odds"):
            with patch.object(odds.session, "get", side_effect=error), self.assertLogs("surebet", "WARNING") as logs:
                self.assertEqual(odds.fetch(), [])
            self.assert_safe(logs, "The Odds API", "ConnectionError")
        with self.subTest(handler="send"):
            sender = notifier.TelegramNotifier("", _MARKER)
            sender.calc_button = False
            with (patch("requests.post", side_effect=error), patch("time.sleep"),
                  self.assertLogs("surebet", "ERROR") as logs):
                self.assertFalse(sender.send(_MARKER))
            self.assert_safe(logs, "Telegram", "ConnectionError")
        with self.subTest(handler="retry_after"):
            response = _response(429, {})
            response.json = Mock(side_effect=type(_MARKER, (ValueError,), {})(_MARKER))
            with self.assertLogs("surebet", "WARNING") as logs:
                self.assertEqual(notifier.telegram_retry_after(response), 3)
            self.assert_safe(logs, "429", "ValueError")
        with self.subTest(handler="alert"):
            target = SimpleNamespace(send=Mock(side_effect=type(_MARKER, (RuntimeError,), {})(_MARKER)))
            with (patch.object(alerts, "_targets", return_value=[target]),
                  self.assertLogs("surebet", "WARNING") as logs):
                alerts._deliver(_MARKER)
            self.assert_safe(logs, "Upozornenie", "RuntimeError")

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

    def _permitted_bookmaker_config(self, keys):
        base = bookmaker_config.load_bookmaker_config(env={})
        books = dict(base.bookmakers)
        for key in keys:
            book = base.get(key)
            books[key] = replace(book, enabled=True, source_authorization=replace(
                book.source_authorization, active_restriction=None))
        return replace(base, authoritative_source="bookmakers.json", bookmakers=books)

    def _prematch_runner(self, key):
        info = SimpleNamespace(key=key, bookmaker=_MARKER, prematch=True, live=False)
        return SimpleNamespace(adapter=SimpleNamespace(info=info), kick=lambda wait: None,
                               _started=True, _start_failed=False, store=object(), reports={},
                               _reports_lock=main.threading.Lock())

    def test_built_prematch_throttled_ingest_redacts_and_preserves_cache_and_retry_timing(self):
        central = self._permitted_bookmaker_config(("tipos", "tipsport"))
        runners = {k: self._prematch_runner(k) for k in ("tipos", "tipsport")}
        clock = [1000.0]

        def fail_export(*args, **kwargs):
            raise OSError("export failed") from type(_MARKER, (ValueError,), {})(_MARKER)

        with (patch.multiple(config, BOOKMAKERS=["tipos", "tipsport"], PROVIDERS=[], PULSESCORE_KEY="",
                             PULSESCORE_OFF=True, PULSESCORE_BOOKS=[], CRYPTO_BOOKS=[], MARKET_FETCH={},
                             HYBRID_ENABLED=False, HYBRID_SHADOW=False, BET365_CHROME_HYBRID=False,
                             INGEST_REMOTE={}, INGEST_REQUIRE_REMOTE=False),
              patch.object(bookmaker_config, "load_bookmaker_config", return_value=central),
              patch.object(runtime, "load_bookmaker_config", return_value=central),
              patch.dict(runtime._RUNNERS, runners, clear=True),
              patch.object(prov.time, "time", side_effect=lambda: clock[0]),
              patch.object(runtime, "write_status")):
            built = main.build_providers(False)
            self.assertEqual(len(built), 2)
            for idx, p in enumerate(built):
                self.assertIs(type(p), Throttled)
                self.assertIs(type(p.provider), runtime.IngestProvider)
                p.name = _MARKER
                p.provider.name = _MARKER
                p._cache = [f"cached-{idx}"]

            with (patch.object(runtime.bridge, "export", side_effect=fail_export) as export_mock,
                  self.assertLogs("surebet", level="ERROR") as logs):
                self.assertEqual(main.fetch_all(built), [["cached-0"], ["cached-1"]])
                self.assertEqual(export_mock.call_count, 2)
                self.assert_safe(logs, "Tipos PREMATCH", "OSError")
                self.assert_safe(logs, "TipsportSK PREMATCH", "OSError")
                clock[0] = 1059.0
                self.assertEqual(main.fetch_all(built), [["cached-0"], ["cached-1"]])
                self.assertEqual(export_mock.call_count, 2)

            clock[0] = 1060.0
            with patch.object(runtime.bridge, "export",
                              return_value=(["fresh"], SimpleNamespace(as_dict=lambda: {}))) as ok_export:
                self.assertEqual(main.fetch_all(built), [["fresh"], ["fresh"]])
                self.assertEqual(ok_export.call_count, 2)

            # Rovnaký scenár cez BackgroundFeed._run
            for idx, p in enumerate(built):
                p._last = 0.0
                p._cache = [f"cached-bg-{idx}"]
            clock[0] = 2000.0
            with patch.object(main.threading, "Thread"):
                feed = main.BackgroundFeed(built)
            with (patch.object(runtime.bridge, "export", side_effect=fail_export),
                  patch.object(main.time, "sleep", side_effect=StopIteration),
                  self.assertLogs("surebet", level="ERROR") as bg_logs):
                for idx, p in enumerate(built):
                    with self.assertRaises(StopIteration):
                        feed._run(p.group, [idx])
            self.assertEqual(feed.results, [["cached-bg-0"], ["cached-bg-1"]])
            self.assert_safe(bg_logs, "Tipos PREMATCH", "OSError")
            self.assert_safe(bg_logs, "TipsportSK PREMATCH", "OSError")

    def test_throttled_wrappers_and_wrapped_prematch_classes_use_safe_labels_without_imports(self):
        def make_inner(cls, setup=None):
            inner = object.__new__(cls)
            inner.name = _MARKER
            inner.group = "offline"
            if setup is not None:
                setup(inner)
            return inner

        def setup_ingest(obj):
            obj.runner = SimpleNamespace(adapter=SimpleNamespace(info=SimpleNamespace(key="tipos", bookmaker=_MARKER)))
            obj.live = False

        specs = [
            (runtime.IngestProvider, setup_ingest, "Tipos PREMATCH"),
            (extension.ExtensionFeed, lambda o: setattr(o, "book", "nike"), "NikeSK (rozšírenie)"),
            (fortuna.Fortuna, None, "Fortuna"),
            (oddspapi.OddsPapi, None, "OddsPapi"),
            (pulsescore.PulseScoreTipsport, None, "PulseScore"),
            (pulsescore.PulseScoreBook, lambda o: setattr(o, "book", "ps3838"), "Pinnacle (PS3838)"),
            (bet365_pulsescore.Bet365Main, None, "Bet365"),
            (bet365_pulsescore.Bet365HockeyDetail, None, "Bet365 hokej detail"),
            (bet365_pulsescore.Bet365Detail, None, "Bet365 detail"),
            (polymarket.Polymarket, None, "Polymarket"),
        ]

        # 1) Výnimka zachytená priamo v Throttled.fetch()
        for cls, setup, label in specs:
            with self.subTest(phase="throttled_fetch", cls=cls.__name__):
                inner = make_inner(cls, setup)
                inner.fetch = Mock(side_effect=ValueError(_MARKER))
                wrapped = Throttled(inner, 2, _MARKER, group="offline")
                wrapped._cache = ["kept"]
                with self.assertLogs("surebet", level="ERROR") as logs:
                    self.assertEqual(main.fetch_all([wrapped]), [["kept"]])
                self.assert_safe(logs, label, "ValueError")

        # 2) Výnimka unikajúca z Throttled do fetch_all a BackgroundFeed._run
        for cls, setup, label in specs:
            with self.subTest(phase="escaping", cls=cls.__name__):
                inner = make_inner(cls, setup)
                inner.fetch = Mock(return_value=["ok"])
                inner.next_interval = Mock(side_effect=ValueError(_MARKER))
                wrapped = Throttled(inner, 2, _MARKER, group="offline")
                with patch.object(main.threading, "Thread"):
                    feed = main.BackgroundFeed([wrapped])
                for background in (False, True):
                    wrapped._last = 0.0
                    with self.assertLogs("surebet", level="ERROR") as logs:
                        if background:
                            with (patch.object(main.time, "sleep", side_effect=StopIteration),
                                  self.assertRaises(StopIteration)):
                                feed._run("offline", [0])
                        else:
                            self.assertEqual(main.fetch_all([wrapped]), [[]])
                    self.assert_safe(logs, f"Zdroj {label}:", "ValueError")

        # 3) Protichodné/pokazené obaly a metadáta
        class EvilThrottled(Throttled):
            pass

        evil_inner = make_inner(fortuna.Fortuna)
        evil_inner.fetch = Mock(side_effect=ValueError(_MARKER))
        evil_wrapped = EvilThrottled(evil_inner, 2, "Tipsport LIVE", group="offline")
        with self.assertLogs("surebet", level="ERROR") as logs:
            self.assertEqual(main.fetch_all([evil_wrapped]), [[]])
        self.assert_safe(logs, "neznámy", "ValueError")
        self.assertFalse(any("Fortuna" in line or "Tipsport" in line for line in logs.output))

        evil_escape = EvilThrottled(make_inner(fortuna.Fortuna), 2, "Tipsport LIVE", group="offline")
        evil_escape.fetch = Mock(side_effect=ValueError(_MARKER))
        with self.assertLogs("surebet", level="ERROR") as logs:
            self.assertEqual(main.fetch_all([evil_escape]), [[]])
        self.assert_safe(logs, "Zdroj #0", "ValueError")

        dbl_inner = make_inner(fortuna.Fortuna)
        dbl_inner.fetch = Mock(side_effect=ValueError(_MARKER))
        dbl = Throttled(Throttled(dbl_inner, 2, _MARKER, group="offline"), 2, _MARKER, group="offline")
        dbl.fetch = Mock(side_effect=ValueError(_MARKER))
        with self.assertLogs("surebet", level="ERROR") as logs:
            self.assertEqual(main.fetch_all([dbl]), [[]])
        self.assert_safe(logs, "Zdroj #0", "ValueError")

        broken_throttled = object.__new__(Throttled)
        broken_throttled.fetch = Mock(side_effect=ValueError(_MARKER))
        with self.assertLogs("surebet", level="ERROR") as logs:
            self.assertEqual(main.fetch_all([broken_throttled]), [[]])
        self.assert_safe(logs, "Zdroj #0", "ValueError")

        spoof = Throttled(
            SimpleNamespace(name="Tipsport LIVE", fetch=Mock(side_effect=RuntimeError(_MARKER))),
            2, _MARKER, group="offline",
        )
        with self.assertLogs("surebet", level="ERROR") as logs:
            self.assertEqual(main.fetch_all([spoof]), [[]])
        self.assert_safe(logs, "neznámy", "RuntimeError")
        self.assertFalse(any("Tipsport" in line for line in logs.output))

        for cls, valid_book in ((pulsescore.PulseScoreBook, "ps3838"), (extension.ExtensionFeed, "nike")):
            for bad_book in (_MARKER, [], type(_MARKER, (str,), {})(valid_book)):
                with self.subTest(cls=cls.__name__, bad_book=type(bad_book).__name__):
                    inner = make_inner(cls, lambda o, b=bad_book: setattr(o, "book", b))
                    inner.fetch = Mock(side_effect=ValueError(_MARKER))
                    wrapped = Throttled(inner, 2, _MARKER, group="offline")
                    with self.assertLogs("surebet", level="ERROR") as logs:
                        self.assertEqual(main.fetch_all([wrapped]), [[]])
                    self.assert_safe(logs, "neznámy", "ValueError")

        # 4) provider_label nesmie spustiť žiadny import
        self.assertTrue(hasattr(prov, "provider_label"), "providers.provider_label missing")
        with patch.object(builtins, "__import__", side_effect=AssertionError("unexpected import")):
            for cls, setup, label in specs:
                self.assertEqual(prov.provider_label(Throttled(make_inner(cls, setup), 2, _MARKER)), label)
            self.assertEqual(prov.provider_label(dbl, 0), "#0")
            self.assertEqual(prov.provider_label(broken_throttled, 0), "#0")

    def test_built_extension_feed_parse_error_redacts_before_throttled(self):
        with (patch.multiple(config, BOOKMAKERS=[], PROVIDERS=["extension"], EXTENSION_BOOKS=["nike"],
                             PULSESCORE_KEY="", PULSESCORE_OFF=True, PULSESCORE_BOOKS=[], CRYPTO_BOOKS=[],
                             MARKET_FETCH={}, HYBRID_ENABLED=False, HYBRID_SHADOW=False,
                             BET365_CHROME_HYBRID=False, TIPSPORT_WEB_FEED=False, TIPOS_FEED=False,
                             SYNOTTIP_FEED=False, STAKE_FEED=False, INGEST_MAX_AGE_MIN=10, MAX_HOURS_AHEAD=0)):
            built = main.build_providers(False)
        self.assertEqual(len(built), 1)
        self.assertIs(type(built[0]), Throttled)
        inner = built[0].provider
        self.assertIs(type(inner), extension.ExtensionFeed)
        with (patch.object(extension, "_signature", return_value=(("a.json", 1.0),)),
              patch.object(extension, "_load", return_value=[{}]),
              patch.object(extension, "parse_nike", side_effect=ValueError(_MARKER)),
              self.assertLogs("surebet", level="ERROR") as logs):
            self.assertEqual(main.fetch_all(built), [[]])
        self.assertIsNone(inner._sig)
        self.assert_safe(logs, "Rozšírenie NikeSK", "ValueError")

    def test_runtime_background_pump_and_write_status_redact_exceptions(self):
        runner = runtime.Runner(SimpleNamespace(info=registry.infos()["tipos"]), SimpleNamespace(now=lambda: 0.0))
        with (patch.object(runner, "pump", side_effect=RuntimeError(_MARKER)),
              self.assertLogs("surebet.ingestion", level="ERROR") as logs):
            runner._pump_worker()
        self.assertEqual(runner.errors, 1)
        self.assert_safe(logs, "tipos: zber na pozadí zlyhal", "RuntimeError")

        with tempfile.TemporaryDirectory() as tmp:
            bad_path = Path(tmp) / _MARKER / "status.json"
            with (patch.dict(runtime._RUNNERS, {}, clear=True),
                  patch.object(runtime, "_last_status", [0.0]),
                  patch.object(runtime, "_written", set()),
                  patch.object(Path, "write_text", side_effect=OSError(_MARKER)),
                  self.assertLogs("surebet.ingestion", level="ERROR") as logs):
                runtime.write_status(10.0, path=bad_path, force=True)
        self.assert_safe(logs, "Zápis stavu zberu zlyhal", "OSError")

    def test_private_send_and_alerts_redact_exceptions_and_chat_ids(self):
        sb = SimpleNamespace(
            key="stake-test",
            profit_pct=2.0,
            legs=[SimpleNamespace(bookmaker="Stake", updated=1_800_000_000.0)],
            event=SimpleNamespace(home="A", away="B"),
            market="h2h",
        )
        with (patch.multiple(config, ALERT_CHAT_IDS=[_MARKER], TELEGRAM_TOKEN="tok",
                             PRIVATE_BOOKS=["Stake"], STAKE_MAX_AGE_SEC=600, STAKE_MIN_PROFIT=0.0,
                             MAX_PROFIT=100.0, RESEND_DELTA=0.5, MAX_ODDS_AGE_MIN=0),
              patch.object(main, "_priv_load"),
              patch.object(main, "_PRIV_SENT", {}),
              patch.object(main, "_PRIV_NOTIFIERS", {}),
              patch.object(main, "_has_private", return_value=True),
              patch.object(main, "_publication_guard", return_value=lambda s: True),
              patch.object(main, "_build_tip", return_value=("tip", None)),
              patch.object(main.time, "time", return_value=1_800_000_000.0),
              # #46 zachytí chybu retry_after vnútri notifikátora. Ďalší pokus zlyhá
              # mimo obsluhy HTTP, aby sme preverili aj vonkajší handler _private_send.
              patch.object(notifier, "_RETRY_AT", {}),
              patch("requests.post", side_effect=[_response(429, {"parameters": {"retry_after": _MARKER}}),
                                                  ValueError(_MARKER)]) as post,
              self.assertLogs("surebet", level="ERROR") as logs):
            main._private_send([sb], False)
        self.assertEqual(post.call_count, 2)
        self.assert_safe(logs, "Súkromný tip Stake zlyhal", "ValueError")

        broken_target = SimpleNamespace(chat_id=_MARKER, send=Mock(side_effect=RuntimeError(_MARKER)))
        with (patch.object(alerts, "_targets", return_value=[broken_target]),
              self.assertLogs("surebet.alerts", level="WARNING") as logs):
            alerts._deliver("msg")
        self.assert_safe(logs, "Upozornenie zberača sa neodoslalo", "RuntimeError")

        resolution = SimpleNamespace(confirmed=[], provisional=[], decisions=[], invalid={})
        ops = SimpleNamespace(confirmed=[], provisional=[], invalid={})
        with (patch.multiple(config, _OFF=set(), HYBRID_SHADOW=False, HYBRID_ENABLED=False,
                             MAX_HOURS_AHEAD=0, BET365_CHROME_HYBRID=False, PROVIDERS=[],
                             CRYPTO_BOOKS=[], SEEN_LOG=False, MARKET_DEFS=[], SILENT_BOOKS=[],
                             MY_BOOKS=[], LIVE_ENABLED=False),
              patch.multiple(main,
                             scan_admissible=Mock(return_value=True),
                             fetch_all=Mock(return_value=[]),
                             _store_cycle=Mock(return_value={}),
                             evidence_snapshot=Mock(return_value=SimpleNamespace(revision=0)),
                             _resolve=Mock(return_value=resolution),
                             _publication_guard=Mock(return_value=lambda *a: True),
                             _arb_engine=Mock(return_value=None),
                             classify_opportunities=Mock(return_value=ops),
                             detected=Mock(),
                             _store_record=Mock(return_value={}),
                             _prov_send=Mock(),
                             _prov_reconcile=Mock(side_effect=RuntimeError(_MARKER)),
                             _close_stale_sent=Mock(side_effect=ValueError(_MARKER)),
                             _state_write=Mock(),
                             _diag_publish=Mock(),
                             _block_report=Mock(),
                             _safe=Mock(return_value={}),
                             MATCH_STORE=None),
              patch.object(identity_recorder, "capture"),
              patch.object(scan_capture, "capture"),
              patch.object(alerts, "check", side_effect=RuntimeError(_MARKER)),
              self.assertLogs("surebet", level="ERROR") as logs):
            main.scan_once([], SimpleNamespace(chat_id="c"), {}, live=False)
        self.assert_safe(logs, "Zosúlaženie neistých tipov zlyhalo", "RuntimeError")
        self.assert_safe(logs, "Zatváranie odoslaných tipov zlyhalo", "ValueError")
        self.assert_safe(logs, "Upozornenia zberačov zlyhali", "RuntimeError")
