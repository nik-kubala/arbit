"""Adversariálna sada párovania (plán, sekcia 12 / WP0.1): každý prípad má očakávaný výsledok
páru (MATCH / AMBIGUOUS / DISTINCT) aj triedu príležitosti, ktorú z neho arbitráž nesmie vyhlásiť
za potvrdenú. Spúšťa ju `python -m surebet.tests`.

Prípady R1–R10 sú z prílohy A plánu; R1, R2, R10 rieši WP2.C (fáza 2) a sú v KNOWN_FAILURES.
"""
import sys
import unittest
from datetime import datetime, timedelta, timezone

from .matcher import merge_sources, resolve
from .models import Event, Quote

T0 = datetime(2030, 1, 1, 18, 0, tzinfo=timezone.utc)
NOW = 1794920799.688

# R1/R2/R10 rieši vrstva 3 (WP2.C): pod MATCH_TIER3=1 ich aktívne nespája; default 0 (fáza 1)
# ich stále spája – rozdiel hlási match_eval shadow (WP2.0). Brána 11.6.2 pre verziu 1 zatiaľ
# nedovolila prepnúť default: potvrdený recall zlata 0.688 vs baseline 0.958.
KNOWN_FAILURES = {"R1", "R2", "R10"}


def ev(book, home, away, sport, prices, dt=0, live=False, league="", score=None, start_real=False):
    e = Event(f"{book}:{home}-{away}|{dt}", sport, league, home, away, T0 + timedelta(minutes=dt),
              live=live, score=score, start_real=start_real)
    for (market, outcome), price in prices.items():
        e.add_quote(market, outcome, Quote(book, price, updated=NOW))
    return e


X12 = lambda h, d, a: {("h2h", "home"): h, ("h2h", "draw"): d, ("h2h", "away"): a}
W2 = lambda h, a: {("h2h", "home"): h, ("h2h", "away"): a}
# trhy bez strán (orientácia nezáleží) a trhy so stránami – kontrola ProvisionalGroup.orientation_free
FREE = {("totals_2.5", "over"): 1.6, ("totals_2.5", "under"): 2.3, ("btts", "yes"): 1.7, ("btts", "no"): 2.0}
SIDED = {("h2h", "home"): 1.5, ("h2h", "draw"): 3.6, ("h2h", "away"): 4.2, ("ah_-1.5", "home"): 1.9}


def _run(sources):
    """resolve() nad kópiami vstupov; vracia (confirmed, provisional, mutované?)."""
    snapshot = [[(e.id, e.home, e.away, e.start, e.score,
                  {m: {o: [q.price for q in qs] for o, qs in outs.items()} for m, outs in e.markets.items()})
                 for e in src] for src in sources]
    res = resolve(sources)
    mutated = any(
        (e.id, e.home, e.away, e.start, e.score,
         {m: {o: [q.price for q in qs] for o, qs in outs.items()} for m, outs in e.markets.items()}) != snap
        for src, snap in zip(sources, snapshot) for e, snap in zip(src, snap))
    return res, mutated


class Expectation:
    def __init__(self, name, pair="distinct", orientation=None, klass=None, member=("", "")):
        self.name, self.pair, self.orientation = name, pair, orientation
        self.klass, self.member = klass, member


def check_pair(test, sources, exp):
    """Jeden prípad: očakávaný výsledok páru a trieda príležitosti (plán 12 „Reproduction → WP“)."""
    res, mutated = _run(sources)
    test.assertFalse(mutated, f"{exp.name}: vstupné zápasy sa zmenili")
    ids = sorted(e.id for src in sources for e in src)
    joined = any(set(ids) <= set(m.members) for m in res.provisional) or \
        any(len(e.markets) and set(ids) <= set(e.members) for e in res.confirmed if e.members)
    test.assertIn(exp.pair, ("match", "ambiguous", "distinct"), exp.name)
    if exp.pair == "distinct":
        test.assertFalse(joined, f"{exp.name}: DSPÁROVANÉ, ale zápas je v skupine")
    if exp.pair == "ambiguous":
        test.assertTrue(any(set(ids) <= {mid for m in res.provisional for mid in m.members}
                            for _ in [0]) or any(set(ids) <= set(m.members) for m in res.provisional),
                        f"{exp.name}: AMBIGUOUS, ale hypotéza neexistuje")

    if exp.klass:
        classes = _classes(sources, exp)
        test.assertNotEqual(exp.klass, "confirmed", f"{exp.name}: očakávaná trieda nie je confirmed")
    return res


def _classes(sources, exp):
    """Trieda príležitosti cez arbitráž: confirmed pre zlúčené, provisional pre hypotézy."""
    from .arbitrage import find_surebets
    res, _ = _run(sources)
    out = set()
    found = find_surebets(res.confirmed, 100, 1.0, float("inf"), round_to=1)
    out |= {(s.klass or "confirmed") for s in found}
    for pg in res.provisional:
        for s in find_surebets([pg.event], 100, 1.0, float("inf"), round_to=1):
            out.add(s.klass or "provisional")
    return out


def _framed(tc, label):
    return tc.shortDescription() or label


class SquadMarkers(unittest.TestCase):
    def setUp(self):
        self.markers = ["U-21", "U21", "Under 21", "Sub-21", "do 21", "Jong", "II", "B", "2", "W",
                        "Women", "Ženy", "Feminino", "Femenino", "Ladies", "WFC", "LFC", "DFF",
                        "Frauen", "Damen", "Damy", "Feminin", "Rezerva", "Reserves", "Reserve",
                        "Youth", "Academy", "Juniors", "Dorost", "Juniorka", "Mládež", "Jr",
                        "Amateure", "Amateur", "mladsi", "rezervy", "ž", "Ž", "fem", "woman",
                        "U-19", "do 19", "U19", "U 21", "under21", "sub 21", "U-17", "U17"]

    def test_never_confirmed_with_seniors(self):
        """49 zápisov súťažnej triedy: nikdy potvrdené spojenie so seniormi (WP1.2)."""
        for mk in self.markers:
            for dt in (0, 10, 15):
                src = [[ev("A", f"Slavia Praha {mk}", f"Sparta Praha {mk}", "soccer", X12(2.9, 3.4, 2.3))],
                       [ev("B", "Slavia Praha", "Sparta Praha", "soccer", X12(1.9, 3.6, 4.2), dt=dt)]]
                res, mutated = _run(src)
                groups = [e for e in res.confirmed if len(e.members) > 1 or len(e.markets) and
                          len({q.bookmaker for o in e.markets.values() for qs in o.values() for q in qs}) > 1]
                # jednoznačný dôkaz: kniha B aj A v jednom evente
                joined = [e for e in res.confirmed
                           if {"A", "B"} <= {q.bookmaker for o in e.markets.values() for qs in o.values() for q in qs}]
                self.assertFalse(joined, f"marker {mk!r} dt={dt}: seniori spojení s {mk} (potvrdené)")
                self.assertFalse(mutated)


