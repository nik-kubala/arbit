"""Offline konformančné a regresné testy pre Wave 0 zdieľané kontrakty (C1–C7, C13, Inspector RouteRegistry)."""
from __future__ import annotations

import json
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

import requests

from .. import bookmaker_config
from ..cdp_gateway import gateway as cdp_gw
from ..inspector.arb import ArbSearch
from ..inspector.hub import Hub
from ..inspector.server import RouteRegistry, make_server
from . import bridge, contract, deeplink, freshness, overlap, refresh, runtime, store, wire
from .adapter import Adapter, BatchBuilder, BookmakerInfo, Item
from .contract import (CLOCK_AHEAD_SEC, MATCH, OPEN, REGULATION, WINNER, Batch, Fixture, Health,
                       Market, Selection, Semantics, market_confirmation_trusted, market_confirmed_at)
from .transport.pool import MarketObservation, PacedWorkerPool, SourceCapabilities, merge_partial_and_authoritative
from .transport.rate import AdaptiveRate

FIXTURES_DIR = Path(__file__).with_name("fixtures")


def _sel(sid: str, role: str, price: float, *, extra: dict | None = None) -> Selection:
    return Selection(id=sid, name=role, price=price, role=role, extra=extra or {})


def _winner_market(mid: str, *, confirmed_at: float | None = None, observed_at: float = 0.0,
                   max_age: float | None = None, extra: dict | None = None,
                   sels: tuple[Selection, ...] | None = None) -> Market:
    return Market(
        id=mid, name="1X2", type_id="1x2",
        semantics=Semantics(WINNER, 3, MATCH, REGULATION),
        selections=sels or (_sel("s1", "home", 2.0), _sel("s2", "draw", 3.5), _sel("s3", "away", 3.5)),
        confirmed_at=confirmed_at, observed_at=observed_at, max_age=max_age,
        extra=extra or {},
    )


def _fx(fid: str, *, confirmed_at: float = 1000.0, max_age: float = 120.0, markets: tuple[Market, ...] = (),
        complete: bool = True, observed_at: float = 1000.0, url: str | None = None,
        extra: dict | None = None) -> Fixture:
    return Fixture(
        id=fid, name="Team A - Team B", sport_raw="football", sport="soccer",
        home="Team A", away="Team B", start=4e9, confirmed_at=confirmed_at,
        max_age=max_age, markets=markets, complete=complete, observed_at=observed_at,
        url=url, extra=extra or {},
    )


# ------------------------------------------------------------------ C1: confirmation semantics, SRL, combo-only

def test_c1_market_confirmation_semantics():
    now = 1010.0
    m_own = _winner_market("m1", confirmed_at=1005.0, observed_at=1005.0)
    m_none = _winner_market("m2", confirmed_at=None, observed_at=1000.0)
    m_explicit_false = _winner_market("m3", confirmed_at=None, observed_at=1000.0,
                                      extra={"confirmed_by_fixture": False})
    m_explicit_true = _winner_market("m4", confirmed_at=None, observed_at=1000.0,
                                     extra={"confirmed_by_fixture": True})

    # 1) Úplný detail potvrdzuje vlastné trhy s matching observed_at
    fx_full = _fx("f1", confirmed_at=1000.0, observed_at=1000.0, complete=True,
                  markets=(m_own, m_none, m_explicit_false))
    assert market_confirmed_at(fx_full, m_own, strict=True) == (1005.0, "market")
    assert market_confirmation_trusted(fx_full, m_own) is True
    assert market_confirmed_at(fx_full, m_none, strict=True) == (1000.0, "fixture_explicit")
    assert market_confirmation_trusted(fx_full, m_none) is True
    assert market_confirmed_at(fx_full, m_explicit_false) == (None, "unconfirmed")
    assert market_confirmation_trusted(fx_full, m_explicit_false) is False

    # 2) Hlavičkový update (header_only_confirm) NESMIE predĺžiť trh bez vlastného confirmed_at
    fx_hdr = _fx("f2", confirmed_at=1009.0, observed_at=1009.0, complete=True,
                 markets=(m_none,), extra={"header_only_confirm": True})
    assert market_confirmed_at(fx_hdr, m_none) == (None, "unconfirmed")
    assert market_confirmation_trusted(fx_hdr, m_none) is False
    assert store._confirmation_current(fx_hdr, now) is False

    # 2b) Market-level hlavičkový flag blokuje strict PREMATCH dedenie aj pri protirečivom explicitnom flagu.
    m_market_hdr = _winner_market("m5", observed_at=1009.0, extra={"header_only_confirm": True})
    m_market_hdr_explicit = _winner_market(
        "m6", observed_at=1009.0,
        extra={"header_only_confirm": True, "confirmed_by_fixture": True})
    m_market_hdr_own = _winner_market(
        "m7", confirmed_at=1008.0, observed_at=1009.0,
        extra={"header_only_confirm": True, "confirmed_by_fixture": True})
    fx_market_hdr = _fx("f2b", confirmed_at=1009.0, observed_at=1009.0, complete=True,
                        markets=(m_market_hdr, m_market_hdr_explicit, m_market_hdr_own))
    assert market_confirmed_at(fx_market_hdr, m_market_hdr, strict=True) == (None, "unconfirmed")
    assert market_confirmed_at(fx_market_hdr, m_market_hdr_explicit, strict=True) == (None, "unconfirmed")
    assert market_confirmation_trusted(fx_market_hdr, m_market_hdr_explicit) is False
    assert market_confirmed_at(fx_market_hdr, m_market_hdr_own, strict=True) == (1008.0, "market")
    assert market_confirmation_trusted(fx_market_hdr, m_market_hdr_own) is True

    # 2c) Úplná snímka s rozdielnymi nenulovými observed_at nepotvrdzuje trh časom fixture.
    m_observed_mismatch = _winner_market("m8", observed_at=1008.0)
    fx_observed_mismatch = _fx("f2c", confirmed_at=1009.0, observed_at=1009.0, complete=True,
                               markets=(m_observed_mismatch,))
    assert market_confirmed_at(fx_observed_mismatch, m_observed_mismatch, strict=True) == (None, "unconfirmed")
    assert market_confirmation_trusted(fx_observed_mismatch, m_observed_mismatch) is False

    # 3) Parciálny prehľad s novším fixture.confirmed_at NESMIE obnoviť starší trh bez vlastného confirmed_at
    fx_partial = _fx("f3", confirmed_at=1009.0, observed_at=1009.0, complete=False,
                     markets=(m_none, m_explicit_true), extra={"partial_overview": True})
    assert market_confirmed_at(fx_partial, m_none, strict=False) == (None, "unconfirmed")
    assert market_confirmed_at(fx_partial, m_none, strict=True) == (None, "unconfirmed")
    assert market_confirmation_trusted(fx_partial, m_none) is False
    assert market_confirmed_at(fx_partial, m_explicit_true, strict=True) == (1009.0, "fixture_explicit")
    assert market_confirmation_trusted(fx_partial, m_explicit_true) is True

    # 4) Bridge vyradí nepotvrdený trh s dôvodom "unconfirmed"
    st = store.OddsStore(clock=lambda: now)
    b = Batch(bookmaker="BookA", source="prematch", epoch="e1", seq=1, kind="snapshot",
              at=now, health=Health(True, "ok", ttl=60.0), fixtures=(fx_hdr,))
    assert st.apply(b).status == store.APPLIED
    evs, rep = bridge.export(st, "BookA", live=False, now=now)
    assert evs == []
    assert rep.market_rejections["unconfirmed"] == 1


