"""Deterministic regression tests for O(1) `runtime.refresh_local` & `Runner.refresh` fast path.

Proves:
  1. `_current()` and `_source_state()` use O(1) `OddsStore.find_fixture` /
     `source_health` / `sources(fixtures=False)` + `entry_fixture`, NEVER
     triggering full-catalog fixture tuple builds (`_src_fixtures`) or linear
     fixture scans.
  2. `refresh_local` NEVER calls heavy full-catalog `adapter.status()` (which
     runs `review_evidence` across 100k+ markets) on native adapters
     (`FortunaAdapter`, `TiposAdapter`, `MonacoBet`) or adapters with a
     lightweight `refresh_health()`/`health_state()` accessor.
  3. 100% behavioral equivalence for every fail-closed state (`ACCESS_STOP`,
     `BLOCKED`, `STALE`, `NO_DATA`, mixed multi-stream ownership, and legacy
     `status()`-only test adapters).

Run:
    python3 -m surebet.ingestion.tests_refresh_fastpath
"""
from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ..bookmakers.fortuna.adapter import FortunaAdapter
from ..bookmakers.monacobet.adapter import MonacoBet
from ..bookmakers.tipos.adapter import TiposAdapter
from . import runtime
from .adapter import BatchBuilder, BookmakerInfo, Item
from .contract import Fixture, Health, Market, Selection
from .refresh import (
    RefreshCoordinator,
    RefreshRequest,
    STATUS_ERROR,
    STATUS_FRESH_ENOUGH,
    STATUS_REFRESHED,
    STATUS_SOURCE_UNAVAILABLE,
)
from .store import OddsStore
from .transport.http import PoliteHTTP


def _fx(fid: str, at: float, price: float = 2.0, *, live: bool = False) -> Fixture:
    mk = Market(
        "m1",
        "1X2",
        (Selection("s1", "Home", price), Selection("s2", "Away", 2.0)),
        observed_at=at,
        confirmed_at=at,
        max_age=300.0,
    )
    return Fixture(
        fid,
        f"TeamA {fid} - TeamB {fid}",
        "football",
        at,
        300.0,
        (mk,),
        sport="soccer",
        home="TeamA",
        away="TeamB",
        start=at + 3600.0,
        live=live,
        observed_at=at,
    )


def _seed_store(store: OddsStore, bookmaker: str, source: str, fixtures: list[Fixture], health: Health) -> BatchBuilder:
    bb = BatchBuilder(bookmaker, source, store.now)
    batch = bb.build([Item.of(f) for f in fixtures], health)
    assert store.apply(batch).status == "applied"
    return bb


