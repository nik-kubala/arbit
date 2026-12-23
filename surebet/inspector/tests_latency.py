"""Deterministic R38 latency regressions; no network or bookmaker traffic."""
from __future__ import annotations

import threading
from dataclasses import replace
from types import SimpleNamespace

from ..ingestion import contract, refresh as refresh_mod
from ..ingestion.store import APPLIED, Applied
from . import arb as arb_mod
from .hub import Hub
from .revalidator import ArbRevalidator
from .tests_revalidation import FakeHub, _Clock, _fx, _market, _opp


def _pilot_opp(now, *, age=1.0, key="pilot"):
    opp = _opp(now, profit=3.0)
    opp["key"] = key
    for leg, bk, fid, mid, sid in zip(
            opp["legs"], ("FortunaSK", "NikeSK"), ("f1", "f2"), ("m1", "m2"), ("s1", "s2")):
        leg.update(bookmaker=bk, fixture=fid, market_id=mid, selection_id=sid,
                   price=2.05, updated=now - age, selection_stamped=True)
    return opp


def _pilot_hub(clock, *, age=1.0):
    hub = FakeHub(clock)
    now = clock.t
    for bk, fid, mid, sid in (("FortunaSK", "f1", "m1", "s1"), ("NikeSK", "f2", "m2", "s2")):
        m = _market(mid, sid, 2.05, now - age, confirmed_at=now - age)
        s = replace(m.selections[0], extra={"confirmed_at": now - age})
        hub.fixtures[(bk, "prematch", fid)] = _fx(fid, [replace(m, selections=(s,))], now)

    def refresh(req):
        t = clock.t
        key = (req.bookmaker, "prematch", req.fixture_id)
        mid = req.market_ids[0]
        sid = req.selection_ids[0]
        market = _market(mid, sid, 2.05, t, confirmed_at=t)
        seen = replace(market.selections[0], extra={"confirmed_at": t})
        hub.fixtures[key] = _fx(req.fixture_id, [replace(market, selections=(seen,))], t)
        markets, _, _ = refresh_mod.extract_market_confirmations(
            hub.fixtures[key], market_ids=(mid,), selection_ids=(sid,))
        return refresh_mod.RefreshResult(
            req.request_id, req.candidate_id, req.bookmaker, req.fixture_id,
            refresh_mod.STATUS_REFRESHED, markets=markets,
            matched_requested_markets=True, matched_requested_selections=True)

    hub.on_refresh = refresh
    return hub


def _trigger(rev, opp, now, *, pilot=False):
    done = threading.Event()
    rev.set_transition_hook(lambda _rec: done.set())
    kwargs = {"pilot": True} if pilot else {}
    rev.trigger(opp, None, now=now, **kwargs)
    assert done.wait(5), "revalidation did not finish"
    return rev.state_for(opp["key"])


def test_pilot_queue_wait_uses_pickup_age_and_marks_refreshing():
    clock = _Clock()
    hub = _pilot_hub(clock, age=1.0)
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=True, max_workers=1, parallel_legs=False)
    entered = threading.Event()
    release = threading.Event()
    rev._pool.submit(lambda: (entered.set(), release.wait(5)))
    assert entered.wait(2)
    try:
        opp = _pilot_opp(clock.t, age=1.0)
        accepted = rev.trigger(opp, None, now=clock.t, pilot=True)
        assert accepted["status"] == "refreshing"
        assert rev.state_for(opp["key"])["status"] == "refreshing"
        assert accepted["generation"] > 0
        assert accepted["generation"] == rev.state_for(opp["key"])["generation"]
        clock.t += 4.0                 # enqueue age 1 s -> pickup age 5 s
        deadline = threading.Event()
        rev.set_transition_hook(lambda _rec: deadline.set())
        release.set()
        assert deadline.wait(5)
        result = rev.state_for(opp["key"])
        assert result["status"] == "confirmed", result
        assert len(hub.refresh_calls) == 2, hub.refresh_calls
        assert all(req.max_confirmed_age_sec == 2.0 for req in hub.refresh_calls)
        assert all(leg["confirmed_at"] == clock.t for leg in result["legs"]), result["legs"]
    finally:
        release.set()
        rev.close(wait=False)


