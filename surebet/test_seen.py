"""Záznam všetkých nájdených surebetov (surebet/seen.py)."""
import tempfile
import unittest
from pathlib import Path

from surebet.seen import Observer, load, summary


def sb(key, profit, upd=None, **kw):
    return dict({"key": key, "profit": profit, "home": "A", "away": "B", "sport": "soccer", "market": "O/U 2.5", "start": "x",
                 "legs": [{"bookmaker": "NikeSK", "outcome": "over", "price": 2.1, "updated": upd},
                          {"bookmaker": "TipsportCZ", "outcome": "under", "price": 2.0, "updated": None}]}, **kw)


class SeenTest(unittest.TestCase):
    def test_lifecycle_and_report(self):
        with tempfile.TemporaryDirectory() as d:
            f, o = Path(d) / "s.jsonl", Path(d) / "o.json"
            ob = Observer(f, o)
            t = 1_000_000.0
            self.assertEqual(ob.update([sb("k1", 2.0, t - 30), sb("k2", 4.0), sb("live", 9, live=True)], t), 0)
            self.assertEqual(set(ob.open), {"k1", "k2"})
            ob.update([sb("k1", 3.5, t - 5)], t + 10)             # k2 chýba 10 s – ešte žije (jeden vynechaný sken ho nezavrie)
            self.assertIn("k2", ob.open)
            ob.update([sb("k1", 1.5, t)], t + 16)
            rows = load(f, o, now=t + 16)
            self.assertEqual({r["key"] for r in rows if r.get("alive")}, {"k1", "k2"})
            self.assertEqual(ob.update([sb("k1", 1.5, t)], t + 25), 1)   # k2 nevidený 25 s -> zapísaný
            ob.update([], t + 60)
            rows = load(f, o, now=t + 60)
            self.assertEqual(len(rows), 2)
            k1 = next(r for r in rows if r["key"] == "k1")
            self.assertEqual((k1["max"], k1["min"], k1["scans"], k1["dur"]), (3.5, 1.5, 4, 25))
            self.assertEqual(k1["legs"][0], {"b": "NikeSK", "o": "over", "p": 2.1, "age": 15})   # nohy z chvíle najvyššieho zisku
            self.assertIsNone(k1["legs"][1]["age"])
            s = summary(rows, hours=1, now=t + 60)
            self.assertEqual((s["count"], s["ge3"], s["ge5"]), (2, 2, 0))
            self.assertEqual(s["pairs"], {"NikeSK+TipsportCZ": 2})
            self.assertEqual(summary(rows, hours=1, min_profit=3.8, now=t + 60)["count"], 1)
            self.assertEqual(summary(rows, hours=1, min_dur=20, now=t + 60)["count"], 1)
            self.assertEqual(summary(rows, hours=1, now=t + 7200)["count"], 0)

    def test_broken_file_is_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "s.jsonl"
            f.write_text('{"key": "a", "max": 3, "last": 5, "first": 1, "dur": 4, "legs": []}\nxx\n', encoding="utf-8")
            self.assertEqual(len(load(f, Path(d) / "none.json", now=10)), 1)


class FirstScanTest(unittest.TestCase):
    def test_other_sources_do_not_delay_first_scan(self):
        import time
        from surebet import main

        class Src:
            def __init__(self, delay, group):
                self.delay, self.group, self.name = delay, group, group
            def fetch(self):
                time.sleep(self.delay)
                return [self.group]
        old = main.FIRST_SCAN_WAIT_OTHER
        main.FIRST_SCAN_WAIT_OTHER = 0.3
        try:
            feed = main.BackgroundFeed([Src(0.05, "ext-nike"), Src(30, "pulsescore")])
            t = time.time()
            res = feed.fetch_all()
            self.assertLess(time.time() - t, 3)
            self.assertEqual(res[0], ["ext-nike"])
        finally:
            main.FIRST_SCAN_WAIT_OTHER = old


class AlertsTest(unittest.TestCase):
    def test_down_remind_recover_block(self):
        from surebet.alerts import evaluate
        st, t = {}, 1_000_000.0
        ok = {"nike": {"last": t - 10}, "doxxbet": {"last": t - 10}, "fortuna": {"last": 0}}
        self.assertEqual(evaluate(ok, st, t, 300), [])
        down = {"nike": {"last": t - 10}, "doxxbet": {"last": t - 10}}
        m = evaluate(down, st, t + 400, 300)                         # obe 410 s bez dát
        self.assertEqual(len(m), 2)
        self.assertTrue(all(x.startswith("⚠️") for x in m))
        self.assertEqual(evaluate(down, st, t + 500, 300), [])        # to isté znova nie
        self.assertEqual(len(evaluate(down, st, t + 400 + 3 * 3600 + 5, 300)), 2)   # pripomienka po 3 h
        back = {"nike": {"last": t + 20000}, "doxxbet": {"last": t - 10, "blocked": {"at": 5.0, "status": 403}}}
        m = evaluate(back, st, t + 20010, 300)
        self.assertTrue(any(x.startswith("✅") and "Niké" in x for x in m))
        self.assertTrue(any(x.startswith("⛔") and "DOXXbet" in x and "403" in x for x in m))
        self.assertEqual([x for x in evaluate(back, st, t + 20020, 300) if "⛔" in x or "✅" in x], [])
        self.assertNotIn("down_at", st["nike"])


class PulseScoreOffTest(unittest.TestCase):
    def test_no_pulsescore_sources_when_off(self):
        from unittest.mock import patch
        from surebet import config, main
        kw = dict(PROVIDERS=["pulsescore", "bet365", "bet365detail", "extension"], EXTENSION_BOOKS=["fortuna", "nike", "doxxbet"],
                  PULSESCORE_BOOKS=["orbitxch", "chance"], PULSESCORE_KEY="test", BET365_CHROME_HYBRID=True, HYBRID_ENABLED=False,
                  HYBRID_SHADOW=False, CRYPTO_BOOKS=[], MARKET_FETCH=[], TIPSPORT_WEB_FEED=True)
        with patch.multiple(config, PULSESCORE_OFF=True, TIPOS_FEED=True, SYNOTTIP_FEED=True, **kw):
            off = main.build_providers(False)
        with patch.multiple(config, PULSESCORE_OFF=False, TIPOS_FEED=True, SYNOTTIP_FEED=True, **kw):
            on = main.build_providers(False)
        with patch.multiple(config, PULSESCORE_OFF=True, TIPOS_FEED=False, SYNOTTIP_FEED=False, STAKE_FEED=False, **kw):
            no_tipos = main.build_providers(False)
        self.assertEqual([p.group for p in off], ["ext-fortuna", "ext-nike", "ext-doxxbet", "ext-tipsport", "ext-tipos", "ext-synottip", "ext-stake"])
        self.assertEqual([p.group for p in no_tipos], ["ext-fortuna", "ext-nike", "ext-doxxbet", "ext-tipsport"])   # TIPOS_FEED=0 = návrat
        self.assertGreater(len(on), len(off))


if __name__ == "__main__":
    unittest.main()
