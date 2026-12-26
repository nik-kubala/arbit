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
Vector pairs/fixtures are counted by slot (reader, bookmaker, source), never
from market history. Arena statistics have no safe public CPython API, so they
stay null; sys.getallocatedblocks() is reported as the distinct
``allocated_blocks`` counter. No stderr redirects, forks, tracing, GC triggers,
process memory walking or private ABI calls.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time

VERSION = 1
WRITE_INTERVAL_SEC = 60.0        # hlavný snapshot najviac raz za 60 s
ARENA_INTERVAL_SEC = 300.0       # arena štatistiky najviac raz za 300 s (ak by bezpečné API existovalo)
DEFAULT_PATH = "reader-memory.json"

# ---------------------------------------------------------------------------
# Čítanie inventára (best-effort, null pri chybe)


def count_store(store) -> dict:
    """Spočíta fixtures/markets/selections z OddsStore pod jeho read zámkom.

    Len O(1) ``len()`` operácie nad existujúcimi tuplami – žiadne deep copies,
    zámok sa drží len po dobu spočítania. Pri akejkoľvek chybe vráti null countery.
    """
    empty = {"fixtures": None, "markets": None, "selections": None}
    try:
        fixtures = markets = selections = 0
        with store.read_lock():
            for src in store._sources.values():
                for entry in src.entries.values():
                    fixtures += 1
                    mkts = entry.fixture.markets
                    markets += len(mkts)
                    for m in mkts:
                        selections += len(m.selections)
        return {"fixtures": fixtures, "markets": markets, "selections": selections}
    except Exception:
        return empty


def count_vector_slots(slots, lock) -> dict:
    """Spočíta vector pairs (sloty) a vector fixtures (záznamy v bázach) pod zámkom slotov.

    Slot = (reader, bookmaker, source); hodnota = (epoch, seq, token, basis[, state]).
    Počíta sa podľa slotov, nie podľa market history. Pri chybe vráti null.
    """
    empty = {"vector_pairs": None, "vector_fixtures": None}
    try:
        with lock:
            pairs = len(slots)
            fixtures = 0
            for val in slots.values():
                if isinstance(val, tuple) and len(val) > 3 and isinstance(val[3], dict):
                    fixtures += len(val[3])
        return {"vector_pairs": pairs, "vector_fixtures": fixtures}
    except Exception:
        return empty


def allocated_blocks() -> int | None:
    """sys.getallocatedblocks() ako samostatný counter; None ak API nie je dostupné."""
    fn = getattr(sys, "getallocatedblocks", None)
    if fn is None:
        return None
    try:
        return int(fn())
    except Exception:
        return None


def arena_stats() -> dict:
    """CPython nemá bezpečné verejné API pre arena štatistiky (obmalloc arenas).

    Žiadne stderr redirecty, forky, tracing, GC triggre, walking process memory
    ani private ABI volania. Vždy null – preferujeme null pred nebezpečným API.
    """
    return {"arena_count": None, "arena_used_bytes": None, "arena_bytes": None, "arena_at": None}


# ---------------------------------------------------------------------------
# Snapshot a atomický zápis


def build_snapshot(stores, *, vector_slots=None, vector_lock=None,
                   now: float | None = None, pid: int | None = None,
                   arena: dict | None = None) -> dict:
    """Zostaví snapshot podľa kontraktu. ``stores`` = iterácia OddsStore inštancií.

    Inventory counters sú null, keď žiadny store nie je čitateľný; ak je aspoň
    jeden čitateľný, sčítavajú sa len známe hodnoty. Vector counters sú null,
    keď sloty nie sú dostupné (žiadny vector server).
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

    if vector_slots is not None and vector_lock is not None:
        v = count_vector_slots(vector_slots, vector_lock)
        vector_pairs, vector_fixtures = v["vector_pairs"], v["vector_fixtures"]
    else:
        vector_pairs = vector_fixtures = None

    arena = arena if arena is not None else arena_stats()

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
        "arena_count": arena.get("arena_count"),
        "arena_used_bytes": arena.get("arena_used_bytes"),
        "arena_bytes": arena.get("arena_bytes"),
        "arena_at": arena.get("arena_at"),
    }


def write_snapshot(path, data: dict) -> bool:
    """Atomický zápis mode 0600 bez nasledovania symlinkov. Best-effort, vracia True pri úspechu.

    Dočasný súbor sa otvára s O_CREAT|O_EXCL (a O_NOFOLLOW, ak je dostupný),
    aby útočník nemohol vopred vytvoriť symlink na temp ceste. ``os.replace``
    je atomická operácia nad directory entry – symlink v cieli sa nahradí
    regulárnym súborom, nenásleduje sa.
    """
    path = str(path)
    tmp = f"{path}.tmp.{os.getpid()}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = None
    try:
        fd = os.open(tmp, flags, 0o600)
        payload = json.dumps(data, separators=(",", ":"), allow_nan=False).encode("utf-8")
        while payload:
            written = os.write(fd, payload)
            payload = payload[written:]
        os.close(fd)
        fd = None
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return True
    except (OSError, ValueError, TypeError):
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


# ---------------------------------------------------------------------------
# Periodický reporter (daemon vlákno, len pre dlho bežiace procesy)


class Reporter:
    """Periodický writer telemetrie na pozadí. Spúšťa sa len v operačnom kontexte
    (nie pre --once/--demo/testy). Best-effort: chyby sa prehĺtajú, nikdy nehodí.
    """

    def __init__(self, stores_fn, *, vector_slots_fn=None, vector_lock=None,
                 path: str = DEFAULT_PATH, write_interval: float = WRITE_INTERVAL_SEC,
                 arena_interval: float = ARENA_INTERVAL_SEC, clock=time.time):
        self._stores_fn = stores_fn
        self._vector_slots_fn = vector_slots_fn
        self._vector_lock = vector_lock
        self._path = path
        self._write_interval = write_interval
        self._arena_interval = arena_interval
        self._clock = clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._last_write = 0.0
        self._last_arena = 0.0
        self._arena_cache: dict | None = None

    def _snapshot(self) -> dict:
        now = self._clock()
        stores = self._stores_fn()
        vs = self._vector_slots_fn() if self._vector_slots_fn is not None else None
        with self._lock:
            if self._arena_cache is None or now - self._last_arena >= self._arena_interval:
                self._last_arena = now
                self._arena_cache = arena_stats()
            arena = dict(self._arena_cache)
        return build_snapshot(stores, vector_slots=vs, vector_lock=self._vector_lock,
                              now=now, arena=arena)

    def maybe_write(self, *, force: bool = False) -> bool:
        """Zapíše snapshot, ak ubehol interval (alebo force=True). Nikdy nehodí výnimku."""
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
