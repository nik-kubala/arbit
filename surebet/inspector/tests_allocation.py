"""Allocation: presný solver §7/§8, overenie enginom, expozícia a pevný vektor.

Offline, syntetické údaje. Spúšťa sa cez run() (parent integrátor) alebo
python -m surebet.inspector.tests_allocation cez __main__ blok.
"""
from __future__ import annotations

import itertools
from fractions import Fraction

from . import allocation as al


def _row(prices=(2.20, 2.00), outcomes=("home", "away"), books=("FortunaSK", "TipsportSK"),
         market="h2h", sport="tennis"):
    return {
        "canonical_market": market, "settlement": "verified", "klass": "confirmed",
        "event": {"sport": sport},
        "legs": [
            {"price": p, "bookmaker": b, "outcome": o, "market": market,
             "source": "src", "fixture": "f1", "market_id": "m1", "selection_id": o}
            for p, o, b in zip(prices, outcomes, books)
        ],
    }


def _acc(i, *, step=1, stake_min=100, stake_max=100000, preferred=1, min_roi_bp=100,
         partial_loss_max=100000, max_minor=100000, eligible=True, payout_verified=True,
         odds_min="1.01", odds_max="1000"):
    return {"id": f"acc{i}", "book": f"book{i}", "eligible": eligible, "max_minor": max_minor,
            "rules": {"stake_min": stake_min, "stake_max": stake_max, "step": step,
                      "preferred_step": preferred, "odds_min": odds_min, "odds_max": odds_max,
                      "min_roi_bp": min_roi_bp, "partial_loss_max": partial_loss_max,
                      "payout_verified": payout_verified, "turnover_week": 10**9}}


def _codes(res):
    out = set()
    for r in res.get("reasons", []):
        if isinstance(r, dict):
            out.add(r.get("code") or r.get("field"))
        else:
            out.add(r)
    return out


def _variant(res, stakes):
    for v in res["variants"]:
        if list(v["stakes_minor"]) == list(stakes):
            return v
    return None


def test_plan_table_cents():
    res = al.allocate(_row(), [_acc(0), _acc(1)], 10000, 1000, min_profit_pct=1.0)
    v = _variant(res, [4760, 5236])
    assert v is not None, res
    assert v["worst_minor"] == 476 and v["total_minor"] == 9996, v
    assert v["orders"][0]["order"] in ([0, 1], [1, 0])
    assert res["threshold_bp"] == 100


def test_plan_table_grids_and_cap():
    # celé eurá (step 100 €centov cez preferred) a násobky 5 €
    res = al.allocate(_row(), [_acc(0, step=100, preferred=100), _acc(1, step=100, preferred=100)],
                      10000, 1000, min_profit_pct=1.0)
    v = _variant(res, [4700, 5200])
    assert v is not None and v["worst_minor"] == 440, res
    res = al.allocate(_row(), [_acc(0, step=500, preferred=500), _acc(1, step=500, preferred=500)],
                      10000, 1000, min_profit_pct=1.0)
    v = _variant(res, [4500, 5000])
    assert v is not None and v["worst_minor"] == 400, res
    # strop prvého konta 40 €
    accs = [_acc(0, stake_max=4000), _acc(1)]
    res = al.allocate(_row(), accs, 10000, 1000, min_profit_pct=1.0)
    v = _variant(res, [4000, 4400])
    assert v is not None and v["worst_minor"] == 400, res


def _brute(prices, steps, mins, maxs, budget, threshold_bp, partial_limit=None, forced=None):
    """Úplný kartezský prechod (len malé mriežky v testoch). Vracia (stakes, z) najlepšieho
    vektora podľa §7.3, alebo None. ``forced`` = vynútené poradie podania."""
    best = None
    ranges = [range(mins[i], maxs[i] + 1, steps[i]) for i in range(len(prices))]
    for stakes in itertools.product(*ranges):
        total = sum(stakes)
        if total > budget:
            continue
        pays = [int(Fraction(str(p)) * s) for p, s in zip(prices, stakes)]
        z = min(pays) - total
        if z < 1 or 10000 * z < threshold_bp * total:
            continue
        if forced is not None:
            run = max_partial = 0
            for k in forced[:-1]:
                run += stakes[k]
                max_partial = max(max_partial, run)
        else:
            max_partial = total - max(stakes)
        if partial_limit is not None and max_partial > partial_limit:
            continue
        key = (-z, -Fraction(10000 * z, total), max_partial, total, tuple(stakes))
        if best is None or key < best[0]:
            best = (key, list(stakes), z)
    return None if best is None else (best[1], best[2])


