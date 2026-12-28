"""Telegram kalkulačka vkladov (10. 11. 2026, návrh používateľa).

Pod každým tipom sú tlačidlá 50 / 100 / 200 / 500 a „✍️ Vklad“. Tlačidlo so sumou nastaví vklad hneď; „✍️ Vklad“ otvorí
pole na zadanie ľubovoľnej sumy (Telegram nemá pole priamo v tlačidle, preto výzva „napíš sumu“). Po nastavení sa:
  • správa s tipom PREPÍŠE na nové vklady (rozdelenie podľa kurzov, celé eurá, výplata, zisk),
  • prepočítajú aj ostatné čerstvé tipy v tom istom chate (zápas ešte nezačal),
  • všetky ĎALŠIE tipy chodia rovno s touto sumou.
Súkromný chat s botom: suma patrí chatu (= tebe), správa sa prepíše a ďalšie tipy chodia s ňou.
Skupina/kanál: správa je jedna pre všetkých, preto sa NEPREPISUJE. Suma patrí konkrétnemu používateľovi (Telegram ID)
a vklady sa mu ukážu v okne len jemu (tlačidlá sumy / „🧮 Môj vklad“). Tip v skupine ostáva s pôvodným TOTAL_STAKE.
Príkaz `/vklad 250` nastaví sumu rovnako.

Tip sa ukladá ako dáta, no prepočet vyžaduje stále platné kurzy a spojitosť lokálneho zdroja.
Bot číta aktualizácie cez getUpdates (webhook nejde – server nemá HTTPS). Vypnutie: TELEGRAM_VKLAD=0.
"""
from __future__ import annotations

import dataclasses
import html
import json
import logging
import math
import pickle
import re
import threading
import time
from collections import deque
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import requests

from . import config

log = logging.getLogger("surebet.telegram_calc")

AMOUNTS_FILE = Path("telegram_vklad.json")    # {chat_id: suma}
TIPS_FILE = Path("telegram_tipy.pkl")         # {"chat:message_id": {...}} – vlastné dáta bota
MAX_TIPS = 300
MAX_CHATS = 2000
POPUP_LIMIT = 200                              # Telegram: text okna max 200 znakov
TEMP_MSG_SEC = 45
DELETE_MAX_SEC = 48 * 3600                     # staršiu správu už Telegram bota zmazať nenechá
DELETE_TRIES = 10
POLL_SEC = 8                                   # dlhé čakanie getUpdates; klik musí dôjsť do 15 s, inak ho Telegram zahodí                              # dočasná správa so vkladmi v skupine sa po čase zmaže
MIN_AMOUNT, MAX_AMOUNT = 2.0, 1000000.0
REWRITE_MAX_AGE_SEC = 6 * 3600                # ostatné tipy sa prepočítajú len čerstvé
REWRITE_MAX_COUNT = 25
EDIT_WAIT_SEC = 20                             # dlhšie čakanie po HTTP 429 úpravu tipu ukončí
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
    except OSError as exc:
        log.error("Zápis údajov kalkulačky zlyhal: %s", type(exc).__name__)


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


def is_private(chat_id) -> bool:
    """Súkromný chat s botom (kladné ID). Skupiny/kanály majú záporné ID (alebo @meno) – správa je tam spoločná."""
    try:
        return int(chat_id) > 0
    except (TypeError, ValueError):
        return False


def _get_amount(key: str) -> float | None:
    global _AMOUNTS
    with _LOCK:
        if _AMOUNTS is None:
            _AMOUNTS = _load_json(AMOUNTS_FILE)
        v = _AMOUNTS.get(key)
    return float(v) if v else None


def _set_amount(key: str, amount: float) -> None:
    global _AMOUNTS
    with _LOCK:
        if _AMOUNTS is None:
            _AMOUNTS = _load_json(AMOUNTS_FILE)
        _AMOUNTS[key] = round(float(amount), 2)
        while len(_AMOUNTS) > MAX_CHATS:
            _AMOUNTS.pop(next(iter(_AMOUNTS)))
        _atomic(AMOUNTS_FILE, json.dumps(_AMOUNTS).encode("utf-8"))


def chat_amount(chat_id) -> float | None:
    """Suma chatu – len v súkromnom chate. V skupine/kanáli je správa spoločná, tam suma chatu neexistuje."""
    return _get_amount(str(chat_id)) if is_private(chat_id) else None


def user_amount(user_id) -> float | None:
    return _get_amount(f"u{user_id}")


def set_user_amount(user_id, amount: float) -> None:
    _set_amount(f"u{user_id}", amount)


def set_chat_amount(chat_id, amount: float) -> None:
    _set_amount(str(chat_id), amount)


