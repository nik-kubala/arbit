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
    if mk.family in ("range", "margin"):                    # interval „od:do“, prázdna hranica = otvorená
        lo, _, hi = outcome.partition(":")
        return price if (not lo or state >= int(lo)) and (not hi or state <= int(hi)) else 0.0
    if mk.family in ("h2h", "dc", "dnb"):
        if mk.family == "dnb" and state == 0:               # remíza: vklad sa vráti
            return 0.0 if strict else 1.0
        won = {"home": state > 0, "away": state < 0, "draw": state == 0, "1X": state >= 0, "X2": state <= 0}
        return price if won[outcome] else 0.0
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


# ------------------------------------------------------------------ pokrytie osi (počet / rozdiel)
def test_axis_count_cover() -> None:
    """Menej 1.5 + presne 2 góly + Viac 2.5 z dvoch stávkoviek pokryje každý počet gólov."""
    quotes = [("totals_1.5", "under", "BookA", 3.6), ("range", "2:2", "BookB", 3.8),
              ("totals_2.5", "over", "BookA", 2.4), ("totals_2.5", "under", "BookB", 1.5)]
    found = _scan("soccer", quotes)
    assert [s.market for s in found] == ["totals_2.5=over~range=2:2~totals_1.5=under"], [s.market for s in found]
    sb = found[0]
    assert sorted((leg.outcome, leg.bookmaker) for leg in sb.legs) == \
        [("2:2", "BookB"), ("over", "BookA"), ("under", "BookA")], sb.legs
    assert abs(sb.profit_pct - (1 / (1 / 3.6 + 1 / 3.8 + 1 / 2.4) - 1) * 100) < 0.05, sb.profit_pct
    _guaranteed(sb, TOTAL_STATES)
    # rozpätia Tipos (0-1, 2-3, 4-6, 7+) z dvoch stávkoviek – celá partícia
    buckets = [("range", "0:1", "BookA", 3.7), ("range", "2:3", "BookB", 2.3), ("range", "4:6", "BookA", 4.4),
               ("range", "7:", "BookB", 41.0)]
    found = _scan("soccer", buckets)
    assert len(found) == 1 and len(found[0].legs) == 4, [(s.market, s.legs) for s in found]
    _guaranteed(found[0], TOTAL_STATES)


def test_nike_tipsport_goal_axis() -> None:
    for role, line in (("0:1", 1.5), ("0:0", 0.5)):
        low = ("range", role, "NikeSK", 2.1)
        high = (f"totals_{line}", "over", "TipsportSK", 2.1)
        sb, = _scan("soccer", [low, high])
        _guaranteed(sb, TOTAL_STATES)
        assert not _scan("soccer", [low, ("totals_2.5", "over", "TipsportSK", 2.1)])
        assert not _scan("soccer", [("1h_range", role, "NikeSK", 2.1), high])


def test_axis_margin_cover() -> None:
    """Hokej, riadny čas: X2 + domáci o 1 + AH −1.5 domácich – každý rozdiel skóre má celú výhru."""
    quotes = [("dc", "X2", "BookA", 2.6), ("rt_margin", "1:1", "BookB", 4.6), ("rt_ah_-1.5", "home", "BookB", 3.9)]
    found = _scan("icehockey", quotes)
    assert [(s.market, s.profit_pct) for s in found] == [("rt_ah_-1.5=home~rt_margin=1:1~dc=X2", 16.47)], \
        [(s.market, s.profit_pct) for s in found]
    _guaranteed(found[0], MARGIN_STATES)
    # remíza z víťazného rozdielu + DNB oboch strán (pri remíze DNB vráti vklad, výhru nesie „0:0“)
    quotes = [("rt_margin", "0:0", "BookA", 5.0), ("dnb", "home", "BookB", 2.4), ("dnb", "away", "BookA", 3.2)]
    found = _scan("icehockey", quotes)
    assert [s.market for s in found] == ["dnb=home~rt_margin=0:0~dnb=away"], [s.market for s in found]
    _guaranteed(found[0], MARGIN_STATES)


