"""Tipos ako adaptér zbernej vrstvy (in-process, priame HTTP; návrh a dôvody v INTEGRATION.md).

PRE-MATCH (vlákno `tipos-prematch`): raz za `cycle_sec` celá ponuka – katalóg športov, potom každý šport
stránkovane cez GetWebStandardEvents so všetkými známymi typmi trhov (GameIds). Odpoveď nesie celú ponuku
zápasu (počet detailov sedí s DetailCount), takže zoznam = detail a zápas je `complete`. Zápasy, ktoré
v úplne stiahnutom športe chýbajú, odchádzajú v ďalšej dávke ako `removed`.

LIVE: zoznam GetLiveEventsWL (vlákno `tipos-live`) objavuje LIVE zápasy a nesie len hlavné trhy. Úplnú ponuku
každého zápasu dáva SignalR `livehub` (vlákno `tipos-hub`, jedno WebSocket spojenie ako web): subscribeToEventDetail
vráti celý zápas a server potom pri každej zmene pošle celý zápas znova (eventDetailChanged). Tichý zápas (prestávka,
bez zmien) server neposiela; platnosť drží živé spojenie (keepalive), kontrola proti zoznamu a nový odber po
REFRESH_SEC. Zápas s overeným odberom ide z detailu (complete), ostatné zo zoznamu (len hlavné trhy, medzera
v `gaps`). Kým detail pokrýva všetky zápasy, zoznam sa pýta len raz za HUB_LIST_SEC alebo hneď po liveEventsCountChanged.

Odmietnutie prístupu (401/403) zastaví všetky zbery až do reštartu – žiadne ďalšie pokusy.
"""
from __future__ import annotations

import collections
import functools
import logging
import math
import threading
import time
from dataclasses import replace
from typing import Callable, NamedTuple

from ...ingestion.adapter import Adapter, BatchBuilder, Item
from ...ingestion.contract import Batch, Coverage, Fixture, Health
from . import INFO, api, mapping, signalr

log = logging.getLogger("surebet.bookmakers.tipos")

HEALTH_TTL = 30.0          # collect() sa volá každé ~2 s; po tomto čase bez dávky je zdroj v store „silent“
ERROR_PAUSE_SEC = 10.0
PAGE = 100                 # zápasov na stránku; futbal so všetkými trhmi ~5 MB/stránka (strop PoliteHTTP 16 MiB)
LIVE_GAP = "SignalR detail nie je zapojený: LIVE zoznam nesie len hlavné trhy"
# SignalR (merania 17. 11. 2026 v INTEGRATION.md)
SUBSCRIBE, UNSUBSCRIBE, COUNT = "subscribeToEventDetail", "unsubscribeFromEventDetail", "subscribeToLiveEventsCount"
HUB_LIST_SEC = 15.0        # zoznam, keď detail pokrýva všetky zápasy (už len objavovanie nových a skončených)
REFRESH_SEC = 120.0        # tichý zápas server neposiela (prestávka) -> po tomto čase nový odber = nová úplná snímka
RETRY_SEC = 30.0           # zápas, ktorého detail server nedal (null/chyba/bez odpovede), skúsiť znova
RECONNECT_SEC = 10.0       # ako web po výpadku spojenia
INVOKE_TIMEOUT = 20.0      # web: subscriptionTimeoutMs
MAX_IN_FLIGHT = 5          # súbežné volania hubu (odbery sa tak rozložia v čase)
LIST_LAG_SEC = 5.0         # zoznam býva o 1 s za detailom aj o 2,3 s pred ním; dlhšia nezhoda bez správy = strata


class Detail(NamedTuple):
    event: dict
    at: float                # prijatie (výsledok odberu alebo eventDetailChanged)
    declared: int | None


def _odds(event: dict) -> dict:
    """Stav zápasu (kľúč None) a ID detailu -> (stav typu, stav detailu, Suspended, kurzy (TipID, Rate, stav))
    na porovnanie zoznamu s detailom; stratená správa o pozastavení mení stav, nie cenu."""
    out: dict = {None: event.get("State") or 0}
    out.update({d.get("ID"): (game.get("State") or 0, d.get("State") or 0, bool(d.get("Suspended")),
                              tuple((o.get("TipID"), o.get("Rate"), o.get("State") or 0)
                                    for o in d.get("OddsList") or ()))
                for group in event.get("GameGroups") or () for game in group.get("Games") or ()
                for d in game.get("Details") or ()})
    return out


