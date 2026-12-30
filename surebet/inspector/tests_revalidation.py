"""Focused regression tests for exact ArbRevalidator proof (baseline #2/#3/#5 + assignment).

FakeHub implements only the surface ArbRevalidator uses (current_fixture /
refresh_market / source_state). No network, no builds — parent runs the suite.
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from unittest.mock import patch

from ..ingestion import contract, refresh as refresh_mod
from .revalidator import ArbRevalidator


class _Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def _fx(fid, markets, now, *, complete=True):
    return contract.Fixture(fid, f"{fid} event", "soccer", now, 3600.0, tuple(markets),
                            sport="soccer", home="Home", away="Away", start=now + 86400,
                            complete=complete)


def _market(mid, sid, price, now, *, extra=None, confirmed_at=None, status=contract.OPEN):
    return contract.Market(mid, mid, (contract.Selection(sid, sid, price),),
                           status=status, confirmed_at=confirmed_at,
                           extra=dict(extra or {}), observed_at=now)


class FakeHub:
    """In-memory consumer store: current_fixture reads `fixtures`, refresh_market
    optionally applies a newer observation (simulating collector -> gateway -> pull)."""

    def __init__(self, clock):
        self.clock = clock
        self.fixtures = {}          # (bookmaker, source, fid) -> Fixture
        self.refresh_calls = []
        self.on_refresh = None      # callable(req) -> RefreshResult
        self.usable_sources = {}    # (bk, src) -> bool usable

    def current_fixture(self, bk, src, fid, now, *, market_id=None):
        fx = self.fixtures.get((bk, src, fid))
        return (fx, None, None) if fx is not None else None

    def source_state(self, bk, src, now=None):
        usable = self.usable_sources.get((bk, src), True)
        return {"bookmaker": bk, "source": src, "usable": usable,
                "state": "usable" if usable else "gap", "reasons": [], "age": 5.0,
                "deadline": None, "epoch": "e1", "seq": 1}

    def refresh_market(self, bk, src, req):
        self.refresh_calls.append(req)
        if self.on_refresh is not None:
            return self.on_refresh(req)
        return refresh_mod.RefreshResult(req.request_id, req.candidate_id, bk, req.fixture_id,
                                         refresh_mod.STATUS_REFRESHED, matched_requested_markets=True, matched_requested_selections=True)


def _opp(now, *, live=False, profit=3.0):
    return {"key": "opp1", "live": live, "profit": profit, "market": "h2h", "settlement": "verified", "klass": "confirmed", "event": {"sport": "tennis"}, "stake": 100.0, "legs": [
        {"bookmaker": "BookA", "source": "prematch", "fixture": "f1", "market_id": "m1",
         "selection_id": "s1", "price": 2.20, "outcome": "home"},
        {"bookmaker": "BookB", "source": "prematch", "fixture": "f2", "market_id": "m2",
         "selection_id": "s2", "price": 2.20, "outcome": "away"}]}


def _setup(clock, age_bk="BookA"):
    hub = FakeHub(clock)
    now = clock.t
    hub.fixtures[("BookA", "prematch", "f1")] = _fx("f1", [_market("m1", "s1", 2.20, now - age_bk if isinstance(age_bk, float) else now)], now)
    hub.fixtures[("BookB", "prematch", "f2")] = _fx("f2", [_market("m2", "s2", 2.20, now)], now)
    return hub


def test_missing_native_ids_refused_without_refresh():
    clock = _Clock()
    hub = _setup(clock)
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False)
    opp = _opp(clock.t)
    opp["legs"][0] = {**opp["legs"][0], "selection_id": None}
    res = rev.revalidate_sync(opp, None, now=clock.t, force=True)
    assert res["status"] == "invalidated", res
    assert "missing_native_ids" in (res["reason"] or ""), res
    assert hub.refresh_calls == [], "missing ids must never become fixture-wide refresh"
    rev.close(wait=False)


def test_live_manual_revalidation_never_invalidates():
    clock = _Clock()
    hub = _setup(clock)
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False)
    res = rev.revalidate_sync(_opp(clock.t, live=True), None, now=clock.t, force=True)
    assert res["status"] != "invalidated", res
    assert hub.refresh_calls == [], res
    rev.close(wait=False)




def test_nike_warning_leg_forces_fresh_refresh():
    """Baseline #2(a): dc_1x2_warning at age 5s must not short-circuit fresh_enough."""
    clock = _Clock()
    now = clock.t
    hub = FakeHub(clock)
    hub.fixtures[("BookA", "prematch", "f1")] = _fx("f1", [_market(
        "m1", "s1", 2.20, now - 5, extra={"dc_1x2_warning": True, "needs_revalidation": True},
        confirmed_at=now - 5)], now)
    hub.fixtures[("BookB", "prematch", "f2")] = _fx("f2", [_market("m2", "s2", 2.20, now, confirmed_at=now)], now)

    def newer(req):
        t = clock.t
        if req.fixture_id == "f1":
            hub.fixtures[("BookA", "prematch", "f1")] = _fx(
                "f1", [_market("m1", "s1", 2.20, t, confirmed_at=t)], t)
        return refresh_mod.RefreshResult(req.request_id, req.candidate_id, req.bookmaker, req.fixture_id,
                                         refresh_mod.STATUS_REFRESHED,
                                         matched_requested_markets=True, matched_requested_selections=True)
    hub.on_refresh = newer
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False)
    res = rev.revalidate_sync(_opp(now, profit=3.0), None, now=now, force=False)
    assert hub.refresh_calls, "Nike warning leg must trigger a real refresh"
    assert all(c.force_fresh for c in hub.refresh_calls), hub.refresh_calls
    assert res["status"] == "confirmed", res
    assert res["allocation"] and res["allocation"].get("valid"), res
    # Rovnaké ceny a epizóda po zmene rozpočtu nesmú zdediť starú alokáciu.
    for stake in (65, 50):
        updated = rev.revalidate_sync(dict(_opp(now, profit=3.0), stake=stake), now=now, force=False)
        assert updated["allocation"]["total_stake"] == stake, updated
    rev.close(wait=False)


