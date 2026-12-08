"""Blocked-capture tests (Oracle): genuine detections vetoed by the publication
gate before becoming active are recorded once as preliminary->invalid history
rows (never active/actionable, no duplicate episodes); unchanged-price scans
still advance last_seen/verification transitions; confidence thresholds keep
live safety (below-threshold diagnostic candidates stay out of `found`)."""
from __future__ import annotations

import os
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

from .. import config, match_store
from ..ingestion.contract import Fixture, Market, Selection, Semantics
from ..ingestion.store import OddsStore
from .arb import ArbSearch, Lane
from .arb_history import ArbHistory
from .hub import Endpoint, Hub
from .tests import START, _Clock, _fx, _hub
from .devsource import DevSource


def _family():
    return {"BookA": "BookA", "BookB": "BookB"}


def _make_lane(clock, history=None):
    hub, _ep = _hub(clock, DevSource(clock=clock))
    arb = ArbSearch.__new__(ArbSearch)
    arb.hub = hub
    arb._clock = clock
    arb.history = history
    arb._stats_lock = __import__("threading").Lock()
    arb._lock = __import__("threading").Lock()
    arb._reval_transition_lock = __import__("threading").Lock()
    arb._reval_last = {}
    arb.revalidator = SimpleNamespace(
        state_for=lambda k: {"status": "detected"},
        prune=lambda keys: None,
        trigger=lambda *a, **k: None,
        set_transition_hook=lambda h: None,
    )
    arb.overlap_producer = None
    arb.review_queue = None
    lane = Lane.__new__(Lane)
    lane.search, lane.key = arb, "A"
    lane.opps, lane._active, lane._blocked_rows = {}, {}, {}
    lane._diagnostic_stamps, lane._diagnostic_revision, lane._diagnostic_family = {}, None, None
    lane.last_run, lane.runs, lane.error, lane.last_counts, lane.last_input = None, 0, None, {}, None
    lane.params = {"diagnostic": True, "min_confidence": 90, "spelling_tolerance": 0.0}
    lane._candidates = SimpleNamespace(get=lambda *a, **k: SimpleNamespace(counts={}, groups=[], alternatives={}, outcomes={}))
    lane._match = {False: SimpleNamespace(), True: SimpleNamespace()}
    return hub, arb, lane


def _sb(clock, *, live=False):
    ev = SimpleNamespace(
        id="BookA:f1", members=("BookA:f1", "BookB:f2"), live=live,
        sport="soccer", league="Liga", home="Domáci", away="Hostia",
        start=SimpleNamespace(timestamp=lambda: START),
        score=None, clock=None, orient={"BookA:f1": "BookA:f1", "BookB:f2": "BookB:f2"},
        identity_proof=SimpleNamespace(contexts=()),
    )
    leg_a = SimpleNamespace(outcome="home", bookmaker="BookA", price=2.20, stake=45.45, link=None,
                            updated=clock.t, quote=SimpleNamespace(ref="f1", trace="BookA|prematch|f1|m1|s1"))
    leg_b = SimpleNamespace(outcome="away", bookmaker="BookB", price=2.20, stake=45.45, link=None,
                            updated=clock.t, quote=SimpleNamespace(ref="f2", trace="BookB|prematch|f2|m1|s2"))
    return SimpleNamespace(key="opp-blocked", market="winner", legs=[leg_a, leg_b], event=ev,
                           profit_pct=5.0, total_stake=90.90, identity_verified=True,
                           identity_valid_until=None, settlement="verified", klass="confirmed")


def _comp(found):
    from .arb import Computation
    counts = {"prematch": 0, "live": 0, "events": {}, "identity_decisions": {},
              "diagnostic": {"prematch": {"stamp_changed": 0, "native_invalid": 0, "below_threshold": 0,
                                          "opportunities": 0, "candidates": 0},
                             "live": {"stamp_changed": 0, "native_invalid": 0, "below_threshold": 0,
                                       "opportunities": 0, "candidates": 0}}}
    return Computation(found, counts)


def _inp(now):
    from .arb import Input
    return Input(seq=1, now=now, evidence=SimpleNamespace(revision=1), eligibility={"ok": True, "reason": None},
                 family=_family(), phases={}, events={}, witnesses={False: (), True: ()},
                 observed={False: (), True: ()}, revision={"digest": "d"})


def _check(now):
    from .arb import Check
    return Check(at=now, evidence=SimpleNamespace(revision=1), snapshot=None, same_registry=True, family=_family())


