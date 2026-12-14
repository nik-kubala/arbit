"""Regionálne trhy (10. 11. 2026, návrh používateľa): stávkovky jedného trhu (UK & Ireland, Taliansko, Francúzsko…)
sa porovnávajú LEN medzi sebou a každý trh má vlastný Telegram kanál.

Nastavenie v .env / paneli:
  MARKETS=uk,it                      zapnuté trhy (prázdne = vypnuté)
  MARKET_IT_BOOKS=sisal,eurobet-it   voliteľné – predvolené zoznamy sú v config.MARKET_DEFAULT_BOOKS (bet365 / tipsport / fortuna-sk / doxxbet-sk = už zbierané zdroje)
  MARKET_IT_CHAT_ID=…                Telegram chat trhu (bez neho sa tipy len zapisujú do market_tips.jsonl)
  MARKET_IT_TOKEN=…                  vlastný bot (prázdne = hlavný bot)
Stávkovky, ktoré sú len v trhoch, sa do hlavného skenu (Tipsport/Bet365/Fortuna…) NEdostanú.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import replace
from pathlib import Path

from . import config

log = logging.getLogger("surebet.regional")
TIPS_FILE = Path("market_tips.jsonl")
_NOTIFIERS: dict = {}
_LAST_LOG: dict = {}


def _keep(events: list, ok) -> list:
    """Kópie zápasov len s kurzami, pre ktoré ok(názov stávkovky); zápasy bez kurzov vypadnú. Pôvodné sa nemenia."""
    out = []
    for ev in events:
        markets = {}
        for key, outs in ev.markets.items():
            kept = {o: [q for q in qs if ok(q.bookmaker)] for o, qs in outs.items()}
            kept = {o: qs for o, qs in kept.items() if qs}
            if kept:
                markets[key] = kept
        if markets:
            out.append(replace(ev, markets=markets))
    return out


def book_name(slug: str) -> str:
    """Názov stávkovky v scanneri (presná zhoda – „Bwin“ nie je „Bwin (DE)“)."""
    from .providers.pulsescore import BOOK_NAMES
    return config.MARKET_EXISTING.get(slug) or BOOK_NAMES.get(slug, slug)


def market_names(mid: str) -> set:
    return {book_name(b) for b in config.MARKET_DEFS[mid]["slugs"]}


def strip_market_only(events: list) -> list:
    """Hlavný sken: bez stávkoviek, ktoré patria len do regionálnych trhov."""
    names = {book_name(b) for b in config.MARKET_FETCH}
    return _keep(events, lambda b: b not in names) if names else events


def _notifier(mid: str, fallback):
    if mid not in _NOTIFIERS:
        m = config.MARKET_DEFS[mid]
        tok = m["token"] or config.TELEGRAM_TOKEN
        if tok and m["chat"]:
            from .notifier import TelegramNotifier
            _NOTIFIERS[mid] = TelegramNotifier(tok, m["chat"])
        else:
            _NOTIFIERS[mid] = None          # bez vlastného chatu sa neposiela (nemiešať trhy do hlavného kanála)
    return _NOTIFIERS[mid]


def scan(events: list, notifier, sent: dict, lock, *, publication_guard, budget: float) -> int:
    from .arbitrage import classify_opportunities
    from .publication import delivery_id, native_fields
    from .notifier import format_message, format_others, send_checked
    min_p = max(config.MARKET_MIN_PROFIT, config.SEND_MIN_PROFIT)
    new = 0
    for mid, m in config.MARKET_DEFS.items():
        names = market_names(mid)
        sports = config.MARKET_SPORT_KEYS
        sub = [e for e in _keep(events, lambda b, n=names: b in n) if not sports or e.sport in sports]
        age = config.MARKET_MAX_AGE_MIN * 60 or None
        ops = classify_opportunities(sub, total_stake=budget, min_profit=min_p,
                                     max_profit=config.MAX_PROFIT, max_age_sec=age, round_to=config.STAKE_ROUND)
        _, allowed = publication_guard(age)
        found = [sb for sb in ops.confirmed if allowed(sb)]
        by_event: dict[str, list] = {}
        for sb in found:
            by_event.setdefault(sb.event.id, []).append(sb)
        now = time.time()
        if now - _LAST_LOG.get(mid, 0) > 600:
            _LAST_LOG[mid] = now
            books = sorted({q.bookmaker for e in sub for outs in e.markets.values() for qs in outs.values() for q in qs})
            log.info("Trh %s: zápasov %d, stávkoviek s dátami %d/%d (%s), surebetov %d", m["name"], len(sub),
                     len(books), len(names), ", ".join(books) or "žiadne", len(by_event))
        out = _notifier(mid, notifier) if config.MARKET_SEND else None
        for group in by_event.values():
            group.sort(key=lambda x: x.profit_pct, reverse=True)
            best = group[0]
            ekey = f"mkt:{mid}|{delivery_id(best)}"
            with lock:
                prev = sent.get(ekey)
            if prev is not None and best.profit_pct < prev.get("profit", 0) + config.RESEND_DELTA:
                continue
            _, allowed = publication_guard(age)
            if not allowed(best):
                continue
            group = [best] + [sb for sb in group[1:] if allowed(sb)]
            ok = None
            if out is not None:
                text = f"🌍 <b>{m['name']}</b>\n" + format_message(best, config.CURRENCY, config.WARN_ABOVE)
                if best.settlement != "verified":
                    text += "\n⚠️ Matematická príležitosť; vyhodnotenie stávok nie je overené."
                if len(group) > 1:
                    text += format_others(group[1:4], config.CURRENCY)
                ok = send_checked(out, text, lambda: publication_guard(age)[1](*group[:4]))
                if ok is False or ok is None:
                    log.error("Trh %s: tip sa NEodoslal: %s – %s", m["name"], best.event.home, best.event.away)
                    continue
                new += 1
            with lock:
                sent[ekey] = {"profit": best.profit_pct, "at": now, "start": best.event.start.timestamp()}
            try:
                with TIPS_FILE.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"market": mid, "at": now, "sent": bool(ok), "sport": best.event.sport,
                                         "home": best.event.home, "away": best.event.away,
                                         "start": best.event.start.isoformat(), "bet": best.market,
                                         "profit": best.profit_pct, "identity_verified": best.identity_verified,
                                         "settlement": best.settlement,
                                         "legs": [{"book": l.bookmaker, "outcome": l.outcome, "price": l.price,
                                                   **native_fields(l)}
                                                  for l in best.legs]}, ensure_ascii=False) + "\n")
            except OSError:
                log.exception("Zápis market_tips.jsonl zlyhal")
    return new
