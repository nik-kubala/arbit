"""Uvítací kanál: denný prehľad (raz denne, bez konkrétnych tipov), návod presunutý, oznámenia len od správcov."""
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from . import config, guide, info_channel, telegram_calc

BA = ZoneInfo("Europe/Bratislava")


class InfoChannel(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        now = datetime(2026, 11, 11, 21, 5, tzinfo=BA).timestamp()
        self.now = now
        rows = [{"home": "A", "away": "B", "start": "s1", "sport": "soccer", "profit": 4.0, "sent_at": now - 3600,
                 "legs": [{"bookmaker": "Bet365"}, {"bookmaker": "TipsportCZ"}]},
                {"home": "A", "away": "B", "start": "s1", "sport": "soccer", "profit": 5.0, "sent_at": now - 3500,
                 "legs": [{"bookmaker": "Bet365"}, {"bookmaker": "TipsportCZ"}]},      # úprava toho istého tipu
                {"home": "C", "away": "D", "start": "s2", "sport": "tennis", "profit": 3.0, "sent_at": now - 7200,
                 "legs": [{"bookmaker": "FortunaSK"}, {"bookmaker": "Bet365"}]},
                {"home": "E", "away": "F", "start": "s3", "sport": "tennis", "profit": 9.0, "sent_at": now - 7200,
                 "silent": True, "legs": []},                                             # tichý – nepočíta sa
                {"home": "G", "away": "H", "start": "s4", "sport": "soccer", "profit": 7.0, "sent_at": now - 90000,
                 "legs": []}]                                                             # starší ako 24 h
        (self.d / "h.jsonl").write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
        self.p = [patch.object(info_channel, "HISTORY", self.d / "h.jsonl"), patch.object(info_channel, "STATE", self.d / "s.json")]
        for x in self.p:
            x.start()

    def tearDown(self):
        for x in self.p:
            x.stop()

    def test_stats(self):
        t = info_channel.stats_text(self.now)
        self.assertIn("Tipov v platenej skupine: <b>2</b>", t)
        self.assertIn("priemer <b>4.0 %</b>", t)
        self.assertIn("Bet365 2", t)
        self.assertNotIn("A – B", t)                   # žiadne konkrétne zápasy

    def test_daily_once(self):
        sent = []
        with patch.object(config, "INFO_DAILY_HOUR", 21), patch.object(config, "TELEGRAM_INFO_CHAT_ID", "@info"), \
                patch.object(info_channel, "_send", lambda t, chat=None: sent.append(t) or 5):
            self.assertTrue(info_channel.maybe_daily(self.now))
            self.assertFalse(info_channel.maybe_daily(self.now + 600))          # druhýkrát v ten istý deň nie
            self.assertFalse(info_channel.maybe_daily(self.now - 3 * 3600))     # mimo hodiny nie
        self.assertEqual(len(sent), 1)

    def test_daily_off_without_channel(self):
        with patch.object(config, "INFO_DAILY_HOUR", 21), patch.object(config, "TELEGRAM_INFO_CHAT_ID", ""):
            self.assertFalse(info_channel.maybe_daily(self.now))

    def test_guide_moves(self):
        calls = []

        def api(method, **kw):
            calls.append((method, kw.get("chat_id"), kw.get("message_id")))
            return {"ok": True, "result": {"message_id": 9}}
        with patch.object(guide, "_api", api), patch.object(guide, "STATE", self.d / "g.json"), \
                patch.object(config, "TELEGRAM_TOKEN", "1:T"), patch.object(config, "TELEGRAM_INFO_CHAT_ID", "@info"):
            (self.d / "g.json").write_text(json.dumps({"chat": "-100", "mid": 343}))    # starý formát
            self.assertIn("pripnutý", guide.publish(url=""))
            self.assertIn("343 odopnutá", guide.unpin("-100", "guide"))
        self.assertIn(("sendMessage", "@info", None), calls)
        self.assertIn(("unpinChatMessage", "-100", 343), calls)

    def test_oznam_only_admins(self):
        out = []
        msg = lambda cid: {"update_id": 1, "message": {"message_id": 1, "text": "/oznam Zajtra údržba <b>", "chat": {"id": cid, "type": "private"},
                                                       "from": {"id": cid}}}
        with patch.object(telegram_calc, "_api", lambda token, method, **kw: out.append(kw["text"])), \
                patch.object(config, "ALERT_CHAT_IDS", ["111"]), patch.object(info_channel, "post", lambda t: "POSLANE:" + t):
            telegram_calc.handle_update("1:T", msg(111))
            telegram_calc.handle_update("1:T", msg(222))
        self.assertEqual(out[0], "POSLANE:Zajtra údržba &lt;b&gt;")
        self.assertIn("len správcovia", out[1])


if __name__ == "__main__":
    unittest.main()


def test_pin_calls_telegram(monkeypatch):
    from surebet import config, guide, info_channel
    calls = []
    monkeypatch.setattr(config, "TELEGRAM_INFO_CHAT_ID", "@x")
    monkeypatch.setattr(guide, "_api", lambda m, **p: calls.append((m, p)) or {"ok": True})
    assert info_channel.pin(5) == "Pripnuté (správa 5)."
    assert calls == [("pinChatMessage", {"chat_id": "@x", "message_id": 5, "disable_notification": True})]
