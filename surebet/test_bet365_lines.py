"""Offline testy: zoznamy Bet365 z Chrome pre hokej a volejbal (stránka súťaže „Stávky na zápas“). Údaje podľa živej stránky 11. 11. 2026."""
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from . import bet365_chrome as bc
from .providers import extension as ext

TZ = ZoneInfo('Europe/Bratislava')
NHL = 'https://www.365365104.com/#/AC/B17/C20836572/D48/E972/F10/'
VOL = 'https://www.365365104.com/#/AC/B91/C21181679/D48/E910000/F4/'
NOW = datetime(2026, 11, 11, 22, 0, tzinfo=TZ).timestamp()


def row(home, away, label, outcomes, key=None, date='Štv 12 nov', seen=NOW - 3):
    r = dict(g=0, league='NHL', home=home, away=away, date_label=date, time_label=label, outcomes=outcomes, observed_at=seen)
    if key:
        r['key'] = key
    return r


def data(rows, lid='H20836572', sport='icehockey'):
    return dict(schema='bet365-list-v1', sport=sport, list=lid, rows=rows)


class LinesListTests(unittest.TestCase):
    def test_addresses(self):
        self.assertEqual(bc.list_parts(NHL), ('H20836572', '972-10'))
        self.assertEqual(bc.list_parts(VOL, True), ('V21181679', '910000-4', 'h2h'))
        self.assertEqual(bc.list_fragment('H20836572', '972-10'), '/AC/B17/C20836572/D48/E972/F10/')
        self.assertEqual(bc.list_fragment('V21181679', '910000-4'), '/AC/B91/C21181679/D48/E910000/F4/')
        self.assertEqual(ext.book_of(NHL), 'bet365')
        self.assertIsNone(bc.route_id(NHL))
        self.assertIsNone(bc.tennis_route(VOL), 'zoznam nie je detail zápasu')
        self.assertIsNone(bc.list_id(NHL.replace('B17', 'B18')), 'iný šport')
        with self.assertRaises(ValueError):
            bc.list_fragment('H20836572', '')

    def test_validate_hockey_winner_and_totals(self):
        rows = [row('TB Lightning', 'BUF Sabres', '01:00', dict(home=1.74, away=2.04)),
                row('TB Lightning', 'BUF Sabres', '01:00', dict(over=1.82, under=1.91), key='totals_6.5'),
                row('A', 'B', '02:00', dict(home=1.5, draw=4.0, away=5.0)),                       # 3 výsledky sem nepatria
                row('A', 'B', '02:00', dict(over=1.8, under=1.9), key='totals_6.0'),              # len čiary na .5
                row('A', 'B', '02:00', dict(home=1.8, away=1.9), key='ah_-1.5'),                  # hendikep sa neprijíma
                row('C', 'D', '02:00', dict(home=1.0, away=2.0))]                                 # neplatná cena
        out = bc.validate_list(data(rows), NHL, NOW)
        self.assertEqual(out['sport'], 'icehockey')
        self.assertEqual([(r['home'], r.get('key', 'h2h'), r['outcomes']) for r in out['rows']],
                         [('TB Lightning', 'h2h', {'home': 1.74, 'away': 2.04}), ('TB Lightning', 'totals_6.5', {'over': 1.82, 'under': 1.91})])
        self.assertIsNone(bc.validate_list(dict(data(rows), sport='soccer'), NHL, NOW), 'futbalový zoznam na hokejovej adrese')

    def test_hockey_regular_time_tab(self):
        """Záložka „3 možnosti“: vlastná adresa, trh regtime, kľúč h2h_regtime (1/X/2 v riadnom čase)."""
        reg = 'https://www.365365104.com/#/AC/B17/C20836572/D48/E170008/F20/N0/'
        self.assertEqual(bc.list_parts(reg, True), ('H20836572', '170008-20', 'regtime'))
        self.assertEqual(bc.list_parts(NHL + 'N0/', True), ('H20836572', '972-10', 'h2h'))
        self.assertEqual(bc.list_fragment('H20836572', '170008-20', 'regtime'), '/AC/B17/C20836572/D48/E170008/F20/')
        rows = [row('TB Lightning', 'BUF Sabres', '01:00', dict(home=2.15, draw=4.2, away=2.7), key='h2h_regtime'),
                row('A', 'B', '02:00', dict(home=1.7, away=2.0)),                                  # víťaz s predĺžením sem nepatrí
                row('A', 'B', '02:00', dict(over=1.8, under=1.9), key='totals_5.5'),               # ani góly
                row('C', 'D', '02:00', dict(home=2.0, away=3.0), key='h2h_regtime')]               # bez remízy
        d = dict(data(rows), market='regtime')
        out = bc.validate_list(d, reg, NOW)
        self.assertEqual([(r['home'], r['key'], r['outcomes']) for r in out['rows']],
                         [('TB Lightning', 'h2h_regtime', {'home': 2.15, 'draw': 4.2, 'away': 2.7})])
        self.assertEqual(out['market'], 'regtime')
        self.assertIsNone(bc.validate_list(data(rows), reg, NOW), 'bez označenia trhu')
        self.assertIsNone(bc.validate_list(d, NHL, NOW), 'riadny čas na adrese hlavnej stránky')
        vol = 'https://www.365365104.com/#/AC/B91/C21181679/D48/E170008/F20/'
        self.assertEqual(bc.list_parts(vol, True)[2], 'h2h', 'volejbal riadny čas nemá')
        # obe stránky tej istej súťaže sa uložia zvlášť a dajú jeden zápas s oboma trhmi
        now = time.time()
        t1 = datetime.fromtimestamp(now + 5 * 3600, TZ).replace(second=0, microsecond=0)
        months = ('jan', 'feb', 'mar', 'apr', 'máj', 'jún', 'júl', 'aug', 'sep', 'okt', 'nov', 'dec')
        date = f'Štv {t1.day} {months[t1.month - 1]}'
        with tempfile.TemporaryDirectory() as tmp, patch.object(ext, 'ROOT', Path(tmp)):
            ext._PARSED.clear()
            main_rows = [row('TB Lightning', 'BUF Sabres', t1.strftime('%H:%M'), dict(home=1.74, away=2.04), date=date, seen=now - 3)]
            reg_rows = [row('TB Lightning', 'BUF Sabres', t1.strftime('%H:%M'), dict(home=2.15, draw=4.2, away=2.7), key='h2h_regtime', date=date, seen=now - 3)]
            self.assertTrue(ext.save_capture({'url': NHL, 'captured_at': now - 2, 'data': data(main_rows)}))
            self.assertTrue(ext.save_capture({'url': reg, 'captured_at': now - 2, 'data': dict(data(reg_rows), market='regtime')}))
            self.assertEqual(len(list((Path(tmp) / 'bet365').glob('*.json'))), 2)
            evs = bc.list_events(now)
            self.assertEqual(len(evs), 1)
            self.assertEqual(set(evs[0].markets), {'h2h', 'h2h_regtime'})
            self.assertEqual(set(evs[0].markets['h2h_regtime']), {'home', 'draw', 'away'})

    def test_validate_volleyball_winner_only(self):
        rows = [row('Ljubljana Volley', 'Orion Doetinchem', '20:00', dict(home=1.12, away=5.5)),
                row('Ljubljana Volley', 'Orion Doetinchem', '20:00', dict(over=1.83, under=1.83), key='totals_9.5')]
        out = bc.validate_list(data(rows, 'V21181679', 'volleyball'), VOL, NOW)
        self.assertEqual(out['sport'], 'volleyball')
        self.assertEqual(len(out['rows']), 1, 'volejbal: len víťaz zápasu')
        self.assertIsNone(bc.validate_list(data(rows, 'V21181679', 'icehockey'), VOL, NOW))

    def test_events_from_saved_capture(self):
        now = time.time()
        t1 = datetime.fromtimestamp(now + 5 * 3600, TZ).replace(second=0, microsecond=0)
        months = ('jan', 'feb', 'mar', 'apr', 'máj', 'jún', 'júl', 'aug', 'sep', 'okt', 'nov', 'dec')
        date = f'Štv {t1.day} {months[t1.month - 1]}'
        with tempfile.TemporaryDirectory() as d, patch.object(ext, 'ROOT', Path(d)):
            ext._PARSED.clear()
            rows = [row('TB Lightning', 'BUF Sabres', t1.strftime('%H:%M'), dict(home=1.74, away=2.04), date=date, seen=now - 3),
                    row('TB Lightning', 'BUF Sabres', t1.strftime('%H:%M'), dict(over=1.82, under=1.91), key='totals_6.5', date=date, seen=now - 3)]
            self.assertTrue(ext.save_capture({'url': NHL, 'captured_at': now - 2, 'data': data(rows)}))
            vrows = [row('Ljubljana Volley', 'Orion Doetinchem', t1.strftime('%H:%M'), dict(home=1.12, away=5.5), date=date, seen=now - 3)]
            self.assertTrue(ext.save_capture({'url': VOL, 'captured_at': now - 2, 'data': data(vrows, 'V21181679', 'volleyball')}))
            by = {e.home: e for e in bc.list_events(now)}
            ev = by['TB Lightning']
            self.assertEqual(ev.sport, 'icehockey')
            self.assertEqual(ev.start.timestamp(), t1.timestamp())
            self.assertEqual(set(ev.markets), {'h2h', 'totals_6.5'})
            self.assertEqual(set(ev.markets['h2h']), {'home', 'away'})
            q = ev.markets['totals_6.5']['over'][0]
            self.assertEqual((q.bookmaker, q.price, q.origin), ('Bet365', 1.82, 'chrome'))
            self.assertIn('/AC/B17/C20836572/D48/E972/F10/', q.link or '')
            self.assertEqual(by['Ljubljana Volley'].sport, 'volleyball')
            self.assertEqual(set(by['Ljubljana Volley'].markets), {'h2h'})


if __name__ == '__main__':
    unittest.main()
