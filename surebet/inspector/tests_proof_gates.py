"""API-level proof gates (Main + MathVerify #1/#3/#4/#5/#7/#8/#9, History #3/#4/#9):
detected->false, current exact confirmed->true, changed price/key-reuse/timeout->false,
LIVE lane-proof stakes only when genuinely proved, opp_key in hook, coalescing cutoff,
full-identity collision, silent classification, 1-leg/NaN/Inf/min-profit, bounded close.
"""
from __future__ import annotations

import os
import tempfile
import threading
import time

from ..ingestion import contract, refresh as refresh_mod
from .arb import ArbSearch, Lane
from .arb_history import ArbHistory
from .revalidator import ArbRevalidator
from .tests import _Clock


def _row(clock, *, live=False, price_a=2.20, price_b=2.20, settlement="verified", last_seen=None):
    now = clock.t
    return {"key": "opp-proof", "live": live, "market": "h2h", "label": "h2h",
            "identity_verified": True, "identity_valid_until": now + 3600, "max_age": 30.0 if live else 600.0,
            "settlement": settlement, "klass": "confirmed",
            "identity_provisional": False, "match_confidence": {"score": 100, "pairs": []},
            "profit": 5.0, "best_profit": 5.0, "stake": 100.0, "state": "active",
            "reason": None, "invalid_at": None, "first_seen": now - 100,
            "active_since": now - 100, "last_seen": last_seen if last_seen is not None else now - 10,
            "event": {"sport": "tennis", "live": live},
            "legs": [
                {"bookmaker": "BookA", "source": "prematch", "fixture": "f1", "market_id": "m1",
                 "selection_id": "1", "outcome": "home", "price": price_a, "stake": 50.0,
                 "link": "http://a", "updated": now - 5},
                {"bookmaker": "BookB", "source": "prematch", "fixture": "f2", "market_id": "m2",
                 "selection_id": "1", "outcome": "away", "price": price_b, "stake": 50.0,
                 "link": "http://b", "updated": now - 5}]}


def _reval(clock, row, *, status="confirmed", price_a=2.20, price_b=2.20, at=None, guarantee=True):
    at = clock.t if at is None else at
    if status != "confirmed":
        return {"opp_key": row["key"], "key": row["key"], "status": status,
                "confirmed_profit": None, "completed_at": at, "allocation": None, "legs": []}
    legs = []
    for leg, price in ((row["legs"][0], price_a), (row["legs"][1], price_b)):
        legs.append({"bookmaker": leg["bookmaker"], "fixture_id": leg["fixture"],
                     "market_id": leg["market_id"], "selection_id": leg["selection_id"],
                     "outcome": leg["outcome"], "price": price, "status": "refreshed",
                     "confirmed_at": at, "quote_age_sec": 0.0, "quote_updated_at": at})
    alloc_legs = [{"bookmaker": l["bookmaker"], "fixture": l["fixture_id"], "market_id": l["market_id"],
                   "selection_id": l["selection_id"], "outcome": l["outcome"], "price": l["price"],
                   "stake": 50.0, "payout": 110.0} for l in legs]
    return {"opp_key": row["key"], "key": row["key"], "status": "confirmed",
            "confirmed_profit": 5.0, "completed_at": at,
            "allocation": {"valid": True, "guarantee_safe": guarantee, "profit_pct": 5.0,
                           "total_stake": 100.0, "payout_basis": "market_outcomes", "legs": alloc_legs},
            "legs": legs}


def _lane_with(clock, row, reval):
    lane = Lane.__new__(Lane)
    lane.opps = {row["key"]: row}
    lane._active = {row["key"]: (object(), 300.0, None)}
    lane._blocked_rows = {}
    lane.key = "A"
    search = ArbSearch.__new__(ArbSearch)
    search._clock = clock
    search.revalidator = type("R", (), {"state_for": staticmethod(lambda k: reval),
                                        "policy": type("P", (), {"publish_age_limit": staticmethod(
                                            lambda p: 15.0 if (p is not None and p >= 10.0) else 30.0),
                                            "clock_ahead_sec": 5.0})()})()
    lane.search = search
    return lane


