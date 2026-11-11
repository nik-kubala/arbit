"""Formátovanie správ a posielanie do Telegramu (formát ako BetBurger bot)."""
from __future__ import annotations

import html
import time
import logging

import requests

from .models import Surebet

log = logging.getLogger(__name__)

OUTCOME_LABELS = {"home": "Team1 Win", "away": "Team2 Win", "draw": "Draw",
                  "over": "TO", "under": "TU", "yes": "Oba dajú gól: ÁNO", "no": "Oba dajú gól: NIE"}


def _book_label(label: str, bookmaker: str) -> str:
    """Názov trhu tak, ako ho nájdeš na stránke danej stávkovky (Bet365 má dva rôzne handicapy)."""
    if bookmaker == "Bet365":
        return label.replace("Handicap v zápase:", "Ázijský hendikep (Asian Handicap):")
    return label


def _label(market: str, outcome: str, sport: str = "", home: str = "", away: str = "") -> str:
    if market.startswith("1h_"):
        return "1. polčas – " + _label(market[3:], outcome, sport, home, away)
    if market.startswith("pts_totals_"):   # volejbal: počet bodov v celom zápase
        return f"Počet bodov v zápase: {'Viac' if outcome == 'over' else 'Menej'} ako {market[11:]}"
    if market.startswith("set1_"):         # tenis, volejbal: víťaz 1. setu
        team = (home if outcome == "home" else away) or ("Domáci" if outcome == "home" else "Hostia")
        return f"Víťaz 1. setu: {team}"
    if market.startswith("rt_"):           # hokej, riadny čas (bez predĺženia)
        base = market[3:]
        if base.startswith("ah_"):
            line = float(base[3:]) if outcome == "home" else -float(base[3:])
            team = (home if outcome == "home" else away) or ("Domáci" if outcome == "home" else "Hostia")
            return f"Handicap (riadny čas): {team} {line:+.1f}"
        if base.startswith("totals_"):
            return f"Počet gólov (riadny čas): {'Viac' if outcome == 'over' else 'Menej'} ako {base[7:]}"
        return _label(base, outcome, sport, home, away) + " (riadny čas)"
    if market.startswith(("home_", "away_")):    # góly len jedného tímu
        who = (home if market.startswith("home_") else away) or ("domácich" if market.startswith("home_") else "hostí")
        base = market.split("_", 1)[1]
        if base.startswith("totals_"):
            return f"Počet gólov tímu {who}: {'Viac' if outcome == 'over' else 'Menej'} ako {base[7:]}"
    if market.startswith("sets_"):         # volejbal: sety
        base = market[5:]
        if base.startswith("ah_"):
            line = float(base[3:]) if outcome == "home" else -float(base[3:])
            team = (home if outcome == "home" else away) or ("Domáci" if outcome == "home" else "Hostia")
            return f"Handicap setov: {team} {line:+.1f}"
        if base.startswith("totals_"):
            return f"Počet setov: {'Viac' if outcome == 'over' else 'Menej'} ako {base[7:]}"
    if market.startswith("dnb_") and outcome in ("home", "away"):
        team = (home if outcome == "home" else away) or ("Domáci" if outcome == "home" else "Hostia")
        return f"Stávka bez remízy: {team} (pri remíze sa stávka vráti)"
    if outcome in DC_LABELS:
        return DC_LABELS[outcome] + (" – riadny čas" if market.startswith("crossot_") else "")
    if market.startswith("crossot_"):
        return f"{'Team1' if outcome == 'home' else 'Team2'} Win (vrátane predĺženia)"
    if market.startswith("ah_"):
        line = float(market[3:])
        line = line if outcome == "home" else -line
        team = (home if outcome == "home" else away) or ("Domáci" if outcome == "home" else "Hostia")
        return f"Handicap v zápase: {team} {line:+.1f}"
    if market.startswith("totals_"):
        line = market.split("_", 1)[1]
        label = f"Počet gólov: {'Viac' if outcome == 'over' else 'Menej'} ako {line}"
        if sport == "icehockey":
            label += " – do rozhodnutia (vrátane predĺženia)"
        return label
    if sport == "soccer" and market == "h2h":
        return {"home": f"1 – Domáci: {home}", "draw": "X – Remíza", "away": f"2 – Hostia: {away}"}.get(outcome, outcome)
    label = OUTCOME_LABELS.get(outcome, outcome)
    if sport == "icehockey" and market == "h2h":
        label += " – do rozhodnutia (vrátane predĺženia a nájazdov)"
    if market == "h2h_regtime":
        label += " (riadny čas)"
    return label


