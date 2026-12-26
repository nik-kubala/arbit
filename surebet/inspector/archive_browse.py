"""Zmrazená stránka histórie: žiadne otvorené SQLite čítanie medzi HTTP požiadavkami."""
from collections import Counter, OrderedDict
import json
import math
import re
import secrets
import sqlite3
import threading
import time

from .arb_history import _safe_decode

MAX_SEARCH_LEN = 160
STATES = ('all', 'active', 'ended', 'invalid', 'interrupted')
PHASES = ('all', 'prematch', 'live')
END_KINDS = ('all', 'expired', 'ended', 'rejected', 'active', 'interrupted')


class CursorExpired(ValueError):
    pass


class BrowseCapacity(Exception):
    pass


# Najprv vyber reprezentanta CELEJ skupiny, až potom aplikuj používateľské filtre.
# Staršia epizóda s vysokým ROI nesmie nahradiť novšiu, ktorá prahu nevyhovela.
_GROUPS_SQL = """
WITH grouped AS (
    SELECT id, MIN(id) OVER gr AS discovery, COUNT(*) OVER gr AS episodes_total,
           MIN(since) OVER gr AS first_seen, MAX(best) OVER gr AS best_profit,
           FIRST_VALUE(first_profit) OVER (PARTITION BY group_key ORDER BY since,id) AS initial_profit,
           MAX(ended) OVER gr AS last_ended,
           ROW_NUMBER() OVER (PARTITION BY group_key ORDER BY (state='active') DESC,last DESC,id DESC) AS rep
    FROM episodes{scope} WINDOW gr AS (PARTITION BY group_key)
)
SELECT g.discovery,g.episodes_total,g.first_seen,g.best_profit,g.initial_profit,g.last_ended,
       e.id,e.group_key,e.key,e.sport,e.live,e.state,e.profit,e.last,e.since,e.ended,e.end_kind,e.end_cause,
       e.reason,e.identity_verified,e.publication_verified,e.latest_summary,e.producer,e.lane,e.run
FROM grouped g JOIN episodes e ON e.id=g.id WHERE g.rep=1
"""
_GROUPS = _GROUPS_SQL.format(scope="")
# ID otvorených epizód možno získať priamo z indexu bez čítania veľkých riadkov.
# Do okien patria aj uzavreté epizódy tých istých skupín (prvý výskyt, zisk, maximum a počet).
_ACTIVE_GROUPS = _GROUPS_SQL.format(scope="""
    WHERE group_key IN (
        SELECT group_key FROM episodes
        WHERE id IN (SELECT id FROM episodes WHERE state='active')
    )""")


def _csv(q, name):
    raw = q.get(name, '')
    if not raw:
        return ()
    parts = raw.split(',')
    if len(parts)>32 or any(not re.fullmatch(r'[\w.-]{1,64}', s) for s in parts):
        raise ValueError(name)
    return tuple(sorted(set(parts)))


def _pct(q, name):
    if name not in q:
        return None
    try:
        value = float(q[name])
    except ValueError:
        raise ValueError(name) from None
    if not math.isfinite(value):
        raise ValueError(name)
    return value


