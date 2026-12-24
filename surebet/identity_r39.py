"""R39/R40: schválenie konkrétnych event_match, nikdy aliasov ani fxv1.

Spúšťa iba operátor s dvojitým GO pre kód, manifest aj XLSX. Zastavte všetky
zápisy do fronty, registra a hlásení, vrátane Inspectora, až po kontrolu replay.
--dry-run vráti state_sha256 pre --apply --quiescent --expect-state; po štarte Inspectora
použite --dry-run --readback. Rozdiel po štarte nie je dôvod na automatický rollback.
Obnova pri odstavených zapisovateľoch: SQLite .restore zo skontrolovanej
zálohy, nie výmena aktívneho súboru s WAL. Neobnovovať cez neskoršie zmeny.
"""
import argparse
from contextlib import closing
from datetime import datetime
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from zoneinfo import ZoneInfo

from .identity import _words, parse_fixture_proof_native, squad_class_from_text, team_suffix_marker
from .review_queue import ReviewQueue, _SCHEMA_DDL, _json_compact, _stable_id
from .review_xlsx import parse_proposals_xlsx

# Content pin, not operational approval. A new review requires a new release.
RELEASE = '93203e964c19b437fd337dd43404c974ce50aa437af1d6c0d4c6a1f0d739846b'
SCHEDULED_RELEASE = 'd626388c0c043c70245bf2f822140f3a061eb4ba8a4351adb1c610729d5e5674'
R41_RELEASE = 'c06a9a7c51d73f3a6f0d6f6c3ece2de3262f9fedd710fff9e464b67d8fd98ec9'
PREFIX = 'ws3_match_audit|event_match|TipsportSK|prematch-cdp|fixture:'
BOOKS = {'TipsportSK', 'NikeSK', 'Stake', 'Tipos', 'Synottip', 'FortunaSK'}
# Only match/result pages reviewed for this release. No arbitrary query strings.
OFFICIAL = {
    'icehockey': r'www\.czehockey\.cz/game/detail/\d+',
    'soccer': r'multi-club-matches\.football\.web\.gc\.nationalleagueservices\.co\.uk/v2/matches/g\d+',
    'basketball': (
        r'sdataprod\.ncaa\.com/\?meta=GetContests_web&extensions=%7B%22persistedQuery%22%3A%7B'
        r'%22version%22%3A1%2C%22sha256Hash%22%3A%22[a-f0-9]{64}%22%7D%7D&queryName=GetContests_web'
        r'&variables=%7B%22sportCode%22%3A%22MBB%22%2C%22division%22%3A1%2C%22seasonYear%22%3A2026'
        r'%2C%22contestDate%22%3A%2212%2F\d\d%2F2026%22%2C%22week%22%3Anull%7D'
    ),
}
OTHER_COHORT = re.compile(
    r'\b(?:dorast|youth|junior\w*|u[- ]?\d{1,2}|1[5-9]|2[0-3]|reserves?|ii|iii|b|c|f|w|ž|'
    r'f[ée]minin\w*|women\w*|ladies|ženy|beach|futsal|esports?|virtual)\b', re.I)


def _require(ok, message):
    if not ok:
        raise ValueError(message)


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _hash_row(values):
    return _digest(json.dumps(tuple(values), ensure_ascii=False, separators=(',', ':')).encode())


def _open(path, mode='ro'):
    db = sqlite3.connect(path.resolve(strict=True).as_uri() + '?mode=' + mode,
                         uri=True, isolation_level=None)
    db.row_factory = sqlite3.Row
    if mode == 'ro':
        db.execute('PRAGMA query_only=ON')
    return db


class _Cursor(sqlite3.Cursor):
    """Keep the official writer's commit reversible until readback passes."""
    def execute(self, sql, parameters=()):
        sql = {'BEGIN IMMEDIATE': 'SAVEPOINT importer', 'COMMIT': 'RELEASE importer',
               'ROLLBACK': 'ROLLBACK TO importer'}.get(sql, sql)
        return super().execute(sql, parameters)


