"""Focused regression tests for exact ArbRevalidator proof (baseline #2/#3/#5 + assignment).

FakeHub implements only the surface ArbRevalidator uses (current_fixture /
refresh_market / source_state). No network, no builds — parent runs the suite.
"""
from __future__ import annotations

import threading
import time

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
    def __init__(self):
        self.calls = []
        self.entered = [threading.Event() for _ in range(4)]
        self.gates = [threading.Event() for _ in range(4)]

    def refresh_market(self, bk, src, req):
        idx = len(self.calls)
        self.calls.append(req)
        self.entered[idx].set()
        assert self.gates[idx].wait(timeout=10), f"hub gate {idx} never released"
        return refresh_mod.RefreshResult(req.request_id, req.candidate_id, bk, req.fixture_id,
                                         refresh_mod.STATUS_REFRESHED, elapsed_ms=idx + 1,
                                         matched_requested_markets=True, matched_requested_selections=True)


def _leg_req(rid, cand):
    return refresh_mod.RefreshRequest(bookmaker="BookA", fixture_id="f1", request_id=rid,
                                      candidate_id=cand, market_ids=("m1",), selection_ids=("s1",),
                                      force_fresh=True, max_confirmed_age_sec=30.0)


def test_replaced_leader_survives_old_leader_completion_third_joins():
    """Starý leader nesmie pri dokončení zmazať registráciu náhradníka: tretí
    volajúci s cutoffom == čas náhradníka sa pripojí k náhradníkovi
    (deduplicated), nie je tretí súbežný leader."""
    clock = _Clock(1000.0)
    hub = _GatedHub()
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False)
    out = {}

    def call(name, req, started_at):
        try:
            out[name] = rev._call_leg_refresh("BookA", "prematch", req, started_at=started_at)
        except BaseException as e:  # noqa: BLE001
            out[name + "_err"] = e

    tA = threading.Thread(target=call, args=("A", _leg_req("reqA", "candA"), 1000.0))
    tA.start()
    assert hub.entered[0].wait(timeout=5), "leader A never entered hub"
    clock.t = 1001.0
    tB = threading.Thread(target=call, args=("B", _leg_req("reqB", "candB"), 1001.0))
    tB.start()
    assert hub.entered[1].wait(timeout=5), "replacement leader B never entered hub"
    hub.gates[0].set()          # starý leader A dobehne, kým B ešte beží
    tA.join(timeout=10)
    assert not tA.is_alive(), "leader A never finished"
    tC = threading.Thread(target=call, args=("C", _leg_req("reqC", "candC"), 1001.0))
    tC.start()
    # Condition-based sync bez sleepu: C sa pripojil k B (deduped_leg==2) alebo,
    # ak registrácia náhradníka zmizla, stal sa tretím leaderom (hub volanie 3).
    deadline = time.monotonic() + 5.0
    with rev._lock:
        while rev._stats["deduped_leg"] < 2 and len(hub.calls) < 3:
            left = deadline - time.monotonic()
            assert left > 0, "third caller neither joined replacement nor called hub"
            rev._lock.wait(timeout=min(0.05, left))
    hub.gates[1].set()
    hub.gates[2].set()
    tB.join(timeout=10)
    tC.join(timeout=10)
    assert not tB.is_alive() and not tC.is_alive(), out
    assert not any(k.endswith("_err") for k in out), out
    assert len(hub.calls) == 2, f"expected exactly 2 hub refreshes, got {len(hub.calls)}"
    assert out["A"].request_id == "reqA" and out["A"].elapsed_ms == 1 and not out["A"].deduplicated, out["A"]
    assert out["B"].request_id == "reqB" and out["B"].elapsed_ms == 2 and not out["B"].deduplicated, out["B"]
    assert out["C"].request_id == "reqC" and out["C"].candidate_id == "candC", out["C"]
    assert out["C"].deduplicated and out["C"].elapsed_ms == 2, out["C"]
    rev.close(wait=False)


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
    test_replaced_leader_survives_old_leader_completion_third_joins()
    test_failed_pool_submit_preserves_concurrent_manual_record()
    print("inspector revalidation tests: OK")


if __name__ == "__main__":
    run()