def test_stale_15_30s_leg_forces_refresh_and_newer_proof():
    """Baseline #2(b): normal leg aged 20s (15<age<30) + mandatory refresh must
    demand cat >= started_at, not merely publish-window freshness."""
    clock = _Clock()
    now = clock.t
    hub = FakeHub(clock)
    hub.fixtures[("BookA", "prematch", "f1")] = _fx(
        "f1", [_market("m1", "s1", 2.20, now - 20, confirmed_at=now - 20)], now)
    hub.fixtures[("BookB", "prematch", "f2")] = _fx(
        "f2", [_market("m2", "s2", 2.20, now, confirmed_at=now)], now)

    def ack_only(req):
        return refresh_mod.RefreshResult(req.request_id, req.candidate_id, req.bookmaker, req.fixture_id,
                                         refresh_mod.STATUS_REFRESHED,
                                         matched_requested_markets=True, matched_requested_selections=True)
    hub.on_refresh = ack_only
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False)
    res = rev.revalidate_sync(_opp(now, profit=3.0), None, now=now, force=False)
    assert hub.refresh_calls, "20s-old leg exceeds fresh_without_reval (15s) — refresh mandatory"
    assert res["status"] == "invalidated", res
    assert "stale_after_refresh" in (res["reason"] or ""), res
    rev.close(wait=False)


def test_previous_episode_quote_needs_new_proof():
    clock = _Clock()
    hub = _setup(clock)
    old = clock.t - 9
    hub.fixtures[("BookA", "prematch", "f1")] = _fx(
        "f1", [_market("m1", "s1", 2.20, old, confirmed_at=old)], clock.t)
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False)
    opp = dict(_opp(clock.t), identity_verified=True, active_since=clock.t)
    try:
        result = rev.revalidate_sync(opp, now=clock.t, force=False)
        assert [req.bookmaker for req in hub.refresh_calls] == ["BookA"], result
        assert result["status"] == "invalidated" and "stale_after_refresh" in result["reason"]
        hub.refresh_calls.clear()
        opp.update(identity_verified=False, identity_provisional=True, klass='provisional', key='diagnostic')
        result = rev.revalidate_sync(opp, now=clock.t, force=False)
        assert [req.bookmaker for req in hub.refresh_calls] == ['BookA'], result
    finally:
        rev.close()


def test_matched_flags_required_for_refreshed():
    clock = _Clock()
    now = clock.t
    hub = _setup(clock)

    def unmatched(req):
        t = clock.t
        bk = req.bookmaker
        key = (bk, "prematch", req.fixture_id)
        hub.fixtures[key] = _fx(req.fixture_id, [hub.fixtures[key].markets[0]], t)
        return refresh_mod.RefreshResult(req.request_id, req.candidate_id, bk, req.fixture_id,
                                         refresh_mod.STATUS_REFRESHED, matched_requested_markets=False, matched_requested_selections=False)  # matched_* False
    hub.on_refresh = unmatched
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False)
    res = rev.revalidate_sync(_opp(now), None, now=now, force=True)
    assert res["status"] == "invalidated", res
    assert "mismatch" in (res["reason"] or ""), res
    rev.close(wait=False)