class TiposAdapter(Adapter):
    """`threads=False`: zber riadi volajúci cez `cycle()`, `poll()` a `hub_step()` (testy bez vlákien a siete).
    `hub` = továreň SignalR spojenia (`signalr.connect`); None = LIVE len zo zoznamu."""

    def __init__(self, client, cycle_sec: float = 180.0, live_sec: float = 3.0,
                 clock: Callable[[], float] = time.time, threads: bool = True, page: int = PAGE,
                 hub: Callable[[], signalr.Connection] | None = None):
        self.info = replace(INFO, live=live_sec > 0)
        self.client, self.clock, self.page = client, clock, page
        self.cycle_sec, self.live_sec = float(cycle_sec), float(live_sec)
        self.hub = hub if self.info.live else None
        self.prematch_max_age = 2 * self.cycle_sec          # jeden zmeškaný prechod = kurzy expirujú
        self.live_max_age = max(10.0, 4 * self.live_sec)
        self._threads = threads
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()           # LIVE zoznam hneď (zmena počtu zápasov, výpadok SignalR)
        self._workers: list[threading.Thread] = []
        self._started = False
        self._builders = {"prematch": BatchBuilder(self.info.bookmaker, "prematch", clock),
                          "live": BatchBuilder(self.info.bookmaker, "live", clock)}
        self._items: dict[str, dict[str, Item]] = {"prematch": {}}
        self._games: set[int] = set()            # známe typy trhov (GameIds) naprieč športami
        self._probed: set[str] = set()
        self._sports: dict[str, str] = {}        # katalóg: ID -> názov (bez virtuálnych skratiek)
        self._declared: dict[str, tuple[int, int, int]] = {}   # šport -> (deklarované zápasy, trhy, chýbajúce zápasy)
        self._list: dict[str, tuple[str, dict, float]] = {}   # LIVE zoznam: zápas -> (šport, zápas, čas)
        self._live_sports = 0
        self._passes = self._polls = 0
        self._pass_at = self._poll_at = 0.0      # čas posledného úplného prechodu / LIVE odpovede
        self._errors: dict[str, str | None] = {"prematch": None, "live": None, "hub": None}
        self._pass_errors: dict[str, str] = {}   # športy, ktoré zlyhali v poslednom DOKONČENOM prechode (health)
        self._pass_failed: dict[str, str] = {}   # zlyhania prebiehajúceho prechodu; do `_pass_errors` pri dokončení
        self._pass_all_failed = False            # posledný dokončený prechod nestiahol ani jeden šport
        self._blocked: str | None = None
        # SignalR (mení len vlákno hubu, pod zámkom)
        self._hub_up = False
        self._hub_at = 0.0                       # posledný rámec spojenia (aj keepalive)
        self._detail: dict[str, Detail] = {}
        self._proof: dict[str, float] = {}       # zápas -> posledná správa servera o ňom (výsledok odberu/zmena)
        self._subs: set[str] = set()
        self._inflight: dict[str, tuple[str, str | None, float]] = {}   # I volania -> (metóda, zápas, odoslané)
        self._retry: dict[str, float] = {}
        self._refused: set[str] = set()          # posledný odber vrátil null (server detail zápasu nemá)
        self._suspect: dict[str, float] = {}     # zápas -> prvý zoznam, ktorý nesedel s detailom
        self._hub_stats: collections.Counter = collections.Counter()

    # ------------------------------------------------------------------ životný cyklus
    def start(self) -> None:
        if self._started:
            return
        self._started = True
        if not self._threads:
            return
        loops = [("prematch", self.cycle, self.cycle_sec, None)]
        if self.info.live:
            loops.append(("live", self.poll, self._list_every, self._wake))
        for name, step, every, wake in loops:
            t = threading.Thread(target=self._loop, args=(name, step, every, wake), name=f"tipos-{name}",
                                 daemon=True)
            self._workers.append(t)
            t.start()
        if self.hub is not None:
            t = threading.Thread(target=self._hub_loop, name="tipos-hub", daemon=True)
            self._workers.append(t)
            t.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        for t in self._workers:
            t.join(timeout=5.0)

    def _loop(self, name: str, step: Callable[[], None], every: float | Callable[[], float],
              wake: threading.Event | None) -> None:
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
            wait = (every() if callable(every) else every) - (self.clock() - started)
            if self._errors[name]:
                wait = max(wait, ERROR_PAUSE_SEC)
            (wake or self._stop).wait(max(wait, 0.0))
            if self._stop.is_set():
                return
            if wake is not None:
                wake.clear()

    # ------------------------------------------------------------------ PRE-MATCH
    def _pressure(self, lane: str, elapsed: float, target: float, pending: int = 0,
                  overdue: int = 0) -> None:
        """Pruh nestíhal svoj nominálny interval = skutočný tlak na čerstvosť (nič sa neloguje)."""
        http = getattr(self.client, lane, None)
        setter = getattr(http, "set_demand", None)
        if setter is not None:
            setter(elapsed > target, pending=pending, overdue=overdue)

    def cycle(self) -> None:
        """Jeden úplný prechod ponukou (v testoch sa volá priamo)."""
        started = self.clock()
        cats, _ = self.client.categories()
        sports = {str(c["Base"]["Id"]): str(c["Base"].get("Name") or "") for c in cats
                  if not c.get("IsVirtual") and (c.get("Base") or {}).get("Id")}
        with self._lock:
            self._sports = sports
            self._pass_failed = {}               # `_pass_errors` platí, kým tento prechod nedobehne (žiadne čistenie)
        for sport in sports:                     # typy trhov všetkých športov skôr, než sa stiahne prvý
            if sport not in self._probed and not self._stop.is_set():
                try:
                    data, _ = self.client.events(sport, None, 1, 0)   # bez GameIds = hlavný typ + AvailableGames
                except api.ApiError as e:
                    self._sport_error(sport, e)
                    continue
                self._games |= api.game_ids(data)
                self._probed.add(sport)
        for sport in sports:
            if self._stop.is_set():
                return
            try:
                self._sport(sport)
            except api.ApiError as e:
                self._sport_error(sport, e)
        with self._lock:
            items = self._items["prematch"]
            for fid in [f for f, it in items.items() if it.token[0] not in sports]:
                del items[fid]
            for sport in [s for s in self._declared if s not in sports]:
                del self._declared[sport]
            self._passes += 1
            self._pass_at = self.clock()
            self._pass_errors, self._pass_failed = self._pass_failed, {}
            # „ani jeden šport“ sa počíta z katalógu TOHTO prechodu: ďalší prechod môže katalóg zmeniť
            self._pass_all_failed = bool(self._pass_errors) and len(self._pass_errors) >= len(sports)
            now = self.clock()
            pending = sum(d[2] for d in self._declared.values())
            overdue = sum(1 for it in items.values() if now - it.confirmed_at > self.cycle_sec)
        self._pressure("http", now - started, self.cycle_sec, pending, overdue)

    def _sport(self, sport: str) -> None:
        for attempt in (0, 1):
            games, seen, declared, skip, listed = sorted(self._games), {}, 0, 0, set()
            counts, end, pages = set(), False, set()
            while True:
                data, at = self.client.events(sport, games, self.page, skip)
                self._games |= api.game_ids(data)
                listed |= api.available(data)
                declared = max(declared, int(data.get("UnpaginatedEventCount") or 0))
                counts.add(int(data.get("UnpaginatedEventCount") or 0))
                rows = list(api.walk(data.get("EventTree")))
                for path, event in rows:
                    seen[str(event.get("Id"))] = (path, event, at)
                skip += self.page
                # koniec ponuky pozorovaný: krátka/prázdna stránka, alebo stiahnuté všetko deklarované
                end = len(rows) < self.page or bool(declared and skip >= declared)
                if end or self._stop.is_set():
                    break
                # server ignoruje skip a vracia už videnú stránku bez počtu zápasov -> koniec ponuky sa nikdy
                # nepozoruje (predtým nekonečné stránkovanie); šport je neúplný a prechod ide ďalším športom
                ids = tuple(str(event.get("Id")) for _path, event in rows)
                if not declared and ids in pages:
                    raise api.ApiError("events: tá istá stránka sa opakuje (server ignoruje skip)")
                pages.add(ids)
            # typ z filtra športu, o ktorý sme nežiadali (pribudol počas dňa) -> v zápasoch chýba, šport ešte raz;
            # typy, ktoré prišli priamo v zápasoch, už v odpovedi sú
            if attempt or listed <= set(games):
                break
        # počet sa medzi stránkami zmenil = posun stránok mohol zápas preskočiť -> nič sa neodstraňuje
        self._apply(sport, seen, declared, complete=end and len(counts) == 1)

    def _sport_error(self, sport: str, e: api.ApiError) -> None:
        """Zlyhanie jedného športu nesmie zastaviť ostatné (inak ich kurzy po dvoch prechodoch expirujú);
        blokovanie a pauza pruhu (429/503) prechod zastavia. Neúplný šport drží `pending` a nič sa z neho neodstraňuje."""
        if e.blocked or e.paused:
            raise e
        log.warning("Tipos šport %s: %s – ostatné športy pokračujú", sport, e)
        with self._lock:
            self._pass_failed[sport] = str(e)    # celý prechod tým nie je úplný (health)
            if sport in self._declared:          # nikdy nedokončený šport je v pending už ako chýbajúci
                declared, markets, missing = self._declared[sport]
                self._declared[sport] = (declared, markets, max(1, missing))

    def _apply(self, sport: str, seen: dict, declared: int, complete: bool) -> None:
        markets = sum(int(event.get("DetailCount") or 0) for _path, event, _at in seen.values())
        with self._lock:
            items = self._items["prematch"]
            for fid, (path, event, at) in seen.items():
                self._put(fid, sport, path, event, at)
            if complete and len(seen) >= declared and not self._stop.is_set():
                for fid in [f for f, it in items.items() if it.token[0] == sport and f not in seen]:
                    del items[fid]
                # úplný prechod športu nahradil zlyhanie jeho sondy v tom istom prechode
                self._pass_failed.pop(sport, None)
            missing = max(0, declared - len(seen))
            self._declared[sport] = (declared, markets, missing if complete else max(1, missing))

    def _put(self, fid: str, sport: str, path: tuple, event: dict, at: float) -> None:
        """Pod zámkom. Token = obsah zápasu; nezmenený obsah drží ten istý objekt (lacné porovnanie v collect)
        a nové dekódovanie sa hneď zahodí – inak by adaptér držal dva grafy celej ponuky (peak 2×)."""
        items = self._items["prematch"]
        old = items.get(fid)
        if old is not None and old.confirmed_at > at:
            return                               # refresh() medzitým priniesol novší stav
        league = tuple((str(b.get("Id") or ""), str(b.get("Name") or "")) for b in path)
        key = (sport, league, event)
        if old is not None and old.token == key:
            # Obsah rovnaký: podrž starý graf, len posuň potvrdenie (snímka po resyncu musí mať aktuálny čas).
            if at > old.confirmed_at:
                token = old.token
                items[fid] = Item(fid, token, at,
                                  functools.partial(self._prematch_fixture, token[0], token[1], token[2], at))
            return
        items[fid] = Item(fid, key, at, functools.partial(self._prematch_fixture, sport, league, event, at))

    def _prematch_fixture(self, sport: str, league: tuple, event: dict, at: float) -> Fixture:
        path = tuple({"Id": i, "Name": n} for i, n in league)
        return mapping.prematch(sport, path, event, confirmed_at=at, max_age=self.prematch_max_age, observed_at=at)

    # ------------------------------------------------------------------ LIVE: zoznam
    def poll(self) -> None:
        """Jedna odpoveď GetLiveEventsWL = úplný zoznam LIVE zápasov (objavenie + hlavné trhy ako náhrada)."""
        started, target = self.clock(), self._list_every()
        sports, at = self.client.live()
        listed = {str(e.get("ID")): (str(s.get("ID")), e, at) for s in sports for e in s.get("Events") or ()}
        with self._lock:
            for fid in self._lagging(listed, at):      # zoznam má kurz, ktorý detail nedostal -> nový odber
                self._proof.pop(fid, None)
                self._hub_stats["lagging"] += 1
            self._list = listed
            self._live_sports = len(sports)
            self._polls += 1
            self._poll_at = at
            now = self.clock()
            pending = sum(1 for fid in self._list if self._usable(fid, now) is None)
        self._pressure("live_http", self.clock() - started, target, pending=pending)

    def _lagging(self, listed: dict, at: float) -> list[str]:
        """Pod zámkom. Zápasy, ktorých detail nesedí so zoznamom (kurz, stav zápasu/typu/detailu/kurzu, chýbajúci
        trh) aspoň LIST_LAG_SEC a server o nich medzitým nič neposlal. Krátka nezhoda je bežná v oboch smeroch:
        zoznam zaostáva za detailom do ~1 s, ale ~10 % zmien ukáže skôr než detail (až o 2,3 s, meranie)."""
        out = []
        for fid, (_sid, event, _at) in listed.items():
            d = self._detail.get(fid)
            mine = _odds(d.event) if d is not None else None
            if mine is None or all(mine.get(k) == odds for k, odds in _odds(event).items()):   # aj chýbajúci trh
                self._suspect.pop(fid, None)
                continue
            first = self._suspect.get(fid)
            if first is None or d.at > first:    # nová správa servera (celý zápas) -> merať odznova
                self._suspect[fid] = at
            elif at - first >= LIST_LAG_SEC:
                del self._suspect[fid]
                out.append(fid)
        for fid in self._suspect.keys() - listed.keys():
            del self._suspect[fid]
        return out

    def _list_every(self) -> float:
        with self._lock:
            covered = self._covered(self.clock()) and not self._suspect   # nezhodu overiť skôr
            return max(self.live_sec, HUB_LIST_SEC) if covered else self.live_sec

    def _live_fixture(self, sport: str, event: dict, at: float, no_offer: bool = False) -> Fixture:
        fixture = mapping.live(sport, event, confirmed_at=at, max_age=self.live_max_age, observed_at=at)
        return replace(fixture, complete=True) if no_offer else fixture

    def _detail_fixture(self, sport: str, event: dict, at: float, confirmed_at: float) -> Fixture:
        return mapping.live(sport, event, confirmed_at=confirmed_at, max_age=self.live_max_age, observed_at=at,
                            detail=True)

    # ------------------------------------------------------------------ LIVE: SignalR detail
    def _hub_loop(self) -> None:
        while not self._stop.is_set() and not self._blocked:
            conn = None
            try:
                conn = self.hub()
                self.hub_open(conn)
                while not self._stop.is_set() and not self._blocked:
                    self.hub_step(conn)
            except api.ApiError as e:
                self._errors["hub"] = str(e)
                if e.blocked:
                    self._blocked = str(e)
                    log.error("Tipos SignalR: prístup odmietnutý (%s) – zber zastavený do reštartu", e)
                    return
                log.warning("Tipos SignalR: %s", e)
            except signalr.HubError as e:
                self._errors["hub"] = str(e)
                log.warning("Tipos SignalR: %s – nové spojenie o %.0f s", e, RECONNECT_SEC)
            except Exception as e:                                   # noqa: BLE001 – vlákno nesmie umrieť
                self._errors["hub"] = f"{type(e).__name__}: {e}"
                log.exception("Tipos SignalR: chyba")
            finally:
                if conn is not None:
                    conn.close()
                self.hub_closed()
            if self._stop.wait(RECONNECT_SEC):
                return

    def hub_open(self, conn: signalr.Connection) -> None:
        """Nové spojenie: odber počtu LIVE zápasov (web to robí tiež); odbery detailov pošle hub_step()."""
        now = self.clock()
        with self._lock:
            self._hub_up, self._hub_at = True, now
            self._errors["hub"] = None
            self._hub_stats["connects"] += 1
        i = conn.invoke(COUNT, api.LANGUAGE)
        with self._lock:
            self._inflight[i] = (COUNT, None, now)

    def hub_closed(self) -> None:
        """Spojenie skončilo: detail bez živého spojenia sa nedá potvrdiť -> zápasy hneď zo zoznamu."""
        with self._lock:
            self._hub_up = False
            for state in (self._detail, self._proof, self._subs, self._inflight, self._retry, self._suspect,
                          self._refused):
                state.clear()
        self._wake.set()

    def hub_step(self, conn: signalr.Connection, wait: float = 1.0) -> None:
        """Jedno kolo: dorovnať odbery so zoznamom, prijať najviac jeden rámec (testy volajú priamo)."""
        now = self.clock()
        with self._lock:
            plan = self._hub_plan(now)
        if plan:
            token = self.client.live_token()
            for method, fid in plan:
                i = conn.invoke(method, api.LANGUAGE, token, int(fid))
                with self._lock:
                    self._inflight[i] = (method, fid, now)
        before = conn.bytes
        msgs = conn.recv(wait)
        now = self.clock()
        with self._lock:
            if msgs is None:
                if now - self._hub_at > conn.keepalive:
                    raise signalr.HubError(f"{now - self._hub_at:.0f} s bez rámca (KeepAliveTimeout "
                                           f"{conn.keepalive:.0f} s)")
                return
            self._hub_at = now
            self._hub_stats["frames"] += 1
            self._hub_stats["chars"] += conn.bytes - before
            for m in msgs:
                self._hub_message(m, now)

    def _hub_plan(self, now: float) -> list[tuple[str, str]]:
        """Pod zámkom. Odhlásiť skončené zápasy, prihlásiť nové a tie, ktorých odber server dlho nepotvrdil."""
        for i, (method, fid, sent) in list(self._inflight.items()):
            if now - sent > INVOKE_TIMEOUT:
                del self._inflight[i]
                self._hub_stats["timeouts"] += 1
                if fid is not None and method == SUBSCRIBE:
                    self._subs.add(fid)          # server mohol odber prijať: evidovať, aby sa dal odhlásiť
                    self._retry[fid] = now + RETRY_SEC
        busy = {fid for _m, fid, _t in self._inflight.values()}
        plan = []
        room = MAX_IN_FLIGHT - len(self._inflight)
        # skončený zápas ostáva v _subs, kým odhlásenie neodíde (export ho vylučuje už neprítomnosť v zozname)
        for fid in [f for f in self._subs if f not in self._list and f not in busy][:max(room, 0)]:
            self._drop(fid)
            plan.append((UNSUBSCRIBE, fid))
        for fid in [f for f in self._retry if f not in self._list]:
            del self._retry[fid]
        self._refused &= self._list.keys()
        room -= len(plan)
        for fid in self._list:
            if room <= 0:
                break
            if fid in busy or self._retry.get(fid, 0.0) > now:
                continue
            if fid in self._subs:
                if now - self._proof.get(fid, -math.inf) <= REFRESH_SEC:
                    continue
                self._hub_stats["resubscribes"] += 1
            plan.append((SUBSCRIBE, fid))
            room -= 1
        return plan

    def _hub_message(self, m: tuple, now: float) -> None:
        """Pod zámkom. Výsledok volania alebo správa hubu."""
        if m[0] == "result":
            _kind, i, value, error = m
            method, fid, _sent = self._inflight.pop(i, (None, None, 0.0))
            if method == COUNT:
                self._count(value)
            elif method == SUBSCRIBE and fid is not None:
                if not error and isinstance(value, dict) and str(value.get("ID")) == fid:
                    self._subs.add(fid)
                    self._set_detail(fid, value, now)
                else:                            # null = zápas server nemá (skončil); E = chyba volania
                    self._hub_stats["errors" if error else "refused"] += 1
                    self._drop(fid)
                    self._retry[fid] = now + RETRY_SEC
                    if not error and value is None:
                        self._refused.add(fid)
            return
        _kind, method, args = m
        name = method.casefold()
        if name == "eventdetailchanged" and len(args) >= 3:
            fid = str(args[1])
            if fid not in self._subs:
                self._hub_stats["ignored"] += 1      # po odhlásení alebo pred potvrdením odberu
            elif isinstance(args[2], dict) and str(args[2].get("ID")) == fid:
                self._hub_stats["pushes"] += 1
                self._set_detail(fid, args[2], now)
            else:
                self._hub_stats["refused"] += 1
                self._drop(fid)
                self._retry[fid] = now + RETRY_SEC
        elif name == "liveeventscountchanged" and args:
            self._count(args[0])

    def _set_detail(self, fid: str, event: dict, now: float) -> None:
        self._detail[fid] = Detail(event, now, mapping.live_declared(event, detail=True))
        self._proof[fid] = now
        self._refused.discard(fid)

    def _drop(self, fid: str) -> None:
        self._subs.discard(fid)
        self._detail.pop(fid, None)
        self._proof.pop(fid, None)

    def _count(self, value) -> None:
        """Počet LIVE zápasov podľa servera; iný než v poslednom zozname -> zoznam hneď."""
        count = value.get("Count") if isinstance(value, dict) else None
        if isinstance(count, int) and count != len(self._list):
            self._wake.set()

    # ------------------------------------------------------------------ LIVE: stav (pod zámkom)
    def _hub_fresh(self, now: float) -> bool:
        return self._hub_up and now - self._hub_at <= self.live_max_age

    def _usable(self, fid: str, now: float) -> Detail | None:
        """Detail, ktorý sa smie poslať: živé spojenie a odber potvrdený serverom do REFRESH_SEC (+ čas na nový
        odber, aby zápas medzi starou a novou snímkou nepreskakoval na zoznam)."""
        if not self._hub_fresh(now) or now - self._proof.get(fid, -math.inf) > REFRESH_SEC + INVOKE_TIMEOUT:
            return None
        return self._detail.get(fid)

    def _no_offer(self, fid: str, event: dict) -> bool:
        """Server odber odmietol (null) a ani zoznam nemá trh: nie je čo zbierať (web: „Udalosť už nie je aktívna“;
        skončené zápasy a mŕtve snookerové zápasy, ktoré zoznam ešte nesie). Nový odber o RETRY_SEC to overuje."""
        return fid in self._refused and not event.get("DetailsCount") and not event.get("GameGroups")

    def _covered(self, now: float) -> bool:
        return self.hub is not None and self._hub_fresh(now) and all(
            self._usable(f, now) or self._no_offer(f, e) for f, (_s, e, _a) in self._list.items())

    def _live_items(self, now: float) -> list[Item]:
        out = []
        for fid, (sid, event, at) in self._list.items():
            d = self._usable(fid, now)
            if d is not None:                    # stav platí k poslednému rámcu spojenia (zmeny chodia hneď)
                out.append(Item(fid, ("detail", sid, mapping.live_key(d.event)), self._hub_at,
                                functools.partial(self._detail_fixture, sid, d.event, d.at, self._hub_at)))
            else:
                empty = self._no_offer(fid, event)
                out.append(Item(fid, ("list", sid, empty, mapping.live_key(event)), at,
                                functools.partial(self._live_fixture, sid, event, at, empty)))
        return out

    # ------------------------------------------------------------------ rozhranie adaptéra
    def collect(self) -> list[Batch]:
        now = self.clock()
        with self._lock:
            pre = [it for it in self._items["prematch"].values() if now <= it.confirmed_at + self.prematch_max_age]
            out = [self._builders["prematch"].build(pre, self._prematch_health(now), self._prematch_coverage())]
            if self.info.live:
                out.append(self._builders["live"].build(self._live_items(now), self._live_health(now),
                                                        self._live_coverage(now)))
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
            if fixture_id in self._list:
                self.poll()
                return fixture_id in self._list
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
        now = self.clock()
        with self._lock:
            hub = {"up": self._hub_up, "frame_age": round(now - self._hub_at, 1) if self._hub_at else None,
                   "subscribed": len(self._subs), "detail": sum(1 for f in self._list if self._usable(f, now)),
                   "no_offer": sum(1 for f, (_s, e, _a) in self._list.items() if self._no_offer(f, e)),
                   "in_flight": len(self._inflight), **self._hub_stats} if self.hub is not None else None
            return {"passes": self._passes, "last_pass_at": self._pass_at or None, "live_polls": self._polls,
                    "last_live_at": self._poll_at or None, "errors": dict(self._errors), "blocked": self._blocked,
                    "sports": len(self._sports), "game_types": len(self._games),
                    "fixtures": {"prematch": len(self._items["prematch"]), "live": len(self._list)},
                    "hub": hub, "http": self.client.stats()}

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
        failed = self._pass_errors
        why = "; ".join(f"{s}: {e}" for s, e in list(failed.items())[:3])
        if self._pass_all_failed:                       # nestiahol sa žiadny šport = systémové zlyhanie
            return Health(False, "stale", (f"posledný prechod nestiahol žiadny šport ({why})",), HEALTH_TTL)
        # zlyhaný šport je v pokrytí `pending`, jeho kurzy dobehnú cez max_age; ostatné športy sú čerstvé
        return Health(True, "ok", (f"posledný prechod nedokončil {len(failed)} športov ({why})",) if failed else (),
                      HEALTH_TTL)

    def _live_health(self, now: float) -> Health:
        down = self._down()
        if down:
            return down
        if not self._alive("live"):
            return Health(False, "stopped", ("vlákno LIVE zberu skončilo",), HEALTH_TTL)
        if not self._polls:
            return Health(False, "syncing", ("prvá LIVE odpoveď ešte neprišla",), HEALTH_TTL)
        # kým detail pokrýva všetky zápasy, zoznam slúži len na objavovanie a pýta sa zriedka
        limit = max(self.live_max_age, 3 * HUB_LIST_SEC) if self._covered(now) else self.live_max_age
        if now - self._poll_at > limit:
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
        if missing := sum(self._declared[s][2] for s in fetched):
            pending["fixtures"] = missing
        return Coverage(declared, pending, complete=self._passes > 0 and not any(pending.values()), gaps=gaps)

    def _live_coverage(self, now: float) -> Coverage:
        """Deklarované trhy: zo SignalR detailu, kde ho máme, inak DetailsCount zoznamu (býva zastaraný)."""
        markets = missing = 0
        for fid, (_sid, event, _at) in self._list.items():
            d = self._usable(fid, now)
            if d is None:
                missing += not self._no_offer(fid, event)
                markets += int(event.get("DetailsCount") or 0)
            else:
                markets += int(d.declared or 0)
        declared = {"sports": self._live_sports, "fixtures": len(self._list), "markets": markets}
        if self.hub is None:
            return Coverage(declared, {}, complete=self._polls > 0, gaps=(LIVE_GAP,))
        gaps = ()
        if missing:
            why = self._errors["hub"] or ("SignalR spojenie nie je otvorené" if not self._hub_fresh(now)
                                          else "odber detailu čaká alebo ho server odmietol")
            gaps = (f"LIVE zápasy bez SignalR detailu majú len hlavné trhy zo zoznamu ({why})",)
        return Coverage(declared, {"fixtures": missing}, complete=self._polls > 0 and not missing, gaps=gaps)


