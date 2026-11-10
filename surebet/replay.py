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


def _sources(src: Path) -> list:
    """Zoznam kôl (čas zo mena súboru, kniha, načítavač) – BEZ načítania obsahu. Meno = UTC čas kola (tap.py)."""
    out = []
    if src.suffix == ".zip":
        z = zipfile.ZipFile(src)
        for n in z.namelist():
            if n.endswith(".json.gz"):
                parts = n.replace("\\", "/").split("/")
                out.append((parts[-1], parts[-2] if len(parts) > 1 else "", lambda n=n: json.loads(gzip.decompress(z.read(n)).decode("utf-8"))))
    else:
        for f in src.glob("*/*.json.gz"):
            def _read(f=f):
                with gzip.open(f, "rt", encoding="utf-8") as fh:
                    return json.load(fh)
            out.append((f.name, f.parent.name, _read))
    return sorted(out, key=lambda x: (x[0], x[1]))


def iter_rounds(src: Path):
    """Kolá po jednom v časovom poradí (10. 11.: načítanie celých 24 h naraz = desiatky GB RAM, server zabil panel)."""
    bad = 0
    for _name, _book, loader in _sources(src):
        try:                                       # súbor prerušený reštartom servera -> preskočiť, nie spadnúť
            yield loader()
        except (OSError, EOFError, ValueError):
            bad += 1
    if bad:
        print(f"(preskočené poškodené súbory záznamu: {bad})")


def _files(src: Path) -> list[dict]:
    """Všetky kolá naraz – len pre malé záznamy (testy, fuzz). Backtest používa iter_rounds."""
    return sorted(iter_rounds(src), key=lambda r: r["at"])


def _parse(book: str, name: str, sport: str, raw: dict):
    from .providers.pulsescore import EXCHANGES, SPORTS, PulseScoreTipsport, exchange_prices
    if book in EXCHANGES:
        raw = exchange_prices(raw, config.EXCHANGE_COMMISSION, config.EXCHANGE_MIN_LIQUIDITY)
    if book == "fortuna-sk":
        from .providers.fortuna_pulsescore import parse_fortuna
        return parse_fortuna(raw, SPORTS[sport])
    return PulseScoreTipsport._parse(raw, SPORTS.get(sport, sport), name, f"ps-{book}")


def replay(src: Path, min_profit: float, max_profit: float, out: Path, max_age_min: float | None = None,
           window_sec: float = 0) -> list[dict]:
    from .providers.pulsescore import BOOK_NAMES
    books = sorted({b for _n, b, _l in _sources(src)})
    names = [config.CRYPTO_MATCH.get(b, BOOK_NAMES.get(b, b)).lower() for b in books]
    state: dict[str, dict] = {b: {} for b in books}          # kniha -> eventId -> (šport, raw)
    obs = Observer(out)
    age = (config.CRYPTO_MAX_AGE_MIN if max_age_min is None else max_age_min) * 60 or None
    last_at = None
    cur_win = None

    def evaluate(at: float) -> None:
        events = merge_sources([list(state[b].values()) for b in books])
        obs.update(find_all(events, names, min_profit, max_profit, age, now=at), now=at)

    for r in iter_rounds(src):
        if r.get("book") not in state:
            continue
        if window_sec:
            # okno (napr. 300 s = jedno kolo všetkých stávkoviek): pár a hľadať raz za okno, nie po každom súbore (~7× rýchlejšie)
            win = int(r["at"] // window_sec)
            if cur_win is not None and win != cur_win and last_at is not None:
                evaluate(last_at)
            cur_win = win
        last_at = r["at"]
        # Celú ponuku nahradiť len úplným A bezchybným kolom (9. 11.: „úplné“ kolo po reštarte malo kvôli 429 len esport,
        # futbal zmizol). Inak sa nové strany prekryjú cez posledný známy stav; začaté zápasy aj tak vypadnú podľa času.
        cur = {} if (r.get("full") and r.get("complete")) else dict(state[r["book"]])
        book = r["book"]
        for sport, _page, data in r["pages"]:
            for raw in (data or {}).get("events", []) if isinstance(data, dict) else []:
                if isinstance(raw, dict) and raw.get("eventId"):
                    # parsovať HNEĎ a držať len Event (10. 11.: surové JSON ~150 kB/zápas -> GB RAM, parsovanie
                    # všetkého v každom kole -> 30+ min). Zdroje sa pri párovaní kopírujú, Event sa nemení.
                    try:
                        ev = _parse(book, BOOK_NAMES.get(book, book), sport, raw)
                    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
                        ev = None
                    cur[raw["eventId"]] = ev
        t = r["at"]
        now_dt = datetime.fromtimestamp(t, timezone.utc)
        # začaté a neparsovateľné zápasy zo stavu von (za 24 h by sa ich nahromadili tisíce)
        cur = {k: ev for k, ev in cur.items() if ev is not None and ev.start > now_dt}
        state[book] = cur
        if not window_sec:
            evaluate(t)
    if window_sec and last_at is not None:
        evaluate(last_at)
    if last_at is not None:
        obs.update([], now=last_at + 1)
    return load(out)


def main(argv: list[str]) -> None:
    args = [a for a in argv if not a.startswith("--")]
    opt = {a.split("=", 1)[0][2:]: float(a.split("=", 1)[1]) for a in argv if a.startswith("--") and "=" in a}
    src = Path(args[0] if args else "tap")
    out = Path(tempfile.mkdtemp()) / "replay.jsonl"
    rows = replay(src, opt.get("min", max(config.CRYPTO_MIN_PROFIT, config.SEND_MIN_PROFIT)),
                  opt.get("max", config.MAX_PROFIT), out,
                  opt.get("vek"), opt.get("okno", 0))
    print(report(rows, opt.get("min-trvanie", 0)))


if __name__ == "__main__":
    main(sys.argv[1:])