def test_c1_srl_reschedule_and_combo_only():
    now = 1010.0
    m_ok = _winner_market("m_ok", confirmed_at=1005.0)
    m_combo = _winner_market("m_combo", confirmed_at=1005.0, extra={"min_multiple": 3})
    m_sel_mixed = _winner_market(
        "m_mix", confirmed_at=1005.0,
        sels=(_sel("s1", "home", 2.0, extra={"min_multiple": 1}),
              _sel("s2", "draw", 3.5, extra={"min_multiple": 2}),
              _sel("s3", "away", 3.5, extra={"min_multiple": 2})),
    )
    m_sel_all_combo = _winner_market(
        "m_all_c", confirmed_at=1005.0,
        sels=(_sel("s1", "home", 2.0, extra={"min_multiple": 2}),
              _sel("s2", "draw", 3.5, extra={"min_multiple": 3}),
              _sel("s3", "away", 3.5, extra={"min_multiple": 3})),
    )
    fx_srl = _fx("f_srl", markets=(m_ok,), extra={"srl": True})
    fx_resch = _fx("f_resch", markets=(m_ok,), extra={"reschedule_pending": True})
    fx_combo = _fx("f_combo", markets=(m_combo,))
    fx_all_c = _fx("f_all_c", markets=(m_sel_all_combo,))
    fx_mix = _fx("f_mix", markets=(m_sel_mixed,))

    st = store.OddsStore(clock=lambda: now)
    b = Batch(bookmaker="BookA", source="prematch", epoch="e1", seq=1, kind="snapshot",
              at=now, health=Health(True, "ok", ttl=60.0),
              fixtures=(fx_srl, fx_resch, fx_combo, fx_all_c, fx_mix))
    assert st.apply(b).status == store.APPLIED
    evs, rep = bridge.export(st, "BookA", live=False, now=now)
    assert rep.fixture_rejections["srl_excluded"] == 1
    assert rep.fixture_rejections["reschedule_pending"] == 1
    assert rep.market_rejections["combo_only"] == 2
    assert len(evs) == 1 and evs[0].id == "BookA:f_mix"
    assert set(evs[0].markets["h2h"].keys()) == {"home"}


# ------------------------------------------------------------------ C2: freshness & unified clock

