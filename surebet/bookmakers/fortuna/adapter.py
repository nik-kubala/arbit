"""Fortuna (iFortuna.sk) ako adaptér zbernej vrstvy: PRE-MATCH engine + voliteľne LIVE runtime.

Adaptér vlastní dva zdroje tej istej stávkovky:
  prematch  `PrematchEngine` beží vo vlastnom vlákne (`start()`), `collect()` z neho iba číta snímku
            `views()` a skladá dávku kontraktu; vek kurzu sa počíta podľa kanála trhu (`refresh_interval`)
            rovnako ako v starom providerovi `providers/fortuna.py` – hlavné trhy z dávkového prehľadu
            starnú svojím intervalom, trhy z detailu svojím.
  live      `FortunaLive` (WebSocket + REST snímky); dávka nesie iba použiteľné zápasy, potvrdenie
            zápasu = čas posledného prijatého rámca, takže nezmenený zápas cestuje ako `confirmed`.

Zdroj je použiteľný len keď zber naozaj beží: mŕtve vlákno, zastavený runtime alebo pauza HTTP klienta
(401/403/429) znamenajú `usable=False` s dôvodom – most (`bridge.export`) potom nič neexportuje.

Konštruktor je injektovateľný (engine, live, clock, threads=False) – testy nepotrebujú sieť ani vlákna.
"""
from __future__ import annotations

import collections
import functools
import logging
import math
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from typing import Any, Callable, Iterable

from ...bookmaker_config import BookmakerEffectiveConfig, ProxySpec, load_bookmaker_config
from ...fortuna.api import FortunaHTTP
from ...fortuna.prematch import NON_MATCH_PREFIXES, PrematchEngine
from ...ingestion.adapter import BaseHttpAdapter, Item, Same
from ...ingestion.contract import Batch, Coverage, Fixture, Health
from ...ingestion.deeplink import DeepLinkCapabilities, DeepLinkTarget, resolve_deep_link
from ...ingestion.freshness import PrematchFreshnessPolicy
from ...ingestion.overlap import OverlapConsumer
from ...ingestion.refresh import (
    CollectionObservation,
    RefreshResult,
    STATUS_ERROR,
    STATUS_NOT_FOUND,
    STATUS_REFRESHED,
    STATUS_SOURCE_UNAVAILABLE,
    STATUS_TIMEOUT,
    bind_collection,
    extract_market_confirmations,
)
from ...ingestion.transport.http import Result
from ...ingestion.transport.pool import SourceCapabilities
from ...providers import RateLimiter
from . import INFO
from .mapping import FORTUNA_DEEP_LINK, SPORTS, prematch_priority, review_evidence, useful_overview_types
from .mapping import fixture as map_fixture

_UNSET = object()
log = logging.getLogger("surebet.bookmakers.fortuna")

HEALTH_TTL = 30.0          # po tomto čase bez dávky je zdroj v store stale
ERROR_PAUSE_SEC = 5.0      # pauza po výnimke v kole zberu
PAUSED_PAUSE_SEC = 30.0    # pauza, keď je HTTP klient v blokovacej pauze (run_cycle sa vracia hneď)
_REVIEW_CACHE_TTL_SEC = 30.0  # strop prepočtu review_evidence(limit=40) v status()


class _YieldFortuna(Exception):
    """Uvoľní HTTP slot pred odoslaním (preempce C4, zmena intervalu alebo vypršanie deadlinu)."""

    def __init__(self, reason: str = "yield"):
        super().__init__(reason)
        self.reason = reason


