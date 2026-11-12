"""Offline test: dvojice z pair_audit / near_misses 12. 11. 2026 večer – Bet365 ostal sám, hoci zápas mali aj ostatní.
Mená (aliasy) a futbal s rozdielnym uvedeným začiatkom (do 3 h len pri takmer presných menách)."""
import unittest
from datetime import datetime, timedelta, timezone

from .matcher import merge_sources, same_event
from .models import Event

T0 = datetime(2026, 11, 13, 12, 0, tzinfo=timezone.utc)
TOL = timedelta(minutes=15)


def ev(home, away, minutes=0, sport="soccer", eid="x"):
    return Event(eid, sport, "", home, away, T0 + timedelta(minutes=minutes))


class PairTests(unittest.TestCase):
    def same(self, a, b, minutes=0, sport="soccer"):
        self.assertIn(same_event(ev(*a, sport=sport), ev(*b, minutes=minutes, sport=sport), 0.8, TOL, True), ("same", "swapped"),
                      f"{a} ~ {b} (+{minutes} min)")

    def differ(self, a, b, minutes=0, sport="soccer"):
        self.assertIsNone(same_event(ev(*a, sport=sport), ev(*b, minutes=minutes, sport=sport), 0.8, TOL, True), f"{a} !~ {b} (+{minutes} min)")

    def test_aliases(self):
        self.same(("HIK", "B93 Copenhagen"), ("Hellerup", "B 93"))
        self.same(("United Arab Emirates", "Honduras"), ("S.A.E.", "Honduras"), 60)
        self.same(("CS Lotus Baile Felix", "Transilvania Sport Academy"), ("Lotus Baile Felix", "Transilvania Acad."))
        # backtest 12. 11.: Fortuna + Tipos sa spájali už predtým a musia ostať spojené
        self.same(("Lotus Baile Felix", "Transilvania Acad."), ("CS Lotus Baile Felix", "ACS Academica Transilvania Tg-Mures"))
        self.same(("CS Lotus Baile Felix", "Transilvania Sport Academy"), ("CS Lotus Baile Felix", "ACS Academica Transilvania Tg-Mures"))
        self.same(("CS Urban Titu", "CSM Flacara Moreni"), ("Electrosid Titu", "Flacara Moreni"))
        self.same(("US St Philbert de Grandlieu", "La Roche"), ("Saint-Philbert", "La Roche sur Yon"))
        self.same(("KooKoo", "JYP"), ("KooKoo", "Jyväskylä"), sport="icehockey")

    def test_soccer_different_start(self):
        self.same(("Kuwait", "Syria"), ("Kuvajt", "Sýria"), 150)
        self.same(("ARO Muscelul Campulung", "CSO Teleajenul Valeni de Munte"), ("ARO Muscelul Campulung", "Valenii de Munte"), 120)
        self.same(("Acs Axi Arena", "Dinamo Bukurešť II"), ("Axi Adunatii Copaceni", "Dinamo Bucuresti 2"), 120)
        self.same(("ACS Aro Muscelul C-Lung Muscel", "Cso Teleajenul Valeni de Munte"), ("ARO Muscelul Campulung", "Valenii de Munte"))

    def test_far_start_needs_exact_names(self):
        self.differ(("Kuwait", "Syria"), ("Kuvajt", "Sýria"), 200)                    # nad 3 h už nie
        self.differ(("Leotar", "Sutjeska"), ("Leotar Trebinje", "Sutjeska"), 120)       # doplnené meno stačí len do 65 min
        self.same(("Leotar", "Sutjeska"), ("Leotar Trebinje", "Sutjeska"), 30)
        self.differ(("Kuwait", "Syria"), ("Kuvajt U23", "Sýria U23"), 150)             # iný tím (marker)
        self.differ(("Slovan", "Trnava"), ("Slovan", "Trenčín"), 120)
        self.differ(("KooKoo", "JYP"), ("KooKoo", "Jyväskylä"), 120, sport="icehockey")   # hokej ostáva na 65 min

    def test_merge_joins_far_start(self):
        a, b = ev("Kuwait", "Syria", eid="a"), ev("Kuvajt", "Sýria", 150, eid="b")
        self.assertEqual(len(merge_sources([[a], [b]], v2=True)), 1)


if __name__ == "__main__":
    unittest.main()
