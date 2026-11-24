"""Testy pravidiel vyhodnotenia podľa herných plánov (settlement_rules) a ich vplyvu na triedu tipu.

Očakávané výplaty sú prepísané priamo z textu herného plánu TIPOS čl. 11/8/d (účinný 11. 5. 2026),
nie odvodené z implementácie. Spustenie: python -m surebet.tests (alebo python -m surebet.settlement_rules_tests)
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from . import settlement_rules
from .arbitrage import classify_opportunities
from .models import Event, Quote

NOW = time.time()


def _ops(sport: str, quotes, live: bool = False):
    e = Event("e", sport, "Liga", "Domáci", "Hostia", datetime.now(timezone.utc) + timedelta(hours=3), live=live)
    for market, outcome, book, price in quotes:
        e.add_quote(market, outcome, Quote(book, price, updated=NOW))
    return classify_opportunities([e], [], 100, 0.01)


def _all(ops):
    return ops.confirmed + ops.provisional


def test_tipos_asian_handicap_table() -> None:
    """Čl. 11/8/d: d = rozdiel domáci − hostia + H. Domáci: d ≥ +0,5 výhra (bod 1), d = +0,5 výhra (1+k)/2
    (bod 2, rozpor), +0,25 neuvedené, 0 -> 1,00, −0,25 -> 0,5. Hostia: −0,25 -> (1+k)/2, +0,25 -> 0,5."""
    k = 2.0
    ah = settlement_rules.tipos_ah
    literal = {  # (rozdiel, H, výsledok) -> násobok vkladu podľa doslovného textu (horšia možnosť pri rozpore)
        (1, -0.5, "home"): 1.5, (2, -0.5, "home"): 2.0, (0, -0.5, "home"): 0.0,
        (0, -0.25, "home"): 0.5, (1, -0.25, "home"): 2.0, (0, 0.0, "home"): 1.0, (0, 0.25, "home"): 0.0,
        (0, 0.5, "home"): 1.5, (1, -0.75, "home"): 0.0,
        (0, -0.5, "away"): 2.0, (1, -0.5, "away"): 0.0, (0, 0.25, "away"): 0.5,
        (0, -0.25, "away"): 1.5, (0, 0.0, "away"): 1.0, (1, -1.5, "away"): 2.0,
    }
    for (x, h, o), want in literal.items():
        assert ah(x, h, o, k, assume=False) == want, (x, h, o, ah(x, h, o, k, False), want)
    # predpoklad „bod 2 je preklep pre +0,25“: domáci pri +0,5 vyhrá celé, pri +0,25 polovicu
    assert ah(1, -0.5, "home", k, assume=True) == 2.0 and ah(0, 0.25, "home", k, assume=True) == 1.5


def test_tipos_home_half_line_needs_assumption() -> None:
    """Tipos AH domácich −0,5 proti Fortune: pri výhre o 1 gól doslovne len (1+k)/2 -> −22,5 % -> neistý tip."""
    ops = _ops("soccer", [("ah_-0.5", "home", "Tipos", 2.1), ("ah_-0.5", "away", "FortunaSK", 2.1)])
    assert not ops.confirmed and len(ops.provisional) == 1, (ops.confirmed, ops.provisional)
    sb = ops.provisional[0]
    assert "settlement_assumption" in sb.reasons and "tipos_ah_half" in sb.assumptions, (sb.reasons, sb.assumptions)
    # nezávisle: vklady 50/50, domáci vyhrajú o 1 -> Tipos 50 · (1 + 2,1) / 2 = 77,5, Fortuna 0
    stakes = {l.bookmaker: l.stake for l in sb.legs}
    assert stakes == {"Tipos": 50.0, "FortunaSK": 50.0}, stakes
    assert settlement_rules.worst_profit(sb, ["Tipos", "Fortuna"], ["ah_-0.5", "ah_-0.5"], False) == -22.5


def test_tipos_away_side_and_points_note() -> None:
    """Strana hostí je v čl. 11/8/d bez rozporu -> tip ostáva v triede; body majú len poznámku k výkladu."""
    ops = _ops("soccer", [("ah_-0.5", "home", "FortunaSK", 2.1), ("ah_-0.5", "away", "Tipos", 2.1)])
    assert [s.klass for s in _all(ops)] == ["confirmed"], [(s.klass, s.reasons) for s in _all(ops)]
    assert ops.confirmed[0].basis == "conditional" and ops.confirmed[0].assumptions == ["postponement_window"]
    ops = _ops("basketball", [("pts_ah_-4.5", "home", "FortunaSK", 2.1), ("pts_ah_-4.5", "away", "Tipos", 2.1)])
    assert [s.klass for s in _all(ops)] == ["confirmed"], [(s.klass, s.reasons) for s in _all(ops)]
    assert "tipos_ah_units" in ops.confirmed[0].assumptions, ops.confirmed[0].assumptions


def test_bet365_live_exceptions() -> None:
    """Úzke výnimky Bet365: LIVE handicap od skóre v čase stávky, LIVE basketbal 4. štvrtina s predĺžením.
    Prematch handicap a LIVE súčet zápasu sa nezahadzujú (nie plošný zákaz)."""
    ops = _ops("soccer", [("ah_-0.5", "home", "Bet365", 2.1), ("ah_-0.5", "away", "FortunaSK", 2.1)], live=True)
    assert not _all(ops) and ops.invalid["settlement_incompatible"] == 1, (_all(ops), ops.invalid)
    ops = _ops("basketball", [("q4_pts_totals_50.5", "over", "Bet365", 2.1),
                              ("q4_pts_totals_50.5", "under", "FortunaSK", 2.1)], live=True)
    assert not _all(ops) and ops.invalid["settlement_incompatible"] == 1, (_all(ops), ops.invalid)
    ops = _ops("basketball", [("q3_pts_totals_50.5", "over", "Bet365", 2.1),
                              ("q3_pts_totals_50.5", "under", "FortunaSK", 2.1)], live=True)
    assert len(_all(ops)) == 1, ops.invalid
    ops = _ops("soccer", [("ah_-0.5", "home", "Bet365", 2.1), ("ah_-0.5", "away", "FortunaSK", 2.1)])
    assert len(_all(ops)) == 1 and not ops.invalid, ops.invalid


def test_bet365_reference_only_and_hockey_ot() -> None:
    """Bet365 nie je na zozname ÚRHH -> len referenčný (neistý tip). Hokejový trh s predĺžením navyše
    predpokladá, že súťaž nie je „Regulation Only“; riadny čas (rt_) a 3-cestné trhy ten predpoklad nemajú."""
    saved = settlement_rules.REFERENCE_ONLY
    try:
        settlement_rules.REFERENCE_ONLY = frozenset({"bet365"})       # predvolené REFERENCE_ONLY_BOOKS
        ops = _ops("soccer", [("h2h", "home", "Bet365", 2.3), ("h2h", "draw", "FortunaSK", 4.0),
                              ("h2h", "away", "Tipos", 4.5)])
        assert not ops.confirmed and [s.reasons for s in ops.provisional] == [["reference_only"]], \
            [(s.klass, s.reasons) for s in _all(ops)]
        ops = _ops("icehockey", [("totals_5.5", "over", "Bet365", 2.1), ("totals_5.5", "under", "FortunaSK", 2.1)])
        sb = _all(ops)[0]
        assert sb.klass == "provisional" and "bet365_regulation_only" in sb.assumptions, (sb.klass, sb.assumptions)
        assert set(sb.reasons) == {"settlement_assumption", "reference_only"}, sb.reasons
        ops = _ops("icehockey", [("rt_totals_5.5", "over", "Bet365", 2.1),
                                 ("rt_totals_5.5", "under", "FortunaSK", 2.1)])
        assert "bet365_regulation_only" not in _all(ops)[0].assumptions
        settlement_rules.REFERENCE_ONLY = frozenset()  # REFERENCE_ONLY_BOOKS= (prázdne) -> Bet365 ako bežná noha
        ops = _ops("soccer", [("h2h", "home", "Bet365", 2.3), ("h2h", "draw", "FortunaSK", 4.0),
                              ("h2h", "away", "Tipos", 4.5)])
        assert [s.klass for s in _all(ops)] == ["confirmed"], [(s.klass, s.reasons) for s in _all(ops)]
        assert ops.confirmed[0].basis == "unknown"           # Bet365 bez slovenského herného plánu
    finally:
        settlement_rules.REFERENCE_ONLY = saved


def test_event_assumptions() -> None:
    """Fortuna × Tipos: rôzne lehoty pre odložený zápas -> podmienené; tenis s Fortunou: rozpor pri skreči.
    Stávkovka bez herného plánu v repozitári -> neznáme; nikdy „strict“ bez oboch herných plánov."""
    ops = _ops("tennis", [("h2h", "home", "FortunaSK", 2.1), ("h2h", "away", "Tipos", 2.1)])
    sb = _all(ops)[0]
    assert sb.basis == "conditional" and sb.assumptions == ["fortuna_retirement", "postponement_window"], \
        (sb.basis, sb.assumptions)
    ops = _ops("tennis", [("h2h", "home", "TipsportSK", 2.1), ("h2h", "away", "Tipos", 2.1)])
    assert _all(ops)[0].basis == "unknown", _all(ops)[0].basis
    for code in settlement_rules.ASSUMPTIONS:
        assert settlement_rules.text(code), code


def run() -> None:
    test_tipos_asian_handicap_table()
    test_tipos_home_half_line_needs_assumption()
    test_tipos_away_side_and_points_note()
    test_bet365_live_exceptions()
    test_bet365_reference_only_and_hockey_ot()
    test_event_assumptions()
    print("settlement_rules_tests: Tipos AH 11/8/d, Bet365 výnimky, referenčné stávkovky, predpoklady OK")


if __name__ == "__main__":
    run()
