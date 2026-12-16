"""Focused unit tests for R20 Latency UX & Freshness Clarity backend contract.

Verifies:
1. Clean Slovak age formatting (`format_age_sk`) with zero raw float leaks (no 150.34).
2. Strict separation of passive catalog quote age (`passive_*`, 300 s candidate TTL)
   from post-revalidation confirmation reaction window (`confirmed_*`, 10 s / 15 s cutoffs).
3. `refreshing` (`revalidation_pending`) ignores stale `prev.legs` confirmation stamps.
4. Exact post-revalidation zones: <=10 s optimal, 10–15 s elevated, >15 s expired while
   preserving backend 30 s publishable ceiling (ROI < 10 %), 15 s ceiling (ROI >= 10 %),
   and >= 20 % high-ROI mandatory reconfirmation.
5. `estimated_window` (fresh quotes without guarantee) and `invalidated` / per-leg mixed states
   (e.g. NikeSK confirmed vs Tipos passive/failed).
6. `/freshness.js` static route registration and operator-only latency cutoff override
   in `surebet/inspector/server.py` (without leaking owner policy to non-operator callers).
"""
from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request, urlopen

from .. import execution_policy
from ..ingestion.freshness import PrematchFreshnessPolicy
from .arb import Lane
from .freshness_ux import (
    SCHEMA_VERSION,
    apply_latency_thresholds,
    build_opportunity_freshness,
    format_age_sk,
)
from .revalidator import _opp_fingerprint
from .server import FILES, make_server


class _Clock:
    def __init__(self, t: float = 1_700_000_200.0):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t


class _RevalStub:
    def __init__(self, by_key: dict, policy: PrematchFreshnessPolicy | None = None):
        self.by_key = dict(by_key)
        self.policy = policy or PrematchFreshnessPolicy()
        self._stake_round = 0.0

    def state_for(self, key: str):
        return self.by_key.get(key)

    def stats(self):
        return {}


class _SearchStub:
    def __init__(self, clock: _Clock, reval_by_key: dict, policy: PrematchFreshnessPolicy | None = None):
        self._clock = clock
        self.params = {"min_profit": 1.0, "stake": 25.0}
        self.revalidator = _RevalStub(reval_by_key, policy=policy)
        self.history = None


def _make_row(
    clock: _Clock,
    *,
    key: str = "r20:test:1x2",
    book_a: str = "NikeSK",
    book_b: str = "Tipos",
    age_a: float = 150.34,
    age_b: float = 5.0,
    price_a: float = 2.15,
    price_b: float = 2.10,
    profit: float = 6.2,
    state: str = "active",
    live: bool = False,
    settlement: str = "verified",
    settlement_status: str = "compatible",
    klass: str = "confirmed",
    identity_verified: bool = True,
    identity_provisional: bool = False,
    high_roi_review: bool = False,
) -> dict:
    now = clock.t
    return {
        "key": key,
        "live": live,
        "market": "h2h_2way",
        "label": "Víťaz zápasu",
        "identity_verified": identity_verified,
        "identity_provisional": identity_provisional,
        "identity_valid_until": (now + 600.0) if identity_verified else None,
        "settlement": settlement,
        "settlement_status": settlement_status,
        "settlement_warning": None if settlement_status == "compatible" else "Potentially incompatible",
        "klass": klass,
        "high_roi_review": high_roi_review,
        "pending_recheck": False,
        "match_confidence": {"score": 100 if identity_verified else 78, "pairs": []},
        "profit": profit,
        "best_profit": profit,
        "stake": 25.0,
        "budget": 25.0,
        "max_age": 30.0 if live else 300.0,
        "first_seen": now - 40.0,
        "active_since": now - 40.0,
        "detected_at": now - 40.0,
        "verified_at": (now - 40.0) if (identity_verified and settlement == "verified") else None,
        "confirmed_at": None,
        "last_seen": now,
        "state": state,
        "reason": None,
        "invalid_at": None if state == "active" else now - 1.0,
        "end_cause": None if state == "active" else "quote_stale",
        "event": {
            "id": "ev-r20-1",
            "sport": "tennis",
            "league": "ATP",
            "home": "Hráč A",
            "away": "Hráč B",
            "start": now + 3600.0,
            "live": live,
            "score": None,
            "clock": None,
        },
        "legs": [
            {
                "outcome": "home",
                "bookmaker": book_a,
                "family": book_a,
                "source": "prematch",
                "fixture": "fx-a",
                "market_id": "m-a",
                "selection_id": "s-a",
                "price": price_a,
                "stake": 12.0,
                "updated": now - age_a,
                "native_start": now + 3600.0,
                "deep_link": {"event_url": f"https://example.invalid/{book_a.lower()}/fx-a"},
            },
            {
                "outcome": "away",
                "bookmaker": book_b,
                "family": book_b,
                "source": "prematch",
                "fixture": "fx-b",
                "market_id": "m-b",
                "selection_id": "s-b",
                "price": price_b,
                "stake": 13.0,
                "updated": now - age_b,
                "native_start": now + 3600.0,
                "deep_link": {"event_url": f"https://example.invalid/{book_b.lower()}/fx-b"},
            },
        ],
    }


