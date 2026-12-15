#!/usr/bin/env python3
"""Adversarial exact-rational (fractions.Fraction) verifier for Domain 1:
Arbitrage Partition Completeness & Settlement Soundness.

Directly imports and attacks the live production modules:
  - surebet/arbitrage.py
  - surebet/settlement.py
  - surebet/settlement_rules.py
  - surebet/settlement_tiers.py
  - surebet/settlement_profiles.py

Strictly local and offline: zero network calls, zero private config access.
Exits 0 iff 0 divergences are found; exits 1 with exact file:line counterexamples otherwise.
"""
from __future__ import annotations

import itertools
import math
import random
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path

# Ensure repository root is importable when invoked as `python3 formal/verify/verify_arb_partition.py`
_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from surebet import (  # noqa: E402
    arbitrage,
    markets,
    settlement,
    settlement_profiles,
    settlement_rules,
    settlement_tiers,
)
from surebet.models import CONFIRMED, Event, Leg, Quote, Surebet  # noqa: E402

T0 = datetime(2030, 1, 1, 18, 0, tzinfo=timezone.utc)
NOW = 1_800_000_000.0

# Complete scoreline spaces
REG_SCORELINES = [(h, a) for h in range(11) for a in range(11)]  # 121 regulation scorelines (0..10 x 0..10)
OT_SCORELINES = (
    [(h, a, False, False) for h in range(11) for a in range(11) if h != a]
    + [(g, g, True, True) for g in range(11)]
    + [(g, g, True, False) for g in range(11)]
)  # 132 OT-resolved scorelines


@dataclass
class Divergence:
    suite: str
    location: str
    summary: str
    counterexample: str


class Verifier:
    def __init__(self) -> None:
        self.counts: Counter[str] = Counter()
        self.divergences: list[Divergence] = []

    def check(self, suite: str) -> None:
        self.counts[suite] += 1

    def fail(self, suite: str, location: str, summary: str, counterexample: str) -> None:
        self.divergences.append(Divergence(suite, location, summary, counterexample))


# ---------------------------------------------------------------------------
# Independent exact-rational settlement oracle (does NOT share code with arbitrage.py)
# ---------------------------------------------------------------------------

def exact_leg_multiplier(
    market: str,
    outcome: str,
    *,
    h: int,
    a: int,
    overtime: bool = False,
    ot_home_win: bool = False,
    price: Fraction,
    mode: str = "asian",
) -> Fraction:
    """Exact Fraction payout multiplier for a single leg on a concrete scoreline.

    mode:
      - 'asian': push returns 1, quarter lines split 50/50 into adjacent .0/.5 halves
      - 'strict': only full win returns price; push / half-win / half-loss return 0
    """
    mk = markets.parse(market)
    diff = h - a
    total = h + a
    if mk.family == "btts":
        both = h > 0 and a > 0
        won = both if outcome == "yes" else (not both)
        return price if won else Fraction(0)
    if mk.family == "h2h":
        if mk.period in arbitrage._LEVEL or outcome == "draw":
            won = {"home": diff > 0, "draw": diff == 0, "away": diff < 0}[outcome]
            return price if won else Fraction(0)
        # 2-way match / OT winner
        home_won = (diff > 0) or (diff == 0 and overtime and ot_home_win)
        away_won = (diff < 0) or (diff == 0 and overtime and not ot_home_win)
        won = home_won if outcome == "home" else away_won
        return price if won else Fraction(0)
    if mk.family == "dc":
        won = {"1X": diff >= 0, "X2": diff <= 0, "12": diff != 0}[outcome]
        return price if won else Fraction(0)
    if mk.family == "dnb":
        if diff == 0:
            return Fraction(0) if mode == "strict" else Fraction(1)
        won = (diff > 0) if outcome == "home" else (diff < 0)
        return price if won else Fraction(0)
    if mk.family == "eh":
        line = Fraction(str(mk.line))
        d = diff + line
        won = {"home": d > 0, "draw": d == 0, "away": d < 0}[outcome]
        return price if won else Fraction(0)
    if mk.family in ("range", "margin"):
        val = total if mk.family == "range" else diff
        lo, hi = markets.role_interval(outcome)
        won = (lo == -math.inf or val >= lo) and (hi == math.inf or val <= hi)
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