def _n(v) -> str:
    """Suma bez vedeckého zápisu: 1000000 -> '1 000 000', 250.5 -> '250.5'."""
    v = float(v)
    whole = abs(v - round(v)) < 0.005
    txt = f"{v:,.0f}" if whole else f"{v:,.2f}".rstrip("0").rstrip(".")
    return txt.replace(",", " ")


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
    """Kópia surebetu s vkladmi prepočítanými na `amount` (rovnaký výpočet ako v tipe: celé eurá, reálny zisk).
    Neplatná suma (mimo MIN/MAX alebo non-finite) alebo neplatný kurz -> pôvodný tip bez zmeny
    (predtým calc_stakes vyhadzoval / delil nulou; volajúci z UI sumu síce kontroluje, tipy z pickle nie vždy)."""
    if not isinstance(amount, (int, float)) or isinstance(amount, bool) or not math.isfinite(amount) \
            or not (MIN_AMOUNT <= amount <= MAX_AMOUNT):
        return sb
    from .arbitrage import calc_stakes, valid_price
    if not sb.legs or len(sb.legs) < 2 or not all(valid_price(l.price) for l in sb.legs):
        return sb
    try:
        _, stakes = calc_stakes([l.price for l in sb.legs], amount, config.STAKE_ROUND)
    except ValueError:
        return sb
    f_stakes = [Fraction(Decimal(str(s))) for s in stakes]
    f_prices = [Fraction(Decimal(str(l.price))) for l in sb.legs]
    total_f = sum(f_stakes)
    net_f = min(s * p for s, p in zip(f_stakes, f_prices)) - total_f
    profit = float((net_f / total_f) * 100) if total_f > 0 else 0.0
    legs = [dataclasses.replace(l, stake=s) for l, s in zip(sb.legs, stakes)]
    return dataclasses.replace(sb, legs=legs, profit_pct=profit, total_stake=float(total_f))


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
        from .arbitrage import leg_market

        markets = {}
        for leg in sb.legs:
            if leg.quote is not None:
                key = leg_market(sb.market, leg.outcome)
                markets.setdefault(key, {}).setdefault(leg.outcome, []).append(leg.quote)
        proof = sb.event.identity_proof
        if proof is not None:
            proof = dataclasses.replace(proof, native={
                mid: dataclasses.replace(ev, markets={}) for mid, ev in proof.native.items()
            })
        return dataclasses.replace(sb, event=dataclasses.replace(sb.event, markets=markets, identity_proof=proof))
    group = group or [best]
    tail_text = ""
    if tail and len(group) > 4:
        from .notifier import market_label
        tail_text = "\n   … " + ", ".join(f"{market_label(x.market)} {x.profit_pct:.1f}%" for x in group[4:8])
    return {"best": strip(best), "others": [strip(x) for x in group[1:4]], "alts": [(t, strip(a)) for t, a in (alts or [])],
            "notes": notes, "tail": tail_text, "tag": tag, "prefix": prefix}


# ---------- tlačidlá ----------
_USERNAMES: dict = {}


def bot_username(token: str) -> str:
    """@meno bota (getMe, pamätá sa) – na odkaz „✍️ Iná suma“ do súkromného chatu s botom."""
    if not token:
        return ""
    if token not in _USERNAMES:
        r = _api(token, "getMe")
        try:
            name = ((r.json().get("result") or {}).get("username") or "") if r is not None and r.ok else ""
        except (ValueError, AttributeError):
            name = ""
        if not name:
            return ""                              # neukladať neúspech – skúsi sa pri ďalšom tipe
        _USERNAMES[token] = name
    return _USERNAMES[token]


def markup(chat_id, token: str = "") -> dict:
    # bez predvolených súm 50/100/200/500 (rozhodnutie používateľa 11. 11.) – každý si zadá vlastnú
    if not is_private(chat_id):                  # skupina/kanál: tlačidlá sú spoločné, suma je pre každého zvlášť
        name = bot_username(token)
        # vlastná suma: v kanáli sa nedá odpísať, preto súkromný chat s botom (funguje v kanáli aj skupine)
        ask = ({"text": "✍️ Iná suma", "url": f"https://t.me/{name}?start=vklad"} if name
               else {"text": "✍️ Iná suma", "callback_data": "ask"})
        return {"inline_keyboard": [[{"text": "🧮 Môj vklad", "callback_data": "mine"}, ask]]}
    cur = chat_amount(chat_id) or config.TELEGRAM_VKLAD_DEFAULT
    return {"inline_keyboard": [[{"text": f"✍️ Vklad: {_n(cur)} {config.CURRENCY} – zmeniť", "callback_data": "ask"}]]}