def test_background_manual_race_preserves_manual_result():
    """Baseline #5(a): slow background trigger + concurrent force sync + prune
    must not KeyError or clobber; stale background result is generation-fenced."""
    clock = _Clock()
    now = clock.t
    hub = _setup(clock)
    gate = threading.Event()
    entered = threading.Event()

    def slow(req):
        entered.set()
        gate.wait(timeout=5)
        t = clock.t
        key = (req.bookmaker, "prematch", req.fixture_id)
        m = hub.fixtures[key].markets[0]
        hub.fixtures[key] = _fx(req.fixture_id, [_market(m.id, m.selections[0].id, 2.20, t, confirmed_at=t)], t)
        return refresh_mod.RefreshResult(req.request_id, req.candidate_id, req.bookmaker, req.fixture_id,
                                         refresh_mod.STATUS_REFRESHED,
                                         matched_requested_markets=True, matched_requested_selections=True)
    hub.on_refresh = slow
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=True)
    opp = _opp(now)
    rev.trigger(opp, None, now=now, force=True)
    assert entered.wait(timeout=5), "background job never started"
    outcome = {}

    def manual():
        try:
            outcome["res"] = rev.revalidate_sync(opp, None, now=now, force=True)
        except BaseException as e:  # noqa: BLE001
            outcome["err"] = e
    th = threading.Thread(target=manual)
    th.start()
    time.sleep(0.2)
    rev.prune(set())          # background finishing now must not delete manual job's record
    gate.set()
    th.join(timeout=10)
    assert "err" not in outcome, outcome
    final = rev.state_for("opp1")
    assert final["status"] == "confirmed", final
    rev.close(wait=False)


def test_close_drains_without_false_confirmation():
    clock = _Clock()
    now = clock.t
    hub = _setup(clock)
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=True)
    rev.trigger(_opp(now), None, now=now, force=True)
    rev.close(wait=True, timeout=10)
    st = rev.state_for("opp1")
    assert st["status"] in ("confirmed", "refreshing"), st
    if st["status"] == "confirmed":
        assert st["allocation"], st


def test_source_silence_usable_not_removed():
    """Review #7: usable zdroj bez fixture = fixture_removed (zdroj je autoritatívny);
    silent patrí k NIE usable zdroju. Oba prípady sú invalidated, nikdy confirmed."""
    clock = _Clock()
    now = clock.t
    hub = FakeHub(clock)  # no fixtures, sources usable -> fixture_removed
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False)
    res = rev.revalidate_sync(_opp(now), None, now=now, force=False)
    assert res["status"] == "invalidated", res
    assert "fixture_removed" in (res["reason"] or ""), res
    rev.close(wait=False)
    # a NIE usable (silent) zdroj bez fixture = source_silent
    clock2 = _Clock()
    hub2 = FakeHub(clock2)
    hub2.usable_sources[("BookA", "prematch")] = False
    rev2 = ArbRevalidator(hub2, clock=clock2, auto_enabled=False)
    res2 = rev2.revalidate_sync(_opp(clock2.t), None, now=clock2.t, force=False)
    assert res2["status"] == "invalidated" and "source_silent" in (res2["reason"] or ""), res2
    rev2.close(wait=False)


class _ReviewQ:
    def __init__(self):
        self.submitted = []

    def submit(self, **kw):
        self.submitted.append(kw)
        return {"proposal_id": "rev-1"}


def _post_reprice(clock, *, a_price, b_age_at_start, done_offset):
    """A is mandatory (20 s old at start) and refreshes to `a_price`; B is fresh
    enough at start (no refresh) with cat = T-b_age_at_start. Clock ends at
    T+done_offset, so B's proof age at completion is b_age_at_start+done_offset."""
    now = clock.t
    hub = FakeHub(clock)
    hub.fixtures[("BookA", "prematch", "f1")] = _fx(
        "f1", [_market("m1", "s1", a_price, now - 20, confirmed_at=now - 20)], now)
    hub.fixtures[("BookB", "prematch", "f2")] = _fx(
        "f2", [_market("m2", "s2", 2.20, now - b_age_at_start,
                       confirmed_at=now - b_age_at_start)], now)

    def newer(req):
        t = now + done_offset
        clock.t = t
        if req.fixture_id == "f1":
            hub.fixtures[("BookA", "prematch", "f1")] = _fx(
                "f1", [_market("m1", "s1", a_price, t, confirmed_at=t)], t)
        return refresh_mod.RefreshResult(req.request_id, req.candidate_id, req.bookmaker,
                                         req.fixture_id, refresh_mod.STATUS_REFRESHED,
                                         matched_requested_markets=True,
                                         matched_requested_selections=True)
    hub.on_refresh = newer
    q = _ReviewQ()
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False, review_queue=q)
    return rev, q, _opp(now, profit=3.0)  # pre-refresh profit < 10 % tier


def test_post_reprice_high_roi_stale_leg_rejected_and_review_queued():
    """#3 core: post-refresh ROI >= 20 % must still run the <=15 s age gate.
    B was 12 s old at request (no refresh) but 22 s old at completion;
    confirmed profit ~26.9 % (3.0 x 2.20) must invalidate AND queue review."""
    clock = _Clock()
    rev, q, opp = _post_reprice(clock, a_price=3.0, b_age_at_start=12.0, done_offset=10.0)
    res = rev.revalidate_sync(opp, None, now=clock.t, force=False)
    assert res["status"] == "invalidated", res
    assert "stale_after_refresh" in (res["reason"] or ""), res
    assert res["confirmed_profit"] is not None and res["confirmed_profit"] >= 20.0, res
    assert q.submitted, ">=20 % post-reprice must enqueue high-ROI review"
    assert res["high_roi_review_id"] == "rev-1", res
    rev.close(wait=False)


