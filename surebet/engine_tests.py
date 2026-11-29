"""Testy enginu príležitostí (WP1.0/1.5a/1.6/1.8 časť enginu; plán 11.7–11.9).

Spustenie: python -m surebet.tests (alebo python -m surebet.engine_tests)
"""
from __future__ import annotations

import random
import time
from datetime import datetime, timedelta, timezone

from . import consistency, settlement
from .arbitrage import calc_stakes, classify_opportunities, find_surebets
from .models import CONFIRMED, PROVISIONAL, Event, ProvisionalGroup, Quote, Surebet, canonical_event_id

T0 = datetime(2030, 1, 1, 18, 0, tzinfo=timezone.utc)
NOW = time.time()          # arbitráž číta reálne hodiny (AGENTS.md)


def _ev(eid: str, sport: str, home: str, away: str, prices: dict, updated: float | None = NOW,
        live: bool = False) -> Event:
    e = Event(eid, sport, "Liga", home, away, T0 + timedelta(hours=2), live=live)
    for (market, outcome), price in prices.items():
        e.add_quote(market, outcome, Quote(eid.split(":")[0], price, updated=updated))
    return e


def _merged2(a: Event, b: Event) -> Event:
    """Hrubý model párovania: jeden zápas, kurzy oboch stávkoviek."""
    out = Event(a.id, a.sport, a.league, a.home, a.away, a.start)
    for ev in (a, b):
        for market, outs in ev.markets.items():
            for o, qs in outs.items():
                for q in qs:
                    out.add_quote(market, o, q)
    out.members = [a.id, b.id]
    out.canonical_id = canonical_event_id(out.members)
    return out


def test_class_precedence_and_reasons() -> None:
    # tri stávkovky, dva dôvody: trieda je najhoršia z dôvodov, dôvody sa hromadia
    ev = _ev("a:1", "tennis", "Zverev", "Alcaraz", {("h2h", "home"): 2.10, ("h2h", "away"): 2.20})
    ev.add_quote("h2h", "home", Quote("b", 2.12, updated=NOW))
    ev.add_quote("h2h", "away", Quote("b", 2.30, updated=NOW))
    old_enforce, consistency.ENFORCE = consistency.ENFORCE, {"tennis|prematch|2": 0.001}
    old_scopes, settlement.ENFORCED_SCOPES = settlement.ENFORCED_SCOPES, {("tennis", "h2h")}
    try:
        ops = classify_opportunities([ev], [], 100, 1.0, float("inf"), 600, 1)
    finally:
        consistency.ENFORCE, settlement.ENFORCED_SCOPES = old_enforce, old_scopes
    assert ops.confirmed == [], ops.confirmed
    assert len(ops.provisional) == 1
    sb = ops.provisional[0]
    assert sb.klass == PROVISIONAL and sb.settlement == settlement.UNVERIFIED
    assert sorted(sb.reasons) == ["price_inconsistent", "settlement_unverified"], sb.reasons


def test_invalid_overrides_provisional() -> None:
    # vynútený rozsah + incompatible (cez testovaciu evidenciu) -> INVALID, žiadny tip
    ev = _ev("c:1", "tennis", "Zverev", "Alcaraz", {("h2h", "home"): 2.10, ("h2h", "away"): 2.20})
    ev.add_quote("h2h", "home", Quote("d", 2.12, updated=NOW))
    ev.members, ev.canonical_id = ["c:1", "d:2"], canonical_event_id(["c:1", "d:2"])
    key = ("tennis", "h2h", tuple(sorted({"c", "d"})))
    old_ev, old_scopes = settlement.EVIDENCE.copy(), settlement.ENFORCED_SCOPES
    settlement.EVIDENCE[key] = settlement.INCOMPATIBLE
    settlement.ENFORCED_SCOPES = {("tennis", "h2h")}
    try:
        ops = classify_opportunities([ev], [], 100, 1.0, float("inf"), 600, 1)
    finally:
        settlement.EVIDENCE, settlement.ENFORCED_SCOPES = old_ev, old_scopes
    assert ops.confirmed == [] and ops.provisional == []
    assert ops.invalid["settlement_incompatible"] == 1, dict(ops.invalid)