def test_axis_false_positives() -> None:
    """Pokrytie s dierou, iný úsek/rozsah/tím, futbalový 1X2 + dvojtip, vrátenie pri DNB ani jedna stávkovka."""
    cases = {
        "gap_two_goals": ("soccer", [("totals_1.5", "under", "BookA", 3.6), ("range", "3:3", "BookB", 6.0),
                                     ("totals_2.5", "over", "BookA", 2.4)]),
        "buckets_without_tail": ("soccer", [("range", "0:1", "BookA", 3.7), ("range", "2:3", "BookB", 2.3),
                                            ("range", "4:6", "BookA", 4.4)]),
        "half_vs_match": ("soccer", [("totals_1.5", "under", "BookA", 3.6), ("1h_range", "2:2", "BookB", 9.0),
                                     ("totals_2.5", "over", "BookA", 2.4)]),
        "team_vs_match": ("soccer", [("totals_1.5", "under", "BookA", 3.6), ("home_range", "2:2", "BookB", 9.0),
                                     ("totals_2.5", "over", "BookA", 2.4)]),
        # futbalový výsledok posielame len ako samostatné 1 / X / 2 (6608ac0)
        "soccer_result_dc": ("soccer", [("h2h", "home", "BookA", 2.6), ("dc", "X2", "BookB", 2.3)]),
        "soccer_result_margin": ("soccer", [("h2h", "home", "BookA", 2.6), ("margin", "0:0", "BookB", 4.0),
                                            ("h2h", "away", "BookB", 4.0)]),
        # AH s predĺžením (ah_) nie je na osi riadneho času (rt_margin, dvojtip)
        "overtime_vs_regulation": ("icehockey", [("dc", "X2", "BookA", 2.6), ("rt_margin", "1:1", "BookB", 4.6),
                                                 ("ah_-1.5", "home", "BookB", 3.9)]),
        "period_vs_match": ("icehockey", [("dc", "X2", "BookA", 2.6), ("p1_margin", "1:1", "BookB", 4.6),
                                          ("rt_ah_-1.5", "home", "BookB", 3.9)]),
        "dnb_draw_refund": ("soccer", [("dnb", "home", "BookA", 2.2), ("dnb", "away", "BookB", 2.2)]),
        "quarter_vs_match": ("basketball", [("pts_margin", "1:5", "BookA", 4.0), ("q1_dnb", "home", "BookB", 9.0),
                                            ("pts_ah_-5.5", "home", "BookB", 2.4), ("pts_ah_+0.5", "away", "BookA", 2.4)]),
        "same_family": ("icehockey", [("dc", "X2", "TipsportSK", 2.6), ("rt_margin", "1:1", "TipsportCZ", 4.6),
                                      ("rt_ah_-1.5", "home", "TipsportCZ", 3.9)]),
    }
    for name, (sport, quotes) in cases.items():
        found = [s for s in _scan(sport, quotes) if "=" in s.market]
        assert found == [], (name, [(s.market, s.profit_pct) for s in found])


def test_axis_random_never_false() -> None:
    """Náhodné trhy troch stávkoviek na oboch osiach: každé nájdené pokrytie je zaručené nezávislým
    vyhodnotením (ázijsky aj prísne) v každom stave."""
    rnd = random.Random(20261124)
    totals = [x / 4 for x in range(2, 21)]
    hcps = [x / 4 for x in range(-12, 13)]
    partitions = (("0:1", "2:3", "4:6", "7:"), ("0:0", "1:1", "2:2", "3:3", "4:4", "5:"))
    margins = ("0:0", "1:1", "2:2", "3:", "-1:-1", "-2:-2", ":-3")
    checked = 0
    for i in range(200):
        count, margin = [], []
        for book in ("BookA", "BookB", "BookC"):
            for x in rnd.sample(totals, 3):
                count.append((_tk(x), rnd.choice(("over", "under")), book, round(rnd.uniform(1.3, 3.6), 2)))
            for o in rnd.sample(rnd.choice(partitions), 3):
                count.append(("range", o, book, round(rnd.uniform(2.0, 12.0), 2)))
            for x in rnd.sample(hcps, 3):
                margin.append(("rt_" + _ak(x), rnd.choice(("home", "away")), book, round(rnd.uniform(1.3, 3.6), 2)))
            for o in rnd.sample(margins, 3):
                margin.append(("rt_margin", o, book, round(rnd.uniform(2.0, 12.0), 2)))
            margin.append(("dc", rnd.choice(("1X", "X2")), book, round(rnd.uniform(1.1, 3.0), 2)))
            margin.append(("h2h_regtime", rnd.choice(("home", "draw", "away")), book, round(rnd.uniform(1.8, 6.0), 2)))
        for sport, quotes, states in (("soccer", count, TOTAL_STATES), ("icehockey", margin, MARGIN_STATES)):
            for sb in _scan(sport, quotes):
                _guaranteed(sb, states)
                checked += "=" in sb.market
    assert checked > 30, checked


