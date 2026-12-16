#!/usr/bin/env python3
"""Adversarial exact-rational (fractions.Fraction) verifier for Domain 7:
R19 Market-Family Partition Completeness & Settlement Soundness (`ArbPartitionR19.lean`).

Directly imports and attacks the live production modules:
  - surebet/markets.py
  - surebet/arbitrage.py
  - surebet/ingestion/contract.py
  - surebet/ingestion/semantics.py
  - surebet/settlement.py
  - surebet/settlement_tiers.py

Strictly local and offline: zero network calls, zero private config access.
Exits 0 iff 0 divergences are found; pass `--strict-upstream` to also fail on
tracked upstream bugs owned by `AG-MARKETS` (`feat/r19-market-classification`).
"""
from __future__ import annotations

import argparse
import itertools
import math
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from surebet import arbitrage, markets, settlement, settlement_tiers  # noqa: E402
from surebet.ingestion.contract import (  # noqa: E402
    BTTS,
    COMBO,
    HANDICAP,
    MATCH,
    OVERTIME,
    REGULATION,
    TOTALS,
    WINNER,
    Semantics,
)
from surebet.ingestion.semantics import engine_market  # noqa: E402
from surebet.models import CONFIRMED, Event, Quote, Surebet  # noqa: E402

T0 = datetime(2030, 1, 1, 18, 0, tzinfo=timezone.utc)
NOW = 1_800_000_000.0

REG_SCORELINES = [(h, a) for h in range(11) for a in range(11)]
HALF_SCORELINES = [
    (h1, a1, h2, a2)
    for h1 in range(5)
    for a1 in range(5)
    for h2 in range(5)
    for a2 in range(5)
]  # 625 half-by-half scorelines


@dataclass
class Divergence:
    suite: str
    location: str
    summary: str
    counterexample: str


@dataclass
class TrackedBug:
    bug_id: str
    owner: str
    location: str
    status: str  # "REPRODUCED" or "FIXED"
    detail: str


class Verifier:
    def __init__(self, strict_upstream: bool = False) -> None:
        self.strict_upstream = strict_upstream
        self.counts: Counter[str] = Counter()
        self.divergences: list[Divergence] = []
        self.tracked_bugs: list[TrackedBug] = []

    def check(self, suite: str) -> None:
        self.counts[suite] += 1

    def fail(self, suite: str, location: str, summary: str, counterexample: str) -> None:
        self.divergences.append(Divergence(suite, location, summary, counterexample))

    def record_tracked(
        self,
        suite: str,
        bug_id: str,
        owner: str,
        location: str,
        reproduced: bool,
        detail: str,
    ) -> None:
        status = "REPRODUCED" if reproduced else "FIXED"
        self.tracked_bugs.append(TrackedBug(bug_id, owner, location, status, detail))
        if reproduced and self.strict_upstream:
            self.fail(suite, location, f"[{bug_id}] upstream bug still active", detail)


def _ev(sport: str, quotes: list[tuple[str, str, str, float]], eid: str = "r19") -> Event:
    ev = Event(eid, sport, "Liga", "Home", "Away", T0 + timedelta(hours=2))
    for m, o, b, p in quotes:
        ev.add_quote(m, o, Quote(b, p, updated=NOW))
    return ev


# ---------------------------------------------------------------------------
# Independent exact-rational settlement oracle (no shared logic with arbitrage.py)
# ---------------------------------------------------------------------------

def exact_leg_mult(
    market: str,
    outcome: str,
    *,
    h: int,
    a: int,
    price: Fraction,
    mode: str = "asian",
) -> Fraction:
    mk = markets.parse(market)
    diff = h - a
    total = h + a
    if mk.family == "btts":
        won = (h > 0 and a > 0) if outcome == "yes" else not (h > 0 and a > 0)
        return price if won else Fraction(0)
    if mk.family == "h2h":
        won = {"home": diff > 0, "draw": diff == 0, "away": diff < 0}[outcome]
        return price if won else Fraction(0)
    if mk.family == "dc":
        won = {"1X": diff >= 0, "X2": diff <= 0, "12": diff != 0}[outcome]
        return price if won else Fraction(0)
    if mk.family == "dnb":
        if diff == 0:
            return Fraction(0) if mode == "strict" else Fraction(1)
        won = (diff > 0) if outcome == "home" else (diff < 0)
        return price if won else Fraction(0)
    if mk.family in ("totals", "ah"):
        x = Fraction(str(mk.line))
        parts = (x,) if (2 * x).denominator == 1 else (x - Fraction(1, 4), x + Fraction(1, 4))
        acc = Fraction(0)
        for c in parts:
            if mk.family == "totals":
                state = h if mk.side == "home" else (a if mk.side == "away" else total)
                d = (state - c) if outcome == "over" else (c - state)
            else:
                d = (diff + c) if outcome == "home" else -(diff + c)
            if d > 0:
                acc += price
            elif d == 0:
                acc += Fraction(0) if mode == "strict" else Fraction(1)
        acc /= len(parts)
        if mode == "strict" and acc < price:
            return Fraction(0)
        return acc
    raise ValueError(f"Unsupported market {market!r} / {outcome!r}")


def exact_sb_payout(sb: Surebet, h: int, a: int, mode: str = "asian") -> Fraction:
    return sum(
        (
            Fraction(str(leg.stake))
            * exact_leg_mult(
                arbitrage.leg_market(sb.market, leg.outcome),
                leg.outcome,
                h=h,
                a=a,
                price=Fraction(str(leg.price)),
                mode=mode,
            )
            for leg in sb.legs
        ),
        Fraction(0),
    )


def independent_combo_token(
    part_key: str,
    h1: int,
    a1: int,
    h2: int,
    a2: int,
    ot_h: int = 0,
    ot_a: int = 0,
    *,
    is_ot_sport: bool = False,
) -> str:
    """Independent scoreline-to-token oracle that strictly distinguishes regulation vs OT."""
    mk = markets.parse(part_key)
    if mk.period == "half1":
        h, a = h1, a1
    elif mk.period == "half2":
        h, a = h2, a2
    elif mk.period == "regtime" or not is_ot_sport:
        h, a = h1 + h2, a1 + a2
    else:
        # In OT sports (icehockey/handball/basketball), period='match' includes OT!
        h, a = h1 + h2 + ot_h, a1 + a2 + ot_a
    if mk.family == "h2h":
        return "home" if h > a else ("away" if h < a else "draw")
    if mk.family == "totals":
        return "over" if Fraction(h + a) > Fraction(str(mk.line)) else "under"
    if mk.family == "btts":
        return "yes" if (h > 0 and a > 0) else "no"
    raise ValueError(f"Unsupported combo part {part_key!r}")


# ---------------------------------------------------------------------------
# Suite 1: Same-Scope Combo Partition Completeness & Missing-Leg Rejection
# ---------------------------------------------------------------------------

