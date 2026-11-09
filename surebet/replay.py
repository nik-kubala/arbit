"""Backtest prehraním záznamu dát (tap/) kódom AKTUÁLNEJ vetvy – bez prepínania servera.

    python -m surebet.replay tap.zip                 # zip stiahnutý z panelu (alebo priečinok tap/)
    python -m surebet.replay tap.zip --min=3 --max=15 --min-trvanie=60

Pre každý okamih záznamu zostaví ponuku každej stávkovky (posledné úplné kolo + novšie blízke kolá),
spáruje zápasy a spustí krypto backtest (všetky kombinácie). Rovnaké dáta cez dve vetvy = poctivé porovnanie.
"""
from __future__ import annotations

import gzip
import json
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from . import config
from .crypto_backtest import Observer, find_all, load, report
from .matcher import merge_sources


def _files(src: Path) -> list[dict]:
    out = []
    bad = 0
    if src.suffix == ".zip":
        with zipfile.ZipFile(src) as z:
            for n in z.namelist():
                if n.endswith(".json.gz"):
                    try:
                        out.append(json.loads(gzip.decompress(z.read(n)).decode("utf-8")))
                    except (OSError, EOFError, ValueError):
                        bad += 1
    else:
        for f in sorted(src.glob("*/*.json.gz")):
            try:                                   # súbor prerušený reštartom servera -> preskočiť, nie spadnúť
                with gzip.open(f, "rt", encoding="utf-8") as fh:
                    out.append(json.load(fh))
            except (OSError, EOFError, ValueError):
                bad += 1
    if bad:
        print(f"(preskočené poškodené súbory záznamu: {bad})")
    return sorted(out, key=lambda r: r["at"])


def _parse(book: str, name: str, sport: str, raw: dict):
    from .providers.pulsescore import EXCHANGES, SPORTS, PulseScoreTipsport, exchange_prices
    if book in EXCHANGES:
        raw = exchange_prices(raw, config.EXCHANGE_COMMISSION, config.EXCHANGE_MIN_LIQUIDITY)
    if book == "fortuna-sk":
        from .providers.fortuna_pulsescore import parse_fortuna
        return parse_fortuna(raw, SPORTS[sport])
    return PulseScoreTipsport._parse(raw, SPORTS.get(sport, sport), name, f"ps-{book}")


def replay(src: Path, min_profit: float, max_profit: float, out: Path, max_age_min: float | None = None) -> list[dict]:
    from .providers.pulsescore import BOOK_NAMES
    rounds = _files(src)
    books = sorted({r["book"] for r in rounds})
    names = [config.CRYPTO_MATCH.get(b, BOOK_NAMES.get(b, b)).lower() for b in books]
    state: dict[str, dict] = {b: {} for b in books}          # kniha -> eventId -> (šport, raw)
    obs = Observer(out)
    age = (config.CRYPTO_MAX_AGE_MIN if max_age_min is None else max_age_min) * 60 or None
    for r in rounds:
        # Celú ponuku nahradiť len úplným A bezchybným kolom (9. 11.: „úplné“ kolo po reštarte malo kvôli 429 len esport,
        # futbal zmizol). Inak sa nové strany prekryjú cez posledný známy stav; začaté zápasy aj tak vypadnú podľa času.
        cur = {} if (r.get("full") and r.get("complete")) else dict(state[r["book"]])
        for sport, _page, data in r["pages"]:
            for raw in (data or {}).get("events", []) if isinstance(data, dict) else []:
                if isinstance(raw, dict) and raw.get("eventId"):
                    cur[raw["eventId"]] = (sport, raw)
        state[r["book"]] = cur
        t = r["at"]
        now_dt = datetime.fromtimestamp(t, timezone.utc)
        sources = []
        for b in books:
            evs = []
            for sport, raw in state[b].values():
                try:
                    ev = _parse(b, BOOK_NAMES.get(b, b), sport, raw)
                except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
                    continue
                if ev and ev.start > now_dt:
                    evs.append(ev)
            sources.append(evs)
        events = merge_sources(sources)
        obs.update(find_all(events, names, min_profit, max_profit, age, now=t), now=t)
    if rounds:
        obs.update([], now=rounds[-1]["at"] + 1)
    return load(out)


def main(argv: list[str]) -> None:
    args = [a for a in argv if not a.startswith("--")]
    opt = {a.split("=", 1)[0][2:]: float(a.split("=", 1)[1]) for a in argv if a.startswith("--") and "=" in a}
    src = Path(args[0] if args else "tap")
    out = Path(tempfile.mkdtemp()) / "replay.jsonl"
    rows = replay(src, opt.get("min", max(config.CRYPTO_MIN_PROFIT, config.SEND_MIN_PROFIT)),
                  opt.get("max", min(getattr(config, "CRYPTO_MAX_PROFIT", config.MAX_PROFIT), config.MAX_PROFIT)), out,
                  opt.get("vek"))
    print(report(rows, opt.get("min-trvanie", 0)))


if __name__ == "__main__":
    main(sys.argv[1:])