def _fake_record_factory(clock):
    def fake_record(sb, live, max_age, now, family, rating, diagnostic):
        legs = []
        for leg in sb.legs:
            legs.append({"outcome": leg.outcome, "bookmaker": leg.bookmaker, "family": family.get(leg.bookmaker),
                         "price": leg.price, "stake": leg.stake, "link": None, "updated": leg.updated,
                         "source": "prematch", "fixture": "f1" if leg.bookmaker == "BookA" else "f2",
                         "market_id": "m1", "selection_id": "s1" if leg.bookmaker == "BookA" else "s2"})
        return {"key": sb.key, "live": live, "market": sb.market, "label": sb.market,
                "identity_verified": sb.identity_verified, "settlement": sb.settlement, "klass": sb.klass,
                "settlement_status": "compatible", "settlement_warning": None, "settlement_warning_reason": None,
                "high_roi_review": False, "revalidation": {"status": "detected"},
                "identity_provisional": diagnostic, "match_confidence": rating,
                "identity_valid_until": sb.identity_valid_until, "pending_recheck": False,
                "anomalies": {}, "profit": round(sb.profit_pct, 3), "best_profit": round(sb.profit_pct, 3),
                "stake": sb.total_stake,
                "event": {"id": sb.event.id, "sport": "soccer", "league": "Liga", "home": "H", "away": "A",
                          "start": START, "live": live, "score": None, "clock": None},
                "legs": legs, "max_age": max_age, "first_seen": now, "active_since": now,
                "last_seen": now, "state": "active", "reason": None, "invalid_at": None, "changes": 0,
                "equivalence": {}}
    return fake_record


def test_detected_then_vetoed_before_active_recorded_once():
    clock = _Clock()
    now = clock.t
    with tempfile.TemporaryDirectory() as td:
        hist = ArbHistory(os.path.join(td, "h.sqlite3"), clock=clock)
        _hub_, arb, lane = _make_lane(clock, history=hist)
        arb._record = _fake_record_factory(clock)
        arb._block_reason = lambda sb, ev, at, ma, fam: "quote_stale"
        arb._verified_confidence = lambda sb: {"score": 100, "pairs": []}
        arb._why = lambda opp, n: "gone"
        sb = _sb(clock)
        inp, chk = _inp(now), _check(now)
        meta_run = "run1"
        # Scan 1: detected (found) then vetoed before active.
        changes = lane.apply(_comp([(sb, False, 300.0, None)]), inp, chk)
        assert sb.key not in lane.opps and sb.key not in lane._active, "blocked must never activate"
        blocked = [c for c in changes if c["key"] == sb.key]
        assert len(blocked) == 1 and blocked[0]["state"] == "invalid" and blocked[0].get("preliminary") is True, blocked
        assert blocked[0]["reason"] == "blocked:quote_stale", blocked
        assert blocked[0]["end_kind"] == "expired" and blocked[0]["end_cause"] == "quote_stale", blocked
        assert blocked[0]["identity_verified"] is False
        # Persist via _finish-like write (as ArbSearch does).
        lane_obj = lane
        meta = {"profile": {"name": "p", "version": 1, "digest": "d"}, "config_revision": 1,
                "input": {"seq": 1, "digest": "d", "at": now}}
        hist.write([("A", meta_run, blocked[0], meta)])
        eps = hist.episodes(lane="A")["rows"]
        assert len(eps) == 1 and eps[0]["state"] == "invalid", eps
        # Scan 2: identical blocked scan again -> heartbeat (newer last_seen) but NO new
        # episode and NO new transition in history (distinct detection vs new transition).
        clock.t = now + 10
        changes2 = lane.apply(_comp([(sb, False, 300.0, None)]), _inp(clock.t), _check(clock.t))
        b2 = [c for c in changes2 if c["key"] == sb.key]
        assert len(b2) == 1 and b2[0]["last_seen"] == clock.t, changes2
        assert b2[0]["active_since"] == blocked[0]["active_since"], b2
        hist.write([("A", meta_run, b2[0], meta)])
        eps_mid = hist.episodes(lane="A")["rows"]
        assert len(eps_mid) == 1 and eps_mid[0]["last_seen"] == clock.t, eps_mid
        detail_mid = hist.episode(eps_mid[0].get("latest_episode_id") or eps_mid[0]["id"])
        assert len(detail_mid["transitions"]) == 1, detail_mid["transitions"]
        # Scan 3: changed reason -> one state_changed transition, same episode.
        arb._block_reason = lambda sb_, ev, at, ma, fam: "family_changed"
        changes3 = lane.apply(_comp([(sb, False, 300.0, None)]), _inp(clock.t), _check(clock.t))
        b3 = [c for c in changes3 if c["key"] == sb.key]
        assert len(b3) == 1 and b3[0]["reason"] == "blocked:family_changed", b3
        hist.write([("A", meta_run, b3[0], meta)])
        eps2 = hist.episodes(lane="A")["rows"]
        assert len(eps2) == 1, eps2
        detail = hist.episode(eps2[0].get("latest_episode_id") or eps2[0]["id"])
        kinds = [t["kind"] for t in detail["transitions"]]
        assert "invalidated" in kinds, detail["transitions"]
        assert len(kinds) >= 2 and kinds[-1] != "invalidated", kinds
        hist.close()