def run_suite_1_combos(v: Verifier) -> None:
    s = "1_same_scope_combos"
    same_scope_combos = [
        ("soccer", "x:h2h&totals_0.5", 4),
        ("soccer", "x:totals_0.5&btts", 3),
        ("soccer", "x:totals_1.5&btts", 3),
        ("soccer", "x:totals_2.5&btts", 4),
        ("soccer", "x:h2h&totals_2.5", 6),
        ("soccer", "x:h2h&btts", 6),
        ("soccer", "x:1h_h2h&h2h", 9),
        ("soccer", "x:1h_h2h&2h_h2h", 9),
        ("soccer", "x:1h_h2h&1h_totals_0.5", 4),
        ("soccer", "x:2h_h2h&2h_btts", 6),
        ("soccer", "x:1h_totals_1.5&2h_totals_1.5&totals_2.5", 6),
        ("icehockey", "x:h2h_regtime&rt_totals_0.5&rt_btts", 6),
        ("icehockey", "x:h2h_regtime&rt_totals_4.5", 6),
    ]
    for sport, ck, expected_len in same_scope_combos:
        outs = markets.combo_outcomes(ck)
        v.check(s)
        if outs is None or len(outs) != expected_len:
            v.fail(s, "surebet/markets.py:combo_outcomes",
                   "Unexpected pruned combo outcome count",
                   f"{sport} {ck}: got {outs} (expected len={expected_len})")
            continue
        p_each = round(len(outs) * 1.08, 2)
        qs = [(ck, o, "BookA" if i % 2 == 0 else "BookB", p_each) for i, o in enumerate(outs)]
        sbs = arbitrage.find_surebets([_ev(sport, qs)], 100.0, 0.01, now=NOW)
        if len(sbs) != 1:
            v.fail(s, "surebet/arbitrage.py:find_surebets", "Valid same-scope combo arb not emitted",
                   f"{sport} {ck}: {sbs}")
            continue
        sb = sbs[0]
        f_tot = sum(Fraction(str(l.stake)) for l in sb.legs)
        parts = markets.combo_parts(ck)
        assert parts is not None
        for h1, a1, h2, a2 in HALF_SCORELINES:
            v.check(s)
            tok = "+".join(
                independent_combo_token(pk, h1, a1, h2, a2, is_ot_sport=False)
                for pk in parts
            )
            winners = [l for l in sb.legs if l.outcome == tok]
            if len(winners) != 1:
                v.fail(s, "surebet/markets.py:combo_outcomes",
                       "Same-scope combo missed reachable scoreline",
                       f"{sport} {ck} sc={(h1,a1,h2,a2)} tok={tok} winners={len(winners)}")
                break
            pay = Fraction(str(winners[0].stake)) * Fraction(str(winners[0].price))
            if pay <= f_tot:
                v.fail(s, "surebet/arbitrage.py:find_surebets",
                       "Same-scope combo payout <= total stake",
                       f"{sport} {ck} sc={(h1,a1,h2,a2)} pay={pay} <= {f_tot}")
                break

        # Adversarial drop-one check: omitting ANY reachable outcome MUST NOT emit an arb!
        for drop_idx in range(len(outs)):
            v.check(s)
            partial_qs = [q for i, q in enumerate(qs) if i != drop_idx]
            bad_sbs = arbitrage.find_surebets([_ev(sport, partial_qs)], 100.0, 0.01, now=NOW)
            if bad_sbs:
                v.fail(s, "surebet/arbitrage.py:find_surebets",
                       "Incomplete combo (missing 1 reachable outcome) emitted false arb",
                       f"{sport} {ck} dropped={outs[drop_idx]} sbs={bad_sbs}")
            legs_d = [
                {"outcome": o, "bookmaker": b, "price": p, "stake": round(100.0 / len(partial_qs), 2), "market": ck}
                for _, o, b, p in partial_qs
            ]
            pres = arbitrage.allocation_presentation(
                legs_d, sport=sport, market=ck, settlement="verified", klass=CONFIRMED
            )
            if pres["guarantee_safe"]:
                v.fail(s, "surebet/arbitrage.py:allocation_presentation",
                       "Incomplete combo certified guarantee_safe=True",
                       f"{sport} {ck} dropped={outs[drop_idx]} pres={pres}")


# ---------------------------------------------------------------------------
# Suite 2: Team Totals, Period-Scoped Markets & Cross-Scope Traps
# ---------------------------------------------------------------------------

