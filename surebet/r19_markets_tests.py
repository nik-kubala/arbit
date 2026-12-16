"""R19 core market taxonomy & arbitrage partition regression tests.

Covers:
  1. P0 combo mixed regulation + overtime false-arb fix (semantics, markets, arbitrage, incremental, presentation).
  2. Soccer 1h_dc / 2h_dc + match dc axis unlock (Option B2) with zero duplication vs _cross_dnb and 6608ac0 intact.
  3. Esports maps unit & map1..5 periods.
  4. 2-way parity family odd_even -> oddeven (no underscore).
  5. Soccer-only corners unit (strictly isolated from goals).

Run: /Users/nkubala/Projekty/surebet-scanner/venv/bin/python -m surebet.r19_markets_tests
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from fractions import Fraction

from . import arbitrage, incremental, markets, notifier
from .ingestion import bridge, contract
from .ingestion.contract import (
    BTTS, COMBO, DOUBLE_CHANCE, DRAW_NO_BET, HANDICAP, MARGIN, MATCH,
    NOT_APPLICABLE, ODD_EVEN, OVERTIME, RANGE, REGULATION, SNAPSHOT, TOTALS,
    WINNER, Batch, Fixture, Health, Market, Selection, Semantics,
)
from .ingestion.semantics import engine_market
from .ingestion.store import OddsStore
from .models import CONFIRMED, Event, Quote

T0 = datetime(2030, 1, 1, 18, 0, tzinfo=timezone.utc)
NOW = 1_800_000_000.0


def _ev(sport: str, quotes: list[tuple[str, str, str, float]], eid: str = "r19") -> Event:
    ev = Event(eid, sport, "Liga", "Domáci", "Hostia", T0 + timedelta(hours=2))
    for m, o, b, p in quotes:
        ev.add_quote(m, o, Quote(b, p, updated=NOW))
    return ev


def _sig(sbs) -> list:
    return sorted((sb.market, sb.profit_pct, [(l.outcome, l.bookmaker, l.price, l.stake) for l in sb.legs]) for sb in sbs)


def _verified(sb):
    sb.settlement = "verified"
    sb.klass = CONFIRMED
    return sb


def _assert_split_and_memo_parity(events: list[Event], total: float = 100.0, main_min: float = 0.01,
                                  round_to: float = 0) -> list:
    direct = arbitrage.find_surebets(events, total, main_min, round_to=round_to, now=NOW)
    split_main, _ = arbitrage.find_split(events, total, main_min, -5.0, round_to=round_to, now=NOW)
    assert _sig(split_main) == _sig(direct), (split_main, direct)
    memo = incremental.ArbMemo(check_every=1)
    inc1 = memo.find_surebets(events, total, main_min, round_to=round_to, now=NOW)
    inc2 = memo.find_surebets(events, total, main_min, round_to=round_to, now=NOW)
    assert _sig(inc1) == _sig(direct) and _sig(inc2) == _sig(direct), (inc1, direct)
    assert memo.mismatches == 0 and memo.failures == 0
    return direct


# ------------------------------------------------------------------ 1. P0 combo reg + OT false-arb fix

def test_p0_combo_mixed_reg_ot_rejected() -> None:
    # Hockey: h2h_regtime (REG) + totals_0.5 (OT) + rt_btts (REG)
    sem_hockey_mixed = Semantics(COMBO, 12, parts=(
        Semantics(WINNER, 3, MATCH, REGULATION),
        Semantics(TOTALS, 2, MATCH, OVERTIME, "goals", 0.5),
        Semantics(BTTS, 2, MATCH, REGULATION),
    ))
    key, why = engine_market("icehockey", sem_hockey_mixed)
    assert key is None and why and "overtime" in why.lower(), (key, why)

    # Handball: 1h_totals_0.5 (REG) + 2h_totals_0.5 (REG) + totals_0.5 (OT)
    sem_handball_mixed = Semantics(COMBO, 8, parts=(
        Semantics(TOTALS, 2, "half1", REGULATION, "goals", 0.5),
        Semantics(TOTALS, 2, "half2", REGULATION, "goals", 0.5),
        Semantics(TOTALS, 2, MATCH, OVERTIME, "goals", 0.5),
    ))
    key2, why2 = engine_market("handball", sem_handball_mixed)
    assert key2 is None and why2, (key2, why2)

    # All-OT combo also rejected in engine_market
    sem_hockey_all_ot = Semantics(COMBO, 4, parts=(
        Semantics(TOTALS, 2, MATCH, OVERTIME, "goals", 5.5),
        Semantics(BTTS, 2, MATCH, OVERTIME),
    ))
    assert engine_market("icehockey", sem_hockey_all_ot)[0] is None

    # Direct markets.combo_outcomes guards (must NOT prune reachable OT outcomes!)
    hk = "x:h2h_regtime&totals_0.5&rt_btts"
    outs_hk_none = markets.combo_outcomes(hk)
    outs_hk_ice = markets.combo_outcomes(hk, sport="icehockey")
    assert outs_hk_none is not None and len(outs_hk_none) == 12 and "draw+over+no" in outs_hk_none, outs_hk_none
    assert outs_hk_ice == outs_hk_none

    # Direct find_surebets with the 6 falsely-pruned legs MUST return [] (no +9.96% false arb!)
    pruned6 = ("home+over+yes", "home+over+no", "draw+over+yes", "draw+under+no", "away+over+yes", "away+over+no")
    ev_hk = _ev("icehockey", [(hk, o, "BookA" if i % 2 == 0 else "BookB", 6.6) for i, o in enumerate(pruned6)])
    assert _assert_split_and_memo_parity([ev_hk]) == []
    pres_hk = arbitrage.allocation_presentation(
        [{"outcome": o, "bookmaker": "BookA" if i % 2 == 0 else "BookB", "price": 6.6, "stake": 16.67, "market": hk}
         for i, o in enumerate(pruned6)],
        sport="icehockey", market=hk, settlement="verified", klass=CONFIRMED,
    )
    assert pres_hk["payout_basis"] == "legs_only" and pres_hk["guarantee_safe"] is False, pres_hk

    # Handball 1h+2h+match(OT): sport-aware guard returns full 8 outcomes (includes under+under+over)
    hb = "x:1h_totals_0.5&2h_totals_0.5&totals_0.5"
    outs_hb = markets.combo_outcomes(hb, sport="handball")
    assert outs_hb is not None and len(outs_hb) == 8 and "under+under+over" in outs_hb, outs_hb
    pruned4 = ("over+over+over", "over+under+over", "under+over+over", "under+under+under")
    ev_hb = _ev("handball", [(hb, o, "BookA" if i % 2 == 0 else "BookB", 4.5) for i, o in enumerate(pruned4)])
    assert _assert_split_and_memo_parity([ev_hb]) == []

    # Presentation fail-closed on sport=None or unknown sport for pruned match-period combo
    for bad_sp in (None, "handball", "unknown_sport"):
        pres_hb = arbitrage.allocation_presentation(
            [{"outcome": o, "bookmaker": "BookA" if i % 2 == 0 else "BookB", "price": 4.5, "stake": 25.0, "market": hb}
             for i, o in enumerate(pruned4)],
            sport=bad_sp, market=hb, settlement="verified", klass=CONFIRMED,
        )
        assert pres_hb["payout_basis"] == "legs_only" and pres_hb["guarantee_safe"] is False, (bad_sp, pres_hb)

    # Soccer (overtime=False) STILL prunes the exact same key to 4 valid outcomes and emits real arb
    outs_soc = markets.combo_outcomes(hb, sport="soccer")
    assert outs_soc == pruned4, outs_soc
    ev_soc = _ev("soccer", [(hb, o, "BookA" if i % 2 == 0 else "BookB", 4.5) for i, o in enumerate(pruned4)], eid="soc")
    sbs_soc = _assert_split_and_memo_parity([ev_soc])
    assert len(sbs_soc) == 1 and sbs_soc[0].market == hb and len(sbs_soc[0].legs) == 4
    pres_soc = arbitrage.allocation_presentation(_verified(sbs_soc[0]))
    assert pres_soc["payout_basis"] == "market_outcomes" and pres_soc["guarantee_safe"] is True, pres_soc

    # Same ArbMemo instance handling BOTH soccer and handball with identical market key!
    memo = incremental.ArbMemo(check_every=1)
    both = memo.find_surebets([ev_hb, ev_soc], 100.0, 0.01, now=NOW)
    assert [sb.event.sport for sb in both] == ["soccer"] and memo.mismatches == 0

    # Pure regulation hockey combo STILL works (no "match" part!)
    sem_hockey_reg = Semantics(COMBO, 12, parts=(
        Semantics(WINNER, 3, MATCH, REGULATION),
        Semantics(TOTALS, 2, MATCH, REGULATION, "goals", 0.5),
        Semantics(BTTS, 2, MATCH, REGULATION),
    ))
    k_reg, why_reg = engine_market("icehockey", sem_hockey_reg)
    assert (k_reg, why_reg) == ("x:h2h_regtime&rt_totals_0.5&rt_btts", None)
    assert markets.combo_outcomes(k_reg, sport="icehockey") == pruned6
    ev_hk_reg = _ev("icehockey", [(k_reg, o, "BookA" if i % 2 == 0 else "BookB", 6.6) for i, o in enumerate(pruned6)])
    assert len(_assert_split_and_memo_parity([ev_hk_reg])) == 1


# ------------------------------------------------------------------ 2. Soccer dc axis unlock (Option B2)

def _exact_diff_payout(sb, diff: int) -> Fraction:
    total = Fraction(0)
    for leg in sb.legs:
        lm = arbitrage.leg_market(sb.market, leg.outcome)
        mk = markets.parse(lm)
        st = Fraction(str(leg.stake))
        pr = Fraction(str(leg.price))
        if mk.family == "dc":
            won = (diff >= 0) if leg.outcome == "1X" else (diff <= 0)
            total += st * pr if won else Fraction(0)
        elif mk.family == "dnb":
            won = (diff > 0) if leg.outcome == "home" else (diff < 0)
            total += st * pr if won else Fraction(0)  # strict (push=0) lower bound
        elif mk.family == "ah":
            d = (diff + Fraction(str(mk.line))) if leg.outcome == "home" else -(diff + Fraction(str(mk.line)))
            total += st * pr if d > 0 else Fraction(0)
        elif mk.family == "eh":
            d = diff + Fraction(str(mk.line))
            won = {"home": d > 0, "draw": d == 0, "away": d < 0}[leg.outcome]
            total += st * pr if won else Fraction(0)
        elif mk.family == "margin":
            lo, hi = markets.role_interval(leg.outcome)
            if lo <= diff <= hi:
                total += st * pr
        else:
            raise AssertionError(f"Unexpected family {lm}")
    return total


def test_soccer_dc_axis_unlock() -> None:
    positive_cases = [
        ("1h_dnb+1h_dc", [("1h_dnb", "home", "BookA", 2.20), ("1h_dc", "X2", "BookB", 2.15)], "1h_dnb=home~1h_dc=X2"),
        ("1h_dnb_away+1h_dc_1X", [("1h_dnb", "away", "BookA", 2.30), ("1h_dc", "1X", "BookB", 2.05)], "1h_dc=1X~1h_dnb=away"),
        ("2h_dnb+2h_dc", [("2h_dnb", "home", "BookA", 2.25), ("2h_dc", "X2", "BookB", 2.10)], "2h_dnb=home~2h_dc=X2"),
        ("1h_ah+1h_dc", [("1h_ah_-0.5", "home", "BookA", 2.20), ("1h_dc", "X2", "BookB", 2.10)], "1h_ah_-0.5=home~1h_dc=X2"),
        ("match_ah+dc", [("ah_-0.5", "home", "BookA", 2.20), ("dc", "X2", "BookB", 2.10)], "ah_-0.5=home~dc=X2"),
        ("match_eh0+dc", [("eh_0.0", "home", "BookA", 2.20), ("dc", "X2", "BookB", 2.10)], "eh_0.0=home~dc=X2"),
        ("match_eh-1+draw+dc", [
            ("eh_-1.0", "home", "BookA", 3.60), ("eh_-1.0", "draw", "BookB", 4.20), ("dc", "X2", "BookA", 2.30)
        ], "eh_-1.0=home~eh_-1.0=draw~dc=X2"),
    ]
    for label, qs, want_mkt in positive_cases:
        ev = _ev("soccer", qs, eid=label)
        sbs = _assert_split_and_memo_parity([ev], round_to=1)
        assert [sb.market for sb in sbs] == [want_mkt], (label, [sb.market for sb in sbs])
        sb = sbs[0]
        f_tot = sum(Fraction(str(l.stake)) for l in sb.legs)
        for diff in range(-10, 11):
            assert _exact_diff_payout(sb, diff) > f_tot, (label, diff)
        pres = arbitrage.allocation_presentation(_verified(sb))
        assert pres["payout_basis"] == "full_win_floor" and pres["guarantee_safe"] is True, (label, pres)

    # Match soccer dnb + dc MUST emit ONLY dnb_home (NO duplicate dnb=home~dc=X2!)
    ev_dnb = _ev("soccer", [("dnb", "home", "BookA", 2.20), ("dc", "X2", "BookB", 2.15)], eid="dnb_nodup")
    sbs_dnb = _assert_split_and_memo_parity([ev_dnb], round_to=1)
    assert [sb.market for sb in sbs_dnb] == ["dnb_home"], [sb.market for sb in sbs_dnb]

    # Negative traps MUST return []
    traps = {
        "soccer_h2h_vs_dc": [("h2h", "home", "BookA", 2.5), ("dc", "X2", "BookB", 2.5)],
        "soccer_1h_h2h_vs_1h_dc": [("1h_h2h", "home", "BookA", 2.5), ("1h_dc", "X2", "BookB", 2.5)],
        "soccer_2h_h2h_vs_2h_dc": [("2h_h2h", "home", "BookA", 2.5), ("2h_dc", "X2", "BookB", 2.5)],
        "dc_self_pair": [("dc", "1X", "BookA", 2.5), ("dc", "X2", "BookB", 2.5)],
        "1h_dc_self_pair": [("1h_dc", "1X", "BookA", 2.5), ("1h_dc", "X2", "BookB", 2.5)],
        "wrong_period_1h_2h": [("1h_dnb", "home", "BookA", 2.5), ("2h_dc", "X2", "BookB", 2.5)],
        "period_vs_match": [("1h_dnb", "home", "BookA", 2.5), ("dc", "X2", "BookB", 2.5)],
        "eh_-1_gap_at_1": [("eh_-1.0", "home", "BookA", 2.5), ("dc", "X2", "BookB", 2.5)],
        "corners_ah_vs_goals_dc": [("corners_ah_-0.5", "home", "BookA", 2.5), ("dc", "X2", "BookB", 2.5)],
    }
    for name, qs in traps.items():
        assert _assert_split_and_memo_parity([_ev("soccer", qs, eid=name)]) == [], name

    # Standalone dc / 1h_dc MUST NOT certify guarantee_safe=True
    for mk_dc, leg_mk in (("dc", "dc"), ("1h_dc", "1h_dc"), ("dc=1X~dc=X2", "dc")):
        pres_dc = arbitrage.allocation_presentation(
            [{"outcome": "1X", "bookmaker": "BookA", "price": 2.3, "stake": 50.0, "market": leg_mk},
             {"outcome": "X2", "bookmaker": "BookB", "price": 2.3, "stake": 50.0, "market": leg_mk}],
            sport="soccer", market=mk_dc, settlement="verified", klass=CONFIRMED,
        )
        assert pres_dc["payout_basis"] == "legs_only" and pres_dc["guarantee_safe"] is False, (mk_dc, pres_dc)


# ------------------------------------------------------------------ 3. oddeven (2-way parity)

def test_oddeven_family() -> None:
    # Contract validation
    ok_sem = Semantics(ODD_EVEN, 2, MATCH, REGULATION, unit="goals")
    assert ok_sem.problems() == [] and ok_sem.roles() == ("odd", "even")
    assert Semantics(ODD_EVEN, 3, unit="goals").problems()
    assert Semantics(ODD_EVEN, 2, unit=None).problems()
    assert Semantics(ODD_EVEN, 2, unit="goals", line=2.5).problems()
    assert Semantics(ODD_EVEN, 2, unit="goals", side="bad").problems()
    assert contract._sem_in(contract._sem_out(ok_sem)) == ok_sem

    # Engine keys across sports/units/periods/sides
    key_cases = [
        ("soccer", Semantics(ODD_EVEN, 2, MATCH, REGULATION, unit="goals"), "oddeven"),
        ("soccer", Semantics(ODD_EVEN, 2, "half1", REGULATION, unit="goals"), "1h_oddeven"),
        ("soccer", Semantics(ODD_EVEN, 2, MATCH, REGULATION, unit="goals", side="home"), "home_oddeven"),
        ("soccer", Semantics(ODD_EVEN, 2, MATCH, REGULATION, unit="corners"), "corners_oddeven"),
        ("icehockey", Semantics(ODD_EVEN, 2, MATCH, REGULATION, unit="goals"), "rt_oddeven"),
        ("icehockey", Semantics(ODD_EVEN, 2, MATCH, OVERTIME, unit="goals"), "oddeven"),
        ("icehockey", Semantics(ODD_EVEN, 2, "period1", REGULATION, unit="goals"), "p1_oddeven"),
        ("basketball", Semantics(ODD_EVEN, 2, MATCH, OVERTIME, unit="points"), "pts_oddeven"),
        ("basketball", Semantics(ODD_EVEN, 2, MATCH, REGULATION, unit="points"), "rt_pts_oddeven"),
        ("tennis", Semantics(ODD_EVEN, 2, MATCH, NOT_APPLICABLE, unit="games"), "games_oddeven"),
        ("tennis", Semantics(ODD_EVEN, 2, MATCH, NOT_APPLICABLE, unit="sets"), "sets_oddeven"),
        ("esports", Semantics(ODD_EVEN, 2, MATCH, NOT_APPLICABLE, unit="maps"), "maps_oddeven"),
    ]
    for sp, sem, want in key_cases:
        assert sem.problems() == [], (sp, sem)
        assert engine_market(sp, sem) == (want, None), (sp, sem, engine_market(sp, sem))
        mk = markets.parse(want)
        assert mk.family == "oddeven" and "_" not in mk.family and markets.format(mk) == want
        assert markets.swapped_key(markets.swapped_key(want)) == want

    assert markets.side_free("oddeven") is True and markets.side_free("corners_oddeven") is True
    assert markets.side_free("home_oddeven") is False
    assert markets.swapped_key("home_oddeven") == "away_oddeven"
    assert markets.swapped_outcome("oddeven", "odd") == "odd"
    assert arbitrage.axis_dim("soccer", "oddeven") is None

    # Rejected engine_market cases
    for sp, sem in (
        ("tennis", Semantics(ODD_EVEN, 2, "set1", NOT_APPLICABLE, unit="sets")),
        ("tennis", Semantics(ODD_EVEN, 2, MATCH, NOT_APPLICABLE, unit="sets", side="home")),
        ("esports", Semantics(ODD_EVEN, 2, "map1", NOT_APPLICABLE, unit="maps")),
        ("esports", Semantics(ODD_EVEN, 2, MATCH, NOT_APPLICABLE, unit="maps", side="home")),
        ("soccer", Semantics(ODD_EVEN, 2, MATCH, OVERTIME, unit="goals")),
    ):
        assert engine_market(sp, sem)[0] is None, (sp, sem)

    # Positive 2-way arb + presentation
    ev = _ev("soccer", [("oddeven", "odd", "BookA", 2.15), ("oddeven", "even", "BookB", 2.15)])
    sbs = _assert_split_and_memo_parity([ev], round_to=1)
    assert [sb.market for sb in sbs] == ["oddeven"]
    pres = arbitrage.allocation_presentation(_verified(sbs[0]))
    assert pres["payout_basis"] == "market_outcomes" and pres["guarantee_safe"] is True, pres

    # Negative traps
    traps = [
        ("partial_1leg", "soccer", [("oddeven", "odd", "BookA", 2.5)]),
        ("rt_vs_ot", "icehockey", [("rt_oddeven", "odd", "BookA", 2.5), ("oddeven", "even", "BookB", 2.5)]),
        ("goals_vs_corners", "soccer", [("oddeven", "odd", "BookA", 2.5), ("corners_oddeven", "even", "BookB", 2.5)]),
        ("team_vs_match", "soccer", [("home_oddeven", "odd", "BookA", 2.5), ("oddeven", "even", "BookB", 2.5)]),
        ("half_vs_match", "soccer", [("1h_oddeven", "odd", "BookA", 2.5), ("oddeven", "even", "BookB", 2.5)]),
        ("same_family", "soccer", [("oddeven", "odd", "TipsportSK", 2.5), ("oddeven", "even", "TipsportCZ", 2.5)]),
    ]
    for name, sp, qs in traps:
        assert _assert_split_and_memo_parity([_ev(sp, qs, eid=name)]) == [], name

    pres_partial = arbitrage.allocation_presentation(
        [{"outcome": "odd", "bookmaker": "BookA", "price": 2.2, "stake": 50.0, "market": "oddeven"},
         {"outcome": "odd", "bookmaker": "BookB", "price": 2.2, "stake": 50.0, "market": "oddeven"}],
        sport="soccer", market="oddeven", settlement="verified", klass=CONFIRMED,
    )
    assert pres_partial["payout_basis"] == "legs_only" and pres_partial["guarantee_safe"] is False

    # End-to-end store -> bridge -> arb for oddeven
    store = OddsStore(clock=lambda: NOW)
    m = Market("m1", "Pár/Nepár", (Selection("s1", "Nepárny", 2.15, role="odd"),
                                   Selection("s2", "Párny", 1.80, role="even")),
               type_id="oe", semantics=ok_sem, confirmed_at=NOW, max_age=60.0)
    fx = Fixture("f1", "A - B", "1", NOW, 60.0, (m,), sport="soccer", home="A", away="B", start=NOW + 3600)
    store.apply(Batch("BookA", "prematch", "e1", 1, SNAPSHOT, NOW, Health(True, "ok", (), 60.0), fixtures=(fx,)))
    evs, rep = bridge.export(store, "BookA", False, NOW)
    assert len(evs) == 1 and "oddeven" in evs[0].markets and not rep.market_rejections


# ------------------------------------------------------------------ 4. soccer corners unit

def test_soccer_corners_unit() -> None:
    good = [
        (Semantics(TOTALS, 2, MATCH, REGULATION, "corners", 9.5), "corners_totals_9.5"),
        (Semantics(TOTALS, 2, "half1", REGULATION, "corners", 4.5), "1h_corners_totals_4.5"),
        (Semantics(TOTALS, 2, MATCH, REGULATION, "corners", 4.5, "home"), "home_corners_totals_4.5"),
        (Semantics(TOTALS, 2, "half2", REGULATION, "corners", 2.5, "away"), "away_2h_corners_totals_2.5"),
        (Semantics(HANDICAP, 2, MATCH, REGULATION, "corners", -1.5), "corners_ah_-1.5"),
        (Semantics(HANDICAP, 3, MATCH, REGULATION, "corners", -1.0), "corners_eh_-1.0"),
        (Semantics(ODD_EVEN, 2, MATCH, REGULATION, "corners"), "corners_oddeven"),
        (Semantics(RANGE, 1, MATCH, REGULATION, "corners"), "corners_range"),
        (Semantics(MARGIN, 1, MATCH, REGULATION, "corners"), "corners_margin"),
    ]
    for sem, want in good:
        assert sem.problems() == [], sem
        assert engine_market("soccer", sem) == (want, None), (sem, engine_market("soccer", sem))
        assert markets.format(markets.parse(want)) == want
        assert markets.swapped_key(markets.swapped_key(want)) == want

    assert markets.swapped_key("home_corners_totals_4.5") == "away_corners_totals_4.5"
    assert markets.swapped_key("corners_ah_-1.5") == "corners_ah_+1.5"
    assert markets.side_free("corners_totals_9.5") is True
    assert markets.side_free("home_corners_totals_4.5") is False
    assert markets.side_free("corners_ah_-1.5") is False

    # Rejected non-soccer / OT / out-of-range
    for sp, sem in (
        ("icehockey", Semantics(TOTALS, 2, MATCH, REGULATION, "corners", 9.5)),
        ("basketball", Semantics(TOTALS, 2, MATCH, REGULATION, "corners", 9.5)),
        ("handball", Semantics(TOTALS, 2, MATCH, REGULATION, "corners", 9.5)),
        ("tennis", Semantics(TOTALS, 2, MATCH, NOT_APPLICABLE, "corners", 9.5)),
        ("esports", Semantics(TOTALS, 2, MATCH, NOT_APPLICABLE, "corners", 9.5)),
        ("soccer", Semantics(TOTALS, 2, MATCH, OVERTIME, "corners", 9.5)),
        ("soccer", Semantics(TOTALS, 2, MATCH, REGULATION, "corners", 40.5)),
    ):
        assert engine_market(sp, sem)[0] is None, (sp, sem)

    # Positive corners arbs (totals, AH, line pair)
    ev_c = _ev("soccer", [
        ("corners_totals_9.5", "over", "BookA", 2.15), ("corners_totals_9.5", "under", "BookB", 2.15),
        ("corners_ah_-1.5", "home", "BookA", 2.20), ("corners_ah_-1.5", "away", "BookB", 2.10),
    ])
    sbs_c = _assert_split_and_memo_parity([ev_c], round_to=1)
    assert {sb.market for sb in sbs_c} == {"corners_totals_9.5", "corners_ah_-1.5"}

    ev_lp = _ev("soccer", [
        ("corners_totals_9.0", "over", "BookA", 2.15), ("corners_totals_9.5", "under", "BookB", 2.15),
    ])
    sbs_lp = _assert_split_and_memo_parity([ev_lp], round_to=1)
    assert [sb.market for sb in sbs_lp] == ["corners_totals_9.0~corners_totals_9.5"]

    # Negative corners traps (strict isolation from goals, sign, integer push)
    traps = {
        "corners_vs_goals_totals": [("corners_totals_9.5", "over", "BookA", 2.5), ("totals_9.5", "under", "BookB", 2.5)],
        "corners_vs_goals_linepair": [("corners_totals_9.0", "over", "BookA", 2.5), ("totals_9.5", "under", "BookB", 2.5)],
        "corners_vs_goals_ah": [("corners_ah_-1.5", "home", "BookA", 2.5), ("ah_-1.5", "away", "BookB", 2.5)],
        "corners_ah_inverted_sign": [("corners_ah_-1.5", "home", "BookA", 2.5), ("corners_ah_+1.5", "away", "BookB", 2.5)],
        "corners_whole_push": [("corners_totals_9.0", "over", "BookA", 2.5), ("corners_totals_9.0", "under", "BookB", 2.5)],
        "corners_ah_whole_push": [("corners_ah_-1.0", "home", "BookA", 2.5), ("corners_ah_-1.0", "away", "BookB", 2.5)],
    }
    for name, qs in traps.items():
        assert _assert_split_and_memo_parity([_ev("soccer", qs, eid=name)]) == [], name


# ------------------------------------------------------------------ 5. esports maps & map1..5

def test_esports_maps() -> None:
    good = [
        (Semantics(WINNER, 2, "map1", NOT_APPLICABLE), "map1_h2h"),
        (Semantics(WINNER, 2, "map5", NOT_APPLICABLE), "map5_h2h"),
        (Semantics(TOTALS, 2, MATCH, NOT_APPLICABLE, "maps", 2.5), "maps_totals_2.5"),
        (Semantics(HANDICAP, 2, MATCH, NOT_APPLICABLE, "maps", -1.5), "maps_ah_-1.5"),
        (Semantics(ODD_EVEN, 2, MATCH, NOT_APPLICABLE, "maps"), "maps_oddeven"),
    ]
    for sem, want in good:
        assert sem.problems() == [], sem
        assert engine_market("esports", sem) == (want, None), (sem, engine_market("esports", sem))
        assert markets.format(markets.parse(want)) == want
        assert markets.swapped_key(markets.swapped_key(want)) == want

    for sem in (
        Semantics(TOTALS, 2, "map1", NOT_APPLICABLE, "maps", 1.5),
        Semantics(TOTALS, 2, MATCH, NOT_APPLICABLE, "maps", 1.5, "home"),
        Semantics(HANDICAP, 2, "map1", NOT_APPLICABLE, "maps", -1.5),
        Semantics(RANGE, 1, MATCH, NOT_APPLICABLE, "maps"),
        Semantics(MARGIN, 1, MATCH, NOT_APPLICABLE, "maps"),
        Semantics(TOTALS, 2, MATCH, REGULATION, "maps", 2.5),
        Semantics(TOTALS, 2, MATCH, OVERTIME, "maps", 2.5),
        Semantics(TOTALS, 2, MATCH, NOT_APPLICABLE, "maps", 7.5),
        Semantics(WINNER, 2, "map6", NOT_APPLICABLE),
    ):
        assert engine_market("esports", sem)[0] is None, sem

    ev = _ev("esports", [
        ("map1_h2h", "home", "BookA", 2.15), ("map1_h2h", "away", "BookB", 2.15),
        ("maps_totals_2.5", "over", "BookA", 2.20), ("maps_totals_2.5", "under", "BookB", 2.10),
        ("maps_ah_-1.5", "home", "BookA", 2.25), ("maps_ah_-1.5", "away", "BookB", 2.05),
    ])
    sbs = _assert_split_and_memo_parity([ev], round_to=1)
    assert {sb.market for sb in sbs} == {"map1_h2h", "maps_totals_2.5", "maps_ah_-1.5"}
    for sb in sbs:
        pres = arbitrage.allocation_presentation(_verified(sb))
        assert pres["payout_basis"] == "market_outcomes" and pres["guarantee_safe"] is True, pres

    # Negative esports traps
    traps = {
        "map1_vs_map2": [("map1_h2h", "home", "BookA", 2.5), ("map2_h2h", "away", "BookB", 2.5)],
        "map1_vs_match": [("map1_h2h", "home", "BookA", 2.5), ("h2h", "away", "BookB", 2.5)],
        "maps_whole_push": [("maps_totals_2.0", "over", "BookA", 2.5), ("maps_totals_2.0", "under", "BookB", 2.5)],
        "maps_ah_inverted": [("maps_ah_-1.5", "home", "BookA", 2.5), ("maps_ah_+1.5", "away", "BookB", 2.5)],
    }
    for name, qs in traps.items():
        assert _assert_split_and_memo_parity([_ev("esports", qs, eid=name)]) == [], name

    # Labels sanity
    assert notifier.market_label("map1_h2h") == "1. mapa víťaz"
    assert notifier.market_label("maps_totals_2.5") == "Mapy O/U 2.5"
    assert notifier.market_label("corners_totals_9.5") == "Rohy O/U 9.5"
    assert notifier.market_label("oddeven") == "Pár/Nepár"


def run() -> None:
    test_p0_combo_mixed_reg_ot_rejected()
    test_soccer_dc_axis_unlock()
    test_oddeven_family()
    test_soccer_corners_unit()
    test_esports_maps()
    print("r19_markets_tests: OK")


if __name__ == "__main__":
    run()
