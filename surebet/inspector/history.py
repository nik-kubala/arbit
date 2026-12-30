"""Trvalá história kanála zmien jednej stávkovky: SQLite súbor na stávkovku (WAL, dávkový zápis vláknom).

Prečo súbor na stávkovku: retencia, veľkosť, zápis aj čítanie sú nezávislé – záplava zmien jednej stávkovky
nikdy nezmaže ani nespomalí históriu inej. Záznam je hotový JSON (serializuje sa raz, rovnaký reťazec ide do
SSE aj do databázy); stĺpce vedľa neho slúžia len na filtrovanie a stránkovanie.

Úložisko: JSON záznamu sa ukladá komprimovaný (raw deflate so slovníkom z nedávnych záznamov tej istej
stávkovky; slovník je v tabuľke `dicts`, nový raz za DICT_EVERY záznamov). Na záznamoch adaptérov to zmenšilo
JSON z ~300 B na ~70–140 B. Staré súbory s nekomprimovaným JSON (`z` = NULL) sa čítajú bez zmeny.

Retencia: najstaršie záznamy sa mažú podľa veku (`retain_days`) a veľkosti (`retain_mb`) – platí to, čo nastane
skôr – vždy len od začiatku. Ak zápis nemohol prebehnúť (málo miesta na disku pod `min_free_mb`, chyba SQLite,
plná fronta), chýbajúci úsek seq sa uloží ako „diera“ a čitateľ ju dostane ako stratu, nikdy ako súvislý kanál.
Po páde nepoznáme koniec fronty viditeľnej čitateľom. Nová epocha zneplatní staré kurzory, dáta na disku ostanú.
História sú pozorovania z minulosti; aktuálne kurzy z nej nikdy nevznikajú (tie drží OddsStore).
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import threading
import time
import uuid
import zlib
from contextlib import ExitStack, closing, contextmanager
from itertools import chain, islice
from sys import maxsize

log = logging.getLogger("surebet.inspector")
RETAIN_DAYS = 30.0
RETAIN_MB = 10240.0             # na stávkovku; pri ~250 B/zmenu ≈ 30 dní pri ~15 zmenách/s (tabuľka v docs)
MIN_FREE_MB = 5120.0            # pod toľko voľného miesta na disku sa história nezapisuje (rezerva pre systém a scanner)
RESUME_MB = 256.0               # zápis sa obnoví, keď je voľné miesto aspoň rezerva + toto (bez kmitania)
FLUSH_SEC = 0.25
PRUNE_SEC = 60.0
PENDING_MAX = 100_000           # nezapísané záznamy; nad touto hranicou príjem tejto stávkovky počká na zápis
#                                 tvrdý strop RAM je 2× toľko: ďalšie záznamy sa nezapíšu (diera), živý kanál beží ďalej
DELETE_CHUNK = 50_000
DICT_BYTES = 32768              # 32 KB: najlepší pomer (~70 B/záznam), kompresia ~14 µs/záznam cez copy()
DICT_EVERY = 100_000            # nový slovník raz za toľko zapísaných záznamov (mená zápasov sa menia)
LEVEL = 6
WARN_SEC = 3600.0

Row = tuple                     # (q, t, k, s, f, sp, l, j)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS entries (
    q INTEGER PRIMARY KEY, t REAL NOT NULL, k TEXT NOT NULL, s TEXT, f TEXT, sp TEXT, l INTEGER, j NOT NULL, z INTEGER);
CREATE INDEX IF NOT EXISTS entries_f ON entries (f, q);
CREATE INDEX IF NOT EXISTS entries_k ON entries (k, q);
CREATE INDEX IF NOT EXISTS entries_sp ON entries (sp, q);
CREATE TABLE IF NOT EXISTS dicts (id INTEGER PRIMARY KEY, d BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS holes (lo INTEGER PRIMARY KEY, hi INTEGER NOT NULL);
"""