def test_actionable_api_matrix():
    clock = _Clock()
    now = clock.t
    # detected -> false
    row = _row(clock)
    v = _lane_with(clock, row, _reval(clock, row, status="detected")).view(True)[0]
    assert v["actionable"] is False and v["stake"] is None, v
    # refreshing -> false
    v = _lane_with(clock, row, _reval(clock, row, status="refreshing")).view(True)[0]
    assert v["actionable"] is False, v
    # confirmed exact + current -> true, stakes shown, identities not colliding (same selection_id "1")
    rv = _reval(clock, row, at=now)
    v = _lane_with(clock, row, rv).view(True)[0]
    assert v["actionable"] is True and v["allocation"] is not None, v
    assert [l["stake"] for l in v["legs"]] == [50.0, 50.0], v["legs"]
    assert all(l.get("quote_age_sec") == 0.0 for l in v["legs"]), v["legs"]
    from .revalidator import _opp_fingerprint
    inflight = dict(rv, fingerprint=_opp_fingerprint(row))
    lane = _lane_with(clock, dict(row), inflight)
    lane.search.params = {"stake": 50.0}
    for budget in (100.0, 50.0):  # pred prvým tickom a po ňom, pred novým výsledkom
        lane.opps[row["key"]]["budget"] = budget
        changed = lane.view(True)[0]
        assert not changed["actionable"] and changed["allocation"] is None
    # subsequent price change in row -> inherited proof false
    row2 = _row(clock, price_b=2.60)
    v2 = _lane_with(clock, row2, rv).view(True)[0]
    assert v2["actionable"] is False and v2["stake"] is None, v2
    # key-reuse old proof (confirmed_at before last_seen) -> false
    row3 = _row(clock, last_seen=now)
    rv_old = _reval(clock, row3, at=now - 50)
    v3 = _lane_with(clock, row3, rv_old).view(True)[0]
    assert v3["actionable"] is False, v3
    # failed/timeout -> false
    rv_t = _reval(clock, row, at=now)
    rv_t["status"] = "invalidated"
    v4 = _lane_with(clock, row, rv_t).view(True)[0]
    assert v4["actionable"] is False, v4
    # guarantee_safe missing (None) -> false even when confirmed
    rv_ng = _reval(clock, row, at=now, guarantee=None)
    v5 = _lane_with(clock, row, rv_ng).view(True)[0]
    assert v5["actionable"] is False, v5
    # invalid settlement never guarantees
    row_bad = _row(clock, settlement="incompatible")
    v6 = _lane_with(clock, row_bad, _reval(clock, row_bad, at=now)).view(True)[0]
    assert v6["actionable"] is False and v6["allocation"] is None, v6
    # Finding #4: price flip -> suppressed confirmed money (no leak via revalidation)
    assert v2.get("confirmed_profit") is None and v2["revalidation"]["allocation"] is None \
        and v2["revalidation"]["confirmed_profit"] is None, v2
    assert v2["revalidation"]["status"] == "confirmed", v2  # raw badge/status kept
    # Finding #4: invalidated must not carry preliminary stakes
    assert v4.get("preliminary_allocation") is None and v4["revalidation"]["allocation"] is None, v4
    assert v4.get("confirmed_profit") is None, v4
    # Finding #4: incompatible settlement must not carry preliminary stakes
    assert v6.get("preliminary_allocation") is None, v6


def test_proof_tick_fresh_enough_and_expired():
    """Finding #1 regression: scan tick (last_seen) must not kill fresh_enough/cooldown
    proof; only own quote age vs publish limit (and episode start) matters."""
    clock = _Clock()
    now = clock.t
    # confirmed_at 12 s ago (fresh_enough window), tick last_seen=now -> still proved
    row = _row(clock, last_seen=now)
    row["active_since"] = now - 100
    rv = _reval(clock, row, at=now - 12)
    v = _lane_with(clock, row, rv).view(True)[0]
    assert v["actionable"] is True and v["allocation"] is not None, v
    # subsequent ticks advance last_seen AND clock by 2 s steps inside cooldown: still proved
    for dt in (2.0, 4.0):
        clock.t = now + dt
        row_tick = _row(clock, last_seen=clock.t)
        row_tick["active_since"] = now - 100
        vv = _lane_with(clock, row_tick, rv).view(True)[0]
        assert vv["actionable"] is True, (dt, vv)
    clock.t = now
    # expired: quote age 31 s > publish_max_age (30 s, profit 5 %) -> false + suppressed
    row_old = _row(clock, last_seen=now)
    row_old["active_since"] = now - 200
    rv_old = _reval(clock, row_old, at=now - 31)
    v_old = _lane_with(clock, row_old, rv_old).view(True)[0]
    assert v_old["actionable"] is False and v_old["allocation"] is None, v_old
    assert v_old.get("confirmed_profit") is None and v_old["revalidation"]["allocation"] is None, v_old
    # key-reuse new episode: active_since after proof -> false even if quote fresh
    row_reuse = _row(clock, last_seen=now)
    row_reuse["active_since"] = now - 5
    rv_reuse = _reval(clock, row_reuse, at=now - 12)
    v_reuse = _lane_with(clock, row_reuse, rv_reuse).view(True)[0]
    assert v_reuse["actionable"] is False, v_reuse
    # high-profit (confirmed 12 %): 16 s age exceeds 15 s high-profit limit -> false
    row_hp = _row(clock, last_seen=now)
    row_hp["active_since"] = now - 100
    rv_hp = _reval(clock, row_hp, at=now - 16)
    rv_hp["confirmed_profit"] = 12.0
    rv_hp["allocation"]["profit_pct"] = 12.0
    v_hp = _lane_with(clock, row_hp, rv_hp).view(True)[0]
    assert v_hp["actionable"] is False, v_hp
    # price flip after proof -> false (already covered) + no confirmed money leak
    row_flip = _row(clock, price_b=2.60, last_seen=now)
    row_flip["active_since"] = now - 100
    v_flip = _lane_with(clock, row_flip, _reval(clock, row_flip, at=now - 12)).view(True)[0]
    assert v_flip["actionable"] is False and v_flip.get("confirmed_profit") is None, v_flip
    assert v_flip["revalidation"]["allocation"] is None, v_flip