def test_post_reprice_high_roi_requires_post_request_confirmation():
    """#3 exact: B within 15 s at completion (age 14) but confirmed BEFORE the
    request (cat < started_at) is not exact confirmation at >= 20 %."""
    clock = _Clock()
    rev, q, opp = _post_reprice(clock, a_price=3.0, b_age_at_start=12.0, done_offset=2.0)
    res = rev.revalidate_sync(opp, None, now=clock.t, force=False)
    assert res["status"] == "invalidated", res
    assert "stale_after_refresh" in (res["reason"] or ""), res
    assert q.submitted, ">=20 % post-reprice must enqueue high-ROI review"
    rev.close(wait=False)


def test_post_reprice_high_roi_post_request_confirmation_confirms():
    """Positive control: both legs confirmed at/after the request and within
    15 s at >= 20 % -> confirmed, review queued."""
    clock = _Clock()
    rev, q, opp = _post_reprice(clock, a_price=3.0, b_age_at_start=0.0, done_offset=2.0)
    res = rev.revalidate_sync(opp, None, now=clock.t, force=False)
    assert res["status"] == "confirmed", res
    assert res["confirmed_profit"] is not None and res["confirmed_profit"] >= 20.0, res
    assert q.submitted and res["high_roi_review_id"] == "rev-1", res
    rev.close(wait=False)


def test_post_reprice_mid_tier_keeps_existing_gate():
    """10-19.9 % tier unchanged: age gate applies (14 s passes), but the
    post-request-confirmation rule is scoped to >= 20 % only."""
    clock = _Clock()
    rev, q, opp = _post_reprice(clock, a_price=2.5, b_age_at_start=12.0, done_offset=2.0)
    res = rev.revalidate_sync(opp, None, now=clock.t, force=False)
    assert res["status"] == "confirmed", res
    assert res["confirmed_profit"] is not None and 10.0 <= res["confirmed_profit"] < 20.0, res
    assert not q.submitted, res
    rev.close(wait=False)

class _GatedHub:
    """Každý refresh blokuje na vlastnej bráne; entered[i] signalizuje štart volania i."""
    def __init__(self, foreign_id=None):
        self.foreign_id = foreign_id
        self.calls = []
        self.entered = [threading.Event() for _ in range(4)]
        self.gates = [threading.Event() for _ in range(4)]

    def refresh_market(self, bk, src, req):
        idx = len(self.calls)
        self.calls.append((bk, src, req))
        self.entered[idx].set()
        assert self.gates[idx].wait(timeout=10), f"hub gate {idx} never released"
        result = refresh_mod.RefreshResult(
            req.request_id, req.candidate_id, bk, req.fixture_id,
            refresh_mod.STATUS_REFRESHED, elapsed_ms=idx + 1,
            markets={"m1": {"prices": {"s1": 2.20}}},
            matched_requested_markets=True, matched_requested_selections=True)
        return replace(result, **{self.foreign_id: "other"}) if self.foreign_id else result


def _leg_req(rid, cand):
    return refresh_mod.RefreshRequest(bookmaker="BookA", fixture_id="f1", request_id=rid,
                                      candidate_id=cand, market_ids=("m1",), selection_ids=("s1",),
                                      force_fresh=True, max_confirmed_age_sec=30.0)


def _join_leg(rev, req, started_at, release):
    # Uvoľni Hub až pri čakaní na konkrétneho lídra, nezávisle od počítadiel.
    with rev._lock:
        (done, _, _), = rev._inflight_legs.values()
    wait = done.wait

    def release_and_wait(timeout):
        release.set()
        return wait(timeout)

    with patch.object(done, "wait", release_and_wait):
        return rev._call_leg_refresh("BookA", "prematch", req, started_at=started_at)


def _leg_counts(rev):
    stats = rev.stats()
    return stats["refresh_calls"], stats["deduped_leg"]


def _replacement_counts(*, third):
    clock = _Clock(1000.0)
    hub = _GatedHub()
    req_a, req_b = _leg_req("reqA", "candA"), _leg_req("reqB", "candB")
    with closing(ArbRevalidator(hub, clock=clock, auto_enabled=False)) as rev, ThreadPoolExecutor(2) as pool:
        try:
            first = pool.submit(rev._call_leg_refresh, "BookA", "prematch", req_a, clock.t)
            assert hub.entered[0].wait(5), "leader A never entered hub"
            clock.t = 1001.0
            second = pool.submit(rev._call_leg_refresh, "BookA", "prematch", req_b, clock.t)
            assert hub.entered[1].wait(5), "replacement leader B never entered hub"
            during = _leg_counts(rev)
            hub.gates[0].set()
            a = first.result(timeout=5)  # A dobehne, kým B ešte beží.
            if third:
                hub.gates[2].set()  # Prípadné chybné tretie volanie nesmie uviaznuť.
                c = _join_leg(rev, _leg_req("reqC", "candC"), clock.t, hub.gates[1])
                assert (c.request_id, c.candidate_id, c.elapsed_ms, c.deduplicated) == ("reqC", "candC", 2, True)
        finally:
            for gate in hub.gates:
                gate.set()
        b = second.result(timeout=5)
        assert hub.calls == [("BookA", "prematch", req_a), ("BookA", "prematch", req_b)]
        assert (a.request_id, a.candidate_id, a.elapsed_ms, a.deduplicated) == ("reqA", "candA", 1, False)
        assert (b.request_id, b.candidate_id, b.elapsed_ms, b.deduplicated) == ("reqB", "candB", 2, False)
        return during, _leg_counts(rev)


