"""Offline testy: Bet365 zoznamy zápasov z Chrome (1/X/2) a samostatný režim detailu. Žiadna sieť."""
import json
import tempfile
import time
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from . import bet365_chrome as bc
from . import config
from .bet365_crawl import plan
from .matcher import merge_sources
from .models import Event, Quote
from .providers import extension as ext

TZ = ZoneInfo('Europe/Bratislava')
J17 = 'https://www.365365104.com/#/AC/B1/C1/D1002/G40/J17/Q1/F%5E2002/'
LIGA = 'https://www.365365104.com/#/AC/B1/C1/D1002/E114288831/G40/'
DETAIL = json.loads((Path(__file__).parent / 'fixtures/bet365-dom-football.json').read_text())
TUE = datetime(2026, 11, 10, 17, 30, tzinfo=TZ).timestamp()      # utorok 17:30


def row(home='ASV 13 Vienna', away='Hellas Kagran', label='Ut 18:45', seen=TUE - 5, date='', g=0, prices=(2.55, 4.5, 2.0)):
    return dict(g=g, league='Austria Amateur Cup', home=home, away=away, date_label=date, time_label=label,
                outcomes=dict(zip(('home', 'draw', 'away'), prices)), observed_at=seen)


def data(rows, lid='J17'):
    return dict(schema='bet365-list-v1', sport='soccer', list=lid, rows=rows)


def local(ts):
    return datetime.fromtimestamp(ts.timestamp(), TZ).strftime('%Y-%m-%d %H:%M')