def test_pilot_two_second_scope_leaves_general_and_manual_policy():
    for pilot in (False, True):
        clock = _Clock()
        hub = _pilot_hub(clock, age=5.0)
        rev = ArbRevalidator(hub, clock=clock, auto_enabled=True, max_workers=1, parallel_legs=False)
        try:
            result = _trigger(rev, _pilot_opp(clock.t, age=5.0), clock.t, pilot=pilot)
            assert result["status"] == "confirmed", result
            assert bool(hub.refresh_calls) is pilot, (pilot, hub.refresh_calls)
        finally:
            rev.close(wait=False)

    clock = _Clock()
    hub = _pilot_hub(clock, age=5.0)
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False, max_workers=1, parallel_legs=False)
    try:
        result = rev.revalidate_sync(_pilot_opp(clock.t, age=5.0), None, now=clock.t)
        assert result["status"] == "confirmed", result
        assert not hub.refresh_calls
    finally:
        rev.close(wait=False)


def test_pilot_selection_update_refreshes_and_preserves_store_times():
    from ..ingestion import bridge, store
    from ..ingestion.tests_shared_contracts import _winner_market, _sel, _fx as fixture
    clock = _Clock()
    hub = _pilot_hub(clock)
    st = store.OddsStore(clock=clock)
    for seq in (1, 2):
        t = clock.t
        market = _winner_market("m1", confirmed_at=t, observed_at=t, sels=(
            _sel("s1", "home", 2.05), _sel("s3", "away", 3.5 + seq)))
        fx = fixture("f1", confirmed_at=t, observed_at=t, markets=(market,))
        batch = contract.Batch(bookmaker="FortunaSK", source="prematch", epoch="e1", seq=seq,
                               kind="snapshot", at=t, health=contract.Health(True, "ok", ttl=60), fixtures=(fx,))
        assert st.apply(batch).status == store.APPLIED
        [event], _ = bridge.export(st, "FortunaSK", False, t)
        if seq == 1:
            clock.t += 1
    quote = event.markets["h2h"]["home"][0]
    assert quote.updated == clock.t
    hub.fixtures["FortunaSK", "prematch", "f1"] = fx
    row = _pilot_opp(clock.t)
    row["legs"][0].update(updated=quote.updated, price=quote.price)
    rev = ArbRevalidator(hub, clock=clock)
    try:
        result = _trigger(rev, row, clock.t, pilot=True)
        assert result["status"] == "confirmed", result
        [req] = hub.refresh_calls
        assert (req.bookmaker, req.selection_ids, req.force_fresh) == ("FortunaSK", ("s1",), True)
        assert result["legs"][1]["confirmed_at"] == clock.t - 2
    finally:
        rev.close()


