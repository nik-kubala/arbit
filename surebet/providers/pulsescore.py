"""PulseScore (https://www.pulsescore.net) – zdroj pre Tipsport (česká verzia!).

Podľa ich dokumentácie (11/2026):
  base:  https://api.pulsescore.net/api/tipsport     auth: hlavička X-Secret
  GET /{sport}/leagues?page=1&limit=30  -> {leagues: [{name, events: [...]}], hasNextPage, ...}
      (max 30 líg na stranu; futbal ≈ 4 strany = všetky zápasy)
  event:     eventId, home, away, league, live, startTime, markets[]
  market:    canonicalMarket (napr. MATCH_RESULT), period (FULL_TIME), isActive, selections[]
  selection: canonicalOutcome (HOME/DRAW/AWAY), odds, isActive

POZOR: sú to kurzy Tipsport.cz. Na Tipsport.sk sa môžu líšiť – pred stávkou vždy over.
  GET /{sport}/leagues/{liga}/events   -> všetky trhy zápasov ligy (over/under, handicap…), 1 request

Šetrenie free limitu: PULSESCORE_MAX_PAGES strán na šport (1 strana = 1 request) + 1 request
na každú ligu v PULSESCORE_DETAIL_LEAGUES (tam sa berú aj over/under a handicapy).
"""
from __future__ import annotations

import logging
import re
import time
import urllib.parse
from datetime import datetime, timezone

import requests

from collections import Counter

from ..ingestion.contract import BTTS, DOUBLE_CHANCE, HANDICAP, MATCH, NOT_APPLICABLE, OVERTIME, REGULATION, \
    TOTALS, WINNER, Semantics
from ..ingestion.semantics import engine_market
from . import PulseScorePause, RateLimiter, error_category, fast_json, pulsescore_book_label
from .. import config
from ..models import Event, Quote

log = logging.getLogger(__name__)
BASE = "https://api.pulsescore.net/api/tipsport"

SPORTS = {"soccer": "soccer", "tennis": "tennis", "basketball": "basketball",
          "table-tennis": "tabletennis", "volleyball": "volleyball", "esports": "esports",
          "ice-hockey": "icehockey", "handball": "handball"}
_SPORT_KEYS = {k: k for k in SPORTS}


def _safe_sport(sport: object) -> str:
    return _SPORT_KEYS[sport] if type(sport) is str and sport in _SPORT_KEYS else "–"


def _safe_book(book: object) -> str:
    return pulsescore_book_label(book) or "neznámy"


def _safe_status(status: object) -> int | str:
    return status if type(status) is int else "–"


def _safe_path(path: object) -> str:
    if type(path) is not str or not path.startswith("/"):
        return "–"
    parts = path[1:].split("/")
    if not parts or type(parts[0]) is not str or parts[0] not in _SPORT_KEYS:
        return "–"
    sport = _SPORT_KEYS[parts[0]]
    if parts[1:] == ["events"]:
        return f"/{sport}/events"
    if len(parts) == 3 and parts[1] == "events" and parts[2]:
        return f"/{sport}/events/<id>"
    if parts[1:] == ["leagues"]:
        return f"/{sport}/leagues"
    if len(parts) == 4 and parts[1] == "leagues" and parts[2] and parts[3] == "events":
        return f"/{sport}/leagues/<league>/events"
    return "–"
DC = {"HOME_DRAW": "1X", "DRAW_AWAY": "X2", "HOME_AWAY": "12"}
HOME_VIEW_BOOKS = {"Cloudbet"}   # ázijský handicap: obe strany s čiarou domácich aj v rebríku čiar
OUTCOME = {"HOME": "home", "DRAW": "draw", "AWAY": "away", "OVER": "over", "UNDER": "under"}
# Celý zápas: riadny čas alebo vrátane predĺženia – WHOLE_MATCH dnes mieša oboje (K1).
# FULL_TIME_INCL_OT / INCLUDING_OVERTIME sú trhy "do rozhodnutia" = OVERTIME rozsah; ostatné = REGULATION.
SCOPE_OT = {"FULL_TIME_INCL_OT", "INCLUDING_OVERTIME"}
WHOLE_MATCH = {"FULL_TIME", "MATCH", "FULL_MATCH", "FULL_TIME_INCL_OT", "INCLUDING_OVERTIME"}

# Významy, ktoré scanner neporovnáva, sa nezverejňujú, ale POČÍTAJÚ (WP3.1/K6): zdroj -> dôvod -> počet.
UNMAPPED: Counter = Counter()


def _key(sem: Semantics, sport: str, where: str) -> str | None:
    """Kľúč z engine_market; None = význam scanner neporovnáva (započíta sa, aby nič nezmizlo)."""
    got, why = engine_market(sport, sem)
    if got is None:
        UNMAPPED[f"{sport}|{sem.family}/{sem.way} {sem.period} {sem.scope}"
                f"{' ' + sem.unit if sem.unit else ''} | {where}"] += 1
        return None
    return got


