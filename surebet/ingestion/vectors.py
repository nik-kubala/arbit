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
from .fragments import MARKETS_PER_BLOCK as _MARKETS_PER_BLOCK, json_bytes, wide_line
from .store import _clone_fixture

MEDIA = 'application/vnd.surebet.market-vector-v1+ndjson'
HEADER = 'X-Odds-Vector'
LOCK = threading.Lock()
_UNTRACKED = object()
_encode = json.JSONEncoder(ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode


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


def _sem_key(sem):
    if sem is None:
        return None
    if not sem.parts:
        return (sem.family, sem.way, sem.period, sem.scope, sem.unit, sem.line, sem.side)
    return (sem.family, sem.way, sem.period, sem.scope, sem.unit, sem.line, sem.side,
            tuple(_sem_key(p) for p in sem.parts))


def _market_content(m):
    # Rovnosť dátových tried ignoruje extra. Záleží aj na poradí máp a typoch čísel.
    sels = [(s.id, s.name, s.price, s.status, s.role,
             None if not s.extra else (s.extra if type(s.extra) is dict else dict(s.extra)))
            for s in m.selections]
    me = m.extra
    tup = (m.id, m.name, m.type_id, m.status, _sem_key(m.semantics), m.note, m.source_ts, m.max_age,
           None if not me else (me if type(me) is dict else dict(me)), sels)
    try:
        return marshal.dumps(tup, 2)
    except ValueError:
        return _encode(tup).encode()


def _market_key(m, *, with_content=False):
    # Iba pri príprave bloku potrebujeme aj obsah. V základe ostáva len 16 B/trh.
    content = _market_content(m)
    key = blake2b(content, digest_size=16).digest()
    return (key, content) if with_content else key


def _reorder_market_row(row):
    observed = row.pop('observed_at')
    confirmed = row.pop('confirmed_at', None)
    transport = row.pop('transport')
    row['observed_at'] = observed
    if confirmed is not None:
        row['confirmed_at'] = confirmed
    row['transport'] = transport
    return row


def _market_rows(markets, prev, index, start=0, head=None):
    rows = []
    check = []
    for i, m in enumerate(markets, start):
        key, content = _market_key(m, with_content=True)
        pos = prev.get(key) if prev else None
        if pos is not None:
            rows.append((pos, m.observed_at, m.confirmed_at, m.transport))
        else:
            rows.append(_reorder_market_row(c._market_out(m, True)))
            check.append((m, content))
        index[key] = i
    if head is not None:
        head['markets'] = rows
    data = json_bytes(rows if head is None else head)
    # A later projection in this block may have mutated shared evidence.
    for m, content in check:
        if _market_content(m) != content:
            raise ValueError("Trh sa zmenil počas serializácie")
    return data


def _fixture_line(fixture, prev, index):
    markets = fixture.markets
    # Iba delta so základom pôvodne cez replace() znova normalizovala neštandardné refs.
    refs = fixture.refs
    if prev and not (type(refs) is dict and all(type(k) is str and k.strip() and type(v) is str and v.strip()
                                                for k, v in refs.items())):
        fixture = replace(fixture, markets=())
    head = c._fixture_out(fixture, compact=True, markets=False)
    if len(markets) <= _MARKETS_PER_BLOCK:
        return _market_rows(markets, prev, index, head=head) + b'\n'

    blocks = (_market_rows(markets[i:i + _MARKETS_PER_BLOCK], prev, index, i)
              for i in range(0, len(markets), _MARKETS_PER_BLOCK))
    return wide_line(head, blocks)


def encode(batch, basis):
    yield (_encode(c._batch_out(batch)) + '\n').encode()
    for fid in batch.removed:
        basis.pop(fid, None)
    for fixture in batch.fixtures:
        index = {}
        line = _fixture_line(fixture, basis.get(fixture.id), index)
        basis[fixture.id] = index
        yield line
        del line


def _source_state(store, batch):
    """Token inkarnácie/kontinuity a dočasná silná referencia pre jeden `send`.

    Slot uchováva len token, nie `source`; ten by inak po drop držal celý zdroj v RAM.
    """
    if store is None:
        return _UNTRACKED, None
    sources = getattr(store, '_sources', None)
    lock = getattr(store, '_lock', None)
    if sources is None or lock is None:
        return _UNTRACKED, None
    with lock:
        source = sources.get((batch.bookmaker, batch.source))
        if (source is None or not source.health.usable or source.gap is not None
                or not batch.health.usable):
            return None, None
        if batch.epoch == getattr(store, 'id', None) and (
                batch.seq < source.base_rev or batch.seq < source.continuity):
            # Odpoveď pred drop+recreate alebo resyncom nesmie vytvoriť basis nového zdroja.
            return None, None
        return (id(source), source.base_rev, source.continuity, source.gap,
                source.health.usable, source.health.state), source


def send(handler, batch, reader, ack, extra_headers=None, *, slots=None, lock=None, store=None):
    slot = (reader, batch.bookmaker, batch.source)
    if lock is None:
        lock = LOCK
    with lock:
        if slots is None:
            slots = vars(handler.server).setdefault('_vector_slots', {})
        state, source = _source_state(store, batch)
        last = slots.pop(slot, None)
        if last is not None and state is not _UNTRACKED:
            # Starý basis po drop/recyklácii alebo resyncu sa nesmie použiť.
            if state is None or len(last) < 5 or last[4] != state:
                last = None
    base = last is not None and batch.kind == c.DELTA and last[:3] == (batch.epoch, batch.after, ack)
    basis = last[3] if base else {}
    token = secrets.token_hex(16)
    handler.send_response(200)
    handler.send_header('Content-Type', MEDIA)
    handler.send_header('Cache-Control', 'no-store')
    handler.send_header(HEADER, (ack if base else '-') + ':' + token)
    for name, value in (extra_headers or {}).items():
        handler.send_header(name, value)
    handler.send_header('Connection', 'close')
    handler.close_connection = True
    stored = None
    complete = False
    try:
        handler.end_headers()
        for chunk in encode(batch, basis):
            handler.wfile.write(chunk)
        with lock:
            current_state, current = _source_state(store, batch)
            retain = ((state is _UNTRACKED and current_state is _UNTRACKED) or
                      (state is not None and state is not _UNTRACKED
                       and current_state == state and current is source))
            if retain:
                stored = (batch.epoch, batch.seq, token, basis)
                if state is not _UNTRACKED:
                    stored += (state,)
                slots[slot] = stored
        handler.wfile.write(b'null\n')
        complete = True
    except (OSError, ValueError, TypeError):
        # Vrátane socket.timeout/TimeoutError a strict JSON: neúplná dávka nesmie mať platný koniec.
        handler.close_connection = True
    finally:
        if stored is not None and not complete:
            with lock:
                if slots.get(slot) is stored:
                    slots.pop(slot, None)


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
        if type(head) is c.Fixture:
            # _fixture_in vytvoril nový, zatiaľ nezdieľaný zápas. Dokončíme ho až po
            # overení celého vektora, bez druhej alokácie a kopírovania všetkých polí.
            object.__setattr__(head, 'markets', markets)
            fixtures.append(head)
        else:
            fixtures.append(_clone_fixture(head, markets=markets))
        basis[head.id] = markets
    if type(batch) is c.Batch:
        return c.Batch(batch.bookmaker, batch.source, batch.epoch, batch.seq, batch.kind, batch.at,
                       batch.health, batch.after, tuple(fixtures), batch.removed, batch.confirmed,
                       batch.coverage, batch.schema, batch.market_confirmed, batch.selection_confirmed)
    return replace(batch, fixtures=tuple(fixtures))