def test_prelim_blocked_states():
    """Finding #4: preliminary money never on invalidated/expired/stopped/incompatible."""
    clock = _Clock()
    now = clock.t
    # stopped (running=False): no preliminary
    row = _row(clock)
    v_stop = _lane_with(clock, row, _reval(clock, row, status="detected")).view(False)[0]
    assert v_stop.get("preliminary_allocation") is None, v_stop
    # non-active row: no preliminary
    row_exp = _row(clock)
    row_exp["state"] = "invalid"
    v_exp = _lane_with(clock, row_exp, _reval(clock, row_exp, status="detected")).view(True)[0]
    assert v_exp.get("preliminary_allocation") is None, v_exp
    # active detected still may carry preliminary (control, not blocked)
    row_ok = _row(clock)
    v_ok = _lane_with(clock, row_ok, _reval(clock, row_ok, status="detected")).view(True)[0]
    assert v_ok["actionable"] is False, v_ok  # preliminary, never actionable


def test_actionable_until_contract():
    """Main: actionable_until = min(identity expiry, quote validity); identity untouched."""
    clock = _Clock()
    now = clock.t
    # quote-bound: confirmed 12 s ago, limit 30 s -> until now+18; identity far future
    row = _row(clock, last_seen=now)
    row["active_since"] = now - 100
    row["identity_valid_until"] = now + 3600
    v = _lane_with(clock, row, _reval(clock, row, at=now - 12)).view(True)[0]
    assert v["actionable"] is True and v["actionable_until"] == now + 18, v
    assert v["identity_valid_until"] == now + 3600, v  # unchanged
    # identity-bound: identity expires sooner than quote
    row2 = _row(clock, last_seen=now)
    row2["active_since"] = now - 100
    row2["identity_valid_until"] = now + 5
    v2 = _lane_with(clock, row2, _reval(clock, row2, at=now - 12)).view(True)[0]
    assert v2["actionable_until"] == now + 5, v2
    # no identity expiry -> quote only
    row3 = _row(clock, last_seen=now)
    row3["active_since"] = now - 100
    row3["identity_valid_until"] = None
    v3 = _lane_with(clock, row3, _reval(clock, row3, at=now - 12)).view(True)[0]
    assert v3["actionable_until"] == now + 18, v3
    # not proved -> None (expired quote, detected, invalidated, incompatible, stopped)
    for make in ("expired", "detected"):
        r = _row(clock, last_seen=now)
        r["active_since"] = now - 200
        r["identity_valid_until"] = now + 3600
        rv = _reval(clock, r, at=now - 31) if make == "expired" else _reval(clock, r, status="detected")
        vv = _lane_with(clock, r, rv).view(True)[0]
        assert vv["actionable"] is False and vv.get("actionable_until") is None, vv
    r_inv = _row(clock, last_seen=now)
    r_inv["identity_valid_until"] = now + 3600
    rv_inv = _reval(clock, r_inv, at=now)
    rv_inv["status"] = "invalidated"
    assert _lane_with(clock, r_inv, rv_inv).view(True)[0].get("actionable_until") is None
    r_bad = _row(clock, settlement="incompatible", last_seen=now)
    r_bad["identity_valid_until"] = now + 3600
    assert _lane_with(clock, r_bad, _reval(clock, r_bad, at=now)).view(True)[0].get("actionable_until") is None
    r_stop = _row(clock, last_seen=now)
    r_stop["identity_valid_until"] = now + 3600
    assert _lane_with(clock, r_stop, _reval(clock, r_stop, at=now)).view(False)[0].get("actionable_until") is None
    # LIVE genuine: quote-bound z lane updated + LIVE max_age riadku (30 s; updated=now-5 -> now+25).
    r_live = _row(clock, live=True, last_seen=now)
    r_live["identity_valid_until"] = now + 3600
    v_live = _lane_with(clock, r_live, {"status": "detected", "allocation": None, "legs": []}).view(True)[0]
    assert v_live["actionable"] is True and v_live["actionable_until"] == now + 25, v_live


