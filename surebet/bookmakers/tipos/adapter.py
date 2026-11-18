"""Tipos ako adaptér zbernej vrstvy (in-process, priame HTTP; návrh a dôvody v INTEGRATION.md).

PRE-MATCH (vlákno `tipos-prematch`): raz za `cycle_sec` celá ponuka – katalóg športov, potom každý šport
stránkovane cez GetWebStandardEvents so všetkými známymi typmi trhov (GameIds). Odpoveď nesie celú ponuku
zápasu (počet detailov sedí s DetailCount), takže zoznam = detail a zápas je `complete`. Zápasy, ktoré
v úplne stiahnutom športe chýbajú, odchádzajú v ďalšej dávke ako `removed`.

LIVE (vlákno `tipos-live`): každých `live_sec` GetLiveEventsWL; každá odpoveď je úplný zoznam LIVE zápasov
(server nečaká ani neposiela rozdiely), takže dávka sa skladá z poslednej odpovede. Zoznam nesie len hlavné
trhy – úplný LIVE detail má web iba cez SignalR (`livehub`), čo adaptér nepoužíva (medzera v `gaps`).

Odmietnutie prístupu (401/403) zastaví oba zbery až do reštartu – žiadne ďalšie pokusy.
"""
from __future__ import annotations

import functools
import logging
import threading
import time
from dataclasses import replace
from typing import Callable

from ...ingestion.adapter import Adapter, BatchBuilder, Item
from ...ingestion.contract import Batch, Coverage, Fixture, Health
from . import INFO, api, mapping

log = logging.getLogger("surebet.bookmakers.tipos")

HEALTH_TTL = 30.0          # collect() sa volá každé ~2 s; po tomto čase bez dávky je zdroj v store „silent“
ERROR_PAUSE_SEC = 10.0
PAGE = 100                 # zápasov na stránku; futbal so všetkými trhmi ~5 MB/stránka (strop PoliteHTTP 16 MiB)
LIVE_GAP = ("LIVE zoznam nesie len hlavné trhy; úplný LIVE detail má web iba cez SignalR livehub "
            "(subscribeToEventDetail), ktorý adaptér nepoužíva")


