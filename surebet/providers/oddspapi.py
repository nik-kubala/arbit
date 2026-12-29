"""OddsPapi (https://oddspapi.io) – zdroj pre Bet365. Verzia API v4 (free kľúče).

Podľa dokumentácie (oddspapi.io/en/docs, 11/2026):
  base:  https://api.oddspapi.io/v4        auth: query parameter apiKey
  GET /sports                              -> športy (sportId, názov)
  GET /tournaments?sportId=..              -> turnaje (tournamentId)
  GET /markets                             -> definície trhov: marketId, marketType, period, handicap, outcomes
  GET /participants?sportId=..             -> {participantId: meno}
  GET /odds-by-tournaments?bookmaker=bet365&tournamentIds=1,2,3
      -> pole zápasov: fixtureId, participant1Id/2Id, sportId, tournamentId, statusId, startTime,
         bookmakerOdds[bookmaker].markets[marketId].outcomes[outcomeId].players["0"].price

Šetrenie limitu: všetky turnaje = 1 request. Športy, trhy a mená tímov sa ukladajú
do oddspapi_cache.json a sťahujú sa len raz (alebo keď sa objaví neznámy tím).
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from pathlib import Path

import requests

from collections import Counter

from ..ingestion.contract import HANDICAP, MATCH, NOT_APPLICABLE, OVERTIME, REGULATION, TOTALS, WINNER, Semantics
from ..ingestion.semantics import engine_market
from ..models import Event, Quote

log = logging.getLogger(__name__)
BASE = "https://api.oddspapi.io/v4"
CACHE = Path("oddspapi_cache.json")
SAMPLE = Path("oddspapi_sample.json")   # ukážka odpovede na kontrolu formátu

SPORT_NAMES = {"soccer": "soccer", "football": "soccer", "tennis": "tennis",
               "basketball": "basketball", "table tennis": "tabletennis"}
OUTCOME = {"1": "home", "x": "draw", "2": "away", "over": "over", "under": "under"}
DISPLAY = {"bet365": "Bet365"}


class OddsPapi:
    _log_service = "OddsPapi"

    def __init__(self, api_key: str, tournament_ids: list[int], bookmakers: list[str]):
        self.api_key = api_key
        self.tournament_ids = tournament_ids
        self.bookmakers = bookmakers
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json"})
        self.cache = self._load()

    # ---------- HTTP + cache ----------
    def get(self, path: str, **params):
        params["apiKey"] = self.api_key
        r = self.session.get(BASE + path, params=params, timeout=30)
        time.sleep(1.1)  # dokumentácia: cooldown 1000 ms medzi volaniami
        if r.status_code != 200:
            log.warning("OddsPapi %s: %s %s", path, r.status_code, r.text[:200])
            return None
        return r.json()

    @staticmethod
    def _load() -> dict:
        try:
            return json.loads(CACHE.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return {"sports": {}, "markets": {}, "participants": {}}

    def _save(self) -> None:
        CACHE.write_text(json.dumps(self.cache, ensure_ascii=False), encoding="utf-8")

    def setup(self) -> None:
        """Jednorazovo stiahne športy a trhy (2 requesty)."""
        for s in self.get("/sports") or []:
            self.cache["sports"][str(s["sportId"])] = s.get("sportName", "")
        for m in self.get("/markets") or []:
            self.cache["markets"][str(m["marketId"])] = {
                "type": (m.get("marketType") or "").lower(),
                "period": (m.get("period") or "").lower(),
                "handicap": m.get("handicap") or 0,
                "outcomes": {str(o["outcomeId"]): str(o["outcomeName"]).lower()
                             for o in m.get("outcomes", [])},
            }
        self._save()
        log.info("OddsPapi: %d športov, %d trhov uložených", len(self.cache["sports"]),
                 len(self.cache["markets"]))

    def _participants(self, sport_id: int) -> dict:
        key = str(sport_id)
        if key not in self.cache["participants"]:
            self.cache["participants"][key] = self.get("/participants", sportId=sport_id) or {}
            self._save()
        return self.cache["participants"][key]

    # ---------- hlavné načítanie ----------
    def fetch(self) -> list[Event]:
        if not self.cache["markets"]:
            log.warning("OddsPapi: chýba cache trhov (nástroj oddspapi_tools bol odstránený; "
                        "obnov ho z gitu pred 5853d61, ak OddsPapi treba)")
            return []
        if not self.tournament_ids:
            log.warning("OddsPapi: nie sú zadané ODDSPAPI_TOURNAMENTS")
            return []
        events: list[Event] = []
        for book in self.bookmakers:
            refreshed: set[str] = set()
            ids = self.tournament_ids
            for i in range(0, len(ids), 5):          # API povoľuje max 5 turnajov na request
                data = self.get("/odds-by-tournaments", bookmaker=book, oddsFormat="decimal",
                                tournamentIds=",".join(map(str, ids[i:i + 5])))
                if data and not SAMPLE.exists():
                    SAMPLE.write_text(json.dumps(data[:2], ensure_ascii=False, indent=1), encoding="utf-8")
                for fx in data or []:
                    ev = self._parse(fx, book, refreshed)
                    if ev:
                        events.append(ev)
        return events

    def _name(self, sport_id: int, pid, refreshed: set[str]) -> str | None:
        names = self._participants(sport_id)
        name = names.get(str(pid))
        if name is None and str(sport_id) not in refreshed:   # nový tím – obnov raz za sken
            refreshed.add(str(sport_id))
            self.cache["participants"].pop(str(sport_id), None)
            name = self._participants(sport_id).get(str(pid))
        return name

    # Významy, ktoré scanner neporovnáva, sa nezverejňujú, ale POČÍTAJÚ (WP3.1/K6): dôvod -> počet.
    UNMAPPED: Counter = Counter()

    def _market_key(self, market_id: str, sport: str) -> str | None:
        """Kľúč z významu (Semantics) cez engine_market – WP3.1.

        Perioda `result` = celý zápas vrátane predĺženia (Money Line, OVERTIME);
        `fulltime` = riadny hrací čas: futbal = 1X2 po 90 min, basketbal/hokej = 1X2
        v riadnom čase, tenis/stolný tenis bez remízy = víťaz zápasu (NOT_APPLICABLE).
        """
        m = self.cache["markets"].get(str(market_id))
        if not m:
            return None
        sem = self._semantics(m, sport)
        if sem is None:
            return None
        key, why = engine_market(sport, sem)
        if key is None:
            OddsPapi.UNMAPPED[f"{sport}|{why} | {m.get('type')}/{m.get('period')}"] += 1
        return key

    @staticmethod
    def _semantics(m: dict, sport: str) -> Semantics | None:
        if m["type"] == "1x2" and not m.get("handicap"):
            three_way = "x" in m["outcomes"].values()
            if m["period"] == "result":
                # celý zápas vrátane predĺženia; bez remízy = Money Line, s remízou = víťaz s OT
                return Semantics(WINNER, 3 if three_way else 2, MATCH, OVERTIME)
            if m["period"] == "fulltime":
                if not three_way:                          # tenis, stolný tenis…
                    return Semantics(WINNER, 2, MATCH, NOT_APPLICABLE)
                return Semantics(WINNER, 3, MATCH, REGULATION)
            return None
        # Over/under a handicap zatiaľ len futbal, 90 minút (jasne definovaná jednotka: góly)
        if sport == "soccer" and m["period"] == "fulltime":
            if m["type"] == "totals":
                return Semantics(TOTALS, 2, MATCH, REGULATION, "goals", m.get("handicap"))
            if m["type"] == "spreads":                     # handicap = čiara pre participant1 (domáci)
                return Semantics(HANDICAP, 2, MATCH, REGULATION, "goals", m.get("handicap"))
        return None

    def _parse(self, fx: dict, book: str, refreshed: set[str]) -> Event | None:
        if fx.get("statusId") not in (0, None) or not fx.get("hasOdds", True):
            return None
        sid = fx.get("sportId")
        sport = SPORT_NAMES.get(self.cache["sports"].get(str(sid), "").lower(), str(sid))
        home = self._name(sid, fx.get("participant1Id"), refreshed)
        away = self._name(sid, fx.get("participant2Id"), refreshed)
        if not home or not away:
            return None
        ev = Event(id=f"oddspapi:{fx['fixtureId']}", sport=sport,
                   league=str(fx.get("tournamentId", "")), home=home, away=away,
                   start=datetime.fromisoformat(fx["startTime"].replace("Z", "+00:00")))
        bo = (fx.get("bookmakerOdds") or {}).get(book) or {}
        if bo.get("bookmakerIsActive") is False:
            return None
        link = bo.get("fixturePath")
        for mid, market in (bo.get("markets") or {}).items():
            key = self._market_key(mid, sport)
            if not key:
                continue
            names = self.cache["markets"][str(mid)]["outcomes"]
            for oid, outcome in (market.get("outcomes") or {}).items():
                p = (outcome.get("players") or {}).get("0") or {}
                side = OUTCOME.get(names.get(str(oid), ""))
                if side and p.get("active") and p.get("price"):
                    ev.add_quote(key, side, Quote(DISPLAY.get(book, book), float(p["price"]), link))
        return ev if ev.markets else None