def test_live_lane_proof_stakes_only_when_genuine():
    clock = _Clock()
    now = clock.t
    row = _row(clock, live=True)
    # genuine lane proof (active + verified + settlement verified) -> computed stakes
    v = _lane_with(clock, row, {"status": "detected", "allocation": None, "legs": []}).view(True)[0]
    assert v["actionable"] is True and v["allocation"] is not None, v
    assert [l["stake"] for l in v["legs"]] == [50.0, 50.0] or v["preliminary_allocation"], v
    # incomplete native ids -> no stakes
    row2 = _row(clock, live=True)
    row2["legs"][0] = {**row2["legs"][0], "selection_id": None}
    v2 = _lane_with(clock, row2, {"status": "detected", "allocation": None, "legs": []}).view(True)[0]
    assert v2["actionable"] is False and v2["stake"] is None, v2

def test_live_preliminary_respects_active_min_profit():
    """Audit #2: LIVE Lane.view gates on _preliminary_allocation.guarantee_safe, which
    must be evaluated against the ACTIVE min profit (search.params, incl. 0.0), falling
    back to config.LIVE_MIN_PROFIT when unset — not allocation_presentation's 0.0 default.
    Prices 2.05/2.05 recalculate to +2.5% profit."""
    from .. import config as _cfg
    clock = _Clock()
    detected = {"status": "detected", "allocation": None, "legs": []}
    # active min 5% > recalculated 2.5% -> not actionable, no allocation stakes
    row = _row(clock, live=True, price_a=2.05, price_b=2.05)
    lane = _lane_with(clock, row, detected)
    lane.search.params = {"min_profit": 5.0, "stake": 100.0}
    v = lane.view(True)[0]
    assert v["actionable"] is False and v["allocation"] is None and v["stake"] is None, v
    assert v["preliminary_allocation"]["profit_pct"] == 2.5, v["preliminary_allocation"]
    assert v["preliminary_allocation"]["meets_min_profit"] is False, v["preliminary_allocation"]
    # active min 0.0 is honoured (not replaced by config fallback) -> actionable
    row0 = _row(clock, live=True, price_a=2.05, price_b=2.05)
    lane0 = _lane_with(clock, row0, detected)
    lane0.search.params = {"min_profit": 0.0, "stake": 100.0}
    v0 = lane0.view(True)[0]
    assert v0["actionable"] is True and v0["allocation"] is not None, v0
    # unset (None) -> config fallback LIVE_MIN_PROFIT (3.0) > 2.5% -> not actionable
    from unittest.mock import patch
    rowf = _row(clock, live=True, price_a=2.05, price_b=2.05)
    lanef = _lane_with(clock, rowf, detected)
    lanef.search.params = {"min_profit": None, "stake": 100.0}
    with patch.object(_cfg, "LIVE_MIN_PROFIT", 3.0), patch.object(_cfg, "MIN_PROFIT", 1.0):
        vf = lanef.view(True)[0]
    assert vf["actionable"] is False and vf["allocation"] is None, vf

