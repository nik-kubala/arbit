"""Bet365 cez PulseScore (API v2) – rovnaký kľúč ako pre Tipsport.

Zmapované 3. 11. 2026:
  base:  https://api.pulsescore.net/api/v2/bet365        auth: hlavička X-Secret
  GET /leagues                 -> futbal: všetky ligy (~220) so zápasmi a 1X2, 1 request
  GET /tennis/leagues          -> tenis: všetky turnaje s víťazom zápasu, 1 request
  GET /events?league=<kľúč>    -> všetky trhy zápasov ligy (veľké: ~1 MB na zápas)
        tabs[].mg[] (skupina trhov) -> ma[] (stĺpce) -> pa[] (riadky)
        "Goals Over/Under", "Alternative Total Goals": ma[0].pa[i].NA = čiara, ma "Over"/"Under" = kurzy
        "Asian Handicap", "Alternative Asian Handicap": ma[0] = domáci, ma[1] = hostia, pa.HD = čiara
  čas začiatku: bc = "YYYYMMDDHHMMSS" v UTC
"""
from __future__ import annotations

import logging
import re
import time
import os
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
from datetime import datetime, timedelta, timezone

import requests

from ..markets import ah_key, totals_key
from . import PulseScorePause, RateLimiter, fast_json
from .. import config
from ..models import Event, Quote

log = logging.getLogger(__name__)
BASE = "https://api.pulsescore.net/api/v2/bet365"
BOOK = "Bet365"
SPORT_PATH = {"soccer": "/leagues", "tennis": "/tennis/leagues", "table-tennis": "/table-tennis/leagues",
              "volleyball": "/volleyball/leagues", "esports": "/esports/leagues",
              "ice-hockey": "/ice-hockey/leagues"}
SPORT_NAME = {"soccer": "soccer", "tennis": "tennis", "table-tennis": "tabletennis",
              "volleyball": "volleyball", "esports": "esports", "ice-hockey": "icehockey"}
# Názov 2-cestného trhu "víťaz" v hlavnom výpise (tenis má "1"/"2", ostatné pomenované)
WINNER_NAMES = ("Money Line", "Winner", "To Win", "Match Winner")
H2H = {"1": "home", "X": "draw", "2": "away"}
TOTALS_MG = {"Goals Over/Under", "Alternative Total Goals"}
AH_MG = {"Asian Handicap", "Alternative Asian Handicap"}
DC_MG, BTTS_MG, FT_MG = "Double Chance", "Both Teams to Score", "Full Time Result"


# Partnerský vstupný odkaz. Možno ho prepísať cez BET365_AFFILIATE_URL v .env.
# fbclid zámerne neukladáme – je to individuálny tracking identifikátor zdieľaného kliku.
DEFAULT_AFFILIATE_URL = "https://www.365365104.com/?affiliate=365_00930468&utm_source=61833&utm_medium=affiliate&utm_campaign=365_00930468#/ME/X6500"


def _affiliate_parts():
    parts = urlsplit(os.getenv("BET365_AFFILIATE_URL", DEFAULT_AFFILIATE_URL))
    if not parts.scheme or not parts.netloc:
        raise ValueError("BET365_AFFILIATE_URL musí byť úplný http(s) URL")
    return parts


def _affiliate_url(path: str = "", query: dict | None = None, fragment: str = "") -> str:
    base = _affiliate_parts()
    params = dict(parse_qsl(base.query, keep_blank_values=True))
    if query:
        params.update({k: str(v) for k, v in query.items()})
    return urlunsplit((base.scheme, base.netloc, path or base.path or "/", urlencode(params), fragment))


def link(raw: dict) -> str | None:
    """Partnerský odkaz na konkrétny zápas na novej doméne."""
    slug = raw.get("slug") or ""
    if slug.startswith("/#/"):
        return _affiliate_url(fragment="/" + slug[3:])
    pd = raw.get("pd") or raw.get("PD") or ""  # napr. '#AC#B13#C21181429#D8#E203857517#F8#I0#'
    if pd.startswith("#AC#"):
        route = "/" + "/".join(x for x in pd.split("#") if x) + "/"
        return _affiliate_url(fragment=route)
    return None


