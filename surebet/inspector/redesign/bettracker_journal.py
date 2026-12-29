"""Jeden príkaz, viac účtovných udalostí, jeden commit."""
import json
import uuid
from collections import defaultdict

from .bettracker_commands import AUTHORITY, DOCUMENT_TYPES, MAX_INT, require, validate_data
from .bettracker_store import BetError, _json


# Staršia v2 účtovala čiastočný odpis k rozhodnutiu. Dôkaz musí sedieť
# s prijatím platným pri odpise: tickets.accepted_us môže byť už opravený.
# SQLite trim() bez druhého argumentu pozná iba obyčajnú medzeru.
_SPACE = ("char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,"
          "8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288)")
PARTIAL_DEBITS = f"""(
    SELECT d.seq, d.ticket, d.account, d.effective_us,
           CASE WHEN json_type(d.data,'$.reopen_pending')='true'
             AND json_type(d.data,'$.decided_us')='integer'
             AND json_extract(d.data,'$.decided_us') BETWEEN 1 AND d.recorded_us
             AND json_type(d.data,'$.debited_us')='integer'
             AND json_extract(d.data,'$.debited_us') BETWEEN 1 AND d.recorded_us
             AND d.effective_us IN (json_extract(d.data,'$.decided_us'),json_extract(d.data,'$.debited_us'))
             AND json_type(d.data,'$.debit_minor')='integer'
             AND x.cash<0 AND x.cash=-json_extract(d.data,'$.debit_minor')
             AND json_extract(d.evidence,'$.type') IN {DOCUMENT_TYPES}
             AND json_type(d.evidence,'$.reference')='text'
             AND length(json_extract(d.evidence,'$.reference')) BETWEEN 1 AND 512
             AND trim(json_extract(d.evidence,'$.reference'),{_SPACE})=json_extract(d.evidence,'$.reference')
             AND json_type(d.evidence,'$.at_us')='integer'
             AND json_extract(d.evidence,'$.at_us') BETWEEN 1 AND d.recorded_us
             AND EXISTS (
                 SELECT 1 FROM events a JOIN entries i ON i.seq=a.seq
                 WHERE a.ticket=d.ticket AND a.account=d.account AND a.seq<d.seq
                   AND i.kind='accept' AND i.ticket=d.ticket AND i.account=d.account
                   AND json_type(a.data,'$.accepted_us')='integer'
                   AND a.effective_us=json_extract(a.data,'$.accepted_us')
                   AND a.effective_us BETWEEN 1 AND min(json_extract(d.data,'$.decided_us'),
                                                        json_extract(d.data,'$.debited_us'))
                   AND NOT EXISTS (SELECT 1 FROM events r WHERE r.reverses=a.seq AND r.seq<d.seq)
             )
           THEN json_extract(d.data,'$.debited_us') END AS debited_us
    FROM events d JOIN entries x ON x.seq=d.seq
    WHERE d.kind='decision' AND x.kind='reopen_debit' AND x.ticket=d.ticket AND x.account=d.account
)"""

# Aj reverz používa pôvodný doklad. Pri rozpore ostáva čas zaúčtovaný
# v pôvodnom denníku; neskoršia náhrada nesmie zmeniť starý pin.
ACCOUNTING_EVENTS = f"""(
    SELECT e.seq, e.event_id, e.request_id, e.n, e.kind, e.actor, e.op, e.ticket, e.account,
           COALESCE(CASE WHEN e.kind IN ('decision','correct') THEN (
               SELECT COALESCE(d.debited_us,d.effective_us) FROM {PARTIAL_DEBITS} d
               WHERE d.seq=COALESCE(e.reverses,e.seq) AND d.seq<=e.seq
                 AND d.ticket=e.ticket AND d.account=e.account
           ) END, e.effective_us) AS effective_us,
           e.recorded_us, e.evidence, e.data, e.reverses
    FROM events e
)"""


def new_id():
    return str(uuid.uuid4())


def conflict(ok, code='invalid_transition'):
    if not ok:
        raise BetError(code, 409, 'Stav sa zmenil alebo tento krok nie je povolený.')


def unavailable():
    return BetError('unavailable', 503, 'Kniha nie je dostupná. Pred ďalším krokom over výsledok príkazu.')


def verify(db):
    if (db.execute('PRAGMA quick_check').fetchone()[0] != 'ok'
            or db.execute('PRAGMA foreign_key_check').fetchone()
            or not db.execute('SELECT 1 FROM control WHERE id=1').fetchone()
            or db.execute('''SELECT 1 FROM tickets t LEFT JOIN attempts a ON a.ticket=t.id
               WHERE t.submission IN ('attempted','intent_recorded') AND a.ticket IS NULL
               OR t.submission='accepted' AND (t.accepted_minor <= 0 OR t.accepted_minor IS NULL
               OR t.accepted_us IS NULL OR t.external_id IS NULL OR t.accepted_odds IS NULL)''').fetchone()):
        raise unavailable()
    balances(db)