class _PriorityFortunaHTTP(FortunaHTTP):
    """Prioritná fronta nad `FortunaHTTP` pre C4 cielenú revalidáciu.

    Urgentné overenia (`with http.priority(deadline_ms, deadline_at=...):`) predbiehajú bežné
    úlohy pri obsadzovaní HTTP slotu aj pri pacing-u (`_pace`), pri plnom zachovaní
    `AdaptiveRate`, `max_in_flight`, `allow_redirects=False` a ACCESS-STOP ochrany.
    """

    _C4_LIMIT = 4  # max. séria C4 pri čakajúcom pozadí (ochrana proti vyhladovaniu)

    def __init__(self, *args, rate_wait=None, **kwargs):
        self._base_rate_wait = rate_wait or RateLimiter.wait
        super().__init__(*args, rate_wait=self._pace, **kwargs)
        self._closing = False
        self._turn = threading.Condition()
        self._urgent: collections.deque = collections.deque()
        self._waiting: collections.deque = collections.deque()
        self._bg: collections.deque = collections.deque()
        self._active = 0
        self._local = threading.local()
        self._dispatch = None
        self._paid = False
        self._burst = 0
        self._last = -math.inf
        self._stats: collections.Counter = collections.Counter()

    @contextmanager
    def priority(self, deadline_ms: float | None = None, *, deadline_at: float | None = None):
        prev_mono = getattr(self._local, "deadline_mono", None)
        prev_clock = getattr(self._local, "deadline_clock", None)
        if deadline_ms is not None:
            self._local.deadline_mono = time.monotonic() + max(0.0, float(deadline_ms)) / 1000.0
        elif deadline_at is not None:
            rem = max(0.0, float(deadline_at) - self.clock())
            self._local.deadline_mono = time.monotonic() + rem
        else:
            self._local.deadline_mono = time.monotonic() + 10.0
        self._local.deadline_clock = deadline_at
        try:
            yield
        finally:
            if prev_mono is None:
                try:
                    del self._local.deadline_mono
                except AttributeError:
                    pass
            else:
                self._local.deadline_mono = prev_mono
            if prev_clock is None:
                try:
                    del self._local.deadline_clock
                except AttributeError:
                    pass
            else:
                self._local.deadline_clock = prev_clock

    def close_queue(self) -> None:
        with self._turn:
            self._closing = True
            self._turn.notify_all()

    def _access_stopped(self) -> bool:
        return self._closing or super()._access_stopped()

    def _unavailable(self, endpoint: str) -> Result | None:
        now = self.clock()
        if self._access_stopped():
            return Result(False, error="blocked", started_at=now, finished_at=now)
        if now < self.paused_until or self.rate.paused():
            return self._paused(endpoint, now)
        return None

    def _deadline_expired(self, mono_now: float) -> bool:
        d_mono = getattr(self._local, "deadline_mono", None)
        if d_mono is not None and mono_now >= d_mono:
            return True
        d_clock = getattr(self._local, "deadline_clock", None)
        if d_clock is not None and self.clock() >= d_clock:
            return True
        return False

    def _remaining_sec(self, mono_now: float) -> float:
        rem = math.inf
        d_mono = getattr(self._local, "deadline_mono", None)
        if d_mono is not None:
            rem = min(rem, d_mono - mono_now)
        d_clock = getattr(self._local, "deadline_clock", None)
        if d_clock is not None:
            rem = min(rem, d_clock - self.clock())
        return rem

    def _pace(self, key: str, interval: float) -> None:
        with self._turn:
            mono_now = time.monotonic()
            if self._deadline_expired(mono_now):
                self._stats["expired"] += 1
                raise _YieldFortuna("timeout")
            if self._last + interval > mono_now:
                raise _YieldFortuna("interval")
        if not self._paid:
            self._base_rate_wait(key, interval)
        with self._turn:
            self._paid = True
            mono_now = time.monotonic()
            if self._deadline_expired(mono_now):
                self._stats["expired"] += 1
                raise _YieldFortuna("timeout")
            if self._urgent and self._dispatch is not self._urgent[0]:
                self._stats["preempted"] += 1
                raise _YieldFortuna("preempted")
            self._paid = False
            self._active += 1
            self._last = mono_now
            if self._urgent and self._dispatch is self._urgent[0]:
                self._urgent.popleft()
                self._stats["admitted"] += 1
            elif self._bg and self._dispatch is self._bg[0]:
                self._bg.popleft()
                self._stats["background_admitted"] += 1
                if self._waiting:
                    self._urgent.extend(self._waiting)
                    self._waiting.clear()
                self._burst = len(self._urgent) if self._bg else 0
            self._dispatch = None
            self._turn.notify_all()

    def get(self, path: str, params: dict | list | None = None, endpoint: str = "other", *, ticket=None) -> Result:
        if self._proxy_error is not None:
            return super().get(path, params, endpoint, ticket=ticket)
        d_mono = getattr(self._local, "deadline_mono", None)
        d_clock = getattr(self._local, "deadline_clock", None)
        urgent = d_mono is not None or d_clock is not None
        queue = self._urgent if urgent else self._bg
        slot = object()
        with self._turn:
            unavailable = self._unavailable(endpoint)
            if unavailable is not None:
                return unavailable
            mono_now = time.monotonic()
            if urgent and self._deadline_expired(mono_now):
                self._stats["expired"] += 1
                now = self.clock()
                return Result(False, error="timeout", started_at=now, finished_at=now)
            if urgent and self._bg:
                if self._burst >= self._C4_LIMIT:
                    queue = self._waiting
                    self._stats["deferred"] += 1
                else:
                    self._burst += 1
            elif not urgent and not self._bg:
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
                        mono_now = time.monotonic()
                        if urgent and self._deadline_expired(mono_now):
                            self._stats["expired"] += 1
                            now = self.clock()
                            return Result(False, error="timeout", started_at=now, finished_at=now)
                        wait_s = self._remaining_sec(mono_now) if urgent else math.inf
                        if (self._dispatch is None and self._active < self.max_in_flight
                                and (self._urgent or self._bg)[0] is slot):
                            delay = self._last + self.interval - mono_now
                            if delay <= 0:
                                self._dispatch = slot
                                break
                            wait_s = min(wait_s, delay)
                        if wait_s <= 0:
                            continue
                        cap_wait = min(wait_s, 0.25) if self._stop_file is not None else (
                            None if wait_s == math.inf else wait_s)
                        self._turn.wait(cap_wait)
                rem = self._remaining_sec(time.monotonic()) if urgent else math.inf
                req_timeout = min(self.timeout, max(0.05, rem)) if urgent and rem < math.inf else self.timeout
                try:
                    result = self._request(
                        endpoint,
                        lambda: self.session.get(
                            self.base + path, params=params, timeout=req_timeout,
                            stream=True, **self._redirects,
                        ),
                        ticket=ticket,
                    )
                except _YieldFortuna as exc:
                    with self._turn:
                        if self._dispatch is slot:
                            self._dispatch = None
                        self._turn.notify_all()
                    if exc.reason == "timeout":
                        now = self.clock()
                        return Result(False, error="timeout", started_at=now, finished_at=now)
                    continue
                if urgent:
                    with self._turn:
                        self._stats["http_ms"] += round(result.elapsed * 1000)
                return result
        finally:
            with self._turn:
                if self._dispatch is slot:
                    self._dispatch = None
                for pending in (self._urgent, self._waiting, self._bg):
                    if slot in pending:
                        pending.remove(slot)
                        if pending is self._urgent and self._bg:
                            if self._waiting:
                                self._urgent.append(self._waiting.popleft())
                            else:
                                self._burst = max(0, self._burst - 1)
                        break
                else:
                    self._active = max(0, self._active - 1)
                if not self._bg and self._waiting:
                    self._urgent.extend(self._waiting)
                    self._waiting.clear()
                self._turn.notify_all()

    def c4_stats(self) -> dict[str, int]:
        with self._turn:
            return dict(self._stats, pending=len(self._urgent), waiting=len(self._waiting), background=len(self._bg))


def sport_ids(names: Iterable[str]) -> tuple[str, ...]:
    """Filter športov z konfigurácie: ID Fortuny (ufo:sprt:0w) alebo názov scannera (icehockey)."""
    out: list[str] = []
    for name in names:
        if name.startswith("ufo:sprt:"):
            out.append(name)
            continue
        ids = [sid for sid, sport in SPORTS.items() if sport == name]
        if not ids:
            log.warning("Fortuna: šport %r nepoznám – použi ID Fortuny (napr. ufo:sprt:0w)", name)
        out.extend(ids)
    return tuple(dict.fromkeys(out))


def _info_url(ws_base: str) -> str:
    """SockJS `info` patrí k WS základni (wss://… -> https://…/info); informačný GET nie je kritický."""
    base = ws_base.replace("wss://", "https://").replace("ws://", "http://").rstrip("/")
    return f"{base}/info"


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if math.isfinite(f) else None


def _nonneg_int(value: Any) -> int | None:
    f = _finite_float(value)
    return int(f) if f is not None and f >= 0 else None


