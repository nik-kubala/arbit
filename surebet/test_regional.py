"""Regionálne trhy: stávkovky trhu sa porovnávajú len medzi sebou a do hlavného skenu nejdú."""
import importlib
import os
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock


def _event(prices):
    from surebet.models import Event, Quote
    ev = Event(id="e1", sport="soccer", league="Serie A", home="Roma", away="Lazio",
               start=datetime.now(timezone.utc) + timedelta(hours=5))
    for book, (h, d, a) in prices.items():
        for o, p in (("home", h), ("draw", d), ("away", a)):
            ev.add_quote("h2h", o, Quote(book, p, None, time.time()))
    return ev


class RegionalTest(unittest.TestCase):
    def setUp(self):
        env = {"MARKETS": "it,eu", "MARKET_IT_BOOKS": "sisal,eurobet-it", "MARKET_IT_CHAT_ID": "1",
               "MARKET_EU_BOOKS": "tipsport,bwin", "MARKET_SEND": "1", "TELEGRAM_TOKEN": "t"}
        self.p = mock.patch.dict(os.environ, env)
        self.p.start()
        import surebet.config as config
        self.config = importlib.reload(config)
        import surebet.regional as regional
        self.regional = importlib.reload(regional)
        self.regional.TIPS_FILE = self.regional.Path(os.devnull)

    def tearDown(self):
        self.p.stop()
        importlib.reload(self.config)

    def test_config(self):
        c = self.config
        self.assertEqual(c.MARKET_FETCH, ["bwin", "eurobet-it", "sisal"])
        self.assertEqual(self.regional.market_names("eu"), {"TipsportCZ", "Bwin"})   # tipsport = existujúci zdroj

    def test_main_scan_without_market_books(self):
        ev = _event({"Sisal": (3.2, 3.4, 2.4), "TipsportCZ": (2.1, 3.3, 3.5)})
        out = self.regional.strip_market_only([ev])
        books = {q.bookmaker for o in out[0].markets["h2h"].values() for q in o}
        self.assertEqual(books, {"TipsportCZ"})
        self.assertEqual(len(ev.markets["h2h"]["home"]), 2)                    # pôvodný zápas nezmenený

    def test_only_within_market(self):
        # surebet existuje len medzi sisal (IT) a bwin (EU) -> žiadny trh ho nesmie poslať
        # (všade rovnaký favorit – poistka proti prehodeným tímom by opačné strany vyradila)
        ev = _event({"Sisal": (1.5, 4.0, 5.0), "Bwin": (1.35, 5.5, 10.0), "Eurobet (IT)": (1.4, 4.0, 5.0)})
        sent, msgs = {}, []
        with mock.patch("surebet.notifier.TelegramNotifier.send", lambda self, t, **k: msgs.append(t) or 1):
            self.assertEqual(self.regional.scan([ev], None, sent, threading.Lock()), 0)
        # surebet vnútri IT: sisal domáci 1.5, eurobet remíza 5.5 a hostia 10
        ev = _event({"Sisal": (1.5, 4.0, 5.0), "Eurobet (IT)": (1.35, 5.5, 10.0)})
        with mock.patch("surebet.notifier.TelegramNotifier.send", lambda self, t, **k: msgs.append(t) or 1):
            self.assertEqual(self.regional.scan([ev], None, sent, threading.Lock()), 1)
            self.assertEqual(self.regional.scan([ev], None, sent, threading.Lock()), 0)   # druhý raz už nie
        self.assertIn("Italy", msgs[0])


if __name__ == "__main__":
    unittest.main()
