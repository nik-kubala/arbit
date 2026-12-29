"""Čítacie projekcie v rámci jednej snímky. Žiadne overenie ponuky ani mutácie."""
import json
import sqlite3
from collections import defaultdict

from ...bookmaker_registry import BOOK_KEYS, DISPLAY_NAMES, SK_BOOKS
from .bettracker_commands import MAX_INT, require, check_id
from .bettracker_store import BetError


def decoded(row, *columns):
    out = dict(row)
    for key in columns:
        if isinstance(out.get(key), str):
            out[key] = json.loads(out[key])
    return out


def one(db, sql, args=()):
    row = db.execute(sql, args).fetchone()
    if row is None:
        raise BetError('not_found', 404, 'Záznam neexistuje.')
    return row


def last_seq(db):
    return db.execute('SELECT COALESCE(MAX(seq),0) FROM events').fetchone()[0]


def last_data(db, op, kind):
    r = db.execute('SELECT data FROM events WHERE op=? AND kind=? ORDER BY seq DESC LIMIT 1', (op, kind)).fetchone()
    return json.loads(r[0]) if r else None


def submission_conflict(ticket):
    """Vratka vyrovná istinu, no neruší prijatie ani jeho obrat."""
    sub, legacy = ticket['submission'], ticket['legacy_status']
    if sub == 'accepted':
        return legacy in ('excluded', 'unreviewed')
    return bool(ticket['booked_turnover'] or legacy == 'confirmed' or
                (legacy == 'excluded' and sub != 'not_submitted'))


def submission_rows(db, op=None):
    """Podklady pre odvodenie stavu jednej operácie alebo kontrolu celej knihy pri resume."""
    # Potvrdenie výpisu môže dostať aj spojenie bez row_factory.
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    sql = '''SELECT t.id, t.submission, h.amount, l.status AS legacy_status,
                    SUM(i.turnover) AS booked_turnover
             FROM tickets t LEFT JOIN holds h ON h.ticket=t.id
             LEFT JOIN legacy_map l ON l.ticket=t.id LEFT JOIN entries i ON i.ticket=t.id'''
    if op is not None:
        return cursor.execute(sql + ' WHERE t.op=? GROUP BY t.id', (op,))
    return cursor.execute(sql + ' GROUP BY t.id')


def tickets(db, op):
    rows = db.execute('''SELECT t.*, a.id AS attempt_id,a.upper_minor,a.attempted_minor,a.declared_minor,a.declared_odds,
          a.intent_until_us,a.decided_us AS verdict_us,h.kind AS hold_kind,h.deadline_us,
          COALESCE(h.amount,0) AS hold_minor,COALESCE(SUM(i.open_cost),0) AS outstanding,
          SUM(i.settled_cost) AS _settled_cost, COALESCE(SUM(i.pnl),0) AS pnl,
          SUM(i.turnover) AS booked_turnover, l.status AS legacy_status FROM tickets t
          LEFT JOIN attempts a ON t.id=a.ticket LEFT JOIN holds h ON t.id=h.ticket
          LEFT JOIN entries i ON t.id=i.ticket LEFT JOIN legacy_map l ON l.ticket=t.id
          WHERE t.op=? GROUP BY t.id ORDER BY t.ordinal''', (op,))
    result = []
    for row in rows:
        t = decoded(row, 'native')
        t['submission_conflict'] = submission_conflict(row)
        del t['booked_turnover']
        from .bettracker_receipts import effective_decisions, has_pending_reopen
        t['_reopen_pending'] = has_pending_reopen(db, t['id'])
        t['decisions'] = [dict(d['event']['_data'], seq=d['seq'], credited=d['credited'],
                               credit_seq=d['credit_seq']) for d in effective_decisions(db, t['id'])]
        t['pending_cost_minor'] = sum(d['cost_minor'] for d in t['decisions'] if not d['credited'])
        t['open_minor'] = t.pop('outstanding') - t['pending_cost_minor']
        if t['submission'] == 'unknown':
            fact = db.execute("SELECT data FROM events WHERE ticket=? AND kind='unknown' ORDER BY seq DESC LIMIT 1", (t['id'],)).fetchone()
            obs = json.loads(fact[0]).get('observed', {}) if fact else {}
            t.update(observed_minor=obs.get('accepted_minor'), observed_odds=obs.get('accepted_odds'))
        result.append(t)
    return result