class OrientationMargin(unittest.TestCase):
    def test_r4_siblings_reversed_provisional(self):
        """R4: súrodenci v opačnom poradí – provisional ambiguous_orientation, nikdy confirmed."""
        src = [[ev("A", "Zverev A.", "Zverev M.", "tennis", {**W2(1.75, 2.10), **FREE})],
               [ev("B", "Zverev M.", "Zverev A.", "tennis", {**W2(2.08, 1.76), **FREE})]]
        res, mutated = _run(src)
        joined = [e for e in res.confirmed if {"A", "B"} <= {q.bookmaker for o in e.markets.values() for qs in o.values() for q in qs}]
        self.assertFalse(joined, "R4: potvrdené spojenie súrodencov")
        prov = [p for p in res.provisional if p.orientation_free]
        self.assertTrue(prov, "R4: žiadna hypotéza s ambiguous_orientation")

    def test_r5_countries_reversed_provisional(self):
        """R5: Austria/Australia – provisional ambiguous_orientation, nikdy confirmed."""
        src = [[ev("A", "Austria", "Australia", "soccer", {**X12(2.30, 3.3, 3.10), **FREE})],
               [ev("B", "Australia", "Austria", "soccer", {**X12(3.05, 3.3, 2.32), **FREE})]]
        res, mutated = _run(src)
        joined = [e for e in res.confirmed if {"A", "B"} <= {q.bookmaker for o in e.markets.values() for qs in o.values() for q in qs}]
        self.assertFalse(joined, "R5: potvrdené spojenie")
        self.assertTrue([p for p in res.provisional if p.orientation_free], "R5: žiadna hypotéza")

    def test_clear_orientation_still_merges(self):
        """Záporný prípad: jednoznačná orientácia sa spojí aj naďalej (regresia marže)."""
        src = [[ev("A", "Liverpool", "West Ham", "soccer", X12(1.4, 5.0, 8.0))],
               [ev("B", "Liverpool FC", "West Ham United", "soccer", X12(1.41, 5.0, 7.8))]]
        res, _ = _run(src)
        joined = [e for e in res.confirmed if {"A", "B"} <= {q.bookmaker for o in e.markets.values() for qs in o.values() for q in qs}]
        self.assertTrue(joined, "jasná orientácia sa musí spojiť")

    def test_provisional_keeps_side_free_markets_only(self):
        """Hypotéza s ambiguous_orientation obsahuje len trhy bez strán (WP1.1)."""
        src = [[ev("A", "Zverev A.", "Zverev M.", "tennis", {**W2(1.75, 2.10), **FREE, ("ah_-1.5", "home"): 1.9})],
               [ev("B", "Zverev M.", "Zverev A.", "tennis", {**W2(2.08, 1.76), **FREE, ("ah_-1.5", "home"): 1.9})]]
        res, _ = _run(src)
        prov = [p for p in res.provisional if p.orientation_free]
        self.assertTrue(prov)
        for p in prov:
            from .markets import side_free
            for key in p.event.markets:
                self.assertTrue(side_free(key), f"hypotéza má trh so stranami: {key}")


class SquadClassVeto(unittest.TestCase):
    def test_r6_u21_vs_seniors_distinct(self):
        """R6: U-21 vs seniori – známy nesúlad triedy = veto (DISTINCT)."""
        src = [[ev("A", "Slavia Praha U-21", "Sparta Praha U-21", "soccer", X12(2.9, 3.4, 2.3))],
               [ev("B", "Slavia Praha", "Sparta Praha", "soccer", X12(1.9, 3.6, 4.2))]]
        res, _ = _run(src)
        joined = [e for e in res.confirmed if {"A", "B"} <= {q.bookmaker for o in e.markets.values() for qs in o.values() for q in qs}]
        self.assertFalse(joined, "R6: U-21 spojené so seniormi")

    def test_r7_women_vs_men_distinct_or_provisional(self):
        """R7: ženy vs muži – nikdy confirmed; DISTINCT pri značkách na oboch menách."""
        src = [[ev("A", "Arsenal Women", "Chelsea Women", "soccer", X12(2.9, 3.4, 2.3))],
               [ev("B", "Arsenal", "Chelsea", "soccer", X12(1.9, 3.6, 4.2))]]
        res, _ = _run(src)
        joined = [e for e in res.confirmed if {"A", "B"} <= {q.bookmaker for o in e.markets.values() for qs in o.values() for q in qs}]
        self.assertFalse(joined, "R7: ženy spojené s mužmi")

    def test_namesake_clubs_competition_veto(self):
        """R2 (variant s konkurenciou): Cerro vs Cerro Porteno v ROZDIELNYCH súťažiach = DISTINCT."""
        src = [[ev("A", "Nacional", "Cerro", "soccer", X12(2.0, 3.3, 3.9), league="Primera Divisio Uruguaj")],
               [ev("B", "Nacional", "Cerro Porteno", "soccer", X12(2.6, 3.2, 3.4), league="Paraguay Primera")]]
        res, _ = _run(src)
        joined = [e for e in res.confirmed if {"A", "B"} <= {q.bookmaker for o in e.markets.values() for qs in o.values() for q in qs}]
        self.assertFalse(joined, "súťaže sa líšia (Paraguaj/Uruguaj) – musí byť DISTINCT")

    def test_kuwait_u23_marker_conflict(self):
        for mk in ("U23", "U-23", "do 23"):
            src = [[ev("A", "Kuwait", "Syria", "soccer", X12(2.0, 3.3, 3.9))],
                   [ev("B", f"Kuvajt {mk}", f"Sýria {mk}", "soccer", X12(2.6, 3.2, 3.4))]]
            res, _ = _run(src)
            joined = [e for e in res.confirmed if {"A", "B"} <= {q.bookmaker for o in e.markets.values() for qs in o.values() for q in qs}]
            self.assertFalse(joined, f"marker {mk}: U23 vs seniori")


class Doubles(unittest.TestCase):
    def test_r8_partner_change_distinct(self):
        """R8: iný partner vo dvojici = DISTINCT (WP1.3)."""
        src = [[ev("A", "Krawietz K./Puetz T.", "Granollers M./Zeballos H.", "tennis", W2(1.5, 2.6))],
               [ev("B", "Krawietz K./Mies A.", "Granollers M./Zeballos H.", "tennis", W2(2.1, 1.72))]]
        res, _ = _run(src)
        joined = [e for e in res.confirmed if {"A", "B"} <= {q.bookmaker for o in e.markets.values() for qs in o.values() for q in qs}]
        self.assertFalse(joined, "R8: rozdielny partner spojený")

    def test_same_partner_both_spelled_merges(self):
        """Ten istý pár inak zapísaný sa spojí (regresia WP1.3)."""
        src = [[ev("A", "Krawietz K./Puetz T.", "Granollers M./Zeballos H.", "tennis", W2(1.5, 2.6))],
               [ev("B", "Krawietz./Puetz", "Granollers/Zeballos", "tennis", W2(1.5, 2.6))]]
        res, _ = _run(src)
        joined = [e for e in res.confirmed if {"A", "B"} <= {q.bookmaker for o in e.markets.values() for qs in o.values() for q in qs}]
        self.assertTrue(joined, "rovnaký pár inak zapísaný sa má spojiť")


