"""Góly len domácich / len hostí (home_totals_X / away_totals_X): kľúče, prehodenie strán, Niké a PulseScore parser."""
import unittest
from datetime import datetime, timedelta, timezone

from surebet import arbitrage, markets
from surebet.models import Event, Quote
from surebet.providers import extension as ext
from surebet.providers.fortuna_pulsescore import parse_ps_sk, _team_total_sel


class Keys(unittest.TestCase):
    def test_swap_and_required(self):
        self.assertEqual(markets.swapped_key("home_totals_1.5"), "away_totals_1.5")
        self.assertEqual(markets.swapped_key("away_totals_0.5"), "home_totals_0.5")
        self.assertEqual(markets.swapped_key("rt_ah_-1.5"), "rt_ah_+1.5")
        self.assertEqual(arbitrage.required_outcomes("home_totals_1.5", {}), ("over", "under"))
        self.assertEqual(markets.split_prefix("home_totals_1.5"), ("home_", "totals_1.5"))


class Nike(unittest.TestCase):
    def test_parse(self):
        def bet(bid, mid, header, sels):
            return {"betId": bid, "marketId": mid, "sportEventId": "1", "header": header,
                    "selectionGrid": [[{"type": "selection", "enabled": True, "locked": False, "name": n, "odds": o} for n, o in sels]]}
        cap = {"ts": 1000.0, "data": {
            "sportEvents": [{"sportEventId": "1", "sportId": "1", "participants": ["A", "B"], "expiration": "2030-01-01T20:00:00+01:00"}],
            "markets": [{"marketId": "623", "name": "Počet gólov dom."}, {"marketId": "624", "name": "Počet gólov hos."}],
            "bets": [bet("a", "623", "x", [("menej ako 1.5", 2.2), ("viac ako 1.5", 1.65)]),
                     bet("b", "624", "y", [("menej ako 0.5", 3.1), ("viac ako 0.5", 1.3)])]}}
        evs = ext.parse_nike([cap])
        self.assertEqual(len(evs), 1)
        mk = evs[0].markets
        self.assertEqual(mk["home_totals_1.5"]["over"][0].price, 1.65)
        self.assertEqual(mk["away_totals_0.5"]["under"][0].price, 3.1)


class PulseScore(unittest.TestCase):
    def raw(self, canon, sels, line=None):
        start = (datetime.now(timezone.utc) + timedelta(hours=5)).isoformat()
        m = {"canonicalMarket": canon, "period": "FULL_TIME", "isActive": True, "suspended": False, "selections": sels}
        if line is not None:
            m["line"] = line
        return {"home": "A", "away": "B", "startTime": start, "live": False, "eventId": "9", "markets": [m]}

    def test_selection_normalizer(self):
        self.assertEqual(_team_total_sel({"canonicalOutcome": "OVER", "line": 1.5, "odds": 2}, {})["line"], 1.5)
        self.assertEqual(_team_total_sel({"name": "+ 1.5", "odds": 2}, {})["canonicalOutcome"], "OVER")
        self.assertEqual(_team_total_sel({"name": "- 1.5", "odds": 2}, {})["line"], "1.5")
        self.assertIsNone(_team_total_sel({"odds": 2}, {}))

    def test_parse_home_away(self):
        sels = [{"canonicalOutcome": "OVER", "line": 1.5, "odds": 1.9, "isActive": True},
                {"canonicalOutcome": "UNDER", "line": 1.5, "odds": 1.9, "isActive": True}]
        for canon, key in (("HOME_OVER_UNDER", "home_totals_1.5"), ("AWAY_OVER_UNDER", "away_totals_1.5")):
            ev = parse_ps_sk(self.raw(canon, sels), "soccer", "FortunaSK", "ps", lambda r: "l")
            self.assertIsNotNone(ev, canon)
            self.assertIn(key, ev.markets, canon)
            self.assertNotIn("totals_1.5", ev.markets)

    def test_integer_line_dropped(self):
        sels = [{"canonicalOutcome": "OVER", "line": 2.0, "odds": 1.9}, {"canonicalOutcome": "UNDER", "line": 2.0, "odds": 1.9}]
        ev = parse_ps_sk(self.raw("HOME_OVER_UNDER", sels), "soccer", "FortunaSK", "ps", lambda r: "l")
        self.assertFalse(ev and ev.markets)


if __name__ == "__main__":
    unittest.main()