def slip(fi, sel_id, od) -> str | None:
    """Partnerský odkaz na tiket s vybraným tipom."""
    if not fi or not sel_id or not od or "/" not in str(od):
        return None
    return _affiliate_url("/dl/sportsbookredirect", {"bs": f"{fi}-{sel_id}~{od}", "bet": "1"})


def _start(bc: str) -> datetime:
    return datetime.strptime(bc[:14], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)


def _price(p: dict) -> float | None:
    if str(p.get("SU", "0")) == "1":       # pozastavený kurz
        return None
    try:
        v = float(p.get("decimal") or 0)
    except ValueError:
        return None
    return v if v > 1 else None


def _kind(path: str) -> str:
    """Druh requestu na štatistiku (bez ID): /events, /soccer/leagues, /events/{fi}…"""
    import re as _re
    return _re.sub(r"\d+", "{id}", path.split("?")[0])


def _pause_after_429(streak: int, retry_after, attempt: int) -> float:
    """Koľko sekúnd po 429 nič neposielať. Retry-After z odpovede má prednosť (najviac 300 s); prvé odmietnutie krátko
    (ako doteraz), od druhého za sebou BET365_429_COOLDOWN_SEC (0 = staré správanie: 2/4/6 s a 4 pokusy)."""
    try:
        ra = float(retry_after)
        if 0 < ra <= 300:
            return max(ra, 2.0)
    except (TypeError, ValueError):
        pass
    cool = config.BET365_429_COOLDOWN_SEC
    return float(cool) if cool > 0 and streak >= 2 else 2.0 * (attempt + 1)


def stats_429(window: float = 600) -> dict:
    """Bet365 PulseScore za posledných `window` s: requesty, 429, priemerné trvanie – spolu aj podľa druhu."""
    now = time.time()
    rows = [c for c in list(_Base.calls) if now - c[0] <= window]
    out = {"requests": len(rows), "n429": sum(1 for c in rows if c[2] == 429),
           "avg_sec": round(sum(c[3] for c in rows) / len(rows), 2) if rows else 0, "by_kind": {}}
    for c in rows:
        k = out["by_kind"].setdefault(c[1], {"requests": 0, "n429": 0})
        k["requests"] += 1
        k["n429"] += c[2] == 429
    out["pct429"] = round(100 * out["n429"] / out["requests"], 1) if out["requests"] else 0
    return out


