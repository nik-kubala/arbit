"""Kurzy zachytené Chrome rozšírením (priečinok extension/). Rozšírenie v prehliadači používateľa PASÍVNE
číta odpovede, ktoré si stránka stávkovky sama načítala (fetch/XHR), a posiela ich na /api/ingest.
Nič neobchádza – je to presne to, čo vidí používateľ vo svojom prehliadači.

Panel (web.py) ukladá každú odpoveď do ingest/<kniha>/<kľúč>.json; scanner (ExtensionFeed) ich číta
a premieňa na zápasy. Staré súbory (INGEST_MAX_AGE_MIN) sa ignorujú a mažú.

Podporované (zmapované 7. 11. 2026):
  fortuna  api.ifortuna.sk/offer: structure/.../matches (zápasy), markets/.../overview, markets/.../fixture/{id}/markets
  nike     nike.sk/api-gw/nikeone/v1/boxes/... (sportEvents + markets + bets[selectionGrid])
  doxxbet  doxxbet.sk/offer/GetOfferList*, GetOfferEventDetail (EventChanceTypes + Odds + Labels)
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from ..markets import ah_key, totals_key
from ..models import Event, Quote

log = logging.getLogger(__name__)
ROOT = Path("ingest")
MAX_BYTES = 6_000_000
BOOKS = {"fortuna": "FortunaSK", "nike": "NikeSK", "doxxbet": "DOXXbet"}
URL_RULES = {
    "fortuna": re.compile(r"ifortuna\.sk/offer/(structure/api/v1_0/(sport|tournament)/[^?]*/matches|"
                          r"markets/api/v1_0/(fixtures/markets/overview|fixture/[^/?]+/markets))"),
    "nike": re.compile(r"nike\.sk/api-gw/nikeone/v1/(boxes/|init-data/)"),
    "doxxbet": re.compile(r"doxxbet\.sk/offer/(GetOfferList|GetOfferListByEvents|GetOfferEventDetail|GetTopBetting)"),
}
_SKIP_Q = re.compile(r"([?&](ts|_|nocache|t)=[^&]*)")


def book_of(url: str) -> str | None:
    return next((b for b, rx in URL_RULES.items() if rx.search(url or "")), None)


WS_ROOT = ROOT / "ws"
WS_MAX_DIR = 200_000_000                     # max. 200 MB živých správ na stávkovku (najstaršie sa mažú)
_WS_BOOK = {"nike.sk": "nike", "doxxbet.sk": "doxxbet", "ifortuna.sk": "fortuna"}


def save_ws(item: dict) -> int:
    """Živé správy (WebSocket) – zatiaľ len ukladanie na rozbor: ingest/ws/<kniha>/<RRRRMMDDHH>.jsonl."""
    url = item.get("url") or ""
    book = next((b for h, b in _WS_BOOK.items() if h in url), None)
    frames = (item.get("data") or {}).get("frames")
    if not book or not isinstance(frames, list):
        return 0
    d = WS_ROOT / book
    d.mkdir(parents=True, exist_ok=True)
    path = d / (datetime.now().strftime("%Y%m%d%H") + ".jsonl")
    n = 0
    with path.open("a", encoding="utf-8") as fh:
        for f in frames[:5000]:
            if isinstance(f, dict) and isinstance(f.get("d"), str):
                fh.write(json.dumps({"u": url, "t": f.get("t"), "o": f.get("o"), "d": f["d"][:2_000_000]},
                                    ensure_ascii=False) + "\n")
                n += 1
    files = sorted(d.glob("*.jsonl"))
    while files and sum(x.stat().st_size for x in files) > WS_MAX_DIR:
        files.pop(0).unlink(missing_ok=True)
    return n


def ws_sample(book: str, n: int = 200) -> list[dict]:
    files = sorted((WS_ROOT / book).glob("*.jsonl"))
    out: list[dict] = []
    for f in reversed(files):
        lines = f.read_text(encoding="utf-8").splitlines()
        out = [json.loads(x) for x in lines[-(n - len(out)):]] + out
        if len(out) >= n:
            break
    return out


def save_capture(item: dict) -> bool:
    """Uloží jednu zachytenú odpoveď (volá panel). Vráti True, ak bola relevantná."""
    if item.get("ws"):
        return save_ws(item) > 0
    url, data = item.get("url") or "", item.get("data")
    book = book_of(url)
    if not book or data is None:
        return False
    raw = json.dumps({"ts": time.time(), "url": url, "body": item.get("body"), "data": data}, ensure_ascii=False)
    if len(raw) > MAX_BYTES:
        return False
    key = hashlib.sha1((_SKIP_Q.sub("", url) + json.dumps(item.get("body"), sort_keys=True)).encode()).hexdigest()[:20]
    d = ROOT / book
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / f".{key}.tmp"
    tmp.write_text(raw, encoding="utf-8")
    tmp.replace(d / f"{key}.json")
    return True


def status() -> dict:
    out = {}
    for book in BOOKS:
        files = list((ROOT / book).glob("*.json"))
        newest = max((f.stat().st_mtime for f in files), default=0)
        ws = list((WS_ROOT / book).glob("*.jsonl"))
        out[book] = {"files": len(files), "last": newest, "ws_bytes": sum(f.stat().st_size for f in ws),
                     "ws_last": max((f.stat().st_mtime for f in ws), default=0)}
    return out


_PARSED: dict[str, tuple[float, dict]] = {}     # súbor -> (mtime, obsah) – nečítať znova nezmenené súbory


def _load(book: str, max_age: float) -> list[dict]:
    out, now = [], time.time()
    for f in sorted((ROOT / book).glob("*.json"), key=lambda p: p.stat().st_mtime):
        mt = f.stat().st_mtime
        age = now - mt
        if age > max_age * 3:
            f.unlink(missing_ok=True)          # upratovanie
            _PARSED.pop(str(f), None)
            continue
        if age > max_age:
            continue
        hit = _PARSED.get(str(f))
        if hit and hit[0] == mt:
            out.append(hit[1])
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        _PARSED[str(f)] = (mt, data)
        out.append(data)
    return out


def _signature(book: str, max_age: float) -> tuple:
    now = time.time()
    return tuple(sorted((f.name, f.stat().st_mtime) for f in (ROOT / book).glob("*.json")
                        if now - f.stat().st_mtime <= max_age))


class ExtensionFeed:
    """Zdroj pre scanner: zápasy jednej stávkovky zo zachytených odpovedí."""

    def __init__(self, book: str, max_age_min: float = 10, max_hours: float = 0):
        self.book, self.max_age, self.max_hours = book, max_age_min * 60, max_hours
        self.name = BOOKS[book] + " (rozšírenie)"
        self.group = f"ext-{book}"

    _sig = None
    _events: list = []

    def fetch(self) -> list[Event]:
        # nič nové od rozšírenia -> vrátiť TEN ISTÝ zoznam (scanner potom nespúšťa zbytočný sken)
        sig = _signature(self.book, self.max_age)
        if sig == self._sig:
            return self._events
        caps = _load(self.book, self.max_age)
        parse = {"fortuna": parse_fortuna, "nike": parse_nike, "doxxbet": parse_doxx}[self.book]
        try:
            events = parse(caps)
        except Exception:  # noqa: BLE001 – zmena formátu na stránke nesmie zhodiť scanner
            log.exception("Rozšírenie %s: chyba pri čítaní dát", self.book)
            return []
        now = datetime.now(timezone.utc)
        lim = now + timedelta(hours=self.max_hours) if self.max_hours else None
        events = [e for e in events if e.start > now and (lim is None or e.start <= lim)]
        log.info("%s: %d zápasov z %d zachytených odpovedí", self.name, len(events), len(caps))
        self._sig, self._events = sig, events
        return events


def _add(ev: Event, key: str, prices: dict, book: str, link: str | None, upd: float, need: set) -> None:
    prices = {k: v for k, v in prices.items() if k and v}
    if set(prices) != need or key in ev.markets:
        return
    for o, p in prices.items():
        try:
            ev.add_quote(key, o, Quote(book, float(p), link, upd))
        except (TypeError, ValueError):
            pass


# ---------------------------------------------------------------------- Fortuna

def parse_fortuna(caps: list[dict]) -> list[Event]:
    from .fortuna import SPORTS, Fortuna
    fixtures: dict[str, dict] = {}
    overview: dict[str, tuple[float, list]] = {}
    detail: dict[str, tuple[float, list]] = {}
    for c in caps:
        url, data, ts = c["url"], c["data"], c["ts"]
        if "/matches" in url and isinstance(data, dict):
            tours = {t.get("id"): t.get("name") for t in data.get("tournaments", [])}
            if isinstance(data.get("tournament"), dict):
                tours[data["tournament"].get("id")] = data["tournament"].get("name")
            for f in data.get("fixtures", []):
                if f.get("kind") == "PREMATCH" and f.get("sportId") in SPORTS and f.get("startDatetime"):
                    f.setdefault("tournamentName", tours.get(f.get("tournamentId"), ""))
                    fixtures[f["id"]] = f
        elif "markets/overview" in url and isinstance(data, dict):
            for fid, ms in data.items():
                if fid not in overview or overview[fid][0] < ts:
                    overview[fid] = (ts, ms)
        elif "/fixture/" in url and isinstance(data, list):
            m = re.search(r"/fixture/([^/?]+)/markets", url)
            if m:
                detail[m.group(1)] = (ts, data)
    events = []
    for fid, f in fixtures.items():
        ms, ts = None, 0
        if fid in detail:
            ts, ms = detail[fid]
        if fid in overview and (ms is None or overview[fid][0] > ts + 120):
            ts, ms = overview[fid]
        if not ms:
            continue
        f["_sport"] = SPORTS[f["sportId"]]
        f["_start"] = datetime.fromtimestamp(f["startDatetime"] / 1000, tz=timezone.utc)
        ev = Fortuna._parse(f, ms)
        if ev:
            for outs in ev.markets.values():
                for qs in outs.values():
                    for q in qs:
                        q.updated = ts
            events.append(ev)
    return events


# ---------------------------------------------------------------------- Niké

NIKE_SPORTS = {"1": "soccer"}


def parse_nike(caps: list[dict]) -> list[Event]:
    sevents: dict[str, dict] = {}
    markets: dict[str, str] = {}
    bets: dict[str, tuple[float, dict]] = {}
    for c in caps:
        d, ts = c["data"], c["ts"]
        if not isinstance(d, dict):
            continue
        for e in d.get("sportEvents") or []:
            sevents[str(e.get("sportEventId"))] = e
        for m in d.get("markets") or []:
            markets[str(m.get("marketId"))] = (m.get("name") or "").strip()
        for b in d.get("bets") or []:
            bid = str(b.get("betId"))
            if bid not in bets or bets[bid][0] <= ts:
                bets[bid] = (ts, b)
    evs: dict[str, Event] = {}
    for ts, b in sorted(bets.values(), key=lambda x: -x[0]):    # najnovšie kurzy majú prednosť
        se = sevents.get(str(b.get("sportEventId")))
        if not se or se.get("isLive") or NIKE_SPORTS.get(str(se.get("sportId"))) is None:
            continue
        parts = se.get("participants") or []
        if len(parts) != 2 or not se.get("expiration"):
            continue
        home, away = parts
        eid = str(se["sportEventId"])
        ev = evs.get(eid)
        if ev is None:
            try:
                start = datetime.fromisoformat(se["expiration"]).astimezone(timezone.utc)
            except ValueError:
                continue
            ev = evs[eid] = Event(id=f"nike:{eid}", sport="soccer", league=se.get("tournamentName") or "",
                                  home=home, away=away, start=start)
        cells = [x for row in b.get("selectionGrid") or [] for x in row
                 if x.get("type") == "selection" and x.get("enabled", True) and not x.get("locked")]
        sel = {(x.get("name") or "").strip(): x.get("odds") for x in cells}
        mname = markets.get(str(b.get("marketId")), b.get("header") or "")
        link = "https://www.nike.sk/tipovanie/futbal"
        if mname == "Zápas":
            _add(ev, "h2h", {"home": sel.get(home), "draw": sel.get("remíza"), "away": sel.get(away)},
                 "NikeSK", link, ts, {"home", "draw", "away"})
            _add(ev, "dc", {"1X": sel.get("1X"), "X2": sel.get("X2"), "12": sel.get("12")},
                 "NikeSK", link, ts, {"1X", "X2", "12"})
        elif mname in ("Počet gólov v zápase", "Počet gólov 1.polčas"):
            over = {k: v for k, v in sel.items() if k.lower().startswith("viac ako")}
            under = {k: v for k, v in sel.items() if k.lower().startswith("menej ako")}
            if len(over) == 1 and len(under) == 1:
                key = totals_key(_num(next(iter(over))))
                if key and _num(next(iter(over))) == _num(next(iter(under))):
                    if mname != "Počet gólov v zápase":
                        key = "1h_" + key
                    _add(ev, key, {"over": next(iter(over.values())), "under": next(iter(under.values()))},
                         "NikeSK", link, ts, {"over", "under"})
        elif mname == "Handicap" and len(sel) == 2:
            hl = next((_num(k) for k in sel if k.startswith(home + " ")), None)
            al = next((_num(k) for k in sel if k.startswith(away + " ")), None)
            if hl is not None and al is not None and abs(hl + al) < 1e-9:
                key = ah_key(hl)
                if key:
                    _add(ev, key, {"home": next(v for k, v in sel.items() if k.startswith(home + " ")),
                                   "away": next(v for k, v in sel.items() if k.startswith(away + " "))},
                         "NikeSK", link, ts, {"home", "away"})
        elif mname == "Obaja dajú gól":
            _add(ev, "btts", {"yes": sel.get("áno"), "no": sel.get("nie")}, "NikeSK", link, ts, {"yes", "no"})
    return [e for e in evs.values() if e.markets]


def _num(text: str) -> float | None:
    m = re.search(r"([+-]?\d+(?:[.,]\d+)?)\s*$", (text or "").strip())
    return float(m.group(1).replace(",", ".")) if m else None


# ---------------------------------------------------------------------- DOXXbet

DOXX_SPORTS = {1: "soccer", 4: "icehockey", 5: "tennis", 23: "volleyball"}
_BA = ZoneInfo("Europe/Bratislava")


def parse_doxx(caps: list[dict]) -> list[Event]:
    evs: dict[int, Event] = {}
    for c in sorted(caps, key=lambda x: x["ts"]):
        d, ts = c["data"], c["ts"]
        if not isinstance(d, dict):
            continue
        odds = d.get("Odds") or {}
        for ct in d.get("EventChanceTypes") or []:
            sport = DOXX_SPORTS.get(ct.get("BetradarSportID"))
            if not sport or ct.get("LiveBetting") == "Y" or ct.get("EventChanceTypeStatus") != "active":
                continue
            name = ct.get("EventName") or ""
            if " vs. " not in name:
                continue
            home, away = name.split(" vs. ", 1)
            try:
                start = datetime.fromisoformat(ct["EventDate"][:19]).replace(tzinfo=_BA).astimezone(timezone.utc)
            except (KeyError, ValueError):
                continue
            ev = evs.get(ct["EventID"])
            if ev is None:
                ev = evs[ct["EventID"]] = Event(id=f"doxx:{ct['EventID']}", sport=sport, league="",
                                                home=home.strip(), away=away.strip(), start=start)
            tips = {o.get("TipType"): o.get("OddsRate") for k, o in odds.items()
                    if o.get("EventChanceTypeID") == ct.get("EventChanceTypeID") and o.get("Status") == "active"}
            link = "https://www.doxxbet.sk/sk/sportove-tipovanie-online"
            if ct.get("ChanceTypeName") == "Výsledok":
                if sport == "soccer":
                    ev.markets.pop("h2h", None), ev.markets.pop("dc", None)   # novšie kurzy prepíšu staršie
                    _add(ev, "h2h", {"home": tips.get("1"), "draw": tips.get("X"), "away": tips.get("2")},
                         "DOXXbet", link, ts, {"home", "draw", "away"})
                    _add(ev, "dc", {"1X": tips.get("1X"), "X2": tips.get("X2"), "12": tips.get("12")},
                         "DOXXbet", link, ts, {"1X", "X2", "12"})
                elif sport == "icehockey":
                    ev.markets.pop("h2h_regtime", None)
                    _add(ev, "h2h_regtime", {"home": tips.get("1"), "draw": tips.get("X"), "away": tips.get("2")},
                         "DOXXbet", link, ts, {"home", "draw", "away"})
                else:
                    ev.markets.pop("h2h", None)
                    _add(ev, "h2h", {"home": tips.get("1"), "away": tips.get("2")}, "DOXXbet", link, ts,
                         {"home", "away"})
    return [e for e in evs.values() if e.markets]