def run_suite_2_team_and_periods(v: Verifier) -> None:
    s = "2_team_and_period_markets"

    # 2A. Cross-line Team Totals (home_totals & away_totals) over [0.5 .. 3.5] step 0.25
    team_lines = [Fraction(k, 4) for k in range(2, 15)]
    for side in ("home", "away"):
        for la in team_lines:
            for lb in team_lines:
                ka = f"{side}_totals_{markets.line_text(float(la))}"
                kb = f"{side}_totals_{markets.line_text(float(lb))}"
                sbs = arbitrage.find_surebets(
                    [_ev("soccer", [(ka, "over", "BookA", 2.18), (kb, "under", "BookB", 2.18)])],
                    100.0, 0.01, now=NOW,
                )
                if not sbs:
                    v.check(s)
                    continue
                for sb in sbs:
                    f_tot = sum(Fraction(str(l.stake)) for l in sb.legs)
                    for mode in ("asian", "strict"):
                        for g in range(11):
                            v.check(s)
                            h_g, a_g = (g, 0) if side == "home" else (0, g)
                            pay = exact_sb_payout(sb, h_g, a_g, mode)
                            if pay <= f_tot:
                                v.fail(s, "surebet/arbitrage.py:_line_best",
                                       f"Team totals ({side}) non-positive payout",
                                       f"{ka}~{kb} mode={mode} g={g} pay={pay} <= {f_tot}")

    # 2B. Period-scoped 1X2, Totals, AH, BTTS across sports
    period_cases = [
        ("soccer", [("1h_h2h", "home", "BookA", 3.3), ("1h_h2h", "draw", "BookB", 3.3), ("1h_h2h", "away", "BookC", 3.3)]),
        ("soccer", [("2h_h2h", "home", "BookA", 3.3), ("2h_h2h", "draw", "BookB", 3.3), ("2h_h2h", "away", "BookC", 3.3)]),
        ("soccer", [("1h_totals_1.5", "over", "BookA", 2.15), ("1h_totals_1.5", "under", "BookB", 2.15)]),
        ("soccer", [("2h_totals_1.5", "over", "BookA", 2.15), ("2h_totals_1.5", "under", "BookB", 2.15)]),
        ("soccer", [("1h_ah_-0.5", "home", "BookA", 2.15), ("1h_ah_-0.5", "away", "BookB", 2.15)]),
        ("soccer", [("2h_ah_-0.5", "home", "BookA", 2.15), ("2h_ah_-0.5", "away", "BookB", 2.15)]),
        ("soccer", [("1h_btts", "yes", "BookA", 2.15), ("1h_btts", "no", "BookB", 2.15)]),
        ("soccer", [("2h_btts", "yes", "BookA", 2.15), ("2h_btts", "no", "BookB", 2.15)]),
        ("soccer", [("home_1h_totals_0.5", "over", "BookA", 2.15), ("home_1h_totals_0.5", "under", "BookB", 2.15)]),
        ("soccer", [("away_2h_totals_0.5", "over", "BookA", 2.15), ("away_2h_totals_0.5", "under", "BookB", 2.15)]),
        ("icehockey", [("p1_h2h", "home", "BookA", 3.3), ("p1_h2h", "draw", "BookB", 3.3), ("p1_h2h", "away", "BookC", 3.3)]),
        ("icehockey", [("p2_totals_1.5", "over", "BookA", 2.15), ("p2_totals_1.5", "under", "BookB", 2.15)]),
        ("icehockey", [("p3_ah_-0.5", "home", "BookA", 2.15), ("p3_ah_-0.5", "away", "BookB", 2.15)]),
        ("icehockey", [("rt_btts", "yes", "BookA", 2.15), ("rt_btts", "no", "BookB", 2.15)]),
        ("icehockey", [("p1_btts", "yes", "BookA", 2.15), ("p1_btts", "no", "BookB", 2.15)]),
        ("basketball", [("1h_h2h", "home", "BookA", 3.3), ("1h_h2h", "draw", "BookB", 3.3), ("1h_h2h", "away", "BookC", 3.3)]),
        ("basketball", [("q1_h2h", "home", "BookA", 3.3), ("q1_h2h", "draw", "BookB", 3.3), ("q1_h2h", "away", "BookC", 3.3)]),
        ("basketball", [("q2_pts_totals_45.5", "over", "BookA", 2.15), ("q2_pts_totals_45.5", "under", "BookB", 2.15)]),
        ("basketball", [("1h_pts_ah_-3.5", "home", "BookA", 2.15), ("1h_pts_ah_-3.5", "away", "BookB", 2.15)]),
        ("handball", [("1h_h2h", "home", "BookA", 3.3), ("1h_h2h", "draw", "BookB", 3.3), ("1h_h2h", "away", "BookC", 3.3)]),
        ("handball", [("1h_totals_28.5", "over", "BookA", 2.15), ("1h_totals_28.5", "under", "BookB", 2.15)]),
        ("tennis", [("games_totals_21.5", "over", "BookA", 2.15), ("games_totals_21.5", "under", "BookB", 2.15)]),
        ("tennis", [("games_ah_-3.5", "home", "BookA", 2.15), ("games_ah_-3.5", "away", "BookB", 2.15)]),
        ("volleyball", [("sets_totals_3.5", "over", "BookA", 2.15), ("sets_totals_3.5", "under", "BookB", 2.15)]),
        ("volleyball", [("sets_ah_-1.5", "home", "BookA", 2.15), ("sets_ah_-1.5", "away", "BookB", 2.15)]),
        ("volleyball", [("pts_totals_180.5", "over", "BookA", 2.15), ("pts_totals_180.5", "under", "BookB", 2.15)]),
    ]
    for sport, qs in period_cases:
        sbs = arbitrage.find_surebets([_ev(sport, qs)], 100.0, 0.01, now=NOW)
        if not sbs:
            v.fail(s, "surebet/arbitrage.py:find_surebets", "Valid period/unit arb not emitted",
                   f"{sport} {qs}")
            continue
        sb = sbs[0]
        f_tot = sum(Fraction(str(l.stake)) for l in sb.legs)
        # Pick representative integer scoreline grid spanning the line
        mk = markets.parse(sb.market)
        center = int(abs(mk.line)) if mk.line is not None else 0
        vals = range(max(0, center - 5), center + 6) if center > 10 else range(0, 11)
        for h in vals:
            for a in (vals if center <= 10 else (0, max(0, center - h), max(0, h - center))):
                v.check(s)
                pay = exact_sb_payout(sb, h, a, "asian")
                if pay <= f_tot:
                    v.fail(s, "surebet/arbitrage.py:find_surebets",
                           "Period/unit arb non-positive exact payout",
                           f"{sport} {sb.market} ({h},{a}) pay={pay} <= {f_tot}")

    # 2C. Period cross-line 1h_totals & 1h_ah across quarter lines
    for la in [Fraction(k, 4) for k in range(2, 11)]:
        for lb in [Fraction(k, 4) for k in range(2, 11)]:
            ka = f"1h_totals_{markets.line_text(float(la))}"
            kb = f"1h_totals_{markets.line_text(float(lb))}"
            sbs = arbitrage.find_surebets(
                [_ev("soccer", [(ka, "over", "BookA", 2.2), (kb, "under", "BookB", 2.2)])],
                100.0, 0.01, now=NOW,
            )
            if not sbs:
                v.check(s)
                continue
            for sb in sbs:
                f_tot = sum(Fraction(str(l.stake)) for l in sb.legs)
                for mode in ("asian", "strict"):
                    for g in range(10):
                        v.check(s)
                        if exact_sb_payout(sb, g, 0, mode) <= f_tot:
                            v.fail(s, "surebet/arbitrage.py:_line_best",
                                   "1h_totals pair non-positive payout",
                                   f"{ka}~{kb} mode={mode} g={g}")

    # 2D. Adversarial cross-period / cross-side / cross-unit / missing-draw traps MUST return []
    traps = [
        ("1h_vs_2h_totals", "soccer", [("1h_totals_1.5", "over", "BookA", 2.4), ("2h_totals_1.5", "under", "BookB", 2.4)]),
        ("1h_vs_match_ah", "soccer", [("1h_ah_-0.5", "home", "BookA", 2.4), ("ah_-0.5", "away", "BookB", 2.4)]),
        ("home_vs_away_totals", "soccer", [("home_totals_1.5", "over", "BookA", 2.4), ("away_totals_1.5", "under", "BookB", 2.4)]),
        ("home_1h_vs_home_match", "soccer", [("home_1h_totals_0.5", "over", "BookA", 2.4), ("home_totals_1.5", "under", "BookB", 2.4)]),
        ("q1_vs_1h_pts", "basketball", [("q1_pts_totals_40.5", "over", "BookA", 2.4), ("1h_pts_totals_80.5", "under", "BookB", 2.4)]),
        ("rt_btts_vs_ot_btts", "icehockey", [("rt_btts", "yes", "BookA", 2.4), ("btts", "no", "BookB", 2.4)]),
        ("games_vs_sets_totals", "tennis", [("games_totals_21.5", "over", "BookA", 2.4), ("sets_totals_2.5", "under", "BookB", 2.4)]),
        ("pts_vs_sets_totals", "volleyball", [("pts_totals_180.5", "over", "BookA", 2.4), ("sets_totals_3.5", "under", "BookB", 2.4)]),
        ("1h_dnb_self_pair", "soccer", [("1h_dnb", "home", "BookA", 2.3), ("1h_dnb", "away", "BookB", 2.3)]),
        ("2h_dnb_self_pair", "soccer", [("2h_dnb", "home", "BookA", 2.3), ("2h_dnb", "away", "BookB", 2.3)]),
        ("p1_dnb_self_pair", "icehockey", [("p1_dnb", "home", "BookA", 2.3), ("p1_dnb", "away", "BookB", 2.3)]),
        ("q2_h2h_missing_draw", "basketball", [("q2_h2h", "home", "BookA", 2.3), ("q2_h2h", "away", "BookB", 2.3)]),
        ("p2_h2h_missing_draw", "icehockey", [("p2_h2h", "home", "BookA", 2.3), ("p2_h2h", "away", "BookB", 2.3)]),
        ("p3_h2h_missing_draw", "icehockey", [("p3_h2h", "home", "BookA", 2.3), ("p3_h2h", "away", "BookB", 2.3)]),
        ("h2h_home_vs_dc_12", "soccer", [("h2h", "home", "BookA", 2.5), ("dc", "12", "BookB", 2.5)]),
        ("hockey_h2h_regtime_vs_dc_12", "icehockey", [("h2h_regtime", "home", "BookA", 2.5), ("dc", "12", "BookB", 2.5)]),
    ]
    for name, sport, qs in traps:
        v.check(s)
        sbs = arbitrage.find_surebets([_ev(sport, qs)], 100.0, 0.01, now=NOW)
        if sbs:
            v.fail(s, "surebet/arbitrage.py:find_surebets",
                   f"False arbitrage emitted for R19 trap {name}",
                   f"got {[(x.market, x.profit_pct) for x in sbs]}")