class _Queue(ReviewQueue):
    def __init__(self, db):
        self.db = db  # ReviewQueue.__init__ would change journal mode and create tables.
        self._registry_path = None

    def _connect(self):
        return self.db.cursor(factory=_Cursor)


def _schema(db):
    actual = {r[0] for r in db.execute('SELECT sql FROM sqlite_master WHERE sql IS NOT NULL')}
    _require(actual == {s.replace(' IF NOT EXISTS', '') for s in _SCHEMA_DDL},
             'Unexpected schema or trigger')


def _state(db, *, undo=None, pins=None):
    """Fingerprint all fields. Undo only the independently checked approval delta."""
    h = hashlib.sha256()
    for table in ('review_proposal', 'review_audit', 'review_import_log'):
        h.update(table.encode())
        for row in db.execute(f'SELECT * FROM {table} ORDER BY rowid'):
            if undo is not None:
                if table == 'review_import_log' and row['import_hash'] == undo:
                    continue
                if table != 'review_import_log' and row['proposal_id'] in pins:
                    if table == 'review_proposal':
                        h.update(pins[row['proposal_id']]['row_sha256'].encode())
                    continue
            h.update(_hash_row(row).encode())
    return h.hexdigest()


def _backup(path, target, before):
    _require(not any(os.path.lexists(str(target) + s) for s in ('-wal', '-shm', '-journal')),
             'Stale backup sidecar')
    fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    # The writer holds BEGIN IMMEDIATE; backup from a second reader includes WAL pages.
    complete = False
    try:
        with closing(_open(path)) as src, closing(_open(target, 'rw')) as dest:
            src.backup(dest)
            _require(dest.execute('PRAGMA integrity_check').fetchone()[0] == 'ok', 'Backup integrity')
            _schema(dest)
            _require(_state(dest) == before, 'Backup mismatch')
            _require(dest.execute('PRAGMA journal_mode=DELETE').fetchone()[0] == 'delete', 'Backup WAL')
        complete = True
    finally:
        if not complete:
            target.unlink(missing_ok=True)


def _inspector_pending():
    with closing(HTTPConnection('127.0.0.1', 8790, timeout=10)) as conn:
        conn.request('GET', '/api/review/queue?status=approved&bookmaker=TipsportSK')
        response = conn.getresponse()
        _require(response.status == 200, 'Inspector readback failed')
        return json.loads(response.read())['stats']['unresolved']


def _veto(registry, keys):
    journal = Path(str(registry) + '.incorrect-match-journal.sqlite3')
    _require(not os.path.lexists(journal), 'Operator journal requires review')
    with closing(_open(registry)) as reg:
        for table in ('override', 'pair_decision', 'review_item', 'fixture_link'):
            _require(not reg.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone(),
                     'Review independent veto: ' + table)
        for book, native in reg.execute('SELECT bookmaker,native FROM verified_binding'):
            fx = parse_fixture_proof_native(native)
            _require(not fx or book + ':' + fx[1] not in keys, 'Existing fixture proof')


def _overlaps(db, selected, keys):
    for pid, source, kind, raw, alts in db.execute(
            'SELECT proposal_id,source,entity_type,native_identifiers_json,alternative_candidates_json '
            "FROM review_proposal WHERE category='identity'"):
        if pid in selected:
            continue
        n = json.loads(raw)
        _require(source == 'prematch-cdp' and kind == 'event_match' and set(n) in (
                    {'tipsport_fixture_id', 'members', 'pairs'},
                    {'tipsport_fixture_id', 'tipsport', 'peer_candidates'}),
                 'Unknown identity or operator report')
        candidates = {a.replace('#', ':', 1) for a in json.loads(alts)}
        candidates.update(p['peer'].replace('#', ':', 1) for p in n.get('pairs', []))
        candidates.add('TipsportSK:' + str(n['tipsport_fixture_id']))
        candidates.update(m['source'][0] + ':' + str(m['fixture_id']) for m in n.get('members', []))
        candidates.update(m['bookmaker'] + ':' + str(m['bookmaker_fixture_id'])
                          for m in n.get('peer_candidates', []))
        _require(keys.isdisjoint(candidates), 'Alternative or resolved fixture overlap')