def test_swap_interval_outcomes() -> None:
    """Stávkovka s prehodenými stranami: víťazný rozdiel sa zrkadlí, počet gólov nie."""
    from .markets import swapped_outcome
    from .matcher import _swap_sides
    e = _ev("icehockey", [("rt_margin", "1:2", "BookA", 5.0), ("dc", "1X", "BookA", 1.3), ("range", "2:3", "BookA", 2.0),
                          ("rt_ah_-1.5", "home", "BookA", 3.0)])
    _swap_sides(e)
    assert {k: sorted(v) for k, v in e.markets.items()} == \
        {"rt_margin": ["-2:-1"], "dc": ["X2"], "range": ["2:3"], "rt_ah_+1.5": ["away"]}, e.markets
    assert swapped_outcome("rt_margin", ":-3") == "3:" and swapped_outcome("margin", "0:0") == "0:0"


# ------------------------------------------------------------------ kombinované trhy (súčin výsledkov)
def _combo_won(market: str, outcome: str, score: tuple[int, int, int, int]) -> bool:
    """Nezávislé vyhodnotenie: skóre (domáci 1. polčas, hostia 1. polčas, domáci 2. polčas, hostia 2. polčas)."""
    h1, a1, h2, a2 = score
    goals = {"": (h1 + h2, a1 + a2), "1h_": (h1, a1), "2h_": (h2, a2)}
    for part, tok in zip(market[2:].split("&"), outcome.split("+"), strict=True):
        pre = part[:3] if part[:3] in ("1h_", "2h_") else ""
        h, a = goals[pre]
        base = part[len(pre):]
        if base == "h2h":
            ok = {"home": h > a, "draw": h == a, "away": h < a}[tok]
        elif base == "btts":
            ok = (h > 0 and a > 0) == (tok == "yes")
        else:                                               # totals_x.5
            ok = (h + a > float(base.split("_")[1])) == (tok == "over")
        if not ok:
            return False
    return True


_SCORES = [(h1, a1, h2, a2) for h1 in range(4) for a1 in range(4) for h2 in range(4) for a2 in range(4)]


def _combo_guaranteed(sb) -> None:
    floor = sb.total_stake * (1 + sb.profit_pct / 100) - 0.02
    for s in _SCORES:
        won = [leg for leg in sb.legs if _combo_won(sb.market, leg.outcome, s)]
        assert len(won) == 1, (sb.market, s, won)           # úplný súčin = presne jedna výherná noha
        assert won[0].stake * won[0].price >= floor and floor > sb.total_stake, (sb.market, s)


def _combo_quotes(market: str, fair: dict[str, float], sharp: dict[str, set[str]]) -> list:
    """Kurzy dvoch stávkoviek: lepšia (1.03/p) na výsledkoch zo `sharp[book]`, inak horšia (0.9/p)."""
    return [(market, o, book, round((1.03 if o in sharp[book] else 0.9) / p, 2))
            for book in sharp for o, p in fair.items()]


def test_combo_partitions() -> None:
    """Výsledok × počet gólov (6) a polčas/zápas (9): istý zisk pri každom skóre, ak nohy pokryjú celý súčin."""
    from .markets import combo_outcomes
    six = dict(zip(combo_outcomes("x:h2h&totals_2.5"), (0.2, 0.25, 0.1, 0.2, 0.15, 0.1)))
    sbs = _scan("soccer", _combo_quotes("x:h2h&totals_2.5", six,
                                        {"BookA": set(list(six)[:3]), "BookB": set(list(six)[3:])}))
    assert [sb.market for sb in sbs] == ["x:h2h&totals_2.5"] and 2.5 < sbs[0].profit_pct < 3.1, sbs
    assert {leg.bookmaker for leg in sbs[0].legs} == {"BookA", "BookB"}
    _combo_guaranteed(sbs[0])
    nine = dict(zip(combo_outcomes("x:1h_h2h&h2h"), (0.25, 0.04, 0.02, 0.12, 0.2, 0.1, 0.03, 0.04, 0.2)))
    sbs = _scan("soccer", _combo_quotes("x:1h_h2h&h2h", nine,
                                        {"BookA": set(list(nine)[::2]), "BookB": set(list(nine)[1::2])}))
    assert [sb.market for sb in sbs] == ["x:1h_h2h&h2h"] and len(sbs[0].legs) == 9, sbs
    _combo_guaranteed(sbs[0])
    four = dict(zip(combo_outcomes("x:totals_2.5&btts"), (0.3, 0.2, 0.05, 0.45)))
    sbs = _scan("soccer", _combo_quotes("x:totals_2.5&btts", four, {"BookA": {"over+yes", "under+no"},
                                                                       "BookB": {"over+no", "under+yes"}}))
    assert [sb.market for sb in sbs] == ["x:totals_2.5&btts"], sbs
    _combo_guaranteed(sbs[0])


