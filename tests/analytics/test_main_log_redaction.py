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

from surebet import alerts, bookmaker_config, config, identity_recorder, main, notifier, providers as prov, scan_capture, telegram_calc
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
        self.assert_safe(logs, "TipsportLive", "ValueError")
        self.assert_safe(logs, "Bet365Live", "ValueError")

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
            (demo.DemoSourceA, "DemoSourceA"), (demo.DemoSourceB, "DemoSourceB"),
            (Tipsport, "Tipsport"), (TheOddsAPI, "TheOddsAPI"),
            (TipsportSKLive, "TipsportSKLive"), (TipsportLive, "TipsportLive"), (Bet365Live, "Bet365Live"),
            (live_ws.TipsportLiveWS, "TipsportLiveWS"), (live_ws.Bet365LiveWS, "Bet365LiveWS"),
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
        self.assertTrue(any("TheOddsAPI" in line for line in logs.output))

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
            (pulsescore.PulseScoreTipsport, None, "PulseScoreTipsport"),
            (pulsescore.PulseScoreBook, lambda o: setattr(o, "book", "ps3838"), "Pinnacle (PS3838)"),
            (bet365_pulsescore.Bet365Main, None, "Bet365Main"),
            (bet365_pulsescore.Bet365HockeyDetail, None, "Bet365HockeyDetail"),
            (bet365_pulsescore.Bet365Detail, None, "Bet365Detail"),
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
              patch.dict(notifier._RETRY_AT, clear=True),
              patch.object(main, "_priv_load"),
              patch.object(main, "_PRIV_SENT", {}),
              patch.object(main, "_PRIV_NOTIFIERS", {}),
              patch.object(main, "_has_private", return_value=True),
              patch.object(main, "_publication_guard", return_value=lambda s: True),
              patch.object(main, "_build_tip", return_value=("tip", None)),
              patch.object(main.time, "time", return_value=1_800_000_000.0)):
            with (patch("requests.post", return_value=_response(200, [])),
                  patch("time.sleep"),
                  self.assertLogs("surebet", level="ERROR") as logs):
                main._private_send([sb], False)
            self.assert_safe(logs, "Súkromný tip Stake zlyhal", "AttributeError")

            # Merged #46 zachytí neplatný 429 priamo v notifikátore na úrovni WARNING.
            with (patch("requests.post", side_effect=[_response(429, {"parameters": {"retry_after": _MARKER}}),
                                                      _response(200, {"result": {"message_id": 1}})]),
                  patch.object(main, "_priv_save"),
                  patch.object(notifier.time, "sleep"),
                  self.assertLogs("surebet", level="WARNING") as logs):
                main._private_send([sb], False)
            self.assert_safe(logs, "HTTP 429", "ValueError")

        # Zachovanie #46 (prázdny zoznam bez obsahu správy) aj #68 (uzavretá kategória bez chat_id a podtriedy).
        with (patch.object(alerts, "_targets", return_value=[]),
              self.assertLogs("surebet.alerts", level="WARNING") as logs):
            alerts._deliver(_MARKER)
        self.assert_safe(logs, "ALERT_CHAT_IDS nie je nastavené", "Upozornenie zberača neodoslané")

        custom_err = type(_MARKER, (RuntimeError,), {})(_MARKER)
        broken_target = SimpleNamespace(chat_id=_MARKER, send=Mock(side_effect=custom_err))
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

    def test_provider_label_derives_new_bookmaker_from_canonical_registry(self):
        self.assertFalse(hasattr(prov, "_INGEST_LABELS"))
        source = Path(prov.__file__).read_text(encoding="utf-8")
        for forbidden in ("Demo A", "Bet365 hokej detail", "Tipsport SK LIVE"):
            self.assertNotIn(forbidden, source)

        infos = registry.infos()
        infos["testbook"] = registry.BookmakerInfo(
            "testbook", "TestBookSK", "TestBook", "https://testbook.invalid",
            replaces=("ext:testbook", "pulsescore:testbook-sk"),
        )
        self.addCleanup(infos.pop, "testbook", None)

        def make(cls, **attrs):
            obj = object.__new__(cls)
            obj.name = _MARKER
            for k, v in attrs.items():
                setattr(obj, k, v)
            return obj

        with patch.object(builtins, "__import__", side_effect=AssertionError("unexpected import")):
            for live_flag, suffix in ((False, "PREMATCH"), (True, "LIVE")):
                runner = SimpleNamespace(adapter=SimpleNamespace(info=SimpleNamespace(key="testbook", bookmaker=_MARKER)))
                ingest = make(runtime.IngestProvider, runner=runner, live=live_flag)
                self.assertEqual(prov.provider_label(ingest), f"TestBookSK {suffix}")
            self.assertEqual(prov.provider_label(make(extension.ExtensionFeed, book="testbook")), "TestBookSK (rozšírenie)")
            self.assertEqual(prov.provider_label(make(pulsescore.PulseScoreBook, book="testbook-sk")), "TestBookSK")
            self.assertEqual(prov.provider_label(make(live_ws.BookLiveWS, book="testbook-sk")), "TestBookSK LIVE (WS)")

            # Podtrieda s podvrhnutým __module__ ani pomocné triedy bez fetch() nesmú prejsť.
            impostor = type("TipsportLive", (TipsportLive,), {"__module__": TipsportLive.__module__})
            self.assertEqual(prov.provider_label(make(impostor), 0), "#0")
            self.assertEqual(prov.provider_label(make(pulsescore.PulseScoreEventDetail), 0), "#0")
            self.assertEqual(prov.provider_label(make(live_ws.WSRotator), 0), "#0")

        runner = runtime.Runner(SimpleNamespace(info=infos["testbook"]), SimpleNamespace(now=lambda: 0.0))
        with (patch.object(runner, "pump", side_effect=RuntimeError(_MARKER)),
              self.assertLogs("surebet.ingestion", level="ERROR") as logs):
            runner._pump_worker()
        self.assert_safe(logs, "testbook: zber na pozadí zlyhal", "RuntimeError")

        inner = make(fortuna.Fortuna, fetch=Mock(return_value=["ok"]))
        wrapped = Throttled(inner, 2, _MARKER, group="offline")
        with self.assertLogs("surebet.providers", level="INFO") as logs:
            self.assertEqual(wrapped.fetch(), ["ok"])
        self.assert_safe(logs, "Fortuna: stiahnuté 1 zápasov", "Fortuna")

    def test_pulsescore_pre_throttled_transport_and_http_errors_redact(self):
        with (patch.multiple(config, BOOKMAKERS=[], PROVIDERS=[], PULSESCORE_KEY=_MARKER,
                             PULSESCORE_OFF=False, PULSESCORE_BOOKS=["ps3838", "fortuna-sk"],
                             CRYPTO_BOOKS=[], MARKET_FETCH={}, MARKET_SPORTS=["soccer"],
                             PULSESCORE_BOOKS_SPORTS=["soccer"], PULSESCORE_NEAR_HOURS=0,
                             PULSESCORE_FAR_INTERVAL_SEC=0, PULSESCORE_BOOKS_INTERVAL_SEC=2,
                             HYBRID_ENABLED=False, HYBRID_SHADOW=False, BET365_CHROME_HYBRID=False,
                             MAX_HOURS_AHEAD=0)):
            built = main.build_providers(False)
        self.assertEqual(len(built), 2)
        for p in built:
            self.assertIs(type(p), Throttled)
            self.assertIs(type(p.provider), pulsescore.PulseScoreBook)
            self.addCleanup(p.provider.session.close)

        ps_book = built[0].provider
        timeout_sub = type(_MARKER, (requests.Timeout,), {})(_MARKER)
        conn_err = requests.ConnectionError(f"https://{_MARKER}/api?k={_MARKER}")
        for exc, category in ((conn_err, "requests.ConnectionError"), (timeout_sub, "requests.Timeout")):
            with (patch.object(pulsescore.PulseScorePause, "wait"),
                  patch.object(pulsescore.RateLimiter, "wait"),
                  patch.object(ps_book.session, "get", side_effect=exc),
                  self.assertLogs("surebet.providers.pulsescore", level="WARNING") as logs):
                self.assertIsNone(ps_book._get("/soccer/events"))
            self.assert_safe(logs, "Pinnacle (PS3838)", category)

        for status in (500, 403):
            resp = requests.Response()
            resp.status_code = status
            resp._content = f"error {_MARKER} secret".encode()
            with (patch.object(pulsescore.PulseScorePause, "wait"),
                  patch.object(pulsescore.RateLimiter, "wait"),
                  patch.object(ps_book.session, "get", return_value=resp),
                  self.assertLogs("surebet.providers.pulsescore", level="WARNING") as logs):
                self.assertIsNone(ps_book._get("/soccer/events"))
            self.assert_safe(logs, "Pinnacle (PS3838)", f"HTTP {status}")

        unknown = pulsescore.PulseScoreBook(_MARKER, _MARKER, ["soccer"])
        self.addCleanup(unknown.session.close)
        resp = requests.Response()
        resp.status_code = 500
        resp._content = f"error {_MARKER}".encode()
        with (patch.object(pulsescore.PulseScorePause, "wait"),
              patch.object(pulsescore.RateLimiter, "wait"),
              patch.object(unknown.session, "get", return_value=resp),
              self.assertLogs("surebet.providers.pulsescore", level="WARNING") as logs):
            self.assertIsNone(unknown._get(f"/soccer/events/{_MARKER}"))
        self.assert_safe(logs, "neznámy /soccer/events/<id>", "HTTP 500")

        tipsport_ps = pulsescore.PulseScoreTipsport(_MARKER, ["soccer"], detail_leagues=[f"soccer:{_MARKER}"])
        self.addCleanup(tipsport_ps.session.close)
        wrapped_ps = Throttled(tipsport_ps, 2, _MARKER, group="pulsescore")
        with (patch.object(pulsescore.PulseScorePause, "wait"),
              patch.object(pulsescore.RateLimiter, "wait"),
              patch.object(pulsescore.time, "sleep"),
              patch.object(tipsport_ps.session, "get", side_effect=conn_err),
              self.assertLogs("surebet.providers.pulsescore", level="DEBUG") as logs):
            self.assertEqual(main.fetch_all([wrapped_ps]), [[]])
        self.assert_safe(logs, "/soccer/leagues/<league>/events", "requests.ConnectionError")

        detail_resp = requests.Response()
        detail_resp.status_code = 403
        detail_resp._content = f"error {_MARKER} secret".encode()
        detail = pulsescore.PulseScoreEventDetail(_MARKER)
        with (patch.object(pulsescore.PulseScorePause, "wait"),
              patch.object(pulsescore.RateLimiter, "wait"),
              patch.object(requests.Session, "get", return_value=detail_resp),
              self.assertLogs("surebet.providers.pulsescore", level="WARNING") as logs):
            self.assertIs(detail.get("Pinnacle (PS3838)", "soccer", _MARKER), False)
        self.assert_safe(logs, "Pinnacle (PS3838) /soccer/events/<id>", "HTTP 403")

    def test_the_odds_api_pre_throttled_subclass_and_untrusted_sport_redact(self):
        class EvilStr(str):
            def __str__(self):
                return _MARKER

        for raw_status, expected_http in ((502, "HTTP 502"), (_MARKER, "HTTP –")):
            with self.subTest(raw_status=type(raw_status).__name__):
                resp = SimpleNamespace(status_code=raw_status)
                err = type(_MARKER, (requests.ConnectionError,), {})(_MARKER, response=resp)
                api = TheOddsAPI(_MARKER, [EvilStr("soccer")])
                self.addCleanup(api.session.close)
                for provider in (api, Throttled(api, 2, _MARKER, group="odds")):
                    with (patch.object(api.session, "get", side_effect=err),
                          self.assertLogs("surebet.providers.the_odds_api", level="WARNING") as logs):
                        self.assertEqual(main.fetch_all([provider]), [[]])
                    self.assert_safe(logs, "requests.ConnectionError", expected_http)
                    self.assertTrue(any("[–]" in line for line in logs.output))

        api = TheOddsAPI(_MARKER, ["soccer"])
        self.addCleanup(api.session.close)
        ok = Mock(headers={"x-requests-remaining": EvilStr("42")})
        ok.json.return_value = []
        with (patch.object(api.session, "get", return_value=ok),
              self.assertLogs("surebet.providers.the_odds_api", level="INFO") as logs):
            self.assertEqual(api.fetch(), [])
        self.assert_safe(logs, "zostáva kreditov", "–")

    def test_notifier_pre_caller_transport_rejection_and_retry_subclass_redact(self):
        conn_sub = type(_MARKER, (requests.ConnectionError,), {})(
            f"https://api.telegram.org/bot{_MARKER}/sendMessage"
        )
        sender = notifier.TelegramNotifier(_MARKER, _MARKER)
        sender.calc_button = False

        with (patch.dict(notifier._RETRY_AT, clear=True),
              patch.object(notifier.time, "sleep"),
              patch("requests.post", side_effect=conn_sub),
              self.assertLogs("surebet.notifier", level="ERROR") as logs):
            self.assertFalse(sender.send(_MARKER, allowed=iter([True, False]).__next__))
        self.assert_safe(logs, "Telegram nedostupný: requests.ConnectionError", "requests.ConnectionError")

        for status, expected in ((400, "HTTP 400"), (_MARKER, "HTTP –")):
            with self.subTest(status=type(status).__name__):
                denied = SimpleNamespace(ok=False, status_code=status, text=_MARKER)
                with (patch.dict(notifier._RETRY_AT, clear=True),
                      patch.object(main, "_PROV_NOTIFIERS", {_MARKER: sender}),
                      patch.object(notifier.time, "sleep"),
                      patch("requests.post", return_value=denied),
                      self.assertLogs("surebet.notifier", level="ERROR") as logs):
                    self.assertIs(main._prov_deliver_chat(_MARKER, "tip", None, lambda: True), False)
                self.assert_safe(logs, "Telegram odmietol správu", expected)

        bad_429 = requests.Response()
        bad_429.status_code = 429
        bad_429._content = b"{}"
        json_sub = type(_MARKER, (ValueError,), {})(_MARKER)
        with (patch.dict(notifier._RETRY_AT, clear=True),
              patch.object(bad_429, "json", side_effect=json_sub),
              patch.object(notifier.time, "sleep"),
              patch("requests.post", return_value=bad_429),
              self.assertLogs("surebet.notifier", level="WARNING") as logs):
            self.assertFalse(sender.send(_MARKER, allowed=iter([True, False]).__next__))
        self.assert_safe(logs, "HTTP 429", "ValueError")
