"""Testovací surebet do Telegramu (na skúšku tlačidiel kalkulačky). Spusti: python -m surebet.test_tip
Pošle tip „🧪 TEST“ do hlavného chatu; tlačidlá Môj vklad / zmeniť fungujú ako pri ostrom tipe."""
from __future__ import annotations

import time
from datetime import datetime, timedelta

from . import config, telegram_calc
from .arbitrage import calc_stakes
from .models import Event, Leg, Surebet
from .notifier import TelegramNotifier


def build() -> Surebet:
    ev = Event(id=f"test-{int(time.time())}", sport="soccer", league="TEST liga", home="Test Domáci", away="Test Hostia",
               start=datetime.now() + timedelta(hours=5))
    prices = [("Tipsport", "over", 2.15), ("Bet365", "under", 2.05)]
    pct, stakes = calc_stakes([p for _, _, p in prices], config.TOTAL_STAKE, config.STAKE_ROUND)
    legs = [Leg(outcome=o, bookmaker=b, price=p, stake=s) for (b, o, p), s in zip(prices, stakes)]
    return Surebet(event=ev, market="totals_2.5", profit_pct=pct, total_stake=sum(stakes), legs=legs)


def main() -> int:
    if not (config.TELEGRAM_TOKEN and config.TELEGRAM_CHAT_ID):
        print("Telegram nie je nastavený")
        return 1
    n = TelegramNotifier(config.TELEGRAM_TOKEN, config.TELEGRAM_CHAT_ID)
    sb = build()
    parts = telegram_calc.make_parts(sb, [sb], prefix="🧪 <b>TEST – nie je to skutočný tip</b>\n")
    text = telegram_calc.render(parts, telegram_calc.chat_amount(n.chat_id))
    res = n.send(text)
    if not res or res is True:
        print("Odoslanie zlyhalo")
        return 1
    telegram_calc.register(n.chat_id, res, parts, getattr(n, "bot", ""), sb.event.start.timestamp())
    print(f"Odoslané, message_id={res}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
