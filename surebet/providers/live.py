"""Live (in-play) kurzy cez PulseScore – Tipsport CZ aj Bet365.

Zmapované 3. 11. 2026:
  Tipsport: GET /api/tipsport/live-events?page=N&limit=30
            -> events[]: home, away, sport, league, score{home,away,info}, matchClock{minute,period},
               updatedAt, markets[] (rovnaký formát ako prematch)
  Bet365:   GET /api/v2/bet365/live-events?sport=soccer|tennis|volleyball|esports|basketball
            -> data.events[]: home, away, SS (skóre "1-0"), updatedAtUTC, ma[0] = hlavný trh, pa = výsledky
            Bet365 live cez REST obsahuje len hlavný trh (1X2 / víťaz).

Porovnávame len trhy, ktoré majú v live na oboch stávkovkách rovnaké pravidlá:
  futbal 1X2 (konečný výsledok vrátane už strelených gólov), krížovo 1X2 × dvojitá šanca,
  víťaz zápasu (tenis, volejbal, esporty, stolný tenis).
Live handicap NErobíme – Bet365 ho v live vyhodnocuje od aktuálneho skóre, Tipsport od 0:0.
"""
from __future__ import annotations

import logging
import time
from collections import Counter
from datetime import datetime, timezone

import requests

from . import PulseScorePause, RateLimiter
from ..ingestion.contract import DOUBLE_CHANCE, MATCH, NOT_APPLICABLE, OVERTIME, REGULATION, WINNER, Semantics
from ..ingestion.semantics import engine_market
from ..models import Event, Quote
from .pulsescore import DC, OUTCOME, _parse_time, tipsport_link

log = logging.getLogger(__name__)
TIP = "https://api.pulsescore.net/api/tipsport"
B365 = "https://api.pulsescore.net/api/v2/bet365"

# Významy, ktoré scanner neporovnáva, sa nezverejňujú, ale POČÍTAJÚ (WP3.1/K6): dôvod -> počet.
SCORE_SPORTS = {"soccer", "esports"}   # tu kontrolujeme zhodu skóre medzi stávkovkami
BOOK_UNMAPPED: Counter = Counter()


def _book_key(sem: Semantics, sport: str, book: str, where: str) -> str | None:
    """Kľúč z engine_market pre LIVE knihy (BookLiveWS); None = význam scanner neporovnáva."""
    got, why = engine_market(sport, sem)
    if got is None:
        BOOK_UNMAPPED[f"{sport}|{why} | {book} {where}"] += 1
        return None
    return got


