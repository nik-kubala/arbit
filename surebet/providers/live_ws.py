"""Live kurzy cez WebSocket (PulseScore PRO) – server posiela kompletný stav cca každú sekundu.

  Tipsport: wss://api.pulsescore.net/api/tipsport/ws/live?key=KĽÚČ&sport=SPORT
  Bet365:   wss://api.pulsescore.net/api/v2/bet365/ws/live?key=KĽÚČ&sport=SPORT
  správa:   {"sport", "timestamp", "count", "data": [zápasy]}

Tipsport zápas má rovnaký formát ako REST live (markets[]), Bet365 má všetky trhy v mg[]:
  mg[].name = trh ("To Win", "Fulltime Result"…), mg[].ma = stĺpce/riadky, ma[].pa = kurzy.
Server povolí len 1 spojenie na stávkovku -> športy sa v ňom striedajú (WSRotator).
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone

from ..models import Event, Quote
from .live import SCORE_SPORTS, TipsportLive, parse_live_book
from .bet365_pulsescore import link as b365_link, slip as b365_slip
from .matcher_names import norm_name

log = logging.getLogger(__name__)
TIP_WS = "wss://api.pulsescore.net/api/tipsport/ws/live"
B365_WS = "wss://api.pulsescore.net/api/v2/bet365/ws/live"
WS_SPORT = {"soccer": "soccer", "tennis": "tennis", "volleyball": "volleyball", "esports": "esports",
            "table-tennis": "table-tennis", "tabletennis": "table-tennis"}
INTERNAL = {"soccer": "soccer", "tennis": "tennis", "volleyball": "volleyball", "esports": "esports",
            "table-tennis": "tabletennis"}
WINNER_MG = ("To Win", "Match Winner", "Match Winner 2-Way", "Money Line", "Winner", "To Win Match",
             "Game Lines", "Match Lines")   # posledné dve = tabuľka so stĺpcom Winner / To Win
RESULT_MG = ("Fulltime Result", "Full Time Result", "Match Result", "Result")
STALE_SEC = 30          # snapshot starší ako toto = spojenie asi visí, nepoužiť


class WSRotator:
    """PulseScore povolí len JEDNO WebSocket spojenie na stávkovku. Preto sa športy striedajú:
    pripoj -> prvý snapshot (aktuálny stav) -> odpoj -> ďalší šport. Každý šport sa obnoví ~každých 5–8 s."""

    def __init__(self, base: str, api_key: str, sports: list[str], label: str):
        self.base, self.key, self.label = base, api_key, label
        self.sports = [s for s in sports if s in WS_SPORT and s in INTERNAL]
        self.data: dict[str, list] = {INTERNAL[s]: [] for s in self.sports}
        self.received: dict[str, float] = {INTERNAL[s]: 0.0 for s in self.sports}
        threading.Thread(target=self._run, daemon=True, name=f"ws-{label}").start()

    def _one(self, sport: str) -> None:
        import websocket            # balík websocket-client
        ws = websocket.create_connection(f"{self.base}?key={self.key}&sport={WS_SPORT[sport]}", timeout=10)
        try:
            t0, n = time.time(), 0
            while time.time() - t0 < 8:
                msg = ws.recv()
                if not msg:
                    continue
                try:
                    d = json.loads(msg)
                except ValueError:
                    continue
                if isinstance(d, dict) and isinstance(d.get("data"), list):
                    n += 1
                    # 1. správa po pripojení je vždy prázdna – skutočný stav príde v ďalšej (~0,5 s)
                    if d["data"] or n >= 2:
                        self.data[INTERNAL[sport]] = d["data"]
                        self.received[INTERNAL[sport]] = time.time()
                        return
        finally:
            try:
                ws.close()
            except Exception:  # noqa: BLE001
                pass

    def _run(self):
        fails = 0
        while True:
            for sport in self.sports:
                try:
                    self._one(sport)
                    fails = 0
                except Exception as e:  # noqa: BLE001
                    fails += 1
                    if fails in (1, 10) or fails % 100 == 0:
                        log.warning("WebSocket %s/%s: %s (beží iný scanner na rovnakom kľúči?)",
                                    self.label, sport, type(e).__name__)
                    time.sleep(min(2 * fails, 30))
                time.sleep(0.3)

    def snapshot(self, sport: str) -> list:
        return self.data.get(sport, []) if time.time() - self.received.get(sport, 0) <= STALE_SEC else []


class TipsportLiveWS:
    _log_route = ("tipsport", " LIVE (WS)")
    name = "Tipsport LIVE"
    group = "tipsport-ws"

    def __init__(self, api_key: str, sports: list[str]):
        self.feed = WSRotator(TIP_WS, api_key, sports, "tipsport")

    def fetch(self) -> list[Event]:
        out = []
        for sport in self.feed.data:
            for raw in self.feed.snapshot(sport):
                ev = TipsportLive._parse(raw, sport)
                if ev:
                    ev.id = ev.id.replace("tiplive:", "tipws:")
                    out.append(ev)
        return out


class BookLiveWS:
    """Live kurzy ďalšej stávkovky z PulseScore (napr. ps3838 = Pinnacle) – rovnaký formát ako Tipsport.
    wss://api.pulsescore.net/api/{book}/ws/live?key=..&sport=..  (overené 5. 11. 2026, vek kurzov ~0 s)"""

    def __init__(self, api_key: str, book: str, sports: list[str]):
        from .pulsescore import BOOK_NAMES
        self.book = book
        self.name = f"{BOOK_NAMES.get(book, book)} LIVE"
        self.group = f"{book}-ws"
        self.label = BOOK_NAMES.get(book, book)
        self.feed = WSRotator(f"wss://api.pulsescore.net/api/{book}/ws/live", api_key, sports, book)

    def fetch(self) -> list[Event]:
        out = []
        for sport in self.feed.data:
            for raw in self.feed.snapshot(sport):
                from .pulsescore import EXCHANGES, exchange_prices
                if self.book in EXCHANGES:
                    from .. import config
                    raw = exchange_prices(json.loads(json.dumps(raw)), config.EXCHANGE_COMMISSION,
                                          config.EXCHANGE_MIN_LIQUIDITY)
                ev = parse_live_book(raw, sport, self.label, f"{self.book}ws")
                if ev:
                    out.append(ev)
        return out


