"""Kurzy zachytené Chrome rozšírením (priečinok extension/). Rozšírenie v prehliadači používateľa PASÍVNE
číta odpovede, ktoré si stránka stávkovky sama načítala (fetch/XHR), a posiela ich na /api/ingest.
Nič neposiela stávkovke – je to presne to, čo vidí používateľ vo svojom prehliadači.

Odpovede v ingest/<kniha>/<kľúč>.json ukladal starý webový panel (odstránený, nové už nepribúdajú);
scanner (ExtensionFeed) ich číta a premieňa na zápasy. Staré súbory (INGEST_MAX_AGE_MIN) sa ignorujú a mažú.

Podporované (zmapované 7. 11. 2026):
  fortuna  api.ifortuna.sk/offer: structure/.../matches (zápasy), markets/.../overview, markets/.../fixture/{id}/markets
  nike     nike.sk/api-gw/nikeone/v1/boxes/... (sportEvents + markets + bets[selectionGrid])
  doxxbet  doxxbet.sk/offer/GetOfferList*, GetOfferEventDetail (EventChanceTypes + Odds + Labels)
"""
from __future__ import annotations

import hashlib
import math
import json
import logging
import re
from urllib.parse import unquote
import time
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import error_category
from ..markets import ah_key, points_key, totals_key
from ..models import Event, Quote

log = logging.getLogger(__name__)
ROOT = Path("ingest")
MAX_BYTES = 6_000_000
_SAVE_LOCK = threading.RLock()
_LATEST_CAPTURE = {}   # iba časy; nečítať celé uložené JSON pri každom opakovanom uploade
BOOKS = {"fortuna": "FortunaSK", "nike": "NikeSK", "doxxbet": "DOXXbet", "tipsport": "TipsportSK", "bet365": "Bet365",
         "tipos": "Tipos", "synottip": "Synottip", "stake": "Stake"}
URL_RULES = {
    "fortuna": re.compile(r"ifortuna\.sk/offer/(structure/api/v1_0/(sport|tournament)/[^?]*/matches|"
                          r"markets/api/v1_0/(fixtures/markets/overview|fixture/[^/?]+/markets))"),
    "nike": re.compile(r"nike\.sk/api-gw/nikeone/v1/(boxes/|init-data/)"),
    "doxxbet": re.compile(r"doxxbet\.sk/offer/(GetOfferList|GetOfferListByEvents|GetOfferEventDetail|GetTopBetting)"),
    # v3/matches = detail zápasu (overenie tipu, hľadané zápasy); v2/offer = zoznam športu (11. 11. 2026, samostatný zberač)
    "tipsport": re.compile(r"tipsport\.sk/rest/offer/(v3/matches/\d+|v2/offer\b)"),
    # 11. 11. 2026: Tipos – zoznam športu a detail zápasu (odpoveď je protobuf, rozbalí ju providers/tipos.py)
    "tipos": re.compile(r"tipkurz\.etipos\.sk/WebServices/Api/SportsBettingService\.svc/(GetWebStandardEvents|GetWebStandardEventExt)(\?|$)"),
    # 12. 11. 2026: Synottip – rovnaký systém ponuky ako Tipos (rovnaké odpovede, rozbaľuje ich ten istý kód)
    "synottip": re.compile(r"sport\.synottip\.sk/WebServices/Api/SportsBettingService\.svc/(GetWebStandardEvents|GetWebStandardEventExt)(\?|$)"),
    # 13. 11. 2026: Stake – GraphQL zo samostatného zberača (odpoveď je už skrátený JSON, kontroluje ho providers/stake.py)
    "stake": re.compile(r"stake\.com/_api/v1/graphql(\?|$)"),
}
_SKIP_Q = re.compile(r"([?&](ts|_|nocache|t)=[^&]*)")


def book_of(url: str) -> str | None:
    from ..bet365_chrome import list_id, route_id, tennis_route
    if route_id(url) or list_id(url) or tennis_route(url):     # tenisový detail (overenie tipu) – predtým sa zahadzoval
        return "bet365"
    return next((b for b, rx in URL_RULES.items() if rx.search(url or "")), None)


WS_ROOT = ROOT / "ws"
WS_MAX_DIR = 200_000_000                     # max. 200 MB živých správ na stávkovku (najstaršie sa mažú)
_WS_BOOK = {"nike.sk": "nike", "doxxbet.sk": "doxxbet", "ifortuna.sk": "fortuna", "tipsport.sk": "tipsport", "etipos.sk": "tipos", "synottip.sk": "synottip", "stake.com": "stake"}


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
    while files and sum((st.st_size if (st := _stat(x)) else 0) for x in files) > WS_MAX_DIR:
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


_NIKE_KEEP = {"Zápas", "1. polčas", "1.set", "Stávka bez remízy", "Počet gólov dom.", "Počet gólov hos.", "Počet gólov v zápase", "Počet gólov 1.polčas", "Handicap", "Obaja dajú gól", "Víťaz zápasu",
              "Víťaz zápasu do rozhodnutia", "Počet gólov do rozhodnutia", "Počet setov", "Handicap sety", "Počet bodov"}
_FORTUNA_KEEP = ("Výsledok zápasu", "Výsledok zápasu - dvojtip", "Počet gólov", "Počet gólov v 1. polčase",
                 "Handicap", "Víťaz zápasu", "Víťaz zápasu (vrátane predĺženia)", "Každý z tímov dá gól",
                 "Počet setov", "Výsledok 1. polčasu", "Víťaz 1. setu", "Počet bodov v zápase")
# 11. 11. 2026: ďalšie futbalové trhy z detailu, ktorý sa už aj tak sťahuje (žiadne nové požiadavky na stávkovky):
# výsledok 1. polčasu (1h_h2h), stávka bez remízy (dnb), góly domácich / hostí (home_/away_totals_).
_TIPSPORT_KEEP = ("Výsledok zápasu", "Víťaz zápasu", "Počet gólov v zápase", "Počet gólov v 1. polčase", "Handicap v zápase",
                  "Každý tím dá v zápase", "Výsledok zápasu bez remízy", "Výsledok 1. polčasu", "Počet gólov tímu v zápase",
                  "Víťaz 1. setu")
_DOXX_DETAIL = ("uf:16", "uf:18", "uf:29", "uf:68", "uf:11", "uf:60", "uf:19", "uf:20",
                "uf:202", "uf:238")      # volejbal: výsledok setu (číta sa len 1. set), počet bodov v zápase