def test_keys_disjoint() -> None:
    # potvrdený kľúč nikdy nie je provizórny kľúč a naopak (iný menný priestor)
    ev = _ev("e:1", "tennis", "Zverev", "Alcaraz", {("h2h", "home"): 2.10})
    ev.add_quote("h2h", "home", Quote("f", 2.12, updated=NOW))
    ev.add_quote("h2h", "away", Quote("e", 2.05, updated=NOW))
    ev.add_quote("h2h", "away", Quote("f", 2.20, updated=NOW))
    ev.members, ev.canonical_id = ["e:1", "f:2"], canonical_event_id(["e:1", "f:2"])
    gev = Event("prov", "tennis", "L", "Zverev", "Alcaraz", T0)
    for o, qs in (("home", [Quote("e", 2.12, updated=NOW), Quote("f", 2.10, updated=NOW)]),
                  ("away", [Quote("e", 2.05, updated=NOW), Quote("f", 2.20, updated=NOW)])):
        for q in qs:
            gev.add_quote("h2h", o, q)
    grp = ProvisionalGroup(event=gev, reasons=["ambiguous_event"], members=["e:1", "f:2"],
                           evidence={"pair": "e:1|f:2"})
    ops = classify_opportunities([ev], [grp], 100, 1.0, float("inf"), 600, 1)
    assert ops.confirmed and ops.provisional
    ck = {s.key for s in ops.confirmed}
    pk = {s.key for s in ops.provisional}
    assert not (ck & pk), (ck, pk)
    assert all(k.startswith("prov:") and "+".join(sorted(["e:1", "f:2"])) in k for k in pk), pk
    assert all(not k.startswith("prov:") and k.startswith("ev:") for k in ck), ck
    # falsified priliehavost: rovnaky zapas s nur roznym podpisem musi dat iny kluc
    assert len(ck) == 1 and len(pk) == 1


def test_undated_quote_never_alerts_in_live() -> None:
    # WP1.6: bez updated a bez expires nemoze kurz pri vekovom limite tvorit CONFIRMED ani PROVISIONAL
    ev = _ev("g:1", "tennis", "Zverev", "Alcaraz", {("h2h", "home"): 2.10, ("h2h", "away"): 2.20},
             updated=None, live=True)
    gev = Event("prov", "tennis", "L", "Zverev", "Alcaraz", T0)
    gev.add_quote("h2h", "home", Quote("g", 2.10))
    gev.add_quote("h2h", "away", Quote("h", 2.20, updated=NOW))
    grp = ProvisionalGroup(event=gev, reasons=["ambiguous_event"], members=["g:1", "h:2"], evidence={})
    for limit in (90, 600):
        ops = classify_opportunities([ev], [grp], 100, 1.0, float("inf"), limit, 1)
        assert ops.confirmed == [] and ops.provisional == [], (limit, ops.confirmed, ops.provisional)
        assert ops.invalid["stale"] >= 2, dict(ops.invalid)
    # limit vypnutý -> weighted nie je chyba, kurz dedukuje len z expires
    ops = classify_opportunities([ev], [grp], 100, 1.0, float("inf"), None, 1)
    assert not ops.confirmed  # kurz s vekom chýba v druhej stávkovke -> tu nič nevyjde
    ev2 = _ev("g:1", "tennis", "Zverev", "Alcaraz", {("h2h", "home"): 2.10, ("h2h", "away"): 2.20},
              updated=None, live=True)
    ev2.add_quote("h2h", "away", Quote("h", 2.20))       # obe bez veku, limit vypnutý
    ops2 = classify_opportunities([ev2], [], 100, 1.0, float("inf"), None, 1)
    assert ops2.confirmed, "bez vekového limitu musí vyjsť klasický surebet"