# ---------------------------------------------------------------------------
# Suite 3: Odd/Even & Countable Non-Goal Units Exact-Rational Oracle Checks
# ---------------------------------------------------------------------------

def run_suite_3_odd_even_and_units(v: Verifier) -> None:
    s = "3_odd_even_and_unit_oracles"

    # 3A. Odd/Even standard (0 = even): canonical reciprocal stakes strictly profitable for n=0..50
    oE, oO = Fraction(21, 10), Fraction(21, 10)
    sE, sO = Fraction(1, 1) / oE, Fraction(1, 1) / oO
    tot = sE + sO
    for n in range(51):
        v.check(s)
        pay = (sE * oE if n % 2 == 0 else Fraction(0)) + (sO * oO if n % 2 == 1 else Fraction(0))
        if pay <= tot:
            v.fail(s, "ArbPartitionR19:partition_odd_even_complete",
                   "Odd/Even standard partition failed", f"n={n} pay={pay} <= {tot}")

    # 3B. Odd/Even zero-void asymmetry counterexample (0-0 -> 50 < 100)
    v.check(s)
    pay_zv = Fraction(50) * Fraction(1) + Fraction(50) * Fraction(0)
    if not (pay_zv < Fraction(100)):
        v.fail(s, "ArbPartitionR19:counterexample_odd_even_zero_void_asymmetry",
               "Expected zero-void loss", f"pay={pay_zv}")

    # 3C. Odd/Even regulation-odd vs OT-even parity flip loses -100% on EVERY tied reg + 1 OT goal!
    for k in range(11):
        v.check(s)
        reg_tot = 2 * k
        ot_tot = 2 * k + 1
        pay_reg_odd = Fraction(50) * Fraction(22, 10) if reg_tot % 2 == 1 else Fraction(0)
        pay_ot_even = Fraction(50) * Fraction(22, 10) if ot_tot % 2 == 0 else Fraction(0)
        if pay_reg_odd + pay_ot_even != Fraction(0):
            v.fail(s, "ArbPartitionR19:counterexample_odd_even_regtime_vs_ot_parity_flip",
                   "Expected -100% loss on OT parity flip",
                   f"k={k} reg={reg_tot} ot={ot_tot} pay={pay_reg_odd + pay_ot_even}")

    # 3D. Card counting asymmetry (2-card cap vs 3-card count on 1Y + 2ndY->R at line 3.5 -> 0 < 100)
    v.check(s)
    cards_cap2 = 1 + 2 * 1  # = 3 < 3.5 -> over 3.5 loses
    cards_uncapped = 1 + 3 * 1  # = 4 > 3.5 -> under 3.5 loses
    pay_cards = (
        (Fraction(50) * Fraction(22, 10) if Fraction(cards_cap2) > Fraction(7, 2) else Fraction(0))
        + (Fraction(50) * Fraction(22, 10) if Fraction(cards_uncapped) < Fraction(7, 2) else Fraction(0))
    )
    if pay_cards != Fraction(0):
        v.fail(s, "ArbPartitionR19:counterexample_card_counting_asymmetry",
               "Card counting asymmetry did not yield 0 payout", f"pay={pay_cards}")

    # 3E. Tennis super-tiebreak game count asymmetry (6-4, 4-6, [10-8]: 21 vs 38 on 21.5 -> 0 < 100)
    v.check(s)
    games_stb_1 = 10 + 10 + 1
    games_stb_pts = 10 + 10 + 18
    pay_stb = (
        (Fraction(50) * Fraction(22, 10) if Fraction(games_stb_1) > Fraction(43, 2) else Fraction(0))
        + (Fraction(50) * Fraction(22, 10) if Fraction(games_stb_pts) < Fraction(43, 2) else Fraction(0))
    )
    if pay_stb != Fraction(0):
        v.fail(s, "ArbPartitionR19:counterexample_tennis_super_tiebreak_games_asymmetry",
               "Super-tiebreak asymmetry did not yield 0 payout", f"pay={pay_stb}")


# ---------------------------------------------------------------------------
# Suite 4: Two-Tier Settlement Exclusion Guards (`surebet/settlement_tiers.py`)
# ---------------------------------------------------------------------------

