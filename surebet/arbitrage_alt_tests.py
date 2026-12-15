"""Nezávislé testy alternative(): distinct-bookmaker najlepšia kladná náhrada, bez dedenia dôkazov."""
from __future__ import annotations

import itertools
import math
from datetime import datetime, timedelta, timezone

from .arbitrage import alternative, calc_stakes, find_surebets
from .models import Event, Quote, Surebet

T0 = datetime(2030, 1, 1, 18, 0, tzinfo=timezone.utc)


def _ev3(rows):
    ev = Event("e", "soccer", "L", "A", "B", T0 + timedelta(hours=2))
    for outcome, book, price in rows:
        ev.add_quote("h2h", outcome, Quote(book, price, updated=1_800_000_000.0,
                                           ref=f"fx-{book}", trace=f"{book}|m-{outcome}|s-{outcome}"))
    return ev


def _top(ev, **kw):
    found = find_surebets([ev], 100, 0, 1000, **kw)
    assert found, "očakávaný top surebet"
    return found[0]


def _books(sb):
    return [l.bookmaker for l in sb.legs]


def test_scanner_two_way_regression() -> None:
    now = 1_800_000_000.0
    ev = Event("m", "soccer", "L", "A", "B", T0 + timedelta(hours=2))
    ev.add_quote("ah_-0.5", "home", Quote("Bet365", 2.10, updated=now))
    ev.add_quote("ah_-0.5", "away", Quote("TipsportCZ", 2.00, updated=now))
    ev.add_quote("ah_-0.5", "away", Quote("Pinnacle (PS3838)", 2.05, updated=now))
    ev.add_quote("ah_-0.5", "away", Quote("Stake", 2.20, updated=now))
    my = ["bet365", "tipsport", "pinnacle"]
    top = find_surebets([ev], 100, 0, 30, books=my, now=now)[0]
    assert set(_books(top)) == {"Bet365", "Pinnacle (PS3838)"}
    alt = alternative(top, 100, books=my, now=now)
    assert alt is not None and set(_books(alt)) == {"Bet365", "TipsportCZ"}, alt
    assert alt.profit_pct > 0, alt


def test_duplicate_three_way_distinct_optimum() -> None:
    now = 1_800_000_000.0
    rows = [
        ("home", "Bet365", 3.10), ("home", "Pinnacle", 2.90), ("home", "Stake", 2.70),
        ("draw", "Bet365", 3.60), ("draw", "TipsportSK", 3.30),
        ("away", "Pinnacle", 3.40), ("away", "Stake", 3.20),
    ]
    ev = _ev3(rows)
    top = _top(ev, now=now)
    # top: Bet365 home/draw duplicate -> alt musí mať 3 rôznych bookmakerov a >0 zisk
    assert len(set(_books(top))) < 3, top.legs
    alt = alternative(top, 100, now=now)
    assert alt is not None, "očakávaná distinct alternatíva"
    assert len(set(_books(alt))) == 3, alt.legs
    assert alt.profit_pct > 0, alt
    assert alt.market == top.market and alt.event is top.event
    ev = _ev3([("home", "Bet365", 3.46), ("home", "Stake", 3.19),
               ("draw", "Bet365", 3.53), ("draw", "Stake", 3.34), ("away", "Pinnacle", 3.60)])
    rounded = alternative(_top(ev, now=now), 25, round_to=1, now=now)
    assert rounded and rounded.profit_pct == 12.96, rounded and rounded.profit_pct
    # optimum voči brute force nad rovnakými pravidlami (distinct bookmaker, >0, nie top kombinácia)
    best = None
    by_out = {}
    for o, b, p in rows:
        by_out.setdefault(o, []).append((b, p))
    for combo in itertools.product(*(by_out[o] for o in ("home", "draw", "away"))):
        if len({b for b, _ in combo}) != 3:
            continue
        prices = [p for _, p in combo]
        if sum(1 / p for p in prices) >= 1:
            continue
        profit, _ = calc_stakes(prices, 100)
        if profit <= 0:
            continue
        if best is None or profit > best[0]:
            best = (profit, {b for b, _ in combo})
    assert best is not None and alt.profit_pct >= best[0] - 0.011, (alt.profit_pct, best)


def test_no_feasible_returns_none_and_stale_excluded() -> None:
    now = 1_800_000_000.0
    # duplicitný top (Bet365 home+draw), ale každá distinct kombinácia je záporná -> None
    rows = [
        ("home", "Bet365", 3.10), ("home", "Pinnacle", 1.60),
        ("draw", "Bet365", 3.60), ("draw", "TipsportSK", 1.70),
        ("away", "Pinnacle", 3.40),
    ]
    ev2 = _ev3(rows)
    top = _top(ev2, now=now)
    assert len(set(_books(top))) < 3, top.legs
    assert alternative(top, 100, now=now) is None
    # čerstvosť: jediný distinct kurz je starý -> None pri max_age, bez limitu existuje
    ev3 = Event("y", "tennis", "L", "A", "B", T0 + timedelta(hours=2))
    ev3.add_quote("h2h", "home", Quote("Bet365", 2.10, updated=now))
    ev3.add_quote("h2h", "away", Quote("Bet365", 2.10, updated=now - 9999))
    ev3.add_quote("h2h", "away", Quote("Pinnacle", 2.05, updated=now))
    top3 = _top(ev3, now=now)
    assert _books(top3) == ["Bet365", "Pinnacle"], top3.legs
    assert alternative(top3, 100, max_age_sec=60, now=now) is None
    assert alternative(top3, 100, now=now) is None
    ev3.add_quote("h2h", "away", Quote("TipsportSK", 2.01, updated=now - 9999))
    assert alternative(top3, 100, max_age_sec=60, now=now) is None
    alt3 = alternative(top3, 100, now=now)
    assert alt3 is not None and alt3.legs[1].bookmaker == "TipsportSK", alt3
    assert alternative(top3, 100, now=now, family=lambda _: "same") is None
    assert alternative(top3, 100, now=now, min_profit=10) is None
    assert alternative(top3, 100, now=now, max_profit=1) is None


