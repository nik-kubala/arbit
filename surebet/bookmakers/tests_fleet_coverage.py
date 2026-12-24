"""Deterministic unit & integration tests for R19 Phase 2 fleet coverage fixes.

Covers:
1. NikeSK (`cdp_source.py`): 30s TTL / mutation-version cached `market_review_evidence` in `status()`
   and zero-churn 1s `collect()` fast path + `_fx_cache` identity preservation for mutated fixtures.
2. FortunaSK (`fortuna/adapter.py`, `fortuna/prematch.py`): cached `review_evidence(limit=40)` in
   `status()`, `_PriorityFortunaHTTP` C4 preemption + `allow_redirects=False` fail-closed guard,
   and `deadline_at` propagation through `refresh_fixture_detailed` -> `_fetch_unit` -> HTTP.
3. Tipos (`tipos/adapter.py`): cached `collect_review_evidence` (30s TTL / version key) executed
   OUTSIDE `self._lock`, and bounded `_repair_short` batch (`REPAIR_SHORT_BATCH=6`) with fair rotation.
4. MonacoBetSK (`monacobet/adapter.py`): `"prematch": {"http": stats}` telemetry wiring verified
   end-to-end against `inspector.rates.native`, `inspector.quality.request_rate`, `native_inputs`,
   and `bandwidth.native`, plus `PrematchFreshnessPolicy` 300s alignment without editing `mapping.py`.
"""
from __future__ import annotations

import gzip
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ..fortuna.api import BASE as FORTUNA_BASE, FortunaHTTP
from ..fortuna.prematch import PrematchConfig, PrematchEngine
from ..ingestion.freshness import LEGACY_MODE, PrematchFreshnessPolicy, UNIFIED_300S_MODE
from ..ingestion.transport.http import PoliteHTTP
from ..inspector import bandwidth, quality, rates


# --------------------------------------------------------------------------- 1. NikeSK


def test_nike_market_review_cache_and_zero_churn_collect():
    from .nike import cdp_source as nike_cdp

    now = [1_795_000_000.0]
    src = nike_cdp.CaptureSource(clock=lambda: now[0])

    fix_path = Path(__file__).parent / "nike" / "fixtures" / "prematch.json.gz"
    fixture_data = json.loads(gzip.decompress(fix_path.read_bytes()).decode("utf-8"))
    detail_payload = fixture_data["details"][0]
    eid = str(detail_payload["sportEvents"][0]["sportEventId"])
    detail_url = f"https://www.nike.sk/api-gw/nikeone/v1/boxes/extended/sport-event-id?sportEventId={eid}"

    review_calls = 0
    real_review = nike_cdp.market_review_evidence

    def spy_review(fixtures, *, limit=25):
        nonlocal review_calls
        review_calls += 1
        return real_review(fixtures, limit=limit)

    with patch.object(nike_cdp, "market_review_evidence", side_effect=spy_review):
        # Startup status at mutation 0 caches empty result.
        st0 = src.status()
        assert st0["market_review"] == []
        assert review_calls == 1
        # Repeated status with no mutations stays cached.
        now[0] += 5.0
        src.status()
        assert review_calls == 1
        # First real ingest transitions 0 -> >0 and immediately refreshes cache.
        assert src.accept({"url": detail_url, "body": None, "data": detail_payload, "captured_at": now[0]}) is None
        st1 = src.status()
        assert review_calls == 2
        assert isinstance(st1["market_review"], list)
        # Subsequent mutations within 30s TTL reuse cached review without re-scanning.
        now[0] += 10.0
        assert src.accept({"url": detail_url, "body": None, "data": detail_payload, "captured_at": now[0]}) is None
        src.status()
        src.status()
        assert review_calls == 2, f"expected 30s TTL hit, got {review_calls} calls"
        # After >= 30s with new mutations, recomputes once.
        now[0] += 21.0
        src.status()
        assert review_calls == 3
        # Without further mutations, stays cached even past another 30s.
        now[0] += 60.0
        src.status()
        assert review_calls == 3
        # Clock rollback (< cached_at) after a new mutation must NOT falsely hit TTL!
        now[0] -= 10.0
        assert src.accept({"url": detail_url, "body": None, "data": detail_payload, "captured_at": now[0]}) is None
        src.status()
        assert review_calls == 4, f"clock rollback must invalidate TTL on new mutation, got {review_calls}"

    # Verify zero-churn 1s collect() even for replaced (SUSPENDED/missing_at) fixtures.
    src._details[eid].missing_at = now[0] - 5.0
    src._mutations += 1
    b1 = src.collect()
    assert len(b1) == 1
    fx_first = src._fixture(eid)
    assert fx_first.status == nike_cdp.SUSPENDED

    same_content_calls = 0
    market_times_calls = 0
    real_same = nike_cdp._same_content
    real_mt = nike_cdp.market_times

    def spy_same(a, b):
        nonlocal same_content_calls
        same_content_calls += 1
        return real_same(a, b)

    def spy_mt(fx):
        nonlocal market_times_calls
        market_times_calls += 1
        return real_mt(fx)

    with patch.object(nike_cdp, "_same_content", side_effect=spy_same), \
         patch.object(nike_cdp, "market_times", side_effect=spy_mt):
        # Multiple 1s pump ticks with no mutations -> zero _same_content and zero market_times calls.
        for _ in range(5):
            now[0] += 1.0
            assert src._fixture(eid) is fx_first, "_fx_cache must preserve Fixture identity for suspended/closed fixtures"
            src.collect()
        assert same_content_calls == 0, f"unexpected _same_content churn: {same_content_calls}"
        assert market_times_calls == 0, f"unexpected market_times churn: {market_times_calls}"


