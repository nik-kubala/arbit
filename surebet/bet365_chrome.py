"""Konzervatívny prematch overlay z otvoreného futbalového detailu Bet365.

Žiadne HTTP volania, prihlasovanie, tikety ani zber údajov účtu. DOM čas znamená
pozorovanie/zmenu viditeľného trhu; nezmenený DOM sa opakovane neomladzuje.
"""
from __future__ import annotations

import json
import math
import re
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote, urlsplit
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
        if "/D1002/" in p.fragment:      # zoznam zápasov (liga/oblasť) – E tam nie je ID zápasu
            return None
        m = re.fullmatch(r"/AC/B1/(?:[A-Z]\d+/)*E(\d+)/(?:[A-Z]\d+/)*", p.fragment)
        return m.group(1) if m else None
    except (TypeError, ValueError):
        return None


_WINNER_ROUTES = (("tennis", re.compile(r"/AC/B13/C(\d{1,12})/D8/E(\d{1,12})/F8/I0/(?:[PH]\d+/)*")),
                  ("volleyball", re.compile(r"/AC/B91/C(\d{1,12})/D19/E(\d{1,12})/F19/(?:[PH]\d+/)*")))


def _winner_route(url):
    try:
        p = urlsplit(url)
        if p.scheme != "https" or p.hostname not in HOSTS or p.port not in (None, 443):
            return None
        frag = unquote(p.fragment)
    except (TypeError, ValueError):
        return None
    for sport, rx in _WINNER_ROUTES:
        m = rx.fullmatch(frag)
        if m:
            return sport, m.group(1), m.group(2)
    return None


def tennis_route(url):
    """(číslo súťaže, ID zápasu) z adresy detailu so stávkou na víťaza (2 výsledky): tenis #/AC/B13/C…/D8/E…/F8/I0/,
    volejbal #/AC/B91/C…/D19/E…/F19/ (10. 11. 2026: Hyundai – GS Caltex, PulseScore 1.80, stránka 1.66). Inak None."""
    hit = _winner_route(url)
    return (hit[1], hit[2]) if hit else None


def route_sport(url):
    """Šport detailu so stávkou na víťaza ('tennis' / 'volleyball') alebo None."""
    hit = _winner_route(url)
    return hit[0] if hit else None


def unavailable_marker(data, url):
    """Stránka zápasu hlási „už nie je k dispozícii“ (Bet365 zápas neponúka). Vracia čistý záznam alebo None."""
    tennis = tennis_route(url)
    event_id = tennis[1] if tennis else route_id(url)
    if event_id and isinstance(data, dict) and data.get("schema") == "bet365-unavailable-v1" \
            and data.get("event_id") == event_id:
        return {"schema": "bet365-unavailable-v1", "event_id": event_id}
    return None


def stamp(value, now):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return 0
    return value if math.isfinite(value) and 0 < value <= now + 2 else 0


def validate(data, url, now, max_age=120):
    """Whitelist payloadu; surové HTML, cookies ani ľubovoľné polia sa neukladajú."""
    tennis = tennis_route(url)                 # detail so stávkou na víťaza (tenis, volejbal): len h2h, 2 výsledky
    event_id = tennis[1] if tennis else route_id(url)
    sport = route_sport(url) or "soccer"
    if not isinstance(data, dict) or data.get("schema") != "bet365-dom-v1" \
            or data.get("event_id") != event_id or not event_id:
        return None
    if data.get("sport") != sport:
        return None
    names = [data.get(k) for k in ("home", "away", "date_label")]
    if any(not isinstance(x, str) or not x.strip() or len(x) > 160 for x in names):
        return None
    rows = data.get("markets")
    if not isinstance(rows, list) or len(rows) > 60:
        return None
    out, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        key = row.get("key")
        if not isinstance(key, str):
            continue
        if tennis and key != "h2h":
            continue
        if key == "h2h":
            needed = {"home", "away"} if tennis else {"home", "draw", "away"}
        elif key in ("btts", "dnb", "dc"):       # 11. 11. 2026: ďalšie trhy z hlavnej stránky detailu (len futbal)
            needed = {"btts": {"yes", "no"}, "dnb": {"home", "away"}, "dc": {"1X", "12", "X2"}}[key]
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
        if not ts or now - ts > max_age or not isinstance(prices, dict) or set(prices) != needed:
            continue
        if any(not isinstance(p, (int, float)) or isinstance(p, bool) or not math.isfinite(p) or p <= 1
               for p in prices.values()):
            continue
        if key in seen:
            return None  # nejednoznačné dva trhy s rovnakým významom
        seen.add(key)
        out.append({"key": key, "outcomes": prices, "observed_at": min(ts, now)})
    return dict(schema="bet365-dom-v1", event_id=event_id, sport=sport,
                home=names[0].strip(), away=names[1].strip(), date_label=names[2].strip(), markets=out)