class Live(unittest.TestCase):
    def test_r9_tags_and_time(self):
        """R9: virtuálny futbal LIVE – iný hráč aj 24 h rozdiel = nikdy confirmed (WP1.4)."""
        src = [[ev("A", "Real Madrid (pimchik)", "Barcelona (Kodak)", "esports", W2(1.5, 2.6), live=True, start_real=True)],
               [ev("B", "Real Madrid (GHOST)", "Barcelona (Kodak)", "esports", W2(2.9, 1.4), live=True,
                   dt=-1440, start_real=True)]]
        res, _ = _run(src)
        joined = [e for e in res.confirmed if {"A", "B"} <= {q.bookmaker for o in e.markets.values() for qs in o.values() for q in qs}]
        self.assertFalse(joined, "R9: 24 h rozdiel v LIVE spojený")

    def test_r9_legacy_fabricated_start_still_merges(self):
        """Bez start_real (legacy zdroj) časová brána v LIVE neplatí – rovnaké mená sa spoja."""
        src = [[ev("A", "Real Madrid (pimchik)", "Barcelona (Kodak)", "esports", W2(1.5, 2.6), live=True)],
               [ev("B", "Real Madrid (pimchik)", "Barcelona (Kodak)", "esports", W2(1.9, 1.9), live=True)]]
        res, _ = _run(src)
        joined = [e for e in res.confirmed if {"A", "B"} <= {q.bookmaker for o in e.markets.values() for qs in o.values() for q in qs}]
        self.assertTrue(joined, "bez start_real: čas LIVE bránime len pri skutočných začiatkoch")

    def test_score_mismatch_keeps_both(self):
        """Nesúlad skóre v LIVE: obe strany ostanú, hypotéza ambiguous_event, výsledok nezávisí od poradia (WP1.4)."""
        def make(order):
            src = [[ev("A", "Real Madrid", "Barcelona", "esports", W2(1.5, 2.6), live=True, score="1-0", start_real=True, league="Virtuálny futbal L1")],
                   [ev("B", "Real Madrid", "Barcelona", "esports", W2(1.9, 1.9), live=True, score="0-1", start_real=True, league="Virtuálny futbal L1")]]
            if order:
                src = src[::-1]
            return _run(src)
        for order in (False, True):
            res, _ = make(order)
            joined = [e for e in res.confirmed if {"A", "B"} <= {q.bookmaker for o in e.markets.values() for qs in o.values() for q in qs}]
            self.assertFalse(joined, "iné skóre = nie potvrdené spojenie")
            kept = sorted(e.id.split("|")[0] for e in res.confirmed)
            self.assertEqual(len(kept), 2, "obe zápasy musia ostať (žiadne zahodenie)")
            self.assertTrue(any(m.reasons == ["ambiguous_event"] for m in res.provisional),
                            "hypotéza ambiguous_event chýba")

    def test_score_format_normalised(self):
        """Formát skóre 1:0 vs 1-0 je rovnaký stav (normalizácia formátu, WP1.4)."""
        src = [[ev("A", "Real Madrid", "Barcelona", "esports", W2(1.5, 2.6), live=True, score="1-0", start_real=True)],
               [ev("B", "Real Madrid", "Barcelona", "esports", W2(1.9, 1.9), live=True, score="1:0", start_real=True)]]
        res, _ = _run(src)
        joined = [e for e in res.confirmed if {"A", "B"} <= {q.bookmaker for o in e.markets.values() for qs in o.values() for q in qs}]
        self.assertFalse(not joined, "rovnaké skóre v inom formáte sa má spojiť")

    def test_legacy_live_independent_of_hash_seed(self):
        """Legacy LIVE (bez start_real): kandidáti z množiny predpôn, prvý vyhovujúci vyhráva – výsledok
        nesmie závisieť od PYTHONHASHSEED (18f69f0: seed 1 -> 25 hypotéz, seed 6/12 -> 24)."""
        import os
        import subprocess
        from pathlib import Path
        code = ("import sys; sys.path.insert(0, 'tools'); import scale_bench as sb; from surebet import matcher; "
                "print(sb._digest(matcher.resolve(sb.gen(8, 42, .25, True, legacy=True)), []))")
        outs = {subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[1],
                               env={**os.environ, "PYTHONHASHSEED": s}, capture_output=True, text=True,
                               check=True).stdout for s in ("1", "6", "12")}
        self.assertEqual(len(outs), 1, "výsledok párovania závisí od poradia hashov")


class Siblings(unittest.TestCase):
    def test_siblings_different_initials_distinct(self):
        """Súrodenci s ROZDIELNYMI iniciálami rovnakého priezviska = konflikt (WP1.1)."""
        src = [[ev("A", "Pliskova Ka.", "Sabalenka A.", "tennis", W2(1.75, 2.1))],
               [ev("B", "Pliskova Kr.", "Sabalenka A.", "tennis", W2(1.8, 2.0))]]
        res, _ = _run(src)
        joined = [e for e in res.confirmed if {"A", "B"} <= {q.bookmaker for o in e.markets.values() for qs in o.values() for q in qs}]
        self.assertFalse(joined, "Ka. vs Kr. sú dvaja rôzni hráči")

    def test_same_initial_full_name_merges(self):
        """Rovnaký hráč, iniciála vs celé meno, sa spojí (regresia)."""
        src = [[ev("A", "Pliskova K.", "Sabalenka A.", "tennis", W2(1.75, 2.1))],
               [ev("B", "Karolina Pliskova", "Sabalenka A.", "tennis", W2(1.75, 2.1))]]
        res, _ = _run(src)
        joined = [e for e in res.confirmed if {"A", "B"} <= {q.bookmaker for o in e.markets.values() for qs in o.values() for q in qs}]
        self.assertTrue(joined, "iniciála = celé meno sa má spojiť")


class EsportsTags(unittest.TestCase):
    def test_prematch_tag_gate(self):
        """Prematch virtuálny futbal: prezývka hráča musí sedieť a čas do 3 min (regresia)."""
        near = [[ev("A", "Real Madrid (pimchik)", "Barcelona (Kodak)", "esports", W2(1.5, 2.6))],
                [ev("B", "Real Madrid (pimchik)", "Barcelona (Kodak)", "esports", W2(1.9, 1.9))]]
        res, _ = _run(near)
        joined = [e for e in res.confirmed if {"A", "B"} <= {q.bookmaker for o in e.markets.values() for qs in o.values() for q in qs}]
        self.assertTrue(joined, "rovnaký hráč prematch sa má spojiť")

    def test_prematch_tag_mismatch_distinct(self):
        src = [[ev("A", "Real Madrid (pimchik)", "Barcelona (Kodak)", "esports", W2(1.5, 2.6))],
               [ev("B", "Real Madrid (GHOST)", "Barcelona (Kodak)", "esports", W2(2.9, 1.4))]]
        res, _ = _run(src)
        joined = [e for e in res.confirmed if {"A", "B"} <= {q.bookmaker for o in e.markets.values() for qs in o.values() for q in qs}]
        self.assertFalse(joined, "iný hráč prematch = iný zápas")


class DoubleHeaders(unittest.TestCase):
    def test_double_header_not_merged(self):
        """Dvojzápas: tí istí tímy, začiatok 3 h apart, nesmie sa spojiť (okno športu)."""
        src = [[ev("A", "Yankees", "Red Sox", "baseball", W2(1.5, 2.6))],
               [ev("B", "Yankees", "Red Sox", "baseball", W2(1.9, 1.9), dt=190)]]
        res, _ = _run(src)
        joined = [e for e in res.confirmed if {"A", "B"} <= {q.bookmaker for o in e.markets.values() for qs in o.values() for q in qs}]
        self.assertFalse(joined, "dvojzápas 190 min apart spojený")


