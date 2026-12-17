"""Vekové reprezentácie sa nesmú spojiť so seniormi (13. 11. 2026, Belgicko U19 – Kazachstan U19)."""
import unittest
from datetime import datetime, timedelta, timezone

from surebet import identity, matcher as m
from surebet.match_store import EvidenceRecord, EvidenceSnapshot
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


class VerifiedAgeMarkers(unittest.TestCase):
    """Syntetické hlavičky, žiadne produkčné aliasy. Aj kotva môže mať zlú kategóriu."""

    home, away = "GKS Katowice", "ZAKSA Kędzierzyn-Koźle"
    start = T.replace(tzinfo=timezone.utc)

    def grouped(self, left=None, right=None, bindings=()):
        def fixture(book, extra):
            data = dict(home=self.home, away=self.away, league="Polska", sport="volleyball",
                        start=self.start, start_real=True, refs={"sportradar": "9999"})
            data.update(extra or {})
            return Event(id=f"{book}:fixture", identity_source=(book, "prematch"), **data)

        evidence = EvidenceSnapshot(1000, True, tuple(bindings), frozenset())
        sources = [[fixture("FortunaSK", left)], [fixture("Tipos", right)]]
        result = m.resolve_verified(sources, evidence=evidence, anchor_bridge=False)
        return [e for e in result.confirmed if len(e.members) > 1]

    def test_league_age_distinguishes_seniors_and_recovers_equivalent_spellings(self):
        for marker in ("(U21)", "[U‑21]", "U 21", "Under 21", "Sub-21", "do 21"):
            with self.subTest(marker=marker):
                right = dict(league=f"Polska {marker}")
                self.assertFalse(self.grouped(right=right))
                self.assertFalse(self.grouped(dict(league="Polska U19"), right))
                self.assertEqual(len(self.grouped(dict(league="Polska U21"), right)), 1)

    def test_no_first_age_wins(self):
        single = dict(league="Polska U19")
        self.assertEqual(len(self.grouped(single, dict(league="Polska [U‑19]"))), 1)
        for marker in ("U19/U21", "U19-21", "U19–21", "U19/21", "Under 19 – 21",
                       "U19−21", "U19 to 21", "U19 až 21", "U19-25", "U19/25"):
            mixed = dict(league=f"Polska {marker}")
            self.assertFalse(self.grouped(single, mixed), marker)
            self.assertFalse(self.grouped(mixed, mixed), marker)
            self.assertFalse(self.grouped(mixed), marker)
            team = dict(away=f"{self.away} {marker}")
            self.assertFalse(self.grouped(team, team), marker)
        conflict = dict(league="Polska U19", away=self.away + " U21")
        self.assertFalse(self.grouped(conflict, conflict))

    def test_non_age_numbers(self):
        for label in ("Ligue 2", "Hannover 96", "SKU21", "U210", "Under 21.5", "U21,5", "2021", "do 18:00"):
            _, home, away = identity.participant_class(self.home, self.away, "volleyball", label)
            self.assertEqual((home.age, away.age), (identity.UNKNOWN, identity.UNKNOWN), label)

    def test_youth_leagues_with_season_round_date_or_time_not_false_dropped(self):
        for league, expected in (
            ("England U21 25/26", "Polska U21"),
            ("UEFA U19 24/25", "Polska U19"),
            ("Euro U21 (25/26)", "Polska U21"),
            ("Polska U21 - 15. kolo", "Polska U21"),
            ("Czech Republic U19, 12. kolo", "Polska U19"),
            ("Polska U21 25.11.", "Polska U21"),
            ("Liga U21 18:00", "Polska U21"),
        ):
            with self.subTest(league=league):
                self.assertEqual(len(self.grouped(dict(league=league), dict(league=league))), 1)
                self.assertEqual(len(self.grouped(dict(league=expected), dict(league=league))), 1)
                self.assertFalse(self.grouped(right=dict(league=league)))
        # "do 18:00" is a clock time, not U18, so senior fixture stays intact.
        self.assertEqual(len(self.grouped(dict(league="Polska"), dict(league="Polska do 18:00"))), 1)

    def test_scoped_alias_cannot_override_class_or_missing_corroboration(self):
        def binding(book, name):
            return EvidenceRecord("participant", book, "prematch", "volleyball", identity.exact_name(name),
                                  "test:club", 1.0, "synthetic", "test", 800, None, None, True)

        full = binding("FortunaSK", self.away)
        for alias in ("Kedzierzyn Kozle", "ZAKSA"):
            right = dict(away=alias)
            pair = (full, binding("Tipos", alias))
            self.assertFalse(self.grouped(right=right))
            self.assertFalse(self.grouped(right=right, bindings=(full,)))
            self.assertFalse(self.grouped(right=dict(right, refs={}), bindings=pair))
            self.assertEqual(len(self.grouped(right=right, bindings=pair)), 1)
        for variant in ("U19", "U21", "Women", "W", "B", "II", "Reserves"):
            alias = f"{self.away} {variant}"
            pair = (full, binding("Tipos", alias))
            self.assertFalse(self.grouped(right=dict(away=alias), bindings=pair), variant)

    def test_orientation_sport_time_and_city(self):
        swapped, = self.grouped(right=dict(home=self.away, away=self.home))
        self.assertEqual(set(swapped.orient.values()), {"same", "swapped"})
        self.assertFalse(self.grouped(right=dict(sport="esports")))
        self.assertFalse(self.grouped(right=dict(start=self.start + timedelta(seconds=1))))
        self.assertFalse(self.grouped(right=dict(start=self.start + timedelta(days=1))))
        self.assertFalse(self.grouped(dict(home="Manchester United", sport="soccer"),
                                      dict(home="Manchester City", sport="soccer")))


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


if __name__ == "__main__":
    unittest.main()