def _evidence(cell, *, scheduled=False, replay=False):
    proof = json.loads(cell)
    _require(all(isinstance(proof[k], str) and proof[k].strip() for k in
                 ('home', 'away', 'competition', 'category', 'round', 'source_url', 'utc', 'local', 'timezone'))
             and proof['home'] != proof['away'] and re.fullmatch('[a-f0-9]{64}', proof['source_sha256'])
             and (proof['sport'] in OFFICIAL or scheduled and proof['sport'] == 'volleyball') and (
                 re.fullmatch(r'https://[a-z0-9.-]+/[^#\s]*', proof['source_url']) if scheduled else
                 re.fullmatch('https://' + OFFICIAL[proof['sport']], proof['source_url'])),
             'Missing audited source')
    college = not scheduled and proof['sport'] == 'basketball'
    _require(proof['category'] == ('men, college varsity' if college else 'men senior'), 'Unsupported cohort')
    if college:
        _require(re.fullmatch(r'https://www\.ncaa\.com/game/\d+', proof.get('game_url', '')), 'No NCAA game')
    if not scheduled and proof['sport'] == 'icehockey':
        stage = proof.get('secondary', {})
        _require(re.fullmatch(r'https://www\.czehockey\.cz/competition/games/(?:18|2)\?gameListWidget-page=\d+',
                              stage.get('source_url', '')) and re.fullmatch('[a-f0-9]{64}', stage.get('source_sha256', '')),
                 'No Czech round evidence')
    dt = datetime.fromisoformat(proof['utc'])
    local = datetime.fromisoformat(proof['local'])
    _require(dt.tzinfo and dt.utcoffset().total_seconds() == 0
             and dt.astimezone(ZoneInfo(proof['timezone'])).replace(tzinfo=None) == local,
             'Local kickoff mismatch')
    if scheduled:
        _require(proof['status'] == 'scheduled' and 'score' not in proof and proof['event_id']
                 and (replay or dt.timestamp() > time.time()), 'Invalid schedule or past kickoff')
    else:
        _require(proof['status'] == 'finished' and dt.timestamp() < time.time()
                 and re.fullmatch(r'\d+:\d+', proof['score']), 'Missing final result')
    return proof, dt.timestamp()


def _bind(proof, pin, members):
    # The audit approves individual spellings per side of this match, never a global alias.
    _require(proof == pin['official'] and _digest(_json_compact(proof).encode()) == pin['projection_sha256'],
             'Different official event')
    labels = {}
    for field in ('home', 'away', 'competition'):
        native = sorted({m[field] for m in members})
        _require(pin['bindings'][field] == {proof[field]: native}, 'Unreviewed ' + field)
        labels[field] = set(native) | {proof[field]}
        for label in labels[field]:
            # A division number in a league title is not a squad suffix.
            if field == 'competition' and label in {
                'Taliansko II. liga', 'Taliansko / Serie B', 'Španielsko II. liga', 'Španielsko / LaLiga 2',
                'Anglicko II. liga', 'Anglicko III. liga', 'Portugalsko II. liga', 'Švajčiarsko II. liga',
            }:
                continue
            _require(label and not squad_class_from_text(label).known()
                     and not OTHER_COHORT.search(label)
                     and (field == 'competition' or not team_suffix_marker(label)), 'Cohort veto: ' + field)
    _require(labels['home'].isdisjoint(labels['away']), 'Overlapping sides')
    # Negative gate only. A token match never grants approval.
    for side, other in (('home', 'away'), ('away', 'home')):
        own, opposite = set(_words(proof[side])), set(_words(proof[other]))
        for name in labels[side]:
            tokens = set(_words(name))
            distinctive = tokens - {'hc', 'fc', 'town', 'city', 'stadion'}
            _require(len(tokens & own) > len(tokens & opposite) and distinctive & (own - opposite)
                     and not distinctive & (opposite - own), 'Ambiguous side: ' + side)