def _make_reval(
    row: dict,
    *,
    status: str = "confirmed",
    confirmed_ats: tuple[float | None, float | None] | None = None,
    leg_statuses: tuple[str, str] = ("refreshed", "refreshed"),
    completed_at: float | None = None,
    profit: float | None = None,
    guarantee_safe: bool = True,
    reason: str | None = None,
    episode_since: float | None = None,
    requested_at: float | None = None,
) -> dict:
    p = float(row["profit"] if profit is None else profit)
    cats = confirmed_ats if confirmed_ats is not None else (row["last_seen"], row["last_seen"])
    comp = completed_at if completed_at is not None else max((c for c in cats if c is not None), default=row["last_seen"])
    ep = row["active_since"] if episode_since is None else episode_since
    rlegs = []
    alegs = []
    for i, leg in enumerate(row["legs"]):
        cat = cats[i] if i < len(cats) else None
        st = leg_statuses[i] if i < len(leg_statuses) else "refreshed"
        rlegs.append({
            "bookmaker": leg["bookmaker"],
            "source": leg["source"],
            "fixture_id": leg["fixture"],
            "market_id": leg["market_id"],
            "selection_id": leg["selection_id"],
            "outcome": leg["outcome"],
            "price": leg["price"],
            "status": st,
            "confirmed_at": cat,
            "quote_age_sec": 0.0 if cat is not None else None,
            "quote_updated_at": cat,
        })
        alegs.append({
            "bookmaker": leg["bookmaker"],
            "fixture": leg["fixture"],
            "market_id": leg["market_id"],
            "selection_id": leg["selection_id"],
            "outcome": leg["outcome"],
            "price": leg["price"],
            "stake": leg["stake"],
            "payout": round(leg["stake"] * leg["price"], 2),
            "confirmed_at": cat,
            "quote_age_sec": 0.0 if cat is not None else None,
        })
    alloc = None
    if status in ("confirmed", "estimated"):
        alloc = {
            "valid": True,
            "guarantee_safe": guarantee_safe if status == "confirmed" else False,
            "profitable": p > 0,
            "meets_min_profit": p >= 1.0,
            "payout_basis": "market_outcomes",
            "total_stake": 25.0,
            "worst_payout": round(25.0 * (1.0 + p / 100.0), 2),
            "worst_profit": round(25.0 * (p / 100.0), 2),
            "profit_pct": p,
            "states": [{"state": "home", "payout": 26.5, "profit_eur": 1.5, "profit_pct": p}],
            "legs": alegs,
        }
    return {
        "opp_key": row["key"],
        "key": row["key"],
        "status": status,
        "requested_at": requested_at if requested_at is not None else comp - 0.5,
        "completed_at": comp if status not in ("detected", "refreshing") else None,
        "reason": reason or ("refreshed" if status == "confirmed" else status),
        "original_profit": row["profit"],
        "confirmed_profit": p if status == "confirmed" else None,
        "estimated_profit": p if status == "estimated" else None,
        "quotes_fresh": status in ("confirmed", "estimated"),
        "guarantee_verified": bool(status == "confirmed" and guarantee_safe),
        "episode_since": ep,
        "fingerprint": _opp_fingerprint(row),
        "legs": rlegs,
        "allocation": alloc,
    }


def _lane_view(clock: _Clock, row: dict, reval: dict | None, *, running: bool = True) -> dict:
    search = _SearchStub(clock, {row["key"]: reval} if reval is not None else {})
    lane = Lane(search, "A", {"params": {}})
    lane.opps[row["key"]] = row
    return lane.view(running)[0]


def _all_keys_recursive(obj) -> set[str]:
    found: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            found.add(str(k))
            found |= _all_keys_recursive(v)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            found |= _all_keys_recursive(item)
    return found


