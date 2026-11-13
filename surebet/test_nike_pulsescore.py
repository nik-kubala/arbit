"""Niké(SK) z PulseScore: python -m unittest surebet.test_nike_pulsescore."""
import unittest
from unittest.mock import patch

from . import config
from .providers.fortuna_pulsescore import parse_nike
from .providers.pulsescore import SK_BOOKS, BOOK_NAMES


def mk(canon, period, pairs, line=None):
    return {"canonicalMarket": canon, "period": period, "isActive": True, "suspended": False,
            "selections": [{"canonicalOutcome": o, "odds": p, "isActive": True,
                            **({"line": line} if line is not None else {})} for o, p in pairs]}


def ev(markets, **kw):
    base = {"eventId": "1015992407", "home": "Dunajska Streda", "away": "KFC Komarno", "live": False,
            "startTime": "2030-01-01T12:00:00Z", "updatedAt": "2026-11-13T10:00:00Z", "markets": markets}
    base.update(kw)
    return base


class NikeTests(unittest.TestCase):
    def test_identity_and_registration(self):
        self.assertIn("nike-sk", SK_BOOKS)
        self.assertEqual(BOOK_NAMES["nike-sk"], "NikeSK")

    def test_match_result_and_double_chance(self):
        e = parse_nike(ev([mk("MATCH_RESULT", "FULL_TIME", [("HOME", 1.42), ("DRAW", 4.6), ("AWAY", 6.2)]),
                           mk("DOUBLE_CHANCE", "FULL_TIME", [("HOME_DRAW", 1.1), ("DRAW_AWAY", 2.5), ("HOME_AWAY", 1.2)])]), "soccer")
        self.assertIsNotNone(e)
        self.assertIn("h2h", e.markets)
        self.assertEqual(e.markets["h2h"]["home"][0].bookmaker, "NikeSK")
        self.assertTrue(e.markets["h2h"]["home"][0].link.startswith("https://www.nike.sk/"))

    def test_european_handicap_is_ignored(self):
        e = parse_nike(ev([mk("MATCH_RESULT", "FULL_TIME", [("HOME", 2.0), ("DRAW", 3.3), ("AWAY", 3.6)]),
                           mk("EUROPEAN_HANDICAP", "FULL_TIME", [("HOME", 5.0), ("DRAW", 4.0), ("AWAY", 1.3)], line=-1)]), "soccer")
        self.assertEqual([k for k in e.markets if k.startswith(("ah_", "eh_", "handicap"))], [])

    def test_live_and_suspended_ignored(self):
        self.assertIsNone(parse_nike(ev([mk("MATCH_RESULT", "FULL_TIME", [("HOME", 2.0), ("AWAY", 1.9)])], live=True), "soccer"))
        m = mk("MATCH_RESULT", "FULL_TIME", [("HOME", 2.0), ("DRAW", 3.0), ("AWAY", 4.0)]); m["suspended"] = True
        e = parse_nike(ev([m]), "soccer")
        self.assertTrue(e is None or not e.markets.get("h2h"))

    def test_nike_pulsescore_replaces_chrome_source(self):
        from .main import build_providers
        base = dict(PROVIDERS=["extension"], PULSESCORE_KEY="test", EXTENSION_BOOKS=["nike", "doxxbet"],
                    TIPSPORT_EVENTS_API=True, CRYPTO_BOOKS=[], HYBRID_ENABLED=False)
        with patch.multiple(config, PULSESCORE_BOOKS=["nike-sk"], **base):
            books = [getattr(p.provider, "book", "") for p in build_providers(False)]
        self.assertIn("nike-sk", books); self.assertNotIn("nike", books); self.assertIn("doxxbet", books)
        with patch.multiple(config, PULSESCORE_BOOKS=[], **base):
            books = [getattr(p.provider, "book", "") for p in build_providers(False)]
        self.assertIn("nike", books); self.assertNotIn("nike-sk", books)


if __name__ == "__main__":
    unittest.main()
