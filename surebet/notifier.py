"""Formátovanie správ a posielanie do Telegramu (formát ako BetBurger bot)."""
from __future__ import annotations

import html
import time
import logging

import requests

from .models import Surebet

log = logging.getLogger(__name__)

OUTCOME_LABELS = {"home": "Team1 Win", "away": "Team2 Win", "draw": "Draw",
                  "over": "TO", "under": "TU"}


def _label(market: str, outcome: str) -> str:
    if outcome in DC_LABELS:
        return DC_LABELS[outcome]
    if market.startswith("ah_"):
        line = float(market[3:])
        line = line if outcome == "home" else -line
        return f"{'Team1' if outcome == 'home' else 'Team2'} AH({line:+.1f})"
    label = OUTCOME_LABELS.get(outcome, outcome)
    if market.startswith("totals_"):
        label += f"({market.split('_', 1)[1]})"
    if market == "h2h_regtime":
        label += " (riadny čas)"
    return label


DC_LABELS = {"1X": "1X (domáci/remíza)", "X2": "X2 (remíza/hostia)", "12": "12 (bez remízy)"}


def market_label(market: str) -> str:
    if market.startswith("cross_"):
        return {"cross_home": "1 vs X2", "cross_away": "2 vs 1X", "cross_draw": "X vs 12"}[market]
    if market.startswith("totals_"):
        return f"O/U {market[7:]}"
    if market.startswith("ah_"):
        return f"AH {float(market[3:]):+.1f}"
    return {"h2h": "1X2/víťaz", "h2h_regtime": "1X2 riadny čas"}.get(market, market)


def format_message(sb: Surebet, currency: str = "€", warn_above: float = 10.0) -> str:
    e = html.escape
    ev = sb.event
    lines = []
    if sb.profit_pct > warn_above:
        lines.append("⚠️ <b>Podozrivo vysoký zisk – over kurzy ručne, môže ísť o chybu!</b>")
    lines += [
        "💰 <b>New surebet found!</b>",
        f"<b>Profit:</b> {sb.profit_pct:.2f}%",
        f"<b>Sport:</b> {e(ev.sport.title())}",
        f"<b>League:</b> {e(ev.league)}",
        f"<b>Event:</b> {e(ev.home)} - {e(ev.away)}",
        f"<b>Start at:</b> {ev.start:%d %b %H:%M} UTC",
        "",
    ]
    for leg in sb.legs:
        place = f' <a href="{e(leg.link)}">Place Bet</a>' if leg.link else ""
        age = ""
        if leg.updated:
            mins = max(0, int((time.time() - leg.updated) // 60))
            age = f" <i>(kurz starý {mins} min{' ⚠️' if mins >= 15 else ''})</i>"
        lines += [
            f"<b>{e(leg.bookmaker)}:</b>{age}",
            f"▪️ {_label(sb.market, leg.outcome)} → {leg.price}",
            f"▪️ Stake: {leg.stake:.2f} {currency}{place}",
        ]
    payout = sb.legs[0].stake * sb.legs[0].price
    lines += ["", f"Vklad spolu: {sb.total_stake:.2f} {currency} → výplata ≈ {payout:.2f} {currency}"]
    return "\n".join(lines)


class TelegramNotifier:
    def __init__(self, token: str, chat_id: str):
        self.url = f"https://api.telegram.org/bot{token}/sendMessage"
        self.chat_id = chat_id

    def send(self, text: str) -> None:
        try:
            r = requests.post(self.url, json={
                "chat_id": self.chat_id, "text": text,
                "parse_mode": "HTML", "disable_web_page_preview": True,
            }, timeout=15)
            r.raise_for_status()
        except requests.RequestException as ex:
            log.error("Telegram chyba: %s", ex)


class ConsoleNotifier:
    def send(self, text: str) -> None:
        import re
        print(re.sub(r"<[^>]+>", "", html.unescape(text)))
        print("-" * 50)
