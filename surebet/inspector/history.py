"""Trvalá história kanála zmien jednej stávkovky: SQLite súbor na stávkovku (WAL, dávkový zápis vláknom).

Prečo súbor na stávkovku: retencia, veľkosť, zápis aj čítanie sú nezávislé – záplava zmien jednej stávkovky
nikdy nezmaže ani nespomalí históriu inej. Záznam je hotový JSON (serializuje sa raz, rovnaký reťazec ide do
SSE aj do databázy); stĺpce vedľa neho slúžia len na filtrovanie a stránkovanie.

Retencia: najstaršie záznamy sa mažú podľa veku (`retain_days`) a veľkosti súboru (`retain_mb`), vždy len
od začiatku – seq ostáva súvislé, takže „chýbajúce“ záznamy znamenajú len zmazanie retenciou, nikdy dieru.
História sú pozorovania z minulosti; aktuálne kurzy z nej nikdy nevznikajú (tie drží OddsStore).
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
import uuid

log = logging.getLogger("surebet.inspector")
RETAIN_DAYS = 30.0
RETAIN_MB = 2048.0
FLUSH_SEC = 0.25
PRUNE_SEC = 60.0
PENDING_MAX = 200_000           # nezapísané záznamy; nad touto hranicou príjem tejto stávkovky počká na zápis
DELETE_CHUNK = 50_000

Row = tuple                     # (q, t, k, s, f, sp, l, j)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS entries (
    q INTEGER PRIMARY KEY, t REAL NOT NULL, k TEXT NOT NULL, s TEXT, f TEXT, sp TEXT, l INTEGER, j TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS entries_f ON entries (f, q);
CREATE INDEX IF NOT EXISTS entries_k ON entries (k, q);
CREATE INDEX IF NOT EXISTS entries_sp ON entries (sp, q);
"""


