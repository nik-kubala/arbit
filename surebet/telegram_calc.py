"""Telegram kalkulačka vkladov (10. 11. 2026, návrh používateľa).

Používateľ si napíše botovi `/vklad 250` (súkromne alebo v skupine) – suma sa uloží pre jeho Telegram účet.
Pod každým tipom je tlačidlo „🧮 Môj vklad“: po kliknutí sa len jemu zobrazí okno s vkladmi na každú stávkovku
pre jeho sumu (rozdelenie podľa kurzov, celé eurá, garantovaná výplata a zisk). Tip v kanáli/skupine ostáva
s pôvodným vkladom TOTAL_STAKE, každý si prepočíta svoj.

Bot musí prijímať aktualizácie: jedno vlákno na token číta getUpdates (dlhé čakanie). Webhook sa nepoužíva
(server nemá HTTPS). Vypnutie: TELEGRAM_VKLAD=0.
"""
from __future__ import annotations

import html
import json
import logging
import re
import threading
import time
from pathlib import Path

import requests

from . import config

log = logging.getLogger("surebet.telegram_calc")

STAKES_FILE = Path("telegram_vklad.json")     # {user_id: suma}
TIPS_FILE = Path("telegram_tipy.json")        # {"chat:message_id": {...tip...}}
MAX_TIPS = 400
MAX_USERS = 2000
MIN_AMOUNT, MAX_AMOUNT = 2.0, 100000.0
POPUP_LIMIT = 200                              # Telegram: text okna max 200 znakov

_LOCK = threading.Lock()
_STAKES: dict | None = None
_TIPS: dict | None = None


# ---------- úložisko ----------
def _load(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(path: Path, data: dict) -> None:
    try:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)                       # atomicky – reštart uprostred zápisu nepoškodí súbor
    except OSError:
        log.exception("Zápis %s zlyhal", path)


def get_amount(user_id) -> float | None:
    global _STAKES
    with _LOCK:
        if _STAKES is None:
            _STAKES = _load(STAKES_FILE)
        v = _STAKES.get(str(user_id))
    return float(v) if v else None


def set_amount(user_id, amount: float) -> None:
    global _STAKES
    with _LOCK:
        if _STAKES is None:
            _STAKES = _load(STAKES_FILE)
        _STAKES[str(user_id)] = round(float(amount), 2)
        while len(_STAKES) > MAX_USERS:         # pri zneužití neprerásť donekonečna
            _STAKES.pop(next(iter(_STAKES)))
        _save(STAKES_FILE, _STAKES)


def parse_amount(text: str) -> float | None:
    """'/vklad 250', '/vklad@bot 250,5 €', '250' -> číslo; mimo rozsahu / nezmysel -> None."""
    t = re.sub(r"^/\w+(@\w+)?", "", text.strip()).strip()
    m = re.match(r"^(\d+(?:[.,]\d{1,2})?)\s*(?:€|eur|euro|e)?$", t, re.I)
    if not m:
        return None
    v = float(m.group(1).replace(",", "."))
    return v if MIN_AMOUNT <= v <= MAX_AMOUNT else None


# ---------- tipy ----------
def _short(market: str, outcome: str, sport: str) -> str:
    if market in ("h2h", "h2h_regtime") and outcome in ("home", "draw", "away"):
        return {"home": "1", "draw": "X", "away": "2"}[outcome]
    from .notifier import _label
    return re.sub(r"<[^>]+>", "", html.unescape(_label(market, outcome, sport)))[:24]


def register(chat_id, message_id, sb) -> None:
    """Zapamätá kurzy tipu, aby sa dal prepočítať pre ľubovoľnú sumu. Volá sa po odoslaní/úprave správy."""
    global _TIPS
    if not isinstance(message_id, int) or isinstance(message_id, bool):
        return
    legs = []
    for l in sb.legs:
        name = "Tipsport" if l.bookmaker in ("TipsportCZ", "TipsportSK") else l.bookmaker
        legs.append({"book": name, "pick": _short(sb.market, l.outcome, sb.event.sport), "price": l.price})
    with _LOCK:
        if _TIPS is None:
            _TIPS = _load(TIPS_FILE)
        _TIPS[f"{chat_id}:{message_id}"] = {"legs": legs, "at": time.time()}
        if len(_TIPS) > MAX_TIPS:
            for k in sorted(_TIPS, key=lambda k: _TIPS[k].get("at", 0))[:len(_TIPS) - MAX_TIPS]:
                _TIPS.pop(k, None)
        _save(TIPS_FILE, _TIPS)