def test_replacement_is_a_second_hub_call_without_a_follower():
    counts = _replacement_counts(third=False)
    assert counts == ((2, 0), (2, 0)), counts


def test_replaced_leader_survives_old_leader_completion_third_joins():
    """Po dokončení A sa C s rovnakým cutoffom ako B pripojí k B."""
    counts = _replacement_counts(third=True)
    assert counts == ((2, 0), (2, 1)), counts


def test_original_leader_shares_only_bound_evidence_with_follower():
    for foreign_id in (None, "request_id", "candidate_id"):
        clock = _Clock()
        hub = _GatedHub(foreign_id)
        req = _leg_req("reqA", "candA")
        with closing(ArbRevalidator(hub, clock=clock, auto_enabled=False)) as rev, ThreadPoolExecutor(1) as pool:
            first = pool.submit(rev._call_leg_refresh, "BookA", "prematch", req, clock.t)
            try:
                assert hub.entered[0].wait(5)
                hub.gates[1].set()
                follower = _join_leg(rev, _leg_req("reqB", "candB"), clock.t, hub.gates[0])
            finally:
                hub.gates[0].set()
            leader = first.result(timeout=5)
            assert hub.calls == [("BookA", "prematch", req)]
            assert _leg_counts(rev) == (1, 1)
            assert not leader.deduplicated and follower.deduplicated
            assert (follower.request_id, follower.candidate_id) == ("reqB", "candB")
            expected = {} if foreign_id else {"m1": {"prices": {"s1": 2.20}}}
            assert leader.markets == follower.markets == expected, foreign_id


def test_failed_pool_submit_preserves_concurrent_manual_record():
    """Zlyhaný submit triggera nesmie prepísať záznam, ktorý medzitým vytvoril
    a dokončil súbežný manuálny revalidate_sync (gen N+1)."""
    clock = _Clock()
    now = clock.t
    hub = FakeHub(clock)
    hub.fixtures[("BookA", "prematch", "f1")] = _fx(
        "f1", [_market("m1", "s1", 2.20, now, confirmed_at=now)], now)
    hub.fixtures[("BookB", "prematch", "f2")] = _fx(
        "f2", [_market("m2", "s2", 2.20, now, confirmed_at=now)], now)
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=True)
    opp = _opp(now)
    manual = {}

    class _FailingPool:
        def submit(self, fn, *a):
            # Medzitým (po uvoľnení locku triggera, pred submitom) prebehne manuál.
            manual["res"] = rev.revalidate_sync(opp, None, now=now, force=True)
            raise RuntimeError("pool shutdown")

        def shutdown(self, wait=False):
            pass

    rev._pool.shutdown(wait=True)
    rev._pool = _FailingPool()
    out = rev.trigger(opp, None, now=now, force=True)
    assert manual["res"]["status"] == "confirmed", manual
    st = rev.state_for("opp1")
    assert st["status"] == "confirmed", st
    assert st["generation"] == manual["res"]["generation"] == 2, st
    assert out["status"] == "confirmed" and out["generation"] == 2, out
    assert not rev._inflight_opps, rev._inflight_opps
    stats = rev.stats()
    assert stats["triggered"] == 2 and stats["by_status"]["confirmed"] == 1, stats
    rev.close(wait=False)
