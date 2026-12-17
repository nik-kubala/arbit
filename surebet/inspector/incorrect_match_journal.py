"""Permanent local receipts and original evidence for operator-rejected matches."""
import json
from contextlib import closing
import os
import sqlite3
import time


class IncorrectMatchJournalError(RuntimeError):
    retryable = True


_SCHEMA = """
CREATE TABLE IF NOT EXISTS incorrect_match_reports(
    report_id TEXT PRIMARY KEY, opp_key TEXT NOT NULL, episode_since REAL,
    fingerprint TEXT, pair_key TEXT NOT NULL, author TEXT NOT NULL, note TEXT NOT NULL,
    reported_at REAL NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
    payload_json TEXT NOT NULL, finish_rows_json TEXT NOT NULL, archive_batch_id TEXT NOT NULL,
    attempt_id TEXT UNIQUE, override_done INTEGER NOT NULL DEFAULT 0, override_error TEXT,
    archived INTEGER NOT NULL DEFAULT 0, archive_error TEXT, review_done INTEGER NOT NULL DEFAULT 0,
    review_id TEXT, review_error TEXT, review_retryable INTEGER NOT NULL DEFAULT 1,
    review_claimed INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS ix_im_episode ON incorrect_match_reports(opp_key, episode_since);
CREATE INDEX IF NOT EXISTS ix_im_unarchived ON incorrect_match_reports(created_at) WHERE NOT archived;
CREATE INDEX IF NOT EXISTS ix_im_incomplete ON incorrect_match_reports(created_at)
    WHERE NOT (override_done AND archived AND review_done);
"""
_PHASE_FIELDS = {'override_done', 'override_error', 'archived', 'archive_error',
                 'review_done', 'review_id', 'review_error', 'review_retryable', 'review_claimed'}


class IncorrectMatchJournal:
    path_exists = staticmethod(os.path.exists)

    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with closing(self._connect()) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript(_SCHEMA)
            cols = {r[1] for r in db.execute('PRAGMA table_info(incorrect_match_reports)')}
            if 'review_claimed' not in cols:
                db.execute('ALTER TABLE incorrect_match_reports ADD COLUMN review_claimed INTEGER NOT NULL DEFAULT 0')
            for _c, _t in (("archived", "INTEGER NOT NULL DEFAULT 0"), ("archive_error", "TEXT"),
                           ("review_done", "INTEGER NOT NULL DEFAULT 0")):
                if _c not in cols:
                    db.execute(f'ALTER TABLE incorrect_match_reports ADD COLUMN {_c} {_t}')

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=0.25)
        try:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA synchronous=FULL')
        except BaseException:
            db.close()  # closing(self._connect()) ešte nedostalo otvorené spojenie
            raise
        return db

    @staticmethod
    def _row(row):
        if row is None:
            return None
        data = dict(row)
        data['payload'] = json.loads(data.pop('payload_json'))
        data['finish_rows'] = json.loads(data.pop('finish_rows_json'))
        return data

    def create(self, row):
        params = dict(row, payload_json=json.dumps(row['payload'], ensure_ascii=False, allow_nan=False),
                      finish_rows_json=json.dumps(row['finish_rows'], ensure_ascii=False, allow_nan=False),
                      attempt_id=row.get('attempt_id'))
        with closing(self._connect()) as db, db:
            db.execute('INSERT INTO incorrect_match_reports(report_id, opp_key, episode_since, fingerprint, '
                       'pair_key, author, note, reported_at, created_at, updated_at, payload_json, finish_rows_json, '
                       'archive_batch_id, attempt_id) VALUES (:report_id,:opp_key,:episode_since,:fingerprint,'
                       ':pair_key,:author,:note,:reported_at,:created_at,:updated_at,:payload_json,:finish_rows_json,'
                       ':archive_batch_id,:attempt_id) ON CONFLICT(report_id) DO NOTHING', params)
            return self._row(db.execute('SELECT * FROM incorrect_match_reports WHERE report_id=?',
                                        (row['report_id'],)).fetchone())

    def _one(self, clause, *params):
        with closing(self._connect()) as db:
            return self._row(db.execute('SELECT * FROM incorrect_match_reports WHERE ' + clause, params).fetchone())

    def get(self, report_id):
        return self._one('report_id=?', report_id)

    def get_by_attempt(self, attempt_id):
        return self._one('attempt_id=?', attempt_id)

    def get_for_episode(self, key, since):
        return self._one('opp_key=? AND episode_since=? ORDER BY created_at DESC LIMIT 1', key, since)

    def latest_for_key(self, key):
        return self._one('opp_key=? ORDER BY (override_done AND archived AND review_done), created_at DESC LIMIT 1', key)

    def _list(self, predicate, limit, after=None):
        clause = ' WHERE ' + predicate
        params = []
        if after is not None:
            clause += ' AND (created_at, rowid) > (?, ?)'
            params += [after[0], after[1]]
        clause += ' ORDER BY created_at, rowid LIMIT ?'
        params.append(limit)
        with closing(self._connect()) as db:
            return [self._row(row) for row in db.execute('SELECT rowid, * FROM incorrect_match_reports' + clause, params)]

    def list_incomplete(self, limit=50, after=None):
        return self._list('NOT (override_done AND archived AND review_done)', limit, after)

    def list_unarchived(self, limit=50, after=None):
        return self._list('NOT archived', limit, after)

    def has_unarchived(self):
        with closing(self._connect()) as db:
            return db.execute('SELECT 1 FROM incorrect_match_reports WHERE NOT archived LIMIT 1').fetchone() is not None

    @classmethod
    def has_unarchived_at_path(cls, path):
        return cls.path_exists(path) and cls(path).has_unarchived()

    def update_phase(self, report_id, **fields):
        if not fields or not _PHASE_FIELDS.issuperset(fields):
            raise ValueError('invalid report phase fields')
        sets = ', '.join(f'{name}=?' for name in fields)
        with closing(self._connect()) as db, db:
            cur = db.execute(f'UPDATE incorrect_match_reports SET {sets}, updated_at=? WHERE report_id=?',
                             (*fields.values(), time.time(), report_id))
            if cur.rowcount != 1:
                raise KeyError('report_not_found')