SPORT_NAMES = {"soccer": "Futbal", "tennis": "Tenis", "icehockey": "Hokej", "tabletennis": "Stolný tenis",
               "volleyball": "Volejbal", "esports": "Esporty", "basketball": "Basketbal"}
DC_LABELS = {"1X": "1X (domáci/remíza)", "X2": "X2 (remíza/hostia)", "12": "12 (bez remízy)"}


def market_label(market: str) -> str:
    if market.startswith("1h_"):
        return "1. polčas " + market_label(market[3:])
    if market.startswith("rt_"):
        return market_label(market[3:]) + " (riadny čas)"
    if market.startswith("set1_"):
        return "1. set víťaz"
    if market.startswith("pts_totals_"):
        return f"Body O/U {market[11:]}"
    if market.startswith("sets_"):
        return "Sety " + market_label(market[5:])
    if market.startswith(("home_", "away_")):
        return ("Domáci " if market.startswith("home_") else "Hostia ") + market_label(market.split("_", 1)[1])
    if market.startswith("dnb_"):
        return {"dnb_home": "Bez remízy 1 vs X2", "dnb_away": "Bez remízy 2 vs 1X"}.get(market, market)
    if market.startswith("crossot_"):
        return {"crossot_home": "1 (s predĺž.) vs X2", "crossot_away": "2 (s predĺž.) vs 1X"}[market]
    if market.startswith("cross_"):
        return {"cross_home": "1 vs X2", "cross_away": "2 vs 1X", "cross_draw": "X vs 12"}[market]
    if market.startswith("totals_"):
        return f"O/U {market[7:]}"
    if market.startswith("ah_"):
        return f"AH {float(market[3:]):+.1f}"
    return {"h2h": "1X2/víťaz", "h2h_regtime": "1X2 riadny čas", "btts": "Oba tímy dajú gól"}.get(market, market)


DAYS = ("po", "ut", "st", "št", "pi", "so", "ne")


def _local(dt) -> str:
    """Čas začiatku v našom časovom pásme, napr. 'so 8. 11. 18:00'."""
    from . import config
    try:
        from zoneinfo import ZoneInfo
        dt = dt.astimezone(ZoneInfo(config.TIMEZONE))
        return f"{DAYS[dt.weekday()]} {dt.day}. {dt.month}. {dt:%H:%M}"
    except Exception:  # noqa: BLE001 – chýbajúce pásmo v systéme
        return f"{dt:%d. %m. %H:%M} UTC"


# Poradie stávkoviek v správe – vždy rovnaké. Tipsport prvý: jediný sa dá do 1 min stornovať,
# takže sa podáva ako prvý (keď druhá strana nevyjde, Tipsport zrušíš).
BOOK_ORDER = ("TipsportCZ", "Bet365", "FortunaSK", "Pinnacle", "Orbit", "Stake")


def _ordered(legs):
    if len(legs) == 3 and {l.outcome for l in legs} == {"home", "draw", "away"}:
        return sorted(legs, key=lambda l: ("home", "draw", "away").index(l.outcome))
    def rank(l):
        return next((i for i, b in enumerate(BOOK_ORDER) if l.bookmaker.startswith(b)), len(BOOK_ORDER))
    return sorted(legs, key=lambda l: (rank(l), l.bookmaker))