def _prematch_degraded_reasons(status: dict[str, Any], *, ready: bool, now: float | None = None) -> tuple[str, ...]:
    """Identify genuine operational degradation in Fortuna `PrematchEngine.status()`.

    `PrematchEngine._state()` reports `"DEGRADED"` on any strict catalogue-completeness gap
    (e.g. a newly discovered fixture awaiting first detail, a single tournament count drift,
    or a withdrawn tournament 404 shell). Completeness gaps are carried in `Coverage`;
    operational `Health.state` only degrades on real HTTP errors/backoff, systemic structure
    failures, stalled ingestion, or severe overdue backlog.
    """
    reasons: list[str] = []
    sports = status.get("sports") if isinstance(status.get("sports"), dict) else {}
    tournaments = status.get("tournaments") if isinstance(status.get("tournaments"), dict) else {}
    fixtures = status.get("fixtures") if isinstance(status.get("fixtures"), dict) else {}
    http_stat = status.get("http") if isinstance(status.get("http"), dict) else {}
    ar = http_stat.get("adaptive_rate") if isinstance(http_stat.get("adaptive_rate"), dict) else {}

    if sports.get("error"):
        reasons.append(f"sports_error:{sports['error']}")

    consec = _nonneg_int(http_stat.get("consecutive_failures"))
    if consec is not None and consec >= 5:
        reasons.append(f"http_consecutive_failures:{consec}")
    paused_until = _finite_float(http_stat.get("paused_until"))
    if paused_until is not None and (now is None or paused_until > now):
        reasons.append("http_paused_until")
    backoff_until = _finite_float(ar.get("backoff_until"))
    if backoff_until is not None and (now is None or backoff_until > now):
        reasons.append("http_backoff")
    err_rate = _finite_float(ar.get("error_rate"))
    samples = _nonneg_int(ar.get("sample_count"))
    if err_rate is not None and err_rate >= 0.25 and (samples is None or samples >= 10):
        reasons.append(f"http_error_rate:{err_rate:.2f}")

    sp_t = sports.get("tournaments") if isinstance(sports.get("tournaments"), dict) else {}
    sp_ok = _nonneg_int(sp_t.get("ok"))
    sp_fail = _nonneg_int(sp_t.get("failed"))
    sp_pending = _nonneg_int(sp_t.get("pending"))
    if sp_fail is not None and sp_fail > 0:
        sp_total = (sp_ok or 0) + sp_fail
        if (sp_ok or 0) == 0 or (sp_fail / sp_total) >= 0.25:
            reasons.append(f"sport_tournaments_failed:{sp_fail}/{sp_total}")
    if ready and sp_pending is not None and sp_pending > 0:
        sp_all = (sp_ok or 0) + sp_pending + (sp_fail or 0)
        if (sp_ok or 0) == 0 or (sp_pending / sp_all) >= 0.25:
            reasons.append(f"sport_tournaments_pending:{sp_pending}/{sp_all}")

    t_listed = _nonneg_int(tournaments.get("listed")) or 0
    t_ok = _nonneg_int(tournaments.get("fetched_ok"))
    t_fail = _nonneg_int(tournaments.get("failed"))
    t_pending = _nonneg_int(tournaments.get("pending"))
    if t_fail is not None and t_fail > 0:
        t_total = (t_ok or 0) + t_fail
        if (t_ok or 0) == 0 or (t_fail / t_total) >= 0.25:
            reasons.append(f"tournaments_failed:{t_fail}/{t_total}")
    if ready and t_pending is not None and t_pending > 0:
        t_all = (t_ok or 0) + t_pending + (t_fail or 0)
        if (t_ok or 0) == 0 or (t_pending / t_all) >= 0.25:
            reasons.append(f"tournaments_pending:{t_pending}/{t_all}")

    raw_mismatches = tournaments.get("count_mismatches")
    if isinstance(raw_mismatches, list) and raw_mismatches:
        incomplete_mm = 0
        for item in raw_mismatches:
            if not isinstance(item, dict):
                continue
            cls = item.get("classification")
            decl = _nonneg_int(item.get("declared"))
            recv = _nonneg_int(item.get("received"))
            if cls == "incomplete" or (decl is not None and recv is not None and recv < decl):
                incomplete_mm += 1
        active_t = (t_ok or 0) + (t_pending or 0) + (t_fail or 0)
        t_denom = max(1, active_t if active_t > 0 else t_listed)
        if incomplete_mm >= max(10, 0.25 * t_denom):
            reasons.append(f"incomplete_count_mismatches:{incomplete_mm}/{t_denom}")

    prematch = _nonneg_int(fixtures.get("prematch"))
    fresh = _nonneg_int(fixtures.get("fresh"))
    overdue = _nonneg_int(fixtures.get("overdue"))
    never_fetched = _nonneg_int(fixtures.get("never_fetched"))
    max_overdue = _finite_float(fixtures.get("max_overdue_sec"))
    sp_with_matches = _nonneg_int(sports.get("with_matches")) or 0
    cov = status.get("coverage") if isinstance(status.get("coverage"), dict) else {}
    eligible = _nonneg_int(cov.get("eligible"))
    partial_denom = (min(eligible, prematch)
                     if eligible is not None and eligible > 0 and prematch is not None
                     else (eligible if eligible is not None and eligible > 0 else prematch))
    if ready and prematch == 0 and (t_listed > 0 or (t_ok or 0) > 0 or (t_pending or 0) > 0 or sp_with_matches > 0):
        reasons.append("empty_prematch_catalogue")
    if ready and (partial_denom or 0) > 0 and never_fetched is not None:
        if never_fetched >= 10 and (never_fetched / partial_denom) >= 0.25:
            reasons.append(f"partial_never_fetched:{never_fetched}/{partial_denom}")
    if fresh is not None or overdue is not None:
        fresh_n = fresh or 0
        overdue_n = overdue or 0
        covered_n = fresh_n + overdue_n
        if (prematch or 0) > 0 and fresh_n == 0 and (overdue_n > 0 or ready):
            reasons.append(f"stalled_no_fresh_fixtures:overdue={overdue_n}")
        elif covered_n > 0 and (overdue_n / covered_n) >= 0.25 and (max_overdue is None or max_overdue >= 60.0):
            over_s = f",max={max_overdue:.0f}s" if max_overdue is not None else ""
            reasons.append(f"overdue_backlog:{overdue_n}/{covered_n}{over_s}")

    return tuple(reasons)