# ---- Zoznamy zápasov (prehľad oblasti / stránka ligy): iba 1/X/2, bez ID zápasu -------------------------------
LIST_WHERE = "Bet365 – zoznam zápasov v Chrome"
DETAIL_WHERE = "Bet365 – otvorený detail v Chrome"
_TZ = ZoneInfo("Europe/Bratislava")
_TIME = re.compile(r"(?:([^\s\d]{2,4})\.? )?([01]?\d|2[0-3]):([0-5]\d)")
_WEEKDAY = {"po": 0, "ut": 1, "str": 2, "št": 3, "stv": 3, "štv": 3, "pi": 4, "pia": 4, "so": 5, "ne": 6,
            "mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
_MONTH = {m: i + 1 for i, m in enumerate(("jan", "feb", "mar", "apr", "máj", "jún", "júl", "aug", "sep", "okt", "nov", "dec"))}
_MONTH.update({"may": 5, "jun": 6, "jul": 7, "oct": 10, "maj": 5})


# 11. 11. 2026: ten istý zoznam vie Bet365 ukázať pre iný trh (kód G v adrese): jedna stránka = celý trh pre všetky zápasy.
LIST_G = {"40": "h2h", "981": "totals", "10150": "btts", "10114": "dc"}
_G_OF = {v: k for k, v in LIST_G.items()}
_LIST_SIDES = {"btts": {"yes", "no"}, "dc": {"1X", "X2", "12"}, "totals": {"over", "under"}}


def list_parts(url, with_market=False):
    """('J17', '2002') pre prehľad oblasti, ('E114288831', '') pre ligu; inak None. S `with_market` aj trh ('h2h', 'totals'…)."""
    try:
        p = urlsplit(url)
        if p.scheme != "https" or p.hostname not in HOSTS or p.port not in (None, 443):
            return None
        frag = unquote(p.fragment)
    except (TypeError, ValueError):
        return None
    add = (lambda market: (market,)) if with_market else (lambda market: ())
    m = re.fullmatch(r"/AC/B1/C1/D1002/G(\d{1,6})/J(\d{1,4})/(?:I\d{1,3}/)?Q1/F\^(\d{1,5})/", frag)
    if m:
        return ("J" + m.group(2), m.group(3)) + add(LIST_G[m.group(1)]) if m.group(1) in LIST_G else None
    m = re.fullmatch(r"/AC/B1/C1/D1002/E(\d{1,12})/G(\d{1,6})/", frag)
    if m:
        return ("E" + m.group(1), "") + add(LIST_G[m.group(2)]) if m.group(2) in LIST_G else None
    # tenis: stránka jedného turnaja (M15 Antalya…), víťaz zápasu. Prehľad okruhu „Next 24 Hours“ (J101…) sa nepoužíva:
    # 10. 11. 2026 ukazoval pre každý okruh len prvý turnaj ATP (aj po kliknutí na inú záložku).
    m = re.fullmatch(r"/AC/B13/C1/D1002/E(\d{1,12})/F1/G83/", frag)
    if m:
        return ("T" + m.group(1), "") + add("h2h")
    # 11. 11. 2026: hokej (B17) a volejbal (B91) – stránka súťaže „Stávky na zápas“: víťaz + (hokej) góly nad/pod v jednom zozname.
    # Zvyšok adresy (E…/F…) sa pri súťažiach líši, preto sa nesie ako „obdobie“ (na zloženie odkazu).
    # Hokej: záložka „3 možnosti“ má vlastnú adresu (…/E170008/F20/N0/) = výsledok v riadnom čase 1/X/2 -> trh „regtime“.
    m = re.fullmatch(r"/AC/B(17|91)/C(\d{1,12})/D48/E(\d{1,9})/F(\d{1,4})/(?:N\d{1,3}/)?", frag)
    if not m:
        return None
    regtime = m.group(1) == "17" and (m.group(3), m.group(4)) == REGTIME_EF
    return (LINES_PREFIX[m.group(1)] + m.group(2), m.group(3) + "-" + m.group(4)) + add("regtime" if regtime else "h2h")


REGTIME_EF = ("170008", "20")


LINES_PREFIX = {"17": "H", "91": "V"}
_LIST_SPORT = {"T": "tennis", "H": "icehockey", "V": "volleyball"}


def list_market(url):
    parts = list_parts(url, True)
    return parts[2] if parts else None


def list_id(url):
    parts = list_parts(url)
    return parts[0] if parts else None


def list_fragment(lid, period="", market="h2h"):
    if lid[0] == "T":
        return f"/AC/B13/C1/D1002/E{lid[1:]}/F1/G83/"
    if lid[0] in "HV":
        e, _, f = str(period).partition("-")
        if not (e.isdigit() and f.isdigit()):
            raise ValueError("neúplná adresa zoznamu")
        return f"/AC/B{'17' if lid[0] == 'H' else '91'}/C{lid[1:]}/D48/E{e}/F{f}/"
    g = _G_OF.get(market, "40")
    return f"/AC/B1/C1/D1002/E{lid[1:]}/G{g}/" if lid[0] == "E" else f"/AC/B1/C1/D1002/G{g}/J{lid[1:]}/Q1/F^{period or 2002}/"


def validate_list(data, url, now):
    """Whitelist zoznamu: iba mená, liga, čas a ceny jedného trhu (1/X/2, góly nad/pod, obidva skórujú, dvojitá šanca)."""
    lid, market = list_id(url), list_market(url)
    sport = _LIST_SPORT.get(lid[0], "soccer") if lid else None
    if not lid or not isinstance(data, dict) or data.get("schema") != "bet365-list-v1" \
            or data.get("sport") != sport or data.get("list") != lid \
            or data.get("market", "h2h") != market:
        return None
    lines = lid[0] in "HV"       # hokej/volejbal: v jednom zozname víťaz (2 výsledky) a pri hokeji aj góly nad/pod – trh určuje kľúč riadku
    sides = ("home", "away") if lid[0] in "THV" else ("home", "draw", "away") if market == "h2h" else tuple(sorted(_LIST_SIDES[market]))
    rows = data.get("rows")
    if not isinstance(rows, list) or len(rows) > 400:
        return None
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        home, away, league = row.get("home"), row.get("away"), row.get("league", "")
        label, date, group = row.get("time_label"), row.get("date_label", ""), row.get("g", 0)
        if any(not isinstance(x, str) for x in (home, away, league, label, date)) or isinstance(group, bool) \
                or not isinstance(group, int) or not 0 <= group <= 500:
            continue
        home, away = home.strip(), away.strip()
        if not home or not away or home == away or len(home) > 160 or len(away) > 160 or len(league) > 120 \
                or len(date) > 40 or not _TIME.fullmatch(label.strip()):
            continue
        prices, ts = row.get("outcomes"), stamp(row.get("observed_at"), now)
        key = row.get("key", "h2h")
        row_sides = sides
        if lines and market == "regtime":     # hokej, záložka „3 možnosti“: len výsledok v riadnom čase (1/X/2, ako Tipsport h2h_regtime)
            if key != "h2h_regtime":
                continue
            row_sides = ("home", "draw", "away")
        elif lines and key != "h2h":       # hokej: góly nad/pod vrátane predĺženia (rovnaký kľúč ako z PulseScore)
            if lid[0] != "H" or not (isinstance(key, str) and re.fullmatch(r"totals_\d\.5", key) and totals_key(key[7:]) == key):
                continue
            row_sides = ("over", "under")
        if not ts or now - ts > 1800 or not isinstance(prices, dict) or set(prices) != set(row_sides):
            continue
        if not lines and (key != (market if market != "totals" else key) or (market == "totals" and not (
                isinstance(key, str) and re.fullmatch(r"totals_\d\.5", key) and totals_key(key[7:]) == key))):
            continue
        if any(not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v) or not 1 < v <= 1000
               for v in prices.values()):
            continue
        out.append(dict(g=group, league=league.strip(), home=home, away=away, date_label=date.strip(),
                        time_label=label.strip(), outcomes={k: float(prices[k]) for k in row_sides},
                        observed_at=min(ts, now), **({} if key == "h2h" else {"key": key})))
    return dict(schema="bet365-list-v1", sport=sport, list=lid, rows=out,
                **({} if market == "h2h" else {"market": market}))


