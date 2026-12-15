"""Offline unit tests for Features 1, 2, and 3 (feat/unified-prep-panel):
1. 3-Tier Feasibility Model (Idea #1) in arb.py
2. Real Actionable Time-Window Measurement & prep lifecycle (Idea #3) in arb_history.py + arb.py
3. Smart Return / Re-Appearance Tracking (Idea #7) in arb_history.py + arb.py

Hard invariants verified:
- Zero auto-betting
- Zero TTL loosening (300s candidate TTL, 30s max actionable age, 15s fresh-enough / ROI>=10% / ROI>=20%)
- Never invent prep-time numbers (< 5 verified samples => insufficient_samples=True, median=None)
- `/attempt` events NEVER counted as verified prep completions or prep-time samples
- Strict separation of "prepared" (Pripravený tiket) vs "accepted" (Prijatá stávka)
- Zero private BetTracker balances in Inspector arb/feasibility payloads
- Never delete group_key history
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest

from .arb import ArbSearch, Lane, evaluate_feasibility, recommend_storno_order
from .arb_history import ArbHistory, MIN_PREP_SAMPLES, group_key
from .tests import _Clock


def _make_row(
    clock: _Clock,
    *,
    key: str = "ver:opp1",
    book_a: str = "FortunaSK",
    book_b: str = "NikeSK",
    family_a: str | None = None,
    family_b: str | None = None,
    price_a: float = 2.15,
    price_b: float = 2.05,
    profit: float = 4.9,
    live: bool = False,
    market: str = "h2h",
    sport: str = "soccer",
    settlement: str = "verified",
    settlement_status: str | None = None,
    klass: str = "confirmed",
    state: str = "active",
    identity_verified: bool = True,
    identity_provisional: bool = False,
    identity_valid_until: float | None = None,
    native_start: float | None = None,
    first_seen: float | None = None,
    last_seen: float | None = None,
    high_roi_review: bool = False,
    pending_recheck: bool = False,
    event_url_a: str | None = "https://www.ifortuna.sk/stavkovanie/futbal/sk/liga/a-b?filter=all&tab=offer",
    event_url_b: str | None = "https://www.nike.sk/tipovanie/zapas/1002",
) -> dict:
    now = clock.t
    fs = (now - 60.0) if first_seen is None else first_seen
    ls = (now - 2.0) if last_seen is None else last_seen
    iv_until = (now + 3600.0) if identity_valid_until is None else identity_valid_until
    ns = (now + 7200.0) if native_start is None else native_start
    st_status = (
        settlement_status
        if settlement_status is not None
        else ("compatible" if settlement == "verified" else "incompatible" if settlement == "incompatible" else "unknown")
    )
    return {
        "key": key,
        "live": live,
        "market": market,
        "label": "1X2",
        "identity_verified": identity_verified,
        "identity_provisional": identity_provisional,
        "identity_valid_until": iv_until,
        "settlement": settlement,
        "settlement_status": st_status,
        "settlement_warning": None if st_status == "compatible" else "Potentially incompatible settlement rules",
        "klass": klass,
        "match_confidence": {"score": 100 if identity_verified else 85, "pairs": []},
        "profit": profit,
        "best_profit": profit,
        "stake": 100.0,
        "state": state,
        "reason": None,
        "invalid_at": None if state == "active" else ls,
        "first_seen": fs,
        "active_since": fs,
        "detected_at": fs,
        "verified_at": fs if (identity_verified and settlement == "verified") else None,
        "confirmed_at": None,
        "last_seen": ls,
        "max_age": 30.0 if live else 300.0,
        "high_roi_review": high_roi_review,
        "pending_recheck": pending_recheck,
        "event": {
            "id": "ev-1",
            "sport": sport,
            "league": "Liga",
            "home": "Alfa",
            "away": "Beta",
            "start": ns,
            "live": live,
        },
        "legs": [
            {
                "bookmaker": book_a,
                "family": family_a or book_a,
                "source": "prematch",
                "fixture": "f1",
                "market_id": "m1",
                "selection_id": "s1",
                "outcome": "home",
                "price": price_a,
                "stake": 48.0,
                "updated": now - 3.0,
                "native_start": ns,
                "deep_link": {"event_url": event_url_a},
            },
            {
                "bookmaker": book_b,
                "family": family_b or book_b,
                "source": "prematch",
                "fixture": "f2",
                "market_id": "m2",
                "selection_id": "s2",
                "outcome": "away",
                "price": price_b,
                "stake": 52.0,
                "updated": now - 3.0,
                "native_start": ns,
                "deep_link": {"event_url": event_url_b},
            },
        ],
    }


def _make_reval(
    row: dict,
    *,
    status: str = "confirmed",
    confirmed_at: float,
    profit: float | None = None,
    guarantee: bool = True,
    quote_updated_at: float | None = None,
) -> dict:
    p = row["profit"] if profit is None else profit
    if status != "confirmed":
        return {
            "opp_key": row["key"],
            "key": row["key"],
            "status": status,
            "confirmed_profit": None,
            "completed_at": confirmed_at,
            "allocation": None,
            "legs": [],
            "episode_since": row["active_since"],
        }
    qu = confirmed_at if quote_updated_at is None else quote_updated_at
    legs = [
        {
            "bookmaker": l["bookmaker"],
            "fixture_id": l["fixture"],
            "market_id": l["market_id"],
            "selection_id": l["selection_id"],
            "outcome": l["outcome"],
            "price": l["price"],
            "status": "refreshed",
            "confirmed_at": confirmed_at,
            "quote_age_sec": 0.0,
            "quote_updated_at": qu,
        }
        for l in row["legs"]
    ]
    alloc_legs = [
        {
            "bookmaker": l["bookmaker"],
            "fixture": l["fixture"],
            "market_id": l["market_id"],
            "selection_id": l["selection_id"],
            "outcome": l["outcome"],
            "price": l["price"],
            "stake": l.get("stake") or 50.0,
            "payout": round((l.get("stake") or 50.0) * l["price"], 2),
        }
        for l in row["legs"]
    ]
    return {
        "opp_key": row["key"],
        "key": row["key"],
        "status": "confirmed",
        "confirmed_profit": p,
        "completed_at": confirmed_at,
        "episode_since": row["active_since"],
        "allocation": {
            "valid": True,
            "profitable": p > 0,
            "guarantee_safe": guarantee,
            "profit_pct": p,
            "worst_profit": 4.9 if p > 0 else -1.0,
            "total_stake": 100.0,
            "payout_basis": "market_outcomes",
            "states": [{"state": "home", "payout": 103.2, "profit_eur": 3.2, "profit_pct": 3.2}],
            "legs": alloc_legs,
        },
        "legs": legs,
    }


def _lane_stub(clock: _Clock, row: dict, reval: dict | None, history: ArbHistory | None = None) -> Lane:
    lane = Lane.__new__(Lane)
    lane.opps = {row["key"]: row}
    lane._active = {row["key"]: (object(), 300.0, None)}
    lane._blocked_rows = {}
    lane.key = "A"
    search = ArbSearch.__new__(ArbSearch)
    search._clock = clock
    search.history = history
    from ..ingestion.freshness import PrematchFreshnessPolicy
    policy = PrematchFreshnessPolicy()
    search.revalidator = type(
        "FakeReval",
        (),
        {"state_for": staticmethod(lambda k: reval if k == row["key"] else None), "policy": policy},
    )()
    lane.search = search
    return lane


class _MockSupportMatrix:
    """Mock matching surebet/inspector/prefill_support.py contract (#9a/#11)."""

    def __init__(self, caps: dict[str, dict]):
        self._caps = caps

    def summarize_opportunity_support(self, legs, sport=None, market_key=None):
        out_legs = []
        for l in legs:
            bk = l["bookmaker"]
            c = self._caps.get(bk, {"open": False, "prefill": False, "verify": False, "hud_verify": False})
            out_legs.append({
                "bookmaker": bk,
                "sport": sport or "*",
                "market_family": "1X2/Moneyline",
                "open": bool(c.get("open")),
                "prefill": bool(c.get("prefill")),
                "verify": bool(c.get("verify")),
                "hud_verify": bool(c.get("hud_verify")),
                "profile_empty_slip_click": False,
                "supported_level": (
                    "full" if c.get("prefill") else "open_only" if c.get("open") else "unsupported"
                ),
                "verification_level": "verified" if c.get("prefill") else "unverified",
                "transport": "profile",
                "last_verified": "2026-12-15" if c.get("prefill") else None,
                "version": "2026-12-15.1",
                "notes": "",
            })
        all_open = bool(out_legs) and all(x["open"] for x in out_legs)
        all_prefill = bool(out_legs) and all(x["prefill"] for x in out_legs)
        all_hud = bool(out_legs) and all(x["hud_verify"] for x in out_legs)
        any_prefill = any(x["prefill"] for x in out_legs)
        level = "full" if (all_open and all_prefill) else "partial" if any_prefill else "open_only" if all_open else "unsupported"
        return {
            "matrix_version": "2026-12-15.1",
            "level": level,
            "all_open": all_open,
            "all_prefill": all_prefill,
            "all_hud_verify": all_hud,
            "any_prefill": any_prefill,
            "legs": out_legs,
        }


def _all_keys_recursive(obj) -> set[str]:
    found: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            found.add(str(k).lower())
            found |= _all_keys_recursive(v)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            found |= _all_keys_recursive(item)
    return found


class TestThreeTierFeasibility(unittest.TestCase):
    def test_fully_realizable_prematch_opportunity(self):
        clock = _Clock(1_700_000_100.0)
        row = _make_row(clock, book_a="NikeSK", book_b="FortunaSK")
        reval = _make_reval(row, confirmed_at=clock.t - 5.0)
        support = _MockSupportMatrix({
            "FortunaSK": {"open": True, "prefill": True, "verify": True, "hud_verify": True},
            "NikeSK": {"open": True, "prefill": True, "verify": True, "hud_verify": True},
        })
        lane = _lane_stub(clock, row, reval)
        v = lane.view(True, support_module=support)[0]

        self.assertTrue(v["realizable"])
        self.assertEqual(v["group_key"], group_key(row))
        feas = v["feasibility"]
        self.assertTrue(feas["realizable"])
        self.assertEqual(feas["tier_summary"], "realizable")
        self.assertIsNone(feas["blocking_tier"])
        self.assertEqual(feas["blockers"], [])

        # Tier 1: math
        self.assertTrue(feas["math"]["valid"])
        self.assertEqual(feas["math"]["status"], "valid")
        self.assertTrue(feas["math"]["odds_valid"])
        self.assertLess(feas["math"]["implied_sum"], 1.0)
        self.assertTrue(feas["math"]["coverage_verified"])

        # Tier 2: verification
        ver = feas["verification"]
        self.assertTrue(ver["valid"])
        self.assertEqual(ver["status"], "verified")
        self.assertTrue(ver["identity_verified"])
        self.assertTrue(ver["settlement_compatible"])
        self.assertTrue(ver["quotes_confirmed"])
        self.assertEqual(ver["policy_max_age_sec"], 30.0)
        self.assertEqual(ver["candidate_ttl_sec"], 300.0)
        self.assertEqual(ver["fresh_enough_sec"], 15.0)
        self.assertAlmostEqual(ver["remaining_sec"], 25.0, places=2)

        # Tier 3: technical
        tech = feas["technical"]
        self.assertTrue(tech["valid"])
        self.assertEqual(tech["status"], "realizable")
        self.assertTrue(tech["distinct_bookmakers"])
        self.assertTrue(tech["distinct_families"])
        self.assertTrue(tech["all_legs_openable"])
        self.assertTrue(tech["all_legs_prefillable"])
        self.assertEqual(tech["support_level"], "full")
        self.assertEqual(tech["support_summary"]["level"], "full")
        self.assertEqual(tech["support_summary"]["matrix_version"], "2026-12-15.1")
        self.assertEqual(tech["support_matrix_version"], "2026-12-15.1")
        # Storno order: FortunaSK (rank 1, 10 min) MUST come before NikeSK (rank 2, 5 min)
        storno = tech["storno_order"]
        self.assertEqual([s["bookmaker"] for s in storno], ["FortunaSK", "NikeSK"])
        self.assertEqual([s["order"] for s in storno], [1, 2])
        self.assertEqual(storno[0]["storno_minutes"], 10)
        self.assertEqual(storno[1]["storno_minutes"], 5)

        # Hard invariant: zero BetTracker balances anywhere in payload
        keys = _all_keys_recursive(v)
        for forbidden in ("balance", "balances", "bankroll", "wallet", "free_balance", "bettracker_balance"):
            self.assertNotIn(forbidden, keys)

    def test_math_tier_independent_of_verification_and_technical(self):
        clock = _Clock(1_700_000_100.0)
        # Mathematically invalid (odds imply > 100%, negative profit)
        bad_row = _make_row(clock, price_a=1.80, price_b=1.80, profit=-10.0)
        reval = _make_reval(bad_row, status="detected", confirmed_at=clock.t)
        v = _lane_stub(clock, bad_row, reval).view(True)[0]
        self.assertFalse(v["realizable"])
        self.assertFalse(v["feasibility"]["math"]["valid"])
        self.assertEqual(v["feasibility"]["blocking_tier"], "math")
        self.assertIn("implied_sum_not_profitable", v["feasibility"]["math"]["blockers"])

        # Mathematically valid, but verification blocked (detected, not confirmed)
        unconf_row = _make_row(clock)
        reval_det = _make_reval(unconf_row, status="detected", confirmed_at=clock.t)
        v2 = _lane_stub(clock, unconf_row, reval_det).view(True)[0]
        self.assertTrue(v2["feasibility"]["math"]["valid"])
        self.assertFalse(v2["feasibility"]["verification"]["valid"])
        self.assertIn("quotes_unconfirmed", v2["feasibility"]["verification"]["blockers"])
        self.assertTrue(v2["feasibility"]["technical"]["valid"])
        self.assertFalse(v2["realizable"])
        self.assertEqual(v2["feasibility"]["blocking_tier"], "verification")

        # Incompatible settlement
        incomp = _make_row(clock, settlement="incompatible", settlement_status="incompatible")
        v3 = _lane_stub(clock, incomp, _make_reval(incomp, confirmed_at=clock.t)).view(True)[0]
        self.assertTrue(v3["feasibility"]["math"]["valid"])
        self.assertFalse(v3["feasibility"]["verification"]["valid"])
        self.assertEqual(v3["feasibility"]["verification"]["status"], "incompatible")
        self.assertIn("settlement_incompatible", v3["feasibility"]["verification"]["blockers"])
        self.assertFalse(v3["realizable"])

    def test_strict_prematch_ttl_30s_15s_and_high_roi_never_loosened(self):
        clock = _Clock(1_700_000_100.0)
        # Normal ROI (<10%): 30s policy max age
        row = _make_row(clock, profit=4.5)
        reval_ok = _make_reval(row, confirmed_at=clock.t - 29.0)
        v_ok = _lane_stub(clock, row, reval_ok).view(True)[0]
        self.assertTrue(v_ok["feasibility"]["verification"]["valid"])
        self.assertAlmostEqual(v_ok["actionable_window"]["remaining_confirmation_sec"], 1.0, places=2)
        self.assertFalse(v_ok["actionable_window"]["ttl_extended"])

        reval_stale = _make_reval(row, confirmed_at=clock.t - 31.0)
        v_stale = _lane_stub(clock, row, reval_stale).view(True)[0]
        self.assertFalse(v_stale["actionable"])
        self.assertFalse(v_stale["feasibility"]["verification"]["valid"])
        self.assertEqual(v_stale["feasibility"]["verification"]["freshness_status"], "stale")
        self.assertFalse(v_stale["realizable"])

        # ROI >= 10%: stricter 15s limit
        row_12 = _make_row(clock, price_a=2.30, price_b=2.20, profit=12.0)
        v_12_ok = _lane_stub(clock, row_12, _make_reval(row_12, confirmed_at=clock.t - 14.0, profit=12.0)).view(True)[0]
        self.assertTrue(v_12_ok["feasibility"]["verification"]["valid"])
        self.assertEqual(v_12_ok["feasibility"]["verification"]["policy_max_age_sec"], 15.0)
        self.assertTrue(v_12_ok["feasibility"]["verification"]["high_roi_strict_freshness"])
        self.assertFalse(v_12_ok["feasibility"]["verification"]["requires_high_roi_reconfirm"])

        v_12_stale = _lane_stub(clock, row_12, _make_reval(row_12, confirmed_at=clock.t - 16.0, profit=12.0)).view(True)[0]
        self.assertFalse(v_12_stale["feasibility"]["verification"]["valid"])
        self.assertFalse(v_12_stale["realizable"])

        # ROI >= 20%: requires_high_roi_reconfirm True + 15s cap
        row_22 = _make_row(clock, price_a=2.50, price_b=2.50, profit=22.0, high_roi_review=True)
        v_22 = _lane_stub(clock, row_22, _make_reval(row_22, confirmed_at=clock.t - 5.0, profit=22.0)).view(True)[0]
        self.assertEqual(v_22["feasibility"]["verification"]["policy_max_age_sec"], 15.0)
        self.assertTrue(v_22["feasibility"]["verification"]["requires_high_roi_reconfirm"])

    def test_technical_tier_blockers_and_partial_support_warnings(self):
        clock = _Clock(1_700_000_100.0)
        # Same bookmaker -> technical blocker
        same_bk = _make_row(clock, book_a="FortunaSK", book_b="FortunaSK")
        v_same = _lane_stub(clock, same_bk, _make_reval(same_bk, confirmed_at=clock.t)).view(True)[0]
        self.assertFalse(v_same["feasibility"]["technical"]["valid"])
        self.assertIn("same_bookmaker", v_same["feasibility"]["technical"]["blockers"])
        self.assertFalse(v_same["realizable"])

        # Same family -> technical blocker
        same_fam = _make_row(clock, book_a="FortunaSK", book_b="NikeSK", family_a="F1", family_b="F1")
        v_fam = _lane_stub(clock, same_fam, _make_reval(same_fam, confirmed_at=clock.t)).view(True)[0]
        self.assertFalse(v_fam["feasibility"]["technical"]["valid"])
        self.assertIn("same_family", v_fam["feasibility"]["technical"]["blockers"])

        # Stake jurisdiction restricted -> technical blocker + last in storno order
        stake_row = _make_row(clock, book_a="Stake", book_b="FortunaSK")
        v_stake = _lane_stub(clock, stake_row, _make_reval(stake_row, confirmed_at=clock.t)).view(True)[0]
        self.assertFalse(v_stake["feasibility"]["technical"]["valid"])
        self.assertIn("jurisdiction_blocked", v_stake["feasibility"]["technical"]["blockers"])
        storno = v_stake["feasibility"]["technical"]["storno_order"]
        self.assertEqual([s["bookmaker"] for s in storno], ["FortunaSK", "Stake"])
        self.assertTrue(storno[1]["jurisdiction_blocked"])

        # Partial prefill (FortunaSK prefill + Synottip open_only) -> STILL realizable, with honest warnings!
        syn_row = _make_row(clock, book_a="Synottip", book_b="FortunaSK", market="totals_2.5")
        support_partial = _MockSupportMatrix({
            "FortunaSK": {"open": True, "prefill": True, "verify": True, "hud_verify": True},
            "Synottip": {"open": True, "prefill": False, "verify": False, "hud_verify": False},
        })
        v_part = _lane_stub(clock, syn_row, _make_reval(syn_row, confirmed_at=clock.t)).view(
            True, support_module=support_partial
        )[0]
        self.assertTrue(v_part["realizable"])
        self.assertTrue(v_part["feasibility"]["technical"]["valid"])
        self.assertEqual(v_part["feasibility"]["technical"]["support_level"], "partial")
        self.assertEqual(v_part["feasibility"]["technical"]["support_summary"]["level"], "partial")
        self.assertIn("partial_prefill_support", v_part["feasibility"]["technical"]["warnings"])
        self.assertIn("no_online_storno", v_part["feasibility"]["technical"]["warnings"])
        self.assertEqual([s["bookmaker"] for s in v_part["feasibility"]["technical"]["storno_order"]],
                         ["FortunaSK", "Synottip"])

        # Unknown unopenable bookmaker -> technical blocker
        unk_row = _make_row(clock, book_a="FortunaSK", book_b="UnknownBook")
        v_unk = _lane_stub(clock, unk_row, _make_reval(unk_row, confirmed_at=clock.t)).view(
            True, support_module=support_partial
        )[0]
        self.assertFalse(v_unk["feasibility"]["technical"]["valid"])
        self.assertIn("leg_not_openable", v_unk["feasibility"]["technical"]["blockers"])
        self.assertFalse(v_unk["realizable"])

        # LIVE opportunity -> technical blocker
        live_row = _make_row(clock, live=True)
        v_live = _lane_stub(clock, live_row, None).view(True)[0]
        self.assertFalse(v_live["feasibility"]["technical"]["valid"])
        self.assertIn("not_prematch", v_live["feasibility"]["technical"]["blockers"])
        self.assertFalse(v_live["realizable"])


class TestActionableWindowAndPrepLifecycle(unittest.TestCase):
    def test_prep_lifecycle_samples_threshold_and_attempt_exclusion(self):
        clock = _Clock(1_700_000_000.0)
        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, "hist.sqlite3")
            hist = ArbHistory(db, clock=clock)
            try:
                # 0 samples -> insufficient_samples=True, median=None
                st0 = hist.prep_time_stats()
                self.assertEqual(st0["sample_count"], 0)
                self.assertEqual(st0["min_samples_required"], MIN_PREP_SAMPLES)
                self.assertTrue(st0["insufficient_samples"])
                self.assertIsNone(st0["median_prep_sec"])
                self.assertEqual(st0["label_sk"], "Nedostatok meraní")

                # Write an episode so lifecycle timestamps link to it
                row = _make_row(clock, key="ver:k1", first_seen=clock.t, last_seen=clock.t)
                hist.write([("A", "run1", row, {})])
                # Confirm at t+5
                clock.t += 5.0
                row_conf = dict(row, last_seen=clock.t, revalidation=_make_reval(row, confirmed_at=clock.t))
                hist.write([("A", "run1", row_conf, {})])

                # /attempt sources MUST BE REJECTED and NEVER counted
                for bad_src in ("attempt", "/attempt", "prefill_attempt", "prefill", "Attempt"):
                    with self.assertRaises(ValueError):
                        hist.record_prep_start(key="ver:k1", episode_since=row["active_since"], source=bad_src)
                    with self.assertRaises(ValueError):
                        hist.record_prep_finish(
                            key="ver:k1", episode_since=row["active_since"],
                            status="prepared", verified_prep=True, source=bad_src, duration_ms=9000,
                        )
                self.assertEqual(hist.prep_time_stats()["sample_count"], 0)

                # Non-prepared statuses (aborted, expired, odds_changed, raw accepted) MUST NOT count
                for non_prep in ("aborted", "expired", "odds_changed", "cancelled", "accepted"):
                    p = hist.record_prep_start(
                        key="ver:k1", episode_since=row["active_since"],
                        books=["FortunaSK", "NikeSK"], sport="soccer", market_family="1X2/Moneyline",
                    )
                    clock.t += 7.0
                    fin = hist.record_prep_finish(
                        prep_id=p["prep_id"], status=non_prep, verified_prep=True, source="prep_panel",
                    )
                    self.assertFalse(fin["counted_as_sample"], f"{non_prep} must not count as prep sample")
                self.assertEqual(hist.prep_time_stats()["sample_count"], 0)

                # prepared with verified_prep=False MUST NOT count
                p_unv = hist.record_prep_start(key="ver:k1", episode_since=row["active_since"])
                clock.t += 8.0
                fin_unv = hist.record_prep_finish(prep_id=p_unv["prep_id"], status="prepared", verified_prep=False)
                self.assertFalse(fin_unv["counted_as_sample"])
                self.assertEqual(hist.prep_time_stats()["sample_count"], 0)

                # Record 4 verified prep samples -> STILL insufficient (< 5), median MUST be None
                durations = [8.0, 10.0, 12.0, 15.0]
                first_verified_pid = None
                for i, dur in enumerate(durations):
                    ps = hist.record_prep_start(
                        key="ver:k1", episode_since=row["active_since"],
                        books=["FortunaSK", "NikeSK"], sport="soccer", market_family="1X2/Moneyline",
                    )
                    if i == 0:
                        first_verified_pid = ps["prep_id"]
                        # Idempotent start retry keeps original started_at
                        ps_dup = hist.record_prep_start(key="ver:k1", prep_id=first_verified_pid)
                        self.assertEqual(ps_dup["prep_started_at"], ps["prep_started_at"])
                    clock.t += dur
                    pf = hist.record_prep_finish(
                        prep_id=ps["prep_id"], status="prepared", verified_prep=True, source="prep_panel",
                    )
                    self.assertTrue(pf["counted_as_sample"])
                    self.assertAlmostEqual(pf["prep_duration_sec"], dur, places=2)

                st4 = hist.prep_time_stats()
                self.assertEqual(st4["sample_count"], 4)
                self.assertTrue(st4["insufficient_samples"])
                self.assertIsNone(st4["median_prep_sec"])
                self.assertEqual(st4["label_sk"], "Nedostatok meraní")

                # Duplicate finish on already-prepared session MUST NOT double-count
                dup_fin = hist.record_prep_finish(
                    prep_id=first_verified_pid, status="prepared", verified_prep=True, source="prep_panel",
                )
                self.assertFalse(dup_fin["counted_as_sample"])
                self.assertEqual(hist.prep_time_stats()["sample_count"], 4)

                # Transitioning prepared -> accepted records accepted_at without double-counting or erasing prep sample
                clock.t += 3.0
                acc_fin = hist.record_prep_finish(
                    prep_id=first_verified_pid, status="accepted", verified_prep=True, source="prep_panel",
                )
                self.assertFalse(acc_fin["counted_as_sample"])
                self.assertIsNotNone(acc_fin["accepted_at"])
                self.assertAlmostEqual(acc_fin["prep_duration_sec"], 8.0, places=2)
                self.assertEqual(hist.prep_time_stats()["sample_count"], 4)

                # 5th verified prep sample -> threshold met! Real median of [8, 10, 12, 15, 20] = 12.0
                p5 = hist.record_prep_start(
                    key="ver:k1", episode_since=row["active_since"],
                    books=["FortunaSK", "NikeSK"], sport="soccer", market_family="1X2/Moneyline",
                )
                clock.t += 20.0
                pf5 = hist.record_prep_finish(
                    prep_id=p5["prep_id"], status="prepared", verified_prep=True, source="prep_panel",
                )
                self.assertTrue(pf5["counted_as_sample"])

                st5 = hist.prep_time_stats()
                self.assertEqual(st5["sample_count"], 5)
                self.assertFalse(st5["insufficient_samples"])
                self.assertEqual(st5["median_prep_sec"], 12.0)
                self.assertEqual(st5["min_prep_sec"], 8.0)
                self.assertEqual(st5["max_prep_sec"], 20.0)
                self.assertEqual(st5["p75_prep_sec"], 15.0)
                self.assertIn("12.0", st5["label_sk"])

                # Filtered stats for bookmaker with 0 samples still mark insufficient_samples
                st_other = hist.prep_time_stats(bookmaker="Tipos")
                self.assertTrue(st_other["insufficient_samples"])
                self.assertIsNone(st_other["median_prep_sec"])

                # Close episode and verify full persisted lifecycle timestamps on episode detail
                clock.t += 4.0
                row_end = dict(row_conf, state="invalid", invalid_at=clock.t, last_seen=clock.t,
                               end_cause="price_changed", end_kind="ended", reason="kurz sa zmenil")
                hist.write([("A", "run1", row_end, {})])
                ep_page = hist.episodes(lane="A", compact=False)
                ep = ep_page["rows"][0]["episodes"][0]
                lc = ep["lifecycle"]
                self.assertIsNotNone(lc["detected_at"])
                self.assertIsNotNone(lc["verified_at"])
                self.assertIsNotNone(lc["confirmed_at"])
                self.assertIsNotNone(lc["prep_started_at"])
                self.assertIsNotNone(lc["prep_finished_at"])
                self.assertIsNotNone(lc["ended_at"])
                self.assertEqual(lc["end_cause"], "price_changed")
                self.assertTrue(lc["was_verified"])
                self.assertGreater(lc["valid_verification_sec"], 0.0)
                self.assertLessEqual(lc["valid_verification_sec"], 30.0)  # strictly capped at 30s TTL!

                # Active arb actionable_window uses real median_prep_sec WITHOUT extending TTL
                row_live = _make_row(clock, key="ver:k2", first_seen=clock.t - 30.0, last_seen=clock.t)
                reval_live = _make_reval(row_live, confirmed_at=clock.t - 20.0)  # 10s left < 12s median
                v = _lane_stub(clock, row_live, reval_live, history=hist).view(True)[0]
                aw = v["actionable_window"]
                self.assertFalse(aw["insufficient_samples"])
                self.assertEqual(aw["sample_count"], 5)
                self.assertEqual(aw["median_prep_sec"], 12.0)
                self.assertAlmostEqual(aw["remaining_confirmation_sec"], 10.0, places=2)
                self.assertAlmostEqual(aw["window_vs_prep_margin_sec"], -2.0, places=2)
                self.assertFalse(aw["likely_enough_time"])
                self.assertFalse(aw["ttl_extended"])
                # Advance 11s -> confirmation expired at 31s; TTL MUST NOT be extended by prep time!
                clock.t += 11.0
                v_exp = _lane_stub(clock, row_live, reval_live, history=hist).view(True)[0]
                self.assertFalse(v_exp["actionable"])
                self.assertIsNone(v_exp["actionable_until"])
                self.assertFalse(v_exp["realizable"])
            finally:
                hist.close()