def _price(p: dict) -> float | None:
    if str(p.get("SU", "0")) == "1":
        return None
    try:
        v = float(p.get("decimal") or 0)
    except ValueError:
        return None
    return v if v > 1 else None


def _rows(mg: dict) -> list[tuple[str, list[dict]]]:
    """Vráti riadky trhu [(meno, [kurzy podľa stĺpcov])] – rieši oba formáty Bet365."""
    ma = mg.get("ma", [])
    rows = [(m.get("name", ""), m.get("pa", [])) for m in ma if m.get("name")]
    if rows:
        return rows
    # jeden stĺpec so všetkými výsledkami: meno je v pa.NA
    if len(ma) == 1:
        return [(p.get("NA", ""), [p]) for p in ma[0].get("pa", [])]
    return []


def _by_n2(mg: dict, pas: dict | None = None) -> dict[str, float]:
    """Kurzy podľa kódu výsledku N2 ("1", "X", "2", "1X", "X2", "12"), ak ho Bet365 uvádza.
    Do `pas` (ak je zadané) uloží aj samotné riadky – kvôli odkazu na tiket."""
    out = {}
    for m in mg.get("ma", []):
        for p in m.get("pa", []):
            code = (p.get("N2") or "").upper()
            price = _price(p)
            if code and price and code not in out:
                out[code] = price
                if pas is not None:
                    pas[code] = p
    return out


