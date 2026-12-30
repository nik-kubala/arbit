"""Offline test: zápisy mien z merania pokrytia 12. 11. 2026 (Niké „Island 21“, rezervy, HV71, Pobr. Slonoviny).

`NormalizationContract` drží kontrakt zápisu mena a lexikálneho skóre, na ktorom stojí overená strana.
"""
import random
import unittest
from itertools import combinations

from .matcher import canon_name, canonical_tokens, lexical_pair_score, normalize, similarity


class NameTests(unittest.TestCase):
    def same(self, a, b):
        self.assertGreaterEqual(similarity(a, b, True), 0.9, f"{a!r} ~ {b!r}: {normalize(a, True)!r} / {normalize(b, True)!r}")

    def differ(self, a, b):
        self.assertLess(similarity(a, b, True), 0.9, f"{a!r} !~ {b!r}: {normalize(a, True)!r} / {normalize(b, True)!r}")

    def test_age_national_teams(self):
        self.same("Island 21", "Island U21")
        self.same("Nemecko 19", "Germany U19")
        self.same("Sev. Macedónsko 21", "Severné Macedónsko U21")
        self.differ("Island 21", "Island")
        self.differ("Island 21", "Island U19")
        self.assertEqual(normalize("Hannover 96", True), normalize("Hannover 96", True))
        self.differ("Paderborn 21", "Paderborn U21")          # klub: číslo za menom sa nemení

    def test_reserves(self):
        self.same("Boca Juniors rez.", "Boca Juniors rezervný tím")
        self.same("Boca Juniors rez.", "Boca Juniors Reserves")
        self.differ("Boca Juniors rez.", "Boca Juniors")

    def test_aliases(self):
        self.same("HV71", "HV 71")
        self.same("Pobr. Slonoviny", "Pobrežie Slonoviny")
        self.same("ZSC Lions", "Zürich")


    def test_audit_pairs(self):
        self.same("Puerto Rico", "Portoriko")
        self.same("Dominica", "Dominika")
        self.same("Bermuda", "Bermudy")
        self.same("St Lucia", "Svatá Lucie")
        self.same("Comoros", "Komory")
        self.same("Congo", "Kongo")
        self.same("Central African Republic", "Stredoafr.rep.")
        self.same("Calvo Sotelo", "Puertollano")
        self.same("Olimpo B Blanca", "Club Olimpo")
        self.same("Kimberley Mar del Plata", "Kimberley de Mar Del Plata")
        self.same("Kolos Kovalivka II", "FC Kolos Kovalivka 2")
        self.same("EC KAC II", "Klagenfurt II")
        self.same("EC Die Adler Kitzbühel", "Kitzbühel")
        self.differ("Kolos Kovalivka II", "Kolos Kovalivka")
        self.differ("Dominica", "Dominican Republic")


VERIFIED_THRESHOLD = 95                    # rovnaká hranica ako overená strana v match_store.py:1695

SPELLING_VARIANTS = (
    # (kanonický zápis, variant): veľkosť písmen, medzery, interpunkcia, diakritika
    ("Arsenal FC", "ARSENAL FC"),
    ("Arsenal FC", "  Arsenal   FC  "),
    ("Arsenal FC", "Arsenal FC."),
    ("Arsenal FC", "Arsenal\tFC"),
    ("FC Chelsea", "fc  chelsea "),
    ("Atletico Madrid", "Atlético Madrid"),
    ("FC Kodaň", "FC Kodan"),
    ("Česko", "Cesko"),
    ("Pobrežie Slonoviny", "Pobrezie Slonoviny"),
    ("Island U21", "ISLAND u21"),
    ("KooKoo", "kookoo"),
    ("Boca Juniors rez.", "Boca  Juniors rez."),
)

IDEMPOTENT_NAMES = (
    "Arsenal FC", "FC Chelsea", "Atletico Madrid", "Atl. Madrid", "FC Kodaň", "FC København", "Česko",
    "Czechia", "Pobrežie Slonoviny", "Island U21", "Kolos Kovalivka II", "Boca Juniors rez.", "KooKoo",
    "JYP", "ZSC Lions", "HIK", "B93 Copenhagen", "Leotar Trebinje", "Man City", "Real Madrid ž.",
)

WORD_ORDER = (("Arsenal FC", "FC Arsenal"), ("Man City", "City Man"), ("Real Madrid", "Madrid Real"))

EQUIVALENT = (
    ("Arsenal FC", "Arsenal"), ("FC Chelsea", "Chelsea"), ("Atletico Madrid", "Atl. Madrid"),
    ("Česko", "Czechia"), ("Rakúsko", "Austria"), ("Kuvajt", "Kuwait"),
)

