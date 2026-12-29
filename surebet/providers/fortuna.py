"""iFortuna.sk – verejné kurzy (prematch), rovnaké endpointy, aké používa ich web. Bez prihlásenia,
max. 1 request/s (RateLimiter "fortuna"). Ak server blokuje (403, CAPTCHA, ne-JSON), len sa to zaloguje
a kurz sa preskočí.

Zmapované 7. 11. 2026 (base https://api.ifortuna.sk/offer):
  GET /structure/api/v1_0/sport/{sportId}/matches?timeFilter=all&pageSize=200&page=N
      -> fixtures[]: id, kind PREMATCH/LIVE, participants[{name, type HOME|AWAY}], startDatetime (ms),
         sportSeoName, categorySeoName, tournamentSeoName, seoName; tournaments[]; pagingInfo.hasNext
  GET /markets/api/v1_0/fixtures/markets/overview?fixtureIds=id1,id2,…   (hlavné trhy, po 20 zápasov)
  GET /markets/api/v1_0/fixture/{fixtureId}/markets                      (všetky trhy zápasu, ~260 kB)

Trhy (overené 7. 11. 2026, len čiary .5 – bez vrátenia stávky):
  futbal  "Výsledok zápasu" [1/0/2] -> h2h · "Výsledok zápasu - dvojtip" [10/02/12] -> dc
          "Počet gólov X.5" [Viac ako / Menej ako] -> totals_X.5
          "Počet gólov v 1. polčase X.5" [+ X.5 / - X.5] -> 1h_totals_X.5
          "Handicap ±X.5" [Tím (±X.5)] -> ah (vlastná čiara každého tímu)
  tenis, volejbal "Víťaz zápasu" [1/2] -> h2h
  hokej   "Výsledok zápasu" [1/0/2] (riadny čas) -> h2h_regtime · "Víťaz zápasu (vrátane predĺženia)" -> h2h
"""
from __future__ import annotations

import logging
import math
import re
import time
from datetime import datetime, timedelta, timezone

import requests

from ..markets import ah_key, totals_key, points_key
from ..models import Event, Quote
from . import RateLimiter

log = logging.getLogger(__name__)
BASE = "https://api.ifortuna.sk/offer"
BOOK = "FortunaSK"

SPORTS = {"ufo:sprt:00": "soccer", "ufo:sprt:0x": "tennis", "ufo:sprt:0w": "icehockey",
          "ufo:sprt:0m": "volleyball"}
OUTCOME = {"1": "home", "0": "draw", "X": "draw", "2": "away"}
DC = {"10": "1X", "1X": "1X", "02": "X2", "X2": "X2", "12": "12"}
WINNER = {"Víťaz zápasu", "Víťaz zápasu (vrátane predĺženia)", "Víťaz zápasu do rozhodnutia"}


def _line(text: str) -> float | None:
    m = re.search(r"([+-]?\s*\d+(?:[.,]\d+)?)\s*\)?\s*$", text or "")
    try:
        return float(m.group(1).replace(" ", "").replace(",", ".")) if m else None
    except ValueError:
        return None