def _match_col(mg: dict) -> int:
    """Pri tabuľke so stĺpcami (Match / Set 2 …) nájde stĺpec celého zápasu."""
    head = next((m for m in mg.get("ma", []) if not m.get("name")), None)
    if head:
        for i, p in enumerate(head.get("pa", [])):
            if (p.get("NA") or "").lower() in ("match", "zápas", "to win", "winner", "fulltime"):
                return i
    return 0


class Bet365LiveWS:
    _log_route = ("bet365", " LIVE (WS)")
    name = "Bet365 LIVE"
    group = "bet365-ws"

    def __init__(self, api_key: str, sports: list[str]):
        self.feed = WSRotator(B365_WS, api_key, sports, "bet365")

    def fetch(self) -> list[Event]:
        out = []
        for sport in self.feed.data:
            for raw in self.feed.snapshot(sport):
                ev = self._parse(raw, sport)
                if ev:
                    out.append(ev)
        return out

    @staticmethod
    def _parse(raw: dict, sport: str) -> Event | None:
        home, away = raw.get("home"), raw.get("away")
        if not home or not away:
            return None
        upd = (raw.get("updatedAtUTC") or 0) / 1000 or time.time()
        ss = raw.get("SS") or raw.get("score") or ""
        ev = Event(id=f"b365ws:{raw.get('fi')}", sport=sport, league=raw.get("league") or raw.get("CT") or "",
                   home=home, away=away, start=datetime.now(timezone.utc), live=True,
                   score=ss if sport in SCORE_SPORTS and "-" in ss and "," not in ss else None)
        url = b365_link(raw)
        fi = raw.get("fi")
        pas: dict = {}

        def q(price, code=None, p=None):
            p = p if p is not None else pas.get(code, {})
            return Quote("Bet365", price, url, upd, b365_slip(fi, p.get("ID"), p.get("OD")))
        mgs = {m.get("name"): m for m in raw.get("mg", [])}
        if sport == "soccer":
            mg = next((mgs[n] for n in RESULT_MG if n in mgs), None)
            if not mg:
                return None
            n2 = _by_n2(mg, pas)
            if {"1", "X", "2"} <= set(n2):
                for side, code in (("home", "1"), ("draw", "X"), ("away", "2")):
                    ev.add_quote("h2h", side, q(n2[code], code))
                dcm = _by_n2(mgs.get("Double Chance", {}), pas)
                for code in ("1X", "X2", "12"):
                    if code in dcm:
                        ev.add_quote("dc", code, q(dcm[code], code))
                return ev
            col = _match_col(mg)
            got = {}
            for name, pa in _rows(mg):
                n = norm_name(name)
                side = ("home" if n == norm_name(home) else "away" if n == norm_name(away)
                        else "draw" if n in ("draw", "tie", "x") else None)
                if side and col < len(pa):
                    got[side] = _price(pa[col])
                    pas[side] = pa[col]
            if set(k for k, v in got.items() if v) != {"home", "draw", "away"}:
                return None
        else:
            mg = next((mgs[n] for n in WINNER_MG if n in mgs), None)
            if not mg:
                return None
            n2 = _by_n2(mg, pas)
            if {"1", "2"} <= set(n2) and "X" not in n2:
                ev.add_quote("h2h", "home", q(n2["1"], "1"))
                ev.add_quote("h2h", "away", q(n2["2"], "2"))
                return ev
            col = _match_col(mg)
            rows = _rows(mg)
            if len(rows) != 2:
                return None
            got = {}
            for (name, pa), default in zip(rows, ("home", "away")):
                n = norm_name(name)
                side = "home" if n == norm_name(home) else "away" if n == norm_name(away) else default
                got[side] = _price(pa[col]) if col < len(pa) else None
                if col < len(pa):
                    pas[side] = pa[col]
            if set(k for k, v in got.items() if v) != {"home", "away"}:
                return None
        for side, price in got.items():
            if price:
                ev.add_quote("h2h", side, q(price, side))
        return ev
