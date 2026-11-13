"""Vekové reprezentácie sa nesmú spojiť so seniormi (13. 11. 2026, Belgicko U19 – Kazachstan U19)."""
import unittest
from datetime import datetime, timedelta

from surebet import matcher as m
from surebet.models import Event

T = datetime(2026, 11, 13, 16, 0)


def ev(h, a, dt=0):
    return Event(id="x", sport="soccer", league="", home=h, away=a, start=T + timedelta(minutes=dt))


def rel(a, b, v2, dt=0):
    return m.same_event(ev(*a), ev(*b, dt), 0.8, timedelta(minutes=5), v2)


class AgeTeams(unittest.TestCase):
    def test_never_with_seniors(self):
        for v2 in (True, False):
            for youth in (("Belgicko 19", "Kazachstan 19"), ("Belgicko do 19", "Kazachstan do 19"),
                          ("Belgium U-19", "Kazakhstan U-19"), ("Belgium (U19)", "Kazakhstan (U19)"),
                          ("Belgicko mladež", "Kazachstan mladež"), ("Belgium U19", "Kazakhstan U19")):
                for dt in (0, 285):
                    self.assertIsNone(rel(youth, ("Belgium", "Kazakhstan"), v2, dt), (v2, youth, dt))

    def test_same_team_different_spellings(self):
        for v2 in (True, False):
            self.assertEqual(rel(("Belgicko 19", "Kazachstan 19"), ("Belgium U19", "Kazakhstan U19"), v2), "same")
            self.assertEqual(rel(("Belgicko do 19", "Kazachstan do 19"), ("Belgium U-19", "Kazakhstan U-19"), v2), "same")
            self.assertEqual(rel(("Island 21", "Nemecko 21"), ("Iceland U21", "Germany U21"), v2), "same")

    def test_clubs_with_numbers_unchanged(self):
        for v2 in (True, False):
            self.assertEqual(rel(("Hannover 96", "Paderborn 07"), ("Hannover", "Paderborn 07"), v2), "same")

    def test_other_age_group(self):
        for v2 in (True, False):
            self.assertIsNone(rel(("Belgium U19", "Kazakhstan U19"), ("Belgium U21", "Kazakhstan U21"), v2))


if __name__ == "__main__":
    unittest.main()


class OtherMarkers(unittest.TestCase):
    def test_team_variants_not_merged_with_main_team(self):
        for v2 in (True, False):
            for suffix in ("rezerva", "juniorka", "mládež", "Jr", "Amateure", "Reserve"):
                self.assertIsNone(rel((f"Sparta Praha {suffix}", f"Slavia Praha {suffix}"), ("Sparta Praha", "Slavia Praha"), v2), (v2, suffix))
        self.assertIsNone(rel(("Real Madrid Castilla", "Barcelona Atletic"), ("Real Madrid", "Barcelona Atletic"), True))

    def test_german_women_not_merged_in_v1(self):
        self.assertIsNone(rel(("Bayern Frauen", "Dortmund Frauen"), ("Bayern", "Dortmund"), False))

    def test_same_variant_different_spelling_merges(self):
        for v2 in (True, False):
            self.assertEqual(rel(("Sparta Praha rezerva", "Slavia Praha rezerva"), ("Sparta Praha Reserves", "Slavia Praha Reserves"), v2), "same")
            self.assertEqual(rel(("Bayern Frauen", "Dortmund Frauen"), ("Bayern Women", "Dortmund Women"), v2), "same")