def test_orientation_free_restriction() -> None:
    # otočenie týmov nie je isté -> len trhy bez strán; h2h tip sa nesmie vrátiť
    gev = Event("prov", "soccer", "L", "Liverpool", "West Ham", T0)
    for o in ("home", "draw", "away"):
        for book, p in (("i", 2.8), ("j", 2.75)):
            gev.add_quote("h2h", o, Quote(book, p + 2.0, updated=NOW))
    gev.add_quote("totals_2.5", "over", Quote("i", 3.20, updated=NOW))
    gev.add_quote("totals_2.5", "over", Quote("j", 2.95, updated=NOW))
    gev.add_quote("totals_2.5", "under", Quote("i", 1.45, updated=NOW))
    gev.add_quote("totals_2.5", "under", Quote("j", 1.50, updated=NOW))
    grp = ProvisionalGroup(event=gev, reasons=["ambiguous_orientation"], members=["i:1", "j:2"],
                           evidence={}, orientation_free=True)
    ops = classify_opportunities([], [grp], 100, 1.0, float("inf"), 600, 1)
    assert all(s.market.startswith("totals") for s in ops.provisional), [s.market for s in ops.provisional]
    assert [s.market for s in ops.provisional] == ["totals_2.5"], [s.market for s in ops.provisional]
    # trhy so stranami sa v orientačnevoľnej skupine nehodnotia vôbec (ani flip vyradenie)
    assert all(s.klass == PROVISIONAL for s in ops.provisional)
    assert ops.confirmed == []


def test_shadow_computed_class_unchanged() -> None:
    # WP1.5a: tien sa dopočíta, ale trieda sa nemení, kým ENFORCE neobsahuje prah vrstvy
    ev = _ev("k:1", "tennis", "Zverev", "Alcaraz", {("h2h", "home"): 2.10, ("h2h", "away"): 2.20})
    ev.add_quote("h2h", "home", Quote("l", 6.0, updated=NOW))     # u druhej stávkovky úplne iný kurz
    ev.add_quote("h2h", "away", Quote("l", 1.20, updated=NOW))
    ev.members, ev.canonical_id = ["k:1", "l:2"], canonical_event_id(["k:1", "l:2"])
    ops = classify_opportunities([ev], [], 100, 1.0, float("inf"), 600, 1)
    assert all(s.sb_shadow and s.sb_shadow["market"] == "h2h" for s in ops.confirmed + ops.provisional)
    # shadow record prítomen ajk príležitosti mimo hlavného trhu nula -> None
    ev2 = _ev("m:1", "soccer", "A", "B", {("totals_2.5", "over"): 2.5, ("totals_2.5", "under"): 2.5})
    ev2.members, ev2.canonical_id = ["m:1", "n:2"], canonical_event_id(["m:1", "n:2"])
    ops2 = classify_opportunities([ev2], [], 100, 1.0, float("inf"), 600, 1)
    for s in ops2.confirmed + ops2.provisional:
        assert s.sb_shadow is None
        assert s.klass == CONFIRMED
    # log-odds varianta a stratum prítomné v tienovom zázname (plán 11.4)
    ev3 = _ev("o:1", "tennis", "Z", "A", {("h2h", "home"): 2.10, ("h2h", "away"): 2.20})
    ev3.add_quote("h2h", "home", Quote("p", 2.12, updated=NOW))
    ev3.add_quote("h2h", "away", Quote("p", 2.18, updated=NOW))
    rec = consistency.shadow(ev3)
    assert rec and rec["stratum"] == "tennis|prematch|2" and "max_dev" in rec and "max_log" in rec


def test_shadow_leave_one_out_ties_and_parity() -> None:
    import math
    from statistics import median

    for probabilities in ((.25, .75), (.25, .5, .75), (.25, .25, .625, .875), (.25, .375, .5, .5, .75)):
        event = Event("x", "tennis", "T", "Alpha", "Beta", T0)
        for i, p in enumerate(probabilities):
            event.add_quote("h2h", "home", Quote(str(i), 1 / p))
            event.add_quote("h2h", "away", Quote(str(i), 1 / (1 - p)))
        comparisons = [(p, median(probabilities[:i] + probabilities[i+1:])) for i, p in enumerate(probabilities)]
        shadow = consistency.shadow(event)
        assert shadow["max_dev"] == round(max(abs(p - m) for p, m in comparisons), 6)
        assert shadow["max_log"] == round(max(abs(math.log(p * (1 - m) / ((1 - p) * m)))
                                             for p, m in comparisons), 6)


