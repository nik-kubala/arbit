"""Tipos (tipkurz.etipos.sk): rozbalenie odpovede (protobuf), čítanie trhov, spájanie zoznamu s detailom, uloženie na serveri.
Skutočná vzorka: surebet/testdata/tipos_detail_volejbal.b64 (Volley Ljubljana – Orion Stars, 11. 11. 2026).
Ostatné správy si test skladá sám malým kodérom podľa schémy stránky."""
import base64
import json
import struct
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from surebet import arbitrage
from surebet.matcher import merge_sources
from surebet.models import Event, Quote
from surebet.providers import extension as ext
from surebet.providers import tipos

API = "https://tipkurz.etipos.sk/WebServices/Api/SportsBettingService.svc/"
LIST, DETAIL = API + "GetWebStandardEvents", API + "GetWebStandardEventExt"
START_MS = int((time.time() + 20 * 3600) * 1000)


# ---- malý kodér protobuf (len na testy)
def vi(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def ld(field, payload):
    payload = payload.encode("utf-8") if isinstance(payload, str) else payload
    return vi(field << 3 | 2) + vi(len(payload)) + payload


def num(field, n):
    return vi(field << 3) + vi(n)


def f32(field, x):
    return vi(field << 3 | 5) + struct.pack("<f", x)


def odds(name, rate, state=0):
    return ld(1, "tip") + ld(2, name) + f32(3, rate) + (num(6, state) if state else b"")


def detail(rows, state=0, suspended=False):
    return num(1, 7) + b"".join(ld(4, odds(*r)) for r in rows) + (num(9, state) if state else b"") + (num(10, 1) if suspended else b"")


def game(name, details):
    return ld(1, "g1") + ld(2, name) + b"".join(ld(6, d) for d in details)


def event(eid, name, games, start_ms=START_MS, live=False, group="Hlavné stávky"):
    gg = num(1, 1) + ld(2, group) + b"".join(ld(3, g) for g in games)
    return num(1, eid) + ld(2, name) + ld(4, num(1, start_ms)) + ld(6, gg) + (num(14, 1) if live else b"")


def tree(sport, country, league, events):
    fourth = ld(1, ld(1, "x1") + ld(2, league) + b"".join(ld(5, e) for e in events))
    third = ld(1, ld(1, "x2") + ld(2, country)) + ld(2, fourth)
    second = ld(1, ld(1, "28") + ld(2, sport)) + num(2, 5) + ld(4, third) + ld(6, "ext")
    return ld(1, second)


def list_resp(sport, country, league, events):
    return base64.b64encode(ld(1, tree(sport, country, league, events)) + num(3, len(events))).decode()


def ext_resp(sport, country, league, ev):
    return base64.b64encode(ld(1, ld(1, tree(sport, country, league, [ev])) + num(2, 5)) + num(2, 1)).decode()


def cap(url, body, b64, ts):
    return {"url": url, "body": json.dumps(body), "ts": ts, "data": tipos.compact(url, {"ReturnValue": b64})}


X12 = lambda a, b, c: detail([("1", a), ("X", b), ("2", c)])       # noqa: E731
W12 = lambda a, b: detail([("1", a), ("2", b)])                    # noqa: E731
OU = lambda line, u, o: detail([(f"Pod ({line})", u), (f"Nad ({line})", o)])      # noqa: E731
HC = lambda line, h, a: detail([(f"Tím 1 ({line:+g})".replace("+0", "0"), h), (f"Tím 2 ({-line:+g})", a)])     # noqa: E731


def prices(ev, key):
    return {o: qs[0].price for o, qs in ev.markets[key].items()}


class Decode(unittest.TestCase):
    def test_real_sample(self):
        b64 = (Path(__file__).parent / "testdata" / "tipos_detail_volejbal.b64").read_text().strip()
        d = tipos.compact(DETAIL, {"ReturnValue": b64})
        e = d["events"][0]
        self.assertEqual((e["id"], e["name"], e["path"]), (2990614, "Volley Ljubljana - Orion Stars", ["Volejbal", "Medzinárodný", "Liga majstrov"]))
        self.assertEqual(datetime.fromtimestamp(e["start"] / 1000, tz=timezone.utc).isoformat(), "2026-11-12T19:00:00+00:00")
        self.assertEqual(dict((n, r) for n, r in e["games"]), {
            "Víťaz zápasu": [[["1", 1.11], ["2", 6.2]]], "1. set - Víťaz": [[["1", 1.24], ["2", 3.4]]],
            "Celkový počet bodov": [[["Pod (141.5)", 1.83], ["Nad (141.5)", 1.87]]]})      # ostatných 12 trhov sa preskočilo
        mk = tipos.markets_of("volleyball", "Volley Ljubljana", "Orion Stars", e["games"])
        self.assertEqual(mk, {"h2h": {"home": 1.11, "away": 6.2}, "set1_h2h": {"home": 1.24, "away": 3.4},
                              "pts_totals_141.5": {"under": 1.83, "over": 1.87}})

    def test_bad_input(self):
        self.assertIsNone(tipos.compact(LIST, {"ReturnValue": "%%%"}))
        self.assertIsNone(tipos.compact(LIST, {"Result": 0}))
        self.assertIsNone(tipos.compact(LIST, "x"))
        self.assertIsNone(tipos.compact(LIST, {"ReturnValue": base64.b64encode(b"\x0a\xff\xff\xff\x7f").decode()}))     # dĺžka mimo správy
        self.assertEqual(tipos.compact(LIST, {"ReturnValue": ""}), {"events": []})
        done = {"events": [{"id": 1}]}
        self.assertIs(tipos.compact(LIST, done), done)                 # už rozbalené sa nemení

    def test_states(self):
        ev = event(5, "A - B", [
            game("Zápas", [detail([("1", 2.0), ("X", 3.0, 3), ("2", 4.0)])]),                    # pozastavený výber -> trh neúplný
            game("Dvojtip", [detail([("1X", 1.2), ("12", 1.3), ("X2", 1.9)], state=4)]),          # zatvorený riadok
            game("Obaja dajú gól", [detail([("Áno", 1.8), ("Nie", 1.9)], suspended=True)]),
            game("Stávka bez remízy", [detail([("1", 1.5, 2), ("2", 2.5, 2)], state=2)]),         # otvorené = v poriadku
            game("Celkový počet gólov", [OU(2.5, 1.9, 1.9), detail([("Pod (3.5)", 1.0), ("Nad (3.5)", 5.0)])]),   # kurz 1.0 sa neberie
            game("Strelec gólu", [detail([("Niekto", 3.0)])])])
        d = tipos.compact(DETAIL, {"ReturnValue": ext_resp("Futbal", "Anglicko", "Liga", ev)})
        names = [g[0] for g in d["events"][0]["games"]]
        self.assertEqual(names, ["Zápas", "Stávka bez remízy", "Celkový počet gólov"])
        mk = tipos.markets_of("soccer", "A", "B", d["events"][0]["games"])
        self.assertEqual(set(mk), {"dnb", "totals_2.5"})               # 1X2 bez remízy a neúplná čiara 3.5 sa nepoužijú

    def test_safe_body(self):
        self.assertEqual(tipos.safe_body('{"CategoryID":"28","Token":"tajne","Top":1000}'), '{"CategoryID": "28"}')
        self.assertEqual(tipos.safe_body({"EventID": 12, "Token": "tajne"}), '{"EventID": 12}')
        self.assertIsNone(tipos.safe_body('{"Token":"tajne"}'))
        self.assertIsNone(tipos.safe_body("nie json"))


class Markets(unittest.TestCase):
    def test_soccer(self):
        games = [["Zápas", [[["1", 4.03], ["X", 4.1], ["2", 1.83]]]], ["Dvojtip", [[["1X", 2.01], ["12", 1.21], ["X2", 1.26]]]],
                 ["Stávka bez remízy", [[["1", 2.96], ["2", 1.38]]]],
                 ["Celkový počet gólov", [[["Pod (0.5)", 20.55], ["Nad (0.5)", 1.02]], [["Pod (2.5)", 2.4], ["Nad (2.5)", 1.55]],
                                           [["Pod (3)", 1.6], ["Nad (3)", 2.2]]]],
                 ["Turecko celkový počet gólov", [[["Pod (0.5)", 3.2], ["Nad (0.5)", 1.3]]]],
                 ["Belgicko celkový počet gólov", [[["Pod (1.5)", 2.27], ["Nad (1.5)", 1.56]]]],
                 ["Obaja dajú gól", [[["Áno", 1.47], ["Nie", 2.44]]]],
                 ["1. polčas - Počet gólov", [[["Pod (0.5)", 3.81], ["Nad (0.5)", 1.24]], [["Pod (1)", 2.59], ["Nad (1)", 1.44]]]],
                 ["Handicap", [[["Tím 1 (-0.5)", 3.75], ["Tím 2 (+0.5)", 1.26]], [["Tím 1 (0)", 2.96], ["Tím 2 (0)", 1.38]],
                               [["Tím 1 (+0.5)", 2.01], ["Tím 2 (-0.5)", 1.78]], [["Tím 1 (+1.5)", 1.2], ["Tím 2 (-2.5)", 4.0]]]],
                 ["1. polčas", [[["1", 4.12], ["X", 2.52], ["2", 2.22]]]]]
        mk = tipos.markets_of("soccer", "Turecko", "Belgicko", games)
        self.assertEqual(mk["h2h"], {"home": 4.03, "draw": 4.1, "away": 1.83})
        self.assertEqual(mk["dc"], {"1X": 2.01, "12": 1.21, "X2": 1.26})
        self.assertEqual(mk["dnb"], {"home": 2.96, "away": 1.38})
        self.assertEqual(mk["totals_2.5"], {"under": 2.4, "over": 1.55})
        self.assertEqual(mk["home_totals_0.5"], {"under": 3.2, "over": 1.3})
        self.assertEqual(mk["away_totals_1.5"], {"under": 2.27, "over": 1.56})
        self.assertEqual(mk["btts"], {"yes": 1.47, "no": 2.44})
        self.assertEqual(mk["1h_totals_0.5"], {"under": 3.81, "over": 1.24})
        self.assertEqual(mk["ah_-0.5"], {"home": 3.75, "away": 1.26})
        self.assertEqual(mk["ah_+0.5"], {"home": 2.01, "away": 1.78})
        self.assertEqual(mk["1h_h2h"], {"home": 4.12, "draw": 2.52, "away": 2.22})
        # celé čiary (3, 1, 0) a handicap s nesúhlasnými čiarami sa nepoužijú
        self.assertEqual(set(mk), {"h2h", "dc", "dnb", "totals_0.5", "totals_2.5", "home_totals_0.5", "away_totals_1.5", "btts",
                                   "1h_totals_0.5", "ah_-0.5", "ah_+0.5", "1h_h2h"})

    def test_synottip_draw_is_zero(self):
        # Synottip: remíza „0“ (1 / 0 / 2), dvojtip 10 / 02 / 12
        games = [["Zápas", [[["1", 2.1], ["0", 3.4], ["2", 3.3]]]], ["Dvojtip", [[["10", 1.3], ["12", 1.28], ["02", 1.67]]]],
                 ["1. polčas", [[["1", 2.8], ["0", 2.1], ["2", 3.9]]]]]
        mk = tipos.markets_of("soccer", "A", "B", games)
        self.assertEqual(mk["h2h"], {"home": 2.1, "draw": 3.4, "away": 3.3})
        self.assertEqual(mk["dc"], {"1X": 1.3, "12": 1.28, "X2": 1.67})
        self.assertEqual(mk["1h_h2h"], {"home": 2.8, "draw": 2.1, "away": 3.9})
        hk = tipos.markets_of("icehockey", "A", "B", [["Zápas", [[["1", 2.4], ["0", 4.2], ["2", 2.5]]]]])
        self.assertEqual(hk["h2h_regtime"], {"home": 2.4, "draw": 4.2, "away": 2.5})
        # zmiešané „X“ aj „0“ v jednom trhu = neznámy tvar, trh sa nepoužije
        self.assertNotIn("h2h", tipos.markets_of("soccer", "A", "B", [["Zápas", [[["1", 2.1], ["X", 3.4], ["0", 3.4], ["2", 3.3]]]]]))

    def test_hockey_regular_time_and_overtime(self):
        games = [["Zápas", [[["1", 2.67], ["X", 4.3], ["2", 2.31]]]], ["Dvojtip", [[["1X", 1.61], ["12", 1.2], ["X2", 1.46]]]],
                 ["Víťaz (vrátane predĺženia a nájazdov)", [[["1", 2.02], ["2", 1.77]]]],
                 ["Celkový počet gólov", [[["Pod (5.5)", 1.9], ["Nad (5.5)", 1.9]]]],
                 ["Počet gólov (vrátane predĺženia a nájazdov)", [[["Pod (5.5)", 2.0], ["Nad (5.5)", 1.8]]]],
                 ["Handicap", [[["Tím 1 (-1.5)", 3.16], ["Tím 2 (+1.5)", 1.3]]]],
                 ["Handicap (vrátane predĺženia a nájazdov)", [[["Tím 1 (+1.5)", 1.39], ["Tím 2 (-1.5)", 2.57]]]],
                 ["Stávka bez remízy", [[["1", 2.0], ["2", 1.72]]]]]
        mk = tipos.markets_of("icehockey", "Buffalo Sabres", "Tampa Bay Lightning", games)
        self.assertEqual(mk, {"h2h_regtime": {"home": 2.67, "draw": 4.3, "away": 2.31}, "dc": {"1X": 1.61, "12": 1.2, "X2": 1.46},
                              "h2h": {"home": 2.02, "away": 1.77}, "rt_totals_5.5": {"under": 1.9, "over": 1.9},
                              "totals_5.5": {"under": 2.0, "over": 1.8}, "rt_ah_-1.5": {"home": 3.16, "away": 1.3},
                              "ah_+1.5": {"home": 1.39, "away": 2.57}})

    def test_tennis(self):
        games = [["Víťaz zápasu", [[["1", 1.47], ["2", 2.69]]]], ["1. set - Víťaz", [[["1", 1.52], ["2", 2.32]]]],
                 ["2. set - Víťaz", [[["1", 1.53], ["2", 2.3]]]], ["Sety - Handicap", [[["Tím 1 (-1.5)", 2.19], ["Tím 2 (+1.5)", 1.61]]]]]
        self.assertEqual(tipos.markets_of("tennis", "Musetti Lorenzo", "Humbert Ugo", games),
                         {"h2h": {"home": 1.47, "away": 2.69}, "set1_h2h": {"home": 1.52, "away": 2.32}})


class Parse(unittest.TestCase):
    def soccer_list(self, ts, games=None, eid=9, name="Turecko - Belgicko", **kw):
        ev = event(eid, name, games if games is not None else [game("Zápas", [X12(4.0, 4.1, 1.83)])], **kw)
        return cap(LIST, {"CategoryID": "28"}, list_resp("Futbal", "Medzinárodný", "Liga národov UEFA", [ev]), ts)

    def soccer_detail(self, ts, main=(4.2, 4.0, 1.8), eid=9, name="Turecko - Belgicko"):
        ev = event(eid, name, [game("Zápas", [X12(*main)]), game("Celkový počet gólov", [OU(2.5, 2.4, 1.55)]),
                               game("Turecko celkový počet gólov", [OU(0.5, 3.2, 1.3)])])
        return cap(DETAIL, {"EventID": eid}, ext_resp("Futbal", "Medzinárodný", "Liga národov UEFA", ev), ts)

    def test_list_only(self):
        evs = tipos.parse([self.soccer_list(1000.0)])
        e = evs[0]
        self.assertEqual((e.id, e.sport, e.league, e.home, e.away), ("tipos:9", "soccer", "Medzinárodný / Liga národov UEFA", "Turecko", "Belgicko"))
        self.assertEqual(e.start, datetime.fromtimestamp(START_MS / 1000, tz=timezone.utc))
        q = e.markets["h2h"]["home"][0]
        self.assertEqual((q.bookmaker, q.price, q.link, q.updated, q.ref, q.origin), ("Tipos", 4.0, "https://tipkurz.etipos.sk/zapas/9", 1000.0, "9", "chrome"))

    def test_detail_adds_markets_newer_wins_main(self):
        e = tipos.parse([self.soccer_list(1000.0), self.soccer_detail(1010.0)])[0]
        self.assertEqual(prices(e, "h2h"), {"home": 4.2, "draw": 4.0, "away": 1.8})          # detail je novší
        self.assertEqual(e.markets["h2h"]["home"][0].updated, 1010.0)
        self.assertEqual(prices(e, "totals_2.5"), {"under": 2.4, "over": 1.55})
        self.assertEqual(prices(e, "home_totals_0.5"), {"under": 3.2, "over": 1.3})
        e = tipos.parse([self.soccer_detail(1010.0), self.soccer_list(1020.0)])[0]
        self.assertEqual(prices(e, "h2h"), {"home": 4.0, "draw": 4.1, "away": 1.83})         # zoznam je novší
        self.assertEqual(e.markets["h2h"]["home"][0].updated, 1020.0)
        self.assertEqual(e.markets["totals_2.5"]["over"][0].updated, 1010.0)                  # ostatné trhy majú čas detailu

    def test_newer_list_without_main_market_closes_it(self):
        e = tipos.parse([self.soccer_detail(1010.0), self.soccer_list(1020.0, games=[game("Zápas", [detail([("1", 4.0), ("2", 1.8)])])])])[0]
        self.assertNotIn("h2h", e.markets)                    # zoznam hlavný trh nemá úplný -> starší z detailu sa nepoužije
        self.assertIn("totals_2.5", e.markets)

    def test_event_missing_from_latest_list_is_gone(self):
        old = self.soccer_list(1000.0)
        new = self.soccer_list(1030.0, eid=10, name="Albánsko - Fínsko")
        evs = tipos.parse([old, self.soccer_detail(1010.0), new])
        self.assertEqual([e.id for e in evs], ["tipos:10"])

    def test_full_list_is_not_overridden_by_older_detail(self):
        # 12. 11. 2026: zoznam nesie aj ďalšie trhy (GameIds) – starší detail ich neprepíše, novší áno
        full = [game("Zápas", [X12(4.0, 4.1, 1.83)]), game("Celkový počet gólov", [OU(2.5, 2.2, 1.66)])]
        e = tipos.parse([self.soccer_detail(1010.0), self.soccer_list(1020.0, games=full)])[0]
        self.assertEqual(prices(e, "totals_2.5"), {"under": 2.2, "over": 1.66})
        self.assertEqual(e.markets["totals_2.5"]["over"][0].updated, 1020.0)
        self.assertEqual(e.markets["home_totals_0.5"]["over"][0].updated, 1010.0)             # čo zoznam nemá, ostáva z detailu
        e = tipos.parse([self.soccer_list(1020.0, games=full), self.soccer_detail(1030.0)])[0]
        self.assertEqual(prices(e, "totals_2.5"), {"under": 2.4, "over": 1.55})

    def test_synottip_uses_same_reader(self):
        from .providers import extension as ext
        url = "https://sport.synottip.sk/WebServices/Api/SportsBettingService.svc/GetWebStandardEvents"
        self.assertEqual(ext.book_of(url), "synottip")
        self.assertEqual(ext.book_of(url.replace("sport.synottip.sk", "tipkurz.etipos.sk")), "tipos")
        self.assertIsNone(ext.book_of("https://sport.synottip.sk/WebServices/Api/SportsBettingService.svc/GetLiveInitData"))
        c = dict(self.soccer_list(1000.0), url=url)
        e = ext.parse_synottip([c])[0]
        q = e.markets["h2h"]["home"][0]
        self.assertEqual((e.id, q.bookmaker, q.link, q.ref), ("synottip:9", "Synottip", "https://sport.synottip.sk/zapas/9", "9"))
        self.assertEqual(ext.parse_tipos([c])[0].markets["h2h"]["home"][0].bookmaker, "Tipos")

    def test_detail_of_other_name_is_ignored(self):
        # iný zápas pod rovnakým číslom (nemalo by nastať) sa s kurzami zo zoznamu nespojí
        e = tipos.parse([self.soccer_list(1000.0), self.soccer_detail(1010.0, name="Niekto - Iný")])[0]
        self.assertEqual(set(e.markets), {"h2h"})

    def test_live_and_odd_names_skipped(self):
        self.assertEqual(tipos.parse([self.soccer_list(1000.0, live=True)]), [])
        self.assertEqual(tipos.parse([self.soccer_list(1000.0, name="A - B - C")]), [])
        self.assertEqual(tipos.parse([self.soccer_list(1000.0, name="Bez pomlčky")]), [])

    def test_sports_are_separate_lists_and_tennis_names(self):
        ten = cap(LIST, {"CategoryID": "2"}, list_resp("Tenis", "ATP", "Štokholm", [
            event(20, "Musetti, Lorenzo - Humbert, Ugo", [game("Víťaz zápasu", [W12(1.47, 2.69)])])]), 1000.0)
        hok = cap(LIST, {"CategoryID": "31"}, list_resp("Hokej", "USA", "NHL", [
            event(30, "Buffalo Sabres - Tampa Bay Lightning", [game("Zápas", [X12(2.67, 4.3, 2.31)])])]), 1001.0)
        other = cap(LIST, {"CategoryID": "5"}, list_resp("Basketbal", "USA", "NBA", [event(40, "A - B", [game("Víťaz zápasu", [W12(1.5, 2.5)])])]), 1002.0)
        evs = {e.id: e for e in tipos.parse([self.soccer_list(999.0), ten, hok, other])}
        self.assertEqual(set(evs), {"tipos:9", "tipos:20", "tipos:30"})            # šport, ktorý nepoznáme, sa nečíta
        self.assertEqual((evs["tipos:20"].home, evs["tipos:20"].away), ("Musetti Lorenzo", "Humbert Ugo"))
        self.assertEqual(prices(evs["tipos:30"], "h2h_regtime"), {"home": 2.67, "draw": 4.3, "away": 2.31})
        self.assertNotIn("h2h", evs["tipos:30"].markets)

    def test_matches_other_bookmakers_and_makes_surebet(self):
        tip = tipos.parse([self.soccer_list(time.time(), games=[game("Zápas", [X12(4.6, 4.1, 1.83)])])])
        other = Event("nike:1", "soccer", "", "Turecko", "Belgicko", datetime.fromtimestamp(START_MS / 1000, tz=timezone.utc))
        for o, p in (("home", 3.9), ("draw", 4.4), ("away", 1.95)):
            other.add_quote("h2h", o, Quote("NikeSK", p, None, time.time()))
        merged = merge_sources([tip, [other]])
        self.assertEqual(len(merged), 1)
        sb = arbitrage.find_surebets(merged, 100, 0.5)
        self.assertEqual([(l.bookmaker, l.outcome) for l in sb[0].legs], [("Tipos", "home"), ("NikeSK", "draw"), ("NikeSK", "away")])


class Save(unittest.TestCase):
    def setUp(self):
        self._root, self._tmp = ext.ROOT, tempfile.TemporaryDirectory()
        ext.ROOT = Path(self._tmp.name)
        ext._LATEST_CAPTURE.clear()

    def tearDown(self):
        ext.ROOT = self._root
        self._tmp.cleanup()

    def test_url_rules(self):
        self.assertEqual(ext.book_of(LIST), "tipos")
        self.assertEqual(ext.book_of(DETAIL), "tipos")
        self.assertIsNone(ext.book_of(API + "GetLIPEvtsDsk"))
        self.assertIsNone(ext.book_of("https://tipkurz.etipos.sk/WebServices/ApiSession/SportsBettingSessionService.svc/GetLiveInitData"))
        self.assertIsNone(ext.book_of("https://zly.example/WebServices/Api/SportsBettingService.svc/GetWebStandardEvents"))

    def test_save_decodes_and_never_stores_request_body(self):
        b64 = list_resp("Futbal", "Medzinárodný", "Liga", [event(9, "Turecko - Belgicko", [game("Zápas", [X12(4.0, 4.1, 1.83)])])])
        ok = ext.save_capture({"url": LIST, "body": json.dumps({"CategoryID": "28", "Token": "tajny-kluc-stranky", "Top": 1000}),
                               "data": {"ReturnValue": b64, "Token": "tajny-kluc-stranky"}, "captured_at": time.time()})
        self.assertTrue(ok)
        files = list((ext.ROOT / "tipos").glob("*.json"))
        self.assertEqual(len(files), 1)
        raw = files[0].read_text(encoding="utf-8")
        self.assertNotIn("tajny-kluc-stranky", raw)
        self.assertNotIn("ReturnValue", raw)
        saved = json.loads(raw)
        self.assertEqual(saved["body"], '{"CategoryID": "28"}')
        self.assertEqual(saved["data"]["events"][0]["name"], "Turecko - Belgicko")
        # rovnaký šport = ten istý súbor (aj keď sa zvyšok tela líši); iný šport a detail = ďalšie súbory
        ext.save_capture({"url": LIST, "body": json.dumps({"CategoryID": "28"}), "data": {"ReturnValue": b64}, "captured_at": time.time()})
        ext.save_capture({"url": LIST, "body": json.dumps({"CategoryID": "31"}), "data": {"ReturnValue": b64}, "captured_at": time.time()})
        det = ext_resp("Futbal", "Medzinárodný", "Liga", event(9, "Turecko - Belgicko", [game("Zápas", [X12(4.0, 4.1, 1.83)])]))
        ext.save_capture({"url": DETAIL, "body": json.dumps({"EventID": 9}), "data": {"ReturnValue": det}, "captured_at": time.time()})
        self.assertEqual(len(list((ext.ROOT / "tipos").glob("*.json"))), 3)
        self.assertFalse(ext.save_capture({"url": LIST, "body": None, "data": {"ReturnValue": "%%%"}, "captured_at": time.time()}))
        self.assertFalse(ext.save_capture({"url": LIST, "body": None, "data": {"Result": 0}, "captured_at": time.time()}))

    def test_feed_and_collector_reports(self):
        ev = event(9, "Turecko - Belgicko", [game("Zápas", [X12(4.0, 4.1, 1.83)])])
        ext.save_capture({"url": LIST, "body": json.dumps({"CategoryID": "28"}), "data": {"ReturnValue": list_resp("Futbal", "X", "Y", [ev])},
                          "captured_at": time.time()})
        feed = ext.ExtensionFeed("tipos", 10, 32)
        evs = feed.fetch()
        self.assertEqual([(e.id, e.home) for e in evs], [("tipos:9", "Turecko")])
        self.assertEqual(feed.name, "Tipos (rozšírenie)")
        self.assertTrue(ext.save_capture({"url": "https://tipkurz.etipos.sk/__surebet_state", "data": {"site": "tipos", "tab": "automat", "ok": 5}}))
        self.assertIn("tipos", json.loads((ext.ROOT / "collector_state.json").read_text()))
        self.assertTrue(ext.save_capture({"url": "https://tipkurz.etipos.sk/__surebet_blocked", "data": {"status": 429}}))
        self.assertEqual(ext.status()["tipos"]["blocked"]["status"], 429)


if __name__ == "__main__":
    unittest.main()