# --------------------------------------------------------------------------- 2. FortunaSK


class _FakeResp:
    def __init__(self, status: int, body=None, headers: dict | None = None):
        self.status_code = status
        self._body = b"" if body is None else json.dumps(body).encode("utf-8")
        self.headers = headers or {"Content-Type": "application/json"}
        self.history = []
        self.request = None
        self.raw = None
        self.closed = False

    def iter_content(self, chunk_size=65536):
        yield self._body

    def close(self):
        self.closed = True


def test_fortuna_review_cache():
    from .fortuna import adapter as fortuna_adapter

    now = [1_795_000_000.0]
    ver = [0]

    class FakeEngine:
        cfg = SimpleNamespace(workers=4, overview_refresh=False, markets="detail")
        http = None

        def views(self):
            return []

        def status(self):
            return {"state": "OK"}

        def market_version(self):
            return ver[0]

    ad = fortuna_adapter.FortunaAdapter(FakeEngine(), clock=lambda: now[0], threads=False)
    calls = 0

    def spy_ev(views, *, limit=200):
        nonlocal calls
        calls += 1
        return [{"key": f"v{ver[0]}", "limit": limit}]

    with patch.object(fortuna_adapter, "review_evidence", side_effect=spy_ev):
        r0 = ad.status()["market_review"]
        assert calls == 1 and r0[0]["key"] == "v0"
        # Same version -> cache hit.
        now[0] += 40.0
        assert ad.status()["market_review"] == r0 and calls == 1
        # First real version 0 -> 1 refreshes immediately.
        ver[0] = 1
        r1 = ad.status()["market_review"]
        assert calls == 2 and r1[0]["key"] == "v1"
        # Subsequent mutations within 30s TTL stay cached (two status() per revalidation = 0 scans!).
        ver[0] = 2
        now[0] += 5.0
        assert ad.status()["market_review"] == r1
        assert ad.status()["market_review"] == r1
        assert calls == 2
        # After 30s TTL expires with new version, refreshes once.
        now[0] += 26.0
        r2 = ad.status()["market_review"]
        assert calls == 3 and r2[0]["key"] == "v2"
        # Clock rollback (< cached_at) with a new version must NOT falsely hit TTL!
        ver[0] = 3
        now[0] -= 5.0
        r3 = ad.status()["market_review"]
        assert calls == 4 and r3[0]["key"] == "v3"

    # Concurrent out-of-order status() race: slower ver=1 finishing AFTER faster ver=2 must NOT overwrite cache!
    now_race = [1_795_001_000.0]
    ver_race = [1]

    class RaceEngine:
        cfg = SimpleNamespace(workers=4, overview_refresh=False, markets="detail")
        http = None

        def views(self):
            return []

        def status(self):
            return {"state": "OK"}

        def market_version(self):
            return ver_race[0]

    ad_race = fortuna_adapter.FortunaAdapter(RaceEngine(), clock=lambda: now_race[0], threads=False)
    a_entered = threading.Event()
    a_release = threading.Event()
    a_rows: list = []
    b_rows: list = []
    race_calls = [0]

    def race_ev(views, *, limit=200):
        race_calls[0] += 1
        idx = race_calls[0]
        if idx == 1:
            a_entered.set()
            assert a_release.wait(timeout=3.0)
            return [{"stale": 1}]
        return [{"fresh": 2}]

    with patch.object(fortuna_adapter, "review_evidence", side_effect=race_ev):
        t_a = threading.Thread(target=lambda: a_rows.extend(ad_race.status()["market_review"]))
        t_a.start()
        assert a_entered.wait(timeout=2.0)

        ver_race[0] = 2
        now_race[0] += 1.0
        b_rows.extend(ad_race.status()["market_review"])
        assert b_rows == [{"fresh": 2}]

        a_release.set()
        t_a.join(timeout=3.0)
        assert a_rows == [{"stale": 1}]

        # Subsequent status() within 30s MUST still serve fresh ver=2 rows, NOT overwritten stale ver=1!
        after_rows = ad_race.status()["market_review"]
        assert after_rows == [{"fresh": 2}], f"Fortuna review cache regressed to stale rows: {after_rows}"
        assert race_calls[0] == 2

    # Unversioned mock engine (no market_version): older now finishing after newer now must NOT overwrite cache.
    now_nv = [1_795_002_000.0]

    class UnversionedEngine:
        cfg = SimpleNamespace(workers=4, overview_refresh=False, markets="detail")
        http = None

        def views(self):
            return []

        def status(self):
            return {"state": "OK"}

    ad_nv = fortuna_adapter.FortunaAdapter(UnversionedEngine(), clock=lambda: now_nv[0], threads=False)
    nv_entered = threading.Event()
    nv_release = threading.Event()
    nv_calls = [0]

    def nv_ev(views, *, limit=200):
        nv_calls[0] += 1
        if nv_calls[0] == 1:
            nv_entered.set()
            assert nv_release.wait(timeout=3.0)
            return [{"old_ts": 1}]
        return [{"new_ts": 2}]

    with patch.object(fortuna_adapter, "review_evidence", side_effect=nv_ev):
        t_nv = threading.Thread(target=lambda: ad_nv.status())
        t_nv.start()
        assert nv_entered.wait(timeout=2.0)
        now_nv[0] += 2.0
        assert ad_nv.status()["market_review"] == [{"new_ts": 2}]
        nv_release.set()
        t_nv.join(timeout=3.0)
        assert ad_nv.status()["market_review"] == [{"new_ts": 2}]
        assert nv_calls[0] == 2