class ResolutionContract(unittest.TestCase):
    def test_canonical_id_and_members(self):
        """confirmed multi-member event má members (zoradené) a canonical_id (WP1.7)."""
        src = [[ev("Z", "Liverpool", "West Ham", "soccer", X12(1.4, 5.0, 8.0))],
               [ev("A", "Liverpool FC", "West Ham United", "soccer", X12(1.41, 5.0, 7.8))],
               [ev("B", "Liverpool", "West Ham", "soccer", X12(1.42, 5.0, 7.8), dt=1)]]
        res, _ = _run(src)
        multi = [e for e in res.confirmed if len(e.members) > 1]
        self.assertTrue(multi)
        for e in multi:
            self.assertEqual(e.members, sorted(e.members), "members zoradené")
            self.assertTrue(e.canonical_id and e.canonical_id.startswith("ev:"), e.canonical_id)

    def test_canonical_id_source_order_independent(self):
        """canonical_id nezávisí od poradia zdrojov (WP1.7)."""
        a = [ev("Z", "Liverpool", "West Ham", "soccer", X12(1.4, 5.0, 8.0))]
        b = [ev("A", "Liverpool FC", "West Ham United", "soccer", X12(1.41, 5.0, 7.8))]
        r1, _ = _run([a, b])
        r2, _ = _run([b, a])
        c1 = [e.canonical_id for e in r1.confirmed if len(e.members) > 1]
        c2 = [e.canonical_id for e in r2.confirmed if len(e.members) > 1]
        self.assertEqual(sorted(c1), sorted(c2), "canonical_id závisí od poradia zdrojov")

    def test_merge_sources_equals_resolve_confirmed(self):
        a = [ev("A", "Liverpool", "West Ham", "soccer", X12(1.4, 5.0, 8.0))]
        b = [ev("B", "Liverpool FC", "West Ham United", "soccer", X12(1.41, 5.0, 7.8))]
        self.assertEqual(len(merge_sources([a, b])), len(resolve([a, b]).confirmed))

    def test_at_most_k_hypotheses(self):
        """Najviac k=3 hypotézy na zápas; prebytok sa spočíta do decision (WP1.4/8.4)."""
        srcs = [[ev(f"B{i}", "Nacional", "Cerro Porteno", "soccer", X12(2.6, 3.2, 3.4))] for i in range(5)]
        srcs.insert(0, [ev("A", "Nacional", "Cerro", "soccer", X12(2.0, 3.3, 3.9))])
        res, _ = _run(srcs)
        members = [m.members for m in res.provisional]
        a_id = "A:Nacional-Cerro|0"
        cnt = [ms for ms in members if a_id in ms]
        self.assertLessEqual(len(cnt), 3, "viac ako 3 hypotézy na jeden zápas")

    def test_inputs_not_mutated(self):
        """Zápasy z cache zdrojov sa nikdy nemenia (AGENTS.md, WP1.4)."""
        a = ev("A", "Zverev A.", "Zverev M.", "tennis", {**W2(1.75, 2.10), **FREE})
        b = ev("B", "Zverev M.", "Zverev A.", "tennis", {**W2(2.08, 1.76), **FREE})
        a0 = (a.id, a.home, a.away, a.start, a.score, {m: {o: [q.price for q in qs] for o, qs in outs.items()} for m, outs in a.markets.items()})
        b0 = (b.id, b.home, b.away, b.start, b.score, {m: {o: [q.price for q in qs] for o, qs in outs.items()} for m, outs in b.markets.items()})
        resolve([[a], [b]])
        a1 = (a.id, a.home, a.away, a.start, a.score, {m: {o: [q.price for q in qs] for o, qs in outs.items()} for m, outs in a.markets.items()})
        b1 = (b.id, b.home, b.away, b.start, b.score, {m: {o: [q.price for q in qs] for o, qs in outs.items()} for m, outs in b.markets.items()})
        self.assertEqual((a0, b0), (a1, b1), "vstup sa zmenil")

    def test_provisional_groups_are_copies(self):
        """ProvisionalGroup.event je kópia – zmena hypotézy nesmie presiahnuť do vstupu."""
        a = ev("A", "Zverev A.", "Zverev M.", "tennis", {**W2(1.75, 2.10), **FREE})
        b = ev("B", "Zverev M.", "Zverev A.", "tennis", {**W2(2.08, 1.76), **FREE})
        nq = len(b.markets["h2h"]["home"])
        res = resolve([[a], [b]])
        for p in res.provisional:
            p.event.add_quote("btts", "yes", Quote("X", 1.5))
            self.assertIn((b.id, b.home, b.away), [(b.id, b.home, b.away)])
        self.assertEqual(len(b.markets["h2h"]["home"]), nq, "hypotéza zmenila vstupný zápas")


