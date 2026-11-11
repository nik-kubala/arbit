"""Ďalšie futbalové trhy z vlastných zberačov (11. 11. 2026): výsledok 1. polčasu (1h_h2h), stávka bez remízy (dnb)
a góly domácich / hostí (home_/away_totals_) z Fortuny, DOXXbetu a Tipsportu; 1. polčas aj z Niké.
Vzorky sú podľa skutočných odpovedí stávkoviek (Anglicko – Chorvátsko, 11. 11. 2026)."""
import unittest
from datetime import datetime, timedelta, timezone

from surebet import arbitrage
from surebet.models import Event, Quote
from surebet.notifier import _label, market_label
from surebet.providers import extension as ext
from surebet.providers.fortuna import Fortuna

START = datetime.now(timezone.utc) + timedelta(hours=20)


def fmk(mtype, name, outs):
    return {"marketTypeName": mtype, "name": name, "outcomes": [{"name": n, "odds": o} for n, o in outs]}


class FortunaParse(unittest.TestCase):
    def parse(self, markets, sport="soccer"):
        f = {"id": "ufo:mtch:1", "_sport": sport, "_start": START,
             "participants": [{"type": "AWAY", "name": "Chorvátsko"}, {"type": "HOME", "name": "Anglicko"}]}
        return Fortuna._parse(f, markets)

    def test_new_markets(self):
        ev = self.parse([
            fmk("Výsledok 1. polčasu", "Výsledok 1. polčasu", [("2", 9), ("1", 1.54), ("0", 2.95)]),
            fmk("Výsledok 1. polčasu - dvojtip", "Výsledok 1. polčasu - dvojtip", [("02", 2.15), ("12", 1.32), ("10", 1.08)]),
            fmk("Výsledok zápasu bez remízy", "Výsledok zápasu bez remízy", [("1", 1.06), ("2", 8.4)]),
            fmk("Anglicko počet gólov", "Anglicko počet gólov 2.5", [("Viac ako 2.5", 1.85), ("Menej ako 2.5", 1.86)]),
            fmk("Chorvátsko počet gólov", "Chorvátsko počet gólov 0.5", [("Menej ako 0.5", 1.86), ("Viac ako 0.5", 1.84)]),
            fmk("1. polčas: Anglicko počet gólov", "1. polčas: Anglicko počet gólov 0.5", [("Viac ako 0.5", 1.3), ("Menej ako 0.5", 3.0)]),
            fmk("Anglicko počet gólov", "Anglicko počet gólov 2", [("Viac ako 2", 1.4), ("Menej ako 2", 2.6)]),
            fmk("1. polčas bez remízy", "1. polčas bez remízy", [("1", 1.11), ("2", 5.6)]),
        ])
        mk = ev.markets
        self.assertEqual({o: q[0].price for o, q in mk["1h_h2h"].items()}, {"home": 1.54, "draw": 2.95, "away": 9})
        self.assertEqual({o: q[0].price for o, q in mk["dnb"].items()}, {"home": 1.06, "away": 8.4})
        self.assertEqual(mk["home_totals_2.5"]["over"][0].price, 1.85)
        self.assertEqual(mk["away_totals_0.5"]["under"][0].price, 1.86)
        # polčasové góly tímu, celá čiara, polčasová stávka bez remízy a dvojtip 1. polčasu sa nečítajú
        self.assertEqual(set(mk), {"1h_h2h", "dnb", "home_totals_2.5", "away_totals_0.5"})

    def test_not_for_other_sports(self):
        ev = self.parse([fmk("Výsledok zápasu bez remízy", "x", [("1", 1.5), ("2", 2.5)]),
                         fmk("Výsledok 1. polčasu", "x", [("1", 2), ("0", 3), ("2", 4)])], sport="icehockey")
        self.assertIsNone(ev)

    def test_trim_keeps_them(self):
        url = "https://api.ifortuna.sk/offer/markets/api/v1_0/fixture/ufo%3Amtch%3A1/markets"
        data = [fmk("Výsledok 1. polčasu", "a", []), fmk("Anglicko počet gólov", "b", []), fmk("Výsledok zápasu bez remízy", "c", []),
                fmk("1. polčas: Anglicko počet gólov", "d", []), fmk("Hráč - počet striel", "e", []),
                fmk("Anglicko počet rohových kopov v zápase", "f", [])]
        self.assertEqual([m["name"] for m in ext._trim(url, data)], ["a", "b", "c"])