def test_bruteforce_small_grids():
    import time as _time
    # Malé mriežky pre úplný prechod, vrátane uskutočniteľných troch výsledkov.
    positive = [
        # prices, steps, mins, maxs, budget, thr_bp, partial_limit, forced, engine_ok
        ((2.20, 2.00), (1, 1), (100, 100), (160, 160), 280, 100, None, None, True),
        ((2.20, 2.00), (1, 1), (100, 100), (160, 160), 280, 100, 125, [1, 0], True),
        ((2.20, 2.00), (1, 1), (100, 100), (160, 160), 280, 100, 125, [0, 1], True),
        ((3.50, 3.40, 3.20), (3, 5, 7), (90, 90, 98), (150, 155, 161), 413, 100, 245, [2, 0, 1], True),
        ((1.85, 2.10, 3.40), (7, 7, 25), (50, 70, 100), (260, 260, 300), 700, 150, None, None, True),
        ((1.85, 2.10, 3.40), (7, 11, 25), (50, 70, 100), (260, 260, 300), 700, 150, 280, [2, 0, 1], True),
        ((2.50, 1.60), (13, 1), (130, 37), (390, 390), 700, 80, 350, None, True),
        ((3.10, 2.90, 1.75), (3, 3, 7), (40, 60, 35), (190, 190, 210), 600, 50, None, [1, 2, 0], True),
    ]
    from fractions import Fraction as _F
    for prices, steps, mins, maxs, budget, thr, plim, forced, engine_ok in positive:
        brute = _brute(prices, steps, mins, maxs, budget, thr, plim, forced)
        fractions = [_F(str(p)) for p in prices]
        best, err = al._solve_grid(fractions, list(steps), list(mins), list(maxs), budget,
                                   thr, plim, forced, _time.monotonic() + 30)
        assert err is None, (prices, err)
        if brute is None:
            assert best is None, (prices, best)
        else:
            assert best is not None and best[1] == brute[0] and best[2] == brute[1], (prices, best, brute)
        if engine_ok:
            n = len(prices)
            outs = ("home", "away") if n == 2 else ("home", "draw", "away")
            accs = [_acc(i, step=steps[i], stake_min=mins[i], stake_max=maxs[i], preferred=1,
                         min_roi_bp=thr, partial_loss_max=plim if plim is not None else 100000,
                         max_minor=maxs[i]) for i in range(n)]
            res = al.allocate(_row(prices, outs, tuple(f"B{i}" for i in range(n))),
                              accs, budget, 1000, order=forced)
            if brute is None:
                assert res["variants"] == [], (prices, res)
            else:
                v = _variant(res, brute[0])
                assert v is not None and v["worst_minor"] == brute[1], (prices, res, brute)
    # Negatívne prípady (q>=1): žiadny kladný vektor nikde.
    for prices in [(2.00, 2.00), (1.80, 2.20), (2.80, 2.80, 1.60)]:
        assert _brute(prices, (1,) * len(prices), (50,) * len(prices), (66,) * len(prices),
                      185, 0, None) is None
    # Štyri nohy bez podpory enginu: len _solve_grid vs brute (žiadne fejkové market_outcomes).
    prices4 = (4.10, 4.90, 4.75, 4.20)
    grid = ([1, 3, 2, 11], [108, 90, 94, 110], [123, 123, 124, 132], 461, 50, 332, [3, 1, 0, 2])
    brute4 = _brute(prices4, *grid)
    assert brute4 is not None
    best4, err4 = al._solve_grid([_F(str(p)) for p in prices4], *grid, _time.monotonic() + 30)
    assert err4 is None
    assert best4 is not None and best4[1] == brute4[0] and best4[2] == brute4[1], (best4, brute4)
    # allocate() na 4 nohách bez engine podpory nesmie vydať variant.
    res4 = al.allocate(_row(prices4, ("home", "draw", "away", "x"), ("B0", "B1", "B2", "B3")),
                       [_acc(i) for i in range(4)], 700, 1000)
    assert res4["variants"] == [], res4


def test_q_ge_1_and_threshold():
    res = al.allocate(_row((2.00, 2.00)), [_acc(0), _acc(1)], 10000, 1000, min_profit_pct=0.0)
    assert res["variants"] == [] and "q_ge_1" in _codes(res), res
    # globálny prah nad účtovým minimom
    res = al.allocate(_row(), [_acc(0, min_roi_bp=10), _acc(1, min_roi_bp=10)],
                      10000, 1000, min_profit_pct=5.0)
    assert res["variants"] == [] and "below_threshold" in _codes(res), res
    assert res["threshold_bp"] == 500
    # účtové minimum nad globálnym
    res = al.allocate(_row(), [_acc(0, min_roi_bp=600), _acc(1, min_roi_bp=100)],
                      10000, 1000, min_profit_pct=1.0)
    assert res["threshold_bp"] == 600 and res["variants"] == [], res


