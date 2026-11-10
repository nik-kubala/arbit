"""Overenie Bet365 v Chrome pred odoslaním tipu: žiadosť -> prednostný cieľ -> čerstvý kurz zo stránky."""
import json
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from surebet import bet365_chrome as bc
from surebet import config, main
from surebet.arbitrage import find_surebets
from surebet.models import Event, Quote
from surebet.providers import extension as ext

FI = "204375279"
LINK = f"https://www.365365104.com/#/AC/B1/C1/D8/E{FI}/F3/I1/"


def surebet(start):
    ev = Event(id="e", sport="soccer", league="L", home="Alpha FC", away="Beta United", start=start)
    now = time.time()
    for o, p in (("home", 3.25), ("draw", 3.3), ("away", 2.2)):
        ev.add_quote("h2h", o, Quote("Bet365", p, LINK, None, origin="pulsescore"))
    ev.add_quote("h2h", "draw", Quote("TipsportCZ", 4.4, None, now))
    ev.add_quote("h2h", "away", Quote("TipsportCZ", 3.9, None, now))
    return next(s for s in find_surebets([ev], 100, 1, 50) if any(l.bookmaker == "Bet365" for l in s.legs))


class VerifyTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.p = [mock.patch.object(ext, "ROOT", self.root), mock.patch.object(bc, "runner_alive", lambda now=None, max_age=30: True)]
        for p in self.p:
            p.start()
        ext._PARSED.clear()
        main._B365_PEND.clear()
        self.start = (datetime.now(timezone.utc) + timedelta(hours=6)).replace(second=0, microsecond=0)

    def tearDown(self):
        for p in self.p:
            p.stop()
        self.dir.cleanup()

    def capture(self, home_price):
        local = self.start.astimezone(bc._TZ)
        months = ("jan", "feb", "mar", "apr", "máj", "jún", "júl", "aug", "sep", "okt", "nov", "dec")
        now = time.time()
        data = {"schema": "bet365-dom-v1", "sport": "soccer", "event_id": FI, "home": "Alpha FC", "away": "Beta United",
                "date_label": f"{local.day} {months[local.month-1]} {local:%H:%M}",
                "markets": [{"key": "h2h", "outcomes": {"home": home_price, "draw": 3.3, "away": 2.2}, "observed_at": now}]}
        (self.root / "bet365").mkdir(exist_ok=True)
        (self.root / "bet365" / "c.json").write_text(json.dumps({"ts": now, "url": LINK, "data": data}), encoding="utf-8")
        ext._PARSED.clear()

    def test_request_then_verified_or_rejected(self):
        sb = surebet(self.start)
        (self.root / "wanted.json").write_text(json.dumps({"at": 1, "bet365": {"enabled": True, "targets": []}}), encoding="utf-8")
        st, _, _ = main._bet365_web_check(sb)
        self.assertEqual(st, "wait")
        wanted = json.loads((self.root / "wanted.json").read_text(encoding="utf-8"))
        self.assertEqual(wanted["bet365"]["verify"][0]["event_id"], FI)      # prednostný cieľ hneď v pláne
        self.assertEqual(wanted["bet365"]["verify"][0]["markets"], ["h2h"])
        self.assertEqual(main._bet365_web_check(sb)[0], "wait")               # stránka ešte neprišla
        self.capture(3.25)
        st, out, note = main._bet365_web_check(sb)
        self.assertEqual(st, "ok")
        self.assertIn("overený priamo na stránke", note)
        self.assertTrue(all(l.updated for l in out.legs if l.bookmaker == "Bet365"))
        self.capture(1.5)                                                     # skutočný kurz je nižší -> surebet neplatí
        self.assertEqual(main._bet365_web_check(sb)[0], "reject")

    def test_skip_when_runner_off_or_other_sport(self):
        sb = surebet(self.start)
        main._B365_NORUN.clear()
        with mock.patch.object(bc, "runner_alive", lambda now=None, max_age=30: False), mock.patch.object(main, "_STARTED", 0):
            st, _, note = main._bet365_web_check(sb)
            self.assertEqual(st, "skip")                    # automat dlho nebeží -> hneď s varovaním
            self.assertIn("nebeží", note)
        main._B365_NORUN.clear()
        with mock.patch.object(bc, "runner_alive", lambda now=None, max_age=30: max_age > 30):
            self.assertEqual(main._bet365_web_check(sb)[0], "wait")      # bežal pred chvíľou (reštart) -> počkať
            main._B365_NORUN[FI] -= config.BET365_RUNNER_GRACE_SEC + 1
            self.assertEqual(main._bet365_web_check(sb)[0], "skip")      # nevrátil sa -> s varovaním
        main._B365_NORUN.clear()
        sb.event.sport = "tennis"
        self.assertEqual(main._bet365_web_check(sb)[0], "skip")

    def test_timeout_sends_with_warning(self):
        sb = surebet(self.start)
        self.assertEqual(main._bet365_web_check(sb)[0], "wait")
        main._B365_PEND[FI] -= config.BET365_WEB_WAIT + 1
        st, _, note = main._bet365_web_check(sb)
        self.assertEqual(st, "skip")
        self.assertIn("nestihol", note)


