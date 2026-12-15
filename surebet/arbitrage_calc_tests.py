"""Fokusované regresie výpočtu vkladov (calc_stakes + allocation_presentation).

Spustenie: python -m surebet.arbitrage_calc_tests
"""
from __future__ import annotations

import math
import random
from datetime import datetime, timedelta, timezone

from .arbitrage import allocation_presentation, calc_stakes, find_split, find_surebets, valid_price
from .models import Event, Leg, Quote, Surebet

T0 = datetime(2030, 1, 1, 18, 0, tzinfo=timezone.utc)


def _raises_value(fn) -> bool:
    try:
        fn()
    except ValueError:
        return True
    except Exception:
        return False
    return False


def test_cent_sum_and_bounds() -> None:
    # Pred opravou: round() nechával sum(stakes) ± cent mimo total a pri total < n*0,01 nulový vklad.
    cases = [
        ([2.2, 2.73], 100.0, 0), ([2.375, 1.86], 100.0, 0), ([3.4, 3.3, 3.6], 100.0, 0),
        ([1.91, 1.93], 100.0, 0), ([1.5, 5.2, 9.0], 100.0, 1), ([2.9, 3.6, 3.1], 100.0, 1),
        ([2.03, 1.99], 100.0, 1), ([4.53, 1.3], 100.0, 1), ([1.67, 2.625], 200.0, 5),
        ([21.0, 1.05], 100.0, 0), ([100.0, 1.01], 100.0, 0), ([1.01, 100.0, 100.0], 100.0, 0),
    ]
    for prices, total, step in cases:
        profit, stakes = calc_stakes(prices, total, step)
        assert abs(sum(stakes) - round(total, 2)) < 1e-9, (prices, total, step, stakes)
        assert all(round(s, 2) == s and s > 0 for s in stakes), (prices, stakes)
        inv = sum(1 / p for p in prices)
        theoretical = (1 / inv - 1) * 100
        assert profit <= theoretical + 1e-9, (prices, profit, theoretical)   # zisk nikdy nad teoretickým
        if profit > 0:
            assert abs(profit - (min(s * p for s, p in zip(stakes, prices)) / sum(stakes) - 1) * 100) < 0.02
    # drobné total: každá noha aspoň cent, súčet sedí
    profit, stakes = calc_stakes([2.0, 2.0], 0.03)
    assert sorted(stakes) == [0.01, 0.02] and abs(sum(stakes) - 0.03) < 1e-9, stakes
    profit, stakes = calc_stakes([50.0, 1.02], 0.05)
    assert all(s >= 0.01 for s in stakes) and abs(sum(stakes) - 0.05) < 1e-9, stakes


def test_invalid_inputs_raise() -> None:
    for bad in ([1.0, 2.0], [0.99, 2.0], [0.0, 2.0], [-2.0, 2.0], [math.nan, 2.0],
                [math.inf, 2.0], [None, 2.0], ["2.0", 2.0], [True, 2.0], []):
        assert _raises_value(lambda b=bad: calc_stakes(b, 100.0)), bad
    for bad_total in (0, -100.0, math.nan, math.inf, None, True, "100"):
        assert _raises_value(lambda t=bad_total: calc_stakes([2.0, 2.0], t)), bad_total
    assert _raises_value(lambda: calc_stakes([2.0, 2.0], 0.004))     # po zaokrúhlení 0,00
    assert not valid_price(True) and not valid_price(None) and valid_price(2.0)


def test_thresholds_and_unequal_payouts() -> None:
    # presná zhoda historických hodnôt (existujúca politika zaokrúhlenia zachovaná)
    assert calc_stakes([2.375, 1.86], 100) == (calc_stakes([2.375, 1.86], 100)[0], [43.92, 56.08])
    p, s = calc_stakes([2.2, 2.73], 100)
    assert round(p, 2) == 21.81 and s == [55.38, 44.62], (p, s)      # najhorší prípad centov
    p, s = calc_stakes([1.5333, 3.35], 100, 1)
    assert s == [68, 32] and abs(p - 4.26) < 0.01, (p, s)
    assert calc_stakes([1.9, 1.9], 100)[0] < 0                        # žiadna arbitráž -> záporný zisk
    # nerovnaké výplaty: hlásený zisk = najhoršia noha, nie priemer
    p, s = calc_stakes([1.8, 2.625], 100, 1)
    assert s == [59, 41] and min(a * b for a, b in zip(s, [1.8, 2.625])) < max(a * b for a, b in zip(s, [1.8, 2.625]))


