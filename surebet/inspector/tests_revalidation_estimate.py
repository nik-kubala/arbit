"""Focused regression: fresh exact-repriced estimates must not be invalidated
when the only missing guarantee is settlement (unknown/unverified) or klass
(provisional). Estimate != publication proof: never actionable, never
guarantee_safe, confirmed_profit stays None. Incompatible / incomplete /
stale / below-minimum outcomes stay invalidated (profit_dropped preserved)."""
from __future__ import annotations

from ..ingestion import contract, refresh as refresh_mod
from .arb import ArbSearch, Lane
from .revalidator import ArbRevalidator
from .tests import _Clock
from .tests_revalidation import FakeHub, _fx, _market, _opp


def _opp_est(now, *, settlement="unverified", klass="confirmed", refreshed=2.30):
    o = _opp(now, profit=3.0)
    o["settlement"] = settlement
    o["klass"] = klass
    for leg in o["legs"]:
        leg.update(price=refreshed, updated=now - 1)
    return o


def _setup_refreshed(clock, *, a_price=2.30, b_price=2.30, a_cat=None):
    """Both legs mandatory-refresh to refreshed prices (profit ~15% at 2.30/2.30)."""
    hub = FakeHub(clock)
    now = clock.t
    hub.fixtures[("BookA", "prematch", "f1")] = _fx("f1", [_market(
        "m1", "s1", 2.20, now - 40, confirmed_at=now - 40)], now)
    hub.fixtures[("BookB", "prematch", "f2")] = _fx("f2", [_market(
        "m2", "s2", 2.20, now - 40, confirmed_at=now - 40)], now)

    def on_refresh(req):
        t = clock.t
        if req.fixture_id == "f1":
            hub.fixtures[("BookA", "prematch", "f1")] = _fx("f1", [_market(
                "m1", "s1", a_price, t, confirmed_at=(a_cat if a_cat is not None else t))], t)
        else:
            hub.fixtures[("BookB", "prematch", "f2")] = _fx("f2", [_market(
                "m2", "s2", b_price, t, confirmed_at=t)], t)
        return refresh_mod.RefreshResult(req.request_id, req.candidate_id, req.bookmaker,
                                         req.fixture_id, refresh_mod.STATUS_REFRESHED,
                                         matched_requested_markets=True,
                                         matched_requested_selections=True)
    hub.on_refresh = on_refresh
    return hub


def test_unverified_settlement_fresh_estimate_not_invalidated():
    clock = _Clock()
    hub = _setup_refreshed(clock)
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False)
    try:
        res = rev.revalidate_sync(_opp_est(clock.t), None, now=clock.t, force=True)
        assert res["status"] == "estimated", res
        assert res["reason"] == "fresh_estimate_not_guaranteed", res
        assert res["confirmed_profit"] is None, res
        assert res["estimated_profit"] is not None and res["estimated_profit"] >= 10.0, res
        assert res["quotes_fresh"] is True and res["guarantee_verified"] is False, res
        alloc = res["allocation"]
        assert alloc and alloc["valid"] and alloc["guarantee_safe"] is False, alloc
        assert alloc["preliminary"] is True and alloc["payout_basis"] == "market_outcomes", alloc
        assert {l["price"] for l in alloc["legs"]} == {2.30}, alloc["legs"]
        assert abs(res["estimated_profit"] - alloc["profit_pct"]) < 0.01, (res, alloc)
    finally:
        rev.close(wait=False)


def test_provisional_klass_fresh_estimate_not_invalidated():
    clock = _Clock()
    hub = _setup_refreshed(clock)
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False)
    try:
        res = rev.revalidate_sync(
            _opp_est(clock.t, settlement="verified", klass="provisional"),
            None, now=clock.t, force=True)
        assert res["status"] == "estimated" and res["guarantee_verified"] is False, res
        assert res["allocation"] and res["allocation"]["guarantee_safe"] is False, res
    finally:
        rev.close(wait=False)


