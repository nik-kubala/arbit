"""Revízie párov (WP2.B2, plán 8.7/8.8): verdikty operátorov nad registrom.

Jediný zdieľaný kód pre Telegram tlačidlá aj panel: kontrola oprávnenia
(ALERT_CHAT_IDS pre klik, prihlásený používateľ pre panel), zápis `override`
riadku (vrstva 0) a uzavrete revízie – idempotentne, nikdy dvakrát.
Callback dáta sú kompaktné (Telegram limit 64 B) a idú cez review id.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

REVIEW_MSG_FILE = Path("prov_buttons.json")   # {"chat:message_id": {"rid": id, "key": pár}}

BUTTONS = (
    ("✅ Rovnaký zápas", "same"),
    ("🔁 Rovnaký, opačné strany", "same_swapped"),
    ("❌ Iný zápas", "different"),
)


def callback_data(rid: int, verdict: str) -> str:
    """Kompaktné callback dáta: 'rv<id>.<zelfde/swap/no>' – do 64 B s veľkou rezervou."""
    code = {"same": "1", "same_swapped": "2", "different": "3"}[verdict]
    return f"rv{rid}.{code}"


VERDICTS = {"1": "same", "2": "same_swapped", "3": "different"}


def parse_callback(data: str) -> tuple[int, str] | None:
    """'rv12.3' -> (12, 'different'); nič iné nie je náš callback."""
    if not data.startswith("rv"):
        return None
    rid, _, code = data[2:].partition(".")
    if not rid.isdigit() or code not in VERDICTS or len(data) > 64:
        return None
    return int(rid), VERDICTS[code]


def keyboard(rid: int) -> dict:
    return {"inline_keyboard": [[{"text": t, "callback_data": callback_data(rid, v)}
                                 for t, v in BUTTONS]]}


def pair_key(ids: list[str]) -> str:
    """Kľúč páru v registri: usporiadané celé ID ('kniha:zápas') spojené '|'."""
    return "|".join(sorted(str(i) for i in ids))


def _load_map() -> dict:
    try:
        return json.loads(REVIEW_MSG_FILE.read_text(encoding="utf-8")) or {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _save_map(m: dict) -> None:
    if not m:
        return
    # strop rastu: staré záznamy (> 3 dni) pustíme, súbor je len pomocná mapa ku správam
    cut = time.time() - 3 * 86400
    m = {k: v for k, v in m.items() if isinstance(v, dict) and v.get("at", 0) > cut} or m
    tmp = Path(str(REVIEW_MSG_FILE) + ".tmp")
    tmp.write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, REVIEW_MSG_FILE)


def remember(mid_by_chat: dict, rid: int, key: str, text: str = "") -> None:
    """Správa neistého tipu s tlačidlami -> review id + text (na úpravu po verdikte)."""
    m = _load_map()
    for cid, mid in (mid_by_chat or {}).items():
        if mid:
            m[f"{cid}:{mid}"] = {"rid": rid, "key": key, "text": text, "at": time.time()}
    _save_map(m)


def lookup_msg(chat_id, message_id) -> dict | None:
    return _load_map().get(f"{chat_id}:{message_id}")


def allowed_chat(chat_id) -> bool:
    """Verdikt smie kliknúť len člen ALERT_CHAT_IDS (O-3) v chate, kam tip PATRÍ."""
    from . import config
    return str(chat_id) in {str(c) for c in config.ALERT_CHAT_IDS}


def apply_verdict(store, rid: int, verdict: str, author: str, reason: str = "",
                  resolver: str = "reviewer") -> str:
    """Napíše override riadok a uzavrie revíziu (jedna krátka transakcia každá).
    Vráti 'ok', 'gone' (revízia už uzavretá – nič sa nemení) alebo 'error' (store nedostupný).
    Pair key berie z revízie; revízia musí byť open, inak idempotentný no-op."""
    if verdict not in ("same", "same_swapped", "different"):
        return "error"
    try:
        row = store.review_by_id(rid)
    except Exception:  # noqa: BLE001 – bez registra sa nič nestratí
        return "error"
    if not row or row["status"] != "open":
        return "gone"
    try:
        store.add_override("pair", row["pair_key"], verdict, author=author, reason=reason)
        store.resolve_review(rid, "rejected" if verdict == "different" else "confirmed",
                            resolver=resolver)
    except Exception:  # noqa: BLE001 – override je zrkadlený, verder sa nestratí
        return "error"
    return "ok"