def _connect(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.execute("PRAGMA journal_size_limit=67108864")
    except BaseException:
        con.close()
        raise
    return con


class History:
    def __init__(self, path: str, retain_days: float = RETAIN_DAYS, retain_mb: float = RETAIN_MB, clock=time.time,
                 pending_max: int = PENDING_MAX, min_free_mb: float = MIN_FREE_MB, disk_free=None):
        self.path, self.retain_days, self.retain_mb, self.min_free_mb = path, retain_days, retain_mb, min_free_mb
        self._clock, self.pending_max, self.drop_at = clock, pending_max, 2 * pending_max
        folder = os.path.dirname(os.path.abspath(path))
        self._disk_free = disk_free or (lambda: shutil.disk_usage(folder).free)
        with closing(sqlite3.connect(path, isolation_level=None, timeout=30)) as bootstrap:
            bootstrap.execute("PRAGMA auto_vacuum=INCREMENTAL")  # iba nový súbor, pred tabuľkami
        with ExitStack() as cleanup:
            self._w = cleanup.enter_context(closing(_connect(path)))
            self._r = cleanup.enter_context(closing(_connect(path)))
            self._initialize()
            cleanup.pop_all()  # odteraz zodpovedá za obe spojenia close()

    def _initialize(self) -> None:
        self._w.executescript(_SCHEMA)
        if "z" not in {c[1] for c in self._w.execute("PRAGMA table_info(entries)")}:
            self._w.execute("ALTER TABLE entries ADD COLUMN z INTEGER")     # súbor zo staršej verzie (JSON text)
        # Pred prvým vydaným seq musí byť na disku značka otvoreného behu. Staré súbory
        # bez značky zachovajú epochu. FULL len na hraniciach behu, bez I/O v add().
        self._w.execute("PRAGMA synchronous=FULL")
        self._w.execute("BEGIN IMMEDIATE")
        meta = dict(self._w.execute("SELECT k, v FROM meta"))
        self.epoch = meta["epoch"] if "epoch" in meta and "active" not in meta else uuid.uuid4().hex[:12]
        self.last_q: int = max(self._w.execute("SELECT coalesce(max(q), 0) FROM entries").fetchone()[0],
                               self._w.execute("SELECT coalesce(max(hi), 0) FROM holes").fetchone()[0],
                               int(meta.get("issued", 0)))
        # Hranica za posledným trvalým q nie je číselná diera. Bez uloženého prefixu
        # stačí nová epocha. Aj kurzor tesne pred prvým zachovaným riadkom je platný.
        first = self._w.execute("SELECT min(q) FROM entries").fetchone()[0] or self.last_q
        breaks = {q for q in json.loads(meta.get("breaks", "[]")) if first - 1 <= q <= self.last_q}
        if "active" in meta and self.last_q:
            breaks.add(self.last_q)
        self.breaks = frozenset(breaks)
        if breaks or "breaks" in meta:
            self._w.execute("INSERT OR REPLACE INTO meta VALUES ('breaks', ?)", (json.dumps(sorted(breaks)),))
        self._w.execute("INSERT OR REPLACE INTO meta VALUES ('epoch', ?), ('active', ?)", (self.epoch, self.epoch))
        self._w.execute("COMMIT")
        self._w.execute("PRAGMA synchronous=NORMAL")
        self.restored = self.last_q             # posledné seq z predošlého behu (0 = nová história)
        self._wl, self._rl = threading.Lock(), threading.Lock()
        self._cond = threading.Condition()
        self._pending: list[Row] = []
        self._flushing: list[Row] = []
        self._holes: list[list[int]] = []       # neuložené diery [lo, hi]; posledná sa môže ešte predĺžiť
        self._load_dicts()
        self._stale: list[int] = []             # slovníky zmazané z DB; z pamäte až pri ďalšom prune (čitatelia)
        self._since_dict = 0
        self.paused: str | None = None          # "disk" = pod rezervou voľného miesta; zápis stojí, nič sa nemaže
        self.written = self.deleted = self.deleted_mb = self.dropped = self.errors = 0
        self.last_error: str | None = None
        self.raw_bytes = self.stored_bytes = 0  # JSON pred a po kompresii (tento beh)
        self.mb_cut_age: float | None = None    # vek najstaršieho záznamu po poslednom mazaní podľa veľkosti
        self._warned = 0.0
        self._t0 = time.monotonic()
        self.flush_sec = 0.0                    # súčet času zápisov (priemer = flush_sec / flushes)
        self.flushes = 0
        self._stop = threading.Event()
        self._close_lock = threading.Lock()
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------------ kompresia

    @staticmethod
    def _compressor(zdict: bytes):
        return zlib.compressobj(LEVEL, zlib.DEFLATED, -15, 9, zlib.Z_DEFAULT_STRATEGY, zdict)

    def _load_dicts(self) -> None:
        self._dicts: dict[int, bytes] = dict(self._w.execute("SELECT id, d FROM dicts"))
        self._zid = max(self._dicts) if self._dicts else None
        self._zbase = self._compressor(self._dicts[self._zid]) if self._zid else None

    def _encode(self, rows: list[Row]) -> list[tuple]:
        """Volá sa pri zápise pod _wl. Slovník = koniec nedávnych JSON tejto stávkovky (najčastejšie reťazce)."""
        if self._zbase is None or self._since_dict >= DICT_EVERY:
            sample = "\n".join(r[7] for r in rows[-400:]).encode()
            if len(sample) >= DICT_BYTES // 4:          # malá dávka: radšej počkať na lepšiu vzorku
                zd = sample[-DICT_BYTES:]
                self._zid = self._w.execute("INSERT INTO dicts (d) VALUES (?)", (zd,)).lastrowid
                self._dicts[self._zid] = zd
                self._zbase, self._since_dict = self._compressor(zd), 0
        out = []
        for q, t, k, s, f, sp, l, j in rows:
            raw = j.encode()
            if self._zbase is None:
                blob, z = j, None
            else:
                c = self._zbase.copy()
                blob, z = c.compress(raw) + c.flush(), self._zid
            self.raw_bytes += len(raw)
            self.stored_bytes += len(blob if z else raw)
            out.append((q, t, k, s, f, sp, l, blob, z))
        self._since_dict += len(rows)
        return out

    def _decode(self, j, z) -> str:
        if z is None:
            return j
        zd = self._dicts.get(z)
        if zd is None:                          # slovník zo staršieho behu, ktorý ešte nebol v pamäti
            with self._rl:
                zd = self._dicts[z] = self._r.execute("SELECT d FROM dicts WHERE id = ?", (z,)).fetchone()[0]
        return zlib.decompressobj(-15, zd).decompress(j).decode()

    # ------------------------------------------------------------------ zápis

    def add(self, row: Row) -> bool:
        """False = zatvárame, seq sa už nesmie zverejniť. Pri plnej fronte seq platí aj pre dieru."""
        with self._cond:
            if self._stop.is_set():
                return False
            self.last_q = row[0]
            # strop platí na CELÚ nezapísanú frontu (aj práve zapisovanú dávku): inak by sa počas zápisu fronta
            # naplnila znova a po chybe zápisu by sa obe časti zlúčili nad strop
            if len(self._pending) + len(self._flushing) >= (self.pending_max if self.paused else self.drop_at):
                self.dropped += 1               # RAM má strop: úsek sa nezapíše a čitateľ ho uvidí ako stratu
                if self._holes and self._holes[-1][1] == row[0] - 1:
                    self._holes[-1][1] = row[0]
                else:
                    self._holes.append([row[0], row[0]])
            else:
                self._pending.append(row)
            return True

    def room(self, timeout: float = 30.0) -> bool:
        """Spätný tlak: počká, kým zapisovač nestiahne frontu pod limit (blokuje len príjem tejto stávkovky).
        Pri pozastavenom zápise (málo miesta) nečaká – živý kanál beží ďalej, história dostane dieru."""
        with self._cond:
            return self._cond.wait_for(
                lambda: self._stop.is_set() or self.paused or len(self._pending) + len(self._flushing) < self.pending_max,
                timeout)

    def queue_view(self) -> dict:
        with self._cond:
            pending = len(self._pending) + len(self._flushing)
            return {"pending": pending, "limit": self.pending_max,
                    "backpressure": pending >= self.pending_max and not self.paused,
                    "paused": self.paused, "dropped": self.dropped, "errors": self.errors,
                    "flush_ms": round(1000 * self.flush_sec / self.flushes, 2) if self.flushes else None}

    def _check_disk(self) -> bool:
        """True = zapisovať. Rezerva chráni systém a ostatné procesy na disku; nič sa kvôli nej nemaže."""
        if not self.min_free_mb:
            return True
        free = self._disk_free() / (1024 * 1024)
        if self.paused is None and free < self.min_free_mb:
            log.error("história %s: na disku je len %.0f MB voľných (< rezerva %.0f MB) – zápis pozastavený, "
                      "kým sa miesto neuvoľní; staršia história sa nemaže", self.path, free, self.min_free_mb)
            with self._cond:
                self.paused = "disk"
                self._cond.notify_all()
        elif self.paused and free >= self.min_free_mb + RESUME_MB:
            log.warning("história %s: voľných %.0f MB – zápis obnovený", self.path, free)
            with self._cond:
                self.paused = None
                self._cond.notify_all()
        return self.paused is None

    @contextmanager
    def _owned_write(self):
        """Kontrola patrí do tej istej transakcie ako zápis, aj pri dobehu starého procesu."""
        self._w.execute("BEGIN IMMEDIATE")
        try:
            if self._w.execute("SELECT v FROM meta WHERE k='active'").fetchone() != (self.epoch,):
                raise sqlite3.OperationalError("Históriu prevzal iný zapisovateľ")
            yield
            self._w.execute("COMMIT")
        except BaseException:
            if self._w.in_transaction:
                self._w.execute("ROLLBACK")
            raise

    def flush(self) -> int:
        with self._wl:
            if not self._check_disk():
                return 0
            with self._cond:
                rows, self._pending = self._pending, []
                holes, self._holes = self._holes, (self._holes[-1:] if self._holes and self._holes[-1][1] == self.last_q
                                                   else [])
                self._flushing = rows
            previous_zid = self._zid
            try:
                if rows or holes:
                    started = time.perf_counter()
                    with self._owned_write():
                        self._w.executemany("INSERT OR IGNORE INTO entries VALUES (?,?,?,?,?,?,?,?,?)", self._encode(rows))
                        self._w.executemany("INSERT OR REPLACE INTO holes VALUES (?, ?)", holes)
                    self.flush_sec += time.perf_counter() - started
                    self.flushes += 1
                    self.written += len(rows)
            except BaseException:
                with self._cond:                # nič sa nestratilo: záznamy a diery späť na začiatok fronty
                    self._pending = rows + self._pending
                    self._holes = holes + [h for h in self._holes if all(h is not x for x in holes)]
                if self._zid != previous_zid:
                    self._load_dicts()          # slovník vložený v tejto transakcii neexistuje
                raise
            finally:
                with self._cond:
                    self._flushing = []
                    self._cond.notify_all()
            return len(rows)

    def start(self) -> None:
        with self._cond:
            if self._stop.is_set() or self._thread is not None:
                return
            self._thread = threading.Thread(target=self._loop, daemon=True, name=f"inspector-history-{self.path}")
            self._thread.start()

    def _loop(self) -> None:
        next_prune = 0.0
        while not self._stop.wait(FLUSH_SEC):
            try:
                self.flush()
                if not self._stop.is_set() and time.monotonic() >= next_prune:
                    self.prune()
                    next_prune = time.monotonic() + PRUNE_SEC
            except sqlite3.Error as e:              # disk plný a pod.: záznamy ostanú vo fronte (do stropu RAM)
                self.errors += 1
                self.last_error = str(e)
                log.error("história %s: %s", self.path, e)

    def close(self) -> None:
        with self._close_lock:
            with self._cond:
                if self._stop.is_set():
                    return
                self._stop.set()
                self._cond.notify_all()
            if self._thread is not None:
                self._thread.join()  # ani rozbehnutý prune nesmie použiť zatvorené spojenia
            try:
                self.flush()
                with self._wl:
                    self._finish()
            finally:
                try:
                    with self._wl:
                        self._w.close()
                finally:
                    with self._rl:
                        self._r.close()

    def _finish(self) -> None:
        """Diery, koniec kurzora a odstránenie značky sa potvrdia naraz. Chyba ponechá značku."""
        self._w.execute("PRAGMA synchronous=FULL")
        with self._owned_write():
            if self._w.execute("DELETE FROM meta WHERE k='active' AND v=?", (self.epoch,)).rowcount != 1:
                raise sqlite3.OperationalError("Značku zapisovateľa sa nepodarilo odstrániť")
            if self.paused:
                with self._cond:
                    if self._pending:
                        self._holes.append([self._pending[0][0], self._pending[-1][0]])
                        self._pending = []
                    holes = self._holes
                self._w.executemany("INSERT OR REPLACE INTO holes VALUES (?, ?)", holes)
            self._w.execute("INSERT OR REPLACE INTO meta VALUES ('issued', ?)", (str(self.last_q),))

    # ------------------------------------------------------------------ retencia

    def size(self) -> int:
        return sum(os.path.getsize(p) for p in (self.path, self.path + "-wal") if os.path.exists(p))

    def _used(self) -> int:
        with self._rl:
            page, count, free = (self._r.execute(f"PRAGMA {p}").fetchone()[0]
                                 for p in ("page_size", "page_count", "freelist_count"))
        return (count - free) * page

    def _bounds(self) -> tuple[int | None, int | None]:
        with self._rl:
            # Samostatné agregácie použijú oba konce PRIMARY KEY namiesto prechodu celej histórie.
            return self._r.execute("SELECT (SELECT min(q) FROM entries), (SELECT max(q) FROM entries)").fetchone()

    def _delete_before(self, cutoff: int) -> int:
        total = 0
        while True:
            with self._wl, self._owned_write():
                lo = self._w.execute("SELECT min(q) FROM entries").fetchone()[0]
                if lo is None or lo >= cutoff:
                    break
                n = self._w.execute("DELETE FROM entries WHERE q < ?", (min(cutoff, lo + DELETE_CHUNK),)).rowcount
                self.deleted += n
                total += n
        return total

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
            budget, used = self.retain_mb * 1024 * 1024, self._used()
            lo, hi = self._bounds()
            if lo is not None and used > budget:
                drop = int((hi - lo + 1) * min(1.0, (used - budget * 0.9) / used)) + 1
                self.deleted_mb += self._delete_before(lo + drop)
                self._note_mb_cut(now)
        with self._wl, self._owned_write():
            lo = self._w.execute("SELECT min(q) FROM entries").fetchone()[0]
            if lo is not None:
                self._w.execute("DELETE FROM holes WHERE hi < ?", (lo,))
                keep = self._w.execute("SELECT z FROM entries WHERE z IS NOT NULL ORDER BY q LIMIT 1").fetchone()
                for zid in self._stale:             # čitateľ, ktorý ich mohol práve dekódovať, je dávno hotový
                    self._dicts.pop(zid, None)
                self._stale = []
                if keep:                            # slovníky už nikým nepoužité (id rastie so seq)
                    self._stale = [r[0] for r in self._w.execute("SELECT id FROM dicts WHERE id < ?", keep)]
                    self._w.execute("DELETE FROM dicts WHERE id < ?", keep)
        with self._wl:
            # executescript krokuje príkaz do konca (každý krok uvoľní stránku); execute v Pythone 3.11 urobí len jeden
            self._w.executescript("PRAGMA incremental_vacuum;")
            self._w.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def _note_mb_cut(self, now: float) -> None:
        """Veľkostný limit zmazal skôr ako časový: retencia je kratšia než retain_days – povedať to nahlas."""
        lo = self._bounds()[0]
        if lo is None:
            return
        with self._rl:
            first_t = self._r.execute("SELECT t FROM entries WHERE q = ?", (lo,)).fetchone()[0]
        self.mb_cut_age = now - first_t
        if self.retain_days and self.mb_cut_age < self.retain_days * 86400 and time.monotonic() - self._warned > WARN_SEC:
            self._warned = time.monotonic()
            log.warning("história %s: limit %g MB zmazal záznamy skôr ako po %g dňoch – história siaha len %.1f h "
                        "dozadu (zvýš --retain-mb alebo zníž --retain-days)", self.path, self.retain_mb,
                        self.retain_days, self.mb_cut_age / 3600)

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
        """Súvislý úsek záznamov so seq > after, najstarší prvý: (seq, json). Prvý môže byť až za stratou
        (retencia, diera) – to posúdi volajúci; za ďalšou stratou sa úsek končí, aby sa diera nezakryla."""
        unsaved = self._unsaved()               # najprv fronta: záznam z nej odchádza až po zápise do DB
        with self._rl:
            rows = self._r.execute("SELECT q, j, z FROM entries WHERE q > ? ORDER BY q LIMIT ?", (after, limit)).fetchall()
        out = [(q, self._decode(j, z)) for q, j, z in rows]
        top = out[-1][0] if out else after
        if len(out) < limit:
            out += [(r[0], r[7]) for r in unsaved if r[0] > top][:limit - len(out)]
        for i in range(1, len(out)):
            if out[i][0] != out[i - 1][0] + 1 or out[i - 1][0] in self.breaks:
                return out[:i]
        return out

    def page(self, before: int | None, limit: int, kinds: set[str] | None = None, fixture: str | None = None,
             sport: str | None = None, live: bool | None = None, source: str | None = None) -> list[tuple[int, str]]:
        """Od najnovších, len záznamy so seq < before: (seq, json). Filtre sa vyhodnocujú v databáze cez indexy."""
        def keep(r: Row) -> bool:
            return ((before is None or r[0] < before) and (not kinds or r[2] in kinds)
                    and (fixture is None or r[4] == fixture) and (sport is None or r[5] == sport)
                    and (live is None or bool(r[6]) == live) and (source is None or r[3] == source))

        with self._cond:
            # Oba obrátené iterátory si tu zapamätajú koniec zoznamu. add iba pripája;
            # flush (aj rollback) a close zoznamy nahrádzajú, existujúci prefix sa nesmie meniť.
            unsaved = chain(reversed(self._pending), reversed(self._flushing))
        matches = ((r[0], r[7]) for r in unsaved if keep(r))
        if isinstance(limit, int) and 0 <= limit <= maxsize:
            out = list(islice(matches, limit))
        else:
            out = list(matches)[:limit]         # pôvodná záporná hranica, veľké limity aj chyby typov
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
        sql = "SELECT q, j, z FROM entries" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY q DESC LIMIT ?"
        with self._rl:
            rows = self._r.execute(sql, (*args, limit - len(out))).fetchall()
        seen = {q for q, _ in out}
        return out + [(q, self._decode(j, z)) for q, j, z in rows if q not in seen]

    def stats(self) -> dict:
        lo, hi = self._bounds()
        first_t = None
        with self._rl:
            if lo is not None:
                first_t = self._r.execute("SELECT t FROM entries WHERE q = ?", (lo,)).fetchone()[0]
            holes = dict(self._r.execute("SELECT lo, hi FROM holes"))
        with self._cond:
            pending = len(self._pending) + len(self._flushing)
            holes.update((l, h) for l, h in self._holes)
        missing = sum(h - l + 1 for l, h in holes.items())
        inside = sum(min(h, hi) - max(l, lo) + 1 for l, h in holes.items() if lo is not None and h >= lo and l <= hi)
        rows = 0 if lo is None else hi - lo + 1 - inside
        holes = len(holes)
        used = self._used()
        uptime = time.monotonic() - self._t0
        rate = self.written / uptime if uptime > 60 and self.written else None     # zmien/s za tento beh
        per_row = used / rows if rows else None
        # koľko dní pokryje limit veľkosti pri aktuálnom tempe; skutočná retencia = menšie z toho a retain_days
        mb_days = (self.retain_mb * 1024 * 1024 / (per_row * rate) / 86400) if (self.retain_mb and rate and per_row) else None
        try:
            free_mb = round(self._disk_free() / (1024 * 1024))
        except OSError:
            free_mb = None
        return {"path": self.path, "bytes": self.size(), "used_bytes": used, "rows": rows, "first_q": lo,
                "last_q": self.last_q, "first_t": first_t, "pending": pending, "written": self.written,
                "deleted": self.deleted, "deleted_by_mb": self.deleted_mb,
                "flush_ms": round(1000 * self.flush_sec / self.flushes, 2) if self.flushes else None,
                "retain_days": self.retain_days, "retain_mb": self.retain_mb, "min_free_mb": self.min_free_mb,
                "disk_free_mb": free_mb, "paused": self.paused, "dropped": self.dropped, "holes": holes,
                "missing": missing, "breaks": sorted(self.breaks), "errors": self.errors, "last_error": self.last_error,
                "bytes_per_row": round(per_row) if per_row else None,
                "json_ratio": round(self.raw_bytes / self.stored_bytes, 2) if self.stored_bytes else None,
                "rate_per_sec": round(rate, 2) if rate else None,
                "mb_limit_days": round(mb_days, 1) if mb_days else None,
                "mb_cut_age_h": round(self.mb_cut_age / 3600, 1) if self.mb_cut_age else None,
                "restored_q": self.restored}
