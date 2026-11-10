"""Telegram kalkulačka vkladov (10. 11. 2026, návrh používateľa).

Pod každým tipom sú tlačidlá 50 / 100 / 200 / 500 a „✍️ Vklad“. Tlačidlo so sumou nastaví vklad hneď; „✍️ Vklad“ otvorí
pole na zadanie ľubovoľnej sumy (Telegram nemá pole priamo v tlačidle, preto výzva „napíš sumu“). Po nastavení sa:
  • správa s tipom PREPÍŠE na nové vklady (rozdelenie podľa kurzov, celé eurá, výplata, zisk),
  • prepočítajú aj ostatné čerstvé tipy v tom istom chate (zápas ešte nezačal),
  • všetky ĎALŠIE tipy chodia rovno s touto sumou.
Suma je nastavená pre chat, kam bot posiela tipy (v súkromnom chate = pre teba). Príkaz `/vklad 250` robí to isté.

Tip sa pri odoslaní uloží ako dáta (nie len text), aby sa dal prepočítať aj po reštarte servera.
Bot číta aktualizácie cez getUpdates (webhook nejde – server nemá HTTPS). Vypnutie: TELEGRAM_VKLAD=0.
"""
from __future__ import annotations

import dataclasses
import html
import json
import logging
import pickle
import re
import threading
import time
from pathlib import Path

import requests

from . import config

log = logging.getLogger("surebet.telegram_calc")

AMOUNTS_FILE = Path("telegram_vklad.json")    # {chat_id: suma}
TIPS_FILE = Path("telegram_tipy.pkl")         # {"chat:message_id": {...}} – vlastné dáta bota
MAX_TIPS = 300
MAX_CHATS = 200
MIN_AMOUNT, MAX_AMOUNT = 2.0, 100000.0
REWRITE_MAX_AGE_SEC = 6 * 3600                # ostatné tipy sa prepočítajú len čerstvé
REWRITE_MAX_COUNT = 25
PROMPT = "✍️ Napíš sumu vkladu v € (napr. 250)"

_LOCK = threading.Lock()
_AMOUNTS: dict | None = None
_TIPS: dict | None = None


# ---------- úložisko ----------
def _atomic(path: Path, data: bytes) -> None:
    try:
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)                       # atomicky – reštart uprostred zápisu nepoškodí súbor
    except OSError:
        log.exception("Zápis %s zlyhal", path)