def test_c2_freshness_policy_and_clock():
    assert wire.MAX_CLOCK_SKEW_SEC == CLOCK_AHEAD_SEC == 5.0

    pol_legacy = freshness.PrematchFreshnessPolicy(mode="legacy")
    assert pol_legacy.effective_candidate_max_age(120.0) == 120.0
    assert pol_legacy.effective_candidate_max_age(600.0) == 600.0

    pol = freshness.PrematchFreshnessPolicy(mode="unified_300s")
    assert pol.effective_candidate_max_age(120.0) == 300.0
    assert pol.effective_candidate_max_age(600.0) == 300.0
    assert pol.favourite_disagreement_pp == 20.0
    assert pol.favourite_disagreement_is_anomaly(0.19) is False
    assert pol.favourite_disagreement_is_anomaly(0.20) is True
    assert pol.refresh_target_for(1000.0 + 1800.0, 1000.0, matched=True) == 30.0
    assert pol.refresh_target_for(1000.0 + 1800.0, 1000.0, matched=False) == 240.0

    # Normálna príležitosť mladšia než 15 s nepotrebuje revalidáciu
    assert pol.requires_fresh_confirmation(age_sec=8.0, profit_pct=2.0) is False
    assert pol.requires_fresh_confirmation(age_sec=16.0, profit_pct=2.0) is True
    # Anomália alebo force_fresh VŽDY vynúti revalidáciu aj pri veku 2 s (< 15 s)
    assert pol.requires_fresh_confirmation(age_sec=2.0, profit_pct=1.0,
                                           anomaly_reasons=("favourite_disagreement",)) is True
    assert pol.requires_fresh_confirmation(age_sec=1.0, profit_pct=1.0, force_fresh=True) is True

    # Publikačná brána: vysoký zisk má prísnejší strop (15 s vs 30 s) a nedôveryhodné potvrdenie neprejde
    assert pol.check_publish_freshness(age_sec=25.0, profit_pct=3.0, trusted_confirmation=True) == (True, None)
    assert pol.check_publish_freshness(age_sec=25.0, profit_pct=12.0, trusted_confirmation=True) == (False, "publish_stale")
    assert pol.check_publish_freshness(age_sec=5.0, profit_pct=3.0, trusted_confirmation=False) == (False, "untrusted_confirmation")


# ------------------------------------------------------------------ C3: overlap consumer & capacity scheduling

def test_c3_overlap_consumer_and_fixtures():
    sample = FIXTURES_DIR / "overlap_signal_fixture.json"
    now_ref = 1_764_883_250.0
    cons = overlap.OverlapConsumer(sample, clock=lambda: now_ref)
    assert cons.reload() is True
    st = cons.status()
    assert st["available"] is True and st["stale"] is False and st["version"] == 1
    e_arb = cons.entry("FortunaSK", "ufo:mtch:arb1")
    e_pair = cons.entry("FortunaSK", "ufo:mtch:pair2")
    assert e_arb is not None and e_arb.active_arb_candidate is True
    assert e_pair is not None and e_pair.bookmaker_count == 2
    assert cons.effective_target_sec(90.0, "FortunaSK", "ufo:mtch:arb1") < cons.effective_target_sec(90.0, "FortunaSK", "ufo:mtch:pair2")
    assert cons.entry("FortunaSK", "ufo:mtch:unknown") is None

    # Expirovaný signál degraduje na stale bez pádu
    cons_old = overlap.OverlapConsumer(sample, clock=lambda: now_ref + 500.0)
    assert cons_old.reload() is True
    assert cons_old.active_snapshot() is None
    assert cons_old.status()["stale"] is True

    # Kapacitné plánovanie: pri preťažení hlási nedostatočnú kapacitu a vyhradí rezervu pozadia proti hladovaniu
    tasks = [
        *[overlap.ScheduledTask(f"m{i}", age_sec=60.0, target_sec=30.0, matched=True) for i in range(100)],
        *[overlap.ScheduledTask(f"bg{i}", age_sec=300.0, target_sec=240.0, matched=False) for i in range(100)],
    ]
    cap = overlap.select_capacity_aware_batch(tasks, batch_size=20, available_rps=1.5, background_reserve_share=0.15)
    assert cap.capacity_insufficient is True
    assert cap.required_rps > cap.available_rps
    assert cap.background_reserved_used == 3
    assert len(cap.selected_ids) == 20
    assert any(fid.startswith("bg") for fid in cap.selected_ids)

    # Chýbajúci alebo poškodený súbor nespadne
    with tempfile.TemporaryDirectory() as td:
        missing = overlap.OverlapConsumer(Path(td) / "nope.json", clock=lambda: now_ref)
        assert missing.reload() is False and missing.active_snapshot() is None
        broken = Path(td) / "broken.json"
        broken.write_text("{not json", encoding="utf-8")
        assert overlap.OverlapConsumer(broken, clock=lambda: now_ref).reload() is False
# ------------------------------------------------------------------ C4: Refresh & Boost over wire + Gateway

def test_remote_not_found_delta_syncs_without_deleting_on_error():
    from .tests_remote_refresh_notfound import run as _run_remote_not_found
    _run_remote_not_found()

class _FakeRefreshAdapter(Adapter):
    info = BookmakerInfo("fake", "FakeBook", "fake", "https://fake.example", prematch=True, live=False)

    def __init__(self, fx: Fixture):
        self._fx = fx
        self._builder = BatchBuilder("FakeBook", "prematch")
        self.refresh_calls = 0
        self.boost_calls: list[list[str]] = []
        self.stopped = False

    def collect(self):
        return [self._builder.build([Item.of(self._fx)], Health(True, "ok", ttl=60.0))]

    def resync(self, source: str):
        self._builder.reset()

    def boost(self, fixture_ids):
        self.boost_calls.append(list(fixture_ids))

    def refresh(self, fixture_id: str, *, market_ids=None, deadline_ms=None, force_fresh=False) -> bool:
        self.refresh_calls += 1
        time.sleep(0.05)
        now = time.time()
        m_new = _winner_market("m1", confirmed_at=now, observed_at=now,
                               sels=(_sel("s1", "home", 2.05), _sel("s2", "draw", 3.4), _sel("s3", "away", 3.6)))
        self._fx = _fx(fixture_id, confirmed_at=now, observed_at=now, markets=(m_new,))
        return True

    def status(self):
        return {"stopped": self.stopped}