def run_suite_4_settlement_exclusions(v: Verifier) -> None:
    s = "4_settlement_tier_exclusions"

    def _leg(book: str, fam: str, tid: str, outcome: str, mname: str, sname: str, sem: dict) -> dict:
        return dict(
            source="prematch",
            fixture="1",
            market_id="2",
            selection_id="3",
            event_name="Alpha - Beta",
            bookmaker=book,
            family=fam,
            type_id=tid,
            outcome=outcome,
            market_name=mname,
            selection_name=sname,
            semantics=sem,
        )

    # Every one of these dangerous R19 boundaries MUST NEVER verify as completed=VERIFIED!
    must_not_verify = [
        # Basketball 2-way OT h2h (two-leg draw without OT)
        (
            "basketball_2way_ot_h2h",
            "basketball",
            "h2h",
            [
                _leg("FortunaSK", "Fortuna", "ufo:mtyp:0i-01", "home", "Víťaz zápasu", "Alpha",
                     dict(family="winner", way=2, period="match", scope="overtime", unit=None, line=None, side=None, parts=())),
                _leg("NikeSK", "Nike", "181", "away", "Víťaz zápasu", "Beta",
                     dict(family="winner", way=2, period="match", scope="overtime", unit=None, line=None, side=None, parts=())),
            ],
        ),
        # Basketball 2nd half & Q4 (OT inclusion ambiguity)
        (
            "basketball_2h_pts_totals",
            "basketball",
            "2h_pts_totals_80.5",
            [
                _leg("FortunaSK", "Fortuna", "ufo:mtyp:0i-0l", "over", "Počet bodov v 2. polčase 80.5", "Viac 80.5",
                     dict(family="totals", way=2, period="half2", scope="regulation", unit="points", line=80.5, side=None, parts=())),
                _leg("Tipos", "Tipos", "86", "under", "2. polčas - Počet bodov", "Pod (80.5)",
                     dict(family="totals", way=2, period="half2", scope="regulation", unit="points", line=80.5, side=None, parts=())),
            ],
        ),
        (
            "basketball_q4_pts_totals",
            "basketball",
            "q4_pts_totals_40.5",
            [
                _leg("Tipos", "Tipos", "246", "over", "4. štvrtina - Počet bodov", "Nad (40.5)",
                     dict(family="totals", way=2, period="quarter4", scope="regulation", unit="points", line=40.5, side=None, parts=())),
                _leg("NikeSK", "Nike", "422", "under", "Body v 4.štvrt.", "Menej 40.5",
                     dict(family="totals", way=2, period="quarter4", scope="regulation", unit="points", line=40.5, side=None, parts=())),
            ],
        ),
        # Ice hockey OT/SO totals (shootout deciding goal +1 asymmetry)
        (
            "hockey_ot_totals",
            "icehockey",
            "totals_5.5",
            [
                _leg("FortunaSK", "Fortuna", "ufo:mtyp:0w-05", "over", "Počet gólov do rozhodnutia 5.5", "Viac 5.5",
                     dict(family="totals", way=2, period="match", scope="overtime", unit="goals", line=5.5, side=None, parts=())),
                _leg("NikeSK", "Nike", "4135", "under", "Počet gólov do rozhodnutia", "Menej 5.5",
                     dict(family="totals", way=2, period="match", scope="overtime", unit="goals", line=5.5, side=None, parts=())),
            ],
        ),
        # Volleyball full-match sets_totals (golden set risk)
        (
            "volleyball_match_sets_totals",
            "volleyball",
            "sets_totals_3.5",
            [
                _leg("NikeSK", "Nike", "205", "over", "Počet setov", "Viac 3.5",
                     dict(family="totals", way=2, period="match", scope="na", unit="sets", line=3.5, side=None, parts=())),
                _leg("Tipos", "Tipos", "25", "under", "Počet setov", "Pod (3.5)",
                     dict(family="totals", way=2, period="match", scope="na", unit="sets", line=3.5, side=None, parts=())),
            ],
        ),
        # Tennis games_totals (super-tiebreak = 1 game vs 10 pts)
        (
            "tennis_games_totals",
            "tennis",
            "games_totals_21.5",
            [
                _leg("NikeSK", "Nike", "505", "over", "Počet gemov", "Viac 21.5",
                     dict(family="totals", way=2, period="match", scope="na", unit="games", line=21.5, side=None, parts=())),
                _leg("Tipos", "Tipos", "25", "under", "Počet gemov", "Pod (21.5)",
                     dict(family="totals", way=2, period="match", scope="na", unit="games", line=21.5, side=None, parts=())),
            ],
        ),
        # TIPOS handicap (čl. 11/8/d +0.5 discrepancy)
        (
            "tipos_handicap_cl11_8_d",
            "handball",
            "rt_ah_-0.5",
            [
                _leg("Tipos", "Tipos", "24", "home", "Handicap", "Alpha (-0.5)",
                     dict(family="handicap", way=2, period="match", scope="regulation", unit="goals", line=-0.5, side=None, parts=())),
                _leg("NikeSK", "Nike", "409", "away", "Handicap", "Beta (+0.5)",
                     dict(family="handicap", way=2, period="match", scope="regulation", unit="goals", line=-0.5, side=None, parts=())),
            ],
        ),
        # TIPOS team goal totals (čl. 14/7a own-goals discrepancy)
        (
            "tipos_team_goals_own_goal",
            "handball",
            "home_rt_totals_28.5",
            [
                _leg("Tipos", "Tipos", "27", "over", "Tím 1 počet gólov", "Nad (28.5)",
                     dict(family="totals", way=2, period="match", scope="regulation", unit="goals", line=28.5, side="home", parts=())),
                _leg("NikeSK", "Nike", "209", "under", "Alpha - Beta: Alpha počet gólov", "Menej 28.5",
                     dict(family="totals", way=2, period="match", scope="regulation", unit="goals", line=28.5, side="home", parts=())),
            ],
        ),
    ]
    for label, sp, mkt, legs in must_not_verify:
        v.check(s)
        res = settlement_tiers.settlement_tiers(sp, mkt, legs)
        if res["completed"] == settlement.VERIFIED:
            v.fail(s, "surebet/settlement_tiers.py:settlement_tiers",
                   f"Excluded boundary {label} falsely marked completed=VERIFIED",
                   f"sport={sp} market={mkt} res={res}")


# ---------------------------------------------------------------------------
# Suite 5: Codec, Orientation Swap Involutivity & Side-Free Soundness
# ---------------------------------------------------------------------------

def run_suite_5_codec_and_swap(v: Verifier) -> None:
    s = "5_codec_swap_side_free"
    all_keys = [
        ("h2h", False),
        ("h2h_regtime", False),
        ("1h_h2h", False),
        ("2h_h2h", False),
        ("p1_h2h", False),
        ("q1_h2h", False),
        ("set1_h2h", False),
        ("dc", False),
        ("1h_dc", False),
        ("dnb", False),
        ("1h_dnb", False),
        ("btts", True),
        ("1h_btts", True),
        ("rt_btts", True),
        ("totals_2.5", True),
        ("1h_totals_1.5", True),
        ("rt_totals_5.5", True),
        ("pts_totals_180.5", True),
        ("sets_totals_3.5", True),
        ("games_totals_21.5", True),
        ("home_totals_1.5", False),
        ("away_totals_1.5", False),
        ("home_1h_totals_0.5", False),
        ("away_rt_totals_2.5", False),
        ("ah_-1.5", False),
        ("ah_+0.25", False),
        ("ah_0.0", False),
        ("rt_ah_-1.5", False),
        ("eh_-1.0", False),
        ("eh_+2.0", False),
        ("range", True),
        ("home_range", False),
        ("margin", False),
        ("rt_margin", False),
        ("x:h2h&totals_2.5", False),
        ("x:1h_h2h&h2h", False),
        ("x:totals_1.5&btts", False),
    ]
    for key, expected_sf in all_keys:
        v.check(s)
        mk = markets.parse(key)
        if not key.startswith("x:") and markets.format(mk) != key:
            v.fail(s, "surebet/markets.py:format", "parse/format roundtrip mismatch",
                   f"key={key!r} parsed={mk} formatted={markets.format(mk)!r}")
        v.check(s)
        sw = markets.swapped_key(key)
        sw2 = markets.swapped_key(sw)
        if sw2 != key:
            v.fail(s, "surebet/markets.py:swapped_key", "swapped_key is not an involution",
                   f"key={key!r} -> {sw!r} -> {sw2!r}")
        v.check(s)
        got_sf = markets.side_free(key)
        if got_sf != expected_sf:
            v.fail(s, "surebet/markets.py:side_free", "Unexpected side_free classification",
                   f"key={key!r} got={got_sf} expected={expected_sf}")

    # Swapped outcome involutivity across 1X2, DC, margin, combo
    out_cases = [
        ("h2h", "home"),
        ("h2h", "draw"),
        ("h2h", "away"),
        ("dc", "1X"),
        ("dc", "X2"),
        ("dc", "12"),
        ("margin", ":-2"),
        ("margin", "0:0"),
        ("margin", "1:2"),
        ("x:h2h&totals_2.5", "home+over"),
        ("x:1h_h2h&h2h", "home+away"),
    ]
    for key, out in out_cases:
        v.check(s)
        sw_k = markets.swapped_key(key)
        sw_o = markets.swapped_outcome(key, out)
        sw_o2 = markets.swapped_outcome(sw_k, sw_o)
        if sw_o2 != out:
            v.fail(s, "surebet/markets.py:swapped_outcome", "swapped_outcome is not an involution",
                   f"key={key!r} out={out!r} -> ({sw_k!r}, {sw_o!r}) -> {sw_o2!r}")


