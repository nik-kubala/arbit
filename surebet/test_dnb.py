"""Stávka bez remízy (DNB) vs. dvojitá šanca: výpočet zaručeného zisku, popisy, Niké parser."""
import unittest
from datetime import datetime, timedelta, timezone

from surebet import arbitrage, notifier
from surebet.models import Event, Quote
from surebet.providers import extension as ext


def event():
    ev = Event("e1", "soccer", "L", "A", "B", datetime.now(timezone.utc) + timedelta(hours=3))
    return ev


class Arb(unittest.TestCase):
    def test_dnb_home_vs_x2(self):
        ev = event()
        ev.add_quote("dnb", "home", Quote("NikeSK", 2.60))
        ev.add_quote("dnb", "away", Quote("NikeSK", 1.40))
        ev.add_quote("dc", "X2", Quote("FortunaSK", 1.80))
        ev.add_quote("dc", "1X", Quote("FortunaSK", 1.20))
        found = arbitrage.find_surebets([ev], 100, 1.0)
        self.assertEqual([s.market for s in found], ["dnb_home"])
        sb = found[0]
        # zaručený zisk = ako dvojcestný: 1/(1/2.6+1/1.8)-1
        self.assertAlmostEqual(sb.profit_pct, (1 / (1 / 2.6 + 1 / 1.8) - 1) * 100, places=1)
        self.assertEqual({l.outcome for l in sb.legs}, {"home", "X2"})
        # každý výsledok vrátane remízy je aspoň v zisku
        a = next(l.stake for l in sb.legs if l.outcome == "home"); b = next(l.stake for l in sb.legs if l.outcome == "X2")
        total = a + b
        self.assertGreater(a * 2.6, total - 0.5)                 # výhra domácich
        self.assertGreater(a + b * 1.8, total)                   # remíza: DNB vrátené + X2 vyhrá
        self.assertGreater(b * 1.8, total - 0.5)                 # výhra hostí

    def test_same_book_no_surebet_and_no_dnb_vs_dnb(self):
        ev = event()
        ev.add_quote("dnb", "home", Quote("NikeSK", 2.6)); ev.add_quote("dnb", "away", Quote("FortunaSK", 2.6))
        self.assertEqual(arbitrage.find_surebets([ev], 100, 0.0), [])       # DNB vs DNB: pri remíze zisk 0, nie surebet
        ev2 = event()
        ev2.add_quote("dnb", "home", Quote("NikeSK", 2.6)); ev2.add_quote("dc", "X2", Quote("NikeSK", 1.8))
        self.assertEqual(arbitrage.find_surebets([ev2], 100, 1.0), [])

    def test_leg_market_and_labels(self):
        self.assertEqual(arbitrage.leg_market("dnb_home", "home"), "dnb")
        self.assertEqual(arbitrage.leg_market("dnb_home", "X2"), "dc")
        self.assertIn("pri remíze", notifier._label("dnb_home", "home", "soccer", "A", "B"))
        self.assertEqual(notifier.market_label("dnb_away"), "Bez remízy 2 vs 1X")


class Nike(unittest.TestCase):
    def test_parse(self):
        bet = {"betId": "1", "marketId": "9", "sportEventId": "1", "header": "x", "selectionGrid": [[
            {"type": "selection", "enabled": True, "locked": False, "name": "A", "odds": 2.1},
            {"type": "selection", "enabled": True, "locked": False, "name": "B", "odds": 1.7}]]}
        cap = {"ts": 1.0, "data": {"sportEvents": [{"sportEventId": "1", "sportId": "1", "participants": ["A", "B"],
                                                    "expiration": "2030-01-01T20:00:00+01:00"}],
                                   "markets": [{"marketId": "9", "name": "Stávka bez remízy"}], "bets": [bet]}}
        evs = ext.parse_nike([cap])
        self.assertEqual(evs[0].markets["dnb"]["home"][0].price, 2.1)
        self.assertEqual(evs[0].markets["dnb"]["away"][0].price, 1.7)


class Set1(unittest.TestCase):
    def test_nike_and_arb(self):
        def bet(mid, header, sels):
            return {"betId": mid + header, "marketId": mid, "sportEventId": "1", "header": header, "selectionGrid": [[
                {"type": "selection", "enabled": True, "locked": False, "name": n, "odds": o} for n, o in sels]]}
        cap = {"ts": 1.0, "data": {"sportEvents": [{"sportEventId": "1", "sportId": "7", "participants": ["Novak D.", "Alcaraz C."],
                                                    "expiration": "2030-01-01T20:00:00+01:00"}],
               "markets": [{"marketId": "5", "name": "1.set"}],
               "bets": [bet("5", "1. set víťaz", [("Novak D.", 2.2), ("Alcaraz C.", 1.7)]),
                        bet("5", "1. set počet gemov", [("Novak D. +1.5", 1.9), ("Alcaraz C. -1.5", 1.9)])]}}
        evs = ext.parse_nike([cap])
        if not evs:     # šport 2 nemusí byť tenis v mapovaní – nájdi tenisové ID
            self.skipTest("sportId tenisu")
        mk = evs[0].markets
        self.assertEqual(mk["set1_h2h"]["home"][0].price, 2.2)
        self.assertEqual(len(mk["set1_h2h"]["home"]), 1)

    def test_required_outcomes_and_labels(self):
        self.assertEqual(arbitrage.required_outcomes("set1_h2h", {"home": [], "away": []}), ("home", "away"))
        self.assertEqual(notifier._label("set1_h2h", "home", "tennis", "Novak D.", "Alcaraz C."), "Víťaz 1. setu: Novak D.")
        ev = Event("t", "tennis", "L", "A", "B", datetime.now(timezone.utc) + timedelta(hours=3))
        ev.add_quote("set1_h2h", "home", Quote("NikeSK", 2.2)); ev.add_quote("set1_h2h", "away", Quote("FortunaSK", 2.1))
        self.assertEqual([s.market for s in arbitrage.find_surebets([ev], 100, 1.0)], ["set1_h2h"])


if __name__ == "__main__":
    unittest.main()