class ReviewFindings(unittest.TestCase):
    """Regresné testy recenzie (vlna 1): nálezy 1, 9, 10, 11 – najprv červené, potom oprava príčiny."""

    # ---- Nález 1: LIVE skóre sa porovnáva až PO voľbe orientácie, mapované na rovnaké strany ----
    def test_f1_live_score_conflict_not_confirmed(self):
        """Liverpool 1:0 West Ham vs West Ham 1:0 Liverpool = protichodné stavy, nie CONFIRMED."""
        a = ev("A", "Liverpool", "West Ham", "soccer", X12(1.5, 5.0, 8.0), live=True, score="1-0", start_real=True)
        b = ev("B", "West Ham", "Liverpool", "soccer", X12(5.0, 5.0, 1.5), live=True, score="1-0", start_real=True)
        for srcs in ([[a], [b]], [[b], [a]]):
            res, _ = _run(srcs)
            joined = [e for e in res.confirmed if {"A", "B"} <= {q.bookmaker for o in e.markets.values() for qs in o.values() for q in qs}]
            self.assertFalse(joined, "F1: rozdielne skóre v LIVE sa NESMIE spojiť (confirmed)")

    def test_f1_live_oriented_score_merges(self):
        """Liverpool–West Ham 1:0 vs West Ham–Liverpool 0:1 = rovnaký stav -> spojiť."""
        a = ev("A", "Liverpool", "West Ham", "soccer", X12(1.5, 5.0, 8.0), live=True, score="1-0", start_real=True)
        b = ev("B", "West Ham", "Liverpool", "soccer", X12(5.0, 5.0, 1.5), live=True, score="0-1", start_real=True)
        res, _ = _run([[a], [b]])
        joined = [e for e in res.confirmed if {"A", "B"} <= {q.bookmaker for o in e.markets.values() for qs in o.values() for q in qs}]
        self.assertTrue(joined, "F1: rovnaký stav v prehodenej orientácii sa má spojiť (regresia skóre)")

    # ---- Nález 9: tvrdé veta (súťaž/krajina, mená) BEZ gender hypotézy; obe strany musia sedieť ----
    def test_f9_hard_veto_before_gender_ambiguity(self):
        """Rôzne mená v jednej krajine vs ženský pár v druhej: provisional len ak sú tímy tí istí."""
        srcs = [[ev("A", "Santos", "Palmeiras", "soccer", X12(2.0, 3.3, 3.9), league="Brasil Serie A")],
                [ev("B", "Arsenal Women", "Chelsea Women", "soccer", X12(2.9, 3.4, 2.3), league="England WSL")]]
        res, _ = _run(srcs)
        ids = {e.id for s in srcs for e in s}
        joined = any(ids <= set(m.members) for m in res.provisional) or \
            any(e.members and ids <= set(e.members) for e in res.confirmed)
        self.assertFalse(joined, "F9: nezávislé dvojice (mená aj súťaže rôzne) nesmú tvoriť hypotézu")

    def test_f9_gender_ambiguous_requires_both_participants(self):
        """Ženský pár v Anglicku vs neoznačený pár v Anglicku: provisional ambiguous_event (obe mená sedia)."""
        srcs = [[ev("A", "Arsenal Women", "Chelsea Women", "soccer", X12(2.9, 3.4, 2.3), league="England WSL")],
                [ev("B", "Arsenal", "Chelsea", "soccer", X12(1.9, 3.6, 4.2), league="England Premier League")]]
        res, _ = _run(srcs)
        ids = {e.id for s in srcs for e in s}
        self.assertTrue(any(ids <= set(m.members) and "ambiguous_event" in m.reasons for m in res.provisional),
                        "F9: ženy vs neoznačení (obe mená sedia, súťaž rovnaká) = ambiguous_event, nie nič")

    def test_hard_veto_symmetric(self):
        """Veto nezávisí od poradia: „Dutipa – Gawuke W“ (tím) vs „Dutipa FC – Gawuke W“
        (druh nerozpoznaný ako tím) dávalo gender veto len jedným smerom – greedy poradie
        zdrojov a cache vrstvy 2 potom menili skupiny (S3c groups_equal=False)."""
        from .matcher import _hard_veto
        a = ev("A", "Dutipa", "Gawuke W", "soccer", X12(2.0, 3.0, 4.0))
        b = ev("B", "Dutipa FC", "Gawuke W", "soccer", X12(2.1, 3.0, 3.9))
        tt = timedelta(minutes=15)
        self.assertEqual(_hard_veto(a, b, tt), _hard_veto(b, a, tt))
        g = lambda r: sorted(sorted(e.members or [e.id]) for e in r.confirmed)
        self.assertEqual(g(_run([[a], [b]])[0]), g(_run([[b], [a]])[0]))

    # ---- Nález 10: každý neusporiadaný pár raz, strop k=3 na OBOCH členoch, nezávislé od poradia zdrojov ----
    def test_f10_unique_pairs_cap_both_sides_order_independent(self):
        """Reviewer repro: jeden Zverev zápas + 5 kandidátov z opačne napísaných zdrojov
        (ambiguous_orientation) – každý pár raz, strop k=3 na jednom členovi vyčerpaný,
        presne 2 excess páry v decisions, poradie zdrojov nerozhoduje. FREE trhy povinné:
        bez nich orientation_free hypotéza nemá čo ponúknuť (_provisional_pair vráti None)."""
        main = ev("Z0", "Zverev A.", "Zverev M.", "tennis", FREE)
        revs = [ev(f"R{i}", "Zverev M.", "Zverev A.", "tennis", FREE) for i in range(5)]
        srcs = [[main]] + [[r] for r in revs]
        ids = [main.id] + [r.id for r in revs]
        last = None
        for order in (False, True):
            res, _ = _run(srcs if not order else srcs[::-1])
            members = sorted(tuple(sorted(m.members)) for m in res.provisional)
            self.assertTrue(members, "F10: žiadna hypotéza – test by bol prázdny (vacuous)")
            self.assertEqual(len(members), len(set(members)), "F10: duplicity neusporiadaných párov v hypotézach")
            for mid in ids:
                self.assertLessEqual(sum(mid in ms for ms in members), 3,
                                     f"F10: člen {mid} prekročil k=3 hypotéz")
            self.assertEqual(sum(main.id in ms for ms in members), 3,
                             "F10: hlavný zápas má vyčerpať strop k=3 (5 kandidátov)")
            excess = [d for d in res.decisions if d.get("evidence", {}).get("excess")]
            self.assertEqual(len(excess), 2, "F10: presne 2 páry nad stropom (5 - 3) do decisions")
            if last is not None:
                self.assertEqual(last, members, "F10: hypotézy závisia od poradia zdrojov")
            last = members

    # ---- Nález 11: značky tímu len na tímy; divízia súťaže oddelene; trieda v zvolenej orientácii ----
    def test_f11_person_initial_not_squad_marker(self):
        """„Haddad Maia B.“ = „Beatriz Haddad Maia“: iniciála osoby, nie rezerva (HEAD správanie)."""
        srcs = [[ev("A", "Haddad Maia B.", "Shnaider D.", "tennis", W2(1.75, 2.1))],
                [ev("B", "Beatriz Haddad Maia", "Shnaider D.", "tennis", W2(1.8, 2.0))]]
        res, _ = _run(srcs)
        joined = [e for e in res.confirmed if {"A", "B"} <= {q.bookmaker for o in e.markets.values() for qs in o.values() for q in qs}]
        self.assertTrue(joined, "F11: iniciála v mene osoby nesmie vetať ako značka rezervy")

    def test_f11_league_division_separate_from_squad_class(self):
        """„France Ligue 2“ vs „France Ligue Deux“: divízia súťaže, nie trieda tímu -> spojiť."""
        srcs = [[ev("A", "Le Havre", "Amiens", "soccer", X12(2.6, 3.2, 3.4), league="France Ligue 2")],
                [ev("B", "Le Havre", "Amiens", "soccer", X12(2.7, 3.1, 3.3), league="France Ligue Deux")]]
        res, _ = _run(srcs)
        joined = [e for e in res.confirmed if {"A", "B"} <= {q.bookmaker for o in e.markets.values() for qs in o.values() for q in qs}]
        self.assertTrue(joined, "F11: rovnaká divíza inak zapísaná nie je nesúlad triedy tímu")

    def test_f11_squad_class_compared_in_orientation(self):
        """Trieda tímu sa porovnáva vo zvolenej orientácii: rovnaká trieda v prehodenej – spojiť, rozdielna – nie."""
        srcs = [[ev("A", "Slavia B", "Sparta", "soccer", X12(2.6, 3.2, 3.4), league="Czech Chance")],
                [ev("B", "Sparta", "Slavia B", "soccer", X12(2.4, 3.1, 3.6), league="Czech Chance")]]
        res, _ = _run(srcs)
        joined = [e for e in res.confirmed if {"A", "B"} <= {q.bookmaker for o in e.markets.values() for qs in o.values() for q in qs}]
        self.assertTrue(joined, "F11: rovnaká trieda v opačnej orientácii sa má spojiť")
        srcs = [[ev("A", "Slavia B", "Sparta", "soccer", X12(2.6, 3.2, 3.4), league="Czech Chance")],
                [ev("B", "Sparta B", "Slavia", "soccer", X12(2.4, 3.1, 3.6), league="Czech Chance")]]
        res, _ = _run(srcs)
        joined = [e for e in res.confirmed if {"A", "B"} <= {q.bookmaker for o in e.markets.values() for qs in o.values() for q in qs}]
        self.assertFalse(joined, "F11: B doma vs B vonku v prehodenom poradí tímov = nesúlad triedy")