def test_c4_wire_refresh_and_boost_roundtrip():
    now = time.time()
    m1 = _winner_market("m1", confirmed_at=now - 5.0, observed_at=now - 5.0)
    ad = _FakeRefreshAdapter(_fx("fx1", confirmed_at=now - 5.0, observed_at=now - 5.0, markets=(m1,)))
    st = store.OddsStore()
    for b in ad.collect():
        st.apply(b)
    coord = refresh.RefreshCoordinator(cooldown_sec=0.0)

    def _refresh_cb(req: refresh.RefreshRequest):
        def _cur():
            for v in st.sources("FakeBook", time.time()):
                for fx in v.fixtures:
                    if fx.id == req.fixture_id:
                        return fx
            return None
        def _state():
            return ("ACCESS_STOP", False) if ad.stopped else ("HEALTHY", True)

        def _do(r_req):
            ok = refresh.call_adapter_refresh(ad, r_req)
            for b in ad.collect():
                st.apply(b)
            return (refresh.STATUS_REFRESHED if ok else refresh.STATUS_UNSUPPORTED), _cur(), None

        return coord.execute(req, get_current=_cur, get_source_state=_state, perform_refresh=_do)

    srv = wire.serve(st, "127.0.0.1", 0, token="secret",
                     boost=lambda bk, ids: ad.boost(ids), refresh=_refresh_cb)
    port = srv.server_address[1]
    try:
        rem = wire.RemoteAdapter(ad.info, f"http://127.0.0.1:{port}", token="secret")

        # 1) fresh_enough skratka funguje pri mladom dôveryhodnom potvrdení bez anomálie
        r1 = rem.refresh_request(refresh.RefreshRequest(
            bookmaker="FakeBook", fixture_id="fx1", market_ids=("m1",), selection_ids=("s1",),
            max_confirmed_age_sec=15.0,
        ))
        assert r1.status == refresh.STATUS_FRESH_ENOUGH and r1.ok
        assert r1.matched_requested_markets and r1.matched_requested_selections
        assert ad.refresh_calls == 0
        # ID výberu môže byť lokálne pre každý trh. Bez jednoznačného trhu nemá ísť ani požiadavka do zdroja.
        for mids in ((), ("m1", "m2")):
            ambiguous = rem.refresh_request(refresh.RefreshRequest(
                bookmaker="FakeBook", fixture_id="fx1", market_ids=mids, selection_ids=("s1",)))
            assert not ambiguous.ok and ad.refresh_calls == 0
        assert not refresh.fixture_satisfies_fresh_enough(ad._fx, refresh.RefreshRequest(
            bookmaker="FakeBook", fixture_id="fx1", market_ids=("m1",)), now - 60)

        # 2) Anomália (favourite_disagreement) OBÍDE fresh_enough a vynúti nové potvrdenie!
        r2 = rem.refresh_request(refresh.RefreshRequest(
            bookmaker="FakeBook", fixture_id="fx1", market_ids=("m1",), selection_ids=("s1",),
            max_confirmed_age_sec=15.0, anomaly_reasons=("favourite_disagreement",),
        ))
        assert r2.status == refresh.STATUS_REFRESHED and r2.ok
        assert r2.markets["m1"]["prices"]["s1"] == 2.05
        assert ad.refresh_calls == 1

        # 3) Súbežné požiadavky na ten istý zápas sa deduplikujú (len 1 volanie adaptéra)
        results: list[refresh.RefreshResult] = []
        def _worker():
            results.append(rem.refresh_request(refresh.RefreshRequest(
                bookmaker="FakeBook", fixture_id="fx1", market_ids=("m1",), force_fresh=True,
            )))
        t1, t2 = threading.Thread(target=_worker), threading.Thread(target=_worker)
        t1.start(); t2.start(); t1.join(); t2.join()
        assert len(results) == 2 and all(r.ok for r in results)
        assert sum(1 for r in results if r.deduplicated) == 1
        assert ad.refresh_calls == 2

        # 4) Požadovaný neexistujúci market_id nesmie vrátiť status="refreshed"
        r4 = rem.refresh_request(refresh.RefreshRequest(
            bookmaker="FakeBook", fixture_id="fx1", market_ids=("m_missing",), force_fresh=True,
        ))
        assert r4.status == refresh.STATUS_NOT_FOUND and not r4.matched_requested_markets

        # 5) ACCESS_STOP okamžite vráti source_unavailable bez volania adaptéra
        ad.stopped = True
        calls_before = ad.refresh_calls
        r5 = rem.refresh_request(refresh.RefreshRequest(
            bookmaker="FakeBook", fixture_id="fx1", market_ids=("m1",), force_fresh=True,
        ))
        assert r5.status == refresh.STATUS_SOURCE_UNAVAILABLE and r5.source_state == "ACCESS_STOP"
        assert ad.refresh_calls == calls_before

        # 6) Boost v2 schéma funguje cez rovnaký endpoint
        resp = requests.post(
            f"http://127.0.0.1:{port}/odds/v1/boost",
            json={"schema": refresh.BOOST_SCHEMA, "bookmaker": "FakeBook",
                  "items": [{"fixture_id": "fx1", "market_ids": ["m1"], "ttl_sec": 60}]},
            headers={wire.TOKEN_HEADER: "secret"}, timeout=3.0,
        )
        assert resp.status_code == 200 and resp.json()["accepted"] == 1
        assert ad.boost_calls == [["fx1"]]
    finally:
        srv.shutdown()
        srv.server_close()


