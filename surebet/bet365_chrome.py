"""Konzervatívny prematch overlay z otvoreného futbalového detailu Bet365.

Žiadne HTTP volania, prihlasovanie, tikety ani zber údajov účtu. DOM čas znamená
pozorovanie/zmenu viditeľného trhu; nezmenený DOM sa opakovane neomladzuje.
"""
from __future__ import annotations

import math
import re
import time
from dataclasses import replace
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .matcher import similarity
from .markets import ah_key, totals_key

HOSTS = {"www.365365104.com", "365365104.com", "www.bet365.com", "bet365.com"}
_STATS = {}


def route_id(url):
    try:
        p = urlsplit(url)
        if p.scheme != "https" or p.hostname not in HOSTS or p.port not in (None, 443):
            return None
        m = re.fullmatch(r"/AC/B1/(?:[A-Z]\d+/)*E(\d+)/(?:[A-Z]\d+/)*", p.fragment)
        return m.group(1) if m else None
    except (TypeError, ValueError):
        return None


def stamp(value, now):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return 0
    return value if math.isfinite(value) and 0 < value <= now + 2 else 0


def validate(data, url, now):
    """Whitelist payloadu; surové HTML, cookies ani ľubovoľné polia sa neukladajú."""
    event_id = route_id(url)
    if not isinstance(data, dict) or data.get("schema") != "bet365-dom-v1" \
            or data.get("event_id") != event_id or not event_id:
        return None
    if data.get("sport") != "soccer":
        return None
    names = [data.get(k) for k in ("home", "away", "date_label")]
    if any(not isinstance(x, str) or not x.strip() or len(x) > 160 for x in names):
        return None
    rows = data.get("markets")
    if not isinstance(rows, list) or len(rows) > 20:
        return None
    out, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        key = row.get("key")
        if not isinstance(key, str):
            continue
        if key == "h2h":
            needed = {"home", "draw", "away"}
        elif key.startswith("ah_"):
            m = re.fullmatch(r"ah_([+-]\d+\.5)", key)
            if not m or ah_key(m.group(1)) != key:
                continue
            needed = {"home", "away"}
        else:
            needed = {"over", "under"}
            m = re.fullmatch(r"totals_(\d+\.5)", key)
            if not m or totals_key(m.group(1)) != key:
                continue
        ts, prices = stamp(row.get("observed_at"), now), row.get("outcomes")
        if not ts or now - ts > 120 or not isinstance(prices, dict) or set(prices) != needed:
            continue
        if any(not isinstance(p, (int, float)) or isinstance(p, bool) or not math.isfinite(p) or p <= 1
               for p in prices.values()):
            continue
        if key in seen:
            return None  # nejednoznačné dva trhy s rovnakým významom
        seen.add(key)
        out.append({"key": key, "outcomes": prices, "observed_at": min(ts, now)})
    return dict(schema="bet365-dom-v1", event_id=event_id, sport="soccer",
                home=names[0].strip(), away=names[1].strip(), date_label=names[2].strip(), markets=out)


def date_matches(label, start):
    """Overený slovenský detail zobrazuje deň/mesiac a CET/CEST, bez roku."""
    months = ("jan", "feb", "mar", "apr", "máj", "jún", "júl", "aug", "sep", "okt", "nov", "dec")
    d = start.astimezone(ZoneInfo("Europe/Bratislava"))
    return label.casefold().strip() == f"{d.day} {months[d.month - 1]} {d:%H:%M}"


def apply(events, now=None):
    """Meniť iba zlúčené eventy, nie cache providerov. Celý trh z jedného zdroja."""
    from .providers import extension as ext
    now = time.time() if now is None else now
    counts = {"chrome": 0, "pulsescore": 0, "rejected": 0, "captured_events": 0}
    # Záznamy z alternatívnych URL spojiť podľa presného ID, najnovšia snímka má prednosť.
    captures = {}
    for cap in ext._load("bet365", 120):
        if not isinstance(cap, dict):
            continue
        data = validate(cap.get("data"), cap.get("url"), now)
        ts = stamp(cap.get("ts"), now)
        if data and ts and now - ts <= 120:
            # Hlavné a ázijské trhy sú dve samostatné stránky. Nová prázdna
            # snímka ruší starú v tej istej sekcii, nie platný druhý typ trhu.
            section = 'asian' if '/I3/' in urlsplit(cap['url']).fragment else 'main'
            versions = captures.setdefault(data['event_id'], {})
            old = versions.get(section)
            if not old or ts > old[0]:
                versions[section] = ts, data
    for ev in events:
        if ev.live or ev.sport != "soccer" or ev.start.timestamp() <= now:
            continue
        qs = [q for outs in ev.markets.values() for rows in outs.values() for q in rows if q.bookmaker == "Bet365"]
        ids = {route_id(q.link) for q in qs if route_id(q.link)}
        if len(ids) != 1:
            continue
        hit = captures.get(ids.pop())
        if not hit:
            continue
        rows = {}
        rejected = False
        for _, data in hit.values():
            # Každá sekcia musí sama sedieť s PS kontextom; neprehadzovať tímy.
            if similarity(data["home"], ev.home) < 0.9 or similarity(data["away"], ev.away) < 0.9 \
                    or not date_matches(data["date_label"], ev.start):
                rejected = True
                continue
            for row in data['markets']:
                if row['key'] not in rows or row['observed_at'] > rows[row['key']]['observed_at']:
                    rows[row['key']] = row
        if rejected:
            counts['rejected'] += 1
        if rows:
            counts['captured_events'] += 1
        for row in rows.values():
            key, new_ts = row["key"], row["observed_at"]
            outcomes = ev.markets.get(key, {})
            old = [q for rows in outcomes.values() for q in rows if q.bookmaker == "Bet365"]
            # Nepridávať neznámy trh bez PulseScore kontextu a jednoznačnej strany/ID.
            if not old:
                continue
            times = [max((stamp(q.updated, now) for q in quotes if q.bookmaker == "Bet365"), default=0)
                     for quotes in outcomes.values() if any(q.bookmaker == "Bet365" for q in quotes)]
            # Čerstvý PS má prednosť, aj keď ponúka nižšiu cenu. Žiadne miešanie strán.
            if all(t and now - t <= 120 for t in times) or new_ts <= max(times):
                counts["pulsescore"] += 1
                continue
            template = old[0]
            for outcome, quotes in list(outcomes.items()):
                outcomes[outcome] = [q for q in quotes if q.bookmaker != "Bet365"]
            for outcome, price in row["outcomes"].items():
                outcomes.setdefault(outcome, []).append(replace(template, price=price, updated=new_ts,
                    origin="chrome", slip=None, where="Bet365 – otvorený detail v Chrome"))
            counts["chrome"] += 1
    _STATS.clear()
    _STATS.update(counts, at=now)


def stats():
    from . import config
    return dict(_STATS, enabled=config.BET365_CHROME_HYBRID)
