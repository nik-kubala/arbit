"""Verejný uvítací kanál (11. 11. 2026): info o službe a predplatnom, oznámenia, denný prehľad výsledkov, návod.
Kanál s tipmi (TELEGRAM_CHAT_ID) je platené predplatné – sem nejdú konkrétne tipy, len súhrny."""
from __future__ import annotations

import html
import json
import logging
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import config

log = logging.getLogger("surebet.info")
BA = ZoneInfo("Europe/Bratislava")
HISTORY = Path("surebets_history.jsonl")
STATE = Path("info_state.json")
SPORT = {"soccer": "futbal", "tennis": "tenis", "icehockey": "hokej", "volleyball": "volejbal", "esports": "esport",
         "basketball": "basketbal"}


def _send(text: str, chat=None):
    from .notifier import TelegramNotifier
    chat = chat or config.TELEGRAM_INFO_CHAT_ID
    if not config.TELEGRAM_TOKEN or not chat:
        return None
    n = TelegramNotifier(config.TELEGRAM_TOKEN, chat)
    n.calc_button = False                    # súhrn nie je tip – bez tlačidiel kalkulačky
    return n.send(text)


def _rows(since: float) -> list[dict]:
    out = []
    try:
        with HISTORY.open(encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("silent") or (r.get("sent_at") or 0) < since:
                    continue
                if r.get("klass") not in (None, "confirmed"):
                    continue     # denný prehľad ukazuje len odoslané potvrdené tipy (D2)
                out.append(r)
    except OSError:
        pass
    return out


def stats_text(now: float | None = None, hours: float = 24) -> str:
    """Súhrn tipov, ktoré odišli do platenej skupiny za posledných `hours` hodín (bez konkrétnych zápasov a kurzov)."""
    now = now or time.time()
    rows = _rows(now - hours * 3600)
    best: dict[tuple, dict] = {}                 # jeden zápas = jeden tip (úpravy správy sa nerátajú zvlášť)
    for r in rows:
        k = (r.get("home"), r.get("away"), r.get("start"), bool(r.get("live")))
        if k not in best or r.get("profit", 0) > best[k].get("profit", 0):
            best[k] = r
    tips = list(best.values())
    day = datetime.fromtimestamp(now, BA).strftime("%d. %m. %Y")
    if not tips:
        return f"📊 <b>Prehľad {day}</b>\nZa posledných {hours:.0f} h žiadny tip."
    profits = sorted(t.get("profit", 0) for t in tips)
    avg = sum(profits) / len(profits)
    med = profits[len(profits) // 2]
    sports = Counter(SPORT.get(t.get("sport"), t.get("sport") or "iné") for t in tips)
    books = Counter()
    for t in tips:
        for b in {("Tipsport" if l.get("bookmaker") in ("TipsportCZ", "TipsportSK") else l.get("bookmaker"))
                  for l in t.get("legs") or []}:
            books[b] += 1
    lines = [f"📊 <b>Prehľad {day}</b> (posledných {hours:.0f} h)",
             f"Tipov v platenej skupine: <b>{len(tips)}</b>",
             f"Zisk v tipe: priemer <b>{avg:.1f} %</b> · medián {med:.1f} % · najvyšší {profits[-1]:.1f} %",
             "Športy: " + ", ".join(f"{html.escape(str(s))} {n}" for s, n in sports.most_common()),
             "Stávkovky: " + ", ".join(f"{html.escape(str(b))} {n}" for b, n in books.most_common(6)),
             "<i>Zisk v tipe = zaručený výsledok pri vkladoch z tipu v čase odoslania. Kurzy sa menia – "
             "skutočný výsledok závisí od toho, kedy a za aký kurz staviš.</i>"]
    return "\n".join(lines)


def _state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def maybe_daily(now: float | None = None) -> bool:
    """Volá scanner v každom kole: raz denne o INFO_DAILY_HOUR (Bratislava) pošle prehľad do uvítacieho kanála."""
    if not config.INFO_DAILY_HOUR or not config.TELEGRAM_INFO_CHAT_ID:
        return False
    now = now or time.time()
    local = datetime.fromtimestamp(now, BA)
    if local.hour != config.INFO_DAILY_HOUR:
        return False
    st = _state()
    today = local.strftime("%Y-%m-%d")
    if st.get("daily") == today:
        return False
    st["daily"] = today                      # zapísať pred odoslaním – pri chybe radšej vynechať deň, než spamovať
    try:
        STATE.write_text(json.dumps(st), encoding="utf-8")
    except OSError:
        return False
    ok = _send(stats_text(now))
    if not ok:
        log.warning("Denný prehľad do uvítacieho kanála sa neodoslal")
    return bool(ok)


def post(text: str) -> str:
    """Oznámenie do uvítacieho kanála (text od správcu, HTML povolené)."""
    if not config.TELEGRAM_INFO_CHAT_ID:
        return "Uvítací kanál nie je nastavený (TELEGRAM_INFO_CHAT_ID)."
    res = _send(text)
    return f"Odoslané do uvítacieho kanála (správa {res})." if res else "Odoslanie zlyhalo."


def welcome(text: str) -> str:
    """Uvítací príspevok – pripnutý, opakovane sa len prepíše."""
    from .guide import pin_post
    return pin_post(config.TELEGRAM_INFO_CHAT_ID, "welcome", text, "👋")


def pin(mid: int) -> str:
    """Pripne už odoslanú správu v uvítacom kanáli (bez upozornenia, ostatné pripnuté ostávajú)."""
    from .guide import _api
    if not config.TELEGRAM_INFO_CHAT_ID:
        return "Uvítací kanál nie je nastavený (TELEGRAM_INFO_CHAT_ID)."
    r = _api("pinChatMessage", chat_id=config.TELEGRAM_INFO_CHAT_ID, message_id=int(mid), disable_notification=True)
    if r.get("ok"):
        return f"Pripnuté (správa {mid})."
    return "Pripnutie zlyhalo: " + str(r.get("description", r))[:200]