def test_live_expired_identity_quote_hides_all_stakes():
    """LIVE proof deadline = identity_valid_until (publication.validate s LIVE max_age)
    + quote updated+row.max_age. Ani PREMATCH publish-age (30 s) ani preliminary/
    revalidation fallback nesmie stařité quoty otvoriť. Equality = expired (UI > n)."""
    clock = _Clock()
    now = clock.t
    detected = {"status": "detected", "allocation": None, "legs": []}
    # valid: updated 5 s ago, max_age 30 -> quote deadline now+25 < identity now+3600;
    # age 31 by PREMATCH high-profit would fail, LIVE 30 s passes (profit irrelevant).
    row = _row(clock, live=True)
    row["profit"] = 12.0
    v = _lane_with(clock, row, detected).view(True)[0]
    assert v["actionable"] is True and v["actionable_until"] == now + 25, v
    assert v["allocation"] is not None and v["stake"] is not None, v
    assert all(l.get("stake") is not None for l in v["legs"]), v["legs"]
    # equality on quote deadline: clock at min(updated)+30 -> expired, no stakes anywhere
    clock.t = now + 25
    v = _lane_with(clock, row, detected).view(True)[0]
    assert v["actionable"] is False and v["actionable_until"] is None, v
    assert v["allocation"] is None and v["stake"] is None, v
    assert v.get("preliminary_allocation") is None, v
    assert all(l.get("stake") is None and l.get("link") is None for l in v["legs"]), v["legs"]
    assert (v.get("revalidation") or {}).get("allocation") is None, v
    # recovery: fresh quote leg restores actionable with new deadline
    clock.t = now
    row_rec = _row(clock, live=True)
    row_rec["legs"][0]["updated"] = now - 2
    row_rec["legs"][1]["updated"] = now - 2
    v = _lane_with(clock, row_rec, detected).view(True)[0]
    assert v["actionable"] is True and v["actionable_until"] == now + 28, v
    # identity equality/expired -> not actionable, no preliminary/reval stakes
    for ident in (now, now - 1):
        r = _row(clock, live=True)
        r["identity_valid_until"] = ident
        v = _lane_with(clock, r, detected).view(True)[0]
        assert v["actionable"] is False and v["actionable_until"] is None, v
        assert v["allocation"] is None and v["stake"] is None, v
        assert v.get("preliminary_allocation") is None, v
    # missing/zero/bool/non-finite updated on ANY leg -> not actionable, hidden stakes
    for bad in (None, 0, True, float("nan"), float("inf")):
        r = _row(clock, live=True)
        r["legs"][1]["updated"] = bad
        v = _lane_with(clock, r, detected).view(True)[0]
        assert v["actionable"] is False and v["actionable_until"] is None, (bad, v)
        assert v["allocation"] is None and v["stake"] is None, (bad, v)
        assert v.get("preliminary_allocation") is None, (bad, v)
        assert all(l.get("stake") is None for l in v["legs"]), (bad, v["legs"])
    # stale quote only on one leg -> min(updated) governs, hidden
    r = _row(clock, live=True)
    r["legs"][0]["updated"] = now - 31
    v = _lane_with(clock, r, detected).view(True)[0]
    assert v["actionable"] is False and v["allocation"] is None, v
    assert v.get("preliminary_allocation") is None, v
    # confirmed revalidation fallback must not leak when LIVE proof expired
    r = _row(clock, live=True)
    rv = _reval(clock, r, at=now)
    clock.t = now + 40
    v = _lane_with(clock, r, rv).view(True)[0]
    assert v["actionable"] is False and v["allocation"] is None and v["stake"] is None, v
    assert v.get("preliminary_allocation") is None, v
    assert (v.get("revalidation") or {}).get("allocation") is None, v
    assert v.get("confirmed_profit") is None, v
    clock.t = now
    # identity-bound deadline: valid identity sooner than quote
    r = _row(clock, live=True)
    r["identity_valid_until"] = now + 10
    v = _lane_with(clock, r, detected).view(True)[0]
    assert v["actionable"] is True and v["actionable_until"] == now + 10, v
    # no LIVE max_age on row -> fail closed (never PREMATCH fallback)
    r = _row(clock, live=True)
    r["max_age"] = None
    v = _lane_with(clock, r, detected).view(True)[0]
    assert v["actionable"] is False and v["actionable_until"] is None, v
    assert v.get("preliminary_allocation") is None, v
    # boundary: clock jumps after first read in view -> one now/deadline per row,
    # never actionable=True with actionable_until=None; invalid clock fail-closed.
    for vals, want in (((now, now + 100), True), ((float("nan"), now), False),
                       ((None, now), False)):
        tc = iter(vals).__next__
        base = _Clock()
        r = _row(base, live=True)
        r["last_seen"] = now
        v = _lane_with(tc, r, detected).view(True)[0]
        assert v["actionable"] is want, (vals, v)
        assert (v["actionable_until"] is not None) is want, (vals, v)
        if not want:
            assert v["allocation"] is None and v["stake"] is None, (vals, v)
            assert v.get("preliminary_allocation") is None, (vals, v)
    class _BoomClock:
        def __call__(self):
            raise RuntimeError("clock down")
    r = _row(_Clock(), live=True)
    r["last_seen"] = now
    v = _lane_with(_BoomClock(), r, detected).view(True)[0]
    assert v["actionable"] is False and v["actionable_until"] is None, v
    assert v.get("preliminary_allocation") is None, v


