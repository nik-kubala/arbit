"""Testy rozšíreného pokrytia trhov: úseky, gemy/body, európsky handicap a páry čiar (celé/štvrtinové).

Výplaty sa overujú NEZÁVISLÝM vyhodnotením stávky podľa pravidiel (ázijské: výhra/vrátenie/prehra po
častiach čiary; prísne: vrátenie aj polovičná výhra = 0), nie cez arbitrage.full_win.
Spustenie: python -m surebet.tests (alebo python -m surebet.market_coverage_tests)
"""
from __future__ import annotations

import random
import time
from datetime import datetime, timedelta, timezone

from .arbitrage import classify_opportunities, find_surebets, leg_market
from .markets import parse
from .models import Event, ProvisionalGroup, Quote

T0 = datetime(2030, 1, 1, 18, 0, tzinfo=timezone.utc)
NOW = time.time()          # arbitráž číta reálne hodiny (AGENTS.md)


def _ev(sport: str, quotes: list[tuple[str, str, str, float]], eid: str = "e") -> Event:
    e = Event(eid, sport, "Liga", "Domáci", "Hostia", T0 + timedelta(hours=2))
    for market, outcome, book, price in quotes:
        e.add_quote(market, outcome, Quote(book, price, updated=NOW))
    return e


def _scan(sport: str, quotes, min_profit: float = 0.01):
    return find_surebets([_ev(sport, quotes)], 100.0, min_profit)


# ------------------------------------------------------------------ nezávislé vyhodnotenie stávky
def _settle(market: str, outcome: str, state: int, price: float, strict: bool) -> float:
    """Násobok vkladu, ktorý noha vráti v celom stave (góly/body/gemy, resp. rozdiel domáci − hostia)."""
    mk = parse(market)
    if mk.family == "eh":                                   # 3-cestný: domáci + čiara proti hosťom
        d = state + mk.line
        won = {"home": d > 0, "draw": d == 0, "away": d < 0}[outcome]
        return price if won else 0.0
    q = mk.line * 4
    parts = (mk.line,) if q % 2 == 0 else (mk.line - 0.25, mk.line + 0.25)
    out = 0.0
    for c in parts:
        d = {"over": state - c, "under": c - state, "home": state + c, "away": -(state + c)}[outcome]
        out += (price if d > 0 else (0.0 if strict else 1.0) if d == 0 else 0.0) / len(parts)
    if strict and out < price:
        out = 0.0                                           # prísne: len celá výhra platí
    return out


def _payouts(sb, states) -> list[float]:
    return [sum(leg.stake * _settle(leg_market(sb.market, leg.outcome), leg.outcome, s, leg.price, strict)
                for leg in sb.legs) for strict in (False, True) for s in states]


def _guaranteed(sb, states) -> None:
    """Pri každom stave a oboch spôsoboch vyhodnotenia aspoň vklad + vykázaný zisk (zaokrúhlenie 0.02)."""
    floor = sb.total_stake * (1 + sb.profit_pct / 100) - 0.02
    worst = min(_payouts(sb, states))
    assert worst >= floor and worst > sb.total_stake, (sb.market, sb.profit_pct, worst, floor)


TOTAL_STATES = range(0, 25)
MARGIN_STATES = range(-15, 16)


# ------------------------------------------------------------------ páry čiar: kladné prípady
def test_whole_and_half_line_pair() -> None:
    """Viac 2.0 (A) + Menej 2.5 (B): pri 2 góloch Viac vráti vklad a Menej vyhrá, inak vyhrá jedna noha celá."""
    found = _scan("soccer", [("totals_2.0", "over", "BookA", 2.15), ("totals_2.0", "under", "BookA", 1.70),
                             ("totals_2.5", "over", "BookB", 1.70), ("totals_2.5", "under", "BookB", 2.15)])
    assert [(s.market, s.profit_pct) for s in found] == [("totals_2.0~totals_2.5", 7.5)], \
        [(s.market, s.profit_pct) for s in found]
    sb = found[0]
    assert {(leg.outcome, leg.bookmaker) for leg in sb.legs} == {("over", "BookA"), ("under", "BookB")}
    _guaranteed(sb, TOTAL_STATES)
    # explicitné stavy pri vkladoch 50/50: 0–1 gól 107.5; 2 góly 50 (vrátenie) + 107.5; 3+ gólov 107.5
    stakes = {leg.outcome: leg.stake for leg in sb.legs}
    assert stakes == {"over": 50.0, "under": 50.0}, stakes
    asian = _payouts(sb, (1, 2, 3))[:3]
    assert [round(x, 2) for x in asian] == [107.5, 157.5, 107.5], asian


def test_middle_half_lines() -> None:
    """Viac 2.5 + Menej 3.5: pri 3 góloch vyhrajú obe – skutočná arbitráž z rôznych čiar."""
    found = _scan("soccer", [("totals_2.5", "over", "BookA", 2.30), ("totals_3.5", "under", "BookB", 2.30)])
    assert [s.market for s in found] == ["totals_2.5~totals_3.5"]
    _guaranteed(found[0], TOTAL_STATES)


