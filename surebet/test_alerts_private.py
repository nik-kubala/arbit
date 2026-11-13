"""11. 11. 2026: upozornenia zberačov idú súkromne (ALERT_CHAT_IDS), nie do kanála s tipmi; status() prežije zmazaný súbor."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from . import alerts, config, telegram_calc
from .providers import extension as ext


class AlertsPrivate(unittest.TestCase):
    def test_status_survives_deleted_file(self):
        d = Path(tempfile.mkdtemp())
        (d / "fortuna").mkdir()
        (d / "fortuna" / "a.json").write_text("{}")
        gone = d / "fortuna" / "b.json"
        gone.write_text("{}")
        real_glob = Path.glob

        def glob_then_delete(self, pat):          # súbor zmizne medzi glob() a stat() (upratovanie v inom vlákne)
            res = list(real_glob(self, pat))
            if gone.exists():
                gone.unlink()
            return res
        with patch.object(ext, "ROOT", d), patch.object(ext, "WS_ROOT", d / "ws"), patch.object(Path, "glob", glob_then_delete):
            st = ext.status()
        self.assertGreater(st["fortuna"]["last"], 0)
        self.assertEqual(st["fortuna"]["files"], 2)

    def test_signature_and_overlay_survive_deleted_file(self):
        d = Path(tempfile.mkdtemp())
        (d / "tipsport").mkdir()
        gone = d / "tipsport" / "m1.json"
        gone.write_text('{"ts": 1, "data": {}}')
        (d / "tipsport" / "m2.json").write_text('{"ts": 1, "data": {}}')
        real_glob = Path.glob

        def glob_then_delete(self, pat):
            res = list(real_glob(self, pat))
            if gone.exists():
                gone.unlink()
            return res
        from . import main as m
        with patch.object(ext, "ROOT", d), patch.object(Path, "glob", glob_then_delete):
            sig = ext._signature("tipsport", 3600)
            self.assertEqual([n for n, _ in sig], ["m2.json"])
            gone.write_text('{"ts": 1, "data": {}}')
            m._tipsport_overlay([])                 # nesmie vyhodiť FileNotFoundError

    def test_deliver_private_only(self):
        sent = []

        class N:
            def __init__(self, token, chat):
                self.chat_id = chat
            def send(self, text):
                sent.append((self.chat_id, text))
                return 1
        with patch.object(config, "TELEGRAM_TOKEN", "1:T"), patch.object(config, "ALERT_CHAT_IDS", ["111", "222"]), \
                patch("surebet.notifier.TelegramNotifier", N):
            alerts._deliver("⚠️ test")
        self.assertEqual(sent, [("111", "⚠️ test"), ("222", "⚠️ test")])

    def test_deliver_without_ids_sends_nothing(self):
        with patch.object(config, "TELEGRAM_TOKEN", "1:T"), patch.object(config, "ALERT_CHAT_IDS", []), \
                patch("surebet.notifier.TelegramNotifier") as N:
            alerts._deliver("⚠️ test")
        N.assert_not_called()

    def test_check_does_not_use_channel_notifier(self):
        class Channel:
            def send(self, text):
                raise AssertionError("upozornenie nesmie ísť do kanála s tipmi")
        d = Path(tempfile.mkdtemp())
        with patch.object(alerts, "_born", 0), patch.object(alerts, "_last_check", 0), \
                patch.object(alerts, "STATE_FILE", d / "s.json"), \
                patch.object(ext, "status", return_value={"fortuna": {"last": 1.0}}), \
                patch.object(alerts, "_deliver") as dl:
            n = alerts.check(Channel(), 5, now=10_000.0)
        self.assertEqual(n, 1)
        self.assertIn("Fortuna", dl.call_args[0][0])

    def test_deliver_report(self):
        class N:
            def __init__(self, token, chat):
                self.chat_id = chat
            def send(self, text):
                return 7 if self.chat_id == "111" else False
        with patch.object(config, "TELEGRAM_TOKEN", "1:T"), patch.object(config, "ALERT_CHAT_IDS", ["111", "222"]), \
                patch("surebet.notifier.TelegramNotifier", N):
            self.assertEqual(alerts.deliver_report("x"), {"111": True, "222": False})

    def test_status_report(self):
        with patch.object(ext, "status", return_value={"fortuna": {"last": 990.0}, "nike": {"last": 100.0},
                                                       "doxxbet": {"last": 900.0, "blocked": {"at": 940.0, "status": 403}}}):
            r = alerts.status_report(now=1000.0, state={"books": {"FortunaSK": {"quotes": 10848, "age_med": 410}},
                                                         "events": 812, "updated": 995.0})
        self.assertIn("✅ Fortuna: <b>10 848</b> kurzov · vek medián 7 min · posledné dáta pred 10 s", r)
        self.assertIn("❌ Niké: 0 kurzov v skeneri · posledné dáta pred 15 min", r)
        self.assertIn("Spolu <b>10 848</b> kurzov · zápasov 812 · sken pred 5 s", r)
        self.assertIn("⛔ DOXXbet: blokuje (HTTP 403)", r)
        self.assertIn("⚪ Tipsport: zatiaľ žiadne dáta", r)

    def test_zberace_command(self):
        calls = []
        msg = lambda txt, cid: {"update_id": 1, "message": {"message_id": 5, "text": txt, "chat": {"id": cid, "type": "private"},
                                                            "from": {"id": cid}}}
        with patch.object(telegram_calc, "_api", lambda token, method, **kw: calls.append(kw)), \
                patch.object(config, "ALERT_CHAT_IDS", ["111"]), patch.object(alerts, "status_report", return_value="📡 STAV"):
            for txt in ("zberace", "Zberače", "/zberace"):
                telegram_calc.handle_update("1:T", msg(txt, 111))
            telegram_calc.handle_update("1:T", msg("zberace", 999))          # cudzí človek stav nedostane
        self.assertEqual([c["text"] for c in calls[:3]], ["📡 STAV"] * 3)
        self.assertIn("len pre správcov", calls[3]["text"])

    def test_id_command(self):
        calls = []
        with patch.object(telegram_calc, "_api", lambda token, method, **kw: calls.append((method, kw))):
            telegram_calc.handle_update("1:T", {"update_id": 1, "message": {"message_id": 5, "text": "/id",
                                                                            "chat": {"id": 4242, "type": "private"}, "from": {"id": 4242}}})
        self.assertEqual(calls[0][0], "sendMessage")
        self.assertIn("4242", calls[0][1]["text"])


if __name__ == "__main__":
    unittest.main()
