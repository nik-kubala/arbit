"""Zdieľaný worker pool, deklarácia schopností a zlúčenie parciálnych/autoritatívnych vrstiev (C5).

Navrhnuté tak, aby súbežnosť workerov (`max_workers`) prekrývala RTT latenciu, ale **nikdy nenásobila**
zdieľaný rozpočet požiadaviek stávkovky (`pace_acquire`). Podporuje in-flight deduplikáciu, prioritu,
zrušenie (`cancel`) a deadliny.
"""
from __future__ import annotations

import heapq
import math
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from ..contract import Market


@dataclass(frozen=True, slots=True)
class SourceCapabilities:
    """Deklarácia akvizičných schopností jedného bookmaker adaptéra."""

    transport: str                          # "native_http" | "cdp_browser" | "extension_ws"
    layers: tuple[str, ...] = ("detail",)
    supports_parallel_workers: bool = False
    max_workers_technical: int = 1
    supports_single_fixture_refresh: bool = False
    supports_market_subset_refresh: bool = False
    supports_live_push: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "transport": self.transport,
            "layers": list(self.layers),
            "supports_parallel_workers": self.supports_parallel_workers,
            "max_workers_technical": self.max_workers_technical,
            "supports_single_fixture_refresh": self.supports_single_fixture_refresh,
            "supports_market_subset_refresh": self.supports_market_subset_refresh,
            "supports_live_push": self.supports_live_push,
        }


@dataclass(slots=True)
class _QueuedJob:
    priority: int
    seq: int
    key: str
    layer: str
    deadline: float | None
    fn: Callable[[], Any]
    future: Future
    cancelled: bool = False


class PacedWorkerPool:
    """Prioritný worker pool s jedným zdieľaným rozpočtom tempa a in-flight deduplikáciou."""

    def __init__(self, *, max_workers: int = 2,
                 pace_acquire: Callable[[float | None], bool] | None = None,
                 max_queue: int = 4096,
                 clock: Callable[[], float] = time.time,
                 name: str = "worker-pool"):
        if max_workers < 1:
            raise ValueError("max_workers musí byť >= 1")
        self.max_workers = int(max_workers)
        self._pace = pace_acquire or (lambda _deadline: True)
        self._max_queue = int(max_queue)
        self._clock = clock
        self._name = name
        self._cond = threading.Condition()
        self._heap: list[tuple[int, int, _QueuedJob]] = []
        self._seq = 0
        self._inflight: dict[str, _QueuedJob] = {}
        self._active = 0
        self._stopped = False
        self._started = False
        self._threads: list[threading.Thread] = []
        self._stats = {"submitted": 0, "deduplicated": 0, "executed": 0, "cancelled": 0,
                       "expired": 0, "errors": 0, "by_layer": {}}

    def start(self) -> None:
        with self._cond:
            if self._started:
                return
            self._stopped = False
            self._started = True
            self._threads = [
                threading.Thread(target=self._run, daemon=True, name=f"{self._name}-{i}")
                for i in range(self.max_workers)
            ]
        for t in self._threads:
            t.start()

    def stop(self, timeout: float = 5.0) -> None:
        with self._cond:
            self._stopped = True
            while self._heap:
                _, _, job = heapq.heappop(self._heap)
                self._inflight.pop(job.key, None)
                if not job.future.done():
                    job.future.cancel()
            self._cond.notify_all()
            threads = list(self._threads)
        deadline = time.monotonic() + max(0.1, timeout)
        for t in threads:
            rem = max(0.0, deadline - time.monotonic())
            t.join(timeout=rem)
        with self._cond:
            self._started = False
            self._threads = []

    def submit(self, key: str, fn: Callable[[], Any], *, layer: str = "detail",
               priority: int = 50, deadline: float | None = None) -> tuple[Future, bool]:
        """Zaradí úlohu do poolu. Vracia `(Future, deduplicated)`. Menšie `priority` = prednosť."""
        with self._cond:
            if self._stopped:
                fut: Future = Future()
                fut.cancel()
                return fut, False
            if not self._started:
                self.start()
            existing = self._inflight.get(key)
            if existing is not None and not existing.cancelled:
                self._stats["deduplicated"] += 1
                return existing.future, True
            if len(self._heap) >= self._max_queue:
                raise RuntimeError(f"{self._name}: fronta plná ({self._max_queue})")
            self._seq += 1
            fut = Future()
            job = _QueuedJob(priority=priority, seq=self._seq, key=key, layer=layer,
                             deadline=deadline, fn=fn, future=fut)
            self._inflight[key] = job
            heapq.heappush(self._heap, (priority, self._seq, job))
            self._stats["submitted"] += 1
            self._cond.notify()
            return fut, False

    def cancel(self, key: str) -> bool:
        with self._cond:
            job = self._inflight.get(key)
            if job is None or job.cancelled or job.future.done():
                return False
            job.cancelled = True
            self._inflight.pop(key, None)
            self._stats["cancelled"] += 1
            job.future.cancel()
            return True

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._heap and not self._stopped:
                    self._cond.wait(timeout=0.5)
                if self._stopped and not self._heap:
                    return
                _, _, job = heapq.heappop(self._heap)
                if job.cancelled:
                    continue
                if job.deadline is not None and self._clock() > job.deadline:
                    self._inflight.pop(job.key, None)
                    self._stats["expired"] += 1
                    job.future.set_exception(TimeoutError("deadline_exceeded"))
                    continue
                self._active += 1
            try:
                if not self._pace(job.deadline):
                    raise TimeoutError("pace_aborted_or_deadline")
                if job.cancelled:
                    continue
                if job.deadline is not None and self._clock() > job.deadline:
                    raise TimeoutError("deadline_exceeded_after_pace")
                result = job.fn()
                if not job.future.done():
                    job.future.set_result(result)
                with self._cond:
                    self._stats["executed"] += 1
                    by_layer = self._stats["by_layer"]
                    by_layer[job.layer] = by_layer.get(job.layer, 0) + 1
            except TimeoutError as e:
                with self._cond:
                    self._stats["expired"] += 1
                if not job.future.done():
                    job.future.set_exception(e)
            except Exception as e:  # noqa: BLE001
                with self._cond:
                    self._stats["errors"] += 1
                if not job.future.done():
                    job.future.set_exception(e)
            finally:
                with self._cond:
                    self._active -= 1
                    if self._inflight.get(job.key) is job:
                        self._inflight.pop(job.key, None)

    def status(self) -> dict[str, Any]:
        with self._cond:
            return {
                "active_workers": self._active,
                "worker_limit": self.max_workers,
                "queued": len(self._heap),
                "inflight": len(self._inflight),
                "submitted": self._stats["submitted"],
                "deduplicated": self._stats["deduplicated"],
                "executed": self._stats["executed"],
                "cancelled": self._stats["cancelled"],
                "expired": self._stats["expired"],
                "errors": self._stats["errors"],
                "by_layer": dict(self._stats["by_layer"]),
            }