def _targets(db, rows, pins, replay, *, scheduled=False, r41=False):
    keys = set()
    fixtures = {}
    events = {}
    corroborated, duplicated = set(), set()
    allowed = BOOKS | {'MonacoBetSK'} if scheduled else BOOKS
    earliest = float('inf')
    for pid, cell in rows.items():
        row = db.execute('SELECT * FROM review_proposal WHERE proposal_id=?', (pid,)).fetchone()
        _require(row is not None and row['category'] == 'identity' and row['entity_type'] == 'event_match'
                 and row['bookmaker'] == 'TipsportSK' and row['source'] == 'prematch-cdp'
                 and not row['suggested_canonical'] and not row['corrected_canonical']
                 and (row['sport'] in OFFICIAL or scheduled and row['sport'] == 'volleyball')
                 and all(cell[k] == row[k] for k in ('category', 'entity_type', 'sport', 'competition', 'bookmaker', 'source'))
                 and cell['decision_revision'] == '1' and cell['current_status'] == 'pending'
                 and cell['decision'] == 'approve' and not cell['corrected_canonical'] and cell['reviewer_notes'],
                 'Not an event-only decision: ' + pid)
        original = dict(row)
        if replay:
            original.update(status='pending', decision_revision=1, decision=None, research_evidence=None,
                            reviewer_notes=None, decided_by=None, decided_at=None)
        _require(original['status'] == 'pending' and original['decision_revision'] == 1
                 and _hash_row(original.values()) == pins[pid]['row_sha256'], 'Snapshot drift: ' + pid)
        n = json.loads(row['native_identifiers_json'])
        key = PREFIX + n['tipsport_fixture_id']
        expected = {'provenance': 'inspector_lane_a_candidates', 'verified': False}
        if scheduled and row['dedup_key'] != key:
            candidates = sorted(json.loads(row['alternative_candidates_json']))
            key += '|alternatives:' + _digest(json.dumps(candidates).encode())
            expected['collision'] = 'ambiguous:incomplete_clique_or_family'
        _require(set(n) == {'tipsport_fixture_id', 'members', 'pairs'}
                 and row['dedup_key'] == key and _stable_id(key) == pid
                 and json.loads(row['existing_evidence_json']) == expected, 'Collision or wrong lane')
        proof, ts = _evidence(cell['research_evidence'], scheduled=scheduled, replay=replay)
        earliest = min(earliest, ts)
        _require(proof['sport'] == row['sport'], 'Wrong sport')
        _bind(proof, pins[pid], n['members'])
        peers, books = set(), set()
        for m in n['members']:
            book, src = m['source']
            start = datetime.fromisoformat(m['start'])
            if scheduled:
                # Multiple proposed peer sets must point to a single, identical event in both directions.
                event = pins[pid]['projection_sha256']
                binding = event, m['home'], m['away'], m['competition']
                _require(fixtures.setdefault(m['member'], binding) == binding, 'Conflicting fixture')
                ref = m.get('refs', {}).get('sportradar')
                if ref and book != 'MonacoBetSK':
                    corroborated.add((event, ref))
                first, original, original_ref = events.setdefault((event, book), (m['member'], binding, ref))
                if first != m['member']:
                    # Only the sealed R41 rows: same event, native sides, competition and independent ref.
                    _require(r41 and book == 'MonacoBetSK' and binding == original and ref and ref == original_ref,
                             'Conflicting fixture')
                    duplicated.add((event, ref))
            _require(book in allowed and book not in books and m['fixture_id'] and (scheduled or m['member'] not in keys)
                     and m['member'] == book + ':' + m['fixture_id'] and start.tzinfo and start.timestamp() == ts
                     and m['home'] and m['away'] and m['home'] != m['away'] and m['competition']
                     and (src == 'prematch-cdp' and n['tipsport_fixture_id'] == m['fixture_id']
                          and row['competition'] == m['competition']
                          if book == 'TipsportSK' else src == 'prematch'), 'Native header mismatch: ' + pid)
            books.add(book)
            keys.add(m['member'])
            if book != 'TipsportSK':
                peers.add(m['member'])
        _require('TipsportSK' in books and peers and len(peers) == len(n['pairs'])
                 and peers == set(json.loads(row['alternative_candidates_json']))
                 and peers == {p['peer'] for p in n['pairs'] if p['orientation'] == 'same'
                               and p['kickoff_delta_seconds'] == 0}, 'Peer or orientation mismatch')
    _require(duplicated <= corroborated, 'Uncorroborated duplicate')
    return keys, earliest