def test_random_properties() -> None:
    rng = random.Random(20261208)
    checked = 0
    for _ in range(1500):
        n = rng.choice((2, 2, 3))
        prices = [round(rng.uniform(1.02, 15.0), rng.choice((2, 3, 4))) for _ in range(n)]
        total = rng.choice((0.05, 1.0, 10.0, 100.0, 250.0))
        step = rng.choice((0, 0.1, 0.5, 1, 5))
        profit, stakes = calc_stakes(prices, total, step)
        assert abs(sum(stakes) - round(total, 2)) < 1e-9, (prices, total, step, stakes)
        assert all(s > 0 for s in stakes), (prices, stakes)
        theoretical = (1 / sum(1 / p for p in prices) - 1) * 100
        assert profit <= theoretical + 1e-9, (prices, profit, theoretical)
        if profit > 0 and abs(sum(stakes) - total) < 0.011:
            checked += 1
            assert min(a * b for a, b in zip(stakes, prices)) >= sum(stakes) - 1e-6
    assert checked > 100, checked


def _sb(market, legs, sport="soccer"):
    ev = Event("t", sport, "L", "A", "B", T0 + timedelta(hours=2))
    profit, _ = calc_stakes([l.price for l in legs], 100.0)
    return Surebet(ev, market, round(profit, 2), sum(l.stake for l in legs), legs)

def test_tracker_invalid_quote_cannot_mask_valid() -> None:
    # Main pridelil guard: tracker vyberá cez _best_valid (filter pred max), nie surové max().
    from .tracker import _best_valid
    qs = [Quote("Bet365", 2.0), Quote("Bet365", math.inf), Quote("Bet365", math.nan), Quote("Bet365", 0.5)]
    assert _best_valid(qs).price == 2.0                      # inf/nan/0,5 platnú 2,0 neprekrýva
    assert _best_valid([Quote("Bet365", math.inf)]) is None
    assert _best_valid([]) is None


def test_presentation_two_and_three_way() -> None:
    ev = Event("t", "tennis", "L", "A", "B", T0 + timedelta(hours=2))
    legs = [Leg("home", "Bet365", 2.2, 55.38, quote=Quote("Bet365", 2.2)),
            Leg("away", "TipsportSK", 2.73, 44.62, quote=Quote("TipsportSK", 2.73))]
    sb = Surebet(ev, "h2h", 21.81, 100.0, legs)
    v = allocation_presentation(sb)                       # as-allocated
    assert v["valid"] and v["rounding_note"] == "as_allocated" and v["payout_basis"] == "market_outcomes", v
    assert v["profit_pct"] == 21.81 and v["total_stake"] == 100.0, v
    assert v["theoretical_profit_pct"] > v["profit_pct"] and v["delta_pct"] < 0, v
    assert not v["guarantee_safe"] and v["meets_min_profit"], v  # bez overeného settlementu iba výpočet
    assert [l["payout"] for l in v["legs"]] == [121.84, 121.81], v["legs"]   # 55,38*2,2 / 44,62*2,73
    v3 = allocation_presentation([{"outcome": o, "bookmaker": b, "price": p, "market": "h2h"}
                                  for o, b, p in (("home", "Bet365", 3.4), ("draw", "TipsportSK", 3.3), ("away", "Bet365", 3.6))],
                                 total_stake=100.0)
    assert v3["valid"] and abs(sum(l["stake"] for l in v3["legs"]) - 100.0) < 1e-9, v3
    assert v3["profit_pct"] <= v3["theoretical_profit_pct"] + 1e-9, v3
    assert v3["rounding_note"] == "cents_recomputed", v3


