"""Tipsport zo samostatného zberača: zoznamy športov z tipsport.sk ako zdroj kurzov (11. 11. 2026)."""
import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from surebet.models import Event, Quote
from surebet.providers import extension as ext

START = (datetime.now(timezone.utc) + timedelta(hours=5)).isoformat()


def opp(odd, on=True):
    return {"label": "x", "odd": odd, "bettingEnabled": on, "junk": 1}


def offer(sid, headers, matches):
    return {"offerSuperSports": [{"id": sid, "name": "S", "tabs": [
        {"offerCompetitionAnnuals": [{"name": "Liga", "oppHeaders": headers, "matches": matches}]},
        {"offerCompetitionAnnuals": [{"name": "iná", "matches": [{"id": 1}]}]}]}]}


def match(mid, opps, **kw):
    return dict({"id": mid, "url": f"/kurzy/zapas/futbal-a-b/{mid}", "dateClosed": START, "participantHome": "Alfa",
                 "participantVisiting": "Beta", "nameFull": "Alfa - Beta", "oppRows": [{"oppsTab": opps}]}, **kw)


class TipsportWeb(unittest.TestCase):
    def test_rule_and_trim(self):
        self.assertEqual(ext.book_of("https://www.tipsport.sk/rest/offer/v2/offer?limit=1000"), "tipsport")
        self.assertEqual(ext.book_of("https://www.tipsport.sk/rest/offer/v3/matches/123"), "tipsport")
        self.assertIsNone(ext.book_of("https://www.tipsport.sk/rest/offer/v2/offerx"))
        t = ext._trim("https://www.tipsport.sk/rest/offer/v2/offer?limit=1000",
                      offer(16, ["1", "10", "0", "02", "2"], [match(5, [opp(2.0), None, opp(3.0)])]))
        ss = t["offerSuperSports"][0]
        self.assertEqual(len(ss["tabs"]), 1)
        m = ss["tabs"][0]["offerCompetitionAnnuals"][0]["matches"][0]
        self.assertNotIn("nameFull", m)
        self.assertEqual(m["oppRows"][0]["oppsTab"], [{"label": "x", "odd": 2.0, "bettingEnabled": True}, None,
                                                      {"label": "x", "odd": 3.0, "bettingEnabled": True}])

    def test_parse_lists(self):
        now = time.time()
        soccer = offer(16, ["1", "10", "0", "02", "2"], [
            match(11, [opp(2.1), opp(1.3), opp(3.4), opp(1.6), opp(3.6)]),
            match(12, [opp(2.1), opp(1.3), opp(3.4, False), opp(1.6), opp(3.6)]),       # remíza zamknutá -> 1X2 nie, dvojtip áno
            match(13, [opp(2.1), opp(1.3), opp(3.4), opp(1.6), opp(3.6)], inLive=True),  # inLive = bude aj v live; prematch kurzy platia
            match(14, [None, None, None, None, None])])
        tennis = offer(43, ["1", "2"], [match(21, [opp(1.5), opp(2.5)])])
        hockey = offer(23, ["1", "10", "0", "02", "2"], [match(31, [opp(2.0), opp(1.3), opp(4.0), opp(1.6), opp(3.0)])])
        volley = offer(47, ["1", "10", "0", "02", "2"], [match(51, [opp(1.91), None, None, None, opp(1.85)], inLive=True)])
        volley["offerSuperSports"][0]["id"] = {"superSportId": 47}                     # tvar naživo
        other = offer(7, ["1", "2"], [match(41, [opp(1.5), opp(2.5)])])
        caps = [{"url": "https://www.tipsport.sk/rest/offer/v2/offer?limit=1000", "ts": now, "data": d} for d in (soccer, tennis, hockey, volley, other)]
        evs = {e.id: e for e in ext.parse_tipsport(caps)}
        self.assertEqual(set(evs), {"tipsportweb:11", "tipsportweb:12", "tipsportweb:13", "tipsportweb:21", "tipsportweb:31", "tipsportweb:51"})
        self.assertEqual({o: qs[0].price for o, qs in evs["tipsportweb:51"].markets["h2h"].items()}, {"home": 1.91, "away": 1.85})
        e = evs["tipsportweb:11"]
        self.assertEqual((e.sport, e.home, e.away), ("soccer", "Alfa", "Beta"))
        q = e.markets["h2h"]["home"][0]
        self.assertEqual((q.bookmaker, q.price, q.ref, q.origin, q.updated), ("TipsportCZ", 2.1, "11", "chrome", now))
        self.assertEqual(q.link, "https://www.tipsport.sk/kurzy/zapas/futbal-a-b/11")
        self.assertEqual({o: qs[0].price for o, qs in e.markets["dc"].items()}, {"1X": 1.3, "X2": 1.6})
        self.assertNotIn("h2h", evs["tipsportweb:12"].markets)
        self.assertIn("dc", evs["tipsportweb:12"].markets)
        self.assertEqual(set(evs["tipsportweb:21"].markets), {"h2h"})
        self.assertEqual(set(evs["tipsportweb:31"].markets), {"h2h_regtime"})          # hokej 1/X/2 = riadny čas, dvojtip nie

    def test_newest_list_and_detail(self):
        now = time.time()
        old = offer(16, ["1", "0", "2"], [match(11, [opp(2.0), opp(3.0), opp(4.0)])])
        new = offer(16, ["1", "0", "2"], [match(11, [opp(2.5), opp(3.0), opp(4.0)])])
        det = {"match": {"id": 11, "nameFull": "Alfa - Beta", "eventTables": []}}
        caps = [{"url": ".../rest/offer/v2/offer?limit=1000", "ts": now, "data": new},
                {"url": ".../rest/offer/v2/offer?limit=1000", "ts": now - 30, "data": old},
                {"url": ".../rest/offer/v3/matches/11", "ts": now + 1, "data": det}]
        orig = ext.tipsport_markets
        ext.tipsport_markets = lambda data, sport="soccer": ("Alfa", "Beta", {"totals_2.5": {"over": 1.9, "under": 1.95},
                                                                               "h2h": {"home": 2.6, "draw": 3.0, "away": 3.9}})
        try:
            (e,) = ext.parse_tipsport(caps)
        finally:
            ext.tipsport_markets = orig
        self.assertEqual(e.markets["h2h"]["home"][0].price, 2.6)                     # novší detail prepíše zoznam
        self.assertEqual(e.markets["h2h"]["home"][0].updated, now + 1)
        self.assertEqual(e.markets["totals_2.5"]["over"][0].price, 1.9)

    def test_save_capture_keeps_sports_apart(self):
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            os.chdir(tmp)
            try:
                url = "https://www.tipsport.sk/rest/offer/v2/offer?limit=1000"
                for sid in (16, 43):
                    ok = ext.save_capture({"url": url, "body": json.dumps({"type": "SUPERSPORT", "id": sid}), "captured_at": time.time(),
                                           "data": offer(sid, ["1", "2"], [match(sid, [opp(1.5), opp(2.5)])])})
                    self.assertTrue(ok)
                files = list(Path("ingest/tipsport").glob("*.json"))
                self.assertEqual(len(files), 2)
                caps = ext._load("tipsport", 600)
                self.assertEqual({ss["id"] for c in caps for ss in c["data"]["offerSuperSports"]}, {16, 43})
            finally:
                os.chdir(cwd)

    def test_prefer_web(self):
        from surebet.main import _tipsport_prefer_web
        ev = Event("x", "soccer", "L", "A", "B", datetime.now(timezone.utc))
        ev.add_quote("h2h", "home", Quote("TipsportCZ", 2.5, "ps", 1.0, origin="pulsescore"))
        ev.add_quote("h2h", "home", Quote("TipsportCZ", 2.1, "web", 2.0, origin="chrome"))
        ev.add_quote("h2h", "home", Quote("NikeSK", 2.0))
        ev.add_quote("btts", "yes", Quote("TipsportCZ", 1.8, "ps", 1.0))
        ev2 = Event("y", "soccer", "L", "C", "D", datetime.now(timezone.utc))
        ev2.add_quote("h2h", "home", Quote("TipsportCZ", 2.5, "ps", 1.0))
        _tipsport_prefer_web([ev, ev2])
        self.assertEqual([(q.bookmaker, q.price) for q in ev.markets["h2h"]["home"]], [("TipsportCZ", 2.1), ("NikeSK", 2.0)])
        self.assertNotIn("btts", ev.markets)
        self.assertEqual(len(ev2.markets["h2h"]["home"]), 1)                         # bez webu ostáva PulseScore


if __name__ == "__main__":
    unittest.main()
