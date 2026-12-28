"""Tipos ako adaptér zbernej vrstvy (in-process, priame HTTP; návrh a dôvody v INTEGRATION.md).

PRE-MATCH (vlákno `tipos-prematch`): raz za `cycle_sec` celá ponuka – katalóg športov, potom každý šport
stránkovane cez GetWebStandardEvents so všetkými známymi typmi trhov (GameIds). Odpoveď nesie celú ponuku
zápasu (počet detailov sedí s DetailCount), takže zoznam = detail a zápas je `complete`. Zápasy, ktoré
v úplne stiahnutom športe chýbajú, odchádzajú v ďalšej dávke ako `removed`.
Prvá čiastočná odpoveď po úplnom zápase prenesie celý zápas s vlastnými časmi trhov. Pri ďalšom rovnakom
obsahu sa cez `mc` posúvajú len časy vrátených trhov a hlavičky, pôvod pozorovania ostáva nezmenený.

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
import hashlib
import logging
import math
import threading
import time
from concurrent.futures import CancelledError, Future
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any, Callable, Iterable, NamedTuple

from ...ingestion.adapter import BaseHttpAdapter, Item, market_times, same_selection_metadata
from ...ingestion.contract import OPEN, Batch, Coverage, Fixture, Health, Market, market_confirmed_at
from ...ingestion.freshness import LEGACY_MODE, PrematchFreshnessPolicy
from ...ingestion.refresh import CollectionObservation, RefreshResult, STATUS_NOT_FOUND, bind_collection
from ...ingestion.overlap import OverlapConsumer, ScheduledTask, select_capacity_aware_batch
from ...ingestion.transport.http import PaidResponse, PoliteHTTP, Result
from ...ingestion.transport.pool import (MarketObservation, PacedWorkerPool, SourceCapabilities,
                                         merge_partial_and_authoritative)
from ...providers import RateLimiter
from . import INFO, api, mapping, signalr
log = logging.getLogger("surebet.bookmakers.tipos")

HEALTH_TTL = 30.0          # collect() sa volá každé ~2 s; po tomto čase bez dávky je zdroj v store „silent“
ERROR_PAUSE_SEC = 10.0
PAGE = 100                 # predvolená bezpečná veľkosť stránky (100..300 otestovateľné; živý limit neoverený)
FAST_CYCLE_SEC = 45.0      # rýchla vrstva (dynamické GameIds z mapping.RULES); plný prechod beží s cyklom `cycle_sec`
MAX_FAST_PER_FULL = 4      # ochrana proti vyhladovaniu plného prechodu (max. N rýchlych cyklov medzi plnými)
DEFAULT_WORKERS = 1        # konzervatívny legacy štart pre bulk endpoint
MAX_WORKERS_TECHNICAL = 10
LIVE_GAP = "SignalR detail nie je zapojený: LIVE zoznam nesie len hlavné trhy"
SUBSCRIBE, UNSUBSCRIBE, COUNT = "subscribeToEventDetail", "unsubscribeFromEventDetail", "subscribeToLiveEventsCount"
HUB_LIST_SEC = 15.0        # zoznam, keď detail pokrýva všetky zápasy (už len objavovanie nových a skončených)
REFRESH_SEC = 120.0        # tichý zápas server neposiela (prestávka) -> po tomto čase nový odber = nová úplná snímka
RETRY_SEC = 30.0           # zápas, ktorého detail server nedal (null/chyba/bez odpovede), skúsiť znova
RECONNECT_SEC = 10.0       # ako web po výpadku spojenia
INVOKE_TIMEOUT = 20.0      # web: subscriptionTimeoutMs
MAX_IN_FLIGHT = 5          # súbežné volania hubu (odbery sa tak rozložia v čase)
LIST_LAG_SEC = 5.0         # zoznam býva o 1 s za detailom aj o 2,3 s pred ním; dlhšia nezhoda bez správy = strata
_REVIEW_CACHE_TTL_SEC = 30.0  # strop prepočtu collect_review_evidence pri opakovaných status() volaniach
REPAIR_SHORT_BATCH = 6     # ohraničená dávka opráv neúplných detailov za plný prechod (rešpektuje tempo)


class Detail(NamedTuple):
    event: dict
    at: float                # prijatie (výsledok odberu alebo eventDetailChanged)
    declared: int | None



@dataclass(slots=True)
class _PrematchState:
    """Kompaktný stav jedného PRE-MATCH zápasu (bez držania surových dekódovaných slovníkov v RAM)."""
    sport: str
    league: tuple[tuple[str, str], ...]
    fixture: Fixture
    obs: dict[str, MarketObservation]
    last_auth_started_at: float
    last_auth_at: float
    has_partial: bool = False
    observation: CollectionObservation | None = None


def _content_signature(fx: Fixture) -> bytes:
    """16-bajtový blake2b odtlačok obsahu zápasu (bez časových značiek) – šetrí duplicitnú kópiu Fixture v RAM."""
    h = hashlib.blake2b(digest_size=16)
    h.update(f"{fx.id}\x1f{fx.name}\x1f{fx.sport_raw}\x1f{fx.competition}\x1f{fx.start}\x1f{fx.status}\x1f"
             f"{int(fx.complete)}\x1f{fx.declared_markets}\x1f{fx.url}\x1f".encode("utf-8"))
    for namespace, ref in sorted(fx.refs.items()):
        h.update(f"\x1d{namespace}\x1f{ref}".encode("utf-8"))
    for m in fx.markets:
        h.update(f"\x1e{m.id}\x1f{m.type_id}\x1f{m.name}\x1f{m.status}\x1f{m.note}\x1f".encode("utf-8"))
        for s in m.selections:
            h.update(f"\x1d{s.id}\x1f{s.name}\x1f{s.price}\x1f{s.status}\x1f{s.role}".encode("utf-8"))
    return h.digest()


def _confirmation(previous: Market, incoming: Market) -> Market | None:
    """Pri nezmenenom obsahu ostáva pôvod jeho prvého pozorovania, nie posledného potvrdenia."""
    confirmed = replace(previous, confirmed_at=incoming.confirmed_at)
    if replace(confirmed, observed_at=incoming.observed_at) != incoming:
        return None
    # Dataclass porovnanie vynecháva extra na trhu aj výberoch.
    before, after = dict(previous.extra), dict(incoming.extra)
    before.pop("overview_request_id", None)
    after.pop("overview_request_id", None)
    if before != after or any(not same_selection_metadata(a, b) for a, b in zip(previous.selections, incoming.selections)):
        return None
    return replace(confirmed, selections=incoming.selections)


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


class _YieldPage(Exception):
    """Stránka uvoľní slot ešte pred odoslaním, termín prevezme C4."""


class _PrematchHTTP(PoliteHTTP):
    """Vyber ďalší POST pred obsadením HTTP slotu. Tempo naďalej vynucuje spoločný limiter."""

    _C4_LIMIT = 2  # naraz čakajúce POSTy aj najdlhšia séria pri čakajúcej stránke

    def __init__(self, *args, **kwargs):
        super().__init__(*args, rate_wait=self._pace, **kwargs)
        self._closing = False
        self._turn = threading.Condition()
        self._urgent, self._pages = collections.deque(), collections.deque()
        self._waiting = collections.deque()
        self._active = 0
        self._local = threading.local()
        self._dispatch = None
        self._paid = False
        self._burst = 0
        self._last = -math.inf
        self._stats = collections.Counter()
        self._flights: dict[str, Future] = {}

    def detail(self, fid, deadline_ms, fetch):
        """Zdieľaj iba ešte neodoslaný Ext. Každý čakateľ overuje vlastný trh."""
        with self.priority(deadline_ms):
            while not self.paused() and time.monotonic() < self._local.deadline:
                try:
                    return self._detail_turn(fid, fetch)
                except CancelledError:
                    continue
            return None

    def _detail_turn(self, fid, fetch):
        with self._turn:
            flight = self._flights.get(fid)
            owner = flight is None
            if owner:
                flight = self._flights[fid] = Future()
            else:
                self._stats["joined"] += 1
                self._turn.notify_all()
        if owner:
            self._local.flight = (fid, flight)
            state = None
            try:
                state = fetch(fid)
            finally:
                with self._turn:
                    self._seal()
                del self._local.flight
                if not flight.cancelled():
                    flight.set_result(state)
        while not self.paused():
            remaining = self._local.deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                result = flight.result(timeout=min(.25, remaining))
            except TimeoutError:
                continue
            return result if time.monotonic() < self._local.deadline and not self.paused() else None
        return None

    def _seal(self):
        if hasattr(self._local, "flight"):
            fid, flight = self._local.flight
            if self._flights.get(fid) is flight:
                del self._flights[fid]

    @contextmanager
    def priority(self, deadline_ms):
        self._local.deadline = time.monotonic() + (deadline_ms if deadline_ms is not None else 10000) / 1000
        try:
            yield
        finally:
            del self._local.deadline

    def close_queue(self):
        with self._turn:
            self._closing = True
            self._turn.notify_all()

    def _access_stopped(self):
        return self._closing or super()._access_stopped()

    def _unavailable(self, endpoint):
        now = self.clock()
        if self._access_stopped():
            return Result(False, error="blocked", started_at=now, finished_at=now)
        if now < self.paused_until or self.rate.paused():
            return self._paused(endpoint, now)
        return None

    def _pace(self, key, interval):
        # Pri zmene intervalu vráť čakanie do prerušiteľného radu pred slotom.
        with self._turn:
            now = time.monotonic()
            self._check_deadline(max(now, self._last + interval))
            if self._last + interval > now:
                raise _YieldPage
        if not self._paid:
            RateLimiter.wait(key, interval)
        with self._turn:
            self._paid = True  # aj expirácia po wait odovzdá termín ďalšiemu
            now = time.monotonic()
            self._check_deadline(now)
            if self._urgent and self._dispatch is not self._urgent[0]:
                self._stats["preempted"] += 1
                raise _YieldPage
            self._paid = False
            self._active += 1
            self._last = now
            if self._urgent:
                if self._local.endpoint == "event":
                    self._seal()
                self._urgent.popleft()
                self._stats["queue_ms"] += round((self._local.head - self._local.start) * 1000)
                self._stats["budget_ms"] += round((now - self._local.head) * 1000)
                self._stats["admitted"] += 1
            else:
                self._pages.popleft()
                self._stats["background_admitted"] += 1
                self._urgent.extend(self._waiting)
                self._waiting.clear()
                self._burst = len(self._urgent) if self._pages else 0
            self._dispatch = None
            self._turn.notify_all()

    def _check_deadline(self, now):
        if now >= getattr(self._local, "deadline", math.inf):
            self._stats["expired"] += 1
            self._local.expired = True
            raise api.ApiError("C4: vypršal čas pred odoslaním")

    def post(self, path, body, endpoint="other", headers=None, *, ticket=None):
        if self._proxy_error is not None:
            return super().post(path, body, endpoint, headers, ticket=ticket)
        self._local.start = time.monotonic()
        self._local.endpoint = endpoint
        self._local.head = None
        self._local.expired = False
        deadline = getattr(self._local, "deadline", math.inf)
        urgent = deadline != math.inf
        queue = self._urgent if urgent else self._pages
        slot = object()
        with self._turn:
            unavailable = self._unavailable(endpoint)
            if unavailable is not None:
                return unavailable
            if urgent and len(self._urgent) + len(self._waiting) >= self._C4_LIMIT:
                self._stats["rejected"] += 1
                raise api.ApiError("C4: plný rad")
            if urgent and self._pages:
                if self._burst >= self._C4_LIMIT:
                    queue = self._waiting
                    self._stats["deferred"] += 1
                else:
                    self._burst += 1
            elif not urgent and not self._pages:
                self._burst = len(self._urgent)
            queue.append(slot)
            self._turn.notify_all()
        try:
            while True:
                with self._turn:
                    while True:
                        unavailable = self._unavailable(endpoint)
                        if unavailable is not None:
                            return unavailable
                        now = time.monotonic()
                        self._check_deadline(now)
                        wait = deadline - now
                        if (self._dispatch is None and self._active < self.max_in_flight
                                and (self._urgent or self._pages)[0] is slot):
                            if self._local.head is None:
                                self._local.head = now
                            delay = self._last + self.interval - now
                            if delay <= 0:
                                self._dispatch = slot
                                break
                            wait = min(wait, delay)
                        # Externý ACCESS-STOP môže vzniknúť aj bez notify od HTTP vlákna.
                        self._turn.wait(min(wait, .25) if self._stop_file is not None else
                                        (None if wait == math.inf else wait))
                try:
                    result = super().post(path, body, endpoint, headers, ticket=ticket)
                except _YieldPage:
                    with self._turn:
                        self._dispatch = None
                        self._turn.notify_all()
                    continue
                if urgent:
                    with self._turn:
                        self._stats["http_ms"] += round(result.elapsed * 1000)
                return result
        finally:
            with self._turn:
                if self._dispatch is slot:
                    self._dispatch = None
                for pending in (self._urgent, self._waiting, self._pages):
                    if slot in pending:
                        pending.remove(slot)
                        if pending is self._urgent and self._pages:
                            # Uvoľnenú rezerváciu má prvý čakajúci C4, nie novší príchod.
                            if self._waiting:
                                self._urgent.append(self._waiting.popleft())
                            else:
                                self._burst -= 1
                        break
                else:
                    self._active -= 1
                if not self._pages and self._waiting:
                    self._urgent.extend(self._waiting)
                    self._waiting.clear()
                if self._local.expired and hasattr(self._local, "flight"):
                    fid, flight = self._local.flight
                    if self._flights.get(fid) is flight:
                        # Prebuď náhradníka až po vrátení slotu aj rezervácie priority.
                        self._seal()
                        flight.cancel()
                self._turn.notify_all()

    def c4_stats(self):
        with self._turn:
            return dict(self._stats, pending=len(self._urgent), waiting=len(self._waiting), background=len(self._pages))


class TiposAdapter(BaseHttpAdapter):
    """`threads=False`: zber riadi volajúci cez `cycle()`, `poll()` a `hub_step()` (testy bez vlákien a siete).
    `hub` = továreň SignalR spojenia (`signalr.connect`); None = LIVE len zo zoznamu."""

    def __init__(self, client, cycle_sec: float = 180.0, live_sec: float = 3.0,
                 clock: Callable[[], float] = time.time, threads: bool = True, page: int = PAGE,
                 hub: Callable[[], signalr.Connection] | None = None, *,
                 fast_cycle_sec: float = FAST_CYCLE_SEC,
                 freshness: PrematchFreshnessPolicy | None = None,
                 overlap: OverlapConsumer | None = None,
                 exclude_srl: bool = True,
                 workers: int = DEFAULT_WORKERS,
                 max_fast_per_full: int | None = None,
                 proxy: Any = None):
        super().__init__(replace(INFO, live=live_sec > 0), clock=clock)
        self.client = client
        self.page = max(1, int(page))
        self.cycle_sec, self.live_sec = float(cycle_sec), float(live_sec)
        self.fast_cycle_sec = max(0.0, float(fast_cycle_sec))
        self.hub = hub if self.info.live else None
        self._freshness = freshness if freshness is not None else PrematchFreshnessPolicy(mode=LEGACY_MODE)
        self.prematch_max_age = self._freshness.effective_candidate_max_age(2 * self.cycle_sec)
        self.live_max_age = max(10.0, 4 * self.live_sec)
        self._overlap = overlap
        self.exclude_srl = bool(exclude_srl)
        self._workers_count = max(1, min(MAX_WORKERS_TECHNICAL, int(workers)))
        if max_fast_per_full is None:
            auto_cap = int(math.ceil(self.cycle_sec / max(self.fast_cycle_sec, 1.0))) + 1 if self.fast_cycle_sec > 0 else MAX_FAST_PER_FULL
            self._max_fast_per_full = max(MAX_FAST_PER_FULL, auto_cap)
        else:
            self._max_fast_per_full = max(1, int(max_fast_per_full))
        self._proxy = proxy
        self._threads = threads
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()           # LIVE zoznam hneď (zmena počtu zápasov, výpadok SignalR)
        self._workers: list[threading.Thread] = []
        self._started = False
        self._items: dict[str, dict[str, Item]] = {"prematch": {}}
        self._prematch_state: dict[str, _PrematchState] = {}
        self._games: set[int] = set()            # známe typy trhov (GameIds) naprieč športami
        self._probed: set[str] = set()
        self._sports: dict[str, str] = {}        # katalóg: ID -> názov (bez virtuálnych skratiek a SRL)
        self._declared: dict[str, tuple[int, int, int]] = {}   # šport -> (deklarované zápasy, trhy, chýbajúce zápasy)
        self._short: dict[str, dict[str, dict]] = {}
        self._last_repair = ""
        self._repair_error: str | None = None
        self._repair_result: dict | None = None
        self._state_version = 0
        self._review_lock = threading.Lock()
        self._review_cache: dict[int, tuple[int, float, list[dict[str, Any]]]] = {}
        self._list: dict[str, tuple[str, dict, float]] = {}   # LIVE zoznam: zápas -> (šport, zápas, čas)
        self._live_sports = 0
        self._passes = self._polls = self._fast_passes = 0
        self._pass_at = self._poll_at = self._fast_pass_at = 0.0
        self._last_full_started = self._last_fast_started = 0.0
        self._fast_since_full = 0
        self._fast_req_seq = 0
        self._filtered_srl_events = 0
        self._boosted: set[str] = set()
        self._scheduler_stats: collections.Counter = collections.Counter()
        self._errors: dict[str, str | None] = {"prematch": None, "live": None, "hub": None}
        self._pass_errors: dict[str, str] = {}   # športy, ktoré zlyhali v poslednom DOKONČENOM prechode (health)
        self._pass_failed: dict[str, str] = {}   # zlyhania prebiehajúceho prechodu; do `_pass_errors` pri dokončení
        self._sport_retry_at: dict[str, float] = {}
        self._pass_all_failed = False            # posledný dokončený prechod nestiahol ani jeden šport
        self._pass_received = False
        self._blocked: str | None = None
        self._last_capacity: dict[str, Any] | None = None
        # Proxy trasu podporuje len HTTP transport (PREMATCH aj LIVE zoznam cez PoliteHTTP).
        # SignalR WebSocket proxy nepoužije – kombinácia LIVE detail + proxy je nepodporovaná a fail-closed
        # znamená žiadny socket: hub sa potlačí, NIKDY nevznikne priame spojenie mimo nakonfigurovanej proxy.
        proxy_active = False
        if proxy is not None:
            en = getattr(proxy, "enabled", None)
            proxy_active = bool(en) if en is not None else getattr(proxy, "mode", "direct") != "direct"
        self._live_detail_disabled: str | None = None
        if proxy_active and self.hub is not None:
            self.hub = None
            self._live_detail_disabled = "proxy_transport_unsupported"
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
        t = threading.Thread(target=self._prematch_loop, name="tipos-prematch", daemon=True)
        self._workers.append(t)
        t.start()
        if self.info.live:
            tl = threading.Thread(target=self._loop, args=("live", self.poll, self._list_every, self._wake),
                                  name="tipos-live", daemon=True)
            self._workers.append(tl)
            tl.start()
        if self.hub is not None:
            th = threading.Thread(target=self._hub_loop, name="tipos-hub", daemon=True)
            self._workers.append(th)
            th.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        http = getattr(self.client, "http", None)
        if isinstance(http, _PrematchHTTP):
            http.close_queue()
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

    def _is_access_stopped(self) -> bool:
        http = getattr(self.client, "http", None)
        checker = getattr(http, "_access_stopped", None)
        return bool(checker()) if callable(checker) else False

    def _is_paused(self) -> bool:
        http = getattr(self.client, "http", None)
        checker = getattr(http, "paused", None)
        return bool(checker()) if callable(checker) else False

    def _prematch_loop(self) -> None:
        """Dvojvrstvový PRE-MATCH plánovač v jednom vlákne: plný prechod + rýchla vrstva bez vyhladovania."""
        while not self._stop.is_set() and not self._blocked and not self._is_access_stopped():
            now = self.clock()
            need_full = (
                self._passes == 0
                or self.fast_cycle_sec <= 0.0
                or (now - self._last_full_started) >= self.cycle_sec
                or self._fast_since_full >= self._max_fast_per_full
            )
            if need_full and self._passes > 0 and self._fast_since_full >= self._max_fast_per_full:
                self._scheduler_stats["starvation_guard_triggers"] += 1
            started = self.clock()
            try:
                if need_full:
                    self._last_full_started = started
                    self.cycle()
                    self._fast_since_full = 0
                else:
                    self._last_fast_started = started
                    self.fast_cycle()
                    self._fast_since_full += 1
                self._errors["prematch"] = None
            except api.ApiError as e:
                self._errors["prematch"] = str(e)
                if e.blocked:
                    self._blocked = str(e)
                    log.error("Tipos prematch: prístup odmietnutý (%s) – zber zastavený do reštartu", e)
                    return
                log.warning("Tipos prematch: %s", e)
            except Exception as e:                                   # noqa: BLE001 – vlákno nesmie umrieť
                self._errors["prematch"] = f"{type(e).__name__}: {e}"
                log.exception("Tipos prematch: chyba zberu")
            now = self.clock()
            next_full = self._last_full_started + self.cycle_sec
            next_step = next_full
            # Chybný šport si ponechá pôvodnú lehotu. Výpadok celej vetvy alebo pauza platí pre všetky.
            if not self.fast_cycle_sec and not self._errors["prematch"]:
                self._sport_retry_at = {
                    s: self._sport_retry_at[s] if self._sport_retry_at.get(s, 0) > started else next_full
                    for s in self._pass_errors
                }
                if (self._last_capacity and not self._repair_error and not self._pass_all_failed
                        and not any(d[2] for s, d in self._declared.items() if s not in self._pass_errors)):
                    next_step = min(next_full, started + self._last_capacity["shortest_target_sec"],
                                    *self._sport_retry_at.values())
            if self.fast_cycle_sec > 0.0 and self._passes > 0 and self._fast_since_full < self._max_fast_per_full:
                next_step = min(next_full, max(self._last_fast_started, self._last_full_started) + self.fast_cycle_sec)
            wait = next_step - now
            if self._errors["prematch"]:
                wait = max(wait, ERROR_PAUSE_SEC)
            if self._stop.wait(max(wait, 0.0)):
                return

    # ------------------------------------------------------------------ PRE-MATCH
    def _pressure(self, lane: str, elapsed: float, target: float, pending: int = 0,
                  overdue: int = 0) -> None:
        """PREMATCH môže stihnúť celý katalóg, ale zmeškať kratší termín prioritného športu."""
        http = getattr(self.client, lane, None)
        setter = getattr(http, "set_demand", None)
        if setter is not None:
            missed = (lane == "http" and self._last_capacity is not None
                      and self._last_capacity["missed_matched_targets"] > 0)
            if lane == "http" and self._last_capacity and not self.fast_cycle_sec:
                target = min(target, self._last_capacity["shortest_target_sec"])
            setter(elapsed > target or missed, pending=pending, overdue=overdue)

    def _call_events(self, sport: str, games: list[int] | None, top: int, skip: int,
                     endpoint: str = "events") -> tuple[dict, float, float, PaidResponse | None]:
        """Only this page's accepted response may travel with its decoded events."""
        before = self.clock()
        paid = []
        if isinstance(self.client, api.TiposClient):
            data, at = self.client.events(sport, games, top, skip, endpoint=endpoint, on_paid=paid.append)
        else:
            data, at = self.client.events(sport, games, top, skip)
        getter = getattr(self.client, "last_request_started_at", None)
        started = getter() if callable(getter) else None
        if started is None or started > at:
            started = min(before, at)
        return data, at, float(started), paid[0] if len(paid) == 1 else None

    def _ordered_sports(self, sports: Iterable[str], *,
                        targets: dict[str, set[str]] | None = None) -> list[str]:
        """C3 určuje poradie plného zberu a konkrétne ciele rýchleho prechodu."""
        if self._overlap is not None:
            try:
                self._overlap.reload()
            except Exception:
                log.warning("Tipos: nedostupná aktualizácia overlapu")
        sport_list = list(sports)
        if not sport_list:
            self._last_capacity = None
            return []
        now = self.clock()
        prioritized: dict[str, float] = {}
        active_arb_sports: set[str] = set()
        sport_age: dict[str, float] = {}
        with self._lock:
            boosted = set(self._boosted)
            states = list(self._prematch_state.items())
        sport_start_in: dict[str, float] = {}
        matches = candidates = open_candidates = 0
        for fid, st in states:
            if st.sport not in sport_list:
                continue
            age = max(0.0, now - st.fixture.confirmed_at) if st.fixture.confirmed_at else self.fast_cycle_sec
            if st.sport not in sport_age or age > sport_age[st.sport]:
                sport_age[st.sport] = age
            if st.fixture.start is not None and st.fixture.start > now:
                start_in = st.fixture.start - now
                if st.sport not in sport_start_in or start_in < sport_start_in[st.sport]:
                    sport_start_in[st.sport] = start_in
            entry = self._overlap.entry(self.info.bookmaker, fid, now) if self._overlap is not None else None
            matches += entry is not None
            if fid in boosted or (entry is not None and entry.refresh_priority):
                candidates += 1
                # Čerstvá hlavička po úzkom prehľade neznamená čerstvé kurzy zvyšku zápasu.
                fx = st.fixture
                if fx.status != OPEN or fx.extra.get("is_live") or not fx.start or fx.start <= now:
                    continue
                open_candidates += 1
                oldest = min((at for m in fx.markets if m.semantics and m.status == OPEN
                              and any(s.offered for s in m.selections)
                              and (at := market_confirmed_at(fx, m, strict=True)[0]) is not None
                              and 0 <= now - at <= fx.max_age), default=None)
                if oldest is None:
                    continue
                prioritized[st.sport] = max(prioritized.get(st.sport, 0.0), now - oldest)
                if targets is not None:
                    targets.setdefault(st.sport, set()).add(fid)
                if entry is not None and entry.active_arb_candidate:
                    active_arb_sports.add(st.sport)
        target = max(15.0, float(self.fast_cycle_sec or self.cycle_sec))
        # Bez samostatnej rýchlej vrstvy obslúži prioritné športy celý prechod.
        # Jeho spodnú hranicu určuje spoločný AdaptiveRate, nie počet workerov.
        priority_target = target * 0.5 if self.fast_cycle_sec else min(target * 0.5, 60.0)
        tasks = [
            ScheduledTask(
                fixture_id=s,
                age_sec=prioritized.get(s, sport_age.get(s, target)),
                target_sec=priority_target if s in prioritized else target,
                matched=s in prioritized,
                active_arb=s in active_arb_sports,
                start_in_sec=sport_start_in.get(s),
            )
            for s in sport_list
        ]
        http = getattr(self.client, "http", None)
        avail_rps = 1.0 / max(getattr(http, "interval", 1.0), 0.1)
        assessment = select_capacity_aware_batch(tasks, batch_size=len(tasks), available_rps=avail_rps,
                                                 background_reserve_share=0.15)
        capacity = assessment.as_dict()
        capacity["shortest_target_sec"] = priority_target if prioritized else target
        overlap = self._overlap.status(now) if self._overlap is not None else {}
        capacity.update(planned_at=now, overlap_available=overlap.get("available", False),
                        overlap_age_sec=overlap.get("age_sec"), overlap_error=bool(overlap.get("error")),
                        overlap_matches=matches, priority_candidates=candidates, priority_open=open_candidates)
        capacity["priority_sports"] = len(prioritized)
        self._last_capacity = capacity
        if not prioritized:
            return sport_list
        self._scheduler_stats["overlap_prioritized_sports"] += len(prioritized)
        sel = list(assessment.selected_ids)
        return [s for s in sel if s in prioritized] + [s for s in sport_list if s not in prioritized or s not in sel]

    def _run_sports(self, sports: list[str], fn: Callable[[str], None]) -> None:
        """Spracuj športy sekvenčne alebo cez spoločný limitovaný pool."""
        workers = self._workers_count
        http = getattr(self.client, "http", None)
        if isinstance(http, PoliteHTTP):
            # Pri pomalom tempe stačí jeden ďalší čakajúci šport; zvyšok nech neblokuje C4.
            workers = min(workers, 1 + math.ceil(1 / max(http.interval, 0.1)))
        self._scheduler_stats["catalog_workers"] = workers
        if workers <= 1 or len(sports) <= 1:
            for sport in sports:
                if self._stop.is_set() or self._blocked or self._is_access_stopped():
                    return
                try:
                    fn(sport)
                except api.ApiError as e:
                    self._sport_error(sport, e)
            return
        pool = PacedWorkerPool(max_workers=workers, clock=self.clock, name="tipos-prematch-pool")
        try:
            futs = [(sport, pool.submit(sport, lambda s=sport: fn(s))[0]) for sport in sports]
            for sport, fut in futs:
                if self._stop.is_set() or self._blocked or self._is_access_stopped():
                    break
                try:
                    fut.result()
                except api.ApiError as e:
                    self._sport_error(sport, e)
        finally:
            pool.stop()

    def cycle(self) -> None:
        """Jeden úplný prechod ponukou (plná vrstva; v testoch sa volá priamo)."""
        if self._blocked or self._is_access_stopped():
            return
        started = self.clock()
        cats, _ = self.client.categories()
        sports: dict[str, str] = {}
        for c in cats:
            if c.get("IsVirtual"):
                continue
            base = c.get("Base") or {}
            sid = base.get("Id")
            if not sid:
                continue
            sname = str(base.get("Name") or "")
            if self.exclude_srl and mapping.is_srl_category(sname):
                self._filtered_srl_events += 1
                continue
            sports[str(sid)] = sname
        with self._lock:
            self._sports = sports
            self._pass_failed = {s: reason for s, reason in self._pass_errors.items()
                                 if s in sports and self._sport_retry_at.get(s, 0) > started}
            self._pass_received = False
            self._repair_error = None
        ready = [s for s in sports if s not in self._pass_failed]
        for sport in ready:                      # typy trhov všetkých športov skôr, než sa stiahne prvý
            if sport not in self._probed and not self._stop.is_set():
                try:
                    data, _at, _req_at, _ = self._call_events(sport, None, 1, 0, endpoint="events")
                except api.ApiError as e:
                    self._sport_error(sport, e)
                    continue
                self._games |= api.game_ids(data) | set(mapping.classified_game_ids(sport))
                self._probed.add(sport)
        self._run_sports(self._ordered_sports(ready), self._sport)
        if (not self._pass_failed and not self._stop.is_set() and not self._blocked
                and all(s in self._declared and not self._declared[s][2] for s in sports)):
            self._repair_short(sports)
        with self._lock:
            items = self._items["prematch"]
            for fid in [f for f, it in items.items() if it.token[0] not in sports]:
                del items[fid]
                if self._prematch_state.pop(fid, None) is not None:
                    self._state_version += 1
            for sport in [s for s in self._declared if s not in sports]:
                del self._declared[sport]
                self._short.pop(sport, None)
            self._passes += 1
            self._pass_at = self.clock()
            self._pass_errors, self._pass_failed = self._pass_failed, {}
            self._pass_all_failed = not self._pass_received and bool(sports) and len(self._pass_errors) >= len(sports)
            now = self.clock()
            if now - started > self.cycle_sec:
                self._scheduler_stats["full_deadlines_missed"] += 1
            pending = sum(d[2] for d in self._declared.values())
            overdue = sum(1 for it in items.values() if now - it.confirmed_at > self.cycle_sec)
        self._pressure("http", now - started, self.cycle_sec, pending, overdue)

    def fast_cycle(self) -> None:
        """Rýchla vrstva: aktualizuje iba dynamicky klasifikované GameIds z `mapping.RULES` bez mazania zvyšku."""
        if self._blocked or self._is_access_stopped():
            return
        started = self.clock()
        with self._lock:
            sports = dict(self._sports)
        if not sports:
            cats, _ = self.client.categories()
            sports = {
                str(c["Base"]["Id"]): str(c["Base"].get("Name") or "")
                for c in cats
                if not c.get("IsVirtual") and (c.get("Base") or {}).get("Id")
                and not (self.exclude_srl and mapping.is_srl_category(c["Base"].get("Name")))
            }
            with self._lock:
                self._sports = sports
        mapped_sports = [s for s in sports if mapping.classified_game_ids(s)]
        targets: dict[str, set[str]] = {}
        ordered = self._ordered_sports(mapped_sports, targets=targets)
        if targets:
            ordered = [s for s in ordered if s in targets]
        self._run_sports(ordered, lambda s: self._sport_fast(s, targets.get(s)))
        now = self.clock()
        with self._lock:
            self._fast_passes += 1
            self._fast_pass_at = now
            if self.fast_cycle_sec > 0.0 and (now - started) > self.fast_cycle_sec:
                self._scheduler_stats["fast_deadlines_missed"] += 1
            pending = sum(d[2] for d in self._declared.values())
            overdue = sum(1 for fid, it in self._items["prematch"].items()
                          if (not targets or fid in targets.get(self._prematch_state[fid].sport, ()))
                          and self.fast_cycle_sec > 0.0 and now - it.confirmed_at > self.fast_cycle_sec)
        if self.fast_cycle_sec > 0.0:
            self._pressure("http", now - started, self.fast_cycle_sec, pending, overdue)

    def _repair_short(self, sports: dict[str, str]) -> None:
        """Opraví najviac `REPAIR_SHORT_BATCH` neúplných detailov za plný prechod s férovou rotáciou."""
        candidates = sorted((fid, s) for s in sports for fid in self._short.get(s, ()))
        if not candidates or self._is_access_stopped() or self._is_paused():
            return
        start_idx = next((i for i, pair in enumerate(candidates) if pair[0] > self._last_repair), 0)
        rotated = candidates[start_idx:] + candidates[:start_idx]
        for fid, sport in rotated[:REPAIR_SHORT_BATCH]:
            if self._stop.is_set() or self._is_access_stopped() or self._is_paused():
                break
            self._repair_one(fid, sport)

    def _repair_one(self, fid: str, sport: str) -> None:
        self._last_repair = fid
        with self._lock:
            old = self._prematch_state.get(fid)
            gap = self._short.get(sport, {}).get(fid)
            if gap is None:
                return
            before = self.clock()
            result = {"fixture": fid, "pass": self._passes + 1, "bulk_at": gap["at"],
                      "bulk_unique": gap["received"], "bulk_declared": gap["declared"]}

            if (not old or old.sport != sport or old.fixture.confirmed_at > gap["at"]
                    or tuple(k for k, _ in old.league) != gap["path"]
                    or old.fixture.extra.get("category_id") != gap["category"]
                    or old.fixture.start != gap["start"]
                    or not old.fixture.start or old.fixture.start <= before or old.fixture.extra.get("is_live")):
                self._repair_result = {**result, "reason": "bulk_state_changed"}
                return

        def record(reason: str) -> None:
            with self._lock:
                self._repair_result = {**result, "reason": reason}

        try:
            paid = []
            data, at = self.client.event(fid, retry_session=False,
                                         **({"on_paid": paid.append} if isinstance(self.client, api.TiposClient) else {}))
        except api.ApiError as e:
            record("blocked" if e.blocked else "paused" if e.paused else "api_error")
            if e.blocked or e.paused:
                raise
            self._repair_error = str(e)
            return
        getter = getattr(self.client, "last_request_started_at", None)
        started = getter() if callable(getter) else before
        hits = list(api.walk((data.get("Event") or {}).get("EventTree")))
        result.update(hits=len(hits), live_available=bool(data.get("IsLiveAvailable")))
        if len(hits) != 1:
            record("event_tree")
            return
        if started is None or not before <= started <= at:
            record("timing")
            return
        path, event = hits[0]
        count = event.get("DetailCount")
        date = (event.get("Date") or {}).get("Value")
        counts = collections.Counter(self._detail_keys(event))
        missing = counts.pop(None, 0)
        unique = len(counts)
        result.update(declared=count, unique=unique, rows=sum(counts.values()) + missing,
                      without_id=missing)
        if data.get("IsLiveAvailable"):
            record("live_available")
            return
        if str(event.get("Id")) != fid:
            record("event_id")
            return
        if event.get("IsLive"):
            record("live")
            return
        if not count:
            record("no_count")
            return
        if (not all(k for k, _ in old.league) or not path or str(path[0].get("Id")) != sport
                or tuple(str(b.get("Id") or "") for b in path) != tuple(k for k, _ in old.league)):
            record("path")
            return
        if not event.get("CategoryId") or event["CategoryId"] != old.fixture.extra.get("category_id"):
            record("category")
            return
        if not isinstance(date, int) or date / 1000 != old.fixture.start:
            record("start")
            return
        if old.fixture.start <= at:
            record("started")
            return
        if self.exclude_srl and mapping.is_srl_event(event, path):
            record("srl")
            return
        if unique != count:
            record("detail_count")
            return
        with self._lock:
            if (self._prematch_state.get(fid) is not old or self._stop.is_set()
                    or self._is_access_stopped() or self._blocked or self.clock() >= old.fixture.start):
                self._repair_result = {**result, "reason": "state_changed"}
                return
            self._put_prematch(fid, sport, path, event, at, req_started=started,
                               authoritative=True, transport="rest:event", paid=paid[0] if len(paid) == 1 else None)
            n, markets, pending = self._declared[sport]
            self._declared[sport] = (n, markets + count - gap["declared"], pending)
            del self._short[sport][fid]
            self._repair_result = {**result, "reason": "applied"}

    @staticmethod
    def _detail_keys(event: dict) -> Iterable[str | None]:
        for group in event.get("GameGroups") or ():
            for game in group.get("Games") or ():
                for detail in game.get("Details") or ():
                    yield str(detail["ID"]) if detail.get("ID") is not None else None

    @staticmethod
    def _detail_ids(event: dict) -> set[str]:
        return {key for key in TiposAdapter._detail_keys(event) if key is not None}

    def _fetch_sport_pages(self, sport: str, games: list[int], *,
                           deferred: list[tuple[str, tuple, dict, float, float, PaidResponse | None]] | None,
                           targets: set[str] | None = None) -> bool:
        """Potvrdenia patria stránke, odstránenia úplnému športu. False žiada širší filter."""
        fast = deferred is None
        endpoint = "events_fast" if fast else "events"
        seen: dict[str, int] = {}
        raw_seen: set[str] = set()
        declared = skip = 0
        counts: set[int] = set()
        end = False
        short_details = {}
        while True:
            data, at, req_started, paid = self._call_events(sport, games, self.page, skip, endpoint=endpoint)
            if not fast:
                self._games |= api.game_ids(data)
            widen = not fast and not api.available(data).issubset(games)
            raw_decl = int(data.get("UnpaginatedEventCount") or 0)
            declared = max(declared, raw_decl)
            counts.add(raw_decl)
            rows = list(api.walk(data.get("EventTree")))
            if not rows and not skip and data.get("UnpaginatedEventCount") != 0:
                raise api.ApiError("events: neúplná snímka zápasov")
            if any(not event.get("Id") for _, event in rows):
                raise api.ApiError("events: chýba ID zápasu")
            ids = {str(event.get("Id")) for _, event in rows}
            if len(ids) != len(rows) or not ids.isdisjoint(raw_seen):
                raise api.ApiError("events: opakované ID zápasu pri stránkovaní")
            req_id = None
            if fast:
                with self._lock:
                    self._fast_req_seq += 1
                    req_id = f"fast:{sport}:{self._fast_req_seq}"
            for path, event in rows:
                fid = str(event.get("Id"))
                raw_seen.add(fid)
                if self.exclude_srl and mapping.is_srl_event(event, path):
                    with self._lock:
                        self._filtered_srl_events += 1
                        if fid in self._items["prematch"]:
                            del self._items["prematch"][fid]
                            if self._prematch_state.pop(fid, None) is not None:
                                self._state_version += 1
                            self._scheduler_stats["srl_withdrawn"] += 1
                    continue
                seen[fid] = int(event.get("DetailCount") or 0)
                details = None
                if deferred is not None and not widen:
                    details = self._detail_ids(event)
                    if len(details) < seen[fid]:
                        date = (event.get("Date") or {}).get("Value")
                        short_details[fid] = {"skip": skip, "at": at, "declared": seen[fid],
                                              "received": len(details), "category": event.get("CategoryId"),
                                              "path": tuple(str(b.get("Id") or "") for b in path),
                                              "start": date / 1000 if isinstance(date, int) else None}
                        details = None
                with self._lock:
                    old = self._prematch_state.get(fid)
                    if deferred is not None and details is not None and old and not old.obs.keys() <= details:
                        # Len zápasy s možným odobratím trhu čakajú na výsledok stránkovania.
                        deferred.append((fid, path, event, at, req_started, paid))
                        continue
                    self._put_prematch(fid, sport, path, event, at, req_started=req_started,
                                       authoritative=details is not None, transport=f"rest:{endpoint}",
                                       overview_request_id=req_id, paid=paid)
            if not fast:
                with self._lock:
                    if seen:
                        self._pass_received = True
                    missing = max(0, declared - len(raw_seen))
                    self._declared[sport] = (declared, sum(seen.values()), max(1, missing))
                if widen:
                    return False
            elif targets and targets <= seen.keys():
                return True
            fetched = len(rows)
            skip += fetched
            if fetched == 0:
                end = True
            elif raw_decl > 0:
                # Pri poklese počtu nepýtaj stránku za koncom. Zmena počtu stále zakazuje mazanie.
                end = skip >= raw_decl
            else:
                end = fetched < self.page
            if end or self._stop.is_set():
                break
        if deferred is not None:
            pages_ok = end and len(counts) == 1 and (not declared or skip == declared)
            with self._lock:
                self._short[sport] = short_details if pages_ok else {}
            # Úplný sused má vlastnú autoritu až po stabilnom stránkovaní.
            if pages_ok and not self._stop.is_set():
                for fid, path, event, at, req_started, paid in deferred:
                    with self._lock:
                        self._put_prematch(fid, sport, path, event, at, req_started=req_started,
                                           authoritative=True, transport="rest:events", paid=paid)
                deferred.clear()
                with self._lock:
                    items = self._items["prematch"]
                    for fid in [f for f, it in items.items() if it.token[0] == sport and f not in seen]:
                        del items[fid]
                        if self._prematch_state.pop(fid, None) is not None:
                            self._state_version += 1
                    self._pass_failed.pop(sport, None)
                    self._declared[sport] = (declared, sum(seen.values()), 0)
        return True

    def _sport(self, sport: str) -> None:
        for _ in range(2):
            deferred: list[tuple[str, tuple, dict, float, float, PaidResponse | None]] = []
            try:
                if self._fetch_sport_pages(sport, sorted(self._games), deferred=deferred):
                    return
            finally:
                # Výpadok, zmena počtu aj rozšírenie filtra: neprítomnosť nie je odobratie.
                for fid, path, event, at, req_started, paid in deferred:
                    with self._lock:
                        self._put_prematch(fid, sport, path, event, at, req_started=req_started,
                                           authoritative=False, transport="rest:events", paid=paid)
        raise api.ApiError("events: filter trhov sa opakovane zmenil")

    def _sport_fast(self, sport: str, targets: set[str] | None = None) -> None:
        games = list(mapping.classified_game_ids(sport))
        if games:
            self._fetch_sport_pages(sport, games, deferred=None, targets=targets)

    def _sport_error(self, sport: str, e: api.ApiError) -> None:
        """Zlyhanie jedného športu nesmie zastaviť ostatné (inak ich kurzy po dvoch prechodoch expirujú);
        blokovanie a pauza pruhu (429/503) prechod zastavia. Neúplný šport drží `pending` a nič sa z neho neodstraňuje."""
        if e.blocked or e.paused:
            raise e
        log.warning("Tipos šport %s: %s – ostatné športy pokračujú", sport, e)
        with self._lock:
            self._short.pop(sport, None)
            self._pass_failed[sport] = str(e)    # celý prechod tým nie je úplný (health)
            if sport in self._declared:          # nikdy nedokončený šport je v pending už ako chýbajúci
                declared, markets, missing = self._declared[sport]
                self._declared[sport] = (declared, markets, max(1, missing))


    def _put_prematch(self, fid: str, sport: str, path: tuple, event: dict, at: float, *,
                      req_started: float, authoritative: bool, transport: str,
                      overview_request_id: str | None = None, paid: PaidResponse | None = None) -> None:
        """Pod zámkom. Aditívne per-market zlučovanie (C5) bez držania surových slovníkov v pamäti.
        - Plný prechod (`authoritative=True`) nahrádza celú sadu trhov, ale zachová novšie rýchle trhy a zahodí
          oneskorenú odpoveď spustenú pred posledným autoritatívnym prechodom.
        - Rýchla vrstva (`authoritative=False`) obnovuje len vrátené trhy; nevrátené trhy si zachovajú vlastné
          `confirmed_at` a nikdy sa nemažú ani neobnovujú."""
        items = self._items["prematch"]
        old_item = items.get(fid)
        old_state = self._prematch_state.get(fid)
        league = tuple((str(b.get("Id") or ""), str(b.get("Name") or "")) for b in path)
        if paid and (paid.started_at != req_started or paid.finished_at != at):
            paid = None

        if authoritative:
            if old_state is not None and (req_started < old_state.last_auth_started_at or old_state.last_auth_at > at):
                self._scheduler_stats["stale_responses_ignored"] += 1
                return
            incoming = mapping.prematch(
                sport, path, event, confirmed_at=at, max_age=self.prematch_max_age,
                observed_at=at, transport=transport, complete=True, market_confirmed_at=None,
            )
            proof = CollectionObservation.capture(INFO, incoming, paid, full_detail=True) if paid else None
            if old_state is None:
                obs = {m.id: MarketObservation(m, req_started, True) for m in incoming.markets}
                sig = _content_signature(incoming)
                token = (sport, league, sig)
                self._prematch_state[fid] = _PrematchState(sport, league, incoming, obs, req_started, at, False, proof)
                self._state_version += 1
                items[fid] = Item(fid, token, at, lambda fx=incoming: fx, evidence=incoming)
                self._scheduler_stats["full_markets_confirmed"] += len(incoming.markets)
                return

            merged_obs, new_auth_started = merge_partial_and_authoritative(
                old_state.obs, {m.id: m for m in incoming.markets},
                request_started_at=req_started, authoritative=True,
                last_authoritative_started_at=old_state.last_auth_started_at,
            )
            has_newer_fast = any(not o.authoritative and o.request_started_at > req_started for o in merged_obs.values())
            if has_newer_fast:
                final_markets: list[Market] = []
                final_obs: dict[str, MarketObservation] = {}
                for mid, o in merged_obs.items():
                    m = o.market
                    if o.authoritative and m.confirmed_at is None:
                        m = replace(m, confirmed_at=at)
                    final_markets.append(m)
                    final_obs[mid] = MarketObservation(m, o.request_started_at, o.authoritative)
                # Staršia odpoveď dopĺňa trhy, nesmie však vrátiť späť novšiu hlavičku.
                sport, league = old_state.sport, old_state.league
                fx_confirmed = max(at, old_state.fixture.confirmed_at)
                fx_extra = dict(old_state.fixture.extra)
                fx_extra.pop("partial_overview", None)
                merged_fx = replace(old_state.fixture, markets=tuple(final_markets), confirmed_at=fx_confirmed,
                                    complete=True, extra=fx_extra)
                token = (sport, league, object())
                self._prematch_state[fid] = _PrematchState(sport, league, merged_fx, final_obs,
                                                           new_auth_started, at, True)
                self._state_version += 1
                items[fid] = Item(fid, token, fx_confirmed, lambda fx=merged_fx: fx, market_times(merged_fx), merged_fx)
                self._scheduler_stats["full_markets_confirmed"] += sum(
                    1 for o in final_obs.values() if o.authoritative)
                return

            # Čistý plný prechod: všetky trhy sú potvrdené týmto prechodom v čase `at` -> jednotná sémantika
            merged_markets = tuple(o.market for o in merged_obs.values())
            merged_fx = replace(incoming, markets=merged_markets, confirmed_at=at, complete=True)
            sig = _content_signature(merged_fx)
            if (old_item is not None and not old_state.has_partial and len(old_item.token) == 3
                    and old_item.token[0] == sport and old_item.token[1] == league and old_item.token[2] == sig):
                # Retain observation times, but take explicit evidence from the incoming response.
                if at > old_item.confirmed_at:
                    kept_fx = replace(old_state.fixture, confirmed_at=at, markets=tuple(
                        replace(m, selections=n.selections) for m, n in zip(old_state.fixture.markets, merged_markets)))
                    kept_obs = {m.id: MarketObservation(m, req_started, True) for m in kept_fx.markets}
                    self._prematch_state[fid] = _PrematchState(sport, league, kept_fx, kept_obs,
                                                               new_auth_started, at, False, proof)
                    self._state_version += 1
                    items[fid] = Item(fid, old_item.token, at, lambda fx=kept_fx: fx, evidence=kept_fx)
                    self._scheduler_stats["full_markets_confirmed"] += len(kept_fx.markets)
                return
            token = (sport, league, sig)
            self._prematch_state[fid] = _PrematchState(sport, league, merged_fx, merged_obs,
                                                       new_auth_started, at, False, proof)
            self._state_version += 1
            items[fid] = Item(fid, token, at, lambda fx=merged_fx: fx, evidence=merged_fx)
            self._scheduler_stats["full_markets_confirmed"] += len(merged_fx.markets)
            return

        # Aditívne: len vrátené trhy s ich vlastným confirmed_at.
        # Starší filter nesmie oživiť trh, ktorý už novší úplný prechod odstránil.
        if old_state is not None and req_started < old_state.last_auth_started_at:
            self._scheduler_stats["stale_responses_ignored"] += 1
            return
        counter = "fast_markets_confirmed" if transport == "rest:events_fast" else "partial_markets_confirmed"
        incoming = mapping.prematch(
            sport, path, event, confirmed_at=at, max_age=self.prematch_max_age,
            observed_at=at, transport=transport, complete=False,
            market_confirmed_at=at, overview_request_id=overview_request_id,
        )
        proof = CollectionObservation.capture(INFO, incoming, paid, full_detail=False) if paid else None
        if old_state is None:
            obs = {m.id: MarketObservation(m, req_started, False) for m in incoming.markets}
            token = (sport, league, object())
            self._prematch_state[fid] = _PrematchState(sport, league, incoming, obs, 0.0, 0.0, True, proof)
            self._state_version += 1
            items[fid] = Item(fid, token, at, lambda fx=incoming: fx, market_times(incoming), incoming)
            self._scheduler_stats[counter] += len(incoming.markets)
            return

        # Materializuj vlastný `confirmed_at` existujúcich trhov skôr, než pribudne rýchly trh s novším časom
        base_obs = old_state.obs
        if not old_state.has_partial:
            base_obs = {
                mid: replace(o, market=replace(o.market, confirmed_at=old_state.last_auth_at))
                for mid, o in old_state.obs.items()
            }

        merged_obs, _ = merge_partial_and_authoritative(
            base_obs, {m.id: m for m in incoming.markets},
            request_started_at=req_started, authoritative=False,
            last_authoritative_started_at=old_state.last_auth_started_at,
        )
        updated_count = 0
        unchanged = old_state.has_partial
        for m in incoming.markets:
            obs = merged_obs[m.id]
            if obs.market is not m:
                continue
            previous = base_obs.get(m.id)
            if previous and previous.market.confirmed_at > at:
                # Čas novšieho pozorovania nesmie potvrdiť inú, skôr prijatú cenu.
                merged_obs[m.id] = previous
                continue
            updated_count += 1
            confirmed = _confirmation(previous.market, m) if previous and not previous.authoritative else None
            if confirmed is None:
                unchanged = False
            else:
                merged_obs[m.id] = replace(obs, market=confirmed)
        if updated_count == 0:
            self._scheduler_stats["stale_responses_ignored"] += 1
            return
        merged_markets = tuple(o.market for o in merged_obs.values())
        if any(o.request_started_at > req_started for o in base_obs.values()):
            incoming = old_state.fixture
            sport, league = old_state.sport, old_state.league
        # Chýbajúca kotva vo filtri nie je odobratie. Zrušiť ju môže úplná odpoveď.
        fx_extra = {**old_state.fixture.extra, **incoming.extra}
        fx_confirmed = max(old_state.fixture.confirmed_at, at)
        merged_fx = replace(
            old_state.fixture,
            name=incoming.name or old_state.fixture.name,
            competition=incoming.competition or old_state.fixture.competition,
            competition_id=incoming.competition_id or old_state.fixture.competition_id,
            refs=incoming.refs or old_state.fixture.refs,
            home=incoming.home if incoming.home is not None else old_state.fixture.home,
            away=incoming.away if incoming.away is not None else old_state.fixture.away,
            start=incoming.start if incoming.start is not None else old_state.fixture.start,
            declared_markets=incoming.declared_markets if incoming.declared_markets is not None
            else old_state.fixture.declared_markets,
            markets=merged_markets,
            confirmed_at=fx_confirmed,
            extra=fx_extra,
        )
        if (unchanged and old_item is not None and old_state.sport == sport and old_state.league == league
                and merged_fx.extra == old_state.fixture.extra
                and merged_fx == replace(old_state.fixture, markets=merged_markets, confirmed_at=fx_confirmed)):
            token = old_item.token
        else:
            token = (sport, league, object())
        self._prematch_state[fid] = _PrematchState(
            sport, league, merged_fx, merged_obs,
            old_state.last_auth_started_at, old_state.last_auth_at, True,
            proof if updated_count == len(incoming.markets) else None,
        )
        self._state_version += 1
        items[fid] = Item(fid, token, fx_confirmed, lambda fx=merged_fx: fx, market_times(merged_fx), merged_fx)
        self._scheduler_stats[counter] += updated_count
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
            out = [self._prematch.build(pre, self._prematch_health(now), self._prematch_coverage())]
            if getattr(getattr(self.client, "http", None), "_coop", None) is not None:
                observations = {fid: st.observation for fid, st in self._prematch_state.items() if st.observation}
                batch = out[0]
                out[0] = bind_collection(batch, observations)
                # One delivery per original response: a resync snapshot is not a new observation.
                sent = {fx.id for fx in batch.fixtures}
                for rows in (batch.confirmed, batch.market_confirmed, batch.selection_confirmed):
                    sent.update(row[0] for row in rows)
                for fid in sent.intersection(observations):
                    self._prematch_state[fid].observation = None
            if self._live_batches is not None:
                out.append(self._live_batches.build(self._live_items(now), self._live_health(now),
                                                    self._live_coverage(now)))
        return out

    def resync(self, source: str) -> None:
        if source in {"prematch", "live"}:
            with self._lock:
                super().resync(source)

    def ready(self, live: bool = False) -> bool:
        return self._polls > 0 if live else self._passes > 0

    def capabilities(self) -> SourceCapabilities:
        return SourceCapabilities(
            transport="native_http",
            layers=("fast_classified", "full_catalog", "detail_ext"),
            supports_parallel_workers=True,
            max_workers_technical=MAX_WORKERS_TECHNICAL,
            supports_single_fixture_refresh=True,
            supports_market_subset_refresh=True,
            supports_live_push=self.hub is not None,
        )

    def deep_link_capabilities(self):
        return mapping.DEEP_LINK_CAPABILITIES

    def boost(self, fixture_ids: Iterable[str]) -> None:
        ids = {str(fid) for fid in fixture_ids if fid}
        with self._lock:
            if len(ids) > 500:
                ids = set(list(ids)[:500])
            self._boosted = ids

    def withdraw_srl(self) -> list[str]:
        """Vyradí z aktuálneho stavu všetky predtým uložené SRL zápasy bez mazania historických súborov."""
        removed: list[str] = []
        with self._lock:
            for fid, st in list(self._prematch_state.items()):
                if st.fixture.extra.get("srl") is True or mapping.is_srl_category(st.fixture.competition):
                    self._items["prematch"].pop(fid, None)
                    self._prematch_state.pop(fid, None)
                    self._state_version += 1
                    removed.append(fid)
            self._scheduler_stats["srl_withdrawn"] += len(removed)
        return removed

    def market_review_evidence(self, max_groups: int = 200) -> list[dict[str, Any]]:
        """Zoskupené dôkazy neklasifikovaných trhov v C10-kompatibilnom tvare (len čítanie, bez vlastného úložiska)."""
        with self._lock:
            fixtures = [st.fixture for st in self._prematch_state.values()]
        return mapping.collect_review_evidence(fixtures, max_groups=max_groups)

    def review_evidence(self, *, limit: int = 200) -> list[dict[str, Any]]:
        """Spoločné rozhranie `Adapter.review_evidence()` pre C10 Review Queue."""
        return self.market_review_evidence(max_groups=limit)
    def refresh(self, fixture_id: str, *, market_ids: Iterable[str] | None = None,
                deadline_ms: int | None = None, force_fresh: bool = False, capture=None,
                ticket=None) -> bool | RefreshResult:
        """C4 overenie jedného zápasu pred upozornením: fail-closed pri ACCESS-STOP/blokovaní/pauze,
        LIVE = nová LIVE odpoveď, PRE-MATCH = `GetWebStandardEventExt`."""
        if self._blocked or self._is_access_stopped() or self._is_paused():
            return False
        if deadline_ms is not None and deadline_ms <= 0:
            return False
        if ticket is not None and (not force_fresh or fixture_id in self._list
                                   or not isinstance(self.client, api.TiposClient)):
            return False
        try:
            if fixture_id in self._list:
                self.poll()
                return fixture_id in self._list
            with self._lock:
                known = fixture_id in self._items["prematch"]
            if not known and not (force_fresh and str(fixture_id).isdigit()):
                return False
            http = getattr(self.client, "http", None)
            # Only the flight owner runs fetch. Followers can share the merged state,
            # but a grant must never travel in the shared Future.
            paid = []
            fetch = self._refresh_detail
            if ticket is not None:
                fetch = functools.partial(fetch, ticket=ticket, on_paid=paid.append)
            if isinstance(http, _PrematchHTTP):
                state = http.detail(fixture_id, deadline_ms, fetch)
            else:
                state = fetch(fixture_id)
            if not state or self._blocked or self._stop.is_set():
                return False
            if capture is not None:
                # A newer fast response can survive the detail merge even at the same timestamp.
                retained = {mid for mid, obs in state.obs.items() if not obs.authoritative
                            or obs.request_started_at != state.last_auth_started_at}
                capture(state.fixture, state.last_auth_at, retained=retained,
                        **({"paid": paid[0]} if len(paid) == 1 else {}))
            for mid in market_ids or ():
                obs = state.obs.get(mid)
                if obs is None:
                    return RefreshResult("", None, INFO.bookmaker, fixture_id, STATUS_NOT_FOUND,
                                         error="requested_market_missing")
                if (not obs.authoritative or obs.request_started_at != state.last_auth_started_at
                        or market_confirmed_at(state.fixture, obs.market)[0] != state.last_auth_at):
                    return False
            return True
        except api.ApiError as e:
            if e.blocked:
                self._blocked = str(e)
            log.warning("Tipos refresh %s: %s", fixture_id, e)
            return False

    def _refresh_detail(self, fixture_id: str, *, ticket=None, on_paid=None) -> _PrematchState | None:
        before = self.clock()
        data, at = self.client.event(fixture_id, **({"ticket": ticket, "on_paid": on_paid}
                                                    if ticket is not None else {}))
        getter = getattr(self.client, "last_request_started_at", None)
        req_started = getter() if callable(getter) else None
        if req_started is None or req_started > at:
            req_started = min(before, at)
        hits = [(path, event) for path, event in api.walk((data.get("Event") or {}).get("EventTree"))
                if str(event.get("Id")) == fixture_id]
        if len(hits) != 1:                      # zápas už beží (IsLiveAvailable) alebo zmizol z ponuky
            return None
        path, event = hits[0]
        # The catalogue mapper keeps the first copy of a repeated detail. A
        # contradictory detail or duplicate TipID cannot serve as C4 evidence.
        details = {}
        for group in event.get("GameGroups") or ():
            for game in group.get("Games") or ():
                for detail in game.get("Details") or ():
                    mid = mapping._clean_id(detail.get("ID"))
                    ids = [mapping._clean_id(o.get("TipID")) for o in detail.get("OddsList") or ()]
                    content = (game.get("ID"), game.get("State"), detail)
                    if (not mid or None in ids or len(ids) != len(set(ids))
                            or details.setdefault(mid, content) != content):
                        return None
        if self.exclude_srl and mapping.is_srl_event(event, path):
            with self._lock:
                self._filtered_srl_events += 1
                if fixture_id in self._items["prematch"]:
                    del self._items["prematch"][fixture_id]
                    if self._prematch_state.pop(fixture_id, None) is not None:
                        self._state_version += 1
                    self._scheduler_stats["srl_withdrawn"] += 1
            return None
        with self._lock:
            old = self._items["prematch"].get(fixture_id)
            sport = old.token[0] if old is not None else (str((path[0].get("Id") or "")) if path else "")
            if not sport:
                return None
            previous = self._prematch_state.get(fixture_id)
            self._put_prematch(fixture_id, sport, path, event, at,
                               req_started=float(req_started), authoritative=True, transport="rest:event")
            state = self._prematch_state[fixture_id]
            if state is previous or state.last_auth_started_at != req_started or state.last_auth_at != at:
                return None
            return state

    def _operational_state(self, now: float) -> tuple[str, str | None]:
        """Štandardizovaný stav zdroja pre C4/C11 (ACCESS-STOP a blokovanie sú vždy nadradené)."""
        if self._is_access_stopped():
            http = getattr(self.client, "http", None)
            return "ACCESS_STOP", getattr(http, "pause_reason", None) or "ACCESS-STOP"
        if self._blocked:
            return "BLOCKED", self._blocked
        if not self._started:
            return "STOPPED", "zber nebol spustený"
        if self._stop.is_set():
            return "STOPPED", "zber je zastavený"
        h = self._prematch_health(now)
        if h.state == "syncing":
            return "SYNCING", h.reasons[0] if h.reasons else None
        if h.state == "stale":
            return "STALE", h.reasons[0] if h.reasons else None
        if self._errors["prematch"]:
            return "DEGRADED", self._errors["prematch"]
        if h.reasons:
            return "DEGRADED", h.reasons[0]
        return "HEALTHY", None

    def _cached_review_evidence(self, now: float, *, max_groups: int = 40) -> list[dict[str, Any]]:
        """Kešovaný prepočet dôkazov mimo `self._lock`, aby `status()` neblokoval zber pri ~118k trhoch."""
        with self._lock:
            ver = self._state_version
        with self._review_lock:
            cached = self._review_cache.get(max_groups)
            if cached is not None and (
                cached[0] == ver
                or (cached[0] > 0 and 0.0 <= now - cached[1] < _REVIEW_CACHE_TTL_SEC)
            ):
                return list(cached[2])
        with self._lock:
            ver = self._state_version
            fixtures = [st.fixture for st in self._prematch_state.values()]
        rows = mapping.collect_review_evidence(fixtures, max_groups=max_groups)
        with self._review_lock:
            cur = self._review_cache.get(max_groups)
            if cur is None or (ver, now) >= (cur[0], cur[1]):
                self._review_cache[max_groups] = (ver, now, rows)
        return list(rows)

    def status(self) -> dict:
        now = self.clock()
        access_stop = self._is_access_stopped()
        market_review = self._cached_review_evidence(now, max_groups=40)
        with self._lock:
            op_state, op_reason = self._operational_state(now)
            hub = {"up": self._hub_up, "frame_age": round(now - self._hub_at, 1) if self._hub_at else None,
                   "subscribed": len(self._subs), "detail": sum(1 for f in self._list if self._usable(f, now)),
                   "no_offer": sum(1 for f, (_s, e, _a) in self._list.items() if self._no_offer(f, e)),
                   "in_flight": len(self._inflight), **self._hub_stats} if self.hub is not None else None
            # Skutočne použitá trasa (ResolvedProxy z registrácie/centrály má public_dict s effective_route;
            # priamy centrálny ProxySpec má len redacted_dict). Status nikdy nehlási direct, ak ide trasa cez proxy.
            if hasattr(self._proxy, "public_dict"):
                proxy_info = self._proxy.public_dict()
            elif hasattr(self._proxy, "redacted_dict"):
                proxy_info = self._proxy.redacted_dict()
            else:
                proxy_info = {"mode": "direct", "telemetry_label": "direct"}
            http = getattr(self.client, "http", None)
            return {
                "c4": http.c4_stats() if isinstance(http, _PrematchHTTP) else None,
                "passes": self._passes, "last_pass_at": self._pass_at or None,
                "fast_passes": self._fast_passes, "last_fast_pass_at": self._fast_pass_at or None,
                "fast_cycle_sec": self.fast_cycle_sec, "page": self.page, "workers": self._workers_count,
                "live_polls": self._polls, "last_live_at": self._poll_at or None,
                "errors": dict(self._errors), "blocked": self._blocked,
                "access_stop": access_stop, "stopped": access_stop or self._stop.is_set(),
                "operational_state": op_state, "operational_reason": op_reason,
                "freshness_mode": self._freshness.mode,
                "effective_prematch_max_age": self.prematch_max_age,
                "filtered_srl_events": self._filtered_srl_events,
                "classified_game_ids_by_sport": {s: len(mapping.classified_game_ids(s)) for s in mapping.SPORTS},
                "scheduler": dict(self._scheduler_stats),
                "capacity": self._last_capacity,
                "short_details": {s: dict(gaps) for s, gaps in self._short.items() if gaps},
                "repair_error": self._repair_error,
                "last_repair": self._repair_result,
                "proxy": proxy_info, "live_detail_disabled": self._live_detail_disabled,
                "market_review": market_review,
                "capabilities": self.capabilities().as_dict(),
                "deep_link_capabilities": self.deep_link_capabilities().as_dict(),
                "sports": len(self._sports), "game_types": len(self._games),
                "fixtures": {"prematch": len(self._items["prematch"]), "live": len(self._list)},
                "hub": hub, "http": self.client.stats(),
            }
    # ------------------------------------------------------------------ stav a pokrytie (pod zámkom)
    def _down(self) -> Health | None:
        if self._is_access_stopped():
            http = getattr(self.client, "http", None)
            why = getattr(http, "pause_reason", None) or "ACCESS-STOP"
            return Health(False, "stopped", (why,), HEALTH_TTL)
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
        if missing := sum(g["declared"] - g["received"] for s in fetched for g in self._short.get(s, {}).values()):
            pending["markets"] = missing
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