def test_timings_sync_roundtrip_total_and_no_refresh_leg():
    """Sync (sequential mode via parallel_legs=False): two refreshed legs run SEQUENTIALLY,
    so record collector_roundtrip_ms = SUM of leg roundtrips (1 s + 2 s), queue_wait=0.
    Per-leg queue_wait_ms carries the prior sequential wait (leg B waited 1 s behind leg A).
    refresh_elapsed_ms keeps the collector/coordinator-reported value distinct from Inspector wall time."""
    mono = [0.0]
    clock = _Clock()
    now = clock.t
    hub = FakeHub(clock)
    hub.fixtures[("BookA", "prematch", "f1")] = _fx(
        "f1", [_market("m1", "s1", 2.20, now - 20, confirmed_at=now - 20)], now)
    hub.fixtures[("BookB", "prematch", "f2")] = _fx(
        "f2", [_market("m2", "s2", 2.20, now - 20, confirmed_at=now - 20)], now)
    delays = {"BookA": 1.0, "BookB": 2.0}

    def slower(req):
        clock.t = clock.t + delays[req.bookmaker]
        mono[0] += delays[req.bookmaker]
        t = clock.t
        key = (req.bookmaker, "prematch", req.fixture_id)
        m = hub.fixtures[key].markets[0]
        hub.fixtures[key] = _fx(req.fixture_id,
                                [_market(m.id, m.selections[0].id, 2.20, t, confirmed_at=t)], t)
        return refresh_mod.RefreshResult(req.request_id, req.candidate_id, req.bookmaker,
                                         req.fixture_id, refresh_mod.STATUS_REFRESHED,
                                         elapsed_ms=2500, matched_requested_markets=True,
                                         matched_requested_selections=True)
    hub.on_refresh = slower
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False,
                         monotonic=lambda: mono[0], parallel_legs=False)
    res = rev.revalidate_sync(_opp(now), None, now=now, force=True)
    assert res["status"] == "confirmed", res
    tm = res["timings"]
    assert tm["queue_wait_ms"] == 0.0, tm
    assert tm["collector_roundtrip_ms"] == 3000.0, tm
    assert tm["total_ms"] == 3000.0, tm
    leg_a, leg_b = res["legs"]
    assert leg_a["bookmaker"] == "BookA", leg_a
    assert leg_a["queue_wait_ms"] == 0.0, leg_a
    assert leg_a["collector_roundtrip_ms"] == 1000.0, leg_a
    assert leg_a["refresh_elapsed_ms"] == 2500, leg_a
    assert leg_a["deduplicated"] is False, leg_a
    assert leg_a["total_ms"] == 1000.0, leg_a
    assert leg_b["queue_wait_ms"] == 1000.0, leg_b
    assert leg_b["collector_roundtrip_ms"] == 2000.0, leg_b
    assert leg_b["total_ms"] == 3000.0, leg_b
    rev.close(wait=False)


def test_timings_async_pool_queue_wait():
    """Async: single-worker pool busy with opp1; opp2 requested at mono 3 but only picked
    up at mono 8 -> record queue_wait 5000 ms on top of its own sequential roundtrips
    (2 x 1 s). Per-leg queue_wait adds the pool wait to each leg's sequential wait, so
    leg totals (6000/7000) include both."""
    mono = [0.0]
    clock = _Clock()
    now = clock.t
    hub = _setup(clock)
    gate = threading.Event()
    entered = threading.Event()

    def handler(req):
        if req.candidate_id == "opp1" and not entered.is_set():
            entered.set()
            assert gate.wait(timeout=10), "opp1 gate never released"
        if req.candidate_id == "opp2":
            mono[0] += 1.0
            clock.t = clock.t + 1.0
        t = clock.t
        key = (req.bookmaker, "prematch", req.fixture_id)
        m = hub.fixtures[key].markets[0]
        hub.fixtures[key] = _fx(req.fixture_id,
                                [_market(m.id, m.selections[0].id, 2.20, t, confirmed_at=t)], t)
        return refresh_mod.RefreshResult(req.request_id, req.candidate_id, req.bookmaker,
                                         req.fixture_id, refresh_mod.STATUS_REFRESHED,
                                         elapsed_ms=900, matched_requested_markets=True,
                                         matched_requested_selections=True)
    hub.on_refresh = handler
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=True, max_workers=1,
                         monotonic=lambda: mono[0])
    rev.trigger(_opp(now), None, now=now, force=True)
    assert entered.wait(timeout=5), "opp1 never entered hub"
    mono[0] = 3.0
    rev.trigger(dict(_opp(now), key="opp2"), None, now=now, force=True)
    mono[0] = 8.0
    gate.set()
    st = {}
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        st = rev.state_for("opp2")
        if st["status"] in ("confirmed", "invalidated"):
            break
        time.sleep(0.02)
    assert st["status"] == "confirmed", st
    tm = st["timings"]
    assert tm["queue_wait_ms"] == 5000.0, tm
    assert tm["collector_roundtrip_ms"] == 2000.0, tm
    assert tm["total_ms"] == 7000.0, tm
    legs = {l["bookmaker"]: l for l in st["legs"]}
    assert legs["BookA"]["queue_wait_ms"] == 5000.0, legs["BookA"]
    assert legs["BookA"]["collector_roundtrip_ms"] == 1000.0, legs["BookA"]
    assert legs["BookA"]["refresh_elapsed_ms"] == 900, legs["BookA"]
    assert legs["BookA"]["total_ms"] == 6000.0, legs["BookA"]
    assert legs["BookB"]["queue_wait_ms"] == 6000.0, legs["BookB"]
    assert legs["BookB"]["total_ms"] == 7000.0, legs["BookB"]
    rev.close(wait=False)


