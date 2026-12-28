"""Upozornenia do Telegramu, keď vlastný zberač prestane posielať dáta alebo ho stávkovka zablokuje (11. 11. 2026).
Idú SÚKROMNE ľuďom v ALERT_CHAT_IDS (nie do kanála s tipmi) – ID zistí bot: súkromne mu napíš /id.
Scanner volá check() najviac raz za 30 s; správy: výpadok (po ALERT_STALE_MIN min bez dát, pripomienka raz za 3 h),
obnovenie a blok 403/429. Stav v alerts_state.json, aby reštart scannera neposlal to isté znova."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

NAMES = {"fortuna": "Fortuna", "nike": "Niké", "doxxbet": "DOXXbet", "tipsport": "Tipsport", "bet365": "Bet365", "tipos": "Tipos", "synottip": "Synottip", "stake": "Stake"}
STATE_FILE = Path("alerts_state.json")
REMIND_SEC = 3 * 3600
_last_check = 0.0
_born = time.time()


def _load(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def evaluate(status: dict, state: dict, now: float, stale_sec: float) -> list[str]:
    """status = extension.status() {kniha: {last, blocked?}}; state sa mení na mieste. Vráti správy na odoslanie."""
    out = []
    for book, name in NAMES.items():
        s = status.get(book) or {}
        last = float(s.get("last") or 0)
        st = state.setdefault(book, {})
        b = s.get("blocked") or {}
        if b.get("at") and b["at"] != st.get("blocked_at"):
            st["blocked_at"] = b["at"]
            out.append(f"⛔ <b>{name}</b>: stávkovka blokuje zber (HTTP {b.get('status') or '?'}) – 30 min stojí, potom pôjde pomalšie.")
        if not last:
            continue                      # zberač tejto stávkovky nikdy nebežal – nie je čo hlásiť
        age = now - last
        if age > stale_sec:
            if not st.get("down_at"):
                st["down_at"], st["told_at"] = last, now
                out.append(f"⚠️ <b>{name}</b>: zberač už {age / 60:.0f} min neposlal dáta. Skontroluj počítač so zberačmi (beží program? nezaspal?).")
            elif now - st.get("told_at", 0) > REMIND_SEC:
                st["told_at"] = now
                out.append(f"⚠️ <b>{name}</b>: zberač stále nebeží ({(now - st['down_at']) / 3600:.1f} h bez dát).")
        elif age < 60 and st.get("down_at"):
            out.append(f"✅ <b>{name}</b>: zberač znova posiela dáta (výpadok {(now - st['down_at']) / 60:.0f} min).")
            st.pop("down_at", None)
            st.pop("told_at", None)
    return out


def check(notifier, stale_min: float, now: float | None = None) -> int:
    global _last_check
    now = now or time.time()
    if stale_min <= 0 or now - _last_check < 30 or now - _born < 120:
        return 0
    _last_check = now
    from .providers import extension as ext
    state = _load(STATE_FILE)
    before = json.dumps(state, sort_keys=True)
    msgs = evaluate(ext.status(), state, now, stale_min * 60)
    if json.dumps(state, sort_keys=True) != before:
        try:
            tmp = STATE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(state), encoding="utf-8")
            os.replace(tmp, STATE_FILE)
        except OSError:
            pass
    for m in msgs:
        _deliver(m)
    return len(msgs)


def _targets() -> list:
    """Kam posielať: súkromné chaty z ALERT_CHAT_IDS (11. 11.: Šimon a Mirko, nie kanál s tipmi)."""
    from . import config
    if not config.TELEGRAM_TOKEN or not config.ALERT_CHAT_IDS:
        return []
    from .notifier import TelegramNotifier
    out = []
    for cid in config.ALERT_CHAT_IDS:
        n = TelegramNotifier(config.TELEGRAM_TOKEN, cid)
        n.calc_button = False                 # upozornenie nie je tip – bez tlačidiel kalkulačky
        out.append(n)
    return out


def _deliver(msg: str) -> None:
    import logging
    log = logging.getLogger("surebet.alerts")
    targets = _targets()
    if not targets:
        log.warning("Upozornenie zberača neodoslané (ALERT_CHAT_IDS nie je nastavené): %s", msg)
        return
    for n in targets:
        try:
            n.send(msg)
        except Exception as exc:  # noqa: BLE001
            from .providers import error_category
            log.warning("Upozornenie zberača sa neodoslalo (%s)", error_category(exc))


def deliver_report(msg: str) -> dict:
    """Ako _deliver, ale vráti {chat_id: odoslané?} – pre skúšku z panela."""
    out = {}
    for n in _targets():
        try:
            out[n.chat_id] = bool(n.send(msg))
        except Exception:  # noqa: BLE001
            out[n.chat_id] = False
    return out


# Názov stávkovky v state.json (počty kurzov zo skenera) podľa zberača
STATE_BOOKS = {"fortuna": ("FortunaSK",), "nike": ("NikeSK",), "doxxbet": ("DOXXbet",),
               "tipsport": ("TipsportCZ", "TipsportSK"), "bet365": ("Bet365",), "tipos": ("Tipos",),
               "synottip": ("Synottip",), "stake": ("Stake",)}


def _num(n: int) -> str:
    return f"{n:,}".replace(",", " ")


def _ago(sec: float) -> str:
    return f"{sec:.0f} s" if sec < 120 else (f"{sec / 60:.0f} min" if sec < 7200 else f"{sec / 3600:.1f} h")


def status_report(now: float | None = None, state: dict | None = None) -> str:
    """Stav všetkých zberačov: či posielajú dáta, koľko kurzov z nich je v skeneri a aké sú staré."""
    from .providers import extension as ext
    now = now or time.time()
    st = ext.status()
    scan = state if state is not None else _load(Path("state.json"))
    books = scan.get("books") or {}
    lines = ["📡 <b>Stav zberačov</b>"]
    total = 0
    for book, name in NAMES.items():
        s = st.get(book) or {}
        last = float(s.get("last") or 0)
        b = s.get("blocked") or {}
        q = next((books[n] for n in STATE_BOOKS.get(book, ()) if n in books), None)
        n = int(q.get("quotes") or 0) if q else 0
        total += n
        kurzy = (f"<b>{_num(n)}</b> kurzov · vek medián {_ago(float(q.get('age_med') or 0))}" if n else "0 kurzov v skeneri")
        if b:
            lines.append(f"⛔ {name}: blokuje (HTTP {b.get('status') or '?'}), pred {(now - b.get('at', now)) / 60:.0f} min · {kurzy}")
        elif not last:
            lines.append(f"⚪ {name}: zatiaľ žiadne dáta")
        else:
            age = now - last
            icon = "✅" if age < 120 else ("⚠️" if age < 600 else "❌")
            lines.append(f"{icon} {name}: {kurzy} · posledné dáta pred {_ago(age)}")
    upd = float(scan.get("updated") or 0)
    tail = f"Spolu <b>{_num(total)}</b> kurzov"
    if scan.get("events"):
        tail += f" · zápasov {_num(int(scan['events']))}"
    if upd:
        tail += f" · sken pred {_ago(now - upd)}"
    lines += ["", tail]
    return "\n".join(lines)
