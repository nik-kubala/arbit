"""Offline test: diagnostika pokrytia Bet365 (kde je, kde je sám, kde chýba)."""
import unittest
from datetime import datetime, timedelta, timezone

from .main import _coverage
from .models import Event, Quote

NOW = datetime(2026, 11, 11, 22, 0, tzinfo=timezone.utc)


def ev(i, sport, hours, books, home='A', away='B'):
    e = Event(f'e{i}', sport, 'Liga', f'{home}{i}', f'{away}{i}', NOW + timedelta(hours=hours))
    for b in books:
        e.add_quote('h2h', 'home', Quote(b, 2.0, None, NOW.timestamp()))
    return e


class CoverageTests(unittest.TestCase):
    def test_counts_and_samples(self):
        events = [ev(1, 'soccer', 1, ['Bet365', 'NikeSK', 'TipsportCZ']),      # spárovaný
                  ev(2, 'soccer', 2, ['Bet365']),                              # Bet365 sám
                  ev(3, 'soccer', 5, ['NikeSK', 'FortunaSK']),                 # chýba, majú ho dvaja
                  ev(4, 'soccer', 30, ['TipsportCZ']),                         # chýba, vzdialený
                  ev(5, 'tennis', 1, ['Bet365', 'TipsportCZ']),
                  ev(6, 'tennis', 1, [])]                                      # bez kurzov sa nepočíta
        out = _coverage(events, now=NOW.timestamp())
        s = out['soccer']
        self.assertEqual((s['events'], s['with'], s['only'], s['missing'], s['missing_2plus']), (4, 1, 1, 2, 1))
        self.assertEqual(s['missing_by_hours'], {'3–12 h': 1, 'nad 24 h': 1})
        self.assertEqual(s['by_book']['NikeSK'], {'events': 2, 'with': 1})
        self.assertEqual(s['by_book']['TipsportCZ'], {'events': 2, 'with': 1})
        self.assertEqual(len(s['only_samples']), 1)
        self.assertIn('A2 – B2', s['only_samples'][0])
        self.assertIn('[FortunaSK, NikeSK]', s['missing_samples'][0])
        self.assertEqual((out['tennis']['events'], out['tennis']['with']), (1, 1))
        self.assertNotIn('_only', s)


class PairAuditTests(unittest.TestCase):
    def test_finds_likely_same_match(self):
        from .main import _pair_audit
        a = Event('a', 'icehockey', 'AHL', 'Colorado Eagles', 'Abbotsford Canucks', NOW + timedelta(hours=3))
        a.add_quote('h2h', 'home', Quote('Bet365', 2.0, None, NOW.timestamp()))
        b = Event('b', 'icehockey', 'AHL', 'Abbotsford', 'Colorado Eagles', NOW + timedelta(hours=3))
        b.add_quote('h2h', 'home', Quote('NikeSK', 2.0, None, NOW.timestamp()))
        far = Event('c', 'icehockey', 'AHL', 'Abbotsford', 'Colorado Eagles', NOW + timedelta(hours=9))     # iný čas
        far.add_quote('h2h', 'home', Quote('NikeSK', 2.0, None, NOW.timestamp()))
        lone = Event('d', 'icehockey', 'Liga X', 'Úplne Iný', 'Tím Bez Páru', NOW + timedelta(hours=3))
        lone.add_quote('h2h', 'home', Quote('Bet365', 2.0, None, NOW.timestamp()))
        out = _pair_audit([a, b, far, lone])['icehockey']
        self.assertEqual((out['alone'], out['candidates']), (2, 1))
        self.assertIn('Colorado Eagles – Abbotsford Canucks', out['rows'][0][1])
        self.assertIn('[NikeSK]', out['rows'][0][2])
        self.assertEqual(out['leagues'], {'AHL': 1, 'Liga X': 1})


if __name__ == '__main__':
    unittest.main()