def test_ineligible_accounts_and_bounds():
    res = al.allocate(_row(), [_acc(0, eligible=False), _acc(1)], 10000, 1000, min_profit_pct=1.0)
    assert res["variants"] == [] and "eligible" in _codes(res), res
    res = al.allocate(_row(), [_acc(0, payout_verified=False), _acc(1)], 10000, 1000, min_profit_pct=1.0)
    assert res["variants"] == [] and "payout_verified" in _codes(res), res
    res = al.allocate(_row((1.50, 2.00)), [_acc(0, odds_min="1.60"), _acc(1)], 10000, 1000, min_profit_pct=1.0)
    assert res["variants"] == [] and "odds_range" in _codes(res), res
    res = al.allocate(_row(), [_acc(0, stake_min=9000), _acc(1, stake_min=9000)], 10000, 1000, min_profit_pct=1.0)
    assert res["variants"] == [] and "stake_min" in _codes(res), res
    # duplicita výsledku
    res = al.allocate(_row(outcomes=("home", "home")), [_acc(0), _acc(1)], 10000, 1000, min_profit_pct=1.0)
    assert res["variants"] == [] and "duplicate_outcome" in _codes(res), res


def test_partial_loss_and_order():
    accs = [_acc(0, partial_loss_max=5000), _acc(1, partial_loss_max=9000)]
    res = al.allocate(_row(), accs, 10000, 1000, min_profit_pct=1.0)
    v = _variant(res, [4760, 5236])
    assert v is not None, res
    assert [o["order"] for o in v["orders"]] == [[0, 1]], v["orders"]
    assert v["orders"][0]["max_partial_loss_minor"] == 4760
    # vynútené opačné poradie pri limite 5000 je neprípustné pre plánový vektor,
    # solver nájde iný vektor alebo žiadny — každopádne len poradie [1,0] smie vyjsť
    res = al.allocate(_row(), accs, 10000, 1000, min_profit_pct=1.0, order=[1, 0])
    for v in res["variants"]:
        assert [o["order"] for o in v["orders"]] == [[1, 0]], v
    # prísny limit: menšie vklady s prípustným prefixom
    accs = [_acc(0, partial_loss_max=4000), _acc(1, partial_loss_max=4000)]
    res = al.allocate(_row(), accs, 10000, 1000, min_profit_pct=1.0)
    assert res["variants"], res
    for v in res["variants"]:
        assert all(o["max_partial_loss_minor"] <= 4000 for o in v["orders"]), v


def test_rank_orders_history():
    legs = [{"stake_minor": 5000, "price": 2.0, "outcome": "home", "bookmaker": "A", "account": "acc0"},
            {"stake_minor": 5000, "price": 2.0, "outcome": "away", "bookmaker": "B", "account": "acc1"}]
    hist = {"acc0": {"failure_rate": 0.9, "p95_verdict_us": 10**9, "price_changes": 3, "free_limit_minor": 99999},
            "acc1": {"failure_rate": 0.0, "p95_verdict_us": 1000, "price_changes": 0, "free_limit_minor": 99999}}
    orders = al.rank_orders(legs, hist, {"partial_loss_max_minor": 100000})
    assert orders[0]["order"] == [0, 1], orders  # ťažšia noha prvá
    assert orders[0]["score"] is not None
    # chýbajúce meranie čo len jednej nohy -> skóre vynechané pre všetky
    orders = al.rank_orders(legs, {"acc0": hist["acc0"]}, {"partial_loss_max_minor": 100000})
    assert all(o["score"] is None for o in orders), orders
    # samples cesta: p95 a failure_rate zo vzoriek (submitted->decided, attempts)
    hist2 = {"acc0": {"samples": [
                {"submitted_us": 100, "decided_us": 1100, "verdict": "accepted"},
                {"submitted_us": 100, "decided_us": 2100, "verdict": "rejected"},
                {"submitted_us": None, "decided_us": 5000, "verdict": "unknown"}]},
             "acc1": {"samples": [
                {"submitted_us": 0, "decided_us": 100, "verdict": "accepted"}]}}
    orders = al.rank_orders(legs, hist2, {"partial_loss_max_minor": 100000})
    assert orders[0]["score"] is not None, orders