class Fortuna:
    _log_route = ("provider:fortuna", "")
    name = "Fortuna"
    group = "fortuna"

    def __init__(self, sports: list[str] | None = None, max_hours: float = 32, detail_hours: float = 12,
                 detail_max: int = 40, detail_cache_sec: int = 240, min_interval: float = 1.0):
        self.sports = [s for s in (sports or SPORTS) if s in SPORTS]
        self.max_hours, self.detail_hours = max_hours, detail_hours
        self.detail_max, self.detail_cache_sec, self.min_interval = detail_max, detail_cache_sec, min_interval
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json"})
        self._detail: dict[str, tuple[float, list]] = {}    # fixtureId -> (kedy, všetky trhy)
        self._blocked = 0
        self._blocked_at = 0.0

    def _get(self, path: str, **params):
        RateLimiter.wait("fortuna", self.min_interval)        # šetrne: max. 1 request/s
        try:
            r = self.session.get(BASE + path, params=params, timeout=30)
        except requests.RequestException as e:
            log.warning("Fortuna %s: %s", path, e.__class__.__name__)
            return None
        if r.status_code == 404:
            return None
        if r.status_code in (401, 403, 429) or "json" not in r.headers.get("content-type", ""):
            self._blocked += 1
            log.warning("Fortuna %s: odpoveď %s – preskakujem", path, r.status_code)
            return None
        self._blocked = 0
        return r.json()

    # ------------------------------------------------------------------ sťahovanie

    def fetch(self) -> list[Event]:
        horizon = datetime.now(timezone.utc) + timedelta(hours=self.max_hours) if self.max_hours else None
        fixtures = []
        for sid in self.sports:
            for page in range(0, 30):
                if self._blocked >= 3:
                    if not self._blocked_at:
                        self._blocked_at = time.time()
                        log.warning("Fortuna blokuje toto pripojenie (403) – skúsim znova o 30 min")
                    if time.time() - self._blocked_at < 1800:
                        return []
                    self._blocked, self._blocked_at = 0, 0.0
                data = self._get(f"/structure/api/v1_0/sport/{sid}/matches", timeFilter="all", pageSize=200,
                                 page=page)
                if not data:
                    break
                tours = {t.get("id"): t.get("name") for t in data.get("tournaments", [])}
                for f in data.get("fixtures", []):
                    f.setdefault("tournamentName", tours.get(f.get("tournamentId"), ""))
                    if f.get("kind") != "PREMATCH" or not f.get("startDatetime"):
                        continue
                    start = datetime.fromtimestamp(f["startDatetime"] / 1000, tz=timezone.utc)
                    if start <= datetime.now(timezone.utc) or (horizon and start > horizon):
                        continue
                    f["_sport"], f["_start"] = SPORTS[sid], start
                    fixtures.append(f)
                if not (data.get("pagingInfo") or {}).get("hasNext"):
                    break
        overview: dict[str, list] = {}
        for i in range(0, len(fixtures), 20):
            chunk = fixtures[i:i + 20]
            overview.update(self._get("/markets/api/v1_0/fixtures/markets/overview",
                                      fixtureIds=",".join(f["id"] for f in chunk)) or {})
        self._refresh_details(fixtures)
        events = []
        for f in fixtures:
            markets = self._detail.get(f["id"], (0, None))[1] or overview.get(f["id"], [])
            ev = self._parse(f, markets)
            if ev:
                events.append(ev)
        log.info("Fortuna: %d zápasov (%d s detailom všetkých trhov)", len(events),
                 sum(1 for f in fixtures if f["id"] in self._detail))
        return events

    def _refresh_details(self, fixtures: list[dict]) -> None:
        """Všetky trhy (góly, hendikepy…) len pre futbal do detail_hours – najstaršie stiahnuté prvé,
        max. detail_max za kolo (1 request = 1 zápas)."""
        now = time.time()
        soon = datetime.now(timezone.utc) + timedelta(hours=self.detail_hours)
        cand = [f for f in fixtures if f["_sport"] == "soccer" and f["_start"] <= soon]
        cand.sort(key=lambda f: self._detail.get(f["id"], (0, None))[0])
        n = 0
        for f in cand:
            if n >= self.detail_max:
                break
            if now - self._detail.get(f["id"], (0, None))[0] < self.detail_cache_sec:
                continue
            data = self._get(f"/markets/api/v1_0/fixture/{f['id']}/markets")
            if isinstance(data, list):
                self._detail[f["id"]] = (time.time(), data)
            n += 1
        alive = {f["id"] for f in fixtures}
        self._detail = {k: v for k, v in self._detail.items() if k in alive}

    # ------------------------------------------------------------------ parsovanie

    @staticmethod
    def _parse(f: dict, markets: list) -> Event | None:
        parts = {p["type"]: p["name"] for p in f.get("participants", [])}
        if "HOME" not in parts or "AWAY" not in parts:
            return None
        sport = f["_sport"]
        ev = Event(id=f"fortuna:{f['id']}", sport=sport, league=f.get("tournamentName") or "",
                   home=parts["HOME"], away=parts["AWAY"], start=f["_start"])
        link = "https://www.ifortuna.sk/stavkovanie/" + "/".join(
            x for x in (f.get("sportSeoName"), f.get("categorySeoName"), f.get("tournamentSeoName")) if x)

        def q(price):
            return Quote(BOOK, float(price), link)
        home_n, away_n = _norm(parts["HOME"]), _norm(parts["AWAY"])
        for m in markets or []:
            if not isinstance(m, dict):
                continue
            if m.get("isActive") is False or m.get("suspended"):
                continue
            mtype = (m.get("marketTypeName") or m.get("name") or "").strip()
            name = (m.get("name") or "").replace("\xa0", " ").strip()
            outs = []
            for o in m.get("outcomes") or []:
                if not isinstance(o, dict) or not isinstance(o.get("name"), str):
                    continue
                if o.get("isActive") is False or o.get("active") is False or o.get("suspended") \
                        or o.get("displayType", "OPEN") != "OPEN":
                    continue
                try:
                    price = float(o.get("odds") or 0)
                except (TypeError, ValueError, OverflowError):
                    continue
                if math.isfinite(price) and price > 1:
                    outs.append(dict(o, odds=price))
            if not outs:
                continue
            if sport == "soccer" and mtype == "Výsledok zápasu":
                Fortuna._add(ev, "h2h", {OUTCOME.get(o["name"].strip()): o["odds"] for o in outs}, q,
                             {"home", "draw", "away"})
            elif sport == "soccer" and mtype == "Výsledok 1. polčasu":
                Fortuna._add(ev, "1h_h2h", {OUTCOME.get(o["name"].strip()): o["odds"] for o in outs}, q,
                             {"home", "draw", "away"})
            elif sport == "soccer" and mtype == "Výsledok zápasu bez remízy" and len(outs) == 2:
                Fortuna._add(ev, "dnb", {OUTCOME.get(o["name"].strip()): o["odds"] for o in outs}, q, {"home", "away"})
            elif sport == "soccer" and len(outs) == 2 and _norm(mtype) in (home_n + " počet gólov", away_n + " počet gólov") \
                    and home_n != away_n:
                # góly jedného tímu za celý zápas: „<tím> počet gólov 1.5“
                key = totals_key(_line(name))
                if key:
                    Fortuna._add(ev, ("home_" if _norm(mtype) == home_n + " počet gólov" else "away_") + key,
                                 Fortuna._ou(outs), q, {"over", "under"})
            elif sport == "soccer" and mtype == "Výsledok zápasu - dvojtip":
                Fortuna._add(ev, "dc", {DC.get(o["name"].strip()): o["odds"] for o in outs}, q, {"1X", "X2", "12"})
            elif sport == "icehockey" and mtype == "Výsledok zápasu":
                Fortuna._add(ev, "h2h_regtime", {OUTCOME.get(o["name"].strip()): o["odds"] for o in outs}, q,
                             {"home", "draw", "away"})
            elif sport in ("tennis", "volleyball", "icehockey") and mtype in WINNER and len(outs) == 2:
                if sport == "icehockey" and mtype not in ("Víťaz zápasu (vrátane predĺženia)", "Víťaz zápasu do rozhodnutia"):
                    continue
                Fortuna._add(ev, "h2h", {OUTCOME.get(o["name"].strip()): o["odds"] for o in outs}, q,
                             {"home", "away"})
            elif sport == "icehockey" and mtype in ("Počet gólov v zápase", "Počet gólov do rozhodnutia") \
                    and len(outs) == 2:
                # hokej: "v zápase" = riadny čas (rt_), "do rozhodnutia" = s predĺžením (ako Bet365/Tipsport totals_)
                key = totals_key(_line(name))
                if key:
                    Fortuna._add(ev, ("rt_" if mtype == "Počet gólov v zápase" else "") + key, Fortuna._ou(outs), q,
                                 {"over", "under"})
            elif sport == "volleyball" and mtype == "Víťaz 1. setu" and len(outs) == 2:
                Fortuna._add(ev, "set1_h2h", {OUTCOME.get(o["name"].strip()): o["odds"] for o in outs}, q, {"home", "away"})
            elif sport == "volleyball" and mtype == "Počet bodov v zápase" and len(outs) == 2:
                key = points_key(_line(name))
                if key:
                    Fortuna._add(ev, key, Fortuna._ou(outs), q, {"over", "under"})
            elif sport == "volleyball" and mtype.startswith("Počet setov v zápase") and len(outs) == 2:
                key = totals_key(_line(name))
                if key:
                    Fortuna._add(ev, "sets_" + key, Fortuna._ou(outs), q, {"over", "under"})
            elif sport == "icehockey" and mtype in ("Handicap v zápase", "Handicap do rozhodnutia") and len(outs) == 2:
                # výsledky "1 (-0.5)" / "2 (+0.5)"
                prices, home_line = {}, None
                for o in outs:
                    t = o["name"].strip()
                    who = {"1": "home", "2": "away"}.get(t.split(" ")[0])
                    if who:
                        prices[who] = o["odds"]
                        if who == "home":
                            home_line = _line(t)
                key = ah_key(home_line) if home_line is not None else None
                if key and len(prices) == 2:
                    Fortuna._add(ev, ("rt_" if mtype == "Handicap v zápase" else "") + key, prices, q, {"home", "away"})
            elif sport == "volleyball" and mtype.startswith("Handicap setov v zápase") and len(outs) == 2:
                # výsledky "Tím ±1.5"
                prices, home_line = {}, None
                for o in outs:
                    t = o["name"].replace("\xa0", " ").strip()
                    line = _line(t)
                    team = _norm(t[: t.rfind(" ")]) if " " in t else ""
                    who = "home" if team == home_n else "away" if team == away_n else None
                    if who is None or line is None:
                        prices = {}
                        break
                    prices[who] = o["odds"]
                    if who == "home":
                        home_line = line
                key = ah_key(home_line) if home_line is not None else None
                if key and len(prices) == 2:
                    Fortuna._add(ev, "sets_" + key, prices, q, {"home", "away"})
            elif sport == "soccer" and mtype in ("Počet gólov", "Počet gólov v 1. polčase") and len(outs) == 2:
                key = totals_key(_line(name))
                if not key:
                    continue
                if mtype != "Počet gólov":
                    key = "1h_" + key
                side = {}
                for o in outs:
                    t = o["name"].strip()
                    side["over" if t.startswith(("Viac", "+")) else "under" if t.startswith(("Menej", "-"))
                         else None] = o["odds"]
                Fortuna._add(ev, key, side, q, {"over", "under"})
            elif sport == "soccer" and mtype == "Každý z tímov dá gól" and len(outs) == 2:
                Fortuna._add(ev, "btts", {{"Áno": "yes", "Ano": "yes", "Nie": "no"}.get(o["name"].strip()): o["odds"]
                                          for o in outs}, q, {"yes", "no"})
            elif sport == "soccer" and mtype == "Handicap" and len(outs) == 2:
                home_line, prices = None, {}
                for o in outs:
                    t = o["name"].replace("\xa0", " ")
                    team, line = _norm(t.split("(")[0]), _line(t)
                    if line is None:
                        continue
                    who = "home" if team == home_n else "away" if team == away_n else None
                    if who is None:
                        break
                    prices[who] = o["odds"]
                    if who == "home":
                        home_line = line
                key = ah_key(home_line) if home_line is not None else None
                if key and len(prices) == 2:
                    Fortuna._add(ev, key, prices, q, {"home", "away"})
        return ev if ev.markets else None

    @staticmethod
    def _ou(outs: list) -> dict:
        side = {}
        for o in outs:
            t = o["name"].strip()
            side["over" if t.startswith(("Viac", "+")) else "under" if t.startswith(("Menej", "-")) else None] = o["odds"]
        return side

    @staticmethod
    def _add(ev: Event, key: str, prices: dict, q, need: set) -> None:
        prices = {k: v for k, v in prices.items() if k}
        if set(prices) != need or key in ev.markets:
            return
        for outcome, price in prices.items():
            ev.add_quote(key, outcome, q(price))


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").replace("\xa0", " ")).strip().lower()