def test_selection_proof_failure_and_wire_age():
    for defect in ("stale", "invalid", "wrong_id", "sibling", "price", "missing", "newer_store"):
        clock = _Clock()
        hub = _pilot_hub(clock, age=8)
        refresh = hub.on_refresh
        def damaged(req):
            result = refresh(req)
            if req.bookmaker != "FortunaSK":
                return result
            key = req.bookmaker, "prematch", req.fixture_id
            fx = hub.fixtures[key]
            market = fx.markets[0]
            wire = result.markets[market.id]
            if defect in ("stale", "invalid"):
                s = replace(market.selections[0], extra={"cdp": {"confirmed_at": clock.t - 8 if defect == "stale" else True}})
                hub.fixtures[key] = replace(fx, markets=(replace(market, selections=(s,)),))
            elif defect == "wrong_id":
                return replace(result, request_id="other")
            elif defect == "sibling":
                wire["prices"] = {"other": 2.05}
            elif defect == "price":
                wire["prices"]["s1"] = True
            elif defect == "missing":
                return replace(result, markets={})
            else:
                clock.t += 0.25
                hub.fixtures[key] = replace(fx, markets=(replace(market, confirmed_at=clock.t),))
            return result
        hub.on_refresh = damaged
        rev = ArbRevalidator(hub, clock=clock, parallel_legs=False)
        try:
            row = _pilot_opp(clock.t, age=8)
            start = clock.t
            result = _trigger(rev, row, start, pilot=True)
            if defect == "newer_store":
                assert result["status"] == "confirmed", result
                assert result["legs"][0]["confirmed_at"] == result["legs"][0]["quote_updated_at"] == start
            else:
                assert result["status"] == "invalidated", (defect, result)
                if defect in ("stale", "invalid"):
                    manual = rev.revalidate_sync(row, now=start, force=True)
                    assert not manual["pilot"] and not any(l.get("pilot_confirmed_at") for l in manual["legs"])
        finally:
            rev.close()


def test_future_or_conflicting_selection_proof_never_promoted_by_wire():
    for force in (False, True):
        for conflict in (False, True):
            clock = _Clock()
            start = clock.t
            hub = _pilot_hub(clock)
            key = "FortunaSK", "prematch", "f1"

            def install(at):
                market = _market("m1", "s1", 2.05, at, confirmed_at=at)
                extra = {"confirmed_at": start + 5}
                if conflict:
                    extra = {"confirmed_at": at, "cdp": extra}
                sel = replace(market.selections[0], extra=extra)
                hub.fixtures[key] = _fx("f1", [replace(market, selections=(sel,))], at)

            install(start)
            normal = hub.on_refresh

            def refresh(req):
                if req.bookmaker != key[0]:
                    return normal(req)
                clock.t = start + 1
                result = normal(req)
                install(clock.t)
                clock.t = start + 2
                return result

            hub.on_refresh = refresh
            rev = ArbRevalidator(hub, clock=clock, parallel_legs=False)
            try:
                result = rev.revalidate_sync(_pilot_opp(start), now=start, force=force, pilot=True)
                assert any(req.bookmaker == key[0] for req in hub.refresh_calls)
                assert result["status"] == "invalidated" and not result["quotes_fresh"], result
                assert not result["legs"][0].get("pilot_confirmed_at")
            finally:
                rev.close()