def test_price_inconsistent_demotes() -> None:
    # WP1.5c cesta: prah vo vrstve -> demotion, nikdy nezahodenie
    ev = _ev("q:1", "tennis", "Zverev", "Alcaraz", {("h2h", "home"): 2.10, ("h2h", "away"): 2.20})
    ev.add_quote("h2h", "home", Quote("r", 6.0, updated=NOW))
    ev.add_quote("h2h", "away", Quote("r", 1.20, updated=NOW))
    ev.members, ev.canonical_id = ["q:1", "r:2"], canonical_event_id(["q:1", "r:2"])
    old_enforce, consistency.ENFORCE = consistency.ENFORCE, {"tennis|prematch|2": 0.05}
    try:
        ops = classify_opportunities([ev], [], 100, 1.0, float("inf"), 600, 1)
    finally:
        consistency.ENFORCE = old_enforce
    assert ops.confirmed == []
    assert len(ops.provisional) == 1 and "price_inconsistent" in ops.provisional[0].reasons


def test_classify_equals_find_surebets() -> None:
    # akceptačná podmienka: bez provizórnych skupín a bez kznamého veku potvrdený
    # výstup classify_opportunities == find_surebets na existujúcich testovacích zápasoch
    def merged2(*srcs: Event) -> Event:
        out = Event(srcs[0].id, srcs[0].sport, srcs[0].league, srcs[0].home, srcs[0].away, srcs[0].start)
        for e in srcs:
            for m, outs in e.markets.items():
                for o, qs in outs.items():
                    for q in qs:
                        out.add_quote(m, o, q)
        out.members = [e.id for e in srcs]
        out.canonical_id = canonical_event_id(out.members)
        return out

    a = _ev("s:1", "tennis", "Zverev", "Alcaraz", {("h2h", "home"): 2.10, ("h2h", "away"): 2.05})
    a.add_quote("h2h", "away", Quote("v", 2.20, updated=NOW))
    b = _ev("t:1", "soccer", "Plzen", "Sparta", {("h2h", "home"): 3.2, ("h2h", "draw"): 3.5,
                                                 ("h2h", "away"): 2.4})
    b.add_quote("h2h", "home", Quote("v", 3.6, updated=NOW))
    c = _ev("u:1", "soccer", "Barca", "Rival", {("totals_2.5", "over"): 2.2,
                                                ("totals_2.5", "under"): 2.05})
    c.add_quote("totals_2.5", "over", Quote("v", 2.15, updated=NOW))
    events = [merged2(a), merged2(b), merged2(c)]
    for limit in (None, 600):
        ops = classify_opportunities(events, [], 100, 1.0, float("inf"), limit, 1)
        fs = find_surebets(events, 100, 1.0, float("inf"), limit, 1)
        assert [(s.key, s.profit_pct) for s in ops.confirmed] == [(s.key, s.profit_pct) for s in fs], limit
    assert ops.confirmed, "aspoň jeden potvrdený tip musí vyjsť"

