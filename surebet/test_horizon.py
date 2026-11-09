"""Sedemdňový horizont a priorita blízkych zápasov; bez siete."""
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from .providers.pulsescore import PulseScoreBook


NOW = 1_800_000_000


def raw(eid, hours):
    return {"eventId": eid, "home": eid + " home", "away": eid + " away", "live": False,
            "startTime": datetime.fromtimestamp(NOW + hours * 3600, tz=timezone.utc).isoformat(),
            "updatedAt": datetime.fromtimestamp(NOW, tz=timezone.utc).isoformat(),
            "markets": [{"canonicalMarket": "MATCH_RESULT", "period": "FULL_TIME",
                         "selections": [{"canonicalOutcome": "HOME", "odds": 2.1},
                                        {"canonicalOutcome": "AWAY", "odds": 2.1}]}]}


class HorizonTests(unittest.TestCase):
    def client(self, max_pages=10):
        return PulseScoreBook("test", "stake", ["tennis"], max_pages=max_pages,
                              near_hours=32, far_interval_sec=300, max_hours=168)

    def test_seven_days_kept_and_far_pages_not_requested_each_round(self):
        c = self.client()
        pages = {1: {"events": [raw("near", 2)], "hasNextPage": True},
                 2: {"events": [raw("three-days", 72)], "hasNextPage": True},
                 3: {"events": [raw("seven-days", 168), raw("beyond", 169)], "hasNextPage": False}}
        with patch("surebet.providers.pulsescore.time.time", return_value=NOW) as clock, \
                patch.object(c, "_get", side_effect=lambda path, **kw: pages[kw["page"]]) as get:
            full = c.fetch()
            self.assertEqual({e.id for e in full}, {"ps-stake:near", "ps-stake:three-days", "ps-stake:seven-days"})
            self.assertEqual(get.call_count, 3)
            clock.return_value = NOW + 30
            get.reset_mock()
            near = c.fetch()
            self.assertEqual(get.call_count, 2)  # prvá vzdialená strana určí hranicu; ďalšie netreba
            self.assertIn("ps-stake:seven-days", {e.id for e in near})
            clock.return_value = NOW + 300
            get.reset_mock()
            c.fetch()
            self.assertEqual(get.call_count, 3)

    def test_page_limit_and_failure_do_not_delete_cached_far_events(self):
        c = self.client(max_pages=1)
        with patch("surebet.providers.pulsescore.time.time", return_value=NOW) as clock, \
                patch.object(c, "_get", return_value={"events": [raw("far", 80)], "hasNextPage": True}):
            first = c.fetch()
            self.assertEqual(len(first), 1)
            self.assertIsNone(c._last_full)
            self.assertEqual(c._far_retry_after, NOW + 60)
            clock.return_value = NOW + 30
            with patch.object(c, "_get", return_value=None):
                self.assertEqual(len(c.fetch()), 1)

    def test_started_and_outside_horizon_are_removed_from_cache(self):
        c = self.client()
        with patch("surebet.providers.pulsescore.time.time", return_value=NOW) as clock, \
                patch.object(c, "_get", return_value={"events": [raw("near", 1), raw("far", 72)], "hasNextPage": False}):
            self.assertEqual(len(c.fetch()), 2)
            clock.return_value = NOW + 2 * 3600
            with patch.object(c, "_get", return_value=None):
                self.assertEqual({e.id for e in c.fetch()}, {"ps-stake:far"})

    def test_factory_passes_far_schedule_to_tipsport_and_other_books(self):
        from . import config
        from .main import build_providers
        with patch.multiple(config, PROVIDERS=["pulsescore"], PULSESCORE_KEY="test", TIPSPORT_EVENTS_API=True,
                            PULSESCORE_BOOKS=["stake"], MAX_HOURS_AHEAD=168,
                            PULSESCORE_FAR_INTERVAL_SEC=300, PULSESCORE_NEAR_HOURS=32):
            providers = build_providers(False)
        self.assertEqual(len(providers), 2)
        for p in providers:
            self.assertEqual(p.provider.max_hours, 168)
            self.assertEqual(p.provider.far_interval_sec, 300)
            self.assertGreater(p.provider.near_hours, 0)


if __name__ == "__main__":
    unittest.main()
