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

    def test_publish_then_edit(self):
        calls = []

        def api(method, **kw):
            calls.append(method)
            return {"ok": True, "result": {"message_id": 77}}
        d = Path(tempfile.mkdtemp())
        with patch.object(guide, "_api", api), patch.object(guide, "STATE", d / "g.json"), \
                patch.object(config, "TELEGRAM_TOKEN", "1:T"), patch.object(config, "TELEGRAM_CHAT_ID", "-100"):
            self.assertIn("pripnutý", guide.publish(url=""))
            self.assertEqual(calls, ["sendMessage", "pinChatMessage"])
            self.assertEqual(json.loads((d / "g.json").read_text())["mid"], 77)
            calls.clear()
            self.assertIn("prepísaný", guide.publish(url=""))
            self.assertEqual(calls, ["editMessageText"])

    def test_pin_refused(self):
        def api(method, **kw):
            return {"ok": method != "pinChatMessage", "result": {"message_id": 5}, "description": "not enough rights"}
        d = Path(tempfile.mkdtemp())
        with patch.object(guide, "_api", api), patch.object(guide, "STATE", d / "g.json"), \
                patch.object(config, "TELEGRAM_TOKEN", "1:T"), patch.object(config, "TELEGRAM_CHAT_ID", "-100"):
            self.assertIn("pripnúť sa nedal", guide.publish(url=""))


if __name__ == "__main__":
    unittest.main()
