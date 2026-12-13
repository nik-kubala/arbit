"""PulseScore ako základ; Chrome pre staré/chýbajúce dáta. Iba prematch.

Voľba je po celom trhu jednej stávkovky, nikdy podľa najvyššej ceny.
Tipsport.sk sa dopĺňa len pre známe ID; neprechádza sa celá ponuka účtu.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import replace
from math import isfinite

from . import config
from .matcher import similarity
from .markets import swapped_key

_CACHE = {}
_REQUESTED = {}
_BUDGET = []
_PLAN = {"enabled": False, "fortuna_fresh": [], "doxxbet_fresh": [], "fortuna_fill": [], "doxxbet_fill": [], "fill_sec": 60}
_STATS = {}
BOOKS = {"FortunaSK", "TipsportCZ", "DOXXbet"}   # 10. 11.: DOXXbet je na PulseScore (doxxbet-sk)


def mid(link):
    m = re.search(r"/kurzy/zapas/[^/]+/(\d+)", link or "")
    return m.group(1) if m else None


def age(stamp, now):
    stamp = timestamp(stamp)
    return max(0, now - stamp) if stamp and stamp <= now + 60 else float("inf")


def timestamp(value):
    try:
        value = float(value)
        return value if isfinite(value) and value > 0 else 0
    except (TypeError, ValueError, OverflowError):
        return 0


def clean_quotes(quotes, now):
    """Najnovšia platná hodnota na výber/prenos, nie stará duplicitná cena."""
    other, chosen = [], {}
    for q in quotes:
        if q.bookmaker not in BOOKS:
            other.append(q)
            continue
        try:
            price = float(q.price)
        except (TypeError, ValueError, OverflowError):
            continue
        if not isfinite(price) or price <= 1:
            continue
        stamp = timestamp(q.updated)
        if stamp > now + 60:
            stamp = 0
        q = replace(q, price=price, updated=stamp or None)
        key = (q.bookmaker, q.origin)
        if key not in chosen or stamp >= (chosen[key].updated or 0):
            chosen[key] = q
    return other + list(chosen.values())


def chrome_limit(ev, now):
    return max(config.HYBRID_CHROME_MAX_AGE_SEC, config.HYBRID_CHROME_FAR_MAX_AGE_SEC) \
        if ev.start.timestamp() - now > 32 * 3600 else config.HYBRID_CHROME_MAX_AGE_SEC


def _chrome_tipsport(ev, now):
    from .providers import extension as ext
    ids = {mid(q.link) for outs in ev.markets.values() for qs in outs.values() for q in qs
           if q.bookmaker == "TipsportCZ" and mid(q.link)}
    if len(ids) != 1:
        return {}, 0   # nejednoznačné spárovanie sa nesmie prekrývať
    match_id = ids.pop()
    path = ext.ROOT / "tipsport" / f"m{match_id}.json"
    limit = chrome_limit(ev, now)
    try:
        stat = path.stat()
        if now - stat.st_mtime > limit:
            return {}, 0
        ckey = (match_id, ev.sport)          # trhy závisia od športu (hokej: riadny čas ≠ do rozhodnutia)
        hit = _CACHE.get(ckey)
        if not hit or hit[0] != stat.st_mtime_ns:
            data = json.loads(path.read_text(encoding="utf-8"))
            hit = (stat.st_mtime_ns, data.get("ts", 0), ext.tipsport_markets(data.get("data"), ev.sport))
            _CACHE[ckey] = hit
    except (OSError, ValueError, TypeError):
        return {}, 0
    _, stamp, (home, away, markets) = hit
    if age(stamp, now) > limit:
        return {}, 0
    straight = (similarity(home, ev.home) + similarity(away, ev.away)) / 2
    reverse = (similarity(home, ev.away) + similarity(away, ev.home)) / 2
    if max(straight, reverse) < 0.8:
        return {}, 0
    result = {}
    for key, outcomes in markets.items():
        # Existujúci Tipsport parser: tieto názvy sú hokejové trhy RIADNEHO ČASU.
        if ev.sport == "icehockey":
            if key == "h2h":
                # Dvojcestný výsledok bez presného označenia rozsahu je nejednoznačný.
                if "draw" not in outcomes:
                    continue
                key = "h2h_regtime"
            elif key.startswith(("totals_", "ah_")):
                key = "rt_" + key
            elif key != "dc":
                continue
        elif ev.sport in ("tennis", "volleyball"):
            if key != "h2h" or "draw" in outcomes:
                continue
        elif ev.sport != "soccer":
            continue
        if reverse > straight:
            key = swapped_key(key)
            outcomes = {{"home": "away", "away": "home", "1X": "X2", "X2": "1X"}.get(o, o): p
                        for o, p in outcomes.items()}
        result[key] = outcomes
    return result, stamp


def apply(events, now=None, priority=None, dry=False, requests=None, per_scan=None):
    """Upraví iba zlúčené kópie udalostí; cache providerov zostáva nezmenená.

    priority(ev) -> číslo: čím vyššie, tým skôr sa pre zápas pýta čerstvý Tipsport (napr. blízkosť k surebetu).
    Bez neho sa žiadosti otáčajú len podľa poslednej žiadosti a času zápasu.
    dry=True (tieňový režim): upraví udalosti a vráti počty; neukladá plán pre Chrome ani štatistiky.
    requests: smie vytvárať žiadosti na čerstvý Tipsport (predvolene áno len mimo dry); per_scan: strop žiadostí v tomto volaní."""
    global _PLAN, _STATS
    now = time.time() if now is None else now
    counts = {"pulsescore": 0, "chrome": 0, "stale_fallback": 0, "closed": 0}
    by_book = {b: {"pulsescore": 0, "chrome": 0, "stale": 0, "stale_no_chrome": 0, "stale_ages": []} for b in BOOKS}
    fresh_fortuna, fresh_doxx, stale_tipsport = set(), set(), []
    fill = {"FortunaSK": [], "DOXXbet": []}      # zápasy so starým PS: (blízkosť k surebetu, začiatok, ID pre Chrome)
    for ev in events:
        if ev.live:
            continue
        ev.detach_markets()
        for outcomes in ev.markets.values():
            for outcome, quotes in outcomes.items():
                outcomes[outcome] = clean_quotes(quotes, now)
        ps = [q for outs in ev.markets.values() for qs in outs.values() for q in qs
              if q.origin == "pulsescore" and q.bookmaker in BOOKS]
        fq = [q for q in ps if q.bookmaker == "FortunaSK"]
        latest_ps = {book: max((q.updated or 0 for q in ps if q.bookmaker == book), default=0) for book in BOOKS}
        if fq and all(age(q.updated, now) <= config.HYBRID_PS_MAX_AGE_SEC for q in fq):
            fresh_fortuna.update(str(q.ref) for q in fq if q.ref)
        dq = [q for q in ps if q.bookmaker == "DOXXbet"]
        if dq and all(age(q.updated, now) <= config.HYBRID_PS_MAX_AGE_SEC for q in dq):
            fresh_doxx.update(str(q.ref) for q in dq if q.ref)
        for book, quotes in (("FortunaSK", fq), ("DOXXbet", dq)):
            refs = {str(q.ref) for q in quotes if q.ref}
            if len(refs) == 1 and any(age(q.updated, now) > config.HYBRID_PS_MAX_AGE_SEC for q in quotes):
                try:
                    near = priority(ev) if priority else 0.0
                except Exception:  # noqa: BLE001 – priorita je len pomôcka
                    near = 0.0
                fill[book].append((near, ev.start.timestamp(), refs.pop()))
        tq = [q for q in ps if q.bookmaker == "TipsportCZ"]
        chrome_markets, chrome_stamp = _chrome_tipsport(ev, now) if tq else ({}, 0)
        if tq and any(age(q.updated, now) > config.HYBRID_PS_MAX_AGE_SEC for q in tq):
            mids = {mid(q.link) for q in tq if mid(q.link)}
            refresh = 300 if ev.start.timestamp() - now > 32 * 3600 else 60
            if len(mids) == 1 and age(chrome_stamp, now) >= min(refresh, chrome_limit(ev, now)):
                stale_tipsport.append((ev.start.timestamp(), mids.pop(), ev))
        template = tq[0] if tq else None
        for key, prices in chrome_markets.items():
            dest = ev.markets.setdefault(key, {})
            for outcome, price in prices.items():
                dest.setdefault(outcome, []).append(replace(template, price=price, updated=chrome_stamp, origin="chrome"))
        for key, outcomes in list(ev.markets.items()):
            for book in BOOKS:
                groups = {origin: {o: [q for q in qs if q.bookmaker == book and q.origin == origin]
                                   for o, qs in outcomes.items()} for origin in ("pulsescore", "chrome")}
                stamps = {origin: min((q.updated or 0 for qs in sides.values() for q in qs), default=0)
                          for origin, sides in groups.items()}
                has = {origin: any(sides.values()) for origin, sides in groups.items()}
                if not any(has.values()):
                    continue
                use = None
                if has["pulsescore"] and age(stamps["pulsescore"], now) <= config.HYBRID_PS_MAX_AGE_SEC:
                    use = "pulsescore"
                elif has["chrome"] and age(stamps["chrome"], now) <= chrome_limit(ev, now) \
                        and (not has["pulsescore"] or stamps["chrome"] >= stamps["pulsescore"]):
                    use = "chrome"
                elif has["pulsescore"]:
                    use = "pulsescore"
                    counts["stale_fallback"] += 1
                    bb = by_book[book]       # diagnostika: prečo nie je čerstvá náhrada (chýba Chrome / je starší) a o koľko je PS staré
                    bb["stale"] += 1
                    bb["stale_no_chrome"] += 0 if has["chrome"] else 1
                    bb["stale_ages"].append(age(stamps["pulsescore"], now))
                if not has["pulsescore"] and stamps["chrome"] < latest_ps[book]:
                    use = None  # nevracať starší Chrome trh, ktorý v novšom PulseScore už nie je
                # Čerstvá uzavretá odpoveď Tipsportu je autoritatívna pre tento trh.
                if book == "TipsportCZ" and key in chrome_markets and not chrome_markets[key] \
                        and chrome_stamp >= stamps["pulsescore"]:
                    use = None
                    counts["closed"] += 1
                if use:
                    counts[use] += 1
                    if use in ("pulsescore", "chrome"):
                        by_book[book][use] += 1
                for outcome, quotes in outcomes.items():
                    kept = [q for q in quotes if q.bookmaker != book]
                    selected = groups[use].get(outcome, []) if use else []
                    # Jeden kurz danej stávkovky/výsledku, najnovší zo zvoleného prenosu.
                    if selected:
                        kept.append(max(selected, key=lambda q: q.updated or 0))
                    outcomes[outcome] = kept
        ev.markets = {k: {o: qs for o, qs in outs.items() if qs} for k, outs in ev.markets.items()}
        ev.markets = {k: outs for k, outs in ev.markets.items() if outs}
    def _summ(v):
        ages = sorted(a for a in v.pop("stale_ages") if a != float("inf"))
        v["stale_age_med"] = round(ages[len(ages) // 2]) if ages else None
        v["stale_age_p90"] = round(ages[int(0.9 * (len(ages) - 1))]) if ages else None
        return v
    counts["by_book"] = {b: _summ(v) for b, v in by_book.items()}
    if requests is None:
        requests = not dry
    if not requests:
        return counts
    # Len cielené žiadosti pre známe zápasy. Overovania tipov majú naďalej svoj pôvodný mechanizmus.
    from .providers import extension as ext
    _BUDGET[:] = [at for at in _BUDGET if now - at < 60]
    requested = 0
    if ext.verify_online():
        def rank(item):
            start, match_id, ev = item
            due = now - _REQUESTED.get(match_id, 0) >= 60
            try:
                near = priority(ev) if priority and due else 0.0
            except Exception:  # noqa: BLE001 – priorita je len pomôcka, nesmie zhodiť sken
                near = 0.0
            return (-near, _REQUESTED.get(match_id, 0), start)
        seen, ranked = set(), []
        for item in stale_tipsport:
            if item[1] not in seen:
                seen.add(item[1]); ranked.append(item)
        for _, match_id, _ev in sorted(ranked, key=rank):
            if len(_BUDGET) >= config.HYBRID_TIPSPORT_PER_MIN:
                break
            if now - _REQUESTED.get(match_id, 0) < 60:
                continue
            ext.request_verify("tipsport", match_id)
            _REQUESTED[match_id] = now
            _BUDGET.append(now)
            requested += 1
            if requested >= (per_scan or config.HYBRID_TIPSPORT_PER_SCAN):
                break  # najviac HYBRID_TIPSPORT_PER_SCAN nových žiadostí za sken, nie celý minútový rozpočet naraz
    if dry:
        counts["tipsport_requested"] = requested
        return counts
    def pick(book, cap):      # najbližšie k surebetu prvé, potom najskôr začínajúce
        return [ref for _, _, ref in sorted(fill[book], key=lambda x: (-x[0], x[1]))[:cap]]
    _PLAN = {"enabled": True, "fortuna_fresh": sorted(fresh_fortuna), "doxxbet_fresh": sorted(fresh_doxx),
             "fortuna_fill": pick("FortunaSK", config.HYBRID_FILL_FORTUNA),
             "doxxbet_fill": pick("DOXXbet", config.HYBRID_FILL_DOXX), "fill_sec": config.HYBRID_FILL_SEC}
    _STATS = dict(counts, tipsport_requested=requested, tipsport_last_min=len(_BUDGET), at=now,
                  fill_fortuna=len(_PLAN["fortuna_fill"]), fill_doxx=len(_PLAN["doxxbet_fill"]))
    # Orezanie pomocných máp – bez neobmedzeného rastu pri bežiacom serveri.
    for key in list(_REQUESTED):
        if now - _REQUESTED[key] > 3600:
            del _REQUESTED[key]
    for key in list(_CACHE):
        if age(_CACHE[key][1], now) > max(config.HYBRID_CHROME_MAX_AGE_SEC, config.HYBRID_CHROME_FAR_MAX_AGE_SEC):
            del _CACHE[key]
    return counts


def plan():
    return _PLAN if config.HYBRID_ENABLED else {"enabled": False, "fortuna_fresh": [], "doxxbet_fresh": [], "fortuna_fill": [], "doxxbet_fill": [], "fill_sec": 60}


def stats():
    return dict(_STATS, enabled=config.HYBRID_ENABLED)