class NikeParse(unittest.TestCase):
    def test_first_half(self):
        def bet(bid, mid, sels):
            return {"betId": bid, "marketId": mid, "sportEventId": "1", "header": "h",
                    "selectionGrid": [[{"type": "selection", "enabled": True, "locked": False, "name": n, "odds": o} for n, o in sels]]}
        data = {"sportEvents": [{"sportEventId": "1", "sportId": "1", "participants": ["Anglicko", "Chorvátsko"],
                                 "expiration": "2030-01-01T20:45:00+01:00"}],
                "markets": [{"marketId": "10", "name": "1. polčas"}, {"marketId": "11", "name": "2.polčas"}],
                "bets": [bet("a", "10", [("Anglicko", 1.6), ("remíza", 2.95), ("Chorvátsko", 8.8), ("1X", 1.04), ("12", 1.35), ("X2", 2.21)]),
                         bet("b", "11", [("Anglicko", 1.53), ("remíza", 3.5), ("Chorvátsko", 8.2)])]}
        url = "https://www.nike.sk/api-gw/nikeone/v1/boxes/extended/sport-event-id?sportEventId=1"
        trimmed = ext._trim(url, data)
        self.assertEqual([m["name"] for m in trimmed["markets"]], ["1. polčas"])
        evs = ext.parse_nike([{"ts": 1000.0, "data": trimmed}])
        self.assertEqual({o: q[0].price for o, q in evs[0].markets["1h_h2h"].items()}, {"home": 1.6, "draw": 2.95, "away": 8.8})
        self.assertEqual(set(evs[0].markets), {"1h_h2h"})


class DoxxParse(unittest.TestCase):
    def caps(self, extra=()):
        start = (datetime.now() + timedelta(hours=20)).strftime("%Y-%m-%dT%H:%M:%S.0000000")
        lst = {"EventChanceTypes": [{"EventID": 7, "EventName": "Anglicko vs. Chorvátsko", "EventDate": start, "BetradarSportID": 1,
                                     "EventChanceTypeID": 1, "ChanceTypeID": "uf:1", "ChanceTypeName": "Výsledok",
                                     "EventChanceTypeStatus": "active", "LiveBetting": "N"}],
               "Odds": [{"EventChanceTypeID": 1, "TipType": t, "OddsRate": r, "Status": "active"}
                        for t, r in (("1", 1.25), ("X", 6.5), ("2", 11))]}
        cts = [(11, "uf:11", "Výsledok bez remízy", None, (("1", 1.07), ("2", 7))),
               (60, "uf:60", "1. Polčas - Výsledok", None, (("1", 1.6), ("X", 3), ("2", 9), ("1X", 1.04), ("X2", 2.25), ("12", 1.36))),
               (19, "uf:19", "Počet gólov Anglicko 1.5", "ako 1.5", (("1", 1.3), ("2", 3.4))),
               (20, "uf:20", "Počet gólov Chorvátsko 0.5", "ako 0.5", (("1", 1.8), ("2", 1.93))),
               (64, "uf:64", "1. Polčas - Výsledok bez remízy", None, (("1", 1.12), ("2", 5.5))),
               (69, "uf:69", "1. Polčas - Počet gólov Anglicko 0.5", "ako 0.5", (("1", 1.35), ("2", 3)))] + list(extra)
        det = {"Event": {"EventID": 7},
               "EventChanceTypes": [dict({"EventChanceTypeID": i, "ChanceTypeID": cid, "ChanceTypeName": n, "EventChanceTypeStatus": "active",
                                          "LiveBetting": "N"}, **({"ParamLimit": lim} if lim else {})) for i, cid, n, lim, _ in cts],
               "Odds": [{"EventChanceTypeID": i, "TipType": t, "OddsRate": r, "Status": "active"} for i, _, _, _, od in cts for t, r in od]}
        return lst, det

    def test_new_markets(self):
        lst, det = self.caps()
        det = ext._trim("https://www.doxxbet.sk/offer/GetOfferEventDetail", det)
        self.assertEqual(sorted(c["ChanceTypeID"] for c in det["EventChanceTypes"].values()), ["uf:11", "uf:19", "uf:20", "uf:60"])
        evs = ext.parse_doxx([{"ts": 1000.0, "data": lst}, {"ts": 1001.0, "data": det}])
        mk = evs[0].markets
        self.assertEqual({o: q[0].price for o, q in mk["dnb"].items()}, {"home": 1.07, "away": 7})
        self.assertEqual({o: q[0].price for o, q in mk["1h_h2h"].items()}, {"home": 1.6, "draw": 3, "away": 9})
        self.assertEqual({o: q[0].price for o, q in mk["home_totals_1.5"].items()}, {"over": 1.3, "under": 3.4})
        self.assertEqual({o: q[0].price for o, q in mk["away_totals_0.5"].items()}, {"over": 1.8, "under": 1.93})
        self.assertEqual(set(mk), {"h2h", "dnb", "1h_h2h", "home_totals_1.5", "away_totals_0.5"})

    def test_team_name_must_match(self):
        # keby DOXXbet pod uf:19 poslal góly iného tímu než domácich, trh sa nepoužije
        lst, det = self.caps()
        for c in det["EventChanceTypes"]:
            if c["ChanceTypeID"] == "uf:19":
                c["ChanceTypeName"] = "Počet gólov Chorvátsko 1.5"
        evs = ext.parse_doxx([{"ts": 1000.0, "data": lst}, {"ts": 1001.0, "data": det}])
        self.assertNotIn("home_totals_1.5", evs[0].markets)