def exact_surebet_payout_reg(sb: Surebet, h: int, a: int, mode: str = "asian") -> Fraction:
    return sum(
        (
            Fraction(str(leg.stake))
            * exact_leg_multiplier(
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


def exact_surebet_payout_ot(
    sb: Surebet, h: int, a: int, overtime: bool, ot_home_win: bool, mode: str = "asian"
) -> Fraction:
    return sum(
        (
            Fraction(str(leg.stake))
            * exact_leg_multiplier(
                arbitrage.leg_market(sb.market, leg.outcome),
                leg.outcome,
                h=h,
                a=a,
                overtime=overtime,
                ot_home_win=ot_home_win,
                price=Fraction(str(leg.price)),
                mode=mode,
            )
            for leg in sb.legs
        ),
        Fraction(0),
    )


def _ev(sport: str, quotes: list[tuple[str, str, str, float]], eid: str = "v") -> Event:
    ev = Event(eid, sport, "Liga", "Home", "Away", T0 + timedelta(hours=2))
    for m, o, b, p in quotes:
        ev.add_quote(m, o, Quote(b, p, updated=NOW))
    return ev


# ---------------------------------------------------------------------------
# Suite 1: Exhaustive Scoreline Partition Completeness across ALL Market Types
# ---------------------------------------------------------------------------

def run_suite_1_partitions(v: Verifier) -> None:
    s = "1_partition_completeness"

    # 1A. Core 2-way & 3-way markets verified across ALL 121/132 scorelines in exact Fraction
    core_cases = [
        ("soccer", [("h2h", "home", "BookA", 3.30), ("h2h", "draw", "BookB", 3.40), ("h2h", "away", "BookC", 3.50)], "reg"),
        ("soccer", [("1h_h2h", "home", "BookA", 3.20), ("1h_h2h", "draw", "BookB", 3.20), ("1h_h2h", "away", "BookC", 3.50)], "reg"),
        ("soccer", [("2h_h2h", "home", "BookA", 3.20), ("2h_h2h", "draw", "BookB", 3.20), ("2h_h2h", "away", "BookC", 3.50)], "reg"),
        ("soccer", [("btts", "yes", "BookA", 2.15), ("btts", "no", "BookB", 2.15)], "reg"),
        ("soccer", [("dnb", "home", "BookA", 2.20), ("dc", "X2", "BookB", 2.15)], "reg"),
        ("soccer", [("dnb", "away", "BookA", 2.30), ("dc", "1X", "BookB", 2.05)], "reg"),
        ("icehockey", [("h2h", "home", "BookA", 2.15), ("h2h", "away", "BookB", 2.15)], "ot"),
        ("icehockey", [("h2h_regtime", "home", "BookA", 3.20), ("h2h_regtime", "draw", "BookB", 3.50), ("h2h_regtime", "away", "BookC", 3.30)], "reg"),
        ("icehockey", [("p1_h2h", "home", "BookA", 3.20), ("p1_h2h", "draw", "BookB", 3.20), ("p1_h2h", "away", "BookC", 3.40)], "reg"),
        ("icehockey", [("h2h", "home", "BookA", 1.85), ("dc", "X2", "BookB", 2.40)], "ot"),
        ("icehockey", [("h2h", "away", "BookA", 2.35), ("dc", "1X", "BookB", 1.90)], "ot"),
        ("basketball", [("h2h", "home", "BookA", 2.10), ("h2h", "away", "BookB", 2.10)], "ot"),
        ("basketball", [("q1_h2h", "home", "BookA", 3.20), ("q1_h2h", "draw", "BookB", 3.30), ("q1_h2h", "away", "BookC", 3.40)], "reg"),
        ("tennis", [("h2h", "home", "BookA", 2.12), ("h2h", "away", "BookB", 2.12)], "ot"),
        ("tennis", [("set1_h2h", "home", "BookA", 2.12), ("set1_h2h", "away", "BookB", 2.12)], "ot"),
        ("tabletennis", [("h2h", "home", "BookA", 2.10), ("h2h", "away", "BookB", 2.15)], "ot"),
        ("volleyball", [("h2h", "home", "BookA", 2.10), ("h2h", "away", "BookB", 2.15)], "ot"),
        ("esports", [("h2h", "home", "BookA", 2.10), ("h2h", "away", "BookB", 2.15)], "ot"),
    ]
    # Add European Handicap eh_-4.0 .. eh_+4.0
    for h_line in range(-4, 5):
        k = f"eh_{markets.line_text(float(h_line), True)}"
        core_cases.append(("soccer", [(k, "home", "BookA", 3.30), (k, "draw", "BookB", 3.40), (k, "away", "BookC", 3.50)], "reg"))

    for sport, qs, kind in core_cases:
        sbs = arbitrage.find_surebets([_ev(sport, qs)], 100.0, 0.01, now=NOW)
        if not sbs:
            v.fail(s, "surebet/arbitrage.py:find_surebets", "Expected valid arb not emitted", f"{sport} {qs}")
            continue
        for sb in sbs:
            f_tot = sum(Fraction(str(l.stake)) for l in sb.legs)
            if kind == "reg":
                for h, a in REG_SCORELINES:
                    v.check(s)
                    pay = exact_surebet_payout_reg(sb, h, a, "asian")
                    if pay <= f_tot:
                        v.fail(s, "surebet/arbitrage.py:find_surebets", "Non-positive exact payout on reg scoreline",
                               f"sport={sport} mkt={sb.market} score=({h},{a}) pay={float(pay):.4f} <= {float(f_tot):.4f}")
            else:
                for h, a, ot, otw in OT_SCORELINES:
                    v.check(s)
                    pay = exact_surebet_payout_ot(sb, h, a, ot, otw, "asian")
                    if pay <= f_tot:
                        v.fail(s, "surebet/arbitrage.py:find_surebets", "Non-positive exact payout on OT scoreline",
                               f"sport={sport} mkt={sb.market} score=({h},{a},ot={ot},homeOT={otw}) pay={float(pay):.4f} <= {float(f_tot):.4f}")

    # 1B. Exhaustive ALL Totals pairs in [0.5 .. 4.5] step 0.25 (289 pairs x 121 scorelines x 2 modes)
    totals_lines = [Fraction(k, 4) for k in range(2, 19)]
    for la in totals_lines:
        for lb in totals_lines:
            ka = f"totals_{markets.line_text(float(la))}"
            kb = f"totals_{markets.line_text(float(lb))}"
            sbs = arbitrage.find_surebets(
                [_ev("soccer", [(ka, "over", "BookA", 2.15), (kb, "under", "BookB", 2.15)])],
                100.0, 0.01, now=NOW,
            )
            if not sbs:
                v.check(s)
                continue
            for sb in sbs:
                f_tot = sum(Fraction(str(l.stake)) for l in sb.legs)
                for mode in ("asian", "strict"):
                    for g in range(0, 21):
                        v.check(s)
                        pay = exact_surebet_payout_reg(sb, g, 0, mode)
                        if pay <= f_tot:
                            v.fail(s, "surebet/arbitrage.py:_line_best", "Totals pair non-positive exact payout",
                                   f"{ka}~{kb} mode={mode} goals={g} pay={float(pay):.4f} <= {float(f_tot):.4f}")

    # 1C. Exhaustive ALL Asian Handicap pairs in [-4.5 .. +4.5] step 0.25 (1369 pairs x 21 diffs x 2 modes)
    ah_lines = [Fraction(k, 4) for k in range(-18, 19)]
    for la in ah_lines:
        for lb in ah_lines:
            ka = f"ah_{markets.line_text(float(la), True)}"
            kb = f"ah_{markets.line_text(float(lb), True)}"
            sbs = arbitrage.find_surebets(
                [_ev("soccer", [(ka, "home", "BookA", 2.15), (kb, "away", "BookB", 2.15)])],
                100.0, 0.01, now=NOW,
            )
            if not sbs:
                v.check(s)
                continue
            for sb in sbs:
                f_tot = sum(Fraction(str(l.stake)) for l in sb.legs)
                for mode in ("asian", "strict"):
                    for d in range(-10, 11):
                        v.check(s)
                        h_g, a_g = (d, 0) if d >= 0 else (0, -d)
                        pay = exact_surebet_payout_reg(sb, h_g, a_g, mode)
                        if pay <= f_tot:
                            v.fail(s, "surebet/arbitrage.py:_line_best", "AH pair non-positive exact payout",
                                   f"{ka}~{kb} mode={mode} diff={d} pay={float(pay):.4f} <= {float(f_tot):.4f}")

    # 1D. Adversarial false-arb rejection tests (cross-market traps MUST return [])
    traps = [
        ("same_whole_totals", "soccer", [("totals_2.0", "over", "BookA", 2.2), ("totals_2.0", "under", "BookB", 2.2)]),
        ("same_quarter_totals", "soccer", [("totals_2.25", "over", "BookA", 2.2), ("totals_2.25", "under", "BookB", 2.2)]),
        ("over_2.5_under_2.0_gap", "soccer", [("totals_2.5", "over", "BookA", 2.2), ("totals_2.0", "under", "BookB", 2.2)]),
        ("same_whole_ah", "soccer", [("ah_-1.0", "home", "BookA", 2.2), ("ah_-1.0", "away", "BookB", 2.2)]),
        ("same_quarter_ah", "soccer", [("ah_-0.25", "home", "BookA", 2.2), ("ah_-0.25", "away", "BookB", 2.2)]),
        ("ah_gap_-1.5_vs_-0.5", "soccer", [("ah_-1.5", "home", "BookA", 2.6), ("ah_-0.5", "away", "BookB", 2.6)]),
        ("ah_quarter_gap_-0.75_-0.25", "soccer", [("ah_-0.75", "home", "BookA", 2.2), ("ah_-0.25", "away", "BookB", 2.2)]),
        ("eh_vs_ah_confusion", "soccer", [("eh_-1.0", "home", "BookA", 2.6), ("ah_-1.0", "away", "BookB", 2.6)]),
        ("eh_missing_draw", "soccer", [("eh_-1.0", "home", "BookA", 2.6), ("eh_-1.0", "away", "BookB", 2.6)]),
        ("eh_non_integer", "soccer", [("eh_-1.5", "home", "BookA", 3.5), ("eh_-1.5", "draw", "BookB", 3.5), ("eh_-1.5", "away", "BookC", 3.5)]),
        ("dnb_self_pair", "soccer", [("dnb", "home", "BookA", 2.2), ("dnb", "away", "BookB", 2.2)]),
        ("soccer_h2h_missing_draw", "soccer", [("h2h", "home", "BookA", 2.2), ("h2h", "away", "BookB", 2.2)]),
        ("soccer_1h_h2h_missing_draw", "soccer", [("1h_h2h", "home", "BookA", 2.2), ("1h_h2h", "away", "BookB", 2.2)]),
        ("soccer_2h_h2h_missing_draw", "soccer", [("2h_h2h", "home", "BookA", 2.2), ("2h_h2h", "away", "BookB", 2.2)]),
        ("soccer_h2h_vs_dc", "soccer", [("h2h", "home", "BookA", 2.5), ("dc", "X2", "BookB", 2.5)]),
        ("hockey_p1_missing_draw", "icehockey", [("p1_h2h", "home", "BookA", 2.4), ("p1_h2h", "away", "BookB", 2.4)]),
        ("hockey_rt_vs_ot_totals", "icehockey", [("rt_totals_4.5", "over", "BookA", 2.4), ("totals_5.5", "under", "BookB", 2.4)]),
        ("hockey_rt_vs_ot_ah", "icehockey", [("rt_ah_-0.5", "home", "BookA", 2.4), ("ah_-1.5", "away", "BookB", 2.4)]),
        ("hockey_regtime_h2h_vs_ot", "icehockey", [("h2h_regtime", "home", "BookA", 2.4), ("h2h", "away", "BookB", 2.4)]),
        ("team_vs_match_totals", "soccer", [("home_totals_1.5", "over", "BookA", 2.4), ("totals_2.5", "under", "BookB", 2.4)]),
        ("half_vs_match_totals", "soccer", [("1h_totals_1.5", "over", "BookA", 2.4), ("totals_2.5", "under", "BookB", 2.4)]),
        ("same_family_tipsport", "soccer", [("totals_2.5", "over", "TipsportSK", 2.3), ("totals_2.5", "under", "TipsportCZ", 2.3)]),
    ]
    for name, sport, qs in traps:
        v.check(s)
        sbs = arbitrage.find_surebets([_ev(sport, qs)], 100.0, 0.01, now=NOW)
        if sbs:
            v.fail(s, "surebet/arbitrage.py:find_surebets", f"False arbitrage emitted for trap {name}",
                   f"got {[(x.market, x.profit_pct) for x in sbs]}")

    # 1E. Randomized multi-market axis covers (200 trials, exact Fraction check on all scorelines)
    rng = random.Random(20261215)
    t_lines = [Fraction(k, 4) for k in range(2, 19)]
    a_lines = [Fraction(k, 4) for k in range(-12, 13)]
    for trial in range(200):
        # Soccer count axis (totals + range)
        q_cnt = []
        q_mrg = []
        for book in ("BookA", "BookB", "BookC"):
            for x in rng.sample(t_lines, 4):
                q_cnt.append((f"totals_{markets.line_text(float(x))}", rng.choice(("over", "under")), book, round(rng.uniform(1.4, 3.5), 2)))
            for r in rng.sample(("0:0", "0:1", "1:1", "2:2", "2:3", "3:3", "4:", "5:"), 4):
                q_cnt.append(("range", r, book, round(rng.uniform(2.0, 12.0), 2)))
            for x in rng.sample(a_lines, 4):
                q_mrg.append((f"rt_ah_{markets.line_text(float(x), True)}", rng.choice(("home", "away")), book, round(rng.uniform(1.4, 3.5), 2)))
            for m in rng.sample((":-2", "-1:-1", "0:0", "1:1", "2:2", "3:"), 3):
                q_mrg.append(("rt_margin", m, book, round(rng.uniform(2.2, 9.0), 2)))
            q_mrg.append(("dc", rng.choice(("1X", "X2")), book, round(rng.uniform(1.3, 2.8), 2)))
            q_mrg.append(("dnb", rng.choice(("home", "away")), book, round(rng.uniform(1.5, 3.0), 2)))
            q_mrg.append(("h2h_regtime", rng.choice(("home", "draw", "away")), book, round(rng.uniform(1.8, 5.5), 2)))
        for sp, qs, is_cnt in (("soccer", q_cnt, True), ("icehockey", q_mrg, False)):
            for sb in arbitrage.find_surebets([_ev(sp, qs)], 100.0, 0.01, now=NOW):
                f_tot = sum(Fraction(str(l.stake)) for l in sb.legs)
                for mode in ("asian", "strict"):
                    states = range(0, 15) if is_cnt else range(-10, 11)
                    for st in states:
                        v.check(s)
                        h_g, a_g = (st, 0) if st >= 0 else (0, -st)
                        pay = exact_surebet_payout_reg(sb, h_g, a_g, mode)
                        if pay <= f_tot:
                            v.fail(s, "surebet/arbitrage.py:_axis_covers", "Axis cover non-positive payout",
                                   f"trial={trial} sp={sp} mkt={sb.market} mode={mode} st={st} pay={float(pay):.4f} <= {float(f_tot):.4f}")

    # 1F. Combo market exact partition over all (h1, a1, h2, a2) in (0..4)^4 = 625 half-by-half scorelines
    combo_scores = [(h1, a1, h2, a2) for h1 in range(5) for a1 in range(5) for h2 in range(5) for a2 in range(5)]
    for ck in ("x:h2h&totals_2.5", "x:1h_h2h&h2h", "x:1h_h2h&h2h&totals_1.5", "x:totals_2.5&btts", "x:2h_h2h&2h_btts"):
        outs = markets.combo_outcomes(ck)
        p_each = round(len(outs) * 1.05, 2)
        qs = [(ck, o, "BookA" if i % 2 == 0 else "BookB", p_each) for i, o in enumerate(outs)]
        sbs = arbitrage.find_surebets([_ev("soccer", qs)], 100.0, 0.01, now=NOW)
        if len(sbs) != 1:
            v.fail(s, "surebet/arbitrage.py:required_outcomes", "Combo partition not emitted", f"{ck}: {sbs}")
            continue
        sb = sbs[0]
        f_tot = sum(Fraction(str(l.stake)) for l in sb.legs)
        mks = [markets.parse(p) for p in markets.combo_parts(ck)]
        for sc in combo_scores:
            v.check(s)
            tok = "+".join(markets._combo_token(mk, sc) for mk in mks)
            winners = [l for l in sb.legs if l.outcome == tok]
            if len(winners) != 1:
                v.fail(s, "surebet/markets.py:combo_outcomes", "Combo does not partition scoreline uniquely",
                       f"{ck} sc={sc} tok={tok} winners={len(winners)}")
                break
            pay = Fraction(str(winners[0].stake)) * Fraction(str(winners[0].price))
            if pay <= f_tot:
                v.fail(s, "surebet/arbitrage.py:find_surebets", "Combo payout <= total stake",
                       f"{ck} sc={sc} pay={float(pay):.4f} <= {float(f_tot):.4f}")
                break


    # 1G. Explicit verification of DNB draw-refund bonus and crossot OT double-win bonus in exact Fraction
    ev_dnb = _ev("soccer", [("dnb", "home", "BookA", 2.20), ("dc", "X2", "BookB", 2.15)])
    sb_dnb = [x for x in arbitrage.find_surebets([ev_dnb], 100.0, 0.01, now=NOW) if x.market == "dnb_home"][0]
    f_tot_dnb = sum(Fraction(str(l.stake)) for l in sb_dnb.legs)
    dc_leg = next(l for l in sb_dnb.legs if l.outcome == "X2")
    dc_only = Fraction(str(dc_leg.stake)) * Fraction(str(dc_leg.price))
    for g in range(11):
        v.check(s)
        pay_draw = exact_surebet_payout_reg(sb_dnb, g, g, "asian")
        if pay_draw <= dc_only or pay_draw <= f_tot_dnb:
            v.fail(s, "surebet/arbitrage.py:_cross_dnb", "DNB draw bonus violated",
                   f"score=({g},{g}) pay={pay_draw} dc_only={dc_only} tot={f_tot_dnb}")

    ev_cot = _ev("icehockey", [("h2h", "home", "BookA", 1.85), ("dc", "X2", "BookB", 2.40)])
    sb_cot = [x for x in arbitrage.find_surebets([ev_cot], 100.0, 0.01, now=NOW) if x.market == "crossot_home"][0]
    f_both = sum(Fraction(str(l.stake)) * Fraction(str(l.price)) for l in sb_cot.legs)
    for g in range(11):
        v.check(s)
        pay_ot = exact_surebet_payout_ot(sb_cot, g, g, True, True, "asian")
        if pay_ot != f_both:
            v.fail(s, "surebet/arbitrage.py:_cross_ot", "crossot_home OT double-win bonus violated",
                   f"score=({g},{g},OT=home) pay={pay_ot} != both={f_both}")


# ---------------------------------------------------------------------------
# Suite 2: Float Precision Cliffs vs Exact Fraction in calc_stakes / alternative / find_surebets
# ---------------------------------------------------------------------------

def run_suite_2_float_cliffs(v: Verifier) -> None:
    s = "2_float_precision_cliffs"
    reported_sign_fp = 0
    reported_sign_fn = 0

    def _check_calc(prices: list[float], total: float, rt: float, label: str) -> None:
        nonlocal reported_sign_fp, reported_sign_fn
        v.check(s)
        prof, stakes = arbitrage.calc_stakes(prices, total, rt)
        f_stakes = [Fraction(str(x)) for x in stakes]
        f_prices = [Fraction(str(p)) for p in prices]
        f_tot = sum(f_stakes)
        expected_tot = Fraction(str(round(float(total), 2)))
        if f_tot != expected_tot:
            v.fail(s, "surebet/arbitrage.py:191", "Exact stake sum != rounded total",
                   f"{label} prices={prices} total={total} rt={rt} stakes={stakes} sum={f_tot} != {expected_tot}")
        if any(x < Fraction(1, 100) for x in f_stakes):
            v.fail(s, "surebet/arbitrage.py:219", "Stake below 0.01",
                   f"{label} prices={prices} total={total} rt={rt} stakes={stakes}")
        f_net = min(x * p for x, p in zip(f_stakes, f_prices)) - f_tot
        if prof > 0 and f_net <= 0:
            reported_sign_fp += 1
            if reported_sign_fp <= 5:
                v.fail(s, "surebet/arbitrage.py:163,169,192-196",
                       "Float false positive: calc_stakes profit > 0 while exact Fraction net <= 0",
                       f"{label} prices={prices} total={total} rt={rt} prof={prof!r} exact_net={f_net} stakes={stakes}")
        elif prof >= 0 and f_net < 0:
            reported_sign_fp += 1
            if reported_sign_fp <= 5:
                v.fail(s, "surebet/arbitrage.py:169,196",
                       "Float false non-negative: calc_stakes profit >= 0 while exact Fraction net < 0",
                       f"{label} prices={prices} total={total} rt={rt} prof={prof!r} exact_net={f_net} stakes={stakes}")
        elif prof < 0 and f_net >= 0:
            reported_sign_fn += 1
            if reported_sign_fn <= 5:
                v.fail(s, "surebet/arbitrage.py:169,196",
                       "Float false negative: calc_stakes profit < 0 while exact Fraction net >= 0",
                       f"{label} prices={prices} total={total} rt={rt} prof={prof!r} exact_net={f_net} stakes={stakes}")

    # 2A. Exact decimal break-even complements (sum(1/p) == 1 in exact Fraction!)
    for p1_c in range(101, 300):
        f1 = Fraction(p1_c, 100)
        f2 = f1 / (f1 - 1)
        p1 = p1_c / 100
        for p2 in {float(f2), round(float(f2), 2), round(float(f2), 3)}:
            if p2 <= 1.0:
                continue
            for tot in (1.11, 1.89, 3.57, 3.69, 4.13, 26.0, 27.0, 100.0):
                for rt in (0, 1):
                    _check_calc([p1, p2], tot, rt, "2way_cliff")

    # 2B. Targeted known exact break-even triples & boundary odds
    explicit_cliffs = [
        ([13.5, 1.08], 1.89, 0),
        ([13.5, 1.08], 1.89, 1),
        ([2.25, 1.80], 3.69, 0),
        ([1.02, 51.0], 3.57, 0),
        ([1.05, 21.0], 1.89, 0),
        ([1.04, 26.0], 104.0, 0),
        ([1.3, 4.333333333333333], 26.0, 0),
        ([1.18, 6.555555555555555], 4.13, 0),
        ([111.0, 2.22, 1.85], 1.11, 0),
        ([136.0, 2.72, 1.60], 1.36, 0),
        ([38.5, 15.4, 1.10], 0.77, 0),
        ([1.01, 101.0], 101.0, 0),
        ([1.9999, 2.0001], 100.0, 0),
        ([2.00, 2.00], 100.0, 0),
        ([1.01, 100.0], 100.0, 0),
        ([3.0, 3.0, 3.0], 99.0, 0),
    ]
    for ps, tot, rt in explicit_cliffs:
        _check_calc(ps, tot, rt, "explicit_cliff")

    # 2C. Randomized near-cliff 2..5-way stress test (20,000 cases)
    rng = random.Random(20261216)
    for _ in range(20000):
        n = rng.choice((2, 2, 3, 3, 4, 5))
        ws = [rng.uniform(0.05, 1.0) for _ in range(n)]
        s_w = sum(ws)
        scale = rng.uniform(0.998, 1.002)
        ps = [round(s_w * scale / w, rng.choice((2, 3, 4))) for w in ws]
        if any(p <= 1.0 for p in ps):
            continue
        tot = rng.choice((0.05, 1.0, 1.89, 3.69, 4.13, 17.77, 100.0, 250.0))
        rt = rng.choice((0, 0, 0.1, 0.5, 1))
        if round(tot, 2) < round(n * 0.01, 2):
            continue
        _check_calc(ps, tot, rt, "rand_cliff")

    # 2D. Check alternative() on exact break-even cliff [13.5, 1.08] at total=1.89 (MUST return None!)
    v.check(s)
    ev = _ev("tennis", [
        ("h2h", "home", "BookC", 14.0),
        ("h2h", "home", "BookA", 13.5),
        ("h2h", "away", "BookB", 1.08),
    ])
    top = arbitrage.find_surebets([ev], 1.89, 0.0, now=NOW)[0]
    alt = arbitrage.alternative(top, 1.89, now=NOW)
    if alt is not None:
        f_net = min(Fraction(str(l.stake)) * Fraction(str(l.price)) for l in alt.legs) - sum(Fraction(str(l.stake)) for l in alt.legs)
        if f_net <= 0:
            v.fail(s, "surebet/arbitrage.py:1146-1151",
                   "alternative() emitted false positive on exact break-even cliff",
                   f"prices={[l.price for l in alt.legs]} total=1.89 alt.profit_pct={alt.profit_pct} exact_net={f_net}")

    # 2E. Check find_surebets(min_profit=1e-15) on exact break-even [2.25, 1.80] at total=3.69 (MUST return []!)
    v.check(s)
    ev_be = _ev("tennis", [("h2h", "home", "BookA", 2.25), ("h2h", "away", "BookB", 1.80)])
    sbs_be = arbitrage.find_surebets([ev_be], 3.69, min_profit=1e-15, now=NOW)
    if sbs_be:
        v.fail(s, "surebet/arbitrage.py:169,196,970",
               "find_surebets(min_profit>0) emitted exact break-even pair via float drift",
               f"prices=[2.25, 1.80] total=3.69 sbs={[(x.profit_pct, [l.stake for l in x.legs]) for x in sbs_be]}")


# ---------------------------------------------------------------------------
# Suite 3: allocation_presentation & _leg_payouts Partition Soundness
# ---------------------------------------------------------------------------

def run_suite_3_presentation(v: Verifier) -> None:
    s = "3_allocation_presentation"

    # 3A. Ambiguous 2-way h2h without canonical 2-way sport MUST NOT be market_outcomes / guarantee_safe
    for bad_sport in (None, "soccer", "football", "unknown_sport"):
        v.check(s)
        res = arbitrage.allocation_presentation(
            [{"outcome": "home", "bookmaker": "BookA", "price": 2.2, "stake": 50.0, "market": "h2h"},
             {"outcome": "away", "bookmaker": "BookB", "price": 2.2, "stake": 50.0, "market": "h2h"}],
            sport=bad_sport, settlement="verified", klass=CONFIRMED,
        )
        if res["payout_basis"] == "market_outcomes" or res["guarantee_safe"]:
            v.fail(s, "surebet/arbitrage.py:278-287",
                   "2-way h2h certified market_outcomes/guarantee_safe without canonical 2-way sport",
                   f"sport={bad_sport!r} basis={res['payout_basis']!r} guarantee_safe={res['guarantee_safe']}")

    # 3B. Canonical 2-way sports MUST certify 2-way h2h; 3-way h2h certifies for any sport
    for ok_sport in ("tennis", "tabletennis", "volleyball", "esports", "icehockey", "basketball", "handball"):
        v.check(s)
        res = arbitrage.allocation_presentation(
            [{"outcome": "home", "bookmaker": "BookA", "price": 2.2, "stake": 50.0, "market": "h2h"},
             {"outcome": "away", "bookmaker": "BookB", "price": 2.2, "stake": 50.0, "market": "h2h"}],
            sport=ok_sport, settlement="verified", klass=CONFIRMED,
        )
        if res["payout_basis"] != "market_outcomes" or not res["guarantee_safe"]:
            v.fail(s, "surebet/arbitrage.py:278-287",
                   "Valid canonical 2-way h2h rejected",
                   f"sport={ok_sport!r} basis={res['payout_basis']!r} guarantee_safe={res['guarantee_safe']}")

    # 3C. crossot_ MUST NOT be certified cross_states / guarantee_safe for non-OT sports or sport=None
    for bad_sport in (None, "soccer", "tennis", "tabletennis", "volleyball", "esports", "unknown"):
        v.check(s)
        res = arbitrage.allocation_presentation(
            [{"outcome": "home", "bookmaker": "BookA", "price": 2.2, "stake": 50.0, "market": "h2h"},
             {"outcome": "X2", "bookmaker": "BookB", "price": 2.2, "stake": 50.0, "market": "dc"}],
            sport=bad_sport, market="crossot_home", settlement="verified", klass=CONFIRMED,
        )
        if res["payout_basis"] == "cross_states" or res["guarantee_safe"]:
            v.fail(s, "surebet/arbitrage.py:235-250",
                   "crossot_home certified cross_states/guarantee_safe on non-OT or missing sport",
                   f"sport={bad_sport!r} basis={res['payout_basis']!r} guarantee_safe={res['guarantee_safe']}")

    # 3D. dnb_ MUST NOT be certified cross_states / guarantee_safe for non-draw sports or sport=None
    for bad_sport in (None, "tennis", "tabletennis", "volleyball", "esports", "unknown"):
        v.check(s)
        res = arbitrage.allocation_presentation(
            [{"outcome": "home", "bookmaker": "BookA", "price": 2.2, "stake": 50.0, "market": "dnb"},
             {"outcome": "X2", "bookmaker": "BookB", "price": 2.2, "stake": 50.0, "market": "dc"}],
            sport=bad_sport, market="dnb_home", settlement="verified", klass=CONFIRMED,
        )
        if res["payout_basis"] == "cross_states" or res["guarantee_safe"]:
            v.fail(s, "surebet/arbitrage.py:251-265",
                   "dnb_home certified cross_states/guarantee_safe on non-draw or missing sport",
                   f"sport={bad_sport!r} basis={res['payout_basis']!r} guarantee_safe={res['guarantee_safe']}")

    # 3E. Same integer/quarter lines, gaps, missing legs MUST NEVER yield guarantee_safe=True
    unsafe_cases = [
        ("soccer", "totals_2.0", [("over", "totals_2.0"), ("under", "totals_2.0")]),
        ("soccer", "totals_2.25", [("over", "totals_2.25"), ("under", "totals_2.25")]),
        ("soccer", "ah_-1.0", [("home", "ah_-1.0"), ("away", "ah_-1.0")]),
        ("soccer", "ah_-0.25", [("home", "ah_-0.25"), ("away", "ah_-0.25")]),
        ("soccer", "eh_-1.0", [("home", "eh_-1.0"), ("away", "eh_-1.0")]),
        ("soccer", "dnb", [("home", "dnb"), ("away", "dnb")]),
        ("soccer", "dc", [("1X", "dc"), ("X2", "dc")]),
        ("soccer", "totals_2.5~totals_2.0", [("over", "totals_2.5"), ("under", "totals_2.0")]),
        ("soccer", "ah_-1.5~ah_-0.5", [("home", "ah_-1.5"), ("away", "ah_-0.5")]),
        ("soccer", "1h_h2h", [("home", "1h_h2h"), ("away", "1h_h2h")]),
        ("icehockey", "p1_h2h", [("home", "p1_h2h"), ("away", "p1_h2h")]),
    ]
    for sp, mk, leg_specs in unsafe_cases:
        v.check(s)
        legs = [{"outcome": o, "bookmaker": f"B{i}", "price": 2.3, "stake": 50.0, "market": lm}
                for i, (o, lm) in enumerate(leg_specs)]
        res = arbitrage.allocation_presentation(legs, sport=sp, market=mk, settlement="verified", klass=CONFIRMED)
        if res["guarantee_safe"]:
            v.fail(s, "surebet/arbitrage.py:489", "Unsafe incomplete/push market certified guarantee_safe=True",
                   f"sport={sp} market={mk} res={res}")


# ---------------------------------------------------------------------------
# Suite 4: find_split Parity with Standalone find_surebets
# ---------------------------------------------------------------------------

def run_suite_4_find_split(v: Verifier) -> None:
    s = "4_find_split_parity"
    # 4A. Targeted counterexamples where round_to > 0 beats greedy round_to = 0
    edge_cases = [
        ([1.88, 6.64, 4.48], 1.0, 0.1, 7.64, -3.0),
        ([1.73, 7.51, 5.23], 4.13, 0.1, 10.38, -3.0),
        ([4.13, 6.16, 1.69], 100.0, 1.0, 0.355, -3.0),
    ]
    for prices, tot, rt, main_min, near_min in edge_cases:
        v.check(s)
        ev = _ev("soccer", [
            ("h2h", o, b, p)
            for o, b, p in zip(("home", "draw", "away"), ("BookA", "BookB", "BookC"), prices)
        ])
        m_sp, _ = arbitrage.find_split([ev], tot, main_min, near_min, round_to=rt, now=NOW)
        m_di = arbitrage.find_surebets([ev], tot, main_min, round_to=rt, now=NOW)
        sig = lambda xs: sorted((x.market, x.profit_pct, [l.stake for l in x.legs]) for x in xs)
        if sig(m_sp) != sig(m_di):
            v.fail(s, "surebet/arbitrage.py:1065",
                   "find_split dropped valid round_to surebet returned by find_surebets",
                   f"prices={prices} tot={tot} rt={rt} main_min={main_min} split={sig(m_sp)} direct={sig(m_di)}")

    # 4B. Randomized differential check (500 cases across totals/h2h/ah/cross)
    rng = random.Random(20261217)
    for trial in range(500):
        v.check(s)
        prices = [round(rng.uniform(1.4, 8.0), 2) for _ in range(3)]
        ev = _ev("soccer", [
            ("h2h", o, b, p)
            for o, b, p in zip(("home", "draw", "away"), ("BookA", "BookB", "BookC"), prices)
        ])
        tot = rng.choice((1.0, 4.13, 25.0, 100.0))
        rt = rng.choice((0, 0.1, 0.5, 1.0))
        main_min = rng.choice((0.2, 1.0, 3.0, 8.0))
        m_sp, n_sp = arbitrage.find_split([ev], tot, main_min, -5.0, round_to=rt, now=NOW)
        m_di = arbitrage.find_surebets([ev], tot, main_min, round_to=rt, now=NOW)
        n_di = arbitrage.find_surebets([ev], tot, -5.0, round_to=0, now=NOW)
        sig = lambda xs: sorted((x.market, x.profit_pct, [l.stake for l in x.legs]) for x in xs)
        if sig(m_sp) != sig(m_di) or sig(n_sp) != sig(n_di):
            v.fail(s, "surebet/arbitrage.py:1065",
                   "find_split diverged from find_surebets",
                   f"trial={trial} prices={prices} tot={tot} rt={rt} main_min={main_min} split={sig(m_sp)} direct={sig(m_di)}")
            break


# ---------------------------------------------------------------------------
# Suite 5: Settlement Compatibility, Rulebook & Two-Tier Soundness
# ---------------------------------------------------------------------------

def run_suite_5_settlement(v: Verifier) -> None:
    s = "5_settlement_soundness"

    # 5A. Pairwise INCOMPATIBLE propagation to 3+ bookmaker markets
    old_ev = dict(settlement.EVIDENCE)
    old_enf = settlement.ENFORCED_SCOPES
    try:
        settlement.EVIDENCE = dict(old_ev)
        settlement.EVIDENCE[("soccer", "h2h", ("BookA", "BookC"))] = settlement.INCOMPATIBLE
        settlement.ENFORCED_SCOPES = frozenset({("soccer", "h2h")})
        v.check(s)
        st3, _ = settlement.settlement_status("h2h", "soccer", ("BookA", "BookB", "BookC"))
        if st3 != settlement.INCOMPATIBLE:
            v.fail(s, "surebet/settlement.py:108-113",
                   "3-bookmaker market missed pairwise INCOMPATIBLE status in settlement_status",
                   f"EVIDENCE[('soccer','h2h',('BookA','BookC'))]='incompatible' yet settlement_status(('BookA','BookB','BookC'))={st3!r}")
        v.check(s)
        ev3 = _ev("soccer", [
            ("h2h", "home", "BookA", 3.3),
            ("h2h", "draw", "BookB", 3.3),
            ("h2h", "away", "BookC", 3.3),
        ])
        ops3 = arbitrage.classify_opportunities([ev3], [], 100.0, 1.0, now=NOW)
        if ops3.confirmed or ops3.provisional or ops3.invalid.get("settlement_incompatible", 0) != 1:
            v.fail(s, "surebet/settlement.py:108-113",
                   "classify_opportunities failed to reject 3-bookmaker INCOMPATIBLE surebet as INVALID",
                   f"confirmed={len(ops3.confirmed)} provisional={len(ops3.provisional)} invalid={dict(ops3.invalid)}")
    finally:
        settlement.EVIDENCE = old_ev
        settlement.ENFORCED_SCOPES = old_enf

    # 5B. Missing bookmaker profile MUST NEVER yield VERIFIED in settlement_profiles.pair_status
    old_profs = settlement_profiles.PROFILES
    old_appr = dict(settlement_profiles.APPROVALS)
    try:
        settlement_profiles.PROFILES = (
            settlement_profiles._p("A", "tennis", "h2h", ("test",), retirement="void"),
            settlement_profiles._p("D", "tennis", "h2h", ("test",), retirement="void"),
        )
        settlement_profiles.APPROVALS[("tennis", "h2h", ("A", "B", "D"))] = {
            "approved_by": "auditor", "approved_at": "2030-01-01",
        }
        v.check(s)
        st_miss = settlement_profiles.pair_status("tennis", "h2h", ("A", "B", "D"), ("retirement",))
        if st_miss == settlement.VERIFIED:
            v.fail(s, "surebet/settlement_profiles.py:180-189",
                   "pair_status returned VERIFIED even though bookmaker 'B' has NO profile",
                   f"fams=('A','B','D'), profiled={{'A','D'}}, status={st_miss!r}")
        # Also verify conflict between A and D STILL yields INCOMPATIBLE even when B is missing
        settlement_profiles.PROFILES = (
            settlement_profiles._p("A", "tennis", "h2h", ("test",), retirement="void"),
            settlement_profiles._p("D", "tennis", "h2h", ("test",), retirement="loss"),
        )
        v.check(s)
        st_conf = settlement_profiles.pair_status("tennis", "h2h", ("A", "B", "D"), ("retirement",))
        if st_conf != settlement.INCOMPATIBLE:
            v.fail(s, "surebet/settlement_profiles.py:180-189",
                   "pair_status failed to report INCOMPATIBLE when third bookmaker lacks profile",
                   f"fams=('A','B','D'), A=void, D=loss, status={st_conf!r}")
    finally:
        settlement_profiles.PROFILES = old_profs
        settlement_profiles.APPROVALS.clear()
        settlement_profiles.APPROVALS.update(old_appr)

    # 5C. Multi-family axis markets MUST preserve risk_lines from constituent families
    for mk, sp, must_include in (
        ("dnb=home~rt_margin=0:0~dnb=away", "icehockey", {"regulation_vs_overtime", "postponement"}),
        ("dnb=home~ah_-0.5=away", "soccer", {"regulation_vs_overtime", "postponement"}),
        ("h2h_regtime=home~dc=X2", "icehockey", {"regulation_vs_overtime"}),
    ):
        v.check(s)
        got = set(settlement.risk_lines(mk, sp))
        if not must_include <= got:
            v.fail(s, "surebet/settlement.py:56-65",
                   "Multi-family axis market dropped required settlement risk lines",
                   f"risk_lines({mk!r}, {sp!r})={sorted(got)} missing {sorted(must_include - got)}")

    # 5D. Exhaustive check of settlement_rules.tipos_ah across all quarter lines [-4.5..+4.5] and diffs [-10..10]
    for q in range(-18, 19):
        line = q / 4.0
        for d_score in range(-10, 11):
            for outcome in ("home", "away"):
                v.check(s)
                k = 2.2
                lit = settlement_rules.tipos_ah(d_score, line, outcome, k, assume=False)
                asm = settlement_rules.tipos_ah(d_score, line, outcome, k, assume=True)
                # Literal must NEVER exceed assumed (conservative monotonicity)
                if lit > asm + 1e-12:
                    v.fail(s, "surebet/settlement_rules.py:147-163",
                           "tipos_ah literal multiplier exceeds assumed multiplier",
                           f"x={d_score} line={line} outcome={outcome} lit={lit} asm={asm}")
                # Assumed must match exact Asian settlement multiplier!
                expected_asian = float(
                    exact_leg_multiplier(
                        f"ah_{markets.line_text(line, True)}", outcome,
                        h=d_score if d_score >= 0 else 0,
                        a=0 if d_score >= 0 else -d_score,
                        price=Fraction(str(k)),
                        mode="asian",
                    )
                )
                if abs(asm - expected_asian) > 1e-12:
                    v.fail(s, "surebet/settlement_rules.py:147-163",
                           "tipos_ah(assume=True) diverges from exact Asian settlement",
                           f"x={d_score} line={line} outcome={outcome} asm={asm} expected={expected_asian}")

    # 5E. Adversarial checks on two-tier settlement_tiers()
    sem_t = dict(family="totals", way=2, period="match", scope="regulation", unit="goals", line=62.5, side=None, parts=())
    base = dict(source="prematch", fixture="1", market_id="2", selection_id="3",
                event_name="Alpha - Beta", semantics=sem_t)
    over = dict(base, bookmaker="Tipos", family="Tipos", type_id="25", outcome="over",
                market_name="Celkový počet gólov", selection_name="Nad (62.5)")
    under = dict(base, bookmaker="FortunaSK", family="Fortuna", type_id="ufo:mtyp:0y-05", outcome="under",
                 market_name="Počet gólov v zápase 62.5", selection_name="Menej ako 62.5")
    # Every non-half line in [-4.5..+4.5] step 0.25 MUST NOT verify as completed
    for q in range(-18, 19):
        line = q / 4.0
        if line <= 0:
            continue
        v.check(s)
        sem_l = dict(sem_t, line=line)
        l1 = dict(over, semantics=sem_l, selection_name=f"Nad ({line})")
        l2 = dict(under, semantics=sem_l, market_name=f"Počet gólov v zápase {line}", selection_name=f"Menej ako {line}")
        res = settlement_tiers.settlement_tiers("handball", f"rt_totals_{markets.line_text(line)}", [l1, l2])
        is_half = (q % 4) == 2
        if (not is_half) and res["completed"] == settlement.VERIFIED:
            v.fail(s, "surebet/settlement_tiers.py:152",
                   "Non-half line certified completed=verified in settlement_tiers",
                   f"line={line} res={res}")
        if is_half and res["completed"] != settlement.VERIFIED:
            v.fail(s, "surebet/settlement_tiers.py:152",
                   "Valid half line rejected in settlement_tiers",
                   f"line={line} res={res}")
    # Line mismatch between legs MUST return INCOMPATIBLE
    v.check(s)
    l1_bad = dict(over, semantics=dict(sem_t, line=63.5), selection_name="Nad (63.5)")
    res_mis = settlement_tiers.settlement_tiers("handball", "rt_totals_62.5", [l1_bad, under])
    if res_mis["completed"] != settlement.INCOMPATIBLE:
        v.fail(s, "surebet/settlement_tiers.py:184",
               "Cross-line mismatch not flagged INCOMPATIBLE in settlement_tiers",
               f"res={res_mis}")


def main() -> int:
    v = Verifier()
    run_suite_1_partitions(v)
    run_suite_2_float_cliffs(v)
    run_suite_3_presentation(v)
    run_suite_4_find_split(v)
    run_suite_5_settlement(v)

    total = sum(v.counts.values())
    print("=== Domain 1 Formal Adversarial Verifier (verify_arb_partition.py) ===")
    for suite, cnt in sorted(v.counts.items()):
        print(f"  {suite:28s}: {cnt:>8,d} checks")
    print(f"  {'TOTAL':28s}: {total:>8,d} checks")
    print(f"  Divergences found           : {len(v.divergences)}")
    for i, d in enumerate(v.divergences, 1):
        print(f"  [{i}] ({d.suite}) {d.location}: {d.summary}")
        print(f"      counterexample: {d.counterexample}")
    return 0 if not v.divergences else 1


if __name__ == "__main__":
    sys.exit(main())
