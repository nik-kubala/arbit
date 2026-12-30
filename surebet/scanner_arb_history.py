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
from .markets import combo_outcomes, parse, role_interval, swapped_key, swapped_outcome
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


def _frame(event, legs):
    """Poradie účastníkov podľa dôkazu každej nohy, nezávislé od ostatných členov kohorty.

    Matcher má dôkaz už pri detected(), skôr než brána nastaví identity_verified.
    Samotné ID trhu/výberu nerozlišujú vždy stranu. Bez dôkazu poradie nehádame.
    """
    from .matcher import EventIdentityProof

    proof = getattr(event, 'identity_proof', None)
    if not isinstance(proof, EventIdentityProof) or not proof.contexts:
        return None
    founder = proof.signatures.get(event.id)
    if not founder or event.orient.get(event.id) != 'same':
        return None
    home, away = [], []
    for leg in legs:
        member = f"{leg['bookmaker']}:{leg['fixture']}"
        sig = proof.signatures.get(member)
        rel = event.orient.get(member)
        if (not sig or member not in proof.native or sig.scope != (leg['bookmaker'], leg['source'])
                or rel not in ('same', 'swapped')
                or sig.sides[0] == sig.sides[1]):
            return None
        sides = sig.sides if rel == 'same' else sig.sides[::-1]
        if not proof.anchor_bridge and (sig.instance != founder.instance or sides != founder.sides):
            return None
        home.append((member, sig.instance, sides[0]))
        away.append((member, sig.instance, sides[1]))
    return tuple(sorted(home)), tuple(sorted(away))


