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

import functools
import logging
import math
import threading
import time
from dataclasses import replace
from typing import Any, Callable, Iterable

from ...fortuna.prematch import NON_MATCH_PREFIXES
from ...ingestion.adapter import Adapter, BatchBuilder, BookmakerInfo, Item, Same
from ...ingestion.contract import Batch, Coverage, Fixture, Health
from . import INFO
from .mapping import SPORTS, prematch_priority
from .mapping import fixture as map_fixture

log = logging.getLogger("surebet.bookmakers.fortuna")

HEALTH_TTL = 30.0          # po tomto čase bez dávky je zdroj v store stale
ERROR_PAUSE_SEC = 5.0      # pauza po výnimke v kole zberu
PAUSED_PAUSE_SEC = 30.0    # pauza, keď je HTTP klient v blokovacej pauze (run_cycle sa vracia hneď)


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


class FortunaAdapter(Adapter):
    """PRE-MATCH aj LIVE Fortuna nad jednotným kontraktom.

    `threads=True`: `start()` spustí vlastné vlákno s `engine.run_cycle()`. `threads=False`: kolo zberu
    riadi volajúci (testy) a liveness zdroja sa nekontroluje.
    """

    def __init__(self, engine, live=None, cycle_sec: float = 120.0, max_age_factor: float = 2.0,
                 live_stale_sec: float = 25.0, clock: Callable[[], float] = time.time, threads: bool = True,
                 gaps: Iterable[str] = ()):
        self._engine, self._live = engine, live
        self.cycle_sec, self.max_age_factor = float(cycle_sec), float(max_age_factor)
        self._live_stale_sec = float(live_stale_sec)
        self.clock = clock
        self._threads = bool(threads)
        self._extra_gaps = tuple(gaps)
        self.info: BookmakerInfo = replace(INFO, live=live is not None)
        self._prematch = BatchBuilder(self.info.bookmaker, "prematch", clock)
        self._live_batches = BatchBuilder(self.info.bookmaker, "live", clock) if live is not None else None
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

    def resync(self, source: str) -> None:
        if source == "prematch":
            self._prematch.reset()
        elif source == "live" and self._live_batches is not None:
            self._live_batches.reset()

    def ready(self, live: bool = False) -> bool:
        if live:
            return self._live is not None and bool(self._live.ready())
        return self._ready          # prvý úplný prechod PRE-MATCH zberu z `engine.status()`

    def refresh(self, fixture_id: str) -> bool:
        return bool(self._engine.refresh_fixture(fixture_id))

    def boost(self, fixture_ids: Iterable[str]) -> None:
        self._engine.boost(fixture_ids)

    def status(self) -> dict:
        return {"cycle": {"cycles": self._cycles, "errors": self._cycle_errors, "last_error": self._cycle_error,
                          "last_at": self._cycle_at or None, "running": self._prematch_running(),
                          "last_report": self._last_report, "ready": self._ready},
                "prematch": self._engine.status(),
                "live": self._live.status() if self._live is not None else None}

    # ------------------------------------------------------------------ PRE-MATCH
    def _prematch_status(self, now: float) -> dict:
        status = self._engine.status(now)
        self._ready = self._ready or (status.get("coverage") or {}).get("first_complete_sec") is not None
        return status

    def _prematch_running(self) -> bool:
        if not self._started or self._stop.is_set():
            return False
        return not self._threads or (self._thread is not None and self._thread.is_alive())

    def _prematch_health(self, status: dict) -> Health:
        if not self._started:
            return Health(False, "stopped", ("zber nebol spustený",), HEALTH_TTL)
        if self._stop.is_set():
            return Health(False, "stopped", ("zber je zastavený",), HEALTH_TTL)
        if self._threads and self._thread is not None and not self._thread.is_alive():
            return Health(False, "stopped", ("vlákno PRE-MATCH zberu skončilo",), HEALTH_TTL)
        http = getattr(self._engine, "http", None)
        if callable(getattr(http, "paused", None)) and http.paused():
            reason = getattr(http, "pause_reason", None) or "HTTP pauza"
            return Health(False, "paused", (f"blokované: {reason}",), HEALTH_TTL)
        if str(status.get("state") or "") == "PAUSED":
            return Health(False, "paused", ("HTTP klient je v pauze",), HEALTH_TTL)
        state = str(status.get("state") or "").lower()
        if not state:
            state = "ok" if self._cycle_at else "syncing"
        return Health(True, state, (), HEALTH_TTL)

    def _max_age(self, view, now: float, endpoint: str) -> float:
        """Rovnaké pravidlo ako starý provider: 2 × interval obnovy kanála, bez skrátenia boostom; parametre platnosti
        z tej istej snímky ako trhy (nový detail/prehľad medzi `views()` a týmto výpočtom nesmie predĺžiť starý kurz)."""
        interval = self._engine.refresh_interval(view.fixture, now, endpoint, hot=False, view=view)
        return self.max_age_factor * max(60.0, float(interval))

    def _prematch_batch(self, status: dict, now: float) -> Batch:
        views = self._engine.views()
        items: list[Item] = []
        seen: set[str] = set()
        for view in views:
            if view.markets_at is None:                 # zápas bez prvej snímky trhov – nie je čo poslať
                continue
            ages = self._ages(view, now)
            key = tuple(sorted(ages.items()))
            token = Same((view.fixture, *view.markets), (view.league, view.markets_at, view.detail_at,
                                                         view.overview_at, view.markets_endpoint, key))
            seen.add(view.fixture.id)
            items.append(Item(view.fixture.id, token, view.markets_at,
                              functools.partial(self._map_prematch, view, ages, token)))
        batch = self._prematch.build(items, self._prematch_health(status), self._prematch_coverage(status))
        self._mapped = {i: v for i, v in self._mapped.items() if i in seen}
        return batch

    def _ages(self, view, now: float) -> dict[str, float]:
        f = view.fixture
        start = f.start_ms / 1000 if f.start_ms is not None else None
        crossed = start is not None and now >= start and f.id.startswith(NON_MATCH_PREFIXES)
        detail_now = start - 0.001 if crossed and 0 < (view.detail_at or 0) < start else now
        ages = {"detail": self._max_age(view, detail_now, "detail")}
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

        out = map_fixture(view.fixture, view.league, view.markets, live=False, confirmed_at=view.markets_at,
                          max_age=ages["detail"], complete=view.detail_at is not None, market_time=market_time)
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