def format_message(sb: Surebet, currency: str = "€", warn_above: float = 10.0) -> str:
    e = html.escape
    ev = sb.event
    lines = []
    if sb.profit_pct > warn_above:
        lines.append("⚠️ <b>Podozrivo vysoký zisk – over kurzy ručne, môže ísť o chybu!</b>")
    if ev.live:
        info = " · ".join(x for x in (ev.score, ev.clock) if x)
        lines += ["🔴 <b>LIVE surebet</b>" + (f" ({e(info)})" if info else "") + " – kurzy sa menia rýchlo, over pred stávkou!"]
    lines += [
        "💰 <b>New surebet found!</b>",
        f"<b>Profit:</b> {sb.profit_pct:.2f}%",
        f"<b>Sport:</b> {e(SPORT_NAMES.get(ev.sport, ev.sport.title()))}",
        f"<b>League:</b> {e(ev.league)}",
        f"<b>Event:</b> {e(ev.home)} - {e(ev.away)}",
        ("<b>Stav:</b> LIVE" if ev.live else f"<b>Začiatok:</b> {_local(ev.start)}"),
        "",
    ]
    for leg in _ordered(sb.legs):
        place = f' <a href="{e(leg.link)}">Zápas</a>' if leg.link else ""
        if leg.slip:
            place += (" ·" if place else "") + f' <a href="{e(leg.slip)}">🎫 Tiket</a>'

        age = ""
        if leg.updated:
            secs = max(0, int(time.time() - leg.updated))
            if ev.live:
                age = f" <i>(kurz starý {secs} s)</i>"
            else:
                mins = secs // 60
                age = f" <i>(kurz starý {mins} min{' ⚠️' if mins >= 15 else ''})</i>"
        name = "Tipsport" if leg.bookmaker in ("TipsportCZ", "TipsportSK") else leg.bookmaker   # .cz = .sk (overené)
        lines += [
            f"<b>{e(name)}:</b>{age}",
            f"▪️ {_book_label(_label(sb.market, leg.outcome, ev.sport, ev.home, ev.away), leg.bookmaker)} → {leg.price}",
            f"▪️ Stake: <code>{leg.stake:.2f}</code> {currency}{place}",
        ] + ([f"📍 <i>{e(leg.where)}</i>"] if getattr(leg, "where", None) else [])
    books = {l.bookmaker for l in sb.legs}
    if "Bet365" in books and len(books) > 1:       # Bet365 nemá storno (len cash out) a kurz sa mení najrýchlejšie
        lines += ["", "👉 <b>Najprv Bet365</b> (🎫 Tiket), až po prijatí stávky ostatné."]
    payout = min(l.stake * l.price for l in sb.legs)     # garantovaná výplata (aj po zaokrúhlení)
    lines += ["", f"Vklad spolu: {sb.total_stake:.2f} {currency} → výplata min. {payout:.2f} {currency}"
                  f" (zisk {payout - sb.total_stake:+.2f} {currency})"]
    return "\n".join(lines)


def format_others(others, currency: str = "€") -> str:
    """Ďalšie surebety na tom istom zápase – s kurzami, vkladmi a odkazmi na tiket (nielen trh a %)."""
    e = html.escape
    rows = []
    for sb in others:
        ev = sb.event
        parts = []
        for leg in _ordered(sb.legs):
            name = "Tipsport" if leg.bookmaker == "TipsportCZ" else leg.bookmaker
            lab = _book_label(_label(sb.market, leg.outcome, ev.sport, ev.home, ev.away), leg.bookmaker)
            link = f' <a href="{e(leg.slip)}">🎫 Tiket</a>' if leg.slip else (
                f' <a href="{e(leg.link)}">Zápas</a>' if leg.link else "")
            parts.append(f"{e(name)} {lab} → {leg.price} (<code>{leg.stake:.2f}</code> {currency}){link}")
        rows.append(f"• <b>{e(market_label(sb.market))} {sb.profit_pct:.2f}%</b>\n   " + "\n   ".join(parts))
    return "\n\n➕ <b>Ďalšie na tomto zápase:</b>\n" + "\n".join(rows) if rows else ""


TG_LIMIT = 4096


