"""Poradová fronta zápisov do archívu Inspectora. Každý zápis má vlastné UUID.

Z fronty sa odstraňuje až po potvrdení cieľa. Po páde medzi zápisom a odstránením
sa dávka rozpozná podľa `history_replays`; `save_run` opakuje ten istý upsert.
Štartovací marker uzavrie predošlý beh až po všetkých starších zápisoch.

Pri nedostupnej fronte ostanú operácie v pamäti v poradí prijatia; vtedy musí
producent pozastaviť nové hľadanie. Poškodené dáta sa uchovajú v karanténe.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import shutil
import os
import sqlite3
import threading
import time
import uuid

from .arb_history import _DiskGuardRetry

log = logging.getLogger("surebet.inspector")


class ArchiveLockError(RuntimeError):
    """Druhý writer na tej istej pending ceste: ownership neistá → odmietni štart pred markerom."""

class ArchiveMutationBlocked(RuntimeError):
    """RAM admission: writer drží len RAM payloady (ram_pending>0) — nová mutácia archívu
    (profil/compare/promote/rollback/clear/incorrect-match) by len rástla volatilná fronta.
    HTTP vrstva mapuje len túto výnimku na 409; clear ju musí hádzať aj na blocked backlog."""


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
        # Jediný zdroj rezervy: `history.min_free_mb`. Pending meria voľné miesto
        # na VLASTNOM zväzku (pending_path), suma je tá istá.
        self._reserve_paused = False
        self._lock = threading.RLock()
        self._closed = False
        self._ram: dict = {}                          # op_id -> (kind, serialized_payload), poradie vloženia = FIFO
        self._marker_registered = False
        self._marker_op_id: str | None = None          # startup marker z hold_recovery/_ensure_marker
        self._recovery_held = False                    # startup gate (pozri hold_recovery)
        self._gate_seq = 0                             # seq maximá pri gate: prior rady ≤ gate_seq
        self._gate_seq_lazy = False                    # marker len v RAM pri gate: hranicu odvodiť z jeho seq po promocí
        self._gate_ram: frozenset = frozenset()         # op_ids prítomné v RAM pri gate (prior proces)
        self._before_recovery: set = set()              # op_ids terminálov originálnej transakcie (za gate)
        self._recovered = False
        self.errors = 0
        self.last_error: str | None = None
        self._quarantined: int | None = None   # None = ešte nikdy neoverené (bez spojenia)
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
        if self._reserve_ok_locked():
            try:
                self._con = _connect(pending_path, timeout)
                self._quarantined = self._con.execute(
                    "SELECT COUNT(*) FROM archive_quarantine").fetchone()[0]
            except (sqlite3.Error, OSError) as e:          # nedostupná pending DB ≠ spadnutý štart
                self._db_error = f"pending DB nedostupná: {e}"
                self.last_error = self._db_error
                self.errors += 1
                self._con = None
        else:
            self._db_error = f"pending DB: rezerva disku ({self._reserve_mb():g} MB) na {os.path.dirname(os.path.abspath(pending_path))}"
            self.last_error = self._db_error
            self.errors += 1

    def _reserve_mb(self) -> float:
        return float(getattr(self.history, "min_free_mb", 0.0) or 0.0)

    def _reserve_state(self) -> tuple[bool, float | None]:
        """(paused, free_bytes|None) — ČISTÉ čítanie FS, bez zápisu do stavu ani DB
        pripojenia. Zdroj pravdy na write ceste aj v health (idle nesmie zastarať)."""
        need = self._reserve_mb()
        if not need:
            return False, None
        folder = os.path.dirname(os.path.abspath(self.pending_path))
        try:
            free = shutil.disk_usage(folder).free
        except OSError:
            return True, 0
        return free < need * 1024**2, free

    def _reserve_ok_locked(self) -> bool:
        """Write brána: pod rezervou ŽIADNY zápis do pending DB
        (init/INSERT/quarantine/ACK DELETE — WAL DELETE môže pridať rámce)."""
        paused, _free = self._reserve_state()
        self._reserve_paused = paused
        if paused:
            need = self._reserve_mb()
            folder = os.path.dirname(os.path.abspath(self.pending_path))
            self._db_error = f"pending DB: rezerva disku ({need:g} MB) na {folder}"
            self.last_error = self._db_error
        elif self._db_error and "rezerva disku" in self._db_error:
            self._db_error = None
        return not paused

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

    def clear(self, lanes: list[str]) -> int:
        # Rovnaký zámok ako submit/replay: medzi dôkazom prázdnej fronty a DELETE
        # sa iný zápis nesmie potvrdiť a vzápätí nechtiac zmazať.
        with self._lock:
            if self._closed or self._con is None:
                raise ArchiveMutationBlocked("Frontu archívu nemožno overiť; história sa nezmazala.")
            try:
                pending = self._con.execute("SELECT 1 FROM archive_pending LIMIT 1").fetchone()
            except sqlite3.Error as exc:
                raise ArchiveMutationBlocked("Frontu archívu nemožno overiť; história sa nezmazala.") from exc
            if pending or self._ram:
                raise ArchiveMutationBlocked("Archív má nespracované zápisy; história sa nezmazala.")
            return self.history.clear(lanes)

    # -- pozorovateľný stav -------------------------------------------------
    @property
    def degraded(self) -> bool:
        with self._lock:
            pending = self._pending_count_locked()
            return bool(self._ram or self._db_error or pending is None or pending) \
                or bool(getattr(self.history, "disk_paused", False)) or self._reserve_state()[0]

    @property
    def pending(self) -> int | None:
        return self.pending_count()

    def pending_count(self) -> int | None:
        with self._lock:
            return self._pending_count_locked()

    def _pending_count_locked(self) -> int | None:
        """RAM + DB COUNT; VŽDY None ak spojenie chýba (RAM je len známa dolná
        hranica — `ram_pending` ju nesie). Neznáme NIE je 0."""
        if self._con is None:
            return None
        n = len(self._ram)
        try:
            return n + self._con.execute("SELECT COUNT(*) FROM archive_pending").fetchone()[0]
        except sqlite3.Error as e:
            self._db_error = f"pending DB: {e}"
            return None

    @property
    def ram_pending(self) -> int:
        """Počet len-RAM operácií bez COUNT(*) — lacná cesta pre gate kontroly."""
        with self._lock:
            return len(self._ram)

    @contextlib.contextmanager
    def admission(self, what: str = "mutácia archívu"):
        """Atomická RAM admission: kým volajúci drží tento guard (writer._lock),
        žiadny _submit/flush/recover zápis nemôže flipnúť RAM — kontrola ram==0
        a efekty volajúceho sú voči flipu atomické. Volajúci drží ArbSearch._lock
        (hierarchia Arb → writer); vnútri patria len lokálne efekty, žiadna pomalá
        sieťová práca. Lokálna rezerva sa kontroluje pred yieldom; neskorší
        diskový pokles po admission nemení už prijatý efekt (outbox ho zachová
        na replay). Nečitateľný/stopped stav = fail-closed."""
        with self._lock:
            if self._closed or self._lock_error is not None or self._con is None or self._ram:
                raise ArchiveMutationBlocked(
                    f"archív len v RAM (dvojitá porucha) — {what} odmietnuté, kým sa RAM nedrainuje/perzistuje")
            if self._reserve_state()[0] or not self._reserve_ok_locked():
                raise ArchiveMutationBlocked(
                    f"archív nemá lokálnu diskovú rezervu — {what} odmietnuté, kým sa miesto neuvoľní")
            yield

    @property
    def status(self) -> str:
        return self.health()["status"]

    def health(self) -> dict:
        """LEN ČÍTANIE: čerstvé potvrdenie rezervy (`_reserve_state`), žiadny reconnect
        ani zápis. Neznámy počet (pending/db_pending=None) nikdy nie je `ok`."""
        with self._lock:
            pending = self._pending_count_locked()
            paused, free_bytes = self._reserve_state()
            db_pending = None if pending is None else pending - len(self._ram)
            durable = self._con is not None and not self._ram and pending is not None
            if (self._quarantined or self._ram or self._lock_error
                    or self._quarantined is None):
                status = "failed"       # karanténa/RAM-only/neoverená karanténa/vlastníctvo neisté
            elif pending is None or paused or pending or self._recovery_held or self._db_error or getattr(self.history, "disk_paused", False):
                status = "degraded"     # neznáme (None) ≠ 0; rezerva potvrdená čítaním FS
            else:
                status = "ok"
            return {"status": status, "pending": pending, "pending_count": pending,
                    "ram_pending": len(self._ram), "db_pending": db_pending,
                    "counts_known": pending is not None and self._quarantined is not None,
                    "reserve_paused": paused,
                    "disk_free_mb": None if free_bytes is None else round(free_bytes / 1024**2, 1),
                    "min_free_mb": self._reserve_mb(),
                    "quarantined": self._quarantined, "durable": durable,
                    "degraded": status != "ok", "last_error": self.last_error,
                    "errors": self.errors, "recovered": self._recovered,
                    "closed": self._closed, "lock_error": self._lock_error, "recovery_held": self._recovery_held,
                    "lock_owned": self._lock_fd is not None,
                    "written": getattr(self.history, "written", None),
                    "skipped": getattr(self.history, "skipped", None)}

    # -- verejné API ---------------------------------------------------------
    def write(self, rows, *, batch_id=None, before_recovery: bool = False) -> bool:
        """Drop-in voči `ArbHistory.write`. True = aplikované teraz; False = v outboute.
        `before_recovery=True`: terminál originálnej transakcie — nikdy sám
        neregistruje marker a v gated drenáži môže predbehnúť čakaný marker."""
        if not rows:
            return False
        return self._submit(batch_id or uuid.uuid4().hex, "write", rows, before_recovery=before_recovery)

    def enqueue_terminal(self, rows, *, batch_id: str) -> bool:
        """Pod admission prijmi koniec do FIFO ešte pred zánikom živej epizódy.
        True = v pending DB, False = len v RAM. Ani jeden výsledok nie je ACK."""
        payload = _canonical(rows)
        with self._lock:
            self._ensure_open()
            try:
                return self._enqueue_locked(batch_id, "write", payload)
            except (OSError, sqlite3.Error) as exc:
                # Aj pri neistom výsledku prijatia musí zostať poradie a RAM gate.
                self._ram.setdefault(batch_id, ("write", payload))
                self.errors += 1
                self.last_error = f"pending terminal: {type(exc).__name__}"
                return False

    def finish_terminal(self, batch_id: str) -> bool:
        """Dokonči už prijatú dávku v tej istej admission, pred štartovacím markerom."""
        with self._lock:
            self._ensure_open()
            if self._con is None or not self._is_pending_locked(batch_id):
                return False
            return self._finish_submission_locked(batch_id, before_recovery=True)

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

    def hold_recovery(self) -> None:
        """Startup-only gate: OKAMŽITE zaregistruje recovery marker (sekvencia
        hneď za prior riadkami predošlého procesu) a snapshotne prior hranicu
        (max DB seq + RAM op_ids). Kým gate drží: drain aplikuje len prior
        riadky (≤ hranica; obnoviteľné RAM) a `before_recovery` terminály;
        VŠETKY `recover` riadky a post-gate obyčajné zápisy ostávajú pending
        (nové admissions fail-closed do fronty, nikdy pred korektným markerom).
        Volá `__main__` PRED akýmkoľvek drenážou; uvoľní až keď journal probe
        nepotvrdí nearchivovaný intent (review stage gate nedrží)."""
        with self._lock:
            self._ensure_open()
            if self._recovery_held:
                return
            max_seq = 0
            if self._con is not None:
                try:
                    r = self._con.execute("SELECT COALESCE(MAX(seq),0) FROM archive_pending").fetchone()
                    max_seq = int(r[0]) if r else 0
                except sqlite3.Error:
                    max_seq = 0
            self._gate_seq = max_seq
            self._gate_ram = frozenset(self._ram)
            self._recovery_held = True
            self._marker_registered = True
            marker_id = uuid.uuid4().hex
            self._marker_op_id = marker_id
            self._enqueue_locked(marker_id, "recover", _canonical({"at": self._clock()}))
            if marker_id in self._ram:
                self._gate_seq_lazy = True

    def release_recovery(self) -> None:
        """Uvoľní startup gate; ďalší flush/recover aplikuje v sekvencii:
        prior → terminál (už aplikovaný za gate) → marker → post-gate zápisy."""
        with self._lock:
            self._recovery_held = False
            self._gate_seq = 0
            self._gate_seq_lazy = False
            self._gate_ram = frozenset()

    @property
    def recovery_held(self) -> bool:
        with self._lock:
            return self._recovery_held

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
            marker_id = uuid.uuid4().hex
            self._marker_op_id = marker_id
            self._enqueue_locked(marker_id, "recover", _canonical({"at": self._clock()}))

    def _submit(self, op_id: str, kind: str, payload_obj, *, before_recovery: bool = False) -> bool:
        canonical = _canonical(payload_obj)             # programátorská chyba: raise hneď, bez queue
        with self._lock:
            self._ensure_open()
            if not before_recovery:
                self._ensure_marker_locked()
            self._enqueue_locked(op_id, kind, canonical)
            return self._finish_submission_locked(op_id, before_recovery=before_recovery)

    def _finish_submission_locked(self, op_id: str, *, before_recovery: bool) -> bool:
        if before_recovery and self._recovery_held:
            self._before_recovery.add(op_id)
        try:
            self._drain_locked()
            return not self._is_pending_locked(op_id) and not self._is_quarantined_locked(op_id)
        finally:
            self._before_recovery.discard(op_id)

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
        if self._con is not None and self._reserve_ok_locked():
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
        if not self._reserve_ok_locked():
            return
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
        (cap), ale drain vtedy musí aplikovať už perzistovaný prefix pred novšími ops.
        Promocí je gate-nezávislá (inak RAM marker/post-gate op terminálne
        blokuje flush aj pri zdravej DB a terminál za nimi nikdy nevstúpi do
        sekvencie); startup gate fence-uje LEN aplikáciu v _drain_locked."""
        if not self._reserve_ok_locked():
            return False
        if self._con is None:
            self._reconnect_locked()
        if self._con is None or not self._ram:
            return not self._ram
        promoted = 0
        while self._ram and promoted < limit:
            if not self._reserve_ok_locked():   # rezerva sa môže preklopiť aj vnútri 8
                return False
            op_id = next(iter(self._ram))
            kind, payload = self._ram[op_id]
            try:
                inserted = self._con.execute(
                    "INSERT INTO archive_pending (op_id, kind, payload, created_at) VALUES (?,?,?,?)"
                    " ON CONFLICT(op_id) DO NOTHING", (op_id, kind, payload, self._clock()))
                # Rezerva mohla pri opakovaní klesnúť pred kontrolou UUID.
                # Staršiu pozíciu ponechaj len pre presne tú istú operáciu.
                if not inserted.rowcount and self._con.execute(
                        "SELECT kind, payload FROM archive_pending WHERE op_id=?", (op_id,)
                ).fetchone() != (kind, payload):
                    raise sqlite3.IntegrityError("nezhodná dávka v RAM a pending DB")
            except (sqlite3.Error, OSError) as e:
                # INSERT prvej (najstaršej) RAM op zlyhal: novšie nesmú predbehnúť
                self._db_error = f"pending DB zápis zlyhal: {e}"
                self.last_error = self._db_error
                self.errors += 1
                self._drop_con_locked()
                return False
            del self._ram[op_id]
            if self._gate_seq_lazy and op_id == self._marker_op_id:
                self._derive_gate_seq_locked()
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
        cursor = 0                       # seq-kurzor: marker na čele fronty nikdy nevyhladuje riadky za ním
        seen = 0
        while done < DRAIN_LIMIT:
            try:
                rows = self._con.execute(
                    "SELECT seq, op_id, kind, payload FROM archive_pending WHERE seq > ? ORDER BY seq LIMIT ?",
                    (cursor, DRAIN_LIMIT + seen)).fetchall()
            except (sqlite3.Error, OSError) as e:
                self._db_error = f"pending DB čítanie zlyhalo: {e}"
                self.last_error = self._db_error
                self.errors += 1
                self._drop_con_locked()
                return False
            if not rows:
                return not self._ram
            pass_start = done
            pass_seen = seen
            for seq, op_id, kind, payload in rows:
                cursor = seq
                seen += 1
                if done >= DRAIN_LIMIT:
                    break
                if self._gated_skip_locked(seq, op_id, kind):
                    continue                     # gated: marker/post-gate ostáva pending, terminály/prior idú ďalej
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
                if not self._reserve_ok_locked():
                    return False            # WAL DELETE môže pridať rámce; riadok ostáva, replay je idempotentný (receipt)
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
            if done == pass_start and seen == pass_seen:
                break                            # len preskočené riadky: žiadny ďalší pokrok možný
        return False if (ram_blocked or self._is_any_pending_locked()) else not self._ram

    def _derive_gate_seq_locked(self) -> None:
        """Lazy hranica (marker len v RAM pri gate, DB nedohoditeľná):
        po perzistovaní startup markeru je jeho seq nová prior hranica —
        všetko s menším seq (vrátane preexistujúcich pending riadkov,
        ktoré pri _con=None neboli klasifikovateľné) je prior."""
        if not self._gate_seq_lazy or not self._marker_op_id or self._con is None:
            return
        try:
            row = self._con.execute("SELECT seq FROM archive_pending WHERE op_id = ?",
                                    (self._marker_op_id,)).fetchone()
        except sqlite3.Error:
            return
        if row is not None:
            self._gate_seq = int(row[0]) - 1
            self._gate_seq_lazy = False

    def _gated_skip_locked(self, seq: int, op_id: str, kind: str) -> bool:
        """True = riadok sa počas startup gate NEaplikuje (ostáva v sekvencii).
        `before_recovery` terminály poznáme podľa `_before_recovery` množiny;
        ostatné riadky za prior hranicou (post-gate admissions) čakajú na marker."""
        if not self._recovery_held:
            return False
        if kind == "recover":
            return True
        if op_id in getattr(self, "_before_recovery", frozenset()):
            return False
        if op_id in self._gate_ram:
            return False
        if self._gate_seq_lazy:
            # Hranica ešte neukotvená (marker v RAM): DB riadok s seq menším
            # než budúci marker seq je prior — ale bez marker seq nevieme;
            # povolené RAM prior/terminály už zachytíme vyššie. DB riadky
            # bez kotvy POVAŽUJEME za prior (sú preexistujúce, vznikli pred
            # reconnectom — po perzistovaní markeru sa hranica derivuje).
            return False
        return seq > self._gate_seq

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
        if not self._reserve_ok_locked():
            return False                    # zápis do karantény čaká na miesto nad rezervou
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
        self._quarantined = (self._quarantined or 0) + 1   # INSERT práve prešiel: počet je overený
        self.last_error = f"operácia {op_id[:8]} v karanténe: {reason}"
        log.critical("HISTÓRIA NEZAPÍSANÁ: operácia %s presunutá do karantény: %s", op_id[:8], reason)
        return True