def tennis_comps(events, now, limit=12, hours=24):
    """Zoznamy T<číslo turnaja> pre automat: turnaje s tenisovým zápasom Bet365 do `hours` hodín, najbližšie prvé.
    Číslo turnaja je v odkaze na zápas z PulseScore (#/AC/B13/C<turnaj>/D8/E<zápas>/…)."""
    first = {}
    for ev in events:
        if ev.sport != "tennis" or getattr(ev, "live", False):
            continue
        start = ev.start.timestamp()
        if not now < start <= now + hours * 3600:
            continue
        for outs in ev.markets.values():
            for quotes in outs.values():
                for q in quotes:
                    tr = tennis_route(q.link) if q.bookmaker == "Bet365" and q.link else None
                    if tr and tr[0] != "1":
                        first[tr[0]] = min(start, first.get(tr[0], start))
    return ["T" + c for c, _ in sorted(first.items(), key=lambda x: (x[1], x[0]))[:max(0, int(limit))]]


def list_starts(rows, captured):
    """Začiatky zápasov z nápisov na stránke (čas Bratislava). Bez roku: najbližší taký deň od zachytenia.

    1) riadok s dátumom („Ut 10 nov“) + hodina; 2) deň v týždni + hodina („Str 15:00“);
    3) iba hodina: riadky ligy idú za sebou v čase, skok späť = ďalší deň."""
    base = datetime.fromtimestamp(captured, _TZ)
    out, seq = [], {}
    for row in rows:
        m = _TIME.fullmatch(row["time_label"])
        hh, mm, start = int(m.group(2)), int(m.group(3)), None
        d = re.search(r"(\d{1,2})\.?\s+([^\s\d.]{3,4})", row.get("date_label") or "")
        day_name = (m.group(1) or "").casefold()
        try:
            if d and d.group(2).casefold() in _MONTH:
                start = datetime(base.year, _MONTH[d.group(2).casefold()], int(d.group(1)), hh, mm, tzinfo=_TZ)
                if start < base - timedelta(days=30):
                    start = start.replace(year=base.year + 1)
            elif d:
                start = None                      # dátum, ktorému nerozumieme – radšej nič
            elif day_name:
                if day_name in _WEEKDAY:
                    day = base.date() + timedelta(days=(_WEEKDAY[day_name] - base.weekday()) % 7)
                    start = datetime(day.year, day.month, day.day, hh, mm, tzinfo=_TZ)
            else:
                minutes = hh * 60 + mm
                offset, last = seq.get(row["g"], (None, None))
                if offset is None:
                    offset = 0 if minutes >= base.hour * 60 + base.minute - 5 else 1
                elif minutes < last:
                    offset += 1
                seq[row["g"]] = offset, minutes
                day = base.date() + timedelta(days=offset)
                start = datetime(day.year, day.month, day.day, hh, mm, tzinfo=_TZ)
        except ValueError:
            start = None
        out.append(start.astimezone(timezone.utc) if start else None)
    return out