def test_combo_false_positives() -> None:
    """Neúplný súčin, iná čiara, iná časť zápasu, samostatné trhy ani tá istá rodina stávkoviek nevytvoria surebet."""
    from .markets import combo_outcomes
    six = dict(zip(combo_outcomes("x:h2h&totals_2.5"), (0.2, 0.25, 0.1, 0.2, 0.15, 0.1)))
    split = {"BookA": set(list(six)[:3]), "BookB": set(list(six)[3:])}
    full = _combo_quotes("x:h2h&totals_2.5", six, split)
    assert _scan("soccer", full), "kontrola: celý súčin je surebet"
    cases = {
        "missing_outcome": [q for q in full if q[1] != "draw+over"],
        "other_line": [(q[0] if q[2] == "BookA" else "x:h2h&totals_3.5", *q[1:]) for q in full],
        "half_vs_match": [(q[0] if q[2] == "BookA" else "x:1h_h2h&1h_totals_2.5", *q[1:]) for q in full],
        "same_family": [(*q[:2], {"BookA": "TipsportSK", "BookB": "TipsportCZ"}[q[2]], q[3]) for q in full],
        # samostatné 1X2 + O/U s lepšími kurzami sa s kombináciami nemiešajú
        "plain_markets": [q for q in full if q[2] == "BookB"] + [
            ("h2h", "home", "BookA", 2.5), ("totals_2.5", "over", "BookA", 2.2), ("totals_2.5", "under", "BookA", 2.2)],
    }
    for name, quotes in cases.items():
        assert _scan("soccer", quotes) == [], name


def test_combo_reachable_outcomes() -> None:
    """Stávkovky vynechávajú nemožné kombinácie (Tipos 484 má 14 zo 16/18): engine žiada presne možné výsledky,
    nezávisle overené prechodom skóre; chýbajúci možný výsledok surebet nedá."""
    import itertools
    from .markets import combo_outcomes
    for market, n in (("x:1h_h2h&h2h&totals_1.5", 14), ("x:1h_h2h&h2h&1h_totals_0.5", 12),
                      ("x:1h_h2h&h2h&totals_2.5", 16), ("x:1h_h2h&h2h&totals_3.5", 18), ("x:h2h&totals_2.5", 6),
                      ("x:2h_h2h&2h_btts", 6)):
        tokens = [("home", "draw", "away") if p.endswith("h2h") else ("yes", "no") if p.endswith("btts")
                  else ("over", "under") for p in market[2:].split("&")]
        product = ["+".join(t) for t in itertools.product(*tokens)]
        reachable = {o for o in product if any(_combo_won(market, o, s) for s in _SCORES)}
        assert set(combo_outcomes(market)) == reachable and len(reachable) == n, (market, combo_outcomes(market))
    market = "x:1h_h2h&h2h&totals_1.5"
    outs = combo_outcomes(market)
    fair = dict(zip(outs, [1 / len(outs)] * len(outs)))
    quotes = _combo_quotes(market, fair, {"BookA": set(outs[::2]), "BookB": set(outs[1::2])})
    sbs = _scan("soccer", quotes)
    assert [sb.market for sb in sbs] == [market] and len(sbs[0].legs) == 14, sbs
    _combo_guaranteed(sbs[0])
    assert _scan("soccer", [q for q in quotes if q[1] != "draw+home+over"]) == []


