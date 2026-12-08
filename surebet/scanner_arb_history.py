"""Trvalý záznam výpočtu pred publikačným filtrom. Nie je zdrojom aktuálnych tipov."""
from __future__ import annotations

import atexit
import json
import logging
import os
import sqlite3
import threading
import math
import time
import shutil
import uuid
from pathlib import Path

from .inspector.arb_history import ArbHistory, group_key
from .inspector.history import MIN_FREE_MB
from .publication import native_fields


def _row(sb):
    ev = sb.event
    return {'key': sb.key, 'market': sb.market, 'profit': sb.profit_pct, 'stake': sb.total_stake,
            'event': {'id': ev.id, 'home': ev.home, 'away': ev.away, 'sport': ev.sport,
                      'league': ev.league, 'start': ev.start.timestamp() if ev.start is not None else None, 'live': ev.live},
            'legs': [{'bookmaker': leg.bookmaker, 'outcome': leg.outcome, 'price': leg.price,
                      'stake': leg.stake, 'updated': leg.updated, **native_fields(leg)} for leg in sb.legs],
            'klass': sb.klass, 'identity_verified': bool(sb.identity_verified),
            'identity_provisional': not sb.identity_verified, 'settlement': sb.settlement,
            'actionable': False}


class HistorySink:
    """Výpadok zdieľanej DB nesmie meniť rozhodnutie o publikácii. Fronta patrí iba Scanneru."""

    _POISON = (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError)
    _BIND_POISON = (sqlite3.InterfaceError, sqlite3.ProgrammingError)
    VOLATILE_MAX_BATCHES = 64      # tvrdá hranica RAM fronty pre súčasne prijaté LIVE+PRE

    @staticmethod
    def _effective_min_free_mb(value):
        """Poradie účinnosti: explicitný parameter sinku > zdieľaný Inspector default MIN_FREE_MB.
        Žiadne env/CLI knob navyše: produkčný Inspector si rezervu 1024 MB nastavuje sám cez --min-free-mb,
        scanner bez explicitnej hodnoty používa konzervatívnych 5120 MB. NaN/nekonečno/záporné/bool = chyba."""
        if value is None:
            return float(MIN_FREE_MB)
        if isinstance(value, bool):
            raise ValueError(f"min_free_mb musí byť nezáporné číslo, nie bool: {value!r}")
        try:
            effective = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"min_free_mb musí byť nezáporné číslo: {value!r}") from exc
        if not math.isfinite(effective) or effective < 0:
            raise ValueError(f"min_free_mb musí byť konečné a nezáporné: {value!r}")
        return effective

    def __init__(self, path, spool, run, *, min_free_mb=None, disk_free=None):
        self.path, self.spool, self.run = path, Path(spool), run
        self.min_free_mb = self._effective_min_free_mb(min_free_mb)
        self.db = self.queue = None
        self.recovered = False
        self._disk_free = disk_free or (lambda d: shutil.disk_usage(d).free)
        self.lost_batches = self.lost_rows = 0
        self._volatile = []            # [(batch, payload, n_rows)] FIFO: prijaté, ešte nie trvalé
        self._last_error = None
        self._lock = threading.RLock()
        self._closed = False

    def _reserve_ok_for(self, dirpath, extra_bytes=0):
        """True = mutácia na danom FS nesmie zjesť chránenú rezervu.
        Neplatné voľné miesto (chyba/NaN/záporné) = pauza, nie povolenie."""
        if not self.min_free_mb:
            return True
        try:
            free = float(self._disk_free(dirpath))
            extra = max(0.0, float(extra_bytes))
        except (OSError, ValueError, TypeError, OverflowError):
            return False
        if not math.isfinite(free) or free < 0 or not math.isfinite(extra):
            return False
        return free - extra >= self.min_free_mb * 1024**2

    def _reserve_ok(self, extra_bytes=0):
        return self._reserve_ok_for(os.path.dirname(os.path.abspath(self.spool)), extra_bytes)

    def _history_reserve_ok(self, extra_bytes=0):
        return self._reserve_ok_for(os.path.dirname(os.path.abspath(self.path)), extra_bytes)

    def _queue(self):
        if self._closed:
            raise sqlite3.ProgrammingError("História Scanneru je zatvorená")
        if self.queue is None:
            if not self._reserve_ok():
                raise OSError("disk_paused: spool init odložený, kým je disk pod rezervou")
            con = sqlite3.connect(self.spool, timeout=0.1, isolation_level=None, check_same_thread=False)
            try:
                con.execute("PRAGMA busy_timeout = 100")
                con.execute("PRAGMA synchronous = FULL")      # pred prvým DDL: commit prežije výpadok napájania
                try:
                    con.execute("PRAGMA journal_mode = WAL")
                except sqlite3.OperationalError:
                    pass
                con.execute("CREATE TABLE IF NOT EXISTS pending (batch TEXT UNIQUE NOT NULL, payload TEXT NOT NULL)")
                con.execute("CREATE TABLE IF NOT EXISTS quarantine (batch TEXT PRIMARY KEY, payload TEXT NOT NULL,"
                            " reason TEXT NOT NULL, quarantined_at REAL NOT NULL DEFAULT 0)")
            except BaseException:
                con.close()
                raise
            self.queue = con
        return self.queue

    def _recover(self):
        if not self.recovered:
            if not self._history_reserve_ok():
                raise OSError("disk_paused: recovery odložená, kým je disk pod rezervou")
            self._ensure_db_locked()._finish_interrupted()
            self.recovered = True
            if not self._volatile:
                self._last_error = None

    # -- admission / health (volá producent pred novým skenom) ---------------
    @property
    def volatile_count(self):
        with self._lock:
            return len(self._volatile)

    def can_admit_scan(self):
        """Fail-closed brána pred novým skenom. Najprv skúsi ohraničenú obnovu
        (persist volatile FIFO + replay spoolu); ak po pokuse ostane ČOJKOĽVEK
        v RAM, nový sken sa nepustí — žiadne ďalšie dávky za nedokončenou prácou."""
        with self._lock:
            if self._closed:
                return False
            try:
                self._drain_locked()
            except (sqlite3.Error, OSError, ValueError, RecursionError) as exc:
                self._last_error = str(exc)
            return not self._volatile

    def health(self):
        """Read-only: žiadne init, žiadne zápisy. Spool stav je trojhodnotový:
        0 = dokázane prázdny (súbor neexistuje alebo queue hlási 0), >0 = backlog,
        None = neznámy (queue dole a súbor existuje / chyba čítania) → NIKDY ok."""
        with self._lock:
            volatile_batches = len(self._volatile)
            volatile_rows = sum(n for _, _, n in self._volatile)
            quarantined = None
            spool_pending = None
            if self.queue is not None:
                try:
                    spool_pending = self.queue.execute("SELECT COUNT(*) FROM pending").fetchone()[0]
                    quarantined = self.queue.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0]
                except sqlite3.Error:
                    spool_pending = quarantined = None
            elif not self.spool.exists():
                spool_pending = 0
                quarantined = 0
            archive_ok, spool_ok = self._history_reserve_ok(), self._reserve_ok()
            durable = not volatile_batches and spool_pending == 0 and not quarantined and not self.lost_batches
            if self._closed or quarantined or self.lost_batches or spool_pending is None:
                status = "failed"
            elif volatile_batches or spool_pending or self._last_error or not (archive_ok and spool_ok):
                status = "failed" if volatile_batches else "degraded"
            else:
                status = "ok"
            return {"status": status, "durable": durable,
                    "min_free_mb": self.min_free_mb,
                    "reserve_ok": archive_ok and spool_ok,
                    "history_reserve_ok": archive_ok, "spool_reserve_ok": spool_ok,
                    "volatile_bytes": sum(len(payload) for _, payload, _ in self._volatile),
                    "volatile_batches": volatile_batches, "volatile_rows": volatile_rows,
                    "at_risk_batches": volatile_batches, "at_risk_rows": volatile_rows,
                    "spool_pending_batches": spool_pending, "quarantined_batches": quarantined,
                    "known_lost_batches": self.lost_batches, "known_lost_rows": self.lost_rows,
                    "recovered": self.recovered, "closed": self._closed,
                    "last_error": self._last_error}

    def write(self, rows):
        """Nikdy nespôsobí rozhodnutie o publikácii ani výnimku volajúcemu.
        Dávka sa serializuje raz (immutable payload) a ide do FIFO; perzistencia
        a replay prebiehajú v poradí. Bez trvalého úložiska ostáva volatile —
        producent to vidí cez can_admit_scan()/health(); prijatá dávka ostáva v RAM, kým ju drain nepotvrdí."""
        with self._lock:
            if not rows:
                try:
                    self._drain_locked()
                except (sqlite3.Error, OSError, ValueError):
                    pass
                return
            batch = uuid.uuid4().hex
            try:
                # JSON escapes keep malformed Unicode representable in SQLite TEXT quarantine.
                payload = json.dumps(rows, allow_nan=False)
            except (ValueError, TypeError, RecursionError) as exc:
                self.lost_batches += 1
                self.lost_rows += len(rows)
                self._last_error = f"serializácia dávky {batch}: {exc}"
                logging.getLogger(__name__).critical("HISTÓRIA NEZAPÍSANÁ: dávka %s, %d zmien; zlyhala aj %s: %s",
                                                     batch, len(rows), self.spool, exc)
                return
            if self._closed or len(self._volatile) >= self.VOLATILE_MAX_BATCHES:
                self.lost_batches += 1
                self.lost_rows += len(rows)
                self._last_error = f"dávka {batch} odmietnutá: {'zatvorený sink' if self._closed else 'volatile FIFO plná'}"
                if self._closed:
                    logging.getLogger(__name__).critical(
                        "HISTÓRIA NEZAPÍSANÁ: dávka zatvoreného sinku, %d zmien sa zahadzuje", len(rows))
                else:
                    logging.getLogger(__name__).critical(
                        "HISTÓRIA NEZAPÍSANÁ: dávka %s, %d zmien odmietnutá (%s); známa strata, sken pokračuje",
                        batch, len(rows), self._last_error)
                return
            self._volatile.append((batch, payload, len(rows)))
            try:
                self._drain_locked()
            except (sqlite3.Error, OSError, ValueError, RecursionError) as exc:
                self._last_error = str(exc)
                logging.getLogger(__name__).critical(
                    "HISTÓRIA NEZAPÍSANÁ: dávka %s, %d zmien ostáva len v RAM (at-risk, %d dávok); "
                    "nové skeny blokuje scan_admissible(): %s", batch, len(rows), len(self._volatile), exc)
            if self._volatile and self._volatile[0][0] == batch:
                logging.getLogger(__name__).critical(
                    "HISTÓRIA NEZAPÍSANÁ: dávka %s, %d zmien NEULOŽENÁ trvalo (RAM-only, at-risk); "
                    "known_lost=%d/%d, volatile=%d dávok; recovery pri uvoľnení miesta/úložiska",
                    batch, len(rows), self.lost_batches, self.lost_rows, len(self._volatile))

    # -- interné: FIFO persist -> spool replay -> priamy zápis -------------------
    def _earlier_pending_gone(self, q, batch):
        return q.execute("SELECT 1 FROM pending WHERE rowid < (SELECT rowid FROM pending WHERE batch=?) LIMIT 1",
                         (batch,)).fetchone() is None
    def _ensure_db_locked(self):
        if self.db is None:
            if not self._history_reserve_ok():
                raise OSError("disk_paused: init histórie odložený, kým je disk pod rezervou")
            self.db = ArbHistory(self.path, producer='scanner', timeout=0.1, defer_recovery=True,
                                 min_free_mb=self.min_free_mb)
        return self.db

    def _spool_proven_empty_locked(self):
        """True len keď je spool dokázane prázdny: súbor neexistuje, alebo otvorená
        queue bez jediného pending riadku (ohraničený SELECT 1 ... LIMIT 1, nie COUNT).
        Existujúci neznámy spool (queue dole / chyba čítania) nikdy nie je dôkaz."""
        if self.queue is not None:
            try:
                return self.queue.execute("SELECT 1 FROM pending LIMIT 1").fetchone() is None
            except sqlite3.Error:
                return False
        return not self.spool.exists()

    def _pending_count_locked(self):
        if self.queue is None:
            return 0 if not self.spool.exists() else -1
        try:
            return self.queue.execute("SELECT COUNT(*) FROM pending").fetchone()[0]
        except sqlite3.Error:
            return -1

    def _drain_locked(self):
        self._persist_volatile_locked()
        if self._volatile:
            return                       # ešte nie je kam bezpečne zapísať novšie
        db = self._ensure_db_locked()
        # spool replay (ohraničených 8 na volanie, staré pred novým)
        if self.queue is not None or self.spool.exists():
            q = self._queue()
            for batch, payload in q.execute("SELECT batch,payload FROM pending ORDER BY rowid LIMIT 8").fetchall():
                try:
                    saved = json.loads(payload)
                    saved_run = self._validate_replay(saved)
                except (*self._POISON, RecursionError) as exc:
                    self._quarantine_locked(batch, payload, exc)
                    continue
                # Recovery nie je vlastnosť payloadu. Jej chyba nesmie označiť dávku za poškodenú.
                if saved_run == self.run and not self.recovered and self._earlier_pending_gone(q, batch):
                    self._recover()
                try:
                    db.write(saved, batch_id=batch)
                except self._BIND_POISON as exc:
                    self._quarantine_locked(batch, payload, exc)
                    continue
                except sqlite3.Error:
                    raise
                except self._POISON as exc:
                    self._quarantine_locked(batch, payload, exc)
                    continue
                if not self._reserve_ok():
                    raise OSError("disk_paused: ACK spoolu odložené, kým je disk pod rezervou")
                q.execute("DELETE FROM pending WHERE batch=?", (batch,))
            if q.execute("SELECT 1 FROM pending LIMIT 1").fetchone():
                return
        if not self.recovered:
            self._recover()
        self._last_error = None  # FIFO aj recovery prešli, nejde o aktívnu poruchu

    def _persist_volatile_locked(self):
        """FIFO strict: najprv archív priamo (len ak je spool dokázane prázdny a
        archív/rezerva dovoľujú), inak spool pod jeho rezervou. Prvá chyba zastaví."""
        while self._volatile:
            batch, payload, _n = self._volatile[0]
            if self._spool_proven_empty_locked():
                try:
                    self._recover()
                    saved = json.loads(payload)
                    self._validate_replay(saved)
                    self._ensure_db_locked().write(saved, batch_id=batch)
                    self._volatile.pop(0)
                    continue
                except (sqlite3.Error, OSError, RecursionError, *self._POISON):
                    pass  # Odovzdať pôvodný payload spoolu; iba replay ho môže presunúť do karantény.
            if not self._reserve_ok(len(payload)):
                self._last_error = f"disk_paused: spool odložený pod rezervou (min_free_mb={self.min_free_mb:g})"
                logging.getLogger(__name__).critical(
                    "HISTÓRIA NEZAPÍSANÁ: dávka %s ostáva v RAM odmietnutá REZERVOU disku "
                    "(min_free_mb=%g); at-risk volatile=%d dávok, scan_admissible blokuje ďalšie skeny",
                    batch, self.min_free_mb, len(self._volatile))
                return
            try:
                self._queue().execute("INSERT INTO pending(batch,payload) VALUES (?,?)", (batch, payload))
            except sqlite3.Error:
                self._drop_queue_locked()
                raise
            self._volatile.pop(0)
            logging.getLogger(__name__).warning("História čaká na obnovu: dávka %s v %s", batch, self.spool)

    def _drop_queue_locked(self):
        if self.queue is not None:
            try:
                self.queue.close()
            except sqlite3.Error:
                pass
            self.queue = None

    @staticmethod
    def _validate_replay(saved):
        if not isinstance(saved, list) or not saved:
            raise ValueError(f"payload nie je neprázdny zoznam: {type(saved).__name__}")
        lane = run = None
        for index, row in enumerate(saved):
            if not isinstance(row, list) or len(row) != 4:
                raise ValueError(f"riadok {index} nie je 4-prvkový zoznam")
            row_lane, row_run, rec, meta = row
            if not isinstance(row_lane, str) or not row_lane:
                raise ValueError(f"riadok {index}: lane nie je neprázdny reťazec")
            if not isinstance(row_run, str) or not row_run:
                raise ValueError(f"riadok {index}: run nie je neprázdny reťazec")
            if lane is None:
                lane, run = row_lane, row_run
            elif (row_lane, row_run) != (lane, run):
                raise ValueError(f"riadok {index}: zmiešaný lane/run v dávke")
            if not isinstance(rec, dict) or not isinstance(rec.get('key'), str) or not rec.get('key'):
                raise ValueError(f"riadok {index}: rec.key nie je neprázdny reťazec")
            if meta is not None and not isinstance(meta, dict):
                raise ValueError(f"riadok {index}: meta nie je slovník")
            meta = meta or {}
            for section in ('profile', 'input'):
                value = meta.get(section)
                if value is not None and not isinstance(value, dict):
                    raise ValueError(f"riadok {index}: meta.{section} nie je slovník")
            profile = meta.get('profile') or {}
            for field in ('name', 'digest'):
                if profile.get(field) is not None and not isinstance(profile.get(field), str):
                    raise ValueError(f"riadok {index}: meta.profile.{field} nie je reťazec")
            if profile.get('version') is not None and (
                    isinstance(profile.get('version'), bool) or
                    not isinstance(profile.get('version'), (str, int, float))):
                raise ValueError(f"riadok {index}: meta.profile.version má nepovolený typ")
            if meta.get('config_revision') is not None and (
                    isinstance(meta.get('config_revision'), bool) or
                    not isinstance(meta.get('config_revision'), (str, int, float))):
                raise ValueError(f"riadok {index}: meta.config_revision má nepovolený typ")
            inp = meta.get('input') or {}
            if inp.get('digest') is not None and not isinstance(inp.get('digest'), str):
                raise ValueError(f"riadok {index}: meta.input.digest nie je reťazec")
            if inp.get('seq') is not None and (
                    isinstance(inp.get('seq'), bool) or
                    not isinstance(inp.get('seq'), (str, int, float))):
                raise ValueError(f"riadok {index}: meta.input.seq má nepovolený typ")
        if lane != 'scanner':
            raise ValueError(f"dávka má lane {lane!r}, očakáva sa 'scanner'")
        return run


    def _quarantine_locked(self, batch, payload, exc):
        if not self._reserve_ok():
            raise OSError("disk_paused: karanténa odložená, kým je disk pod rezervou")
        q = self._queue()
        reason = f"{type(exc).__name__}: {exc}"
        try:
            q.execute("BEGIN IMMEDIATE")
            q.execute("INSERT OR IGNORE INTO quarantine(batch,payload,reason,quarantined_at) VALUES (?,?,?,?)",
                      (batch, payload, reason, time.time()))
            q.execute("DELETE FROM pending WHERE batch=?", (batch,))
            q.execute("COMMIT")
        except BaseException:
            try:
                q.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        logging.getLogger(__name__).critical(
            "HISTÓRIA NEZAPÍSANÁ: otrávená dávka %s presunutá do karantény: %s", batch, reason)
    _quarantine = _quarantine_locked

    def close(self, *, force=False):
        """Bez force zatvorí iba po potvrdení prázdnej RAM aj spoolu.
        Nútené ukončenie vyčísli stratu RAM; trvalý backlog ponechá na replay."""
        with self._lock:
            if self._closed:
                return True
            try:
                self._drain_locked()
            except (sqlite3.Error, OSError, ValueError, RecursionError) as exc:
                self._last_error = str(exc)
            pending = self._pending_count_locked()
            if (self._volatile or pending != 0) and not force:
                logging.getLogger(__name__).critical(
                    "HISTÓRIA NEZAPÍSANÁ: close odmietnutý, %d dávok (%d zmien) ostáva v RAM, "
                    "spool_pending=%s; retry po uvoľnení úložiska alebo close(force=True) s explicitnou known-loss",
                    len(self._volatile), sum(n for _, _, n in self._volatile), pending)
                return False
            if self._volatile:
                n_batches = len(self._volatile)
                n_rows = sum(n for _, _, n in self._volatile)
                ids = [b for b, _, _ in self._volatile]
                self.lost_batches += n_batches
                self.lost_rows += n_rows
                self._volatile.clear()
                logging.getLogger(__name__).critical(
                    "HISTÓRIA NEZAPÍSANÁ: close(force) ukončuje sink s %d dávkami (%d zmien) len v RAM — "
                    "známa strata pri vypnutí: %s; known_lost=%d dávok/%d zmien",
                    n_batches, n_rows, ids, self.lost_batches, self.lost_rows)
            self._closed = True
            db, queue = self.db, self.queue
            self.db = self.queue = None
            if db is not None:
                db.close()
            if queue is not None:
                queue.close()
            return True


