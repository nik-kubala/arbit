import unittest
from datetime import datetime, timedelta
from dataclasses import replace
from surebet.models import Event, Quote
from surebet.arbitrage import find_surebets
from surebet import main


class ExtrasPriceTest(unittest.TestCase):
    def test_backup_uses_verified_price(self):
        ev = Event("1", "volleyball", "L", "A", "B", datetime.now() + timedelta(hours=5))
        ev.add_quote("h2h", "home", Quote("Tipsport", 2.84))
        ev.add_quote("h2h", "away", Quote("Bet365", 1.80))
        ev.add_quote("h2h", "home", Quote("Chance", 2.81))
        sb = find_surebets([ev], 100, 0, 1000, None, 1)[0]
        legs = [replace(l, price=1.66) if l.bookmaker == "Bet365" else l for l in sb.legs]
        v = replace(sb, legs=legs)
        out = main._with_leg_prices(v)
        q = [q for q in out.event.markets["h2h"]["away"] if q.bookmaker == "Bet365"][0]
        self.assertEqual(q.price, 1.66)
        orig = [q for q in ev.markets["h2h"]["away"] if q.bookmaker == "Bet365"][0]
        self.assertEqual(orig.price, 1.80)           # pôvodný zápas sa nemení


if __name__ == "__main__":
    unittest.main()
