"""Regresie Fortuna(SK): python -m unittest surebet.test_fortuna_pulsescore."""
import unittest
from unittest.mock import patch

from . import config
from .providers.fortuna_pulsescore import parse_doxxbet, parse_fortuna
from .providers.pulsescore import PulseScoreBook, PulseScoreEventDetail


def market(canon, period, pairs, line=None):
    return {"canonicalMarket": canon, "period": period, "isActive": True,
            "selections": [{"canonicalOutcome": outcome, "odds": price, "isActive": True,
                            **({"line": line if outcome != "AWAY" else -line} if line is not None else {})}
                           for outcome, price in pairs]}


def event(markets):
    return {"eventId": "ufo:mtch:test", "home": "Slovan", "away": "Kosice", "live": False,
            "startTime": "2030-01-01T12:00:00Z", "updatedAt": "2026-11-09T10:00:00Z",
            "slug": "/stavkovanie/futbal/slovensko/slovan-kosice", "markets": markets}


class DoxxbetTests(unittest.TestCase):
    def test_doxxbet_sk_uses_same_schema_and_identity(self):
        raw = event([market("MATCH_RESULT", "FULL_TIME", [("HOME", 2), ("DRAW", 3), ("AWAY", 4)]),
                     market("OVER_UNDER", "FULL_TIME", [("OVER", 2), ("UNDER", 2)], 2.5),
                     market("ASIAN_HANDICAP", "FULL_TIME", [("HOME", 2), ("AWAY", 2)], -1.5)])
        raw.update(eventId="81157869", slug="/sk/sportove-tipovanie-online/kurzy/futbal/x?event=81157869")
        parsed = parse_doxxbet(raw, "soccer")
        self.assertEqual(set(parsed.markets), {"h2h", "totals_2.5", "ah_-1.5"})
        for outs in parsed.markets.values():
            for quotes in outs.values():
                for q in quotes:
                    self.assertEqual((q.bookmaker, q.ref, q.origin), ("DOXXbet", "81157869", "pulsescore"))
                    self.assertTrue(q.link.startswith("https://www.doxxbet.sk/sk/"))

    def test_doxxbet_retired_event_and_hockey_regtime(self):
        retired = event([dict(market("MATCH_RESULT", "FULL_TIME", [("HOME", 2), ("DRAW", 3), ("AWAY", 4)]), isActive=False)])
        self.assertIsNone(parse_doxxbet(retired, "soccer"))
        hockey = parse_doxxbet(event([market("MATCH_RESULT", "REGULAR_TIME", [("HOME", 2), ("DRAW", 3), ("AWAY", 4)]),
                                      market("MATCH_RESULT", "FULL_TIME", [("HOME", 2), ("AWAY", 2)])]), "icehockey")
        self.assertEqual(set(hockey.markets), {"h2h", "h2h_regtime"})

    def test_factory_doxxbet_ps_replaces_chrome_unless_hybrid(self):
        from .main import build_providers
        base = dict(PROVIDERS=["extension"], PULSESCORE_KEY="test", EXTENSION_BOOKS=["nike", "doxxbet"],
                    TIPSPORT_EVENTS_API=True, CRYPTO_BOOKS=[])
        with patch.multiple(config, PULSESCORE_BOOKS=["doxxbet-sk"], HYBRID_ENABLED=False, **base):
            books = [getattr(p.provider, "book", "") for p in build_providers(False)]
        self.assertIn("doxxbet-sk", books); self.assertNotIn("doxxbet", books); self.assertIn("nike", books)
        with patch.multiple(config, PULSESCORE_BOOKS=[], HYBRID_ENABLED=True, **base):
            books = [getattr(p.provider, "book", "") for p in build_providers(False)]
        for b in ("doxxbet", "doxxbet-sk", "fortuna", "fortuna-sk", "nike"):
            self.assertIn(b, books)


