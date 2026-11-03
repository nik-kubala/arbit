"""Tipsport.sk – verejné kurzy (prematch), rovnaký endpoint, aký používa ich web.

Zmapované 3. 11. 2026:
  POST https://www.tipsport.sk/rest/offer/v2/offer?limit=N
  body: {"type": "SUPERSPORT", "id": <superSportId>, "limit": N, "order": "DATESTART", ...}
  odpoveď: offerSuperSports[].tabs[].offerCompetitionAnnuals[].matches[]
           match.oppRows[0].oppsTab[i] zodpovedá competitionAnnual.oppHeaders[i]
           ("1" domáci, "0" remíza, "2" hostia, "10"/"02" dvojitá šanca – ignorujeme)

Ak server odpovie blokovaním (403, CAPTCHA, ne-JSON), adaptér to len zaloguje
a vráti prázdny zoznam. Ochranu proti botom zámerne neobchádza.
"""
from __future__ import annotations

import logging
from datetime import datetime

import requests

from ..models import Event, Quote

log = logging.getLogger(__name__)
URL = "https://www.tipsport.sk/rest/offer/v2/offer"
BASE = "https://www.tipsport.sk"

# superSportId na Tipsporte -> názov športu v scanneri
SPORTS = {16: "soccer", 43: "tennis", 7: "basketball", 40: "tabletennis"}
OUTCOME = {"1": "home", "0": "draw", "2": "away"}


class Tipsport:
    def __init__(self, sport_ids: list[int] | None = None, limit: int = 300):
        self.sport_ids = sport_ids or list(SPORTS)
        self.limit = limit
        self.session = requests.Session()
        self.session.headers.update({"Content-Type": "application/json",
                                     "Accept": "application/json"})

    def fetch(self) -> list[Event]:
        events: list[Event] = []
        for sid in self.sport_ids:
            try:
                events.extend(self._fetch_sport(sid))
            except requests.RequestException as e:
                log.warning("Tipsport %s: %s", sid, e)
        return events

    def _fetch_sport(self, sid: int) -> list[Event]:
        body = {"results": False, "highlightAnyTime": False, "limit": self.limit,
                "order": "DATESTART", "type": "SUPERSPORT", "id": sid,
                "matchViewFilters": [], "withLive": False}
        r = self.session.post(URL, params={"limit": self.limit}, json=body, timeout=20)
        if r.status_code != 200 or "json" not in r.headers.get("content-type", ""):
            log.warning("Tipsport %s: odpoveď %s – možno blokované, preskakujem", sid, r.status_code)
            return []
        return list(self._parse(r.json(), SPORTS.get(sid, str(sid))))

    @staticmethod
    def _parse(data: dict, sport: str):
        for ss in data.get("offerSuperSports", []):
            for tab in ss.get("tabs", [])[:1]:            # prvá záložka = víťaz zápasu
                for ca in tab.get("offerCompetitionAnnuals", []):
                    headers = ca.get("oppHeaders", [])
                    for m in ca.get("matches") or []:
                        home, away = m.get("participantHome"), m.get("participantVisiting")
                        if not home or not away or not m.get("oppRows"):
                            continue
                        ev = Event(
                            id=f"tipsport:{m['id']}", sport=sport,
                            league=ca.get("name", ""), home=home, away=away,
                            start=datetime.fromisoformat(m["dateClosed"]),
                        )
                        link = BASE + m["url"] if m.get("url") else None
                        opps = m["oppRows"][0].get("oppsTab", [])
                        has_draw = any(o and h == "0" for h, o in zip(headers, opps))
                        # Remíza mimo futbalu = výsledok v riadnom čase -> iný trh ako "víťaz vrátane predĺženia"
                        market = "h2h_regtime" if has_draw and sport != "soccer" else "h2h"
                        for hdr, opp in zip(headers, opps):
                            if not opp or not opp.get("bettingEnabled") or hdr not in OUTCOME:
                                continue
                            ev.add_quote(market, OUTCOME[hdr], Quote("Tipsport", float(opp["odd"]), link))
                        if ev.markets:
                            yield ev