def test_c4_gateway_boost_and_verify_flow():
    class _StubSource:
        info = BookmakerInfo("stub", "StubBook", "stub", "https://stub.example", prematch=True, live=False)
        def __init__(self, clock):
            self._clock = clock
            self._b = BatchBuilder("StubBook", "prematch", clock)
            self._fx = _fx("g1", confirmed_at=clock() - 50.0, observed_at=clock() - 50.0,
                           markets=(_winner_market("m1", confirmed_at=clock() - 50.0),))
        def accept(self, item):
            now = self._clock()
            self._fx = _fx("g1", confirmed_at=now, observed_at=now,
                           markets=(_winner_market("m1", confirmed_at=now),))
            return None
        def collect(self):
            return [self._b.build([Item.of(self._fx)], Health(True, "ok", ttl=60.0))]
        def plan(self, now, peers):
            return {"wanted": ["g1"]}
        def status(self):
            return {}

    class _StubMod:
        SITE = "stub"
        SOURCE = "prematch"
        CaptureSource = _StubSource

    with tempfile.TemporaryDirectory() as td:
        gw = cdp_gw.Gateway(["stub"], td, lock_dir=td, modules={"stub": _StubMod},
                            overlap=overlap.OverlapConsumer(FIXTURES_DIR / "overlap_signal_fixture.json"))
        gw.pump()
        srv = cdp_gw.make_server(gw, "127.0.0.1", 0, ingest_token="ing", odds_token="odds")
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{port}"
            # Boost sa objaví v /api/ingest-wanted
            r_b = requests.post(f"{base}/odds/v1/boost",
                                json={"bookmaker": "StubBook", "fixtures": ["g1"]},
                                headers={wire.TOKEN_HEADER: "odds"}, timeout=3.0)
            assert r_b.status_code == 200 and r_b.json()["accepted"] == 1
            plan = requests.get(f"{base}/api/ingest-wanted", headers={"X-Ingest-Token": "ing"}, timeout=3.0).json()
            assert plan["boost"]["stub"] == ["g1"]

            # Spusti refresh v pozadí a nechaj simulovaného JS kolektora prevziať /api/ingest-verify
            holder: list[dict] = []
            def _call_refresh():
                resp = requests.post(
                    f"{base}/odds/v1/refresh",
                    json=refresh.RefreshRequest(
                        bookmaker="StubBook", fixture_id="g1", market_ids=("m1",), deadline_ms=3000,
                    ).to_json(),
                    headers={wire.TOKEN_HEADER: "odds"}, timeout=5.0,
                )
                holder.append(resp.json())

            th = threading.Thread(target=_call_refresh)
            th.start()
            rid = None
            for _ in range(30):
                ver = requests.get(f"{base}/api/ingest-verify", headers={"X-Ingest-Token": "ing"}, timeout=3.0).json()
                if ver["items"]:
                    rid = ver["items"][0]["request_id"]
                    break
                time.sleep(0.05)
            assert rid is not None
            gw.sites["stub"].source.accept({})
            gw.pump()
            r_done = requests.post(f"{base}/api/ingest-verify-result",
                                   json={"request_id": rid, "ok": True},
                                   headers={"X-Ingest-Token": "ing"}, timeout=3.0)
            assert r_done.status_code == 200 and r_done.json()["ok"] is True
            th.join(timeout=5.0)
            assert holder and holder[0]["status"] == refresh.STATUS_REFRESHED
            assert holder[0]["matched_requested_markets"] is True
        finally:
            srv.shutdown()
            srv.server_close()


# ------------------------------------------------------------------ C5: PacedWorkerPool & out-of-order merge

def test_c5_worker_pool_and_out_of_order_merge():
    pace_calls = 0
    pace_lock = threading.Lock()

    def _pace(_deadline):
        nonlocal pace_calls
        with pace_lock:
            pace_calls += 1
        return True

    pool = PacedWorkerPool(max_workers=4, pace_acquire=_pace, name="test-pool")
    pool.start()
    try:
        gate = threading.Event()
        executed = []

        def _job(label: str):
            gate.wait(timeout=2.0)
            executed.append(label)
            return label

        f1, d1 = pool.submit("k1", lambda: _job("a"), layer="detail", priority=10)
        f2, d2 = pool.submit("k1", lambda: _job("a_dup"), layer="detail", priority=10)
        assert d1 is False and d2 is True and f1 is f2
        gate.set()
        assert f1.result(timeout=3.0) == "a"
        assert pace_calls == 1
        assert pool.status()["deduplicated"] == 1
    finally:
        pool.stop()

    # Out-of-order zlúčenie (Fortuna 7187405 invariant)
    m_old = _winner_market("m1", confirmed_at=100.0)
    m_side = _winner_market("m2", confirmed_at=100.0)
    m_side_new = _winner_market("m2", confirmed_at=115.0)
    m_det_new = _winner_market("m1", confirmed_at=110.0)
    state, auth_at = merge_partial_and_authoritative({}, {"m1": m_old, "m2": m_side},
                                                     request_started_at=100.0, authoritative=True)
    # Novší čiastočný prehľad začatý v t=115 aktualizuje len m2
    state, auth_at = merge_partial_and_authoritative(state, {"m2": m_side_new},
                                                     request_started_at=115.0, authoritative=False,
                                                     last_authoritative_started_at=auth_at)
    # Neskorý detail začatý v t=110 (pred t=115, po t=100) prepíše m1, ale ZACHOVÁ novšie m2 z t=115!
    state, auth_at = merge_partial_and_authoritative(state, {"m1": m_det_new},
                                                     request_started_at=110.0, authoritative=True,
                                                     last_authoritative_started_at=auth_at)
    assert state["m1"].market.confirmed_at == 110.0
    assert state["m2"].market.confirmed_at == 115.0
    # Ešte starší detail (t=95 < auth_at=110) sa celý zahodí
    state2, auth_at2 = merge_partial_and_authoritative(state, {"m1": m_old},
                                                       request_started_at=95.0, authoritative=True,
                                                       last_authoritative_started_at=auth_at)
    assert state2["m1"].market.confirmed_at == 110.0 and auth_at2 == 110.0

    caps = SourceCapabilities(transport="native_http", layers=("overview", "detail"),
                              supports_parallel_workers=True, max_workers_technical=4)
    assert caps.as_dict()["max_workers_technical"] == 4