def test_verified_confirmed_control_still_confirmed_guarantee():
    clock = _Clock()
    hub = _setup_refreshed(clock)
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False)
    try:
        res = rev.revalidate_sync(
            _opp_est(clock.t, settlement="verified", klass="confirmed"),
            None, now=clock.t, force=True)
        assert res["status"] == "confirmed", res
        assert res["guarantee_verified"] is True and res["quotes_fresh"] is True, res
        assert res["confirmed_profit"] is not None and res["estimated_profit"] is not None, res
        assert res["allocation"]["guarantee_safe"] is True, res
        assert res["allocation"].get("preliminary") is not True, res
    finally:
        rev.close(wait=False)


def test_incompatible_stays_invalidated():
    clock = _Clock()
    hub = _setup_refreshed(clock)
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False)
    try:
        res = rev.revalidate_sync(
            _opp_est(clock.t, settlement="incompatible", klass="confirmed"),
            None, now=clock.t, force=True)
        assert res["status"] == "invalidated" and res["allocation"] is None, res
        assert "allocation_not_guaranteed" in (res["reason"] or ""), res
        assert res["quotes_fresh"] is False and res["guarantee_verified"] is False, res
    finally:
        rev.close(wait=False)


def test_profit_dropped_preserved_below_minimum():
    clock = _Clock()
    hub = _setup_refreshed(clock, a_price=2.01, b_price=2.01)
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False, min_profit_pct=1.0)
    try:
        res = rev.revalidate_sync(_opp_est(clock.t, refreshed=2.01),
                                  None, now=clock.t, force=True)
        assert res["status"] == "invalidated" and res["allocation"] is None, res
        assert "profit_dropped" in (res["reason"] or ""), res
        assert res["confirmed_profit"] == 0.5, res  # preserved raw dropped profit
    finally:
        rev.close(wait=False)


def test_incomplete_legs_only_stays_invalidated():
    clock = _Clock()
    hub = _setup_refreshed(clock)
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False)
    try:
        o = _opp_est(clock.t)
        o["market"] = ""  # no canonical market -> legs_only, coverage unproven
        res = rev.revalidate_sync(o, None, now=clock.t, force=True)
        assert res["status"] == "invalidated" and res["allocation"] is None, res
        assert "allocation_not_guaranteed" in (res["reason"] or ""), res
    finally:
        rev.close(wait=False)


def test_stale_mandatory_refresh_stays_invalidated():
    clock = _Clock()
    now = clock.t
    hub = _setup_refreshed(clock, a_cat=now - 5)  # refreshed price, pre-request stamp
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False)
    try:
        res = rev.revalidate_sync(_opp_est(now), None, now=now, force=True)
        assert res["status"] == "invalidated" and res["allocation"] is None, res
        assert "stale_after_refresh" in (res["reason"] or ""), res
    finally:
        rev.close(wait=False)


def _lane_with(clock, row, reval):
    from ..ingestion.freshness import PrematchFreshnessPolicy
    lane = Lane.__new__(Lane)
    lane.opps = {row["key"]: row}
    lane._active = {row["key"]: (object(), 300.0, None)}
    lane._blocked_rows = {}
    lane.key = "A"
    search = ArbSearch.__new__(ArbSearch)
    search._clock = clock
    search.revalidator = type("R", (), {"state_for": staticmethod(lambda k: reval),
                                        "policy": PrematchFreshnessPolicy()})()
    search.params = {"min_profit": 0.0}
    lane.search = search
    return lane