def _receipt(db, digest, rows):
    log = db.execute('SELECT * FROM review_import_log WHERE import_hash=?', (digest,)).fetchone()
    summary = dict(total_rows=len(rows), valid=len(rows), conflicts=0, invalid=0,
                   already_resolved=0, skipped_unresolved=0)
    _require(log and log['applied_count'] == len(rows) and log['summary_json'] == _json_compact(summary),
             'Partial or missing import log')
    seen = set()
    for record in db.execute('SELECT * FROM review_audit'):
        pid = record['proposal_id']
        if pid not in rows:
            continue
        cell = rows[pid]
        detail = {k: cell[k] for k in ('proposal_id', 'category', 'entity_type', 'bookmaker', 'source',
                                        'sport', 'decision', 'research_evidence', 'reviewer_notes')}
        detail.update(row=cell['_row_num'], decision_revision=1, target_canonical='')
        _require(pid not in seen and record['action'] == 'import:approve'
                 and record['old_revision'] == 1 and record['new_revision'] == 2
                 and record['author'] == log['author'] and record['at'] == log['applied_at']
                 and record['detail_json'] == _json_compact(detail), 'Unexpected audit: ' + pid)
        seen.add(pid)
        r = db.execute('SELECT * FROM review_proposal WHERE proposal_id=?', (pid,)).fetchone()
        _require(r['status'] == 'approved' and r['decision'] == 'approve' and r['decision_revision'] == 2
                 and r['decided_by'] == log['author'] and r['decided_at'] == log['applied_at']
                 and r['corrected_canonical'] is None and r['research_evidence'] == cell['research_evidence']
                 and r['reviewer_notes'] == cell['reviewer_notes'], 'Changed approval: ' + pid)
    _require(seen == rows.keys(), 'Missing approval audit')