# Slovenské názvy športov v adrese Tipsport.sk (Tipsport.cz má české: fotbal, stolni-tenis…)
SK_SLUG = (("fotbal-", "futbal-"), ("stolni-tenis-", "stolny-tenis-"), ("lední-hokej-", "hokej-"),
           ("ledni-hokej-", "hokej-"), ("hazena-", "hadzana-"))


def tipsport_link(slug: str | None) -> str | None:
    """Odkaz na zápas na Tipsporte. Kurzy sú z Tipsport.cz, odkaz ide na doménu z TIPSPORT_LINK_DOMAIN
    (predvolene tipsport.sk) – rovnaké číslo zápasu, slovenský názov športu."""
    if not slug:
        return None
    from .. import config
    domain = config.TIPSPORT_LINK_DOMAIN.rstrip("/")
    if domain.endswith(".sk"):
        for cz, sk in SK_SLUG:
            slug = slug.replace("/" + cz, "/" + sk, 1)
    return f"{domain}{slug}"


def _parse_time(v) -> datetime:
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v / 1000 if v > 1e11 else v, tz=timezone.utc)
    return datetime.fromisoformat(str(v).replace("Z", "+00:00"))


class PulseScoreTipsport:
    def __init__(self, api_key: str, sports: list[str] | None = None,
                 page_limit: int = 30, max_pages: int = 4, detail_leagues: list[str] | None = None):
        self.sports = sports or list(SPORTS)
        self.detail_leagues = detail_leagues or []
        self.page_limit = page_limit
        self.max_pages = max_pages
        self.session = requests.Session()
        self.session.headers.update({"X-Secret": api_key, "Accept": "application/json"})

    def _get(self, path: str, **params):
        for attempt in range(4):
            if attempt:
                time.sleep(2.5 * attempt)
            PulseScorePause.wait()            # kľúč pozastavený -> nič neposielať (inak sa pauza predlžuje)
            RateLimiter.wait("tipsport", 1.05 / config.PULSESCORE_RPS)   # max 1 request/s na stávkovku (spoločné s live)
            try:
                r = self.session.get(BASE + path, params=params, timeout=60)
            except requests.RequestException as e:
                log.warning("PulseScore %s: %s", _safe_path(path), error_category(e))
                return None
            if r.status_code == 429:
                if PulseScorePause.note(r):
                    return None               # kľúč pozastavený: vzdať, zdroj ponechá posledné známe zápasy
                continue
            if r.status_code != 200:
                log.warning("PulseScore %s: HTTP %s", _safe_path(path), _safe_status(r.status_code))
                return None
            return fast_json(r)
        log.warning("PulseScore %s: opakovane 429 (iný scanner na rovnakom kľúči?)", _safe_path(path))
        return None

    on_partial = None      # nastaví BackgroundFeed – priebežné zverejnenie dát počas sťahovania

    def _combined(self, main: list[Event]) -> list[Event]:
        by_id = {ev.id: ev for ev in main}
        for evs in self._detail.values():      # detail ligy prepíše hlavné kurzy (má viac trhov)
            for ev in evs:
                by_id[ev.id] = ev
        return list(by_id.values())

    def fetch(self) -> list[Event]:
        if not hasattr(self, "_detail"):
            self._detail: dict[str, list[Event]] = {}
        main = self._fetch_main()
        if self.on_partial:
            self.on_partial(self._combined(main))
        # Detail vybraných futbalových líg: rovnaké zápasy, ale so všetkými trhmi -> prepíše hlavné
        # Liga môže mať predponu športu, napr. "ice-hockey:Česká Tipsport extraliga" (bez predpony = futbal)
        for n_league, league in enumerate(self.detail_leagues, 1):
            sport, _, name = league.rpartition(":") if ":" in league else ("soccer", "", league)
            data = self._get(f"/{sport}/leagues/{urllib.parse.quote(name, safe='')}/events")
            if data is not None:
                self._detail[league] = [ev for ev in (self._parse(r, SPORTS.get(sport, sport))
                                                      for r in data.get("events", [])) if ev]
            log.debug("PulseScore detail: %d zápasov", len(self._detail.get(league, [])))
            if self.on_partial and n_league % 10 == 0:
                self.on_partial(self._combined(main))
        log.info("PulseScore: %d hlavných zápasov, detail %d líg", len(main), len(self.detail_leagues))
        return self._combined(main)

    def _fetch_main(self) -> list[Event]:
        """/{sport}/leagues vracia ligy aj s ich zápasmi a hlavnými kurzami: 30 líg na 1 request."""
        events: list[Event] = []
        for sport in self.sports:
            usable = total = 0
            for page in range(1, self.max_pages + 1):
                data = self._get(f"/{sport}/leagues", page=page, limit=30)
                if not data:
                    break
                for league in data.get("leagues", []):
                    for raw in league.get("events", []):
                        total += 1
                        ev = self._parse(raw, SPORTS.get(sport, sport))
                        if ev:
                            events.append(ev)
                            usable += 1
                if not data.get("hasNextPage"):
                    break
            log.info("PulseScore %s: %d zápasov, použiteľných %d", _safe_sport(sport), total, usable)
        return events

    @staticmethod
    def _parse(raw: dict, sport: str, book: str = "TipsportCZ", prefix: str = "pulsescore") -> Event | None:
        if raw.get("live") or not raw.get("home") or not raw.get("away"):
            return None
        ev = Event(id=f"{prefix}:{raw.get('eventId')}", sport=sport,
                   league=raw.get("league", ""), home=raw["home"], away=raw["away"],
                   start=_parse_time(raw["startTime"]))
        upd = _parse_time(raw["updatedAt"]).timestamp() if raw.get("updatedAt") else None
        link = tipsport_link(raw.get("slug")) if book == "TipsportCZ" else BOOK_LINK.get(book, lambda r: None)(raw)

        ref = str(raw.get("eventId") or "") or None   # ID zápasu u PulseScore – na čerstvé overenie

        # Orbit (burza): odkaz priamo na konkrétny trh, nech netreba hľadať (slug "/customer/sport/1/event/ID")
        orbit = re.match(r"/customer/sport/(\d+)/event/", raw.get("slug") or "") if book.startswith("Orbit") else None
        cur = {"link": link}

        def q(price):
            return Quote(book, float(price), cur["link"], upd, ref=ref, origin="pulsescore")
        for m in raw.get("markets", []):
            if not m.get("isActive", True):
                continue
            if orbit:
                cur["link"] = (f"https://www.orbitxch.com/customer/sport/{orbit.group(1)}/market/{m['marketId']}"
                               if m.get("marketId") else f"https://www.orbitxch.com{raw['slug']}")
            canon = (m.get("canonicalMarket") or "").upper()
            period = (m.get("period") or "").upper()
            if sport == "soccer" and period == "FIRST_HALF":
                # 1. polčas: 1X2 a góly – rovnaké pravidlá vo všetkých stávkovkách (len polčas)
                hs = [x for x in m.get("selections", [])
                      if x.get("canonicalOutcome") in OUTCOME and x.get("isActive", True) and x.get("odds")]
                if canon == "MATCH_RESULT":
                    by = {OUTCOME[x["canonicalOutcome"]]: x for x in hs}
                    if set(by) == {"home", "draw", "away"}:
                        key = _key(Semantics(WINNER, 3, "half1", REGULATION), sport, canon)
                        if key and key not in ev.markets:
                            for outcome, x in by.items():
                                ev.add_quote(key, outcome, q(x["odds"]))
                elif canon == "OVER_UNDER":
                    for x in hs:
                        if OUTCOME[x["canonicalOutcome"]] not in ("over", "under"):
                            continue
                        key = _key(Semantics(TOTALS, 2, "half1", REGULATION, "goals", x.get("line")),
                                   sport, canon)
                        if key:
                            ev.add_quote(key, OUTCOME[x["canonicalOutcome"]], q(x["odds"]))
                continue
            if period not in WHOLE_MATCH:
                UNMAPPED[f"{sport}|period {period or 'bez'} {canon}"] += 1
                continue
            sels = [x for x in m.get("selections", [])
                    if x.get("canonicalOutcome") in OUTCOME and x.get("isActive", True) and x.get("odds")]
            # Rozsah celého zápasu (K1): INCL_OT/INCLUDING_OVERTIME = vrátane predĺženia,
            # ostatné "celé zápasy" = riadny čas. Doteraz sa obe varianty miešali v jednom kľúči.
            scope = OVERTIME if period in SCOPE_OT else REGULATION
            do_roz = "do rozhodnut" in (m.get("rawName") or "").lower()
            if sport == "icehockey" and do_roz:
                # "do rozhodnutí" = vrátane predĺženia a nájazdov (ako Money Line / Total na Bet365)
                if canon == "OVER_UNDER":
                    for x in sels:
                        if OUTCOME[x["canonicalOutcome"]] not in ("over", "under"):
                            continue
                        key = _key(Semantics(TOTALS, 2, MATCH, OVERTIME, "goals", x.get("line")),
                                   sport, canon)
                        if key:
                            ev.add_quote(key, OUTCOME[x["canonicalOutcome"]], q(x["odds"]))
                elif {x["canonicalOutcome"] for x in sels} == {"HOME", "AWAY"} and "h2h" not in ev.markets:
                    key = _key(Semantics(WINNER, 2, MATCH, OVERTIME), sport, canon)
                    if key:
                        for x in sels:
                            ev.add_quote(key, OUTCOME[x["canonicalOutcome"]], q(x["odds"]))
                continue
            if sport == "icehockey" and canon == "OVER_UNDER" and book == "TipsportCZ":
                # Tipsport: hokej bez "do rozhodnutí" = riadny čas (60 min) -> rt_totals_ (nemiešať s
                # totals_ s predĺžením). Ostatné knihy bez označenia: rozsah neznámy -> započíta sa.
                for x in sels:
                    if OUTCOME[x["canonicalOutcome"]] not in ("over", "under"):
                        continue
                    key = _key(Semantics(TOTALS, 2, MATCH, scope, "goals", x.get("line")), sport, canon)
                    if key:
                        ev.add_quote(key, OUTCOME[x["canonicalOutcome"]], q(x["odds"]))
                continue
            if canon in ("MATCH_RESULT", "MATCH_WINNER", "MONEYLINE"):
                by = {OUTCOME[x["canonicalOutcome"]]: x for x in sels}
                if "draw" in by and set(by) == {"home", "draw", "away"}:
                    # trojcestný výsledok: futbal = 90 min, inak riadny čas (hokej, basketbal, hádzaná)
                    sem = Semantics(WINNER, 3, MATCH, scope)
                elif set(by) == {"home", "away"} and sport != "soccer":
                    if sport == "icehockey" and book in ("TipsportCZ", "TipsportSK"):
                        # 10. 11.: Tipsport hokej bez „do rozhodnutí“ v názve = riadny čas / bez remízy,
                        # NIE s predĺžením (Toronto 3.29 vs. Niké 1.61 -> falošné surebety). Len explicitné.
                        continue
                    # dvojcestný víťaz mimo futbalu = vrátane predĺženia (ako Money Line na Bet365)
                    sem = Semantics(WINNER, 2, MATCH, OVERTIME if sport in ("icehockey", "basketball")
                                    else NOT_APPLICABLE)
                else:
                    UNMAPPED[f"{sport}|{canon} výsledky {sorted(by)}"] += 1
                    continue
                key = _key(sem, sport, canon)
                if key is None or key in ev.markets:
                    continue
                for outcome, x in by.items():
                    ev.add_quote(key, outcome, q(x["odds"]))
            elif sport in ("soccer", "icehockey") and canon == "DOUBLE_CHANCE":   # hokej: riadny čas
                dc_key = _key(Semantics(DOUBLE_CHANCE, 3, MATCH, scope), sport, canon)
                if dc_key:
                    for x in m.get("selections", []):
                        if x.get("canonicalOutcome") in DC and x.get("isActive", True) and x.get("odds"):
                            ev.add_quote(dc_key, DC[x["canonicalOutcome"]], q(x["odds"]))
            elif sport == "soccer" and canon == "BOTH_TEAMS_TO_SCORE" and m.get("line") in (1, None) \
                    and period == "FULL_TIME":
                btts_key = _key(Semantics(BTTS, 2, MATCH, REGULATION), sport, canon)
                if btts_key:
                    for x in m.get("selections", []):
                        side = {"YES": "yes", "NO": "no"}.get(x.get("canonicalOutcome"))
                        if side and x.get("isActive", True) and x.get("odds"):
                            ev.add_quote(btts_key, side, q(x["odds"]))
            elif sport == "soccer" and canon == "OVER_UNDER":
                for x in sels:
                    if OUTCOME[x["canonicalOutcome"]] not in ("over", "under"):
                        continue
                    key = _key(Semantics(TOTALS, 2, MATCH, scope, "goals", x.get("line")), sport, canon)
                    if key:
                        ev.add_quote(key, OUTCOME[x["canonicalOutcome"]], q(x["odds"]))
            elif sport == "soccer" and canon == "ASIAN_HANDICAP":
                lines = {OUTCOME[x["canonicalOutcome"]]: float(x["line"]) for x in sels
                         if x.get("line") is not None and OUTCOME[x["canonicalOutcome"]] in ("home", "away")}
                # Väčšina stávkoviek: hostia majú vlastnú čiaru (domáci -1.5 / hostia +1.5).
                # Niektoré (BC.Game): obe strany majú čiaru domácich (-1 / -1, popis "Hostia (+1)").
                home_view = len(lines) == 2 and lines["home"] != 0 and abs(lines["home"] - lines["away"]) < 1e-9
                if home_view is False and len(lines) == 1 and "away" in lines:
                    m_raw = re.search(r"\(([+-]?\d+(?:\.\d+)?)\)", next((x.get("rawName") or "") for x in sels))
                    home_view = bool(m_raw) and abs(float(m_raw.group(1)) + lines["away"]) < 1e-9
                # Burza (Orbit): celý rebrík čiar v jednom trhu (viac výberov na stranu) = vždy vlastná čiara
                per_side = [OUTCOME[x["canonicalOutcome"]] for x in sels if x.get("line") is not None]
                if max((per_side.count(sd) for sd in ("home", "away")), default=0) > 1:
                    home_view = False
                # Cloudbet: celý rebrík čiar, ale VŽDY z pohľadu domácich (oficiálna dokumentácia Cloudbet API:
                # "handicap refers to the home team value and is inverted on the away side"). 9. 11. backtest:
                # obrátené čiary hostí dávali ~25 % "surebety" Cloudbet vs. všetky ostatné (763 z 831).
                if book in HOME_VIEW_BOOKS:
                    home_view = True
                for x in sels:
                    side = OUTCOME[x["canonicalOutcome"]]
                    if side not in lines or x.get("line") is None:
                        continue
                    own = float(x["line"])
                    home_line = own if side == "home" or home_view else -own
                    key = _key(Semantics(HANDICAP, 2, MATCH, scope, "goals", home_line), sport, canon)
                    if key:
                        ev.add_quote(key, side, q(x["odds"]))
            else:
                UNMAPPED[f"{sport}|{canon}"] += 1
        drop_stale_dc(ev)
        return ev if ev.markets else None


