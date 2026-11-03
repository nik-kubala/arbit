"""Nastavenie Telegram notifikácií.

1. V Telegrame napíš @BotFather -> /newbot -> dostaneš token.
2. Token vlož do .env ako TELEGRAM_TOKEN=...
3. Napíš svojmu novému botovi ľubovoľnú správu (napr. "ahoj").
4. Spusti:  ./venv/bin/python -m surebet.telegram_setup
   Zistí tvoje chat_id, zapíše ho do .env a pošle skúšobnú správu.
"""
import re
from pathlib import Path

import requests

from . import config


def main():
    token = config.TELEGRAM_TOKEN
    if not token:
        raise SystemExit("Najprv vlož TELEGRAM_TOKEN do .env (token od @BotFather).")
    r = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=20)
    data = r.json()
    if not data.get("ok"):
        raise SystemExit(f"Telegram odmietol token: {data.get('description')}")
    chats = [u["message"]["chat"] for u in data.get("result", []) if "message" in u]
    if not chats:
        raise SystemExit("Bot zatiaľ nedostal žiadnu správu. Napíš mu v Telegrame 'ahoj' a spusti znova.")
    chat = chats[-1]
    chat_id = str(chat["id"])

    env = Path(".env")
    text = env.read_text(encoding="utf-8") if env.exists() else ""
    if re.search(r"^TELEGRAM_CHAT_ID=.*$", text, flags=re.M):
        text = re.sub(r"^TELEGRAM_CHAT_ID=.*$", f"TELEGRAM_CHAT_ID={chat_id}", text, flags=re.M)
    else:
        text += f"\nTELEGRAM_CHAT_ID={chat_id}\n"
    env.write_text(text, encoding="utf-8")

    requests.post(f"https://api.telegram.org/bot{token}/sendMessage", timeout=20, json={
        "chat_id": chat_id,
        "text": "✅ Surebet scanner je prepojený. Sem budú chodiť nájdené surebety.",
    })
    print(f"Hotovo: chat_id {chat_id} ({chat.get('first_name') or chat.get('title')}) uložené do .env "
          "a skúšobná správa odoslaná.")


if __name__ == "__main__":
    main()