class FortunaAdapter(BaseHttpAdapter):
    """PRE-MATCH aj LIVE Fortuna nad jednotným kontraktom.

    `threads=True`: `start()` spustí vlastné vlákno s `engine.run_cycle()`. `threads=False`: kolo zberu
    riadi volajúci (testy) a liveness zdroja sa nekontroluje.
    """

    def __init__(self, engine, live=None, cycle_sec: float = 120.0, max_age_factor: float = 2.0,
                 live_stale_sec: float = 25.0, clock: Callable[[], float] = time.time, threads: bool = True,
                 gaps: Iterable[str] = (), *,
                 freshness_policy: PrematchFreshnessPolicy | None = None,
                 overlap: OverlapConsumer | None = None,
                 proxy: ProxySpec | None = None,
                 effective_config: BookmakerEffectiveConfig | None = None):
        self._engine, self._live = engine, live
        self.cycle_sec, self.max_age_factor = float(cycle_sec), float(max_age_factor)
        self._live_stale_sec = float(live_stale_sec)
        super().__init__(replace(INFO, live=live is not None), clock=clock)
        self._threads = bool(threads)
        self._extra_gaps = tuple(gaps)
        self._freshness = freshness_policy or PrematchFreshnessPolicy()
        self._overlap = overlap
        self._proxy = proxy or ProxySpec()
        self._effective_config = effective_config
        self._mapped: dict[str, tuple[Any, Fixture]] = {}        # zápas -> (token, hotový kontrakt)
        self._live_mapped: dict[str, tuple[Any, Fixture]] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = False
        self._ready = False
        self._cycles = 0
        self._cycle_errors = 0
        self._cycle_error: str | None = None
        self._cycle_at = 0.0
        self._last_report: dict | None = None
        self._review_lock = threading.Lock()
        self._review_cache: dict[int, tuple[int | None, float, list[dict[str, Any]]]] = {}
        if isinstance(engine, PrematchEngine):
            engine.capture_collection = self._capture_collection
    # ------------------------------------------------------------------ životný cyklus
    def start(self) -> None:
        if self._started:
            return
        self._started = True
        if self._threads:
            self._thread = threading.Thread(target=self._prematch_loop, name="fortuna-prematch", daemon=True)
            self._thread.start()
        if self._live is not None:
            self._live.start()

    def stop(self) -> None:
        self._stop.set()
        http = getattr(self._engine, "http", None)
        close_q = getattr(http, "close_queue", None)
        if callable(close_q):
            close_q()
        closer = getattr(self._engine, "close", None)     # ukončí pool enginu (rozpracované požiadavky dobehnú)
        if callable(closer):
            closer()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=5.0)
        self._thread = None
        if self._live is not None:
            self._live.stop()

    def _prematch_loop(self) -> None:
        while not self._stop.is_set():
            try:
                report = self._engine.run_cycle(self.clock() + self.cycle_sec, until_idle=False)
            except Exception as exc:                       # noqa: BLE001 – jedno zlyhané kolo nesmie zastaviť zber
                if self._stop.is_set():
                    break                                  # ukončenie adaptéra (pool enginu je zavretý)
                self._cycle_errors += 1
                self._cycle_error = f"{type(exc).__name__}: {exc}"
                log.exception("Fortuna PRE-MATCH: kolo zberu zlyhalo")
                if self._stop.wait(ERROR_PAUSE_SEC):
                    break
                continue
            self._cycle_error = None
            self._last_report = report
            self._cycles += 1
            self._cycle_at = self.clock()
            if report.get("stopped") == "closed":
                break                                      # engine zavretý (stop adaptéra) – koniec vlákna
            if report.get("stopped") == "standby" and self._stop.wait(.5):
                break
            if report.get("stopped") == "paused" and self._stop.wait(PAUSED_PAUSE_SEC):
                break

    # ------------------------------------------------------------------ čítanie
    def collect(self) -> list[Batch]:
        now = self.clock()
        status = self._prematch_status(now)
        out = [self._prematch_batch(status, now)]
        if self._live is not None:
            out.append(self._live_batch(now))
        return out

    def ready(self, live: bool = False) -> bool:
        if live:
            return self._live is not None and bool(self._live.ready())
        return self._ready          # prvý úplný prechod PRE-MATCH zberu z `engine.status()`

    def capabilities(self) -> SourceCapabilities:
        cfg = getattr(self._engine, "cfg", None)
        workers = max(1, int(getattr(cfg, "workers", 2) or 1))
        side_on = bool(getattr(cfg, "overview_refresh", False)) and getattr(cfg, "markets", "detail") == "detail"
        layers = ("overview", "detail") if side_on else ("detail",)
        return SourceCapabilities(
            transport="native_http",
            layers=layers,
            supports_parallel_workers=workers > 1,
            max_workers_technical=workers,
            supports_single_fixture_refresh=True,
            supports_market_subset_refresh=False,
            supports_live_push=self._live is not None,
        )

    def deep_link_capabilities(self) -> DeepLinkCapabilities:
        return FORTUNA_DEEP_LINK

    def resolve_link(self, fixture_id: str, *, market_id: str | None = None,
                     selection_id: str | None = None, verified: bool = False) -> DeepLinkTarget | None:
        """Zostaví validovaný C13 `DeepLinkTarget` z existujúceho namapovaného zápasu bez hádania URL."""
        hit = self._mapped.get(fixture_id) or self._live_mapped.get(fixture_id)
        fx = hit[1] if hit is not None else None
        if fx is None:
            getter = getattr(self._engine, "view", None)
            view = getter(fixture_id) if callable(getter) else None
            if view is not None:
                now = self.clock()
                ages = self._ages(view, now)
                fx = self._map_prematch(view, ages, object())
        if fx is None:
            return None
        market = next((m for m in fx.markets if m.id == market_id), None) if market_id else None
        selection = None
        if selection_id:
            search_markets = (market,) if market is not None else fx.markets
            for m in search_markets:
                selection = next((s for s in m.selections if s.id == selection_id), None)
                if selection is not None:
                    if market is None:
                        market = m
                    break
        return resolve_deep_link(fx, self.info.bookmaker, market=market, selection=selection,
                                 verified=verified, capabilities=self.deep_link_capabilities())

    def review_evidence(self, *, limit: int = 200) -> list[dict[str, Any]]:
        """Zoskupené dôkazy neklasifikovaných trhov pre spoločnú Review Queue (Matching)."""
        return review_evidence(self._engine.views(), limit=limit)

    def _cached_review_evidence(self, *, limit: int = 40) -> list[dict[str, Any]]:
        """Stavové dopyty (`status()`) nemajú pre každú revalidáciu dvakrát skenovať ~116k trhov."""
        now = self.clock()
        ver_fn = getattr(self._engine, "market_version", None)
        ver = ver_fn() if callable(ver_fn) else None
        with self._review_lock:
            cached = self._review_cache.get(limit)
            if cached is not None:
                c_ver, c_at, c_rows = cached
                if ver is not None and c_ver == ver:
                    return list(c_rows)
                if (c_rows or (ver is not None and c_ver is not None and c_ver > 0)) and 0.0 <= now - c_at < _REVIEW_CACHE_TTL_SEC:
                    return list(c_rows)
        rows = self.review_evidence(limit=limit)
        with self._review_lock:
            cur = self._review_cache.get(limit)
            if cur is None:
                store = True
            elif ver is not None and cur[0] is not None:
                store = (ver, now) >= (cur[0], cur[1])
            elif ver is not None:
                store = True
            elif cur[0] is not None:
                store = False
            else:
                store = now >= cur[1]
            if store:
                self._review_cache[limit] = (ver, now, rows)
        return list(rows)

    def refresh(self, fixture_id: str, *, market_ids: Any = _UNSET, deadline_ms: Any = _UNSET,
                 force_fresh: Any = _UNSET, capture=None, ticket=None) -> bool | RefreshResult:
        """Cielená obnova zápasu: 1-argumentové volanie vracia `bool` (spätná kompatibilita),
        C4 volanie s kľúčovými argumentmi (`call_adapter_refresh`) vracia `RefreshResult` s dôkazmi trhov."""
        c4 = market_ids is not _UNSET or deadline_ms is not _UNSET or force_fresh is not _UNSET
        if not c4:
            return bool(self._engine.refresh_fixture(fixture_id))
        m_ids = tuple(market_ids) if market_ids not in (_UNSET, None) else ()
        d_ms = None if deadline_ms is _UNSET else deadline_ms
        force = False if force_fresh is _UNSET else bool(force_fresh)
        detailed = getattr(self._engine, "refresh_fixture_detailed", None)
        if ticket is not None and (not force or not callable(detailed)):
            return False
        if callable(detailed):
            raw = detailed(fixture_id, market_ids=m_ids or None, deadline_ms=d_ms, force_fresh=force,
                           **({"ticket": ticket} if ticket is not None else {}))
            status_str = str(raw.get("status") or STATUS_ERROR)
            view = raw.get("view")
            dedup = bool(raw.get("deduplicated", False))
            elapsed = int(raw.get("elapsed_ms") or 0)
            err = raw.get("error")
            src_state = str(raw.get("source_state") or "HEALTHY")
        else:
            t0 = self.clock()
            ok = bool(self._engine.refresh_fixture(fixture_id))
            elapsed = int(max(0.0, (self.clock() - t0) * 1000.0))
            status_str = STATUS_REFRESHED if ok else STATUS_ERROR
            getter = getattr(self._engine, "view", None)
            view = getter(fixture_id) if callable(getter) else None
            dedup = False
            err = None if ok else "refresh_failed"
            src_state = "HEALTHY"
        mapped: Fixture | None = None
        if view is not None and view.markets_at is not None:
            now = self.clock()
            ages = self._ages(view, now)
            key = tuple(sorted(ages.items()))
            token = Same((view.fixture, view.markets), (view.league, view.markets_at, view.detail_at,
                                                        view.overview_at, view.markets_endpoint, key))
            mapped = self._map_prematch(view, ages, token)
            if (capture is not None and status_str == STATUS_REFRESHED and callable(detailed)
                    and raw.get("receipt_at") is not None):
                # The merged view may look complete even for a filtered response.
                # Pass the actual flight's coverage, including when a requested market was retained.
                capture(mapped, raw["receipt_at"], full_detail=raw["full_detail"], retained=raw["retained"],
                        **({"paid": raw.get("paid")} if ticket is not None and not dedup else {}))
        markets_map, ok_m, ok_s = extract_market_confirmations(mapped, market_ids=m_ids)
        if status_str not in (STATUS_REFRESHED, STATUS_NOT_FOUND, STATUS_SOURCE_UNAVAILABLE, STATUS_TIMEOUT, STATUS_ERROR):
            status_str = STATUS_ERROR
        return RefreshResult(
            request_id=f"fortuna:{fixture_id}",
            candidate_id=None,
            bookmaker=self.info.bookmaker,
            fixture_id=fixture_id,
            status=status_str,
            source_state=src_state,
            deduplicated=dedup,
            elapsed_ms=elapsed,
            fixture_confirmed_at=mapped.confirmed_at if mapped is not None else None,
            markets=markets_map,
            matched_requested_markets=ok_m,
            matched_requested_selections=ok_s,
            error=str(err) if err is not None else None,
        )

    def boost(self, fixture_ids: Iterable[str]) -> None:
        self._engine.boost(fixture_ids)

    def status(self) -> dict:
        http = getattr(self._engine, "http", None)
        return {"cycle": {"cycles": self._cycles, "errors": self._cycle_errors, "last_error": self._cycle_error,
                          "last_at": self._cycle_at or None, "running": self._prematch_running(),
                          "last_report": self._last_report, "ready": self._ready},
                "prematch": self._engine.status(),
                "c4": http.c4_stats() if isinstance(http, _PriorityFortunaHTTP) else None,
                "live": self._live.status() if self._live is not None else None,
                "capabilities": self.capabilities().as_dict(),
                "deep_link": self.deep_link_capabilities().as_dict(),
                "freshness_policy": self._freshness.as_dict(),
                "proxy": self._proxy.redacted_dict(),
                "market_review": self._cached_review_evidence(limit=40),
                "config": self._effective_config.as_redacted_dict() if self._effective_config is not None else None}
    def _prematch_status(self, now: float) -> dict:
        status = self._engine.status(now)
        self._ready = self._ready or (status.get("coverage") or {}).get("first_complete_sec") is not None
        return status

    def _prematch_running(self) -> bool:
        if not self._started or self._stop.is_set():
            return False
        return not self._threads or (self._thread is not None and self._thread.is_alive())

    def _prematch_health(self, status: dict, now: float | None = None) -> Health:
        if not self._started:
            return Health(False, "stopped", ("zber nebol spustený",), HEALTH_TTL)
        if self._stop.is_set():
            return Health(False, "stopped", ("zber je zastavený",), HEALTH_TTL)
        if self._threads and self._thread is not None and not self._thread.is_alive():
            return Health(False, "stopped", ("vlákno PRE-MATCH zberu skončilo",), HEALTH_TTL)
        http = getattr(self._engine, "http", None)
        http_stat = status.get("http") if isinstance(status.get("http"), dict) else {}
        cooperative = getattr(http, "_coop", None) is not None
        raw_state = str(status.get("state") or "").upper()
        if cooperative and (http._access_stopped() or http_stat.get("terminal")):
            return Health(False, "stopped", (), HEALTH_TTL)
        t = self.clock() if now is None else now
        paused = callable(getattr(http, "paused", None)) and http.paused()
        if paused or (cooperative and raw_state == "PAUSED"):
            reported = http_stat.get("pause_reason")
            reason = getattr(http, "pause_reason", None) if paused else reported
            if cooperative:
                from ...coop.health import TransportPause
                # AdaptiveRate can brake before _sync_rate publishes the first HTTP reason.
                # An identified pause without a proven scope must hold both peers.
                proof, generation = http.coop_pause_snapshot(
                    http_stat.get("paused_until"), observed_at=t if reason is None else None)
                temporary = (None, "uložený backoff", "adaptívne spomalenie", "HTTP 503")
                if (http._access_stopped() or reported not in temporary or reason not in temporary
                        or (reason is None and not generation)):
                    return Health(False, "stopped", (), HEALTH_TTL)
                return TransportPause(False, "backoff", (), HEALTH_TTL, *(proof or ("hold", 0., 0.)), generation)
            return Health(False, "paused", (f"blokované: {reason or 'HTTP pauza'}",), HEALTH_TTL)
        if http_stat.get("terminal"):
            reason = http_stat.get("pause_reason") or "HTTP klient je zastavený"
            return Health(False, "paused", (f"blokované: {reason}",), HEALTH_TTL)
        if raw_state == "PAUSED":
            reason = http_stat.get("pause_reason") or "HTTP klient je v pauze"
            return Health(False, "paused", (reason,), HEALTH_TTL)

        def report(usable: bool, state: str, reasons: tuple[str, ...] = ()) -> Health:
            unpaused = getattr(http, "coop_unpaused", None)
            if cooperative and callable(unpaused) and (proof := unpaused(http_stat, t)):
                from ...coop.health import TransportPause
                since, pause = proof
                return TransportPause(usable, state, reasons, HEALTH_TTL, "clear", since, t + HEALTH_TTL, pause)
            return Health(usable, state, reasons, HEALTH_TTL)

        if raw_state == "ERROR":
            reasons = tuple(str(r) for r in (status.get("reasons") or ()) if r)
            if cooperative and http_stat.get("terminal") is False:
                return report(False, "stale", reasons)
            return Health(False, "error", reasons or ("chyba PRE-MATCH štruktúry",), HEALTH_TTL)
        if raw_state in ("OK", "DEGRADED"):
            degraded = _prematch_degraded_reasons(status, ready=self._ready, now=t)
            if degraded:
                return report(True, "degraded", degraded)
            if raw_state == "DEGRADED":
                sports = status.get("sports") if isinstance(status.get("sports"), dict) else {}
                tournaments = status.get("tournaments") if isinstance(status.get("tournaments"), dict) else {}
                fixtures = status.get("fixtures") if isinstance(status.get("fixtures"), dict) else {}
                sp_t = sports.get("tournaments") if isinstance(sports.get("tournaments"), dict) else {}
                prematch = _nonneg_int(fixtures.get("prematch")) or 0
                fresh = _nonneg_int(fixtures.get("fresh"))
                overdue = _nonneg_int(fixtures.get("overdue")) or 0
                t_pending = _nonneg_int(tournaments.get("pending")) or 0
                t_never = _nonneg_int(tournaments.get("never_fetched")) or 0
                sp_pending = _nonneg_int(sp_t.get("pending")) or 0
                if not self._ready and (
                    (prematch == 0 and ((sports.get("ok_at") is None and "ok_at" in sports)
                                        or t_pending > 0 or t_never > 0 or sp_pending > 0))
                    or (prematch > 0 and fresh == 0 and overdue == 0)
                ):
                    return report(True, "syncing")
            return report(True, "ok")
        state = raw_state.lower()
        if not state:
            state = "ok" if self._cycle_at else "syncing"
        return Health(True, state, (), HEALTH_TTL)

    def _max_age(self, view, now: float, endpoint: str) -> float:
        """Platnosť kurzu podľa spoločnej politiky čerstvosti (`PrematchFreshnessPolicy`): v legacy režime
        2 × interval obnovy kanála (bez skrátenia boostom), v unified_300s jednotný kandidátny strop 300 s."""
        interval = self._engine.refresh_interval(view.fixture, now, endpoint, hot=False, view=view)
        legacy = self.max_age_factor * max(60.0, float(interval))
        return self._freshness.effective_candidate_max_age(legacy)

    def _capture_collection(self, view, paid, full_detail, retained):
        ages = self._ages(view, paid.finished_at)
        token = Same((view.fixture, view.markets), (view.league, view.markets_at, view.detail_at,
                                                    view.overview_at, view.markets_endpoint, tuple(sorted(ages.items()))))
        fx = self._map_prematch(view, ages, token)
        return CollectionObservation.capture(self.info, fx, paid, full_detail=full_detail, retained=retained)

    def _prematch_batch(self, status: dict, now: float) -> Batch:
        views = self._engine.views()
        items: list[Item] = []
        claimants: dict[str, Any] = {}
        seen: set[str] = set()
        for view in views:
            if view.markets_at is None:                 # zápas bez prvej snímky trhov – nie je čo poslať
                continue
            ages = self._ages(view, now)
            key = tuple(sorted(ages.items()))
            # PrematchEngine nahrádza celú tuple `view.markets` atómovo pri každej zmene → porovnanie
            # referencie n-tice namiesto rozbaľovania všetkých ~190k Market objektov šetrí ~17 ms/collect().
            token = Same((view.fixture, view.markets), (view.league, view.markets_at, view.detail_at,
                                                        view.overview_at, view.markets_endpoint, key))
            seen.add(view.fixture.id)
            if getattr(view, "_observation", None) is not None and view.observation is not None:
                claimants[view.fixture.id] = view
            items.append(Item(view.fixture.id, token, view.markets_at,
                              functools.partial(self._map_prematch, view, ages, token)))
        batch = self._prematch.build(items, self._prematch_health(status, now), self._prematch_coverage(status))
        self._mapped = {i: v for i, v in self._mapped.items() if i in seen}
        if not batch.health.usable or not claimants:
            return batch
        attached_ids = {fx.id for fx in batch.fixtures}
        attached_ids.update(row[0] for row in batch.selection_confirmed)
        if not attached_ids:
            return batch
        observations = {}
        for fid in attached_ids:
            view = claimants.get(fid)
            if view is not None:
                obs = view.claim_observation()
                if obs is not None:
                    observations[fid] = obs
        return bind_collection(batch, observations)

    def _ages(self, view, now: float) -> dict[str, float]:
        f = view.fixture
        start = f.start_ms / 1000 if f.start_ms is not None else None
        crossed = start is not None and now >= start and f.id.startswith(NON_MATCH_PREFIXES)
        detail_now = start - 0.001 if crossed and 0 < (view.detail_at or 0) < start else now
        ages = {"detail": self._max_age(view, detail_now, "detail")}
        has_ov = getattr(view, "has_overview", None)
        has_side = getattr(view, "has_side_overview", None)
        if not crossed and has_ov is not None and has_side is not None:
            # O(1) cesta bez skenovania trhov (PrematchEngine predpočíta príznaky raz pri aplikácii trhov)
            if has_ov:
                ages["overview"] = self._max_age(view, now, "overview")
            if has_side:
                ages["side_overview"] = self._max_age(view, now, "side_overview")
            return ages
        for m in view.markets:
            if m.endpoint != "overview":
                continue
            ep = "side_overview" if m.overview_request and m.overview_request[1] else "overview"
            before_start = crossed and 0 < m.received_at < start
            key = ep + "_prestart" if before_start else ep
            if key not in ages:
                ages[key] = self._max_age(view, start - 0.001 if before_start else now, ep)
        return ages
    def _map_prematch(self, view, ages: dict[str, float], token: Any) -> Fixture:
        """Kontrakt zápasu; hotový objekt sa znovu použije, kým sa token nezmenil."""
        hit = self._mapped.get(view.fixture.id)
        if hit is not None and hit[0] == token:
            return hit[1]

        detail_end = view.detail_at + ages["detail"] if view.detail_at is not None else None
        detail_ids = view.detail_ids
        f = view.fixture
        start = f.start_ms / 1000 if f.start_ms is not None and f.id.startswith(NON_MATCH_PREFIXES) else None

        def market_time(m):
            at = m.received_at if m.received_at and m.received_at > 0 else None
            channel = "side_overview" if m.overview_request and m.overview_request[1] else m.endpoint
            if start is not None and at is not None and at < start and channel + "_prestart" in ages:
                channel += "_prestart"
            age = ages.get(channel, ages["detail"])
            if m.endpoint == "overview" and at is not None and detail_end is not None and m.id in detail_ids:
                # typovaný prehľad môže trh v ďalšej dávke vynechať (strop trhov na zápas), preto novšie
                # potvrdenie nesmie skrátiť platnosť, ktorú trhu dal posledný detail; trh, ktorý detail
                # nepotvrdil, má iba platnosť svojho kanála – žiadne predĺženie nad pôvodné limity
                age = max(age, detail_end - at)
            return at, age

        previous = None
        if hit is not None and isinstance(hit[0], Same):
            old_fixture, old_markets = hit[0].objects
            # Klasifikácia závisí aj od účastníkov. Po deduplikácii ID nemusia pozície sedieť.
            if old_fixture is f and len(old_markets) == len(hit[1].markets):
                previous = old_markets, hit[1].markets
        out = map_fixture(f, view.league, view.markets, live=False, confirmed_at=view.markets_at,
                          max_age=ages["detail"], complete=view.detail_at is not None, market_time=market_time,
                          previous=previous)
        self._mapped[view.fixture.id] = (token, out)
        return out

    def _prematch_coverage(self, status: dict) -> Coverage:
        cfg = getattr(self._engine, "cfg", None)
        mode, markets = getattr(cfg, "mode", None), getattr(cfg, "markets", None)
        sports = tuple(getattr(cfg, "sports", ()) or ())
        tournaments = tuple(getattr(cfg, "tournaments", ()) or ())
        gaps = list(self._extra_gaps)
        if mode == "light":
            gaps.append("FORTUNA_MODE=light: zbierajú sa len hlavné trhy z dávkového prehľadu")
        if markets is not None and markets != "detail":
            gaps.append(f"FORTUNA_MARKETS={markets}: zbierajú sa len hlavné trhy z dávkového prehľadu")
        if sports:
            gaps.append(f"FORTUNA_SPORTS={','.join(sports)}: ostatné športy sa nezbierajú")
        if tournaments:
            gaps.append(f"FORTUNA_TOURNAMENTS: zbierajú sa len {len(tournaments)} vybrané turnaje")
        if (status.get("markets") or {}).get("detail_supported") is False:
            gaps.append("detail Fortuny nefunguje – zbierajú sa len hlavné trhy z dávkového prehľadu")
        if self._live is None:
            gaps.append("FORTUNA_LIVE=0: LIVE zápasy sa nezbierajú")
        tstat, fstat = status.get("tournaments") or {}, status.get("fixtures") or {}
        cov = status.get("coverage") or {}
        # Menovateľ = známe PREMATCH zápasy a ich športy/turnaje. Katalóg športov a turnajov počíta aj čisto LIVE
        # ponuku, ktorú PREMATCH kanál nezbiera; neprejdené zoznamy sú v `pending` a v `complete`.
        declared = {"sports": int(fstat.get("prematch_sports") or 0),
                    "competitions": int(fstat.get("prematch_tournaments") or 0),
                    "fixtures": int(fstat.get("prematch") or 0)}
        # čaká = nezačatý zápas bez prvej snímky; začatý PREMATCH sa už nesťahuje (čaká na znovunačítanie zoznamu)
        pending = {"fixtures": max(0, int(cov.get("eligible") or 0) - int(cov.get("covered") or 0)),
                   "competitions": int(tstat.get("never_fetched") or 0)}
        return Coverage(declared, pending, bool(status.get("complete")), tuple(gaps))

    # ------------------------------------------------------------------ LIVE
    def _live_batch(self, now: float) -> Batch:
        status = self._live.status()
        views = self._live.views()
        items = []
        for view in views:
            token = Same((view.fixture, *view.markets), (view.league, view.score, view.clock))
            items.append(Item(view.fixture.id, token, view.confirmed_at,
                              functools.partial(self._map_live, view, token)))
        batch = self._live_batches.build(items, self._live_health(status), self._live_coverage(status))
        seen = {v.fixture.id for v in views}
        self._live_mapped = {i: v for i, v in self._live_mapped.items() if i in seen}
        return batch

    def _map_live(self, view, token: Any) -> Fixture:
        hit = self._live_mapped.get(view.fixture.id)
        if hit is not None and hit[0] == token:      # obsah rovnaký, potvrdenie novšie (heartbeat)
            return hit[1] if hit[1].confirmed_at == view.confirmed_at else replace(hit[1], confirmed_at=view.confirmed_at)
        out = map_fixture(view.fixture, view.league, view.markets, live=True, confirmed_at=view.confirmed_at,
                          max_age=self._live_stale_sec, complete=True, score=view.score, clock=view.clock)
        self._live_mapped[view.fixture.id] = (token, out)
        return out

    def _live_health(self, status: dict) -> Health:
        if self._live is None:
            return Health(False, "stopped", ("LIVE runtime nie je nastavený",), HEALTH_TTL)
        ws = status.get("ws") or {}
        terminal = ws.get("terminal_reason")
        if terminal:                                 # zastavený runtime: dôvod (napr. ws_http_403) má prednosť
            error = ws.get("last_error")
            return Health(False, "blocked", (f"WS spojenie bolo zastavené ({terminal})",)
                          + ((f"posledná chyba: {error}",) if error else ()), HEALTH_TTL)
        if not status.get("running"):
            return Health(False, "stopped", ("LIVE runtime nebeží",), HEALTH_TTL)
        state = str(ws.get("state") or "CONNECTING")
        if state != "CONNECTED":
            return Health(False, state.lower(), (f"WS spojenie nie je aktívne ({state})",), HEALTH_TTL)
        return Health(True, "connected", (), HEALTH_TTL)

    def _live_coverage(self, status: dict) -> Coverage:
        sync, discovery = status.get("sync") or {}, status.get("discovery") or {}
        fixtures, markets = sync.get("fixtures") or {}, sync.get("markets") or {}
        subs = (status.get("ws") or {}).get("subscriptions") or {}
        gaps = list(self._extra_gaps)
        sports = tuple(getattr(getattr(self._live, "sync", None), "sports", ()) or ())
        if sports:
            gaps.append(f"FORTUNA_LIVE_SPORTS={','.join(sports)}: ostatné športy sa na LIVE neodoberajú")
        cap, tracked = subs.get("max_fixtures"), int(fixtures.get("tracked") or 0)
        if subs.get("overflow") or (cap and tracked >= int(cap)):
            gaps.append(f"FORTUNA_LIVE_MAX_FIXTURES={cap}: strop odberov dosiahnutý "
                        f"({int(subs.get('overflow') or 0)} zápasov nad stropom)")
        declared = {"fixtures": int(discovery.get("fixtures") or 0), "markets": int(markets.get("total") or 0)}
        pending = {"fixtures": max(0, tracked - int(fixtures.get("synced") or 0)),
                   "markets": int(markets.get("ambiguous") or 0)}
        complete = bool(discovery.get("complete")) and int(discovery.get("runs") or 0) > 0
        return Coverage(declared, pending, complete, tuple(gaps))


