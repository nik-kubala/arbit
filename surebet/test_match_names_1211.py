"""Offline test: zápisy mien z merania pokrytia 12. 11. 2026 (Niké „Island 21“, rezervy, HV71, Pobr. Slonoviny)."""
import unittest

from .matcher import normalize, similarity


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


if __name__ == "__main__":
    unittest.main()