class TestSmartReturnTracking(unittest.TestCase):
    def test_returning_opportunity_metrics_and_history_preservation(self):
        clock = _Clock(1_700_000_000.0)
        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, "hist.sqlite3")
            hist = ArbHistory(db, clock=clock)
            hist_scanner = ArbHistory(db, clock=clock, producer="scanner")
            try:
                base_t = clock.t
                # Create 7 closed episodes + 1 active episode (8 total occurrences -> return_count = 7)
                causes = [
                    ("price_changed", "ended", True, 3.1, 12.0),     # confirmed 12s
                    ("quote_stale", "expired", True, 4.2, 45.0),     # confirmed, lasts 45s -> capped at 30.0s!
                    ("price_changed", "ended", False, 2.5, 10.0),    # never confirmed -> 0s
                    ("price_changed", "ended", True, 3.8, 18.0),     # confirmed 18s
                    ("quote_stale", "expired", False, 2.9, 20.0),    # never confirmed -> 0s
                    ("price_changed", "ended", True, 11.5, 40.0),    # ROI>=10% -> capped at 15.0s!
                    ("market_suspended", "ended", True, 3.4, 5.0),   # confirmed 5s
                ]
                gk = None
                for idx, (cause, kind, confirmed, roi, dur) in enumerate(causes):
                    t0 = base_t + idx * 120.0
                    clock.t = t0
                    r0 = _make_row(clock, key="ver:ret", profit=roi, first_seen=t0, last_seen=t0)
                    gk = group_key(r0)
                    hist.write([("A", "run1", r0, {})])
                    if confirmed:
                        clock.t = t0 + 2.0
                        rc = dict(r0, last_seen=t0 + 2.0,
                                  revalidation=_make_reval(r0, confirmed_at=t0 + 2.0, profit=roi))
                        hist.write([("A", "run1", rc, {})])
                    t_end = t0 + 2.0 + dur
                    clock.t = t_end
                    rend = dict(r0, state="invalid", invalid_at=t_end, last_seen=t_end,
                                end_cause=cause, end_kind=kind, reason=cause)
                    hist.write([("A", "run1", rend, {})])

                # Also write a Scanner episode for the SAME group_key -> must NOT inflate Inspector Lane A count!
                t_scan = base_t + 900.0
                clock.t = t_scan
                r_scan = _make_row(clock, key="scan:ret", profit=2.0, first_seen=t_scan, last_seen=t_scan)
                hist_scanner.write([("scanner", "run_s", r_scan, {})])

                # 8th occurrence (active now, return_count = 7)
                t_now = base_t + 1000.0
                clock.t = t_now
                r_active = _make_row(clock, key="ver:ret", profit=3.6, first_seen=t_now - 5.0, last_seen=t_now)
                hist.write([("A", "run1", r_active, {})])

                # Check active arb payload enrichment via Lane.view()
                reval_act = _make_reval(r_active, confirmed_at=t_now - 4.0, profit=3.6)
                v = _lane_stub(clock, r_active, reval_act, history=hist).view(True)[0]
                ri = v["return_info"]
                self.assertEqual(ri["group_key"], gk)
                self.assertTrue(ri["is_returning"])
                self.assertEqual(ri["occurrence_count"], 8)
                self.assertEqual(ri["return_count"], 7)
                self.assertEqual(ri["first_seen_at"], base_t)
                self.assertEqual(ri["last_seen_at"], t_now)
                self.assertEqual(ri["first_seen_ago_sec"], 1000.0)
                self.assertEqual(ri["peak_roi_pct"], 11.5)
                # 5 closed verified episodes + 1 currently confirmed active episode = 6
                self.assertEqual(ri["verified_occurrence_count"], 6)
                # Valid verification sec: 12 + 30 (capped) + 0 + 18 + 0 + 15 (ROI>=10% capped) + 5 + 4 (live) = 84.0
                self.assertAlmostEqual(ri["total_valid_verification_sec"], 84.0, places=2)
                self.assertEqual(ri["dominant_end_cause"], "price_changed")
                self.assertEqual(ri["dominant_end_cause_count"], 4)
                self.assertEqual(ri["end_causes"]["price_changed"], 4)
                self.assertEqual(ri["end_causes"]["quote_stale"], 2)
                self.assertEqual(ri["end_causes"]["market_suspended"], 1)

                # Check compact and non-compact history endpoints carry return_info + preserve all history
                compact_res = hist.episodes(producer="inspector", lane="A", compact=True)
                g_compact = compact_res["rows"][0]
                self.assertEqual(g_compact["return_count"], 7)
                self.assertTrue(g_compact["is_returning"])
                self.assertEqual(g_compact["peak_roi_pct"], 11.5)
                self.assertEqual(g_compact["dominant_end_cause"], "price_changed")
                self.assertEqual(g_compact["dominant_end_cause_count"], 4)
                self.assertEqual(g_compact["return_info"]["occurrence_count"], 8)
                self.assertEqual(g_compact["return_info"]["verified_occurrence_count"], 5)
                self.assertAlmostEqual(g_compact["return_info"]["total_valid_verification_sec"], 80.0, places=2)

                full_res = hist.episodes(producer="inspector", lane="A", compact=False)
                g_full = full_res["rows"][0]
                self.assertEqual(g_full["return_info"]["return_count"], 7)
                self.assertEqual(g_full["episodes_total"], 8)

                gep = hist.group_episodes(gk, producer="inspector", lane="A")
                self.assertEqual(gep["total"], 8)
                self.assertEqual(gep["return_info"]["return_count"], 7)

                # prune() MUST NEVER delete group_key history
                hist.prune(force=True)
                self.assertEqual(hist.group_episodes(gk, producer="inspector", lane="A")["total"], 8)
            finally:
                hist_scanner.close()
                hist.close()

    def test_fresh_opportunity_is_not_returning(self):
        clock = _Clock(1_700_000_000.0)
        row = _make_row(clock, key="ver:fresh")
        v = _lane_stub(clock, row, _make_reval(row, confirmed_at=clock.t)).view(True)[0]
        ri = v["return_info"]
        self.assertFalse(ri["is_returning"])
        self.assertEqual(ri["occurrence_count"], 1)
        self.assertEqual(ri["return_count"], 0)
        self.assertIsNone(ri["dominant_end_cause"])
        self.assertEqual(ri["dominant_end_cause_count"], 0)

    def test_legacy_db_migrates_lifecycle_columns_non_destructively(self):
        clock = _Clock(1_700_000_000.0)
        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, "legacy.sqlite3")
            # Build a DB with pre-feature schema and backfill_v1/v2 already marked
            hist = ArbHistory(db, clock=clock)
            row = _make_row(clock, key="ver:old", first_seen=clock.t, last_seen=clock.t)
            hist.write([("A", "run1", row, {})])
            clock.t += 4.0
            rc = dict(row, last_seen=clock.t, revalidation=_make_reval(row, confirmed_at=clock.t))
            hist.write([("A", "run1", rc, {})])
            clock.t += 10.0
            rend = dict(rc, state="invalid", invalid_at=clock.t, last_seen=clock.t,
                        end_cause="quote_stale", end_kind="expired", reason="stale")
            hist.write([("A", "run1", rend, {})])
            hist.close()

            # Simulate legacy state: clear lifecycle columns and marker
            con = sqlite3.connect(db)
            con.execute(
                "UPDATE episodes SET detected_at=NULL, verified_at=NULL, confirmed_at=NULL,"
                " was_verified=0, valid_verification_sec=0.0"
            )
            con.execute("DELETE FROM history_meta WHERE key = 'backfill_lifecycle_v1'")
            con.commit()
            con.close()

            # Reopen -> additive backfill restores lifecycle & verification without deleting rows
            hist2 = ArbHistory(db, clock=clock)
            try:
                res = hist2.episodes(lane="A", compact=False)
                self.assertEqual(len(res["rows"]), 1)
                ep = res["rows"][0]["episodes"][0]
                self.assertIsNotNone(ep["lifecycle"]["detected_at"])
                self.assertIsNotNone(ep["lifecycle"]["confirmed_at"])
                self.assertTrue(ep["lifecycle"]["was_verified"])
                self.assertAlmostEqual(ep["lifecycle"]["valid_verification_sec"], 10.0, places=2)
                self.assertEqual(res["rows"][0]["return_info"]["verified_occurrence_count"], 1)
            finally:
                hist2.close()

    def test_unpersisted_active_episode_merges_without_double_count(self):
        clock = _Clock(1_700_000_000.0)
        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, "hist.sqlite3")
            hist = ArbHistory(db, clock=clock)
            try:
                # 1 closed episode in DB
                r1 = _make_row(clock, key="ver:lag", profit=3.0, first_seen=clock.t, last_seen=clock.t)
                hist.write([("A", "run1", r1, {})])
                clock.t += 15.0
                r1_end = dict(r1, state="invalid", invalid_at=clock.t, last_seen=clock.t,
                              end_cause="quote_stale", end_kind="expired", reason="stale")
                hist.write([("A", "run1", r1_end, {})])

                # 2nd episode in memory ONLY (not yet flushed to SQLite)
                clock.t += 60.0
                r2 = _make_row(clock, key="ver:lag", profit=5.2, first_seen=clock.t - 5.0, last_seen=clock.t)
                reval2 = _make_reval(r2, confirmed_at=clock.t - 3.0, profit=5.2)
                v_unflushed = _lane_stub(clock, r2, reval2, history=hist).view(True)[0]
                self.assertEqual(v_unflushed["return_info"]["occurrence_count"], 2)
                self.assertEqual(v_unflushed["return_info"]["return_count"], 1)
                self.assertTrue(v_unflushed["return_info"]["is_returning"])
                self.assertEqual(v_unflushed["return_info"]["peak_roi_pct"], 5.2)
                self.assertEqual(v_unflushed["return_info"]["dominant_end_cause"], "quote_stale")

                # Now flush 2nd episode to SQLite -> occurrence_count MUST STAY 2 (no double-counting!)
                hist.write([("A", "run1", r2, {})])
                v_flushed = _lane_stub(clock, r2, reval2, history=hist).view(True)[0]
                self.assertEqual(v_flushed["return_info"]["occurrence_count"], 2)
                self.assertEqual(v_flushed["return_info"]["return_count"], 1)
            finally:
                hist.close()

    def test_overlapping_reconfirmations_merge_cleanly(self):
        clock = _Clock(1_700_000_000.0)
        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, "hist.sqlite3")
            hist = ArbHistory(db, clock=clock)
            try:
                t0 = clock.t
                r0 = _make_row(clock, key="ver:overlap", profit=4.0, first_seen=t0, last_seen=t0)
                hist.write([("A", "run1", r0, {})])
                # Confirm 1 at t0 + 5 (valid [t0+5, t0+35])
                clock.t = t0 + 5.0
                r1 = dict(r0, last_seen=t0 + 5.0, revalidation=_make_reval(r0, confirmed_at=t0 + 5.0, profit=4.0))
                hist.write([("A", "run1", r1, {})])
                # Confirm 2 at t0 + 25 (valid [t0+25, t0+55]) -> union [t0+5, t0+45] when ended at t0+45 => 40.0s
                clock.t = t0 + 25.0
                r2 = dict(r0, last_seen=t0 + 25.0, revalidation=_make_reval(r0, confirmed_at=t0 + 25.0, profit=4.0))
                hist.write([("A", "run1", r2, {})])
                clock.t = t0 + 45.0
                rend = dict(r2, state="invalid", invalid_at=t0 + 45.0, last_seen=t0 + 45.0,
                            end_cause="price_changed", end_kind="ended", reason="moved")
                hist.write([("A", "run1", rend, {})])
                ep = hist.episodes(lane="A", compact=False)["rows"][0]["episodes"][0]
                self.assertTrue(ep["lifecycle"]["was_verified"])
                self.assertAlmostEqual(ep["lifecycle"]["valid_verification_sec"], 40.0, places=2)
            finally:
                hist.close()