def test_fortuna_priority_http_preemption_redirects_and_deadline():
    from .fortuna.adapter import _PriorityFortunaHTTP

    # 1) Redirect fail-closed preserved (`allow_redirects=False` -> 302 blocks without following).
    seen_kw: list[dict] = []

    class RedirectSession:
        headers: dict = {}

        def get(self, url, **kw):
            seen_kw.append(kw)
            return _FakeResp(302, headers={"Location": "https://offline.ifortuna.sk/maintenance"})

    http_redir = _PriorityFortunaHTTP(
        FORTUNA_BASE, min_interval=0.0, lane="prematch", session=RedirectSession(),
        rate_wait=lambda k, i: None, max_in_flight=2,
    )
    assert isinstance(http_redir, FortunaHTTP)
    res_redir = http_redir.get("/markets/api/v1_0/fixture/f1/markets", endpoint="detail")
    assert not res_redir.ok and res_redir.status == 302
    assert seen_kw[0].get("allow_redirects") is False
    assert http_redir.paused(), "HTTP 302 must pause/fail-closed"

    # 2) Priority preemption: urgent C4 request jumps ahead of queued background workers while respecting max_in_flight=1.
    gate = threading.Event()
    first_entered = threading.Event()
    order: list[str] = []
    order_lock = threading.Lock()
    active = [0]
    max_active = [0]

    class OrderedSession:
        headers: dict = {}

        def get(self, url, **kw):
            with order_lock:
                active[0] += 1
                max_active[0] = max(max_active[0], active[0])
            tag = url.rsplit("/", 1)[-1]
            if tag == "bg0":
                first_entered.set()
                gate.wait(timeout=3.0)
            with order_lock:
                order.append(tag)
                active[0] -= 1
            return _FakeResp(200, [])

    http = _PriorityFortunaHTTP(
        FORTUNA_BASE, min_interval=0.0, lane="prematch", session=OrderedSession(),
        rate_wait=lambda k, i: None, max_in_flight=1,
    )

    def run_bg(tag):
        r = http.get(f"/{tag}", endpoint="detail")
        assert r.ok

    def run_urgent(tag):
        with http.priority(deadline_ms=2000):
            r = http.get(f"/{tag}", endpoint="detail")
            assert r.ok

    t_bg0 = threading.Thread(target=run_bg, args=("bg0",))
    t_bg0.start()
    assert first_entered.wait(timeout=2.0)

    # Queue two background workers behind bg0.
    bg_threads = [threading.Thread(target=run_bg, args=(f"bg{i}",)) for i in (1, 2)]
    for t in bg_threads:
        t.start()
    deadline = time.monotonic() + 2.0
    while http.c4_stats()["background"] < 2 and time.monotonic() < deadline:
        time.sleep(0.005)
    assert http.c4_stats()["background"] == 2

    # Now enqueue urgent C4 verify — must jump ahead of bg1 and bg2!
    t_urg = threading.Thread(target=run_urgent, args=("urgent1",))
    t_urg.start()
    while http.c4_stats()["pending"] < 1 and time.monotonic() < deadline:
        time.sleep(0.005)

    gate.set()
    t_bg0.join(timeout=3.0)
    t_urg.join(timeout=3.0)
    for t in bg_threads:
        t.join(timeout=3.0)

    assert max_active[0] == 1, f"max_in_flight=1 breached: {max_active[0]}"
    assert order[:2] == ["bg0", "urgent1"], f"urgent C4 must preempt queued background requests, got {order}"
    assert set(order[2:]) == {"bg1", "bg2"}
    assert http.c4_stats()["admitted"] == 1

    # 3) Deadline propagation in PrematchEngine.refresh_fixture_detailed -> _fetch_unit -> _PriorityFortunaHTTP:
    #    expired deadline skips HTTP request (and 404 overview fallback past deadline returns timeout).
    fake_now = [10_000.0]
    http_calls: list[str] = []

    class ClockAdvancingSession:
        headers: dict = {}

        def get(self, url, **kw):
            http_calls.append(url)
            # Simulate a 404 on detail that takes 600ms (past 500ms deadline) -> must NOT fire overview fallback!
            fake_now[0] += 0.6
            return _FakeResp(404, {})

    http_dl = _PriorityFortunaHTTP(
        FORTUNA_BASE, min_interval=0.0, lane="prematch", session=ClockAdvancingSession(),
        clock=lambda: fake_now[0], rate_wait=lambda k, i: None, max_in_flight=2,
    )
    eng = PrematchEngine(http_dl, PrematchConfig(workers=2), clock=lambda: fake_now[0])
    # Seed a schedulable PREMATCH fixture directly into engine state via _apply_sports/_tournaments/_listing.
    from ..fortuna.model import Fixture as FFixture, Participant
    from ..fortuna.prematch import _FixtureState

    fid = "ufo:mtch:dl1"
    eng._fixtures[fid] = _FixtureState(
        fixture=FFixture(
            id=fid, sport_id="ufo:sprt:00", category_id="ufo:cat:1", tournament_id="ufo:trnm:1",
            kind="PREMATCH", name="A - B",
            participants=(Participant("p1", "A", "HOME"), Participant("p2", "B", "AWAY")),
            start_ms=int((fake_now[0] + 3600) * 1000), status="ACTIVE",
            has_markets=True, total_market_count=5,
            sport_seo="futbal", category_seo="sk", tournament_seo="liga", seo="a-b",
            received_at=fake_now[0],
        ),
        seen_at=fake_now[0],
    )
    res_to = eng.refresh_fixture_detailed(fid, deadline_ms=500, force_fresh=True)
    assert res_to["status"] == "timeout" and res_to["error"] == "deadline_exceeded", res_to
    assert len(http_calls) == 1 and "overview" not in http_calls[0], \
        f"404 past deadline must NOT issue overview fallback: {http_calls}"


