"""Backtest nad záznamom vlastných zberačov (record/snap-*.json.gz z tools/bet365-cdp/main.mjs, "record_sec" v config.json).

Každý súbor = posledné odpovede Niké / Fortuny / DOXXbetu / Tipsportu v jednom okamihu (to isté, čo išlo na server).
Program ich prejde kódom TEJTO vetvy (orezanie ako server -> čítanie -> párovanie -> hľadanie surebetov) a vypíše JSON:
počty surebetov, trvanie výpočtu a zoznam surebetov. Rovnaký záznam sa dá pustiť dvoma verziami kódu a porovnať:

    PYTHONPATH=<kód vetvy> python -m surebet.ingest_replay record/ > nova.json

Bet365 v zázname nie je (číta ho iný počítač) – porovnáva sa len to, čo dávajú štyri slovenské stávkovky.
"""
from __future__ import annotations

import gzip
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path


def replay(folder: str, hours: float = 32, min_profit: float = 1.0, max_profit: float = 30.0) -> dict:
    from .arbitrage import find_surebets
    from .markets import split_prefix
    from .matcher import merge_sources
    from .providers import extension as ext

    parsers = {"fortuna": ext.parse_fortuna, "nike": ext.parse_nike, "doxxbet": ext.parse_doxx, "tipsport": ext.parse_tipsport}
    if hasattr(ext, "parse_tipos"):                 # staršie verzie kódu Tipos nepoznajú
        parsers["tipos"] = ext.parse_tipos
    real_time = time.time
    snaps, seen = [], {}
    for f in sorted(Path(folder).glob("snap-*.json.gz")):
        j = json.loads(gzip.decompress(f.read_bytes()))
        at = float(j["at"])
        caps: dict[str, list] = {b: [] for b in parsers}
        for it in j["items"]:
            url = it.get("url") or ""
            book = ext.book_of(url)
            if book not in caps or at - it.get("ts", 0) > 600:        # server: staršie ako 10 min nepoužije
                continue
            data = it["data"]
            if book == "tipos":                       # server pri uložení rozbalí protobuf
                from .providers import tipos
                data = tipos.compact(url, data)
                if data is None:
                    continue
            caps[book].append({"url": url, "body": it.get("body"), "ts": it["ts"], "data": ext._trim(url, data)})
        time.time = lambda at=at: at                                  # vek kurzov sa ráta voči času záznamu
        try:
            t0 = time.perf_counter()
            now = datetime.fromtimestamp(at, tz=timezone.utc)
            lim = now + timedelta(hours=hours)
            sources = [[e for e in parsers[b](caps[b]) if now < e.start <= lim] for b in parsers]
            t1 = time.perf_counter()
            events = merge_sources(sources)
            t2 = time.perf_counter()
            found = find_surebets(events, 100, min_profit, max_profit, round_to=1)
            t3 = time.perf_counter()
        finally:
            time.time = real_time
        quotes: dict[str, int] = {}
        fams: dict[str, int] = {}
        for e in events:
            for key, outs in e.markets.items():
                pre, base = split_prefix(key)
                fam = pre + base.split("_")[0]
                for qs in outs.values():
                    for q in qs:
                        quotes[q.bookmaker] = quotes.get(q.bookmaker, 0) + 1
                        if e.sport == "soccer":
                            fams[fam] = fams.get(fam, 0) + 1
        for sb in found:
            k = f"{sb.event.sport}|{sb.event.home}|{sb.event.away}|{sb.market}|" + "|".join(f"{l.outcome}@{l.bookmaker}" for l in sb.legs)
            row = seen.setdefault(k, {"first": at, "snaps": 0, "max": sb.profit_pct, "sport": sb.event.sport, "market": sb.market,
                                      "home": sb.event.home, "away": sb.event.away, "start": sb.event.start.isoformat(), "legs": []})
            row["last"], row["snaps"] = at, row["snaps"] + 1
            if sb.profit_pct >= row["max"] or not row["legs"]:
                row["max"] = sb.profit_pct
                row["legs"] = [{"o": l.outcome, "b": l.bookmaker, "p": l.price, "age": round(at - l.updated) if l.updated else None}
                               for l in sb.legs]
        snaps.append({"at": at, "caps": {b: len(c) for b, c in caps.items()}, "events": len(events), "quotes": quotes,
                      "soccer_families": fams, "surebets": len(found), "ge3": sum(1 for s in found if s.profit_pct >= 3),
                      "ms": {"parse": round((t1 - t0) * 1000), "merge": round((t2 - t1) * 1000), "find": round((t3 - t2) * 1000)}})
    return {"snaps": snaps, "surebets": list(seen.values())}


if __name__ == "__main__":
    json.dump(replay(sys.argv[1]), sys.stdout, ensure_ascii=False)