def test_exposure_scenarios():
    t1 = {"ordinal": 0, "submission": "accepted", "result": "open", "native": {"outcome": "home"},
          "accepted_minor": 4760, "accepted_odds": "2.20", "planned_minor": 4760, "planned_odds": "2.20",
          "open_minor": 4760, "pending_cost_minor": 0, "hold_minor": 0, "pnl": 0}
    ex = al.exposure([t1])
    assert ex["worst_minor"] == -4760 and ex["best_minor"] == 5712, ex
    t2 = {**t1, "ordinal": 1, "native": {"outcome": "away"}, "accepted_minor": 5236,
          "accepted_odds": "2.00", "planned_minor": 5236, "open_minor": 5236}
    ex = al.exposure([t1, t2])
    assert ex["worst_minor"] == 476 and ex["best_minor"] == 476, ex
    assert ex["void_worst_minor"] == -5236, ex
    # čiastočné vyrovnanie: otvorených 6000 z 10000, realizované −4000
    t3 = {"ordinal": 0, "submission": "accepted", "result": "open", "native": {"outcome": "home"},
          "accepted_minor": 10000, "accepted_odds": "2.00", "open_minor": 6000,
          "settled_cost_minor": 4000, "pending_cost_minor": 0, "pnl": -4000}
    ex = al.exposure([t3])
    assert ex["worst_minor"] == -10000 and ex["best_minor"] == 2000, ex


def test_exposure_unknown():
    t1 = {"ordinal": 0, "submission": "accepted", "result": "open", "native": {"outcome": "home"},
          "accepted_minor": 4760, "accepted_odds": "2.20", "open_minor": 4760, "pnl": 0}
    unk = {"ordinal": 1, "submission": "unknown", "result": "none", "native": {"outcome": "away"},
           "planned_minor": 5236, "planned_odds": "2.00", "upper_minor": None, "hold_minor": 5236,
           "attempts": [{"submitted_us": 10, "decided_us": None, "upper_minor": None}]}
    ex = al.exposure([t1, unk])
    assert ex["unbounded"] is True and ex["worst_minor"] is None, ex
    assert "nie je ohraničená" in (ex.get("note") or "")
    unk2 = {**unk, "upper_minor": 6000, "observed_minor": 5236, "observed_odds": "2.00",
            "attempts": [{"submitted_us": 10, "decided_us": None, "upper_minor": 6000,
                          "attempted_minor": 5236, "observed_odds": "2.00"}]}
    ex = al.exposure([t1, unk2])
    assert ex["bounded"] is True, ex
    assert ex["worst_minor"] == -4760 and ex["best_minor"] == 5712, ex
    scen = {s["outcome"]: s for s in ex["scenarios"]}
    # home: unknown vetvy 0 / −5236 / −6000 → najhoršie −4760−6000+10472 = −288
    assert scen["home"]["worst_minor"] == -288, ex
    # away: unknown neprijatý → −4760; prijatý na hornej hranici → +6000
    assert scen["away"]["worst_minor"] == -4760 and scen["away"]["best_minor"] == 1240, ex
    # sólo unknown (žiadne prijaté): konzervatívny najhorší = −horná hranica,
    # najlepší = výhra na hornej hranici; neprijatá vetva = 0
    solo = {"ordinal": 0, "submission": "unknown", "result": "none", "native": {"outcome": "home"},
            "planned_minor": 5000, "planned_odds": "2.00", "upper_minor": 6000,
            "observed_minor": 5000, "observed_odds": "2.00", "attempts": []}
    ex = al.exposure([solo])
    assert ex["worst_minor"] == -6000 and ex["best_minor"] == 6000, ex
    assert min(s["worst_minor"] for s in ex["scenarios"]) == -6000, ex
    # tri nohy po dvoch prijatých: výsledok tretej (ešte neprijatej) musí byť
    # v univerze — strata celej prijatej istiny, nie len prijaté výsledky
    a1 = {"ordinal": 0, "submission": "accepted", "result": "open", "native": {"outcome": "home"},
          "accepted_minor": 2000, "accepted_odds": "3.20", "open_minor": 2000, "pnl": 0}
    a2 = {"ordinal": 1, "submission": "accepted", "result": "open", "native": {"outcome": "draw"},
          "accepted_minor": 3000, "accepted_odds": "3.00", "open_minor": 3000, "pnl": 0}
    pl = {"ordinal": 2, "submission": "planned", "result": "none", "native": {"outcome": "away"},
          "planned_minor": 4000, "planned_odds": "2.50", "open_minor": 0, "hold_minor": 4000, "pnl": 0}
    ex = al.exposure([a1, a2, pl])
    assert {s["outcome"] for s in ex["scenarios"]} == {"home", "draw", "away"}, ex
    assert ex["worst_minor"] == -5000, ex
    # neprijatá plánovaná noha sa nikdy nepočíta ako prijatá istina
    ex = al.exposure([pl])
    assert ex["worst_minor"] == 0 and ex["open_stake_minor"] == 0, ex
    # externý sólo tiket bez acceptance udalosti: plánované samo osebe je 0,
    # doložené prijatie (accepted_*) počíta plnú expozíciu
    ext = {"ordinal": 0, "submission": "external", "result": "open", "native": {"outcome": "home"},
           "planned_minor": 5000, "planned_odds": "2.00", "pnl": 0}
    ex = al.exposure([ext])
    assert ex["worst_minor"] == 0 and ex["open_stake_minor"] == 0, ex
    ext2 = {**ext, "accepted_minor": 5000, "accepted_odds": "2.00", "open_minor": 5000}
    ex = al.exposure([ext2])
    assert ex["worst_minor"] == -5000 and ex["best_minor"] == 5000, ex


