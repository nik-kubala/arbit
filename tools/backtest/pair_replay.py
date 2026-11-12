"""Backtest párovania a surebetov nad záznamom zberačov (record/snap-*.json.gz) kódom zadanej verzie.

    python bt.py <priečinok s kódom> <priečinok record> <výstup.json>

Pre každý záznam: čítanie -> párovanie -> surebety (rovnako ako surebet/ingest_replay.py), navyše vypíše SKUPINY spárovaných
zápasov (ktoré zápasy ktorých stávkoviek sa spojili), aby sa dali dve verzie kódu porovnať zápas po zápase."""
import gzip
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

code, folder, out = sys.argv[1:4]
sys.path.insert(0, code)
from surebet.arbitrage import find_surebets          # noqa: E402
from surebet.matcher import merge_sources            # noqa: E402
from surebet.providers import extension as ext       # noqa: E402

parsers = {"fortuna": ext.parse_fortuna, "nike": ext.parse_nike, "doxxbet": ext.parse_doxx, "tipsport": ext.parse_tipsport}
if hasattr(ext, "parse_tipos"):
    parsers["tipos"] = ext.parse_tipos
real_time = time.time
res = {"snaps": [], "groups": {}, "surebets": {}}
for f in sorted(Path(folder).glob("snap-*.json.gz")):
    j = json.loads(gzip.decompress(f.read_bytes()))
    at = float(j["at"])
    caps = {b: [] for b in parsers}
    for it in j["items"]:
        url = it.get("url") or ""
        book = ext.book_of(url)
        if book not in caps or at - it.get("ts", 0) > 600:
            continue
        data = it["data"]
        if book == "tipos":
            from surebet.providers import tipos
            data = tipos.compact(url, data)
            if data is None:
                continue
        caps[book].append({"url": url, "body": it.get("body"), "ts": it["ts"], "data": ext._trim(url, data)})
    time.time = lambda at=at: at
    try:
        now = datetime.fromtimestamp(at, tz=timezone.utc)
        lim = now + timedelta(hours=32)
        sources = []
        for b in parsers:
            evs = [e for e in parsers[b](caps[b]) if now < e.start <= lim]
            for e in evs:                                  # pôvodné meno a čas si zapamätáme na kurzoch (ref), nech sa dá skupina vypísať
                e._src = f"{b}|{e.sport}|{e.home}|{e.away}|{e.start.strftime('%d.%m %H:%M')}"
            sources.append(evs)
        # skupiny: po zlúčení nájdeme, ktoré pôvodné zápasy skončili v ktorom zlúčenom (podľa stávkovky a kurzu hlavného trhu)
        index = {}
        for evs in sources:
            for e in evs:
                for key, outs in e.markets.items():
                    for o, qs in outs.items():
                        for q in qs:
                            index[id(q)] = e._src
        events = merge_sources(sources)
        found = find_surebets(events, 100, 1.0, 30.0, round_to=1)
    finally:
        time.time = real_time
    groups = set()
    for e in events:
        members = sorted({index[id(q)] for outs in e.markets.values() for qs in outs.values() for q in qs if id(q) in index})
        if len(members) > 1:
            groups.add(" || ".join(members))
    for g in groups:
        res["groups"][g] = res["groups"].get(g, 0) + 1
    for sb in found:
        k = f"{sb.event.sport}|{sb.event.home}|{sb.event.away}|{sb.market}|" + "|".join(f"{l.outcome}@{l.bookmaker}" for l in sb.legs)
        r = res["surebets"].setdefault(k, {"snaps": 0, "max": 0, "legs": ""})
        r["snaps"] += 1
        if sb.profit_pct >= r["max"]:
            r["max"] = sb.profit_pct
            r["legs"] = " | ".join(f"{l.bookmaker}:{l.outcome}@{l.price}" for l in sb.legs)
    res["snaps"].append({"at": at, "caps": {b: len(c) for b, c in caps.items()}, "events": len(events), "paired": len(groups), "surebets": len(found)})
Path(out).write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
print(len(res["snaps"]), "záznamov;", "posledný:", res["snaps"][-1] if res["snaps"] else None)