# ------------------------------------------------------------------ C6: AdaptiveRate cross-runtime vectors

def test_c6_adaptive_rate_vectors():
    vec = json.loads((FIXTURES_DIR / "adaptive_rate_vectors.json").read_text(encoding="utf-8"))
    for case in vec["cases"]:
        init = case["init"]
        now_box = [float(init["start_at"])]
        ar = AdaptiveRate(
            "vec", "prematch", legacy_rps=float(init["initial_rps"]),
            initial_rps=float(init["initial_rps"]),
            adaptive_ceiling_rps=float(init["adaptive_ceiling_rps"]),
            hard_max_rps=float(init["hard_max_rps"]),
            window_sec=float(init["window_sec"]),
            clock=lambda: now_box[0],
        )
        for s in case.get("steps", ()):
            now_box[0] = float(s["at"])
            ar.observe(now_box[0] - float(s["latency_ms"]) / 1000.0, s["outcome"],
                       s["kind"], demand=bool(s["demand"]), retry=float(s.get("retry", 0) or 0))
        for w in case.get("windows", ()):
            t = float(w["start"])
            for _ in range(int(w["count"])):
                now_box[0] = t
                ar.observe(t - float(w["latency_ms"]) / 1000.0, w["outcome"],
                           w["kind"], demand=bool(w["demand"]))
                t += float(w["step"])
        exp = case["expect"]
        assert abs(ar.current - exp["current"]) < 1e-6, f"{case['name']}: current {ar.current} != {exp['current']}"
        if "ceiling" in exp:
            assert abs(ar.ceiling - exp["ceiling"]) < 1e-6, f"{case['name']}: ceiling"
        if "strikes" in exp:
            assert ar.strikes == exp["strikes"], f"{case['name']}: strikes"
        if "backoff" in exp:
            assert abs(ar.backoff - exp["backoff"]) < 1e-6, f"{case['name']}: backoff"
        if "last_reason" in exp:
            assert ar.adjustments and ar.adjustments[-1]["reason"] == exp["last_reason"], f"{case['name']}: reason"


# ------------------------------------------------------------------ C7: Centralized configuration