LIST_NEAR_AGE_SEC, LIST_FAR_AGE_SEC = 300, 1800


def list_age_limit(start, now, base):
    """Aký starý kurz zo zoznamu sa ešte berie – podľa času do začiatku (používateľ 12. 11. 2026: blízke zápasy čítať často,
    vzdialené zriedka, „aj PulseScore to tak robil“). Do 3 h najviac 5 min (kurzy sa hýbu), do 12 h nastavená hodnota
    (BET365_LIST_MAX_AGE_SEC), ďalej až 30 min – vzdialené kurzy sa menia zriedka a tip sa pred odoslaním aj tak overuje."""
    hours = (start - now) / 3600
    if hours < 3:
        return min(base, LIST_NEAR_AGE_SEC)
    return base if hours < 12 else max(base, LIST_FAR_AGE_SEC)


def list_events(now=None, max_age=None):
    """Zápasy Bet365 s 1/X/2 zo zoznamov zachytených v Chrome – ako ďalší zdroj do párovania."""
    from . import config
    from .models import Event, Quote
    from .providers import extension as ext
    from .providers.bet365_pulsescore import _affiliate_url
    now = time.time() if now is None else now
    max_age = config.BET365_LIST_MAX_AGE_SEC if max_age is None else max_age
    newest = {}
    load_age = max(max_age, LIST_FAR_AGE_SEC)
    for cap in ext._load("bet365", load_age):
        if not isinstance(cap, dict) or not isinstance(cap.get("data"), dict) \
                or cap["data"].get("schema") != "bet365-list-v1":
            continue
        parts, ts = list_parts(cap.get("url"), True), stamp(cap.get("ts"), now)
        data = validate_list(cap["data"], cap.get("url"), now) if parts and ts else None
        slot = (parts[0], parts[2]) if parts else None
        if data and now - ts <= load_age and (slot not in newest or ts > newest[slot][0]):
            newest[slot] = ts, parts, data
    best = {}          # (domáci, hostia, začiatok) -> {kľúč trhu: (videné, riadok, adresa)} + údaje zápasu
    for ts, (lid, period, market), data in newest.values():
        try:
            url = _affiliate_url(fragment=list_fragment(lid, period, market))
        except ValueError:
            url = None
        for row, start in zip(data["rows"], list_starts(data["rows"], ts)):
            seen = row["observed_at"]
            if not start or not now < start.timestamp() <= now + 8 * 86400 \
                    or now - seen > list_age_limit(start.timestamp(), now, max_age):
                continue
            key = row["home"].casefold(), row["away"].casefold(), start
            slot = best.setdefault(key, dict(row=row, start=start, sport=data["sport"], markets={}))
            mk = row.get("key", "h2h")
            if mk not in slot["markets"] or seen > slot["markets"][mk][0]:
                slot["markets"][mk] = seen, row, url
    events, extra = [], 0
    for slot in best.values():
        row, start = slot["row"], slot["start"]
        ev = Event(f"b365l:{row['home']}|{row['away']}|{int(start.timestamp())}", slot["sport"], row["league"],
                   row["home"], row["away"], start)
        for mk, (seen, mrow, url) in slot["markets"].items():
            extra += mk != "h2h"
            for side, price in mrow["outcomes"].items():
                ev.add_quote(mk, side, Quote("Bet365", price, url, seen, origin="chrome", where=LIST_WHERE))
        events.append(ev)
    _LIST_STATS.clear()
    by_list = {}
    for _, parts, data in newest.values():
        by_list[parts[0]] = by_list.get(parts[0], 0) + len(data["rows"])
    _LIST_STATS.update(lists=len(newest), events=len(events), at=now, extra_markets=extra, by_list=by_list)
    return events