class ScannerHistory:
    def __init__(self, history, run=None):
        self.history = history
        sink_run = getattr(history, 'run', None)
        if run is not None and sink_run is not None and run != sink_run:
            raise ValueError('run ScannerHistory sa nezhoduje s run HistorySink')
        self.run = run or sink_run or uuid.uuid4().hex
        self.rows = {False: {}, True: {}}          # live -> group_key -> posledný záznam epizódy
        self.lock = threading.Lock()

    def _apply(self, live, confirmed, provisional, at, final):
        rows = {}
        for bets in (provisional, confirmed):
            for sb in bets:
                rec = _row(sb)
                rec['publication_verified'] = bool(bets is confirmed) if final else None
                key = group_key(rec)
                # Pri úplných nohách kľúč nezávisí od zmeny predbežnej triedy na potvrdenú.
                # Fallback už používa pôvodný sb.key; neobaľovať ho znova. group_key()
                # vyžaduje všetkých šesť polí každej nohy a aspoň jednu nohu; inak je
                # kľúčom uzavretý fallback a rec['key'] sa nesmie prepisovať.
                if rec['legs'] and all(all(leg.get(f) for f in
                        ('bookmaker', 'source', 'outcome', 'fixture', 'market_id', 'selection_id'))
                        for leg in rec['legs']):
                    rec['key'] = key
                rows[key] = rec
        with self.lock:
            previous = self.rows[live]
            current = {}
            changes = []

            def prices(row):
                return sorted((l['bookmaker'], l['outcome'], l['price'], l['stake']) for l in row['legs'])

            def unchanged(prior, rec):
                # identity_verified=False pred filtrom je neznáma/ešte neoverená, nikdy
                # nedokazuje stratu overenia z predošlého skenu; settlement je skutočný
                # údaj PRODUCENTA v oboch fázach, jeho zmena nesmie byť potlačená.
                if not final and bool(rec.get('identity_verified')) is False and prior.get('identity_verified'):
                    rec['identity_verified'] = prior['identity_verified']
                    rec['identity_provisional'] = prior.get('identity_provisional')
                elif prior.get('identity_verified') != rec.get('identity_verified'):
                    return False
                if prior.get('identity_provisional') != rec.get('identity_provisional'):
                    if not (not final and not rec.get('identity_verified')
                            and prior.get('identity_verified') and not prior.get('identity_provisional')):
                        return False
                if prior.get('settlement') != rec.get('settlement'):
                    return False
                return prior['profit'] == rec['profit'] and prices(prior) == prices(rec)
            for key, rec in rows.items():
                prior = previous.get(key)
                if prior is not None and prior['state'] != 'active':
                    # Uzavretá epizóda je nemenná. Opätovný nález po ukončení je nový
                    # vlastný výskyt od tohto detected času — aj keď neskorší decided
                    # ho odmietne alebo proces spadne pred rozhodnutím. Bez aktívneho
                    # priora sa identita nededí a nevymýšľa (ostáva, čo nesie sb).
                    rec.update(active_since=at, first_seen=at, last_seen=at, state='active',
                               best_profit=rec['profit'])
                    current[key] = rec
                    changes.append(rec)
                    continue
                if prior is not None and not rec.get('identity_verified') and prior.get('identity_verified'):
                    # API tu nedáva explicitnú revokáciu: predvolené False z provisional
                    # bucketu (final aj pre-gate) neruší pozitívny dôkaz aktívneho priora;
                    # settlement/ceny z bucketu ostanú skutočne pozorované.
                    rec['identity_verified'] = prior['identity_verified']
                    rec['identity_provisional'] = prior.get('identity_provisional')
                if prior is not None and not final and unchanged(prior, rec):
                    # Nerozhodnutý opakovaný sken neruší dôkaz predošlého skenu. Nové ceny
                    # ukladáme hneď; nezmenený nález dostane čas a výsledok v decided().
                    current[key] = prior
                    continue
                since = prior['active_since'] if prior is not None else at
                rec.update(active_since=since, first_seen=since, last_seen=at, state='active')
                rec['best_profit'] = (max(rec['profit'], prior['best_profit'])
                                      if prior is not None and since == prior['active_since'] else rec['profit'])
                current[key] = rec
                changes.append(rec)
            for key, prior in previous.items():
                if key in rows:
                    continue
                if prior['state'] == 'active':
                    reason = ('Po overení a publikačnej kontrole nebola kombinácia potvrdená.' if final
                              else 'Scanner už kombináciu v tomto skene nenašiel.')
                    # Odmietnutie pri final mení iba publication verdikt; pozitívny dôkaz
                    # identity/settlement z predošlého skenu prežíva (prior polia zostávajú).
                    prior = {**prior, 'state': 'invalid', 'invalid_at': at, 'last_seen': at, 'reason': reason,
                             'end_kind': 'rejected' if final else 'ended', 'actionable': False,
                             'publication_verified': False if final else prior.get('publication_verified')}
                    changes.append(prior)
                if final:
                    current[key] = prior
            self.history.write([('scanner', self.run, rec, {}) for rec in changes])
            self.rows[live] = current

    def can_admit_scan(self):
        admit = getattr(self.history, 'can_admit_scan', None)
        return admit() if admit is not None else True

    def health(self):
        health = getattr(self.history, 'health', None)
        return health() if health is not None else None

    def detected(self, live, confirmed, provisional, at):
        self._apply(live, confirmed, provisional, at, False)

    def decided(self, live, confirmed, provisional, at):
        self._apply(live, confirmed, provisional, at, True)