# --------------------------------------------------------------------------- 3. Tipos


def test_tipos_review_cache_outside_lock_and_bounded_repair():
    from .tipos import adapter as tipos_adapter
    from .tipos import api as tipos_api
    from .tipos.tests import CAPTURE_AT, Clock, FakeClient, adapter_for

    clock = Clock(CAPTURE_AT)
    client = FakeClient(("31",), clock, live=None)
    ad = adapter_for(client, clock, fast_cycle_sec=0, live_sec=0)

    lock_held_during_scan: list[bool] = []
    scan_calls = 0
    real_collect = tipos_adapter.mapping.collect_review_evidence

    def spy_collect(fixtures, *, max_groups=40):
        nonlocal scan_calls
        scan_calls += 1
        lock_held_during_scan.append(ad._lock.locked())
        return real_collect(fixtures, max_groups=max_groups)

    with patch.object(tipos_adapter.mapping, "collect_review_evidence", side_effect=spy_collect):
        # Empty state -> 1 call, outside lock.
        ad.status()
        assert scan_calls == 1 and lock_held_during_scan == [False]
        # Full cycle populates fixtures -> version transitions 0 -> >0 -> refreshes once, outside lock.
        ad.cycle()
        ad.status()
        assert scan_calls == 2 and lock_held_during_scan == [False, False]
        # Repeated status() calls within 30s TTL (e.g. twice per refresh) hit cache -> 0 scans!
        clock.t += 5
        ad.status()
        ad.status()
        assert scan_calls == 2
        # Mutation within 30s TTL still serves cached review without scanning.
        clock.t += 10
        ad.cycle()
        ad.status()
        assert scan_calls == 2
        # After 30s TTL expires, recomputes once outside lock.
        clock.t += 20
        ad.status()
        assert scan_calls == 3 and all(not held for held in lock_held_during_scan)
        # Distinct max_groups keys do NOT collide in cache.
        r10 = ad._cached_review_evidence(clock.t, max_groups=10)
        assert scan_calls == 4 and len(r10) <= 10
        ad._cached_review_evidence(clock.t, max_groups=10)
        assert scan_calls == 4
        # Clock rollback (< cached_at) after a mutation must NOT falsely hit TTL!
        ad.cycle()
        clock.t -= 5
        ad.status()
        assert scan_calls == 5, f"Tipos clock rollback must bypass TTL on new version, got {scan_calls}"

    # Concurrent out-of-order status() race on Tipos: slower ver=1 finishing AFTER faster ver=2 must NOT overwrite cache!
    clock_race = Clock(CAPTURE_AT)
    client_race = FakeClient(("31",), clock_race, live=None)
    ad_race = adapter_for(client_race, clock_race, fast_cycle_sec=0, live_sec=0)
    ad_race.cycle()  # ver=1
    a_entered = threading.Event()
    a_release = threading.Event()
    race_calls = [0]
    a_rows: list = []

    def race_collect(fixtures, *, max_groups=40):
        race_calls[0] += 1
        if race_calls[0] == 1:
            a_entered.set()
            assert a_release.wait(timeout=3.0)
            return [{"stale": 1}]
        return [{"fresh": 2}]

    with patch.object(tipos_adapter.mapping, "collect_review_evidence", side_effect=race_collect):
        t_a = threading.Thread(target=lambda: a_rows.extend(ad_race.status()["market_review"]))
        t_a.start()
        assert a_entered.wait(timeout=2.0)

        # Advance state version to ver=2 while Thread A is still inside collect_review_evidence.
        with ad_race._lock:
            ad_race._state_version += 1
        clock_race.t += 1
        b_rows = ad_race.status()["market_review"]
        assert b_rows == [{"fresh": 2}]

        a_release.set()
        t_a.join(timeout=3.0)
        assert a_rows == [{"stale": 1}]

        after_rows = ad_race.status()["market_review"]
        assert after_rows == [{"fresh": 2}], f"Tipos review cache regressed to stale rows: {after_rows}"
        assert race_calls[0] == 2

    # Bounded _repair_short batch: when >6 short fixtures exist, repairs up to REPAIR_SHORT_BATCH (6)
    # in one cycle and rotates fairly to the remaining short fixtures on the next cycle!
    clock2 = Clock(CAPTURE_AT)
    client2 = FakeClient(("31",), clock2, live=None)
    ad2 = adapter_for(client2, clock2, fast_cycle_sec=0, live_sec=0)
    rows = client2.rows["31"]
    assert len(rows) >= 8, f"expected >=8 fixtures in sport 31 fixture, got {len(rows)}"
    short_fids = []
    for path, ev in rows[:8]:
        details = None
        for g in ev.get("GameGroups") or ():
            for gm in g.get("Games") or ():
                if gm.get("Details"):
                    details = gm["Details"]
                    break
            if details:
                break
        if details is not None:
            fid = str(ev["Id"])
            full_copy = json.loads(json.dumps(ev))
            node = {"Base": {**path[-1], "Events": [full_copy]}}
            for parent in reversed(path[:-1]):
                node = {"Base": {k: v for k, v in parent.items() if k != "Events"}, "Categories": [node]}
            tree = {"Event": {"EventTree": {"Categories": [node]}}}
            if list(tipos_api.walk(tree["Event"]["EventTree"])):
                client2.details[fid] = tree
                details.pop()
                short_fids.append(fid)
    assert len(short_fids) >= 8, f"could not seed 8 short fixtures (got {len(short_fids)})"
    short_sorted = sorted(short_fids)

    repaired_calls: list[str] = []
    orig_event = client2.event

    def spy_event(fid, **kw):
        repaired_calls.append(str(fid))
        return orig_event(fid, **kw)

    with patch.object(client2, "event", side_effect=spy_event):
        ad2.cycle()
    assert len(repaired_calls) == tipos_adapter.REPAIR_SHORT_BATCH == 6, \
        f"expected bounded batch of 6 repairs per cycle, got {len(repaired_calls)}: {repaired_calls}"
    assert repaired_calls == short_sorted[:6]
    # Remaining 2 short fixtures stay pending until next pass, which finishes them cleanly!
    remaining = sorted(ad2.status()["short_details"].get("31", {}).keys())
    assert len(remaining) == len(short_fids) - 6
    repaired_calls.clear()
    clock2.t += 2
    with patch.object(client2, "event", side_effect=spy_event):
        ad2.cycle()
    assert repaired_calls[:len(remaining)] == remaining, \
        f"second pass must rotate to remaining {remaining} first, got {repaired_calls}"
    assert len(repaired_calls) == tipos_adapter.REPAIR_SHORT_BATCH == 6
    assert len(ad2.status()["short_details"].get("31", {})) == len(short_fids) - 6