class _Base:
    n429 = 0                               # počet odpovedí 429 (limit) – diagnostika v logu
    streak429 = 0                          # koľko 429 prišlo za sebou (úspech vynuluje)
    hdr_logged = 0.0
    calls: list = []                       # (čas, druh, status, trvanie s) – posledné requesty na diagnostiku 429

    def __init__(self, api_key: str):
        self.session = requests.Session()
        self.session.headers.update({"X-Secret": api_key, "Accept": "application/json"})

    def _get(self, path: str, **params):
        for attempt in range(4):
            if attempt:
                time.sleep(2.5 * attempt)
            PulseScorePause.wait()            # 11. 11.: celý kľúč pozastavený -> nič neposielať
            with RateLimiter.exclusive("bet365"):   # 9. 11.: requesty sa neprekrývajú (súbežné = 429)
                RateLimiter.wait("bet365", max(1.05 / config.PULSESCORE_RPS,     # max 1 request/s na stávkovku
                                               getattr(config, "BET365_MIN_GAP_SEC", 0)))
                t0 = time.time()
                try:
                    r = self.session.get(BASE + path, params=params, timeout=120)
                    if r.status_code == 200:
                        r.content                    # stiahnuť celé telo ešte pod zámkom
                except requests.RequestException as e:
                    log.warning("Bet365 %s: %s", path, e)
                    return None
                finally:
                    if config.BET365_GAP_FROM_END:
                        RateLimiter.done("bet365")   # medzera sa ráta od KONCA requestu
                _Base.calls.append((time.time(), _kind(path), getattr(locals().get("r"), "status_code", 0),
                                    time.time() - t0))
                if len(_Base.calls) > 4000:
                    del _Base.calls[:2000]
            if r.status_code == 429:      # limit – počkaj a skús znova
                _Base.n429 += 1
                if PulseScorePause.note(r):
                    _Base.streak429 += 1
                    return None               # kľúč pozastavený pre všetky stávkovky – vzdať, neopakovať
                _Base.streak429 += 1
                hdrs = getattr(r, "headers", None) or {}
                pause = _pause_after_429(_Base.streak429, hdrs.get("Retry-After"), attempt)
                if time.time() - _Base.hdr_logged > 600:      # raz za 10 min: čo PulseScore o limite hovorí v hlavičkách
                    _Base.hdr_logged = time.time()
                    log.info("Bet365 429 hlavičky: %s", {k: v for k, v in hdrs.items()
                                                         if re.search(r"retry|rate|limit|reset", k, re.I)} or "žiadne")
                RateLimiter.backoff("bet365", pause)
                if pause >= config.BET365_429_COOLDOWN_SEC > 0:
                    # 10. 11. 2026: od ~15:00 vracal PulseScore 429 na polovicu requestov Bet365. Po opakovaných 429 kľúč
                    # na ~1 min pozastaví (7. 11.) a my sme do pozastaveného kľúča búšili ďalej každých 2–6 s (4 pokusy
                    # na každý request). Po 2 odmietnutiach za sebou: pauza pre všetky requesty Bet365 a tento request vzdať.
                    if _Base.streak429 == 2:
                        log.info("Bet365 PulseScore: 2× 429 za sebou – pauza %d s", pause)
                    return None
                continue
            _Base.streak429 = 0
            if r.status_code != 200:
                log.warning("Bet365 %s: %s %s", path, r.status_code, r.text[:200])
                return None
            return fast_json(r)
        log.warning("Bet365 %s: opakovane 429 (iný scanner na rovnakom kľúči?)", path)
        return None

    @staticmethod
    def _event(raw: dict, sport: str, league: str) -> Event | None:
        if raw.get("live") or not raw.get("home") or not raw.get("away") or not raw.get("bc"):
            return None
        return Event(id=f"b365:{raw.get('fi')}", sport=sport, league=league,
                     home=raw["home"], away=raw["away"], start=_start(raw["bc"]))


LEAGUE_OF_FI: dict[str, str] = {}     # fi zápasu -> kľúč ligy Bet365 ("Europe||Portugal Primeira Liga") – diagnostika