def plans(db, op):
    if op['approved_plan']:
        low = high = op['approved_plan']
    elif op['state'] == 'allocated':
        q = last_data(db, op['id'], 'quote')
        low, high = q['first_rev'], q['last_rev']
    else:
        return []
    return [decoded(p, 'rules', 'sequence', 'allocation', 'scenarios') for p in db.execute(
        'SELECT * FROM plans WHERE op=? AND rev BETWEEN ? AND ? ORDER BY rev', (op['id'], low, high))]


def ticket_can_close(t):
    if t.get('submission_conflict') or t.get('_reopen_pending') or t.get('reopen_debits'):
        return False
    if t.get('legacy_status') == 'unreviewed' or t['open_minor'] or t['hold_minor'] or t['pending_cost_minor']:
        return False
    if t['submission'] != 'accepted':
        return t['submission'] in ('not_submitted', 'rejected')
    # Pri vyrovnanom importe môže aj po zvýšení prijatia cez correct zostať open_cost nulový.
    accepted, settled = t.get('accepted_minor'), t.get('_settled_cost', t.get('settled_cost_minor'))
    return type(accepted) is int and 0 < accepted <= MAX_INT and type(settled) is int and settled == accepted


def actions(op, stopped):
    if op['closed_us'] is not None:
        return []
    ts = op['tickets']
    result = set()
    for t in ts:
        if t['submission_conflict']:
            continue
        sub = t['submission']
        if t.get('legacy_status') == 'unreviewed':
            result.update(('legacy_confirm', 'legacy_exclude'))
        elif sub == 'accepted':
            if t['open_minor']:
                result.add('decision')
            if t['pending_cost_minor']:
                result.add('credit')
        elif sub in ('unknown', 'attempted', 'intent_recorded'):
            result.update(('accept', 'reject', 'not_submitted'))
            if sub != 'unknown':
                result.add('unknown')
            if not t['submitted_us']:
                result.add('submitted')
        elif t['hold_minor']:
            result.add('not_submitted')
            if sub != 'planned':
                result.add('unknown')
            if sub == 'preparing' and t['prepare_id']:
                result.update(('prepared', 'prepare_failed'))
    if any(not r['resolution_blocked'] for r in op['reviews']):
        result.add('resolve_review')
    if any(t['submission_conflict'] for t in ts):
        return sorted(result)
    if ts and not op['reviews'] and all(ticket_can_close(t) for t in ts):
        result.add('close')
    if not stopped and op['origin'] == 'scanner' and not op['reviews'] and not op['revoked']:
        result.update({'selected': ['quote'], 'allocated': ['quote', 'reserve'], 'reserved': ['prepare'],
                       'preparing': [] if any(t['submission'] == 'preparing' for t in ts) else ['prepare'],
                       'all_prepared': ['ready'], 'awaiting_manual': ['intent'],
                       'partially_submitted': ['continuation'] + (['intent'] if op['continuation'] else [])}.get(op['state'], []))
    return sorted(result)


def operation(db, id, now, stopped=False):
    from ..allocation import exposure
    from .bettracker_recovery import review_blocked
    op = decoded(one(db, 'SELECT * FROM operations WHERE id=?', (id,)), 'snapshot')
    op['plans'] = plans(db, op)
    op['tickets'] = tickets(db, id)
    from .bettracker_action_center import enrich_reviews
    op['reviews'] = enrich_reviews(
        db, [dict(r) for r in db.execute('SELECT * FROM reviews WHERE op=? AND resolved_seq IS NULL', (id,))], now
    )
    for r in op['reviews']:
        r['resolution_blocked'] = review_blocked(r, op['tickets'])
    for t in op['tickets']:
        t['reviews'] = [r for r in op['reviews'] if r['ticket'] == t['id']]
    op['revoked'] = bool(last_data(db, id, 'revoked'))
    cont = last_data(db, id, 'continuation')
    if stopped or not cont or cont['version'] != op['version'] or cont['until_us'] <= now:
        cont = None
    op['continuation'] = cont
    op['continuation_hash'] = cont and cont['continuation_hash']
    outcomes = [leg['outcome'] for leg in op['snapshot']['legs']] if op['origin'] == 'scanner' else None
    op['exposure'] = exposure(op['tickets'], outcomes) if op['tickets'] else None
    op['allowed_actions'] = actions(op, stopped)
    for t in op['tickets']:
        del t['_settled_cost']
        del t['_reopen_pending']
    return op