class TennisVerifyTest(VerifyTest):
    TLINK = "https://www.365365104.com/?affiliate=x#/AC/B13/C21183788/D8/E204375279/F8/I0/"

    def tsb(self):
        ev = Event(id="t", sport="tennis", league="ITF", home="Preston Janae", away="Brace Cadence",
                   start=self.start + timedelta(hours=3))            # iný čas než na Bet365 – pri tenise bežné
        now = time.time()
        ev.add_quote("h2h", "away", Quote("Bet365", 3.25, self.TLINK, None, origin="pulsescore"))
        ev.add_quote("h2h", "home", Quote("Bet365", 1.33, self.TLINK, None, origin="pulsescore"))
        ev.add_quote("h2h", "home", Quote("TipsportCZ", 1.53, None, now))
        ev.add_quote("h2h", "away", Quote("TipsportCZ", 2.4, None, now))
        return next(s for s in find_surebets([ev], 100, 1, 50) if any(l.bookmaker == "Bet365" for l in s.legs))

    def tcap(self, brace, preston):
        now = time.time()
        data = {"schema": "bet365-dom-v1", "sport": "tennis", "event_id": FI, "home": "Cadence Brace", "away": "Janae Preston",
                "date_label": "11 nov 16:00", "markets": [{"key": "h2h", "outcomes": {"home": brace, "away": preston}, "observed_at": now}]}
        (self.root / "bet365").mkdir(exist_ok=True)
        (self.root / "bet365" / "t.json").write_text(json.dumps({"ts": now, "url": self.TLINK.replace("?affiliate=x", ""), "data": data}), encoding="utf-8")
        ext._PARSED.clear()

    def test_tennis_stale_price_rejected(self):
        """10. 11.: PulseScore 3.25, na stránke 2.75 -> tip sa nepošle. Hráči sú na Bet365 v opačnom poradí."""
        sb = self.tsb()
        (self.root / "wanted.json").write_text(json.dumps({"at": 1, "bet365": {"enabled": True, "targets": []}}), encoding="utf-8")
        self.assertEqual(main._bet365_web_check(sb)[0], "wait")
        v = json.loads((self.root / "wanted.json").read_text(encoding="utf-8"))["bet365"]["verify"][0]
        self.assertEqual((v["sport"], v["comp"], v["event_id"]), ("tennis", "21183788", FI))
        self.tcap(2.75, 1.40)
        self.assertEqual(main._bet365_web_check(sb)[0], "reject")
        self.tcap(3.25, 1.33)
        st, out, note = main._bet365_web_check(sb)
        self.assertEqual(st, "ok")
        self.assertEqual(next(l.price for l in out.legs if l.bookmaker == "Bet365"), 3.25)

    def test_unavailable_page_rejects(self):
        """Taka Yua – Lomakin 10. 11.: Bet365 zápas neponúka („stránka už nie je k dispozícii“) -> tip sa nepošle."""
        sb = self.tsb()
        self.assertEqual(main._bet365_web_check(sb)[0], "wait")
        url = self.TLINK.replace("?affiliate=x", "")
        self.assertTrue(ext.save_capture({"url": url, "captured_at": time.time(), "data": {"schema": "bet365-unavailable-v1", "event_id": FI}}))
        ext._PARSED.clear()
        st, _, note = main._bet365_web_check(sb)
        self.assertEqual(st, "skip")                       # predvolene: poslať s varovaním (odkaz z PulseScore býva mŕtvy)
        self.assertIn("ručne", note)
        with mock.patch.object(config, "BET365_UNAVAILABLE_REJECT", True):
            self.assertEqual(main._bet365_web_check(sb)[0], "reject")

    def test_tennis_capture_is_saved(self):
        data = {"schema": "bet365-dom-v1", "sport": "tennis", "event_id": FI, "home": "A B", "away": "C D", "date_label": "11 nov 16:00",
                "markets": [{"key": "h2h", "outcomes": {"home": 2.0, "away": 1.8}, "observed_at": time.time()}]}
        self.assertTrue(ext.save_capture({"url": self.TLINK.replace("?affiliate=x", ""), "captured_at": time.time(), "data": data}))

    def test_request_then_verified_or_rejected(self):
        pass

    def test_skip_when_runner_off_or_other_sport(self):
        pass

    def test_timeout_sends_with_warning(self):
        pass



