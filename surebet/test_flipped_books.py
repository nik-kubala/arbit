"""Offline test: poistka proti prehodeným tímom u jednej stávkovky (12. 11. 2026: hokej ženy Japonsko – Rakúsko,
Tipsport mal favorita na opačnej strane než Fortuna a Bet365 -> falošný surebet 36 %)."""
import unittest
from datetime import datetime, timezone

from .arbitrage import find_surebets, flipped_books
from .models import Event, Quote


def event(sport, market, books):
    e = Event("x", sport, "", "Japonsko", "Rakúsko", datetime(2026, 11, 13, 10, 0, tzinfo=timezone.utc))
    for book, prices in books.items():
        for outcome, price in prices.items():
            e.add_quote(market, outcome, Quote(book, price))
    return e


class FlippedBooks(unittest.TestCase):
    def test_minority_book_is_dropped(self):
        e = event("icehockey", "h2h_regtime", {"FortunaSK": {"home": 1.6, "draw": 4.3, "away": 4.2},
                                               "Bet365": {"home": 1.62, "draw": 4.25, "away": 4.1},
                                               "TipsportCZ": {"home": 3.89, "draw": 4.2, "away": 1.7}})
        self.assertEqual(flipped_books(e), {"TipsportCZ"})
        self.assertEqual(find_surebets([e], 100, 1, 100), [])        # bez poistky: home 3.89 / draw 4.3 / away 4.2 = 36 %

    def test_tie_drops_both(self):
        e = event("tennis", "h2h", {"NikeSK": {"home": 1.3, "away": 3.4}, "DOXXbet": {"home": 3.3, "away": 1.31}})
        self.assertEqual(flipped_books(e), {"NikeSK", "DOXXbet"})
        self.assertEqual(find_surebets([e], 100, 1, 100), [])

    def test_real_surebet_stays(self):
        e = event("tennis", "h2h", {"NikeSK": {"home": 1.5, "away": 2.6}, "DOXXbet": {"home": 1.42, "away": 3.4}})
        self.assertEqual(flipped_books(e), set())
        found = find_surebets([e], 100, 1, 100)
        self.assertEqual(len(found), 1)
        self.assertEqual({leg.bookmaker for leg in found[0].legs}, {"NikeSK", "DOXXbet"})

    def test_even_match_is_not_flagged(self):
        # vyrovnaný zápas: stávkovky sa môžu líšiť v tom, kto je mierny favorit
        e = event("soccer", "h2h", {"NikeSK": {"home": 2.5, "draw": 3.2, "away": 2.9}, "FortunaSK": {"home": 2.9, "draw": 3.2, "away": 2.5}})
        self.assertEqual(flipped_books(e), set())

    def test_flipped_book_is_dropped_in_other_markets_too(self):
        e = event("icehockey", "h2h_regtime", {"FortunaSK": {"home": 1.6, "draw": 4.3, "away": 4.2},
                                               "Bet365": {"home": 1.62, "draw": 4.25, "away": 4.1},
                                               "TipsportCZ": {"home": 3.89, "draw": 4.2, "away": 1.7}})
        e.add_quote("h2h", "home", Quote("FortunaSK", 1.35)); e.add_quote("h2h", "away", Quote("FortunaSK", 2.8))
        e.add_quote("dc", "1X", Quote("TipsportCZ", 1.92)); e.add_quote("dc", "X2", Quote("TipsportCZ", 1.2))
        self.assertEqual(find_surebets([e], 100, 1, 100), [])        # bez poistky: „2 s predĺž. vs 1X“ = 13 %


if __name__ == "__main__":
    unittest.main()