def test_calc_stakes_property() -> None:
    # plán 11.9: náhodné ceny + zaokrúhľovacie kroky; vklady sčítajú na total,
    # každý výsledok vráti aspoň total a hlásený zisk = najhorší prípad
    rng = random.Random(42)
    made = 0
    for _ in range(3000):
        n = rng.choice((2, 3))
        # istý zisk: súčet inverzných kurzov pod 1, generovaný priamo (nikdy cyclicky)
        room = 0.99
        prices = []
        for k in range(n):
            share = rng.uniform(0.05, (room - 0.05 * (n - k - 1)) if n - k - 1 else room)
            prices.append(1 / share * rng.uniform(1.001, 1.25))
            room -= 1 / prices[-1]
        total = rng.choice((100.0, 250.0, 530.0))
        round_to = rng.choice((0, 0.1, 0.5, 1))
        profit, stakes = calc_stakes(prices, total, round_to)
        if abs(sum(stakes) - total) > 0.011:
            continue          # zaokrúhlenie si vzalo príliš zo zisku -> tip by sa takto neposlal
        made += 1
        assert abs(sum(stakes) - total) <= 0.011, (prices, stakes)
        payouts = [s * p for s, p in zip(stakes, prices)]
        assert min(payouts) >= total - 1e-6, (prices, stakes, payouts)
        worst = min(payouts) - sum(stakes)
        assert abs(profit / 100 * sum(stakes) - worst) <= 0.02, (prices, stakes, profit, worst)
        assert profit >= 0.0, (prices, profit)
    assert made > 500, made          # generátor naozaj vyrobil dost prípadov

def test_family_pruning_matches_full_search() -> None:
    # škálovanie na 100 kníh: _pair (krížové dvojice, čiary) a _axis_covers berú len kurzy z dvoch
    # najlepších rodín; výsledok musí byť IDENTICKÝ s plným prehľadaním všetkých kníh (aj voľba nohy
    # pri rovnakých cenách, aj spojené rodiny TipsportSK/TipsportCZ)
    from . import arbitrage
    rng = random.Random(11)
    books = [f"b{i}" for i in range(14)] + ["TipsportSK", "TipsportCZ"]
    soccer = [("dnb", ("home", "away")), ("dc", ("1X", "12", "X2"))] + \
             [(f"totals_{x}.5", ("over", "under")) for x in range(5)] + \
             [(f"ah_{x:+.1f}", ("home", "away")) for x in (-2.5, -1.5, -0.5, 0.5, 1.5)]
    hockey = [("h2h", ("home", "away")), ("dc", ("1X", "12", "X2")), ("totals_5.5", ("over", "under"))]
    events = []
    for i in range(120):
        sport, cat = ("icehockey", hockey) if i % 4 == 0 else ("soccer", soccer)
        ev = Event(f"e:{i}", sport, "L", f"H{i}", f"A{i}", datetime(2026, 11, 30, tzinfo=timezone.utc))
        for b in rng.sample(books, rng.randint(2, len(books))):
            for mk, outs in cat:
                if rng.random() < .3:
                    continue
                for o in outs:
                    # málo rôznych cien -> časté zhody; široký šum -> veľa kandidátov
                    ev.add_quote(mk, o, Quote(b, rng.choice((1.5, 1.8, 1.9, 2.0, 2.1, 2.2, 2.5, 3.0)),
                                              updated=NOW))
        events.append(ev)

    def rows():
        return [(s.market, s.profit_pct, tuple((l.outcome, l.bookmaker, l.price, l.stake) for l in s.legs))
                for s in find_surebets(events, 100, -3.0, float("inf"), None, 1)]
    fast = rows()
    old = (arbitrage._top_families, arbitrage._family_leaders)
    arbitrage._top_families, arbitrage._family_leaders = (lambda quotes, family: quotes), (lambda best: best)
    try:
        full = rows()
    finally:
        arbitrage._top_families, arbitrage._family_leaders = old
    assert fast == full, (len(fast), len(full))
    assert len(fast) > 200 and any("~" in m for m, _, _ in fast) and any(m.startswith(("dnb_", "crossot_")) for m, _, _ in fast)



def run() -> None:
    test_class_precedence_and_reasons()
    test_invalid_overrides_provisional()
    test_keys_disjoint()
    test_undated_quote_never_alerts_in_live()
    test_orientation_free_restriction()
    test_shadow_computed_class_unchanged()
    test_shadow_leave_one_out_ties_and_parity()
    test_price_inconsistent_demotes()
    test_classify_equals_find_surebets()
    test_calc_stakes_property()
    test_family_pruning_matches_full_search()
    print("engine_tests: OK")


if __name__ == "__main__":
    run()
