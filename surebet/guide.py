"""Návod pre nových členov – pripnutá správa v kanáli s tipmi (11. 11. 2026, Šimon: „text + odkaz“, pripnúť).
Prvé spustenie pošle správu a pripne ju; ďalšie spustenie správu len prepíše (ID je v guide_pin.json), nový pin nerobí."""
from __future__ import annotations

import html
import json
from pathlib import Path

import requests

from . import config

STATE = Path("guide_pin.json")
DEFAULT_URL = ""   # bez odkazu na celý návod (rozhodnutie 11. 11.)


def text(url: str) -> str:
    """Text podľa dokumentu „Ako stávkovať surebety bez obmedzenia účtu“ (verzia od Šimona, 11. 11. 2026 večer)."""
    link = f'\n\n📄 <a href="{html.escape(url, quote=True)}">Celý návod</a>' if url else ""
    return (
        "📘 <b>Ako stávkovať surebety bez obmedzenia účtu</b>\n"
        "Najväčšie riziko surebetov nie je strata peňazí, ale obmedzený účet. Stávkovka ti môže znížiť maximálny "
        "vklad na pár eur, zrušiť bonusy alebo účet uzavrieť. Úplne sa tomu zabrániť nedá, ale s týmito pravidlami "
        "vydrží tvoj účet čo najdlhšie.\n\n"
        "👀 <b>Čo stávkovky sledujú</b>\n"
        "• necelé sumy (24,37 €, 57,63 €)\n"
        "• stávky len na kurzy, ktoré sú vyššie ako inde\n"
        "• tipy, na ktoré nikto iný nestavia (malé ligy, ITF tenis, ženy, mládež)\n"
        "• len samostatné stávky, žiadne AKO ani live\n"
        "• stále ten istý trh (napr. handicap −1,5)\n"
        "• výber hneď po každej výhre\n"
        "• viac ľudí stavia ten istý tip v tej istej minúte\n"
        "Signály sa sčítavajú – čím viac ich máš naraz, tým skôr príde limit.\n\n"
        "💶 <b>Vklady</b>\n"
        "• Stav okrúhle sumy. Kalkulačka 🧮 Môj vklad dá celé eurá, na Bet365 zaokrúhli ešte na 5 alebo 10 €.\n"
        "• Príklad 250 € (Tipsport viac ako 2,5 @2,15 / Bet365 menej ako 2,5 @2,05): presne 122 + 128 € = "
        "+12,30 €, zaokrúhlené 120 + 130 € = +8,00 €.\n"
        "• Zaokrúhli tak, aby najhorší výsledok ostal v pluse – vždy si to prepočítaj.\n"
        "• Drž vklady v podobnej výške ako doteraz (skok z 20 € na 300 € je signál) a nestav vždy maximum.\n"
        "• Celkovú sumu tipu obmieňaj: 100, 200, 250, 300, 500 €.\n\n"
        "🎯 <b>Ktoré tipy brať</b>\n"
        "✅ známe ligy, hlavné trhy (víťaz, góly 2,5, dvojtip), zisk 3–8 %\n"
        "⚠️ ITF tenis, nižšie ligy, mládež, ženy, handicapy (−1,5, −2,5), zisk nad 15 %\n"
        "Neopakuj stále ten istý trh – keď si dnes stavil tri handicapy na Bet365, ďalší vynechaj.\n\n"
        "🧭 <b>Správanie na účte</b>\n"
        "• Stav aj bežné stávky – menší tiket na veľký zápas, AKO alebo live. Zhruba každá štvrtá až piata "
        "stávka nemá byť surebet.\n"
        "• Najprv stav rizikovejšiu stávkovku („Najprv Bet365“), ostatné až keď stávku prijmú. Ak ju neprijmú, "
        "druhú stávku nestav. Použi funkciu cashout.\n"
        "• Nestav v tej istej sekunde ako ostatní – prečítaj si tip a skontroluj kurz.\n"
        "• Nechávaj si zostatok na účte, vyberaj okrúhle sumy raz za týždeň alebo mesiac.\n"
        "• Správaj sa ako bežný hráč – neprihlasuj sa len na jednu stávku, pozri si aj iné zápasy.\n\n"
        "🏦 <b>Samostatný účet (Revolut)</b>\n"
        "Vklady a výbery zo stávkoviek rob len cez samostatný účet – Revolut, nie hlavný účet, na ktorý ti chodí "
        "výplata. Banky pri hypotéke či úvere prechádzajú výpisy a desiatky platieb stávkovkám môžu vyzerať zle, aj "
        "keď si v pluse. Navyše máš prehľad, koľko si vložil a zarobil. Prevádzaj okrúhle sumy, nie po každej "
        "stávke.\n\n"
        "🟢 <b>Bet365 špeciálne</b> – obmedzuje najrýchlejšie a je v najviac tipoch\n"
        "• Vždy okrúhle sumy, ideálne 5 alebo 10 €.\n"
        "• ITF a Challenger tenis, ázijské handicapy a nižšie ligy len občas.\n"
        "• Stav tam aj bežné stávky (Liga majstrov, Premier League, NHL).\n"
        "• „Kurz sa zmenil“ → neprijímaj automaticky, prepočítaj. Ak to už nie je surebet, stávku nedokončuj a "
        "druhú stranu nestav. Použi cashout.\n"
        "• Nižší maximálny vklad, než chceš = varovanie, ďalej opatrnejšie.\n\n"
        "🔒 <b>Keď príde obmedzenie</b>\n"
        "1. Nedokončuj rozbehnutý tip – druhú stranu prepočítaj na vklad, ktorý prešiel, alebo tip vynechaj.\n"
        "2. Vyber si zostatok v okrúhlej sume.\n"
        "3. Daj nám vedieť – poradíme ti, ako ďalej vyjebať so systémom.\n\n"
        "✔️ <b>Ťahák pred každým tipom</b>\n"
        "▫️ známy zápas a hlavný trh?\n"
        "▫️ vklady zaokrúhlené a najhorší výsledok v pluse?\n"
        "▫️ vklad ako zvyčajne?\n"
        "▫️ najprv rizikovejšia stávkovka?\n"
        "▫️ dnes aj niečo bežné, nie stále ten istý trh?\n\n"
        "ℹ️ Pravidlá pre výhry a dane si over sám, toto nie je právne ani finančné poradenstvo. Hraj zodpovedne – "
        "ak stávkovanie prestáva byť pod kontrolou, pomoc nájdeš aj cez ÚRHH."
        + link)