def test_opp_key_in_hook_and_transition_persisted():
    clock = _Clock()
    now = clock.t
    with tempfile.TemporaryDirectory() as td:
        hist = ArbHistory(os.path.join(td, "h.sqlite3"), clock=clock)
        arb = ArbSearch.__new__(ArbSearch)
        arb.history = hist
        arb._clock = clock
        import threading as _th
        arb._lock = _th.Lock()
        arb._stats_lock = _th.Lock()
        arb._reval_transition_lock = _th.Lock()
        arb._reval_last = {}
        # minimal compare/meta surface used by _on_revalidation_transition
        arb.compare = type("C", (), {"run": None})()
        arb.profiles = type("P", (), {"state": {"revision": 1}})()
        from .revalidator import RevalidationRecord
        rec = RevalidationRecord(opp_key="opp-proof", status="confirmed", completed_at=now,
                                 confirmed_profit=5.0, allocation={"valid": True}, legs=[])
        d = rec.to_dict()
        assert d["opp_key"] == "opp-proof" and d["key"] == "opp-proof", d
        # hook with history writes only Lane A row
        lane = Lane.__new__(Lane)
        lane.key = "A"
        lane.opps = {"opp-proof": _row(clock)}
        lane.last_input = {"seq": 1, "digest": "d", "at": now}
        lane.profile = {"name": "p", "version": 1, "digest": "d"}
        # _meta expects lane.profile dict shape used by ArbSearch; stub it
        arb.lanes = {"A": lane, "B": Lane.__new__(Lane)}
        arb.lanes["B"].opps = {"opp-proof": _row(clock)}
        arb._meta = lambda lane_, inp: {"lane": lane_.key, "profile": {"name": "p", "version": 1, "digest": "d"},
                                        "config_revision": 1, "input": inp or {"seq": 1, "digest": "d"}}
        arb._on_revalidation_transition({**d, "allocation": {"valid": True, "legs": []}})
        eps = hist.episodes(lane="A")["rows"]
        assert len(eps) >= 1, eps
        hist.close()


class _Hub:
    def __init__(self, clock):
        self.clock = clock
        self.fixtures = {}
        self.calls = 0
        self.gate = threading.Event()
        self.made = threading.Event()

    def current_fixture(self, bk, src, fid, now, *, market_id=None):
        fx = self.fixtures.get((bk, src, fid))
        return (fx, None, None) if fx else None

    def source_state(self, bk, src, now=None):
        return {"bookmaker": bk, "source": src, "usable": True, "state": "usable",
                "reasons": [], "age": 1.0, "deadline": None, "epoch": "e", "seq": 1}

    def refresh_market(self, bk, src, req):
        self.calls += 1
        self.made.set()
        self.gate.wait(timeout=5)
        t = self.clock.t
        mid = (req.market_ids or ("m1",))[0]
        sid = (req.selection_ids or ("s1",))[0]
        m = contract.Market(mid, mid, (contract.Selection(sid, sid, 2.20),), confirmed_at=t, observed_at=t)
        fx = contract.Fixture(req.fixture_id, "ev", "soccer", t, 3600.0, (m,), sport="soccer",
                              home="H", away="A", start=t + 86400, complete=True)
        self.fixtures[(bk, src, req.fixture_id)] = fx
        return refresh_mod.RefreshResult(req.request_id, req.candidate_id, bk, req.fixture_id,
                                         refresh_mod.STATUS_REFRESHED, matched_requested_markets=True,
                                         matched_requested_selections=True)


def _opp2(clock, key="opp-c"):
    return {"key": key, "live": False, "profit": 3.0, "market": "h2h", "settlement": "verified",
            "klass": "confirmed", "stake": 100.0, "event": {"sport": "soccer"},
            "legs": [
                {"bookmaker": "BookA", "source": "prematch", "fixture": "f1", "market_id": "m1",
                 "selection_id": "s1", "price": 2.20, "outcome": "home", "updated": clock.t},
                {"bookmaker": "BookB", "source": "prematch", "fixture": "f2", "market_id": "m2",
                 "selection_id": "s2", "price": 2.20, "outcome": "away", "updated": clock.t}]}


def _seed_hub(hub, clock):
    now = clock.t
    for bk, fid, mid, sid in (("BookA", "f1", "m1", "s1"), ("BookB", "f2", "m2", "s2")):
        m = contract.Market(mid, mid, (contract.Selection(sid, sid, 2.20),), confirmed_at=now, observed_at=now)
        hub.fixtures[(bk, "prematch", fid)] = contract.Fixture(fid, "ev", "soccer", now, 3600.0, (m,),
                                                                sport="soccer", home="H", away="A",
                                                                start=now + 86400, complete=True)