def _fortuna_keep(m) -> bool:
    name = (m.get("marketTypeName") or m.get("name") or "").strip()
    # „<tím> počet gólov“ (góly jedného tímu za celý zápas); polčasové „1. polčas: <tím> počet gólov“ nie
    return name.startswith(_FORTUNA_KEEP) or (name.endswith(" počet gólov") and "polčas" not in name)


def _trim_tipsport_list(data: dict) -> dict:
    """Zoznam športu z tipsport.sk: len prvá záložka (Zápas) a polia, ktoré scanner číta."""
    out = []
    for ss in data.get("offerSuperSports") or []:
        if not isinstance(ss, dict):
            continue
        cas = []
        for ca in ((ss.get("tabs") or [{}])[0] or {}).get("offerCompetitionAnnuals") or []:
            ms = []
            for m in ca.get("matches") or []:
                rows = m.get("oppRows") or []
                opps = [{k: o.get(k) for k in ("label", "odd", "bettingEnabled")} if isinstance(o, dict) else None
                        for o in ((rows[0] or {}).get("oppsTab") or [])] if rows else []
                ms.append({"id": m.get("id"), "url": m.get("url"), "dateClosed": m.get("dateClosed"), "inLive": m.get("inLive"),
                           "participantHome": m.get("participantHome"), "participantVisiting": m.get("participantVisiting"),
                           "oppRows": [{"oppsTab": opps}]})
            cas.append({"name": ca.get("name"), "oppHeaders": ca.get("oppHeaders"), "matches": ms})
        out.append({"id": ss.get("id"), "name": ss.get("name"), "matchesTotalCount": ss.get("matchesTotalCount"),
                    "tabs": [{"offerCompetitionAnnuals": cas}]})
    return {"offerSuperSports": out}


def _trim(url: str, data):
    """Detail zápasu má stovky trhov (hráči, rohy…) – uložiť len tie, ktoré porovnávame (menej CPU na serveri)."""
    try:
        if "nikeone/v1/boxes/extended" in url and isinstance(data, dict):
            keep = {str(m.get("marketId")) for m in data.get("markets") or [] if (m.get("name") or "").strip() in _NIKE_KEEP}
            return {"sportEvents": data.get("sportEvents"),
                    "markets": [m for m in data.get("markets") or [] if str(m.get("marketId")) in keep],
                    "bets": [b for b in data.get("bets") or [] if str(b.get("marketId")) in keep]}
        if "tipsport.sk/rest/offer/v2/offer" in url and isinstance(data, dict):
            return _trim_tipsport_list(data)
        if "tipsport.sk/rest/offer/v3/matches/" in url and isinstance(data, dict) and isinstance(data.get("match"), dict):
            m = data["match"]
            return {"match": {"id": m.get("id"), "nameFull": m.get("nameFull"), "dateClosed": m.get("dateClosed"),
                              "eventTables": [t for t in m.get("eventTables") or []
                                              if (t.get("name") or "").strip() in _TIPSPORT_KEEP]}}
        if "nikeone/v1/boxes/search" in url and isinstance(data, dict):
            keep = {str(m.get("marketId")) for m in data.get("markets") or [] if (m.get("name") or "").strip() in _NIKE_KEEP}
            return {"sportEvents": data.get("sportEvents"), "hasMoreBets": data.get("hasMoreBets"),
                    "markets": [m for m in data.get("markets") or [] if str(m.get("marketId")) in keep],
                    "bets": [b for b in data.get("bets") or [] if str(b.get("marketId")) in keep]}
        if "GetOfferList" in url and isinstance(data, dict) and not isinstance(data.get("Event"), dict):
            cts = data.get("EventChanceTypes") or []
            cts = list(cts.values()) if isinstance(cts, dict) else cts
            keep = [c for c in cts if c.get("BetradarSportID") in DOXX_SPORTS and c.get("ChanceTypeName") == "Výsledok"]
            ids = {c.get("EventChanceTypeID") for c in keep}
            odds = data.get("Odds") or {}
            odds = odds.values() if isinstance(odds, dict) else odds
            return {"EventChanceTypes": keep,
                    "Odds": [o for o in odds if isinstance(o, dict) and o.get("EventChanceTypeID") in ids]}
        if "GetOfferEventDetail" in url and isinstance(data, dict) and isinstance(data.get("Event"), dict):
            cts = data.get("EventChanceTypes") or {}
            cts = cts if isinstance(cts, dict) else {str(i): c for i, c in enumerate(cts)}
            keep = {k: c for k, c in cts.items()
                    if c.get("ChanceTypeName") == "Výsledok" or c.get("ChanceTypeID") in _DOXX_DETAIL}
            ids = {c.get("EventChanceTypeID") for c in keep.values()}
            odds = data.get("Odds") or []
            odds = list(odds.values()) if isinstance(odds, dict) else odds
            return {"Event": {"EventID": data["Event"].get("EventID")}, "EventChanceTypes": keep,
                    "Odds": [o for o in odds if isinstance(o, dict) and o.get("EventChanceTypeID") in ids]}
        if re.search(r"markets/api/v1_0/fixture/[^/?]+/markets", url) and isinstance(data, list):
            return [m for m in data if isinstance(m, dict) and _fortuna_keep(m)]
    except Exception:  # noqa: BLE001
        return data
    return data