def test_retained_selection_without_timestamp_never_inherits_sibling_proof():
    for force, defect in ((False, None), (True, None), (False, "repriced"), (True, "delayed")):
        clock = _Clock()
        hub = _pilot_hub(clock, age=8)
        key = "FortunaSK", "prematch", "f1"
        fx = hub.fixtures[key]
        old = fx.markets[0]
        retained = replace(old.selections[0], extra={})
        sibling = replace(retained, id="s3", price=3.0)
        hub.fixtures[key] = replace(fx, markets=(replace(old, selections=(retained, sibling)),))
        refresh = hub.on_refresh

        def sibling_only(req):
            if req.bookmaker != key[0]:
                if defect == "delayed":
                    clock.t += 31
                result = refresh(req)
                if defect == "repriced":
                    other = req.bookmaker, "prematch", req.fixture_id
                    current = hub.fixtures[other]
                    market = current.markets[0]
                    offer = replace(market.selections[0], price=1.5)
                    hub.fixtures[other] = replace(current, markets=(replace(market, selections=(offer,)),))
                    result.markets[market.id]["prices"][offer.id] = offer.price
                return result
            new = replace(sibling, price=3.1, extra={"confirmed_at": clock.t})
            market = replace(old, confirmed_at=clock.t, observed_at=clock.t, selections=(retained, new))
            current = hub.fixtures[key] = replace(fx, markets=(market,), confirmed_at=clock.t)
            wire, matched, offered = refresh_mod.extract_market_confirmations(
                current, market_ids=req.market_ids, selection_ids=req.selection_ids)
            assert matched and offered and wire["m1"]["prices"]["s1"] == 2.05
            return refresh_mod.RefreshResult(
                req.request_id, req.candidate_id, req.bookmaker, req.fixture_id,
                refresh_mod.STATUS_REFRESHED, markets=wire,
                matched_requested_markets=True, matched_requested_selections=True)

        hub.on_refresh = sibling_only
        rev = ArbRevalidator(hub, clock=clock, parallel_legs=False)
        try:
            row = _pilot_opp(clock.t, age=8)
            result = rev.revalidate_sync(row, now=clock.t, force=force, pilot=True)
            if defect:
                assert result["status"] == "invalidated", result
                assert result["reason"] == ("selection_price_changed" if defect == "repriced"
                                             else "FortunaSK:selection_proof_missing"), result
                assert not result["quotes_fresh"] and not result["allocation"]
                continue
            assert result["status"] == "detected" and result["reason"] == "selection_timestamp_missing", result
            assert not result["quotes_fresh"] and not result["guarantee_verified"]
            assert result["allocation"] is result["confirmed_profit"] is None
            leg = result["legs"][0]
            assert leg["confirmed_at"] is leg["quote_updated_at"] is leg["quote_age_sec"] is None
            other = rev.revalidate_sync(dict(row, key="other"), now=clock.t, force=force, pilot=True)
            assert other["legs"][0]["error"] == "pilot_leg_backoff"
            assert sum(r.bookmaker == key[0] for r in hub.refresh_calls) == 1
        finally:
            rev.close()


def test_staggered_pickups_share_network_and_back_off():
    for outcome in ("fresh", "pre_pickup", "wrong_id", "outage", "false_match"):
        clock = _Clock()
        hub = _pilot_hub(clock, age=1)
        key = "FortunaSK", "prematch", "f1"
        hub.fixtures[key] = _fx("f1", [_market("m1", "s1", 2.05, clock.t - 5)], clock.t)
        refresh = hub.on_refresh
        entered, release = threading.Event(), threading.Event()
        done = {name: threading.Event() for name in ("a", "b")}
        def block(req):
            prior = hub.fixtures[key]
            if outcome == "pre_pickup":
                result = refresh(req)
                delayed, hub.fixtures[key] = hub.fixtures[key], prior
            entered.set()
            assert release.wait(3)
            if outcome == "pre_pickup":
                hub.fixtures[key] = delayed
            else:
                result = refresh(req)
            if outcome in ("wrong_id", "outage", "false_match"):
                # No independent fresh observation in the store during the failing path.
                hub.fixtures[key] = prior
            if outcome == "wrong_id":
                return replace(result, request_id="foreign")
            if outcome == "outage":
                return replace(result, status=refresh_mod.STATUS_TIMEOUT)
            if outcome == "false_match":
                return replace(result, markets={})
            return result
        hub.on_refresh = block
        rev = ArbRevalidator(hub, clock=clock, max_workers=2)
        rev.set_transition_hook(lambda rec: done[rec["key"]].set())
        try:
            rev.trigger(_pilot_opp(clock.t, key="a"), now=clock.t, pilot=True)
            assert entered.wait(2)
            clock.t += 0.25
            rev.trigger(_pilot_opp(clock.t, key="b"), now=clock.t, pilot=True)
            with rev._lock:
                assert rev._lock.wait_for(lambda: rev._stats["deduped_leg"] == 1, timeout=2)
            release.set()
            assert done["a"].wait(2) and done["b"].wait(2)
            for name in ("a", "b"):
                good = outcome == "fresh" or (outcome == "pre_pickup" and name == "a")
                assert rev.state_for(name)["status"] == ("confirmed" if good else "invalidated"), outcome
            if outcome in ("outage", "false_match", "wrong_id"):
                for i in range(100):
                    res = _trigger(rev, _pilot_opp(clock.t, key=f"c{i}"), clock.t, pilot=True)
                    assert res["status"] == "invalidated", res
                    assert res["legs"][0]["error"] == "pilot_leg_backoff"
            assert len(hub.refresh_calls) == rev._stats["refresh_calls"] == 1, hub.refresh_calls
        finally:
            release.set()
            rev.close()