def parse_live_book(raw: dict, sport: str, book: str, prefix: str) -> Event | None:
    """LIVE zápas z PulseScore v tvare Tipsportu pre LIVE_BOOKS (ps3838 a pod.) – WP3.1.

    Rovnaké pravidlá ako TipsportLive._parse (celý zápas vrátane dohraného času; futbal 1X2
    + dvojitá šanca, ostatné športy dvojcestný víťaz), ale kľúče vznikajú z významu
    (Semantics) cez engine_market. TipsportLive/TipsportLiveWS ostáva bez zmeny
    (klasifikácia „unknown“ podľa docs/legacy-provider-inventory.md §2).
    """
    if not raw.get("home") or not raw.get("away"):
        return None
    sc = raw.get("score") or {}
    clock = raw.get("matchClock") or {}
    ev = Event(id=f"{prefix}:{raw.get('eventId')}", sport=sport, league=raw.get("league", ""),
               home=raw["home"], away=raw["away"],
               start=_parse_time(raw["startTime"]) if raw.get("startTime") else datetime.now(timezone.utc),
               live=True,
               score=f"{sc.get('home')}-{sc.get('away')}" if sport in SCORE_SPORTS and sc.get("home") is not None else None,
               clock=(f"{clock['minute']}'" if clock.get("minute") else clock.get("period") or sc.get("info")))
    upd = _parse_time(raw["updatedAt"]).timestamp() if raw.get("updatedAt") else time.time()
    for m in raw.get("markets", []):
        if not m.get("isActive", True) or (m.get("period") or "").upper() != "FULL_TIME":
            continue
        canon = (m.get("canonicalMarket") or "").upper()
        sels = [x for x in m.get("selections", []) if x.get("isActive", True) and x.get("odds")]
        if canon in ("MATCH_RESULT", "MATCH_WINNER", "MONEYLINE"):
            by = {OUTCOME[x["canonicalOutcome"]]: x for x in sels if x.get("canonicalOutcome") in OUTCOME}
            if set(by) == {"home", "draw", "away"}:
                # futbal 1X2 vrátane strelených gólov; 3-cestné mimo futbalu v LIVE dnes scanner
                # nevyhodnocuje (Bet365 live ho nemá) – len sa započíta (K1: parita s predchádzajúcim stavom)
                if sport != "soccer":
                    BOOK_UNMAPPED[f"{sport}|winner 3-way | {canon}"] += 1
                    continue
                sem = Semantics(WINNER, 3, MATCH, REGULATION)
            elif set(by) == {"home", "away"}:
                # dvojcestný víťaz: hokej/basketbal vrátane predĺženia, tenis/esporty bez rozsahu
                sem = Semantics(WINNER, 2, MATCH, OVERTIME if sport in ("icehockey", "basketball")
                                else NOT_APPLICABLE)
            else:
                BOOK_UNMAPPED[f"{sport}|winner {sorted(by)} | {canon}"] += 1
                continue
            key = _book_key(sem, sport, book, canon)
            if not key or key in ev.markets:
                continue
            for side, x in by.items():
                ev.add_quote(key, side, Quote(book, float(x["odds"]), None, upd))
        elif sport == "soccer" and canon == "DOUBLE_CHANCE" and "dc" not in ev.markets:
            dc = _book_key(Semantics(DOUBLE_CHANCE, 3, MATCH, REGULATION), sport, book, canon)
            for x in sels:
                if x.get("canonicalOutcome") in DC and dc:
                    ev.add_quote(dc, DC[x["canonicalOutcome"]], Quote(book, float(x["odds"]), None, upd))
    return ev if ev.markets else None


TIP_SPORTS = {"soccer": "soccer", "tennis": "tennis", "table_tennis": "tabletennis", "table-tennis": "tabletennis",
              "volleyball": "volleyball", "esports": "esports", "basketball": "basketball"}
B365_SPORTS = {"soccer": "soccer", "tennis": "tennis", "volleyball": "volleyball", "esports": "esports",
               "table-tennis": "tabletennis"}
B365_MAIN = {"Fulltime Result", "Match Winner", "Match Winner 2-Way", "Money Line", "To Win", "Winner"}



class _Http:
    key = ""

    def __init__(self, api_key: str):
        self.session = requests.Session()
        self.session.headers.update({"X-Secret": api_key, "Accept": "application/json"})

    def _get(self, url: str, **params):
        for attempt in range(3):
            if attempt:
                time.sleep(1.5 * attempt)
            PulseScorePause.wait()
            RateLimiter.wait(self.key)
            try:
                r = self.session.get(url, params=params, timeout=20)
            except requests.RequestException as e:
                log.warning("Live %s: %s", url, e)
                return None
            if r.status_code == 429:
                if PulseScorePause.note(r):
                    return None
                continue
            if r.status_code != 200:
                log.warning("Live %s: %s %s", url, r.status_code, r.text[:150])
                return None
            return r.json()
        return None