def save_capture(item: dict) -> bool:
    """Uloží jednu zachytenú odpoveď (volá panel). Vráti True, ak bola relevantná."""
    if item.get("ws"):
        return save_ws(item) > 0
    url, data = item.get("url") or "", item.get("data")
    if url.endswith("/__surebet_blocked"):          # rozšírenie hlási 403/429 – stávkovka blokuje
        book = next((b for h, b in _WS_BOOK.items() if h in url), None)
        if book:
            ROOT.mkdir(exist_ok=True)
            f = ROOT / "blocked.json"
            try:
                cur = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
            except ValueError:
                cur = {}
            cur[book] = {"at": time.time(), "status": (data or {}).get("status")}
            f.write_text(json.dumps(cur), encoding="utf-8")
            log.warning("Rozšírenie: %s blokuje (HTTP %s) – zber na 30 min zastavený", book, (data or {}).get("status"))
        return True
    if url.endswith("/__surebet_state"):            # 10. 11.: stav zberača v karte (diagnostika: prečo nezbiera)
        book = next((b for h, b in _WS_BOOK.items() if h in url), None)
        if book and isinstance(data, dict):
            ROOT.mkdir(exist_ok=True)
            f = ROOT / "collector_state.json"
            try:
                cur = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
            except ValueError:
                cur = {}
            rows = [r for r in cur.get(book, []) if isinstance(r, dict) and time.time() - r.get("at", 0) < 120
                    and r.get("tab") != str(data.get("tab"))[:20]]
            keep = {k: v for k, v in data.items() if isinstance(v, (int, float, bool)) or (isinstance(v, str) and len(v) <= 80)}
            # 27. 11. 2026: počty podľa kódu (`codes`) sú malý slovník; bez neho starý panel stratí práve to,
            # prečo sa zber zastavil (25. 11.: 342 chýb a neznámy kód). Iný slovník sa neukladá.
            codes = data.get("codes")
            if isinstance(codes, dict):
                bounded = {k[:20]: v for k, v in list(codes.items())[:8]
                           if isinstance(k, str) and 0 < len(k) <= 20
                           and type(v) is int and 0 <= v <= 10 ** 9}
                if bounded:
                    keep["codes"] = bounded
            rows.append(dict(keep, at=time.time(), tab=str(data.get("tab"))[:20]))
            cur[book] = rows[-6:]
            f.write_text(json.dumps(cur), encoding="utf-8")
        return True
    book = book_of(url)
    if not book or data is None:
        return False
    received_at = time.time()
    try:
        captured_at = float(item.get("captured_at", received_at))
    except (TypeError, ValueError):
        return False
    if not math.isfinite(captured_at) or captured_at <= 0 or captured_at > received_at + 60 \
            or received_at - captured_at > 600:
        return False
    captured_at = min(captured_at, received_at)  # malé rozdiely hodín nesmú tvoriť kurzy z budúcnosti
    if book == "bet365":
        from ..bet365_chrome import list_fragment, list_market, list_parts, validate, validate_list
        from urllib.parse import urlsplit, urlunsplit
        listed = list_parts(url)
        from ..bet365_chrome import unavailable_marker
        gone = None if listed else unavailable_marker(data, url)
        data = gone or (validate_list(data, url, received_at) if listed else validate(data, url, received_at))
        if data is None or (listed and not data["rows"]):
            return False
        parts = urlsplit(url)
        # zoznam: jedna kanonická adresa (stránka ju píše s ^ aj %5E, niekedy s I1) = jeden súbor na zoznam
        url = urlunsplit((parts.scheme, parts.netloc, parts.path, "", list_fragment(*listed, list_market(url)) if listed else parts.fragment))
        item = dict(item, body=None)  # nikdy neukladať ľubovoľné telo/údaje účtu
    if book in ("tipos", "synottip"):
        from . import tipos
        data = tipos.compact(url, data)               # protobuf -> malý JSON; nečitateľná odpoveď sa neuloží
        if data is None:
            return False
        item = dict(item, body=tipos.safe_body(item.get("body")))     # len šport / číslo zápasu, nikdy celé telo požiadavky
    if book == "stake":
        from . import stake
        data = stake.compact(url, data)               # len známy tvar a známe trhy; cudzie dáta sa neukladajú
        if data is None:
            return False
        item = dict(item, body=stake.safe_body(item.get("body")))
    data = _trim(url, data)
    raw = json.dumps({"ts": captured_at, "received_at": received_at,
                      "url": url, "body": item.get("body"), "data": data}, ensure_ascii=False)
    if len(raw) > MAX_BYTES:
        return False
    key = hashlib.sha1((_SKIP_Q.sub("", url) + json.dumps(item.get("body"), sort_keys=True)).encode()).hexdigest()[:20]
    d = ROOT / book
    d.mkdir(parents=True, exist_ok=True)
    def write_newer(path):
        name = str(path)
        previous = _LATEST_CAPTURE.get(name)
        if previous is None:
            try:
                previous = float(json.loads(path.read_text(encoding="utf-8")).get("ts", 0))
            except (OSError, ValueError, TypeError, AttributeError):
                previous = 0
        if not math.isfinite(previous) or previous > received_at + 60:
            previous = 0
        if previous > captured_at:
            return False
        tmp = path.with_suffix(".tmp")
        tmp.write_text(raw, encoding="utf-8")
        tmp.replace(path)
        _LATEST_CAPTURE[name] = captured_at
        if len(_LATEST_CAPTURE) > 5000:
            _LATEST_CAPTURE.pop(next(iter(_LATEST_CAPTURE)))
        return True
    # Zápis môže bežať z viacerých vlákien. Kontrola poradia a oba atómové zápisy patria do jedného zámku.
    with _SAVE_LOCK:
        saved = write_newer(d / f"{key}.json")
        if book == "tipsport":
            m = re.search(r"/matches/(\d+)", url)
            if m:
                saved = write_newer(d / f"m{m.group(1)}.json") or saved
    return saved


def _stat(f: Path):
    """stat() súboru, ktorý medzitým mohol zmiznúť (upratovanie v inom vlákne) -> None namiesto FileNotFoundError.
    11. 11. 2026: „Upozornenia zberačov zlyhali“ – súbor zmazaný medzi glob() a stat()."""
    try:
        return f.stat()
    except OSError:
        return None


def _mtime(f: Path) -> float:
    st = _stat(f)
    return st.st_mtime if st else 0.0