class FreshnessUxTests(unittest.TestCase):
    def test_format_age_sk_clean_and_never_raw_float(self):
        self.assertEqual(format_age_sk(0), "0 s")
        self.assertEqual(format_age_sk(0.4), "0 s")
        self.assertEqual(format_age_sk(0.5), "1 s")
        self.assertEqual(format_age_sk(4.2), "4 s")
        self.assertEqual(format_age_sk(10.5), "11 s")
        self.assertEqual(format_age_sk(12), "12 s")
        self.assertEqual(format_age_sk(59.4), "59 s")
        self.assertEqual(format_age_sk(59.5), "1 m")
        self.assertEqual(format_age_sk(60), "1 m")
        self.assertEqual(format_age_sk(90), "1 m 30 s")
        self.assertEqual(format_age_sk(150.34), "2 m 30 s")
        self.assertEqual(format_age_sk(3600), "1 h")
        self.assertEqual(format_age_sk(3900), "1 h 5 m")
        self.assertEqual(format_age_sk(86400), "1 d")
        self.assertEqual(format_age_sk(90000), "1 d 1 h")
        for bad in (None, -0.1, float("nan"), float("inf"), True, False, "10"):
            self.assertIsNone(format_age_sk(bad))

    def test_passive_catalog_150_34s_is_neutral_waiting_never_critical(self):
        clock = _Clock(1_700_000_200.0)
        row = _make_row(clock, age_a=150.34, age_b=5.0)
        reval = {"opp_key": row["key"], "status": "detected", "legs": []}
        v = _lane_view(clock, row, reval)

        # Top-level additive scalar mirrors
        self.assertEqual(v["freshness_phase"], "passive_catalog")
        self.assertAlmostEqual(v["passive_age_sec"], 150.3, places=1)
        self.assertIsNone(v["confirmed_age_sec"])

        # Nested freshness object
        f = v["freshness"]
        self.assertEqual(f["schema_version"], SCHEMA_VERSION)
        self.assertEqual(f["phase"], "passive_catalog")
        self.assertEqual(f["reaction_zone"], "waiting")
        self.assertEqual(f["severity"], "neutral")
        self.assertFalse(f["reaction_window_applicable"])
        self.assertFalse(f["quotes_revalidated"])
        self.assertFalse(f["guarantee_verified"])
        self.assertTrue(f["passive_within_ttl"])
        self.assertEqual(f["candidate_ttl_sec"], 300.0)
        self.assertEqual(f["publish_max_age_sec"], 30.0)
        self.assertEqual(f["fresh_enough_sec"], 15.0)
        self.assertEqual(f["passive_age_label"], "2 m 30 s")
        self.assertIsNone(f["confirmed_at"])
        self.assertIsNone(f["confirmed_age_sec"])
        self.assertIsNone(f["confirmed_age_label"])
        self.assertEqual(f["bottleneck_bookmaker"], "NikeSK")
        self.assertEqual(f["status_sk"], "Čaká na potvrdenie")
        self.assertEqual(f["badge_sk"], "Čaká na potvrdenie · vek v ponuke 2 m 30 s")
        self.assertIsNone(f["banner_sk"])

        # Never leaks raw floats, critical reaction alarm, or simulation disclaimer
        dumped = json.dumps(f, ensure_ascii=False).lower()
        self.assertNotIn("150.34", dumped)
        self.assertNotIn("kritick", dumped)
        self.assertNotIn("simuláci", dumped)

        # Per-leg backward-compatibility + additive freshness
        self.assertEqual(len(v["legs"]), 2)
        for leg in v["legs"]:
            self.assertIsNone(leg["confirmed_at"])
            self.assertIsNone(leg.get("quote_age_sec"))
            self.assertIsNone(leg.get("quote_updated_at"))
        self.assertEqual(v["legs"][0]["freshness"]["phase"], "passive_catalog")
        self.assertEqual(v["legs"][0]["freshness"]["passive_age_label"], "2 m 30 s")
        self.assertEqual(v["legs"][0]["freshness"]["badge_sk"], "NikeSK · ponuka 2 m 30 s")
        self.assertEqual(v["legs"][1]["freshness"]["passive_age_label"], "5 s")
        self.assertEqual(v["legs"][1]["freshness"]["badge_sk"], "Tipos · ponuka 5 s")

        # Match confidence 100 remains intact without triggering false freshness
        self.assertEqual(v["match_confidence"]["score"], 100)
        self.assertFalse(v["actionable"])

    def test_passive_over_300s_ttl_warns_honestly_without_reaction_alarm(self):
        clock = _Clock(1_700_000_500.0)
        row = _make_row(clock, age_a=320.0, age_b=10.0)
        v = _lane_view(clock, row, {"opp_key": row["key"], "status": "detected", "legs": []})
        f = v["freshness"]
        self.assertEqual(f["phase"], "passive_catalog")
        self.assertFalse(f["passive_within_ttl"])
        self.assertEqual(f["reaction_zone"], "waiting")
        self.assertEqual(f["severity"], "warn")
        self.assertEqual(f["badge_sk"], "Starší kurz v ponuke · 5 m 20 s")
        self.assertIn("> 5 m", f["banner_sk"])
        self.assertNotIn("simuláci", f["banner_sk"].lower())

    def test_expired_copy_never_emits_mathematically_false_inequality(self):
        clock = _Clock(1_700_000_200.0)
        # Case 1: Opportunity becomes inactive 5 s after confirmation (5 s <= 15 s hard cutoff)
        row_inact = _make_row(clock, state="invalid", age_a=20.0, age_b=10.0, profit=5.0)
        rv_5 = _make_reval(row_inact, status="confirmed", confirmed_ats=(clock.t - 5.0, clock.t - 3.0))
        v_inact = _lane_view(clock, row_inact, rv_5)
        f1 = v_inact["freshness"]
        self.assertEqual(f1["phase"], "expired")
        self.assertEqual(f1["reaction_zone"], "expired")
        self.assertEqual(f1["badge_sk"], "Potvrdenie vypršalo (5 s) — nutná nová kontrola")
        self.assertEqual(f1["banner_sk"], "Potvrdenie vypršalo (5 s) — nutná nová kontrola kurzu pred podaním.")
        self.assertNotIn("5 s > 15 s", f1["badge_sk"])
        self.assertNotIn("5 s > 15 s", f1["banner_sk"])

        # Case 2: ROI >= 10% expired at 16 s (> 15 s publish limit) while operator sets reaction_hard_sec = 25 s
        # Binding effective_hard = min(25, 15) = 15 s -> cites "16 s > 15 s", NEVER "16 s > 25 s"
        row_12 = _make_row(clock, price_a=2.30, price_b=2.20, profit=12.0, age_a=40.0, age_b=10.0)
        rv_16 = _make_reval(row_12, status="confirmed", confirmed_ats=(clock.t - 16.0, clock.t - 2.0), profit=12.0)
        v_16 = _lane_view(clock, row_12, rv_16)
        v_16_custom = apply_latency_thresholds(v_16, {"latency_warn_soft_sec": 10.0, "latency_warn_hard_sec": 25.0})
        f2 = v_16_custom["freshness"]
        self.assertEqual(f2["phase"], "expired")
        self.assertEqual(f2["reaction_zone"], "expired")
        self.assertEqual(f2["badge_sk"], "Potvrdenie vypršalo (16 s > 15 s) — nutná nová kontrola")
        self.assertEqual(f2["banner_sk"], "Potvrdenie vypršalo (16 s > 15 s) — nutná nová kontrola kurzu pred podaním.")
        self.assertNotIn("16 s > 25 s", f2["badge_sk"])
        self.assertNotIn("16 s > 25 s", f2["banner_sk"])

        # Case 3: apply_latency_thresholds on confirmed_window with confirmed_age=16 s > publish_max=15 s
        # and hard=25 s -> BOTH opp and leg MUST stay expired (opp/leg parity, binding 15 s cap)
        opp_f_raw, legs_f_raw = build_opportunity_freshness(
            raw_row=row_12,
            view_legs=row_12["legs"],
            reval=rv_16,
            now=clock.t,
            proved=True,
            est_live=False,
            actionable=True,
            actionable_until=clock.t + 5.0,
            manual_review_until=None,
            profit_pct=12.0,
        )
        synthetic_view = {
            **row_12,
            "legs": [dict(l, freshness=lf) for l, lf in zip(row_12["legs"], legs_f_raw)],
            "freshness": opp_f_raw,
        }
        v_par = apply_latency_thresholds(synthetic_view, {"latency_warn_soft_sec": 10.0, "latency_warn_hard_sec": 25.0})
        self.assertEqual(v_par["freshness"]["reaction_zone"], "expired")
        self.assertEqual(v_par["freshness"]["severity"], "critical")
        self.assertEqual(v_par["legs"][0]["freshness"]["reaction_zone"], "expired")
        self.assertEqual(v_par["freshness"]["badge_sk"], "Potvrdenie vypršalo (16 s > 15 s) — nutná nová kontrola")
        self.assertNotIn("16 s > 25 s", v_par["freshness"]["badge_sk"])

        # Case 4: Boundary ages 15.01 s and 10.2 s never emit tautological "15 s > 15 s" or "10 s (> 10 s)"
        row_b = _make_row(clock, age_a=50.0, age_b=10.0, profit=5.0)
        rv_1501 = _make_reval(row_b, status="confirmed", confirmed_ats=(clock.t - 15.01, clock.t - 2.0))
        opp_1501, _ = build_opportunity_freshness(
            raw_row=row_b,
            view_legs=row_b["legs"],
            reval=rv_1501,
            now=clock.t,
            proved=True,
            est_live=False,
            actionable=True,
            actionable_until=clock.t + 14.9,
            manual_review_until=None,
            profit_pct=5.0,
        )
        self.assertEqual(opp_1501["reaction_zone"], "expired")
        self.assertEqual(opp_1501["badge_sk"], "Potvrdenie vypršalo (> 15 s) — nutná nová kontrola")
        self.assertNotIn("15 s > 15 s", opp_1501["badge_sk"])
        self.assertNotIn("15 s > 15 s", opp_1501["banner_sk"])

        rv_102 = _make_reval(row_b, status="confirmed", confirmed_ats=(clock.t - 10.2, clock.t - 2.0))
        opp_102, _ = build_opportunity_freshness(
            raw_row=row_b,
            view_legs=row_b["legs"],
            reval=rv_102,
            now=clock.t,
            proved=True,
            est_live=False,
            actionable=True,
            actionable_until=clock.t + 19.8,
            manual_review_until=None,
            profit_pct=5.0,
        )
        self.assertEqual(opp_102["reaction_zone"], "elevated")
        self.assertNotIn("pred 10 s", opp_102["badge_sk"])
        self.assertIn("spomaľuje sa (> 10 s)", opp_102["banner_sk"])

    def test_multi_leg_fail_closed_clock_ahead_and_missing_confirmed_at(self):
        clock = _Clock(1_700_000_200.0)
        row = _make_row(clock, book_a="NikeSK", book_b="Tipos", age_a=20.0, age_b=10.0, profit=5.0)

        # Sub-case 1: Leg 0 is clock-ahead (+60 s -> confirmed_age_sec=None), Leg 1 is fresh 2 s
        rv_skew = _make_reval(row, status="confirmed", confirmed_ats=(clock.t + 60.0, clock.t - 2.0))
        opp_skew, legs_skew = build_opportunity_freshness(
            raw_row=row,
            view_legs=row["legs"],
            reval=rv_skew,
            now=clock.t,
            proved=True,
            est_live=False,
            actionable=True,
            actionable_until=clock.t + 25.0,
            manual_review_until=None,
            profit_pct=5.0,
        )
        self.assertIsNone(legs_skew[0]["confirmed_age_sec"])
        self.assertEqual(legs_skew[0]["reaction_zone"], "expired")
        self.assertEqual(legs_skew[1]["reaction_zone"], "optimal")
        self.assertEqual(opp_skew["reaction_zone"], "expired")
        self.assertEqual(opp_skew["severity"], "critical")
        self.assertIsNone(opp_skew["confirmed_age_sec"])
        self.assertEqual(opp_skew["bottleneck_bookmaker"], "NikeSK")

        # Sub-case 2: Leg 0 missing confirmed_at (None), Leg 1 is fresh 2 s in confirmed_window
        rv_miss = _make_reval(row, status="confirmed", confirmed_ats=(None, clock.t - 2.0))
        opp_miss, legs_miss = build_opportunity_freshness(
            raw_row=row,
            view_legs=row["legs"],
            reval=rv_miss,
            now=clock.t,
            proved=True,
            est_live=False,
            actionable=True,
            actionable_until=clock.t + 25.0,
            manual_review_until=None,
            profit_pct=5.0,
        )
        self.assertIsNone(legs_miss[0]["confirmed_age_sec"])
        self.assertEqual(opp_miss["reaction_zone"], "expired")
        self.assertEqual(opp_miss["severity"], "critical")
        self.assertIsNone(opp_miss["confirmed_age_sec"])
        self.assertEqual(opp_miss["bottleneck_bookmaker"], "NikeSK")

        # apply_latency_thresholds must preserve fail-closed expired when a leg has confirmed_age_sec=None
        syn = {
            **row,
            "legs": [dict(l, freshness=lf) for l, lf in zip(row["legs"], legs_skew)],
            "freshness": opp_skew,
        }
        over = apply_latency_thresholds(syn, {"latency_warn_soft_sec": 20.0, "latency_warn_hard_sec": 25.0})
        self.assertEqual(over["freshness"]["reaction_zone"], "expired")
        self.assertEqual(over["freshness"]["severity"], "critical")

    def test_refreshing_ignores_stale_prev_legs(self):
        clock = _Clock(1_700_000_200.0)
        row = _make_row(clock, age_a=150.34, age_b=12.0)
        # Revalidator keeps prev.legs when transitioning to STATE_REFRESHING
        reval_ref = _make_reval(
            row,
            status="refreshing",
            confirmed_ats=(clock.t - 25.0, clock.t - 25.0),
        )
        v = _lane_view(clock, row, reval_ref)
        f = v["freshness"]
        self.assertEqual(v["freshness_phase"], "revalidation_pending")
        self.assertEqual(f["phase"], "revalidation_pending")
        self.assertEqual(f["reaction_zone"], "waiting")
        self.assertEqual(f["severity"], "info")
        self.assertFalse(f["reaction_window_applicable"])
        self.assertIsNone(f["confirmed_at"])
        self.assertIsNone(f["confirmed_age_sec"])
        self.assertEqual(f["status_sk"], "Overuje sa kurz…")
        self.assertEqual(f["badge_sk"], "Overuje sa… · ponuka 2 m 30 s")
        self.assertIsNone(f["banner_sk"])
        for leg in v["legs"]:
            self.assertIsNone(leg["confirmed_at"])
            self.assertIsNone(leg["freshness"]["confirmed_at"])
            self.assertEqual(leg["freshness"]["phase"], "revalidation_pending")
            self.assertEqual(leg["freshness"]["reaction_zone"], "waiting")

    def test_post_revalidation_reaction_zones_4s_12s_18s_and_31s_ttl(self):
        clock = _Clock(1_700_000_200.0)
        # Passive updated was 150.34 s ago, but freshly confirmed 4 s ago -> optimal OK!
        row = _make_row(clock, age_a=150.34, age_b=90.0, profit=6.2)

        # 1) 4 s confirmed -> optimal (<= 10 s)
        reval_4 = _make_reval(row, status="confirmed", confirmed_ats=(clock.t - 4.0, clock.t - 2.0))
        v4 = _lane_view(clock, row, reval_4)
        self.assertTrue(v4["actionable"])
        self.assertEqual(v4["freshness_phase"], "confirmed_window")
        self.assertAlmostEqual(v4["confirmed_age_sec"], 4.0, places=1)
        self.assertAlmostEqual(v4["passive_age_sec"], 150.3, places=1)
        f4 = v4["freshness"]
        self.assertEqual(f4["reaction_zone"], "optimal")
        self.assertEqual(f4["severity"], "ok")
        self.assertTrue(f4["reaction_window_applicable"])
        self.assertTrue(f4["quotes_revalidated"])
        self.assertTrue(f4["guarantee_verified"])
        self.assertEqual(f4["bottleneck_bookmaker"], "NikeSK")
        self.assertEqual(f4["badge_sk"], "Potvrdené pred 4 s · reakčné okno OK")
        self.assertIsNone(f4["banner_sk"])
        self.assertEqual(v4["legs"][0]["confirmed_at"], clock.t - 4.0)
        self.assertEqual(v4["legs"][1]["confirmed_at"], clock.t - 2.0)

        # 2) 12 s confirmed -> elevated (10–15 s)
        reval_12 = _make_reval(row, status="confirmed", confirmed_ats=(clock.t - 12.0, clock.t - 3.0))
        v12 = _lane_view(clock, row, reval_12)
        self.assertTrue(v12["actionable"])
        f12 = v12["freshness"]
        self.assertEqual(f12["phase"], "confirmed_window")
        self.assertEqual(f12["reaction_zone"], "elevated")
        self.assertEqual(f12["severity"], "warn")
        self.assertEqual(f12["badge_sk"], "Potvrdené pred 12 s · spomaľuje sa")
        self.assertIn("> 10 s", f12["banner_sk"])
        self.assertNotIn("simuláci", f12["banner_sk"].lower())
        # Per-leg differentiation: NikeSK elevated (12 s), Tipos optimal (3 s)
        self.assertEqual(v12["legs"][0]["freshness"]["reaction_zone"], "elevated")
        self.assertEqual(v12["legs"][1]["freshness"]["reaction_zone"], "optimal")

        # 3) 18 s confirmed (ROI 6.2% < 10%) -> backend 30 s publishable ceiling UNTOUCHED
        #    (actionable stays True!), while reaction_zone honestly reports "expired" (> 15 s)!
        reval_18 = _make_reval(row, status="confirmed", confirmed_ats=(clock.t - 18.0, clock.t - 4.0))
        v18 = _lane_view(clock, row, reval_18)
        self.assertTrue(v18["actionable"])
        self.assertAlmostEqual(v18["actionable_until"] - clock.t, 12.0, places=2)
        f18 = v18["freshness"]
        self.assertEqual(f18["phase"], "confirmed_window")
        self.assertEqual(f18["reaction_zone"], "expired")
        self.assertEqual(f18["severity"], "critical")
        self.assertEqual(f18["badge_sk"], "Potvrdenie vypršalo (18 s > 15 s) — nutná nová kontrola")
        self.assertIn("18 s > 15 s", f18["banner_sk"])
        self.assertNotIn("simuláci", f18["banner_sk"].lower())

        # 4) 31 s confirmed -> > 30 s backend publishable ceiling strictly enforced!
        reval_31 = _make_reval(row, status="confirmed", confirmed_ats=(clock.t - 31.0, clock.t - 4.0))
        v31 = _lane_view(clock, row, reval_31)
        self.assertFalse(v31["actionable"])
        self.assertFalse(v31["feasibility"]["verification"]["valid"])
        self.assertEqual(v31["freshness_phase"], "expired")
        self.assertEqual(v31["freshness"]["reaction_zone"], "expired")
        self.assertEqual(v31["freshness"]["severity"], "critical")
        self.assertFalse(v31["freshness"]["quotes_revalidated"])
        self.assertEqual(v31["legs"][0]["freshness"]["phase"], "stale")
        self.assertEqual(v31["legs"][1]["freshness"]["phase"], "confirmed")

    def test_high_roi_10pct_and_20pct_invariants_never_weakened(self):
        clock = _Clock(1_700_000_200.0)
        # ROI >= 10% -> strict 15 s publish max age
        row_12 = _make_row(clock, price_a=2.30, price_b=2.20, profit=12.0, age_a=140.0, age_b=10.0)
        v14 = _lane_view(clock, row_12, _make_reval(row_12, confirmed_ats=(clock.t - 14.0, clock.t - 2.0), profit=12.0))
        self.assertTrue(v14["actionable"])
        self.assertEqual(v14["freshness"]["publish_max_age_sec"], 15.0)
        self.assertEqual(v14["freshness"]["reaction_zone"], "elevated")

        v16 = _lane_view(clock, row_12, _make_reval(row_12, confirmed_ats=(clock.t - 16.0, clock.t - 2.0), profit=12.0))
        self.assertFalse(v16["actionable"])
        self.assertEqual(v16["freshness_phase"], "expired")
        self.assertEqual(v16["freshness"]["reaction_zone"], "expired")

        # ROI >= 20% -> requires_high_roi_reconfirm stays True and publish_max_age_sec stays 15.0
        row_22 = _make_row(
            clock, price_a=2.50, price_b=2.50, profit=22.0, high_roi_review=True, age_a=150.34, age_b=20.0
        )
        v22_det = _lane_view(clock, row_22, {"opp_key": row_22["key"], "status": "detected", "legs": []})
        self.assertFalse(v22_det["actionable"])
        self.assertTrue(v22_det["feasibility"]["verification"]["requires_high_roi_reconfirm"])
        self.assertEqual(v22_det["freshness"]["publish_max_age_sec"], 15.0)
        self.assertEqual(v22_det["freshness"]["phase"], "passive_catalog")
        self.assertEqual(v22_det["freshness"]["reaction_zone"], "waiting")

        v22_ok = _lane_view(
            clock, row_22, _make_reval(row_22, confirmed_ats=(clock.t - 4.0, clock.t - 3.0), profit=22.0)
        )
        self.assertTrue(v22_ok["actionable"])
        self.assertTrue(v22_ok["feasibility"]["verification"]["requires_high_roi_reconfirm"])
        self.assertEqual(v22_ok["freshness"]["publish_max_age_sec"], 15.0)
        self.assertEqual(v22_ok["freshness"]["reaction_zone"], "optimal")

    def test_estimated_window_and_per_leg_mixed_nike_confirmed_vs_tipos_passive_or_failed(self):
        clock = _Clock(1_700_000_200.0)
        # 1) Estimated window (fresh quotes, unverified settlement -> bez garancie)
        row_est = _make_row(
            clock, settlement="unverified", settlement_status="unknown", age_a=120.0, age_b=15.0, profit=5.0
        )
        reval_est = _make_reval(
            row_est,
            status="estimated",
            confirmed_ats=(clock.t - 4.0, clock.t - 11.5),
            guarantee_safe=False,
            profit=5.0,
        )
        v_est = _lane_view(clock, row_est, reval_est)
        self.assertFalse(v_est["actionable"])
        self.assertEqual(v_est["freshness_phase"], "estimated_window")
        self.assertTrue(v_est["freshness"]["quotes_revalidated"])
        self.assertFalse(v_est["freshness"]["guarantee_verified"])
        self.assertEqual(v_est["freshness"]["reaction_zone"], "elevated")
        self.assertIn("bez garancie", v_est["freshness"]["badge_sk"])
        self.assertEqual(v_est["feasibility"]["verification"]["confirmed_at"], clock.t - 11.5)
        self.assertEqual(v_est["legs"][0]["freshness"]["badge_sk"], "NikeSK · overené 4 s")
        self.assertIn("Tipos · overené 12 s", v_est["legs"][1]["freshness"]["badge_sk"])

        # 2) Mixed per-leg: invalidated because NikeSK refreshed OK (4 s) while Tipos timed out (passive 150.34 s)
        row_mix = _make_row(clock, age_a=80.0, age_b=150.34)
        reval_mix = _make_reval(
            row_mix,
            status="invalidated",
            confirmed_ats=(clock.t - 4.0, None),
            leg_statuses=("refreshed", "timeout"),
            reason="Tipos:timeout",
        )
        v_mix = _lane_view(clock, row_mix, reval_mix)
        self.assertFalse(v_mix["actionable"])
        self.assertEqual(v_mix["freshness_phase"], "invalidated")
        self.assertEqual(v_mix["freshness"]["reaction_zone"], "invalidated")
        self.assertIsNone(v_mix["freshness"]["banner_sk"])
        self.assertEqual(v_mix["legs"][0]["freshness"]["phase"], "confirmed")
        self.assertEqual(v_mix["legs"][0]["freshness"]["reaction_zone"], "optimal")
        self.assertEqual(v_mix["legs"][0]["freshness"]["badge_sk"], "NikeSK · potvrdené 4 s")
        self.assertEqual(v_mix["legs"][1]["freshness"]["phase"], "invalidated")
        self.assertEqual(v_mix["legs"][1]["freshness"]["passive_age_label"], "2 m 30 s")
        self.assertEqual(v_mix["legs"][1]["freshness"]["badge_sk"], "Tipos · neoverené")

        # 3) Mixed per-leg: invalidated where Tipos had no revalidation leg entry (still passive)
        reval_partial = _make_reval(
            row_mix,
            status="invalidated",
            confirmed_ats=(clock.t - 4.0, None),
            leg_statuses=("refreshed", "timeout"),
            reason="Tipos:missing",
        )
        reval_partial["legs"] = [reval_partial["legs"][0]]
        v_part = _lane_view(clock, row_mix, reval_partial)
        self.assertEqual(v_part["legs"][0]["freshness"]["phase"], "confirmed")
        self.assertEqual(v_part["legs"][1]["freshness"]["phase"], "passive_catalog")
        self.assertEqual(v_part["legs"][1]["freshness"]["reaction_zone"], "waiting")
        self.assertEqual(v_part["legs"][1]["freshness"]["badge_sk"], "Tipos · ponuka 2 m 30 s")

        # Hard invariant: zero BetTracker balances anywhere in payload
        keys = _all_keys_recursive(v_est) | _all_keys_recursive(v_mix)
        for forbidden in ("balance", "balances", "bankroll", "wallet", "free_balance", "bettracker_balance"):
            self.assertNotIn(forbidden, keys)

    def test_live_prod_episode_edge_cases_5300_and_5209(self):
        clock = _Clock(1_700_000_600.0)
        # Ep 5300: NikeSK timeout (confirmed_at=None, stale quote_updated_at=284.15s) vs Tipos refreshed (0.07s)
        row_5300 = _make_row(clock, key="ep:5300", book_a="NikeSK", book_b="Tipos", age_a=24.23, age_b=5.34, profit=1.92)
        rv_5300 = _make_reval(
            row_5300,
            status="invalidated",
            confirmed_ats=(None, clock.t - 0.07),
            leg_statuses=("timeout", "refreshed"),
            reason="NikeSK:timeout",
        )
        rv_5300["legs"][0]["quote_updated_at"] = clock.t - 284.15
        rv_5300["legs"][0]["quote_age_sec"] = 284.15
        v_5300 = _lane_view(clock, row_5300, rv_5300)
        self.assertFalse(v_5300["actionable"])
        self.assertEqual(v_5300["freshness_phase"], "invalidated")
        self.assertEqual(v_5300["freshness"]["reaction_zone"], "invalidated")
        self.assertIsNone(v_5300["freshness"]["banner_sk"])
        self.assertFalse(v_5300["freshness"]["reaction_window_applicable"])
        self.assertIsNone(v_5300["legs"][0]["confirmed_at"])
        self.assertIsNone(v_5300["legs"][0]["freshness"]["confirmed_at"])
        self.assertEqual(v_5300["legs"][0]["freshness"]["phase"], "invalidated")
        self.assertEqual(v_5300["legs"][0]["freshness"]["revalidation_status"], "timeout")
        self.assertEqual(v_5300["legs"][1]["freshness"]["phase"], "confirmed")
        self.assertEqual(v_5300["legs"][1]["freshness"]["revalidation_status"], "refreshed")
        self.assertEqual(v_5300["legs"][1]["freshness"]["reaction_zone"], "optimal")
        self.assertNotIn("284.15", json.dumps(v_5300["freshness"], ensure_ascii=False))

        # Ep 5209: TipsportSK refreshed (3.22s, optimal) vs FortunaSK fresh_enough (13.82s, elevated)
        row_5209 = _make_row(
            clock, key="ep:5209", book_a="TipsportSK", book_b="FortunaSK", age_a=19.77, age_b=13.82, profit=2.30
        )
        rv_5209 = _make_reval(
            row_5209,
            status="confirmed",
            confirmed_ats=(clock.t - 3.22, clock.t - 13.82),
            leg_statuses=("refreshed", "fresh_enough"),
        )
        v_5209 = _lane_view(clock, row_5209, rv_5209)
        self.assertTrue(v_5209["actionable"])
        self.assertEqual(v_5209["freshness_phase"], "confirmed_window")
        self.assertEqual(v_5209["freshness"]["reaction_zone"], "elevated")
        self.assertEqual(v_5209["freshness"]["bottleneck_bookmaker"], "FortunaSK")
        self.assertEqual(v_5209["legs"][0]["freshness"]["revalidation_status"], "refreshed")
        self.assertEqual(v_5209["legs"][0]["freshness"]["reaction_zone"], "optimal")
        self.assertEqual(v_5209["legs"][1]["freshness"]["revalidation_status"], "fresh_enough")
        self.assertEqual(v_5209["legs"][1]["freshness"]["reaction_zone"], "elevated")

    def test_apply_latency_thresholds_and_server_routes(self):
        # 1) /freshness.js is registered in server FILES
        self.assertIn("/freshness.js", FILES)
        self.assertEqual(FILES["/freshness.js"], ("freshness.js", "text/javascript; charset=utf-8"))

        # 2) apply_latency_thresholds overrides soft/hard cleanly without mutating original view
        clock = _Clock(1_700_000_200.0)
        row = _make_row(clock, age_a=150.34, age_b=5.0, profit=5.0)
        reval = _make_reval(row, status="confirmed", confirmed_ats=(clock.t - 13.0, clock.t - 2.0))
        base_v = _lane_view(clock, row, reval)
        self.assertEqual(base_v["freshness"]["reaction_zone"], "elevated")  # 13 s in (10, 15]

        custom = apply_latency_thresholds(base_v, {"latency_warn_soft_sec": 6.0, "latency_warn_hard_sec": 12.0})
        self.assertEqual(custom["freshness"]["reaction_soft_sec"], 6.0)
        self.assertEqual(custom["freshness"]["reaction_hard_sec"], 12.0)
        self.assertEqual(custom["freshness"]["reaction_zone"], "expired")  # 13 s > 12 s
        self.assertIn("> 12 s", custom["freshness"]["badge_sk"])
        self.assertEqual(custom["legs"][0]["freshness"]["reaction_zone"], "expired")
        # Original dict untouched
        self.assertEqual(base_v["freshness"]["reaction_zone"], "elevated")
        self.assertEqual(base_v["freshness"]["reaction_hard_sec"], 15.0)

        # 3) HTTP /api/arb applies custom thresholds ONLY on operator origin, not non-operator
        class _DummyArb:
            def __init__(self, payload):
                self._payload = payload

            def state(self):
                return self._payload

        class _DummyHub:
            def snapshot(self, *a, **kw):
                return None

        state_payload = {
            "now": clock.t,
            "running": True,
            "opportunities": [base_v],
            "lanes": {"A": {"opportunities": None}, "B": {"opportunities": [base_v]}},
        }
        with tempfile.TemporaryDirectory() as tmp:
            owner_file = Path(tmp) / "owner_stake.json"
            custom_exec = execution_policy.validate({
                **execution_policy.LEGACY_DEFAULTS,
                "latency_warn_soft_sec": 6.0,
                "latency_warn_hard_sec": 12.0,
            })
            owner_file.write_text(json.dumps({"total_stake": 25.0, "execution": custom_exec}), encoding="utf-8")

            with patch.dict(os.environ, {"SUREBET_OWNER_STAKE_FILE": str(owner_file)}):
                # Non-operator server: must NOT attach execution or override default 10/15 thresholds
                srv_non_op = make_server(_DummyHub(), _DummyArb(state_payload), port=0)
                t1 = threading.Thread(target=srv_non_op.serve_forever, daemon=True)
                t1.start()
                try:
                    p1 = srv_non_op.server_address[1]
                    with urlopen(f"http://127.0.0.1:{p1}/api/arb", timeout=5) as resp:
                        data_non_op = json.loads(resp.read().decode("utf-8"))
                    self.assertNotIn("execution", data_non_op)
                    self.assertEqual(data_non_op["opportunities"][0]["freshness"]["reaction_hard_sec"], 15.0)
                    self.assertEqual(data_non_op["opportunities"][0]["freshness"]["reaction_zone"], "elevated")
                finally:
                    srv_non_op.shutdown()
                    srv_non_op.server_close()

                # Operator request: custom thresholds 6 s / 12 s applied on /api/arb
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                    sock.bind(("127.0.0.1", 0))
                    p2 = sock.getsockname()[1]
                srv_op = make_server(
                    _DummyHub(),
                    _DummyArb(state_payload),
                    port=p2,
                    operator_origin=f"http://127.0.0.1:{p2}",
                )
                t2 = threading.Thread(target=srv_op.serve_forever, daemon=True)
                t2.start()
                try:
                    req = Request(
                        f"http://127.0.0.1:{p2}/api/arb",
                        headers={"Origin": f"http://127.0.0.1:{p2}"},
                    )
                    with urlopen(req, timeout=5) as resp:
                        data_op = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(data_op["execution"]["latency_warn_hard_sec"], 12.0)
                    self.assertEqual(data_op["opportunities"][0]["freshness"]["reaction_hard_sec"], 12.0)
                    self.assertEqual(data_op["opportunities"][0]["freshness"]["reaction_zone"], "expired")
                    self.assertEqual(data_op["lanes"]["B"]["opportunities"][0]["freshness"]["reaction_zone"], "expired")
                finally:
                    srv_op.shutdown()
                    srv_op.server_close()


if __name__ == "__main__":
    unittest.main()
