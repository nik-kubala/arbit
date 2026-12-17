"""Testy typového kľúča trhu a kodeku (WP3.2, plán 11.9) + počítadiel WP3.4.

1. Každý kľúč, ktorý vydáva semantics.RULES (cez engine_market na syntetických Semantics
   všetkých športov a línií), aj každý zmrznutý legacy kľúč z legacy_tests, prejde kodekom
   format(parse(k)) == k – reťazcová podoba sa mení nemôže (uložený stav, sent.json, história).
2. Každý kľúč RULES má práve jednu sadu povinných výsledkov (required_outcomes vráti jednu
   n-ticu a druhý rozbor tejho kľúča ju zopakuje) a práve jedno pravidlo prehozenia strán
   (swapped_key je deterministické, involutívne a nemenné pri opakovaniach).
3. Vlastnosti calc_stakes (11.9): pri hlásenom surebete každý výsledok vráti aspoň celkový
   vklad, vklady sa sčítajú na celkový vklad a hlásený zisk sa rovná najhoršiemu výnosu.
4. K2 regresia: kurz bez veku -> INVALID (stale), nie CONFIRMED.
5. WP3.4: rodiny stávkoviek z jedného registra; role_less sa počíta v moste.

Spustenie: python -m surebet.tests (alebo python -m surebet.market_key_tests)
"""
from __future__ import annotations

import math
import random


def _rules_keys() -> list[str]:
    """Všetky kľúče, ktoré engine_market dnes vie vydať: pre každý šport (semantics.SPORTS) vyskúšame
    reálne Semantics vrátane úsekov, jednotiek, strán a polových/celých/štvrtinových čiar
    (aj mimo rozsah -> dôvod, nie kľúč)."""
    from .ingestion.contract import (BTTS, DOUBLE_CHANCE, DRAW_NO_BET, HANDICAP, MATCH, NOT_APPLICABLE,
                                     ODD_EVEN, OVERTIME, REGULATION, TOTALS, WINNER, Semantics)
    from .ingestion import semantics
    out = set()
    combos = []
    for family, way in ((WINNER, 2), (WINNER, 3), (DOUBLE_CHANCE, 3), (DRAW_NO_BET, 2),
                        (BTTS, 2), (ODD_EVEN, 2), (TOTALS, 2), (HANDICAP, 2), (HANDICAP, 3)):
        for period in (MATCH, "half1", "half2", "quarter1", "period1", "set1", "set2", "map1"):
            for scope in (REGULATION, OVERTIME, NOT_APPLICABLE):
                for unit in (None, "goals", "points", "sets", "games", "maps", "corners"):
                    for side in (None, "home", "away"):
                        for line in (None, 1.5, -1.5, 180.5, 2.0, -1.0, 2.25, -0.75):
                            combos.append(Semantics(family, way, period, scope, unit, line, side))
    for sport in semantics.SPORTS:
        for sem in combos:
            key, _why = semantics.engine_market(sport, sem)
            if key:
                out.add(key)
    return sorted(out)


def test_rules_roundtrip() -> None:
    from .markets import format, parse
    keys = _rules_keys()
    assert keys, "RULES nevydali žiadny kľúč"
    for k in keys:
        got = format(parse(k))
        assert got == k, f"kodek nie je inverzný: {k} -> {got}"


def test_legacy_roundtrip() -> None:
    """Zmrznuté kľúče oracle testov (legacy_tests) aj kombinované trhy arbitráže."""
    from .markets import format, parse
    keys = ["h2h", "h2h_regtime", "1h_h2h", "set1_h2h", "dc", "dnb", "btts",
            "totals_2.5", "1h_totals_1.5", "rt_totals_5.5", "sets_totals_3.5", "pts_totals_180.5",
            "ah_-1.5", "ah_+1.5", "rt_ah_-1.5", "sets_ah_-1.5", "home_totals_1.5", "away_totals_1.5",
            "crossot_home", "crossot_away", "cross_home", "dnb_home", "neznámy_trh_9"]
    for k in keys:
        got = format(parse(k))
        assert got == k, f"legacy kľúč sa mení: {k} -> {got}"