def test_lane_view_estimated_is_preliminary_never_actionable():
    clock = _Clock()
    now = clock.t
    hub = _setup_refreshed(clock)
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False)
    try:
        res = rev.revalidate_sync(_opp_est(now), None, now=now, force=True)
        assert res["status"] == "estimated", res
    finally:
        rev.close(wait=False)
    row = {"key": "opp1", "live": False, "market": "h2h", "label": "h2h",
           "identity_verified": True, "identity_valid_until": now + 3600, "max_age": 600.0,
           "settlement": "unverified", "klass": "confirmed", "settlement_status": "unknown",
           "identity_provisional": False, "match_confidence": {"score": 100, "pairs": []},
           "profit": 15.0, "best_profit": 15.0, "stake": 100.0, "state": "active",
           "reason": None, "invalid_at": None, "first_seen": now - 100,
           "active_since": now - 100, "last_seen": now - 5,
           "event": {"sport": "tennis", "live": False},
           "legs": [
               {"bookmaker": "BookA", "source": "prematch", "fixture": "f1", "market_id": "m1",
                "selection_id": "s1", "outcome": "home", "price": 2.30, "stake": 50.0,
                "updated": now - 1},
               {"bookmaker": "BookB", "source": "prematch", "fixture": "f2", "market_id": "m2",
                "selection_id": "s2", "outcome": "away", "price": 2.30, "stake": 50.0,
                "updated": now - 1}]}
    v = _lane_with(clock, row, res).view(True)[0]
    assert v["actionable"] is False and v["allocation"] is None and v["stake"] is None, v
    assert v.get("confirmed_profit") is None, v
    assert v["revalidation"]["status"] == "estimated", v["revalidation"]
    assert v["revalidation"]["estimated_profit"] is not None, v["revalidation"]
    assert v["revalidation"]["guarantee_verified"] is False, v["revalidation"]
    prelim = v.get("preliminary_allocation")
    assert prelim and prelim["preliminary"] is True and prelim["guarantee_safe"] is False, prelim
    assert {l["price"] for l in prelim["legs"]} == {2.30}, prelim["legs"]  # repriced, not candidate
    # price flip after estimate: repriced stakes must not be shown as-is
    row2 = {**row, "legs": [dict(row["legs"][0], price=2.60), row["legs"][1]]}
    v2 = _lane_with(clock, row2, res).view(True)[0]
    assert v2["actionable"] is False and v2["allocation"] is None, v2
    p2 = v2.get("preliminary_allocation")
    if p2 is not None:
        assert [(leg["bookmaker"], leg["price"]) for leg in p2["legs"]] == [
            ("BookA", 2.60), ("BookB", 2.30)], p2["legs"]

def _clean_res(clock):
    hub = _setup_refreshed(clock)
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False)
    try:
        res = rev.revalidate_sync(_opp_est(clock.t), None, now=clock.t, force=True)
        assert res["status"] == "estimated", res
        return res
    finally:
        rev.close(wait=False)


def _row_base(clock):
    now = clock.t
    return {"key": "opp1", "live": False, "market": "h2h", "label": "h2h",
            "identity_verified": True, "identity_valid_until": now + 3600, "max_age": 600.0,
            "settlement": "unverified", "klass": "confirmed", "settlement_status": "unknown",
            "identity_provisional": False, "match_confidence": {"score": 100, "pairs": []},
            "profit": 15.0, "best_profit": 15.0, "stake": 100.0, "state": "active",
            "reason": None, "invalid_at": None, "first_seen": now - 100,
            "active_since": now - 100, "last_seen": now - 5,
            "event": {"sport": "tennis", "live": False},
            "legs": [
                {"bookmaker": "BookA", "source": "prematch", "fixture": "f1", "market_id": "m1",
                 "selection_id": "s1", "outcome": "home", "price": 2.30, "stake": 50.0,
                 "updated": now - 1},
                {"bookmaker": "BookB", "source": "prematch", "fixture": "f2", "market_id": "m2",
                 "selection_id": "s2", "outcome": "away", "price": 2.30, "stake": 50.0,
                 "updated": now - 1}]}


