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
                      'league': ev.league, 'start': ev.start.timestamp(), 'live': ev.live},
            'legs': [{'bookmaker': leg.bookmaker, 'outcome': leg.outcome, 'price': leg.price,
                      'stake': leg.stake, 'updated': leg.updated, **native_fields(leg)} for leg in sb.legs],
            'klass': sb.klass, 'identity_verified': bool(sb.identity_verified),
            'identity_provisional': not sb.identity_verified, 'settlement': sb.settlement,
            'actionable': False}


class HistorySink:
    """Výpadok zdieľanej DB nesmie meniť rozhodnutie o publikácii. Fronta patrí iba Scanneru."""

    def __init__(self, path, spool, run):
        self.path, self.spool, self.run = path, Path(spool), run
        self.db = self.queue = None
        self.recovered = False

    def _queue(self):
        if self.queue is None:
            con = sqlite3.connect(self.spool, timeout=0.1, isolation_level=None, check_same_thread=False)
            try:
                con.execute("CREATE TABLE IF NOT EXISTS pending (batch TEXT UNIQUE NOT NULL, payload TEXT NOT NULL)")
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
        try:
            if self.db is None:
                self.db = ArbHistory(self.path, producer='scanner', timeout=0.1, defer_recovery=True)
            if self.queue is not None or self.spool.exists():
                q = self._queue()
                # Obnova má ohraničenú prácu na sken; nová dávka nepredbehne staršiu.
                for batch, payload in q.execute("SELECT batch,payload FROM pending ORDER BY rowid LIMIT 8").fetchall():
                    saved = json.loads(payload)
                    if saved[0][1] == self.run:
                        self._recover()
                    self.db.write(saved, batch_id=batch)
                    q.execute("DELETE FROM pending WHERE batch=?", (batch,))
                if q.execute("SELECT 1 FROM pending LIMIT 1").fetchone():
                    self._save(rows)
                    return
            self._recover()
            self.db.write(rows)
        except (sqlite3.Error, OSError, ValueError) as exc:
            logging.getLogger(__name__).error("Zápis histórie Scanneru nedostupný: %s", exc)
            self._save(rows)

    def _save(self, rows):
        if not rows:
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
        if self.db is not None:
            self.db.close()
        if self.queue is not None:
            self.queue.close()


class ScannerHistory:
    def __init__(self, history, run=None):
        self.history = history
        self.run = run or uuid.uuid4().hex
        self.rows = {False: {}, True: {}}
        self.lock = threading.Lock()

    def _apply(self, live, confirmed, provisional, at, final):
        rows = {}
        for bets in (provisional, confirmed):
            for sb in bets:
                rec = _row(sb)
                rec['publication_verified'] = bool(bets is confirmed) if final else None
                key = group_key(rec)
                # Pri úplných nohách kľúč nezávisí od zmeny predbežnej triedy na potvrdenú.
                # Fallback už používa pôvodný sb.key; neobaľovať ho znova.
                if all(leg.get('source') and leg.get('fixture') and leg.get('market_id') and
                       leg.get('selection_id') for leg in rec['legs']):
                    rec['key'] = key
                rows[key] = rec
        with self.lock:
            previous = self.rows[live]
            current = {}
            changes = []
            for key, rec in rows.items():
                prior = previous.get(key)
                if prior and not final and prior['state'] == 'active':
                    # Nerozhodnutý opakovaný sken neruší dôkaz predošlého skenu. Nové ceny
                    # ukladáme hneď; nezmenený nález dostane čas a výsledok v decided().
                    def prices(row):
                        return sorted((l['bookmaker'], l['outcome'], l['price'], l['stake']) for l in row['legs'])
                    if prior['profit'] == rec['profit'] and prices(prior) == prices(rec):
                        current[key] = prior
                        continue
                if prior and not final and prior['state'] == 'invalid':
                    current[key] = {**rec, 'state': 'invalid', 'active_since': prior['active_since'],
                                    'publication_verified': prior.get('publication_verified'),
                                    'first_seen': prior['first_seen'], 'last_seen': at, 'invalid_at': prior['invalid_at'],
                                    'end_kind': prior['end_kind'], 'reason': prior['reason'],
                                    'best_profit': max(rec['profit'], prior['best_profit'])}
                    changes.append(current[key])
                    continue
                since = prior['active_since'] if prior and prior['state'] == 'active' else at
                rec.update(active_since=since, first_seen=since, last_seen=at, state='active')
                rec['best_profit'] = max(rec['profit'], prior['best_profit']) if prior and since == prior['active_since'] else rec['profit']
                current[key] = rec
                changes.append(rec)
            for key, prior in previous.items():
                if key in rows:
                    continue
                if prior['state'] == 'active':
                    reason = ('Po overení a publikačnej kontrole nebola kombinácia potvrdená.' if final
                              else 'Scanner už kombináciu v tomto skene nenašiel.')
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


def _recorder():
    global _instance
    path = os.environ.get('SUREBET_ARB_HISTORY_DB')
    if path and _instance is None:
        with _init_lock:
            if _instance is None:
                run = uuid.uuid4().hex
                _instance = ScannerHistory(HistorySink(path, 'arb-history-pending.sqlite3', run), run)
                atexit.register(_instance.history.close)
    return _instance


def detected(live, confirmed, provisional):
    if rec := _recorder():
        rec.detected(live, confirmed, provisional, time.time())


def decided(live, confirmed, provisional):
    if rec := _recorder():
        rec.decided(live, confirmed, provisional, time.time())