def test_coalescing_cutoff_and_close_bounded():
    clock = _Clock()
    hub = _Hub(clock)
    _seed_hub(hub, clock)
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=True)
    opp = _opp2(clock)
    rev.trigger(opp, None, now=clock.t, force=True)
    assert hub.made.wait(timeout=5)
    # Manual with LATER started_at must not coalesce onto leader proof predating it.
    res = {}
    th = threading.Thread(target=lambda: res.update(rev.revalidate_sync(opp, None, now=clock.t + 0.05, force=True)))
    th.start()
    time.sleep(0.2)
    hub.gate.set()
    th.join(timeout=10)
    assert res.get("status") in ("confirmed", "invalidated"), res  # never false stale from earlier leader
    if res.get("status") == "confirmed":
        assert res["allocation"], res
    rev.close(wait=True, timeout=1.0)
    # closed guard: sync after close returns state, never fresh confirmation
    after = rev.revalidate_sync(opp, None, now=clock.t, force=True)
    assert after["status"] != "confirmed" or after.get("generation", 0) > 0, after


def test_one_leg_nan_inf_and_silent_classification():
    clock = _Clock()
    now = clock.t
    hub = _Hub(clock)
    _seed_hub(hub, clock)
    hub.gate.set()
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False)
    one = _opp2(clock, key="one")
    one["legs"] = one["legs"][:1]
    r = rev.revalidate_sync(one, None, now=now, force=True)
    assert r["status"] == "invalidated" and "invalid_legs" in r["reason"], r
    # NaN price leg fails closed
    hub2 = _Hub(clock)
    _seed_hub(hub2, clock)
    hub2.gate.set()
    m_nan = contract.Market("m1", "m1", (contract.Selection("s1", "s1", float("nan")),),
                            confirmed_at=now, observed_at=now)
    hub2.fixtures[("BookA", "prematch", "f1")] = contract.Fixture("f1", "ev", "soccer", now, 3600.0, (m_nan,),
                                                                   sport="soccer", home="H", away="A",
                                                                   start=now + 86400, complete=True)
    # refresh nesmie NaN prepísať: fresh_enough ACK ponechá store taký, aký je
    def _keep_nan(bk, src, req):
        return refresh_mod.RefreshResult(req.request_id, req.candidate_id, bk, req.fixture_id,
                                         refresh_mod.STATUS_FRESH_ENOUGH, matched_requested_markets=True,
                                         matched_requested_selections=True)
    hub2.refresh_market = _keep_nan
    rev2 = ArbRevalidator(hub2, clock=clock, auto_enabled=False)
    r2 = rev2.revalidate_sync(_opp2(clock, key="nan"), None, now=now, force=True)
    assert r2["status"] == "invalidated", r2
    rev.close(wait=False)
    rev2.close(wait=False)


def test_silent_vs_removed_classification():
    clock = _Clock()
    now = clock.t

    class SilentHub(_Hub):
        def source_state(self, bk, src, now_=None):
            return {"bookmaker": bk, "source": src, "usable": False, "state": "gap",
                    "reasons": ["silent: 90s"], "age": 90.0, "deadline": None, "epoch": "e", "seq": 1}
    hub = SilentHub(clock)
    hub.gate.set()
    # žiadny fixture v store + unusable zdroj -> source_silent (refresh nič nezapisuje)
    hub.refresh_market = lambda bk, src, req: refresh_mod.RefreshResult(
        req.request_id, req.candidate_id, bk, req.fixture_id, refresh_mod.STATUS_FRESH_ENOUGH,
        matched_requested_markets=True, matched_requested_selections=True)
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False)
    r = rev.revalidate_sync(_opp2(clock, key="silent"), None, now=now, force=True)
    assert r["status"] == "invalidated" and "source_silent" in r["reason"], r
    rev.close(wait=False)


