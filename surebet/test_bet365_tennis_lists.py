"""Offline testy: tenisové zoznamy Bet365 z Chrome (víťaz zápasu). Údaje podľa živej stránky 10. 11. 2026 21:15."""
import json
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from . import bet365_chrome as bc
from .arbitrage import find_surebets
from .bet365_crawl import plan
from .matcher import merge_sources
from .models import Event, Quote
from .providers import extension as ext

TZ = ZoneInfo('Europe/Bratislava')
T101 = 'https://www.365365104.com/#/AC/B13/C1/D1002/E21183510/F1/G83/'      # stránka turnaja (M15 Antalya)
NOW = datetime(2026, 11, 10, 21, 15, tzinfo=TZ).timestamp()


def row(home, away, label, prices, g=8, league='M15 Kuala Lumpur - 1. kolo', seen=NOW - 3):
    return dict(g=g, league=league, home=home, away=away, date_label='', time_label=label,
                outcomes=dict(home=prices[0], away=prices[1]), observed_at=seen)


def data(rows, lid='T21183510'):
    return dict(schema='bet365-list-v1', sport='tennis', list=lid, rows=rows)


class TennisListTests(unittest.TestCase):
    def test_addresses(self):
        self.assertEqual(bc.list_parts(T101), ('T21183510', ''))
        self.assertEqual(bc.list_fragment('T21183510'), '/AC/B13/C1/D1002/E21183510/F1/G83/')
        self.assertIsNone(bc.list_id('https://www.365365104.com/#/AC/B13/C1/D1002/G83/J101/Q1/F%5E24/'), 'prehľad okruhu sa nepoužíva')
        self.assertEqual(ext.book_of(T101), 'bet365')
        self.assertIsNone(bc.route_id(T101))
        self.assertIsNone(bc.tennis_route(T101), 'zoznam nie je detail zápasu')
        self.assertIsNone(bc.list_id(T101.replace('G83', 'G84')), 'iný trh ako víťaz zápasu')

    def test_validate_two_way_only(self):
        rows = [row('Yua Taka', 'Grigoriy Lomakin', '02:00', (1.61, 2.2)), row('A', 'B', '03:00', (1.0, 2.0)),
                dict(row('C', 'D', '03:00', (1.5, 2.5)), outcomes={'home': 1.5, 'draw': 3.0, 'away': 2.5})]
        out = bc.validate_list(data(rows), T101, NOW)
        self.assertEqual(out['sport'], 'tennis')
        self.assertEqual([(r['home'], r['outcomes']) for r in out['rows']], [('Yua Taka', {'home': 1.61, 'away': 2.2})])
        self.assertIsNone(bc.validate_list(dict(data(rows), sport='soccer'), T101, NOW), 'futbalový zoznam na tenisovej adrese')

    def test_events_and_real_price_surebet(self):
        """Taka Yua – Lomakin: PulseScore tvrdil 1.7273, stránka 1.61 -> tip sa počíta zo skutočného kurzu."""
        now = time.time()
        t1 = datetime.fromtimestamp(now + 5 * 3600, TZ).replace(second=0, microsecond=0)      # o 5 h (iba hodina na stránke)
        t2 = datetime.fromtimestamp(now + 20 * 3600, TZ).replace(second=0, microsecond=0)     # o 20 h = zajtra, skorší čas dňa
        with tempfile.TemporaryDirectory() as d, patch.object(ext, 'ROOT', Path(d)):
            ext._PARSED.clear()
            rows = [row('Yua Taka', 'Grigoriy Lomakin', t1.strftime('%H:%M'), (1.61, 2.2), seen=now - 3),
                    row('Alec Deckers', 'Brandon Carpico', t2.strftime('%H:%M'), (1.3, 3.4), g=1, league='M25 Columbus - 1. kolo', seen=now - 3)]
            self.assertTrue(ext.save_capture({'url': T101, 'captured_at': now - 2, 'data': data(rows)}))
            evs = bc.list_events(now)
            by = {e.home: e for e in evs}
            self.assertEqual(by['Yua Taka'].sport, 'tennis')
            self.assertEqual(by['Yua Taka'].start.timestamp(), t1.timestamp())
            self.assertEqual(by['Alec Deckers'].start.timestamp(), t2.timestamp())
            self.assertEqual(set(by['Yua Taka'].markets['h2h']), {'home', 'away'})
            # PulseScore: iné poradie mena, starý kurz bez času; Niké proti
            start = by['Yua Taka'].start
            ps = Event('ps:1', 'tennis', 'ITF muži Kuala Lumpur', 'Taka Yua', 'Lomakin G.', start)
            link = 'https://www.365365104.com/#/AC/B13/C21183347/D8/E204329590/F8/I0/'
            ps.add_quote('h2h', 'home', Quote('Bet365', 1.7273, link, None, origin='pulsescore'))
            ps.add_quote('h2h', 'away', Quote('Bet365', 2.0, link, None, origin='pulsescore'))
            nike = Event('nike:1', 'tennis', 'ITF', 'Taka Yua', 'Lomakin Grigoriy', start)
            nike.add_quote('h2h', 'home', Quote('NikeSK', 1.4, None, now - 5))
            nike.add_quote('h2h', 'away', Quote('NikeSK', 2.89, None, now - 5))
            merged = merge_sources([[ps], [nike], evs])
            ev = next(e for e in merged if 'Taka' in e.home + e.away and any(q.bookmaker == 'NikeSK' for o in e.markets['h2h'].values() for q in o))
            self.assertEqual(len([q for q in ev.markets['h2h']['home'] if q.bookmaker == 'Bet365']), 2, 'zoznam sa spojil so zápasom z PulseScore')
            bc.prefer_lists(merged, now)
            b365 = sorted(q.price for qs in ev.markets['h2h'].values() for q in qs if q.bookmaker == 'Bet365')
            self.assertEqual(b365, [1.61, 2.2], 'ostáva len kurz zo stránky')
            sbs = [s for s in find_surebets([ev], 100, 1, 50) if any(l.bookmaker == 'Bet365' for l in s.legs)]
            self.assertEqual(len(sbs), 1)
            self.assertEqual(next(l.price for l in sbs[0].legs if l.bookmaker == 'Bet365'), 1.61)
            self.assertTrue(3 < sbs[0].profit_pct < 4.5, sbs[0].profit_pct)     # nie 7 % ako so starým kurzom

    def test_plan_passes_tennis_lists(self):
        p = plan([], NOW, True, lists=['J99', 'T101', 'T12', 'X1', 'T1/../2'])
        self.assertEqual(p['lists'], ['J99', 'T101', 'T12'])

    def test_tennis_comps_from_pulsescore_links(self):
        """Turnaje pre automat: z odkazov PulseScore, najbližší zápas prvý, bez live a bez zápasov mimo 24 h."""
        now = time.time()
        def ev(i, comp, hours, sport='tennis', live=False):
            e = Event(f'e{i}', sport, 'ITF', f'A{i}', f'B{i}', datetime.fromtimestamp(now + hours * 3600, TZ))
            e.live = live
            e.add_quote('h2h', 'home', Quote('Bet365', 1.5, f'https://www.365365104.com/#/AC/B13/C{comp}/D8/E{1000 + i}/F8/I0/', None))
            return e
        evs = [ev(1, 300, 9), ev(2, 100, 5), ev(3, 100, 2), ev(4, 200, 3), ev(5, 400, 30), ev(6, 500, 1, live=True),
               ev(7, 600, 1, sport='soccer')]
        self.assertEqual(bc.tennis_comps(evs, now, 12), ['T100', 'T200', 'T300'])
        self.assertEqual(bc.tennis_comps(evs, now, 2), ['T100', 'T200'])
        self.assertEqual(bc.tennis_comps(evs, now, 0), [])


if __name__ == '__main__':
    unittest.main()
