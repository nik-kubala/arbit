"""Polymarket (predikčný trh) – verejné dáta, bez účtu a bez kľúča. Len čítanie kurzov.

Zmapované 4. 11. 2026:
  štruktúra: GET https://gamma-api.polymarket.com/events/keyset?tag_id=100350 (futbal)
             &closed=false&end_date_min=..&end_date_max=..&limit=100&after_cursor=..
             hlavný zápas = udalosť bez parentEventId, teams[] s ordering home/away, startTime
             trhy: markets[].sportsMarketType = moneyline | totals | spreads | both_teams_to_score,
                   line, outcomes, clobTokenIds (1. token = Yes / Over / 1. tím)
             doplnkové trhy (totals, spread…) sú v podudalostiach s parentEventId = id zápasu
  ceny:      POST https://clob.polymarket.com/books  [{"token_id": ..}, ...]  (až 200 naraz)
             bids vzostupne (najlepší posledný), asks zostupne (najlepší posledný)
             kniha je zrkadlová: kúpiť "No" = 1 - najlepší bid na "Yes"
  pravidlá:  futbal sa vyhodnocuje po 90 min + nadstavený čas (rovnako ako 1X2 u stávkoviek)
  poplatok:  taker = 0,05 × cena × (1 − cena) za podiel (šport), maker 0

Prevod na kurz: kúpiš podiel za p (+ poplatok), pri výhre dostaneš 1 $
  -> kurz = 1 / (p + 0,05·p·(1−p)).
Z trhu "Vyhrá domáci?" dostaneme aj dvojitú šancu: NIE = remíza alebo hostia (X2).

POZOR: Polymarket je zo Slovenska len "close-only" (nové pozície sa otvoriť nedajú) a pre
obyvateľov USA je určený samostatný Polymarket US. Tu sa kurzy len porovnávajú.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta, timezone

import requests

from collections import Counter

from ..ingestion.contract import BTTS, DOUBLE_CHANCE, HANDICAP, MATCH, REGULATION, TOTALS, WINNER, Semantics
from ..ingestion.semantics import engine_market
from ..models import Event, Quote
from .matcher_names import norm_name

log = logging.getLogger(__name__)
GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
BOOK = "Polymarket"
SOCCER_TAG = 100350
TYPES = {"moneyline", "totals", "spreads", "both_teams_to_score"}


def _ts(s: str) -> datetime | None:
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00").replace(" ", "T"))
    except (AttributeError, ValueError):
        return None


class Polymarket:
    _log_service = "Polymarket"
    name = "Polymarket"
    group = "polymarket"

    def __init__(self, days: int = 7, fee: float = 0.05, min_usd: float = 20,
                 structure_sec: int = 900, max_spread: float = 0.06):
        self.days, self.fee, self.min_usd = days, fee, min_usd
        self.structure_sec, self.max_spread = structure_sec, max_spread
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json"})
        self._games: dict[str, dict] = {}     # id zápasu -> {home, away, start, league, slug}
        self._legs: list[tuple] = []           # (id zápasu, token, druh, kľúč/strana…)
        self._loaded = 0.0

    # ------------------------------------------------------------------ štruktúra

    def _load_structure(self) -> None:
        now = datetime.now(timezone.utc)
        params = {"tag_id": SOCCER_TAG, "closed": "false", "limit": 100,
                  "end_date_min": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                  "end_date_max": (now + timedelta(days=self.days)).strftime("%Y-%m-%dT%H:%M:%SZ")}
        events, cursor = [], None
        for _ in range(100):
            p = dict(params, **({"after_cursor": cursor} if cursor else {}))
            r = self.session.get(f"{GAMMA}/events/keyset", params=p, timeout=60)
            if r.status_code != 200:
                log.warning("Polymarket štruktúra: %s %s", r.status_code, r.text[:150])
                break
            d = r.json()
            events += d.get("events", [])
            cursor = d.get("next_cursor")
            if not cursor or not d.get("events"):
                break
            time.sleep(0.2)
        games, legs = {}, []
        for e in events:
            teams = {t.get("ordering"): t.get("name") for t in e.get("teams") or []}
            if e.get("parentEventId") or not teams.get("home") or not teams.get("away"):
                continue
            start = _ts(e.get("startTime") or "")
            if not start:
                continue
            games[str(e["id"])] = {"home": teams["home"], "away": teams["away"], "start": start,
                                   "league": (e.get("sport") or {}).get("name") or e.get("seriesSlug") or "",
                                   "slug": e.get("slug")}
        for e in events:
            gid = str(e.get("parentEventId") or e.get("id"))
            g = games.get(gid)
            if not g:
                continue
            for m in e.get("markets", []):
                leg = self._leg(m, g)
                if leg:
                    legs.append((gid, *leg))
        self._games, self._legs, self._loaded = games, legs, time.time()
        log.info("Polymarket: %d zápasov, %d trhov", len(games), len(legs))

    # Významy, ktoré scanner neporovnáva, sa nezverejňujú, ale POČÍTAJÚ (WP3.1/K6): dôvod -> počet.
    UNMAPPED: Counter = Counter()

    @staticmethod
    def _key(sem: Semantics, where: str) -> str | None:
        """Kľúč z engine_market (futbal = jediný šport Polymarketu, vyhodnocuje sa po 90 min)."""
        key, why = engine_market("soccer", sem)
        if key is None:
            Polymarket.UNMAPPED[f"soccer|{why} | {where}"] += 1
            return None
        return key

    @classmethod
    def _leg(cls, m: dict, g: dict) -> tuple | None:
        """Vráti (token, druh, a, b): kurz na 1. token -> a, kurz na opak -> b.

        Kľúče trhov vznikajú z významu (Semantics) cez engine_market – WP3.1. „Vyhrá
        domáci?" dá aj odvodenú dvojitú šancu: NIE = remíza alebo hostia.
        """
        kind = m.get("sportsMarketType")
        if kind not in TYPES or not m.get("acceptingOrders", True) or m.get("closed"):
            return None
        try:
            token = json.loads(m.get("clobTokenIds") or "[]")[0]
            outcomes = json.loads(m.get("outcomes") or "[]")
        except (ValueError, IndexError):
            return None
        q = norm_name(m.get("question") or "")
        if kind == "moneyline":
            if "draw" in q:
                h2h = cls._key(Semantics(WINNER, 3, MATCH, REGULATION), "moneyline draw")
                dc12 = cls._key(Semantics(DOUBLE_CHANCE, 3, MATCH, REGULATION), "moneyline dc12")
                if h2h and dc12:
                    return token, "h2h", (h2h, "draw"), (dc12, "12")
            home, away = norm_name(g["home"]), norm_name(g["away"])
            if home and home in q and away not in q:
                h2h = cls._key(Semantics(WINNER, 3, MATCH, REGULATION), "moneyline home")
                dcx2 = cls._key(Semantics(DOUBLE_CHANCE, 3, MATCH, REGULATION), "moneyline X2")
                if h2h and dcx2:
                    return token, "h2h", (h2h, "home"), (dcx2, "X2")
            if away and away in q and home not in q:
                h2h = cls._key(Semantics(WINNER, 3, MATCH, REGULATION), "moneyline away")
                dc1x = cls._key(Semantics(DOUBLE_CHANCE, 3, MATCH, REGULATION), "moneyline 1X")
                if h2h and dc1x:
                    return token, "h2h", (h2h, "away"), (dc1x, "1X")
            return None
        if kind == "totals":
            key = cls._key(Semantics(TOTALS, 2, MATCH, REGULATION, "goals", m.get("line")), "totals")
            return (token, "tot", (key, "over"), (key, "under")) if key and outcomes[:1] == ["Over"] else None
        if kind == "both_teams_to_score":
            key = cls._key(Semantics(BTTS, 2, MATCH, REGULATION), "btts")
            return (token, "btts", (key, "yes"), (key, "no")) if key and outcomes[:1] == ["Yes"] else None
        if kind == "spreads" and len(outcomes) == 2:
            line = m.get("line")
            first = norm_name(outcomes[0])
            if first == norm_name(g["home"]):
                key = cls._key(Semantics(HANDICAP, 2, MATCH, REGULATION, "goals", line),
                               "spreads home")   # domáci s handicapom line
                return (token, "ah", (key, "home"), (key, "away")) if key else None
            if first == norm_name(g["away"]):
                key = cls._key(Semantics(HANDICAP, 2, MATCH, REGULATION, "goals",
                                         -float(line) if line is not None else None),
                               "spreads away")    # hostia line = domáci -line
                return (token, "ah", (key, "away"), (key, "home")) if key else None
        return None

    # ------------------------------------------------------------------ ceny

    def _odds(self, p: float) -> float | None:
        if not 0.02 <= p <= 0.98:
            return None
        return round(1 / (p + self.fee * p * (1 - p)), 4)

    def fetch(self) -> list[Event]:
        if time.time() - self._loaded > self.structure_sec or not self._legs:
            try:
                self._load_structure()
            except requests.RequestException as e:
                log.warning("Polymarket štruktúra: %s", e)
        books: dict[str, dict] = {}
        tokens = [leg[1] for leg in self._legs]
        for i in range(0, len(tokens), 200):
            try:
                r = self.session.post(f"{CLOB}/books", json=[{"token_id": t} for t in tokens[i:i + 200]],
                                      timeout=30)
            except requests.RequestException as e:
                log.warning("Polymarket ceny: %s", e)
                continue
            if r.status_code == 429:
                time.sleep(2)
                continue
            if r.status_code != 200:
                log.warning("Polymarket ceny: %s %s", r.status_code, r.text[:150])
                continue
            for b in r.json():
                books[b.get("asset_id")] = b
            time.sleep(0.15)
        events: dict[str, Event] = {}
        for gid, token, _kind, a, b in self._legs:
            book = books.get(token)
            if not book:
                continue
            asks, bids = book.get("asks") or [], book.get("bids") or []
            ask = min(asks, key=lambda x: float(x["price"])) if asks else None
            bid = max(bids, key=lambda x: float(x["price"])) if bids else None
            if ask and bid and float(ask["price"]) - float(bid["price"]) > self.max_spread:
                continue                       # riedky trh – kurz by nebol reálny
            g = self._games[gid]
            ev = events.get(gid)
            if ev is None:
                ev = events[gid] = Event(id=f"pm:{gid}", sport="soccer", league=g["league"],
                                         home=g["home"], away=g["away"], start=g["start"])
            upd = int(book.get("timestamp") or 0) / 1000 or time.time()
            link = f"https://polymarket.com/event/{g['slug']}" if g.get("slug") else None
            # kúpiť 1. výsledok = najlepší ask; kúpiť opak = 1 − najlepší bid
            for (key, side), level, price in ((a, ask, float(ask["price"]) if ask else None),
                                              (b, bid, 1 - float(bid["price"]) if bid else None)):
                if price is None or float(level["size"]) * price < self.min_usd:
                    continue
                odds = self._odds(price)
                if odds:
                    ev.add_quote(key, side, Quote(BOOK, odds, link, upd))
        out = [ev for ev in events.values() if ev.markets]
        log.info("Polymarket: %d zápasov s kurzami", len(out))
        return out