def test_verify_fixed_continuation():
    row = _row()
    v = al.verify_fixed(row, [4760, 5236], 100)
    assert v["worst_minor"] == 476 and v["total_minor"] == 9996, v
    assert v["payouts_minor"] == [10472, 10472], v
    assert v["orders"], v
    # pokračovanie §15.12: prijatá noha drží akceptovaný kurz 2,20 (nie verejnú 2,14)
    row2 = _row((2.20, 2.00))
    v2 = al.verify_fixed(row2, [4760, 5236], 100)
    assert v2["worst_minor"] == 476
    # pod prahom
    try:
        al.verify_fixed(row, [4760, 5236], 500)
        raise AssertionError("malo hodiť")
    except Exception as e:
        assert getattr(e, "code", None) == "infeasible", e
    # limit účtu porušený
    try:
        al.verify_fixed(row, [4760, 5236], 100, accounts=[_acc(0), _acc(1, max_minor=5000)])
        raise AssertionError("malo hodiť")
    except Exception as e:
        assert getattr(e, "code", None) == "infeasible", e
    # krok účtu nedodržaný
    try:
        al.verify_fixed(row, [4750, 5236], 100, accounts=[_acc(0, step=100), _acc(1)])
        raise AssertionError("malo hodiť")
    except Exception as e:
        assert getattr(e, "code", None) == "infeasible", e
    # nepodporovaná báza (market_outcomes sa nedá preukázať) -> not_actionable
    weird = _row(market="totally_unknown_market")
    try:
        al.verify_fixed(weird, [4760, 5236], 100)
        raise AssertionError("malo hodiť")
    except Exception as e:
        assert getattr(e, "code", None) == "not_actionable", e

def test_betproof_scanner_shape_and_residual():
    # Tvar tests_betproof.make_scanner_row: sport na riadku (nie event.sport),
    # canonical_market z engine_market, legs so stake/updated/expires/trace.
    row = {
        "key": "k-test", "profit": 5.0, "sport": "tennis", "league": "Liga", "live": False,
        "score": None, "clock": None, "home": "A", "away": "B", "start": "2026-12-13T10:00:00+00:00",
        "market": "Zápas", "canonical_market": "h2h", "total_stake": 100.0,
        "klass": "confirmed", "reasons": [], "settlement": "verified", "risks": [], "basis": "unknown",
        "assumptions": [], "canonical_id": "ev-1", "identity_verified": True,
        "legs": [
            {"bookmaker": "Tipos", "outcome": "home", "price": 2.2, "stake": 50.0,
             "source": "prematch", "fixture": "11", "market_id": "12", "selection_id": "13",
             "trace": "prematch|12|13", "updated": 1000.0, "expires": 1300.0},
            {"bookmaker": "Synottip", "outcome": "away", "price": 2.0, "stake": 50.0,
             "source": "prematch", "fixture": "21", "market_id": "22", "selection_id": "23",
             "trace": "prematch|22|23", "updated": 1000.0, "expires": 1300.0},
        ],
    }
    res = al.allocate(row, [_acc(0), _acc(1)], 10000, 1000, min_profit_pct=1.0)
    assert _variant(res, [4760, 5236]) is not None, res
    # zvyšok po prijatí: verejná cena prvej nohy padla na 2,14, finančný kurz
    # z dokladu je 2,20 — verify_fixed s prices= musí držať +4,76 €.
    public = dict(row, legs=[dict(row["legs"][0], price=2.14), row["legs"][1]])
    v = al.verify_fixed(public, [4760, 5236], 100, prices=[2.20, 2.00])
    assert v["worst_minor"] == 476 and v["payouts_minor"] == [10472, 10472], v
    # bez prices= by sa rátalo z verejnej ceny 2,14: garancia +1,90 € (nie +4,76 €)
    vpub = al.verify_fixed(public, [4760, 5236], 100)
    assert vpub["worst_minor"] == 190 and vpub["payouts_minor"] == [10186, 10472], vpub
    # expozícia zo zostávajúceho prijatého tiketu (dokladový kurz)
    ex = al.exposure([{"ordinal": 0, "submission": "accepted", "result": "open",
                       "native": {"outcome": "home", "bookmaker": "Tipos"},
                       "accepted_minor": 4760, "accepted_odds": "2.20",
                       "planned_minor": 4760, "planned_odds": "2.20",
                       "open_minor": 4760, "pending_cost_minor": 0, "hold_minor": 0, "pnl": 0}])
    assert ex["worst_minor"] == -4760 and ex["best_minor"] == 5712, ex


