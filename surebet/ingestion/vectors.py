"""Voliteľné kódovanie NDJSON. Základ je posledný prenesený upsert, nie stav po apply.

Obe strany základ spotrebujú raz. Po strate spojenia/kurzora sa ďalší upsert
prenáša celý. O tom, či treba snapshot, naďalej rozhoduje OddsStore.
"""
from __future__ import annotations

import json
import marshal
import secrets
import threading
from dataclasses import replace
from hashlib import blake2b

from . import contract as c
from .store import _clone_fixture

MEDIA = 'application/vnd.surebet.market-vector-v1+ndjson'
HEADER = 'X-Odds-Vector'
LOCK = threading.Lock()
_encode = json.JSONEncoder(ensure_ascii=False, separators=(',', ':')).encode


def _key(row):
    # Dataclass equality ignoruje extra; dict equality nerozlíši True, 1 a 1.0.
    # Lokálny kľúč bez odkazov na objekty. Nikdy nejde po sieti ani do loads().
    observed = row.pop('observed_at')
    confirmed = row.pop('confirmed_at', None)
    transport = row.pop('transport')
    try:
        raw = marshal.dumps(row, 2)
    except ValueError:
        raw = _encode(row).encode()
    finally:
        row['observed_at'] = observed
        if confirmed is not None:
            row['confirmed_at'] = confirmed
        row['transport'] = transport
    return blake2b(raw, digest_size=16).digest()


def encode(batch, basis):
    yield (_encode(c._batch_out(batch)) + '\n').encode()
    for fid in batch.removed:
        basis.pop(fid, None)
    for fixture in batch.fixtures:
        prev = basis.get(fixture.id, {})
        head = c._fixture_out(fixture, compact=True)
        rows = head['markets']
        index = {}
        for i, row in enumerate(rows):
            observed = row.pop('observed_at')
            confirmed = row.pop('confirmed_at', None)
            transport = row.pop('transport')
            try:
                raw = marshal.dumps(row, 2)
            except ValueError:
                raw = _encode(row).encode()
            key = blake2b(raw, digest_size=16).digest()
            pos = prev.get(key)
            if pos is not None:
                rows[i] = [pos, observed, confirmed, transport]
            else:
                row['observed_at'] = observed
                if confirmed is not None:
                    row['confirmed_at'] = confirmed
                row['transport'] = transport
            index[key] = i
        basis[fixture.id] = index
        yield (_encode(head) + '\n').encode()


def send(handler, batch, reader, ack):
    slot = (reader, batch.bookmaker, batch.source)
    with LOCK:
        slots = vars(handler.server).setdefault('_vector_slots', {})
        last = slots.pop(slot, None)
    base = last is not None and batch.kind == c.DELTA and last[:3] == (batch.epoch, batch.after, ack)
    basis = last[3] if base else {}
    token = secrets.token_hex(16)
    handler.send_response(200)
    handler.send_header('Content-Type', MEDIA)
    handler.send_header('Cache-Control', 'no-store')
    handler.send_header(HEADER, (ack if base else '-') + ':' + token)
    handler.send_header('Connection', 'close')
    handler.close_connection = True
    try:
        handler.end_headers()
        for chunk in encode(batch, basis):
            handler.wfile.write(chunk)
        with LOCK:
            slots[slot] = (batch.epoch, batch.seq, token, basis)
        handler.wfile.write(b'null\n')
    except ConnectionError:
        pass


def _market(row, old, texts):
    if type(row) is dict:
        return c._market_in(row, texts)
    if (type(row) is not list or len(row) != 4 or type(row[0]) is not int
            or not 0 <= row[0] < len(old) or not c._finite(row[1])
            or (row[2] is not None and not c._finite(row[2])) or type(row[3]) is not str):
        raise c.ContractError('Neplatný odkaz na trh')
    i, obs, conf, transport = row
    m = old[i]
    if (obs == m.observed_at and conf == m.confirmed_at and transport == m.transport
            and type(obs) is type(m.observed_at) and type(conf) is type(m.confirmed_at)):
        return m
    if type(m) is c.Market:
        return c.Market(m.id, m.name, m.selections, m.type_id, m.status, m.semantics, m.note,
                        obs, m.source_ts, transport, conf, m.max_age, m.extra)
    return replace(m, observed_at=obs, confirmed_at=conf, transport=transport)


def decode(header, rows, basis):
    batch = c.from_json(header, fixture_stream=())
    for fid in batch.removed:
        basis.pop(fid, None)
    fixtures = []
    texts = {}
    for row in rows:
        if type(row) is not dict or type(row.get('markets')) is not list:
            raise c.ContractError('Chýba vektor trhov')
        values = row.pop('markets')
        head = c._fixture_in(row)
        old = basis.get(head.id, ())
        markets = tuple(_market(v, old, texts) for v in values)
        fixtures.append(_clone_fixture(head, markets=markets))
        basis[head.id] = markets
    if type(batch) is c.Batch:
        return c.Batch(batch.bookmaker, batch.source, batch.epoch, batch.seq, batch.kind, batch.at,
                       batch.health, batch.after, tuple(fixtures), batch.removed, batch.confirmed,
                       batch.coverage, batch.schema, batch.market_confirmed)
    return replace(batch, fixtures=tuple(fixtures))