class Bet365Main(_Base):
    """Hlavné trhy (1X2 / víťaz) zo všetkých líg – pár requestov."""
    _log_route = ("pulsescore:bet365", "")

    def __init__(self, api_key: str, sports: list[str]):
        super().__init__(api_key)
        self.sports = [s for s in sports if s in SPORT_PATH]
        self._last: dict[str, list[Event]] = {}   # posledné známe zápasy športu (pri výpadku requestu)

    def fetch(self) -> list[Event]:
        events = []
        for sport in self.sports:
            data = self._get(SPORT_PATH[sport])
            if data is None:                   # request zlyhal – nechaj posledné známe, nezmiznú celé ligy
                events += self._last.get(sport, [])
                log.warning("Bet365 %s: výpis zlyhal – ponechávam %d posledných zápasov",
                            sport, len(self._last.get(sport, [])))
                continue
            start_n = len(events)
            n = 0
            for league in data.get("leagues", []):
                if league.get("league", "").startswith("Esoccer"):
                    continue
                for raw in league.get("events", []):
                    ev = self._event(raw, SPORT_NAME[sport], league.get("leagueName") or league.get("league", ""))
                    if not ev:
                        continue
                    if sport == "soccer" and raw.get("fi") and league.get("league"):
                        LEAGUE_OF_FI[str(raw["fi"])] = league["league"]
                    raw_outs = raw.get("outcomes", [])
                    outs = {H2H[o["name"]]: _price(o) for o in raw_outs if o.get("name") in H2H}
                    slips = {H2H[o["name"]]: slip(raw.get("fi"), o.get("id") or o.get("ID"), o.get("od") or o.get("OD"))
                             for o in raw_outs if o.get("name") in H2H}
                    if not outs and sport != "soccer":
                        # pomenovaný trh: prvý výskyt = domáci, druhý = hostia
                        # hokej: len "Money Line" = víťaz vrátane predĺženia a nájazdov (nie Line/Total)
                        for name in (("Money Line",) if sport == "ice-hockey" else WINNER_NAMES):
                            pair = [o for o in raw_outs if o.get("name") == name]
                            if len(pair) == 2:
                                outs = {"home": _price(pair[0]), "away": _price(pair[1])}
                                slips = {side: slip(raw.get("fi"), o.get("id") or o.get("ID"), o.get("od") or o.get("OD"))
                                         for side, o in zip(("home", "away"), pair)}
                                break
                    outs = {k: v for k, v in outs.items() if v}
                    if sport != "soccer" and set(outs) != {"home", "away"}:
                        continue
                    if sport == "soccer" and set(outs) != {"home", "draw", "away"}:
                        continue
                    upd = (raw.get("updatedAtUTC") or 0) / 1000 or None
                    for side, price in outs.items():
                        ev.add_quote("h2h", side, Quote(BOOK, price, link(raw), upd, slips.get(side), raw.get("fi")))
                    if sport == "ice-hockey":
                        # Total = góly vrátane predĺženia (hd "O 5.5" / "U 5.5")
                        for o in raw_outs:
                            hd = str(o.get("hd") or "").split()
                            if o.get("name") == "Total" and len(hd) == 2 and hd[0] in ("O", "U"):
                                key, price = totals_key(hd[1]), _price(o)
                                if key and price:
                                    ev.add_quote(key, "over" if hd[0] == "O" else "under",
                                                 Quote(BOOK, price, link(raw), upd,
                                                       slip(raw.get("fi"), o.get("id"), o.get("od")), raw.get("fi")))
                    events.append(ev)
                    n += 1
            self._last[sport] = events[start_n:]
            log.info("Bet365 %s: %d zápasov", sport, n)
        return events