def test_timings_dedup_follower_leg():
    """Deduped follower: Inspector time waiting on the leader counts as queue_wait, NOT
    collector roundtrip (upstream counted once, on the leader). refresh_elapsed_ms keeps
    the leader's collector-reported 1234 ms; deduplicated=True marks the share."""
    mono = [0.0]
    clock = _Clock()
    now = clock.t
    hub = FakeHub(clock)
    hub.fixtures[("BookA", "prematch", "f1")] = _fx(
        "f1", [_market("m1", "s1", 2.20, now, confirmed_at=now)], now)
    hub.fixtures[("BookB", "prematch", "f2")] = _fx(
        "f2", [_market("m2", "s2", 2.20, now, confirmed_at=now)], now)
    gate = threading.Event()
    entered = threading.Event()

    def handler(req):
        if req.bookmaker == "BookA" and not entered.is_set():
            entered.set()
            assert gate.wait(timeout=10), "leader gate never released"
        t = clock.t
        key = (req.bookmaker, "prematch", req.fixture_id)
        m = hub.fixtures[key].markets[0]
        hub.fixtures[key] = _fx(req.fixture_id,
                                [_market(m.id, m.selections[0].id, 2.20, t, confirmed_at=t)], t)
        return refresh_mod.RefreshResult(req.request_id, req.candidate_id, req.bookmaker,
                                         req.fixture_id, refresh_mod.STATUS_REFRESHED,
                                         elapsed_ms=1234, matched_requested_markets=True,
                                         matched_requested_selections=True)
    hub.on_refresh = handler
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False,
                         monotonic=lambda: mono[0])
    results = {}

    def run(name, opp):
        try:
            results[name] = rev.revalidate_sync(opp, None, now=now, force=True)
        except BaseException as e:  # noqa: BLE001
            results[name + "_err"] = e
    th1 = threading.Thread(target=run, args=("one", _opp(now)))
    th1.start()
    assert entered.wait(timeout=5), "leader never entered hub"
    th2 = threading.Thread(target=run, args=("two", dict(_opp(now), key="opp2")))
    th2.start()
    deadline = time.monotonic() + 5.0
    with rev._lock:
        while rev._stats["deduped_leg"] < 1:
            left = deadline - time.monotonic()
            assert left > 0, "follower never joined leader"
            rev._lock.wait(timeout=min(0.05, left))
    mono[0] = 4.0
    gate.set()
    th1.join(timeout=10)
    th2.join(timeout=10)
    assert not th1.is_alive() and not th2.is_alive(), results
    assert "one_err" not in results and "two_err" not in results, results
    assert results["one"]["status"] == "confirmed", results["one"]
    assert results["two"]["status"] == "confirmed", results["two"]
    leg_a1 = next(l for l in results["one"]["legs"] if l["bookmaker"] == "BookA")
    assert leg_a1["queue_wait_ms"] == 0.0, leg_a1
    assert leg_a1["collector_roundtrip_ms"] == 4000.0, leg_a1
    assert leg_a1["refresh_elapsed_ms"] == 1234, leg_a1
    leg_a2 = next(l for l in results["two"]["legs"] if l["bookmaker"] == "BookA")
    assert leg_a2["deduplicated"] is True, leg_a2
    assert leg_a2["queue_wait_ms"] == 4000.0, leg_a2
    assert leg_a2["collector_roundtrip_ms"] is None, leg_a2
    assert leg_a2["refresh_elapsed_ms"] == 1234, leg_a2
    assert results["two"]["timings"]["queue_wait_ms"] == 0.0, results["two"]["timings"]
    assert results["two"]["timings"]["total_ms"] == 4000.0, results["two"]["timings"]
    rev.close(wait=False)


def test_timings_timeout_leg_records_roundtrip():
    """Timeout leg: hub-synthesized timeout carries elapsed_ms=0, but the Inspector-measured
    sequential roundtrip (10 s monotonic) and record sum/total must still be recorded."""
    mono = [0.0]
    clock = _Clock()
    now = clock.t
    hub = FakeHub(clock)
    hub.fixtures[("BookA", "prematch", "f1")] = _fx(
        "f1", [_market("m1", "s1", 2.20, now - 20, confirmed_at=now - 20)], now)
    hub.fixtures[("BookB", "prematch", "f2")] = _fx(
        "f2", [_market("m2", "s2", 2.20, now, confirmed_at=now)], now)

    def handler(req):
        if req.bookmaker == "BookA":
            mono[0] += 10.0
            return refresh_mod.RefreshResult(req.request_id, req.candidate_id, req.bookmaker,
                                             req.fixture_id, refresh_mod.STATUS_TIMEOUT,
                                             elapsed_ms=0, error="http_timeout")
        return refresh_mod.RefreshResult(req.request_id, req.candidate_id, req.bookmaker,
                                         req.fixture_id, refresh_mod.STATUS_REFRESHED,
                                         matched_requested_markets=True,
                                         matched_requested_selections=True)
    hub.on_refresh = handler
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False,
                         monotonic=lambda: mono[0])
    res = rev.revalidate_sync(_opp(now), None, now=now, force=False)
    assert res["status"] == "invalidated", res
    leg_a = next(l for l in res["legs"] if l["bookmaker"] == "BookA")
    assert leg_a["status"] == "timeout", leg_a
    assert leg_a["collector_roundtrip_ms"] == 10000.0, leg_a
    assert leg_a["refresh_elapsed_ms"] == 0, leg_a
    assert leg_a["total_ms"] == 10000.0, leg_a
    assert res["timings"]["collector_roundtrip_ms"] == 10000.0, res["timings"]
    assert res["timings"]["total_ms"] == 10000.0, res["timings"]
    rev.close(wait=False)