def fit_telegram(text: str, limit: int = TG_LIMIT) -> str:
    """Telegram odmietne správu nad 4096 znakov (aj obyčajný text) – tip by sa neposlal nikdy.
    Odstrihnúť celé bloky (oddelené prázdnym riadkom) od konca, aby ostalo platné HTML."""
    if len(text) <= limit:
        return text
    blocks = text.split("\n\n")
    while len(blocks) > 1 and len("\n\n".join(blocks)) + 4 > limit:
        blocks.pop()
    out = "\n\n".join(blocks)
    return out + "\n\n…" if len(out) + 3 <= limit else out[:limit - 1] + "…"


def _calc_markup(chat_id, token: str = ""):
    from .telegram_calc import markup
    return markup(chat_id, token)


class TelegramNotifier:
    def __init__(self, token: str, chat_id: str):
        self.url = f"https://api.telegram.org/bot{token}/sendMessage"
        self.chat_id = chat_id
        self.token = token
        self.bot = str(token).split(":")[0]                 # ID bota (úpravy správ smie len ten, čo ich poslal)
        from . import config
        self.calc_button = bool(config.TELEGRAM_VKLAD)      # tlačidlo „🧮 Môj vklad“ (aj pri úprave správy, inak zmizne)

    def edit(self, message_id: int, text: str) -> bool:
        """Prepíše už odoslanú správu (bez nového upozornenia na mobile)."""
        return bool(self.send(text, message_id=message_id))

    def send(self, text: str, message_id: int | None = None):
        """Pošle (alebo s message_id prepíše) správu; pri chybe formátovania skúsi obyčajný text.
        Vráti ID správy (číslo), ak ju Telegram prijal, inak False."""
        import re
        text = fit_telegram(text)
        url = self.url.replace("/sendMessage", "/editMessageText") if message_id else self.url
        extra = {"message_id": message_id} if message_id else {}
        for payload in ({"text": text, "parse_mode": "HTML"},
                        {"text": html.unescape(re.sub(r"<[^>]+>", "", text))}):
            for attempt in range(3):
                try:
                    markup = {"reply_markup": _calc_markup(self.chat_id, getattr(self, "token", ""))} if getattr(self, "calc_button", False) else {}
                    r = requests.post(url, json={"chat_id": self.chat_id, "disable_web_page_preview": True,
                                                 **extra, **markup, **payload}, timeout=15)
                except requests.RequestException as ex:
                    log.error("Telegram nedostupný: %s", ex)
                    time.sleep(2)
                    continue
                if r.ok:
                    try:
                        return (r.json().get("result") or {}).get("message_id") or True
                    except ValueError:
                        return True
                if message_id and "not modified" in r.text:
                    return True                         # rovnaký text – nič sa nezmenilo
                if r.status_code == 429:               # Telegram limit – počkaj, koľko povie
                    wait = (r.json().get("parameters") or {}).get("retry_after", 3)
                    time.sleep(min(int(wait), 30))
                    continue
                log.error("Telegram odmietol správu (%s): %s", r.status_code, r.text[:300])
                break                                   # skús jednoduchý text
        return False


class ConsoleNotifier:
    def edit(self, message_id, text: str) -> bool:
        print("[ÚPRAVA správy]")
        return self.send(text)

    def send(self, text: str, message_id=None) -> bool:
        import re
        print(re.sub(r"<[^>]+>", "", html.unescape(text)))
        print("-" * 50)
        return True


def format_alt(sb: Surebet, title: str, currency: str = "€") -> str:
    """Krátky riadok s inou kombináciou stávkoviek (záloha / lepšia mimo mojich stávkoviek)."""
    e = html.escape
    ev = sb.event
    legs = []
    for l in _ordered(sb.legs):
        name = "Tipsport" if l.bookmaker in ("TipsportCZ", "TipsportSK") else l.bookmaker
        link = f' <a href="{e(l.link)}">↗</a>' if l.link else ""
        legs.append(f"▪️ {e(name)}: {_book_label(_label(sb.market, l.outcome, ev.sport, ev.home, ev.away), l.bookmaker)}"
                    f" → {l.price} · <code>{l.stake:.2f}</code> {currency}{link}")
    return f"<b>{title}: {sb.profit_pct:.2f}%</b>\n" + "\n".join(legs)