def status() -> dict:
    out = {}
    for book in BOOKS:
        files = list((ROOT / book).glob("*.json"))
        newest = max((_mtime(f) for f in files), default=0)
        ws = [(f, _stat(f)) for f in (WS_ROOT / book).glob("*.jsonl")]
        ws = [(f, st) for f, st in ws if st]
        out[book] = {"files": len(files), "last": newest, "ws_bytes": sum(st.st_size for _f, st in ws),
                     "ws_last": max((st.st_mtime for _f, st in ws), default=0)}
    try:
        blocked = json.loads((ROOT / "blocked.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        blocked = {}
    for book, b in blocked.items():
        if book in out and time.time() - b.get("at", 0) < 1800:
            out[book]["blocked"] = b
    return out


try:
    import orjson as _oj

    def _loads(b: bytes):
        return _oj.loads(b)
except ImportError:  # pragma: no cover
    def _loads(b: bytes):
        return json.loads(b.decode("utf-8"))

_PARSED: dict[str, tuple[float, dict]] = {}     # súbor -> (mtime, obsah) – nečítať znova nezmenené súbory


def _load(book: str, max_age: float) -> list[dict]:
    out, now = [], time.time()
    for f in sorted((ROOT / book).glob("*.json"), key=_mtime):
        mt = _mtime(f)
        if not mt:
            continue                           # súbor medzitým zmizol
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
            data = _loads(f.read_bytes())
        except (OSError, ValueError):
            continue
        _PARSED[str(f)] = (mt, data)
        out.append(data)
    return out


def _signature(book: str, max_age: float) -> tuple:
    now = time.time()
    rows = ((f.name, _mtime(f)) for f in (ROOT / book).glob("*.json"))
    return tuple(sorted((n, mt) for n, mt in rows if mt and now - mt <= max_age))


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
        parse = {"fortuna": parse_fortuna, "nike": parse_nike, "doxxbet": parse_doxx, "tipsport": parse_tipsport,
                 "tipos": parse_tipos, "synottip": parse_synottip, "stake": parse_stake}[self.book]
        try:
            events = parse(caps)
        except Exception as exc:  # noqa: BLE001 – zmena formátu na stránke nesmie zhodiť scanner
            book = BOOKS[self.book] if type(self.book) is str and self.book in BOOKS else "neznáme"
            log.error("Rozšírenie %s: chyba pri čítaní dát (%s)", book, error_category(exc))
            return []
        if self.book == "doxxbet":     # hybrid vyberá zdroj podľa pôvodu kurzu (PulseScore / Chrome), ako pri Fortune
            for e in events:
                for outs in e.markets.values():
                    for qs in outs.values():
                        for q in qs:
                            q.origin = "chrome"
        now = datetime.now(timezone.utc)
        lim = now + timedelta(hours=self.max_hours) if self.max_hours else None
        events = [e for e in events if e.start > now and (lim is None or e.start <= lim)]
        log.info("%s: %d zápasov z %d zachytených odpovedí", self.name, len(events), len(caps))
        self._sig, self._events = sig, events
        return events


def _add(ev: Event, key: str, prices: dict, book: str, link: str | None, upd: float, need: set,
         ref: str | None = None) -> None:
    prices = {k: v for k, v in prices.items() if k and v}
    if set(prices) != need or key in ev.markets:
        return
    for o, p in prices.items():
        try:
            ev.add_quote(key, o, Quote(book, float(p), link, upd, None, ref))
        except (TypeError, ValueError):
            pass


# ---------------------------------------------------------------------- Tipos

def parse_tipos(caps: list[dict]) -> list[Event]:
    from . import tipos
    return tipos.parse(caps)


def parse_synottip(caps: list[dict]) -> list[Event]:
    from . import tipos
    return tipos.parse(caps, "Synottip", "https://sport.synottip.sk/zapas/{}", "synottip")


def parse_stake(caps: list[dict]) -> list[Event]:
    from . import stake
    return stake.parse(caps)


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
                # 9. 11. CHYBA: ID v adrese je zakódované ("ufo%3Amtch%3A…"), zápasy majú "ufo:mtch:…" -> detail
                # sa nikdy nespároval (góly/handicap z Fortuny takmer chýbali)
                fid = unquote(m.group(1))
                if fid not in detail or detail[fid][0] <= ts:
                    detail[fid] = (ts, data)
    events = []
    for fid, f in fixtures.items():
        # detail (všetky trhy) + prehľad (hlavné trhy, sťahuje sa častejšie): pri rovnakom trhu má prednosť novší zdroj,
        # každý kurz nesie čas svojho zdroja
        parts = sorted([x for x in (detail.get(fid), overview.get(fid)) if x and x[1]], key=lambda x: -x[0])
        if not parts:
            continue
        f["_sport"] = SPORTS[f["sportId"]]
        f["_start"] = datetime.fromtimestamp(f["startDatetime"] / 1000, tz=timezone.utc)
        ev = None
        seen_market_ids = set()
        for ts, ms in parts:
            # Novšia verzia rovnakého trhu je autoritatívna aj vtedy, keď má uzamknuté výbery.
            # Inak by parser bez kurzov preskočil novú verziu a vrátil starý otvorený detail.
            unique = [m for m in ms if not m.get("id") or m["id"] not in seen_market_ids]
            seen_market_ids.update(m["id"] for m in ms if m.get("id"))
            part = Fortuna._parse(f, unique)
            if not part:
                continue
            for outs in part.markets.values():
                for qs in outs.values():
                    for q in qs:
                        q.updated, q.ref = ts, fid
                        q.origin = "chrome"
            if ev is None:
                ev = part
            else:
                for key, outs in part.markets.items():
                    ev.markets.setdefault(key, outs)
        if ev:
            events.append(ev)
    return events


# ---------------------------------------------------------------------- Niké

NIKE_SPORTS = {"1": "soccer", "7": "tennis", "13": "volleyball", "3": "icehockey"}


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
            ev = evs[eid] = Event(id=f"nike:{eid}", sport=NIKE_SPORTS[str(se.get("sportId"))],
                                  league=se.get("tournamentName") or "",
                                  home=home, away=away, start=start)
        cells = [x for row in b.get("selectionGrid") or [] for x in row
                 if x.get("type") == "selection" and x.get("enabled", True) and not x.get("locked")]
        sel = {(x.get("name") or "").strip(): x.get("odds") for x in cells}
        mname = markets.get(str(b.get("marketId")), b.get("header") or "")
        link = "https://www.nike.sk/tipovanie/" + {"tennis": "tenis", "volleyball": "volejbal",
                                                   "icehockey": "hokej"}.get(ev.sport, "futbal")

        def ou(prefix):
            over = {k: v for k, v in sel.items() if k.lower().startswith("viac ako")}
            under = {k: v for k, v in sel.items() if k.lower().startswith("menej ako")}
            if len(over) == 1 and len(under) == 1 and _num(next(iter(over))) == _num(next(iter(under))):
                key = totals_key(_num(next(iter(over))))
                if key:
                    _add(ev, prefix + key, {"over": next(iter(over.values())), "under": next(iter(under.values()))},
                         "NikeSK", link, ts, {"over", "under"}, eid)

        def hcp(prefix):
            hk = next((k for k in sel if k.startswith(home + " ")), None)
            ak = next((k for k in sel if k.startswith(away + " ")), None)
            hl, al = _num(hk), _num(ak)
            if hk and ak and hl is not None and al is not None and abs(hl + al) < 1e-9 and ah_key(hl):
                _add(ev, prefix + ah_key(hl), {"home": sel[hk], "away": sel[ak]}, "NikeSK", link, ts, {"home", "away"}, eid)

        if ev.sport in ("tennis", "volleyball"):     # tenis, volejbal: víťaz (bez remízy); volejbal aj sety
            if mname == "1.set":             # tenis aj volejbal
                # trh „1.set“ môže mať viac stávok; berie sa len víťaz setu: presne dva výbery s menami hráčov
                if len(sel) == 2 and home in sel and away in sel and not re.search(r"gem|handic|presn", (b.get("header") or "").lower()):
                    _add(ev, "set1_h2h", {"home": sel.get(home), "away": sel.get(away)}, "NikeSK", link, ts, {"home", "away"}, eid)
            elif mname == "Víťaz zápasu" and len(sel) == 2:
                _add(ev, "h2h", {"home": sel.get(home), "away": sel.get(away)}, "NikeSK", link, ts, {"home", "away"}, eid)
            elif ev.sport == "volleyball" and mname == "Počet setov":
                ou("sets_")
            elif ev.sport == "volleyball" and mname == "Počet bodov":      # body v celom zápase (jedna čiara, napr. 141.5)
                over = {k: v for k, v in sel.items() if k.lower().startswith("viac ako")}
                under = {k: v for k, v in sel.items() if k.lower().startswith("menej ako")}
                if len(over) == 1 and len(under) == 1 and _num(next(iter(over))) == _num(next(iter(under))) \
                        and "zápase" in (b.get("header") or "").lower() and (key := points_key(_num(next(iter(over))))):
                    _add(ev, key, {"over": next(iter(over.values())), "under": next(iter(under.values()))},
                         "NikeSK", link, ts, {"over", "under"}, eid)
            elif ev.sport == "volleyball" and mname == "Handicap sety" and len(sel) == 2:
                hcp("sets_")
            continue
        if ev.sport == "icehockey":
            # "Zápas" = riadny čas (1X2 + dvojtip), "do rozhodnutia" = vrátane predĺženia a nájazdov
            if mname == "Zápas":
                _add(ev, "h2h_regtime", {"home": sel.get(home), "draw": sel.get("remíza"), "away": sel.get(away)},
                     "NikeSK", link, ts, {"home", "draw", "away"}, eid)
                _add(ev, "dc", {"1X": sel.get("1X"), "X2": sel.get("X2"), "12": sel.get("12")},
                     "NikeSK", link, ts, {"1X", "X2", "12"}, eid)
            elif mname == "Víťaz zápasu do rozhodnutia" and len(sel) == 2:
                _add(ev, "h2h", {"home": sel.get(home), "away": sel.get(away)}, "NikeSK", link, ts, {"home", "away"}, eid)
            elif mname == "Počet gólov v zápase":
                ou("rt_")
            elif mname == "Počet gólov do rozhodnutia":
                ou("")
            elif mname == "Handicap" and len(sel) == 2:
                hcp("rt_")
            continue
        if mname == "Zápas":
            _add(ev, "h2h", {"home": sel.get(home), "draw": sel.get("remíza"), "away": sel.get(away)},
                 "NikeSK", link, ts, {"home", "draw", "away"}, eid)
            _add(ev, "dc", {"1X": sel.get("1X"), "X2": sel.get("X2"), "12": sel.get("12")},
                 "NikeSK", link, ts, {"1X", "X2", "12"}, eid)
        elif mname == "1. polčas":             # výsledok 1. polčasu (1 / remíza / 2); dvojtip z tohto trhu sa nepoužíva
            _add(ev, "1h_h2h", {"home": sel.get(home), "draw": sel.get("remíza"), "away": sel.get(away)},
                 "NikeSK", link, ts, {"home", "draw", "away"}, eid)
        elif mname in ("Počet gólov v zápase", "Počet gólov 1.polčas"):
            over = {k: v for k, v in sel.items() if k.lower().startswith("viac ako")}
            under = {k: v for k, v in sel.items() if k.lower().startswith("menej ako")}
            if len(over) == 1 and len(under) == 1:
                key = totals_key(_num(next(iter(over))))
                if key and _num(next(iter(over))) == _num(next(iter(under))):
                    if mname != "Počet gólov v zápase":
                        key = "1h_" + key
                    _add(ev, key, {"over": next(iter(over.values())), "under": next(iter(under.values()))},
                         "NikeSK", link, ts, {"over", "under"}, eid)
        elif mname == "Stávka bez remízy" and len(sel) == 2:    # DNB: pri remíze sa stávka vráti
            hv = sel.get(home) or sel.get("1")
            av = sel.get(away) or sel.get("2")
            _add(ev, "dnb", {"home": hv, "away": av}, "NikeSK", link, ts, {"home", "away"}, eid)
        elif mname == "Počet gólov dom.":      # góly len domácich (viac/menej ako X.5), celý zápas
            ou("home_")
        elif mname == "Počet gólov hos.":
            ou("away_")
        elif mname == "Handicap" and len(sel) == 2:
            hl = next((_num(k) for k in sel if k.startswith(home + " ")), None)
            al = next((_num(k) for k in sel if k.startswith(away + " ")), None)
            if hl is not None and al is not None and abs(hl + al) < 1e-9:
                key = ah_key(hl)
                if key:
                    _add(ev, key, {"home": next(v for k, v in sel.items() if k.startswith(home + " ")),
                                   "away": next(v for k, v in sel.items() if k.startswith(away + " "))},
                         "NikeSK", link, ts, {"home", "away"}, eid)
        elif mname == "Obaja dajú gól":
            _add(ev, "btts", {"yes": sel.get("áno"), "no": sel.get("nie")}, "NikeSK", link, ts, {"yes", "no"}, eid)
    return [e for e in evs.values() if e.markets]


def _num(text: str) -> float | None:
    m = re.search(r"([+-]?\d+(?:[.,]\d+)?)\s*$", (text or "").strip())
    return float(m.group(1).replace(",", ".")) if m else None


# ---------------------------------------------------------------------- DOXXbet

DOXX_SPORTS = {1: "soccer", 4: "icehockey", 5: "tennis", 23: "volleyball"}
_BA = ZoneInfo("Europe/Bratislava")


def _doxx_lists(d: dict) -> tuple[list, dict]:
    """EventChanceTypes (zoznam alebo slovník) a kurzy zoskupené podľa EventChanceTypeID -> {TipType: kurz}."""
    cts = d.get("EventChanceTypes") or []
    cts = list(cts.values()) if isinstance(cts, dict) else cts
    odds = d.get("Odds") or []
    odds = list(odds.values()) if isinstance(odds, dict) else odds
    by: dict = {}
    for o in odds:
        if isinstance(o, dict) and o.get("Status") == "active":
            by.setdefault(o.get("EventChanceTypeID"), {}).setdefault(o.get("TipType"), o.get("OddsRate"))
    return cts, by


def parse_doxx(caps: list[dict]) -> list[Event]:
    """Zoznam ponuky (GetOfferList: hlavný výsledok) + detail zápasu (GetOfferEventDetail: aj góly
    uf:18 "Počet gólov X.5" tip 1 = viac / 2 = menej, handicap uf:16 "Handicap góly +X/-X" = čiara domácich)."""
    evs: dict[int, Event] = {}
    link = "https://www.doxxbet.sk/sk/sportove-tipovanie-online"
    caps = sorted(caps, key=lambda x: x["ts"])
    for c in caps:                                   # 1. zoznamy: zápasy + hlavný výsledok
        d, ts = c["data"], c["ts"]
        if not isinstance(d, dict) or isinstance(d.get("Event"), dict):
            continue
        cts, by = _doxx_lists(d)
        for ct in cts:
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
            eid = ct["EventID"]
            ev = evs.get(eid)
            if ev is None:
                ev = evs[eid] = Event(id=f"doxx:{eid}", sport=sport, league="",
                                      home=home.strip(), away=away.strip(), start=start)
            tips = by.get(ct.get("EventChanceTypeID"), {})
            if ct.get("ChanceTypeName") == "Výsledok":
                _doxx_main(ev, sport, tips, ts, link)
    for c in caps:                                   # 2. detaily: góly a handicap (len známe zápasy)
        d, ts = c["data"], c["ts"]
        if not isinstance(d, dict) or not isinstance(d.get("Event"), dict):
            continue
        ev = evs.get(d["Event"].get("EventID"))
        if ev is not None and ev.sport == "volleyball":
            # 11. 11. 2026: detail volejbalu sa sťahoval, ale nič sa z neho nečítalo. DOXXbet nemá počet/handicap setov,
            # má víťaza 1. setu (uf:202 „1. Set - Výsledok“) a počet bodov v zápase (uf:238 „Počet bodov 182.5“, tip 1 = viac).
            cts, by = _doxx_lists(d)
            ref = str(ev.id[5:])
            for ct in cts:
                if ct.get("EventChanceTypeStatus") != "active" or ct.get("LiveBetting") == "Y":
                    continue
                tips, cid, cname = by.get(ct.get("EventChanceTypeID"), {}), ct.get("ChanceTypeID"), (ct.get("ChanceTypeName") or "").strip()
                if cname == "Výsledok":
                    _doxx_main(ev, ev.sport, tips, ts, link)
                elif cid == "uf:202" and cname == "1. Set - Výsledok":
                    ev.markets.pop("set1_h2h", None)
                    _add(ev, "set1_h2h", {"home": tips.get("1"), "away": tips.get("2")}, "DOXXbet", link, ts, {"home", "away"}, ref)
                elif cid == "uf:238" and cname.startswith("Počet bodov ") and (key := points_key(_num(str(ct.get("ParamLimit") or "")))):
                    ev.markets.pop(key, None)
                    _add(ev, key, {"over": tips.get("1"), "under": tips.get("2")}, "DOXXbet", link, ts, {"over", "under"}, ref)
            continue
        if ev is None or ev.sport not in ("soccer", "icehockey"):
            continue
        # hokej: DOXXbet "Výsledok" aj "Počet gólov" sú v riadnom čase (60 min) -> h2h_regtime, rt_totals_
        pre = "rt_" if ev.sport == "icehockey" else ""
        cts, by = _doxx_lists(d)
        for ct in cts:
            if ct.get("EventChanceTypeStatus") != "active" or ct.get("LiveBetting") == "Y":
                continue
            tips, cid = by.get(ct.get("EventChanceTypeID"), {}), ct.get("ChanceTypeID")
            line = _num(str(ct.get("ParamLimit") or ""))
            if ct.get("ChanceTypeName") == "Výsledok":
                _doxx_main(ev, ev.sport, tips, ts, link)
            elif cid == "uf:18" and line is not None and (key := totals_key(line)):
                key = pre + key
                ev.markets.pop(key, None)
                _add(ev, key, {"over": tips.get("1"), "under": tips.get("2")}, "DOXXbet", link, ts,
                     {"over", "under"}, str(ev.id[5:]))
            elif ev.sport != "soccer":
                continue
            elif cid == "uf:68" and line is not None and (key := totals_key(line)):      # 1. polčas góly
                key = "1h_" + key
                ev.markets.pop(key, None)
                _add(ev, key, {"over": tips.get("1"), "under": tips.get("2")}, "DOXXbet", link, ts,
                     {"over", "under"}, str(ev.id[5:]))
            elif cid == "uf:11":                                                          # výsledok bez remízy (DNB)
                ev.markets.pop("dnb", None)
                _add(ev, "dnb", {"home": tips.get("1"), "away": tips.get("2")}, "DOXXbet", link, ts,
                     {"home", "away"}, str(ev.id[5:]))
            elif cid == "uf:60":                                                          # 1. polčas – výsledok (1 / X / 2)
                ev.markets.pop("1h_h2h", None)
                _add(ev, "1h_h2h", {"home": tips.get("1"), "draw": tips.get("X"), "away": tips.get("2")}, "DOXXbet", link, ts,
                     {"home", "draw", "away"}, str(ev.id[5:]))
            elif cid in ("uf:19", "uf:20") and line is not None and (key := totals_key(line)):
                # „Počet gólov <tím> X.5“: uf:19 = domáci, uf:20 = hostia; meno v názve musí sedieť s tímom zápasu
                side, team = ("home_", ev.home) if cid == "uf:19" else ("away_", ev.away)
                name = (ct.get("ChanceTypeName") or "").casefold()
                if not name.startswith("počet gólov " + team.casefold() + " "):
                    continue
                key = side + key
                ev.markets.pop(key, None)
                _add(ev, key, {"over": tips.get("1"), "under": tips.get("2")}, "DOXXbet", link, ts,
                     {"over", "under"}, str(ev.id[5:]))
            elif cid == "uf:29":                                                          # oba tímy dajú gól
                ev.markets.pop("btts", None)
                _add(ev, "btts", {"yes": tips.get("1"), "no": tips.get("2")}, "DOXXbet", link, ts,
                     {"yes", "no"}, str(ev.id[5:]))
            elif cid == "uf:16" and line is not None and (key := ah_key(line)):
                ev.markets.pop(key, None)
                _add(ev, key, {"home": tips.get("1"), "away": tips.get("2")}, "DOXXbet", link, ts,
                     {"home", "away"}, str(ev.id[5:]))
    return [e for e in evs.values() if e.markets]


def _doxx_main(ev: Event, sport: str, tips: dict, ts: float, link: str) -> None:
    ref = str(ev.id[5:])
    if sport == "soccer":
        ev.markets.pop("h2h", None), ev.markets.pop("dc", None)   # novšie kurzy prepíšu staršie
        _add(ev, "h2h", {"home": tips.get("1"), "draw": tips.get("X"), "away": tips.get("2")},
             "DOXXbet", link, ts, {"home", "draw", "away"}, ref)
        _add(ev, "dc", {"1X": tips.get("1X"), "X2": tips.get("X2"), "12": tips.get("12")},
             "DOXXbet", link, ts, {"1X", "X2", "12"}, ref)
    elif sport == "icehockey":
        ev.markets.pop("h2h_regtime", None)
        _add(ev, "h2h_regtime", {"home": tips.get("1"), "draw": tips.get("X"), "away": tips.get("2")},
             "DOXXbet", link, ts, {"home", "draw", "away"}, ref)
    else:
        ev.markets.pop("h2h", None)
        _add(ev, "h2h", {"home": tips.get("1"), "away": tips.get("2")}, "DOXXbet", link, ts, {"home", "away"}, ref)


# ---------------------------------------------------------------------- Tipsport: overenie pred odoslaním

VERIFY_FILE = ROOT / "verify.json"


def request_verify(book: str, mid: str) -> None:
    """Scanner žiada rozšírenie: stiahni teraz tento zápas (1 požiadavka)."""
    ROOT.mkdir(exist_ok=True)
    try:
        cur = json.loads(VERIFY_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cur = {}
    now = time.time()
    cur = {b: {k: t for k, t in v.items() if now - t < 60} for b, v in cur.items()}
    cur.setdefault(book, {})[str(mid)] = now
    tmp = ROOT / ".verify.tmp"
    tmp.write_text(json.dumps(cur), encoding="utf-8")
    tmp.replace(VERIFY_FILE)


POLL_FILE = ROOT / "verify_poll"


def mark_verify_poll() -> None:
    """Rozšírenie sa práve pýtalo na overenia (každú 1 s) – znak, že Chrome beží."""
    try:
        if time.time() - POLL_FILE.stat().st_mtime < 5:
            return
    except OSError:
        ROOT.mkdir(exist_ok=True)
    try:
        POLL_FILE.touch()
    except OSError:
        pass


def verify_online(max_age: float = 20) -> bool:
    try:
        return time.time() - POLL_FILE.stat().st_mtime < max_age
    except OSError:
        return False


def pending_verify(max_age: float = 20) -> dict:
    try:
        cur = json.loads(VERIFY_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    now = time.time()
    return {b: [[k, t] for k, t in v.items() if now - t < max_age] for b, v in cur.items()}


TIPSPORT_SPORTS = {16: "soccer", 43: "tennis", 23: "icehockey", 47: "volleyball"}
TIPSPORT_BOOK = "TipsportCZ"      # zavedená identita Tipsportu v scanneri (.cz = .sk, v správach „Tipsport“)


def parse_tipsport(caps: list[dict]) -> list[Event]:
    """Zoznamy športov z tipsport.sk (POST /rest/offer/v2/offer, prvá záložka: 1 / 10 / 0 / 02 / 2) + čerstvé detaily zápasov
    (/rest/offer/v3/matches/ID – góly, handicap, oba tímy…). 11. 11. 2026: samostatný zberač namiesto PulseScore."""
    lists, details = {}, {}
    for cap in caps:
        url, data, ts = cap.get("url") or "", cap.get("data"), cap.get("ts") or 0
        if not isinstance(data, dict):
            continue
        if "/v2/offer" in url:
            for ss in data.get("offerSuperSports") or []:
                sid = ss.get("id")
                if isinstance(sid, dict):                 # naživo: {"superSportId": 16}
                    sid = sid.get("superSportId")
                if not isinstance(sid, int):
                    continue
                if sid in TIPSPORT_SPORTS and (sid not in lists or ts > lists[sid][0]):
                    lists[sid] = (ts, ss)
        elif "/v3/matches/" in url and isinstance(data.get("match"), dict):
            mid = str(data["match"].get("id"))
            if mid not in details or ts > details[mid][0]:
                details[mid] = (ts, data)
    events = []
    for sid, (ts, ss) in lists.items():
        sport = TIPSPORT_SPORTS[sid]
        for ca in ((ss.get("tabs") or [{}])[0] or {}).get("offerCompetitionAnnuals") or []:
            headers = [str(h) for h in ca.get("oppHeaders") or []]
            for m in ca.get("matches") or []:
                home, away, mid = m.get("participantHome"), m.get("participantVisiting"), m.get("id")
                if not home or not away or not mid or not m.get("url"):      # inLive = „bude aj v live“, nie „práve beží“
                    continue
                try:
                    start = datetime.fromisoformat(m["dateClosed"])
                except (KeyError, TypeError, ValueError):
                    continue
                if start.tzinfo is None:
                    start = start.replace(tzinfo=ZoneInfo("Europe/Bratislava"))
                ev = Event(f"tipsportweb:{mid}", sport, ca.get("name") or "", str(home), str(away), start)
                link, mid = "https://www.tipsport.sk" + m["url"], str(mid)
                opps = ((m.get("oppRows") or [{}])[0] or {}).get("oppsTab") or []
                by = {h: o for h, o in zip(headers, opps) if isinstance(o, dict) and o.get("bettingEnabled") and o.get("odd")}
                mk: dict[str, dict] = {}
                one = {o: by[h]["odd"] for h, o in (("1", "home"), ("0", "draw"), ("2", "away")) if h in by}
                # volejbal/tenis majú stĺpec „0“ v hlavičke, ale prázdny -> remíza existuje len keď má zápas v stĺpci výber
                has_draw = sport == "soccer" or any(h == "0" and isinstance(o, dict) for h, o in zip(headers, opps))
                if set(one) == ({"home", "draw", "away"} if has_draw else {"home", "away"}):
                    # remíza mimo futbalu = výsledok v riadnom čase, nie „víťaz vrátane predĺženia“
                    mk["h2h_regtime" if has_draw and sport != "soccer" else "h2h"] = one
                dc = {o: by[h]["odd"] for h, o in (("10", "1X"), ("02", "X2"), ("12", "12")) if h in by}
                if sport == "soccer" and dc:
                    mk["dc"] = dc
                stamps = {k: ts for k in mk}
                det = details.get(mid)
                if det:                                   # detail prepíše zoznam (má viac trhov a býva čerstvejší pri hľadaných zápasoch)
                    _, _, dm = tipsport_markets(det[1], sport)
                    for k, v in dm.items():
                        if det[0] >= stamps.get(k, 0):
                            mk[k], stamps[k] = v, det[0]
                for k, outs in mk.items():
                    for o, price in outs.items():
                        try:
                            price = float(price)
                        except (TypeError, ValueError):
                            continue
                        if math.isfinite(price) and price > 1:
                            ev.add_quote(k, o, Quote(TIPSPORT_BOOK, price, link, stamps[k], None, mid, origin="chrome"))
                if ev.markets:
                    events.append(ev)
    return events


def tipsport_fresh(mid: str, since: float):
    """(data, čas prijatia) zápasu z tipsport.sk, ak prišiel po `since`, inak None."""
    f = ROOT / "tipsport" / f"m{mid}.json"
    try:
        if f.stat().st_mtime < since:
            return None
        j = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return (j.get("data"), j.get("ts", 0)) if j.get("ts", 0) >= since else None


def tipsport_markets(data: dict, sport: str = "soccer") -> tuple[str, str, dict]:
    """REST tipsport.sk (/rest/offer/v3/matches/ID) -> (domáci, hostia, {trh: {výsledok: kurz}})
    v rovnakých kľúčoch ako zvyšok scannera (h2h, dc, totals_2.5, 1h_totals_1.5, ah_-1.5, btts).
    10. 11. 2026: mimo futbalu je „Výsledok zápasu“ (1/X/2) RIADNY ČAS -> h2h_regtime, nie h2h; h2h je len
    „Víťaz zápasu do rozhodnutia“ (hokej: Utah 2.69 v riadnom čase sa vydával za víťaza s predĺžením 2.03)."""
    three_way, ot = False, {}
    m = (data or {}).get("match") or {}
    name = m.get("nameFull") or m.get("nameAbbr") or ""
    home, _, away = name.partition(" - ")
    home, away = home.strip(), away.strip()
    out: dict[str, dict] = {}

    def same(a, b):
        return isinstance(a, str) and bool(b) and a.strip().casefold() == b.casefold()

    def side_of(n):
        """'home' / 'away' podľa mena v bunke (býva skrátené: „Orion Stars“ pri „Orion Stars Doetinchem (odv.)“); None = nejasné."""
        n = n.strip().casefold() if isinstance(n, str) else ""
        h, a = home.casefold().startswith(n), away.casefold().startswith(n)
        return None if not n or h == a else "home" if h else "away"

    def put(key, o, cell):
        if key and o is not None:
            out.setdefault(key, {})   # známy, ale uzamknutý trh nesmie oživiť starý kurz PulseScore
        if not key or o is None or not cell.get("active", True):
            return
        try:
            price = float(cell.get("odd") or 0)
        except (TypeError, ValueError, OverflowError):
            return
        if math.isfinite(price) and price > 1:
            out[key][o] = price
    for t in m.get("eventTables") or []:
        tname = (t.get("name") or "").strip()
        cells = [(b, c) for b in t.get("boxes") or [] for c in b.get("cells") or []]
        if tname.startswith("Víťaz zápasu do rozhodnutia"):
            ot.setdefault("_", True)
            for _, c in cells:
                o = {"1": "home", "2": "away"}.get(str(c.get("oppNumber")))
                try:
                    price = float(c.get("odd") or 0)
                except (TypeError, ValueError, OverflowError):
                    continue
                if o and c.get("active", True) and math.isfinite(price) and price > 1:
                    ot[o] = price
        elif tname in ("Výsledok zápasu", "Víťaz zápasu"):
            three_way = three_way or tname == "Výsledok zápasu"
            for _, c in cells:
                o = {"1": "home", "0": "draw", "2": "away"}.get(str(c.get("oppNumber")))
                d = {"10": "1X", "12": "12", "02": "X2"}.get(str(c.get("oppNumber")))
                if o:
                    put("h2h", o, c)
                if d:
                    put("dc", d, c)
        elif sport == "soccer" and tname == "Výsledok zápasu bez remízy":
            cs = [c for _, c in cells]            # čísla výberov: 11 = domáci, 15 = hostia
            if len(cs) == 2 and [str(c.get("oppNumber")) for c in cs] == ["11", "15"] and side_of(cs[0].get("name")) != "away" \
                    and side_of(cs[1].get("name")) != "home":
                put("dnb", "home", cs[0])
                put("dnb", "away", cs[1])
        elif (sport == "soccer" and tname == "Výsledok 1. polčasu") or (sport == "volleyball" and tname == "Víťaz 1. setu"):
            # čísla výberov: 10001 = domáci, 10003 = remíza, 10005 = hostia (dvojtip „Neprehrá…“ má iné čísla a nepoužíva sa)
            key = "1h_h2h" if sport == "soccer" else "set1_h2h"
            for _, c in cells:
                o = {"10001": "home", "10003": "draw", "10005": "away"}.get(str(c.get("oppNumber")))
                if o and side_of(c.get("name")) in (None, o) and (o != "draw" or same(c.get("name"), "Remíza")):
                    put(key, o, c)
        elif sport == "soccer" and tname == "Počet gólov tímu v zápase":
            for b in t.get("boxes") or []:
                side = {"home": "home_", "away": "away_"}.get(side_of(b.get("name")))
                for c in (b.get("cells") or []) if side else ():
                    n = (c.get("name") or "").strip()
                    key = None if "(" in n else totals_key(_num(n))
                    if key and n.startswith("Viac ako"):
                        put(side + key, "over", c)
                    elif key and n.startswith("Menej ako"):
                        put(side + key, "under", c)
        elif tname in ("Počet gólov v zápase", "Počet gólov v 1. polčase"):
            for _, c in cells:
                n = (c.get("name") or "").strip()
                if "(" in n:                      # štvrtinové čiary "0.75 (0.5, 1.0)"
                    continue
                key = totals_key(_num(n))
                if key and tname != "Počet gólov v zápase":
                    key = "1h_" + key
                if n.startswith("Viac ako"):
                    put(key, "over", c)
                elif n.startswith("Menej ako"):
                    put(key, "under", c)
        elif tname == "Handicap v zápase":
            for b in t.get("boxes") or []:
                cs = b.get("cells") or []
                if len(cs) != 2:
                    continue
                hl = _num(cs[0].get("name") or "")
                al = _num(cs[1].get("name") or "")
                if hl is None or al is None or abs(hl + al) > 1e-9 or "(" in (cs[0].get("name") or ""):
                    continue
                key = ah_key(hl)
                put(key, "home", cs[0])
                put(key, "away", cs[1])
        elif tname == "Každý tím dá v zápase":
            for b, c in cells:
                if (b.get("name") or "").strip() == "1 a viac gólov":
                    put("btts", {"Áno": "yes", "Nie": "no"}.get((c.get("name") or "").strip()), c)
    if sport != "soccer":
        if three_way and "h2h" in out:
            out["h2h_regtime"] = out.pop("h2h")
        if ot:
            out["h2h"] = {k: v for k, v in ot.items() if k != "_"}
        if sport == "icehockey":      # góly „v zápase“ = riadny čas (rt_), handicap/polčasy/btts sa pre hokej neprekladajú
            for k in list(out):
                if k.startswith("totals_"):
                    out["rt_" + k] = out.pop(k)
                elif k.startswith(("ah_", "1h_")) or k == "btts":
                    del out[k]
    return home.strip(), away.strip(), out