def stakes_text(parts: dict, amount: float) -> str:
    """Text okna (max 200 znakov): vklady na každú stávkovku pre danú sumu – vidí ho len ten, kto klikol."""
    from .notifier import _label
    sb = rescale(parts["best"], amount)
    ev, cur = sb.event, config.CURRENCY
    names = [("Tipsport" if l.bookmaker in ("TipsportCZ", "TipsportSK") else l.bookmaker,
              re.sub(r"<[^>]+>", "", html.unescape(_label(sb.market, l.outcome, ev.sport, ev.home, ev.away)))) for l in sb.legs]
    f_stakes = [Fraction(Decimal(str(l.stake))) for l in sb.legs]
    f_prices = [Fraction(Decimal(str(l.price))) for l in sb.legs]
    total_f = sum(f_stakes) * 100
    total_cents = total_f.numerator // total_f.denominator
    payout_cents = min((s * p * 100).numerator // (s * p * 100).denominator for s, p in zip(f_stakes, f_prices))
    payout = payout_cents / 100.0
    net_eur = (payout_cents - total_cents) / 100.0
    tail = f"Výplata {payout:.2f} {cur} · zisk {net_eur:+.2f} {cur} ({sb.profit_pct:.2f} %)"
    for pick_len in (40, 22, 0):
        lines = [f"Vklad {_n(sb.total_stake)} {cur}:"]
        for (n, pick), l in zip(names, sb.legs):
            lines.append(f"{n}{' ' + pick[:pick_len] if pick_len else ''} @{l.price}: {_n(l.stake)} {cur}")
        text = "\n".join(lines + [tail])
        if len(text) <= POPUP_LIMIT:
            return text
    return text[:POPUP_LIMIT]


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


def _current_tip(tip: dict) -> bool:
    """Pôvodný výpočet vkladu nesmie oživiť historický alebo už neplatný tip."""
    from .ingestion.runtime import STORE
    from .match_store import evidence_snapshot
    from . import publication
    from .publication import validate_current

    now = time.time()
    evidence = evidence_snapshot(now=now)
    parts = tip["parts"]
    bets = [parts["best"], *parts.get("others", ()), *(sb for _, sb in parts.get("alts", ()))]
    for sb in bets:
        if (not getattr(sb, "identity_verified", False) or not getattr(sb, "identity_valid_until", None)
                or sb.identity_valid_until <= now):
            return False
    age = (config.LIVE_MAX_AGE_SEC if bets[0].event.live else config.MAX_ODDS_AGE_MIN * 60) or None
    try:                                       # vynútené revalidácie publikácie (ROI ≥ 20 %) zdieľa scanner
        from .main import _ANOMALY_RECHECK
    except Exception:  # noqa: BLE001 – bez scannera (izolovaný beh) len politika čerstvosti
        recheck = {}
    else:
        recheck = _ANOMALY_RECHECK
    def anomalies(cand_key):
        hit = recheck.get(cand_key)
        return (hit[0], hit[1]) if hit is not None else None
    return validate_current((dataclasses.replace(sb) for sb in bets), evidence, age, STORE,
                            policy=publication.prematch_policy(), anomalies=anomalies)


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
    return t if t is not None and _current_tip(t) else None


def known_chat(chat_id) -> bool:
    global _TIPS
    with _LOCK:
        if _TIPS is None:
            _TIPS = _load_tips()
        return any(t.get("chat") == str(chat_id) for t in _TIPS.values())


# ---------- Telegram ----------
WORKERS = 32                                   # súbežné kliky (vlákna väčšinu času len čakajú na Telegram)
_SESSION = requests.Session()                  # opakované spojenie (bez nového TLS pri každom kliku)
_SESSION.mount("https://", requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=WORKERS))


def _api(token: str, method: str, *, wait: float = 0, allowed=None, raise_limited: bool = False, **payload):
    """`wait` = koľko sekúnd smie čakať po HTTP 429, `allowed` = overenie tesne pred odoslaním.
    `raise_limited` = neodoslané pre čakanie ohlási výnimkou TelegramLimited namiesto None."""
    from .notifier import TelegramLimited, telegram_send
    chat = payload.get("chat_id")
    t0 = time.time()

    def post():
        nonlocal t0
        t0 = time.time()
        if method == "getUpdates":               # vlastné spojenie, krátky limit: zaseknuté spojenie sa obnoví do pár sekúnd
            return requests.post(f"https://api.telegram.org/bot{token}/{method}", json=payload,
                                 timeout=(5, payload.get("timeout", 0) + 5))
        return _SESSION.post(f"https://api.telegram.org/bot{token}/{method}", json=payload, timeout=(5, 15))

    try:
        r = post() if chat is None else telegram_send(
            token, chat, wait, post, allowed=allowed, default=5 if method == "editMessageReplyMarkup" else 3)
    except TelegramLimited:
        log.warning("Telegram %s neodoslaný: trvá čakanie po HTTP 429", method)
        if raise_limited:
            raise
        return None
    except requests.RequestException as ex:
        log.warning("Telegram %s nedostupný: %s", method, type(ex).__name__)
        return None
    if r is None:
        return None
    if not r.ok and (r.status_code == 429 or "not modified" not in r.text):
        log.warning("Telegram %s odmietol (HTTP %s, %.1f s)", method, r.status_code, time.time() - t0)
    elif method != "getUpdates" and time.time() - t0 > 2:
        log.warning("Telegram %s pomalý: %.1f s", method, time.time() - t0)
    return r