def _assert_no_estimate_money(v, *, label):
    rv = v["revalidation"]
    assert rv["estimated_profit"] is None and rv["quotes_fresh"] is False \
        and rv["guarantee_verified"] is False and rv["allocation"] is None, (label, rv)
    assert v.get("confirmed_profit") is None and v["allocation"] is None \
        and v["actionable"] is False, (label, v)
    assert all(l.get("quote_updated_at") is None and l.get("quote_age_sec") is None
               for l in v["legs"]), (label, v["legs"])


def test_manual_review_deadline():
    clock = _Clock()
    row = dict(_row_base(clock), identity_verified=False, identity_valid_until=None,
               settlement_tiers={"completed": "verified", "postponement": "different"},
               identity_provisional=True, klass="provisional", match_confidence={"score": 52})
    rev = ArbRevalidator(_setup_refreshed(clock), clock=clock, auto_enabled=False)
    try:
        result = rev.revalidate_sync(row, None, now=clock.t, force=True)
    finally:
        rev.close(wait=False)
    assert result["status"] == "estimated"
    def view(**patch):
        return _lane_with(clock, row, {**result, **patch}).view(True)[0]
    current = view()
    assert current["manual_review_until"] == clock.t + 15
    from .telegram_alerts import alertable, format_alert
    current.update(event=dict(home="X", away="Y", start=clock.t+600, live=False), settlement_status="unknown")
    current["legs"][0]["event_name"] = "X FC – Y FC"
    current["legs"][1]["event_name"] = "X – Y"
    assert alertable(current, clock.t)
    text = format_alert(current)
    assert "RUČNÁ KONTROLA ZÁPASU" in text and "RUČNÁ KONTROLA PRAVIDIEL" in text
    assert "X FC – Y FC" in text and "52 %" in text and "PLNE OVERENÁ" not in text
    assert not current["actionable"] and not current["identity_verified"] and not current["allocation"]
    assert current["revalidation"]["quotes_fresh"] and current["preliminary_allocation"]["preliminary"]
    # The next scan ingests exactly the quotes just confirmed by the button.
    for leg in row["legs"]:
        leg["updated"] = clock.t
    assert alertable({**view(), "event": current["event"]}, clock.t)
    row["settlement_tiers"]["completed"] = "incompatible"
    assert not view()["manual_review_until"]
    row["settlement_tiers"]["completed"] = "verified"
    row["legs"][0]["updated"] += 1
    assert not view()["manual_review_until"]
    row["legs"][0]["updated"] -= 1
    assert not view(episode_since=clock.t - 1)["manual_review_until"]
    assert not _lane_with(clock, dict(row, budget=50), result).view(True)[0]["manual_review_until"]
    for leg in row["legs"]:
        leg["updated"] = clock.t - 1
    row['legs'][0]['source'] = 'prematch-cdp'
    assert not view()['manual_review_until']
    result['legs'][0]['source'] = 'prematch-cdp'
    assert view()['manual_review_until']
    clock.t += 7
    assert view(completed_at=clock.t)['manual_review_until']
    clock.t -= 7
    assert not view(episode_since=None)["manual_review_until"]
    assert not view(fingerprint="changed")["manual_review_until"]
    assert not view(legs=[dict(result["legs"][0], outcome="away"), result["legs"][1]])["manual_review_until"]
    clock.t += 15
    assert not view()["manual_review_until"]


def test_auto_refresh_delta_does_not_replace_a_fresh_proof():
    for price, profit in ((2.10, 5), (2.30, 15)):
        clock = _Clock()
        row = dict(_row_base(clock), profit=profit)
        for leg in row["legs"]:
            leg["price"] = price
        hub = _setup_refreshed(clock, a_price=price, b_price=price)
        rev = ArbRevalidator(hub, clock=clock, auto_enabled=True)
        try:
            proof = rev.revalidate_sync(row, force=True)
            assert proof["status"] == "estimated"
            for leg in row["legs"]:
                leg["updated"] = clock.t
            clock.t += 2
            for check in (rev.trigger, rev.revalidate_sync):
                result = check(row)
                assert result["generation"] == proof["generation"] and result["status"] == "estimated"
            assert rev.revalidate_sync(row, force=True)["generation"] > proof["generation"]
            for leg in row["legs"]:
                leg["updated"] = clock.t
            clock.t += 15
            assert rev.trigger(row)["generation"] == proof["generation"] + 2
        finally:
            rev.close()