def _load_json(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _load_tips() -> dict:
    try:
        d = pickle.loads(TIPS_FILE.read_bytes())
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001 – poškodený/starý formát po zmene kódu -> začať odznova, nikdy nespadnúť
        return {}


def chat_amount(chat_id) -> float | None:
    global _AMOUNTS
    with _LOCK:
        if _AMOUNTS is None:
            _AMOUNTS = _load_json(AMOUNTS_FILE)
        v = _AMOUNTS.get(str(chat_id))
    return float(v) if v else None


def set_chat_amount(chat_id, amount: float) -> None:
    global _AMOUNTS
    with _LOCK:
        if _AMOUNTS is None:
            _AMOUNTS = _load_json(AMOUNTS_FILE)
        _AMOUNTS[str(chat_id)] = round(float(amount), 2)
        while len(_AMOUNTS) > MAX_CHATS:
            _AMOUNTS.pop(next(iter(_AMOUNTS)))
        _atomic(AMOUNTS_FILE, json.dumps(_AMOUNTS).encode("utf-8"))


def parse_amount(text: str) -> float | None:
    """'/vklad 250', '250,5 €', '250' -> číslo; mimo rozsahu / nezmysel -> None."""
    t = re.sub(r"^/\w+(@\w+)?", "", text.strip()).strip()
    m = re.match(r"^(\d+(?:[.,]\d{1,2})?)\s*(?:€|eur|euro|e)?$", t, re.I)
    if not m:
        return None
    v = float(m.group(1).replace(",", "."))
    return v if MIN_AMOUNT <= v <= MAX_AMOUNT else None


# ---------- prepočet ----------
def rescale(sb, amount: float):
    """Kópia surebetu s vkladmi prepočítanými na `amount` (rovnaký výpočet ako v tipe: celé eurá, reálny zisk)."""
    from .arbitrage import calc_stakes
    profit, stakes = calc_stakes([l.price for l in sb.legs], amount, config.STAKE_ROUND)
    legs = [dataclasses.replace(l, stake=s) for l, s in zip(sb.legs, stakes)]
    return dataclasses.replace(sb, legs=legs, profit_pct=profit, total_stake=round(sum(stakes), 2))


def render(parts: dict, amount: float | None = None) -> str:
    """Zloží celú správu tipu. amount=None = vklady tak, ako ich našiel scanner (TOTAL_STAKE)."""
    from .notifier import format_alt, format_message, format_others
    rs = (lambda x: rescale(x, amount)) if amount else (lambda x: x)
    cur = config.CURRENCY
    text = parts.get("prefix", "") + parts.get("tag", "")
    text += format_message(rs(parts["best"]), cur, config.WARN_ABOVE)
    text += parts.get("notes", "")
    for title, alt in parts.get("alts", []):
        text += "\n\n" + format_alt(rs(alt), title, cur)
    others = parts.get("others", [])
    if others:
        text += format_others([rs(x) for x in others], cur)
    text += parts.get("tail", "")
    return text


def make_parts(best, group=None, *, notes: str = "", alts=None, tag: str = "", prefix: str = "", tail: bool = True) -> dict:
    """Údaje potrebné na (opätovné) zloženie správy. Vynecháva zbytočne veľké kurzové tabuľky udalostí."""
    def strip(sb):
        return dataclasses.replace(sb, event=dataclasses.replace(sb.event, markets={}))
    group = group or [best]
    tail_text = ""
    if tail and len(group) > 4:
        from .notifier import market_label
        tail = "\n   … " + ", ".join(f"{market_label(x.market)} {x.profit_pct:.1f}%" for x in group[4:8])
    return {"best": strip(best), "others": [strip(x) for x in group[1:4]], "alts": [(t, strip(a)) for t, a in (alts or [])],
            "notes": notes, "tail": tail_text, "tag": tag, "prefix": prefix}


# ---------- tlačidlá ----------
def markup(chat_id) -> dict:
    cur = chat_amount(chat_id) or config.TELEGRAM_VKLAD_DEFAULT
    presets = config.TELEGRAM_VKLAD_PRESETS
    row1 = [{"text": ("✅ " if abs(p - cur) < 0.005 else "") + f"{p:g}", "callback_data": f"amt:{p:g}"} for p in presets]
    row2 = [{"text": f"✍️ Vklad: {cur:g} {config.CURRENCY} – zmeniť", "callback_data": "ask"}]
    return {"inline_keyboard": [row1, row2]}


# ---------- tipy ----------
def register(chat_id, message_id, parts: dict, bot: str = "", start: float | None = None) -> None:
    """Uloží tip (po odoslaní aj po úprave správy), aby sa dal prepočítať na inú sumu."""
    global _TIPS
    if not isinstance(message_id, int) or isinstance(message_id, bool):
        return
    with _LOCK:
        if _TIPS is None:
            _TIPS = _load_tips()
        _TIPS[f"{chat_id}:{message_id}"] = {"parts": parts, "at": time.time(), "chat": str(chat_id), "mid": message_id,
                                            "bot": bot, "start": start or 0}
        if len(_TIPS) > MAX_TIPS:
            for k in sorted(_TIPS, key=lambda k: _TIPS[k].get("at", 0))[:len(_TIPS) - MAX_TIPS]:
                _TIPS.pop(k, None)
        _atomic(TIPS_FILE, pickle.dumps(_TIPS))


def _tip(chat_id, message_id) -> dict | None:
    global _TIPS
    with _LOCK:
        if _TIPS is None:
            _TIPS = _load_tips()
        t = _TIPS.get(f"{chat_id}:{message_id}")
        if t is None:                          # tip mohol pridať iný proces (napr. testovací tip) – dočítaj zo súboru
            t = _load_tips().get(f"{chat_id}:{message_id}")
            if t is not None:
                _TIPS[f"{chat_id}:{message_id}"] = t
        return t


def known_chat(chat_id) -> bool:
    global _TIPS
    with _LOCK:
        if _TIPS is None:
            _TIPS = _load_tips()
        return any(t.get("chat") == str(chat_id) for t in _TIPS.values())


# ---------- Telegram ----------
def _api(token: str, method: str, **payload):
    try:
        return requests.post(f"https://api.telegram.org/bot{token}/{method}", json=payload,
                             timeout=payload.get("timeout", 0) + 15)
    except requests.RequestException as ex:
        log.warning("Telegram %s nedostupný: %s", method, ex)
        return None


def _edit(token: str, tip: dict, amount: float) -> bool:
    from .notifier import fit_telegram
    try:
        text = fit_telegram(render(tip["parts"], amount))
    except Exception:  # noqa: BLE001
        log.exception("Prepočet tipu %s zlyhal", tip.get("mid"))
        return False
    base = {"chat_id": tip["chat"], "message_id": tip["mid"], "disable_web_page_preview": True,
            "reply_markup": markup(tip["chat"])}
    for payload in ({"text": text, "parse_mode": "HTML"}, {"text": html.unescape(re.sub(r"<[^>]+>", "", text))}):
        r = _api(token, "editMessageText", **base, **payload)
        if r is not None and (r.ok or "not modified" in r.text):
            return True
        if r is not None and r.status_code == 429:
            try:
                time.sleep(min(int((r.json().get("parameters") or {}).get("retry_after", 3)), 20))
            except (ValueError, TypeError):
                time.sleep(3)
    return False


def apply_amount(token: str, chat_id, amount: float, first_mid=None, background: bool = True) -> None:
    """Nastaví sumu chatu, prepíše klikaný tip a (na pozadí) ostatné čerstvé tipy chatu."""
    set_chat_amount(chat_id, amount)
    bot = token.split(":")[0]
    if first_mid is not None:
        t = _tip(chat_id, first_mid)
        if t:
            _edit(token, t, amount)

    def rest():
        now = time.time()
        with _LOCK:
            tips = list(_TIPS.values()) if _TIPS else []
        todo = [t for t in tips if t.get("chat") == str(chat_id) and t.get("bot") in ("", bot) and t["mid"] != first_mid
                and now - t.get("at", 0) < REWRITE_MAX_AGE_SEC and (not t.get("start") or t["start"] > now)]
        todo.sort(key=lambda t: t.get("at", 0), reverse=True)
        for t in todo[:REWRITE_MAX_COUNT]:
            _edit(token, t, amount)
            time.sleep(0.4)                       # Telegram limit úprav (~20/min v skupine)

    if background:
        threading.Thread(target=rest, daemon=True, name="tg-vklad-rewrite").start()
    else:
        rest()


def handle_update(token: str, upd: dict, background: bool = True) -> None:
    """Spracuje jednu aktualizáciu: tlačidlo sumy, „✍️ Vklad“, odpoveď so sumou, príkaz /vklad."""
    cb = upd.get("callback_query")
    if cb:
        msg = cb.get("message") or {}
        chat, mid, data = (msg.get("chat") or {}).get("id"), msg.get("message_id"), cb.get("data") or ""
        if data.startswith("amt:"):
            v = parse_amount(data[4:])
            if v is None or chat is None or not _tip(chat, mid):
                _api(token, "answerCallbackQuery", callback_query_id=cb.get("id"),
                     text="Tento tip už nemám v pamäti – nastav vklad na novšom tipe.", show_alert=True)
                return
            _api(token, "answerCallbackQuery", callback_query_id=cb.get("id"), text=f"Vklad {v:g} {config.CURRENCY}")
            apply_amount(token, chat, v, mid, background)
        elif data == "ask":
            _api(token, "answerCallbackQuery", callback_query_id=cb.get("id"))
            if chat is not None and _tip(chat, mid):
                _api(token, "sendMessage", chat_id=chat, text=PROMPT, reply_to_message_id=mid,
                     allow_sending_without_reply=True,
                     reply_markup={"force_reply": True, "selective": True, "input_field_placeholder": "250"})
        else:
            _api(token, "answerCallbackQuery", callback_query_id=cb.get("id"))
        return
    msg = upd.get("message") or {}
    text = (msg.get("text") or "").strip()
    chat = (msg.get("chat") or {}).get("id")
    if chat is None or not text:
        return
    rt = msg.get("reply_to_message") or {}
    is_answer = bool((rt.get("from") or {}).get("is_bot") and (rt.get("text") or "").startswith("✍️ Napíš sumu"))
    if not (is_answer or text.startswith(("/vklad", "/start", "/pomoc", "/help"))):
        return
    if text.startswith(("/start", "/pomoc", "/help")):
        _api(token, "sendMessage", chat_id=chat, parse_mode="HTML", reply_to_message_id=msg.get("message_id"),
             allow_sending_without_reply=True,
             text="🧮 <b>Kalkulačka vkladov</b>\nPod každým tipom vyber sumu (50 / 100 / 200 / 500) alebo stlač "
                  "<b>✍️ Vklad</b> a napíš vlastnú. Správa sa prepíše a ďalšie tipy prídu s tvojou sumou.")
        return
    if not known_chat(chat):
        _api(token, "sendMessage", chat_id=chat, reply_to_message_id=msg.get("message_id"), allow_sending_without_reply=True,
             text="Vklad sa nastavuje v chate, kam chodia tipy (tlačidlami pod tipom alebo príkazom /vklad 250 tam).")
        return
    arg = text if is_answer else re.sub(r"^/vklad(@\w+)?", "", text).strip()
    if not arg:
        cur = chat_amount(chat) or config.TELEGRAM_VKLAD_DEFAULT
        _api(token, "sendMessage", chat_id=chat, parse_mode="HTML", reply_to_message_id=msg.get("message_id"),
             allow_sending_without_reply=True, text=f"Vklad v tomto chate: <b>{cur:g} {config.CURRENCY}</b>. Zmena: <code>/vklad 250</code>")
        return
    v = parse_amount(arg)
    if v is None:
        _api(token, "sendMessage", chat_id=chat, reply_to_message_id=msg.get("message_id"), allow_sending_without_reply=True,
             text=f"Neplatná suma. Napíš číslo od {MIN_AMOUNT:g} do {MAX_AMOUNT:g} (napr. 250).")
        return
    tip_mid = (rt.get("reply_to_message") or {}).get("message_id") if is_answer else None
    apply_amount(token, chat, v, tip_mid, background)
    if is_answer:                                # upratať: výzvu aj odpoveď (v skupine bot nemusí smieť zmazať cudzie)
        _api(token, "deleteMessage", chat_id=chat, message_id=rt.get("message_id"))
        _api(token, "deleteMessage", chat_id=chat, message_id=msg.get("message_id"))
    else:
        _api(token, "sendMessage", chat_id=chat, parse_mode="HTML", reply_to_message_id=msg.get("message_id"),
             allow_sending_without_reply=True, text=f"✅ Vklad: <b>{v:g} {config.CURRENCY}</b> – tipy prepočítané.")


def _poll(token: str) -> None:
    offset = None
    wait = 5
    while True:
        payload = {"timeout": 50, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            payload["offset"] = offset
        r = _api(token, "getUpdates", **payload)
        if r is None or not r.ok:
            if r is not None and r.status_code == 409:
                log.warning("Telegram getUpdates: konflikt (iný proces číta tohto bota) – skúsim znova")
            time.sleep(wait)
            wait = min(wait * 2, 60)
            continue
        wait = 5
        try:
            updates = r.json().get("result") or []
        except ValueError:
            updates = []
        for u in updates:
            offset = u["update_id"] + 1
            try:
                handle_update(token, u)
            except Exception:  # noqa: BLE001 – zlý update nesmie zastaviť čítanie ďalších
                log.exception("Spracovanie Telegram aktualizácie zlyhalo")


def start() -> list:
    """Spustí čítanie aktualizácií pre každý použitý token (hlavný, LIVE, krypto). Vráti spustené vlákna."""
    if not config.TELEGRAM_VKLAD:
        return []
    tokens = []
    for t in (config.TELEGRAM_TOKEN, config.TELEGRAM_LIVE_TOKEN, config.TELEGRAM_CRYPTO_TOKEN):
        if t and t not in tokens:
            tokens.append(t)
    threads = []
    for i, t in enumerate(tokens):
        th = threading.Thread(target=_poll, args=(t,), daemon=True, name=f"tg-vklad-{i}")
        th.start()
        threads.append(th)
    if threads:
        log.info("Telegram kalkulačka vkladov zapnutá (tlačidlá 50/100/200/500 + ✍️ Vklad, /vklad), botov: %d", len(threads))
    return threads