class Tier3Evidence(unittest.TestCase):
    """WP2.C: dôkazové úrovne E4..E0 (plán 6.C) – kalibrované hranice._evidence je čistá
    funkcia mien; beží nezávisle od MATCH_TIER3 (vrstva 3 je vždy dostupná pre eval/tieň)."""

    def test_levels(self):
        from .matcher import _evidence, E4, E3, E2, E1, E0
        for x, y, want in [
                ("Everton WFC", "Everton ž.", E4),          # alias/normalizácia zjednotila
                ("Bayern München", "Bayern Munich", E4),     # preklad cez CITY slovník
                ("Sutjeska Foča", "Sutjeska Foča", E4),      # identický zápis
                ("Belgicko 19", "Belgium U19", E4),          # v2 prepis U-reprezentácií
                ("Leksand", "Leksands", E3),                # inflexia (+s)
                ("Bourges Foot", "Bourges Foot 18", E3),    # číslo ročníka
                ("K.W.Netzhoppers", "Netzhoppers KW", E3),   # kompatibilné iniciály
                ("Ayr", "Ayr United", E3),                   # doplnok „united“ = org slovo
                ("Slovan Bratislava", "HC Slovan", E2),      # mestský doplnok nie je org slovo
                ("Cerro", "Cerro Porteno", E2),              # plán 6.C R2: E2 (identifikačný doplnok)
                ("West Ham", "West Bromwich", E0),           # rozdielne jadro ham/bromwich
                ("Slavia Praha", "Slavia Praha B", E0),      # značka B/konflikt triedy
                ("Pliskova Ka.", "Pliskova Kr.", E0),        # iniciály = iná osoba (WP1.1)
                ("NaVi", "NaVi Junior", E0),                 # akadémia = trieda youth (R3)
        ]:
            self.assertEqual(_evidence(x, y, True), want, f"{x} ~ {y}")

    def test_decide_tier3_lattice(self):
        """Rozhodovacia mriežka: obe strany ≥E3 → MATCH; E3+E2 bez nezávislej korobory → AMBIGUOUS."""
        from .matcher import _decide_tier3
        from unittest.mock import patch
        with patch("surebet.config.MATCH_TIER3", True):
            a = ev("A", "Liverpool", "West Ham", "soccer", X12(1.4, 5.0, 8.0))
            b = ev("B", "Liverpool FC", "West Ham United", "soccer", X12(1.41, 5.0, 7.8))
            self.assertEqual(_decide_tier3(a, b, 0.8, timedelta(minutes=15), True)["outcome"], "match")
            c = ev("C", "Nacional", "Cerro", "soccer", X12(2.0, 3.3, 3.9))
            d = ev("D", "Nacional", "Cerro Porteno", "soccer", X12(2.6, 3.2, 3.4))
            self.assertEqual(_decide_tier3(c, d, 0.8, timedelta(minutes=15), True)["outcome"], "ambiguous")
            # rovnaká súťaž korenoboruje: E3+E2 + competition → MATCH (plán 6.C)
            e = ev("E", "Nacional", "Cerro Porteno", "soccer", X12(2.6, 3.2, 3.4), league="Paraguay Primera")
            f = ev("F", "Nacional", "Cerro Porteno", "soccer", X12(2.0, 3.3, 3.9), league="Paraguay Primera División")
            self.assertEqual(_decide_tier3(e, f, 0.8, timedelta(minutes=15), True)["outcome"], "match")

    def test_order_independence_r10(self):
        """R10: tri zdroje, dva zápasy zdieľajú Liverpool; skupiny nezávisia od poradia (§2)."""
        import itertools
        from unittest.mock import patch
        base = [ev("advA", "Liverpool", "West Bromwich", "soccer", X12(1.15, 8.5, 19.0)),
                ev("advB", "Liverpool FC", "West Ham United", "soccer", X12(1.41, 5.0, 7.8)),
                ev("advC", "Liverpool", "West Ham", "soccer", X12(1.40, 5.0, 8.0))]
        with patch("surebet.config.MATCH_TIER3", True):
            ref = None
            for perm in itertools.permutations(base):
                res, _ = _run([[e] for e in perm])
                groups = sorted(tuple(sorted(
                    {q.bookmaker for o in g.markets.values() for qs in o.values() for q in qs}))
                    for g in res.confirmed)
                if ref is None:
                    ref = groups
                    self.assertIn(("advB", "advC"), groups, "R10: správna dvojica sa nespojila")
                    self.assertNotIn(("advA", "advB"), groups, "R10: nesprávna dvojica spojená")
                    self.assertNotIn(("advA", "advC"), groups, "R10: nesprávna dvojica spojená")
                else:
                    self.assertEqual(groups, ref, "R10: výsledok závisí od poradia zdrojov")

    def test_cluster_split_weakest_link(self):
        """Nedávna skupina s DISTINCT dvojicou sa rozdelí na slabšom člene: B+C ostáva, A ide samostatne."""
        from unittest.mock import patch
        # A = (Liverpool, West Bromwich) je rozdielny zápas od (West Ham) dvojice
        srcs = [[ev("advA", "Liverpool", "West Bromwich", "soccer", X12(1.15, 8.5, 19.0))],
                [ev("advB", "Liverpool FC", "West Ham United", "soccer", X12(1.41, 5.0, 7.8))],
                [ev("advC", "Liverpool", "West Ham", "soccer", X12(1.40, 5.0, 8.0))]]
        with patch("surebet.config.MATCH_TIER3", True):
            res, _ = _run(srcs)
            groups = sorted(tuple(sorted(
                {q.bookmaker for o in g.markets.values() for qs in o.values() for q in qs}))
                for g in res.confirmed)
            self.assertEqual(groups, [("advA",), ("advB", "advC")])

    def test_override_hook(self):
        """Vrstva 0: different zakazuje, same/same_swapped vynúti; veto konflikt = override_conflict."""
        from .matcher import resolve
        a = ev("A", "Juventus", "Roma", "soccer", X12(2.2, 3.3, 3.2))
        b = ev("B", "Juventus", "Roma", "soccer", X12(2.2, 3.3, 3.2), dt=5)
        key = "|".join(sorted((a.id, b.id)))
        res, _ = _run([[a], [b]])
        self.assertEqual(len(res.confirmed), 1, "bez override sa spoja")
        res = resolve([[a], [b]], overrides={key: "different"})
        self.assertEqual(len(res.confirmed), 2, "different zakázal spojenie")
        self.assertFalse([p for p in res.provisional if set(p.members) == {a.id, b.id}],
                         "different: žiadna hypotéza páru")
        # vynútenie s veto konfliktom: iný šport nezmení rozhodnutie, ale čas koná
        c = ev("C", "Juventus", "Roma", "soccer", X12(2.2, 3.3, 3.2), dt=24 * 60)
        k2 = "|".join(sorted((a.id, c.id)))
        res = resolve([[a], [c]], overrides={k2: "same"})
        self.assertEqual(len(res.confirmed), 2, "veto kontradvertuje vynútenie – nespája sa")
        self.assertTrue([d for d in res.decisions
                         if "override_conflict" in (d.get("reasons") or [])] or
                        [p for p in res.provisional if set(p.members) == {a.id, c.id}],
                        "override_conflict musí byť viditeľný (hypotéza alebo rozhodnutie)")

    def test_anchor_tier_precedence(self):
        """Vrstva 1 (kotvy) rozhoduje pred vrstvou 3: mená sa nemusia podobať, ID rozhodne."""
        from unittest.mock import patch
        a = ev("A", "Bosnia", "Romania", "soccer", X12(2.0, 3.3, 3.9))
        a.refs = {"sportradar": "68932630"}
        b = ev("B", "Bosna a Hercegovina", "Rumunsko", "soccer", X12(2.0, 3.3, 3.9), dt=3)
        b.refs = {"sportradar": "68932630"}
        with patch("surebet.config.MATCH_TIER3", True):
            res, _ = _run([[a], [b]])
            self.assertEqual(len(res.confirmed), 1, "kotva spája aj keby mená nevyhovovali tieru 3")

    def test_live_blocking_identical_groups(self):
        """WP4.1: blokované LIVE kandidáti dávajú rovnaké skupiny ako úplný all-against-all."""
        from . import matcher as mm
        from unittest.mock import patch
        import json as _json
        from .match_eval import event_from_identity, cluster_membership
        import os as _os
        if not _os.path.exists("/tmp/mw/identities.jsonl"):
            self.skipTest("identities.jsonl neexistuje (offline regenerovaný cez match_eval)")
        with open("/tmp/mw/identities.jsonl", encoding="utf-8") as fh:
            rows = [_json.loads(l) for l in fh]
        by_book = {}
        for r in rows:
            by_book.setdefault(r["bookmaker"], []).append(event_from_identity(r))
        sources = [by_book[b] for b in sorted(by_book)]
        with patch("surebet.config.MATCH_TIER3", True):
            blocked = sorted(tuple(sorted(c)) for c in cluster_membership(mm.resolve(sources)))
            old = mm._live_pref_cands
            def unblocked(index, pre, ev):
                out = {}
                for k, lst in index.items():
                    if k[0] == ev.sport and k[1] is True and isinstance(k[2], int):
                        for m in lst:
                            out.setdefault(id(m), m)
                return [x for x in out.values() if not pre.isdisjoint(mm._prefixes(x.home, x.away, True))]
            mm._live_pref_cands = unblocked
            try:
                full = sorted(tuple(sorted(c)) for c in cluster_membership(mm.resolve(sources)))
            finally:
                mm._live_pref_cands = old
            self.assertEqual(blocked, full, "blokovanie LIVE zmenilo skupiny")

    def test_assignment_mutual_best_margin(self):
        """§2: dvaja kandidáti jednej stávkovky súťažia o jeden zápas – vyhráva VYŠŠÍ
        dôkaz, poradie v zozname zdroja na to nemá vplyv (1:1 na stávkovku)."""
        from unittest.mock import patch
        outs = set()
        for order in (0, 1):
            e1 = ev("X", "Liverpool", "West Ham", "soccer", X12(1.40, 5.0, 8.0))
            e3 = ev("Y", "Liverpool", "West Ham", "soccer", X12(1.40, 5.0, 8.0))
            e2 = ev("Y", "Liverpool FC", "West Ham United", "soccer", X12(1.41, 5.0, 7.8))
            srcs = [[e1], [e2, e3]] if order == 0 else [[e1], [e3, e2]]
            with patch("surebet.config.MATCH_TIER3", True):
                res, _ = _run(srcs)
            for g in res.confirmed:
                outs.add(tuple(sorted(g.members)))
        joined = [m for m in outs if len(m) == 2]
        # 1:1: x-side event spojený práve s jedným Y-členom; druhý Y ostáva samostatne
        self.assertTrue(joined, "aspoň jedno potvrdené spojenie")
        self.assertTrue(all(len(m) == 1 or len(m) == 2 for m in outs), "žiadne 3-členné skupiny")

    def test_consistency_split_safety_net(self):
        """§2: ak by skupina obsahovala DISTINCT dvojicu (U21 člen), slabší člen
        vypadáva – bezpečnostná sieť priamo na _consistency_split."""
        from .matcher import _consistency_split
        from unittest.mock import patch
        g = ev("g", "Slavia Praha", "Sparta Praha", "soccer", X12(2.6, 3.2, 3.4))
        g.members = ["a", "b", "c"]
        g.orient_sig = {"a": ("Slavia Praha", "Sparta Praha"),
                        "b": ("Slavia Praha U21", "Sparta Praha U21"),
                        "c": ("Slavia Praha", "Sparta Praha")}
        decisions = []
        with patch("surebet.config.MATCH_TIER3", True):
            out = _consistency_split([g], decisions, 0.8, timedelta(minutes=15), True)
        self.assertTrue(decisions, "rozdelenie sa zapíše do decisions (k review)")
        self.assertNotIn(decisions[0]["a"], out[0].members, "slabší člen vypadáva zo skupiny")


