"""Spustenie scannera.

    python -m surebet.main --demo --once     # ukážka bez API kľúča
    python -m surebet.main --once            # jedno skenovanie s The Odds API
    python -m surebet.main                   # beží dookola každých INTERVAL_SEC
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from . import config
from .arbitrage import find_surebets
from .matcher import merge_sources
from .notifier import ConsoleNotifier, TelegramNotifier, format_message, market_label

log = logging.getLogger("surebet")
STATE_FILE = Path("state.json")            # posledný sken – číta ho webový panel
HISTORY_FILE = Path("surebets_history.jsonl")  # každý odoslaný surebet (1 riadok = 1 JSON)
SENT_FILE = Path("sent.json")              # čo už bolo odoslané – prežije reštart


def load_sent() -> dict[str, dict]:
    try:
        data = json.loads(SENT_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_sent(sent: dict[str, dict]) -> None:
    now = time.time()
    # zápasy, ktoré už začali (s rezervou 3 h), zabudni
    keep = {k: v for k, v in sent.items() if isinstance(v, dict) and v.get("start", now) > now - 3 * 3600}
    sent.clear()
    sent.update(keep)
    try:
        _write_json_atomic(SENT_FILE, sent)
    except OSError:
        log.exception("Zápis sent.json zlyhal")


def _sb_dict(sb, first_seen: float | None = None) -> dict:
    ev = sb.event
    return {
        "key": sb.key, "profit": sb.profit_pct, "sport": ev.sport, "league": ev.league,
        "home": ev.home, "away": ev.away, "start": ev.start.isoformat(),
        "market": market_label(sb.market), "total_stake": sb.total_stake,
        "legs": [{"bookmaker": l.bookmaker, "outcome": l.outcome, "price": l.price,
                  "stake": l.stake, "link": l.link, "updated": l.updated} for l in sb.legs],
        "first_seen": first_seen,
    }


def _write_json_atomic(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def build_providers(demo: bool):
    if demo:
        from .providers.demo import DemoSourceA, DemoSourceB
        return [DemoSourceA(), DemoSourceB()]
    providers = []
    if "tipsport" in config.PROVIDERS:
        from .providers.tipsport import Tipsport
        providers.append(Tipsport())
    if "fortuna" in config.PROVIDERS:
        from .providers.fortuna import Fortuna, load_tournaments
        providers.append(Fortuna(config.FORTUNA_TOURNAMENTS or load_tournaments(), config.FORTUNA_DELAY))
    from .providers import Throttled
    if "oddspapi" in config.PROVIDERS:
        if not config.ODDSPAPI_KEY:
            raise SystemExit("Chýba ODDSPAPI_KEY v .env.")
        from .providers.oddspapi import OddsPapi
        providers.append(Throttled(OddsPapi(config.ODDSPAPI_KEY, config.ODDSPAPI_TOURNAMENTS,
                                            config.ODDSPAPI_BOOKMAKERS),
                                   config.ODDSPAPI_INTERVAL_SEC, "OddsPapi"))
    if "pulsescore" in config.PROVIDERS:
        if not config.PULSESCORE_KEY:
            raise SystemExit("Chýba PULSESCORE_KEY v .env.")
        from .providers.pulsescore import PulseScoreTipsport
        providers.append(Throttled(PulseScoreTipsport(config.PULSESCORE_KEY, config.PULSESCORE_SPORTS,
                                                      max_pages=config.PULSESCORE_MAX_PAGES,
                                                      detail_leagues=config.PULSESCORE_DETAIL_LEAGUES),
                                   config.PULSESCORE_INTERVAL_SEC, "PulseScore"))
    if "bet365" in config.PROVIDERS or "bet365detail" in config.PROVIDERS:
        if not config.PULSESCORE_KEY:
            raise SystemExit("Chýba PULSESCORE_KEY v .env (Bet365 ide cez PulseScore).")
        from .providers.bet365_pulsescore import Bet365Detail, Bet365Main
        if "bet365" in config.PROVIDERS:
            providers.append(Throttled(Bet365Main(config.PULSESCORE_KEY, config.BET365_SPORTS),
                                       config.BET365_INTERVAL_SEC, "Bet365", group="bet365"))
        if "bet365detail" in config.PROVIDERS and config.BET365_DETAIL_LEAGUES:
            providers.append(Throttled(Bet365Detail(config.PULSESCORE_KEY, config.BET365_DETAIL_LEAGUES),
                                       config.BET365_DETAIL_INTERVAL_SEC, "Bet365 detail", group="bet365"))
    if "theoddsapi" in config.PROVIDERS:
        if not config.ODDS_API_KEY:
            raise SystemExit("Chýba ODDS_API_KEY v .env.")
        from .providers.the_odds_api import TheOddsAPI
        providers.append(TheOddsAPI(config.ODDS_API_KEY, config.SPORTS, config.REGIONS, config.MARKETS))
    if not providers:
        raise SystemExit("Žiadny zdroj v PROVIDERS (alebo spusti s --demo).")
    return providers


def build_notifier():
    if config.TELEGRAM_TOKEN and config.TELEGRAM_CHAT_ID:
        return TelegramNotifier(config.TELEGRAM_TOKEN, config.TELEGRAM_CHAT_ID)
    log.info("Telegram nie je nastavený – výpis do konzoly.")
    return ConsoleNotifier()


def fetch_all(providers) -> list:
    """Sťahuje rôzne stávkovky paralelne; zdroje jednej stávkovky (rovnaká skupina) za sebou,
    aby sa neprekročil jej limit requestov."""
    from concurrent.futures import ThreadPoolExecutor
    groups: dict[str, list[int]] = {}
    for i, p in enumerate(providers):
        groups.setdefault(getattr(p, "group", str(i)), []).append(i)
    results: list = [[] for _ in providers]

    def run(indices):
        for i in indices:
            try:
                results[i] = providers[i].fetch()
            except Exception:
                log.exception("Zdroj %s zlyhal", getattr(providers[i], "name", i))

    with ThreadPoolExecutor(max_workers=len(groups) or 1) as pool:
        list(pool.map(run, groups.values()))
    return results


def scan_once(providers, notifier, sent: dict[str, dict],
              first_seen: dict[str, float] | None = None) -> int:
    started = time.time()
    first_seen = first_seen if first_seen is not None else {}
    sources = fetch_all(providers)
    events = merge_sources(sources)
    surebets = find_surebets(events, config.TOTAL_STAKE, config.MIN_PROFIT, config.MAX_PROFIT,
                             max_age_sec=config.MAX_ODDS_AGE_MIN * 60 or None)

    # Na jeden zápas jedna správa: najlepší surebet + zoznam ďalších čiar
    by_event: dict[str, list] = {}
    for sb in surebets:
        by_event.setdefault(sb.event.id, []).append(sb)

    new = 0
    for group in by_event.values():
        group.sort(key=lambda x: x.profit_pct, reverse=True)
        best = group[0]
        # Deduplikácia podľa zápasu (nie čiary): znova poslať len keď zisk vzrastie o RESEND_DELTA
        ekey = f"{best.event.sport}|{best.event.home}|{best.event.away}|{best.event.start.isoformat()}"
        prev = sent.get(ekey)
        if prev is not None and best.profit_pct < prev.get("profit", 0) + config.RESEND_DELTA:
            continue
        text = format_message(best, config.CURRENCY, config.WARN_ABOVE)
        if len(group) > 1:
            others = ", ".join(f"{market_label(x.market)} {x.profit_pct:.1f}%" for x in group[1:6])
            text += f"\n\n➕ Ďalšie na tomto zápase: {others}"
        notifier.send(text)
        sent[ekey] = {"profit": best.profit_pct, "start": best.event.start.timestamp(), "at": time.time()}
        new += 1
        try:
            with HISTORY_FILE.open("a", encoding="utf-8") as fh:
                rec = _sb_dict(best, first_seen.get(best.key) or time.time())
                rec["sent_at"] = time.time()
                rec["others"] = [{"market": market_label(x.market), "profit": x.profit_pct} for x in group[1:]]
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            log.exception("Zápis histórie zlyhal")
    log.info("Zápasov: %d, surebetov: %d, nových správ: %d", len(events), len(surebets), new)
    if new:
        save_sent(sent)

    now = time.time()
    for sb in surebets:
        first_seen.setdefault(sb.key, now)
    try:
        _write_json_atomic(STATE_FILE, {
            "updated": now, "scan_seconds": round(now - started, 1),
            "events": len(events), "surebets_count": len(surebets), "new_messages": new,
            "sources": [{"name": getattr(p, "name", type(p).__name__), "events": len(src)}
                        for p, src in zip(providers, sources)],
            "surebets": [_sb_dict(sb, first_seen.get(sb.key)) for sb in surebets[:200]],
            "settings": {"min_profit": config.MIN_PROFIT, "max_profit": config.MAX_PROFIT,
                         "total_stake": config.TOTAL_STAKE, "currency": config.CURRENCY},
        })
    except OSError:
        log.exception("Zápis stavu zlyhal")
    return new


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true", help="ukážkové dáta, bez API")
    ap.add_argument("--once", action="store_true", help="jedno skenovanie a koniec")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    providers = build_providers(args.demo)
    notifier = build_notifier()
    sent = {} if args.demo else load_sent()
    log.info("Načítaných %d už odoslaných zápasov (neposielajú sa znova)", len(sent))
    first_seen: dict[str, float] = {}

    while True:
        started = time.time()
        try:
            scan_once(providers, notifier, sent, first_seen)
        except Exception:
            log.exception("Skenovanie zlyhalo")
        if args.once:
            break
        elapsed = time.time() - started
        log.info("Sken trval %.0f s", elapsed)
        time.sleep(max(0, config.INTERVAL_SEC - elapsed))


if __name__ == "__main__":
    main()
