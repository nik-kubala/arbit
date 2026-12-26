"""Privátna numerická telemetria pre agent monitoring (reader-memory.json).

Lightweight in-process counters written at most once per 60 s from long-running
Inspector and Scanner, off hot paths. Best-effort, non-blocking, bounded.
Audience: Agent / AI telemetry only (backend file, never UI).

Contract (reader-memory.json, mode 0600):
    {"version":1,"pid":int,"at":unix_seconds,
     "fixtures":int|null,"markets":int|null,"selections":int|null,
     "vector_pairs":int|null,"vector_fixtures":int|null,
     "allocated_blocks":int|null,
     "arena_count":int|null,"arena_used_bytes":int|null,
     "arena_bytes":int|null,"arena_at":unix_seconds|null}

Inventory counters are nullable when unknown (store unreadable / not present).
Vector pairs/fixtures measure resident reader bases: Inspector samples
``hub.endpoints[*].vectors``, Scanner samples ``RemoteAdapter._vectors`` from
``runtime._RUNNERS``. Each cache value is ``(url, epoch, seq, token, basis)``
(see ``wire.read_changes``); ``len(value[4])`` counts fixtures retained in the
reader basis. Cache dictionaries are shallow-copied (single ``list(d.items())``)
and processed outside any lock – no deep copies, minimum lock time, best effort.
Arena statistics have no safe public CPython API, so they stay null;
``sys.getallocatedblocks()`` is reported as the distinct ``allocated_blocks``
counter. No stderr redirects, forks, tracing, GC triggers, process memory
walking or private ABI calls.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time

VERSION = 1
WRITE_INTERVAL_SEC = 60.0
DEFAULT_PATH = "reader-memory.json"
CANONICAL_STATE_ROOT = "/var/lib/surebet-server"


def default_output_path(role: str, state_root: str = CANONICAL_STATE_ROOT) -> str:
    """Kanonická cesta pre reader-memory.json: <state_root>/<role>/reader-memory.json.

    Role je 'scanner' alebo 'inspector'. V produkcii je state_root
    /var/lib/surebet-server (zdieľaný s monitorom cez --disk-path).
    V dev/test režime možno state_root prepísať env SUREBET_STATE_ROOT.
    Nikdy nevracia cestu v source checkout – ak canonical root neexistuje
    a nie je zapísateľný, vráti cestu v dočasnom adresári."""
    import tempfile
    root = os.environ.get("SUREBET_STATE_ROOT", state_root)
    path = os.path.join(root, role, "reader-memory.json")
    parent = os.path.dirname(path)
    try:
        os.makedirs(parent, exist_ok=True)
        if os.access(parent, os.W_OK):
            return path
    except OSError:
        pass
    # Fallback: dočasný adresár (nie source checkout!)
    fallback = os.path.join(tempfile.gettempdir(), "surebet-reader-memory",
                            role, "reader-memory.json")
    try:
        os.makedirs(os.path.dirname(fallback), exist_ok=True)
    except OSError:
        pass
    return fallback


def count_store(store) -> dict:
    """Spočíta fixtures/markets/selections z OddsStore.

    Pod read zámkom sa len skopírujú referencie na fixture objekty (O(fixtures)
    pointer kopie); samotné počítanie trhov a selections beží mimo zámku, keďže
    Fixture/Market/Selection sú frozen dataclasses – obsah sa nemôže zmeniť.
    Pri akejkoľvek chybe vráti null countery.
    """
    empty = {"fixtures": None, "markets": None, "selections": None}
    try:
        with store.read_lock():
            fixtures = [entry.fixture
                        for src in store._sources.values()
                        for entry in src.entries.values()]
        markets = selections = 0
        for fx in fixtures:
            mkts = fx.markets
            markets += len(mkts)
            for m in mkts:
                selections += len(m.selections)
        return {"fixtures": len(fixtures), "markets": markets, "selections": selections}
    except Exception:
        return empty


def count_reader_vectors(caches) -> dict:
    """Spočíta vector pairs a vector fixtures z reader-side cache slovníkov.

    ``caches`` = iterácia slovníkov ``(bookmaker, source) -> (url, epoch, seq, token, basis)``
    (``Endpoint.vectors`` v Inspectore, ``RemoteAdapter._vectors`` v Scanner).
    Každý slovník sa plytko skopíruje jediným ``list(d.items())`` a spracuje mimo
    zámku. ``vector_pairs`` = počet entries; ``vector_fixtures`` = súčet
    ``len(basis)`` (index 4). Pri chybe alebo nedostupnosti vráti null.
    """
    try:
        pairs = fixtures = 0
        any_cache = False
        for cache in caches:
            if cache is None:
                continue
            any_cache = True
            for _key, val in list(cache.items()):
                pairs += 1
                if isinstance(val, tuple) and len(val) > 4 and isinstance(val[4], dict):
                    fixtures += len(val[4])
        if not any_cache:
            return {"vector_pairs": None, "vector_fixtures": None}
        return {"vector_pairs": pairs, "vector_fixtures": fixtures}
    except Exception:
        return {"vector_pairs": None, "vector_fixtures": None}


def allocated_blocks() -> int | None:
    """sys.getallocatedblocks() ako samostatný counter; None ak API nie je dostupné."""
    fn = getattr(sys, "getallocatedblocks", None)
    if fn is None:
        return None
    try:
        return int(fn())
    except Exception:
        return None


def build_snapshot(stores, *, vector_caches=None,
                   now: float | None = None, pid: int | None = None) -> dict:
    """Zostaví snapshot podľa kontraktu.

    ``stores`` = iterácia OddsStore inštancií; ``vector_caches`` = iterácia
    reader-side vector cache slovníkov (alebo None = neznáme/nedostupné).
    Inventory counters sú null, keď žiadny store nie je čitateľný. Vector
    counters sú null, keď ``vector_caches`` je None alebo všetky cache sú None.
    Arena polia sú vždy null – CPython nemá bezpečné verejné API.
    """
    now = time.time() if now is None else now
    pid = os.getpid() if pid is None else pid

    fixtures = markets = selections = 0
    any_known = False
    for store in stores:
        if store is None:
            continue
        c = count_store(store)
        if c["fixtures"] is not None:
            any_known = True
            fixtures += c["fixtures"]
            markets += c["markets"]
            selections += c["selections"]

    if vector_caches is not None:
        v = count_reader_vectors(vector_caches)
        vector_pairs, vector_fixtures = v["vector_pairs"], v["vector_fixtures"]
    else:
        vector_pairs = vector_fixtures = None

    return {
        "version": VERSION,
        "pid": pid,
        "at": now,
        "fixtures": fixtures if any_known else None,
        "markets": markets if any_known else None,
        "selections": selections if any_known else None,
        "vector_pairs": vector_pairs,
        "vector_fixtures": vector_fixtures,
        "allocated_blocks": allocated_blocks(),
        "arena_count": None,
        "arena_used_bytes": None,
        "arena_bytes": None,
        "arena_at": None,
    }


def write_snapshot(path, data: dict) -> bool:
    """Atomický zápis mode 0600 bez nasledovania symlinkov. Best-effort.

    Dočasný súbor vytvára ``tempfile.mkstemp`` (unikátne meno, O_EXCL – útočník
    ho nemôže vopred obsadiť symlinkom); mode 0600 sa nastaví ``os.fchmod`` na
    otvorenom deskriptore ešte pred zápisom. ``os.replace`` atomicky nahradí
    directory entry – symlink v cieli sa nahradí regulárnym súborom, nenásleduje
    sa, a po replace sa už nič nechmoduje (žiadny symlink race). Uprace sa len
    vlastný dočasný súbor.
    """
    path = str(path)
    directory = os.path.dirname(path) or "."
    fd = None
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(prefix=".reader-memory.", dir=directory)
        os.fchmod(fd, 0o600)
        payload = json.dumps(data, separators=(",", ":"), allow_nan=False).encode("utf-8")
        while payload:
            written = os.write(fd, payload)
            payload = payload[written:]
        os.close(fd)
        fd = None
        os.replace(tmp, path)
        tmp = None
        return True
    except (OSError, ValueError, TypeError):
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return False


class Reporter:
    """Periodický writer telemetrie na pozadí (daemon vlákno, len pre dlho
    bežiace procesy v operačnom kontexte). Best-effort: chyby sa prehĺtajú."""

    def __init__(self, stores_fn, *, vector_caches_fn=None,
                 path: str = DEFAULT_PATH, write_interval: float = WRITE_INTERVAL_SEC,
                 clock=time.time):
        self._stores_fn = stores_fn
        self._vector_caches_fn = vector_caches_fn
        self._path = path
        self._write_interval = write_interval
        self._clock = clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._last_write = 0.0

    def _snapshot(self) -> dict:
        stores = self._stores_fn()
        caches = self._vector_caches_fn() if self._vector_caches_fn is not None else None
        return build_snapshot(stores, vector_caches=caches, now=self._clock())

    def maybe_write(self, *, force: bool = False) -> bool:
        """Zapíše snapshot, ak ubehol interval (alebo force=True). Nikdy nehodí."""
        try:
            now = self._clock()
            with self._lock:
                if not force and now - self._last_write < self._write_interval:
                    return False
                self._last_write = now
            return write_snapshot(self._path, self._snapshot())
        except Exception:
            return False

    def _run(self) -> None:
        while not self._stop.wait(self._write_interval):
            self.maybe_write()

    def start(self) -> None:
        with self._lock:
            if self._thread is not None:
                return
            self._thread = threading.Thread(target=self._run, daemon=True, name="reader-memory")
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        with self._lock:
            t, self._thread = self._thread, None
        if t is not None:
            t.join(timeout=timeout)


# ---------------------------------------------------------------------------
# Production hook selectors – zdieľané medzi hookmi a testami


def scanner_vector_caches():
    """Scanner: reader-side vector cache každého RemoteAdaptera v runtime._RUNNERS.

    Zoznam runnerov sa skopíruje pod runtime._LOCK (bez štartovania adaptérv);
    samotné _vectors slovníky sa plytko kopírujú v count_reader_vectors.
    """
    from . import runtime
    from .wire import RemoteAdapter
    with runtime._LOCK:
        runners = list(runtime._RUNNERS.values())
    return [r.adapter._vectors for r in runners
            if isinstance(r.adapter, RemoteAdapter)]


def inspector_vector_caches(hub):
    """Inspector: reader-side vector cache každého endpointu v hub.endpoints."""
    return [ep.vectors for ep in hub.endpoints]