def build() -> TiposAdapter:
    """Adaptér z `surebet.config`. Bez siete – spojenia otvára až `start()`."""
    from ... import config
    from ...ingestion.transport.http import PoliteHTTP

    def http(lane: str, timeout: float) -> PoliteHTTP:
        live = lane == "live"
        return PoliteHTTP(api.BASE, api.HEADERS, name="tipos", min_interval=config.TIPOS_MIN_INTERVAL, lane=lane,
                          timeout=timeout, max_in_flight=1, redirects=False,   # 3xx = brána prístupu, fail closed
                          rate_initial_rps=(config.TIPOS_LIVE_INITIAL_RPS if live else config.TIPOS_INITIAL_RPS),
                          rate_adaptive_ceiling_rps=(config.TIPOS_LIVE_ADAPTIVE_CEILING_RPS if live
                                                     else config.TIPOS_ADAPTIVE_CEILING_RPS),
                          rate_hard_max_rps=(config.TIPOS_LIVE_HARD_MAX_RPS if live else config.TIPOS_HARD_MAX_RPS),
                          rate_window_sec=(config.TIPOS_LIVE_RATE_WINDOW_SEC if live
                                           else config.TIPOS_RATE_WINDOW_SEC),
                          rate_state=config.TIPOS_RATE_STATE)

    live_http = http("live", 10) if config.TIPOS_LIVE_SEC > 0 else None
    hub = functools.partial(signalr.connect, live_http) if live_http is not None else None
    return TiposAdapter(api.TiposClient(http("prematch", 30), live_http), cycle_sec=config.TIPOS_CYCLE_SEC,
                        live_sec=config.TIPOS_LIVE_SEC, hub=hub)