_instance = None
_init_lock = threading.Lock()

def _close_instance():
    # atexit: proces končí, normálne odmietnutie by bolo falošné. Najprv presná správa
    # o stave (vrátane spool backlogu), až potom force — nikdy netvrdiť riadny shutdown
    # pri zahodení obnoviteľných dát.
    if _instance is not None:
        with _instance.lock:
            sink = _instance.history
            health = sink.health() if hasattr(sink, 'health') else {}
            if health.get('volatile_batches') or health.get('spool_pending_batches'):
                logging.getLogger(__name__).critical(
                    "HISTÓRIA NEZAPÍSANÁ: atexit force-close so stavom %s; "
                    "spool backlog je obnoviteľný po reštarte, RAM-only časť je známa strata", health)
            sink.close(force=True)


def _recorder():
    global _instance
    path = os.environ.get('SUREBET_ARB_HISTORY_DB')
    if path and _instance is None:
        with _init_lock:
            if _instance is None:
                run = uuid.uuid4().hex
                _instance = ScannerHistory(HistorySink(path, 'arb-history-pending.sqlite3', run), run)
                atexit.register(_close_instance)
    return _instance


def scan_admissible() -> bool:
    """Brána pred novým skenom: skúsi ohraničenú obnovu; ak ostane čokoľvek v RAM, False.
    Bez nakonfigurovanej histórie (SUREBET_ARB_HISTORY_DB) vždy True."""
    inst = _recorder()
    return True if inst is None else inst.can_admit_scan()


def history_health():
    """Read-only zdravotný stav histórie pre operátora; None bez nakonfigurovanej histórie.
    Nikdy nezapisuje (žiadne init/mutácie)."""
    if _instance is None:
        return None
    return _instance.health()


def detected(live, confirmed, provisional):
    # História nikdy nesmie zmeniť rozhodnutie o publikácii ani zastaviť sken:
    # aj chyba vstupu (napr. neúplný záznam pred bránou) sa len zaloguje.
    try:
        if rec := _recorder():
            rec.detected(live, confirmed, provisional, time.time())
    except Exception:
        logging.getLogger(__name__).exception("HISTÓRIA NEZAPÍSANÁ: detected() zlyhalo; sken pokračuje")


def decided(live, confirmed, provisional):
    try:
        if rec := _recorder():
            rec.decided(live, confirmed, provisional, time.time())
    except Exception:
        logging.getLogger(__name__).exception("HISTÓRIA NEZAPÍSANÁ: decided() zlyhalo; sken pokračuje")