# Ďalšie stávkovky z PulseScore v rovnakom formáte ako Tipsport: GET /api/{book}/{sport}/events?page=N&limit=30
# (všetky zápasy so všetkými trhmi). Overené 4. 11. 2026 – vek kurzov: ps3838 ~0,5 min, melbet ~0,5,
# thunderpick ~0,4, bcgame ~1,5, stake ~7, cloudbet ~56 min (!).
BOOK_NAMES = {"tipsport": "TipsportCZ", "ps3838": "Pinnacle (PS3838)", "stake": "Stake", "cloudbet": "Cloudbet", "bcgame": "BC.Game",
              "melbet": "Melbet", "thunderpick": "Thunderpick", "fanduel": "FanDuel", "draftkings": "DraftKings",
              "kalshi": "Kalshi", "polymarket": "Polymarket (PS)"}
BOOK_NAMES.update({"orbitxch": "Orbit (Betfair)", "bfb247": "BFB247 (Betfair)"})
BOOK_NAMES.update({"betonline": "BetOnline", "bovada": "Bovada", "1xbet": "1xBet"})
# Regionálne trhy (regional.py) – slugy overené 10. 11. 2026 v dokumentácii PulseScore (/api/<slug>/doc-json)
BOOK_NAMES.update({
    "willhill": "William Hill", "ladbrokes": "Ladbrokes", "paddypower": "Paddy Power", "betfred": "Betfred", "skybet": "Sky Bet",
    "betfair-sb": "Betfair Sportsbook", "betmgm-couk": "BetMGM (UK)", "10bet": "10Bet (UK)", "betway": "Betway",
    "starsports": "Star Sports", "netbet": "NetBet", "unibet-uk": "Unibet UK", "fitzdares-uk": "Fitzdares (UK)",
    "888sport-uk": "888sport (UK)", "boylesports-uk": "BoyleSports (UK)",
    "betmgm": "BetMGM (US)", "betrivers": "BetRivers", "hardrock": "Hard Rock Bet", "betparx": "BetPARX", "borgata": "Borgata",
    "unibetau": "Unibet AU", "sportsbet-com-au": "Sportsbet AU", "betright": "BetRight", "tab": "TAB (AU)",
    "ladbrokes-au": "Ladbrokes (AU)", "betdeluxe-au": "BetDeluxe (AU)", "betr-au": "Betr (AU)",
    "betano-de": "Betano (DE)", "admiralbet-de": "AdmiralBet (DE)", "neobet": "NEO.bet", "merkur": "Merkur Bets",
    "betathome": "Bet-at-home", "bwin-de": "Bwin (DE)", "winamax-de": "Winamax (DE)", "interwetten-de": "Interwetten (DE)",
    "tipwin-de": "Tipwin (DE)",
    "bwin": "Bwin", "betmgm-nl": "BetMGM (NL)", "chance": "Chance", "mozzart": "Mozzart", "winamax-es": "Winamax (ES)",
    "betano-cz": "Betano (CZ)",
    "betclic": "Betclic", "unibet-fr": "Unibet FR", "winamax": "Winamax", "pmu": "PMU",
    "sisal": "Sisal", "eplay24-it": "Eplay24 (IT)", "eurobet-it": "Eurobet (IT)", "betpoint-it": "Betpoint (IT)",
    "planetwin365-it": "Planetwin365 (IT)"})