class VolleyballVerifyTest(TennisVerifyTest):
    """10. 11. 2026: Hyundai Hillstate – GS Caltex, PulseScore Bet365 1.80, stránka 1.66 -> tip šiel von so zlým kurzom."""
    VLINK = "https://www.365365104.com/#/AC/B91/C21181839/D19/E204375279/F19/"

    def vsb(self):
        ev = Event(id="v", sport="volleyball", league="Korea V-League (W)", home="Hyundai Hillstate (W)", away="GS Caltex (W)",
                   start=self.start)
        now = time.time()
        ev.add_quote("h2h", "home", Quote("Bet365", 1.80, self.VLINK, None, origin="pulsescore"))
        ev.add_quote("h2h", "away", Quote("Bet365", 1.90, self.VLINK, None, origin="pulsescore"))
        ev.add_quote("h2h", "home", Quote("Nike", 1.6, None, now))
        ev.add_quote("h2h", "away", Quote("Nike", 2.6, None, now))
        return next(s for s in find_surebets([ev], 100, 1, 50) if any(l.bookmaker == "Bet365" for l in s.legs))

    def vcap(self, home, away):
        now = time.time()
        data = {"schema": "bet365-dom-v1", "sport": "volleyball", "event_id": FI, "home": "Hyundai Hillstate (W)", "away": "GS Caltex (W)",
                "date_label": self.start.astimezone().strftime("%d %b %H:%M").lower(),
                "markets": [{"key": "h2h", "outcomes": {"home": home, "away": away}, "observed_at": now}]}
        self.assertTrue(ext.save_capture({"url": self.VLINK, "captured_at": now, "data": data}))
        ext._PARSED.clear()

    def test_volleyball_stale_price_rejected(self):
        sb = self.vsb()
        self.assertEqual(next(l.price for l in sb.legs if l.bookmaker == "Bet365"), 1.80)
        (self.root / "wanted.json").write_text(json.dumps({"at": 1, "bet365": {"enabled": True, "targets": []}}), encoding="utf-8")
        self.assertEqual(main._bet365_web_check(sb)[0], "wait")
        v = json.loads((self.root / "wanted.json").read_text(encoding="utf-8"))["bet365"]["verify"][0]
        self.assertEqual((v["sport"], v["comp"], v["event_id"]), ("volleyball", "21181839", FI))
        self.vcap(1.66, 2.10)                                   # skutočný kurz -> surebet neplatí
        self.assertEqual(main._bet365_web_check(sb)[0], "reject")
        self.vcap(1.80, 1.90)
        st, out, note = main._bet365_web_check(sb)
        self.assertEqual(st, "ok")
        self.assertIn("overený priamo na stránke", note)

    def test_volleyball_sets_market_not_verified(self):
        self.assertIsNone(bc.validate({"schema": "bet365-dom-v1", "sport": "tennis", "event_id": FI, "home": "A", "away": "B",
                                       "date_label": "11 nov 16:00", "markets": []}, self.VLINK, time.time()))

    def test_tennis_stale_price_rejected(self):
        pass

    def test_unavailable_page_rejects(self):
        pass

    def test_tennis_capture_is_saved(self):
        pass


if __name__ == "__main__":
    unittest.main()
