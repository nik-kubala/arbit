"""Publication-verified bridge: Inspector producer signal publication_verified
across row -> view -> history -> BetTracker contract -> pilot-dispatch interface.

Tri-state contract (arb_history._pub_verified): True only from an explicit producer
signal after a genuine current PREMATCH proof (Lane._publication_proof); False on
detection/diagnostic/blocked/estimated/stale/rejected; never derived from
identity_verified alone. Offline, deterministic, no network, no ledger writes.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from .. import config
from ..identity import exact_name
from ..match_store import MatchStore
from . import betproof
from .arb import ArbSearch
from .arb_history import ArbHistory
from .devsource import A, B, Demo, DevSource, pump
from .revalidator import _opp_fingerprint
from .tests import _Clock, _hub
from .tests_blocked_capture import (_check, _comp, _fake_record_factory, _inp,
                                    _make_lane, _sb)
from .tests_proof_gates import _lane_with, _row


def _factory(clock, *, until="auto", pending=False, klass=None, settlement=None):
    """Row factory mirroring ArbSearch._record output incl. the publication flag."""
    base = _fake_record_factory(clock)

    def factory(sb, live, max_age, now, family, rating, diagnostic):
        rec = base(sb, live, max_age, now, family, rating, diagnostic)
        rec["publication_verified"] = False
        rec["identity_valid_until"] = (now + 3600.0) if until == "auto" else until
        rec["pending_recheck"] = pending
        if klass is not None:
            rec["klass"] = klass
        if settlement is not None:
            rec["settlement"] = settlement
        return rec

    return factory


def _harness(clock, **kw):
    _hub_, arb, lane = _make_lane(clock)
    arb._record = _factory(clock, **kw)
    arb._block_reason = lambda *a: None
    arb._verified_confidence = lambda sb: {"score": 100, "pairs": []}
    arb._terminal_reason = lambda opp, n: ("gone", "below_threshold")
    return arb, lane


def _confirmed(row, now, **kw):
    """Confirmed revalidator state in the real RevalidationRecord.to_dict() shape."""
    status = kw.get("status", "confirmed")
    cat = kw.get("cat", now)
    legs = []
    for leg in row["legs"]:
        legs.append({"bookmaker": leg["bookmaker"], "fixture_id": leg["fixture"],
                     "market_id": leg["market_id"], "selection_id": leg["selection_id"],
                     "outcome": leg["outcome"], "source": leg.get("source"),
                     "price": leg["price"] + kw.get("price_delta", 0.0),
                     "status": "refreshed", "confirmed_at": cat, "quote_updated_at": cat,
                     "selection_confirmed_at": cat})
    if kw.get("legacy"):
        del legs[1]["selection_confirmed_at"]
    if kw.get("retained"):
        legs[0]["selection_confirmed_at"] = cat - 1
    if kw.get("leg_status"):
        legs[1]["status"] = kw["leg_status"]
    if kw.get("source_delta"):
        legs[0]["source"] = "other"
    alloc_legs = [{"bookmaker": l["bookmaker"], "fixture": l["fixture_id"],
                   "market_id": l["market_id"], "selection_id": l["selection_id"],
                   "outcome": l["outcome"], "price": l["price"],
                   "stake": 50.0, "payout": 110.0} for l in legs]
    return {"opp_key": row["key"], "key": row["key"], "status": status,
            "confirmed_profit": 5.0 if status == "confirmed" else None,
            "completed_at": now, "episode_since": row["active_since"],
            "quotes_fresh": kw.get("quotes_fresh", True),
            "guarantee_verified": kw.get("guarantee", True),
            "force_fresh": kw.get("force_fresh", False),
            "requested_at": kw.get("requested_at", now),
            "fingerprint": _opp_fingerprint(row),
            "allocation": ({"valid": True, "guarantee_safe": True, "profit_pct": 5.0,
                            "total_stake": 100.0, "payout_basis": "market_outcomes",
                            "legs": alloc_legs} if status == "confirmed" else None),
            "legs": legs}


def test_real_pipeline_detection_false_and_history_zero():
    """Real DevSource pipeline: detection rows carry explicit False (never NULL)
    and history persists 0 - the producer signal exists from the first write."""
    dev = DevSource()
    demo = Demo(port=0, events=20)
    pump(dev, [demo], now=demo.t0)
    hub, ep = _hub(time.time, dev, families={A: A, B: B})
    hub.poll(ep)
    with tempfile.TemporaryDirectory() as td:
        path = str(Path(td) / "registry.sqlite3")
        store = MatchStore(path)
        try:
            for book in (A, B):
                store.record_verified_binding("competition", book, "prematch", "soccer",
                                              "demo-liga", "demo-league",
                                              provenance="Offline demo fixture", author="test")
                for name in ("Alfa FC", "Beta United", "Gama", "Delta"):
                    native = exact_name(name)
                    store.record_verified_binding("participant", book, "prematch", "soccer",
                                                  native, native, provenance="Offline demo fixture",
                                                  author="test")
        finally:
            store.close()
        hist = ArbHistory(os.path.join(td, "h.sqlite3"), clock=time.time)
        stub = SimpleNamespace(state_for=lambda k: {"status": "detected"},
                               prune=lambda keys: None, trigger=lambda *a, **k: None,
                               set_transition_hook=lambda h: None, stats=lambda: {},
                               min_profit_pct=0.0)
        with patch.object(config, "MATCH_STORE_FILE", path):
            arb = ArbSearch(hub, time.time, history=hist, revalidator=stub)
            ok, _why = arb.start(min_profit=0.5)
            assert ok
            try:
                arb.run_once()
                opps = arb.state()["opportunities"]
                assert len(opps) == 1 and opps[0]["state"] == "active", opps
                assert opps[0]["identity_verified"] is True
                assert opps[0]["publication_verified"] is False, opps[0].get("publication_verified")
            finally:
                arb.stop()
        con = sqlite3.connect(os.path.join(td, "h.sqlite3"))
        try:
            ep_pvers = [r[0] for r in con.execute("SELECT publication_verified FROM episodes")]
            tr_pvers = [r[0] for r in con.execute("SELECT publication_verified FROM transitions")]
            assert ep_pvers and all(v == 0 for v in ep_pvers), ep_pvers
            assert tr_pvers and all(v == 0 for v in tr_pvers), tr_pvers
        finally:
            con.close()
        hist.close()


def test_adoption_upgrades_only_on_genuine_current_proof():
    clock = _Clock()
    now = clock.t
    arb, lane = _harness(clock)
    sb = _sb(clock)
    arb.revalidator.state_for = lambda k: {"status": "detected"}
    lane.apply(_comp([(sb, False, 300.0, None)]), _inp(now), _check(now))
    row = lane.opps[sb.key]
    assert row["publication_verified"] is False, row.get("publication_verified")

    def adopt(**kw):
        clock.t += 1
        st = _confirmed(lane.opps[sb.key], clock.t, **kw)
        arb.revalidator.state_for = lambda k: st
        lane.apply(_comp([(sb, False, 300.0, None)]), _inp(clock.t), _check(clock.t))
        return lane.opps[sb.key]

    assert adopt()["publication_verified"] is True
    assert adopt(legacy=True)["publication_verified"] is False
    assert adopt(retained=True)["publication_verified"] is False
    assert adopt(leg_status="suspended")["publication_verified"] is False
    assert adopt(force_fresh=True, requested_at=None)["publication_verified"] is False
    assert adopt(force_fresh=True, requested_at=clock.t + 2)["publication_verified"] is False
    assert adopt(force_fresh=True, leg_status="fresh_enough")["publication_verified"] is False
    assert adopt(status="estimated")["publication_verified"] is False
    assert adopt(quotes_fresh=False)["publication_verified"] is False
    assert adopt(guarantee=False)["publication_verified"] is False
    assert adopt(cat=clock.t - 100)["publication_verified"] is False
    assert adopt(price_delta=0.1)["publication_verified"] is False
    assert adopt(source_delta=True)["publication_verified"] is False


def test_adoption_fail_closed_row_gates():
    clock = _Clock()
    for kw in ({"until": None}, {"until": clock.t - 1}, {"pending": True},
               {"klass": "provisional"}, {"settlement": "unverified"}):
        arb, lane = _harness(clock, **kw)
        sb = _sb(clock)
        arb.revalidator.state_for = lambda k: {"status": "detected"}
        lane.apply(_comp([(sb, False, 300.0, None)]), _inp(clock.t), _check(clock.t))
        row = lane.opps[sb.key]
        st = _confirmed(row, clock.t)
        arb.revalidator.state_for = lambda k: st
        clock.t += 1
        lane.apply(_comp([(sb, False, 300.0, None)]), _inp(clock.t), _check(clock.t))
        assert lane.opps[sb.key]["publication_verified"] is False, kw
    # pending_recheck proven resolved by force_fresh revalidation (cat >= requested_at,
    # same semantics as Lane._manual_deadline) must NOT block the upgrade.
    arb, lane = _harness(clock, pending=True)
    sb = _sb(clock)
    arb.revalidator.state_for = lambda k: {"status": "detected"}
    lane.apply(_comp([(sb, False, 300.0, None)]), _inp(clock.t), _check(clock.t))
    row = lane.opps[sb.key]
    clock.t += 1
    st = _confirmed(row, clock.t, force_fresh=True, requested_at=clock.t - 10)
    arb.revalidator.state_for = lambda k: st
    lane.apply(_comp([(sb, False, 300.0, None)]), _inp(clock.t), _check(clock.t))
    assert lane.opps[sb.key]["publication_verified"] is True
    # LIVE rows are never publication-verified.
    arb, lane = _harness(clock)
    sb = _sb(clock, live=True)
    arb.revalidator.state_for = lambda k: {"status": "detected"}
    lane.apply(_comp([(sb, True, 300.0, None)]), _inp(clock.t), _check(clock.t))
    row = lane.opps[sb.key]
    st = _confirmed(row, clock.t)
    arb.revalidator.state_for = lambda k: st
    clock.t += 1
    lane.apply(_comp([(sb, True, 300.0, None)]), _inp(clock.t), _check(clock.t))
    assert lane.opps[sb.key]["publication_verified"] is False


def test_transition_callback_sets_flag_and_persists():
    clock = _Clock()
    now = clock.t
    with tempfile.TemporaryDirectory() as td:
        db = os.path.join(td, "h.sqlite3")
        hist = ArbHistory(db, clock=clock)
        _hub_, arb, lane = _make_lane(clock, history=hist)
        arb._record = _factory(clock)
        arb._block_reason = lambda *a: None
        arb._verified_confidence = lambda sb: {"score": 100, "pairs": []}
        arb._terminal_reason = lambda opp, n: ("gone", "below_threshold")
        arb.compare = SimpleNamespace(run=None)
        arb.profiles = SimpleNamespace(state={"revision": 1})
        arb.lanes = {"A": lane}
        lane.profile = {"name": "p", "version": 1, "digest": "d"}
        arb._meta = lambda lane_, inp: {"lane": lane_.key,
                                        "profile": {"name": "p", "version": 1, "digest": "d"},
                                        "config_revision": 1,
                                        "input": inp or {"seq": 1, "digest": "d"}}
        sb = _sb(clock)
        lane.apply(_comp([(sb, False, 300.0, None)]), _inp(now), _check(now))
        row = lane.opps[sb.key]
        assert row["publication_verified"] is False
        st = _confirmed(row, now)
        arb.revalidator.state_for = lambda k: st
        arb._on_revalidation_transition(st)
        assert lane.opps[sb.key]["publication_verified"] is True
        con = sqlite3.connect(db)
        try:
            assert [r[0] for r in con.execute(
                    "SELECT publication_verified FROM transitions")] == [1]
            assert [r[0] for r in con.execute(
                    "SELECT publication_verified FROM episodes")] == [1]
        finally:
            con.close()
        clock.t = now + 1
        retained = _confirmed(row, clock.t, retained=True)
        arb.revalidator.state_for = lambda k: retained
        arb._on_revalidation_transition(retained)
        assert row["publication_verified"] is False
        reader = sqlite3.connect(db)
        try:
            assert reader.execute("SELECT publication_verified FROM episodes").fetchall() == [(0,)]
            assert reader.execute(
                "SELECT publication_verified, reval_status FROM transitions ORDER BY id"
            ).fetchall() == [(1, "confirmed"), (0, "confirmed")]
        finally:
            reader.close()
        clock.t = now + 5
        bad = {"opp_key": sb.key, "key": sb.key, "status": "invalidated",
               "confirmed_profit": None, "completed_at": clock.t,
               "episode_since": row["active_since"], "fingerprint": st["fingerprint"],
               "quotes_fresh": False, "guarantee_verified": False,
               "allocation": None, "legs": []}
        arb.revalidator.state_for = lambda k: bad
        arb._on_revalidation_transition(bad)
        assert lane.opps[sb.key]["publication_verified"] is False
        con = sqlite3.connect(db)
        try:
            assert [r[0] for r in con.execute(
                    "SELECT publication_verified FROM transitions ORDER BY id")] == [1, 0, 0]
        finally:
            con.close()
        hist.close()


def _snapshot(search, *, eligible=True):
    dispatcher = search.pilot_dispatcher
    with patch.object(dispatcher, "notify_opportunities", wraps=dispatcher.notify_opportunities) as sent:
        search._notify_pilot_dispatcher()
    assert bool(dispatcher._pending) == dispatcher._has_work == eligible
    (view,), = sent.call_args.args
    return view, sent.call_args.kwargs["is_current"]


def test_bettracker_and_dispatch_recheck_real_proof():
    from .tests_latency import _pilot_hub, _pilot_opp
    from .revalidator import ArbRevalidator
    from ..execution.pilot_exec_bridge import PilotArbDispatcher
    from ..execution.tests_r27f_telegram_parity import _StubEngine

    clock = _Clock()
    now = clock.t
    hub = _pilot_hub(clock, age=7.49)
    row = dict(_row(clock), **_pilot_opp(now, age=7.49), settlement_status="compatible", publication_verified=False)
    for leg in row["legs"]:
        leg.update(observed_at=now - 7.49, native_start=now + 3600, stake=50)
    lane = _lane_with(clock, row, {})
    search = lane.search
    live = dict(_row(clock, live=True, last_seen=now), key="live")
    lane.opps["live"] = live
    search._lock = threading.Lock()
    search.running, search.lanes = True, {"A": lane}
    rev = search.revalidator = ArbRevalidator(hub, clock=clock, auto_enabled=False)
    engine = _StubEngine()
    disp = search.pilot_dispatcher = PilotArbDispatcher(engine, clock=clock, require_match_urls=False)
    try:
        proof = rev.revalidate_sync(row, now=now, force=True)
        assert proof["status"] == "confirmed", proof
        view, claim = _snapshot(search)
        request = dict(key=row["key"], episode=row["active_since"], until=now + 10,
                       legs=[[leg.get(k) for k in betproof.FIELDS] for leg in view["legs"]])
        result = dict(ok=True, key=row["key"], revalidation=proof,
                      state=dict(running=True, eligibility={"ok": True}, now=now, opportunities=[view]))
        assert betproof.checked_row(request, result, now)["row"]["publication_verified"] is True
        assert [leg["pilot_confirmed_at"] for leg in proof["legs"]] == [now, now]
        def dispatch():
            return disp.process_batch([view], now_ts=clock.t, is_current=claim)

        def revoke():
            hub.fixtures.clear()
            assert rev.revalidate_sync(row, now=now, force=True)["status"] == "invalidated"
            assert not claim(row["key"])
        saved = hub.fixtures.copy()
        refresh = hub.on_refresh
        hub.on_refresh = None
        engine.broker_dispatch_block_reason = revoke
        assert dispatch() is None and not engine.executed
        assert engine.skips[-1]["reason_code"] == "snapshot_superseded"
        hub.fixtures.update(saved)
        hub.on_refresh = refresh
        rev.revalidate_sync(row, now=now, force=True)
        view, claim = _snapshot(search)
        def rotate():
            original = hub.current_fixture
            hub.current_fixture = lambda *a, **k: (original(*a, **k)[0], None, ("new-source", 1, 1))
        engine.broker_dispatch_block_reason = rotate
        with patch.object(hub, "current_fixture", hub.current_fixture):
            assert dispatch() is None and not engine.executed
        def unchanged_tick():
            lane.opps[row["key"]] = dict(row)
            search._notify_pilot_dispatcher()
        engine.broker_dispatch_block_reason = unchanged_tick
        hub.on_refresh = refresh
        rev.revalidate_sync(row, now=now, force=True)
        clock.t += 0.25
        view, claim = _snapshot(search)
        assert dispatch().allowed and engine.executed == [(row["key"], clock.t)]
    finally:
        disp.stop()
        rev.close(wait=True)


def test_failed_ended_dispatch_does_not_interrupt_close_or_archive():
    from unittest.mock import Mock
    row = dict(state="invalid", invalid_at=10, legs=None)
    for dispatcher in (object(), SimpleNamespace(enqueue_ended=Mock(side_effect=RuntimeError))):
        search = SimpleNamespace(pilot_dispatcher=dispatcher, _stats_lock=threading.Lock(),
                                 compare=Mock(run=None), history=object(), lanes={}, _archive_write=Mock())
        ArbSearch._finish(search, [("A", row)], None)
        search.compare.closed.assert_called_once_with("A", row)
        assert search._archive_write.call_args.args[0][0][2] == row


def test_failed_repeat_never_reports_prior_generation_as_refreshed():
    from .tests_latency import _pilot_hub, _pilot_opp
    from .revalidator import ArbRevalidator

    clock = _Clock()
    hub = _pilot_hub(clock)
    rev = ArbRevalidator(hub, clock=clock)
    row = _pilot_opp(clock.t)
    try:
        assert rev.revalidate_sync(row, force=True)["status"] == "confirmed"
        with patch.object(hub, "current_fixture", side_effect=RuntimeError):
            failed = rev.revalidate_sync(row, force=True)
        assert failed["status"] == "invalidated" and failed["reason"] == "error:RuntimeError"
        assert failed["legs"] == []
    finally:
        rev.close()


def test_tipos_synottip_callback_after_pending_or_price_change(tmp_path):
    """Block both exact selections while Lane A sends one or two refreshing snapshots."""
    from dataclasses import replace
    from .tests_latency import _pilot_hub, _pilot_opp
    from .revalidator import ArbRevalidator
    from ..execution.pilot_exec_bridge import PilotArbDispatcher, arb_opp_to_pilot_opportunity
    from ..execution.pilot_engine import PilotGate
    from ..execution.pilot_store import PilotStore
    from ..execution.tests_r27f_telegram_parity import _StubEngine

    for case, books, ticks in (("gone", ("Tipos", "Synottip"), 2),
                               ("reverse", ("Synottip", "Tipos"), 1),
                               ("valid", ("Synottip", "Tipos"), 2)):
        clock = _Clock()
        now = clock.t
        hub = _pilot_hub(clock, age=45)
        row = dict(_row(clock), **_pilot_opp(now, age=45), settlement_status="compatible")
        row.update(active_since=now, first_seen=now, detected_at=now)
        row["event"].update(home="Home", away="Away", start=now + 3600)
        for leg, book in zip(row["legs"], books):
            fid = leg["fixture"][1:]
            fx = hub.fixtures.pop((leg["bookmaker"], "prematch", leg["fixture"]))
            hub.fixtures[book, "prematch", fid] = replace(fx, id=fid)
            leg.update(bookmaker=book, fixture=fid, observed_at=now - 45, native_start=now + 3600,
                       home="Home", away="Away", stake=50)
        lane = _lane_with(clock, row, {})
        search = lane.search
        search._lock = threading.Lock()
        search.running, search.lanes = True, {"A": lane}
        search._reval_last, search.compare = {}, SimpleNamespace(run=None)
        search._stats_lock = threading.Lock()
        search.history = None
        search.compare.closed = lambda *_: None
        search._meta = lambda *_: {}
        lane.last_input = {}
        rev = search.revalidator = ArbRevalidator(hub, clock=clock)
        rev.set_transition_hook(search._on_revalidation_transition)
        engine = _StubEngine()
        disp = search.pilot_dispatcher = PilotArbDispatcher(engine, clock=clock)
        entered, release = threading.Event(), threading.Event()
        refresh = hub.on_refresh

        def delayed(req):
            entered.set()
            assert release.wait(5)
            result = refresh(req)
            if case != "valid" and req.bookmaker == "Tipos":
                key = "Tipos", "prematch", req.fixture_id
                fx = hub.fixtures[key]
                market, = fx.markets
                sel = replace(market.selections[0], price=1.33)
                hub.fixtures[key] = replace(fx, markets=(replace(market, selections=(sel,)),))
            return result

        hub.on_refresh = delayed
        with PilotStore(tmp_path / (case + ".sqlite3"), env={"PHASE_B_LIVE_EXECUTION": "0"}) as store:
            engine.store = store
            try:
                rev.trigger(row)
                assert entered.wait(3)
                for _ in range(ticks):
                    search._notify_pilot_dispatcher()
                    assert not disp._has_work
                clock.t += 2.12
                if case != "valid":
                    row.update(state="invalid", invalid_at=clock.t, end_cause="price_changed")
                    with search._lock:
                        search._finish([("A", row)], None)
                    if case == "gone":
                        lane.opps.clear()  # No next scan before shutdown.
                    else:
                        search._notify_pilot_dispatcher()
                clock.t += 0.1
            finally:
                release.set()
                rev.close(wait=True)
            try:
                if case == "valid":
                    # The callback alone must have dispatched, before the next scan.
                    view, = disp._pending
                    opp = arb_opp_to_pilot_opportunity(view, now_ts=clock.t)
                    gate = PilotGate.evaluate(opp, now_ts=clock.t, dry_run=True, dry_run_all_matched=True,
                                              allow_unverified_pilot=False, max_stake_eur=15)
                    assert gate.allowed, gate.blocks
                    assert (gate.leg1.bookmaker, gate.leg2.bookmaker) == ("Tipos", "Synottip")
                    assert disp.process_batch([view], now_ts=clock.t, is_current=disp._is_current).allowed
                    assert len(engine.executed) == 1
                else:
                    assert not disp._has_work and not engine.executed
                    disp.stop()
                    assert [r["reason"] for r in store.history(status="ENDED")["rows"]] == ["price_changed"]
                assert not store.history(reason="revalidation_pending")["rows"]
                detected, = store.history(status="DETECTED", include_revalidations=True)["rows"]
                job, = detected["revalidations"]
                assert job["status"] == ("confirmed" if case == "valid" else "invalidated")
                if case != "valid":
                    assert job["reason"].startswith("profit_dropped:")
                assert job["timings"]["requested_at"] == now
                assert job["timings"]["completed_at"] == clock.t
                assert job["timings"]["queue_wait_ms"] >= 0
                assert {l["bookmaker"] for l in job["legs"] if l["collector_roundtrip_ms"] >= 0} == set(books)
            finally:
                disp.stop()


def test_manual_replacement_withdraws_both_modes_without_changing_inspector():
    from dataclasses import replace
    from .tests_latency import _pilot_hub, _pilot_opp
    from .revalidator import ArbRevalidator
    from ..execution.pilot_exec_bridge import PilotArbDispatcher, arb_opp_to_pilot_opportunity
    from ..execution.tests_r27f_telegram_parity import _StubEngine

    clock = _Clock()
    now = clock.t
    row = dict(_row(clock), **_pilot_opp(now, age=7.49), settlement_status="compatible")
    for leg in row["legs"]:
        leg.update(observed_at=now - 7.49, native_start=now + 3600, stake=50)
    lane = _lane_with(clock, row, {})
    search = lane.search
    search._lock = threading.Lock()
    search.running, search.lanes = True, {"A": lane}
    hub = _pilot_hub(clock, age=7.49)
    refresh = hub.on_refresh

    def unstamped(req):
        res = refresh(req)
        key = req.bookmaker, "prematch", req.fixture_id
        fx = hub.fixtures[key]
        market = fx.markets[0]
        sel = replace(market.selections[0], extra={})
        hub.fixtures[key] = replace(fx, markets=(replace(market, selections=(sel,)),))
        return res

    rev = search.revalidator = ArbRevalidator(hub, clock=clock, auto_enabled=False)
    try:
        old = rev.revalidate_sync(row, now=now, force=True)
        assert old["status"] == "confirmed"
        row.update(publication_verified=True, revalidation=old, allocation=old["allocation"])
        previous = search.pilot_dispatcher = PilotArbDispatcher(_StubEngine(mode="live"), clock=clock)
        _, claim = _snapshot(search)
        assert claim(row["key"])
        lane._active.clear()
        hub.on_refresh = unstamped
        result = search.revalidate_opportunity(row["key"], force=True)
        assert not claim(row["key"])
        previous.stop()
        proof = result["revalidation"]
        assert proof["status"] == "confirmed" and "pilot" not in proof, proof
        view, = lane.view(True)
        assert view["actionable"] and view["publication_verified"] is False
        request = dict(key=row["key"], episode=row["active_since"], until=now + 10,
                       legs=[[leg.get(k) for k in betproof.FIELDS] for leg in view["legs"]])
        checked = betproof.checked_row(request, dict(ok=True, key=row["key"], revalidation=proof,
            state=dict(running=True, eligibility={"ok": True}, now=now, opportunities=[view])), now)
        assert checked["row"]["publication_verified"] is False
        for mode in ("live", "dry_run"):
            engine = _StubEngine(mode=mode)
            disp = search.pilot_dispatcher = PilotArbDispatcher(engine, clock=clock, require_match_urls=False)
            try:
                search._notify_pilot_dispatcher()
                assert not disp._has_work and not disp._pending
                converted = arb_opp_to_pilot_opportunity(view, now_ts=now)
                assert all(leg.confirmed_at is None for leg in converted.legs)
                disp.process_batch([view], is_current=lambda _: True)
                assert not engine.executed
            finally:
                disp.stop()
    finally:
        rev.close()


def test_retained_selection_and_future_evidence_never_turn_green():
    from dataclasses import replace
    from .tests_latency import _pilot_hub, _pilot_opp
    from .revalidator import ArbRevalidator
    from ..execution.pilot_exec_bridge import PilotArbDispatcher
    from ..execution.tests_r27f_telegram_parity import _StubEngine

    for mode in ("off", "dry_run"):
        clock = _Clock()
        now = clock.t
        for label, extra, good in (
            ("retained", {"confirmed_at": now - 1}, False),
            ("missing", {}, False),
            ("boolean", {"confirmed_at": True}, False),
            ("conflict", {"confirmed_at": now, "cdp": {"confirmed_at": now - 1}}, False),
            ("future", {"cdp": {"confirmed_at": now + 1}}, False),
            ("cdp", {"cdp": {"confirmed_at": now}}, True),
            ("both", {"confirmed_at": now, "cdp": {"confirmed_at": now}}, True),
        ):
            clock.t = now
            hub = _pilot_hub(clock, age=0)
            row = dict(_row(clock), **_pilot_opp(now, age=0), settlement_status="compatible")
            # The same market still includes s1, but only s2 has necessarily been seen.
            key = "FortunaSK", "prematch", "f1"
            fx = hub.fixtures[key]
            market = fx.markets[0]
            s1 = replace(market.selections[0], extra=extra)
            s2 = replace(s1, id="s2", price=1.81, extra={"confirmed_at": now})
            market = replace(market, selections=(s2, s1), confirmed_at=now)
            hub.fixtures[key] = replace(fx, markets=(market,))
            lane = _lane_with(clock, row, {})
            search = lane.search
            search._lock = threading.Lock()
            search.running, search.lanes = True, {"A": lane}
            rev = search.revalidator = ArbRevalidator(hub, clock=clock)
            disp = search.pilot_dispatcher = PilotArbDispatcher(_StubEngine(mode=mode), clock=clock)
            try:
                proof = rev.revalidate_sync(row)
                assert proof["status"] == "confirmed" and not hub.refresh_calls, label
                assert proof["legs"][0]["selection_id"] == "s1"
                if label == "future":
                    assert proof["legs"][0]["selection_confirmed_at"] is None
                for viewed_at in (now, now + 2):
                    clock.t = viewed_at
                    view, = lane.view(True)
                    assert view["actionable"] and view["publication_verified"] is good, (mode, label)
                    dispatched, _ = _snapshot(search, eligible=good)
                    assert dispatched["publication_verified"] is good
            finally:
                disp.stop()
                rev.close()


def test_refresh_needs_exact_ack_even_if_store_advanced():
    from dataclasses import replace
    from .tests_latency import _pilot_hub, _pilot_opp
    from .revalidator import ArbRevalidator

    clock = _Clock()
    now = clock.t
    for defect in ("legacy", "bool", "role", "request", "fixture", "stale", "future", "book", "status"):
        hub = _pilot_hub(clock, age=21)
        refresh = hub.on_refresh
        def changed(req):
            r = refresh(req)
            if req.bookmaker != "FortunaSK":
                return r
            if defect == "request":
                return replace(r, request_id="other")
            if defect == "fixture":
                return replace(r, fixture_id="other")
            if defect == "book":
                return replace(r, bookmaker="NikeSK")
            m = r.markets["m1"]
            if defect == "legacy":
                del m["selection_confirmed_at"]
            elif defect == "bool":
                m["prices"]["s1"] = True
            elif defect == "status":
                m["selection_statuses"]["s1"] = "suspended"
            elif defect == "role":
                m["selection_roles"]["s1"] = "away"
            else:
                m["selection_confirmed_at"]["s1"] = now + (1 if defect == "future" else -1)
            return r
        hub.on_refresh = changed
        rev = ArbRevalidator(hub, clock=clock)
        try:
            row = dict(_row(clock), **_pilot_opp(now, age=21), settlement_status="compatible")
            lane = _lane_with(clock, row, {})
            lane.search.revalidator = rev
            proof = rev.revalidate_sync(row, now=now, force=True)
            assert proof["status"] == "confirmed"  # ordinary market confirmation unchanged
            assert not proof["legs"][0].get("pilot_confirmed_at"), defect
            assert proof["legs"][1]["pilot_confirmed_at"] == now
            view, = lane.view(True, pilot_only=True)
            assert not view["publication_verified"] and not view["revalidation"].get("pilot"), defect
            assert not any(l.get("selection_stamped") for l in view["legs"])
        finally:
            rev.close(wait=True)


def run() -> None:
    test_real_pipeline_detection_false_and_history_zero()
    test_adoption_upgrades_only_on_genuine_current_proof()
    test_adoption_fail_closed_row_gates()
    test_transition_callback_sets_flag_and_persists()
    test_bettracker_and_dispatch_recheck_real_proof()
    test_failed_ended_dispatch_does_not_interrupt_close_or_archive()
    test_failed_repeat_never_reports_prior_generation_as_refreshed()
    with tempfile.TemporaryDirectory() as td:
        test_tipos_synottip_callback_after_pending_or_price_change(Path(td))
    test_manual_replacement_withdraws_both_modes_without_changing_inspector()
    test_retained_selection_and_future_evidence_never_turn_green()
    test_refresh_needs_exact_ack_even_if_store_advanced()
    # This is the publication entry point in both Offline CI and surebet.tests.
    from ..ingestion import tests_c4_application
    print("C4: Scanner a Inspector – overenie prijatia natívneho potvrdenia", flush=True)
    suite = unittest.defaultTestLoader.loadTestsFromModule(tests_c4_application)
    result = unittest.TextTestRunner().run(suite)
    if not result.testsRun or not result.wasSuccessful():
        raise AssertionError("C4 publication checks failed or ran no tests")
    print("inspector publication-verified tests: OK")


if __name__ == "__main__":
    run()