def test_c7_central_bookmaker_config():
    # Legacy fallback bez SUREBET_BOOKMAKERS_CONFIG
    legacy = bookmaker_config.load_bookmaker_config(env={})
    assert legacy.authoritative_source == "legacy_fallback"
    assert legacy.get("fortuna").freshness.mode == "legacy"
    assert legacy.get("fortuna").source_authorization.authorization_kind == "operator_attested_unrestricted"
    assert legacy.get("tipos").enabled is True  # statické ACCESS-STOP zrušené; runtime marker a proxy trasa bránia

    with tempfile.TemporaryDirectory() as td:
        cfg_file = Path(td) / "bookmakers.json"
        cfg_file.write_text(json.dumps({
            "schema": bookmaker_config.SCHEMA,
            "defaults": {"freshness": {"prematch_policy_mode": "unified_300s", "candidate_ttl_sec": 300}},
            "bookmakers": {
                "fortuna": {"enabled": True, "desired_max_rps": 20.0, "initial_rps": 4.0, "workers": 4},
                "nike": {"enabled": True, "desired_max_rps": 20.0, "initial_rps": 6.0, "workers": 6},
                "tipos": {"enabled": False, "desired_max_rps": 2.0, "initial_rps": 1.0,
                          "proxy": {"mode": "http", "host": "proxy.local", "port": 3128,
                                    "credentials_ref": "TIPOS_PROXY_AUTH"}},
            },
        }), encoding="utf-8")
        loaded = bookmaker_config.load_bookmaker_config(cfg_file, env={"FORTUNA_INITIAL_RPS": "99"})
        assert loaded.authoritative_source == "bookmakers.json"
        assert loaded.get("fortuna").effective_ceiling_rps == 20.0
        assert loaded.get("fortuna").initial_rps == 4.0
        assert loaded.get("fortuna").freshness.mode == "unified_300s"
        assert loaded.get("tipos").proxy.mode == "http"
        assert "password" not in loaded.get("tipos").as_redacted_dict()["proxy"]
        assert any("FORTUNA_INITIAL_RPS" in w for w in loaded.warnings)

        # Fail-closed na inline heslo v proxy
        # Stake: autorizovaný strop 10/s (interný rozpočtový cieľ rovný technickému); efektívny strop
        # pri želaných 10 je min(authorized 10, desired 10, technical 10) = 10.
        stake_cfg = Path(td) / "stake_cfg.json"
        stake_cfg.write_text(json.dumps({
            "schema": bookmaker_config.SCHEMA,
            "defaults": {"freshness": {"prematch_policy_mode": "unified_300s", "candidate_ttl_sec": 300}},
            "bookmakers": {
                "stake": {"enabled": True, "desired_max_rps": 10.0, "initial_rps": 2.0,
                          "proxy": {"mode": "http", "host": "proxy.local", "port": 3128,
                                    "credentials_ref": "STAKE_PROXY_AUTH"}},
            },
        }), encoding="utf-8")
        st = bookmaker_config.load_bookmaker_config(stake_cfg, env={}).get("stake")
        assert st.operator_desired_max_rps == 10.0
        assert st.effective_ceiling_rps == 10.0
        assert st.initial_rps == 2.0  # konzervatívny štart zostáva pod efektívnym stropom
        assert st.freshness.mode == "unified_300s"
        assert st.freshness.candidate_ttl_sec == 300.0
        assert st.mode == "cdp"
        assert st.enabled is True
        assert st.source_authorization.migration_scope == "wave2b_offline"
        assert st.proxy.mode == "http" and st.proxy.credentials_ref == "STAKE_PROXY_AUTH"
        red = st.as_redacted_dict()
        assert red["rate"]["operator_desired_max_rps"] == 10.0
        assert red["rate"]["effective_ceiling_rps"] == 10.0
        assert red["rate"]["authorization_kind"] == st.source_authorization.authorization_kind
        # Želanie nad autorizáciu/techniku sa oreže na min(authorized 10, technical 10) = 10.
        stake_cfg.write_text(json.dumps({
            "schema": bookmaker_config.SCHEMA,
            "bookmakers": {"stake": {"desired_max_rps": 50.0}},
        }), encoding="utf-8")
        st2 = bookmaker_config.load_bookmaker_config(stake_cfg, env={}).get("stake")
        assert st2.effective_ceiling_rps == 10.0
        # Bez desired kľúča je efektívny strop legacy_operating_rps 1.0 – produkcia bez operátorského
        # nasadenia beží naďalej konzervatívne; autorizácia sama tempo nezdvíha.
        stake_cfg.write_text(json.dumps({
            "schema": bookmaker_config.SCHEMA,
            "bookmakers": {"stake": {}},
        }), encoding="utf-8")
        st3 = bookmaker_config.load_bookmaker_config(stake_cfg, env={}).get("stake")
        assert st3.effective_ceiling_rps == 1.0

        bad_proxy = Path(td) / "bad_proxy.json"
        bad_proxy.write_text(json.dumps({
            "schema": bookmaker_config.SCHEMA,
            "bookmakers": {"fortuna": {"proxy": {"mode": "http", "host": "p", "port": 80, "password": "leak"}}},
        }), encoding="utf-8")
        try:
            bookmaker_config.load_bookmaker_config(bad_proxy, env={})
            raise AssertionError("mal zlyhať na inline heslo v proxy")
        except bookmaker_config.ConfigError:
            pass

def test_disabled_native_serve_never_constructs_adapter():
    from . import __main__ as cli

    with tempfile.TemporaryDirectory() as td:
        cfg = Path(td) / "bookmakers.json"
        cfg.write_text(json.dumps({"schema": bookmaker_config.SCHEMA,
                                   "bookmakers": {"tipos": {"enabled": False}}}))
        with patch.dict("os.environ", {"SUREBET_BOOKMAKERS_CONFIG": str(cfg)}), \
                patch.object(runtime, "runner", side_effect=AssertionError("disabled producer constructed")):
            assert cli._serve("127.0.0.1", 0, "", ["tipos"]) == 2



# ------------------------------------------------------------------ C13: Bookmaker deep links