# --------------------------------------------------------------------------- 4. MonacoBetSK


def test_monacobet_rate_telemetry_and_300s_freshness():
    from .monacobet import adapter as mb_adapter, mapping as mb_mapping
    from .monacobet.tests import load as mb_load
    from ..ingestion.transport.proxy import ResolvedProxy

    now = [1_797_157_900.0]
    session = Mock(headers={})
    session.get.return_value = _FakeResp(200, {"ok": True})
    http = PoliteHTTP(
        mb_adapter.BASE, {"Accept": "application/json"}, "monacobet",
        proxy=ResolvedProxy("monacobet", True, "https", "proxy.invalid", 443),
        min_interval=1.0, max_in_flight=1, redirects=False, session=session,
        clock=lambda: now[0], rate_wait=lambda k, i: None,
        rate_initial_rps=1.0, rate_adaptive_ceiling_rps=1.0, rate_hard_max_rps=1.0,
    )
    # Record one real HTTP call so observed_rps / requests / traffic are populated.
    assert http.get("/categories/s", endpoint="sports").ok
    ad = mb_adapter.MonacoBet(http, clock=lambda: now[0])

    # 1) status() structure & Inspector rate/quality/bandwidth E2E.
    st = ad.status()
    assert "prematch" in st and "http" in st["prematch"], "stats must be exposed under prematch.http"
    assert "adaptive_rate" not in st, "no duplicate root adaptive_rate with path=None"
    assert "adaptive_rate" in st["prematch"]["http"]
    assert st["requests"] == st["prematch"]["http"]["requests"] == 1  # backwards-compatible flat field preserved

    body = {"updated": now[0], "bookmakers": {"monacobet": {"bookmaker": "MonacoBetSK", "adapter": st}}}
    entries, cut = rates.native(body, "monacobet", now[0], seen_at=now[0], known_bookmakers=("MonacoBetSK",))
    assert not cut and len(entries) == 1, f"expected 1 clean rate entry, got {entries}"
    assert entries[0]["path"] == "prematch.http"
    assert entries[0]["current_rps"] == 1.0
    assert entries[0]["observed_rps"] is not None

    qrate = quality.request_rate(entries, "MonacoBetSK", "prematch", "prematch", None, native="monacobet")
    assert qrate is not None, "quality.request_rate must match MonacoBetSK prematch.http (fixes qrow.rate=False!)"
    assert qrate["current_rps"] == 1.0 and qrate["observed_rps"] is not None

    qinputs = quality.native_inputs(body, "monacobet", now[0])
    assert qinputs["prematch"]["requests"] == 1

    bw = bandwidth.native(body, "monacobet")
    assert "prematch" in bw and bw["prematch"]["c"]["requests"] == 1

    # 2) Unified 300s freshness alignment (without touching mapping.MAX_AGE = 120.0!).
    assert mb_mapping.MAX_AGE == 120.0
    assert ad.max_age == 300.0
    assert st["effective_prematch_max_age"] == 300.0
    assert st["freshness_policy"]["mode"] == UNIFIED_300S_MODE

    labels = mb_load("labels")
    detail = mb_load("detail")
    ad.labels = labels
    item = ad._detail_item(detail, now[0], None)
    assert item.make().max_age == 300.0
    ad.items[item.id] = item
    ad.health = mb_adapter.Health(True, "connected")

    # At +200s (> legacy 120s, < unified 300s): still usable (NOT stale!).
    now[0] += 200.0
    batch = ad.collect()[0]
    assert batch.health.usable is True and batch.health.state == "connected"
    # At +301s (> unified 300s): transitions to stale.
    now[0] += 101.0
    batch_stale = ad.collect()[0]
    assert batch_stale.health.usable is False and batch_stale.health.state == "stale"

    # Explicit legacy policy is still respected when configured.
    ad_legacy = mb_adapter.MonacoBet(http, clock=lambda: now[0],
                                     freshness_policy=PrematchFreshnessPolicy(mode=LEGACY_MODE))
    assert ad_legacy.max_age == 120.0


def run():
    test_nike_market_review_cache_and_zero_churn_collect()
    test_fortuna_review_cache()
    test_fortuna_priority_http_preemption_redirects_and_deadline()
    test_tipos_review_cache_outside_lock_and_bounded_repair()
    test_monacobet_rate_telemetry_and_300s_freshness()
    print("tests_fleet_coverage: OK (all 5 test suites passed)")


if __name__ == "__main__":
    run()
