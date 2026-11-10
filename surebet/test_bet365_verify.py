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
        with mock.patch.object(bc, "runner_alive", lambda now=None, max_age=30: False):
            self.assertEqual(main._bet365_web_check(sb)[0], "skip")
        sb.event.sport = "tennis"
        self.assertEqual(main._bet365_web_check(sb)[0], "skip")

    def test_timeout_sends_with_warning(self):
        sb = surebet(self.start)
        self.assertEqual(main._bet365_web_check(sb)[0], "wait")
        main._B365_PEND[FI] -= config.BET365_WEB_WAIT + 1
        st, _, note = main._bet365_web_check(sb)
        self.assertEqual(st, "skip")
        self.assertIn("nestihol", note)


if __name__ == "__main__":
    unittest.main()