def test_c13_deep_links():
    m1 = _winner_market("m-10", confirmed_at=1000.0)
    s1 = m1.selections[0]
    fx = _fx("ev-42", markets=(m1,), url="https://www.ifortuna.sk/stavkovanie/futbal/ev-42")
    target = deeplink.resolve_deep_link(fx, "FortunaSK", market=m1, selection=s1, verified=False)
    assert target.event_url == "https://www.ifortuna.sk/stavkovanie/futbal/ev-42"
    assert target.market_url is None and target.betslip_url is None
    assert target.capabilities is not None and target.capabilities.event_link is True
    assert target.capabilities.market_link is False and target.capabilities.prefill_betslip is False
    assert target.best_navigation_url == target.event_url

    # Zakázaná doména, schémy a citlivé query parametre sa odmietnu
    f_dom = deeplink.DEFAULT_CAPABILITIES["FortunaSK"].allowed_domains
    assert deeplink.validate_bookmaker_url("https://evil.example/ev-42", f_dom)[0] is False
    assert deeplink.validate_bookmaker_url("javascript:alert(1)", f_dom)[0] is False
    assert deeplink.validate_bookmaker_url("https://user:pass@www.ifortuna.sk/x", f_dom)[0] is False
    assert deeplink.validate_bookmaker_url("https://www.ifortuna.sk/x?token=secret", f_dom)[0] is False
    assert deeplink.validate_bookmaker_url("https://www.nike.sk/tipovanie/futbal",
                                           deeplink.DEFAULT_CAPABILITIES["NikeSK"].allowed_domains)[0] is True
    assert deeplink.validate_bookmaker_url("https://tipkurz.etipos.sk/zapas/123",
                                           deeplink.DEFAULT_CAPABILITIES["Tipos"].allowed_domains)[0] is True

    # Neverifikovaná arbitráž NESMIE dostať actionable Level 3 betslip URL
    caps3 = deeplink.DeepLinkCapabilities(
        bookmaker="FortunaSK", allowed_domains=f_dom,
        event_link=True, market_link=True, prefill_betslip=True,
    )
    m_deep = _winner_market(
        "m-10", confirmed_at=1000.0,
        extra={"deep_link_url": "https://www.ifortuna.sk/stavkovanie/futbal/ev-42#m-10"},
        sels=(_sel("s1", "home", 2.0, extra={
            "betslip_url": "https://www.ifortuna.sk/stavkovanie/betslip?sel=s1",
            "betslip_params": {"sel": "s1", "token": "must-strip"},
        }), _sel("s2", "draw", 3.5), _sel("s3", "away", 3.5)),
    )
    fx_deep = _fx("ev-42", markets=(m_deep,), url="https://www.ifortuna.sk/stavkovanie/futbal/ev-42")
    t_unverified = deeplink.resolve_deep_link(fx_deep, "FortunaSK", market=m_deep, selection=m_deep.selections[0],
                                              verified=False, capabilities=caps3)
    assert t_unverified.betslip_url is None
    assert "unverified_opportunity_betslip_blocked" in t_unverified.limitations
    assert t_unverified.market_url == "https://www.ifortuna.sk/stavkovanie/futbal/ev-42#m-10"

    t_verified = deeplink.resolve_deep_link(fx_deep, "FortunaSK", market=m_deep, selection=m_deep.selections[0],
                                            verified=True, capabilities=caps3)
    assert t_verified.betslip_url == "https://www.ifortuna.sk/stavkovanie/betslip?sel=s1"
    assert t_verified.prefill_params == {"sel": "s1"}

# ------------------------------------------------------------------ Inspector RouteRegistry

def test_inspector_route_registry():
    reg = RouteRegistry()
    reg.add_get("/api/review", lambda q, _h: (200, {"items": [], "cat": q.get("category", "all")}))
    reg.add_get("/api/review/export.xlsx", lambda _q, _h: (
        200, b"PK\x03\x04fake-xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        {"Content-Disposition": "attachment; filename=\"review.xlsx\""},
    ))
    reg.add_post("/api/review/import/apply", lambda body, _q, _h: (200, {"applied": body.get("batch_id")}))
    reg.add_post("/api/review/import/preview", lambda raw, _q, _h: (200, {"bytes": len(raw)}), raw_body=True)

    with tempfile.TemporaryDirectory() as td:
        hub = Hub([], {}, history_dir=td)
        arb = ArbSearch(hub)
        srv = make_server(hub, arb, "127.0.0.1", 0, routes=reg)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{port}"
            r1 = requests.get(f"{base}/api/review?category=identity", timeout=3.0)
            assert r1.status_code == 200 and r1.json() == {"items": [], "cat": "identity"}

            r2 = requests.get(f"{base}/api/review/export.xlsx", timeout=3.0)
            assert r2.status_code == 200 and r2.content.startswith(b"PK\x03\x04")
            assert "spreadsheetml" in r2.headers["Content-Type"]

            r3 = requests.post(f"{base}/api/review/import/apply", json={"batch_id": "b1"},
                               headers={"Origin": base}, timeout=3.0)
            assert r3.status_code == 200 and r3.json() == {"applied": "b1"}

            r4 = requests.post(f"{base}/api/review/import/preview", data=b"XLSXBYTES",
                               headers={"Origin": base}, timeout=3.0)
            assert r4.status_code == 200 and r4.json() == {"bytes": 9}

            # Cross-origin POST musí byť odmietnutý (403)
            r_bad = requests.post(f"{base}/api/review/import/apply", json={"batch_id": "b1"},
                                  headers={"Origin": "http://evil.example"}, timeout=3.0)
            assert r_bad.status_code == 403
        finally:
            srv.shutdown()
            srv.server_close()


def run() -> None:
    test_c1_market_confirmation_semantics()
    test_c1_srl_reschedule_and_combo_only()
    test_c2_freshness_policy_and_clock()
    test_c3_overlap_consumer_and_fixtures()
    test_c4_wire_refresh_and_boost_roundtrip()
    test_c4_gateway_boost_and_verify_flow()
    test_remote_not_found_delta_syncs_without_deleting_on_error()
    test_c5_worker_pool_and_out_of_order_merge()
    test_c6_adaptive_rate_vectors()
    test_c7_central_bookmaker_config()
    test_disabled_native_serve_never_constructs_adapter()
    test_c13_deep_links()
    test_inspector_route_registry()
    print("ingestion.tests_shared_contracts: OK – 11 konformančných scenárov offline")


if __name__ == "__main__":
    run()
