"""Adaptér pre The Odds API (https://the-odds-api.com).

Výhoda: zadarmo 500 kreditov/mesiac, jednoduché, dobre zdokumentované.
Nevýhoda: nemá Tipsport ani Fortunu SK – na reálne SK stávkovky budeš
potrebovať iný zdroj (pozri README). Na naučenie a testovanie je ideálne.

Kredity: každý request = (počet trhov) x (počet regiónov).
"""
from __future__ import annotations

import logging
from datetime import datetime

import requests

from ..models import Event, Quote

log = logging.getLogger(__name__)
BASE = "https://api.the-odds-api.com/v4"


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
                log.warning("Chyba pri %s: %s", sport, e)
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
        log.info("%s: zostáva kreditov %s", sport, r.headers.get("x-requests-remaining"))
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
        for bm in raw.get("bookmakers", []):
            for mk in bm.get("markets", []):
                for oc in mk.get("outcomes", []):
                    link = oc.get("link") or mk.get("link") or bm.get("link")
                    q = Quote(bm["title"], float(oc["price"]), link)
                    if mk["key"] == "h2h":
                        name = oc["name"]
                        outcome = ("home" if name == home else
                                   "away" if name == away else
                                   "draw" if name.lower() == "draw" else None)
                        if outcome:
                            ev.add_quote("h2h", outcome, q)
                    elif mk["key"] == "totals" and "point" in oc:
                        ev.add_quote(f"totals_{oc['point']}", oc["name"].lower(), q)
        return ev