def _tip(chat_id, message_id) -> dict | None:
    global _TIPS
    with _LOCK:
        if _TIPS is None:
            _TIPS = _load(TIPS_FILE)
        return _TIPS.get(f"{chat_id}:{message_id}")


def stakes_text(tip: dict, amount: float, currency: str = "€") -> str:
    """Text okna: vklady na každú stávkovku pre danú sumu (rovnaký výpočet ako v tipe, celé eurá)."""
    from .arbitrage import calc_stakes
    legs = tip["legs"]
    _profit, stakes = calc_stakes([l["price"] for l in legs], amount, config.STAKE_ROUND)
    payout = min(s * l["price"] for s, l in zip(stakes, legs))
    total = sum(stakes)
    head = f"Vklad {total:g} {currency}:"
    tail = f"Výplata min. {payout:.2f} {currency} · zisk {payout - total:+.2f} {currency} ({(payout / total - 1) * 100:.2f} %)"
    full = [head] + [f"{l['book']} {l['pick']} @{l['price']}: {s:g} {currency}" for l, s in zip(legs, stakes)] + [tail]
    text = "\n".join(full)
    if len(text) > POPUP_LIMIT:                  # zhustiť: bez označenia tipu
        text = "\n".join([head] + [f"{l['book']} @{l['price']}: {s:g} {currency}" for l, s in zip(legs, stakes)] + [tail])[:POPUP_LIMIT]
    return text


# ---------- Telegram ----------
def _api(token: str, method: str, **payload):
    try:
        return requests.post(f"https://api.telegram.org/bot{token}/{method}", json=payload,
                             timeout=payload.get("timeout", 0) + 15)
    except requests.RequestException as ex:
        log.warning("Telegram %s nedostupný: %s", method, ex)
        return None


HELP = ("🧮 <b>Kalkulačka vkladov</b>\nNapíš <code>/vklad 250</code> – nastavíš si, koľko chceš staviť na jeden tip. "
        "Pod tipom stlač <b>🧮 Môj vklad</b> a zobrazí sa ti, koľko dať na ktorú stávkovku (len tebe).")


def handle_update(token: str, upd: dict) -> None:
    """Spracuje jednu aktualizáciu: príkaz /vklad alebo kliknutie na 🧮 Môj vklad."""
    cb = upd.get("callback_query")
    if cb:
        if cb.get("data") != "calc":
            _api(token, "answerCallbackQuery", callback_query_id=cb.get("id"))
            return
        msg = cb.get("message") or {}
        uid = (cb.get("from") or {}).get("id")
        tip = _tip((msg.get("chat") or {}).get("id"), msg.get("message_id"))
        amount = get_amount(uid)
        if not tip:
            text = "Tento tip už nemám v pamäti (starší ako ~400 tipov)."
        elif not amount:
            text = "Najprv si nastav vklad: napíš botovi /vklad 250 (súkromne alebo do skupiny)."
        else:
            text = stakes_text(tip, amount, config.CURRENCY)
        _api(token, "answerCallbackQuery", callback_query_id=cb.get("id"), text=text, show_alert=True)
        return
    msg = upd.get("message") or {}
    text = (msg.get("text") or "").strip()
    if not text.startswith(("/vklad", "/start", "/pomoc", "/help")):
        return
    uid, chat = (msg.get("from") or {}).get("id"), (msg.get("chat") or {}).get("id")
    if uid is None or chat is None:
        return
    if text.startswith("/vklad"):
        arg = re.sub(r"^/vklad(@\w+)?", "", text).strip()
        if not arg:
            cur = get_amount(uid)
            reply = (f"Tvoj vklad: <b>{cur:g} {config.CURRENCY}</b>. Zmena: <code>/vklad 250</code>" if cur
                     else "Vklad nemáš nastavený. Napíš <code>/vklad 250</code>.")
        else:
            v = parse_amount(text)
            if v is None:
                reply = f"Neplatná suma. Napíš napr. <code>/vklad 250</code> (od {MIN_AMOUNT:g} do {MAX_AMOUNT:g} {config.CURRENCY})."
            else:
                set_amount(uid, v)
                reply = f"✅ Tvoj vklad: <b>{v:g} {config.CURRENCY}</b>. Pod tipom stlač 🧮 Môj vklad."
    else:
        reply = HELP
    _api(token, "sendMessage", chat_id=chat, text=reply, parse_mode="HTML",
         reply_to_message_id=msg.get("message_id"), allow_sending_without_reply=True)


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
        log.info("Telegram kalkulačka vkladov zapnutá (/vklad + tlačidlo 🧮 Môj vklad), botov: %d", len(threads))
    return threads