def _api(method: str, **payload):
    r = requests.post(f"https://api.telegram.org/bot{config.TELEGRAM_TOKEN}/{method}", json=payload, timeout=20)
    try:
        return r.json()
    except ValueError:
        return {"ok": False, "description": r.text[:200]}


def _load_state() -> dict:
    try:
        st = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if "mid" in st and "chat" in st:                    # starý formát (jeden návod) -> {chat|guide: mid}
        return {f"{st['chat']}|guide": st["mid"]}
    return st if isinstance(st, dict) else {}


def _save_state(st: dict) -> None:
    STATE.write_text(json.dumps(st), encoding="utf-8")


def pin_post(chat, key: str, body: str, starts: str = "") -> str:
    """Pripnutý príspevok `key` v kanáli `chat`: prvýkrát pošle a pripne, potom už len prepíše tú istú správu.
    `starts`: začiatok textu, podľa ktorého sa pri chýbajúcom stave spozná vlastná pripnutá správa."""
    if not config.TELEGRAM_TOKEN or not chat:
        return "Telegram alebo kanál nie je nastavený."
    st = _load_state()
    k = f"{chat}|{key}"
    mid = st.get(k)
    if not mid and starts:                    # 11. 11.: stav chýbal -> nájsť vlastnú pripnutú správu podľa začiatku
        pin = _pinned(chat)
        if pin and pin.get("text", "").startswith(starts):
            mid = pin["message_id"]
    why = ""
    if mid:
        r = _api("editMessageText", chat_id=chat, message_id=mid, text=body, parse_mode="HTML",
                 disable_web_page_preview=True)
        if r.get("ok") or "not modified" in str(r.get("description", "")):
            st[k] = mid
            _save_state(st)
            return f"Prepísané (správa {mid}, pripnutá ostáva)."
        why = f" (prepísanie správy {mid} zlyhalo: {str(r.get('description', ''))[:120]})"
    r = _api("sendMessage", chat_id=chat, text=body, parse_mode="HTML", disable_web_page_preview=True)
    if not r.get("ok"):
        return "Odoslanie zlyhalo: " + str(r.get("description", r))[:200]
    mid = r["result"]["message_id"]
    st[k] = mid
    _save_state(st)
    p = _api("pinChatMessage", chat_id=chat, message_id=mid, disable_notification=True)
    if not p.get("ok"):
        return (f"Odoslané (správa {mid}), ale pripnúť sa nedalo: {p.get('description', '')[:150]}. "
                "Bot musí byť v kanáli admin s právom upravovať/pripínať správy – alebo pripni ručne.")
    return f"Odoslané a pripnuté (správa {mid}){why}."