def _edit(token: str, tip: dict, amount: float) -> bool:
    from .notifier import fit_telegram
    try:
        if not _current_tip(tip):
            return False
        text = fit_telegram(render(tip["parts"], amount))
    except Exception as exc:  # noqa: BLE001
        log.error("Prepočet tipu zlyhal: %s", type(exc).__name__)
        return False
    base = {"chat_id": tip["chat"], "message_id": tip["mid"], "disable_web_page_preview": True,
            "reply_markup": markup(tip["chat"])}
    for payload in ({"text": text, "parse_mode": "HTML"}, {"text": html.unescape(re.sub(r"<[^>]+>", "", text))}):
        r = _api(token, "editMessageText", wait=EDIT_WAIT_SEC, allowed=lambda: _current_tip(tip), **base, **payload)
        if r is not None and (r.ok or (r.status_code != 429 and "not modified" in r.text)):
            return True
    return False


def apply_amount(token: str, chat_id, amount: float, first_mid=None, background: bool = True) -> None:
    """Nastaví sumu chatu, prepíše klikaný tip a (na pozadí) ostatné čerstvé tipy chatu."""
    from .notifier import telegram_wait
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
            if not telegram_wait(token, chat_id, EDIT_WAIT_SEC):
                log.warning("Prepočet ostatných tipov prerušený: dlhé čakanie po HTTP 429")
                return
            _edit(token, t, amount)
            time.sleep(0.4)                       # Telegram limit úprav (~20/min v skupine)

    if background:
        threading.Thread(target=rest, daemon=True, name="tg-vklad-rewrite").start()
    else:
        rest()


_DELETES: dict = {}                            # čakajúce mazania podľa (ID bota, chat); každý chat obsluhuje jedno vlákno
_DELETES_LOCK = threading.Lock()


def _delete_now(token: str, chat, mid, limit: float) -> None:
    for _ in range(DELETE_TRIES):
        left = limit - time.monotonic()
        if left <= 0:
            return
        r = _api(token, "deleteMessage", wait=left, chat_id=chat, message_id=mid)
        if r is None or r.status_code != 429:
            return


def _delete(token: str, chat, mid, delay: float = 0, background: bool = True) -> None:
    """Zmaže správu po `delay` s; čakanie po HTTP 429 mazanie odloží, nezahodí."""
    from .notifier import _retry_key
    key, limit = _retry_key(token, chat), time.monotonic() + DELETE_MAX_SEC

    def run():
        with _DELETES_LOCK:
            queue = _DELETES.get(key)
            if queue is not None:                 # chat už obsluhuje iné vlákno, dokončí aj toto mazanie
                queue.append((mid, limit))
                return
            queue = _DELETES[key] = deque([(mid, limit)])
        while True:
            with _DELETES_LOCK:
                if not queue:
                    del _DELETES[key]
                    return
                item = queue.popleft()
            try:
                _delete_now(token, chat, *item)
            except Exception as exc:  # noqa: BLE001 – chyba jedného mazania nesmie zablokovať ďalšie
                log.error("Mazanie správy zlyhalo: %s", type(exc).__name__)

    if not background:
        run()
        return
    t = threading.Timer(delay, run)
    t.daemon = True
    t.start()


def _temp(token: str, chat, text: str, reply_to=None, ttl: int = TEMP_MSG_SEC, background: bool = True, **extra) -> None:
    """Pošle krátku správu do skupiny a po `ttl` s ju zmaže (aby sa skupina nezaplnila potvrdeniami).
    `extra` ide do `_api`, teda aj `allowed`."""
    r = _api(token, "sendMessage", chat_id=chat, text=text, reply_to_message_id=reply_to,
             allow_sending_without_reply=True, disable_notification=True, **extra)
    try:
        mid = (r.json().get("result") or {}).get("message_id") if r is not None and r.ok else None
    except ValueError:
        mid = None
    if mid and background and ttl > 0:
        _delete(token, chat, mid, ttl)