BOOK_NAMES["fortuna-sk"] = "FortunaSK"  # rovnaká identita ako vlastný zber, nie ďalšia stávkovka
BOOK_NAMES["doxxbet-sk"] = "DOXXbet"    # 10. 11.: DOXXbet je na PulseScore, identita ako zo zberu z Chrome
BOOK_NAMES["nike-sk"] = "NikeSK"       # 13. 11.: Niké je na PulseScore, identita ako zo zberu z Chrome
SK_BOOKS = ("fortuna-sk", "doxxbet-sk", "nike-sk")  # stávkovky s rovnakou schémou (canonicalMarket/period), parser fortuna_pulsescore


def parse_sk(book: str, raw: dict, sport: str):
    from . import fortuna_pulsescore as fp
    return {"fortuna-sk": fp.parse_fortuna, "doxxbet-sk": fp.parse_doxxbet, "nike-sk": fp.parse_nike}[book](raw, sport)
BOOK_LINK: dict = {}          # odkazy na zápas zatiaľ nepoznáme (slug nie je pri všetkých)
EXCHANGES = {"orbitxch", "bfb247"}
RATE = {"ps3838": 0.36, "doxxbet-sk": 0.36, "chance": 0.36}   # PS3838, DOXXbet aj Chance povoľujú 3 requesty/s (doc-json Chance, 10. 11.), ostatné 1/s


