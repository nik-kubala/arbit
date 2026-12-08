"""Trvalý záznam výpočtu pred publikačným filtrom. Nie je zdrojom aktuálnych tipov."""
from __future__ import annotations

import atexit
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from .inspector.arb_history import ArbHistory, group_key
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

    def __init__(self, path, spool, run):
        self.path, self.spool, self.run = path, Path(spool), run
        self.db = self.queue = None
        self.recovered = False
        self._lock = threading.RLock()
        self._closed = False

    def _queue(self):
        if self._closed:
            raise sqlite3.ProgrammingError("História Scanneru je zatvorená")
        if self.queue is None:
            con = sqlite3.connect(self.spool, timeout=0.1, isolation_level=None, check_same_thread=False)
            try:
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
            self.db._finish_interrupted()
            self.recovered = True

    def write(self, rows):
        with self._lock:
            if self._closed:
                if rows:
                    logging.getLogger(__name__).critical(
                        "HISTÓRIA NEZAPÍSANÁ: dávka zatvoreného sinku, %d zmien sa zahadzuje", len(rows))
                return
            try:
                if self.db is None:
                    self.db = ArbHistory(self.path, producer='scanner', timeout=0.1, defer_recovery=True)
                if self.queue is not None or self.spool.exists():
                    q = self._queue()
                    # Obnova má ohraničenú prácu na sken; nová dávka nepredbehne staršiu.
                    for batch, payload in q.execute("SELECT batch,payload FROM pending ORDER BY rowid LIMIT 8").fetchall():
                        try:
                            saved = json.loads(payload)
                        except (ValueError, TypeError, RecursionError) as exc:
                            # RecursionError z obnovy alebo zápisu nie je dôvod zahodiť platnú dávku.
                            self._quarantine(batch, payload, exc)
                            continue
                        try:
                            saved_run = self._validate_replay(saved)
                            if saved_run == self.run:
                                self._recover()
                            self.db.write(saved, batch_id=batch)
                        except self._BIND_POISON as exc:
                            # Binding-domain: payload po JSON parse nie je bindovateľný do stĺpcov
                            # (non-scalar rec/meta/set, obrovské int). Sú to dáta, nie stav DB;
                            # karanténa bez kopírovania celého kontraktu ArbHistory do validátora.
                            self._quarantine(batch, payload, exc)
                            continue
                        except sqlite3.Error:
                            raise
                        except self._POISON as exc:
                            self._quarantine(batch, payload, exc)
                            continue
                        q.execute("DELETE FROM pending WHERE batch=?", (batch,))
                    if q.execute("SELECT 1 FROM pending LIMIT 1").fetchone():
                        self._save(rows)
                        return
                self._recover()
                self.db.write(rows)
            except (sqlite3.Error, OSError, ValueError) as exc:
                logging.getLogger(__name__).error("Zápis histórie Scanneru nedostupný: %s", exc)
                self._save(rows)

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

    def _quarantine(self, batch, payload, exc):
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

    def _save(self, rows):
        with self._lock:
            if not rows:
                return
            if self._closed:
                logging.getLogger(__name__).critical(
                    "HISTÓRIA NEZAPÍSANÁ: dávka zatvoreného sinku, %d zmien sa zahadzuje", len(rows))
                return
            batch = uuid.uuid4().hex
            try:
                self._queue().execute("INSERT INTO pending(batch,payload) VALUES (?,?)",
                                      (batch, json.dumps(rows, ensure_ascii=False, allow_nan=False)))
            except (sqlite3.Error, OSError, ValueError) as exc:
                logging.getLogger(__name__).critical("HISTÓRIA NEZAPÍSANÁ: dávka %s, %d zmien; zlyhala aj %s: %s",
                                                     batch, len(rows), self.spool, exc)
            else:
                logging.getLogger(__name__).warning("História čaká na obnovu: dávka %s, %d zmien v %s",
                                                    batch, len(rows), self.spool)


    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            db, queue = self.db, self.queue
            self.db = self.queue = None
            if db is not None:
                db.close()
            if queue is not None:
                queue.close()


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

    def detected(self, live, confirmed, provisional, at):
        self._apply(live, confirmed, provisional, at, False)

    def decided(self, live, confirmed, provisional, at):
        self._apply(live, confirmed, provisional, at, True)


_instance = None
_init_lock = threading.Lock()

def _close_instance():
    if _instance is not None:
        with _instance.lock:
            _instance.history.close()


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