def test_presentation_overlaps() -> None:
    # crossot_home: home regtime = LEN single (X2 PREHRAVA), away regtime = LEN X2,
    # draw+home OT = OBE, draw+away OT = LEN X2. (Main blocking math oprava.)
    ev = Event("h", "icehockey", "L", "A", "B", T0 + timedelta(hours=2))
    legs = [Leg("home", "Bet365", 1.80, 57.0), Leg("X2", "TipsportCZ", 2.40, 43.0)]
    v = allocation_presentation(Surebet(ev, "crossot_home", 0, 100.0, legs))
    by = {s["state"]: s["payout"] for s in v["states"]}
    assert by["home_regtime"] == round(57 * 1.8, 2), v["states"]               # LEN single
    assert by["X2"] == round(43 * 2.4, 2), v["states"]                          # LEN dvojtip
    assert by["draw+home_ot"] == round(57 * 1.8 + 43 * 2.4, 2), v["states"]    # OBE len tu
    assert by["draw+X2_ot"] == round(43 * 2.4, 2), v["states"]
    assert v["worst_payout"] == round(57 * 1.8, 2) and v["payout_basis"] == "cross_states", v
    # asymetria: single-only je skutocne minimum (nizky single kurz, vysoky dvojtipovy stake)
    va = allocation_presentation(Surebet(ev, "crossot_home", 0, 100.0,
                                         [Leg("home", "Bet365", 1.30, 40.0), Leg("X2", "TipsportCZ", 1.90, 60.0)]))
    bya = {s["state"]: s["payout"] for s in va["states"]}
    assert bya["home_regtime"] == round(40 * 1.30, 2) and va["worst_payout"] == round(40 * 1.30, 2) \
        and min(bya.values()) == round(40 * 1.30, 2), va["states"]   # single-only je minimum (52 < 114)
    # mirrored: crossot_away = away single + 1X
    vm = allocation_presentation(Surebet(ev, "crossot_away", 0, 100.0,
                                         [Leg("away", "Bet365", 2.10, 60.0), Leg("1X", "TipsportCZ", 1.70, 40.0)]))
    bym = {s["state"]: s["payout"] for s in vm["states"]}
    assert bym["away_regtime"] == round(60 * 2.10, 2) and bym["1X"] == round(40 * 1.70, 2), vm["states"]
    assert bym["draw+away_ot"] == round(60 * 2.10 + 40 * 1.70, 2) and bym["draw+1X_ot"] == round(40 * 1.70, 2), vm["states"]
    # dnb_home: home = LEN DNB, X2 = LEN dvojtip, draw = navratka DNB + dvojtip.
    v2 = allocation_presentation(Surebet(ev, "dnb_home", 0, 100.0,
                                         [Leg("home", "Bet365", 2.4, 40.0), Leg("X2", "TipsportCZ", 1.8, 60.0)]))
    by2 = {s["state"]: s["payout"] for s in v2["states"]}
    assert by2["home"] == round(40 * 2.4, 2), v2["states"]                      # LEN DNB (nie obe!)
    assert by2["draw"] == round(40 + 60 * 1.8, 2), v2["states"]
    assert by2["X2"] == round(60 * 1.8, 2), v2["states"]
    # asymetria dnb: dnb-only je skutocne minimum
    v2a = allocation_presentation(Surebet(ev, "dnb_home", 0, 100.0,
                                          [Leg("home", "Bet365", 1.50, 50.0), Leg("X2", "TipsportCZ", 2.80, 50.0)]))
    assert v2a["worst_payout"] == round(50 * 1.50, 2), v2a["states"]   # dnb-only 75 < dc-only 140 < draw 190
    # mirrored dnb_away = away DNB + 1X
    v2m = allocation_presentation(Surebet(ev, "dnb_away", 0, 100.0,
                                          [Leg("away", "Bet365", 2.20, 55.0), Leg("1X", "TipsportCZ", 1.65, 45.0)]))
    by2m = {s["state"]: s["payout"] for s in v2m["states"]}
    assert by2m["away"] == round(55 * 2.20, 2) and by2m["draw"] == round(55 + 45 * 1.65, 2) \
        and by2m["1X"] == round(45 * 1.65, 2), v2m["states"]
    # nepodporeny tvar (chyba single/DNB noha) -> legs_only, nikdy guarantee
    vu = allocation_presentation(Surebet(ev, "crossot_home", 0, 100.0,
                                         [Leg("away", "Bet365", 2.0, 50.0), Leg("X2", "TipsportCZ", 2.0, 50.0)]))
    assert vu["payout_basis"] == "legs_only" and not vu["guarantee_safe"], vu
    # osové nohy: podlaha z celej výhry, každý stav pokrytý aspoň raz
    legs3 = [Leg("under", "Bet365", 2.2, 50.0), Leg("over", "TipsportSK", 2.2, 50.0)]
    v3 = allocation_presentation([{"outcome": l.outcome, "bookmaker": l.bookmaker, "price": l.price,
                                   "stake": l.stake, "market": m} for l, m in
                                  ((legs3[0], "totals_2.5"), (legs3[1], "totals_2.5"))])
    assert v3["payout_basis"] in ("full_win_floor", "market_outcomes") and v3["worst_payout"] >= 109.0, v3
    # medzera medzi intervalmi je stav s nulovou výplatou (podlaha 0), nie stratený guarantee
    # medzera medzi intervalmi je stav s nulovou výplatou (podlaha 0), nie stratený guarantee;
    # bez sportu rôzne markets axis nepreukážu (legs_only), so sportom je to full_win_floor 0
    vg = allocation_presentation(
        [{"outcome": "over", "bookmaker": "Bet365", "price": 3.0, "stake": 50.0, "market": "totals_3.5"},
         {"outcome": "under", "bookmaker": "TipsportSK", "price": 3.0, "stake": 50.0, "market": "totals_1.5"}],
        sport="soccer")
    assert vg["payout_basis"] == "full_win_floor" and vg["worst_payout"] == 0.0 and not vg["guarantee_safe"], vg
    vg0 = allocation_presentation(
        [{"outcome": "over", "bookmaker": "Bet365", "price": 3.0, "stake": 50.0, "market": "totals_3.5"},
         {"outcome": "under", "bookmaker": "TipsportSK", "price": 3.0, "stake": 50.0, "market": "totals_1.5"}])
    assert vg0["payout_basis"] == "legs_only" and not vg0["guarantee_safe"], vg0
    # tvar revalidátora: dict nohy bez marketu + total -> prepočítané vklady, legs_only (nie guarantee)
    vr = allocation_presentation([{"outcome": "home", "bookmaker": "Bet365", "price": 1.8},
                                  {"outcome": "away", "bookmaker": "TipsportSK", "price": 2.4}], 100.0, round_to=1)
    assert vr["valid"] and vr["payout_basis"] == "legs_only" and not vr["guarantee_safe"], vr
    assert abs(sum(l["stake"] for l in vr["legs"]) - 100.0) < 1e-9, vr