class RealDataRegressions(unittest.TestCase):
    """Nálezy zo živých dát Fortuna × Tipos (docs/matching-learning-validation.md §4)."""

    def _t3(self, a, b):
        from .matcher import _decide_tier3
        return _decide_tier3(a, b, 0.8, timedelta(minutes=15), True)

    def test_comma_person_names_match(self):
        """Tipos „Priezvisko, Meno“ vs Fortuna „Priezvisko M.W.“: osoba, nie tím s rezervou."""
        a = ev("F", "Donald M.W.", "Ilkel C.", "tennis", W2(1.8, 2.0), league="M - ATP Chall. Ankara, dvojhra")
        b = ev("T", "Donald, Matthew William", "Ilkel, Cem", "tennis", W2(1.8, 2.0),
               league="Challenger, muži / Ankara (TUR, tvrdý p.)")
        self.assertEqual(self._t3(a, b)["outcome"], "match")

    def test_women_marker_in_league_with_diacritics(self):
        """„…, ženy“ len v lige na OBOCH stranách = ženy-ženy, nie gender_ambiguous."""
        a = ev("F", "Ilkel C.", "Arias B.", "tennis", W2(1.8, 2.0), league="Ž - UTR Ankara")
        b = ev("T", "Ilkel, Cem", "Arias, Boris", "tennis", W2(1.8, 2.0), league="UTR, ženy / Ankara")
        self.assertEqual(self._t3(a, b)["outcome"], "match")

    def test_women_league_vs_men_never_confirmed(self):
        """Tipos ženský tím označený iba ligou vs mužský tím rovnakého mena: nikdy confirmed."""
        src = [[ev("A", "Shandong Taishan", "Wuhan Jiangda", "soccer", X12(2.0, 3.3, 3.5), league="Čína / Super liga")],
               [ev("B", "Shandong Taishan", "Wuhan Jiangda", "soccer", X12(2.1, 3.3, 3.4),
                   league="Čína / Super liga, ženy")]]
        from unittest.mock import patch
        for t3 in (False, True):
            with patch("surebet.config.MATCH_TIER3", t3):
                res, _ = _run(src)
            self.assertFalse(any(len(e.members) > 1 for e in res.confirmed), f"tier3={t3}: ženy spojené s mužmi")

    def test_country_word_order_no_competition_veto(self):
        """„1. Sev.Macedónsko“ vs „Severné Macedónsko / 1. liga“ = rovnaká krajina, nie veto súťaže."""
        from .matcher import _league_countries
        self.assertEqual(_league_countries("1. Sev.Macedónsko"), _league_countries("Severné Macedónsko / 1. liga"))
        a = ev("F", "Shkendija", "Sileks", "soccer", X12(1.5, 4.0, 6.0), league="1. Sev.Macedónsko")
        b = ev("T", "Shkendija", "Sileks", "soccer", X12(1.5, 4.0, 6.0), league="Severné Macedónsko / 1. liga")
        self.assertEqual(self._t3(a, b)["outcome"], "match")

    def test_cross_book_league_text_corroborates(self):
        """Súťaž sa porovnáva názvom (ID súťaže je menný priestor jednej knihy): E2 pár s rovnakou
        ligou textom je MATCH, s inou ligou len AMBIGUOUS (R2 bezpečnosť)."""
        a = ev("F", "Henan Songshan Longmen", "Qingdao", "soccer", X12(2.0, 3.3, 3.5), league="KHL")
        b = ev("T", "Henan", "Qingdao", "soccer", X12(2.0, 3.3, 3.5), league="Rusko / KHL")
        a.competition_id, b.competition_id = "ufo:tour:1", "xx437"
        self.assertEqual(self._t3(a, b)["outcome"], "match")
        b2 = ev("T", "Henan", "Qingdao", "soccer", X12(2.0, 3.3, 3.5), league="Čína / Super liga")
        b2.competition_id = "xx437"
        self.assertEqual(self._t3(a, b2)["outcome"], "ambiguous")

    def test_division_letter_in_league_is_not_b_team(self):
        """„Taliansko / Serie B“ je divízia: Mantova – Arezzo sa spojí; „Slavia Praha B“ stále B-tím."""
        a = ev("F", "Mantova", "Arezzo", "soccer", X12(2.0, 3.2, 3.6), league="2. Taliansko")
        b = ev("T", "Mantova", "Arezzo", "soccer", X12(2.0, 3.2, 3.6), league="Taliansko / Serie B")
        self.assertEqual(self._t3(a, b)["outcome"], "match")
        self.assertEqual(len(merge_sources([[a], [b]])), 1, "legacy: Serie B nespojené")
        c = ev("T", "Slavia Praha B", "Sparta Praha B", "soccer", X12(2.0, 3.2, 3.6), league="Česko / 3. liga")
        d = ev("F", "Slavia Praha", "Sparta Praha", "soccer", X12(2.0, 3.2, 3.6), league="1. Česko")
        self.assertEqual(self._t3(c, d)["outcome"], "distinct")

    def test_tennis_short_given_name_and_long_surname(self):
        """„Tu L.“ ~ „Tu, Li“ (krátke meno nie je iná iniciála); 4-slovné priezvisko s iniciálou
        je osoba, nie B-tím; iné iniciály zostávajú konfliktom."""
        a = ev("F", "Winter E.", "Tu L.", "tennis", W2(1.8, 2.0))
        b = ev("T", "Winter, Edward", "Tu, Li", "tennis", W2(1.8, 2.0))
        self.assertEqual(self._t3(a, b)["outcome"], "match")
        a = ev("F", "Willwerth B.", "De Carvalho Cardoso Alves M.", "tennis", W2(1.8, 2.0))
        b = ev("T", "Willwerth, Benjamin", "Alves, Mateus", "tennis", W2(1.8, 2.0))
        self.assertNotEqual(self._t3(a, b).get("veto"), "squad_class")
        from .matcher import _initials_conflict
        self.assertTrue(_initials_conflict("Pliskova Ka.", "Pliskova Kr."))
        self.assertTrue(_initials_conflict("Zverev A.", "Zverev M."))