def prefer_lists(events, now=None):
    """Po spárovaní: v 1/X/2 nechaj jediný zdroj Bet365. Čerstvý PulseScore (≤ 120 s) má prednosť, inak novší."""
    now = time.time() if now is None else now
    used = dropped = 0
    for ev, outs in [(ev, outs) for ev in events if ev.sport in ("soccer", "tennis", "icehockey", "volleyball") for outs in ev.markets.values()]:
        b365 = [q for rows in outs.values() for q in rows if q.bookmaker == "Bet365"]
        lst = [q for q in b365 if q.where == LIST_WHERE]
        other = [q for q in b365 if q.where != LIST_WHERE]
        if not lst:
            continue
        drop = []
        if other:
            times = [stamp(q.updated, now) for q in other]
            newest = max(stamp(q.updated, now) for q in lst)
            keep_list = not all(t and now - t <= 120 for t in times) and newest > max(times)
            drop = other if keep_list else lst
            ids = set(map(id, drop))
            for outcome, rows in list(outs.items()):
                outs[outcome] = [q for q in rows if id(q) not in ids]
        if drop is lst:
            dropped += 1
        else:
            used += 1
    _LIST_STATS.update(used=used, ps_preferred=dropped)


_LIST_STATS = {}


def _date_label(start):
    months = ("jan", "feb", "mar", "apr", "máj", "jún", "júl", "aug", "sep", "okt", "nov", "dec")
    d = start.astimezone(ZoneInfo("Europe/Bratislava"))
    return f"{d.day} {months[d.month - 1]} {d:%H:%M}"