def build() -> FortunaAdapter:
    """Adaptér z `surebet.config` (BOOKMAKERS=fortuna). Bez siete – spojenia otvára až `start()`."""
    from ... import config
    from ...fortuna.api import FortunaHTTP
    from ...fortuna.prematch import PrematchConfig, PrematchEngine
    from ...ingestion.transport.rate import MIN_RATE

    ceiling, authorized = config.FORTUNA_PREMATCH_MAX_RPS, config.FORTUNA_HARD_MAX_RPS
    if not MIN_RATE <= ceiling <= 10:
        raise ValueError(f"FORTUNA_PREMATCH_MAX_RPS musí byť medzi {MIN_RATE} a 10")
    interval = config.FORTUNA_MIN_INTERVAL
    if authorized is None:
        limit = min(4.0, ceiling)
        if config.FORTUNA_INITIAL_RPS is None and config.FORTUNA_ADAPTIVE_CEILING_RPS is None:
            hard = None
            interval = max(interval, 1 / limit)
        else:
            hard = min(limit, 1 / interval) if interval > 0 else limit
    else:
        hard = min(authorized, ceiling) if math.isfinite(authorized) else authorized

    http = FortunaHTTP(config.FORTUNA_API_BASE, interval, lane="prematch",
                       max_in_flight=config.FORTUNA_WORKERS,
                       rate_initial_rps=config.FORTUNA_INITIAL_RPS,
                       rate_adaptive_ceiling_rps=config.FORTUNA_ADAPTIVE_CEILING_RPS,
                       rate_hard_max_rps=hard,
                       rate_window_sec=config.FORTUNA_RATE_WINDOW_SEC,
                       rate_state=config.FORTUNA_RATE_STATE)
    engine = PrematchEngine(http, PrematchConfig(
        mode=config.FORTUNA_MODE, markets=config.FORTUNA_MARKETS, sports=sport_ids(config.FORTUNA_SPORTS),
        tournaments=tuple(config.FORTUNA_TOURNAMENTS), overview_batch=config.FORTUNA_OVERVIEW_BATCH,
        workers=config.FORTUNA_WORKERS, overview_refresh=config.FORTUNA_OVERVIEW_REFRESH,
        side_batch=config.FORTUNA_SIDE_BATCH, side_type_cap=config.FORTUNA_SIDE_TYPE_CAP,
        codebook_ttl=config.FORTUNA_CODEBOOK_TTL, adaptive=config.FORTUNA_ADAPTIVE), priority=prematch_priority)
    live = None
    if config.FORTUNA_LIVE:
        from ...fortuna.live import FortunaLive, LiveSync

        workers = max(1, config.FORTUNA_LIVE_SNAPSHOT_WORKERS)
        lhttp = FortunaHTTP(config.FORTUNA_API_BASE, config.FORTUNA_LIVE_MIN_INTERVAL, lane="live",
                            max_in_flight=workers,
                            rate_initial_rps=config.FORTUNA_LIVE_INITIAL_RPS,
                            rate_adaptive_ceiling_rps=config.FORTUNA_LIVE_ADAPTIVE_CEILING_RPS,
                            rate_hard_max_rps=config.FORTUNA_LIVE_HARD_MAX_RPS,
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
                           snapshot_workers=workers, priority_sports=priority)
    return FortunaAdapter(engine, live, cycle_sec=config.FORTUNA_CYCLE_SEC,
                          max_age_factor=config.FORTUNA_MAX_AGE_FACTOR,
                          live_stale_sec=config.FORTUNA_LIVE_STALE_SEC)