class Bet365Detail(_Base):
    """Over/under a ázijský handicap pre vybrané futbalové ligy (veľké odpovede)."""
    _log_route = ("pulsescore:bet365", " detail")

    def __init__(self, api_key: str, leagues: list[str], max_hours: float = 0, idle_recheck_sec: int = 900,
                 hot_hours: float = 0, warm_recheck_sec: int = 600):
        super().__init__(api_key)
        self.leagues = leagues
        # Liga bez zápasu do max_hours (napr. Liga majstrov medzi kolami) sa sťahuje len raz za
        # idle_recheck_sec – ušetrené requesty idú na ostatné ligy a overovanie tipov.
        self.max_hours, self.idle_recheck_sec = max_hours, idle_recheck_sec
        # "Horúce" ligy (zápas do hot_hours) idú každé kolo; ligy s najbližším zápasom neskôr
        # (zajtra a ďalej – kurzy sa menia pomalšie) len raz za warm_recheck_sec -> kratšie kolo.
        self.hot_hours, self.warm_recheck_sec = hot_hours, warm_recheck_sec
        self._fetched: dict[str, float] = {}
        self.last_round_sec = 0.0

    on_partial = None

    def _next_start(self, league: str, now: float) -> float:
        """Začiatok najbližšieho ešte nezačatého zápasu ligy (inf, keď žiadny nepoznáme)."""
        starts = [ev.start.timestamp() for ev in self._by_league.get(league, [])]
        return min((t for t in starts if t > now - 3 * 3600), default=float("inf"))

    def _idle(self, league: str, now: float) -> bool:
        if league not in self._fetched:
            return False
        age, nxt = now - self._fetched[league], self._next_start(league, now)
        if self.max_hours and age < self.idle_recheck_sec and nxt > now + self.max_hours * 3600:
            return True
        warm = self.warm_recheck_sec
        if self._spare():                    # voľný limit: aj vzdialenejšie ligy častejšie
            warm = min(warm, getattr(config, "BET365_DETAIL_WARM_SPARE_SEC", warm))
        return bool(self.hot_hours) and age < warm and nxt > now + self.hot_hours * 3600      # nastaví BackgroundFeed – priebežné zverejnenie dát počas sťahovania

    @staticmethod
    def _spare() -> bool:
        """9. 11.: limit Bet365 (60/min) je voľný – v noci a mimo špičky sa využije na častejšie kolá.
        Rezerva pre overovanie tipov: využité najviac BET365_SPARE_BELOW requestov za poslednú minútu."""
        lim = getattr(config, "BET365_SPARE_BELOW", 0)
        return bool(lim) and RateLimiter.used("bet365") < lim

    def next_interval(self, interval: float) -> float:
        """Pauza medzi kolami: keď je limit voľný, kratšia (BET365_DETAIL_SPARE_SEC)."""
        short = min(interval, getattr(config, "BET365_DETAIL_SPARE_SEC", interval))
        if not getattr(config, "BET365_VERIFY_FETCH", 1):   # bez overovania netreba nechávať rezervu v limite
            return short
        return short if self._spare() else interval

    def _all(self) -> list[Event]:
        return [ev for evs in self._by_league.values() for ev in evs]

    def fetch(self) -> list[Event]:
        if not hasattr(self, "_by_league"):
            self._by_league: dict[str, list[Event]] = {}
        skipped, t0 = 0, time.time()
        # najprv ligy, ktoré sme ešte nemali, potom podľa najbližšieho zápasu (čo sa hrá skôr, je čerstvejšie)
        order = sorted(self.leagues, key=lambda lg: (lg in self._fetched, self._next_start(lg, t0)))
        todo = [lg for lg in order if not self._idle(lg, t0)]
        skipped = len(order) - len(todo)

        def one(league):
            data = self._get("/events", league=league)
            if data is None:           # pri chybe ostanú posledné známe dáta ligy
                return league, None
            rows = data if isinstance(data, list) else data.get("events", [])
            evs = []
            for raw in rows:
                ev = self._event(raw, "soccer", league.split("||")[-1])
                if ev and self._parse_markets(ev, raw):
                    evs.append(ev)
            return league, evs

        # Veľké odpovede (8–15 MB) sa sťahujú pár sekúnd – viac lig naraz, no začiatky requestov
        # stále stráži spoločný RateLimiter (max PULSESCORE_RPS za sekundu), takže limit sa neprekročí.
        workers = max(1, int(getattr(config, "BET365_DETAIL_WORKERS", 1)))
        if workers == 1:
            results = map(one, todo)
            pool = None
        else:
            from concurrent.futures import ThreadPoolExecutor
            pool = ThreadPoolExecutor(workers, thread_name_prefix="b365detail")
            results = pool.map(one, todo)
        try:
            for n_league, (league, evs) in enumerate(results, 1):
                if evs is not None:
                    self._fetched[league] = time.time()
                    self._by_league[league] = evs
                log.debug("Bet365 detail '%s': %d zápasov", league, len(self._by_league.get(league, [])))
                if self.on_partial and n_league % 10 == 0:
                    self.on_partial(self._all())
        finally:
            if pool:
                pool.shutdown(wait=True)
        self.last_round_sec = time.time() - t0
        log.info("Bet365 detail: %d líg (%d vzdialených vynechaných), %d zápasov, kolo %.0f s, 429 spolu: %d",
                 len(self.leagues), skipped, len(self._all()), self.last_round_sec, _Base.n429)
        return self._all()

    @staticmethod
    def _parse_markets(ev: Event, raw: dict) -> bool:
        seen = set()
        upd = (raw.get("updatedAtUTC") or 0) / 1000 or None
        url = link(raw)
        fi = raw.get("fi")

        where = {"Alternative Asian Handicap": "Ázijské stávky → Alternatívne stávky – Ázijský hendikep",
                 "Asian Handicap": "Ázijské stávky → Ázijský hendikep",
                 "Alternative Total Goals": "Góly → Alternatívne – Počet gólov"}
        name = None

        def q(price, p):
            return Quote(BOOK, price, url, upd, slip(fi, p.get("ID"), p.get("OD")), fi, where.get(name))
        # Každá záložka (riadok) detailu má vlastný čas obnovenia v PulseScore – čas celej udalosti (max)
        # klamal: 8. 11. "Alternatívne – Počet gólov" Under 3.5 = 1.6154 "1 min" starý, na Bet365 už 1.44.
        # Rovnaký trh vo viacerých záložkách -> berie sa z najčerstvejšej.
        base_upd = upd
        tabs = sorted(raw.get("tabs", []), key=lambda t: -(t.get("updatedAtUTC") or 0))
        for tab in tabs:
            upd = (tab.get("updatedAtUTC") or 0) / 1000 or base_upd
            for mg in tab.get("mg", []):
                name = mg.get("name")
                if name in seen or name not in TOTALS_MG | AH_MG | {DC_MG, BTTS_MG, FT_MG}:
                    continue
                seen.add(name)
                ma = mg.get("ma", [])
                if name == FT_MG:          # 1X2 podľa kódu N2 (1 / X / 2)
                    for m in ma:
                        for p in m.get("pa", []):
                            side = H2H.get(str(p.get("N2") or ""))
                            price = _price(p)
                            if side and price:
                                ev.add_quote("h2h", side, q(price, p))
                elif name == DC_MG:
                    # S2 = "Domáci or Draw" / "Draw or Hostia" / "Domáci or Hostia"
                    for p in (ma[0].get("pa", []) if ma else []):
                        parts = [x.strip().lower() for x in (p.get("S2") or "").split(" or ")]
                        price = _price(p)
                        if len(parts) != 2 or not price:
                            continue
                        code = ("1X" if parts[1] == "draw" else "X2" if parts[0] == "draw" else "12")
                        ev.add_quote("dc", code, q(price, p))
                elif name == BTTS_MG:
                    for m in ma:
                        for p in m.get("pa", []):
                            side = {"yes": "yes", "no": "no"}.get((p.get("NA") or "").lower())
                            price = _price(p)
                            if side and price:
                                ev.add_quote("btts", side, q(price, p))
                elif name in TOTALS_MG:
                    lines = next((m["pa"] for m in ma if m.get("name") == ""), [])
                    cols = {m.get("name"): m.get("pa", []) for m in ma if m.get("name") in ("Over", "Under")}
                    for i, head in enumerate(lines):
                        key = totals_key(head.get("NA"))
                        if not key:
                            continue
                        for col, side in (("Over", "over"), ("Under", "under")):
                            pa = cols.get(col, [])
                            price = _price(pa[i]) if i < len(pa) else None
                            if price:
                                ev.add_quote(key, side, q(price, pa[i]))
                else:
                    if len(ma) < 2:
                        continue
                    home_pa, away_pa = ma[0].get("pa", []), ma[1].get("pa", [])
                    for hp, ap in zip(home_pa, away_pa):
                        hd = str(hp.get("HD", ""))
                        if "," in hd:          # rozdelená (štvrtinová) čiara
                            continue
                        key = ah_key(hd)
                        try:                   # riadok musí byť tá istá čiara z oboch strán (-1.5 / +1.5)
                            if abs(float(hd) + float(str(ap.get("HD", "")).replace(",", "x"))) > 1e-9:
                                continue
                        except ValueError:
                            continue
                        hpr, apr = _price(hp), _price(ap)
                        if key and hpr and apr:
                            ev.add_quote(key, "home", q(hpr, hp))
                            ev.add_quote(key, "away", q(apr, ap))
        return bool(ev.markets)


