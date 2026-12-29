"""Tipsport.sk LIVE z lokálneho receivera (Chrome rozšírenie -> python -m surebet.tipsport_feed.receiver).

Parser beží v receiveri; tu sa len normalizované kurzy mapujú na trhy scannera. Ak receiver nehlási
CONNECTED (aktuálnosť potvrdená živým spojením a nadväzujúcimi verziami), provider nevráti nič.
Quote.updated = posledný rámec spojenia, ktorý stav potvrdil (nie čas poslednej zmeny kurzu).

Mapované trhy (ostatné sa zámerne vynechávajú, kým sa neoverí ich význam):
  futbal       WINNER_3W_2W_2W_3U (1/0/2)       -> h2h home/draw/away (90 min)
  hokej, basketbal  WINNER_3W_2W_2W_3U s remízou -> h2h_regtime (remíza existuje len v riadnom čase)
  tenis, stolný tenis, esporty  WINNER_3W_2W_2W_2U (1/2) -> h2h home/away
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

import requests

from ..models import Event, Quote

log = logging.getLogger(__name__)

BOOKMAKER = "TipsportSK"
LINK_BASE = "https://www.tipsport.sk"
# superSportId (entities.superSports) -> šport scannera
SUPER_SPORTS = {16: "soccer", 43: "tennis", 7: "basketball", 40: "tabletennis", 23: "icehockey", 188: "esports"}
SCORE_SPORTS = {"soccer", "esports"}          # rovnako ako providers/live.py: skóre sa porovnáva medzi zdrojmi
OUTCOMES = {"1": "home", "0": "draw", "2": "away"}
WINNER_3WAY, WINNER_2WAY = "WINNER_3W_2W_2W_3U", "WINNER_3W_2W_2W_2U"
TWO_WAY_SPORTS = {"tennis", "tabletennis", "esports"}
REGTIME_SPORTS = {"icehockey", "basketball"}
_SCORE = re.compile(r"^(\d+):(\d+)$")


def _winner_key(market: dict, sport: str) -> str | None:
    if market.get("label") is not None:            # označený trh = obdobie (set, polčas…), nie celý zápas
        return None
    labels = {s["label"] for s in market["selections"]}
    if market["event_group_id"] == WINNER_3WAY and "0" in labels:
        return "h2h" if sport == "soccer" else "h2h_regtime" if sport in REGTIME_SPORTS else None
    if market["event_group_id"] == WINNER_2WAY and labels <= {"1", "2"} and sport in TWO_WAY_SPORTS:
        return "h2h"
    return None


def _quotes(market: dict, sport: str):
    """(kľúč trhu, výsledok, výber) pre dostupné príležitosti mapovaných trhov."""
    available = [s for s in market["selections"] if s.get("available")]
    key = _winner_key(market, sport)
    if key:
        for s in available:
            if s["label"] in OUTCOMES:
                yield key, OUTCOMES[s["label"]], s


def _teams(match: dict) -> tuple[str, str] | None:
    """Celé mená z nameFull zachovajú identitu hráča; skrátené oppName sú iba fallback."""
    parts = (match.get("name") or "").split(" - ")
    if len(parts) == 2 and all(parts):
        return parts[0], parts[1]
    for market in match.get("markets", []):
        if market["event_group_id"] in (WINNER_3WAY, WINNER_2WAY) and market.get("label") is None:
            names = {s["label"]: s["name"] for s in market["selections"]}
            if names.get("1") and names.get("2"):
                return names["1"], names["2"]
    return None


def parse_snapshot(data: dict, sports: set[str] | list[str]) -> list[Event]:
    """JSON z GET /snapshot receivera -> Eventy scannera; nepotvrdený stav -> []."""
    if not data.get("usable") or not data.get("confirmed_at"):
        return []
    confirmed = float(data["confirmed_at"])
    sports = {"tabletennis" if sport == "table-tennis" else sport for sport in sports}
    events = []
    for match in data.get("matches", []):
        sport = SUPER_SPORTS.get(match.get("super_sport_id"))
        teams = _teams(match)
        if sport not in sports or match.get("ended") or match.get("not_started") is not False or teams is None:
            continue
        score = _SCORE.match(match.get("score") or "")
        ev = Event(id=f"tipsk:{match['match_id']}", sport=sport, league=match.get("competition") or "",
                   home=teams[0], away=teams[1],
                   start=datetime.fromisoformat(match["start"]) if match.get("start") else datetime.now(timezone.utc),
                   live=True, score=f"{score.group(1)}-{score.group(2)}" if score and sport in SCORE_SPORTS else None,
                   clock=match.get("status") or None)
        link = LINK_BASE + match["url"] if match.get("url") else None
        for market in match.get("markets", []):
            for key, outcome, sel in _quotes(market, sport):
                ev.add_quote(key, outcome, Quote(BOOKMAKER, float(sel["odd"]), link, confirmed))
        if ev.markets:
            events.append(ev)
    return events


class TipsportSKLive:
    """LIVE provider scannera: číta GET /snapshot z lokálneho receivera."""

    name = "TipsportSK live"
    _log_route = ("provider:tipsport-sk-live", " SK LIVE")

    def __init__(self, url: str, sports: list[str]):
        self.url = url.rstrip("/")
        self.sports = set(sports)
        self._problem: str | None = None

    def fetch(self) -> list[Event]:
        try:
            resp = requests.get(f"{self.url}/snapshot", timeout=3)
            resp.raise_for_status()
            data = resp.json()
        except (requests.RequestException, ValueError) as e:
            self._report(f"receiver {self.url} nedostupný: {e}")
            return []
        if not data.get("usable"):
            self._report(f"{data.get('status')}: " + "; ".join(data.get("reasons") or []))
            return []
        self._report(None)
        return parse_snapshot(data, self.sports)

    def _report(self, problem: str | None) -> None:
        """Loguje len zmenu stavu, nie každý LIVE cyklus (každé ~3 s)."""
        if problem != self._problem:
            if problem:
                log.warning("Tipsport SK live sa nepoužije – %s", problem)
            else:
                log.info("Tipsport SK live: potvrdené aktuálne kurzy")
            self._problem = problem