def test_timings_missing_ids_have_no_collector_leg():
    """Early refuse (missing native ids): no collector dispatch anywhere, but queue/total
    timings still present on record and every leg (collector None per leg, 0.0 sum)."""
    clock = _Clock()
    hub = _setup(clock)
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False, monotonic=lambda: 0.0)
    opp = _opp(clock.t)
    opp["legs"][0] = {**opp["legs"][0], "selection_id": None}
    res = rev.revalidate_sync(opp, None, now=clock.t, force=True)
    assert res["status"] == "invalidated", res
    assert hub.refresh_calls == [], res
    assert res["timings"]["queue_wait_ms"] == 0.0, res["timings"]
    assert res["timings"]["collector_roundtrip_ms"] == 0.0, res["timings"]
    assert res["timings"]["total_ms"] == 0.0, res["timings"]
    assert all(l["collector_roundtrip_ms"] is None and l["refresh_elapsed_ms"] is None
               and l["deduplicated"] is False for l in res["legs"]), res["legs"]
    rev.close(wait=False)

def test_estimate_high_roi_gates_match_confirmed():
    """Estimate path (provisional verified, Main's manual-review contract) must run the
    SAME repriced gates as confirmed: >=20 % requires review enqueue + post-request
    confirmation. B fresh at start (12 s) but pre-request at completion (age 14) at
    ~26.9 % estimated profit -> invalidated (never estimated), review queued, with
    estimated_profit preserved for the manual-review view. Mirrors the confirmed
    test_post_reprice_high_roi_requires_post_request_confirmation shape."""
    clock = _Clock()
    now = clock.t
    hub = FakeHub(clock)
    hub.fixtures[("BookA", "prematch", "f1")] = _fx(
        "f1", [_market("m1", "s1", 3.0, now - 20, confirmed_at=now - 20)], now)
    hub.fixtures[("BookB", "prematch", "f2")] = _fx(
        "f2", [_market("m2", "s2", 2.20, now - 12, confirmed_at=now - 12)], now)

    def newer(req):
        t = now + 2.0
        clock.t = t
        if req.fixture_id == "f1":
            hub.fixtures[("BookA", "prematch", "f1")] = _fx(
                "f1", [_market("m1", "s1", 3.0, t, confirmed_at=t)], t)
        return refresh_mod.RefreshResult(req.request_id, req.candidate_id, req.bookmaker,
                                         req.fixture_id, refresh_mod.STATUS_REFRESHED,
                                         matched_requested_markets=True,
                                         matched_requested_selections=True)
    hub.on_refresh = newer
    q = _ReviewQ()
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False, review_queue=q)
    opp = dict(_opp(now, profit=3.0), settlement="verified", klass="provisional")
    res = rev.revalidate_sync(opp, None, now=now, force=False)
    assert res["status"] == "invalidated", res
    assert "stale_after_refresh" in (res["reason"] or ""), res
    assert res["estimated_profit"] is not None and res["estimated_profit"] >= 20.0, res
    assert res["confirmed_profit"] is None, res
    assert q.submitted, ">=20 % estimate must enqueue high-ROI review like confirmed"
    rev.close(wait=False)


def run() -> None:
    test_missing_native_ids_refused_without_refresh()
    test_live_manual_revalidation_never_invalidates()
    test_nike_warning_leg_forces_fresh_refresh()
    test_stale_15_30s_leg_forces_refresh_and_newer_proof()
    test_previous_episode_quote_needs_new_proof()
    test_matched_flags_required_for_refreshed()
    test_background_manual_race_preserves_manual_result()
    test_close_drains_without_false_confirmation()
    test_source_silence_usable_not_removed()
    test_post_reprice_high_roi_stale_leg_rejected_and_review_queued()
    test_post_reprice_high_roi_requires_post_request_confirmation()
    test_post_reprice_high_roi_post_request_confirmation_confirms()
    test_post_reprice_mid_tier_keeps_existing_gate()
    test_replacement_is_a_second_hub_call_without_a_follower()
    test_replaced_leader_survives_old_leader_completion_third_joins()
    test_original_leader_shares_only_bound_evidence_with_follower()
    test_failed_pool_submit_preserves_concurrent_manual_record()
    test_timings_sync_roundtrip_total_and_no_refresh_leg()
    test_timings_async_pool_queue_wait()
    test_timings_dedup_follower_leg()
    test_timings_timeout_leg_records_roundtrip()
    test_timings_missing_ids_have_no_collector_leg()
    test_estimate_high_roi_gates_match_confirmed()
    print("inspector revalidation tests: OK")


if __name__ == "__main__":
    run()