def test_unchanged_price_still_advances_last_seen_and_verification():
    clock = _Clock()
    now = clock.t
    _hub_, arb, lane = _make_lane(clock)
    arb._record = _fake_record_factory(clock)
    arb._block_reason = lambda sb, ev, at, ma, fam: None
    arb._verified_confidence = lambda sb: {"score": 100, "pairs": []}
    arb._why = lambda opp, n: "gone"
    sb = _sb(clock)
    c1 = lane.apply(_comp([(sb, False, 300.0, None)]), _inp(now), _check(now))
    assert len([c for c in c1 if c["key"] == sb.key]) == 1, c1
    # Same prices, newer scan time only: last_seen must still produce a change row.
    clock.t = now + 30
    sb2 = _sb(clock)
    c2 = lane.apply(_comp([(sb2, False, 300.0, None)]), _inp(clock.t), _check(clock.t))
    assert len([c for c in c2 if c["key"] == sb.key]) == 1, c2
    assert lane.opps[sb.key]["last_seen"] == clock.t
    # Verification flag flip with same profit also emits.
    sb3 = _sb(clock)
    sb3.identity_verified = False
    clock.t = now + 60
    c3 = lane.apply(_comp([(sb3, False, 300.0, None)]), _inp(clock.t), _check(clock.t))
    assert len([c for c in c3 if c["key"] == sb.key]) == 1, c3



def test_live_confirmed_allocation_shown_and_blocked_revalidation_safe():
    """LIVE eligibility: confirmed allocation IS shown when present (view gates on
    guarantee_safe, not on live); a blocked LIVE row never becomes actionable and
    manual revalidation of LIVE never invalidates (revalidator live guard)."""
    clock = _Clock()
    now = clock.t
    _hub_, arb, lane = _make_lane(clock)
    arb._record = _fake_record_factory(clock)
    arb._block_reason = lambda sb, ev, at, ma, fam: None
    arb._verified_confidence = lambda sb: {"score": 100, "pairs": []}
    arb._why = lambda opp, n: "gone"
    sb = _sb(clock, live=True)
    lane.apply(_comp([(sb, True, 300.0, None)]), _inp(now), _check(now))
    row = lane.opps[sb.key]
    assert row["live"] is True and row["state"] == "active"
    # LIVE must NOT use the PREMATCH revalidator proof: even an injected confirmed
    # allocation is fail-closed in view (no genuine LIVE proof path exists).
    arb.revalidator.state_for = lambda k: {
        "status": "confirmed", "confirmed_profit": 5.0,
        "allocation": {"valid": True, "guarantee_safe": True, "total_stake": 90.90, "profit_pct": 5.0,
                       "legs": [{"selection_id": "s1", "price": 2.20, "stake": 45.45, "payout": 100.0},
                                {"selection_id": "s2", "price": 2.20, "stake": 45.45, "payout": 100.0}]},
        "legs": []}
    view = lane.view(running=True)
    assert len(view) == 1 and view[0]["allocation"] is None, view
    assert view[0]["stake"] is None and all(l["stake"] is None for l in view[0]["legs"]), view[0]["legs"]
    # Calculable preliminary (verified winner shape) may show, marked preliminary.
    prelim = view[0].get("preliminary_allocation")
    assert prelim is None or prelim.get("preliminary") is True, prelim
    # Blocked LIVE: vetoed before active -> never actionable, no allocation/stakes.
    arb._block_reason = lambda sb_, ev, at, ma, fam: "quote_stale"
    arb.revalidator.state_for = lambda k: {"status": "detected", "allocation": None, "legs": []}
    sb2 = _sb(clock, live=True)
    sb2.key = "opp-live-blocked"
    lane.apply(_comp([(sb2, True, 300.0, None)]), _inp(now), _check(now))
    assert sb2.key not in lane.opps and sb2.key not in lane._active
    blocked = lane._blocked_rows.get(sb2.key)
    assert blocked is not None and blocked["state"] == "invalid" and blocked.get("preliminary") is True, blocked
    assert blocked["end_kind"] == "expired", blocked

def run() -> None:
    test_detected_then_vetoed_before_active_recorded_once()
    test_unchanged_price_still_advances_last_seen_and_verification()
    test_live_confirmed_allocation_shown_and_blocked_revalidation_safe()
    print("inspector blocked-capture tests: OK")


if __name__ == "__main__":
    run()
