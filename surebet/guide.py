"""Návod pre nových členov – pripnutá správa v kanáli s tipmi (11. 11. 2026, Šimon: „text + odkaz“, pripnúť).
Prvé spustenie pošle správu a pripne ju; ďalšie spustenie správu len prepíše (ID je v guide_pin.json), nový pin nerobí."""
from __future__ import annotations

import html
import json
from pathlib import Path

import requests

from . import config

STATE = Path("guide_pin.json")
DEFAULT_URL = "https://claude.ai/artifact/Xju2qLGMoFDedbqNiBAxfA"


def text(url: str) -> str:
    link = f'\n\n📄 <a href="{html.escape(url, quote=True)}">Celý návod</a>' if url else ""
    return (
        "📘 <b>Ako stávkovať surebety bez obmedzenia účtu</b>\n"
        "Najväčšie riziko surebetov nie je strata, ale obmedzený účet. Tieto pravidlá ti ho pomôžu udržať dlhšie.\n\n"
        "💶 <b>Vklady</b>\n"
        "• Stav okrúhle sumy, na Bet365 ideálne na 5–10 €. Kalkulačka 🧮 Môj vklad dá celé eurá – zaokrúhli tak, "
        "aby horší výsledok ostal v pluse.\n"
        "• Drž podobnú výšku ako doteraz a nestav vždy maximum.\n\n"
        "🎯 <b>Ktoré tipy brať</b>\n"
        "• Známe ligy a hlavné trhy: víťaz, góly 2,5, dvojtip.\n"
        "• Opatrne s ITF tenisom, nižšími ligami, handicapmi, ziskom nad 10 % a tipmi s ⚠️.\n"
        "• Neopakuj stále ten istý trh.\n\n"
        "🧭 <b>Správanie na účte</b>\n"
        "• Najprv stav rizikovejšiu stávkovku (v tipe „Najprv …“), druhú až po prijatí stávky.\n"
        "• Občas stav aj bežný tiket – zhruba každá 4. až 5. stávka nemá byť surebet.\n"
        "• Nestav v tej istej sekunde ako ostatní, najprv skontroluj kurz.\n"
        "• Nechaj na účte zostatok a vyberaj okrúhle sumy raz za čas.\n"
        "• Na vklady a výbery používaj samostatný účet (napr. Revolut), nie hlavný účet s výplatou.\n\n"
        "⛔ <b>Nikdy</b>\n"
        "Cudzie ani druhé účty, VPN, falošné údaje, zjavne chybné kurzy, zneužívanie bonusov.\n\n"
        "🔒 <b>Keď príde obmedzenie</b>\n"
        "Nestav druhú stranu na pôvodnú sumu, vyber zostatok, nezakladaj nový účet a daj nám vedieť.\n\n"
        "⚠️ Surebet nie je bez rizika. Bet365 nemá slovenskú licenciu – stávkuješ tam na vlastné riziko. Hraj zodpovedne."
        + link)


def _api(method: str, **payload):
    r = requests.post(f"https://api.telegram.org/bot{config.TELEGRAM_TOKEN}/{method}", json=payload, timeout=20)
    try:
        return r.json()
    except ValueError:
        return {"ok": False, "description": r.text[:200]}


def publish(chat_id: str | None = None, url: str | None = None) -> str:
    """Pošle (alebo prepíše) návod v kanáli a pripne ho bez upozornenia. Vráti popis výsledku pre panel."""
    chat = chat_id or config.TELEGRAM_CHAT_ID
    if not config.TELEGRAM_TOKEN or not chat:
        return "Telegram nie je nastavený."
    body = text(config.GUIDE_URL if url is None else url)
    try:
        st = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        st = {}
    mid = st.get("mid") if str(st.get("chat")) == str(chat) else None
    if mid:
        r = _api("editMessageText", chat_id=chat, message_id=mid, text=body, parse_mode="HTML",
                 disable_web_page_preview=True)
        if r.get("ok") or "not modified" in str(r.get("description", "")):
            return f"Návod prepísaný (správa {mid}, pripnutá ostáva)."
        # správa medzitým zmazaná -> poslať novú
    r = _api("sendMessage", chat_id=chat, text=body, parse_mode="HTML", disable_web_page_preview=True)
    if not r.get("ok"):
        return "Odoslanie zlyhalo: " + str(r.get("description", r))[:200]
    mid = r["result"]["message_id"]
    STATE.write_text(json.dumps({"chat": str(chat), "mid": mid}), encoding="utf-8")
    p = _api("pinChatMessage", chat_id=chat, message_id=mid, disable_notification=True)
    if not p.get("ok"):
        return (f"Návod odoslaný (správa {mid}), ale pripnúť sa nedal: {p.get('description', '')[:150]}. "
                "Bot musí byť v kanáli admin s právom upravovať/pripínať správy – alebo ho pripni ručne.")
    return f"Návod odoslaný a pripnutý (správa {mid})."


if __name__ == "__main__":
    print(publish())