@dataclass(frozen=True)
class MarketObservation:
    """Obal pre out-of-order zlúčenie parciálnych a autoritatívnych vrstiev (zovšeobecnenie Fortuna 7187405)."""

    market: Market
    request_started_at: float
    authoritative: bool


def merge_partial_and_authoritative(
    existing: Mapping[str, MarketObservation],
    incoming: Mapping[str, Market],
    *,
    request_started_at: float,
    authoritative: bool,
    last_authoritative_started_at: float = 0.0,
) -> tuple[dict[str, MarketObservation], float]:
    """Zlúči prichádzajúce trhy pri zachovaní ochrany pred prebehnutím (out-of-order) a aditivity.

    Pravidlá (zovšeobecnenie opravy Fortuna `7187405` pre Fortunu aj dvojvrstvový Tipos):
      1. `authoritative=False` (čiastočný prehľad / rýchla vrstva `GameIds`): striktne aditívne.
         Aktualizuje IBA vrátené trhy, ak `request_started_at >= prev.request_started_at`.
         Nevrátené trhy ostávajú s pôvodným `confirmed_at` bez predlžovania.
      2. `authoritative=True` (úplný detail / plná ponuka): ak je starší než `last_authoritative_started_at`,
         celá odpoveď sa zahodí (neskorý detail neprepíše novší detail). Inak nahradí množinu trhov,
         ale zachová IBA tie čiastočné trhy, ktorých `request_started_at > request_started_at` tohto detailu.
    """
    if isinstance(request_started_at, bool) or not isinstance(request_started_at, (int, float)):
        return dict(existing), last_authoritative_started_at
    try:
        if not math.isfinite(request_started_at):
            return dict(existing), last_authoritative_started_at
    except OverflowError:
        return dict(existing), last_authoritative_started_at
    if not authoritative:
        merged = dict(existing)
        for mid, market in incoming.items():
            prev = merged.get(mid)
            if prev is None or request_started_at >= prev.request_started_at:
                merged[mid] = MarketObservation(market=market, request_started_at=request_started_at,
                                                authoritative=False)
        return merged, last_authoritative_started_at

    if request_started_at < last_authoritative_started_at:
        return dict(existing), last_authoritative_started_at

    merged = {
        mid: MarketObservation(market=market, request_started_at=request_started_at, authoritative=True)
        for mid, market in incoming.items()
    }
    for mid, prev in existing.items():
        if not prev.authoritative and prev.request_started_at > request_started_at:
            merged[mid] = prev
    return merged, request_started_at
