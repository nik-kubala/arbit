"""Deterministic R38 latency regressions; no network or bookmaker traffic."""
from __future__ import annotations

import threading
from dataclasses import replace
from types import SimpleNamespace

from ..ingestion import refresh as refresh_mod
from ..ingestion.store import APPLIED, Applied
from . import arb as arb_mod
from .hub import Hub
from .tests_revalidation import FakeHub, _Clock, _fx, _market, _opp


def _pilot_opp(now, *, age=1.0, key="pilot"):
    opp = _opp(now, profit=3.0)
    opp["key"] = key
    for leg, bk, fid, mid, sid in zip(
            opp["legs"], ("FortunaSK", "NikeSK"), ("f1", "f2"), ("m1", "m2"), ("s1", "s2")):
        leg.update(bookmaker=bk, fixture=fid, market_id=mid, selection_id=sid,
                   price=2.05, updated=now - age)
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
    arb._clock = lambda: now[0]
    arb._thread = None
    arb._end_run = lambda at: None
    arb._stop_ops_review_sync = lambda timeout: None
    cancel = arb._cancel_hub_wake
    def concurrent_batch():
        cancel()
        arb._on_hub_change()
    arb._cancel_hub_wake = concurrent_batch
    try:
        assert arb.stop()
        assert not _wake_threads(arb)
    finally:
        cancel()


def run():
    test_hub_change_callback_runs_outside_tracker_lock()
    test_wake_debounce_burst_compute_guard_and_interval_floor()
    print("inspector latency tests: OK")


if __name__ == "__main__":
    run()
