"""iFortuna.sk – verejné kurzy (prematch), rovnaké endpointy, aké používa ich web.

Zmapované 3. 11. 2026 (base https://api.ifortuna.sk/offer):
  GET /structure/api/v1_0/sports?timeFilter=all
      -> zoznam športov (id napr. "ufo:sprt:0x" = Tenis, "ufo:sprt:00" = Futbal)
  GET /structure/api/v1_0/tournament/{tournamentId}/matches?timeFilter=all
      -> fixtures[]: id, name, participants[{name, type: HOME|AWAY}], startDatetime (ms), kind
  GET /markets/api/v1_0/fixtures/markets/overview?fixtureIds=id1,id2
      -> {fixtureId: [market{name, specifiers, outcomes[{name: "1"/"2"/..., odds}]}]}

Zoznam turnajov web nenačítava cez REST, preto ho berieme zo súboru
fortuna_tournaments.txt (zozbierané z ich stránky) alebo z FORTUNA_TOURNAMENTS v .env.

Názvy hlavných trhov (overené 3. 11. 2026):
  futbal:      "Výsledok zápasu" [1/0/2]                 -> h2h (1X2)
  basketbal:   "Výsledok zápasu" [1/0/2] = riadny čas    -> h2h_regtime
               "Víťaz zápasu (vrátane predĺženia)" [1/2] -> h2h
  tenis, st.t: "Víťaz zápasu" [1/2]                      -> h2h

Ak server odpovie blokovaním (403, CAPTCHA, ne-JSON), adaptér to len zaloguje.
Ochranu proti botom zámerne neobchádza.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone

import requests

from ..models import Event, Quote

log = logging.getLogger(__name__)
BASE = "https://api.ifortuna.sk/offer"

SPORTS = {"ufo:sprt:00": "soccer", "ufo:sprt:0x": "tennis",
          "ufo:sprt:0i": "basketball", "ufo:sprt:0j": "tabletennis"}
OUTCOME = {"1": "home", "0": "draw", "X": "draw", "2": "away"}
H2H_NAMES = {"Víťaz zápasu", "Víťaz zápasu (vrátane predĺženia)"}
RESULT_NAME = "Výsledok zápasu"


def load_tournaments(path: str = "fortuna_tournaments.txt") -> list[str]:
    try:
        with open(path, encoding="utf-8") as fh:
            return [l.strip() for l in fh if l.strip().startswith("ufo:tour:")]
    except FileNotFoundError:
        return []


class Fortuna:
    def __init__(self, tournament_ids: list[str], delay: float = 0.1):
        self.tournament_ids = tournament_ids
        self.delay = delay
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json"})

    def _get(self, path: str, **params):
        time.sleep(self.delay)   # šetrne k serveru
        r = self.session.get(BASE + path, params=params, timeout=20)
        if r.status_code == 404:          # turnaj už skončil / zmizol z ponuky
            return None
        if r.status_code in (401, 403):
            self._blocked = getattr(self, "_blocked", 0) + 1
            return None
        if r.status_code != 200 or "json" not in r.headers.get("content-type", ""):
            log.warning("Fortuna %s: odpoveď %s – preskakujem", path, r.status_code)
            return None
        self._blocked = 0
        return r.json()

    def fetch(self) -> list[Event]:
        if not self.tournament_ids:
            log.info("Fortuna: nie sú zadané FORTUNA_TOURNAMENTS, preskakujem")
            return []
        events: list[Event] = []
        total = len(self.tournament_ids)
        self._blocked = 0
        for n, tid in enumerate(self.tournament_ids, 1):
            if self._blocked >= 5:
                log.warning("Fortuna blokuje toto pripojenie (403) – sken Fortuny preskočený. "
                            "Na serveri mimo SK ju vypni v Nastaveniach (zdroje).")
                break
            if n % 50 == 0:
                log.info("Fortuna: %d/%d turnajov, zatiaľ %d zápasov", n, total, len(events))
            try:
                events.extend(self._fetch_tournament(tid))
            except requests.ConnectionError as e:
                log.warning("Fortuna nedostupná (%s) – tento sken ju preskakujem", e.__class__.__name__)
                break
            except requests.RequestException as e:
                log.warning("Fortuna %s: %s", tid, e)
        log.info("Fortuna: hotovo, %d zápasov", len(events))
        return events

    def _fetch_tournament(self, tid: str) -> list[Event]:
        data = self._get(f"/structure/api/v1_0/tournament/{tid}/matches", timeFilter="all")
        if not data:
            return []
        league = data.get("tournament", {}).get("name", tid)
        fixtures = [f for f in data.get("fixtures", []) if f.get("kind") == "PREMATCH"]
        events = []
        for i in range(0, len(fixtures), 20):
            chunk = fixtures[i:i + 20]
            markets = self._get("/markets/api/v1_0/fixtures/markets/overview",
                                fixtureIds=",".join(f["id"] for f in chunk)) or {}
            for f in chunk:
                ev = self._parse(f, markets.get(f["id"], []), league)
                if ev:
                    events.append(ev)
        return events

    @staticmethod
    def _parse(f: dict, markets: list, league: str) -> Event | None:
        parts = {p["type"]: p["name"] for p in f.get("participants", [])}
        if "HOME" not in parts or "AWAY" not in parts:
            return None
        ev = Event(
            id=f"fortuna:{f['id']}", sport=SPORTS.get(f.get("sportId"), f.get("sportId", "")),
            league=league, home=parts["HOME"], away=parts["AWAY"],
            start=datetime.fromtimestamp(f["startDatetime"] / 1000, tz=timezone.utc),
        )
        link = f"https://www.ifortuna.sk/stavkovanie/{f.get('sportSeoName', '')}"
        for m in markets:
            name = m.get("name")
            if m.get("specifiers"):
                continue
            if name in H2H_NAMES:
                key = "h2h"
            elif name == RESULT_NAME:
                key = "h2h" if ev.sport == "soccer" else "h2h_regtime"
            else:
                continue
            if key in ev.markets:      # už máme z iného trhu s rovnakým významom
                continue
            for o in m.get("outcomes", []):
                if o.get("name") in OUTCOME and o.get("odds"):
                    ev.add_quote(key, OUTCOME[o["name"]], Quote("FortunaSK", float(o["odds"]), link))
        return ev if ev.markets else None