def build(*, overlap_path: str | None = None) -> TiposAdapter:
    """Adaptér z `surebet.config` a voliteľnej C7 `bookmakers.json` konfigurácie (bez siete – otvára až `start()`)."""
    from ... import bookmaker_config, config
    from ...ingestion.overlap import default_overlap_consumer

    eff = bookmaker_config.load_bookmaker_config().get("tipos")
    use_central = eff is not None and eff.authoritative_source == "bookmakers.json"
    freshness = eff.freshness if use_central else PrematchFreshnessPolicy(mode=LEGACY_MODE)
    caps = eff.capabilities_override if (use_central and eff is not None) else {}
    exclude_srl = bool(caps.get("exclude_srl", eff.srl_exclusion)) if use_central else True
    workers = eff.workers if use_central else DEFAULT_WORKERS
    proxy = eff.proxy if use_central else None
    fast_cycle_sec = float(caps.get("fast_cycle_sec", 0.0)) if use_central else 0.0
    page = int(caps.get("page", PAGE)) if use_central else PAGE
    prematch_initial = (eff.initial_rps if use_central and eff.initial_rps is not None
                        else config.TIPOS_INITIAL_RPS)
    prematch_ceiling = (eff.effective_ceiling_rps if use_central and eff.effective_ceiling_rps is not None
                        else config.TIPOS_ADAPTIVE_CEILING_RPS)
    prematch_hard = ((eff.effective_ceiling_rps if eff.effective_ceiling_rps is not None else eff.technical_max_rps)
                     if use_central else config.TIPOS_HARD_MAX_RPS)
    rate_meta = {}
    if use_central and eff is not None:
        rate_meta = {
            "rate_authorization_kind": eff.source_authorization.authorization_kind,
            "rate_operator_desired_max_rps": eff.operator_desired_max_rps,
            "rate_technical_max_rps": eff.technical_max_rps,
        }
    overlap = None
    if eff is None or eff.overlap_enabled:
        overlap = default_overlap_consumer(path=overlap_path)

    from ...ingestion.transport.proxy import resolve_proxy_for_bookmaker
    resolved_proxy = resolve_proxy_for_bookmaker("tipos", bookmaker_cfg=eff if use_central else None)

    def http(lane: str, timeout: float) -> PoliteHTTP:
        live = lane == "live"
        # Operátor želaný strop platí naprieč pruhmi: ani LIVE nesmie prekročiť effektívny strop zdroja.
        live_hard = config.TIPOS_LIVE_HARD_MAX_RPS
        if use_central and live and eff.effective_ceiling_rps is not None:
            live_hard = (min(live_hard, eff.effective_ceiling_rps) if live_hard is not None
                         else eff.effective_ceiling_rps)
        transport = PoliteHTTP if live else _PrematchHTTP
        return transport(api.BASE, api.HEADERS, name="tipos", min_interval=config.TIPOS_MIN_INTERVAL, lane=lane,
                          timeout=timeout, max_in_flight=1 if live else max(1, min(MAX_WORKERS_TECHNICAL, workers)),
                          redirects=False,   # 3xx = brána prístupu, fail closed
                          rate_initial_rps=(config.TIPOS_LIVE_INITIAL_RPS if live else prematch_initial),
                          rate_adaptive_ceiling_rps=(config.TIPOS_LIVE_ADAPTIVE_CEILING_RPS if live
                                                     else prematch_ceiling),
                          rate_hard_max_rps=(live_hard if live else prematch_hard),
                          rate_window_sec=(config.TIPOS_LIVE_RATE_WINDOW_SEC if live
                                           else (eff.adaptive_window_sec if use_central else config.TIPOS_RATE_WINDOW_SEC)),
                          rate_state=config.TIPOS_RATE_STATE,
                          proxy=resolved_proxy,
                          **({} if live else rate_meta))

    live_http = http("live", 10) if config.TIPOS_LIVE_SEC > 0 else None
    hub = functools.partial(signalr.connect, live_http) if live_http is not None else None
    return TiposAdapter(api.TiposClient(http("prematch", 30), live_http), cycle_sec=config.TIPOS_CYCLE_SEC,
                        fast_cycle_sec=fast_cycle_sec, page=page,
                        live_sec=config.TIPOS_LIVE_SEC, hub=hub,
                        freshness=freshness, exclude_srl=exclude_srl, workers=workers, proxy=resolved_proxy,
                        overlap=overlap)