def test_pilot_gate_requires_attached_enabled_supported_active_pair():
    opp = _pilot_opp(1000.0, age=5.0)
    opp["state"] = "active"
    leg = opp["legs"][0]
    del leg["selection_stamped"]
    assert not arb_mod._pilot_revalidation_kwargs("dry_run", opp)
    leg["selection_stamped"] = None
    assert not arb_mod._pilot_revalidation_kwargs("dry_run", opp)
    leg["selection_stamped"] = True
    for mode in ("off", "dry_run", "halted", "live"):
        expected = {"pilot": True} if mode in ("dry_run", "live") else {}
        assert arb_mod._pilot_revalidation_kwargs(mode, opp) == expected
    assert arb_mod._pilot_revalidation_kwargs(None, opp) == {}
    search = "dry_run"
    unsupported = _pilot_opp(1000.0, age=5.0)
    unsupported["state"] = "active"
    unsupported["legs"][0]["bookmaker"] = "BookA"
    assert arb_mod._pilot_revalidation_kwargs(search, unsupported) == {}
    inactive = dict(opp, state="invalid")
    assert arb_mod._pilot_revalidation_kwargs(search, inactive) == {}
    live = dict(opp, live=True)
    assert arb_mod._pilot_revalidation_kwargs(search, live) == {}
    three_legs = dict(opp, legs=list(opp["legs"]) + [dict(opp["legs"][0])])
    assert arb_mod._pilot_revalidation_kwargs(search, three_legs) == {}


def test_first_pilot_pickup_does_not_inherit_general_cooldown():
    clock = _Clock()
    hub = _pilot_hub(clock, age=4)
    row = _pilot_opp(clock.t, age=4)
    rev = ArbRevalidator(hub, clock=clock)
    try:
        ordinary = _trigger(rev, row, clock.t)
        assert ordinary["reason"] == "fresh_enough" and not hub.refresh_calls
        pilot = _trigger(rev, row, clock.t, pilot=True)
        assert pilot["status"] == "confirmed" and len(hub.refresh_calls) == 2
        for _ in range(100):
            assert rev.trigger(row, pilot=True)["generation"] == pilot["generation"]
        assert len(hub.refresh_calls) == 2
    finally:
        rev.close()


def test_hub_change_callback_runs_outside_tracker_lock():
    hub = Hub.__new__(Hub)
    hub._clock = lambda: 1000.0
    hub._change_lock = threading.Lock()
    hub._change_listeners = []
    lock = threading.Lock()
    calls = []
    hub.add_change_listener(lambda: calls.append(lock.locked()))
    lane = SimpleNamespace(
        history=SimpleNamespace(room=lambda _sec: None),
        tracker=SimpleNamespace(lock=lock, ingest=lambda *_args: None),
        store=SimpleNamespace(apply=lambda _b, validated: Applied(APPLIED)),
        batches=0, fixtures_in=0, bytes_in=0, wait_sec=0.0, ingest_sec=0.0,
        last_batch=0.0, last_at={},
    )
    batch = SimpleNamespace(at=1000.0, kind="delta", fixtures=(object(),), removed=(),
                            source="prematch", health=SimpleNamespace(ttl=30.0))
    hub._apply(lane, batch, 1)
    assert calls == [False]

    lane.store.apply = lambda _b, validated: Applied("duplicate")
    hub._apply(lane, batch, 1)
    heartbeat = SimpleNamespace(at=1000.0, kind="delta", fixtures=(), removed=(),
                                source="prematch", health=batch.health)
    lane.store.apply = lambda _b, validated: Applied(APPLIED)
    hub._apply(lane, heartbeat, 1)
    assert calls == [False]