def test_lane_view_estimated_safety_gaps():
    clock = _Clock(); now = clock.t
    res = _clean_res(clock)
    # duplicate-leg bijection: same alloc leg reused for both row legs must fail
    dup = {**res, "allocation": {**res["allocation"],
                                 "legs": [res["allocation"]["legs"][0], res["allocation"]["legs"][0]]}}
    _assert_no_estimate_money(_lane_with(clock, _row_base(clock), dup).view(True)[0],
                              label="duplicate-bijection")
    # wrong episode tag (same prices, old episode)
    old_ep = {**res, "episode_since": now - 500}
    _assert_no_estimate_money(_lane_with(clock, _row_base(clock), old_ep).view(True)[0],
                              label="wrong-episode")
    # stopped
    _assert_no_estimate_money(_lane_with(clock, _row_base(clock), res).view(False)[0],
                              label="stopped")
    # expired identity
    row_exp = _row_base(clock); row_exp["identity_valid_until"] = now - 1
    _assert_no_estimate_money(_lane_with(clock, row_exp, res).view(True)[0], label="expired")
    # inactive row
    row_in = _row_base(clock); row_in["state"] = "invalid"
    _assert_no_estimate_money(_lane_with(clock, row_in, res).view(True)[0], label="inactive")
    # stale at read: clock advances past publish limit (30s in fake policy)
    clock.t = now + 31
    row_stale = _row_base(clock)
    row_stale["identity_valid_until"] = now + 3600
    _assert_no_estimate_money(_lane_with(clock, row_stale, res).view(True)[0], label="stale-at-read")
    clock.t = now
    # rejected confirmed (not proved): no guarantee/estimated leak
    rej = {**_clean_res(clock), "status": "confirmed", "confirmed_profit": 15.0,
           "guarantee_verified": True, "quotes_fresh": True}
    v_rej = _lane_with(clock, _row_base(clock), rej).view(True)[0]
    assert v_rej["revalidation"]["guarantee_verified"] is False \
        and v_rej["revalidation"]["estimated_profit"] is None \
        and v_rej["revalidation"]["quotes_fresh"] is False \
        and v_rej["revalidation"]["allocation"] is None \
        and v_rej.get("confirmed_profit") is None, v_rej["revalidation"]
    # duplicate candidate row leg (same native key twice) must fail bijection
    row_dup = _row_base(clock)
    row_dup["legs"] = [row_dup["legs"][0], dict(row_dup["legs"][0])]
    _assert_no_estimate_money(_lane_with(clock, row_dup, res).view(True)[0],
                              label="duplicate-row-leg")
    # identity flag false (future until) must fail
    row_noid = _row_base(clock); row_noid["identity_verified"] = False
    _assert_no_estimate_money(_lane_with(clock, row_noid, res).view(True)[0],
                              label="identity-flag-false")
    # stale completed_at with fresh cats must fail
    stale_done = {**res, "completed_at": now - 3600}
    _assert_no_estimate_money(_lane_with(clock, _row_base(clock), stale_done).view(True)[0],
                              label="stale-completed")
    # profit mismatch record vs allocation must fail
    mism = {**res, "estimated_profit": 99.0}
    _assert_no_estimate_money(_lane_with(clock, _row_base(clock), mism).view(True)[0],
                              label="profit-mismatch")