def unpin(chat, key: str) -> str:
    """Odopne pripnutý príspevok `key` (správu nemaže)."""
    st = _load_state()
    mid = st.get(f"{chat}|{key}")
    if not mid:
        pin = _pinned(chat)
        if key == "guide" and pin and pin.get("text", "").startswith(GUIDE_START):
            mid = pin["message_id"]
    if not mid:
        return "Nič na odopnutie."
    r = _api("unpinChatMessage", chat_id=chat, message_id=mid)
    return f"Správa {mid} odopnutá." if r.get("ok") else f"Odopnutie zlyhalo: {r.get('description', '')[:150]}"


GUIDE_START = "📘 Ako stávkovať surebety"


def publish(chat_id: str | None = None, url: str | None = None) -> str:
    """Návod (pripnutý). 11. 11.: patrí do uvítacieho kanála (TELEGRAM_INFO_CHAT_ID), inak do kanála s tipmi."""
    chat = chat_id or config.TELEGRAM_INFO_CHAT_ID or config.TELEGRAM_CHAT_ID
    out = pin_post(chat, "guide", text(config.GUIDE_URL if url is None else url), GUIDE_START)
    return (out.replace("Odoslané a pripnuté", "Návod odoslaný a pripnutý").replace("Prepísané", "Návod prepísaný")
            .replace("Odoslané", "Návod odoslaný"))


def _pinned(chat) -> dict | None:
    """Aktuálne pripnutá správa kanála: {message_id, text, from_bot}."""
    r = _api("getChat", chat_id=chat)
    pm = (r.get("result") or {}).get("pinned_message") if r.get("ok") else None
    if not pm:
        return None
    me = _api("getMe").get("result") or {}
    sender = (pm.get("from") or {}).get("id") or (pm.get("sender_chat") or {}).get("id")
    # v kanáli správu bota podpisuje kanál (sender_chat), nie bot – berieme ju ako botovu, ak ju nemá iný bot/človek
    from_bot = sender in (me.get("id"), (r.get("result") or {}).get("id")) or pm.get("author_signature") is None
    return {"message_id": pm.get("message_id"), "text": pm.get("text") or "", "from_bot": bool(from_bot)}


def check(chat_id: str | None = None) -> str:
    """Overí, či pripnutá správa v kanáli je aktuálny návod (porovná text bez formátovania)."""
    import re
    chat = chat_id or config.TELEGRAM_CHAT_ID
    pin = _pinned(chat)
    if not pin:
        return "V kanáli nie je pripnutá žiadna správa."
    want = html.unescape(re.sub(r"<[^>]+>", "", text(config.GUIDE_URL)))
    norm = lambda x: " ".join(x.split())
    if norm(pin["text"]) == norm(want):
        return f"✅ Pripnutá správa {pin['message_id']} je aktuálny návod."
    return f"❌ Pripnutá správa {pin['message_id']} NIE JE aktuálny návod (začína: {pin['text'][:60]!r})."


if __name__ == "__main__":
    print(publish())



def message_exists(mid: int, chat_id: str | None = None) -> str:
    """Je správa bota v kanáli ešte tam? Pokus o „prázdnu“ zmenu tlačidiel (nič viditeľné sa nezmení):
    „not modified“ = existuje, „not found“ = zmazaná."""
    chat = chat_id or config.TELEGRAM_CHAT_ID
    r = _api("editMessageReplyMarkup", chat_id=chat, message_id=int(mid), reply_markup={"inline_keyboard": []})
    d = str(r.get("description", "")).lower()
    if r.get("ok") or "not modified" in d:
        return f"Správa {mid} v kanáli EXISTUJE."
    if "not found" in d or "message_id_invalid" in d:
        return f"Správa {mid} v kanáli neexistuje (zmazaná)."
    return f"Nevedel som zistiť: {r.get('description', r)}"