def test_quarter_handicap_pair() -> None:
    """Domáci −0.25 (A) + hostia +0.5 (B): pri remíze domáci stratia polovicu, hostia vyhrajú."""
    found = _scan("soccer", [("ah_-0.25", "home", "BookA", 2.20), ("ah_-0.5", "away", "BookB", 2.05)])
    assert [s.market for s in found] == ["ah_-0.25~ah_-0.5"], [s.market for s in found]
    _guaranteed(found[0], MARGIN_STATES)
    assert leg_market(found[0].market, "home") == "ah_-0.25" and leg_market(found[0].market, "away") == "ah_-0.5"


def test_european_handicap_partition() -> None:
    """EH −1.0 (0:1): domáci vyhrá o 2+, remíza = výhra o 1, hostia = remíza alebo prehra domácich."""
    found = _scan("soccer", [("eh_-1.0", "home", "BookA", 3.40), ("eh_-1.0", "draw", "BookB", 4.60),
                             ("eh_-1.0", "away", "BookB", 2.25)])
    assert [s.market for s in found] == ["eh_-1.0"]
    _guaranteed(found[0], MARGIN_STATES)
    # bez remízy trh nie je úplný rozklad -> nič
    assert _scan("soccer", [("eh_-1.0", "home", "BookA", 3.40), ("eh_-1.0", "away", "BookB", 2.25)]) == []


def test_period_and_set_markets() -> None:
    # úsek v riadnom čase je 1X2 aj bez ponúknutej remízy
    assert _scan("icehockey", [("p1_h2h", "home", "BookA", 2.6), ("p1_h2h", "away", "BookB", 2.6)]) == []
    found = _scan("icehockey", [("p1_h2h", "home", "BookA", 3.0), ("p1_h2h", "draw", "BookB", 2.6),
                                ("p1_h2h", "away", "BookB", 3.6)])
    assert [s.market for s in found] == ["p1_h2h"]
    # set tenisu bez remízy: dvojcestný
    found = _scan("tennis", [("set2_h2h", "home", "BookA", 2.1), ("set2_h2h", "away", "BookB", 2.1)])
    assert [s.market for s in found] == ["set2_h2h"]
    found = _scan("tennis", [("games_totals_22.5", "over", "BookA", 2.1),
                             ("games_totals_22.5", "under", "BookB", 2.1)])
    assert [s.market for s in found] == ["games_totals_22.5"]


# ------------------------------------------------------------------ falošné príležitosti
def test_line_pair_false_positives() -> None:
    cases = {
        # rovnaká celá čiara: pri 2 góloch sa obe vracajú -> 0 %, nie 5 %
        "same_whole_line": ("soccer", [("totals_2.0", "over", "BookA", 2.10), ("totals_2.0", "under", "BookB", 2.10)]),
        # rovnaká štvrtinová čiara: stav 2 nevyhrá celá žiadna noha (ázijsky možno kladné – zámerne vynechané)
        "same_quarter_line": ("soccer", [("totals_2.25", "over", "BookA", 2.10),
                                         ("totals_2.25", "under", "BookB", 2.10)]),
        # Viac 2.5 + Menej 2.0: pri 2 góloch Viac prehrá a Menej sa len vráti -> strata
        "over_half_under_whole": ("soccer", [("totals_2.5", "over", "BookA", 2.20),
                                             ("totals_2.0", "under", "BookB", 2.20)]),
        # medzera: domáci −1.5 (o 2+) a hostia +0.5 (remíza/výhra hostí) – výhra domácich o 1 = obe prehrajú
        "handicap_gap": ("soccer", [("ah_-1.5", "home", "BookA", 2.60), ("ah_-0.5", "away", "BookB", 2.60)]),
        # rovnaký celý handicap: remíza po handicape vráti obe
        "same_whole_handicap": ("soccer", [("ah_-1.0", "home", "BookA", 2.10), ("ah_-1.0", "away", "BookB", 2.10)]),
        # iný úsek / rozsah / tím / jednotka sa nikdy nespája
        "half_vs_match": ("soccer", [("1h_totals_1.5", "over", "BookA", 2.4), ("totals_2.5", "under", "BookB", 2.4)]),
        "regulation_vs_ot": ("icehockey", [("rt_totals_4.0", "over", "BookA", 2.4),
                                           ("totals_5.0", "under", "BookB", 2.4)]),
        "team_vs_match": ("soccer", [("home_totals_1.0", "over", "BookA", 2.4), ("totals_2.0", "under", "BookB", 2.4)]),
        "set_vs_match_games": ("tennis", [("set1_games_totals_8.5", "over", "BookA", 2.4),
                                          ("games_totals_22.5", "under", "BookB", 2.4)]),
        "ah_vs_eh": ("soccer", [("eh_-1.0", "home", "BookA", 2.6), ("ah_-1.0", "away", "BookB", 2.6)]),
        # tá istá stávkovka pod dvoma identitami
        "same_family": ("soccer", [("totals_2.5", "over", "TipsportSK", 2.3), ("totals_3.5", "under", "TipsportCZ", 2.3)]),
    }
    for name, (sport, quotes) in cases.items():
        found = _scan(sport, quotes)
        assert found == [], (name, [(s.market, s.profit_pct) for s in found])