def test_manual_stakes_and_limits():
    res = al.allocate(_row(), [_acc(0), _acc(1)], 10000, 1000, min_profit_pct=1.0,
                      stakes_minor=[4760, 5236])
    assert len(res["variants"]) == 1 and res["variants"][0]["worst_minor"] == 476, res
    res = al.allocate(_row(), [_acc(0), _acc(1)], 9000, 1000, min_profit_pct=1.0,
                      stakes_minor=[4760, 5236])
    assert res["variants"] == [], res
    # exspirácia dôkazu
    res = al.allocate(_row(), [_acc(0), _acc(1)], 10000, 2000, min_profit_pct=1.0, deadline_us=1000)
    assert res["expired"] is True and res["variants"] == [], res
    # search limit (nízky strop zapatchovaný)
    old = al.SEARCH_STEP_LIMIT
    try:
        al.SEARCH_STEP_LIMIT = 10
        res = al.allocate(_row(), [_acc(0), _acc(1)], 10000, 1000, min_profit_pct=1.0)
        assert res["search_limit"] is True and res["variants"] == [], res
    finally:
        al.SEARCH_STEP_LIMIT = old
    # globálny rozpočet krokov cez všetky mriežky; timeout krokov = search_limit,
    # nikdy čiastočné varianty. Dve mriežky (1 a preferovaná) si delia rozpočet.
    old = al.SEARCH_STEP_LIMIT
    try:
        al.SEARCH_STEP_LIMIT = 25
        res = al.allocate(_row(), [_acc(0, preferred=100), _acc(1, preferred=100)],
                          10000, 1000, min_profit_pct=1.0)
        assert res["search_limit"] is True and res["variants"] == [], res
    finally:
        al.SEARCH_STEP_LIMIT = old
    # per-account preferovaná mriežka: leg0 step 100 (preferovaná 100),
    # leg1 step 1 (preferovaná 1) — variant existuje a grids odrážajú per-leg kroky
    res = al.allocate(_row(), [_acc(0, step=100, preferred=100), _acc(1, step=1, preferred=1)],
                      10000, 1000, min_profit_pct=1.0)
    assert res["variants"], res
    assert any(v["grids"][0] % 100 == 0 for v in res["variants"]), res