def balances(db):
    if db.execute('''SELECT 1 FROM accounts a LEFT JOIN entries e ON a.id=e.account GROUP BY a.id
          HAVING COALESCE(SUM(e.held),0)<>COALESCE((SELECT SUM(h.amount) FROM holds h JOIN tickets t ON t.id=h.ticket
              WHERE t.account=a.id),0) OR SUM(e.open_cost)<0 OR SUM(e.held)<0
          OR MAX(ABS(SUM(e.cash)),SUM(e.open_cost),SUM(e.held),ABS(SUM(e.cash-e.held)))>?''', (MAX_INT,)).fetchone():
        raise unavailable()
    if db.execute('''SELECT 1 FROM tickets t LEFT JOIN entries e ON t.id=e.ticket
          LEFT JOIN holds h ON t.id=h.ticket GROUP BY t.id
          HAVING COALESCE(SUM(e.held),0)<>COALESCE(h.amount,0) OR SUM(e.open_cost)<0
          OR MAX(e.account<>t.account) OR SUM(e.open_cost)>COALESCE(t.accepted_minor,0)''').fetchone():
        raise unavailable()


class Transaction:
    def __init__(self, db, actor, command, now):
        self.db, self.actor, self.now = db, actor, now
        self.request_id = command['request_id']
        self.expected = command['expected']
        self.action = command['action']
        data = command['data']
        self.op, self.ticket, self.account = (data.get(k) for k in ('op', 'ticket', 'account'))
        self.n = 0
        self.lines = defaultdict(int)
        self.touched = defaultdict(set)

    def get(self, table, id):
        assert table in ('accounts', 'operations', 'tickets', 'reviews', 'attempts', 'control', 'events')
        key = 'seq' if table == 'events' else 'id'
        row = self.db.execute(f'SELECT * FROM {table} WHERE {key}=?', (id,)).fetchone()
        if row is None:
            raise BetError('not_found', 404, 'Záznam neexistuje.')
        return dict(row)

    def check(self, table, id):
        row = self.get(table, id)
        if self.actor == 'owner':
            v = self.expected.get('accounts', {}).get(id) if table == 'accounts' else self.expected.get(
                {'operations': 'op', 'tickets': 'ticket', 'control': 'control'}[table])
            conflict(v == row['version'], 'stale_version')
        return row

    def preflight(self, data):
        if self.action != 'stop':
            self.check('control', 1)
        if self.action == 'resolve_review':
            r = self.get('reviews', data['review'])
            self.op, self.ticket, self.account = r['op'], r['ticket'], r['account']
        if self.action == 'correct':
            e = self.get('events', data['target_seq'])
            self.op, self.ticket, self.account = e['op'], e['ticket'], e['account']
            kind = e['kind']
            if kind in ('record_external', 'legacy_confirm'):
                conflict(kind == 'legacy_confirm' or json.loads(e['data']).get('submission') == 'accepted')
                kind = 'accept'
            require(kind in ('accept', 'reject', 'not_submitted', 'unknown', 'submitted',
                             'decision', 'credit', 'cash', 'adjust'))
            replacement = dict(data['replacement'])
            for k, v in (('op', self.op), ('ticket', self.ticket), ('account', self.account if not self.ticket else None)):
                if v:
                    require(replacement.setdefault(k, v) == v)
            if kind != 'submitted':
                replacement.setdefault('evidence', data['evidence'])
            validate_data(kind, replacement, self.now)
        if self.ticket:
            t = self.check('tickets', self.ticket)
            conflict(self.op in (None, t['op']) and self.account in (None, t['account']))
            self.op, self.account = t['op'], t['account']
        if self.op:
            op = self.check('operations', self.op)
            # Aj zamietnutie dôkazu môže odvolať pokyn. Najprv verzie celého plánu.
            if self.action in AUTHORITY:
                if self.action == 'quote':
                    accounts = data['accounts']
                else:
                    plan = self.db.execute('SELECT rules FROM plans WHERE op=? AND rev=?',
                                           (self.op, data.get('rev', op['approved_plan']))).fetchone()
                    conflict(plan is not None)
                    accounts = json.loads(plan['rules'])['accounts']
                for aid in accounts:
                    if aid != self.account:
                        self.check('accounts', aid)
        if self.account:
            self.check('accounts', self.account)

    def touch(self, table, id):
        assert table in ('accounts', 'tickets', 'operations')
        self.touched[table].add(id)

    def event(self, kind, data, *, op=None, ticket=None, account=None, effective_us=None, evidence=None, reverses=None):
        self.n += 1
        for table, id in (('operations', op), ('tickets', ticket), ('accounts', account)):
            if id:
                self.touch(table, id)
        return self.db.execute('''INSERT INTO events(event_id,request_id,n,kind,actor,op,ticket,account,
          effective_us,recorded_us,evidence,data,reverses) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
          (new_id(), self.request_id, self.n, kind, self.actor, op, ticket, account,
           self.now if effective_us is None else effective_us, self.now, _json(evidence or {}), _json(data), reverses)).lastrowid

    def entry(self, seq, account, ticket=None, *, kind, cash=0, held=0, open_cost=0, turnover=0, settled_cost=0, pnl=0):
        self.touch('accounts', account)
        self.lines[seq] += 1
        self.db.execute('INSERT INTO entries VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                        (seq, self.lines[seq], account, ticket, kind, cash, held, open_cost, turnover, settled_cost, pnl))

    def review(self, reason, seq, *, op=None, ticket=None, account=None, due_us=None):
        require(op or ticket or account)
        if ticket:
            t = self.get('tickets', ticket)
            require(op in (None, t['op']) and account in (None, t['account']))
            op, account = t['op'], t['account']
        elif op and account:
            require(self.db.execute('SELECT 1 FROM tickets WHERE op=? AND account=?', (op, account)).fetchone())
        rid = new_id()
        self.db.execute('INSERT INTO reviews VALUES(?,?,?,?,?,?,NULL,?)', (rid, op, ticket, account, reason, seq, due_us))
        for table, id in (('operations', op), ('tickets', ticket), ('accounts', account)):
            if id:
                self.touch(table, id)
        return rid

    def finish(self):
        for account in list(self.touched['accounts']):
            if self.db.execute('SELECT SUM(cash-held)<0 FROM entries WHERE account=?', (account,)).fetchone()[0] and not self.db.execute(
                    "SELECT 1 FROM reviews WHERE account=? AND reason='overdrawn' AND resolved_seq IS NULL", (account,)).fetchone():
                self.review('overdrawn', self.event('overdrawn', {}, account=account), account=account)
        for op in list(self.touched['operations']):
            record = self.get('operations', op)
            state = derive(self.db, record)
            if state != record['state']:
                self.event('state', {'before': record['state'], 'after': state}, op=op)
                self.db.execute('UPDATE operations SET state=?,closed_us=? WHERE id=?',
                                (state, self.now if state == 'abandoned' else None, op))
        if self.n:
            versions = {}
            for table, ids in self.touched.items():
                versions[table] = {}
                for id in sorted(ids):
                    before = self.get(table, id)['version']
                    self.db.execute(f'UPDATE {table} SET version=version+1 WHERE id=?', (id,))
                    versions[table][id] = [before, before + 1]
            self.event('versions', {'changes': versions, 'control': self.get('control', 1)['version']})
            balances(self.db)


def derive(db, op):
    if op['closed_us'] is not None:
        return op['state']
    rows = db.execute('''SELECT t.submission, t.result, h.amount FROM tickets t
                         LEFT JOIN holds h ON t.id=h.ticket WHERE t.op=?''', (op['id'],)).fetchall()
    if not rows:
        return op['state']
    states = [r[0] for r in rows]
    if 'unknown' in states:
        return 'submission_unknown'
    if {'intent_recorded', 'attempted'}.intersection(states):
        return 'submitting'
    if db.execute('SELECT 1 FROM reviews WHERE op=? AND resolved_seq IS NULL', (op['id'],)).fetchone():
        return 'recovery_required'
    if 'accepted' in states:
        cost, refund, remaining = db.execute('''SELECT SUM(i.turnover),
              SUM(CASE WHEN p.event_seq IS NOT NULL AND i.kind='credit'
                       AND json_extract(e.data,'$.result') IN ('refunded','cancelled','void')
                       THEN i.settled_cost ELSE 0 END),
              SUM(i.open_cost) FROM entries i JOIN tickets t ON t.id=i.ticket JOIN events e ON e.seq=i.seq
              LEFT JOIN payments p ON p.event_seq=e.seq WHERE t.op=?''',
              (op['id'],)).fetchone()
        if not remaining and any(h for _, _, h in rows):
            return 'recovery_required'
        if refund:
            return 'fully_refunded' if refund == cost else 'partially_refunded'
        if not remaining:
            return 'fully_settled'
        if any(s in ('rejected', 'prepare_failed', 'not_submitted') for s in states):
            return 'recovery_required'
        return 'all_accepted' if states.count('accepted') == len(rows) else 'partially_submitted'
    if 'rejected' in states:
        return 'submission_rejected'
    if all(s == 'not_submitted' and h is None for s, _, h in rows):
        return 'abandoned'
    if 'not_submitted' in states or 'prepare_failed' in states or 'legacy_unverified' in states:
        return 'recovery_required'
    for sub, state in (('planned', 'reserved'), ('prepared', 'all_prepared'), ('awaiting_manual', 'awaiting_manual')):
        if all(s == sub for s in states):
            return state
    return 'preparing'
