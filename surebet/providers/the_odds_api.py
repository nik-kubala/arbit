"""Adaptér pre The Odds API (https://the-odds-api.com).

Výhoda: zadarmo 500 kreditov/mesiac, jednoduché, dobre zdokumentované.
Nevýhoda: nemá Tipsport ani Fortunu SK – na reálne SK stávkovky budeš
potrebovať iný zdroj (pozri README). Na naučenie a testovanie je ideálne.

Kredity: každý request = (počet trhov) x (počet regiónov).
"""
from __future__ import annotations

import logging
from collections import Counter
from datetime import datetime

import requests

from ..ingestion.contract import MATCH, NOT_APPLICABLE, OVERTIME, REGULATION, TOTALS, WINNER, Semantics
from ..ingestion.semantics import SPORTS, engine_market
from ..models import Event, Quote
from . import error_category

log = logging.getLogger(__name__)
BASE = "https://api.the-odds-api.com/v4"

# Významy, ktoré scanner neporovnáva, sa nezverejňujú, ale POČÍTAJÚ (WP3.1/K6): dôvod -> počet.
UNMAPPED: Counter = Counter()

# SPORTS z prostredia je voľný text. Do logu patria len známe športy
# a verejné kľúče súťaží z predvolieb a offline príkladov.
_PUBLIC_SPORT_KEYS = {k: k for k in (
    *SPORTS, "soccer_epl", "soccer_germany_bundesliga", "basketball_euroleague",
    "tennis_atp_paris", "basketball_nba", "icehockey_nhl", "tennis_atp", "handball_germany_bundesliga",
)}


def _log_sport(sport: object) -> str:
    return _PUBLIC_SPORT_KEYS[sport] if type(sport) is str and sport in _PUBLIC_SPORT_KEYS else "–"


def _key(sem: Semantics, sport: str, where: str) -> str | None:
    """Kľúč z engine_market; None = význam scanner neporovnáva (započíta sa, aby nič nezmizlo)."""
    got, why = engine_market(sport, sem)
    if got is None:
        UNMAPPED[f"{sport}|{why} | {where}"] += 1
        return None
    return got



class TheOddsAPI:
    def __init__(self, api_key: str, sports: list[str], regions: str = "eu,uk",
                 markets: str = "h2h"):
        self.api_key = api_key
        self.sports = sports
        self.regions = regions
        self.markets = markets
        self.session = requests.Session()

    def fetch(self) -> list[Event]:
        events: list[Event] = []
        for sport in self.sports:
            try:
                events.extend(self._fetch_sport(sport))
            except requests.RequestException as e:
                # raise_for_status() includes the API key in the URL. A 4xx response is falsy.
                raw_status = e.response.status_code if e.response is not None else None
                status = raw_status if type(raw_status) is int else None
                log.warning("The Odds API [%s]: %s (HTTP %s)", _log_sport(sport), error_category(e), status or "–")
        return events

    def _fetch_sport(self, sport: str) -> list[Event]:
        r = self.session.get(
            f"{BASE}/sports/{sport}/odds",
            params={
                "apiKey": self.api_key,
                "regions": self.regions,
                "markets": self.markets,
                "oddsFormat": "decimal",
                "dateFormat": "iso",
                "includeLinks": "true",
            },
            timeout=20,
        )
        r.raise_for_status()
        remaining = r.headers.get("x-requests-remaining")
        if type(remaining) is not str or not remaining.isascii() or not remaining.isdecimal():
            remaining = "–"
        log.info("%s: zostáva kreditov %s", _log_sport(sport), remaining)
        return [self._parse(raw) for raw in r.json()]

    @staticmethod
    def _parse(raw: dict) -> Event:
        home, away = raw["home_team"], raw["away_team"]
        ev = Event(
            id=raw["id"],
            sport=raw["sport_key"].split("_")[0],
            league=raw.get("sport_title", raw["sport_key"]),
            home=home,
            away=away,
            start=datetime.fromisoformat(raw["commence_time"].replace("Z", "+00:00")),
        )
        sport = ev.sport
        for bm in raw.get("bookmakers", []):
            for mk in bm.get("markets", []):
                if mk["key"] == "h2h":
                    # h2h podľa The Odds API = víťaz celého zápasu: futbal 1X2 po 90 min (s
                    # remízou), hokej/basketbal vrátane predĺženia (dvojcestný), tenis a pod.
                    # bez rozsahu. Remíza mimo futbalu = neštandardný trh -> započíta sa (K1).
                    has_draw = any(oc.get("name", "").lower() == "draw" for oc in mk.get("outcomes", []))
                    if sport == "soccer" or not has_draw:
                        sem = Semantics(WINNER, 3, MATCH, REGULATION) if sport == "soccer" else \
                              Semantics(WINNER, 2, MATCH, OVERTIME if sport in ("icehockey", "basketball")
                                        else NOT_APPLICABLE)
                    else:
                        UNMAPPED[f"{sport}|h2h s remízou mimo futbalu"] += 1
                        continue
                    h2h = _key(sem, sport, "h2h")
                    for oc in mk.get("outcomes", []):
                        link = oc.get("link") or mk.get("link") or bm.get("link")
                        q = Quote(bm["title"], float(oc["price"]), link)
                        name = oc["name"]
                        outcome = ("home" if name == home else
                                   "away" if name == away else
                                   "draw" if name.lower() == "draw" else None)
                        if outcome and h2h:
                            ev.add_quote(h2h, outcome, q)
                elif mk["key"] == "totals":
                    # totals: hokej = góly vrátane predĺženia (totals_), futbal = 90 min; iné športy rozsah
                    # nepoznáme. Celé/štvrtinové čiary páruje arbitrage._line_pairs (len istá výhra).
                    if sport not in ("soccer", "icehockey"):
                        UNMAPPED[f"{sport}|totals bez overeného rozsahu a jednotky"] += 1
                        continue
                    for oc in mk.get("outcomes", []):
                        if oc.get("point") is None:
                            continue
                        sem = Semantics(TOTALS, 2, MATCH, OVERTIME if sport == "icehockey" else REGULATION,
                                        "goals", oc.get("point"))
                        key = _key(sem, sport, "totals")
                        link = oc.get("link") or mk.get("link") or bm.get("link")
                        if key:
                            ev.add_quote(key, oc["name"].lower(),
                                         Quote(bm["title"], float(oc["price"]), link))
        return ev
