"""Regresie nájdené pri kontrole hybridu a cache. Bez siete."""
import json
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from . import config, hybrid
from .models import Event, Quote
from .providers import extension as ext
from .providers.pulsescore import PulseScoreBook


class AuditTests(unittest.TestCase):
    def test_delayed_upload_is_not_fresh_and_older_retry_cannot_replace_newer(self):
        now=time.time()
        with tempfile.TemporaryDirectory() as d,patch.object(ext,"ROOT",Path(d)),patch.object(ext.time,"time",return_value=now):
            url="https://www.tipsport.sk/rest/offer/v3/matches/123?fromResults=false"
            def item(stamp,price):
                return {"url":url,"captured_at":stamp,"data":{"match":{"id":123,"nameFull":"A - B",
                    "eventTables":[{"name":"Výsledok zápasu","boxes":[{"cells":[{"oppNumber":"1","odd":price}]}]}]}}}
            self.assertTrue(ext.save_capture(item(now-60,1.8)))
            stored=json.loads((Path(d)/"tipsport/m123.json").read_text())
            self.assertEqual(stored["ts"],now-60)
            ext.save_capture(item(now-100,2.5))
            stored=json.loads((Path(d)/"tipsport/m123.json").read_text())
            self.assertEqual(stored["ts"],now-60)
            self.assertEqual(ext.tipsport_markets(stored["data"])[2]["h2h"]["home"],1.8)
            # Iná URL nesmie prepísať alias zápasu staršou odpoveďou.
            older=item(now-90,3);older["url"] += "&ticketBuilderId=1"
            ext.save_capture(older)
            self.assertEqual(json.loads((Path(d)/"tipsport/m123.json").read_text())["ts"],now-60)

    def test_invalid_and_too_old_capture_times_are_rejected_legacy_is_supported(self):
        now=time.time()
        with tempfile.TemporaryDirectory() as d,patch.object(ext,"ROOT",Path(d)),patch.object(ext.time,"time",return_value=now):
            item={"url":"https://www.tipsport.sk/rest/offer/v3/matches/123","data":{"match":{}}}
            for bad in ["bad",float('nan'),float('inf'),now+3600,now-3600]:
                self.assertFalse(ext.save_capture(dict(item,captured_at=bad)))
            self.assertTrue(ext.save_capture(item))

    def test_inactive_seen_event_disappears_even_when_next_page_fails(self):
        now=time.time();start=datetime.now(timezone.utc)+timedelta(days=1)
        old=Event("ps-stake:123","tennis","test","A","B",start)
        old.add_quote("h2h","home",Quote("Stake",2))
        c=PulseScoreBook("test","stake",["tennis"],max_hours=168)
        c._known={old.id:old}
        partial=[]
        c.on_partial=lambda events:partial.append(list(events))
        raw={"eventId":"123","home":"A","away":"B","startTime":start.isoformat(),
             "markets":[{"canonicalMarket":"MATCH_RESULT","period":"FULL_TIME","isActive":False,"selections":[]}]}
        with patch.object(c,"_get",side_effect=[{"events":[raw],"hasNextPage":True},None]):
            self.assertEqual(c.fetch(),[])
        self.assertEqual(partial,[[]],"uzavretie sa má publikovať hneď, nie až po piatej strane")

    def test_one_malformed_event_does_not_drop_other_valid_events(self):
        start=(datetime.now(timezone.utc)+timedelta(days=1)).isoformat()
        good={"eventId":"good","home":"A","away":"B","startTime":start,"markets":[
          {"canonicalMarket":"MATCH_RESULT","period":"FULL_TIME","selections":[
              {"canonicalOutcome":"HOME","odds":2},{"canonicalOutcome":"AWAY","odds":2}]}]}
        c=PulseScoreBook("test","stake",["tennis"],max_hours=168)
        with patch.object(c,"_get",return_value={"events":[dict(good,eventId="bad",startTime="nonsense"),good],"hasNextPage":False}):
            self.assertEqual({e.id for e in c.fetch()},{"ps-stake:good"})

    def test_hybrid_ignores_invalid_prices_and_normalizes_bad_times(self):
        now=time.time();e=Event("x","soccer","test","A","B",datetime.now(timezone.utc)+timedelta(hours=2))
        for price,stamp in [(float('inf'),now),(float('nan'),now),(1,now),(2,"bad"),(1.8,now-5)]:
            e.add_quote("h2h","home",Quote("FortunaSK",price,updated=stamp,origin="pulsescore"))
        with patch.object(ext,"verify_online",return_value=False):hybrid.apply([e],now=now)
        qs=e.markets["h2h"]["home"]
        self.assertEqual(len(qs),1);self.assertEqual(qs[0].price,1.8)
        self.assertLessEqual(qs[0].updated,now)

    def test_latest_duplicate_controls_ps_freshness(self):
        now=time.time();e=Event("x","soccer","test","A","B",datetime.now(timezone.utc)+timedelta(hours=2))
        e.add_quote("h2h","home",Quote("FortunaSK",5,updated=now-1000,origin="pulsescore"))
        e.add_quote("h2h","home",Quote("FortunaSK",1.7,updated=now-10,origin="pulsescore"))
        e.add_quote("h2h","home",Quote("FortunaSK",2,updated=now-5,origin="chrome"))
        with patch.object(ext,"verify_online",return_value=False):hybrid.apply([e],now=now)
        self.assertEqual(e.markets["h2h"]["home"][0].price,1.7)

    def test_fortuna_new_locked_overview_does_not_restore_old_open_detail(self):
        from copy import deepcopy
        from .providers.fortuna import Fortuna
        now=time.time();fid="ufo:mtch:test"
        f={"id":fid,"sportId":"ufo:sprt:00","kind":"PREMATCH","startDatetime":(now+86400)*1000,
           "participants":[{"type":"HOME","name":"A"},{"type":"AWAY","name":"B"}],
           "_sport":"soccer","_start":datetime.now(timezone.utc)+timedelta(days=1)}
        m={"id":"market-123","marketTypeName":"Výsledok zápasu","name":"Výsledok zápasu",
           "outcomes":[{"name":n,"odds":p,"displayType":"OPEN"} for n,p in [("1",2),("0",3),("2",4)]]}
        self.assertIsNotNone(Fortuna._parse(f,[m]))
        locked=deepcopy(m)
        for o in locked["outcomes"]:o["displayType"]="LOCKED"
        self.assertIsNone(Fortuna._parse(f,[locked]))
        caps=[{"ts":now,"url":"https://api.ifortuna.sk/offer/structure/api/v1_0/sport/ufo:sprt:00/matches",
               "data":{"fixtures":[f]}},
              {"ts":now-100,"url":f"https://api.ifortuna.sk/offer/markets/api/v1_0/fixture/{fid}/markets","data":[m]},
              {"ts":now,"url":"https://api.ifortuna.sk/offer/markets/api/v1_0/fixtures/markets/overview","data":{fid:[locked]}}]
        self.assertEqual(ext.parse_fortuna(caps),[])

    def test_invalid_prices_never_make_an_arbitrage_or_crash_other_books(self):
        from .arbitrage import find_surebets
        for bad in [float('inf'),float('nan'),0,-1,1,'2.5']:
            with self.subTest(price=bad):
                e=Event('x','tennis','test','A','B',datetime.now(timezone.utc)+timedelta(days=1))
                e.add_quote('h2h','home',Quote('OtherBook',bad))
                e.add_quote('h2h','away',Quote('AnotherBook',1.1))
                self.assertEqual(find_surebets([e],100,1,30),[])

    def test_bad_quote_does_not_hide_a_valid_arbitrage(self):
        from .arbitrage import find_surebets
        e=Event('x','tennis','test','A','B',datetime.now(timezone.utc)+timedelta(days=1))
        e.add_quote('h2h','home',Quote('Bad',float('inf')))
        e.add_quote('h2h','home',Quote('GoodA',2.1))
        e.add_quote('h2h','away',Quote('GoodB',2.1))
        found=find_surebets([e],100,1,30)
        self.assertEqual(len(found),1)
        self.assertEqual({l.bookmaker for l in found[0].legs},{'GoodA','GoodB'})

    def test_collector_state_keeps_bounded_error_codes(self):
        """Počty podľa kódu (`codes`) nesú dôvod blokácie; starý panel ich nesmie ticho zahodiť."""
        now=time.time()
        with tempfile.TemporaryDirectory() as d,patch.object(ext,"ROOT",Path(d)),patch.object(ext.time,"time",return_value=now):
            url="https://www.tipsport.sk/__surebet_state"
            state={"site":"tipsport","tab":"automat","ok":5,"fail":10,"codes":{"HTTP 500":7,"HTTP 404":3}}
            self.assertTrue(ext.save_capture({"url":url,"data":state}))
            stored=json.loads((Path(d)/"collector_state.json").read_text())["tipsport"][-1]
            self.assertEqual(stored["codes"],{"HTTP 500":7,"HTTP 404":3})
            self.assertEqual((stored["ok"],stored["fail"]),(5,10))
            # cudzí alebo nezmyselný slovník sa neuloží (nič nespadne, nič sa nenafúkne)
            junk={"site":"tipsport","tab":"automat","pad":{},
                  "codes":{"HTTP 500":"x","":1,"k"*40:2,"HTTP 429":True}}
            self.assertTrue(ext.save_capture({"url":url,"data":junk}))
            stored=json.loads((Path(d)/"collector_state.json").read_text())["tipsport"][-1]
            self.assertNotIn("codes",stored); self.assertNotIn("pad",stored)

    def test_one_bad_tipsport_cell_does_not_discard_other_prices(self):
        data={"match":{"nameFull":"A - B","eventTables":[{"name":"Výsledok zápasu","boxes":[{"cells":[
            {"oppNumber":"1","odd":2.1},{"oppNumber":"0","odd":"invalid"},
            {"oppNumber":"2","odd":float('inf')}]}]}]}}
        self.assertEqual(ext.tipsport_markets(data)[2]['h2h'],{'home':2.1})


if __name__ == "__main__":unittest.main()