def date_matches(label, start):
    """Overený slovenský detail zobrazuje deň/mesiac a CET/CEST, bez roku."""
    return label.casefold().strip() == _date_label(start)


def _detail_link(event_id):
    from .providers.bet365_pulsescore import _affiliate_url
    try:
        return _affiliate_url(fragment=f"/AC/B1/C1/D8/E{event_id}/F3/I1/")
    except ValueError:
        return None


def _quote(price, link, ts):
    from .models import Quote
    return Quote("Bet365", price, link, ts, origin="chrome", where=DETAIL_WHERE)


def apply(events, now=None):
    """Meniť iba zlúčené eventy, nie cache providerov. Celý trh z jedného zdroja."""
    from .providers import extension as ext
    from . import config
    now = time.time() if now is None else now
    counts = {"chrome": 0, "pulsescore": 0, "rejected": 0, "captured_events": 0, "standalone": 0}
    standalone = config.BET365_CHROME_STANDALONE
    # Záznamy z alternatívnych URL spojiť podľa presného ID, najnovšia snímka má prednosť.
    captures = {}
    # 11. 11. 2026: ako dlho platí cena prečítaná v Chrome (kolo automatu cez ~200 zápasov trvá ~5 min; PulseScore máva 15+ min).
    max_age = max(120, config.BET365_CHROME_MAX_AGE_SEC)
    for cap in ext._load("bet365", max_age):
        if not isinstance(cap, dict):
            continue
        data = validate(cap.get("data"), cap.get("url"), now, max_age)
        ts = stamp(cap.get("ts"), now)
        if data and data["sport"] == "soccer" and ts and now - ts <= max_age:
            # Hlavné a ázijské trhy sú dve samostatné stránky. Nová prázdna
            # snímka ruší starú v tej istej sekcii, nie platný druhý typ trhu.
            section = 'asian' if '/I3/' in urlsplit(cap['url']).fragment else 'main'
            versions = captures.setdefault(data['event_id'], {})
            old = versions.get(section)
            if not old or ts > old[0]:
                versions[section] = ts, data
    by_label = {}
    for event_id, versions in captures.items():
        for _, data in versions.values():
            by_label.setdefault(data["date_label"].casefold().strip(), set()).add(event_id)
    for ev in events:
        if ev.live or ev.sport != "soccer" or ev.start.timestamp() <= now:
            continue
        qs = [q for outs in ev.markets.values() for rows in outs.values() for q in rows if q.bookmaker == "Bet365"]
        ids = {route_id(q.link) for q in qs if route_id(q.link)}
        has_ps = any(q.origin != "chrome" for q in qs)   # PS zápas pozná -> jeho trhy sú mierou, neznáme nepridávať
        hit = hit_id = None
        if len(ids) == 1:
            hit_id = ids.pop()
            hit = captures.get(hit_id)
        elif not ids and standalone:
            # Bez PulseScore ID: detail patrí zápasu, ak sedia obe mená (rovnaké strany) aj presný dátum a čas.
            for event_id in by_label.get(_date_label(ev.start), ()):
                if all(similarity(d["home"], ev.home) >= 0.9 and similarity(d["away"], ev.away) >= 0.9
                       for _, d in captures[event_id].values()):
                    hit_id, hit = event_id, captures[event_id]
                    break
        if not hit:
            continue
        rows = {}
        rejected = False
        for _, data in hit.values():
            # Každá sekcia musí sama sedieť s PS kontextom; neprehadzovať tímy.
            # 10. 11.: zápas nájdený podľa ID z PulseScore – mená v pláne bývajú z inej stávkovky (Maledivy/Maldives),
            # preto stačí presný dátum a čas + jedna sediaca strana. Bez ID (samostatný režim) ostáva prísna zhoda oboch.
            sh, sa = similarity(data["home"], ev.home), similarity(data["away"], ev.away)
            if not date_matches(data["date_label"], ev.start) or max(sh, sa) < 0.9 \
                    or (min(sh, sa) < 0.9 and similarity(data["home"], ev.away) >= 0.9):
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
            # Neznámy trh: iba v samostatnom režime a len keď PulseScore zápas Bet365 vôbec nemá (identita overená vyššie).
            if not old:
                # 11. 11. 2026: zápas nájdený podľa ID z PulseScore má overenú identitu (ID + dátum + meno) -> trh, ktorý PS
                # nedodáva (stávka bez remízy, ďalšie čiary gólov…), sa smie doplniť (BET365_CHROME_EXTRA_MARKETS, návrat 0).
                by_id = has_ps and len({route_id(q.link) for q in qs if route_id(q.link)}) == 1
                if not ((standalone and not has_ps) or (by_id and config.BET365_CHROME_EXTRA_MARKETS)):
                    continue
                link = _detail_link(hit_id)
                for outcome, price in row["outcomes"].items():
                    outcomes = ev.markets.setdefault(key, {})
                    outcomes.setdefault(outcome, []).append(_quote(price, link, new_ts))
                counts["chrome"] += 1
                counts["standalone"] += 1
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
                    origin="chrome", slip=None, where=DETAIL_WHERE,
                    link=template.link if route_id(template.link) else _detail_link(hit_id)))
            counts["chrome"] += 1
    _STATS.clear()
    _STATS.update(counts, at=now)