def test_telegram_rescale_rejects_invalid() -> None:
    # Main pridelil telegram guard: mimo rozsahu / non-finite suma alebo zlý kurz -> pôvodný tip.
    from .telegram_calc import rescale
    legs = [Leg("home", "Bet365", 2.2, 50.0), Leg("away", "TipsportSK", 2.2, 50.0)]
    sb = _sb("h2h", legs)
    assert rescale(sb, math.nan) is sb and rescale(sb, 0) is sb and rescale(sb, 1e9) is sb
    bad = Surebet(sb.event, "h2h", 0, 100.0, [Leg("home", "Bet365", math.inf, 50.0), legs[1]])
    assert rescale(bad, 100.0) is bad


def test_presentation_invalid_and_thresholds() -> None:
    for bad in ([{"outcome": "home", "bookmaker": "A", "price": 1.0, "stake": 50.0},
                 {"outcome": "away", "bookmaker": "B", "price": 2.0, "stake": 50.0}],
                [{"outcome": "home", "bookmaker": "A", "price": math.nan, "stake": 50.0},
                 {"outcome": "away", "bookmaker": "B", "price": 2.0, "stake": 50.0}],
                [{"outcome": "home", "bookmaker": "A", "price": 2.0}],          # chýba noha
                [{"outcome": "home", "bookmaker": "A", "price": 2.0},
                 {"outcome": "away", "bookmaker": "B", "price": 2.0}]):        # bez total a stake
        v = allocation_presentation(bad)
        assert v["valid"] is False and v["errors"] and v["guarantee_safe"] is False, v
    v = allocation_presentation([2.0, 2.0], total_stake=100.0, min_profit_pct=1.0)
    assert v["valid"] and v["profit_pct"] == 0.0 and not v["profitable"] and not v["meets_min_profit"], v
    assert not v["guarantee_safe"], v                      # threshold: 0 % < 1 % minima
    v2 = allocation_presentation([2.2, 2.73], total_stake=100.0, min_profit_pct=1.0)
    # holé ceny bez trhu = legs_only -> nikdy guarantee_safe, aj keď je profit nad prahom
    assert v2["profitable"] and v2["meets_min_profit"] and not v2["guarantee_safe"], v2
    v2b = allocation_presentation([{"outcome": "home", "bookmaker": "Bet365", "price": 2.2, "market": "h2h"},
                                   {"outcome": "away", "bookmaker": "TipsportSK", "price": 2.73, "market": "h2h"}],
                                  total_stake=100.0, min_profit_pct=1.0)
    assert v2b["profitable"] and v2b["meets_min_profit"] and not v2b["guarantee_safe"], v2b
    v3 = allocation_presentation([2.0, 2.0], total_stake=-5)
    assert v3["valid"] is False and "invalid_total" in v3["errors"], v3
    # fail-closed (Main): zero stake, non-finite stake/price nikdy nie sú valid/guarantee
    import json as _json
    for bad in ([{"outcome": "home", "bookmaker": "A", "price": 2.2, "stake": 0.0},
                 {"outcome": "away", "bookmaker": "B", "price": 2.2, "stake": 100.0}],
                [{"outcome": "home", "bookmaker": "A", "price": 2.2, "stake": math.inf},
                 {"outcome": "away", "bookmaker": "B", "price": 2.2, "stake": 50.0}],
                [{"outcome": "home", "bookmaker": "A", "price": 2.2, "stake": math.nan},
                 {"outcome": "away", "bookmaker": "B", "price": 2.2, "stake": 50.0}]):
        vz = allocation_presentation(bad)
        assert vz["valid"] is False and not vz["guarantee_safe"], vz
        s = _json.dumps(vz, allow_nan=False)      # JSON výstup nesmie obsahovať nan/inf
        assert "NaN" not in s and "Infinity" not in s, s[:300]

