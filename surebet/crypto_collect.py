"""🪙 Lokálny zber kurzov krypto stávkoviek (PulseScore API) pre backtest – beží na tvojom Macu.

Každá stávkovka má na PulseScore vlastný limit 1 request/s, takže zber nespomalí server.
VÝNIMKA: Stake – ten už sťahuje server rovnakým kľúčom; súbežný zber by obom dával 429.
Preto je Stake predvolene vynechaný (CRYPTO_COLLECT_BOOKS ho môže pridať, na vlastné riziko).

Spustenie: dvojklik na `krypto-zber.command` (alebo `python -m surebet.crypto_collect`). Zastavenie: Ctrl+C.
Výstup:
  crypto_backtest.jsonl        – každý surebet od 3 %: kombinácia stávkoviek, trvanie, max. zisk
  crypto_snapshots/*.json.gz   – snímka všetkých krypto kurzov každých 15 min (na neskoršie prepočty)
Report: python -m surebet.crypto_backtest   (alebo --min-trvanie=60 = len surebety trvajúce aspoň minútu)
"""
from __future__ import annotations

import gzip
import json
import logging
import os
import threading
import time
from pathlib import Path

from . import config
from .crypto_backtest import FILE, Observer, find_all, load, report
from .matcher import merge_sources

log = logging.getLogger("surebet.crypto")
DEFAULT_BOOKS = "bcgame,melbet,thunderpick,cloudbet,1xbet,betonline,bovada"
SNAP_DIR = Path("crypto_snapshots")


def _books() -> list[str]:
    return [b.strip().lower() for b in os.getenv("CRYPTO_COLLECT_BOOKS", DEFAULT_BOOKS).split(",") if b.strip()]


def snapshot(events, names) -> dict:
    """Kompaktná snímka: len krypto kurzy (stávkovka, kurz, čas zmeny)."""
    from .arbitrage import book_ok
    out = []
    for ev in events:
        mk = {}
        for m, outs in ev.markets.items():
            o2 = {o: [[q.bookmaker, q.price, q.updated] for q in qs if book_ok(q.bookmaker, names)]
                  for o, qs in outs.items()}
            o2 = {o: v for o, v in o2.items() if v}
            if o2:
                mk[m] = o2
        if mk:
            out.append({"sport": ev.sport, "league": ev.league, "home": ev.home, "away": ev.away,
                        "start": ev.start.isoformat(), "markets": mk})
    return {"at": time.time(), "events": out}


def run(scan_every: float = 5, snap_every: float = 900) -> None:
    from .providers.pulsescore import BOOK_NAMES, PulseScoreBook
    if not config.PULSESCORE_KEY:
        raise SystemExit("Chýba PULSESCORE_KEY v .env (spusti krypto-zber.command – opýta sa).")
    books = _books()
    names = [config.CRYPTO_MATCH.get(b, BOOK_NAMES.get(b, b)).lower() for b in books]
    min_p = max(config.CRYPTO_MIN_PROFIT, config.SEND_MIN_PROFIT)
    latest: dict[str, list] = {b: [] for b in books}
    stop = threading.Event()

    def worker(book):
        p = PulseScoreBook(config.PULSESCORE_KEY, book, config.PULSESCORE_BOOKS_SPORTS,
                           near_hours=config.PULSESCORE_NEAR_HOURS, far_interval_sec=config.PULSESCORE_FAR_INTERVAL_SEC,
                           max_hours=config.MAX_HOURS_AHEAD)
        while not stop.is_set():
            try:
                latest[book] = p.fetch()
            except Exception:  # noqa: BLE001
                log.exception("%s zlyhal", book)
                stop.wait(60)
            stop.wait(2)

    for b in books:
        threading.Thread(target=worker, args=(b,), daemon=True, name=f"krypto-{b}").start()
    obs = Observer(FILE)
    SNAP_DIR.mkdir(exist_ok=True)
    last_snap, last_info = 0.0, 0.0
    log.info("🪙 Zber: %s | min. zisk %.1f %% | výstup %s", ", ".join(books), min_p, FILE)
    try:
        while True:
            t0 = time.time()
            events = merge_sources([latest[b] for b in books if latest[b]])
            now_dt = time.time()
            events = [e for e in events if e.start.timestamp() > now_dt]
            found = find_all(events, names, min_p, config.MAX_PROFIT, config.CRYPTO_MAX_AGE_MIN * 60 or None)
            obs.update(found)
            if time.time() - last_snap >= snap_every and events:
                last_snap = time.time()
                path = SNAP_DIR / time.strftime("%Y%m%d-%H%M.json.gz")
                with gzip.open(path, "wt", encoding="utf-8") as fh:
                    json.dump(snapshot(events, names), fh, ensure_ascii=False)
            if time.time() - last_info >= 60:
                last_info = time.time()
                per = ", ".join(f"{b} {len(latest[b])}" for b in books)
                log.info("Zápasov spolu %d (%s) | otvorené surebety %d | uložené %d | sken %.1f s",
                         len(events), per, len(obs.open), len(load(FILE)), time.time() - t0)
            time.sleep(max(0.5, scan_every - (time.time() - t0)))
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        obs.update([], now=time.time())          # uzavrieť otvorené surebety, nech sa nestratia
        print("\n" + report(load(FILE)))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("surebet.providers").setLevel(logging.WARNING)   # bez riadku za každú stranu
    run()