def exchange_prices(raw: dict, commission: float, min_liquidity: float) -> dict:
    """Burza (back/lay): kurz = najlepší BACK s dostatočnou likviditou, po odpočítaní provízie z výhry:
    efektívny kurz = 1 + (kurz − 1) · (1 − provízia). Ceny s malým objemom a pozastavené sa vyhodia."""
    for m in raw.get("markets", []):
        keep = []
        for x in m.get("selections", []):
            back = (x.get("back") or [{}])[0]
            price, liq = float(back.get("price") or 0), float(back.get("liquidity") or 0)
            if x.get("suspended") or price <= 1.01 or liq < min_liquidity:
                continue
            keep.append(dict(x, odds=round(1 + (price - 1) * (1 - commission), 4)))
        m["selections"] = keep
    return raw


DC_MAX_OVER_FAIR = 0.05   # dvojitá šanca smie byť najviac 5 % nad férovou cenou z vlastného 1X2 tej istej stávkovky


def drop_stale_dc(ev) -> bool:
    """Dvojitá šanca musí sedieť s 1X2 tej istej stávkovky. 9. 11. backtest: Cloudbet Maldonado – Nacional mal 1X2
    4.8 / 4.05 / 1.49 (X2 férovo ~1.23), ale X2 1.41 (+15 %) – zamrznutý trh dvojitej šance -> 6 falošných 10–13 %
    „surebetov“ 1 vs X2 so všetkými krypto stávkovkami. Bežne je dvojitá šanca POD férovou cenou (marža)."""
    h, dc = ev.markets.get("h2h") or {}, ev.markets.get("dc") or {}
    if not dc or not all(h.get(o) for o in ("home", "draw", "away")):
        return False
    inv = {o: 1 / h[o][0].price for o in ("home", "draw", "away")}
    total = sum(inv.values())
    pairs = {"1X": ("home", "draw"), "X2": ("draw", "away"), "12": ("home", "away")}
    for k, (a, b) in pairs.items():
        if dc.get(k):
            price = dc[k][0].price
            fair = total / (inv[a] + inv[b])
            # (1) nemožné: „a alebo b“ nesmie platiť viac ako samotné a / samotné b
            # (2) dvojitá šanca s favoritom (férovo < 2.0) nad férovou cenou = zamrznutý trh. Pri dvoch outsideroch
            #     (Guinea – Eritrea X2 4.8 pri 6 / 13) stávkovky maržu rozkladajú inak – tam nekontrolovať (záznam 9. 11.:
            #     Bovada/Melbet takéto zdravé trhy inak padali).
            if price > min(1 / inv[a], 1 / inv[b]) + 1e-9 or (fair < 2.0 and price > fair * (1 + DC_MAX_OVER_FAIR)):
                del ev.markets["dc"]
                return True
    return False