def test_review_axis_soccer_floor_and_calc_guards() -> None:
    # #6 osa: rôzne dimenzie nikdy nie sú guarantee (home_totals vs away_totals)
    vmix = allocation_presentation(
        [{"outcome": "over", "bookmaker": "A", "price": 2.2, "stake": 50.0, "market": "home_totals_1.5"},
         {"outcome": "under", "bookmaker": "B", "price": 2.2, "stake": 50.0, "market": "away_totals_1.5"}],
        sport="soccer")
    assert vmix["payout_basis"] == "legs_only" and not vmix["guarantee_safe"], vmix
    # #6 soccer h2h bez draw nohy nie je market_outcomes
    vnoz = allocation_presentation(
        [{"outcome": "home", "bookmaker": "A", "price": 2.2, "stake": 50.0, "market": "h2h"},
         {"outcome": "away", "bookmaker": "B", "price": 2.2, "stake": 50.0, "market": "h2h"}],
        sport="soccer")
    assert vnoz["payout_basis"] == "legs_only" and not vnoz["guarantee_safe"], vnoz
    # #6 nezaokrúhlený floor: raw payout 99.995 < 100 nesmie byť guarantee/profitable
    vfl = allocation_presentation(
        [{"outcome": "home", "bookmaker": "A", "price": 1.9999, "stake": 50.0, "market": "h2h"},
         {"outcome": "away", "bookmaker": "B", "price": 2.0, "stake": 50.0, "market": "h2h"}],
        sport="tennis", min_profit_pct=0.0)
    assert not vfl["guarantee_safe"] and not vfl["profitable"], vfl
    # #6 settlement/class gate
    vsc = allocation_presentation(
        [{"outcome": "home", "bookmaker": "A", "price": 2.2, "stake": 45.0, "market": "h2h"},
         {"outcome": "away", "bookmaker": "B", "price": 2.73, "stake": 55.0, "market": "h2h"}],
        sport="tennis", settlement="incompatible", klass="confirmed")
    assert not vsc["guarantee_safe"], vsc
    vsc2 = allocation_presentation(
        [{"outcome": "home", "bookmaker": "A", "price": 2.2, "stake": 45.0, "market": "h2h"},
         {"outcome": "away", "bookmaker": "B", "price": 2.73, "stake": 55.0, "market": "h2h"}],
        sport="tennis", settlement="verified", klass="provisional")
    assert not vsc2["guarantee_safe"], vsc2
    # #10 tiny total a invalid round_to
    assert _raises_value(lambda: calc_stakes([2.0, 2.0, 2.0], 0.02))
    assert _raises_value(lambda: calc_stakes([3.0, 1.5], 0.01))
    for bad_rt in (-1, math.nan, math.inf, True, "1"):
        assert _raises_value(lambda r=bad_rt: calc_stakes([2.0, 2.0], 100.0, r)), bad_rt

def test_dict_cross_markets_with_explicit_market() -> None:
    # VerifyFinalReview #2: dict legs (revalidator tvar) s per-leg marketmi potrebujú
    # explicit market=, inak cross tvary padajú do legs_only. Očakávania ručne počítané.
    # crossot_home, as-allocated stakes 57/43: home_reg=57*1.8=102.60, X2=43*2.4=103.20,
    # draw+home_ot=205.80, draw+X2_ot=103.20 -> worst 102.60 (+2.6% pri total 100)
    src = [{"outcome": "home", "bookmaker": "Bet365", "price": 1.80, "stake": 57.0, "market": "h2h"},
           {"outcome": "X2", "bookmaker": "TipsportCZ", "price": 2.40, "stake": 43.0, "market": "dc"}]
    v = allocation_presentation(src, sport="icehockey", settlement="verified", klass="confirmed",
                                market="crossot_home")
    by = {s["state"]: s["payout"] for s in v["states"]}
    assert v["payout_basis"] == "cross_states" and v["guarantee_safe"], v
    assert by == {"home_regtime": 102.60, "X2": 103.20, "draw+home_ot": 205.80, "draw+X2_ot": 103.20}, by
    assert v["worst_payout"] == 102.60 and v["profit_pct"] == 2.6, v
    # bez market= je rovnaký vstup legs_only (žiadne uvoľnenie)
    v0 = allocation_presentation(src, sport="icehockey", settlement="verified", klass="confirmed")
    assert v0["payout_basis"] == "legs_only" and not v0["guarantee_safe"], v0
    # dnb_home, stakes 40/60: home=40*2.4=96.00 (STRATA), draw=40+60*1.8=148.00, X2=108.00
    src2 = [{"outcome": "home", "bookmaker": "Bet365", "price": 2.40, "stake": 40.0, "market": "dnb"},
            {"outcome": "X2", "bookmaker": "TipsportCZ", "price": 1.80, "stake": 60.0, "market": "dc"}]
    vd = allocation_presentation(src2, sport="soccer", settlement="verified", klass="confirmed",
                                 market="dnb_home")
    byd = {s["state"]: s["payout"] for s in vd["states"]}
    assert vd["payout_basis"] == "cross_states", vd
    assert byd == {"home": 96.00, "draw": 148.00, "X2": 108.00}, byd
    assert vd["worst_payout"] == 96.00 and vd["profit_pct"] == -4.0 and not vd["guarantee_safe"] \
        and not vd["profitable"], vd
    # cross_ historický tvar (cross_home): axis cesta cez leg_interval, nie cross_states
    src3 = [{"outcome": "home", "bookmaker": "Bet365", "price": 2.20, "stake": 50.0, "market": "h2h"},
            {"outcome": "X2", "bookmaker": "TipsportCZ", "price": 2.20, "stake": 50.0, "market": "dc"}]
    vc = allocation_presentation(src3, sport="icehockey", settlement="verified", klass="confirmed",
                                 market="cross_home")
    assert vc["valid"] and vc["payout_basis"] in ("full_win_floor", "legs_only"), vc
    if vc["payout_basis"] == "full_win_floor":
        assert vc["worst_payout"] == 110.0, vc