class TipsportLive(_Http):
    key = "tipsport"
    _log_route = (key, " LIVE")
    name = "Tipsport LIVE"
    group = "tipsport"

    def __init__(self, api_key: str, sports: list[str], max_pages: int = 4):
        super().__init__(api_key)
        self.sports = set(sports)
        self.max_pages = max_pages

    def fetch(self) -> list[Event]:
        events: list[Event] = []
        for page in range(1, self.max_pages + 1):
            data = self._get(f"{TIP}/live-events", page=page, limit=30)
            if not data:
                break
            for raw in data.get("events", []):
                sport = TIP_SPORTS.get(raw.get("sport", ""))
                if sport and sport in self.sports:
                    ev = self._parse(raw, sport)
                    if ev:
                        events.append(ev)
            if not data.get("hasNextPage"):
                break
        return events

    @staticmethod
    def _parse(raw: dict, sport: str, book: str = "TipsportCZ", prefix: str = "tiplive") -> Event | None:
        if not raw.get("home") or not raw.get("away"):
            return None
        sc = raw.get("score") or {}
        clock = raw.get("matchClock") or {}
        ev = Event(id=f"{prefix}:{raw.get('eventId')}", sport=sport, league=raw.get("league", ""),
                   home=raw["home"], away=raw["away"],
                   start=_parse_time(raw["startTime"]) if raw.get("startTime") else datetime.now(timezone.utc),
                   live=True,
                   score=f"{sc.get('home')}-{sc.get('away')}" if sport in SCORE_SPORTS and sc.get("home") is not None else None,
                   clock=(f"{clock['minute']}'" if clock.get("minute") else clock.get("period") or sc.get("info")))
        upd = _parse_time(raw["updatedAt"]).timestamp() if raw.get("updatedAt") else time.time()
        link = tipsport_link(raw.get("slug")) if book == "TipsportCZ" else None
        for m in raw.get("markets", []):
            if not m.get("isActive", True) or (m.get("period") or "").upper() != "FULL_TIME":
                continue
            canon = (m.get("canonicalMarket") or "").upper()
            sels = [x for x in m.get("selections", []) if x.get("isActive", True) and x.get("odds")]
            if canon in ("MATCH_RESULT", "MATCH_WINNER", "MONEYLINE"):
                by = {OUTCOME[x["canonicalOutcome"]]: x for x in sels if x.get("canonicalOutcome") in OUTCOME}
                if sport == "soccer" and set(by) != {"home", "draw", "away"}:
                    continue
                if sport != "soccer" and set(by) != {"home", "away"}:
                    continue          # 3-cestné v basketbale = riadny čas, Bet365 live ho nemá
                if "h2h" in ev.markets:
                    continue
                for side, x in by.items():
                    ev.add_quote("h2h", side, Quote(book, float(x["odds"]), link, upd))
            elif sport == "soccer" and canon == "DOUBLE_CHANCE" and "dc" not in ev.markets:
                for x in sels:
                    if x.get("canonicalOutcome") in DC:
                        ev.add_quote("dc", DC[x["canonicalOutcome"]], Quote(book, float(x["odds"]), link, upd))
        return ev if ev.markets else None


class Bet365Live(_Http):
    key = "bet365"
    _log_route = (key, " LIVE")
    name = "Bet365 LIVE"
    group = "bet365"

    def __init__(self, api_key: str, sports: list[str]):
        super().__init__(api_key)
        self.sports = [s for s in sports if s in B365_SPORTS]

    def fetch(self) -> list[Event]:
        events: list[Event] = []
        for sport in self.sports:
            data = (self._get(f"{B365}/live-events", sport=sport) or {}).get("data") or {}
            base_upd = (data.get("updatedAtUTC") or 0) / 1000 or time.time()
            for raw in data.get("events", []) or []:
                ev = self._parse(raw, B365_SPORTS[sport], base_upd)
                if ev:
                    events.append(ev)
        return events

    @staticmethod
    def _parse(raw: dict, sport: str, base_upd: float) -> Event | None:
        if not raw.get("home") or not raw.get("away") or str(raw.get("SU", "0")) == "1":
            return None
        ma = next((m for m in raw.get("ma", []) if m.get("name") in B365_MAIN), None)
        if not ma:
            return None
        prices = []
        for p in ma.get("pa", []):
            try:
                v = float(p.get("decimal") or 0)
            except ValueError:
                v = 0
            if v > 1 and str(p.get("SU", "0")) != "1":
                prices.append(v)
        if sport == "soccer":
            if len(prices) != 3:
                return None
            sides = ("home", "draw", "away")
        else:
            if len(prices) != 2:
                return None
            sides = ("home", "away")
        ss = raw.get("SS") or ""
        score = ss if sport in SCORE_SPORTS and "-" in ss and "," not in ss else None
        upd = (raw.get("updatedAtUTC") or 0) / 1000 or base_upd
        ev = Event(id=f"b365live:{raw.get('fi')}", sport=sport, league=raw.get("league") or raw.get("CT") or "",
                   home=raw["home"], away=raw["away"], start=datetime.now(timezone.utc),
                   live=True, score=score)
        for side, price in zip(sides, prices):
            ev.add_quote("h2h", side, Quote("Bet365", price, None, upd))
        return ev