def stats():
    from . import config
    return dict(_STATS, enabled=config.BET365_CHROME_HYBRID, lists=dict(_LIST_STATS))


# ── Overenie tipu pred odoslaním (10. 11. 2026) ───────────────────────────────────────────────────────────────────
# PulseScore máva kurz Bet365 starý (tenis 3.25 vs. skutočných 2.75). Scanner preto pred odoslaním požiada automat
# v Chrome, aby detail zápasu otvoril PREDNOSTNE, a tip pošle len s kurzom, ktorý na stránke naozaj je.
VERIFY_FILE = "bet365_verify.json"


def runner_alive(now=None, max_age=30):
    """Beží automat v Chrome? (hlásenie rozšírenia nie staršie ako max_age a automat aktívny)"""
    from .scraper_status import _read, _dir
    now = time.time() if now is None else now
    try:
        for name in ("extension.json", "cdp.json"):       # rozšírenie alebo samostatný automat (tools/bet365-cdp)
            hb = _read(_dir() / name)
            if bool(hb.get("runner", {}).get("active")) and now - float(hb.get("received_at") or 0) <= max_age:
                return True
        return False
    except Exception:  # noqa: BLE001
        return False


def pending_verify(now=None, max_age=60):
    """Čakajúce žiadosti o overenie: {event_id: {at, home, away, start, markets}}."""
    from .providers import extension as ext
    now = time.time() if now is None else now
    try:
        cur = json.loads((ext.ROOT / VERIFY_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in cur.items() if isinstance(v, dict) and str(k).isdigit()
            and now - float(v.get("at") or 0) <= max_age}


def request_verify(event_id, home, away, start, markets, now=None, sport="soccer", comp=""):
    """Zapíše žiadosť a hneď ju doplní do wanted.json (rozšírenie ho číta každých 5 s, sken ho píše len raz za ~10 s)."""
    from .providers import extension as ext
    from .bet365_crawl import verify_targets
    now = time.time() if now is None else now
    cur = pending_verify(now)
    cur[str(event_id)] = {"at": now, "home": str(home)[:160], "away": str(away)[:160], "start": float(start),
                          "markets": sorted({str(m) for m in markets})[:6],
                          "sport": sport if sport in ("tennis", "volleyball") else "soccer", "comp": str(comp)[:12]}
    ext.ROOT.mkdir(exist_ok=True)
    tmp = ext.ROOT / ".b365verify.tmp"
    tmp.write_text(json.dumps(cur), encoding="utf-8")
    tmp.replace(ext.ROOT / VERIFY_FILE)
    try:
        wanted = json.loads((ext.ROOT / "wanted.json").read_text(encoding="utf-8"))
        if isinstance(wanted.get("bet365"), dict) and wanted["bet365"].get("enabled"):
            wanted["bet365"]["verify"] = verify_targets(cur, now)
            wanted["at"] = max(float(wanted.get("at") or 0), now)
            tmp = ext.ROOT / ".wanted.verify.tmp"
            tmp.write_text(json.dumps(wanted), encoding="utf-8")
            tmp.replace(ext.ROOT / "wanted.json")
    except (OSError, ValueError, TypeError):
        pass


def fresh_capture(event_id, since, now=None):
    """Trhy z detailu zachyteného PO `since`: ({trh: {výsledok: kurz}}, čas, údaje hlavičky) alebo None."""
    from .providers import extension as ext
    now = time.time() if now is None else now
    out, newest, head, gone = {}, 0, None, 0
    for cap in ext._load("bet365", 120):
        if not isinstance(cap, dict) or (tennis_route(cap.get("url")) or (None, route_id(cap.get("url"))))[1] != str(event_id):
            continue
        ts = stamp(cap.get("ts"), now)
        if ts and ts >= since and unavailable_marker(cap.get("data"), cap.get("url")):
            gone = max(gone, ts)
            continue
        data = validate(cap.get("data"), cap.get("url"), now)
        if not data or not ts or ts < since:
            continue
        head = data
        for row in data["markets"]:
            if row["observed_at"] >= since - 120:       # cena sa nemusela zmeniť – rozhoduje čas snímky stránky
                out[row["key"]] = dict(row["outcomes"])
        newest = max(newest, ts)
    if gone and gone >= newest:
        return "unavailable"          # Bet365 zápas neponúka (stránka nie je k dispozícii)
    return (out, newest, head) if head else None