def test_prematch_invalid_and_revoked_rows_rejected_preserving_estimates():
    """Bug 1: PREMATCH _current_proof and revalidate_opportunity must reject state != 'active',
    revoked identity_verified, and operator_incorrect_match (including concurrent invalidation),
    while preserving legitimate active manual-review/estimated PREMATCH rows."""
    clock = _Clock()
    now = clock.t

    # 1) Lane._current_proof & Lane.view must reject state != active or identity_verified=False
    for bad_fields in (
        {"state": "invalid", "end_cause": "scan_combination_absent"},
        {"state": "invalid", "identity_verified": False, "end_cause": "operator_incorrect_match"},
        {"identity_verified": False},
        {"end_cause": "operator_incorrect_match"},
    ):
        row = {**_row(clock), **bad_fields}
        rv = _reval(clock, row, at=now)
        lane = _lane_with(clock, row, rv)
        assert lane._current_proof(row, rv, rv["allocation"], now=now) is False, bad_fields
        v = lane.view(True)[0]
        assert v["actionable"] is False and v["allocation"] is None and v.get("confirmed_profit") is None, (bad_fields, v)
        assert v["revalidation"]["guarantee_verified"] is False and v["revalidation"]["allocation"] is None, (bad_fields, v)

    # 2) ArbSearch.revalidate_opportunity: already-invalid/revoked row AND concurrent invalidation
    hub = _Hub(clock)
    _seed_hub(hub, clock)
    hub.gate.set()
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False)
    try:
        def _make_search(row):
            lane = Lane.__new__(Lane)
            lane.key = "A"
            lane.opps = {row["key"]: row}
            lane._active = {row["key"]: (None, 300.0, None)} if row.get("state") == "active" else {}
            lane._blocked_rows = {}
            search = ArbSearch.__new__(ArbSearch)
            search._clock = clock
            search._lock = threading.RLock()
            search.revalidator = rev
            search.params = {"min_profit": 0.0}
            search.running = True
            search.lanes = {"A": lane}
            search.compare = type("C", (), {"run": {"id": "r1"}})()
            search._reval_runs = {}
            lane.search = search
            return search, lane

        # Already invalid/revoked row (exact #9 repro shape)
        r_revoked = {**_row(clock), "key": "r-revoked", "state": "invalid",
                     "identity_verified": False, "end_cause": "operator_incorrect_match"}
        s_revoked, _ = _make_search(r_revoked)
        out1 = s_revoked.revalidate_opportunity("r-revoked", force=True)["revalidation"]
        assert out1["status"] == "invalidated" and out1["guarantee_verified"] is False, out1
        assert out1["confirmed_profit"] is None and out1["allocation"] is None, out1
        assert out1["quotes_fresh"] is False, out1

        # Invalid row with identity_verified still True (e.g. scan_combination_absent)
        r_absent = {**_row(clock), "key": "r-absent", "state": "invalid",
                    "identity_verified": True, "end_cause": "scan_combination_absent"}
        s_absent, _ = _make_search(r_absent)
        out2 = s_absent.revalidate_opportunity("r-absent", force=True)["revalidation"]
        assert out2["status"] == "invalidated" and out2["guarantee_verified"] is False, out2
        assert out2["confirmed_profit"] is None and out2["allocation"] is None, out2

        # Concurrent operator_incorrect_match during unlocked refresh
        r_race = {**_row(clock), "key": "r-race"}
        s_race, lane_race = _make_search(r_race)
        orig_refresh = hub.refresh_market

        def revoke_during_refresh(bk, src, req):
            with s_race._lock:
                lane_race.opps["r-race"].update(
                    state="invalid", identity_verified=False, end_cause="operator_incorrect_match")
            return orig_refresh(bk, src, req)

        hub.refresh_market = revoke_during_refresh
        out3 = s_race.revalidate_opportunity("r-race", force=True)["revalidation"]
        hub.refresh_market = orig_refresh
        assert out3["status"] == "invalidated" and out3["guarantee_verified"] is False, out3
        assert out3["confirmed_profit"] is None and out3["allocation"] is None, out3
        assert out3["reason"] == "operator_incorrect_match", out3

        # Legitimate manual-review provisional PREMATCH row stays estimated
        r_est = {**_row(clock), "key": "r-est", "identity_verified": False,
                 "identity_valid_until": None, "identity_provisional": True,
                 "klass": "provisional", "settlement": "unverified", "settlement_status": "unknown"}
        s_est, _ = _make_search(r_est)
        out4 = s_est.revalidate_opportunity("r-est", force=True)["revalidation"]
        assert out4["status"] == "estimated" and out4["quotes_fresh"] is True, out4
        assert out4["guarantee_verified"] is False and out4["confirmed_profit"] is None, out4
        assert out4["allocation"] and out4["allocation"]["preliminary"] is True, out4
    finally:
        rev.close(wait=False)


def run() -> None:
    test_actionable_api_matrix()
    test_proof_tick_fresh_enough_and_expired()
    test_prelim_blocked_states()
    test_actionable_until_contract()
    test_live_lane_proof_stakes_only_when_genuine()
    test_live_preliminary_respects_active_min_profit()
    test_live_expired_identity_quote_hides_all_stakes()
    test_opp_key_in_hook_and_transition_persisted()
    test_coalescing_cutoff_and_close_bounded()
    test_one_leg_nan_inf_and_silent_classification()
    test_silent_vs_removed_classification()
    test_prematch_invalid_and_revoked_rows_rejected_preserving_estimates()
    print("inspector proof-gates tests: OK")


if __name__ == "__main__":
    run()