def test_riskcheck_regressions():
    # #1a: sólo prijatý tiket s neznámym názvom výsledku nesmie hlásiť zisk.
    single = {"ordinal": 0, "submission": "accepted", "result": "open",
              "native": {"outcome": "over_2.5"}, "accepted_minor": 4760, "accepted_odds": "2.20",
              "open_minor": 4760, "pending_cost_minor": 0, "pnl": 0}
    ex = al.exposure([single])
    assert ex["worst_minor"] == -4760, ex
    assert ex["best_minor"] == 5712, ex
    # explicitné outcomes od Main (validovaný scanner riadok) sa rešpektujú doslovne
    ex = al.exposure([single], outcomes=["over_2.5", "under_2.5"])
    assert ex["worst_minor"] == -4760 and {s["outcome"] for s in ex["scenarios"]} == {"over_2.5", "under_2.5"}, ex
    # známy 2-cestný komplement ostáva zachovaný (home -> away)
    home = {**single, "native": {"outcome": "home"}}
    ex = al.exposure([home])
    assert ex["worst_minor"] == -4760 and ex["best_minor"] == 5712, ex
    assert {s["outcome"] for s in ex["scenarios"]} == {"home", "away"}, ex
    # #1b: nerozhodnutý kredit (pending_cost) — istina ostáva v expozícii.
    won_pending = {"ordinal": 0, "submission": "accepted", "result": "won",
                   "native": {"outcome": "home"}, "accepted_minor": 4760, "accepted_odds": "2.20",
                   "open_minor": 0, "pending_cost_minor": 4760, "pnl": 0}
    lost = {"ordinal": 1, "submission": "accepted", "result": "lost",
            "native": {"outcome": "away"}, "accepted_minor": 5236, "accepted_odds": "2.00",
            "open_minor": 0, "pending_cost_minor": 0, "pnl": -5236}
    ex = al.exposure([won_pending, lost])
    assert ex["open_stake_minor"] == 4760, ex
    assert ex["worst_minor"] == -5236 - 4760 and ex["best_minor"] == 476, ex
    # #1c: unknown bez kurzu — konzervatívna strata hornej hranice, nie 0.
    unk_nodds = {"ordinal": 0, "submission": "unknown", "result": "none", "native": {"outcome": "away"},
                 "planned_minor": 5000, "upper_minor": 5000, "attempts": []}
    ex = al.exposure([unk_nodds])
    assert ex["worst_minor"] == -5000, ex
    assert ex["bounded"] is True and ex["unbounded"] is False, ex
    assert ex["best_minor"] is None, ex
    # unknown vetvenie cez plánovaný aj pozorovaný kurz osobitne
    unk2 = {"ordinal": 0, "submission": "unknown", "result": "none", "native": {"outcome": "home"},
            "planned_minor": 5000, "planned_odds": "2.00", "upper_minor": 6000,
            "observed_minor": 5000, "observed_odds": "1.80", "attempts": []}
    ex = al.exposure([unk2], outcomes=["home", "away"])
    home_s = {s["outcome"]: s for s in ex["scenarios"]}["home"]
    assert home_s["worst_minor"] == 0 and home_s["best_minor"] == 6000, ex
    assert ex["worst_minor"] == -6000, ex
    # void worst pri neobmedzenom unknown je None, nie vymyslené číslo
    unk_unb = {"ordinal": 0, "submission": "unknown", "result": "none", "native": {"outcome": "away"},
               "planned_minor": 5000, "planned_odds": "2.00", "attempts": []}
    ex = al.exposure([unk_unb])
    assert ex["unbounded"] is True and ex["void_worst_minor"] is None, ex
    # #5: zlomkový prah sa zaokrúhľuje nahor (1.005 -> 101 bp), nie bankársky nadol.
    assert al._global_threshold_bp(1.005) == 101
    assert al._global_threshold_bp(1.004) == 101
    assert al._global_threshold_bp(1.0) == 100
    res = al.allocate(_row(), [_acc(0, min_roi_bp=0), _acc(1, min_roi_bp=0)], 10000, 1000,
                      min_profit_pct=1.005)
    assert res["threshold_bp"] == 101, res
    # #6: partial_loss_max == 0 je platný strop, nie "žiadne obmedzenie".
    legs = [{"stake_minor": 5000, "price": 2.0, "outcome": "home", "bookmaker": "A", "account": "acc0"},
            {"stake_minor": 5000, "price": 2.0, "outcome": "away", "bookmaker": "B", "account": "acc1"}]
    orders = al.rank_orders(legs, None, {"partial_loss_max_minor": 0})
    assert orders and all(o["admissible"] is False for o in orders), orders
    try:
        al.verify_fixed(_row(), [4760, 5236], 100, accounts=[_acc(0), _acc(1)],
                        limits={"partial_loss_max_minor": 0})
        raise AssertionError("limit 0 musí odmietnuť")
    except Exception as e:
        assert getattr(e, "code", None) == "infeasible", e
    # #7: below_threshold len keď je prah skutočným blokátorom.
    accs = [_acc(0, partial_loss_max=50), _acc(1, partial_loss_max=50)]
    res = al.allocate(_row(), accs, 10000, 1000, min_profit_pct=1.0)
    assert res["variants"] == [] and "below_threshold" not in _codes(res), res
    assert "partial_loss_max" in _codes(res), res