class ArchiveBrowse:
    TTL = 300
    MAX_SNAPSHOTS = 8
    MAX_BYTES = 16 * 1024 * 1024   # spoločná hranica uložených strán; bez tichého skrátenia

    def __init__(self, *, clock=time.time, monotonic=time.monotonic):
        self.clock, self.timer = clock, monotonic
        self._lock = threading.Lock()
        self._build_lock = threading.Lock()  # len jeden rozpracovaný výpis; pokračovania nečakajú
        self._snapshots = OrderedDict()

    def page(self, history, q):
        unknown = set(q) - {'sports','exclude_books','state','min_profit','max_profit','sort','cursor','limit','q',
                            'live','end_kind','bookmaker'}
        if unknown:
            raise ValueError('unknown_parameter')
        try:
            limit = int(q.get('limit',20))
        except ValueError:
            raise ValueError('limit') from None
        if not 1 <= limit <= 100:
            raise ValueError('limit')
        state, sort = q.get('state','all'), q.get('sort','roi')
        if state not in STATES or sort not in ('roi','newest','longest','shortest','start'):
            raise ValueError('state_or_sort')
        phase, kind = q.get('live', 'all'), q.get('end_kind', 'all')
        bookmaker = q.get('bookmaker', '')
        if phase not in PHASES or kind not in END_KINDS:
            raise ValueError('live_or_end_kind')
        if bookmaker and not re.fullmatch(r'[\w.-]{1,64}', bookmaker):
            raise ValueError('bookmaker')
        sports, excluded = _csv(q,'sports'), _csv(q,'exclude_books')
        low, high = _pct(q,'min_profit'), _pct(q,'max_profit')
        if low is not None and high is not None and low > high:
            raise ValueError('profit_range')
        search = q.get('q', '').strip()
        if len(search) > MAX_SEARCH_LEN or (search and not search.isprintable()):
            raise ValueError('q')
        spec = (state, sort, sports, excluded, low, high, search.lower(), phase, kind, bookmaker)
        if 'cursor' in q:
            match = re.fullmatch(r'([a-f0-9]{32})\.([1-9][0-9]{0,9})', q['cursor'])
            if not match:
                raise ValueError('cursor')
            key, pos = match[1], int(match[2])
            with self._lock:
                entry = self._snapshots.get(key)
                if entry is None or entry[0] <= self.timer():
                    self._snapshots.pop(key, None)
                    raise CursorExpired('expired_cursor')
                _, generation, signature, at, rows, facets, _ = entry
                if signature != spec or pos >= len(rows):
                    raise ValueError('cursor')
                self._snapshots.move_to_end(key)
            try:
                with history._read_snapshot() as con:
                    if generation != history._history_gen(con):
                        raise CursorExpired('expired_cursor')
            except sqlite3.Error as exc:
                if (getattr(exc, 'sqlite_errorcode', 0) & 255) in (
                    sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB
                ):
                    raise CursorExpired('expired_cursor') from exc
                raise
        else:
            with self._build_lock:
                pos, key, at = 0, secrets.token_hex(16), self.clock()
                rows, facets, generation, size = self._collect(history, spec, at)
                if len(rows) > limit:
                    with self._lock:
                        now = self.timer()
                        for k in [k for k, s in self._snapshots.items() if s[0] <= now]:
                            del self._snapshots[k]
                        while self._snapshots and (
                            len(self._snapshots) >= self.MAX_SNAPSHOTS or
                            size + sum(s[-1] for s in self._snapshots.values()) > self.MAX_BYTES
                        ):
                            self._snapshots.popitem(last=False)
                        self._snapshots[key] = (now + self.TTL, generation, spec, at, rows, facets, size)
        end = pos + limit
        return {'enabled': True, 'rows': [json.loads(b) for b in rows[pos:end]], 'total': len(rows),
                'as_of': at, 'sports': facets, 'next_cursor': f'{key}.{end}' if end < len(rows) else None}

    def _collect(self, history, spec, at):
        state,sort,sports,excluded,low,high,search,phase,kind,bookmaker = spec
        sql = _ACTIVE_GROUPS if state == 'active' else _GROUPS
        args = []
        if state == 'ended':
            sql += " AND e.state!='active'"
        elif state != 'all':
            sql += ' AND e.state=?'; args.append(state)
        if phase != 'all':
            sql += ' AND e.live=?'; args.append(phase == 'live')
        if kind in ('active', 'interrupted'):
            sql += ' AND e.state=?'; args.append(kind)
        elif kind != 'all':
            sql += " AND e.state NOT IN ('active', 'interrupted') AND e.end_kind=?"; args.append(kind)
        if bookmaker:
            sql += ' AND instr(e.books,?)>0'; args.append(f'|{bookmaker}|')
        for bk in excluded:
            sql += ' AND instr(e.books,?)=0'; args.append(f'|{bk}|')
        if low is not None or high is not None:
            sql += " AND e.profit > ? AND e.profit < ?"
            args.extend((-math.inf, math.inf))
        if low is not None:
            sql += ' AND e.profit>=?'; args.append(low)
        if high is not None:
            sql += ' AND e.profit<=?'; args.append(high)
        if search:
            sql += (" AND e.group_key IN (SELECT group_key FROM episodes"
                    " WHERE instr(lower(group_key), ?) OR instr(lower(key), ?) OR instr(search, ?))")
            args.extend((search, search, search))
        found, counts, size = [], Counter(), 0
        with history._read_snapshot() as con:
            generation = history._history_gen(con)
            for row in con.execute(sql, args):
                (disc,n,since,best,initial,ended,eid,gk,key,sport,live,status,profit,last,ep_since,
                 ep_end,kind,cause,reason,identity,pub,blob,producer,lane,run) = row
                if sport: counts[sport]+=1
                if sports and sport not in sports: continue
                summary = _safe_decode(blob)
                if not isinstance(summary, dict):
                    summary = {}
                event = summary.get('event')
                if not isinstance(event, dict):
                    event = {}
                active = status == 'active'
                end = None if active else ended
                duration = max(0,(at if active else end)-since) if active or end is not None else None
                value = {'roi':profit,'newest':since,'longest':duration,'shortest':duration,'start':event.get('start')}[sort]
                if type(value) not in (int, float) or not math.isfinite(value):
                    value = None
                order = (value is None,(value or 0) * (1 if sort in ('start','shortest') else -1),disc)
                episode = dict(id=eid,key=key,producer=producer,lane=lane,run=run,state=status,since=ep_since,
                               last_seen=last,ended_at=ep_end,end_kind=kind,end_cause=cause,reason=reason,latest=summary)
                card = dict(group_key=gk,key=key,state=status,active=active,sport=sport,live=None if live is None else bool(live),event=event,
                            market=summary.get('market'),label=summary.get('label'),profit=profit,best_profit=best,first_profit=initial,
                            since=since,last_seen=last,ended_at=end,end_kind=kind,latest_episode_id=eid,episodes_total=n,
                            publication_verified=None if pub is None else bool(pub),identity_verified=None if identity is None else bool(identity),
                            episodes=[episode])
                # Staršie JSON snapshoty môžu obsahovať NaN/Infinity. Nepreniesť ich
                # ako čísla a nestratiť kvôli jednému chybnému kurzu celú skupinu.
                try:
                    b = json.dumps(card, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
                except ValueError:
                    clean = json.loads(json.dumps(card), parse_constant=lambda _: None)
                    b = json.dumps(clean, ensure_ascii=False, separators=(',', ':')).encode()
                size += len(b) + 128
                if size > self.MAX_BYTES:
                    raise BrowseCapacity('snapshot_too_large')
                found.append((order, b))
        found.sort(key=lambda pair:pair[0])
        return [b for _,b in found], dict(counts), generation, size
