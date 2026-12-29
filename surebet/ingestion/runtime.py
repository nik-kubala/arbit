"""Beh adaptérov v procese scannera: Runner (adaptér -> store) a IngestProvider (store -> fetch()).

Scanner sa nemení: IngestProvider je obyčajný provider s `fetch() -> list[Event]`. Prematch aj live
provider jednej stávkovky zdieľajú jeden Runner (jeden adaptér, jeden store); `fetch()` nikdy nečaká na
sieť – len prenesie pripravené dávky a exportuje aktuálny stav.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import replace
from pathlib import Path

from ..bookmaker_config import load_bookmaker_config
from .. import providers as _providers   # legacy UNMAPPED počítadlá do ingest_status.json (WP3.4/K6)
from . import am01, bridge, coverage, locks, registry
from .adapter import Adapter, BaseHttpAdapter
from .refresh import (
    CollectionEvidence,
    NativeBinding,
    NativeReceipt,
    RefreshCoordinator,
    RefreshRequest,
    RefreshResult,
    SourceRead,
    STATUS_ERROR,
    STATUS_NOT_FOUND,
    STATUS_REFRESHED,
    STATUS_SOURCE_UNAVAILABLE,
    STATUS_UNSUPPORTED,
    call_adapter_refresh,
    event_identity,
    extract_market_confirmations,
    fixture_satisfies_fresh_enough,
    native_request_error,
    native_status,
    reconcile_remote,
    refresh_mode,
    remote_target,
    unproven,
)
from .store import APPLIED, OddsStore

log = logging.getLogger("surebet.ingestion")
STATUS_FILE = Path("ingest_status.json")    # stav zberu, pokrytie a dôvody vyradenia – číta panel a `status`
STATUS_EVERY_SEC = 30.0
# Koľko smie sken počkať na kolo zberu vzdialeného adaptéra, kým exportuje. Zdravé kolo (aj veľká snímka)
# dobehne a sken má čerstvé dáta ako predtým; visiaci prúd zdrží LIVE sken najviac o LIVE_SETTLE_SEC.
# PREMATCH čaká dlhšie: inak by exportoval dáta z kola pred INTERVAL_SEC, ktorých lehota (HEALTH_TTL 30 s)
# už vypršala, a stávkovka by v skene chýbala celá.
LIVE_SETTLE_SEC = 1.0
PREMATCH_SETTLE_SEC = 20.0

STORE = OddsStore(identity_index=True)
_RUNNERS: dict[str, "Runner"] = {}
_LOCK = threading.Lock()


class Runner:
    def __init__(self, adapter: Adapter, store: OddsStore):
        self.adapter, self.store = adapter, store
        try:
            key = adapter.info.key
            self._log_key = key if type(key) is str and key in registry.infos() else "neznámy"
        except Exception:  # noqa: BLE001 – neúplné metadáta nesmú zastaviť zber
            self._log_key = "neznámy"
        self.errors = 0
        self.reports: dict[bool, bridge.Report] = {}
        self._reports_lock = threading.Lock()
        self._lock = threading.Lock()
        self._started = False
        self._start_failed = False
        self._start_done = threading.Event()
        self._worker: threading.Thread | None = None   # prebiehajúci zber na pozadí (vzdialený adaptér)
        self._worker_lock = threading.Lock()
        self._refresh_coord = RefreshCoordinator(clock=store.now)
        self._collection = {}

    def _record_collection(self, batch, applied):
        """Only delivered fixture or selection rows can bind an ordinary paid response."""
        if not applied or not batch.health.usable or batch.kind == "snapshot":
            self._collection.clear()
        if not applied or not batch.health.usable:
            return
        whole = {fx.id for fx in batch.fixtures}
        changed = whole.union(batch.removed)
        for rows in (batch.confirmed, batch.market_confirmed, batch.selection_confirmed):
            changed.update(row[0] for row in rows)
        for fid in changed:
            self._collection.pop(fid, None)
        observations = getattr(batch, "observations", ())
        if not observations:
            return
        read = SourceRead(batch.bookmaker, batch.source, (batch.epoch, batch.seq))
        if self.store.cursor(batch.bookmaker, batch.source) != read.cursor:
            return
        delivered = {(fid, mid, sid, at) for fid, mid, sid, _, _, at in batch.selection_confirmed}
        for observation in observations:
            fid, receipt = observation.fixture_id, observation.receipt
            if fid not in whole:
                cells = tuple(row for row in receipt.cells if (fid, row[0], row[1], receipt.at) in delivered)
                if not cells:
                    continue
                receipt = replace(receipt, cells=cells)
            point = self.store.fixture(batch.bookmaker, batch.source, fid, self.store.now())
            if point and len(self._collection) < 20000:
                self._collection[fid] = CollectionEvidence(observation, read, receipt), point[2]

    def collection_evidence(self, req):
        """Local evidence only; does not issue a cooperative ACK or dispatch a detail."""
        if (req.requires_new_source_confirmation or not req.selection_ids or len(req.market_ids) != 1
                or req.bookmaker != self.adapter.info.bookmaker or native_request_error(req)):
            return None
        with self._lock, self.store.read_lock():
            saved = self._collection.get(req.fixture_id)
            if not saved:
                return None
            evidence, continuity = saved
            if not evidence.observation.intact("collect"):
                return None
            fx, current = remote_target(self.store, "prematch", req)
            now = self.store.now()
            if (not current or current[1] != continuity or not fixture_satisfies_fresh_enough(fx, req, now)
                    or _adapter_access_state(self.adapter) is not None):
                return None
            cells = tuple(sorted(row for row in evidence.receipt.cells
                                 if row[0] == req.market_ids[0] and row[1] in req.selection_ids))
            receipt = replace(evidence.receipt, cells=cells)
            if (receipt.targets(req) and native_status(req, fx, now, receipt=receipt,
                                                       cutoff=evidence.observation.paid.started_at) == STATUS_REFRESHED):
                return replace(evidence, receipt=receipt)
            return None

    def pump(self, *, read_source: str | None = None) -> SourceRead | None:
        """Prenesie pripravené dávky do store; pri strate kontinuity vyžiada od adaptéra snapshot
        a hneď ho raz prevezme. Pre vzdialený C4 vráti kurzor iba po úplnom čítaní bez resyncu."""
        with self._lock:
            if self._start_failed:
                return
            if not self._started:
                try:
                    self.adapter.start()
                except (Exception, SystemExit) as exc:
                    # A partially started collector can own threads. Stop once, never auto-retry.
                    self.errors += 1
                    self._start_failed = True
                    log.error("%s: start failed (%s)", self._log_key, _providers.error_category(exc))
                    try:
                        self.adapter.stop()
                    except (Exception, SystemExit) as cleanup:
                        log.error("%s: stop failed (%s)", self._log_key, _providers.error_category(cleanup))
                    # The scan may already have returned. Publish this transition once, even
                    # inside the status throttle window and without a first export.
                    with _LOCK:
                        registered = _RUNNERS.get(self.adapter.info.key) is self
                    try:
                        if registered:
                            write_status(time.time(), force=True)
                    finally:
                        self._start_done.set()
                    return
                self._started = True
                self._start_done.set()
            for _ in range(2):
                read = None
                again = False
                received = False
                try:
                    stream = getattr(self.adapter, "stream", None)
                    for b in (stream() if stream else self.adapter.collect()):
                        info = self.adapter.info
                        if b.bookmaker != info.bookmaker:
                            raise ValueError("batch identity mismatch")
                        if not (info.live and info.prematch) and any(
                                not (info.live if fx.live else info.prematch) for fx in b.fixtures):
                            raise ValueError("undeclared fixture mode")
                        res = self.store.apply(b)   # vzdialený adaptér dávky vydáva priebežne, ako prúdy dorazia
                        if b.source == "prematch" and (self._collection or hasattr(b, "observations")):
                            received = True
                            self._record_collection(b, res.status == APPLIED)
                        if read_source == b.source:
                            if read is None and res.status == APPLIED and b.health.usable:
                                read = SourceRead(b.bookmaker, b.source, (b.epoch, b.seq))
                            else:
                                # A resync or producer change cannot repair this invocation's continuity.
                                read_source = None
                                read = None
                        if am01.active(b.bookmaker, b.source):
                            am01.emit('apply', b.epoch, b.seq, b.at, end=time.time(), accepted=res.status == APPLIED,
                                      status=res.status, usable=b.health.usable, state=am01.state(b.health.state))
                        if res.resync:
                            log.warning("%s/%s: %s (%s) – žiadam snapshot", b.bookmaker, b.source, res.status,
                                        res.detail)
                            self.adapter.resync(b.source)
                            again = True
                    if not again:
                        if not received:
                            self._collection.clear()
                        # RemoteAdapter finalizes catalogue/transport errors only at stream exhaustion.
                        if read is not None and not self.adapter.status().get("error"):
                            return read
                        return None
                    read_source = None  # still resync the store, but never combine two partial reads
                except (Exception, SystemExit) as exc:
                    self._collection.clear()
                    self.errors += 1    # zdroj nedostane dávku a po health.ttl ho store sám označí za stale
                    log.error("%s: collect() zlyhal (%s)", self._log_key, _providers.error_category(exc))
                    return

    def pump_background(self) -> None:
        """Zber, ktorý blokuje na sieti (vzdialený export má timeout až 60 s na prúd), nesmie zdržať
        sken: spustí sa raz na pozadí a `fetch()` hneď exportuje, čo je v store. Zdravé prúdy sa
        aplikujú priebežne, visiaci len zdrží svoje dáta (tie po `ttl` stárnu)."""
        with self._worker_lock:
            if self._worker is not None:
                return                  # predošlý zber ešte beží – žiadna druhá požiadavka
            self._worker = threading.Thread(target=self._pump_worker, daemon=True,
                                            name=f"pump-{self.adapter.info.key}")
            self._worker.start()

    def _pump_worker(self) -> None:
        try:
            self.pump()
        except Exception as exc:               # sem sa pump() nedostane, ale vlákno nesmie umrieť ticho
            self.errors += 1
            log.error("%s: zber na pozadí zlyhal (%s)", self._log_key, _providers.error_category(exc))
        finally:
            with self._worker_lock:
                self._worker = None

    def kick(self, wait: float = LIVE_SETTLE_SEC) -> None:
        """Zber pre `fetch()`: vzdialený adaptér (má `stream`) beží mimo vlákna skenu, aby visiaci
        prúd nezdržal sken. Kolo, ktoré dobehne do `wait`, ešte stihne tento sken; pomalšie dobehne na
        pozadí a sken exportuje, čo je v store (staré kurzy vypršia podľa `expires`)."""
        if not getattr(self.adapter, "stream", None):
            self.pump()
            return
        self.pump_background()
        worker = self._worker
        if worker is not None:
            worker.join(wait)

    def stop(self) -> None:
        with self._lock:
            if self._started:
                self.adapter.stop()
                self._started = False
                self._start_done.clear()

    def refreshed(self, fixture_id: str, live: bool = False):
        """Overenie pred upozornením: (úspech, čerstvý Event alebo None, ak zápas už nič neponúka).
        Čas sa berie až PO obnove – tá trvá a čerstvé potvrdenie by voči staršiemu času vyzeralo ako z budúcnosti."""
        if self._start_failed or not self.adapter.refresh(fixture_id):
            return False, None
        self.pump()
        return True, bridge.one(self.store, self.adapter.info.bookmaker, fixture_id, live, self.store.now())

    def refresh(self, req: RefreshRequest, *, ticket=None) -> RefreshResult:
        """C4 cielená revalidácia cez lokálny alebo vzdialený adaptér bez zdvojeného dotazu."""
        info = getattr(self.adapter, "info", None)
        if getattr(info, "bookmaker", None) != req.bookmaker:
            return unproven(req, "bookmaker_mismatch")
        if self._start_failed:
            return RefreshResult(req.request_id, req.candidate_id, req.bookmaker, req.fixture_id,
                                 STATUS_SOURCE_UNAVAILABLE, source_state="DISABLED", error="start_failed")
        remote_fn = getattr(self.adapter, "refresh_request", None)
        if ticket is not None and (callable(remote_fn) or refresh_mode(req.bookmaker, info) != "native"
                                   or not req.requires_new_source_confirmation):
            return unproven(req, "unsupported_native_ticket")
        if callable(remote_fn):
            mode = refresh_mode(req.bookmaker, info)
            if mode is None:
                return unproven(req, "collector_mismatch")
            started = self.store.now()
            native = mode == "native"
            if native:
                fx, before = remote_target(self.store, "prematch", req)
                if error := native_request_error(req, fx):
                    return unproven(req, error)
                if fx is None:
                    return unproven(req, "source_mismatch")
            res = remote_fn(req)
            if native:
                return reconcile_remote(self.store, "prematch", req, res, started,
                                        lambda: self.pump(read_source="prematch"), before=before)
            # not_found = autoritatívne potvrdená neprítomnosť (chýbajúci trh/výber/zápas v čerstvom capture):
            # vzdialená delta už môže obsahovať odstránenie, takže ju treba prebrať do store rovnako ako pri ok.
            # Nejde o chybu ani neúplnosť – tie vracajú error/cooldown/source_unavailable a pump sa nespúšťa.
            if res.ok or res.status == STATUS_NOT_FOUND:
                self.pump()
            return res

        return _local_refresh(self, req, self._refresh_coord, allow_empty=True, ticket=ticket)

    def status(self, now: float) -> dict:
        info = self.adapter.info
        try:
            state = {"state": "start_failed"} if self._start_failed else self.adapter.status()
        except (Exception, SystemExit) as exc:
            log.error("%s: status failed (%s)", self._log_key, _providers.error_category(exc))
            state = {"state": "status_failed"}
        with self._reports_lock:
            reports_snap = list(self.reports.items())
        return {"bookmaker": info.bookmaker, "collect_errors": self.errors,
                "coverage": [coverage.measure(v, now) for v in self.store.sources(info.bookmaker, now)],
                "export": {"live" if live else "prematch": r.as_dict() for live, r in reports_snap},
                "adapter": state}


class IngestProvider:
    def __init__(self, runner: Runner, live: bool, ready_timeout: float = 0.0, clock=time.time,
                 sports: frozenset[str] | None = None):
        info = runner.adapter.info
        self.runner, self.live, self._clock, self.sports = runner, live, clock, sports
        self.name = f"{info.bookmaker} {'LIVE' if live else 'PREMATCH'}"
        self.group = f"ingest-{info.key}{'-live' if live else ''}"
        self._wait = ready_timeout

    def fetch(self) -> list:
        wait = LIVE_SETTLE_SEC if self.live else PREMATCH_SETTLE_SEC
        self.runner.kick(wait)
        deadline, self._wait = time.monotonic() + self._wait, 0.0
        if not self.runner._started:
            self.runner._start_done.wait(max(0.0, deadline - time.monotonic()))
        if self.runner._start_failed:
            return []
        while time.monotonic() < deadline and not self.runner.adapter.ready(self.live):
            time.sleep(0.5)             # jednorazový sken: počkaj na prvý úplný prechod zberu
            self.runner.kick(wait)
            if self.runner._start_failed:
                return []
        now = self._clock()
        events, report = bridge.export(self.runner.store, self.runner.adapter.info.bookmaker, self.live, now,
                                       self.sports)
        with self.runner._reports_lock:
            self.runner.reports[self.live] = report
        write_status(now)
        return events


def runner(key: str) -> Runner:
    from .. import config
    from .wire import RemoteAdapter
    central = load_bookmaker_config()
    remote = key in config.INGEST_REMOTE
    if not central.permits_adapter(key, remote=remote):
        raise SystemExit(f"{key}: disabled (bookmakers.json)")
    if remote:
        url = config.INGEST_REMOTE[key]
        if not isinstance(url, str) or not any(part.strip().rstrip("/") for part in url.split("|")):
            raise registry.AdapterUnavailable(f"{key}: empty INGEST_REMOTE")
    with _LOCK:
        if key in _RUNNERS and not isinstance(_RUNNERS[key].adapter, RemoteAdapter):
            if remote:
                raise registry.AdapterUnavailable(f"{key}: cached producer cannot serve INGEST_REMOTE")
            if config.INGEST_REQUIRE_REMOTE:
                raise SystemExit(f"INGEST_REQUIRE_REMOTE=1: {key}: producer disabled")
        if key not in _RUNNERS:
            if remote:
                adapter = registry.build_remote(key, url, config.INGEST_REMOTE_TOKEN)
            else:
                adapter = registry.build(key)
                # Čitateľ cudzieho exportu (balíky so zberom mimo procesu vracajú RemoteAdapter) nie je
                # producent; zámok drží len adaptér, ktorý zbiera priamo tu – na stroji smie byť jeden.
                if not isinstance(adapter, RemoteAdapter):
                    if config.INGEST_REQUIRE_REMOTE:
                        raise SystemExit(f"INGEST_REQUIRE_REMOTE=1: {key} nemá INGEST_REMOTE a zbieral by v "
                                         f"tomto procese – nastav INGEST_REMOTE={key}=http://... (služba producenta)")
                    # Režimy ber z postaveného adaptéra (konfigurácia), nie zo statického INFO: vypnutý LIVE
                    # (FORTUNA_LIVE=0, TIPOS_LIVE_SEC=0) nesmie držať zámok LIVE, ktorý patrí receiveru.
                    for mode, on in (("prematch", adapter.info.prematch), ("live", adapter.info.live)):
                        if on:
                            locks.hold(adapter.info.bookmaker, mode)
            _RUNNERS[key] = Runner(adapter, STORE)
        return _RUNNERS[key]


def available_runners(keys) -> list[Runner]:
    """Isolate bad packages only. Config, locking and remote-only guards still fail closed."""
    from .. import config
    out = []
    central = load_bookmaker_config()
    for key in keys:
        if not central.permits_adapter(key, remote=key in config.INGEST_REMOTE):
            continue
        try:
            out.append(runner(key))
        except registry.AdapterUnavailable as exc:
            log.error("%s", exc)
    return out


def providers(keys, live: bool, ready_timeout: float = 0.0, sports=None) -> list[IngestProvider]:
    """`sports`: športy, ktoré scanner v tomto režime počíta (napr. LIVE_SPORTS); None alebo prázdne = všetky."""
    out = []
    for r in available_runners(keys):
        if r.adapter.info.live if live else r.adapter.info.prematch:
            out.append(IngestProvider(r, live, ready_timeout, sports=frozenset(sports) if sports else None))
    return out


def find(bookmaker: str) -> Runner | None:
    """Runner adaptéra, ktorý dodáva túto identitu stávkovky (None = nie je z ingestion)."""
    with _LOCK:
        runners = list(_RUNNERS.values())
    return next((r for r in runners if r.adapter.info.bookmaker == bookmaker), None)


def boost_local(bookmaker: str, ids: list[str]) -> None:
    from .wire import RemoteAdapter

    with _LOCK:
        runners = list(_RUNNERS.values())
    for r in runners:
        if r.adapter.info.bookmaker == bookmaker and not isinstance(r.adapter, RemoteAdapter) and not r._start_failed:
            r.adapter.boost(ids)



_REFRESH_COORDINATOR = None


def _refresh_coordinator():
    global _REFRESH_COORDINATOR
    with _LOCK:
        if _REFRESH_COORDINATOR is None:
            from .refresh import RefreshCoordinator
            _REFRESH_COORDINATOR = RefreshCoordinator()
        return _REFRESH_COORDINATOR


_MISSING = object()


def _explicit_attr(obj, name: str, default=_MISSING):
    """Vráti reálne definovaný atribút inštancie/triedy bez spúšťania `__getattr__` (napr. na Mock)."""
    d = getattr(obj, "__dict__", None)
    if isinstance(d, dict) and name in d:
        return d[name]
    for cls in type(obj).__mro__:
        if name in cls.__dict__:
            try:
                return getattr(obj, name)
            except AttributeError:
                return default
    return default


def _state_from_status_dict(st: dict) -> tuple[str, bool] | None:
    if st.get("stopped") or st.get("access_stop"):
        return "ACCESS_STOP", False
    if st.get("blocked"):
        return "BLOCKED", False
    return None


def _adapter_access_state(adapter) -> tuple[str, bool] | None:
    """Rýchla fail-closed kontrola stop/access_stop/blocked bez ťažkého `adapter.status()` (review_evidence)."""
    for attr in ("refresh_health", "health_state"):
        fn = _explicit_attr(adapter, attr)
        if callable(fn):
            res = fn()
            if isinstance(res, tuple) and len(res) == 2 and isinstance(res[1], bool):
                return None if res[1] else (str(res[0]), False)
            if isinstance(res, dict):
                return _state_from_status_dict(res)
            if hasattr(res, "usable") and hasattr(res, "state"):
                if res.usable:
                    return None
                st_name = (res.state or "STALE").upper()
                return ("ACCESS_STOP" if st_name == "STOPPED" else st_name), False
            return None

    checked_native = False
    is_access_stopped = _explicit_attr(adapter, "_is_access_stopped")
    if callable(is_access_stopped):
        checked_native = True
        if is_access_stopped():
            return "ACCESS_STOP", False

    stop_ev = _explicit_attr(adapter, "_stop")
    if isinstance(stop_ev, threading.Event):
        checked_native = True
        if stop_ev.is_set():
            return "ACCESS_STOP", False

    done_ev = _explicit_attr(adapter, "done")
    if isinstance(done_ev, threading.Event):
        checked_native = True
        if done_ev.is_set():
            return "ACCESS_STOP", False

    blocked_attr = _explicit_attr(adapter, "_blocked")
    if blocked_attr is not _MISSING:
        checked_native = True
        if callable(blocked_attr):
            if blocked_attr():
                return "ACCESS_STOP", False
        elif blocked_attr:
            return "BLOCKED", False

    engine = _explicit_attr(adapter, "_engine")
    if engine is not _MISSING and engine is not None:
        checked_native = True
        http = _explicit_attr(engine, "http")
        if http is not _MISSING and http is not None:
            http_stopped = _explicit_attr(http, "_access_stopped")
            if callable(http_stopped) and http_stopped():
                return "ACCESS_STOP", False

    if checked_native:
        return None

    status_fn = _explicit_attr(adapter, "status")
    if callable(status_fn):
        st = status_fn()
        if isinstance(st, dict):
            return _state_from_status_dict(st)
    return None


def refresh_local(req):
    """Spracuje `POST /odds/v1/refresh` pre lokálne bežiaci adaptér (C4)."""
    from .wire import RemoteAdapter

    with _LOCK:
        runners = list(_RUNNERS.values())
    owners = [r for r in runners if getattr(getattr(r.adapter, "info", None), "bookmaker", None) == req.bookmaker
              and not isinstance(r.adapter, RemoteAdapter)]
    if len(owners) > 1:
        return unproven(req, "ambiguous_adapter")
    target = owners[0] if owners else None
    if target is None or getattr(target, "_start_failed", False) is True:
        return RefreshResult(
            request_id=req.request_id, candidate_id=req.candidate_id,
            bookmaker=req.bookmaker, fixture_id=req.fixture_id,
            status=STATUS_SOURCE_UNAVAILABLE, source_state="DISABLED", error="adapter_not_running",
        )

    return _local_refresh(target, req, _refresh_coordinator())


def _local_refresh(target, req, coordinator, *, allow_empty=False, ticket=None):
    adapter = target.adapter
    mode = refresh_mode(req.bookmaker, adapter.info)
    # registry.build accepts Adapter instances only. Legacy in-process
    # providers outside that interface retain their own refresh contract.
    if isinstance(adapter, Adapter) and (mode is None or (isinstance(adapter, BaseHttpAdapter) and mode != "native")):
        return unproven(req, "collector_mismatch")
    native = mode == "native"

    def _current():
        if isinstance(target.store, OddsStore):
            if native:
                return target.store.refresh_fixture(req.bookmaker, req.fixture_id)
            return target.store.find_fixture(req.bookmaker, req.fixture_id)
        now = time.time()
        for view in target.store.sources(req.bookmaker, now):
            if not view.usable:
                continue
            for fx in view.fixtures:
                if fx.id == req.fixture_id:
                    return fx
        return None

    def _source_state() -> tuple[str, bool]:
        blocked_state = _adapter_access_state(target.adapter)
        if blocked_state is not None:
            return blocked_state
        if isinstance(target.store, OddsStore):
            with target.store.read_lock():
                now = target.store.now()
                streams = [src for bk, src in target.store.catalogue() if bk == req.bookmaker]
                if not streams:
                    return ("HEALTHY", True) if allow_empty else ("NO_DATA", False)
                if native and any(src != "prematch" and target.store.entry_fixture(
                        req.bookmaker, src, req.fixture_id) is not None for src in streams):
                    return "AMBIGUOUS_SOURCE", False
                if len(streams) == 1:
                    health = target.store.source_health(req.bookmaker, now)
                    if health is None:
                        return "NO_DATA", False
                    usable, st_name = health
                    if usable:
                        return "HEALTHY", True
                    if st_name == "STOPPED":
                        return "ACCESS_STOP", False
                    if st_name == "BLOCKED":
                        return "BLOCKED", False
                    return "NO_DATA" if st_name == "NO_DATA" else "STALE", False
                views = target.store.sources(req.bookmaker, now, fixtures=False)
                if all(v.usable for v in views):
                    return "HEALTHY", True
                owning = [
                    v for v in views
                    if target.store.entry_fixture(req.bookmaker, v.source, req.fixture_id) is not None
                ]
                relevant = owning or views
        else:
            views = target.store.sources(req.bookmaker, time.time())
            owning = [v for v in views if any(fx.id == req.fixture_id for fx in v.fixtures)]
            relevant = owning or views
        if any(v.usable for v in relevant):
            return "HEALTHY", True
        states = {v.state for v in relevant}
        if "stopped" in states:
            return "ACCESS_STOP", False
        if "blocked" in states:
            return "BLOCKED", False
        return "STALE" if states - {"no_data"} else "NO_DATA", False

    def _perform(r_req):
        if native:
            return _native_refresh(target, r_req, _current, _source_state, ticket=ticket)
        res = call_adapter_refresh(target.adapter, r_req)
        if isinstance(res, RefreshResult):
            target.pump()
            return res.status, _current(), res.error
        if not res:
            if not callable(getattr(target.adapter, "refresh", None)):
                return STATUS_UNSUPPORTED, _current(), "refresh_not_supported"
            return STATUS_ERROR, _current(), "adapter_refresh_failed"
        target.pump()
        fx = _current()
        if fx is None:
            return STATUS_NOT_FOUND, None, "fixture_not_in_store_after_refresh"
        return STATUS_REFRESHED, fx, None

    return coordinator.execute(
        req, get_current=_current, get_source_state=_source_state, perform_refresh=_perform, native=native,
    )


def _native_refresh(target, req, current, source_state, *, ticket=None):
    """Only the invocation that accepted the detail can supply its receipt."""
    store = target.store
    started = store.now()
    before = current()
    before_identity = event_identity(before)
    receipt = None
    binding = None
    claims = None
    oversized = False

    def capture(fx, at, *, full_detail=True, retained=(), paid=None):
        nonlocal receipt, claims, oversized, binding
        if ticket is not None and receipt is not None:
            raise ValueError("ambiguous_native_receipt")
        receipt = NativeReceipt.capture(req, fx, at, full_detail=full_detail, retained=retained)
        store.await_receipt(req, receipt)
        if receipt is None or receipt.to_json() is None:
            oversized = True
            return
        # Structured adapters report the requested markets before selection filtering.
        claims = extract_market_confirmations(fx, market_ids=req.market_ids)
        if (ticket is not None and paid is not None and paid.start.ticket == ticket
                and paid.start.purpose == "verify" and paid.start.book == target.adapter.info.key
                and started <= paid.start.at <= paid.started_at <= paid.finished_at == at):
            binding = NativeBinding.capture(req, fx, receipt, paid)

    out = call_adapter_refresh(target.adapter, req, capture=capture, ticket=ticket)
    if oversized:
        target.pump()
        return unproven(req, "receipt_too_large")
    if isinstance(out, RefreshResult):
        if (out.bookmaker, out.fixture_id) != (req.bookmaker, req.fixture_id):
            return unproven(req, "adapter_identity_mismatch", receipt=receipt)
        if not out.ok and out.status != STATUS_NOT_FOUND:
            return RefreshResult(req.request_id, req.candidate_id, req.bookmaker, req.fixture_id, out.status,
                                 source_state=out.source_state, error=out.error, receipt=receipt,
                                 fixture_confirmed_at=before.confirmed_at if before else None)
    elif not out:
        return unproven(req, "adapter_refresh_failed", receipt=receipt)

    target.pump()
    state, available = source_state()
    if not available:
        return replace(unproven(req, "source_unavailable", receipt=receipt, source_state=state),
                       status=STATUS_SOURCE_UNAVAILABLE)
    with store.read_lock():
        fx = current()
        reads = tuple(SourceRead(req.bookmaker, "prematch", cursor)
                      for name in (store.cursor, store.export_cursor) if (cursor := name(req.bookmaker, "prematch")))
    if receipt is None:
        # A legacy producer can still withdraw a market via a complete replacement.
        # This is strictly negative evidence; never promote the remaining cache to an ACK.
        withdrawn = (before and fx and fx.complete and not fx.live and fx.confirmed_at > before.confirmed_at
                     and set(req.market_ids).intersection(m.id for m in before.markets)
                     .difference(m.id for m in fx.markets))
        if withdrawn or (isinstance(out, RefreshResult) and out.status == STATUS_NOT_FOUND and fx is None):
            return RefreshResult(req.request_id, req.candidate_id, req.bookmaker, req.fixture_id, STATUS_NOT_FOUND)
        store.await_receipt(req, None)
        return unproven(req, "missing_native_receipt")
    status = native_status(req, fx, store.now(), receipt=receipt, cutoff=started)
    if status == STATUS_ERROR or (before_identity is not None and before_identity != event_identity(fx)):
        return unproven(req, "native_receipt_not_applied", receipt=receipt)
    if isinstance(out, RefreshResult) and (
            out.source_state != "HEALTHY" or (out.status == STATUS_NOT_FOUND and status == STATUS_REFRESHED)
            or (out.fixture_confirmed_at is not None and out.fixture_confirmed_at != fx.confirmed_at)
            or (out.markets and (out.markets, out.matched_requested_markets, out.matched_requested_selections)
                != claims)):
        return unproven(req, "adapter_receipt_mismatch", receipt=receipt)
    markets, ok_m, ok_s = extract_market_confirmations(fx, market_ids=req.market_ids, selection_ids=req.selection_ids)
    if ticket is not None and status == STATUS_REFRESHED and (
            binding is None or store.now() - started >= req.deadline_ms / 1000):
        return unproven(req, "missing_paid_response", receipt=receipt)
    return RefreshResult(req.request_id, req.candidate_id, req.bookmaker, req.fixture_id, status,
                         source_state=state, receipt=receipt, fixture_confirmed_at=fx.confirmed_at,
                         binding=replace(binding, reads=reads) if binding and status == STATUS_REFRESHED else None,
                         markets=markets, matched_requested_markets=ok_m, matched_requested_selections=ok_s,
                         error="requested_markets_or_selections_missing" if status == STATUS_NOT_FOUND else None)

_last_status = [0.0]
_written: set[tuple[str, bool]] = set()      # (adaptér, LIVE) už zapísané v stavovom súbore
_STATUS_LOCK = threading.Lock()


def write_status(now: float, path: Path | None = None, force: bool = False) -> None:
    """Najviac raz za STATUS_EVERY_SEC; hneď však, keď pribudol export, ktorý v súbore ešte nie je
    (inak by jednorazový sken `--once` zapísal len prvý adaptér a ostatné by vyzerali, že nič neposlali)."""
    with _STATUS_LOCK:
        with _LOCK:
            runners = list(_RUNNERS.items())
        seen = set()
        for k, r in runners:
            with r._reports_lock:
                for live in list(r.reports):
                    seen.add((k, live))
        if not force and now - _last_status[0] < STATUS_EVERY_SEC and seen <= _written:
            return
        _last_status[0] = now
        _written.clear()
        _written.update(seen)
        path = path or STATUS_FILE
        data = {"updated": now,
                "legacy_unmapped": _providers.unmapped_status(),   # WP3.4/K6: významy, čo scanner neporovnáva
                "bookmakers": {k: r.status(now) for k, r in runners}}
        tmp = path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False, default=str), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as exc:
            log.error("Zápis stavu zberu zlyhal (%s)", _providers.error_category(exc))