def test_presentation_profit_floor_and_guarantee() -> None:
    # Finding 1: break-even pri min_profit_pct=0 nesmie byť guarantee_safe (chýba strictly positive profit)
    def ctx(**kw):
        return {"sport": "tennis", "settlement": "verified", "klass": "confirmed", **kw}
    v = allocation_presentation([{"outcome": "home", "bookmaker": "A", "price": 2.0, "market": "h2h"},
                                     {"outcome": "away", "bookmaker": "B", "price": 2.0, "market": "h2h"}],
                                    total_stake=100.0, min_profit_pct=0.0, **ctx())
    assert v["valid"] and v["profit_pct"] == 0.0 and v["profit_eur"] == 0.0, v
    assert v["meets_min_profit"] is True and v["profitable"] is False and v["guarantee_safe"] is False, v
    # Finding 1: záporný min_profit_pct nesmie označiť garantovanú stratu za guarantee_safe
    v = allocation_presentation([{"outcome": "home", "bookmaker": "A", "price": 1.9, "market": "h2h"},
                                     {"outcome": "away", "bookmaker": "B", "price": 2.0, "market": "h2h"}],
                                    total_stake=100.0, min_profit_pct=-5.0, **ctx())
    assert v["valid"] and v["profit_pct"] < 0 and v["profitable"] is False and v["guarantee_safe"] is False, v
    assert v["meets_min_profit"] is True, v    # -2,4 % >= -5 %, ale strata nie je garancia
    # Finding 3: subcent raw payout zaokrúhlený dole na total (cent floor) nie je profit/meets/guarantee
    v = allocation_presentation([{"outcome": "home", "bookmaker": "A", "price": 2.01, "market": "h2h"},
                                     {"outcome": "away", "bookmaker": "B", "price": 2.01, "market": "h2h"}],
                                    total_stake=1.0, min_profit_pct=0.5, **ctx())
    assert v["valid"] and v["total_stake"] == 1.0 and v["worst_payout"] == 1.0 and v["profit_eur"] == 0.0, v
    assert v["profitable"] is False and v["meets_min_profit"] is False and v["guarantee_safe"] is False, v
    v = allocation_presentation([{"outcome": "home", "bookmaker": "A", "price": 2.00008, "stake": 50.0, "market": "h2h"},
                                     {"outcome": "away", "bookmaker": "B", "price": 2.00008, "stake": 50.0, "market": "h2h"}],
                                    min_profit_pct=0.0, **ctx())
    assert v["valid"] and v["worst_payout"] == 100.0 and v["profit_pct"] == 0.0, v
    assert v["profitable"] is False and v["guarantee_safe"] is False, v
    # Finding 3 opačne: raw payout pod total zaokrúhlený hore na total nesmie byť profit (floor = min(raw, cent))
    v = allocation_presentation([{"outcome": "home", "bookmaker": "A", "price": 1.99991, "stake": 50.0, "market": "h2h"},
                                     {"outcome": "away", "bookmaker": "B", "price": 2.0, "stake": 50.0, "market": "h2h"}],
                                    min_profit_pct=0.0, **ctx())
    assert v["valid"] and v["profitable"] is False and v["meets_min_profit"] is False and v["guarantee_safe"] is False, v
    # Hranica prahu: konzervatívny profit presne na min_profit_pct prechádza, tesne nad ním nie
    src = [{"outcome": "home", "bookmaker": "A", "price": 2.5, "stake": 50.0, "market": "h2h"},
           {"outcome": "away", "bookmaker": "B", "price": 2.5, "stake": 50.0, "market": "h2h"}]
    v = allocation_presentation(src, min_profit_pct=25.0, **ctx())
    assert v["profit_pct"] == 25.0 and v["profitable"] and v["meets_min_profit"] and v["guarantee_safe"], v
    for sem, cls in [(None, "confirmed"), ("unknown", "confirmed"), ("unverified", "confirmed"),
                     ("verified", None), ("verified", "invalid"), ("verified", "provisional")]:
        estimate = allocation_presentation(src, min_profit_pct=25.0, **ctx(settlement=sem, klass=cls))
        assert estimate["valid"] and estimate["profit_eur"] == 25.0 and estimate["meets_min_profit"], estimate
        assert estimate["guarantee_safe"] is False, (sem, cls, estimate)
    v = allocation_presentation(src, min_profit_pct=25.01, **ctx())
    assert v["profitable"] and not v["meets_min_profit"] and not v["guarantee_safe"], v
    # Exaktná desatinná hranica: 2.005/2.005 na 100 EUR -> worst 100.25, prah 0.25 % musí prejsť
    # (percentuálna odčítacia aritmetika dáva 0.249999...). Porovnáva sa peňažná podlaha vs požadovaná výplata.
    exact = [{"outcome": "home", "bookmaker": "A", "price": 2.005, "market": "h2h"},
             {"outcome": "away", "bookmaker": "B", "price": 2.005, "market": "h2h"}]
    v = allocation_presentation(exact, total_stake=100.0, min_profit_pct=0.25, **ctx())
    assert v["valid"] and v["worst_payout"] == 100.25 and v["profit_eur"] == 0.25 and v["profit_pct"] == 0.25, v
    assert v["profitable"] and v["meets_min_profit"] and v["guarantee_safe"], v
    # Tesne pod prahom (100.24 < 100.25) nesmie prejsť ani ako rovnosť
    under = [{"outcome": "home", "bookmaker": "A", "price": 2.0048, "stake": 50.0, "market": "h2h"},
             {"outcome": "away", "bookmaker": "B", "price": 2.0048, "stake": 50.0, "market": "h2h"}]
    v = allocation_presentation(under, min_profit_pct=0.25, **ctx())
    assert v["valid"] and v["worst_payout"] == 100.24 and v["profitable"] and not v["meets_min_profit"] \
        and not v["guarantee_safe"], v
    # Subcent: raw zisk +0.006 EUR (2.00012 x 50) sa zaokrúhli hore na zobrazených +0.01 EUR,
    # ale konzervatívny čistý zisk je < 1 cent -> nikdy nie je guarantee_safe (nie je akčná).
    # Zobrazená modelovaná výplata/zisk zostávajú nezmenené.
    sub = [{"outcome": "home", "bookmaker": "A", "price": 2.00012, "stake": 50.0, "market": "h2h"},
           {"outcome": "away", "bookmaker": "B", "price": 2.00012, "stake": 50.0, "market": "h2h"}]
    v = allocation_presentation(sub, min_profit_pct=0.0, **ctx())
    assert v["valid"] and v["worst_payout"] == 100.01 and v["profit_eur"] == 0.01 and v["profit_pct"] == 0.01, v
    assert v["profitable"] and v["meets_min_profit"] and not v["guarantee_safe"], v
    # Presne jeden cent konzervatívneho zisku (2.0002 x 50 = 100.01) je akčný
    cent = [{"outcome": "home", "bookmaker": "A", "price": 2.0002, "stake": 50.0, "market": "h2h"},
            {"outcome": "away", "bookmaker": "B", "price": 2.0002, "stake": 50.0, "market": "h2h"}]
    v = allocation_presentation(cent, min_profit_pct=0.0, **ctx())
    assert v["valid"] and v["worst_payout"] == 100.01 and v["profit_eur"] == 0.01, v
    assert v["profitable"] and v["guarantee_safe"], v
    # Float artefakt nesmie zhodiť známu pozitívnu hranicu celého centu: 40.00 x 2.50025 je
    # desatinné presne 100.01 (net +0.01 pri total 100), ale float súčin je 100.00999999999999.
    # Druhá noha (60.00 x 1.6675 = 100.05) drží worst na prvej nohe.
    assert 40.0 * 2.50025 < 100.01
    art = [{"outcome": "home", "bookmaker": "A", "price": 2.50025, "stake": 40.0, "market": "h2h"},
           {"outcome": "away", "bookmaker": "B", "price": 1.6675, "stake": 60.0, "market": "h2h"}]
    v = allocation_presentation(art, min_profit_pct=0.0, **ctx())
    assert v["valid"] and v["total_stake"] == 100.0 and v["worst_payout"] == 100.01 and v["profit_eur"] == 0.01, v
    assert v["profitable"] and v["guarantee_safe"], v
    # Finding 4: bool stake v error payload serializuj ako null, nie float(True)=1.0
    v = allocation_presentation([{"outcome": "home", "bookmaker": "A", "price": 2.2, "stake": True, "market": "h2h"},
                                     {"outcome": "away", "bookmaker": "B", "price": 2.2, "stake": 50.0, "market": "h2h"}])
    assert v["valid"] is False and "invalid_stake" in v["errors"], v
    assert v["legs"][0]["stake"] is None and v["legs"][1]["stake"] == 50.0, v