def operation_at_seq(db, op_item, now, pin, stopped=False):
    from ..allocation import exposure
    from .bettracker_reports import listing
    op = dict(op_item)
    if isinstance(op.get('snapshot'), str):
        op['snapshot'] = json.loads(op['snapshot'])
    if op.get('approved_plan') is not None:
        op['plans'] = [decoded(p, 'rules', 'sequence', 'allocation', 'scenarios') for p in db.execute(
            'SELECT * FROM plans WHERE op=? AND rev=?', (op['id'], op['approved_plan']))]
    elif op.get('state') == 'allocated':
        r = db.execute(
            "SELECT data FROM events WHERE op=? AND kind='quote' AND seq<=? ORDER BY seq DESC LIMIT 1",
            (op['id'], pin)).fetchone()
        if r:
            q = json.loads(r[0])
            op['plans'] = [decoded(p, 'rules', 'sequence', 'allocation', 'scenarios') for p in db.execute(
                'SELECT * FROM plans WHERE op=? AND rev BETWEEN ? AND ? ORDER BY rev',
                (op['id'], q['first_rev'], q['last_rev']))]
        else:
            op['plans'] = []
    else:
        op['plans'] = []
    t_res = listing(db, 'tickets', {'op': op['id'], 'as_of_seq': pin}, now)
    tks = sorted(t_res['items'], key=lambda t: (t.get('ordinal', 0), t['id']))
    for t in tks:
        if op['origin'] == 'legacy' and any(d['superseded'] and d['result'] == 'lost' for d in t['decisions']):
            # Aj pri chybnom staršom rozpise v2 má detail k pinu ukázať tú
            # istú zaúčtovanú expozíciu ako tickets() pred ďalším zápisom.
            posted = db.execute('''SELECT SUM(i.open_cost) FROM entries i JOIN events e ON e.seq=i.seq
                WHERE i.ticket=? AND i.seq<=?
                HAVING MAX(e.kind='legacy_confirm' AND json_extract(e.data,'$.basis')='settled')''',
                (t['id'], pin)).fetchone()
            if posted:
                t['open_minor'] = posted[0] - t['pending_cost_minor']
        if t.get('submission') == 'unknown':
            fact = db.execute(
                "SELECT data FROM events WHERE ticket=? AND kind='unknown' AND seq<=? ORDER BY seq DESC LIMIT 1",
                (t['id'], pin)).fetchone()
            obs = json.loads(fact[0]).get('observed', {}) if fact else {}
            t.update(observed_minor=obs.get('accepted_minor'), observed_odds=obs.get('accepted_odds'))
    op['tickets'] = tks
    op['reviews'] = [r for r in (
        dict(row, resolved_seq=None if (row['resolved_seq'] or 0) > pin else row['resolved_seq'])
        for row in db.execute('SELECT * FROM reviews WHERE op=? AND opened_seq<=? ORDER BY opened_seq', (op['id'], pin))
    ) if r['resolved_seq'] is None]
    for t in op['tickets']:
        t['reviews'] = [r for r in op['reviews'] if r['ticket'] == t['id']]
    op['revoked'] = bool(db.execute(
        "SELECT 1 FROM events WHERE op=? AND kind='revoked' AND seq<=? LIMIT 1", (op['id'], pin)).fetchone())
    c_row = db.execute(
        "SELECT data FROM events WHERE op=? AND kind='continuation' AND seq<=? ORDER BY seq DESC LIMIT 1",
        (op['id'], pin)).fetchone()
    cont = json.loads(c_row[0]) if c_row else None
    if stopped or not cont or cont['version'] != op['version'] or cont['until_us'] <= now:
        cont = None
    op['continuation'] = cont
    op['continuation_hash'] = cont and cont['continuation_hash']
    outcomes = [leg['outcome'] for leg in op['snapshot']['legs']] if op['origin'] == 'scanner' else None
    op['exposure'] = exposure(op['tickets'], outcomes) if op['tickets'] else None
    op['allowed_actions'] = []
    return op


