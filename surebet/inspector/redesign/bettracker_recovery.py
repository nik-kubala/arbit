"""Obnova nikdy neotvára okno ani nevydáva náhradný pokyn."""
import json
import uuid

from .bettracker_commands import digest
from .bettracker_journal import Transaction, conflict
from .bettracker_views import last_data, submission_conflict, submission_rows, ticket_can_close, tickets
from .bettracker_store import _json


VISIBLE = ('preparing', 'prepared', 'awaiting_manual')
POSSIBLE = ('intent_recorded', 'attempted')


def revoke(tx, op, reason, ticket=None):
    if not last_data(tx.db, op, 'revoked'):
        seq = tx.event('revoked', {'reason': reason}, op=op, ticket=ticket)
        tx.db.execute('UPDATE tickets SET prepare_id=NULL WHERE op=?', (op,))
    elif ticket and not tx.db.execute(
            'SELECT 1 FROM reviews WHERE ticket=? AND reason=?', (ticket, reason)).fetchone():
        seq = tx.event('recovery', {'reason': reason}, op=op, ticket=ticket)
    else:
        return
    if ticket:
        tx.review(reason, seq, ticket=ticket)


def _recover(tx, row, force):
    from .bettracker_receipts import apply
    op = row['id']
    ts = tickets(tx.db, op)
    if not ts:
        quote = last_data(tx.db, op, 'quote') if row['state'] == 'allocated' else None
        deadline = (quote or json.loads(row['snapshot']))['deadline_us']
        if force or tx.now >= deadline:
            tx.event('expired', {}, op=op)
            tx.db.execute("UPDATE operations SET state='abandoned',closed_us=? WHERE id=?", (tx.now, op))
        return
    stopped = force == 'stop' or tx.get('control', 1)['stopped']
    if stopped and any(t['hold_minor'] for t in ts):
        revoke(tx, op, 'stop')
    attempted = any(t['attempt_id'] or t['submission'] in ('accepted', 'unknown', 'rejected') for t in ts)
    for t in ts:
        sub, tid, acc = t['submission'], t['id'], t['account']
        if sub in POSSIBLE and (force or tx.now >= t['intent_until_us']):
            tx.op, tx.ticket, tx.account = op, tid, acc
            apply(tx, 'unknown', dict(op=op, ticket=tid, reason='intent_expired', effective_us=tx.now,
                  evidence=dict(type='operator_attestation', reference='system:recovery', at_us=tx.now)))
            revoke(tx, op, 'intent_expired')
        elif sub in VISIBLE + ('planned',) and (force or t['deadline_us'] is None or t['deadline_us'] <= tx.now):
            if sub == 'planned':
                if attempted or stopped or (last_data(tx.db, op, 'revoked') or {}).get('reason') == 'stop':
                    continue
                seq = tx.event('not_submitted', {'reason': 'never_visible'}, op=op, ticket=tid, account=acc)
                tx.entry(seq, acc, tid, kind='release', held=-t['hold_minor'])
                tx.db.execute('DELETE FROM holds WHERE ticket=?', (tid,))
                tx.db.execute("UPDATE tickets SET submission='not_submitted' WHERE id=?", (tid,))
            elif attempted or sub == 'preparing' or stopped or last_data(tx.db, op, 'revoked'):
                revoke(tx, op, 'session_lost', tid)
            elif not last_data(tx.db, op, 'revoked') and t['deadline_us'] is not None:
                seq = tx.event('expired', {'submission': sub}, op=op, ticket=tid, account=acc)
                tx.review('verification_expired', seq, ticket=tid)
                tx.db.execute("UPDATE tickets SET submission='prepared' WHERE id=?", (tid,))
                tx.db.execute('UPDATE holds SET deadline_us=NULL WHERE ticket=?', (tid,))


def _active(db):
    return [dict(r) for r in db.execute("SELECT * FROM operations WHERE closed_us IS NULL AND origin='scanner'")]