def test_calc_stakes_exact_decimal_cliffs() -> None:
    # Exact break-even complements (sum(1/p) == 1) must yield profit == 0.0, never +1e-14 or -1e-14.
    for prices, total in (([13.5, 1.08], 1.89), ([2.25, 1.80], 3.69), ([1.02, 51.0], 3.57),
                          ([1.05, 21.0], 1.89), ([111.0, 2.22, 1.85], 1.11)):
        for rt in (0, 1):
            p, s = calc_stakes(prices, total, rt)
            assert p == 0.0, (prices, total, rt, p, s)
    # Exact break-even (2.0002, 2.0002) at 100.01 EUR -> [50.0, 50.01], worst payout 50.0*2.0002 = 100.01 exact net 0
    for rt in (0, 0.01):
        p_be, s_be = calc_stakes([2.0002, 2.0002], 100.01, rt)
        assert p_be == 0.0 and s_be == [50.0, 50.01], (rt, p_be, s_be)
    # Exact strict loss (6 * 4.333333333333333 = 25.999999999999998 < 26.0) must report profit < 0.
    p_loss, s_loss = calc_stakes([1.3, 4.333333333333333], 26.0)
    assert p_loss < 0, (p_loss, s_loss)
    # find_surebets with strictly positive min_profit must never emit an exact break-even pair.
    ev = Event("cliff", "tennis", "L", "A", "B", T0 + timedelta(hours=2))
    ev.add_quote("h2h", "home", Quote("BookA", 2.25, updated=1_800_000_000.0))
    ev.add_quote("h2h", "away", Quote("BookB", 1.80, updated=1_800_000_000.0))
    assert find_surebets([ev], 3.69, min_profit=1e-15, now=1_800_000_000.0) == []