DISTINCT_NAMES = (
    # vzájomne rôzne tímy: žiadna dvojica nesmie dosiahnuť prah overenej strany
    "Arsenal", "Chelsea", "Tottenham", "Liverpool", "Everton", "Manchester City", "Manchester United",
    "Real Madrid", "Real Sociedad", "Barcelona", "Barcelona B", "Dinamo Zagreb", "Dynamo Kyiv",
    "Japonsko", "Japonsko 1", "Japonsko 2", "Island", "Island U21", "Kolos Kovalivka",
    "Kolos Kovalivka II",
)

ADVERSARIAL = (
    # (a, b, kind): rival, rezerva, vek, ženy, štát vs klub, iniciály, dvojica vs jednotlivec
    ("Manchester City", "Manchester United", "team"),
    ("Barcelona", "Barcelona B", "team"),
    ("Real Madrid", "Real Sociedad", "team"),
    ("Dinamo Zagreb", "Dynamo Kyiv", "team"),
    ("Japonsko 1", "Japonsko 2", "team"),
    ("Japonsko 2", "Japonsko", "team"),
    ("Arsenal", "Arsenal Women", "team"),
    ("FC Kodaň", "FC Kodaň II", "team"),
    ("Kolos Kovalivka II", "Kolos Kovalivka", "team"),
    ("Chelsea (Hurricane)", "Chelsea (Holis)", "team"),
    ("K. Novak", "M. Novak", "person"),
    ("Krawietz K./Puetz T.", "Krawietz K.", "pair"),
)


class NormalizationContract(unittest.TestCase):
    """Kontrakt normalizácie a lexikálneho skóre, na ktorom stojí overená strana (prah 95).

    Zápis mena (písmená, medzery, interpunkcia, diakritika) nesmie zmeniť kanonickú podobu
    ani tokeny, normalizácia je idempotentná a nezávislá od poradia slov. `lexical_pair_score`
    je zrkadlové a neekvivalentné mená musia zostať pod prahom. Fixný seed 20261230 overuje,
    že poradie vyhodnotenia (obsah cache) výsledok nemení.
    """

    def test_normalize_spelling_variants_identical(self):
        for a, b in SPELLING_VARIANTS:
            for v2 in (True, False):
                with self.subTest(a=a, b=b, v2=v2):
                    self.assertEqual(normalize(a, v2), normalize(b, v2))

    def test_normalize_idempotent(self):
        for name in IDEMPOTENT_NAMES:
            for v2 in (True, False):
                once = normalize(name, v2)
                with self.subTest(name=name, v2=v2):
                    self.assertTrue(once, f"prázdna normalizácia {name!r}")
                    self.assertEqual(normalize(once, v2), once)

    def test_normalize_ignores_word_order(self):
        for a, b in WORD_ORDER:
            for v2 in (True, False):
                with self.subTest(a=a, b=b, v2=v2):
                    self.assertEqual(normalize(a, v2), normalize(b, v2))

    def test_canon_name_and_tokens_hold_spelling(self):
        for a, b in SPELLING_VARIANTS:
            with self.subTest(a=a, b=b):
                self.assertEqual(canon_name(a), canon_name(b))
                self.assertEqual(canonical_tokens(a), canonical_tokens(b))

    def test_lexical_pair_score_is_mirrored_and_exact(self):
        for a, b in EQUIVALENT:
            with self.subTest(a=a, b=b):
                score = lexical_pair_score(a, b)
                self.assertEqual(score, lexical_pair_score(b, a))
                self.assertGreaterEqual(score[0], VERIFIED_THRESHOLD, f"{a!r} ~ {b!r} = {score}")
                self.assertTrue(score[1])
        for name in ("Arsenal FC", "FC Kodaň", "Boca Juniors rez."):
            with self.subTest(name=name):
                self.assertEqual(lexical_pair_score(name, name), (100, True, False))

    def test_lexical_pair_score_rejects_non_equivalent_names(self):
        for a, b, kind in ADVERSARIAL:
            with self.subTest(a=a, b=b, kind=kind):
                self.assertEqual(lexical_pair_score(a, b, kind=kind), (0, False, False))
                self.assertEqual(lexical_pair_score(a, b, kind=kind), lexical_pair_score(b, a, kind=kind))

    def test_pairwise_distinct_names_stay_below_threshold(self):
        pairs = sorted(combinations(sorted(DISTINCT_NAMES), 2))
        matrix = {pair: lexical_pair_score(*pair) for pair in pairs}
        for (a, b), (score, _full, _near) in matrix.items():
            with self.subTest(a=a, b=b):
                self.assertLess(score, VERIFIED_THRESHOLD, f"{a!r} vs {b!r} = {score}")
        shuffled = list(pairs)
        random.Random(20261230).shuffle(shuffled)
        self.assertEqual({pair: lexical_pair_score(*pair) for pair in shuffled}, matrix)


if __name__ == "__main__":
    unittest.main()
