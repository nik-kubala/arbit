"""Registry regressions: no external connections, process config or persistent store."""
from __future__ import annotations

import importlib
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from .. import bookmaker_config, config
from . import registry, runtime
from .adapter import Adapter
from .store import OddsStore


class RegistryTests(unittest.TestCase):
    def test_discovery_quarantines_broken_packages_and_ambiguous_metadata(self):
        packages = {
            "ok": 'INFO = BookmakerInfo("ok", "Example", "Group", "https://example.invalid")',
            "broken": 'raise SystemExit("do not echo")',
            "empty": "",
            "wrong": 'INFO = BookmakerInfo("other", "Other", "Group", "")',
            "malformed": 'INFO = BookmakerInfo("malformed", "Other", "Group", "", session=42)',
            "a": 'INFO = BookmakerInfo("a", "One", "Group", "", session=SessionInfo(order=1))',
            "b": 'INFO = BookmakerInfo("b", "Two", "Group", "", session=SessionInfo(order=1))',
            "c": 'INFO = BookmakerInfo("c", "Three", "Group", "", session=SessionInfo('
                 'order=2, top_origin_hosts=("Origin.invalid",)))',
            "d": 'INFO = BookmakerInfo("d", "Four", "Group", "", session=SessionInfo('
                 'order=3, top_origin_hosts=("origin.invalid",)))',
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "offline_books")
            root.mkdir()
            (root / "__init__.py").touch()
            for name, body in packages.items():
                folder = root / name
                folder.mkdir()
                (folder / "__init__.py").write_text(
                    "from surebet.ingestion.registry import BookmakerInfo, SessionInfo\n" + body)
            with patch.object(sys, "path", [tmp, *sys.path]), patch.object(registry, "PACKAGE", root.name):
                try:
                    importlib.invalidate_caches()
                    with self.assertLogs(registry.__name__, level="ERROR") as messages:
                        self.assertEqual(set(registry.infos()), {"ok"})
                    self.assertNotIn("do not echo", str(messages.output))
                    self.assertEqual(set(registry.discovery_errors()), packages.keys() - {"ok"})
                    self.assertEqual(registry.families(), {"Example": "Group"})
                    self.assertEqual(registry.sessions(), ())
                finally:
                    for name in tuple(sys.modules):
                        if name.split(".")[0] == root.name:
                            del sys.modules[name]

    def test_identity_whitespace_and_duplicate_origin_are_invalid(self):
        session = registry.SessionInfo(order=1)
        info = registry.BookmakerInfo("example", "Example", "Group", "", session=session)
        for value in (" ", " padded", "padded\t"):
            for field in ("bookmaker", "family", "aliases", "legacy_aliases", "chrome_aliases",
                          "top_origin_hosts", "replaces"):
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    if field in ("bookmaker", "family"):
                        bad = replace(info, **{field: value})
                    elif field == "replaces":
                        bad = replace(info, replaces=(value,))
                    else:
                        bad = replace(info, session=replace(session, **{field: (value,)}))
                    tuple(registry._identities(info.key, bad))
        with self.assertRaises(ValueError):
            bad = replace(info, session=replace(session, top_origin_hosts=("A.invalid", "a.invalid")))
            tuple(registry._identities(info.key, bad))

    def test_permanent_limits_apply_to_key_or_bookmaker(self):
        for key, name in (("stake", "Other"), ("stake_direct", "Stake"), ("other", "sTAKe")):
            for flag in ("sk", "adapter_approved", "allow_explicit_direct"):
                session = registry.SessionInfo(order=1, **{flag: True})
                with self.subTest(key=key, flag=flag), self.assertRaises(ValueError):
                    tuple(registry._identities(key, registry.BookmakerInfo(key, name, "Group", "", session=session)))
        for key, name in (("synottip", "Other"), ("other", "SYNOTtip")):
            session = registry.SessionInfo(order=1, sk=True, adapter_approved=True)
            with self.subTest(key=key), self.assertRaises(ValueError):
                tuple(registry._identities(key, registry.BookmakerInfo(key, name, "Group", "", session=session)))

    def test_disabled_and_restricted_do_not_get_legacy_permission(self):
        config_set = bookmaker_config.load_bookmaker_config(env={})
        self.assertFalse(config_set.permits_adapter("unregistered", remote=True))
        self.assertFalse(config_set.permits_adapter("chance", remote=True))
        self.assertFalse(config_set.permits_adapter("chance"))
        self.assertFalse(config_set.permits_adapter("bet365"))
        self.assertTrue(config_set.permits_adapter("bet365", remote=True))
        self.assertTrue(config_set.permits_adapter("nike"))
        # A collection veto is not a request to drop passive telemetry in legacy mode.
        self.assertNotIn("bet365", config_set.disabled_keys())
        self.assertEqual(config_set.get("fortuna").mode, "native")
        self.assertEqual(config_set.get("nike").mode, "cdp")
        self.assertEqual(getattr(registry.infos()["fortuna"], "collector_mode", None), "native")
        self.assertEqual(registry.infos()["nike"].collector_mode, "cdp")

    def test_missing_package_never_reactivates_replaced_sources(self):
        with patch.dict(registry.infos(), {}, clear=True):
            with self.assertLogs(registry.__name__, level="ERROR"):
                owned = registry.replaced(["fortuna", "tipsport"])
            self.assertTrue({"provider:fortuna", "ext:fortuna", "pulsescore:fortuna-sk",
                             "provider:tipsport-sk-live"} <= owned)

    def test_disabled_missing_packages_suppress_legacy_sources_without_bookmakers(self):
        from .. import main

        base = bookmaker_config.load_bookmaker_config(env={})
        disabled = {key: replace(base.get(key), enabled=False) for key in ("fortuna", "tipsport")}
        central = replace(base, authoritative_source="bookmakers.json", bookmakers=disabled)
        with patch.object(bookmaker_config, "load_bookmaker_config", return_value=central), \
                patch.dict(registry.infos(), {}, clear=True), \
                patch.multiple(config, BOOKMAKERS=[], PROVIDERS=["fortuna"], PULSESCORE_KEY="",
                               HYBRID_ENABLED=False, BET365_CHROME_HYBRID=False,
                               LIVE_ENABLED=True, TIPSPORT_SK_LIVE=True):
            with self.subTest(mode="prematch"), self.assertRaisesRegex(SystemExit, "Žiadny zdroj"):
                main.build_providers(False)
            with self.subTest(mode="in-play"):
                self.assertEqual(main.build_live_providers(), [])

    def test_monacobet_direct_build_requires_unrestricted_budget(self):
        from ..bookmakers.monacobet import adapter

        base = bookmaker_config.load_bookmaker_config(env={})
        book = base.get("monacobet")
        restricted = replace(book, enabled=False, source_authorization=replace(
            book.source_authorization, active_restriction="denied_403"))
        for books in ({}, {"monacobet": restricted}):
            central = replace(base, bookmakers=books)
            with self.subTest(missing=not books), \
                    patch.object(bookmaker_config, "load_bookmaker_config", return_value=central), \
                    patch.object(adapter, "PoliteHTTP", side_effect=AssertionError("transport constructed")), \
                    self.assertRaisesRegex(ValueError, "monacobet"):
                adapter.build()

    def test_one_bad_factory_does_not_break_other_configured_adapters(self):
        from ..bookmakers.nike import adapter as nike
        class Invalid(Adapter):
            info = registry.infos()["nike"]
            collect = None

            def resync(self, source):
                pass

        failures = (
            lambda: None,
            lambda: Adapter(),
            Invalid,
            lambda: registry.build("stake"),
            lambda: sys.exit("do not echo"),
        )
        for build in failures:
            with self.subTest(build=build), patch.object(nike, "build", build), \
                    patch.dict(runtime._RUNNERS, {}, clear=True), patch.object(config, "INGEST_REMOTE", {}):
                with self.assertLogs("surebet.ingestion", level="ERROR") as messages:
                    providers = runtime.providers(["nike", "stake"], live=False)
                self.assertEqual([p.runner.adapter.info.key for p in providers], ["stake"])
                self.assertNotIn("nike", runtime._RUNNERS)
                self.assertNotIn("do not echo", str(messages.output))

    def test_runner_errors_redact_custom_exception_names_and_changed_keys(self):
        private_error = type("SyntheticPrivateError", (RuntimeError,), {})
        private_exit = type("SyntheticPrivateExit", (SystemExit,), {})

        class Broken(Adapter):
            info = registry.infos()["nike"]

            def start(self):
                raise private_error("SyntheticPrivateMessage")

            def stop(self):
                raise private_exit("SyntheticPrivateMessage")

            def collect(self):
                raise private_error("SyntheticPrivateMessage")

            def status(self):
                raise private_exit("SyntheticPrivateMessage")

        for fail_start in (True, False):
            source = Broken()
            if not fail_start:
                source.start = lambda: None
            runner = runtime.Runner(source, OddsStore())
            source.info = replace(source.info, key="synthetic_private_key")
            with self.assertLogs(runtime.log, level="ERROR") as logs:
                runner.pump()
                status = runner.status(5)
            self.assertEqual(status["collect_errors"], 1)
            self.assertEqual(status["adapter"]["state"], "start_failed" if fail_start else "status_failed")
            operations = ("start", "stop") if fail_start else ("collect", "status")
            self.assertEqual(len(logs.records), 2)
            for record, operation, category in zip(logs.records, operations, ("RuntimeError", "Exception")):
                with self.subTest(operation=operation, field="exception"):
                    self.assertFalse("SyntheticPrivate" in record.getMessage())
                    self.assertFalse(record.exc_info or record.exc_text or record.stack_info)
                    self.assertTrue(record.getMessage().endswith(f"({category})"))
                with self.subTest(operation=operation, field="key"):
                    self.assertTrue(record.getMessage().startswith(f"nike: {operation}"))
                    self.assertFalse("synthetic_private_key" in repr(record.args))

    def test_start_failure_releases_owned_resources_and_does_not_retry(self):
        class Broken(Adapter):
            info = registry.infos()["nike"]
            starts = stops = 0

            def start(self):
                self.starts += 1
                raise RuntimeError("do not echo")

            def stop(self):
                self.stops += 1

            def refresh(self, *args, **kwargs):
                raise AssertionError("refresh after failed startup")

            def boost(self, ids):
                raise AssertionError("boost after failed startup")

        source = Broken()
        runner = runtime.Runner(source, OddsStore())
        with self.assertLogs("surebet.ingestion", level="ERROR") as messages:
            runner.pump()
            runner.pump()
        self.assertEqual((source.starts, source.stops, runner.errors), (1, 1, 1))
        self.assertNotIn("do not echo", str(messages.output))
        from .refresh import RefreshRequest, STATUS_SOURCE_UNAVAILABLE
        request = RefreshRequest(source.info.bookmaker, "fixture")
        with patch.dict(runtime._RUNNERS, {"nike": runner}, clear=True):
            self.assertEqual(runner.refreshed("fixture"), (False, None))
            self.assertEqual(runner.refresh(request).status, STATUS_SOURCE_UNAVAILABLE)
            self.assertEqual(runtime.refresh_local(request).status, STATUS_SOURCE_UNAVAILABLE)
            runtime.boost_local(source.info.bookmaker, ["fixture"])

    def test_fetch_persists_start_failure_even_after_initial_stream_wait(self):
        class Broken(Adapter):
            info = registry.infos()["nike"]

            def start(self):
                release.wait(2)
                raise RuntimeError

            def stream(self):
                raise AssertionError

            def ready(self, live):
                if runner._start_failed:
                    raise AssertionError("ready after start failure")
                return False

        for delayed in (False, True):
            release = threading.Event()
            if not delayed:
                release.set()
            runner = runtime.Runner(Broken(), OddsStore())
            provider = runtime.IngestProvider(runner, live=False, ready_timeout=10)
            kick = runner.kick

            def kick_then_release(wait):
                kick(0 if delayed else wait)
                release.set()

            with self.subTest(delayed=delayed), tempfile.TemporaryDirectory() as tmp, \
                    patch.dict(runtime._RUNNERS, {"nike": runner}, clear=True), \
                    patch.object(runtime, "STATUS_FILE", Path(tmp, "status.json")), \
                    patch.object(runtime, "_last_status", [0.0]), patch.object(runtime, "_written", set()), \
                    patch.object(runner, "kick", kick_then_release):
                runtime.write_status(time.time(), force=True)
                with self.assertLogs("surebet.ingestion", level="ERROR"):
                    started = time.monotonic()
                    self.assertEqual(provider.fetch(), [])
                    self.assertLess(time.monotonic() - started, 2)
                status = json.loads(runtime.STATUS_FILE.read_text())["bookmakers"]["nike"]
                self.assertEqual(status["adapter"], {"state": "start_failed"})
                self.assertEqual(status["collect_errors"], 1)
                self.assertEqual(status["export"], {})

    def test_bad_status_does_not_prevent_other_adapters_reporting(self):

        class Broken(Adapter):
            info = registry.infos()["nike"]

            def status(self):
                raise SystemExit("do not echo")

        ok = Adapter()
        ok.info = registry.infos()["stake"]
        runners = {a.info.key: runtime.Runner(a, OddsStore()) for a in (Broken(), ok)}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(runtime._RUNNERS, runners, clear=True), \
                patch.object(runtime, "_last_status", [0.0]), patch.object(runtime, "_written", set()):
            path = Path(tmp, "status.json")
            with self.assertLogs("surebet.ingestion", level="ERROR") as messages:
                runtime.write_status(5, path=path, force=True)
            books = json.loads(path.read_text())["bookmakers"]
            self.assertEqual(books["nike"]["adapter"]["state"], "status_failed")
            self.assertIn("stake", books)
            self.assertNotIn("do not echo", str(messages.output))

    def test_bad_batch_cannot_overwrite_another_bookmaker(self):
        from .adapter import BatchBuilder
        from .contract import Health

        class WrongIdentity(Adapter):
            info = registry.infos()["nike"]

            def collect(self):
                return [BatchBuilder("FortunaSK", "prematch").build([], Health(True, "connected"))]

        store = OddsStore()
        runner = runtime.Runner(WrongIdentity(), store)
        with self.assertLogs("surebet.ingestion", level="ERROR"):
            runner.pump()
        self.assertFalse(store.catalogue())
        self.assertEqual(runner.errors, 1)

    def test_undeclared_fixture_mode_rejects_whole_batch_before_store(self):
        from .contract import Batch, Fixture, Health, SNAPSHOT

        for live in (False, True):
            with self.subTest(live=live):
                adapter = Adapter()
                adapter.info = registry.BookmakerInfo("sample", "Sample", "Sample", "",
                                                      prematch=not live, live=live)
                store = OddsStore()
                runner = runtime.Runner(adapter, store)
                valid = Fixture("1", "Event", "sport", store.now(), 30, live=live)
                invalid = replace(valid, id="2", live=not live)
                health = Health(True, "connected")
                batch = Batch("Sample", "browser", "epoch", 1, SNAPSHOT, store.now(), health,
                              fixtures=(valid, invalid))
                adapter.collect = lambda b=batch: [b]
                with self.assertLogs("surebet.ingestion", level="ERROR"):
                    runner.pump()
                self.assertEqual(runner.errors, 1)
                self.assertFalse(store.catalogue())
                adapter.collect = lambda b=replace(batch, fixtures=(valid,)): [b]
                runner.pump()
                self.assertIsNotNone(store.entry_fixture("Sample", "browser", "1"))

    def test_empty_remote_never_falls_back_to_local_or_cached_runner(self):
        import os
        import runpy

        with patch.dict(runtime._RUNNERS, {}, clear=True), \
                patch.object(registry, "build", side_effect=AssertionError("local factory")):
            for assignment in ("fortuna=", "fortuna=  ", "fortuna=|", "fortuna= | | ", "fortuna = "):
                with self.subTest(assignment=assignment), patch.dict(os.environ, INGEST_REMOTE=assignment), \
                        patch.dict(runtime._RUNNERS, {}, clear=True):
                    remote = runpy.run_path(config.__file__)["INGEST_REMOTE"]
                    with patch.object(config, "INGEST_REMOTE", remote):
                        with self.assertRaises(registry.AdapterUnavailable):
                            runtime.runner("fortuna")
                        self.assertEqual(runtime.available_runners(["fortuna"]), [])
            local = Adapter()
            local.info = registry.infos()["fortuna"]
            runtime._RUNNERS["fortuna"] = runtime.Runner(local, OddsStore())
            for url in ("", " \t", "|", "https://export.invalid"):
                with self.subTest(url=url), patch.object(config, "INGEST_REMOTE", {"fortuna": url}):
                    self.assertEqual(runtime.available_runners(["fortuna"]), [])
            with patch.object(config, "INGEST_REMOTE", {}), patch.object(config, "INGEST_REQUIRE_REMOTE", True):
                with self.assertRaises(SystemExit):
                    runtime.runner("fortuna")

    def test_explicit_readers_preserve_nike_links_without_calling_factories(self):
        from ..bookmakers.nike import adapter as nike
        from ..bookmakers.fortuna import adapter as fortuna
        from .wire import RemoteAdapter

        urls = {"nike": "https://export.invalid", "fortuna": "https://one.invalid|https://two.invalid"}
        with patch.dict(runtime._RUNNERS, {}, clear=True), patch.object(config, "INGEST_REMOTE", urls), \
                patch.object(nike, "build", side_effect=AssertionError("factory")), \
                patch.object(fortuna, "build", side_effect=AssertionError("factory")):
            reader = runtime.runner("fortuna").adapter
            self.assertIsInstance(reader, RemoteAdapter)
            self.assertEqual(len(reader.urls), 2)
            reader = runtime.runner("nike").adapter
            self.assertEqual(reader.deep_link_capabilities(), nike.NIKE_DEEP_LINK_CAPABILITIES)
            self.assertEqual(reader.url, urls["nike"])
            with patch.dict(config.INGEST_REMOTE, {"nike": "|"}):
                self.assertEqual(runtime.available_runners(["nike"]), [])

    def test_explicit_remote_rejects_producer_as_reader(self):
        from ..bookmakers.nike import adapter as nike

        with patch.dict(runtime._RUNNERS, {}, clear=True), \
                patch.object(config, "INGEST_REMOTE", {"nike": "https://export.invalid"}), \
                patch.object(nike, "REMOTE_ADAPTER", Adapter):
            self.assertEqual(runtime.available_runners(["nike"]), [])

    def test_missing_remote_package_does_not_construct_reader(self):
        with patch.dict(runtime._RUNNERS, {}, clear=True), patch.object(config, "INGEST_REMOTE",
                                                                       {"nike": "https://export.invalid"}):
            with patch.dict(registry.infos(), {"stake": registry.infos()["stake"]}, clear=True):
                self.assertEqual([r.adapter.info.key for r in runtime.available_runners(["nike", "stake"])],
                                 ["stake"])

    def test_only_explicit_legacy_reference_export_can_be_read(self):
        from .wire import RemoteAdapter

        central = bookmaker_config.load_bookmaker_config(env={})
        with patch.dict(runtime._RUNNERS, {}, clear=True), patch.object(config, "INGEST_REMOTE", {}):
            self.assertEqual(runtime.available_runners(["bet365", "chance"]), [])
            with patch.dict(config.INGEST_REMOTE, {"bet365": "https://export.invalid", "chance": "https://export.invalid"}):
                readers = runtime.available_runners(["bet365", "chance"])
                self.assertEqual([r.adapter.info.key for r in readers], ["bet365"])
                self.assertIsInstance(readers[0].adapter, RemoteAdapter)
                disabled = replace(central, authoritative_source="bookmakers.json")
                with patch.object(runtime, "load_bookmaker_config", return_value=disabled):
                    self.assertEqual(runtime.available_runners(["bet365", "chance"]), [])

    def test_default_session_grants_no_execution_and_permanent_limits_hold(self):
        from .. import bookmaker_registry
        from ..execution.pilot_contracts import LIVE_CAPABILITIES
        session = registry.SessionInfo(order=99, sk=True)
        self.assertEqual(getattr(session, "execution_role", None), "FORBIDDEN")
        self.assertFalse(session.allow_explicit_direct)
        self.assertEqual(bookmaker_registry.EXECUTION_ROLES["Stake"], "FORBIDDEN")
        self.assertEqual(bookmaker_registry.EXECUTION_ROLES["Synottip"], "LEG2_ONLY")
        self.assertNotIn("Stake", LIVE_CAPABILITIES)
        self.assertEqual(LIVE_CAPABILITIES["Synottip"].max_leg_order_role, "LEG2_ONLY")

    def test_new_sk_session_reaches_analytics_without_live_or_storno(self):
        subprocess.run([sys.executable, "-c", """
from dataclasses import replace
from surebet.ingestion.registry import BookmakerInfo, SessionInfo, infos
books = infos()
books["new"] = BookmakerInfo("new", "NewSK", "New", "", session=SessionInfo(order=99, sk=True))
books["fortuna"] = replace(books["fortuna"], session=replace(books["fortuna"].session, leg2_only=True))
from surebet.analytics.schemas import get_bookmaker_capabilities
from surebet.execution.live_policy import valid_pair
from surebet.execution.pilot_contracts import LIVE_CAPABILITIES
caps = get_bookmaker_capabilities()
assert "NewSK" in caps and "NewSK" not in LIVE_CAPABILITIES
assert not caps["NewSK"].live_adapter_unlocked and caps["NewSK"].max_leg_order_role == "FORBIDDEN"
assert not valid_pair(("FortunaSK", "NikeSK"), "LIVE")
assert valid_pair(("NikeSK", "FortunaSK"), "LIVE")
assert caps["FortunaSK"].max_leg_order_role == "LEG2_ONLY"
"""], check=True)

    def test_invalid_key_or_missing_build_fails_closed(self):
        from ..bookmakers.nike import adapter as nike
        with patch.object(nike, "build", None):
            with self.assertRaisesRegex(RuntimeError, "nike"):
                registry.build("nike")
        with self.assertRaisesRegex(RuntimeError, "missing"):
            registry.build("missing")