def _connect(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA journal_size_limit=67108864")
    return con


class History:
    def __init__(self, path: str, retain_days: float = RETAIN_DAYS, retain_mb: float = RETAIN_MB, clock=time.time,
                 pending_max: int = PENDING_MAX):
        self.path, self.retain_days, self.retain_mb = path, retain_days, retain_mb
        self._clock, self.pending_max = clock, pending_max
        self._w = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
        self._w.execute("PRAGMA auto_vacuum=INCREMENTAL")       # platí len pre nový súbor (pred tabuľkami)
        self._w.close()
        self._w, self._r = _connect(path), _connect(path)
        self._w.executescript(_SCHEMA)
        row = self._w.execute("SELECT v FROM meta WHERE k='epoch'").fetchone()
        if row is None:
            row = (uuid.uuid4().hex[:12],)
            self._w.execute("INSERT INTO meta VALUES ('epoch', ?)", row)
        self.epoch: str = row[0]                # stabilná identita kanála (prežije reštart inšpektora)
        self.last_q: int = self._w.execute("SELECT coalesce(max(q), 0) FROM entries").fetchone()[0]
        self.restored = self.last_q             # posledné seq z predošlého behu (0 = nová história)
        self._wl, self._rl = threading.Lock(), threading.Lock()
        self._cond = threading.Condition()
        self._pending: list[Row] = []
        self._flushing: list[Row] = []
        self.written = 0
        self.deleted = 0
        self.flush_sec = 0.0                    # súčet času zápisov (priemer = flush_sec / flushes)
        self.flushes = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------------ zápis

    def add(self, row: Row) -> None:
        with self._cond:
            self._pending.append(row)
            self.last_q = row[0]

    def room(self, timeout: float = 30.0) -> bool:
        """Spätný tlak: počká, kým zapisovač nestiahne frontu pod limit (blokuje len príjem tejto stávkovky)."""
        with self._cond:
            return self._cond.wait_for(lambda: len(self._pending) < self.pending_max, timeout)

    def flush(self) -> int:
        with self._wl:
            with self._cond:
                rows, self._pending = self._pending, []
                self._flushing = rows
            if rows:
                started = time.perf_counter()
                self._w.execute("BEGIN")
                self._w.executemany("INSERT OR IGNORE INTO entries VALUES (?,?,?,?,?,?,?,?)", rows)
                self._w.execute("COMMIT")
                self.flush_sec += time.perf_counter() - started
                self.flushes += 1
                self.written += len(rows)
            with self._cond:
                self._flushing = []
                self._cond.notify_all()
            return len(rows)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, daemon=True, name=f"inspector-history-{self.path}")
        self._thread.start()

    def _loop(self) -> None:
        next_prune = 0.0
        while not self._stop.wait(FLUSH_SEC):
            try:
                self.flush()
                if time.monotonic() >= next_prune:
                    self.prune()
                    next_prune = time.monotonic() + PRUNE_SEC
            except sqlite3.Error as e:              # disk plný a pod.: záznamy ostanú vo fronte, príjem počká
                log.error("história %s: %s", self.path, e)

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        try:
            self.flush()
        finally:
            self._w.close()
            self._r.close()

    # ------------------------------------------------------------------ retencia

    def size(self) -> int:
        return sum(os.path.getsize(p) for p in (self.path, self.path + "-wal") if os.path.exists(p))

    def _bounds(self) -> tuple[int | None, int | None]:
        with self._rl:
            return self._r.execute("SELECT min(q), max(q) FROM entries").fetchone()

    def _delete_before(self, cutoff: int) -> None:
        while True:
            with self._wl:
                lo = self._w.execute("SELECT min(q) FROM entries").fetchone()[0]
                if lo is None or lo >= cutoff:
                    return
                n = self._w.execute("DELETE FROM entries WHERE q < ?", (min(cutoff, lo + DELETE_CHUNK),)).rowcount
                self.deleted += n

    def prune(self, now: float | None = None) -> None:
        now = self._clock() if now is None else now
        lo, hi = self._bounds()
        if lo is None:
            return
        if self.retain_days:
            with self._rl:      # prvý záznam mladší než limit; čas rastie so seq, prehľadá sa len mazaná časť
                row = self._r.execute("SELECT q FROM entries WHERE t >= ? ORDER BY q LIMIT 1",
                                      (now - self.retain_days * 86400,)).fetchone()
            self._delete_before(row[0] if row else hi + 1)
        if self.retain_mb:
            budget = self.retain_mb * 1024 * 1024
            with self._rl:
                page, count, free = (self._r.execute(f"PRAGMA {p}").fetchone()[0]
                                     for p in ("page_size", "page_count", "freelist_count"))
            used = (count - free) * page
            lo, hi = self._bounds()
            if lo is not None and used > budget:
                drop = int((hi - lo + 1) * min(1.0, (used - budget * 0.9) / used)) + 1
                self._delete_before(lo + drop)
        with self._wl:
            # executescript krokuje príkaz do konca (každý krok uvoľní stránku); execute v Pythone 3.11 urobí len jeden
            self._w.executescript("PRAGMA incremental_vacuum;")
            self._w.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    # ------------------------------------------------------------------ čítanie

    def _unsaved(self) -> list[Row]:
        with self._cond:
            return self._flushing + self._pending

    def oldest(self) -> int | None:
        lo = self._bounds()[0]
        if lo is not None:
            return lo
        unsaved = self._unsaved()
        return unsaved[0][0] if unsaved else None

    def since(self, after: int, limit: int) -> list[tuple[int, str]]:
        """Záznamy so seq > after, najstaršie prvé: (seq, json)."""
        unsaved = self._unsaved()               # najprv fronta: záznam z nej odchádza až po zápise do DB
        with self._rl:
            out = self._r.execute("SELECT q, j FROM entries WHERE q > ? ORDER BY q LIMIT ?", (after, limit)).fetchall()
        top = out[-1][0] if out else after
        if len(out) < limit:
            out += [(r[0], r[7]) for r in unsaved if r[0] > top][:limit - len(out)]
        return out

    def page(self, before: int | None, limit: int, kinds: set[str] | None = None, fixture: str | None = None,
             sport: str | None = None, live: bool | None = None, source: str | None = None) -> list[tuple[int, str]]:
        """Od najnovších, len záznamy so seq < before: (seq, json). Filtre sa vyhodnocujú v databáze cez indexy."""
        def keep(r: Row) -> bool:
            return ((before is None or r[0] < before) and (not kinds or r[2] in kinds)
                    and (fixture is None or r[4] == fixture) and (sport is None or r[5] == sport)
                    and (live is None or bool(r[6]) == live) and (source is None or r[3] == source))
        out = [(r[0], r[7]) for r in reversed(self._unsaved()) if keep(r)][:limit]
        if len(out) >= limit:
            return out
        where, args = [], []
        if before is not None:
            where.append("q < ?")
            args.append(before)
        if out:                                 # neuložené sú novšie; z databázy len staršie od nich
            where.append("q < ?")
            args.append(out[-1][0])
        if kinds:
            where.append(f"k IN ({','.join('?' * len(kinds))})")
            args.extend(sorted(kinds))
        if fixture is not None:
            where.append("f = ?")
            args.append(fixture)
        if sport is not None:
            where.append("sp = ?")
            args.append(sport)
        if live is not None:
            where.append("l = ?")
            args.append(int(live))
        if source is not None:
            where.append("s = ?")
            args.append(source)
        sql = "SELECT q, j FROM entries" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY q DESC LIMIT ?"
        with self._rl:
            rows = self._r.execute(sql, (*args, limit - len(out))).fetchall()
        seen = {q for q, _ in out}
        return out + [r for r in rows if r[0] not in seen]

    def stats(self) -> dict:
        lo, hi = self._bounds()
        first_t = None
        if lo is not None:
            with self._rl:
                first_t = self._r.execute("SELECT t FROM entries WHERE q = ?", (lo,)).fetchone()[0]
        with self._cond:
            pending = len(self._pending) + len(self._flushing)
        return {"path": self.path, "bytes": self.size(), "rows": 0 if lo is None else hi - lo + 1, "first_q": lo,
                "last_q": self.last_q, "first_t": first_t, "pending": pending, "written": self.written,
                "deleted": self.deleted, "flush_ms": round(1000 * self.flush_sec / self.flushes, 2) if self.flushes else None,
                "retain_days": self.retain_days, "retain_mb": self.retain_mb, "restored_q": self.restored}