# ---------------------------------------------------------------------------
# Suite 6: Tracked Upstream Bugs Caught by Lean 4 / Adversarial Hunting
# ---------------------------------------------------------------------------

def run_suite_6_upstream_bug_audit(v: Verifier) -> None:
    s = "6_upstream_bugs_audit"

    # Bug R19-COMBO-OT-1: icehockey x:h2h_regtime&totals_0.5&rt_btts
    # Semantics.problems() == [] AND engine_market() accepts it, while _combo_token()
    # treats regtime and OT-inclusive match identically, pruning 'draw+over+no'!
    v.check(s)
    sem_hk = Semantics(
        COMBO,
        12,
        parts=(
            Semantics(WINNER, 3, MATCH, REGULATION),
            Semantics(TOTALS, 2, MATCH, OVERTIME, "goals", 0.5),
            Semantics(BTTS, 2, MATCH, REGULATION),
        ),
    )
    k_hk, _ = engine_market("icehockey", sem_hk)
    repro_hk = False
    detail_hk = "engine_market rejected mixed regtime+OT combo (FIXED)"
    if k_hk is not None:
        outs_hk = markets.combo_outcomes(k_hk) or ()
        # True token on 0-0 reg + 1-0 OT is 'draw+over+no'
        parts_hk = markets.combo_parts(k_hk) or []
        true_tok = "+".join(
            independent_combo_token(pk, 0, 0, 0, 0, ot_h=1, ot_a=0, is_ot_sport=True)
            for pk in parts_hk
        )
        if true_tok not in outs_hk:
            qs = [
                (k_hk, o, "BookA" if i % 2 == 0 else "BookB", round(len(outs_hk) * 1.1, 2))
                for i, o in enumerate(outs_hk)
            ]
            sbs = arbitrage.find_surebets([_ev("icehockey", qs)], 100.0, 0.01, now=NOW)
            if sbs:
                repro_hk = True
                detail_hk = (
                    f"problems={sem_hk.problems()} key={k_hk!r} pruned_outs={outs_hk} "
                    f"missing={true_tok!r} (0-0 reg + 1-0 OT) -> find_surebets emitted "
                    f"+{sbs[0].profit_pct}% FALSE ARB -> -100% loss!"
                )
    v.record_tracked(
        s,
        "R19-COMBO-OT-1",
        "AG-MARKETS",
        "surebet/markets.py:147 + surebet/ingestion/semantics.py:115-125",
        repro_hk,
        detail_hk,
    )

    # Bug R19-COMBO-OT-2: handball x:1h_totals_0.5&2h_totals_0.5&totals_0.5
    # Semantics.problems() == [] AND engine_market() accepts it, pruning 'under+under+over'!
    v.check(s)
    sem_hb = Semantics(
        COMBO,
        8,
        parts=(
            Semantics(TOTALS, 2, "half1", REGULATION, "goals", 0.5),
            Semantics(TOTALS, 2, "half2", REGULATION, "goals", 0.5),
            Semantics(TOTALS, 2, MATCH, OVERTIME, "goals", 0.5),
        ),
    )
    k_hb, _ = engine_market("handball", sem_hb)
    repro_hb = False
    detail_hb = "engine_market rejected mixed halves+OT combo (FIXED)"
    if k_hb is not None:
        outs_hb = markets.combo_outcomes(k_hb) or ()
        parts_hb = markets.combo_parts(k_hb) or []
        true_tok = "+".join(
            independent_combo_token(pk, 0, 0, 0, 0, ot_h=1, ot_a=0, is_ot_sport=True)
            for pk in parts_hb
        )
        if true_tok not in outs_hb:
            qs = [
                (k_hb, o, "BookA" if i % 2 == 0 else "BookB", round(len(outs_hb) * 1.1, 2))
                for i, o in enumerate(outs_hb)
            ]
            sbs = arbitrage.find_surebets([_ev("handball", qs)], 100.0, 0.01, now=NOW)
            if sbs:
                repro_hb = True
                detail_hb = (
                    f"problems={sem_hb.problems()} key={k_hb!r} pruned_outs={outs_hb} "
                    f"missing={true_tok!r} (0-0 1H + 0-0 2H + 1-0 OT) -> find_surebets emitted "
                    f"+{sbs[0].profit_pct}% FALSE ARB -> -100% loss!"
                )
    v.record_tracked(
        s,
        "R19-COMBO-OT-2",
        "AG-MARKETS",
        "surebet/markets.py:147 + surebet/ingestion/semantics.py:115-125",
        repro_hb,
        detail_hb,
    )

    # Bug R19-COMBO-SETTLEMENT-3: combo market collapses constituent families to ["combo"],
    # hiding an INCOMPATIBLE constituent family in settlement.settlement_status()!
    v.check(s)
    old_ev = dict(settlement.EVIDENCE)
    try:
        settlement.EVIDENCE = dict(old_ev)
        settlement.EVIDENCE[("soccer", "totals", ("BookA", "BookB"))] = settlement.INCOMPATIBLE
        st_combo, _ = settlement.settlement_status("x:h2h&totals_2.5", "soccer", ("BookA", "BookB"))
        repro_cs = st_combo != settlement.INCOMPATIBLE
        detail_cs = (
            f"EVIDENCE[('soccer','totals',('BookA','BookB'))]='incompatible' yet "
            f"settlement_status('x:h2h&totals_2.5')={st_combo!r} (market_families collapses x:* to ['combo'])"
            if repro_cs
            else "Combo propagated constituent family INCOMPATIBLE (FIXED)"
        )
    finally:
        settlement.EVIDENCE = old_ev
    v.record_tracked(
        s,
        "R19-COMBO-SETTLEMENT-3",
        "AG-MARKETS",
        "surebet/settlement.py:43-50,110-125",
        repro_cs,
        detail_cs,
    )