def test_missing_settlement_klass_not_estimate():
    clock = _Clock()
    hub = _setup_refreshed(clock)
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False)
    try:
        o = _opp_est(clock.t)
        o.pop("settlement"); o.pop("klass")
        res = rev.revalidate_sync(o, None, now=clock.t, force=True)
        assert res["status"] == "invalidated" and res["allocation"] is None, res
        assert "allocation_not_guaranteed" in (res["reason"] or ""), res
    finally:
        rev.close(wait=False)


def test_rounding_edge_meets_min_profit_false_not_estimate():
    # profit_pct rounds to 1.0 but helper meets_min_profit is False -> dropped
    clock = _Clock()
    hub = _setup_refreshed(clock, a_price=2.01995, b_price=2.01995)
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False, min_profit_pct=1.0)
    try:
        res = rev.revalidate_sync(_opp_est(clock.t, refreshed=2.01995),
                                  None, now=clock.t, force=True)
        assert res["status"] == "invalidated" and res["allocation"] is None, res
        assert "profit_dropped" in (res["reason"] or ""), res
    finally:
        rev.close(wait=False)



def test_manual_api_success_and_midrefresh_invalidation():
    """Direct proof: confirmed API response keeps genuine confirmed_profit;
    row invalidated/changed strips money (observed only)."""
    from types import SimpleNamespace
    import threading
    clock = _Clock(); now = clock.t
    hub = _setup_refreshed(clock)
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False)
    lane = Lane.__new__(Lane)
    row = _row_base(clock)
    row["settlement"] = "verified"; row["settlement_status"] = "compatible"
    lane.opps = {"opp1": row}
    lane._active = {"opp1": (None, 600.0, None)}
    lane._blocked_rows = {}; lane.key = "A"
    search = ArbSearch.__new__(ArbSearch)
    search._clock = clock
    search.revalidator = rev
    search.params = {"min_profit": 0.0}
    search.running = True
    search.lanes = {"A": lane}
    search.compare = SimpleNamespace(run={"id": "manual-test"})
    search._reval_runs = {}
    search._lock = threading.RLock()
    lane.search = search
    try:
        out = search.revalidate_opportunity("opp1", force=True)
        assert search._reval_runs["opp1"] == "manual-test"
        rv = out["revalidation"]
        assert rv["status"] == "confirmed" and rv["confirmed_profit"] is not None \
            and rv["guarantee_verified"] is True, rv
        assert rv["allocation"] and rv["allocation"]["guarantee_safe"] is True, rv
        row["state"] = "invalid"; row["identity_verified"] = False
        row["legs"][0]["price"] = 2.60
        rev2 = ArbRevalidator(_setup_refreshed(clock), clock=clock, auto_enabled=False)
        search.revalidator = rev2
        rv2 = search.revalidate_opportunity("opp1", force=True)["revalidation"]
        assert rv2["allocation"] is None and rv2["confirmed_profit"] is None \
            and rv2["guarantee_verified"] is False, rv2
        assert rv2.get("observed_profit") is not None, rv2
        rev2.close(wait=False)
    finally:
        rev.close(wait=False)
def run() -> None:
    test_unverified_settlement_fresh_estimate_not_invalidated()
    test_provisional_klass_fresh_estimate_not_invalidated()
    test_verified_confirmed_control_still_confirmed_guarantee()
    test_incompatible_stays_invalidated()
    test_profit_dropped_preserved_below_minimum()
    test_incomplete_legs_only_stays_invalidated()
    test_stale_mandatory_refresh_stays_invalidated()
    test_missing_settlement_klass_not_estimate()
    test_rounding_edge_meets_min_profit_false_not_estimate()
    test_manual_review_deadline()
    test_auto_refresh_delta_does_not_replace_a_fresh_proof()
    test_lane_view_estimated_safety_gaps()
    test_lane_view_estimated_is_preliminary_never_actionable()
    test_manual_api_success_and_midrefresh_invalidation()
    print("inspector revalidation estimate tests: OK")


if __name__ == "__main__":
    run()