class FortunaTests(unittest.TestCase):
    def test_soccer_halves_lines_links_and_identity(self):
        raw = event([
            market("MATCH_RESULT", "FULL_TIME", [("HOME", 2), ("DRAW", 3), ("AWAY", 4)]),
            market("HALF_TIME_RESULT", "FIRST_HALF", [("HOME", 2), ("DRAW", 3), ("AWAY", 4)]),
            market("HALF_TIME_OVER_UNDER", "FIRST_HALF", [("OVER", 2), ("UNDER", 2)], 0.5),
            market("ASIAN_HANDICAP", "FULL_TIME", [("HOME", 2), ("AWAY", 2)], -1.5),
            market("OVER_UNDER", "FULL_TIME", [("OVER", 2), ("UNDER", 2)], 2),
        ])
        parsed = parse_fortuna(raw, "soccer")
        self.assertEqual(set(parsed.markets), {"h2h", "1h_h2h", "1h_totals_0.5", "ah_-1.5"})
        self.assertEqual(parsed.sport, "soccer")
        for outs in parsed.markets.values():
            for quotes in outs.values():
                for q in quotes:
                    self.assertEqual(q.bookmaker, "FortunaSK")
                    self.assertEqual(q.ref, "ufo:mtch:test")
                    self.assertEqual(q.updated, 1794218400)
                    self.assertTrue(q.link.startswith("https://www.ifortuna.sk/stavkovanie/"))

    def test_hockey_regulation_and_overtime_are_separate(self):
        markets = []
        for period in ["REGULAR_TIME", "FULL_TIME"]:
            markets += [market("OVER_UNDER", period, [("OVER", 2), ("UNDER", 2)], 5.5),
                        market("ASIAN_HANDICAP", period, [("HOME", 2), ("AWAY", 2)], -1.5)]
        markets += [market("MATCH_RESULT", "REGULAR_TIME", [("HOME", 2), ("DRAW", 3), ("AWAY", 4)]),
                    market("MATCH_RESULT", "FULL_TIME", [("HOME", 2), ("AWAY", 2)]),
                    market("OVER_UNDER", "FIRST_HALF", [("OVER", 2), ("UNDER", 2)], 1.5)]
        parsed = parse_fortuna(event(markets), "icehockey")
        self.assertEqual(parsed.sport, "icehockey")
        self.assertEqual(set(parsed.markets), {"h2h", "h2h_regtime", "totals_5.5", "rt_totals_5.5",
                                               "ah_-1.5", "rt_ah_-1.5"})
        self.assertNotIn("draw", parsed.markets["h2h"])
        self.assertIn("draw", parsed.markets["h2h_regtime"])

    def test_volleyball_sets_never_points(self):
        parsed = parse_fortuna(event([
            market("MATCH_RESULT", "FULL_TIME", [("HOME", 2), ("AWAY", 2)]),
            market("TOTAL_SETS", "FULL_TIME", [("OVER", 2), ("UNDER", 2)], 4.5),
            market("SET_HANDICAP", "FULL_TIME", [("HOME", 2), ("AWAY", 2)], -1.5),
            market("OVER_UNDER", "FULL_TIME", [("OVER", 2), ("UNDER", 2)], 182.5),
            market("SET_WINNER", "FIRST_SET", [("HOME", 2), ("AWAY", 2)]),
        ]), "volleyball")
        self.assertEqual(set(parsed.markets), {"h2h", "sets_totals_4.5", "sets_ah_-1.5"})

    def test_inactive_locked_and_live_data_are_ignored(self):
        m = market("MATCH_RESULT", "FULL_TIME", [("HOME", 2), ("DRAW", 3), ("AWAY", 4)])
        self.assertIsNone(parse_fortuna(dict(event([m]), live=True), "soccer"))
        self.assertIsNone(parse_fortuna(event([dict(m, suspended=True)]), "soccer"))
        for s in m["selections"]:
            s["odds"] = 1
        self.assertIsNone(parse_fortuna(event([m]), "soccer"))

    def test_tennis_winner_and_link_safety(self):
        raw = event([market("MATCH_RESULT", "FULL_TIME", [("HOME", 2), ("AWAY", 2)])])
        raw["slug"] = "https://external.invalid/"
        parsed = parse_fortuna(raw, "tennis")
        self.assertEqual(set(parsed.markets), {"h2h"})
        self.assertEqual(parsed.markets["h2h"]["home"][0].link, "https://www.ifortuna.sk/stavkovanie")

    def test_config_switches_only_fortuna_and_uses_its_own_endpoint(self):
        from .main import build_providers
        with patch.multiple(config, PROVIDERS=["extension", "fortuna"], EXTENSION_BOOKS=["fortuna", "nike", "doxxbet"], TIPSPORT_WEB_FEED=False,
                            TIPOS_FEED=False, SYNOTTIP_FEED=False, STAKE_FEED=False,
                            PULSESCORE_BOOKS=["fortuna-sk"], PULSESCORE_KEY="test",
                            PULSESCORE_BOOKS_SPORTS=["soccer"], MAX_HOURS_AHEAD=0):
            providers = build_providers(False)
        self.assertEqual(len(providers), 3)
        self.assertEqual([p.provider.book for p in providers], ["nike", "doxxbet", "fortuna-sk"])
        client = providers[-1].provider
        payload = {"events": [event([market("MATCH_RESULT", "FULL_TIME", [("HOME", 2), ("DRAW", 3), ("AWAY", 4)])])],
                   "hasNextPage": False}
        with patch.object(client, "_get", return_value=payload):
            fetched = client.fetch()
        self.assertEqual(fetched[0].markets["h2h"]["home"][0].bookmaker, "FortunaSK")
        response = type("Response", (), {"status_code": 200})()
        with patch("surebet.providers.pulsescore.RateLimiter.wait"), patch.object(client.session, "get", return_value=response) as get, \
                patch("surebet.providers.pulsescore.fast_json", return_value=payload):
            client._get("/soccer/events", page=1, limit=30)
        self.assertEqual(get.call_args.args[0], "https://api.pulsescore.net/api/fortuna-sk/soccer/events")

    def test_detail_verification_uses_the_same_hockey_mapping(self):
        raw = event([market("OVER_UNDER", "REGULAR_TIME", [("OVER", 2), ("UNDER", 2)], 5.5)])
        verifier = PulseScoreEventDetail("test")
        with patch.object(PulseScoreBook, "_get", return_value={"data": raw}):
            parsed = verifier.get("FortunaSK", "icehockey", raw["eventId"])
        self.assertEqual(set(parsed.markets), {"rt_totals_5.5"})

    def test_same_fortuna_from_two_sources_cannot_form_an_arbitrage(self):
        from .arbitrage import find_surebets
        from .matcher import merge_sources
        m = market("MATCH_RESULT", "FULL_TIME", [("HOME", 3), ("AWAY", 3)])
        a = parse_fortuna(event([m]), "tennis")
        b = parse_fortuna(event([m]), "tennis")
        self.assertEqual(find_surebets(merge_sources([[a], [b]]), 100, 1, 100), [])


if __name__ == "__main__":
    unittest.main()