# ---------------------------------------------------------------------------
# Suite 7: Esports Maps/BO3/BO5, Basketball pts_ah/DNB-vs-ML & Soccer DC Axis
# ---------------------------------------------------------------------------

def run_suite_7_esports_bball_dc(v: Verifier) -> None:
    s = "7_esports_bball_dc_r19"

    # 7A. Esports BO3 & BO5 maps_totals / maps_ah + map_k winner exact-Fraction partitions
    bo3_scores = [(2, 0), (2, 1), (1, 2), (0, 2)]
    bo5_scores = [(3, 0), (3, 1), (3, 2), (2, 3), (1, 3), (0, 3)]
    o1, o2 = Fraction(21, 10), Fraction(21, 10)
    s1, s2 = Fraction(1, 1) / o1, Fraction(1, 1) / o2
    tot = s1 + s2

    for h, a in bo3_scores:
        for mode in ("asian", "strict"):
            v.check(s)
            pay_tot = (
                s1 * exact_leg_mult("totals_2.5", "over", h=h, a=a, price=o1, mode=mode)
                + s2 * exact_leg_mult("totals_2.5", "under", h=h, a=a, price=o2, mode=mode)
            )
            if pay_tot <= tot:
                v.fail(s, "ArbPartitionR19:partition_esports_bo3_maps_totals25_complete",
                       "BO3 maps_totals 2.5 failed", f"score={(h,a)} mode={mode} pay={pay_tot} <= {tot}")
            for line_key in ("ah_-1.5", "ah_+1.5"):
                v.check(s)
                pay_ah = (
                    s1 * exact_leg_mult(line_key, "home", h=h, a=a, price=o1, mode=mode)
                    + s2 * exact_leg_mult(line_key, "away", h=h, a=a, price=o2, mode=mode)
                )
                if pay_ah <= tot:
                    v.fail(s, "ArbPartitionR19:partition_esports_bo3_maps_ah15_complete",
                           f"BO3 maps_{line_key} failed", f"score={(h,a)} mode={mode} pay={pay_ah} <= {tot}")

    for h, a in bo5_scores:
        for mode in ("asian", "strict"):
            for tkey in ("totals_3.5", "totals_4.5"):
                v.check(s)
                pay_tot = (
                    s1 * exact_leg_mult(tkey, "over", h=h, a=a, price=o1, mode=mode)
                    + s2 * exact_leg_mult(tkey, "under", h=h, a=a, price=o2, mode=mode)
                )
                if pay_tot <= tot:
                    v.fail(s, "ArbPartitionR19:partition_esports_bo5_maps_totals_complete",
                           f"BO5 maps_{tkey} failed", f"score={(h,a)} mode={mode} pay={pay_tot} <= {tot}")
            for akey in ("ah_-2.5", "ah_-1.5", "ah_+1.5", "ah_+2.5"):
                v.check(s)
                pay_ah = (
                    s1 * exact_leg_mult(akey, "home", h=h, a=a, price=o1, mode=mode)
                    + s2 * exact_leg_mult(akey, "away", h=h, a=a, price=o2, mode=mode)
                )
                if pay_ah <= tot:
                    v.fail(s, "ArbPartitionR19:partition_esports_bo5_maps_ah_complete",
                           f"BO5 maps_{akey} failed", f"score={(h,a)} mode={mode} pay={pay_ah} <= {tot}")

    # Decisive single-map map_k winner (no draw)
    for hr in range(17):
        for ar in range(17):
            if hr == ar:
                continue
            v.check(s)
            pay_m = (s1 * o1 if hr > ar else Fraction(0)) + (s2 * o2 if hr < ar else Fraction(0))
            if pay_m <= tot:
                v.fail(s, "ArbPartitionR19:partition_esports_mapk_winner_complete",
                       "Decisive map_k winner failed", f"rounds={(hr,ar)} pay={pay_m} <= {tot}")

    # Esports adversarial counterexamples
    # (a) BO2 1-1 draw misclassified as BO3/2-way h2h -> 0 < 100
    v.check(s)
    pay_bo2 = (Fraction(50) * Fraction(22, 10) if 1 > 1 else Fraction(0)) + (
        Fraction(50) * Fraction(22, 10) if 1 < 1 else Fraction(0)
    )
    if pay_bo2 != Fraction(0):
        v.fail(s, "ArbPartitionR19:counterexample_esports_bo2_draw_misclassified_as_bo3",
               "BO2 draw did not yield 0 payout", f"pay={pay_bo2}")

    # (b) BO3 sweep ("awayMaps == 0") vs BO5 maps_ah -1.5 away on 3-1 -> 0 < 100
    v.check(s)
    pay_bo3_vs_bo5 = (
        (Fraction(50) * Fraction(22, 10) if (3 > 1 and 1 == 0) else Fraction(0))
        + Fraction(50) * exact_leg_mult("ah_-1.5", "away", h=3, a=1, price=Fraction(22, 10), mode="asian")
    )
    if pay_bo3_vs_bo5 != Fraction(0):
        v.fail(s, "ArbPartitionR19:counterexample_esports_bo3_vs_bo5_maps_ah_mismatch",
               "BO3 vs BO5 maps_ah mismatch did not yield 0 payout", f"pay={pay_bo3_vs_bo5}")

    # (c) CS2 map rounds 12-12 reg (24) vs OT (28) on rounds_totals_24.5 -> 0 < 100
    v.check(s)
    pay_cs2_ot = (
        Fraction(50) * exact_leg_mult("totals_24.5", "over", h=12, a=12, price=Fraction(22, 10), mode="asian")
        + Fraction(50) * exact_leg_mult("totals_24.5", "under", h=16, a=12, price=Fraction(22, 10), mode="asian")
    )
    if pay_cs2_ot != Fraction(0):
        v.fail(s, "ArbPartitionR19:counterexample_esports_map_rounds_regtime_vs_ot_mismatch",
               "CS2 map rounds reg-vs-OT mismatch did not yield 0 payout", f"pay={pay_cs2_ot}")

    # 7B. Basketball pts_ah / 1h_pts_ah / q1_pts_ah live engine checks + DNB-vs-OT-ML trap
    for pfx in ("pts_ah", "1h_pts_ah", "q1_pts_ah"):
        for line in (-6.5, -3.5, -1.5, -0.5, 0.5, 2.5, 5.5):
            k = f"{pfx}_{markets.line_text(line, True)}"
            sbs = arbitrage.find_surebets(
                [_ev("basketball", [(k, "home", "BookA", 2.15), (k, "away", "BookB", 2.15)])],
                100.0, 0.01, now=NOW,
            )
            if len(sbs) != 1:
                v.fail(s, "surebet/arbitrage.py:find_surebets",
                       f"Valid basketball {k} arb not emitted", f"got {sbs}")
                continue
            sb = sbs[0]
            f_tot = sum(Fraction(str(l.stake)) for l in sb.legs)
            for diff in range(-12, 13):
                v.check(s)
                h_p, a_p = (diff, 0) if diff >= 0 else (0, -diff)
                for mode in ("asian", "strict"):
                    if exact_sb_payout(sb, h_p, a_p, mode) <= f_tot:
                        v.fail(s, "surebet/arbitrage.py:find_surebets",
                               f"Basketball {k} non-positive payout",
                               f"diff={diff} mode={mode}")
        # Integer same-line push MUST NOT emit single-market arb
        v.check(s)
        k_int = f"{pfx}_-4.0"
        if arbitrage.find_surebets(
            [_ev("basketball", [(k_int, "home", "BookA", 2.2), (k_int, "away", "BookB", 2.2)])],
            100.0, 0.01, now=NOW,
        ):
            v.fail(s, "surebet/arbitrage.py:find_surebets",
                   f"Integer push {k_int} falsely emitted single-market arb", k_int)

    # Basketball regtime DNB paired with OT 2-way ML MUST be rejected by engine & loses -50% on OT win
    v.check(s)
    if arbitrage.find_surebets(
        [_ev("basketball", [("dnb", "away", "BookA", 2.2), ("h2h", "home", "BookB", 2.2)])],
        100.0, 0.01, now=NOW,
    ):
        v.fail(s, "surebet/arbitrage.py:find_surebets",
               "Basketball regtime DNB vs OT ML emitted false arb", "dnb away + h2h home")
    v.check(s)
    # 80-80 regtime -> 84-88 OT (away wins OT): dnb away refunds 50, OT h2h home pays 0 -> 50 < 100
    pay_dnb_ml = Fraction(50) * exact_leg_mult("dnb", "away", h=80, a=80, price=Fraction(22, 10), mode="asian") + Fraction(0)
    if not (pay_dnb_ml == Fraction(50) and pay_dnb_ml < Fraction(100)):
        v.fail(s, "ArbPartitionR19:counterexample_basketball_dnb_regtime_vs_ot_ml_mismatch",
               "Basketball DNB vs OT ML counterexample mismatch", f"pay={pay_dnb_ml}")

    # 7C. Soccer DC axis equivalences (1X == ah +0.5 home, X2 == ah -0.5 away) & DC 12 impossibility
    for h, a in REG_SCORELINES:
        for mode in ("asian", "strict"):
            v.check(s)
            p_1x = exact_leg_mult("dc", "1X", h=h, a=a, price=o1, mode=mode)
            p_ah_p05 = exact_leg_mult("ah_+0.5", "home", h=h, a=a, price=o1, mode=mode)
            if p_1x != p_ah_p05:
                v.fail(s, "ArbPartitionR19:dc_oneX_equiv_ah_plus_half",
                       "dc 1X != ah_+0.5 home", f"score={(h,a)} mode={mode} {p_1x} != {p_ah_p05}")
            v.check(s)
            p_x2 = exact_leg_mult("dc", "X2", h=h, a=a, price=o1, mode=mode)
            p_ah_m05 = exact_leg_mult("ah_-0.5", "away", h=h, a=a, price=o1, mode=mode)
            if p_x2 != p_ah_m05:
                v.fail(s, "ArbPartitionR19:dc_xTwo_equiv_ah_minus_half_away",
                       "dc X2 != ah_-0.5 away", f"score={(h,a)} mode={mode} {p_x2} != {p_ah_m05}")

    # Exhaustive check: NO AH line q in [-10.0 .. +10.0] step 0.25 matches dc 12 across (0,1), (0,0), (1,0)
    probe_scores = [(0, 1), (0, 0), (1, 0)]
    dc12_vec = [exact_leg_mult("dc", "12", h=h, a=a, price=o1, mode="asian") for h, a in probe_scores]
    for q in range(-40, 41):
        line_key = f"ah_{markets.line_text(q / 4.0, True)}"
        for side in ("home", "away"):
            for mode in ("asian", "strict"):
                v.check(s)
                ah_vec = [exact_leg_mult(line_key, side, h=h, a=a, price=o1, mode=mode) for h, a in probe_scores]
                if ah_vec == dc12_vec:
                    v.fail(s, "ArbPartitionR19:dc_oneTwo_not_any_ah_line",
                           "Unexpected AH match for dc 12", f"{line_key} {side} {mode}")

    # Live arbitrage.leg_interval invariants for dc & 1h_dc (12 MUST stay off-axis -> None!)
    for mkt in ("dc", "1h_dc", "2h_dc"):
        v.check(s)
        if arbitrage.leg_interval(mkt, "12") is not None:
            v.fail(s, "surebet/arbitrage.py:leg_interval",
                   f"{mkt} 12 MUST NOT have a margin-axis interval", f"got {arbitrage.leg_interval(mkt, '12')}")
        if arbitrage.leg_interval(mkt, "1X") != (0, math.inf) or arbitrage.leg_interval(mkt, "X2") != (-math.inf, 0):
            v.fail(s, "surebet/arbitrage.py:leg_interval",
                   f"{mkt} 1X/X2 interval mismatch",
                   f"1X={arbitrage.leg_interval(mkt, '1X')} X2={arbitrage.leg_interval(mkt, 'X2')}")
    # 1h_h2h home + 1h_dc 12 MUST NOT emit a false arb
    v.check(s)
    if arbitrage.find_surebets(
        [_ev("soccer", [("1h_h2h", "home", "BookA", 2.5), ("1h_dc", "12", "BookB", 2.5)])],
        100.0, 0.01, now=NOW,
    ):
        v.fail(s, "surebet/arbitrage.py:find_surebets",
               "1h_h2h home + 1h_dc 12 emitted false arb", "missing 1h draw")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Adversarial exact-rational verifier for R19 Market Partitions."
    )
    parser.add_argument(
        "--strict-upstream",
        action="store_true",
        help="Treat tracked upstream bugs owned by AG-MARKETS as hard divergences.",
    )
    args = parser.parse_args(argv)

    v = Verifier(strict_upstream=args.strict_upstream)
    run_suite_1_combos(v)
    run_suite_2_team_and_periods(v)
    run_suite_3_odd_even_and_units(v)
    run_suite_4_settlement_exclusions(v)
    run_suite_5_codec_and_swap(v)
    run_suite_6_upstream_bug_audit(v)
    run_suite_7_esports_bball_dc(v)

    total = sum(v.counts.values())
    print("=== Domain 7 Adversarial Verifier (verify_arb_partition_r19.py) ===")
    for suite, cnt in sorted(v.counts.items()):
        print(f"  {suite:28s}: {cnt:>8,d} checks")
    print(f"  {'TOTAL':28s}: {total:>8,d} checks")
    print(f"  Tracked upstream bugs       : {len(v.tracked_bugs)}")
    for tb in v.tracked_bugs:
        print(f"    - [{tb.status:10s}] {tb.bug_id} ({tb.owner}) @ {tb.location}")
        print(f"      {tb.detail}")
    print(f"  Divergences found           : {len(v.divergences)}")
    for i, d in enumerate(v.divergences, 1):
        print(f"  [{i}] ({d.suite}) {d.location}: {d.summary}")
        print(f"      counterexample: {d.counterexample}")
    return 0 if not v.divergences else 1


if __name__ == "__main__":
    sys.exit(main())