def cell(name, opp, odd, active=True):
    return {"name": name, "oppNumber": opp, "odd": odd, "active": active}


class TipsportParse(unittest.TestCase):
    def data(self):
        return {"match": {"id": 5, "nameFull": "Anglicko - Chorvátsko", "eventTables": [
            {"name": "Výsledok zápasu bez remízy", "boxes": [{"cells": [cell("Anglicko", 11, 1.05), cell("Chorvátsko", 15, 9.63)]}]},
            {"name": "Výsledok 1. polčasu", "boxes": [
                {"cells": [cell("Anglicko", 10001, 1.6), cell("Remíza", 10003, 2.94), cell("Chorvátsko", 10005, 8.8)]},
                {"cells": [cell("Neprehra Anglicko", 10002, 1.05), cell("Nebude remíza", 10012, 1.35), cell("Neprehra Chorvátsko", 10004, 2.29)]}]},
            {"name": "Počet gólov tímu v zápase", "boxes": [
                {"name": "Anglicko", "cells": [cell("Menej ako 1.5", 1603, 3.59), cell("Viac ako 1.5", 1703, 1.24)]},
                {"name": "Anglicko", "cells": [cell("Menej ako 2.0", 1604, 2.71), cell("Viac ako 2.0", 1704, 1.39)]},
                {"name": "Anglicko", "cells": [cell("Menej ako 1.75 (1.5, 2.0)", 1, 3.0), cell("Viac ako 1.75 (1.5, 2.0)", 2, 1.3)]},
                {"name": "Chorvátsko", "cells": [cell("Menej ako 0.5", 1651, 1.9), cell("Viac ako 0.5", 1751, 1.8)]}]},
            {"name": "Výsledok 2. polčasu", "boxes": [{"cells": [cell("Anglicko", 20001, 1.5), cell("Remíza", 20003, 3.48), cell("Chorvátsko", 20005, 8.21)]}]},
            {"name": "Počet gólov tímu v 1. polčase", "boxes": [{"name": "Anglicko", "cells": [cell("Menej ako 0.5", 1, 3.04), cell("Viac ako 0.5", 2, 1.32)]}]},
        ]}}

    def test_new_markets(self):
        home, away, mk = ext.tipsport_markets(self.data())
        self.assertEqual((home, away), ("Anglicko", "Chorvátsko"))
        self.assertEqual(mk["dnb"], {"home": 1.05, "away": 9.63})
        self.assertEqual(mk["1h_h2h"], {"home": 1.6, "draw": 2.94, "away": 8.8})
        self.assertEqual(mk["home_totals_1.5"], {"under": 3.59, "over": 1.24})
        self.assertEqual(mk["away_totals_0.5"], {"under": 1.9, "over": 1.8})
        self.assertEqual(set(mk), {"dnb", "1h_h2h", "home_totals_1.5", "away_totals_0.5"})

    def test_trim_and_other_sport(self):
        url = "https://www.tipsport.sk/rest/offer/v3/matches/5"
        names = [t["name"] for t in ext._trim(url, self.data())["match"]["eventTables"]]
        self.assertEqual(names, ["Výsledok zápasu bez remízy", "Výsledok 1. polčasu", "Počet gólov tímu v zápase"])
        self.assertEqual(ext.tipsport_markets(self.data(), "icehockey")[2], {})

    def test_locked_cell(self):
        d = self.data()
        d["match"]["eventTables"][0]["boxes"][0]["cells"][1]["active"] = False
        self.assertEqual(ext.tipsport_markets(d)[2]["dnb"], {"home": 1.05})      # neúplný trh -> surebet z neho nevznikne