# ---------------------------------------------------------------------- konfigurácia scannera

def build(*, bookmaker_config: BookmakerEffectiveConfig | None = None,
          overlap_path: str | None = None) -> FortunaAdapter:
    """Adaptér z jednotnej konfigurácie (`bookmaker_config.py`) a `surebet.config` (bez siete do `start()`)."""
    from ... import config
    from ...fortuna.api import FortunaHTTP
    from ...fortuna.prematch import PrematchConfig, PrematchEngine
    from ...ingestion.transport.rate import MIN_RATE

    bcfg = bookmaker_config if bookmaker_config is not None else load_bookmaker_config().get("fortuna")
    if bcfg is not None and bcfg.proxy.mode != "direct":
        # Fail-closed: zdieľaný proxy transport (`surebet/ingestion/proxy.py`) ešte nebol dodaný Shared Core.
        raise RuntimeError(
            f"Fortuna: nakonfigurovaný proxy režim {bcfg.proxy.mode!r}, ale zdieľaný proxy transport "
            f"nie je dostupný (zákaz tichého fallbacku na priame spojenie)"
        )

    use_central = (bookmaker_config is not None) or (
        bcfg is not None and bcfg.authoritative_source == "bookmakers.json")
    max_allowed = float(bcfg.technical_max_rps or 20.0) if bcfg is not None else 20.0
    if use_central:
        ceiling = float(bcfg.effective_ceiling_rps or bcfg.operator_desired_max_rps or 4.0)
        if not MIN_RATE <= ceiling <= max_allowed:
            raise ValueError(f"Fortuna effective_ceiling_rps musí byť medzi {MIN_RATE} a {max_allowed}")
        interval = 0.0
        workers = int(bcfg.workers)
        initial_rps = bcfg.initial_rps
        adaptive_ceiling = bcfg.effective_ceiling_rps
        hard = bcfg.effective_ceiling_rps
        window_sec = float(bcfg.adaptive_window_sec)
        side_batch = int(bcfg.capabilities_override.get("side_batch", config.FORTUNA_SIDE_BATCH))
        side_type_cap = int(bcfg.capabilities_override.get("side_type_cap", config.FORTUNA_SIDE_TYPE_CAP))
    else:
        ceiling, authorized = config.FORTUNA_PREMATCH_MAX_RPS, config.FORTUNA_HARD_MAX_RPS
        if not MIN_RATE <= ceiling <= max_allowed:
            raise ValueError(f"FORTUNA_PREMATCH_MAX_RPS musí byť medzi {MIN_RATE} a {max_allowed}")
        interval = config.FORTUNA_MIN_INTERVAL
        workers = config.FORTUNA_WORKERS
        initial_rps = config.FORTUNA_INITIAL_RPS
        adaptive_ceiling = config.FORTUNA_ADAPTIVE_CEILING_RPS
        window_sec = config.FORTUNA_RATE_WINDOW_SEC
        side_batch = config.FORTUNA_SIDE_BATCH
        side_type_cap = config.FORTUNA_SIDE_TYPE_CAP
        if authorized is None:
            limit = min(4.0, ceiling)
            if initial_rps is None and adaptive_ceiling is None:
                hard = None
                interval = max(interval, 1 / limit)
            else:
                hard = min(limit, 1 / interval) if interval > 0 else limit
        else:
            hard = min(authorized, ceiling) if math.isfinite(authorized) else authorized

    srl_excl = bcfg.srl_exclusion if bcfg is not None else True
    freshness = bcfg.freshness if bcfg is not None else PrematchFreshnessPolicy()
    from ...ingestion.overlap import default_overlap_consumer
    overlap = None
    if bcfg is None or bcfg.overlap_enabled:
        overlap = default_overlap_consumer(path=overlap_path)

    from ...ingestion.transport.proxy import resolve_proxy_for_bookmaker
    resolved_proxy = resolve_proxy_for_bookmaker("fortuna", bookmaker_cfg=bcfg)
    rate_meta = {}
    if use_central and bcfg is not None:
        rate_meta = {
            "rate_authorization_kind": bcfg.source_authorization.authorization_kind,
            "rate_operator_desired_max_rps": bcfg.operator_desired_max_rps,
            "rate_technical_max_rps": bcfg.technical_max_rps,
        }
    http = _PriorityFortunaHTTP(config.FORTUNA_API_BASE, interval, lane="prematch",
                                max_in_flight=workers,
                                rate_initial_rps=initial_rps,
                                rate_adaptive_ceiling_rps=adaptive_ceiling,
                                rate_hard_max_rps=hard,
                                rate_window_sec=window_sec,
                                rate_state=config.FORTUNA_RATE_STATE,
                                proxy=resolved_proxy,
                                **rate_meta)
    engine = PrematchEngine(
        http,
        PrematchConfig(
            mode=config.FORTUNA_MODE, markets=config.FORTUNA_MARKETS, sports=sport_ids(config.FORTUNA_SPORTS),
            tournaments=tuple(config.FORTUNA_TOURNAMENTS), overview_batch=config.FORTUNA_OVERVIEW_BATCH,
            workers=workers, overview_refresh=config.FORTUNA_OVERVIEW_REFRESH,
            side_batch=side_batch, side_type_cap=side_type_cap,
            codebook_ttl=config.FORTUNA_CODEBOOK_TTL, adaptive=config.FORTUNA_ADAPTIVE,
            srl_exclusion=srl_excl, freshness=freshness,
        ),
        priority=prematch_priority,
        overview_types_filter=useful_overview_types,
        overlap=overlap,
    )
    live = None
    if config.FORTUNA_LIVE:
        from ...fortuna.live import FortunaLive, LiveSync

        lworkers = max(1, config.FORTUNA_LIVE_SNAPSHOT_WORKERS)
        # Operátor želaný strop platí naprieč pruhmi: ani LIVE nesmie prekročiť effektívny strop zdroja.
        live_hard = config.FORTUNA_LIVE_HARD_MAX_RPS
        if use_central and bcfg is not None and bcfg.effective_ceiling_rps is not None:
            live_hard = (min(live_hard, bcfg.effective_ceiling_rps) if live_hard is not None
                         else bcfg.effective_ceiling_rps)
        lhttp = FortunaHTTP(config.FORTUNA_API_BASE, config.FORTUNA_LIVE_MIN_INTERVAL, lane="live",
                            max_in_flight=lworkers,
                            rate_initial_rps=config.FORTUNA_LIVE_INITIAL_RPS,
                            rate_adaptive_ceiling_rps=config.FORTUNA_LIVE_ADAPTIVE_CEILING_RPS,
                            rate_hard_max_rps=live_hard,
                            rate_window_sec=config.FORTUNA_LIVE_RATE_WINDOW_SEC,
                            rate_state=config.FORTUNA_RATE_STATE)
        sports = sport_ids(config.FORTUNA_LIVE_SPORTS)
        priority = sport_ids(config.LIVE_SPORTS)     # pod stropom odberov majú prednosť športy scannera
        sync = LiveSync(stale_after=config.FORTUNA_LIVE_STALE_SEC,
                        reconcile_sec=config.FORTUNA_LIVE_RECONCILE_SEC, sports=sports,
                        priority_sports=priority)
        live = FortunaLive(lhttp, sync, ws_base=config.FORTUNA_WS_BASE, info_url=_info_url(config.FORTUNA_WS_BASE),
                           discovery_sec=config.FORTUNA_LIVE_DISCOVERY_SEC,
                           max_fixtures=config.FORTUNA_LIVE_MAX_FIXTURES, sports=sports,
                           snapshot_workers=lworkers, priority_sports=priority)
    return FortunaAdapter(engine, live, cycle_sec=config.FORTUNA_CYCLE_SEC,
                          max_age_factor=config.FORTUNA_MAX_AGE_FACTOR,
                          live_stale_sec=config.FORTUNA_LIVE_STALE_SEC,
                          freshness_policy=freshness, overlap=overlap,
                          proxy=bcfg.proxy if bcfg is not None else None,
                          effective_config=bcfg)