class Bet365HockeyDetail(_Base):
    """Hokej: detail každého zápasu do max_hours – trh "3-Way" (riadny čas 1/X/2) a dvojtip, ktoré
    vo výpise líg nie sú (tam je len Money Line s predĺžením). Bližšie zápasy sa obnovujú častejšie;
    max. per_round requestov za kolo (spoločný limit Bet365 1 req/s)."""
    name = "Bet365 hokej detail"
    _log_route = ("pulsescore:bet365", " hokej detail")
    group = "bet365"

    def __init__(self, api_key: str, max_hours: float = 32, per_round: int = 8,
                 near_sec: int = 180, far_sec: int = 600):
        super().__init__(api_key)
        self.max_hours, self.per_round, self.near_sec, self.far_sec = max_hours, per_round, near_sec, far_sec
        self.detail = Bet365Event(api_key, cache_sec=far_sec)
        self._events: dict[str, Event] = {}

    def fetch(self) -> list[Event]:
        data = self._get(SPORT_PATH["ice-hockey"])
        now = datetime.now(timezone.utc)
        lim = now + timedelta(hours=self.max_hours) if self.max_hours else None
        todo = []
        for league in (data or {}).get("leagues", []):
            for raw in league.get("events", []):
                ev = self._event(raw, "icehockey", league.get("leagueName") or league.get("league", ""))
                if ev and ev.start > now and (lim is None or ev.start <= lim) and raw.get("fi"):
                    todo.append((ev.start, str(raw["fi"])))
        todo.sort()
        alive = {fi for _, fi in todo}
        n = 0
        for start, fi in todo:
            refresh = self.near_sec if (start - now).total_seconds() < 3 * 3600 else self.far_sec
            if self.detail.is_cached(fi, "icehockey", max_age=refresh):
                continue
            if n >= self.per_round:
                break
            ev = self.detail.get(fi, "icehockey", max_age=refresh)
            n += 1
            if ev:
                self._events[fi] = ev
            else:
                self._events.pop(fi, None)
        self._events = {k: v for k, v in self._events.items() if k in alive}
        log.info("Bet365 hokej detail: %d zápasov (%d stiahnutých teraz)", len(self._events), n)
        return list(self._events.values())