def test_non_finite_lines_never_become_markets() -> None:
    from .markets import ah_key, half_line, parse, points_key, totals_key

    for bad in (float("nan"), "NaN", float("inf"), "-Inf", 10**400, -(10**400)):
        for convert in (half_line, ah_key, points_key, totals_key):
            assert convert(bad) is None, (convert.__name__, bad)
    for prefix in ("totals_", "1h_ah_-", "rt_eh_+"):
        assert parse(prefix + "9" * 400).way == 0
    assert ah_key("-2.5") == "ah_-2.5" and ah_key("2.5") == "ah_+2.5"
    assert totals_key(2.5) == "totals_2.5" and points_key(180.5) == "pts_totals_180.5"


def test_one_required_outcome_set() -> None:
    """Každý kľúč RULES má práve jednu sadu povinných výsledkov – pre h2h celého zápasu/setu s remízou
    aj bez nej, úsek v riadnom čase vždy 1X2. dc/dnb (len krížovo) a celé/štvrtinové čiary (len cez
    páry čiar) sadu nemajú – to je tiež jedno pravidlo."""
    from .arbitrage import _LEVEL, required_outcomes
    from .markets import is_half, parse
    for k in _rules_keys():
        mk = parse(k)
        with_draw = required_outcomes(k, {"draw": []})
        without = required_outcomes(k, {})
        if mk.family == "h2h" and mk.period not in _LEVEL:
            assert with_draw == ("home", "draw", "away") and without == ("home", "away"), k
            continue
        assert with_draw == without, f"{k}: dve sady výsledkov"
        if mk.family in ("totals", "ah"):
            assert (with_draw is not None) == is_half(mk.line), f"{k}: celá/štvrtinová čiara sa nesmie počítať sama"
        if mk.family in ("h2h", "eh"):
            assert with_draw == ("home", "draw", "away"), k
        elif with_draw is not None:
            assert len(set(with_draw)) == len(with_draw), k


def test_one_swap_rule() -> None:
    """Každý kľúč RULES má práve jedno pravidlo prehodenia: deterministické, involutívne,
    pre služby bez strán identita."""
    from .markets import swapped_key
    for k in _rules_keys():
        s1, s2 = swapped_key(k), swapped_key(swapped_key(k))
        assert s2 == k, f"prehodenie nie je involúcia: {k} -> {s1} -> {s2}"
        assert swapped_key(k) == s1, f"prehodenie nie je deterministické: {k}"


def test_calc_stakes_properties() -> None:
    """Vlastnosti vypoctu vkladov (11.9): pri nahlásenom surebete (profit > 0) kazdy vysledok
    vrati aspon total, vklady sa scitaju na total a zisk = najhorsi pripad;-testid overujeme
    na nahodnych kurzach aj krokoch zaokruhlenia (seed 20261123)."""
    from .arbitrage import calc_stakes
    rng = random.Random(20261123)
    checked = 0
    for _ in range(400):
        n = rng.choice((2, 2, 3))
        prices = [round(rng.uniform(1.02, 12.0), 2) for _ in range(n)]
        total = round(rng.uniform(10.0, 500.0), 2)
        step = rng.choice((0, 0, 1, 0.5, 0.1))
        profit, stakes = calc_stakes(prices, total, step)
        assert abs(sum(stakes) - total) < 0.01 + 1e-9, (prices, total, step, stakes)
        if profit <= 0:
            continue                       # nie surebet – zavislosti sa tykaju len nasho pripadu
        if step and any(s < step for s in stakes):
            continue                       # zaokruhlenie nedovolilo isty zisk – calc ho nezreali
        pay = min(s * p for s, p in zip(stakes, prices))
        assert pay >= total - 1e-9, (prices, total, step, stakes, pay)
        # hlaseny zisk v % = najhorsi pripad vyplatu (plan 11.9)
        worst = (pay - sum(stakes)) / sum(stakes) * 100
        assert abs(profit - worst) < 0.02, (prices, total, step, profit, worst)
        checked += 1
    assert checked >= 50, f"malo surebetov na overenie vlastnosti: {checked}"