def _bare_arb():
    arb = arb_mod.ArbSearch.__new__(arb_mod.ArbSearch)
    arb.running = True
    arb._wake = threading.Event()
    arb._lock = threading.Lock()
    arb.interval = 0.5
    arb._hub_wake_guard()
    return arb


def _wake_threads(arb):
    return [thread for thread in threading.enumerate()
            if thread.name == arb._hub_wake_name and thread.is_alive()]


def test_wake_debounce_burst_compute_guard_and_interval_floor():
    assert arb_mod.HUB_WAKE_DEBOUNCE_SEC == 0.25
    assert arb_mod.SCAN_SEC == 0.5
    arb = _bare_arb()
    now = [1000.0]
    arb._hub_monotonic = lambda: now[0]
    try:
        for _ in range(100):
            now[0] += 0.001
            arb._on_hub_change()
        threads = _wake_threads(arb)
        assert len(threads) == 1, threads
        first = threads[0]
        assert arb._hub_wake_deadline == now[0] + arb_mod.HUB_WAKE_DEBOUNCE_SEC
        assert not arb._wake.is_set()

        now[0] = arb._hub_wake_deadline + 0.001
        with arb._hub_wake_guard():
            cond = arb._hub_wake_cond
            cond.notify_all()
        assert arb._wake.wait(1), "debounced wake did not fire"
        assert _wake_threads(arb) == [first]

        arb._wake.clear()
        arb._hub_computing = True
        arb._on_hub_change()
        assert arb._hub_wake_deadline is None
        assert not arb._wake.is_set()
        arb._hub_computing = False

        arb._on_hub_change()
        arb._hub_computing = True
        now[0] = arb._hub_wake_deadline + 0.001
        with arb._hub_wake_guard():
            cond = arb._hub_wake_cond
            cond.notify_all()
            assert cond.wait_for(lambda: arb._hub_wake_deadline is None, 1)
        assert not arb._wake.is_set()
        arb._hub_computing = False

        class Event:
            def __init__(self):
                self.waits = []
            def clear(self):
                pass
            def wait(self, timeout):
                self.waits.append(timeout)
                return True
        event = Event()
        arb._wake = event
        arb._wait_for_next_scan(0.1)
        arb._wait_for_next_scan(2.0)
        assert event.waits == [0.4, arb_mod.HUB_WAKE_DEBOUNCE_SEC], event.waits
    finally:
        arb._cancel_hub_wake()
    assert not _wake_threads(arb)
    assert arb._hub_wake_thread is None

    # A later run gets one fresh worker, not one thread per change.
    arb._wake = threading.Event()
    arb._on_hub_change()
    assert len(_wake_threads(arb)) == 1
    arb._cancel_hub_wake()
    assert not _wake_threads(arb)


def run():
    test_pilot_queue_wait_uses_pickup_age_and_marks_refreshing()
    test_pilot_two_second_scope_leaves_general_and_manual_policy()
    test_pilot_selection_update_refreshes_and_preserves_store_times()
    test_selection_proof_failure_and_wire_age()
    test_future_or_conflicting_selection_proof_never_promoted_by_wire()
    test_retained_selection_without_timestamp_never_inherits_sibling_proof()
    test_staggered_pickups_share_network_and_back_off()
    test_pilot_gate_requires_attached_enabled_supported_active_pair()
    test_first_pilot_pickup_does_not_inherit_general_cooldown()
    test_hub_change_callback_runs_outside_tracker_lock()
    test_wake_debounce_burst_compute_guard_and_interval_floor()
    print("inspector latency tests: OK")


if __name__ == "__main__":
    run()