def test_verify_fixed_min_roi_and_input_guards():
    row = _row()
    # Account min_roi_bp=600 (6.00%) must reject a 4.76% vector even if threshold_bp=100
    try:
        al.verify_fixed(row, [4760, 5236], 100, accounts=[_acc(0, min_roi_bp=600), _acc(1, min_roi_bp=100)])
        raise AssertionError("verify_fixed musí vynútiť účtové min_roi_bp")
    except Exception as e:
        assert getattr(e, "code", None) == "infeasible", e
    # Invalid / non-int / bool threshold_bp must fail closed instead of coercing to 0
    for bad_thr in (None, 500.0, True, False, "500"):
        try:
            al.verify_fixed(row, [4760, 5236], bad_thr)
            raise AssertionError(f"verify_fixed musí odmietnuť threshold_bp={bad_thr!r}")
        except Exception as e:
            assert getattr(e, "code", None) == "infeasible", (bad_thr, e)
    # Truncated prices override must fail instead of falling back to row prices
    try:
        al.verify_fixed(row, [4760, 5236], 100, prices=[2.20])
        raise AssertionError("verify_fixed musí odmietnuť neúplný zoznam prices")
    except Exception as e:
        assert getattr(e, "code", None) == "infeasible", e
    # Bool limits must not be treated as int partial_loss_max=0/1 in rank_orders
    legs = [{"stake_minor": 5000, "price": 2.0, "outcome": "home", "bookmaker": "A", "account": "acc0"},
            {"stake_minor": 5000, "price": 2.0, "outcome": "away", "bookmaker": "B", "account": "acc1"}]
    for bad_lim in (False, True):
        orders = al.rank_orders(legs, None, bad_lim)
        assert orders and all(o["admissible"] is True for o in orders), (bad_lim, orders)


def test_allocation_requires_both_leg_caps():
    from .redesign.bettracker_store import BetError

    # 413 @ 2.00: only 400 @ 2.10 clears both cent floors on the euro grid.
    row = _row(("2", "2.1"))
    stakes = [413, 400]
    for i, field in itertools.product(range(2), ("max_minor", "stake_max")):
        accounts = [_acc(0, stake_min=413, stake_max=413), _acc(1, step=100)]
        source = accounts[i] if field == "max_minor" else accounts[i]["rules"]
        source[field] = stakes[i]
        assert _variant(al.allocate(row, accounts, 913, 0, min_profit_pct=1), stakes)
        assert al.verify_fixed(row, stakes, 100, accounts=accounts)["worst_minor"] == 13
        for bad in ("missing", None, False, True, str(stakes[i] - 1), 0, -1):
            if bad == "missing":
                del source[field]
            else:
                source[field] = bad
            for manual in (None, stakes):
                result = al.allocate(row, accounts, 913, 0, min_profit_pct=1, stakes_minor=manual)
                assert not result["variants"] and "invalid_rules" in _codes(result), (i, field, bad)
            try:
                al.verify_fixed(row, stakes, 100, accounts=accounts)
            except BetError as exc:
                assert exc.code == "infeasible" and "invalid_rules" in _codes(exc.extra)
            else:
                raise AssertionError((i, field, bad))


def test_exposure_void_includes_bounded_unknowns():
    t1 = {"ordinal": 0, "submission": "accepted", "result": "open", "native": {"outcome": "home"},
          "accepted_minor": 4760, "accepted_odds": "2.20", "open_minor": 4760, "pnl": 0}
    unk2 = {"ordinal": 1, "submission": "unknown", "result": "none", "native": {"outcome": "away"},
            "planned_minor": 5236, "planned_odds": "2.00", "upper_minor": 6000,
            "observed_minor": 5236, "observed_odds": "2.00", "attempts": []}
    ex = al.exposure([t1, unk2])
    # Voiding t1 leaves bounded unknown unk2 exposed up to -6000; voiding unk2 leaves t1 exposed to -4760.
    assert ex["void_worst_minor"] == -6000 and ex["void_loss_minor"] == 6000, ex
    # Two bounded unknowns: voiding one still leaves the other exposed.
    u1 = {"ordinal": 0, "submission": "unknown", "result": "none", "native": {"outcome": "home"},
          "planned_minor": 3000, "planned_odds": "2.00", "upper_minor": 3000, "attempts": []}
    u2 = {"ordinal": 1, "submission": "unknown", "result": "none", "native": {"outcome": "away"},
          "planned_minor": 5000, "planned_odds": "2.00", "upper_minor": 5000, "attempts": []}
    ex2 = al.exposure([u1, u2])
    assert ex2["void_worst_minor"] == -5000 and ex2["void_loss_minor"] == 5000, ex2


def run() -> None:
    test_plan_table_cents()
    test_plan_table_grids_and_cap()
    test_bruteforce_small_grids()
    test_q_ge_1_and_threshold()
    test_ineligible_accounts_and_bounds()
    test_partial_loss_and_order()
    test_rank_orders_history()
    test_exposure_scenarios()
    test_exposure_unknown()
    test_betproof_scanner_shape_and_residual()
    test_verify_fixed_continuation()
    test_manual_stakes_and_limits()
    test_riskcheck_regressions()
    test_verify_fixed_min_roi_and_input_guards()
    test_allocation_requires_both_leg_caps()
    test_exposure_void_includes_bounded_unknowns()
if __name__ == "__main__":
    run()
    print("tests_allocation OK")