def _opposite_row(rec):
    """Otoč iba archívnu kópiu. Na osi rozdielu sa obracia aj poradie intervalov."""
    from .arbitrage import leg_market

    def supported(key, outcome):
        # swapped_outcome ponecháva aj nerozpoznané roly nezmenené.
        if parse(key).family in ('margin', 'range'):
            return role_interval(outcome) is not None
        if key.startswith('x:'):
            return outcome in (combo_outcomes(key, rec['event'].get('sport')) or ())
        return True

    market = rec['market']
    if market.startswith(('cross_', 'crossot_', 'dnb_')):
        prefix, _, side = market.partition('_')
        if side not in ('home', 'away', 'draw'):
            return None
        opposite = prefix + '_' + swapped_outcome('h2h', side)
    else:
        parts = []
        components = market.split('~')
        for part in components:
            key, sep, outcome = part.partition('=')
            mirrored = swapped_key(key)
            if not parse(key).way or swapped_key(mirrored) != key or (sep and not supported(key, outcome)):
                return None  # neznáme a nekanonické zápisy nemajú jednoznačný spätný obraz
            parts.append(mirrored + sep + swapped_outcome(key, outcome))
        if len(parts) > 1 and parse(components[0].partition('=')[0]).family not in ('totals', 'range'):
            parts.reverse()
        opposite = '~'.join(parts)
    legs = []
    for leg in rec['legs']:
        outcome = leg['outcome']
        key = leg_market(market, outcome)
        if not parse(key).way or not supported(key, outcome):
            return None
        flipped = swapped_outcome(key, outcome)
        if (leg_market(opposite, flipped) != swapped_key(key)
                or swapped_outcome(swapped_key(key), flipped) != outcome):
            return None
        legs.append({**leg, 'outcome': flipped})
    ev = rec['event']
    return {**rec, 'market': opposite, 'legs': legs, 'event': {**ev, 'home': ev['away'], 'away': ev['home']}}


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
        self._forced_close = False
        self._drained_through = None   # (volatile, spool_queue_id, lost): silný dôkaz posledného drain() bez práce
        self._last_error = None
        self._volatile = []            # [(batch, payload, n_rows)] FIFO: prijaté, ešte nie trvalé
        self._proof_invalidated = False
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

    def _invalidate_proof_locked(self):
        self._drained_through = None
        self._proof_invalidated = True

    def _proof_locked(self):
        # queue id zámene po close neruší: podstata je volatile/strata/force.
        return (len(self._volatile), self.lost_batches, self.lost_rows, self._forced_close)

    def _proven_empty_locked(self):
        """Dokázane prázdny sink pre drain(): žiadne volatile, dokázane prázdny spool,
        žiadna karanténa, žiadna známa strata, recovery hotová. Neznámy spool = False."""
        if self._volatile or self.lost_batches or not self.recovered:
            return False
        if not self._spool_proven_empty_locked():
            return False
        if self.queue is not None:
            try:
                return self.queue.execute("SELECT 1 FROM quarantine LIMIT 1").fetchone() is None
            except sqlite3.Error:
                return False
        if self.spool.exists():
            return False
        return True

    def drain(self, deadline=None):
        """Proven-drain handshake pre shutdown: volaj LEN po join oboch producentov.
        Vracia True iba ak je sink dokázane prázdny a bez straty (volatile 0, spool
        dokázane prázdny, karanténa 0, recovered, lost 0, neforced). Úspešný dôkaz
        prežije idempotentné volania; akýkoľvek zápis/strata/force ho ruší a ďalší
        drain musí všetko dokázať znova. Neznámy backlog = False, nikdy True.
        Žiadne zvyšné riziko: po True je prázdny stav rovnaký pri opakovanom volaní."""
        # deadline (monotonic): po ňom žiadna ďalšia dávka backlogged — False, operátor retry-uje.
        with self._lock:
            if self._forced_close:
                return False
            if self.lost_batches:
                return False
            if self._closed:
                # Zatvorený sink: True len s platným dôkazom z drain() pred close.
                return self._drained_through is not None and self._drained_through == self._proof_locked()
            if not self._proof_invalidated and self._drained_through is not None \
                    and self._drained_through == self._proof_locked() and self._proven_empty_locked():
                return True
            try:
                previous_pending = None
                while True:
                    if deadline is not None and time.monotonic() >= deadline:
                        self._invalidate_proof_locked()
                        return False
                    self._drain_locked()
                    if self._volatile:
                        self._invalidate_proof_locked()
                        return False
                    if self.queue is None and not self.spool.exists():
                        break
                    if self._spool_proven_empty_locked():
                        break
                    pending = self._pending_count_locked()
                    if pending < 0:
                        self._invalidate_proof_locked()
                        return False
                    if previous_pending is not None and pending >= previous_pending:
                        # Zero progress (napr. SQLite RAISE(IGNORE) na DELETE): nikdy spin.
                        self._last_error = f"drain: zero progress, pending={pending} sa nemení"
                        self._invalidate_proof_locked()
                        return False
                    previous_pending = pending
            except (sqlite3.Error, OSError, ValueError, RecursionError) as exc:
                self._last_error = str(exc)
                self._invalidate_proof_locked()
                return False
            if not self._proven_empty_locked() or self.lost_batches or self._forced_close:
                self._invalidate_proof_locked()
                return False
            if deadline is not None and time.monotonic() >= deadline:
                # Posledná dávka pretekla cez deadline počas SQLite zápisu: exspirvaný request nesmie dostať success.
                self._last_error = "drain: deadline pretečený po poslednej dávke"
                self._invalidate_proof_locked()
                return False
            self._drained_through = self._proof_locked()
            self._proof_invalidated = False
            return True

    def interrupt_run(self, reason):
        """Shutdown: aktívne epizódy tohto behu → interrupted. Len po dokázanom draine:
        dávka čakajúca v RAM/spoole by po replayi prerušený výskyt znovu oživila."""
        with self._lock:
            if (self._closed or self._forced_close or self._proof_invalidated
                    or self._drained_through != self._proof_locked() or not self._proven_empty_locked()):
                raise RuntimeError("interrupt_run: história nie je dokázane drainovaná")
            if not self._history_reserve_ok():
                raise OSError("disk_paused: prerušenie behu odložené, kým je disk pod rezervou")
            self._ensure_db_locked().interrupt_run(self.run, reason)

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
            self._invalidate_proof_locked()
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
                self._drain_locked(defer_replay_on_transient=True)
            except (sqlite3.Error, OSError, ValueError, RecursionError) as exc:
                self._last_error = str(exc)
                if not self._volatile:
                    logging.getLogger(__name__).warning(
                        "História: spracovanie fronty po uložení dávky %s zlyhalo: %s", batch, exc)
                    return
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

    def _drain_locked(self, *, defer_replay_on_transient=False):
        transient = self._persist_volatile_locked()
        if self._volatile:
            return                       # ešte nie je kam bezpečne zapísať novšie
        if defer_replay_on_transient and transient is not None:
            # Na publikačnej ceste nečakaj druhýkrát na ten istý zámok po FULL commite spoolu.
            self._last_error = transient
            return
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
        archív/rezerva dovoľujú), inak spool pod jeho rezervou. Vráti dôvod prechodného
        zlyhania archívu až po trvalom uložení celej FIFO."""
        transient = None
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
                except (sqlite3.OperationalError, OSError) as exc:
                    transient = str(exc)
                except (sqlite3.Error, RecursionError, *self._POISON):
                    pass  # Odovzdať pôvodný payload spoolu; iba replay ho môže presunúť do karantény.
            if not self._reserve_ok(len(payload)):
                self._last_error = f"disk_paused: spool odložený pod rezervou (min_free_mb={self.min_free_mb:g})"
                logging.getLogger(__name__).critical(
                    "HISTÓRIA NEZAPÍSANÁ: dávka %s ostáva v RAM odmietnutá REZERVOU disku "
                    "(min_free_mb=%g); at-risk volatile=%d dávok, scan_admissible blokuje ďalšie skeny",
                    batch, self.min_free_mb, len(self._volatile))
                return
            try:
                inserted = self._queue().execute("INSERT INTO pending(batch,payload) VALUES (?,?)", (batch, payload))
                if inserted.rowcount != 1:
                    raise sqlite3.OperationalError("spool nepotvrdil zápis dávky")
            except sqlite3.Error:
                self._drop_queue_locked()
                raise
            self._volatile.pop(0)
            logging.getLogger(__name__).warning(
                "História čaká na obnovu: dávka %s v %s%s", batch, self.spool,
                f"; HISTÓRIA NEZAPÍSANÁ do archívu: {transient}" if transient is not None else "")
        return transient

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
        """Bez force zatvorí iba po dokázane prázdnom a bezstratovom stave
        (rovnaká laťka ako drain(): volatile 0, spool dokázane prázdny,
        karanténa 0, recovered, lost 0). Nútené ukončenie vyčísli stratu RAM;
        trvalý backlog ponechá na replay. Po forced close repeat close() vracia
        False — nikdy bezpodmienečné True."""
        with self._lock:
            if self._closed:
                return not self._forced_close and not self.lost_batches and self._drained_through is not None \
                    and self._drained_through == self._proof_locked()
            if force:
                self._forced_close = True
                self._invalidate_proof_locked()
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
            # Non-forced close musí dokázať durable empty (rovnaká laťka ako drain()):
            # karanténa, známa strata alebo zlyhaná recovery = odmietnutie, sink ostáva otvorený.
            if not force:
                if self.lost_batches or not self.recovered or self._volatile \
                        or not self._spool_proven_empty_locked():
                    logging.getLogger(__name__).critical(
                        "HISTÓRIA NEZAPÍSANÁ: close odmietnutý, sink neni dokázane prázdny/bezstraty "
                        "(lost=%s, recovered=%s, volatile=%s, spool_proven_empty=%s)",
                        self.lost_batches, self.recovered, len(self._volatile),
                        self._spool_proven_empty_locked())
                    return False
                quarantined = False
                if self.queue is not None:
                    try:
                        quarantined = self.queue.execute("SELECT 1 FROM quarantine LIMIT 1").fetchone() is not None
                    except sqlite3.Error:
                        quarantined = True
                if quarantined:
                    logging.getLogger(__name__).critical(
                        "HISTÓRIA NEZAPÍSANÁ: close odmietnutý, karanténa nie je prázdna")
                    return False
                self._drained_through = self._proof_locked()
                self._proof_invalidated = False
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
        self._frames = {False: {}, True: {}}       # len dôkazy aktívnych epizód tohto behu
        self.lock = threading.Lock()

    @staticmethod
    def _outcome(rec, outcomes, at):
        # Rovnaký dôkaz patrí aj ďalším kombináciám s tým istým natívnym výberom.
        from .arbitrage import allocation_presentation
        legs = []
        for leg in rec['legs']:
            key = (leg['bookmaker'], leg.get('fixture'), leg.get('trace'))
            reply = outcomes.get(key, {})
            updated = reply.get('updated')
            legs.append({**{k: leg.get(k) for k in ('bookmaker', 'outcome', 'fixture', 'market_id', 'selection_id')},
                         **reply, 'price': reply.get('price'), 'updated': updated,
                         'age_sec': at - updated if updated is not None else None})
        attempts = [x for x in legs if 'status' in x]
        if not attempts:
            return None
        statuses = {x['status'] for x in attempts}
        complete = all(x['price'] is not None for x in legs)
        rv = dict(status='invalidated' if statuses != {'refreshed'} else 'confirmed' if complete else 'partial',
                  started_at=min(x['started_at'] for x in attempts), completed_at=max(x['completed_at'] for x in attempts),
                  post_refresh_legs=legs)
        if 'timeout' in statuses:
            rv['cause'] = 'revalidation_timeout'
        elif 'stale' in statuses:
            rv['cause'] = 'revalidation_stale'
        elif complete and any(a['price'] != b['price'] for a, b in zip(legs, rec['legs'])):
            result = allocation_presentation(legs, rec['stake'], market=rec['market'], sport=rec['event']['sport'],
                                             settlement=rec['settlement'], klass=rec['klass'])
            if result['valid'] and result['payout_basis'] != 'legs_only':
                rv['post_refresh_profit'] = result['profit_pct']
                if result['profit_pct'] <= 0:
                    rv.update(status='invalidated', cause='price_moved_unprofitable')
        return rv

    def _scan_rows(self, live, confirmed, provisional, final):
        frames = self._frames[live].copy()
        known = set(frames.values())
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
                    frame = _frame(sb.event, rec['legs'])
                    if frame and frame[::-1] in known and (flipped := _opposite_row(rec)):
                        other = group_key(flipped)
                        # Aj zhoda pôvodného kľúča môže po prehodení znamenať OPAČNÚ
                        # stávku. Pred deduplikáciou otoč celý trh a všetky výsledky.
                        if frame[::-1] in (frames.get(key), frames.get(other)):
                            frame = frame[::-1]
                            flipped['observed_group_key'] = key
                            rec, key = flipped, other
                    if frame:
                        frames[key] = frame
                        known.add(frame)
                    else:
                        frames.pop(key, None)
                    rec['key'] = key
                rows[key] = rec
        return rows, frames

    def _apply(self, live, confirmed, provisional, at, final, outcomes=None):
        with self.lock:
            rows, frames = self._scan_rows(live, confirmed, provisional, final)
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
                if (prior and key in frames and frames[key] == self._frames[live].get(key)
                        and (prior.get('group_frames') or rec.get('observed_group_key')
                             or prior.get('observed_group_key'))):
                    # Pre Inspector stačí posledný doložený zakladateľ v každom z dvoch poradí.
                    # Po návrate A→B→A ešte môže mať dráha A v pamäti alebo histórii B.
                    observed = rec.get('observed_group_key', key)
                    founder = rec['event']['id']
                    before = prior.get('group_frames') or {prior['event']['id']: prior.get('observed_group_key', key)}
                    other = {f: k for f, k in before.items() if k != observed and f != founder}
                    if other:
                        rec['group_frames'] = {**other, founder: observed}
                if prior and (prior.get('observed_group_key') or rec.get('observed_group_key')):
                    # Revalidácia nižšie porovnáva nohy po poradí. Kľúč už potvrdil
                    # zhodu celej množiny výberov, zoradíme ich ako v prvom rámci.
                    def leg_id(leg):
                        return leg['bookmaker'], leg['fixture'], leg['trace'], leg['outcome']
                    order = {leg_id(leg): i for i, leg in enumerate(prior['legs'])}
                    rec['legs'].sort(key=lambda leg: order[leg_id(leg)])
                if prior is not None and not final and unchanged(prior, rec):
                    # Nerozhodnutý opakovaný sken neruší dôkaz predošlého skenu. Nové ceny
                    # ukladáme hneď; nezmenený nález dostane čas a výsledok v decided().
                    # Zmenu poradia musí vidieť aj druhé spojenie pred decided() alebo po páde.
                    # Ponechaj čas aj výsledok starej publikácie: zmena poradia ju neobnovuje.
                    fields = ('observed_group_key', 'group_frames')
                    if any(prior.get(f) != rec.get(f) for f in fields):
                        prior = {**prior, 'event': rec['event']}
                        for f in fields:
                            if f in rec:
                                prior[f] = rec[f]
                            else:
                                prior.pop(f, None)
                        changes.append(prior)
                    current[key] = prior
                    continue
                since = prior['active_since'] if prior is not None else at
                rec.update(active_since=since, first_seen=since, last_seen=at, state='active')
                rec['best_profit'] = (max(rec['profit'], prior['best_profit'])
                                      if prior is not None and since == prior['active_since'] else rec['profit'])
                if final:
                    rv = self._outcome(rec, outcomes, at) if outcomes else None
                    if not rv and prior and unchanged(prior, rec):
                        old = prior.get('revalidation')
                        if old and old['status'] == 'confirmed' and all(
                                a['updated'] == b['updated'] and a['price'] == b['price']
                                and a['bookmaker'] == b['bookmaker'] and a['outcome'] == b['outcome']
                                for a, b in zip(old['post_refresh_legs'], rec['legs'], strict=True)):
                            rv = old
                    if rv and rv['status'] != 'invalidated':
                        rec['revalidation'] = rv
                current[key] = rec
                changes.append(rec)
            for key, prior in previous.items():
                if key in rows:
                    continue
                rv = prior.get('revalidation')
                if final:
                    rv = self._outcome(prior, outcomes, at) if outcomes else None
                ec = rv.get('cause') if rv else None
                if prior['state'] == 'active' and ec and (not final or ec == 'price_moved_unprofitable'):
                    ek = 'expired' if ec == 'revalidation_stale' else 'ended'
                    why = {'price_moved_unprofitable': 'Po potvrdení nových kurzov už kombinácia nie je zisková.',
                           'revalidation_timeout': 'Vypršal čas na overenie výberu.',
                           'revalidation_stale': 'Potvrdenie výberu predchádza požiadavke.'}[ec]
                    prior = {**prior, 'state': 'invalid', 'invalid_at': at, 'last_seen': at,
                             'reason': why, 'end_kind': ek, 'end_cause': ec,
                             'publication_verified': bool(prior.get('publication_verified')),
                             'revalidation': rv, 'actionable': False}
                    changes.append(prior)
                elif prior['state'] == 'active' and final:
                    # Tento sken ho našiel (detected), len overenie/publikačná kontrola ho zatiaľ
                    # nepotvrdila → kandidát ostáva aktívny „čaká na overenie", nie je to koniec.
                    # Skutočný koniec príde, keď ho ďalší sken nenájde (detected → 'ended').
                    prior = {**prior, 'last_seen': at, 'actionable': False, 'publication_verified': False,
                             'reason': 'Čaká na overenie: overenie a publikačná kontrola ho zatiaľ nepotvrdili.'}
                    if rv:
                        prior['revalidation'] = rv
                    changes.append(prior)
                elif prior['state'] == 'active':
                    prior = {**prior, 'state': 'invalid', 'invalid_at': at, 'last_seen': at,
                             'reason': ('Scanner už kombináciu v tomto skene nenašiel; '
                                        'bez priameho merania ceny/zisku príčina nie je známa.'),
                             'end_kind': 'ended', 'end_cause': 'scan_combination_absent', 'actionable': False}
                    changes.append(prior)
                if final:
                    current[key] = prior
            self.history.write([('scanner', self.run, rec, {}) for rec in changes])
            self.rows[live] = current
            self._frames[live] = {k: frames[k] for k, row in current.items()
                                  if row['state'] == 'active' and k in frames}

    def can_admit_scan(self):
        if _quiesced.is_set():   # shutdown handshake: po quiesce už žiadny nový sken
            return False
        admit = getattr(self.history, 'can_admit_scan', None)
        return admit() if admit is not None else True

    def health(self):
        health = getattr(self.history, 'health', None)
        return health() if health is not None else None

    def drain(self, deadline=None):
        """Proven drain pre shutdown cez ScannerHistory. Bez drain podpory v history
        vracia None (neznámy stav) — nikdy falošné True."""
        drain = getattr(self.history, 'drain', None)
        return drain(deadline) if drain is not None else None
    def detected(self, live, confirmed, provisional, at):
        self._apply(live, confirmed, provisional, at, False)

    def decided(self, live, confirmed, provisional, at, outcomes=None):
        self._apply(live, confirmed, provisional, at, True, outcomes=outcomes)


_instance = None
_init_lock = threading.Lock()
_quiesced = threading.Event()   # shutdown handshake: po begin_quiesce() scan_admissible() nikdy True

def quiesced() -> bool:
    """True po begin_quiesce(): admisja skenov je v tomto procese trvale zamrznutá."""
    return _quiesced.is_set()

def _close_instance():
    # atexit: proces končí, normálne odmietnutie by bolo falošné. Najprv presná správa
    # o stave (vrátane spool backlogu), až potom force — nikdy netvrdiť riadny shutdown
    # pri zahodení obnoviteľných dát. Čistý, dokázane drainovaný sink sa cez atexit
    # NEzatvára force: jeho dôkaz zostáva platný (close() bez force je idempotentný).
    # Ak normálny close odmietne (karanténa/strata/failed recovery/unknown spool),
    # pri exite je force jediný skutočný close; normálna (nie-exit) close cesta
    # zostáva retryable a odmietnutie sa tak nikdy nemení na ACK ani bez force.
    if _instance is not None:
        with _instance.lock:
            sink = _instance.history
            health = sink.health() if hasattr(sink, 'health') else {}
            if health.get('volatile_batches') or health.get('spool_pending_batches'):
                logging.getLogger(__name__).critical(
                    "HISTÓRIA NEZAPÍSANÁ: atexit force-close so stavom %s; "
                    "spool backlog je obnoviteľný po reštarte, RAM-only časť je známa strata", health)
                sink.close(force=True)
            elif sink.close() is False:
                logging.getLogger(__name__).critical(
                    "HISTÓRIA NEZAPÍSANÁ: atexit normálny close odmietnutý so stavom %s; "
                    "force-close pri exite, nikdy žiadne ACK riadneho shutdownu", health)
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


def begin_quiesce():
    """Trvale zastaví admisju nových skenov v tomto procese (shutdown handshake).
    Volaj PRED joinom producentov a drain_history(): už prijatý sken producent ešte
    dokončí a zapíše, nový sken scan_admissible() odmietne — drain tak nikdy nepotvrdí
    prázdnotu, kým aktívny producent ešte môže písať."""
    _quiesced.set()


def quiesce_and_drain(threads=()):
    """Plný handshake: najprv begin_quiesce() (žiadny nový sken), potom join všetkých
    producentov (aktívna prijatá práca dobehne), až potom drain_history().
    Vracia jeho tri-štátny výsledok (True/False/None); úspešné potvrdenie je iba True."""
    begin_quiesce()
    for t in threads:
        t.join()
    return drain_history()


def scan_admissible() -> bool:
    """Brána pred novým skenom: skúsi ohraničenú obnovu; ak ostane čokoľvek v RAM, False.
    Bez nakonfigurovanej histórie (SUREBET_ARB_HISTORY_DB) vždy True — okrem quiesce:
    po begin_quiesce() vždy False, aby producenti dobehli pred drainom."""
    if _quiesced.is_set():
        return False
    inst = _recorder()
    return True if inst is None else inst.can_admit_scan()


def history_health():
    """Read-only zdravotný stav histórie pre operátora; None bez nakonfigurovanej histórie.
    Nikdy nezapisuje (žiadne init/mutácie)."""
    if _instance is None:
        return None
    return _instance.health()


def drain_history(deadline=None):
    """Module-level proven-drain handshake pre shutdown (volaj po join producentov).
    Truthful: bez nakonfigurovanej histórie (žiadne env, žiadna inštancia) vracia
    None (neznámy stav), nikdy True. S env ale ešte nevytvorenou inštanciou ju
    vytvorí cez _recorder() a drainuje pod Recorder lockom — rovnaký handshake
    ako priamy sink.drain(), jej deadline (monotonic) pretiahne cez celý backlog:
    po deadline drain vráti False (žiadne ďalšie dávky), operátor retry-uje.
    Plnú postupnosť quiesce → join → drain robí quiesce_and_drain()."""
    inst = _recorder()
    if inst is None:
        return None
    with inst.lock:
        drain = getattr(inst.history, 'drain', None)
        return drain(deadline) if drain is not None else None

def interrupt_run_history():
    """Riadne zastavenie: po dokázanom draine (drain_history() is True) uzavrie aktívne
    epizódy TOHTO behu ako interrupted. Iné behy nedotknuté, opakovanie je no-op.
    None bez nakonfigurovanej histórie; chyba úložiska = výnimka (volajúci retry-uje)."""
    inst = _recorder()
    if inst is None:
        return None
    with inst.lock:
        finish = getattr(inst.history, 'interrupt_run', None)
        if finish is None:
            return None
        finish(_SHUTDOWN_REASON)
        return True


_SHUTDOWN_REASON = "Scanner bol riadne zastavený počas aktívneho výskytu"



def detected(live, confirmed, provisional):
    # História nikdy nesmie zmeniť rozhodnutie o publikácii ani zastaviť sken:
    # aj chyba vstupu (napr. neúplný záznam pred bránou) sa len zaloguje.
    try:
        if rec := _recorder():
            rec.detected(live, confirmed, provisional, time.time())
    except Exception:
        logging.getLogger(__name__).exception("HISTÓRIA NEZAPÍSANÁ: detected() zlyhalo; sken pokračuje")


def decided(live, confirmed, provisional, *, outcomes=None):
    try:
        if rec := _recorder():
            rec.decided(live, confirmed, provisional, time.time(), outcomes=outcomes)
    except Exception:
        logging.getLogger(__name__).exception("HISTÓRIA NEZAPÍSANÁ: decided() zlyhalo; sken pokračuje")