class Arbitrage(unittest.TestCase):
    def ev(self):
        return Event("x", "soccer", "", "Anglicko", "Chorvátsko", START)

    def test_first_half_three_way(self):
        ev = self.ev()
        for book, prices in (("NikeSK", (1.6, 2.95, 8.8)), ("FortunaSK", (1.54, 3.6, 9)), ("DOXXbet", (1.9, 3, 12)), ("TipsportCZ", (1.6, 2.94, 8.8))):
            for o, p in zip(("home", "draw", "away"), prices):
                ev.add_quote("1h_h2h", o, Quote(book, p, None, None))
        sbs = arbitrage.find_surebets([ev], 100, 1)
        self.assertEqual([s.market for s in sbs], ["1h_h2h"])
        self.assertEqual({l.outcome: l.bookmaker for l in sbs[0].legs}, {"home": "DOXXbet", "draw": "FortunaSK", "away": "DOXXbet"})
        self.assertAlmostEqual(sbs[0].profit_pct, (1 / (1 / 1.9 + 1 / 3.6 + 1 / 12) - 1) * 100, places=1)

    def test_first_half_needs_draw(self):
        ev = self.ev()
        ev.add_quote("1h_h2h", "home", Quote("NikeSK", 3.0, None, None))
        ev.add_quote("1h_h2h", "away", Quote("DOXXbet", 3.0, None, None))
        self.assertEqual(arbitrage.find_surebets([ev], 100, 1), [])

    def test_dnb_between_new_books(self):
        ev = self.ev()
        for o, p in (("home", 1.5), ("away", 2.6)):
            ev.add_quote("dnb", o, Quote("FortunaSK", p, None, None))
        for o, p in (("1X", 1.2), ("X2", 3.4), ("12", 1.3)):
            ev.add_quote("dc", o, Quote("DOXXbet", p, None, None))
        sbs = arbitrage.find_surebets([ev], 100, 1)
        self.assertEqual([s.market for s in sbs], ["dnb_home"])
        self.assertEqual([(l.bookmaker, l.outcome) for l in sbs[0].legs], [("FortunaSK", "home"), ("DOXXbet", "X2")])

    def test_labels(self):
        self.assertEqual(_label("1h_h2h", "draw", "soccer", "A", "B"), "1. polčas – X – Remíza")
        self.assertEqual(_label("1h_h2h", "home", "soccer", "A", "B"), "1. polčas – 1 – Domáci: A")
        self.assertTrue(market_label("1h_h2h").startswith("1. polčas"))


if __name__ == "__main__":
    unittest.main()


