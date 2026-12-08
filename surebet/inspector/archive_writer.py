"""Poradová fronta zápisov do archívu Inspectora. Každý zápis má vlastné UUID.

Z fronty sa odstraňuje až po potvrdení cieľa. Po páde medzi zápisom a odstránením
sa dávka rozpozná podľa `history_replays`; `save_run` opakuje ten istý upsert.
Štartovací marker uzavrie predošlý beh až po všetkých starších zápisoch.

Pri nedostupnej fronte ostanú operácie v pamäti v poradí prijatia; vtedy musí
producent pozastaviť nové hľadanie. Poškodené dáta sa uchovajú v karanténe.
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import sqlite3
import threading
import time
import uuid

from .arb_history import _DiskGuardRetry

log = logging.getLogger("surebet.inspector")


class ArchiveLockError(RuntimeError):
    """Druhý writer na tej istej pending ceste: ownership neistá → odmietni štart pred markerom."""

DRAIN_LIMIT = 8                      # drain nikdy nenačítava celú backlog naraz

_SCHEMA = """
CREATE TABLE IF NOT EXISTS archive_pending (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, op_id TEXT UNIQUE NOT NULL, kind TEXT NOT NULL,
    payload TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS archive_quarantine (
    op_id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL, reason TEXT NOT NULL,
    quarantined_at REAL NOT NULL);
"""


def _canonical(obj) -> str:
    """Jediný serializovaný string operácie; neskontrolovateľné/rekurzívne dáta = chyba programátora."""
    def _reject_default(value):
        raise ValueError(f"neserializovateľné dáta v payload: {type(value).__name__}")
    try:
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True,
                          default=_reject_default, allow_nan=False)
    except RecursionError as e:
        raise ValueError("payload je príliš hlboko vnorený (rekurzia)") from e


def _connect(path: str, timeout: float) -> sqlite3.Connection:
    con = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=timeout)
    try:
        con.execute(f"PRAGMA busy_timeout = {max(1, int(timeout * 1000))}")
        con.execute("PRAGMA synchronous = FULL")      # enqueue prežije výpadok napájania
        try:
            con.execute("PRAGMA journal_mode = WAL")
        except sqlite3.OperationalError:
            pass
        con.executescript(_SCHEMA)
    except BaseException:
        con.close()                                   # zlyhaný init nesmie nechať spojenie
        raise
    return con


class _Malformed(Exception):
    """Payload sa nedá dekódovať/validovať → karanténa (nie retry)."""


class ArchiveWriter:
    """Poradový trvalý outbox pred `ArbHistory` (reálne API, žiadne fake fallbacky)."""

    def __init__(self, history, pending_path: str, *, clock=time.time, timeout: float = 30.0):
        self.history = history
        self.pending_path = pending_path
        self._clock = clock
        self._timeout = timeout
        self._lock = threading.RLock()
        self._closed = False
        self._ram: dict = {}                          # op_id -> (kind, serialized_payload), poradie vloženia = FIFO
        self._marker_registered = False
        self._recovered = False
        self.errors = 0
        self.last_error: str | None = None
        self._quarantined = 0
        self._con = None
        self._db_error: str | None = None             # pending DB nedostupná na štarte
        self._lock_fd = None
        self._lock_error: str | None = None           # sidecar lock zlyhal: ownership neistá
        try:
            os.makedirs(os.path.dirname(os.path.abspath(pending_path)), exist_ok=True)
        except OSError as e:
            self._lock_error = f"owner lock adresár nedostupný: {e}"
            self._db_error = f"pending DB nedostupná: {e}"
            self.last_error = self._lock_error
            self.errors += 1
            return
        self._acquire_owner_lock_locked()
        if self._lock_error is not None:
            return                                    # NIKDY nespúšťaj bez vlastníctva
        try:
            self._con = _connect(pending_path, timeout)
            self._quarantined = self._con.execute(
                "SELECT COUNT(*) FROM archive_quarantine").fetchone()[0]
        except (sqlite3.Error, OSError) as e:          # nedostupná pending DB ≠ spadnutý štart
            self._db_error = f"pending DB nedostupná: {e}"
            self.last_error = self._db_error
            self.errors += 1
            self._con = None

    def _acquire_owner_lock_locked(self) -> None:
        """Exkluzívny advisory flock na pending_path+'.lock' do close(). Konflikt alebo
        neotvoriteľný sidecar = ArchiveLockError (konštruktor odmietne druhý štart pred markerom);
        nikdy tichý RAM fallback bez vlastníctva."""
        lock_path = self.pending_path + ".lock"
        try:
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
        except OSError as e:
            self._lock_error = f"owner lock sidecar nedostupný ({lock_path}): {e}"
            self.last_error = self._lock_error
            self.errors += 1
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            os.close(fd)
            self._lock_error = f"pending cesta už má vlastníka ({lock_path}): {e}"
            self.last_error = self._lock_error
            self.errors += 1
            return
        self._lock_fd = fd

    # -- pozorovateľný stav -------------------------------------------------
    @property
    def degraded(self) -> bool:
        with self._lock:
            return bool(self._ram or self._db_error or self._pending_count_locked()) \
                or bool(getattr(self.history, "disk_paused", False))

    @property
    def pending(self) -> int:
        return self.pending_count()

    def pending_count(self) -> int:
        with self._lock:
            return self._pending_count_locked()

    def _pending_count_locked(self) -> int:
        n = len(self._ram)
        if self._con is not None:
            try:
                n += self._con.execute("SELECT COUNT(*) FROM archive_pending").fetchone()[0]
            except sqlite3.Error as e:
                self._db_error = f"pending DB: {e}"
        return n

    @property
    def ram_pending(self) -> int:
        """Počet len-RAM operácií bez COUNT(*) — lacná cesta pre gate kontroly."""
        with self._lock:
            return len(self._ram)

    @property
    def status(self) -> str:
        return self.health()["status"]

    def health(self) -> dict:
        with self._lock:
            pending = self._pending_count_locked()
            durable = self._con is not None and not self._ram
            if self._quarantined or self._ram or self._lock_error:
                status = "failed"       # karanténa/RAM-only/vlastníctvo neisté: nie je to durably potvrdené
            elif pending or self._db_error or getattr(self.history, "disk_paused", False):
                status = "degraded"
            else:
                status = "ok"
            return {"status": status, "pending": pending, "pending_count": pending,
                    "ram_pending": len(self._ram), "db_pending": pending - len(self._ram),
                    "quarantined": self._quarantined, "durable": durable,
                    "degraded": status != "ok", "last_error": self.last_error,
                    "errors": self.errors, "recovered": self._recovered,
                    "closed": self._closed, "lock_error": self._lock_error,
                    "lock_owned": self._lock_fd is not None,
                    "written": getattr(self.history, "written", None),
                    "skipped": getattr(self.history, "skipped", None)}

    # -- verejné API ---------------------------------------------------------
    def write(self, rows, *, batch_id=None) -> bool:
        """Drop-in voči `ArbHistory.write`. True = aplikované teraz; False = v outboute."""
        if not rows:
            return False
        return self._submit(batch_id or uuid.uuid4().hex, "write", rows)

    def record(self, producer: str, lane: str, run: str, rec: dict, meta: dict | None = None) -> bool:
        return self._submit(uuid.uuid4().hex, "write", [(lane, run, rec, meta)])

    def save_run(self, record: dict) -> bool:
        """Drop-in voči `ArbHistory.save_run`: False z histórie (disk-pause) sa nikdy nepotvrdí."""
        return self._submit(uuid.uuid4().hex, "save_run", record)

    def recover(self) -> bool:
        """Registruje recovery marker do sekvencie a skúsi drain. False = degraded (retry flush)."""
        with self._lock:
            self._ensure_open()
            self._ensure_marker_locked()
            return self._drain_locked()

    def flush(self) -> bool:
        """Replay pending (RAM najprv) bez nových operácií; True len ak je fronta prázdna."""
        with self._lock:
            self._ensure_open()
            self._ensure_marker_locked()
            return self._drain_locked()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._con is not None:
                try:
                    self._con.close()
                except sqlite3.Error:
                    pass
                self._con = None
            if self._lock_fd is not None:
                try:
                    fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    os.close(self._lock_fd)
                except OSError:
                    pass
                self._lock_fd = None

    # -- interné -------------------------------------------------------------
    def _ensure_open(self) -> None:
        if self._lock_error is not None:
            raise ArchiveLockError(self._lock_error)
        if self._closed:
            raise RuntimeError("ArchiveWriter je zatvorený")

    def _ensure_marker_locked(self) -> None:
        if not self._marker_registered:
            self._marker_registered = True
            self._enqueue_locked(uuid.uuid4().hex, "recover", _canonical({"at": self._clock()}))

    def _submit(self, op_id: str, kind: str, payload_obj) -> bool:
        canonical = _canonical(payload_obj)             # programátorská chyba: raise hneď, bez queue
        with self._lock:
            self._ensure_open()
            self._ensure_marker_locked()
            self._enqueue_locked(op_id, kind, canonical)
            self._drain_locked()
            return not self._is_pending_locked(op_id) and not self._is_quarantined_locked(op_id)

    def _enqueue_locked(self, op_id: str, kind: str, payload: str) -> bool:
        """True = v pending DB; False = len RAM (dvojitá chyba). Payload je už serializovaný.
        Dedupe O(1): rovnaké UUID raz — najprv RAM dict, potom už existujúci pending riadok."""
        if op_id in self._ram:
            return False                                # už zaradené volatílne, bez scanu
        if self._ram:
            # RAM má ešte neperzistovaný chvost: nová op ide ZA neho (žiadny priamy INSERT
            # do DB pred ním — inak by novšia operácia predbehla staršie volatílne)
            self._ram.setdefault(op_id, (kind, payload))
            return False
        if self._con is not None:
            try:
                exists = self._con.execute(
                    "SELECT 1 FROM archive_pending WHERE op_id = ?", (op_id,)).fetchone()
            except (sqlite3.Error, OSError):
                exists = None                           # DB padla pri SELECT; pádneme do INSERT/RAM cesty
            if exists is not None:
                return True                             # už trvalo zaradené (rovnaké UUID)
            try:
                self._con.execute(
                    "INSERT INTO archive_pending (op_id, kind, payload, created_at) VALUES (?,?,?,?)",
                    (op_id, kind, payload, self._clock()))
                return True
            except (sqlite3.Error, OSError) as e:
                self._db_error = f"pending DB zápis zlyhal: {e}"
                self.last_error = self._db_error
                self.errors += 1
                self._drop_con_locked()
        self._ram.setdefault(op_id, (kind, payload))
        return False

    def _drop_con_locked(self) -> None:
        if self._con is not None:
            try:
                self._con.close()
            except sqlite3.Error:
                pass
            self._con = None

    def _reconnect_locked(self) -> None:
        try:
            self._con = _connect(self.pending_path, self._timeout)
            self._db_error = None
            self._quarantined = self._con.execute(
                "SELECT COUNT(*) FROM archive_quarantine").fetchone()[0]
        except (sqlite3.Error, OSError) as e:
            self._db_error = f"pending DB nedostupná: {e}"
            self._con = None

    def _is_quarantined_locked(self, op_id: str) -> bool:
        if self._con is None:
            return False
        try:
            return self._con.execute("SELECT 1 FROM archive_quarantine WHERE op_id = ?",
                                     (op_id,)).fetchone() is not None
        except sqlite3.Error:
            return False

    def _is_pending_locked(self, op_id: str) -> bool:
        if op_id in self._ram:
            return True
        if self._con is not None:
            try:
                return self._con.execute("SELECT 1 FROM archive_pending WHERE op_id = ?",
                                         (op_id,)).fetchone() is not None
            except sqlite3.Error:
                return True
        return True     # spojenie mŕtve a op nie je v RAM: stav neistý → nikdy nepotvrdiť aplikáciu

    def _is_any_pending_locked(self) -> bool:
        if self._con is None:
            return bool(self._ram)
        try:
            return self._con.execute("SELECT 1 FROM archive_pending LIMIT 1").fetchone() is not None
        except sqlite3.Error:
            return True

    def _persist_ram_locked(self, limit: int = DRAIN_LIMIT) -> bool:
        """Perzistuj RAM ops STRIKTNE FIFO, najviac `limit` na volanie; prvá chyba zastaví.
        True = RAM je vyprázdnená do DB. False s ešte neprázdnou RAM != chyba sama osebe
        (cap), ale drain vtedy musí aplikovať už perzistovaný prefix pred novšími ops."""
        if self._con is None and self._db_error:
            self._reconnect_locked()
        if self._con is None or not self._ram:
            return not self._ram
        promoted = 0
        while self._ram and promoted < limit:
            op_id = next(iter(self._ram))
            kind, payload = self._ram[op_id]
            try:
                self._con.execute(
                    "INSERT INTO archive_pending (op_id, kind, payload, created_at) VALUES (?,?,?,?)",
                    (op_id, kind, payload, self._clock()))
            except (sqlite3.Error, OSError) as e:
                # INSERT prvej (najstaršej) RAM op zlyhal: novšie nesmú predbehnúť
                self._db_error = f"pending DB zápis zlyhal: {e}"
                self.last_error = self._db_error
                self.errors += 1
                self._drop_con_locked()
                return False
            del self._ram[op_id]
            promoted += 1
        return True

    def _drain_locked(self) -> bool:
        """Aplikuje najviac DRAIN_LIMIT operácií na volanie; True len ak je fronta prázdna.

        Čas pod zámkom je ohraničený počtom operácií (nie len veľkosťou SELECT-u);
        zvyšok backlogu dobehnu periodické flush-y. Akákoľvek failed ACK (DELETE)
        alebo failed quarantine INSERT okamžite zastaví drain — novšia operácia nikdy
        neprebehne staršiu, ktorá ostáva pending."""
        # Volatile prefix najprv perzistuj (cap FIFO); DB pending — vrátane práve
        # perzistovaného prefixu — sa aplikuje v sekvencii pred všetkým novším v RAM.
        self._persist_ram_locked()
        if self._con is None:
            return not self._ram
        if self._ram:
            # RAM má ešte neperzistované op za prefixom: po DB drenáži vráť False (ostáva pending)
            ram_blocked = True
        else:
            ram_blocked = False
        done = 0
        while done < DRAIN_LIMIT:
            try:
                rows = self._con.execute(
                    "SELECT seq, op_id, kind, payload FROM archive_pending ORDER BY seq LIMIT ?",
                    (DRAIN_LIMIT - done,)).fetchall()
            except (sqlite3.Error, OSError) as e:
                self._db_error = f"pending DB čítanie zlyhalo: {e}"
                self.last_error = self._db_error
                self.errors += 1
                self._drop_con_locked()
                return False
            if not rows:
                return not self._ram
            for seq, op_id, kind, payload in rows:
                if done >= DRAIN_LIMIT:
                    break
                try:
                    obj = self._decode_locked(kind, payload)
                except _Malformed as e:
                    if not self._quarantine_locked(seq, op_id, kind, payload, e):
                        return False                    # quarantine INSERT zlyhal: riadok ostáva
                    done += 1
                    continue
                try:
                    outcome = self._apply_locked(op_id, kind, obj)
                except _Malformed as e:                 # deep/recursive JSON od decode ďalej
                    if not self._quarantine_locked(seq, op_id, kind, payload, e):
                        return False
                    done += 1
                    continue
                if outcome == "retry":
                    return False
                # applied: ACK teraz; failed ACK zastaví drain (FIFO)
                try:
                    self._con.execute("DELETE FROM archive_pending WHERE seq = ?", (seq,))
                except (sqlite3.Error, OSError) as e:
                    self.errors += 1
                    self.last_error = f"pending ACK zlyhal (seq={seq}, {kind}): {e}"
                    log.warning("ArchiveWriter: ACK zmazania pending zlyhalo, drain zastavený: %s", e)
                    return False
                done += 1
            if done >= DRAIN_LIMIT:
                return False if (ram_blocked or self._is_any_pending_locked()) else not self._ram
        return False if (ram_blocked or self._is_any_pending_locked()) else not self._ram

    def _decode_locked(self, kind: str, payload: str):
        """Len decode/schema chyby sú malformed; všetko ostatné nižšie je retry."""
        try:
            obj = json.loads(payload)
        except (ValueError, TypeError, RecursionError) as e:
            raise _Malformed(f"JSON: {e}") from e
        if kind == "write":
            if not isinstance(obj, list) or not obj:
                raise _Malformed("schema: write payload nie je neprázdny zoznam")
            for i, row in enumerate(obj):
                if not isinstance(row, list) or len(row) != 4:
                    raise _Malformed(f"schema: write riadok {i} nie je 4-prvkový zoznam")
                if not isinstance(row[0], str) or not row[0] or not isinstance(row[1], str) or not row[1]:
                    raise _Malformed(f"schema: write riadok {i}: lane/run nie je neprázdny reťazec")
                if not isinstance(row[2], dict):
                    raise _Malformed(f"schema: write riadok {i}: rec nie je dict")
                if row[3] is not None and not isinstance(row[3], dict):
                    raise _Malformed(f"schema: write riadok {i}: meta nie je dict")
        elif kind == "save_run":
            if not isinstance(obj, dict) or not isinstance(obj.get("id"), str) or not obj.get("id"):
                raise _Malformed("schema: save_run payload nie je dict s neprázdnym id")
        elif kind == "recover":
            if not isinstance(obj, dict):
                raise _Malformed("schema: recover payload nie je dict")
        else:
            raise _Malformed(f"schema: neznámy kind {kind!r}")
        return obj

    def _apply_locked(self, op_id: str, kind: str, obj) -> str:
        """"applied" | "retry" — všetky sqlite3.Error z cieľa sú retry, nikdy karanténa."""
        try:
            if kind == "write":
                rows = [tuple(r) for r in obj]
                result = self.history.write(rows, batch_id=op_id)
                if result is False and getattr(self.history, "disk_paused", False):
                    return "retry"                      # disk-pause: nikdy nepotvrdiť ako aplikované
                return "applied"
            if kind == "save_run":
                result = self.history.save_run(obj)
                if result is False:
                    return "retry"
                return "applied"
            # recover marker
            try:
                self.history._finish_interrupted(force=True)  # noqa: SLF001 - receipt-based replay
            except _DiskGuardRetry as e:
                self.errors += 1
                self.last_error = f"recover {op_id[:8]}: {e}"
                log.warning("ArchiveWriter: forced recovery odložená disk-guardom, marker ostáva pending: %s", e)
                return "retry"
            self._recovered = True
            return "applied"
        except sqlite3.Error as e:
            self.errors += 1
            self.last_error = f"{kind} {op_id[:8]}: {e}"
            log.warning("ArchiveWriter: história nedostupná, operácia %s ostáva v outboute: %s", op_id[:8], e)
            return "retry"
        except (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError) as e:
            # Po decode-validácii sem padne len chyba väzieb histórie nad validným payload;
            # deterministická chyba by blokovala frontu navždy → karanténa cez _Malformed cestu.
            # (sqlite3.Error vyššie má prednosť: trigger/IntegrityError sa RETRY-uje.)
            raise _Malformed(f"{type(e).__name__}: {e}") from e

    def _quarantine_locked(self, seq: int, op_id: str, kind: str, payload: str, exc: BaseException) -> bool:
        """INSERT karantény + DELETE pending v JEDNEJ transakcii; False = nič sa nestratilo."""
        reason = f"{type(exc).__name__}: {exc}"
        try:
            self._con.execute("BEGIN IMMEDIATE")
            self._con.execute(
                "INSERT OR IGNORE INTO archive_quarantine (op_id, kind, payload, reason, quarantined_at)"
                " VALUES (?,?,?,?,?)", (op_id, kind, payload, reason, self._clock()))
            self._con.execute("DELETE FROM archive_pending WHERE seq = ?", (seq,))
            self._con.execute("COMMIT")
        except (sqlite3.Error, OSError) as e:
            try:
                if self._con.in_transaction:
                    self._con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            self.errors += 1
            self.last_error = f"karanténa zlyhala (seq={seq}, {kind}): {e}"
            log.warning("ArchiveWriter: karanténa zlyhala, pending riadok seq=%s ostáva: %s", seq, e)
            return False
        self.errors += 1
        self._quarantined += 1
        self.last_error = f"operácia {op_id[:8]} v karanténe: {reason}"
        log.critical("HISTÓRIA NEZAPÍSANÁ: operácia %s presunutá do karantény: %s", op_id[:8], reason)
        return True