def recover(db, now, startup):
    from .bettracker_accounts import ensure_health_reviews
    namespace = uuid.NAMESPACE_URL
    for table, rows in (('operations', _active(db)), ('accounts', db.execute('SELECT * FROM accounts').fetchall())):
        for row in rows:
            action = 'startup' if startup else 'expiry'
            request_id = str(uuid.uuid5(namespace, f"bettracker:{table}:{action}:{row['id']}:{row['version']}"))
            tx = Transaction(db, 'system', dict(request_id=request_id, action=action, data={}, expected={}), now)
            if table == 'operations':
                _recover(tx, row, startup)
            else:
                ensure_health_reviews(tx, row['id'])
            if tx.n:
                tx.finish()
                db.execute('INSERT INTO commands VALUES(?,?,?,?,?)',
                           (request_id, 'system', digest(request_id), now, _json({'detail': {}})))


def control(tx, data):
    db = tx.db
    current = tx.get('control', 1)
    stopping = tx.action == 'stop'
    if stopping:
        for row in _active(db):
            _recover(tx, row, 'stop')
        tx.ticket = tx.op = tx.account = None
    else:
        conflict(current['stopped'] and not db.execute("SELECT 1 FROM tickets WHERE submission='unknown'").fetchone())
        conflict(not db.execute('SELECT 1 FROM reviews WHERE resolved_seq IS NULL').fetchone())
        conflict(not any(submission_conflict(row) for row in submission_rows(db)))
        if current['restore_pending']:
            marker = db.execute("SELECT seq,recorded_us FROM events WHERE kind='restore' ORDER BY seq DESC LIMIT 1").fetchone()
            conflict(marker is not None and not db.execute('''SELECT 1 FROM accounts a WHERE NOT EXISTS (
                SELECT 1 FROM events e WHERE e.account=a.id AND e.kind='reconcile' AND e.seq>?
                AND e.effective_us>=? AND e.effective_us=a.reconciled_us
                AND json_extract(e.data,'$.matched')=1)''', tuple(marker)).fetchone())
    db.execute('UPDATE control SET version=version+1,stopped=?,restore_pending=?',
               (int(stopping), current['restore_pending'] if stopping else 0))
    tx.event(tx.action, dict(data, before=current['version'], after=current['version']+1))
    return {'stopped': stopping}


def review_blocked(review, ts):
    """Kontrolu celej operácie blokuje aj rozpor na jedinej nohe."""
    reason, tid = review['reason'], review['ticket']
    if review['resolved_seq'] is not None or reason in ('reconcile_mismatch', 'legacy_unknown', 'legacy_unverified'):
        return True
    if tid is None:
        return reason == 'reopen_partial' or any(t['submission_conflict'] for t in ts)
    ticket = next((t for t in ts if t['id'] == tid), None)
    if not ticket or ticket['submission_conflict'] or ticket['submission'] in POSSIBLE + ('unknown', 'legacy_unverified'):
        return True
    if reason == 'verification_expired':
        return ticket['submission'] not in ('prepared', 'not_submitted')
    return reason == 'reopen_partial' and ticket['_reopen_pending']


def resolve(tx, data):
    review = tx.get('reviews', data['review'])
    conflict(not review_blocked(review, tickets(tx.db, tx.op) if tx.op else ()))
    if review['reason'] == 'overdrawn':
        conflict(tx.db.execute('SELECT sum(cash-held) FROM entries WHERE account=?', (tx.account,)).fetchone()[0] >= 0)
    seq = tx.event('resolve_review', data, evidence=data['evidence'], op=tx.op, ticket=tx.ticket, account=tx.account)
    tx.db.execute('UPDATE reviews SET resolved_seq=? WHERE id=?', (seq, data['review']))
    return {'review': data['review']}


def close(tx):
    row = tx.get('operations', tx.op)
    ts = tickets(tx.db, tx.op)
    conflict(ts and row['closed_us'] is None and not tx.db.execute(
        'SELECT 1 FROM reviews WHERE op=? AND resolved_seq IS NULL', (tx.op,)).fetchone())
    conflict(all(ticket_can_close(t) for t in ts))
    tx.event('close', {'final': row['state']}, op=tx.op)
    tx.db.execute("UPDATE operations SET state='closed',closed_us=? WHERE id=?", (tx.now, tx.op))
    return {'final': row['state']}


def action_center(db, now, backed_up):
    """Structured Action Center queue (Idea #9); never allows auto-retry."""
    from .bettracker_action_center import build_action_center
    return build_action_center(db, now, backed_up)[0]