class _CountingStore(OddsStore):
    """Real OddsStore subclass that tracks full-catalog scans vs O(1) lookups."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.src_fixtures_calls = 0
        self.sources_with_fixtures_calls = 0
        self.find_fixture_calls = 0
        self.source_health_calls = 0

    def _src_fixtures(self, src):
        self.src_fixtures_calls += 1
        return super()._src_fixtures(src)

    def sources(self, bookmaker=None, now=None, *, fixtures=True):
        if fixtures:
            self.sources_with_fixtures_calls += 1
        return super().sources(bookmaker, now, fixtures=fixtures)

    def find_fixture(self, bookmaker, fixture_id, now=None):
        self.find_fixture_calls += 1
        return super().find_fixture(bookmaker, fixture_id, now)

    def source_health(self, bookmaker, now=None):
        self.source_health_calls += 1
        return super().source_health(bookmaker, now)


class RefreshFastPathTests(unittest.TestCase):
    def setUp(self) -> None:
        # Fresh coordinator per test to prevent cooldown bleed across tests.
        self._coord_patch = patch.object(
            runtime, "_REFRESH_COORDINATOR", RefreshCoordinator(cooldown_sec=0.0)
        )
        self._coord_patch.start()

    def tearDown(self) -> None:
        self._coord_patch.stop()

    def test_o1_store_lookup_and_zero_full_catalog_scan_single_stream(self) -> None:
        now = time.time()
        store = _CountingStore(identity_index=True)
        fixtures = [_fx(f"fx_{i}", now - 2.0, price=2.0) for i in range(400)]
        bb = _seed_store(store, "FortunaSK", "prematch", fixtures, Health(True, "ok", (), 60.0))

        class _FastAdapter:
            info = BookmakerInfo("fortuna", "FortunaSK", "fortuna", "https://ifortuna.sk", True, False)

            def __init__(self):
                self._stop = threading.Event()
                self._engine = SimpleNamespace(http=None)
                self.refresh_calls = 0

            def status(self):
                raise AssertionError("heavy adapter.status() must NOT be called during refresh_local!")

            def refresh(self, fixture_id, *, market_ids=None, deadline_ms=None, force_fresh=False):
                self.refresh_calls += 1
                updated = _fx(fixture_id, time.time(), price=2.45)
                assert store.apply(bb.build([Item.of(f) if f.id != fixture_id else Item.of(updated) for f in fixtures],
                                            Health(True, "ok", (), 60.0))).status == "applied"
                return True

            def collect(self):
                return []

        adapter = _FastAdapter()
        runner = runtime.Runner(adapter, store)
        runner._started = True

        with patch.dict(runtime._RUNNERS, {"fortuna": runner}, clear=True):
            # 1) fresh_enough path
            r1 = runtime.refresh_local(
                RefreshRequest("FortunaSK", "fx_350", market_ids=("m1",), selection_ids=("s1",), max_confirmed_age_sec=15.0)
            )
            self.assertEqual(r1.status, STATUS_FRESH_ENOUGH, r1)
            self.assertEqual(r1.source_state, "HEALTHY")
            self.assertEqual(adapter.refresh_calls, 0)
            self.assertEqual(store.src_fixtures_calls, 0)
            self.assertEqual(store.sources_with_fixtures_calls, 0)
            self.assertGreaterEqual(store.find_fixture_calls, 1)
            self.assertGreaterEqual(store.source_health_calls, 1)

            # 2) force_fresh path (calls _source_state before & after + _current before & after)
            r2 = runtime.refresh_local(
                RefreshRequest("FortunaSK", "fx_350", market_ids=("m1",), selection_ids=("s1",), force_fresh=True)
            )
            self.assertEqual(r2.status, STATUS_REFRESHED, r2)
            self.assertEqual(r2.source_state, "HEALTHY")
            self.assertEqual(r2.markets["m1"]["prices"]["s1"], 2.45)
            self.assertEqual(adapter.refresh_calls, 1)
            self.assertEqual(store.src_fixtures_calls, 0)
            self.assertEqual(store.sources_with_fixtures_calls, 0)

            # 3) Runner.refresh() also stays O(1)
            r3 = runner.refresh(
                RefreshRequest("FortunaSK", "fx_350", market_ids=("m1",), selection_ids=("s1",), max_confirmed_age_sec=15.0)
            )
            self.assertEqual(r3.status, STATUS_FRESH_ENOUGH, r3)
            self.assertEqual(store.src_fixtures_calls, 0)
            self.assertEqual(store.sources_with_fixtures_calls, 0)

    def test_real_fortuna_adapter_skips_heavy_status_and_fails_closed(self) -> None:
        now = time.time()
        with tempfile.TemporaryDirectory() as tmp:
            stop_file = Path(tmp) / "ACCESS-STOP"

            class _NoNetSession:
                headers = {}

                def get(self, *a, **kw):
                    raise AssertionError("No HTTP requests allowed in offline test")

            http = PoliteHTTP(
                "https://ifortuna.sk", {}, name="fortuna", session=_NoNetSession(),
                rate_wait=lambda k, i: None, redirects=False,
            )
            http._stop_file = stop_file

            class _FakeEngine:
                def __init__(self, http_client):
                    self.http = http_client

                def refresh_fixture(self, fid):
                    return True

                def view(self, fid):
                    return None

            ad = FortunaAdapter(_FakeEngine(http), threads=False)
            store = _CountingStore(identity_index=True)
            _seed_store(store, ad.info.bookmaker, "prematch", [_fx("f1", now - 2.0)], Health(True, "ok", (), 60.0))
            runner = runtime.Runner(ad, store)
            runner._started = True

            def _poison(*a, **kw):
                raise AssertionError("FortunaAdapter.status()/review_evidence() must NOT run during refresh_local!")

            with patch.dict(runtime._RUNNERS, {"fortuna": runner}, clear=True), \
                 patch.object(ad, "status", side_effect=_poison), \
                 patch.object(ad, "review_evidence", side_effect=_poison):
                r_ok = runtime.refresh_local(
                    RefreshRequest("FortunaSK", "f1", market_ids=("m1",), max_confirmed_age_sec=15.0)
                )
                self.assertEqual(r_ok.status, STATUS_FRESH_ENOUGH, r_ok)
                self.assertEqual(r_ok.source_state, "HEALTHY")
                self.assertEqual(store.src_fixtures_calls, 0)

                # ACCESS-STOP file -> fail-closed ACCESS_STOP with 0 status() calls and 0 refresh calls.
                stop_file.write_text("HTTP 403\n", encoding="utf-8")
                r_stop = runtime.refresh_local(
                    RefreshRequest("FortunaSK", "f1", market_ids=("m1",), force_fresh=True)
                )
                self.assertEqual(r_stop.status, STATUS_SOURCE_UNAVAILABLE)
                self.assertEqual(r_stop.source_state, "ACCESS_STOP")

                # Remove stop file & clear terminal flag, then test adapter.stop() fail-closed.
                stop_file.unlink()
                http._terminal = False
                ad.stop()
                r_stopped = runtime.refresh_local(
                    RefreshRequest("FortunaSK", "f1", market_ids=("m1",), force_fresh=True)
                )
                self.assertEqual(r_stopped.status, STATUS_SOURCE_UNAVAILABLE)
                self.assertEqual(r_stopped.source_state, "ACCESS_STOP")

    def test_real_tipos_adapter_skips_heavy_status_and_fails_closed(self) -> None:
        now = time.time()
        with tempfile.TemporaryDirectory() as tmp:
            stop_file = Path(tmp) / "ACCESS-STOP"

            class _NoNetSession:
                headers = {}

                def post(self, *a, **kw):
                    raise AssertionError("No HTTP requests allowed in offline test")

            http = PoliteHTTP(
                "https://www.etipos.sk", {}, name="tipos", session=_NoNetSession(),
                rate_wait=lambda k, i: None, redirects=False,
            )
            http._stop_file = stop_file
            fake_client = SimpleNamespace(http=http, stats=lambda: {})
            ad = TiposAdapter(fake_client, live_sec=0.0, threads=False)
            store = _CountingStore(identity_index=True)
            _seed_store(store, ad.info.bookmaker, "prematch", [_fx("t1", now - 2.0)], Health(True, "ok", (), 60.0))
            runner = runtime.Runner(ad, store)
            runner._started = True

            def _poison(*a, **kw):
                raise AssertionError("TiposAdapter.status() must NOT run during refresh_local!")

            with patch.dict(runtime._RUNNERS, {"tipos": runner}, clear=True), \
                 patch.object(ad, "status", side_effect=_poison):
                r_ok = runtime.refresh_local(
                    RefreshRequest("Tipos", "t1", market_ids=("m1",), max_confirmed_age_sec=15.0)
                )
                self.assertEqual(r_ok.status, STATUS_FRESH_ENOUGH, r_ok)
                self.assertEqual(r_ok.source_state, "HEALTHY")
                self.assertEqual(store.src_fixtures_calls, 0)

                # _blocked -> BLOCKED fail-closed
                ad._blocked = "403"
                r_blk = runtime.refresh_local(RefreshRequest("Tipos", "t1", force_fresh=True))
                self.assertEqual(r_blk.status, STATUS_SOURCE_UNAVAILABLE)
                self.assertEqual(r_blk.source_state, "BLOCKED")
                ad._blocked = None

                # ACCESS-STOP file -> ACCESS_STOP fail-closed
                stop_file.write_text("HTTP 302\n", encoding="utf-8")
                r_as = runtime.refresh_local(RefreshRequest("Tipos", "t1", force_fresh=True))
                self.assertEqual(r_as.status, STATUS_SOURCE_UNAVAILABLE)
                self.assertEqual(r_as.source_state, "ACCESS_STOP")

                # _stop event -> ACCESS_STOP fail-closed
                stop_file.unlink()
                http._terminal = False
                ad._stop.set()
                r_st = runtime.refresh_local(RefreshRequest("Tipos", "t1", force_fresh=True))
                self.assertEqual(r_st.status, STATUS_SOURCE_UNAVAILABLE)
                self.assertEqual(r_st.source_state, "ACCESS_STOP")

    def test_real_monacobet_adapter_skips_status_and_fails_closed(self) -> None:
        now = time.time()
        with tempfile.TemporaryDirectory() as tmp:
            stop_file = Path(tmp) / "ACCESS-STOP"
            fake_client = SimpleNamespace(stats=lambda: {})
            ad = MonacoBet(fake_client, stop_file=stop_file)
            store = _CountingStore(identity_index=True)
            _seed_store(store, ad.info.bookmaker, "prematch", [_fx("m1", now - 2.0)], Health(True, "ok", (), 60.0))
            runner = runtime.Runner(ad, store)
            runner._started = True

            with patch.dict(runtime._RUNNERS, {"monacobet": runner}, clear=True), \
                 patch.object(ad, "status", side_effect=AssertionError("MonacoBet.status() should not run")):
                r_ok = runtime.refresh_local(
                    RefreshRequest("MonacoBetSK", "m1", market_ids=("m1",), max_confirmed_age_sec=15.0)
                )
                self.assertEqual(r_ok.status, STATUS_FRESH_ENOUGH, r_ok)

                stop_file.write_text("blocked\n", encoding="utf-8")
                r_blk = runtime.refresh_local(RefreshRequest("MonacoBetSK", "m1", force_fresh=True))
                self.assertEqual(r_blk.status, STATUS_SOURCE_UNAVAILABLE)
                self.assertEqual(r_blk.source_state, "ACCESS_STOP")

                stop_file.unlink()
                ad.done.set()
                r_done = runtime.refresh_local(RefreshRequest("MonacoBetSK", "m1", force_fresh=True))
                self.assertEqual(r_done.status, STATUS_SOURCE_UNAVAILABLE)
                self.assertEqual(r_done.source_state, "ACCESS_STOP")

    def test_lightweight_refresh_health_accessor_and_legacy_status_fallback(self) -> None:
        now = time.time()
        store = _CountingStore(identity_index=True)
        _seed_store(store, "CustomBook", "prematch", [_fx("c1", now - 2.0)], Health(True, "ok", (), 60.0))

        # 1) Explicit refresh_health() skips status()
        class _AccessorAdapter:
            info = BookmakerInfo("custom", "CustomBook", "custom", "https://custom.example", True, False)

            def __init__(self):
                self.state = ("HEALTHY", True)

            def refresh_health(self):
                return self.state

            def status(self):
                raise AssertionError("status() must not be called when refresh_health() exists")

        ad = _AccessorAdapter()
        runner = SimpleNamespace(adapter=ad, store=store, pump=lambda: None)
        with patch.dict(runtime._RUNNERS, {"custom": runner}, clear=True):
            r_ok = runtime.refresh_local(
                RefreshRequest("CustomBook", "c1", market_ids=("m1",), max_confirmed_age_sec=15.0)
            )
            self.assertEqual(r_ok.status, STATUS_FRESH_ENOUGH)

            ad.state = ("BLOCKED", False)
            r_blk = runtime.refresh_local(RefreshRequest("CustomBook", "c1", force_fresh=True))
            self.assertEqual(r_blk.status, STATUS_SOURCE_UNAVAILABLE)
            self.assertEqual(r_blk.source_state, "BLOCKED")

            # Also supports Health return value
            ad.state = Health(False, "stopped", ("op stop",))
            r_h = runtime.refresh_local(RefreshRequest("CustomBook", "c1", force_fresh=True))
            self.assertEqual(r_h.status, STATUS_SOURCE_UNAVAILABLE)
            self.assertEqual(r_h.source_state, "ACCESS_STOP")

        # 2) Legacy status()-only adapter still falls back to status()
        class _LegacyAdapter:
            info = BookmakerInfo("custom", "CustomBook", "custom", "https://custom.example", True, False)

            def __init__(self):
                self.st = {"stopped": True}

            def status(self):
                return self.st

        ad_leg = _LegacyAdapter()
        runner_leg = SimpleNamespace(adapter=ad_leg, store=store, pump=lambda: None)
        with patch.dict(runtime._RUNNERS, {"custom": runner_leg}, clear=True):
            r_s = runtime.refresh_local(RefreshRequest("CustomBook", "c1", force_fresh=True))
            self.assertEqual(r_s.status, STATUS_SOURCE_UNAVAILABLE)
            self.assertEqual(r_s.source_state, "ACCESS_STOP")

            ad_leg.st = {"blocked": "403"}
            r_b = runtime.refresh_local(RefreshRequest("CustomBook", "c1", force_fresh=True))
            self.assertEqual(r_b.status, STATUS_SOURCE_UNAVAILABLE)
            self.assertEqual(r_b.source_state, "BLOCKED")

    def test_store_fail_closed_states_and_multistream_ownership_without_scans(self) -> None:
        now = time.time()

        class _StubAdapter:
            info = BookmakerInfo("tipos", "Tipos", "tipos", "https://etipos.sk", True, True)

            def __init__(self):
                self._stop = threading.Event()
                self._blocked = None
                self.refresh_calls = 0

            def _is_access_stopped(self):
                return False

            def refresh(self, *a, **kw):
                self.refresh_calls += 1
                return False

            def status(self):
                raise AssertionError("status() must not be called")

        # Empty store -> NO_DATA
        ad = _StubAdapter()
        empty_store = _CountingStore(identity_index=True)
        with patch.dict(runtime._RUNNERS, {"tipos": SimpleNamespace(adapter=ad, store=empty_store)}, clear=True):
            r = runtime.refresh_local(RefreshRequest("Tipos", "x1", force_fresh=True))
            self.assertEqual(r.status, STATUS_SOURCE_UNAVAILABLE)
            self.assertEqual(r.source_state, "NO_DATA")
            self.assertEqual(ad.refresh_calls, 0)

        # Single-stream states on real OddsStore
        for st_name, usable, expected_label in (
            ("ok", True, "HEALTHY"),
            ("stale", False, "STALE"),
            ("paused", False, "STALE"),
            ("blocked", False, "BLOCKED"),
            ("no_data", False, "NO_DATA"),
            ("stopped", False, "ACCESS_STOP"),
        ):
            ad.refresh_calls = 0
            st = _CountingStore(identity_index=True)
            _seed_store(st, "Tipos", "prematch", [_fx("f1", now - 2.0)], Health(usable, st_name, (), 60.0))
            with patch.dict(runtime._RUNNERS, {"tipos": SimpleNamespace(adapter=ad, store=st)}, clear=True):
                res = runtime.refresh_local(RefreshRequest("Tipos", "f1", force_fresh=True))
                self.assertEqual(res.status, STATUS_ERROR if usable else STATUS_SOURCE_UNAVAILABLE, (st_name, res))
                self.assertEqual(res.source_state, expected_label, (st_name, res))
                self.assertEqual(ad.refresh_calls, int(usable))
                self.assertEqual(st.src_fixtures_calls, 0)
                self.assertEqual(st.sources_with_fixtures_calls, 0)

        # Expired-TTL silent stream (usable=False despite health.state=="ok") -> STALE fail-closed
        ad.refresh_calls = 0
        clk = [now]
        ttl_store = _CountingStore(clock=lambda: clk[0], identity_index=True)
        _seed_store(ttl_store, "Tipos", "prematch", [_fx("f_ttl", now - 2.0)], Health(True, "ok", (), 10.0))
        clk[0] = now + 30.0
        with patch.dict(runtime._RUNNERS, {"tipos": SimpleNamespace(adapter=ad, store=ttl_store)}, clear=True):
            r_ttl = runtime.refresh_local(RefreshRequest("Tipos", "f_ttl", force_fresh=True))
            self.assertEqual(r_ttl.status, STATUS_SOURCE_UNAVAILABLE)
            self.assertEqual(r_ttl.source_state, "STALE")
            self.assertEqual(ad.refresh_calls, 0)
            self.assertEqual(ttl_store.src_fixtures_calls, 0)
            self.assertEqual(ttl_store.sources_with_fixtures_calls, 0)

        # Multi-stream mixed ownership: prematch is stopped owning "held_pre", live is usable owning "held_live"
        mixed_store = _CountingStore(identity_index=True)
        _seed_store(mixed_store, "Tipos", "prematch", [_fx("held_pre", now - 2.0)], Health(False, "stopped", (), 60.0))
        _seed_store(
            mixed_store, "Tipos", "live", [_fx("held_live", now - 2.0, live=True)], Health(True, "ok", (), 60.0)
        )
        with patch.dict(runtime._RUNNERS, {"tipos": SimpleNamespace(adapter=ad, store=mixed_store)}, clear=True):
            ad.refresh_calls = 0
            r_pre = runtime.refresh_local(RefreshRequest("Tipos", "held_pre", force_fresh=True))
            self.assertEqual(r_pre.status, STATUS_SOURCE_UNAVAILABLE)
            self.assertEqual(r_pre.source_state, "ACCESS_STOP")
            self.assertEqual(ad.refresh_calls, 0)
            self.assertEqual(mixed_store.src_fixtures_calls, 0)
            self.assertEqual(mixed_store.sources_with_fixtures_calls, 0)

            r_live = runtime.refresh_local(RefreshRequest("Tipos", "held_live", force_fresh=True))
            self.assertEqual(r_live.status, STATUS_ERROR)
            self.assertEqual(r_live.source_state, "HEALTHY")
            self.assertEqual(ad.refresh_calls, 1)
            self.assertEqual(mixed_store.src_fixtures_calls, 0)
            self.assertEqual(mixed_store.sources_with_fixtures_calls, 0)


def run() -> None:
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(RefreshFastPathTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise SystemExit(1)


if __name__ == "__main__":
    run()