class PulseScoreBook:
    """Ľubovoľná stávkovka z PulseScore cez /{sport}/events – všetky zápasy so všetkými trhmi.
    Používa sa aj pre Tipsport (rýchlejšie a úplnejšie ako ligy + detaily líg)."""
    on_partial = None      # nastaví BackgroundFeed – priebežné zverejnenie po stranách

    def __init__(self, api_key: str, book: str, sports: list[str], max_pages: int = 60,
                 near_hours: float = 0, far_every: int = 1, max_hours: float = 0,
                 far_interval_sec: float = 0):
        self.book, self.max_pages = book, max_pages
        self.max_hours = max_hours        # zápasy ďalej ako X hodín vôbec nesťahovať (0 = všetky)
        # Priorita blízkych zápasov: strany sú zoradené podľa začiatku. Zápasy do near_hours sa sťahujú
        # každé kolo, vzdialenejšie len každé far_every-té kolo (0 / 1 = vždy všetko).
        self.near_hours, self.far_every, self._cycle = near_hours, max(1, far_every), 0
        self.far_interval_sec = max(0, far_interval_sec)
        self._last_full = None
        self._far_retry_after = 0.0
        self.name = BOOK_NAMES.get(book, book)
        self.group = f"ps-{book}"          # vlastný limit requestov – sťahuje sa súbežne s ostatnými
        self._known: dict[str, Event] = {}  # posledné známe zápasy (počas sťahovania ostávajú platné)
        self.sports = [x for x in sports if x in SPORTS
                       and (book not in SK_BOOKS or x in ("soccer", "tennis", "ice-hockey", "volleyball"))]
        self.session = requests.Session()
        self.session.headers.update({"X-Secret": api_key, "Accept": "application/json"})

    def _get(self, path: str, **params):
        for attempt in range(4):
            if attempt:
                time.sleep(2.5 * attempt)
            PulseScorePause.wait()
            RateLimiter.wait(self.book, RATE.get(self.book, 1.05) / config.PULSESCORE_RPS)
            try:
                r = self.session.get(f"https://api.pulsescore.net/api/{self.book}{path}", params=params, timeout=90)
            except requests.RequestException as e:
                log.warning("%s %s: %s", _safe_book(self.book), _safe_path(path), error_category(e))
                return None
            if r.status_code == 429:
                self._last_status = 429
                if PulseScorePause.note(r):
                    return None
                continue
            self._last_status = r.status_code
            if r.status_code != 200:
                log.warning("%s %s: HTTP %s", _safe_book(self.book), _safe_path(path), _safe_status(r.status_code))
                return None
            return fast_json(r)
        return None

    _last_status = 0

    def fetch(self) -> list[Event]:
        fresh: dict[str, Event] = {}
        pages, complete = 0, True
        self._cycle += 1
        now = time.time()
        if self.far_interval_sec and self.near_hours:
            full = now >= self._far_retry_after and (self._last_full is None
                    or now - self._last_full >= self.far_interval_sec)
        else:
            full = not self.near_hours or self.far_every <= 1 or self._cycle % self.far_every == 1
        cutoff = now + self.near_hours * 3600
        horizon = now + self.max_hours * 3600 if self.max_hours else float("inf")
        self._known = {k: e for k, e in self._known.items() if now < e.start.timestamp() <= horizon}
        reached: dict[str, float] = {}          # šport -> začiatok posledného stiahnutého zápasu (blízke kolo)
        skip = self.__dict__.setdefault("_skip_until", {})
        from .. import tap as _tap
        tap_pages = [] if _tap.due(self.book, now) else None
        for sport in self.sports:
            n = 0
            if now < skip.get(sport, 0):
                continue                  # stávkovka/šport na PulseScore neexistuje (404) – skúsiť o hodinu
            for page in range(1, self.max_pages + 1):
                self._last_status = 0
                data = self._get(f"/{sport}/events", page=page, limit=30)
                if not data:
                    if self._last_status == 404:
                        skip[sport] = now + 3600
                        log.warning("%s %s: PulseScore 404 – vynechávam na 1 h (zlý názov stávkovky/šport?)",
                                    _safe_book(self.book), _safe_sport(sport))
                    complete = False      # strana zlyhala – zvyšok športu ostane z minulého cyklu
                    break
                if not isinstance(data, dict) or not isinstance(data.get("events"), list):
                    complete = False
                    log.warning("%s %s: neplatná štruktúra strany %d", _safe_book(self.book), _safe_sport(sport), page)
                    break
                if tap_pages is not None:
                    tap_pages.append([sport, page, data])
                starts = []
                retired = False
                for raw in data["events"]:
                    try:
                        if not isinstance(raw, dict) or not raw.get("eventId"):
                            raise ValueError("chýba eventId")
                        event_start = _parse_time(raw["startTime"])
                        if event_start.tzinfo is None:
                            raise ValueError("čas nemá časové pásmo")
                        starts.append(event_start.timestamp())
                        if self.book in EXCHANGES:
                            raw = exchange_prices(raw, config.EXCHANGE_COMMISSION, config.EXCHANGE_MIN_LIQUIDITY)
                        if self.book in SK_BOOKS:
                            ev = parse_sk(self.book, raw, SPORTS[sport])
                        else:
                            ev = PulseScoreTipsport._parse(raw, SPORTS[sport], self.name, f"ps-{self.book}")
                    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
                        complete = False
                        log.warning("%s %s: preskakujem chybný záznam na strane %d", _safe_book(self.book), _safe_sport(sport), page)
                        continue
                    known_id = f"ps-{self.book}:{raw['eventId']}"
                    # API už tento zápas ukázalo bez aktívnych trhov / ako live: nesmie sa vrátiť
                    # zo starej cache len preto, že ďalšia strana alebo iný šport neskôr zlyhali.
                    previous = self._known.pop(known_id, None) or fresh.get(known_id)
                    fresh.pop(known_id, None)
                    if ev and not raw.get("live") and now < ev.start.timestamp() <= horizon:
                        fresh[ev.id] = ev
                        n += 1
                    elif previous is not None:
                        retired = True
                pages += 1
                if self.on_partial and (pages % 5 == 0 or retired):
                    # priebežne: nové strany + zatiaľ neobnovené zápasy z minulého cyklu
                    self.on_partial(list({**self._known, **fresh}.values()))
                if not data.get("hasNextPage"):
                    reached[SPORTS[sport]] = float("inf")
                    break
                if not starts:
                    complete = False
                    break  # neplatnú/prázdnu stranu s hasNext nepreháňať cez celý limit strán
                if starts and min(starts) > horizon:   # strany sú podľa začiatku – ďalej už len vzdialené
                    reached[SPORTS[sport]] = float("inf")
                    break
                if not full:
                    last = max((_parse_time(r["startTime"]).timestamp() for r in data.get("events", [])
                                if r.get("startTime")), default=0)
                    reached[SPORTS[sport]] = last
                    if last > cutoff:
                        break                 # ďalej sú vzdialené zápasy – tie v tomto kole nie
            else:
                complete = False              # limit strán nie je úspešné úplné kolo
            log.info("%s %s: %d zápasov%s", _safe_book(self.book), _safe_sport(sport), n, "" if full else " (blízke)")
        if tap_pages:
            _tap.save(self.book, self.name, now, tap_pages, full, complete)
        if complete and full:
            self._known = fresh               # úplný cyklus: skončené zápasy vypadnú
            self._last_full = time.time()
            self._far_retry_after = 0.0
        elif complete:
            # blízke kolo: vzdialené zápasy (za poslednou stiahnutou stranou) ostávajú z minula
            keep = {k: e for k, e in self._known.items() if e.start.timestamp() >= reached.get(e.sport, 0)}
            self._known = {**keep, **fresh}
        else:
            self._known = {**self._known, **fresh}
            log.warning("%s: niektoré strany zlyhali – nechávam posledné známe zápasy", _safe_book(self.book))
            if full:
                self._far_retry_after = time.time() + 60  # neblokovať blízke kolá opakovaným plným pokusom
        return list(self._known.values())


