"""Pripnutý návod v kanáli: prvýkrát pošle + pripne, potom len prepíše; dĺžka v limite Telegramu."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from . import config, guide


class Guide(unittest.TestCase):
    def test_text_fits_and_links(self):
        t = guide.text("https://claude.ai/artifact/X")
        self.assertLess(len(t), 4096)
        self.assertIn('href="https://claude.ai/artifact/X"', t)
        self.assertIn("Revolut", t)
        self.assertIn("zisk nad 15 %", t)
        self.assertIn("100, 200, 250, 300, 500 €", t)
        self.assertIn("cashout", t)
        self.assertNotIn("href", guide.text(""))
        self.assertNotIn("href", guide.text(config.GUIDE_URL))      # predvolene bez odkazu
        self.assertNotIn("Celý návod", guide.text(""))

    def test_publish_then_edit(self):
        calls = []

        def api(method, **kw):
            calls.append(method)
            return {"ok": True, "result": {"message_id": 77}}
        d = Path(tempfile.mkdtemp())
        with patch.object(guide, "_api", api), patch.object(guide, "STATE", d / "g.json"), \
                patch.object(config, "TELEGRAM_TOKEN", "1:T"), patch.object(config, "TELEGRAM_CHAT_ID", "-100"):
            self.assertIn("pripnutý", guide.publish(url=""))
            self.assertEqual(calls, ["getChat", "sendMessage", "pinChatMessage"])
            self.assertEqual(json.loads((d / "g.json").read_text())["-100|guide"], 77)
            calls.clear()
            self.assertIn("prepísaný", guide.publish(url=""))
            self.assertEqual(calls, ["editMessageText"])

    def test_missing_state_edits_pinned(self):
        calls = []

        def api(method, **kw):
            calls.append(method)
            if method == "getChat":
                return {"ok": True, "result": {"id": -100, "pinned_message": {"message_id": 340, "text": "📘 Ako stávkovať surebety (stará verzia)",
                                                                                "sender_chat": {"id": -100}}}}
            if method == "getMe":
                return {"ok": True, "result": {"id": 1}}
            return {"ok": True, "result": {"message_id": 340}}
        d = Path(tempfile.mkdtemp())
        with patch.object(guide, "_api", api), patch.object(guide, "STATE", d / "g.json"), \
                patch.object(config, "TELEGRAM_TOKEN", "1:T"), patch.object(config, "TELEGRAM_CHAT_ID", "-100"):
            self.assertIn("prepísaný (správa 340", guide.publish(url=""))
        self.assertNotIn("sendMessage", calls)

    def test_check(self):
        import html as h, re
        want = h.unescape(re.sub(r"<[^>]+>", "", guide.text("")))

        def api(method, **kw):
            if method == "getChat":
                return {"ok": True, "result": {"id": -100, "pinned_message": {"message_id": 343, "text": want}}}
            return {"ok": True, "result": {"id": 1}}
        with patch.object(guide, "_api", api), patch.object(config, "GUIDE_URL", ""), \
                patch.object(config, "TELEGRAM_CHAT_ID", "-100"):
            self.assertTrue(guide.check().startswith("✅"))

    def test_message_exists(self):
        for desc, want in (("Bad Request: message is not modified", "EXISTUJE"),
                           ("Bad Request: message to edit not found", "zmazaná")):
            with patch.object(guide, "_api", lambda m, **kw: {"ok": False, "description": desc}), \
                    patch.object(config, "TELEGRAM_CHAT_ID", "-100"):
                self.assertIn(want, guide.message_exists(340))

    def test_pin_refused(self):
        def api(method, **kw):
            return {"ok": method != "pinChatMessage", "result": {"message_id": 5}, "description": "not enough rights"}
        d = Path(tempfile.mkdtemp())
        with patch.object(guide, "_api", api), patch.object(guide, "STATE", d / "g.json"), \
                patch.object(config, "TELEGRAM_TOKEN", "1:T"), patch.object(config, "TELEGRAM_CHAT_ID", "-100"):
            self.assertIn("pripnúť sa nedal", guide.publish(url=""))


if __name__ == "__main__":
    unittest.main()
