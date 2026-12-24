"""Execution broker only. The Inspector transports sealed edits, never the clear route."""
import base64
import hashlib
import http.client
import ipaddress
import json
import os
import socket
import sqlite3
import ssl
import stat
import threading
import time
from contextlib import closing, ExitStack
from pathlib import Path


def validate(route, probe):
    if route.get('mode') == 'direct':
        return  # immutable privileged exception, no upstream to test
    if route.get('scheme') != 'https':
        raise ValueError('https_required')
    host = route['host']
    addresses = socket.getaddrinfo(host, route['port'], type=socket.SOCK_STREAM)
    for *_, addr in addresses:
        ip = ipaddress.ip_address(addr[0])
        probe._verify_proxy_ip_allowed(ip, allow_loopback=False)
        if not ip.is_global:
            raise ValueError
    family, kind, proto, _, addr = addresses[0]
    with ExitStack() as stack:
        conn = stack.enter_context(socket.socket(family, kind, proto))
        conn.settimeout(6)
        conn.connect(addr)
        conn = stack.enter_context(ssl.create_default_context().wrap_socket(conn, server_hostname=host))
        head = b'CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n'
        if route.get('username'):
            pair = (route['username'] + ':' + route['password']).encode()
            head += b'Proxy-Authorization: Basic ' + base64.b64encode(pair) + b'\r\n'
        conn.sendall(head + b'\r\n')
        reply = stack.enter_context(http.client.HTTPResponse(conn))
        reply.begin()
        if reply.status != 200:
            raise ValueError('connect_denied')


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
                raise ValueError
            data = json.load(f, object_pairs_hook=self.probe._unique_json_pairs)
        routes, names = {}, {}
        for name, entry in data.items():
            book = self.probe.normalize_bookmaker(name)
            if book in routes:
                raise ValueError
            names[book] = name
            routes[book] = self.probe._parse_proxy_entry(entry, name, allow_loopback=False, canon_bookmaker=book)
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
            history = [dict(x) for x in db.execute('SELECT * FROM changes ORDER BY rowid DESC LIMIT 50')]
            states = {b:s for b,s,_ in db.execute('SELECT book,state,max(rowid) FROM changes GROUP BY book')}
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

    def _open(self, sealed, revision, affected):
        from cryptography.hazmat.primitives.asymmetric import padding
        from cryptography.hazmat.primitives import hashes
        label = (revision + ':' + ','.join(affected)).encode()
        raw = self._key.decrypt(base64.b64decode(sealed, validate=True), padding.OAEP(
            mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=label))
        route = self.probe._parse_proxy_entry(json.loads(raw), 'edit', allow_loopback=False)
        if route.get('scheme') != 'https':
            raise ValueError
        return route

    @staticmethod
    def _group(routes, book):
        return sorted(b for b in routes if routes[b] == routes[book])

    def status(self, pool):
        revision, _, routes, _ = self._snapshot()
        states, history = self._states()
        with closing(sqlite3.connect(self.journal)) as db:
            cutoff = dict(db.execute('SELECT book,max(at) FROM changes GROUP BY book'))
        rows = {}
        for b, route in routes.items():
            group = self._group(routes, b)
            state = states.get(b, 'existing')
            slot = pool._slots[b]
            ready = slot.state == 'ready' and pool.is_slot_warm_ready(b)
            rows[b] = dict(alias=group[0], affected=group, protocol=route.get('scheme','direct'),
                           mode=route.get('mode','proxy'), slot='ready' if ready else (
                               'offline' if slot.state == 'ready' else slot.state),
                           observed_after=cutoff.get(b, 0), stopped=state not in ('existing','approved'), validation=state)
        return dict(ok=True, revision=revision, spki=self._public(), routes=rows, history=history)

    def change(self, pool, action, data, reopen):
        revision, stamp, routes, names = self._snapshot()
        book = data['book']
        books = self._group(routes, book) if data.get('shared') is True else [book]
        if data['revision'] != revision or data['affected'] != books or action not in ('validate','save','recycle'):
            raise ValueError
        candidate = routes[book]
        if 'sealed' in data:
            if action == 'recycle':
                raise ValueError
            candidate = self._open(data['sealed'], revision, books)
        elif action == 'save':
            raise ValueError
        if action != 'recycle':
            validate(candidate, self.probe)
        if action == 'validate':
            return dict(self.status(pool), validated=books)
        # Commit a durable stop BEFORE the atomic swap. Even a power loss must require a successful recycle.
        self._record(revision, books, 'pending')
        try:
            if action == 'recycle':
                validate(candidate, self.probe)
            else:
                write(stamp, {names[b]:candidate for b in books})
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
                if self.revision([b]) != current or not reopen(b) or self.revision([b]) != current:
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