API_SPORT = {v: k for k, v in SPORTS.items()}      # náš šport -> cesta v API ("icehockey" -> "ice-hockey")
BOOK_KEYS = {v: k for k, v in BOOK_NAMES.items()}  # "TipsportCZ" -> "tipsport"


class PulseScoreEventDetail:
    """Čerstvý kurz jedného zápasu: GET /api/{book}/{sport}/events/{id} (1 request, rovnaký limit 1/s
    ako sťahovanie strán – ide cez spoločný RateLimiter). Krátka pamäť, aby sa ten istý zápas
    nesťahoval v každom skene."""

    def __init__(self, api_key: str, cache_sec: float = 20):
        self.api_key, self.cache_sec = api_key, cache_sec
        self._books: dict[str, PulseScoreBook] = {}
        self._cache: dict[tuple, tuple[float, Event | None]] = {}

    def get(self, bookmaker: str, sport: str, eid: str):
        """Event = čerstvé kurzy · None = zápas už nie je v ponuke (začal/zrušený) · False = request zlyhal."""
        book, path_sport = BOOK_KEYS.get(bookmaker), API_SPORT.get(sport)
        if not book or not path_sport or not eid:
            return False
        key = (book, eid)
        hit = self._cache.get(key)
        if hit and time.time() - hit[0] < self.cache_sec:
            return hit[1]
        client = self._books.get(book) or self._books.setdefault(book, PulseScoreBook(self.api_key, book, []))
        data = client._get(f"/{path_sport}/events/{eid}")
        if data is None:
            return False                       # chyba siete / limit – nechaj pôvodné kurzy
        raw = data.get("data")
        ev = None
        if raw:
            if book in EXCHANGES:
                from .. import config
                raw = exchange_prices(raw, config.EXCHANGE_COMMISSION, config.EXCHANGE_MIN_LIQUIDITY)
            if book in SK_BOOKS:
                ev = parse_sk(book, raw, sport)
            else:
                ev = PulseScoreTipsport._parse(raw, sport, bookmaker, f"ps-{book}")
        self._cache[key] = (time.time(), ev)
        if len(self._cache) > 2000:
            self._cache = {k: v for k, v in self._cache.items() if time.time() - v[0] < self.cache_sec}
        return ev

