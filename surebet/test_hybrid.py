"""Hybrid: skutočný výber nižšej/novšej ceny, uzavreté trhy, cache a limity bez siete."""
import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from . import config, hybrid
from .matcher import merge_sources
from .models import Event, Quote
from .providers import extension as ext


class HybridTests(unittest.TestCase):
    def setUp(self):
        self.now = time.time()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.patches = [patch.object(ext, "ROOT", Path(self.tmp.name)), patch.object(ext, "verify_online", return_value=False),
                        patch.multiple(config, HYBRID_ENABLED=True, HYBRID_PS_MAX_AGE_SEC=120,
                                       HYBRID_CHROME_MAX_AGE_SEC=120, HYBRID_TIPSPORT_PER_MIN=10, HYBRID_TIPSPORT_PER_SCAN=1)]
        for p in self.patches:
            p.start(); self.addCleanup(p.stop)
        hybrid._CACHE.clear(); hybrid._REQUESTED.clear(); hybrid._BUDGET.clear()

    def ev(self, origin, age, price, book="FortunaSK", days=3, match_id="123"):
        e = Event(origin, "soccer", "test", "Slovan", "Kosice", datetime.now(timezone.utc) + timedelta(days=days))
        link = f"https://www.tipsport.sk/kurzy/zapas/futbal-slovan-kosice/{match_id}"
        for o in ["home", "draw", "away"]:
            e.add_quote("h2h", o, Quote(book, price, link, self.now-age, ref="ufo:mtch:test", origin=origin))
        return e

    def apply(self, *sources):
        merged = merge_sources([[e] for e in sources]); hybrid.apply(merged, now=self.now)
        return merged[0]

    def capture(self, cells=None, name="Slovan - Kosice", tables=None):
        if cells is None:
            cells = [{"oppNumber": "1", "odd": 1.7}, {"oppNumber": "0", "odd": 3.2}, {"oppNumber": "2", "odd": 4}]
        p = ext.ROOT / "tipsport" / "m123.json"; p.parent.mkdir(exist_ok=True)
        p.write_text(json.dumps({"ts":self.now-5,"data":{"match":{"nameFull":name,"eventTables":
          tables or [{"name":"Výsledok zápasu","boxes":[{"cells":cells}]}]}}}))
        os.utime(p, (self.now-5,self.now-5))

    def test_fresh_ps_wins_even_when_chrome_price_is_better(self):
        ps, chrome = self.ev("pulsescore", 30, 1.8), self.ev("chrome", 5, 2.5)
        e = self.apply(ps,chrome)
        self.assertEqual(e.markets["h2h"]["home"][0].price,1.8)
        self.assertIn("ufo:mtch:test",hybrid.plan()["fortuna_fresh"])
        self.assertEqual(ps.markets["h2h"]["home"][0].price,1.8)
        self.assertEqual(chrome.markets["h2h"]["home"][0].price,2.5)

    def test_stale_ps_uses_lower_fresh_chrome_for_whole_market(self):
        e = self.apply(self.ev("pulsescore", 1800, 2.5), self.ev("chrome", 10, 1.7))
        self.assertEqual({q.price for qs in e.markets["h2h"].values() for q in qs},{1.7})
        self.assertEqual({q.origin for qs in e.markets["h2h"].values() for q in qs},{"chrome"})
        self.assertEqual(hybrid.plan()["fortuna_fresh"],[])

    def test_missing_ps_uses_only_fresh_chrome(self):
        self.assertIn("h2h",self.apply(self.ev("chrome",5,2)).markets)
        self.assertEqual(self.apply(self.ev("chrome",500,2)).markets,{})

    def test_far_chrome_survives_five_minute_cycle_but_never_overrides_newer_ps(self):
        e=self.apply(self.ev("pulsescore",1800,2.5),self.ev("chrome",300,1.7))
        self.assertEqual(e.markets["h2h"]["home"][0].origin,"chrome")
        e=self.apply(self.ev("pulsescore",180,2.5),self.ev("chrome",300,1.7))
        self.assertEqual(e.markets["h2h"]["home"][0].origin,"pulsescore")
        e=self.apply(self.ev("pulsescore",1800,2.5,days=0.5),self.ev("chrome",300,1.7,days=0.5))
        self.assertEqual(e.markets["h2h"]["home"][0].origin,"pulsescore")

    def test_both_old_preserves_ps_with_visible_fallback_count(self):
        e=self.apply(self.ev("pulsescore",1000,2),self.ev("chrome",500,3))
        self.assertEqual(e.markets["h2h"]["home"][0].origin,"pulsescore")
        self.assertEqual(hybrid.stats()["stale_fallback"],1)

    def test_removed_market_does_not_return_from_older_chrome(self):
        ps=self.ev("pulsescore",5,2);chrome=self.ev("chrome",10,3)
        chrome.markets["totals_2.5"]={"over":[Quote("FortunaSK",2,updated=self.now-10,origin="chrome")]}
        self.assertNotIn("totals_2.5",self.apply(ps,chrome).markets)

    def test_tipsport_refreshes_stale_prices_and_closed_outcomes(self):
        self.capture(cells=[{"oppNumber":"1","odd":1.7},{"oppNumber":"0","odd":3,"active":False},
                            {"oppNumber":"2","odd":4}])
        e=self.apply(self.ev("pulsescore",1000,2.5,book="TipsportCZ"))
        self.assertEqual(e.markets["h2h"]["home"][0].price,1.7)
        self.assertNotIn("draw",e.markets["h2h"])
        self.assertEqual(e.markets["h2h"]["away"][0].bookmaker,"TipsportCZ")

    def test_completely_locked_tipsport_market_removes_ps_market(self):
        self.capture(cells=[{"oppNumber":str(n),"odd":1,"active":False} for n in [1,0,2]])
        self.assertEqual(self.apply(self.ev("pulsescore",1000,2.5,book="TipsportCZ")).markets,{})

    def test_tipsport_wrong_names_are_not_applied(self):
        self.capture(name="Liverpool - Chelsea")
        e=self.apply(self.ev("pulsescore",1000,2.5,book="TipsportCZ"))
        self.assertEqual(e.markets["h2h"]["home"][0].price,2.5)

    def test_real_tennis_winner_label_survives_trim_and_hybrid(self):
        data={"match":{"nameFull":"Svajda Trevor - Rehberg Max Hans","id":8749889,"eventTables":[
            {"name":"Víťaz zápasu","boxes":[{"cells":[
                {"name":"T.Svajda","oppNumber":"1","odd":2.4,"active":True},
                {"name":"M.H.Rehberg","oppNumber":"2","odd":1.5,"active":True}]}]}]}}
        trimmed=ext._trim("https://www.tipsport.sk/rest/offer/v3/matches/8749889",data)
        self.assertEqual(ext.tipsport_markets(trimmed)[2]["h2h"],{"home":2.4,"away":1.5})

    def test_stockport_capture_replaces_old_ps_and_keeps_fresh_ps(self):
        # Skutočné slovenské ceny doručené cez Chrome 9. 11. 2026 12:39:00;
        # PS vek/cena sú v tomto regresnom teste kontrolované vstupy, nie živá PS vzorka.
        cells=[{"oppNumber":o,"odd":p,"active":True} for o,p in
               [("1",1.34),("0",4.59),("2",6.67),("10",1.04),("12",1.15),("02",2.77)]]
        path=ext.ROOT/"tipsport"/"m8716217.json";path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"ts":self.now-5,"data":{"match":{"id":8716217,
            "nameFull":"Stockport - Tranmere","eventTables":[{"name":"Výsledok zápasu","boxes":[{"cells":cells}]}]}}}))
        os.utime(path,(self.now-5,self.now-5))
        def ps(age):
            e=self.ev("pulsescore",age,2.5,book="TipsportCZ",match_id="8716217")
            e.home,e.away="Stockport","Tranmere"
            return e
        fresh=self.apply(ps(30))
        self.assertEqual(fresh.markets["h2h"]["home"][0].price,2.5)
        stale=self.apply(ps(1000))
        self.assertEqual(stale.markets["h2h"]["home"][0].price,1.34)
        self.assertEqual(stale.markets["h2h"]["away"][0].price,6.67)
        self.assertEqual(stale.markets["dc"]["X2"][0].price,2.77)
        self.assertEqual({q.origin for outs in stale.markets.values() for qs in outs.values() for q in qs},{"chrome"})

    def test_tipsport_swapped_sides_and_handicap(self):
        self.capture(name="Kosice - Slovan",tables=[{"name":"Handicap v zápase","boxes":[{"cells":[
            {"name":"-1.5","odd":1.6},{"name":"+1.5","odd":2.3}]}]}])
        e=self.apply(self.ev("pulsescore",1000,2.5,book="TipsportCZ"))
        self.assertEqual(e.markets["ah_+1.5"]["away"][0].price,1.6)
        self.assertEqual(e.markets["ah_+1.5"]["home"][0].price,2.3)

    def test_tipsport_budget_rotates_and_does_not_repeat_each_scan(self):
        events=[self.ev("pulsescore",1000,2,book="TipsportCZ",match_id=str(n)) for n in range(100,112)]
        with patch.object(ext,"verify_online",return_value=True),patch.object(ext,"request_verify") as request:
            for i in range(10):
                hybrid.apply(events,now=self.now+i*3)
                self.assertEqual(request.call_count,i+1)
            hybrid.apply(events,now=self.now+30)
            self.assertEqual(request.call_count,10)
            hybrid.apply(events,now=self.now+61)
            hybrid.apply(events,now=self.now+64)
            self.assertIn("110",{c.args[1] for c in request.call_args_list[10:]})
            self.assertIn("111",{c.args[1] for c in request.call_args_list[10:]})

    def test_tipsport_several_requests_per_scan_within_minute_budget(self):
        events=[self.ev("pulsescore",1000,2,book="TipsportCZ",match_id=str(n)) for n in range(300,320)]
        with patch.multiple(config,HYBRID_TIPSPORT_PER_MIN=12,HYBRID_TIPSPORT_PER_SCAN=5), \
                patch.object(ext,"verify_online",return_value=True),patch.object(ext,"request_verify") as request:
            hybrid.apply(events,now=self.now)
            self.assertEqual(request.call_count,5)
            hybrid.apply(events,now=self.now+2)
            self.assertEqual(request.call_count,10)
            hybrid.apply(events,now=self.now+4)
            self.assertEqual(request.call_count,12)      # minútový strop
            ids=[c.args[1] for c in request.call_args_list]
            self.assertEqual(len(ids),len(set(ids)))     # žiadny zápas dvakrát

    def test_tipsport_budget_prefers_matches_near_surebet(self):
        """10. 11.: rozpočet 10/min sa neminie naslepo – najprv zápas, ktorý je najbližšie k surebetu."""
        events=[self.ev("pulsescore",1000,2,book="TipsportCZ",match_id=str(n)) for n in range(200,206)]
        near_id="205"   # najneskôr v poradí podľa času/poslednej žiadosti, ale najbližšie k surebetu
        score=lambda e: 5.0 if any(near_id in (q.link or "") for outs in e.markets.values()
                                   for qs in outs.values() for q in qs) else -20.0
        with patch.object(ext,"verify_online",return_value=True),patch.object(ext,"request_verify") as request:
            hybrid.apply(events,now=self.now,priority=score)
            self.assertEqual(request.call_args_list[0].args[1],near_id)
            hybrid.apply(events,now=self.now+3,priority=lambda e:1/0)   # chybná priorita nezhodí sken
            self.assertEqual(request.call_count,2)

    def test_doxxbet_ps_fresh_wins_stale_ps_uses_chrome_and_plan_lists_fresh(self):
        fresh = self.apply(self.ev("pulsescore", 10, 5, book="DOXXbet"), self.ev("chrome", 3, 4, book="DOXXbet"))
        prices = [q.price for q in fresh.markets["h2h"]["home"] if q.bookmaker == "DOXXbet"]
        self.assertEqual(prices, [5])                       # čerstvý PulseScore má prednosť
        self.assertEqual(hybrid.plan()["doxxbet_fresh"], ["ufo:mtch:test"])
        stale = self.apply(self.ev("pulsescore", 1000, 5, book="DOXXbet"), self.ev("chrome", 3, 4, book="DOXXbet"))
        prices = [q.price for q in stale.markets["h2h"]["home"] if q.bookmaker == "DOXXbet"]
        self.assertEqual(prices, [4])                       # staré PS nahradí novší Chrome
        self.assertEqual(hybrid.plan()["doxxbet_fresh"], [])

    def test_shadow_finds_surebet_only_hybrid_sees_and_never_touches_prod(self):
        """Tieňový režim: PulseScore Fortuna doplní surebet, ktorý Chrome zdroj nemá; ostrý zoznam ostáva nedotknutý."""
        from . import hybrid_shadow
        from .arbitrage import find_surebets
        start = datetime.now(timezone.utc) + timedelta(hours=5)
        def make(id_, book, prices, origin, age):
            e = Event(id_, "soccer", "test", "Slovan", "Kosice", start)
            for o, p in zip(["home", "draw", "away"], prices):
                e.add_quote("h2h", o, Quote(book, p, None, self.now - age, ref="r", origin=origin))
            return e
        # kurzy s rovnakým favoritom u oboch (poistka proti prehodeným tímom by opačné strany vyradila): 1.5 / 5.5 / 9.0 = 4 %
        pin = make("pin:1", "Pinnacle (PS3838)", [1.4, 5.5, 9.0], "pulsescore", 5)
        ps_f = make("ps-fortuna-sk:9", "FortunaSK", [1.5, 4.0, 6.0], "pulsescore", 10)
        sources, shadow = hybrid_shadow.split([[pin], [ps_f]])
        self.assertEqual(shadow, [ps_f]); self.assertEqual(sources, [[pin], []])
        find = lambda evs: find_surebets(evs, 100, 1, 100)
        prod_events = merge_sources(sources)
        before = dict(hybrid._PLAN)
        with patch.object(hybrid_shadow, "FILE", Path(self.tmp.name) / "shadow.jsonl"):
            row = hybrid_shadow.run(prod_events, sources, shadow, find, now=self.now, force=True)
            summ = hybrid_shadow.summary(hours=1, path=Path(self.tmp.name) / "shadow.jsonl")
        self.assertEqual((summ["samples"], summ["unique_only_hybrid"]), (1, 1))
        self.assertEqual((row["prod"], row["hybrid"]), (0, 1))
        self.assertEqual(len(row["only_hybrid"]), 1); self.assertEqual(row["only_prod"], [])
        self.assertEqual(row["age_hybrid"]["FortunaSK"]["events"], 1)
        self.assertEqual(row["age_prod"]["FortunaSK"]["events"], 0)
        self.assertNotIn("FortunaSK", {q.bookmaker for outs in prod_events[0].markets.values()
                                        for qs in outs.values() for q in qs})   # ostrý zoznam sa nezmenil
        self.assertEqual(hybrid._PLAN, before)    # dry: plán pre Chrome sa nemení

    def test_shadow_requests_tipsport_but_keeps_plan_and_stats(self):
        events=[self.ev("pulsescore",1000,2,book="TipsportCZ",match_id=str(n)) for n in range(400,410)]
        plan_before,stats_before=dict(hybrid._PLAN),dict(hybrid._STATS)
        with patch.multiple(config,HYBRID_TIPSPORT_PER_MIN=8,HYBRID_TIPSPORT_PER_SCAN=1), \
                patch.object(ext,"verify_online",return_value=True),patch.object(ext,"request_verify") as request:
            counts=hybrid.apply(events,now=self.now,dry=True,requests=True,per_scan=8)
            self.assertEqual(request.call_count,8); self.assertEqual(counts["tipsport_requested"],8)
            hybrid.apply(events,now=self.now+1,dry=True)          # dry bez requests: nič ďalšie
            self.assertEqual(request.call_count,8)
        self.assertEqual((hybrid._PLAN,hybrid._STATS),(plan_before,stats_before))

    def test_by_book_diagnostics_explain_stale_fallback(self):
        e = self.apply(self.ev("pulsescore", 1000, 5, book="DOXXbet"))      # staré PS, žiadny Chrome
        self.assertEqual(e.markets["h2h"]["home"][0].price, 5)
        counts = hybrid.apply(merge_sources([[self.ev("pulsescore", 1000, 5, book="DOXXbet")]]), now=self.now, dry=True)
        bb = counts["by_book"]["DOXXbet"]
        self.assertEqual((bb["stale"], bb["stale_no_chrome"], bb["stale_age_med"]), (1, 1, 1000))   # 1 trh
        self.assertEqual(counts["by_book"]["FortunaSK"]["stale"], 0)

    def test_fill_plan_lists_stale_ps_matches_by_closeness_and_caps(self):
        def mk(i, age, book):
            e = Event(f"ps-{i}", "soccer", "test", f"Home{i}", f"Away{i}", datetime.now(timezone.utc) + timedelta(hours=3 + i))
            for o in ["home", "draw", "away"]:
                e.add_quote("h2h", o, Quote(book, 3.0, None, self.now - age, ref=f"ref{i}", origin="pulsescore"))
            return e
        evs = [mk(1, 900, "FortunaSK"), mk(2, 900, "FortunaSK"), mk(3, 10, "FortunaSK"), mk(4, 900, "FortunaSK"),
               mk(5, 600, "DOXXbet")]
        near = {"Home1": -5.0, "Home2": 1.0, "Home4": -1.0, "Home5": 0.0}
        priority = lambda e: near.get(e.home, -99)
        with patch.multiple(config, HYBRID_FILL_FORTUNA=2, HYBRID_FILL_DOXX=5, HYBRID_FILL_SEC=45):
            hybrid.apply(evs, now=self.now, priority=priority)
        plan = hybrid.plan()
        self.assertEqual(plan["fortuna_fill"], ["ref2", "ref4"])      # najbližšie k surebetu, strop 2, čerstvé (3) vynechané
        self.assertEqual(plan["doxxbet_fill"], ["ref5"])
        self.assertEqual(plan["fill_sec"], 45)
        self.assertIn("ref3", plan["fortuna_fresh"])
        self.assertEqual(hybrid.stats()["fill_fortuna"], 2)

    def test_nike_is_not_touched_by_hybrid(self):
        e = self.apply(self.ev("pulsescore", 1000, 5, book="NikeSK"))
        self.assertEqual([q.price for q in e.markets["h2h"]["home"]], [5])

    def test_factory_keeps_both_fortuna_sources_and_tipsport(self):
        from .main import build_providers
        with patch.multiple(config,PROVIDERS=["extension"],PULSESCORE_BOOKS=[],PULSESCORE_KEY="test",
                            EXTENSION_BOOKS=["nike","doxxbet"],TIPSPORT_EVENTS_API=True):
            ps=build_providers(False)
        names=[getattr(p.provider,"book","") for p in ps]
        self.assertIn("fortuna",names);self.assertIn("fortuna-sk",names);self.assertIn("tipsport",names)

    def test_hybrid_cannot_form_surebet_between_two_fortuna_transports(self):
        from .arbitrage import find_surebets
        e=self.apply(self.ev("pulsescore",1000,5),self.ev("chrome",5,5))
        self.assertEqual(find_surebets([e],100,1,100),[])


if __name__ == "__main__":
    unittest.main()