class TestPrepEdgeCasesAndStateIntegration(unittest.TestCase):
    def test_prep_validation_edge_cases_and_storno_ordering(self):
        clock = _Clock(1_700_000_000.0)
        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, "hist.sqlite3")
            hist = ArbHistory(db, clock=clock)
            try:
                # Reject empty identity
                with self.assertRaises(ValueError):
                    hist.record_prep_start(key="", group_key="")
                # Reject invalid status
                with self.assertRaises(ValueError):
                    hist.record_prep_finish(key="ver:x", status="auto_bet", verified_prep=True)
                # Reject non-bool verified_prep
                with self.assertRaises(ValueError):
                    hist.record_prep_finish(key="ver:x", status="prepared", verified_prep="yes")  # type: ignore[arg-type]
                # Reject negative / bool duration_ms
                with self.assertRaises(ValueError):
                    hist.record_prep_finish(key="ver:x", status="prepared", verified_prep=True, duration_ms=-10)
                with self.assertRaises(ValueError):
                    hist.record_prep_finish(key="ver:x", status="prepared", verified_prep=True, duration_ms=True)  # type: ignore[arg-type]
                # Reject finished_at < started_at
                ps = hist.record_prep_start(key="ver:x", started_at=clock.t)
                with self.assertRaises(ValueError):
                    hist.record_prep_finish(prep_id=ps["prep_id"], status="prepared", verified_prep=True,
                                            finished_at=clock.t - 5.0)
                # One-shot finish without duration_ms MUST NOT invent a sample
                pf_nodur = hist.record_prep_finish(key="ver:nodur", status="prepared", verified_prep=True)
                self.assertFalse(pf_nodur["counted_as_sample"])
                self.assertIsNone(pf_nodur["prep_duration_sec"])
                # One-shot finish WITH explicit positive duration_ms counts as 1 sample
                pf_dur = hist.record_prep_finish(
                    key="ver:dur", status="prepared", verified_prep=True, duration_ms=9500,
                )
                self.assertTrue(pf_dur["counted_as_sample"])
                self.assertAlmostEqual(pf_dur["prep_duration_sec"], 9.5, places=2)
                self.assertEqual(hist.prep_time_stats()["sample_count"], 1)

                # Finish WITHOUT prep_id matches latest in_progress session for same (key, episode_since)
                p_nopid = hist.record_prep_start(key="ver:match", episode_since=clock.t - 50.0, started_at=clock.t)
                clock.t += 11.25
                pf_nopid = hist.record_prep_finish(
                    key="ver:match", episode_since=p_nopid["episode_since"],
                    status="prepared", verified_prep=True,
                )
                self.assertEqual(pf_nopid["prep_id"], p_nopid["prep_id"])
                self.assertTrue(pf_nopid["counted_as_sample"])
                self.assertAlmostEqual(pf_nopid["prep_duration_sec"], 11.25, places=2)
                self.assertEqual(hist.prep_time_stats()["sample_count"], 2)
            finally:
                hist.close()

        # Verify canonical storno ordering across all 6 bookmakers
        all_legs = [
            {"bookmaker": bk, "outcome": "o", "price": 2.1}
            for bk in ("Stake", "Synottip", "TipsportSK", "Tipos", "NikeSK", "FortunaSK")
        ]
        ordered = recommend_storno_order(all_legs)
        self.assertEqual(
            [s["bookmaker"] for s in ordered],
            ["FortunaSK", "NikeSK", "Tipos", "TipsportSK", "Synottip", "Stake"],
        )
        self.assertEqual([s["order"] for s in ordered], [1, 2, 3, 4, 5, 6])

    def test_arbsearch_state_exposes_feasibility_summary_and_prep_stats(self):
        from .hub import Hub
        clock = _Clock(1_700_000_200.0)
        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, "hist.sqlite3")
            hist = ArbHistory(db, clock=clock)
            hub = Hub([], {}, clock=clock)
            search = ArbSearch(hub, clock=clock, history=hist)
            try:
                search.running = True
                r_good = _make_row(clock, key="ver:good", book_a="FortunaSK", book_b="NikeSK",
                                   first_seen=clock.t - 20.0, last_seen=clock.t)
                r_bad = _make_row(clock, key="ver:bad", book_a="FortunaSK", book_b="Stake",
                                  first_seen=clock.t - 20.0, last_seen=clock.t)
                search.lanes["A"].opps = {"ver:good": r_good, "ver:bad": r_bad}
                rv_map = {
                    "ver:good": _make_reval(r_good, confirmed_at=clock.t - 5.0),
                    "ver:bad": _make_reval(r_bad, confirmed_at=clock.t - 5.0),
                }
                search.revalidator.state_for = lambda k: rv_map.get(k)
                st = search.state()

                self.assertIn("prep_stats", st)
                self.assertTrue(st["prep_stats"]["insufficient_samples"])
                self.assertIsNone(st["prep_stats"]["median_prep_sec"])
                fs = st["feasibility_summary"]
                self.assertEqual(fs["total"], 2)
                self.assertEqual(fs["realizable_count"], 1)
                self.assertEqual(fs["math_valid_count"], 2)
                self.assertEqual(fs["verification_valid_count"], 2)
                self.assertEqual(fs["technical_valid_count"], 1)

                by_key = {o["key"]: o for o in st["opportunities"]}
                self.assertTrue(by_key["ver:good"]["realizable"])
                self.assertFalse(by_key["ver:bad"]["realizable"])
                self.assertIn("jurisdiction_blocked", by_key["ver:bad"]["feasibility"]["technical"]["blockers"])

                # Zero BetTracker balance leakage across entire state() payload
                keys = _all_keys_recursive(st)
                for forbidden in ("balance", "balances", "bankroll", "wallet", "free_balance"):
                    self.assertNotIn(forbidden, keys)
            finally:
                hist.close()


def run() -> None:
    suite = unittest.defaultTestLoader.loadTestsFromModule(__import__(__name__, fromlist=["*"]))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise SystemExit(1)


if __name__ == "__main__":
    run()