def _mention(user: dict) -> tuple[str, list]:
    """Text „✍️ Meno, napíš sumu…“ + označenie používateľa (force_reply selective sa zobrazí len jemu)."""
    name = (user.get("first_name") or user.get("username") or "kamarát").strip()[:40] or "kamarát"
    off = len("✍️ ".encode("utf-16-le")) // 2
    ent = [{"type": "text_mention", "offset": off, "length": len(name.encode("utf-16-le")) // 2, "user": {"id": user.get("id")}}]
    return f"✍️ {name}, napíš sumu vkladu v € (napr. 250)", ent


def handle_update(token: str, upd: dict, background: bool = True) -> None:
    """Spracuje jednu aktualizáciu: tlačidlo sumy, „🧮 Môj vklad“, „✍️ Vklad“, odpoveď so sumou, príkaz /vklad."""
    cb = upd.get("callback_query")
    if cb:
        t0 = time.time()
        try:
            _callback(token, cb, background)
        finally:
            log.info("Klik v kalkulačke spracovaný za %.2f s", time.time() - t0)
        return
    _message(token, upd, background)


def _callback(token: str, cb: dict, background: bool) -> None:
    if True:
        msg = cb.get("message") or {}
        user = cb.get("from") or {}
        uid = user.get("id")
        chat, mid, data = (msg.get("chat") or {}).get("id"), msg.get("message_id"), cb.get("data") or ""
        private = is_private(chat)
        qid = cb.get("id")
        tip = _tip(chat, mid) if chat is not None else None
        parsed = _review_parse(data)
        if parsed is not None:
            _review_verdict(token, cb, parsed, qid, chat, mid)
            return
        if data.startswith("amt:") or data == "mine":
            v = parse_amount(data[4:]) if data.startswith("amt:") else (chat_amount(chat) if private else user_amount(uid))
            if not tip:
                _api(token, "answerCallbackQuery", callback_query_id=qid, show_alert=True,
                     text="Tento tip už nemám v pamäti – skús novší tip.")
            elif v is None:
                _api(token, "answerCallbackQuery", callback_query_id=qid, show_alert=True,
                     text="Najprv si nastav svoju sumu: stlač ✍️ Iná suma a napíš ju botovi.")
            elif private:                         # súkromný chat: správa je len tvoja – prepíše sa
                _api(token, "answerCallbackQuery", callback_query_id=qid, text=f"Vklad {_n(v)} {config.CURRENCY}")
                apply_amount(token, chat, v, mid, background)
            else:                                 # skupina/kanál: správa je spoločná – vklady ukáž len klikajúcemu
                if data.startswith("amt:") and uid is not None:
                    set_user_amount(uid, v)
                if _current_tip(tip):
                    _api(token, "answerCallbackQuery", callback_query_id=qid, show_alert=True, text=stakes_text(tip["parts"], v))
                else:
                    _api(token, "answerCallbackQuery", callback_query_id=qid, show_alert=True, text="Tip už nie je platný.")
        elif data == "ask":
            _api(token, "answerCallbackQuery", callback_query_id=qid)
            if tip:
                if private:
                    _api(token, "sendMessage", chat_id=chat, text=PROMPT, reply_to_message_id=mid,
                         allow_sending_without_reply=True,
                         reply_markup={"force_reply": True, "selective": True, "input_field_placeholder": "250"})
                else:
                    text, ent = _mention(user)
                    _api(token, "sendMessage", chat_id=chat, text=text, entities=ent, reply_to_message_id=mid,
                         allow_sending_without_reply=True,
                         reply_markup={"force_reply": True, "selective": True, "input_field_placeholder": "250"})
        else:
            _api(token, "answerCallbackQuery", callback_query_id=qid)


# ---------- revízie párov (WP2.B2, plán 8.7): tlačidlá ✅/🔁/❌ pod neistým tipom ----------

def _review_store(reset: bool = False):
    """Register (rovnaký súbor ako scanner, WAL): panelový mód, nijaké migrácie, len krátke
    zápisy override/revízie. Pri neexistujúcom/chybnom súbore je stateless a verdikt ide
    aspoň do JSON zrkadla. reset=True otvorí znova (testy menia cestu súboru)."""
    from . import match_store
    try:
        st = getattr(_review_store, "_st", None)
        if st is None or reset:
            if st is not None:
                try:
                    st.close()
                except Exception:  # noqa: BLE001
                    pass
            st = _review_store._st = match_store.MatchStore(panel=True)
    except Exception:  # noqa: BLE001 – klik nesmie spadnúť na registri
        st = None
    return st


def _review_parse(data: str):
    """'rv<id>.<kód>' -> (rid, verdict); None pre všetko ostatné (kalkulačka má svoje callbacky)."""
    from . import review as _review
    try:
        return _review.parse_callback(data)
    except Exception:  # noqa: BLE001
        return None


def _review_verdict(token: str, cb: dict, parsed, qid, chat, mid) -> None:
    """Verdikt operátora (8.7): len chat z ALERT_CHAT_IDS; override + uzavreté revízie;
    správa sa upraví na výsledok. Idempotentné – druhý klik už nič nezmení."""
    from . import review as _review
    rid, verdict = parsed
    user = cb.get("from") or {}
    name = user.get("first_name") or user.get("username") or str(user.get("id") or "?")
    def say(text, alert=False):
        _api(token, "answerCallbackQuery", callback_query_id=qid, show_alert=alert, text=text)
    if not _review.allowed_chat(chat):          # O-3: cudzí človek nemá čo rozhodovať
        log.warning("Verdikt od neautorizovaného chatu")
        say("Toto nie je tvoj tip na rozhodnutie.", alert=True)
        return
    st = _review_store()
    if st is None:
        say("Register párovania nie je dostupný – verdikt sa nedá zapísať.", alert=True)
        return
    author = f"tg:{user.get('id') or '?'} ({name})"
    res = _review.apply_verdict(st, rid, verdict, author=author, reason=f"telegram chat {chat}")
    if res == "gone":
        say("Táto revízia už je vyriešená.", alert=True)
        _review_edit_msg(token, chat, mid, None, "ℹ️ Revízia už bola vyriešená.")
        return
    if res == "error":
        say("Verdikt sa nepodarilo zapísať – skús to znova.", alert=True)
        return
    say({"same": "✅ Potvrdené: rovnaký zápas.",
         "same_swapped": "🔁 Potvrdené: rovnaký zápas, opačné strany.",
         "different": "❌ Označené ako iný zápas – pár je zablokovaný."}[verdict])
    _review_edit_msg(token, chat, mid, mid and parsed, None)


def _review_edit_msg(token: str, chat, mid, parsed, note: str | None) -> None:
    """Upraví správu neistého tipu: odstráni tlačidlá a pripojí verdikt (8.7).
    Telegram editMessageText bez textu nie je možný – správa sa prečíta z našej mapy
    prov_buttons.json (uchováva pôvodný text zaslaný operátorovi)."""
    from . import review as _review
    if not isinstance(mid, int) or chat is None:
        return
    rec = _review.lookup_msg(chat, mid)
    text = (rec or {}).get("text") or ""
    verdict_line = note or _verdict_line(parsed[1] if parsed else None)
    if not text:
        # bez pôvodného textu nemôžeme editovať (Telegram by správu vymazal) – len odstránime tlačidlá
        _api(token, "editMessageReplyMarkup", chat_id=chat, message_id=mid, reply_markup={"inline_keyboard": []})
        return
    _api(token, "editMessageText", chat_id=chat, message_id=mid,
         text=text + "\n\n" + verdict_line, parse_mode="HTML",
         reply_markup={"inline_keyboard": []})


def _verdict_line(verdict: str | None) -> str:
    return {"same": "✅ <b>POTVRDENÉ OPERÁTOROM</b> – rovnaký zápas.",
            "same_swapped": "🔁 <b>POTVRDENÉ OPERÁTOROM</b> – rovnaký zápas, opačné strany.",
            "different": "❌ <b>INÝ ZÁPAS</b> – pár je zablokovaný, kým sa verdikt nezruší.",
            None: "ℹ️ Revízia bola vyriešená."}[verdict]


def _message(token: str, upd: dict, background: bool) -> None:
    msg = upd.get("message") or {}
    text = (msg.get("text") or "").strip()
    chat = (msg.get("chat") or {}).get("id")
    user = msg.get("from") or {}
    uid = user.get("id")
    if chat is None or not text:
        return
    private = is_private(chat)
    rt = msg.get("reply_to_message") or {}
    rtt = rt.get("text") or ""
    is_answer = bool((rt.get("from") or {}).get("is_bot") and rtt.startswith("✍️") and "sumu vkladu" in rtt)
    reply = dict(reply_to_message_id=msg.get("message_id"), allow_sending_without_reply=True)
    m_oz = re.match(r"^/oznam(?:@\w+)?\s+(.+)$", text, re.S) if private else None
    if m_oz:                                  # 11. 11.: oznámenie správcu do uvítacieho kanála
        if str(chat) in config.ALERT_CHAT_IDS:
            from .info_channel import post
            out = post(html.escape(m_oz.group(1).strip()))
        else:
            out = "Oznámenia môžu posielať len správcovia."
        _api(token, "sendMessage", chat_id=chat, text=out, **reply)
        return
    if private and re.match(r"^/?zbera[cč]e(@\w+)?$", text, re.I):   # 11. 11.: stav zberačov na požiadanie
        if str(chat) in config.ALERT_CHAT_IDS:
            from .alerts import status_report
            _api(token, "sendMessage", chat_id=chat, parse_mode="HTML", text=status_report(), **reply)
        else:
            _api(token, "sendMessage", chat_id=chat, **reply,
                 text="Stav zberačov je len pre správcov (ALERT_CHAT_IDS v paneli). Svoje ID zistíš príkazom /id.")
        return
    if private and re.match(r"^/id(@\w+)?$", text):      # 11. 11.: ID pre ALERT_CHAT_IDS (upozornenia zberačov súkromne)
        _api(token, "sendMessage", chat_id=chat, parse_mode="HTML", **reply,
             text=f"Tvoje Telegram ID: <code>{chat}</code>\nZadaj ho v paneli do „Upozornenia zberačov len súkromne“ (ALERT_CHAT_IDS).")
        return
    if private and not known_chat(chat):         # súkromný chat s botom (z tlačidla „✍️ Iná suma“): stačí napísať číslo
        if is_answer or text.startswith(("/vklad", "/start", "/pomoc", "/help")) or parse_amount(text) is not None:
            _personal(token, chat, uid, text, True if parse_amount(text) is not None else is_answer, reply)
        return
    if not (is_answer or text.startswith(("/vklad", "/start", "/pomoc", "/help"))):
        return
    if text.startswith(("/start", "/pomoc", "/help")):
        _api(token, "sendMessage", chat_id=chat, parse_mode="HTML", **reply,
             text="🧮 <b>Kalkulačka vkladov</b>\nPod každým tipom vyber sumu (50 / 100 / 200 / 500) alebo stlač "
                  + ("<b>✍️ Vklad</b> a napíš vlastnú. Správa sa prepíše a ďalšie tipy prídu s tvojou sumou." if private else
                     "<b>✍️ Iná suma</b> a napíš vlastnú. Vklady na stávkovky uvidíš len ty (tlačidlo <b>🧮 Môj vklad</b>); "
                     "tvoja suma nemení správu ostatným."))
        return
    if not known_chat(chat):
        _api(token, "sendMessage", chat_id=chat, **reply,
             text="Vklad sa nastavuje v chate, kam chodia tipy (tlačidlami pod tipom alebo príkazom /vklad 250 tam).")
        return
    arg = text if is_answer else re.sub(r"^/vklad(@\w+)?", "", text).strip()
    cur = (chat_amount(chat) or config.TELEGRAM_VKLAD_DEFAULT) if private else user_amount(uid)
    if not arg:
        shown = f"<b>{_n(cur)} {config.CURRENCY}</b>" if cur else "nenastavený"
        msg_text = f"Tvoj vklad: {shown}. Zmena: <code>/vklad 250</code>"
        if private:
            _api(token, "sendMessage", chat_id=chat, parse_mode="HTML", text=msg_text, **reply)
        else:
            _temp(token, chat, msg_text, msg.get("message_id"), background=background, parse_mode="HTML")
        return
    v = parse_amount(arg)
    if v is None:
        bad = f"Neplatná suma. Napíš číslo od {_n(MIN_AMOUNT)} do {_n(MAX_AMOUNT)} (napr. 250)."
        if private:
            _api(token, "sendMessage", chat_id=chat, text=bad, **reply)
        else:
            _temp(token, chat, bad, msg.get("message_id"), ttl=15, background=background)
        return
    tip_mid = (rt.get("reply_to_message") or {}).get("message_id") if is_answer else None
    if private:
        apply_amount(token, chat, v, tip_mid, background)
    elif uid is not None:
        set_user_amount(uid, v)
    if is_answer:                                # upratať: výzvu aj odpoveď (v skupine bot nemusí smieť zmazať cudzie)
        _delete(token, chat, rt.get("message_id"), background=background)
        _delete(token, chat, msg.get("message_id"), background=background)
        if not private:                          # skupina: ukáž vklady tomu, kto napísal (dočasná správa)
            tip = _tip(chat, tip_mid) if tip_mid else None
            name = (user.get("first_name") or "").strip()
            stale = []

            def allowed() -> bool:                # tip môže vypršať počas čakania na súbežné mazanie
                if _current_tip(tip):
                    return True
                stale.append(True)
                return False

            def show(body: str, **extra) -> None:
                _temp(token, chat, f"{name}: {body}" if name else body, tip_mid, background=background, **extra)

            if tip:
                show(stakes_text(tip["parts"], v), allowed=allowed)
            if not tip or stale:
                show(f"Vklad {_n(v)} {config.CURRENCY} uložený – klikni 🧮 Môj vklad pod tipom.")
    elif private:
        _api(token, "sendMessage", chat_id=chat, parse_mode="HTML", **reply,
             text=f"✅ Vklad: <b>{_n(v)} {config.CURRENCY}</b> – tipy prepočítané.")
    else:
        _temp(token, chat, f"✅ Vklad {_n(v)} {config.CURRENCY} uložený – klikni 🧮 Môj vklad pod tipom.",
              msg.get("message_id"), ttl=20, background=background)


def _personal(token: str, chat, uid, text: str, is_answer: bool, reply: dict) -> None:
    """Súkromný chat: nastavenie vlastnej sumy pre tlačidlá v skupine/kanáli (suma patrí používateľovi)."""
    prompt = {"reply_markup": {"force_reply": True, "input_field_placeholder": "250"}}
    if text.startswith(("/start", "/pomoc", "/help")):
        cur = user_amount(uid)
        now = f" Teraz máš <b>{_n(cur)} {config.CURRENCY}</b>." if cur else ""
        _api(token, "sendMessage", chat_id=chat, parse_mode="HTML",
             text=f"🧮 <b>Kalkulačka vkladov</b>{now}\nNapíš sumu, ktorú chceš staviť na jeden tip. "
                  "Potom v skupine pod tipom klikni <b>🧮 Môj vklad</b> – ukáže ti vklady na každú stávkovku.")
        _api(token, "sendMessage", chat_id=chat, text=PROMPT, **prompt)
        return
    arg = text if is_answer else re.sub(r"^/vklad(@\w+)?", "", text).strip()
    v = parse_amount(arg) if arg else None
    if v is None:
        _api(token, "sendMessage", chat_id=chat, text=f"Neplatná suma. Napíš číslo od {_n(MIN_AMOUNT)} do {_n(MAX_AMOUNT)} (napr. 250).",
             **reply, **prompt)
        return
    set_user_amount(uid, v)
    _api(token, "sendMessage", chat_id=chat, parse_mode="HTML", **reply,
         text=f"✅ Tvoj vklad: <b>{_n(v)} {config.CURRENCY}</b>. Vráť sa do skupiny a pod tipom klikni <b>🧮 Môj vklad</b>.")


def _safe_handle(token: str, upd: dict) -> None:
    try:
        handle_update(token, upd)
    except Exception as exc:  # noqa: BLE001 – zlý update nesmie zastaviť čítanie ďalších
        log.error("Spracovanie Telegram aktualizácie zlyhalo: %s", type(exc).__name__)


def _poll(token: str) -> None:
    from concurrent.futures import ThreadPoolExecutor
    pool = ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="tg-vklad-h")   # klik nesmie čakať na iný (úpravy správ môžu trvať)
    offset = None
    wait = 5
    while True:
        payload = {"timeout": POLL_SEC, "allowed_updates": ["message", "callback_query"]}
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
            pool.submit(_safe_handle, token, u)


CLEANUP_FLAG = Path("telegram_tlacidla_cistka.done")
CLEANUP_PAUSE = 1.0
OLD_V1_TIPS = Path("telegram_tipy.json")      # tipy z 1. verzie kalkulačky (tlačidlo „🧮 Môj vklad“ s iným správaním)


def strip_old_buttons(tokens: list, before: float, pause: float | None = None) -> int | None:
    """Jednorazovo odstráni tlačidlá kalkulačky zo starých tipov (staršie verzie: 50/100/200/500, 1. verzia)
    – tlačidlá ostanú len na nových tipoch. Vráti počet úprav, pri prerušení pre dlhé čakanie None."""
    from .notifier import TelegramLimited

    bots = {t.split(":")[0]: t for t in tokens}
    targets = []
    for key, t in list((_load_tips() or {}).items()):
        if t.get("at", 0) < before:
            targets.append((key, t.get("chat"), t.get("mid"), [bots[t["bot"]]] if t.get("bot") in bots else list(tokens)))
    for key in _load_json(OLD_V1_TIPS):
        chat, _, mid = key.rpartition(":")
        if mid.isdigit():
            targets.append((None, chat, int(mid), list(tokens)))
    done = 0
    for key, chat, mid, toks in targets:
        for tok in toks:
            for _ in range(2):
                try:
                    r = _api(tok, "editMessageReplyMarkup", wait=60, raise_limited=True, chat_id=chat, message_id=mid,
                             reply_markup={"inline_keyboard": []})
                except TelegramLimited:
                    return None
                if r is None or r.status_code != 429:
                    break
            else:
                return None                       # správa sa neupravila, záznam ponechať na ďalší štart
            if r is not None and (r.ok or "not modified" in r.text):
                done += 1
                break
        if key:
            with _LOCK:
                if _TIPS is not None:
                    _TIPS.pop(key, None)
        time.sleep(CLEANUP_PAUSE if pause is None else pause)    # limit úprav správ v kanáli
    with _LOCK:
        tips = _TIPS if _TIPS is not None else _load_tips()
        for key, *_ in targets:
            if key:
                tips.pop(key, None)
        _atomic(TIPS_FILE, pickle.dumps(tips))
    log.info("Kalkulačka: odstránené tlačidlá zo starých tipov – %d z %d správ", done, len(targets))
    return done


def _cleanup_once(tokens: list, before: float) -> None:
    if CLEANUP_FLAG.exists():
        return
    try:
        if strip_old_buttons(tokens, before) is None:
            return  # prerušené upratovanie neoznačiť ako dokončené
    except Exception as exc:  # noqa: BLE001 – upratovanie nesmie zhodiť bota
        log.error("Odstránenie starých tlačidiel zlyhalo: %s", type(exc).__name__)
    try:
        CLEANUP_FLAG.write_text(time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
    except OSError:
        pass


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
        threading.Thread(target=_cleanup_once, args=(tokens, time.time()), daemon=True, name="tg-vklad-cistka").start()
        log.info("Telegram kalkulačka vkladov zapnutá (🧮 Môj vklad + ✍️ Iná suma), botov: %d", len(threads))
    return threads