class Volleyball(unittest.TestCase):
    """Volejbal: víťaz 1. setu (set1_h2h) a počet bodov v zápase (pts_totals_) – vzorky ACH Ljubljana – Doetinchem a Levski – Mladost."""

    def test_keys(self):
        from surebet import markets
        self.assertEqual(markets.points_key("141.5"), "pts_totals_141.5")
        self.assertIsNone(markets.points_key(141))
        self.assertIsNone(markets.points_key(2.5))
        self.assertEqual(arbitrage.required_outcomes("pts_totals_141.5", {}), ("over", "under"))
        self.assertEqual(_label("pts_totals_141.5", "under", "volleyball"), "Počet bodov v zápase: Menej ako 141.5")
        self.assertEqual(market_label("pts_totals_141.5"), "Body O/U 141.5")

    def test_fortuna(self):
        f = {"id": "ufo:mtch:2", "_sport": "volleyball", "_start": START,
             "participants": [{"type": "HOME", "name": "ACH Ljubljana"}, {"type": "AWAY", "name": "Doetinchem"}]}
        ev = Fortuna._parse(f, [fmk("Víťaz 1. setu", "Víťaz 1. setu", [("2", 3.7), ("1", 1.22)]),
                                fmk("Víťaz 1. setu a víťaz zápasu", "x", [("1/1", 1.24), ("2/1", 4.8)]),
                                fmk("Počet bodov v zápase", "Počet bodov v zápase 141.5", [("Viac ako 141.5", 1.82), ("Menej ako 141.5", 1.85)]),
                                fmk("Víťaz zápasu", "Víťaz zápasu", [("1", 1.08), ("2", 6)])])
        self.assertEqual({o: q[0].price for o, q in ev.markets["set1_h2h"].items()}, {"home": 1.22, "away": 3.7})
        self.assertEqual({o: q[0].price for o, q in ev.markets["pts_totals_141.5"].items()}, {"over": 1.82, "under": 1.85})
        self.assertEqual(set(ev.markets), {"h2h", "set1_h2h", "pts_totals_141.5"})

    def test_nike(self):
        def bet(bid, mid, header, sels):
            return {"betId": bid, "marketId": mid, "sportEventId": "1", "header": header,
                    "selectionGrid": [[{"type": "selection", "enabled": True, "locked": False, "name": n, "odds": o} for n, o in sels]]}
        data = {"sportEvents": [{"sportEventId": "1", "sportId": "13", "participants": ["ACH Ljubljana", "Orion Doetinchem"],
                                 "expiration": "2030-01-01T20:00:00+01:00"}],
                "markets": [{"marketId": "1", "name": "Víťaz zápasu"}, {"marketId": "2", "name": "1.set"}, {"marketId": "3", "name": "2.set"},
                            {"marketId": "4", "name": "Počet bodov"}, {"marketId": "5", "name": "Prvý set - handicap body"}],
                "bets": [bet("a", "1", "Víťaz zápasu", [("ACH Ljubljana", 1.08), ("Orion Doetinchem", 6.2)]),
                         bet("b", "2", "1.set", [("ACH Ljubljana", 1.21), ("Orion Doetinchem", 3.75)]),
                         bet("c", "3", "2.set", [("ACH Ljubljana", 1.21), ("Orion Doetinchem", 3.95)]),
                         bet("d", "4", "A - B: počet bodov v zápase", [("menej ako 141.5", 1.86), ("viac ako 141.5", 1.84)]),
                         bet("e", "5", "Prvý set - handicap body", [("ACH Ljubljana -3.5", 1.63), ("Orion Doetinchem +3.5", 2.1)])]}
        trimmed = ext._trim("https://www.nike.sk/api-gw/nikeone/v1/boxes/extended/sport-event-id?sportEventId=1", data)
        mk = ext.parse_nike([{"ts": 1000.0, "data": trimmed}])[0].markets
        self.assertEqual({o: q[0].price for o, q in mk["set1_h2h"].items()}, {"home": 1.21, "away": 3.75})
        self.assertEqual({o: q[0].price for o, q in mk["pts_totals_141.5"].items()}, {"over": 1.84, "under": 1.86})
        self.assertEqual(set(mk), {"h2h", "set1_h2h", "pts_totals_141.5"})

    def test_doxx(self):
        start = (datetime.now() + timedelta(hours=20)).strftime("%Y-%m-%dT%H:%M:%S.0000000")
        lst = {"EventChanceTypes": [{"EventID": 9, "EventName": "Levski Sofia vs. HAOK Mladost", "EventDate": start, "BetradarSportID": 23,
                                     "EventChanceTypeID": 1, "ChanceTypeID": "uf:186", "ChanceTypeName": "Výsledok",
                                     "EventChanceTypeStatus": "active", "LiveBetting": "N"}],
               "Odds": [{"EventChanceTypeID": 1, "TipType": t, "OddsRate": r, "Status": "active"} for t, r in (("1", 1.7), ("2", 1.95))]}
        cts = [(2, "uf:202", "1. Set - Výsledok", None, "active", (("1", 1.77), ("2", 1.9))),
               (3, "uf:202", "2. Set - Výsledok", None, "active", (("1", 1.8), ("2", 1.87))),
               (4, "uf:238", "Počet bodov 182.5", "ako 182.5", "active", (("1", 1.85), ("2", 1.83))),
               (5, "uf:238", "Počet bodov 181.5", "ako 181.5", "suspended", (("1", 1.8), ("2", 1.85))),
               (6, "uf:237", "Handicap body -1.5/+1.5", "-1.5", "active", (("1", 1.83), ("2", 1.83))),
               (7, "uf:196", "Presný počet setov", None, "active", (("1", 2.8),))]
        det = {"Event": {"EventID": 9},
               "EventChanceTypes": [dict({"EventChanceTypeID": i, "ChanceTypeID": cid, "ChanceTypeName": n, "EventChanceTypeStatus": st,
                                          "LiveBetting": "N"}, **({"ParamLimit": lim} if lim else {})) for i, cid, n, lim, st, _ in cts],
               "Odds": [{"EventChanceTypeID": i, "TipType": t, "OddsRate": r, "Status": "active"} for i, _, _, _, _, od in cts for t, r in od]}
        det = ext._trim("https://www.doxxbet.sk/offer/GetOfferEventDetail", det)
        self.assertEqual(sorted(c["ChanceTypeID"] for c in det["EventChanceTypes"].values()), ["uf:202", "uf:202", "uf:238", "uf:238"])
        mk = ext.parse_doxx([{"ts": 1000.0, "data": lst}, {"ts": 1001.0, "data": det}])[0].markets
        self.assertEqual({o: q[0].price for o, q in mk["set1_h2h"].items()}, {"home": 1.77, "away": 1.9})
        self.assertEqual({o: q[0].price for o, q in mk["pts_totals_182.5"].items()}, {"over": 1.85, "under": 1.83})
        self.assertEqual(set(mk), {"h2h", "set1_h2h", "pts_totals_182.5"})

    def test_tipsport_short_names(self):
        d = {"match": {"id": 6, "nameFull": "Ljubljana - Orion Stars Doetinchem (odv.)", "eventTables": [
            {"name": "Víťaz zápasu", "boxes": [{"cells": [cell("Ljubljana", 1, 1.04), cell("Orion Stars", 2, 9.84)]}]},
            {"name": "Víťaz 1. setu", "boxes": [{"cells": [cell("Ljubljana", 10001, 1.12), cell("Orion Stars", 10005, 5)]}]}]}}
        mk = ext.tipsport_markets(d, "volleyball")[2]
        self.assertEqual(mk["set1_h2h"], {"home": 1.12, "away": 5})
        self.assertNotIn("set1_h2h", ext.tipsport_markets(d, "soccer")[2])

    def test_tipsport_soccer_short_names(self):
        # futbal: mená v bunkách bývajú skrátené, strany sa určujú číslom výberu; meno, ktoré patrí druhému tímu, trh zahodí
        d = {"match": {"id": 7, "nameFull": "Brondby IF Ž - Rosenborg Ž (odv.)", "eventTables": [
            {"name": "Výsledok zápasu bez remízy", "boxes": [{"cells": [cell("Brondby IF Ž", 11, 1.3), cell("Rosenborg Ž", 15, 3.2)]}]},
            {"name": "Výsledok 1. polčasu", "boxes": [{"cells": [cell("Brondby IF Ž", 10001, 2.2), cell("Remíza", 10003, 2.3), cell("Rosenborg Ž", 10005, 4.6)]}]},
            {"name": "Počet gólov tímu v zápase", "boxes": [{"name": "Rosenborg Ž", "cells": [cell("Menej ako 0.5", 1, 2.4), cell("Viac ako 0.5", 2, 1.5)]}]}]}}
        mk = ext.tipsport_markets(d)[2]
        self.assertEqual(mk["dnb"], {"home": 1.3, "away": 3.2})
        self.assertEqual(mk["1h_h2h"], {"home": 2.2, "draw": 2.3, "away": 4.6})
        self.assertEqual(mk["away_totals_0.5"], {"under": 2.4, "over": 1.5})
        d["match"]["eventTables"][0]["boxes"][0]["cells"].reverse()            # prehodené poradie buniek -> radšej nič
        self.assertNotIn("dnb", ext.tipsport_markets(d)[2])

    def test_arbitrage(self):
        ev = Event("v", "volleyball", "", "A", "B", START)
        ev.add_quote("set1_h2h", "home", Quote("NikeSK", 2.2, None, None)); ev.add_quote("set1_h2h", "away", Quote("NikeSK", 1.6, None, None))
        ev.add_quote("set1_h2h", "home", Quote("DOXXbet", 1.7, None, None)); ev.add_quote("set1_h2h", "away", Quote("DOXXbet", 2.05, None, None))
        ev.add_quote("pts_totals_181.5", "over", Quote("NikeSK", 2.1, None, None)); ev.add_quote("pts_totals_181.5", "under", Quote("NikeSK", 1.7, None, None))
        ev.add_quote("pts_totals_182.5", "over", Quote("DOXXbet", 1.7, None, None)); ev.add_quote("pts_totals_182.5", "under", Quote("DOXXbet", 2.1, None, None))
        sbs = arbitrage.find_surebets([ev], 100, 1)
        self.assertEqual([s.market for s in sbs], ["set1_h2h"])        # rôzne čiary bodov sa nikdy nespoja