def overview(db, now, backed_up):
    from .bettracker_accounts import accounts
    rows = accounts(db, now)
    totals = defaultdict(lambda: defaultdict(int))
    for a in rows:
        a['cancellation'] = 'unconfirmed'
        a['auto_blockers'] = ['manual_only', 'no_provider_permit', 'no_idempotency', 'no_receipt_lookup']
        for k in ('cash', 'held', 'available', 'open_cost'):
            totals[a['currency'], a['scale']][k] += a[k]
    by_currency = [dict(values, currency=c, scale=s, capital=values['cash']+values['open_cost'])
                   for (c, s), values in sorted(totals.items())]
    control = one(db, 'SELECT * FROM control')
    from .bettracker_action_center import build_action_center
    from .bettracker_readiness import backup_metadata
    _, alerts = build_action_center(db, now, backed_up, accounts_rows=rows)
    bmeta = backup_metadata(None, now_us=now, backed_up=backed_up)
    # Ručný panel EUR má historicky Tipsport na konci aj pri prázdnej knihe.
    eur_books = [dict(id=b, book=BOOK_KEYS[b], label=DISPLAY_NAMES[b])
                 for b in sorted(SK_BOOKS, key=lambda book: book == "TipsportSK")]
    return dict(as_of_us=now, mode='MANUAL', control=control['version'], stopped=bool(control['stopped']),
                restore_pending=bool(control['restore_pending']), backup_verified=backed_up,
                backup_meta=bmeta, accounts=rows, eur_books=eur_books,
                statement_books=[dict(book=key, label=DISPLAY_NAMES[b]) for b, key in BOOK_KEYS.items()],
                totals_by_currency=by_currency, alerts=alerts, last_seq=last_seq(db))


def replay(db, request_id, digest=None):
    row = db.execute('SELECT digest,reply FROM commands WHERE request_id=?', (request_id,)).fetchone()
    if not row:
        return None
    if digest and digest != row[0]:
        raise BetError('idempotency_conflict', 409, 'Toto ID už patrí inému príkazu.')
    reply = json.loads(row[1])
    if 'error' in reply:
        raise BetError(reply['error'], reply['status'], 'Nepovolený krok.', **reply['extra'])
    for key in ('prefill', 'until_us', 'continuation_hash'):
        reply['detail'].pop(key, None)
    return dict(reply, duplicate=True, allowed_actions=[])


def read(db, resource, filters, now, backed_up, *, backup_dir=None, active_backup=None, db_path=None):
    from .bettracker_readiness import backup_metadata, readiness_report
    from .bettracker_reports import listing
    if resource == 'overview':
        require(not filters)
        out = overview(db, now, backed_up)
        out['backup_meta'] = backup_metadata(
            backup_dir, now_us=now, backed_up=backed_up,
            active_backup=active_backup, db_path=db_path,
        )
        return out
    if resource == 'daily':
        from .bettracker_policy import daily_summary
        require(not filters)
        out = daily_summary(db, filters, now)
        out['backup_verified'] = backed_up
        out['backup_meta'] = backup_metadata(
            backup_dir, now_us=now, backed_up=backed_up,
            active_backup=active_backup, db_path=db_path,
        )
        return out
    if resource == 'readiness':
        require(not filters)
        return readiness_report(
            db, now, backed_up, backup_dir=backup_dir,
            active_backup=active_backup, db_path=db_path,
        )
    if resource == 'bankroll':
        from .bettracker_bankroll import bankroll_panel
        return bankroll_panel(db, filters, now)
    if resource == 'actions':
        from .bettracker_action_center import build_action_center
        require(not filters)
        return build_action_center(db, now, backed_up)[0]
    if resource == 'attribution':
        from .bettracker_attribution import attribution_report
        return attribution_report(db, filters, now)
    if resource == 'command':
        require(set(filters) == {'request_id'})
        check_id(filters['request_id'])
        result = replay(db, filters['request_id'])
        if result is None:
            raise BetError('not_found', 404, 'Príkaz sa nenašiel.')
        return result
    require(resource in ('operations', 'tickets', 'audit'))
    result = listing(db, resource, filters, now)
    if resource == 'operations' and filters.get('id') and result['items']:
        stopped = not backed_up or one(db, 'SELECT stopped FROM control')[0]
        if result['as_of_seq'] == last_seq(db):
            result['items'] = [operation(db, item['id'], now, stopped) for item in result['items']]
        else:
            result['items'] = [operation_at_seq(db, item, now, result['as_of_seq'], stopped) for item in result['items']]
    return result