def test_leg_payouts_requires_canonical_sport_for_h2h_crossot_dnb() -> None:
    # Missing or unrecognized sport must NEVER certify 2-way h2h as complete market_outcomes / guarantee_safe.
    h2h_2 = [{"outcome": "home", "bookmaker": "A", "price": 2.2, "stake": 50.0, "market": "h2h"},
             {"outcome": "away", "bookmaker": "B", "price": 2.2, "stake": 50.0, "market": "h2h"}]
    for bad_sport in (None, "soccer", "football", "unknown"):
        v = allocation_presentation(h2h_2, sport=bad_sport, settlement="verified", klass="confirmed")
        assert v["payout_basis"] == "legs_only" and not v["guarantee_safe"], (bad_sport, v)
    # Canonical 2-way match/OT sports (and standard repo aliases) still certify 2-way h2h.
    for ok_sport in ("tennis", "icehockey", "hockey", "ice-hockey", "basketball", "handball",
                     "tabletennis", "table-tennis", "volleyball", "esports"):
        v = allocation_presentation(h2h_2, sport=ok_sport, settlement="verified", klass="confirmed")
        assert v["payout_basis"] == "market_outcomes" and v["guarantee_safe"], (ok_sport, v)
    # crossot_ requires an overtime+draw sport; soccer/tennis/None must fail-closed to legs_only.
    crossot = [{"outcome": "home", "bookmaker": "A", "price": 2.2, "stake": 50.0, "market": "h2h"},
               {"outcome": "X2", "bookmaker": "B", "price": 2.2, "stake": 50.0, "market": "dc"}]
    for bad_sport in (None, "soccer", "tennis", "unknown"):
        v = allocation_presentation(crossot, sport=bad_sport, market="crossot_home",
                                    settlement="verified", klass="confirmed")
        assert v["payout_basis"] == "legs_only" and not v["guarantee_safe"], (bad_sport, v)
    # dnb_ requires a draw sport; tennis/None must fail-closed to legs_only.
    dnb = [{"outcome": "home", "bookmaker": "A", "price": 2.2, "stake": 50.0, "market": "dnb"},
           {"outcome": "X2", "bookmaker": "B", "price": 2.2, "stake": 50.0, "market": "dc"}]
    for bad_sport in (None, "tennis", "volleyball", "unknown"):
        v = allocation_presentation(dnb, sport=bad_sport, market="dnb_home",
                                    settlement="verified", klass="confirmed")
        assert v["payout_basis"] == "legs_only" and not v["guarantee_safe"], (bad_sport, v)


def test_find_split_preserves_round_to_superior_allocation() -> None:
    # When round_to > 0 finds a higher worst-case payout than greedy round_to=0 cent allocation,
    # find_split must still match standalone find_surebets(..., min_profit=main_min, round_to=round_to).
    now = 1_800_000_000.0
    for prices, total, rt, main_min in (
        ([1.88, 6.64, 4.48], 1.0, 0.1, 7.64),
        ([1.73, 7.51, 5.23], 4.13, 0.1, 10.38),
        ([4.13, 6.16, 1.69], 100.0, 1.0, 0.355),
    ):
        ev = Event("fs", "soccer", "L", "A", "B", T0 + timedelta(hours=2))
        for o, b, p in zip(("home", "draw", "away"), ("BookA", "BookB", "BookC"), prices):
            ev.add_quote("h2h", o, Quote(b, p, updated=now))
        main_split, _ = find_split([ev], total, main_min, -3.0, round_to=rt, now=now)
        main_direct = find_surebets([ev], total, main_min, round_to=rt, now=now)
        assert [(s.market, s.profit_pct, [l.stake for l in s.legs]) for s in main_split] == \
            [(s.market, s.profit_pct, [l.stake for l in s.legs]) for s in main_direct], (prices, main_split, main_direct)


if __name__ == "__main__":
    test_cent_sum_and_bounds()
    test_tracker_invalid_quote_cannot_mask_valid()
    test_invalid_inputs_raise()
    test_thresholds_and_unequal_payouts()
    test_random_properties()
    test_presentation_two_and_three_way()
    test_presentation_overlaps()
    test_telegram_rescale_rejects_invalid()
    test_presentation_invalid_and_thresholds()
    test_review_axis_soccer_floor_and_calc_guards()
    test_dict_cross_markets_with_explicit_market()
    test_presentation_profit_floor_and_guarantee()
    test_calc_stakes_exact_decimal_cliffs()
    test_leg_payouts_requires_canonical_sport_for_h2h_crossot_dnb()
    test_find_split_preserves_round_to_superior_allocation()
    print("arbitrage_calc_tests: OK")
