"""Execution broker only. The Inspector transports sealed edits, never the clear route."""
import base64
import hashlib
import json
import math
import os
import re
import socket
import sqlite3
import stat
import threading
import time
from contextlib import closing
from pathlib import Path

from .. import proxy_probe
from ..bookmaker_registry import account_access_stopped
from .pilot_contracts import SESSION_BOOKMAKERS

_STATES = ('pending', 'recycling', 'failed', 'approved')


def _timestamp(value):
    return isinstance(value, (int, float)) and math.isfinite(value) and value >= 0


def validate(route, parser):
    if route.get('mode') == 'direct':
        raise proxy_probe.ProbeError('proxy_config_error')
    result = proxy_probe.probe(route)
    if not result['ok']:
        raise proxy_probe.ProbeError(result['error'])


def write(expected, changes):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(10)
        sock.connect('/run/surebet-phase-b-broker/route.sock')
        sock.sendall(json.dumps(dict(expected=expected, changes=changes)).encode() + b'\n')
        if sock.recv(2, socket.MSG_WAITALL) != b'OK':
            raise ValueError('commit_failed')


class Routes:
    def __init__(self, path, journal, probe):
        self.path = Path(path)
        self.journal = journal
        self.probe = probe
        self._key_lock = threading.Lock()
        self._key = None
        self.reopening = threading.local()
        with closing(sqlite3.connect(journal)) as db:
            db.execute('CREATE TABLE IF NOT EXISTS changes(at REAL, revision TEXT, book TEXT, state TEXT)')

    def _snapshot(self):
        with os.fdopen(os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK),'rb') as f:
            st = os.fstat(f.fileno())
            if (not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode) not in (0o400,0o600)
                    or not 0 < st.st_size <= self.probe.MAX_CONFIG_BYTES):
                raise proxy_probe.ProbeError('proxy_config_error')
            raw = f.read()
        routes, names = {}, {}
        try:
            data = json.loads(raw.decode('utf-8'), object_pairs_hook=self.probe._unique_json_pairs)
            if not isinstance(data, dict):
                raise ValueError
            for name, entry in data.items():
                book = name if name in SESSION_BOOKMAKERS else self.probe.normalize_bookmaker(name)
                if book not in SESSION_BOOKMAKERS or book in routes:
                    raise ValueError
                names[book] = name
                routes[book] = self.probe._parse_proxy_entry(entry, book, allow_loopback=False, canon_bookmaker=book)
        except Exception:
            # Warmup publishes exception text in warm_status; it can contain raw keys.
            raise proxy_probe.ProbeError('proxy_config_error') from None
        stamp = [st.st_ino, st.st_ctime_ns]
        revision = hashlib.blake2s(str(stamp).encode(), digest_size=16).hexdigest()
        return revision, stamp, routes, names

    def _record(self, revision, books, state):
        with closing(sqlite3.connect(self.journal)) as db, db:
            db.executemany('INSERT INTO changes VALUES(?,?,?,?)',
                           [(time.time(),revision,b,state) for b in books])

    def _states(self):
        with closing(sqlite3.connect(self.journal)) as db:
            db.row_factory = sqlite3.Row
            history = [dict(x) for x in db.execute(
                'SELECT at,revision,book,state FROM changes ORDER BY rowid DESC LIMIT 50')
                if x['book'] in SESSION_BOOKMAKERS and x['state'] in _STATES and _timestamp(x['at'])
                and isinstance(x['revision'], str) and re.fullmatch('[0-9a-f]{32}', x['revision'])]
            states = {b:s if s in _STATES else 'failed' for b,s,_ in db.execute(
                'SELECT book,state,max(rowid) FROM changes GROUP BY book')}
        return states, history

    def revision(self, books):
        revision, _, routes, _ = self._snapshot()
        states, _ = self._states()
        for book in books:
            if book not in routes or (states.get(book, 'approved') != 'approved'
                                      and getattr(self.reopening, 'book', None) != book):
                raise ValueError('route_stopped')
        return revision

    def _public(self):
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        with self._key_lock:
            if self._key is None:
                self._key = rsa.generate_private_key(public_exponent=65537, key_size=4096)
        return base64.b64encode(self._key.public_key().public_bytes(Encoding.DER,PublicFormat.SubjectPublicKeyInfo)).decode()

    def _open(self, sealed, revision, affected, previous):
        from cryptography.hazmat.primitives.asymmetric import padding
        from cryptography.hazmat.primitives import hashes
        label = (revision + ':' + ','.join(affected)).encode()
        raw = self._key.decrypt(base64.b64decode(sealed, validate=True), padding.OAEP(
            mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=label))
        fields = json.loads(raw, object_pairs_hook=self.probe._unique_json_pairs)
        if not isinstance(fields, dict) or set(fields) != {'scheme','host','port','username','password'}:
            raise proxy_probe.ProbeError('proxy_config_error')
        if previous and previous.get('scheme'):
            if fields['host'] == '':
                fields['host'] = previous['host']
            if fields['port'] is None:
                fields['port'] = previous['port']
            if all(fields[k] == previous[k] for k in ('scheme','host','port')):
                if fields['username'] == '':
                    fields['username'] = previous['username']
                if fields['password'] == '' and fields['username'] == previous['username']:
                    fields['password'] = previous['password']
        if not fields['username'] or not fields['password']:
            raise proxy_probe.ProbeError('enter_both_credentials_or_clear')
        try:
            return self.probe._parse_proxy_entry(fields, 'edit', allow_loopback=False)
        except Exception:
            raise proxy_probe.ProbeError('proxy_config_error') from None

    @staticmethod
    def _group(routes, book):
        return sorted(b for b in routes if routes[b] == routes[book])

    def status(self, pool):
        revision, _, routes, _ = self._snapshot()
        states, history = self._states()
        with closing(sqlite3.connect(self.journal)) as db:
            cutoff = dict(db.execute('SELECT book,max(at) FROM changes GROUP BY book'))
        rows = {}
        for b in SESSION_BOOKMAKERS:
            route = routes.get(b)
            if not route:
                rows[b] = dict(alias=b, affected=[b], protocol='unconfigured', mode='unconfigured',
                               slot='offline', observed_after=0, stopped=True, validation='unconfigured')
                continue
            group = self._group(routes, b)
            state = states.get(b, 'existing')
            observed = cutoff.get(b, 0)
            if not _timestamp(observed):
                state, observed = 'failed', 0
            slot = pool._slots.get(b)
            ready = slot and slot.state == 'ready' and pool.is_slot_warm_ready(b)
            rows[b] = dict(alias=group[0], affected=group, protocol=route.get('scheme','direct'),
                           mode=route.get('mode','proxy'), slot='ready' if ready else (
                               'offline' if not slot or slot.state == 'ready' else slot.state),
                           observed_after=observed, stopped=state not in ('existing','approved'), validation=state)
        return dict(ok=True, revision=revision, spki=self._public(), routes=rows, history=history)

    def change(self, pool, action, data, reopen):
        revision, stamp, routes, names = self._snapshot()
        book = data['book']
        if book not in SESSION_BOOKMAKERS or (book not in routes and data.get('shared')):
            raise ValueError
        books = self._group(routes, book) if data.get('shared') is True else [book]
        if data['revision'] != revision or data['affected'] != books or action not in ('validate','save','recycle'):
            raise ValueError
        # Check the resolved group before decrypting, committing or recycling even its first member.
        if action != 'validate' and any(account_access_stopped(b) for b in books):
            raise ValueError('access_stop')
        candidate = routes.get(book)
        if 'sealed' in data:
            if action == 'recycle':
                raise ValueError
            candidate = self._open(data['sealed'], revision, books, candidate)
        elif action == 'save' or not candidate:
            raise ValueError
        if action != 'recycle':
            validate(candidate, self.probe)
        if action == 'validate':
            return dict(self.status(pool), validated=books)
        if any(account_access_stopped(b) for b in books):
            raise ValueError('access_stop')
        # Commit a durable stop BEFORE the atomic swap. Even a power loss must require a successful recycle.
        self._record(revision, books, 'pending')
        try:
            if action == 'save':
                write(stamp, {names.get(b, b):candidate for b in books})
            elif candidate.get('mode') != 'direct':
                validate(candidate, self.probe)
            current, _, after, _ = self._snapshot()
            if any(after[b] != candidate for b in books) or (action == 'recycle' and current != revision):
                raise ValueError
            self._record(current, books, 'recycling')
        except Exception:
            self._record(revision, books, 'failed')
            for b in books:
                pool.close_slot(b, reason='route_commit_failed')
            raise
        for i, b in enumerate(books):
            pool.close_slot(b, reason='route_recycle')
            self.reopening.book = b
            try:
                if (self.revision([b]) != current or account_access_stopped(b)
                        or not reopen(b) or self.revision([b]) != current):
                    raise ValueError
                self._record(current, [b], 'approved')
            except Exception:
                self._record(current, books[i:], 'failed')
                for pending in books[i:]:
                    pool.close_slot(pending, reason='route_not_ready')
                return dict(self.status(pool), partial_failure=True)
            finally:
                self.reopening.book = None
        return self.status(pool)