def test_random_ladders_never_false() -> None:
    """Náhodné rebríky čiar dvoch stávkoviek: každá nájdená príležitosť je zaručená nezávislým
    vyhodnotením a najlepšia v trhu sa zhoduje s hrubou silou nad dvojicami s istou výhrou."""
    rnd = random.Random(20261123)
    totals = [x / 4 for x in range(2, 21)]                  # 0.5 … 5.0 po štvrtinách
    hcps = [x / 4 for x in range(-12, 13)]                  # −3.0 … +3.0
    checked = 0
    for i in range(250):
        quotes = []
        for book in ("BookA", "BookB"):
            for x in rnd.sample(totals, 6):
                for o in ("over", "under"):
                    quotes.append((_tk(x), o, book, round(rnd.uniform(1.3, 3.6), 2)))
            for x in rnd.sample(hcps, 6):
                for o in ("home", "away"):
                    quotes.append((_ak(x), o, book, round(rnd.uniform(1.3, 3.6), 2)))
        found = _scan("soccer", quotes)
        for sb in found:
            fam = parse(leg_market(sb.market, sb.legs[0].outcome)).family
            _guaranteed(sb, TOTAL_STATES if fam == "totals" else MARGIN_STATES)
            checked += 1
        for fam, states in (("totals", TOTAL_STATES), ("ah", MARGIN_STATES)):
            want = _brute_best(quotes, fam, states)
            got = max((s.profit_pct for s in found if parse(leg_market(s.market, s.legs[0].outcome)).family == fam),
                      default=None)
            # zisk enginu je po zaokrúhlení vkladov na centy, hrubá sila bez neho -> tolerancia 0.05 p. b.
            assert (want is None) == (got is None) and (want is None or abs(want - got) < 0.05), (i, fam, want, got)
    assert checked > 50, checked                            # test naozaj niečo overil


def _tk(x: float) -> str:
    from .markets import line_text
    return f"totals_{line_text(x)}"


def _ak(x: float) -> str:
    from .markets import line_text
    return f"ah_{line_text(x, signed=True)}"


def _brute_best(quotes, fam: str, states) -> float | None:
    """Najlepšia dvojica dvoch stávkoviek, ktorá aj pri PRÍSNOM vyhodnotení (vrátenie = 0) nikdy neprehrá."""
    up, down = ("over", "under") if fam == "totals" else ("home", "away")
    legs = [(m, o, b, p) for m, o, b, p in quotes if parse(m).family == fam]
    best = None
    for ma, oa, ba, pa in legs:
        if oa != up:
            continue
        for mb, ob, bb, pb in legs:
            if ob != down or bb == ba:
                continue
            ra, rb = 1 / pa, 1 / pb                        # vklady s rovnakou výplatou 1
            worst = min(ra * _settle(ma, oa, s, pa, True) + rb * _settle(mb, ob, s, pb, True) for s in states)
            if worst < 1 - 1e-9:
                continue                                    # stav bez celej výhry -> nie je istá
            profit = (1 / (ra + rb) - 1) * 100
            if profit >= 0.01 and (best is None or profit > best):
                best = profit
    return None if best is None else round(best, 2)


def test_classify_line_pair() -> None:
    """Klasifikácia zvládne trh páru čiar; pri neistom poradí strán ide len pár totals, nie handicapov."""
    quotes = [("totals_2.0", "over", "BookA", 2.15), ("totals_2.5", "under", "BookB", 2.15),
              ("ah_-0.25", "home", "BookA", 2.20), ("ah_-0.5", "away", "BookB", 2.05)]
    ops = classify_opportunities([_ev("soccer", quotes)], [], 100, 1.0, float("inf"), 600, 1)
    got = sorted(s.market for s in ops.confirmed + ops.provisional)
    assert got == ["ah_-0.25~ah_-0.5", "totals_2.0~totals_2.5"], got
    grp = ProvisionalGroup(event=_ev("soccer", quotes), reasons=["ambiguous_orientation"], members=["a:1", "b:2"],
                           evidence={}, orientation_free=True)
    ops = classify_opportunities([], [grp], 100, 1.0, float("inf"), 600, 1)
    assert [s.market for s in ops.provisional] == ["totals_2.0~totals_2.5"], [s.market for s in ops.provisional]


def run() -> None:
    test_whole_and_half_line_pair()
    test_middle_half_lines()
    test_quarter_handicap_pair()
    test_european_handicap_partition()
    test_period_and_set_markets()
    test_line_pair_false_positives()
    test_random_ladders_never_false()
    test_classify_line_pair()
    print("market_coverage_tests: páry čiar, úseky, EH a falošné príležitosti OK")


if __name__ == "__main__":
    run()