def test_no_proof_copied_and_original_untouched() -> None:
    now = 1_800_000_000.0
    # top zmieša rodiny (Pinnacle home najlepší z rodiny, Bet365 away); alt otočí nohy
    rows = [("home", "Bet365", 2.20), ("away", "Bet365", 2.20),
            ("home", "Pinnacle", 2.05), ("away", "TipsportSK", 2.05),
            ("away", "Pinnacle", 2.02)]
    ev = Event("z", "tennis", "L", "A", "B", T0 + timedelta(hours=2))
    for outcome, book, price in rows:
        ev.add_quote("h2h", outcome, Quote(book, price, updated=now, ref=f"fx-{book}",
                                           trace=f"{book}|m|{outcome}"))
    top = _top(ev, now=now)
    top.identity_verified, top.identity_valid_until = True, now + 3600
    top.sb_shadow = {"x": 1}
    alt = alternative(top, 100, now=now)
    # bežný (non-duplicate) prípad: aspoň jedna zmenená noha; distinct sa vyžaduje len u duplicitného topu
    assert alt is not None and [(l.outcome, l.bookmaker) for l in alt.legs] != [(l.outcome, l.bookmaker) for l in top.legs], alt
    assert alt.identity_verified is False and alt.identity_valid_until is None
    assert alt.event.identity_proof is top.event.identity_proof  # event z volajúceho; overí ho až vlastná validate
    assert not hasattr(alt, "sb_shadow") or getattr(alt, "sb_shadow", None) is None
    assert top.identity_verified is True and top.sb_shadow == {"x": 1}  # originál nedotknutý
    assert alt.key != top.key


def test_flipped_book_excluded() -> None:
    now = 1_800_000_000.0
    ev = Event("f", "icehockey", "L", "A", "B", T0 + timedelta(hours=2))
    # dvaja súhlasia (Bet365, Stake: domáci favorit), Pinnacle opačne -> flipped ju vylúči
    for book in ("Bet365", "Stake"):
        ev.add_quote("h2h", "home", Quote(book, 1.40, updated=now))
        ev.add_quote("h2h", "away", Quote(book, 3.20, updated=now))
    ev.add_quote("h2h", "home", Quote("Pinnacle", 3.90, updated=now))
    ev.add_quote("h2h", "away", Quote("Pinnacle", 1.45, updated=now))
    ev.add_quote("h2h_regtime", "home", Quote("Bet365", 2.60, updated=now))
    ev.add_quote("h2h_regtime", "draw", Quote("Bet365", 3.80, updated=now))
    ev.add_quote("h2h_regtime", "away", Quote("Bet365", 3.60, updated=now))
    ev.add_quote("h2h_regtime", "home", Quote("Stake", 2.25, updated=now))
    ev.add_quote("h2h_regtime", "draw", Quote("Stake", 3.25, updated=now))
    ev.add_quote("h2h_regtime", "away", Quote("Stake", 3.05, updated=now))
    ev.add_quote("h2h_regtime", "home", Quote("Pinnacle", 3.80, updated=now))
    ev.add_quote("h2h_regtime", "draw", Quote("Pinnacle", 4.10, updated=now))
    ev.add_quote("h2h_regtime", "away", Quote("Pinnacle", 2.90, updated=now))
    tops = [s for s in find_surebets([ev], 100, 0, 1000, now=now) if s.market == "h2h_regtime"]
    assert tops, "očakávaný regtime surebet"
    for top in tops:
        alt = alternative(top, 100, now=now)
        if alt is not None:
            assert all(l.bookmaker != "Pinnacle" for l in alt.legs), alt.legs


def test_exact_breakeven_cliff_not_returned() -> None:
    now = 1_800_000_000.0
    # 1/13.5 + 1/1.08 == 2/27 + 25/27 == 1 exactly; IEEE-754 float gives 0.9999999999999999 < 1.
    ev = Event("cliff", "tennis", "L", "A", "B", T0 + timedelta(hours=2))
    ev.add_quote("h2h", "home", Quote("BookC", 14.0, updated=now))
    ev.add_quote("h2h", "home", Quote("BookA", 13.5, updated=now))
    ev.add_quote("h2h", "away", Quote("BookB", 1.08, updated=now))
    top = find_surebets([ev], 1.89, 0.0, now=now)[0]
    assert alternative(top, 1.89, now=now) is None


def run() -> None:
    test_scanner_two_way_regression()
    test_duplicate_three_way_distinct_optimum()
    test_no_feasible_returns_none_and_stale_excluded()
    test_no_proof_copied_and_original_untouched()
    test_flipped_book_excluded()
    test_exact_breakeven_cliff_not_returned()
    print("arbitrage_alt_tests: OK")


if __name__ == "__main__":
    run()