class ListTests(unittest.TestCase):
    def test_addresses(self):
        self.assertEqual(bc.list_parts(J17), ('J17', '2002'))
        self.assertEqual(bc.list_id(J17.replace('%5E', '^').replace('J17/', 'J17/I1/')), 'J17')
        self.assertEqual(bc.list_parts(LIGA), ('E114288831', ''))
        for bad in (J17.replace('365365104.com', 'evil.test'), J17.replace('https', 'http'), J17.replace('G40', 'G999'),
                    DETAIL['url'], None, 'x'):
            self.assertIsNone(bc.list_id(bad), bad)
        # číslo ligy v adrese zoznamu sa nesmie pomýliť s ID zápasu (automat by išiel na nezmyselný detail)
        self.assertIsNone(bc.route_id(LIGA))
        self.assertEqual(bc.route_id(DETAIL['url']), DETAIL['data']['event_id'])
        self.assertEqual(ext.book_of(J17), 'bet365')
        self.assertEqual(bc.list_fragment('J17', '2002'), '/AC/B1/C1/D1002/G40/J17/Q1/F^2002/')

    def test_other_markets_from_same_list(self):
        # 11. 11. 2026: kód G v adrese = trh (981 góly, 10150 obidva skórujú, 10114 dvojitá šanca)
        G = lambda g: J17.replace('G40', 'G' + g)
        self.assertEqual(bc.list_parts(G('981'), True), ('J17', '2002', 'totals'))
        self.assertEqual((bc.list_market(J17), bc.list_market(G('10150')), bc.list_market(LIGA.replace('G40', 'G10114'))), ('h2h', 'btts', 'dc'))
        self.assertEqual(bc.list_fragment('J17', '2002', 'dc'), '/AC/B1/C1/D1002/G10114/J17/Q1/F^2002/')
        mrow = lambda key, out: dict(row(), key=key, outcomes=out)
        tot = dict(data([mrow('totals_2.5', dict(over=1.5, under=2.5)), mrow('totals_2.25', dict(over=1.5, under=2.5)),
                         mrow('btts', dict(yes=1.5, no=2.5)), dict(row(), key='totals_2.5')]), market='totals')
        out = bc.validate_list(tot, G('981'), TUE)
        self.assertEqual([(r['key'], r['outcomes']) for r in out['rows']], [('totals_2.5', dict(over=1.5, under=2.5))])
        self.assertIsNone(bc.validate_list(tot, J17, TUE), 'trh v dátach musí sedieť s adresou')
        self.assertIsNone(bc.validate_list(data([row()]), G('981'), TUE))
        dc = dict(data([mrow('dc', {'1X': 1.9, 'X2': 1.25, '12': 1.22})]), market='dc')
        self.assertEqual(bc.validate_list(dc, G('10114'), TUE)['rows'][0]['outcomes'], {'1X': 1.9, 'X2': 1.25, '12': 1.22})
        now = time.time()
        start = datetime.fromtimestamp(now, TZ).replace(second=0, microsecond=0) + timedelta(days=1)
        months = ('jan', 'feb', 'mar', 'apr', 'máj', 'jún', 'júl', 'aug', 'sep', 'okt', 'nov', 'dec')
        lab = dict(label=f'{start:%H:%M}', date=f'Xx {start.day} {months[start.month - 1]}', seen=now - 2)
        with tempfile.TemporaryDirectory() as tmp, patch.object(ext, 'ROOT', Path(tmp)), patch.dict(ext._PARSED, clear=True), \
                patch.dict(ext._LATEST_CAPTURE, clear=True):
            self.assertTrue(ext.save_capture(dict(url=J17, captured_at=now - 2, data=data([row(**lab)]))))
            self.assertTrue(ext.save_capture(dict(url=G('981'), captured_at=now - 2, data=dict(
                data([dict(row(**lab), key='totals_2.5', outcomes=dict(over=1.5, under=2.5))]), market='totals'))))
            self.assertTrue(ext.save_capture(dict(url=G('10114'), captured_at=now - 2, data=dict(
                data([dict(row(**lab), key='dc', outcomes={'1X': 1.9, 'X2': 1.25, '12': 1.22})]), market='dc'))))
            self.assertEqual(len(list((Path(tmp) / 'bet365').glob('*.json'))), 3, 'každý trh zoznamu má vlastný súbor')
            events = bc.list_events(now)
            self.assertEqual(len(events), 1)
            self.assertEqual(set(events[0].markets), {'h2h', 'totals_2.5', 'dc'})
            self.assertEqual(events[0].markets['dc']['X2'][0].price, 1.25)
            self.assertIn('/G10114/', events[0].markets['dc']['X2'][0].link)

    def test_validate_keeps_only_whitelisted_rows(self):
        rows = [row(), row(home='A', away='A'), row(label="67'"), row(prices=(1, 2, 3)), row(prices=(2, float('nan'), 3)),
                row(seen=TUE + 60), row(seen=TUE - 2000), dict(row(), secret='x', home='B', away='C'), 'x',
                dict(row(), outcomes={'home': 2, 'away': 2})]
        out = bc.validate_list(data(rows), J17, TUE)
        self.assertEqual([(r['home'], r['away']) for r in out['rows']], [('ASV 13 Vienna', 'Hellas Kagran'), ('B', 'C')])
        self.assertNotIn('secret', out['rows'][1])
        self.assertIsNone(bc.validate_list(data([row()], 'J1'), J17, TUE), 'iný zoznam ako v adrese')
        self.assertIsNone(bc.validate_list(dict(data([row()]), schema='bet365-dom-v1'), J17, TUE))
        self.assertIsNone(bc.validate_list(data([row()] * 401), J17, TUE))

    def test_start_times_from_labels(self):
        rows = [row(label='Ut 18:45'), row(label='Str 15:00'), row(label='Po 20:00'), row(label='Tue 21:00'),
                row(label='19:00', date='Ut 10 nov'), row(label='19:00', date='So 14 nov'), row(label='20:00', date='3 jan'),
                row(label='Xy 20:00'), row(label='20:00', date='10 xyz')]
        got = [s and local(s) for s in bc.list_starts(rows, TUE)]
        self.assertEqual(got, ['2026-11-10 18:45', '2026-11-11 15:00', '2026-11-16 20:00', '2026-11-10 21:00',
                               '2026-11-10 19:00', '2026-11-14 19:00', '2027-01-03 20:00', None, None])
        # iba hodiny: v rámci ligy idú za sebou; skok späť = ďalší deň; čas pred zachytením = zajtra
        rows = [row(label='20:00', g=1), row(label='15:00', g=1), row(label='17:00', g=1), row(label='13:00', g=2),
                row(label='18:45', g=3)]
        got = [local(s) for s in bc.list_starts(rows, TUE)]
        self.assertEqual(got, ['2026-11-10 20:00', '2026-11-11 15:00', '2026-11-11 17:00', '2026-11-11 13:00', '2026-11-10 18:45'])

    def test_ingest_to_events_and_pairing(self):
        now = time.time()
        start = datetime.fromtimestamp(now, TZ).replace(second=0, microsecond=0) + timedelta(days=1)
        months = ('jan', 'feb', 'mar', 'apr', 'máj', 'jún', 'júl', 'aug', 'sep', 'okt', 'nov', 'dec')
        label = dict(label=f'{start:%H:%M}', date=f'Xx {start.day} {months[start.month - 1]}')
        with tempfile.TemporaryDirectory() as tmp, patch.object(ext, 'ROOT', Path(tmp)), patch.dict(ext._PARSED, clear=True), \
                patch.dict(ext._LATEST_CAPTURE, clear=True):
            item = dict(url=LIGA.replace('/#', '/?x=1#'), captured_at=now - 3, body={'never': 'stored'},
                        data=data([row(seen=now - 3, **label), row(home='Stará', away='Cena', seen=now - 1900, **label)], 'E114288831'))
            self.assertTrue(ext.save_capture(deepcopy(item)))
            self.assertFalse(ext.save_capture(dict(item, data=data([], 'E114288831'))), 'prázdny zoznam neprepíše dobrý')
            self.assertFalse(ext.save_capture(dict(item, url=LIGA.replace('G40', 'G981'))))
            stored = json.loads(next((Path(tmp) / 'bet365').glob('*.json')).read_text())
            self.assertIsNone(stored['body'])
            self.assertEqual(stored['url'], LIGA)
            # tá istá stránka v inom zápise adresy = ten istý súbor
            j = dict(url=J17.replace('%5E', '^').replace('J17/', 'J17/I1/'), captured_at=now - 2, data=data([row(seen=now - 2, **label)]))
            self.assertTrue(ext.save_capture(deepcopy(j)))
            self.assertTrue(ext.save_capture(dict(deepcopy(j), url=J17, captured_at=now - 1)))
            self.assertEqual(len(list((Path(tmp) / 'bet365').glob('*.json'))), 2)
            events = bc.list_events(now)
            self.assertEqual(len(events), 1, 'rovnaký zápas z dvoch zoznamov raz; 1900 s starý kurz sa nepoužije (vzdialený zápas: platnosť 600 s)')
            ev = events[0]
            self.assertEqual((ev.home, ev.away, ev.sport), ('ASV 13 Vienna', 'Hellas Kagran', 'soccer'))
            self.assertEqual(ev.start, start.astimezone(timezone.utc))
            q = ev.markets['h2h']['draw'][0]
            self.assertEqual((q.bookmaker, q.price, q.origin, q.where, q.ref), ('Bet365', 4.5, 'chrome', bc.LIST_WHERE, None))
            self.assertIsNone(bc.route_id(q.link), 'odkaz na zoznam nie je ID zápasu')
            self.assertIn('D1002', q.link)
            # párovanie s inou stávkovkou podľa mien a času
            other = Event('f1', 'soccer', 'Rakúsko', 'ASV 13 Wien', 'Hellas Kagran', ev.start)
            other.add_quote('h2h', 'home', Quote('FortunaSK', 2.4))
            merged = merge_sources([[other], events])
            self.assertEqual(len(merged), 1)
            self.assertEqual({q.bookmaker for q in merged[0].markets['h2h']['home']}, {'FortunaSK', 'Bet365'})
            # starý detailový overlay zoznam ignoruje a nepadne
            bc.apply(merged, now=now)
            self.assertEqual(bc.stats()['lists']['events'], 1)

    def _event(self, ps_age, list_age, now=TUE):
        e = Event('x', 'soccer', 'L', 'A', 'B', datetime.fromtimestamp(now + 3600, timezone.utc))
        for side in ('home', 'draw', 'away'):
            if ps_age is not None:
                e.add_quote('h2h', side, Quote('Bet365', 3.0, DETAIL['url'], now - ps_age, ref='1'))
            if list_age is not None:
                e.add_quote('h2h', side, Quote('Bet365', 2.5, J17, now - list_age, origin='chrome', where=bc.LIST_WHERE))
            e.add_quote('h2h', side, Quote('NikeSK', 2.9))
        return e

    def _b365(self, e):
        return sorted({(q.price, q.where) for rows in e.markets['h2h'].values() for q in rows if q.bookmaker == 'Bet365'})

    def test_one_bet365_source_per_market(self):
        fresh_ps, stale_ps, older_list, only_list = self._event(30, 10), self._event(600, 10), self._event(600, 900), self._event(None, 10)
        bc.prefer_lists([fresh_ps, stale_ps, older_list, only_list], TUE)
        self.assertEqual(self._b365(fresh_ps), [(3.0, None)], 'čerstvý PulseScore má prednosť aj pred novším zoznamom')
        self.assertEqual(self._b365(stale_ps), [(2.5, bc.LIST_WHERE)], 'starý PS nahradí novší zoznam – nie vyššia cena')
        self.assertEqual(self._b365(older_list), [(3.0, None)], 'zoznam starší ako PS sa nepoužije')
        self.assertEqual(self._b365(only_list), [(2.5, bc.LIST_WHERE)])
        for e in (fresh_ps, stale_ps, older_list, only_list):
            self.assertEqual(len(e.markets['h2h']['home']), 2)
            self.assertEqual(sum(q.bookmaker == 'NikeSK' for q in e.markets['h2h']['home']), 1, 'iné stávkovky nedotknuté')

    def test_plan_lists_only_safe_ids(self):
        p = plan([], TUE, True, lists=['J99', 'J1', 'J1', 'E114288831', 'J1/../x', 'https://evil.test', 'Q5', ''], list_period=2002, list_sec=180)
        self.assertEqual(p['lists'], ['J99', 'J1', 'E114288831'])
        self.assertEqual((p['list_period'], p['list_sec']), (2002, 180.0))
        self.assertNotIn('lists', plan([], TUE, False, lists=['J99']))
        self.assertNotIn('lists', plan([], TUE, True))
        # zápas iba so zoznamovým kurzom nemá ID -> nie je cieľ detailu
        self.assertEqual(plan([self._event(None, 10)], TUE, True)['targets'], [])

    def test_detail_standalone_without_pulsescore(self):
        d = DETAIL['data']
        now = d['markets'][0]['observed_at'] + 10
        start = datetime(2026, 11, 9, 16, tzinfo=timezone.utc)      # = „9 nov 17:00“
        cap = dict(url=DETAIL['url'], ts=now - 5, data=deepcopy(d))

        def run(ev, standalone=True):
            with patch.object(ext, '_load', return_value=[cap]), patch.object(config, 'BET365_CHROME_STANDALONE', standalone):
                bc.apply([ev], now=now)
            return ev

        def fresh(home=d['home'], away=d['away'], when=start):
            e = Event('n1', 'soccer', 'Georgia', home, away, when)
            e.add_quote('h2h', 'home', Quote('NikeSK', 1.5))
            return e
        # zápas je v budúcnosti voči „now“ testu
        future = datetime.fromtimestamp(now + 3600, timezone.utc)
        label = bc._date_label(future)
        cap['data']['date_label'] = label
        e = run(fresh(when=future))
        got = {k: {o: [q.price for q in rows if q.bookmaker == 'Bet365'] for o, rows in outs.items()} for k, outs in e.markets.items()}
        self.assertEqual(got['h2h']['home'], [1.45])
        self.assertEqual(got['totals_2.5'], {'over': [1.7], 'under': [2.1]})
        q = next(q for q in e.markets['totals_2.5']['over'] if q.bookmaker == 'Bet365')
        self.assertEqual((q.origin, q.where), ('chrome', bc.DETAIL_WHERE))
        self.assertEqual(bc.route_id(q.link), d['event_id'], 'odkaz nesie ID -> zápas sa dá ďalej obnovovať')
        self.assertEqual(sum(q.bookmaker == 'NikeSK' for q in e.markets['h2h']['home']), 1)
        for bad in (run(fresh(when=future), standalone=False), run(fresh(home='Iný tím', when=future)),
                    run(fresh(home=d['away'], away=d['home'], when=future)), run(fresh(when=future + timedelta(minutes=30)))):
            self.assertFalse(any(q.bookmaker == 'Bet365' for outs in bad.markets.values() for rows in outs.values() for q in rows))


if __name__ == '__main__':
    unittest.main()