def run(path, registry, xlsx, manifest, audit_sha256, *, backup=None, author='', expect_state=None,
        quiescent=False):
    """No backup argument = read-only. Pin comes from the two independent reviews."""
    _require(_digest(manifest) == audit_sha256 and audit_sha256 in (RELEASE, SCHEDULED_RELEASE, R41_RELEASE),
             'Unaudited manifest')
    r41 = audit_sha256 == R41_RELEASE
    scheduled = r41 or audit_sha256 == SCHEDULED_RELEASE
    data = json.loads(manifest)
    digest = _digest(xlsx)
    _require(data['xlsx_sha256'] == digest and re.fullmatch('[a-f0-9]{64}', data['snapshot_sha256']),
             'Invalid source or workbook digest')
    cells = parse_proposals_xlsx(xlsx)
    rows = {r['proposal_id']: r for r in cells}
    _require(rows and len(rows) == len(cells) and rows.keys() == data['rows'].keys(), 'Wrong audited set')
    apply = backup is not None
    _require(not apply or quiescent is True, 'Operator must attest quiescence through replay/restore')
    with closing(_open(path, 'rw' if apply else 'ro')) as db:
        db.execute('BEGIN IMMEDIATE' if apply else 'BEGIN')
        _schema(db)
        queue = _Queue(db)
        before = queue.stats()
        preview = queue.preview_import(xlsx)
        replay = preview['already_applied']
        keys, earliest = _targets(db, rows, data['rows'], replay, scheduled=scheduled, r41=r41)
        _overlaps(db, rows, keys)
        _veto(registry, keys)
        state = _state(db)
        result = dict(before=before['pending'], applied=0, projected=before['pending'],
                      replay=replay, xlsx_sha256=digest, state_sha256=state)
        if replay:
            _receipt(db, digest, rows)
            return result | {'after': before['pending']}
        _require(len(preview['valid_changes']) == len(rows) and not preview['conflicts']
                 and not preview['invalid_rows'] and not preview['already_resolved']
                 and not preview['skipped_unresolved'], 'Partial preview')
        _require(not any(r[0] in rows for r in db.execute('SELECT proposal_id FROM review_audit')),
                 'Existing audit on pending proposal')
        result['projected'] -= len(rows)
        if not apply:
            return result
        _require(author.strip() and state == expect_state, 'Missing author or changed dry-run state')
        _backup(path, backup, state)
        written = queue.apply_import(xlsx, author=author, confirm=True, expected_hash=digest)
        _require(db.in_transaction and written['applied'] == len(rows) and set(written['applied_ids']) == rows.keys()
                 and not written['registry_effects'], 'Partial import')
        _receipt(db, digest, rows)
        _targets(db, rows, data['rows'], True, scheduled=scheduled, r41=r41)
        _require(_state(db, undo=digest, pins=data['rows']) == state, 'Unexpected additional changes')
        after = queue.stats()
        _require(after['total'] == before['total'] and after['pending'] == result['projected'], 'Count mismatch')
        _veto(registry, keys)
        post = _state(db)
        _require(not scheduled or earliest > time.time(), 'Past kickoff before commit')
        db.execute('COMMIT')
    with closing(_open(path)) as check:
        check.execute('BEGIN')
        _require(_state(check) == post and _Queue(check).stats() == after,
                 'Already committed; state changed after transaction')
    return result | {'after': after['pending'], 'applied': len(rows), 'state_sha256': post,
                     'before_sha256': state}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('db', 'registry', 'xlsx', 'manifest'):
        p.add_argument('--' + name, type=Path, required=True)
    p.add_argument('--audit-sha256', required=True)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument('--dry-run', action='store_true')
    mode.add_argument('--apply', action='store_true')
    p.add_argument('--author', default='')
    p.add_argument('--backup', type=Path)
    p.add_argument('--expect-state')
    p.add_argument('--quiescent', action='store_true', help='Potvrdzujem izoláciu všetkých zapisovateľov')
    p.add_argument('--readback', action='store_true')
    args = p.parse_args()
    if args.apply:
        if not (args.backup and args.author.strip() and args.expect_state and args.quiescent) or args.readback:
            p.error('--apply vyžaduje --quiescent, --author, --expect-state a novú --backup, bez --readback')
    elif args.backup or args.expect_state or args.quiescent:
        p.error('--dry-run nepoužíva --backup, --quiescent ani --expect-state')
    result = run(args.db, args.registry, args.xlsx.read_bytes(), args.manifest.read_bytes(),
                 args.audit_sha256, backup=args.backup, author=args.author, expect_state=args.expect_state,
                 quiescent=args.quiescent)
    print(json.dumps(result), flush=True)
    if args.readback:
        _require(result['replay'], 'No import receipt')
        pending = _inspector_pending()
        print(json.dumps({'inspector_after': pending, 'delta_since_read': pending - result['after']}))
        _require(pending == result['after'], 'Reconcile concurrent changes before any further action')


if __name__ == '__main__':
    main()