def test_combo_contract_and_swap() -> None:
    """Kontrakt: časti v kanonickom poradí, bez strany a celých čiar; prehodenie strán mení iba výsledok zápasu."""
    from .ingestion import contract
    from .ingestion.contract import BTTS, COMBO, TOTALS, WINNER, Semantics
    from .ingestion.semantics import engine_market
    from .markets import swapped_key, swapped_outcome
    from .matcher import _swap_sides
    w, t = Semantics(WINNER, 3), Semantics(TOTALS, 2, unit="goals", line=2.5)
    ht = Semantics(WINNER, 3, period="half1")
    assert engine_market("soccer", Semantics(COMBO, 6, parts=(w, t))) == ("x:h2h&totals_2.5", None)
    assert engine_market("soccer", Semantics(COMBO, 9, parts=(ht, w)))[0] == "x:1h_h2h&h2h"
    assert engine_market("icehockey", Semantics(COMBO, 6, parts=(w, Semantics(TOTALS, 2, unit="goals", line=5.5))))[0] \
        == "x:h2h_regtime&rt_totals_5.5"
    assert Semantics(COMBO, 6, parts=(t, w)).problems(), "zlé poradie"
    assert Semantics(COMBO, 9, parts=(w, w)).problems(), "duplicitná časť"
    assert Semantics(COMBO, 6, parts=(w, Semantics(TOTALS, 2, unit="goals", line=2.5, side="home"))).problems()
    assert Semantics(COMBO, 4, parts=(w, t)).problems(), "way = počet kombinácií"
    assert Semantics(WINNER, 3, parts=(w,)).problems(), "časti len pri combo"
    assert engine_market("soccer", Semantics(COMBO, 6, parts=(w, Semantics(TOTALS, 2, unit="goals", line=2.0))))[0] is None
    assert engine_market("soccer", Semantics(COMBO, 4, parts=(Semantics(TOTALS, 2, unit="goals", line=2.5),
                                                         Semantics(BTTS, 2))))[0] == "x:totals_2.5&btts"
    c = Semantics(COMBO, 9, parts=(ht, w))
    assert contract._sem_in(contract._sem_out(c)) == c
    assert parse("x:h2h&totals_2.0").way == 0 and parse("x:totals_2.5").way == 0 and parse("x:h2h&h2h").way == 0
    assert swapped_outcome("x:1h_h2h&h2h", "draw+home") == "draw+away" and swapped_key("x:h2h&totals_2.5") == "x:h2h&totals_2.5"
    e = _ev("soccer", [("x:h2h&totals_2.5", "home+over", "BookA", 5.0), ("x:totals_2.5&btts", "over+yes", "BookA", 2.0)])
    _swap_sides(e)
    assert {k: sorted(v) for k, v in e.markets.items()} == {"x:h2h&totals_2.5": ["away+over"],
                                                           "x:totals_2.5&btts": ["over+yes"]}, e.markets


def test_best_mixed_exact() -> None:
    """Keď má jedna stávkovka najlepšie kurzy všade, výber s ≥ 2 rodinami = hrubá sila cez všetky priradenia."""
    import itertools
    from .arbitrage import _best_mixed
    rng = random.Random(7)
    for _ in range(40):
        outs = [f"o{i}" for i in range(6)]
        books = {"BookA": [rng.uniform(3.0, 9.0) for _ in outs]}
        books["BookB"] = [p * rng.uniform(0.7, 0.99) for p in books["BookA"]]
        books["BookC"] = [p * rng.uniform(0.7, 0.99) for p in books["BookA"]]
        quotes = {o: [Quote(b, ps[i], updated=NOW) for b, ps in books.items()] for i, o in enumerate(outs)}
        got = _best_mixed(quotes, tuple(outs))
        brute = min(sum(1 / books[b][i] for i, b in enumerate(pick))
                    for pick in itertools.product(books, repeat=len(outs)) if len(set(pick)) > 1)
        assert abs(sum(1 / q.price for q in got.values()) - brute) < 1e-12


def test_many_legs_stakes() -> None:
    """Nad 10 nôh sa vklady nezaokrúhľujú na eurá (2^n kandidátov); vykázaný zisk je najhorší prípad po centoch."""
    from .arbitrage import calc_stakes
    prices = [12.0 + i * 0.37 for i in range(12)]
    profit, stakes = calc_stakes(prices, 100.0, round_to=1)
    assert all(round(s, 2) == s for s in stakes) and any(s != int(s) for s in stakes)
    assert min(s * p for s, p in zip(stakes, prices)) >= sum(stakes) * (1 + profit / 100) - 1e-9


def run() -> None:
    test_whole_and_half_line_pair()
    test_middle_half_lines()
    test_quarter_handicap_pair()
    test_european_handicap_partition()
    test_period_and_set_markets()
    test_line_pair_false_positives()
    test_random_ladders_never_false()
    test_classify_line_pair()
    test_axis_count_cover()
    test_nike_tipsport_goal_axis()
    test_axis_margin_cover()
    test_axis_false_positives()
    test_axis_random_never_false()
    test_swap_interval_outcomes()
    test_combo_partitions()
    test_combo_false_positives()
    test_combo_reachable_outcomes()
    test_combo_contract_and_swap()
    test_best_mixed_exact()
    test_many_legs_stakes()
    print("market_coverage_tests: páry čiar, úseky, EH, pokrytie osi, kombinácie a falošné príležitosti OK")


if __name__ == "__main__":
    run()