class TiposAdapter(Adapter):
    """`threads=False`: zber riadi volajúci cez `cycle()` a `poll()` (testy bez vlákien a siete)."""

    def __init__(self, client, cycle_sec: float = 180.0, live_sec: float = 3.0,
                 clock: Callable[[], float] = time.time, threads: bool = True, page: int = PAGE):
        self.info = replace(INFO, live=live_sec > 0)
        self.client, self.clock, self.page = client, clock, page
        self.cycle_sec, self.live_sec = float(cycle_sec), float(live_sec)
        self.prematch_max_age = 2 * self.cycle_sec          # jeden zmeškaný prechod = kurzy expirujú
        self.live_max_age = max(10.0, 4 * self.live_sec)
        self._threads = threads
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._workers: list[threading.Thread] = []
        self._started = False
        self._builders = {"prematch": BatchBuilder(self.info.bookmaker, "prematch", clock),
                          "live": BatchBuilder(self.info.bookmaker, "live", clock)}
        self._items: dict[str, dict[str, Item]] = {"prematch": {}, "live": {}}
        self._games: set[int] = set()            # známe typy trhov (GameIds) naprieč športami
        self._probed: set[str] = set()
        self._sports: dict[str, str] = {}        # katalóg: ID -> názov (bez virtuálnych skratiek)
        self._declared: dict[str, tuple[int, int]] = {}   # šport -> (zápasy, trhy) podľa servera
        self._live_declared: dict[str, int] = {}
        self._passes = self._polls = 0
        self._pass_at = self._poll_at = 0.0      # čas posledného úplného prechodu / LIVE odpovede
        self._errors: dict[str, str | None] = {"prematch": None, "live": None}
        self._blocked: str | None = None

    # ------------------------------------------------------------------ životný cyklus
    def start(self) -> None:
        if self._started:
            return
        self._started = True
        if not self._threads:
            return
        loops = [("prematch", self.cycle, self.cycle_sec)] + ([("live", self.poll, self.live_sec)]
                                                               if self.info.live else [])
        for name, step, every in loops:
            t = threading.Thread(target=self._loop, args=(name, step, every), name=f"tipos-{name}", daemon=True)
            self._workers.append(t)
            t.start()

    def stop(self) -> None:
        self._stop.set()
        for t in self._workers:
            t.join(timeout=5.0)

    def _loop(self, name: str, step: Callable[[], None], every: float) -> None:
        while not self._stop.is_set() and not self._blocked:
            started = self.clock()
            try:
                step()
                self._errors[name] = None
            except api.ApiError as e:
                self._errors[name] = str(e)
                if e.blocked:
                    self._blocked = str(e)
                    log.error("Tipos %s: prístup odmietnutý (%s) – zber zastavený do reštartu", name, e)
                    return
                log.warning("Tipos %s: %s", name, e)
            except Exception as e:                                   # noqa: BLE001 – vlákno nesmie umrieť
                self._errors[name] = f"{type(e).__name__}: {e}"
                log.exception("Tipos %s: chyba zberu", name)
            wait = every - (self.clock() - started)
            if self._errors[name]:
                wait = max(wait, ERROR_PAUSE_SEC)
            if self._stop.wait(max(wait, 0.0)):
                return

    # ------------------------------------------------------------------ PRE-MATCH
    def cycle(self) -> None:
        """Jeden úplný prechod ponukou (v testoch sa volá priamo)."""
        cats, _ = self.client.categories()
        sports = {str(c["Base"]["Id"]): str(c["Base"].get("Name") or "") for c in cats
                  if not c.get("IsVirtual") and (c.get("Base") or {}).get("Id")}
        with self._lock:
            self._sports = sports
        for sport in sports:                     # typy trhov všetkých športov skôr, než sa stiahne prvý
            if sport not in self._probed and not self._stop.is_set():
                data, _ = self.client.events(sport, None, 1, 0)   # bez GameIds = hlavný typ + AvailableGames
                self._games |= api.game_ids(data)
                self._probed.add(sport)
        for sport in sports:
            if self._stop.is_set():
                return
            self._sport(sport)
        with self._lock:
            items = self._items["prematch"]
            for fid in [f for f, it in items.items() if it.token[0] not in sports]:
                del items[fid]
            for sport in [s for s in self._declared if s not in sports]:
                del self._declared[sport]
            self._passes += 1
            self._pass_at = self.clock()

    def _sport(self, sport: str) -> None:
        for attempt in (0, 1):
            games, seen, declared, skip, listed = sorted(self._games), {}, 0, 0, set()
            while True:
                data, at = self.client.events(sport, games, self.page, skip)
                self._games |= api.game_ids(data)
                listed |= api.available(data)
                declared = max(declared, int(data.get("UnpaginatedEventCount") or 0))
                rows = list(api.walk(data.get("EventTree")))
                for path, event in rows:
                    seen[str(event.get("Id"))] = (path, event, at)
                skip += self.page
                if not rows or skip >= declared or self._stop.is_set():
                    break
            # typ z filtra športu, o ktorý sme nežiadali (pribudol počas dňa) -> v zápasoch chýba, šport ešte raz;
            # typy, ktoré prišli priamo v zápasoch, už v odpovedi sú
            if attempt or listed <= set(games):
                break
        self._apply(sport, seen, declared)

    def _apply(self, sport: str, seen: dict, declared: int) -> None:
        markets = sum(int(event.get("DetailCount") or 0) for _path, event, _at in seen.values())
        with self._lock:
            items = self._items["prematch"]
            for fid, (path, event, at) in seen.items():
                self._put(fid, sport, path, event, at)
            if len(seen) >= declared and not self._stop.is_set():
                for fid in [f for f, it in items.items() if it.token[0] == sport and f not in seen]:
                    del items[fid]
            self._declared[sport] = (declared, markets)

    def _put(self, fid: str, sport: str, path: tuple, event: dict, at: float) -> None:
        """Pod zámkom. Token = obsah zápasu; nezmenený obsah drží ten istý objekt (lacné porovnanie v collect)."""
        items = self._items["prematch"]
        old = items.get(fid)
        if old is not None and old.confirmed_at > at:
            return                               # refresh() medzitým priniesol novší stav
        league = tuple((str(b.get("Id") or ""), str(b.get("Name") or "")) for b in path)
        key = (sport, league, event)
        token = old.token if old is not None and old.token == key else key
        items[fid] = Item(fid, token, at, functools.partial(self._prematch_fixture, sport, league, event, at))

    def _prematch_fixture(self, sport: str, league: tuple, event: dict, at: float) -> Fixture:
        path = tuple({"Id": i, "Name": n} for i, n in league)
        return mapping.prematch(sport, path, event, confirmed_at=at, max_age=self.prematch_max_age, observed_at=at)

    # ------------------------------------------------------------------ LIVE
    def poll(self) -> None:
        """Jedna LIVE odpoveď = úplný stav LIVE ponuky."""
        sports, at = self.client.live()
        with self._lock:
            old_items = self._items["live"]
            items: dict[str, Item] = {}
            markets = 0
            for sport in sports:
                sid = str(sport.get("ID"))
                for event in sport.get("Events") or ():
                    fid = str(event.get("ID"))
                    key = (sid, mapping.live_key(event))
                    old = old_items.get(fid)
                    token = old.token if old is not None and old.token == key else key
                    items[fid] = Item(fid, token, at, functools.partial(self._live_fixture, sid, event, at))
                    markets += int(event.get("DetailsCount") or 0)
            self._items["live"] = items
            self._live_declared = {"sports": len(sports), "fixtures": len(items), "markets": markets}
            self._polls += 1
            self._poll_at = at

    def _live_fixture(self, sport: str, event: dict, at: float) -> Fixture:
        return mapping.live(sport, event, confirmed_at=at, max_age=self.live_max_age, observed_at=at)

    # ------------------------------------------------------------------ rozhranie adaptéra
    def collect(self) -> list[Batch]:
        now = self.clock()
        with self._lock:
            pre = [it for it in self._items["prematch"].values() if now <= it.confirmed_at + self.prematch_max_age]
            live = list(self._items["live"].values())
            out = [self._builders["prematch"].build(pre, self._prematch_health(now), self._prematch_coverage())]
            if self.info.live:
                out.append(self._builders["live"].build(live, self._live_health(now), self._live_coverage()))
        return out

    def resync(self, source: str) -> None:
        if source in self._builders:
            with self._lock:
                self._builders[source].reset()

    def ready(self, live: bool = False) -> bool:
        return self._polls > 0 if live else self._passes > 0

    def refresh(self, fixture_id: str) -> bool:
        """Overenie jedného zápasu pred upozornením: LIVE = nová LIVE odpoveď, PRE-MATCH = detail zápasu."""
        if self._blocked:
            return False
        try:
            if fixture_id in self._items["live"]:
                self.poll()
                return fixture_id in self._items["live"]
            if fixture_id not in self._items["prematch"]:
                return False
            data, at = self.client.event(fixture_id)
        except api.ApiError as e:
            if e.blocked:
                self._blocked = str(e)
            log.warning("Tipos refresh %s: %s", fixture_id, e)
            return False
        hits = [(path, event) for path, event in api.walk((data.get("Event") or {}).get("EventTree"))
                if str(event.get("Id")) == fixture_id]
        if len(hits) != 1:                      # zápas už beží (IsLiveAvailable) alebo zmizol z ponuky
            return False
        with self._lock:
            old = self._items["prematch"].get(fixture_id)
            if old is None:
                return False
            self._put(fixture_id, old.token[0], *hits[0], at)
        return True

    def status(self) -> dict:
        with self._lock:
            return {"passes": self._passes, "last_pass_at": self._pass_at or None, "live_polls": self._polls,
                    "last_live_at": self._poll_at or None, "errors": dict(self._errors), "blocked": self._blocked,
                    "sports": len(self._sports), "game_types": len(self._games),
                    "fixtures": {k: len(v) for k, v in self._items.items()}, "http": self.client.stats()}

    # ------------------------------------------------------------------ stav a pokrytie (pod zámkom)
    def _down(self) -> Health | None:
        if self._blocked:
            return Health(False, "blocked", (f"prístup odmietnutý: {self._blocked}",), HEALTH_TTL)
        if not self._started:
            return Health(False, "stopped", ("zber nebol spustený",), HEALTH_TTL)
        if self._stop.is_set():
            return Health(False, "stopped", ("zber je zastavený",), HEALTH_TTL)
        return None

    def _alive(self, name: str) -> bool:
        return not self._threads or any(t.name == f"tipos-{name}" and t.is_alive() for t in self._workers)

    def _prematch_health(self, now: float) -> Health:
        down = self._down()
        if down:
            return down
        if not self._alive("prematch"):
            return Health(False, "stopped", ("vlákno PRE-MATCH zberu skončilo",), HEALTH_TTL)
        if not self._passes:
            return Health(False, "syncing", ("prvý prechod ponukou ešte nedobehol",), HEALTH_TTL)
        if now - self._pass_at > self.prematch_max_age:
            why = self._errors["prematch"] or "prechod ponukou trvá príliš dlho"
            return Health(False, "stale", (f"posledný úplný prechod pred {now - self._pass_at:.0f} s: {why}",),
                          HEALTH_TTL)
        return Health(True, "ok", (), HEALTH_TTL)

    def _live_health(self, now: float) -> Health:
        down = self._down()
        if down:
            return down
        if not self._alive("live"):
            return Health(False, "stopped", ("vlákno LIVE zberu skončilo",), HEALTH_TTL)
        if not self._polls:
            return Health(False, "syncing", ("prvá LIVE odpoveď ešte neprišla",), HEALTH_TTL)
        if now - self._poll_at > self.live_max_age:
            why = self._errors["live"] or "LIVE odpoveď mešká"
            return Health(False, "stale", (f"posledná LIVE odpoveď pred {now - self._poll_at:.0f} s: {why}",),
                          HEALTH_TTL)
        return Health(True, "ok", (), HEALTH_TTL)

    def _prematch_coverage(self) -> Coverage:
        fetched = [s for s in self._sports if s in self._declared]
        declared = {"sports": len(self._sports), "fixtures": sum(self._declared[s][0] for s in fetched),
                    "markets": sum(self._declared[s][1] for s in fetched)}
        gaps = () if self.info.live else ("TIPOS_LIVE_SEC=0: LIVE zápasy sa nezbierajú",)
        pending = {"sports": len(self._sports) - len(fetched)}
        return Coverage(declared, pending, complete=self._passes > 0 and not pending["sports"], gaps=gaps)

    def _live_coverage(self) -> Coverage:
        return Coverage(dict(self._live_declared), {}, complete=self._polls > 0, gaps=(LIVE_GAP,))


def build() -> TiposAdapter:
    """Adaptér z `surebet.config`. Bez siete – spojenia otvára až `start()`."""
    from ... import config
    from ...ingestion.transport.http import PoliteHTTP

    def http(lane: str, timeout: float) -> PoliteHTTP:
        return PoliteHTTP(api.BASE, api.HEADERS, name="tipos", min_interval=config.TIPOS_MIN_INTERVAL, lane=lane,
                          timeout=timeout, max_in_flight=1)

    live_http = http("live", 10) if config.TIPOS_LIVE_SEC > 0 else None
    return TiposAdapter(api.TiposClient(http("prematch", 30), live_http), cycle_sec=config.TIPOS_CYCLE_SEC,
                        live_sec=config.TIPOS_LIVE_SEC)