class Bet365Event(_Base):
    """Čerstvý detail JEDNÉHO zápasu – PulseScore ho má obnovený pár minút, kým výpis ligy býva starý
    20–45 min. Používa sa na overenie surebetu pred odoslaním.
      futbal: GET /events/{fi}   tenis: GET /tennis/events/{fi}   hokej: GET /ice-hockey/events/{fi}"""
    PATHS = {"soccer": "/events/", "tennis": "/tennis/events/", "icehockey": "/ice-hockey/events/"}

    def __init__(self, api_key: str, cache_sec: int = 60):
        super().__init__(api_key)
        self.cache_sec = cache_sec
        self._cache: dict[tuple, tuple[float, Event | None]] = {}
        self._log: list[tuple[float, str]] = []      # (čas, "verify"/"near") – limit overení ráta len overenia

    def fetched_last_minute(self, kind: str = "verify") -> int:
        now = time.time()
        self._log = [x for x in self._log if now - x[0] < 60]
        return sum(1 for t, k in self._log if k == kind)

    def cached(self, fi: str, sport: str) -> tuple[float, Event | None] | None:
        """(kedy stiahnuté, zápas) z pamäte – bez requestu."""
        return self._cache.get((sport, fi))

    def is_cached(self, fi: str, sport: str = "soccer", max_age: float | None = None) -> bool:
        hit = self._cache.get((sport, fi))
        return bool(hit and time.time() - hit[0] < (max_age or self.cache_sec))

    def get(self, fi: str, sport: str = "soccer", max_age: float | None = None, kind: str = "verify") -> Event | None:
        if sport not in self.PATHS:
            return None
        hit = self._cache.get((sport, fi))
        if hit and time.time() - hit[0] < (max_age or self.cache_sec):
            return hit[1]
        self._log.append((time.time(), kind))
        data = self._get(self.PATHS[sport] + str(fi))
        rows = (data or {}).get("data") if isinstance(data, dict) else data
        ev = None
        if rows:
            first = rows[0]
            raw = {"fi": fi, "home": first.get("home"), "away": first.get("away"), "bc": first.get("bc"),
                   "live": first.get("live"), "slug": first.get("slug"), "pd": first.get("pd"),
                   "updatedAtUTC": max((r.get("updatedAtUTC") or 0) for r in rows), "tabs": rows}
            ev = self._event(raw, sport, first.get("league", "").split("||")[-1])
            ok = ev and (Bet365Detail._parse_markets(ev, raw) if sport == "soccer" else self._parse_other(ev, raw))
            if not ok:
                ev = None
        self._cache[(sport, fi)] = (time.time(), ev)
        if len(self._cache) > 500:
            self._cache = {k: v for k, v in self._cache.items() if time.time() - v[0] < max(self.cache_sec, 300)}
        return ev

    @staticmethod
    def _parse_other(ev: Event, raw: dict) -> bool:
        """Tenis: "To Win Match" (víťaz). Hokej: "Game Lines" – stĺpce Money Line (s predĺžením) a Total."""
        upd = (raw.get("updatedAtUTC") or 0) / 1000 or None
        url, fi = link(raw), raw.get("fi")

        def q(price, p):
            return Quote(BOOK, price, url, upd, slip(fi, p.get("ID"), p.get("OD")), fi)
        mgs, mg_upd = {}, {}
        for tab in sorted(raw.get("tabs", []), key=lambda t: -(t.get("updatedAtUTC") or 0)):   # najčerstvejšia záložka
            for mg in tab.get("mg", []):
                if mg.get("name") not in mgs:
                    mgs[mg.get("name")] = mg
                    mg_upd[mg.get("name")] = (tab.get("updatedAtUTC") or 0) / 1000 or upd
        upd = mg_upd.get("To Win Match" if ev.sport == "tennis" else "Game Lines", upd)
        if ev.sport == "tennis" and "To Win Match" in mgs:
            pas = [p for m in mgs["To Win Match"].get("ma", []) for p in m.get("pa", [])]
            if len(pas) == 2:
                from .matcher_names import norm_name
                first_home = norm_name(pas[0].get("NA") or "") != norm_name(ev.away)
                for p, side in zip(pas, ("home", "away") if first_home else ("away", "home")):
                    price = _price(p)
                    if price:
                        ev.add_quote("h2h", side, q(price, p))
        if ev.sport == "icehockey" and "3-Way" in mgs:
            # "3-Way" riadok "Money Line" = výsledok po riadnom hrací čase (1 / Tie / 2), ako Tipsport h2h_regtime
            ma = mgs["3-Way"].get("ma", [])
            if len(ma) == 4:
                labels = [p.get("NA") for p in ma[0].get("pa", [])]
                if "Money Line" in labels:
                    i = labels.index("Money Line")
                    row = [col.get("pa", [])[i] if len(col.get("pa", [])) > i else {} for col in ma[1:]]
                    prices = [_price(p) for p in row]
                    if all(prices) and (ma[2].get("name") or "").lower() in ("tie", "draw"):
                        for p, side, price in zip(row, ("home", "draw", "away"), prices):
                            ev.add_quote("h2h_regtime", side, q(price, p))
        if ev.sport == "icehockey" and "Double Chance" in mgs:
            dcm = {"1X": "1X", "2X": "X2", "X2": "X2", "12": "12"}
            pas = [p for m in mgs["Double Chance"].get("ma", []) for p in m.get("pa", [])]
            got = {dcm[p.get("N2")]: p for p in pas if p.get("N2") in dcm and _price(p)}
            if set(got) == {"1X", "X2", "12"}:
                for side, p in got.items():
                    ev.add_quote("dc", side, q(_price(p), p))
        if ev.sport == "icehockey" and "Game Lines" in mgs:
            cols = {m.get("name"): m.get("pa", []) for m in mgs["Game Lines"].get("ma", [])}
            ml = cols.get("Money Line", [])
            if len(ml) == 2:
                for p, side in zip(ml, ("home", "away")):
                    price = _price(p)
                    if price:
                        ev.add_quote("h2h", side, q(price, p))
            for p in cols.get("Total", []):
                hd = str(p.get("HD") or "").split()
                if len(hd) == 2 and hd[0] in ("O", "U"):
                    key, price = totals_key(hd[1]), _price(p)
                    if key and price:
                        ev.add_quote(key, "over" if hd[0] == "O" else "under", q(price, p))
        return bool(ev.markets)