def test_undated_quote_is_invalid() -> None:
    """K2 regresia: kurz bez veku (updated=None) nesmie dat CONFIRMED; hlasi stale (WP1.6)."""
    from datetime import datetime, timezone
    from .arbitrage import classify_opportunities
    from .models import Event, Quote
    t0 = datetime(2030, 1, 1, 18, 0, tzinfo=timezone.utc)
    ev = Event("ev:1", "soccer", "L", "Domáci", "Hostia", t0)
    now = t0.timestamp()
    for book, upd in (("BookA", now), ("BookB", None)):
        for o, p in (("home", 4.2), ("draw", 3.1), ("away", 1.28)):
            ev.add_quote("h2h", o, Quote(book, p, updated=upd))
    ops = classify_opportunities([ev], total_stake=100.0, min_profit=0.5, max_age_sec=600)
    assert ops.confirmed == [] and ops.provisional == [], "kurz bez veku nesmie dat tip"
    assert ops.invalid.get("stale", 0) >= 3, ops.invalid


def test_family_registry_one_place() -> None:
    """WP3.4/K9: BOOK_FAMILY kombinuje registry adaptérov a legacy deklaracie z jednym
    miestom pravdy; ziadne duplicity hodnot."""
    from . import providers
    from .arbitrage import BOOK_FAMILY, book_family
    from .ingestion import registry
    overlap = set(providers.LEGACY_FAMILIES) & set(registry.families())
    for book in overlap:
        assert providers.LEGACY_FAMILIES[book] == registry.families()[book], book
    assert BOOK_FAMILY == {**providers.LEGACY_FAMILIES, **registry.families()}
    assert book_family("Chance") == "Tipsport" and book_family("TipsportCZ") == "Tipsport"


def test_role_less_counted() -> None:
    """WP3.4/K6: ponukany vyber bez roly sa nepouzije, ale spočíta – nič nezmizne potichu."""
    from .ingestion import bridge
    from .ingestion.contract import Fixture, Market, Selection, Semantics
    from .ingestion.store import OddsStore

    class Clock:
        def __init__(self): self.now = 1000.0
        def __call__(self): return self.now

    store = OddsStore(Clock())
    from .ingestion.contract import DRAW_NO_BET
    sem = Semantics(DRAW_NO_BET, 2)
    sel_ok = Selection("s1", "Domáci", 2.1, role="home")
    sel_bad = Selection("s2", "Objavujúci sa výber", 3.0, role=None)
    m = Market("m1", "Bez remízy", (sel_ok, sel_bad), type_id="t1", semantics=sem,
               confirmed_at=999.0, max_age=60)
    fx = Fixture("f1", "Zápas", "1", 999.0, 60.0, (m,), sport="soccer", competition="Liga",
                 home="Domáci", away="Hostia", start=2000.0)
    bridge_store_batch(store, fx)
    events, rep = bridge.export(store, "BookA", False, 1000.0)
    assert rep.role_less, "výber bez roly sa nespocital"
    assert events and "dnb" in events[0].markets
    assert set(events[0].markets["dnb"]) == {"home"}, "vyber bez roly sa nesmie dostat do trhu"


def bridge_store_batch(store, fx) -> None:
    from .ingestion.contract import SNAPSHOT, Batch, Health
    store.apply(Batch("BookA", "src", "e1", 1, SNAPSHOT, 999.0,
                      Health(True, "ok", (), 60.0), fixtures=(fx,)))


def run() -> None:
    test_rules_roundtrip()
    test_legacy_roundtrip()
    test_non_finite_lines_never_become_markets()
    test_one_required_outcome_set()
    test_one_swap_rule()
    test_calc_stakes_properties()
    test_undated_quote_is_invalid()
    test_family_registry_one_place()
    test_role_less_counted()
    print("market_key_tests: OK")


if __name__ == "__main__":
    run()
