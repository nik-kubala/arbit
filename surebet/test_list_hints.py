"""Offline test: nápoveď zoznamov Bet365 pre nezávislý zberač (koľko zápasov zoznamu má aj iná stávkovka)."""
import unittest
from datetime import datetime, timedelta, timezone

from .bet365_chrome import LIST_WHERE
from .bet365_crawl import list_hints, plan
from .models import Event, Quote

NOW = datetime(2026, 11, 12, 12, 0, tzinfo=timezone.utc)
T = 'https://www.365365104.com/?affiliate=x#/AC/B13/C1/D1002/E21183510/F1/G83/'
H = 'https://www.365365104.com/#/AC/B17/C20836572/D48/E972/F10/'


def ev(i, sport, link, others=(), hours=5):
    e = Event(f'e{i}', sport, 'L', f'A{i}', f'B{i}', NOW + timedelta(hours=hours))
    e.add_quote('h2h', 'home', Quote('Bet365', 2.0, link, NOW.timestamp(), origin='chrome', where=LIST_WHERE))
    for b in others:
        e.add_quote('h2h', 'away', Quote(b, 2.1, None, NOW.timestamp()))
    return e


class ListHintTests(unittest.TestCase):
    def test_counts_per_list(self):
        events = [ev(1, 'tennis', T, ['NikeSK']), ev(2, 'tennis', T, ['NikeSK', 'TipsportCZ']), ev(3, 'tennis', T),
                  ev(4, 'icehockey', H), ev(5, 'icehockey', H, ['NikeSK'], hours=-1)]       # už začatý sa nepočíta
        hot = lambda e: 0 if e.id == 'e2' else -20
        out = list_hints(events, NOW.timestamp(), hot)
        self.assertEqual(out['T21183510'], {'paired': 2, 'hot': 1, 'alone': 1})
        self.assertEqual(out['H20836572'], {'paired': 0, 'hot': 0, 'alone': 1})
        boom = lambda e: 1 / 0
        self.assertEqual(list_hints(events, NOW.timestamp(), boom)['T21183510']['hot'], 0, 'chyba výpočtu blízkosti plán nezhodí')

    def test_plan_carries_hints(self):
        p = plan([ev(1, 'tennis', T, ['NikeSK'])], NOW.timestamp(), True)
        self.assertEqual(p['list_hints'], {'T21183510': {'paired': 1, 'hot': 0, 'alone': 0}})
        self.assertNotIn('list_hints', plan([], NOW.timestamp(), False))


if __name__ == '__main__':
    unittest.main()