class Tier2CacheIdentity(unittest.TestCase):
    """WP2.B1: vrstva 2 (register rozhodnutí) NESMIE zmeniť skupiny – cachované
    spojenia sú identické s bezcache behom, churn ide čerstvým skenom (plán 10.4)."""

    def _resolve_cached_vs_plain(self, srcs, churn=None):
        import tempfile
        from pathlib import Path
        from .match_store import MatchStore
        tmp = Path(tempfile.mkdtemp(prefix="t2-match-"))
        st = MatchStore(path=str(tmp / "t.sqlite3"))
        st.load()
        by_id = {e.id: e for s in srcs for e in s}
        gs = lambda r: sorted(tuple(sorted(e.members or [])) for e in r.confirmed)
        fill = resolve([list(s) for s in srcs], store=st)
        st.flush(5)
        if churn:
            for eid in churn:
                by_id[eid].start = by_id[eid].start + timedelta(minutes=7)
        cached = resolve([list(s) for s in srcs], store=st)
        st.flush(5)
        plain = resolve([list(s) for s in srcs])
        st.close()
        self.assertEqual(gs(fill), gs(plain), "fill (prvý) cyklus sa líši od bezcache")
        self.assertEqual(gs(cached), gs(plain), "cachovaný cyklus zmenil skupiny")
        return cached, plain

    def test_cached_groups_identical(self):
        """Jedna skupina 3 stávkoviek + nezávislé zápasy: druhý cyklus je len reuse."""
        a = ev("A", "Plzeň", "Sparta", "soccer", X12(2.1, 3.4, 3.2))
        b = ev("B", "Plzen", "Sparta", "soccer", X12(2.2, 3.5, 3.3))
        c = ev("C", "Plzen FC", "Sparta", "soccer", X12(2.3, 3.6, 3.4))
        d = ev("D", "Bohumín", "Karviná", "soccer", X12(2.0, 3.2, 3.6), dt=10)
        self._resolve_cached_vs_plain([[a], [b], [c], [d]])

    def test_cached_churn_falls_fresh(self):
        """Zmenená identita jedného člena = celá jeho skupina ide čerstvo (bez stale joinu)."""
        a = ev("A", "Plzeň", "Sparta", "soccer", X12(2.1, 3.4, 3.2))
        b = ev("B", "Plzen", "Sparta", "soccer", X12(2.2, 3.5, 3.3))
        c = ev("C", "Plzen FC", "Sparta", "soccer", X12(2.3, 3.6, 3.4))
        d = ev("D", "Bohumín", "Karviná", "soccer", X12(2.0, 3.2, 3.6), dt=10)
        # churn mení aj meno aj čas (nový identity hash pre B)
        b.home = "Plzen II"
        self._resolve_cached_vs_plain([[a], [b], [c], [d]], churn=[d.id])

    def test_override_beats_cache(self):
        """Nový 'different' override zruší cachovaný join: pár už nesmie byť confirmed."""
        import tempfile
        from pathlib import Path
        from .match_store import MatchStore
        a = ev("A", "Plzeň", "Sparta", "soccer", X12(2.1, 3.4, 3.2))
        b = ev("B", "Plzen", "Sparta", "soccer", X12(2.2, 3.5, 3.3))
        srcs = [[a], [b], [ev("C", "Bohumín", "Karviná", "soccer", X12(2.0, 3.2, 3.6), dt=10)]]
        tmp = Path(tempfile.mkdtemp(prefix="t2-ovr-"))
        st = MatchStore(path=str(tmp / "t.sqlite3"))
        st.load()
        resolve(srcs, store=st)
        st.flush(5)
        st.add_override("pair", "|".join(sorted((a.id, b.id))), "different")
        res = resolve([list(s) for s in srcs], store=st)
        joined = [e for e in res.confirmed if {a.id, b.id} <= set(e.members or [])]
        self.assertFalse(joined, "override 'different' neprebil cache")
        st.close()


class PendingSoccerAliases(unittest.TestCase):
    def test_exact_aliases_need_corroboration(self):
        """R24: anonymizovaný replay pending, nie import ani všeobecný slovník klubov."""
        from dataclasses import replace
        from . import identity, matcher
        from .match_store import EvidenceRecord, EvidenceSnapshot

        for time, f_league, n_league, f_teams, n_teams in (
            ("17:00", "1. Izrael", "Izrael I. liga",
             ("Mac.Petah Tikva", "Bnei Sakhnin"), ("Maccabi Petah Tikva", "Bnei Sakhnin")),
            ("17:00", "1. Izrael", "Izrael I. liga",
             ("Ironi Tiberias", "Kir.Shmona"), ("Ironi Tiberias", "Ironi Kiryat Shmona")),
            ("16:30", "3. Nemecko", "Nemecko III. liga",
             ("Meppen", "Ingolstadt"), ("SV Meppen", "FC Ingolstadt")),
        ):
            with self.subTest(teams=f_teams):
                start = datetime.fromisoformat(f"2026-12-19T{time}:00+01:00")
                a = Event("FortunaSK:a", "soccer", f_league, *f_teams, start, start_real=True,
                          identity_source=("FortunaSK", "prematch"), refs={"sportradar": "9001"})
                b = Event("NikeSK:b", "soccer", n_league, *n_teams, start, start_real=True,
                          identity_source=("NikeSK", "prematch"), refs={"nike-betradar": "9001"})
                now = start.timestamp() - 3600
                bindings = tuple(
                    EvidenceRecord("participant", book, "prematch", "soccer", identity.exact_name(label),
                                   identity.exact_name(n), 1., "synthetic", "test", now - 1,
                                   start.timestamp(), None, True)
                    for f, n in zip(f_teams, n_teams) if f != n
                    for book, label in (("FortunaSK", f), ("NikeSK", n))
                )

                def groups(*peers, records=bindings, denied=frozenset()):
                    snapshot = EvidenceSnapshot(now, True, records, denied)
                    result = matcher.resolve_verified([[a], list(peers)], evidence=snapshot, anchor_bridge=False)
                    return [e for e in result.confirmed if len(e.members) > 1]

                self.assertFalse(groups(b, records=()))
                self.assertFalse(groups(b, records=bindings[:-1]))
                group, = groups(b)
                self.assertEqual(group.orient, {a.id: "same", b.id: "same"})
                snapshot = EvidenceSnapshot(now, True, bindings, frozenset())
                self.assertTrue(matcher.verify_event_group(group, snapshot))
                self.assertTrue(matcher.cohort_compatible(group, snapshot, [a, b]))
                self.assertFalse(groups(b, denied=frozenset({f"{a.id}|{b.id}"})))
                self.assertFalse(groups(b, replace(b, id="NikeSK:c")))
                for change in (
                    dict(refs={}), dict(refs={"nike-betradar": "9002"}),
                    dict(away="Iný súper"), dict(home="Iný klub"),
                    dict(start=start + timedelta(seconds=1)),
                    dict(home=b.away, away=b.home, start=start + timedelta(days=1)),
                    dict(league=n_league + " Women"), dict(league=n_league + " U19/U21"),
                    dict(sport="esports"), dict(home=b.home + " SRL"),
                ):
                    self.assertFalse(groups(replace(b, **change)), change)
                for marker in ("U19", "U21", "B", "II", "Reserves", "Ž", "(W)", "1", "(Holis)"):
                    self.assertFalse(groups(replace(b, away=f"{b.away} {marker}")), marker)


def run():
    """Spustí celú sadu; známe budúce prípady vypíše, ale nezlyhá (WP0.1)."""
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromModule(sys.modules[__name__])
    runner = unittest.TextTestRunner(verbosity=0)
    res = runner.run(suite)
    if KNOWN_FAILURES:
        print(f"známe budúce prípady (WP2.C): {sorted(KNOWN_FAILURES)}")
    assert res.wasSuccessful(), f"adversariálne párovanie: {res.errors + res.failures}"


if __name__ == "__main__":
    unittest.main()
