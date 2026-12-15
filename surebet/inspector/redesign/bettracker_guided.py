"""Jednorazové oprávnenia na manuálne kroky. Finančné fakty majú vlastnú cestu."""
import json
from decimal import Decimal

from .. import betproof
from ..allocation import verify_fixed
from ...server.collection_ops import BOOKS
from .bettracker_accounts import accounts
from .bettracker_commands import digest, require
from .bettracker_journal import conflict, new_id
from .bettracker_recovery import revoke
from .bettracker_reports import history
from .bettracker_store import BetError, _json
from .bettracker_views import operation


def block(field, code='not_actionable', reasons=None):
    raise BetError(code, 422, 'Kontrola neprešla.', reasons=reasons or [dict(field=field)])


def check_deadline(proof, now):
    if now >= proof['deadline_us']:
        block('deadline_us', 'expired')
    try:
        betproof.check_stat(proof['path'], proof['stat'])
    except betproof.BetproofError as e:
        raise BetError(e.code, e.status, e.message) from e


def _odds(n):
    return format(Decimal(str(n)).normalize(), 'f')


def _overlap(db, op, row):
    if not row.get('event_id') or not row.get('canonical_market'):
        block('identity_unverified')
    other = 0
    keys = ('bookmaker', 'source', 'fixture', 'market_id', 'selection_id')
    selections = {tuple(leg[k] for k in keys) for leg in row['legs']}
    from .bettracker_policy import _same_event, _leg_direction, direction as _pdir
    _my_dirs = {_leg_direction(_l) for _l in row['legs']}
    for snap, native, amount in db.execute("""SELECT o.snapshot,t.native,SUM(i.open_cost+i.held)
            FROM operations o JOIN tickets t ON t.op=o.id JOIN entries i ON i.ticket=t.id
            WHERE o.id<>? AND o.closed_us IS NULL GROUP BY t.id HAVING SUM(i.open_cost+i.held)>0""", (op,)):
        leg = json.loads(native)
        if tuple(leg.get(k) for k in keys) in selections:
            block('native_overlap')
        old = json.loads(snap)
        if not old.get('event_id') or not old.get('canonical_market'):
            block('identity_unverified')
        _same = _same_event(old, row, old_leg=leg)
        _old_dirs = {_leg_direction(_l) for _l in (old.get('legs') or []) if isinstance(_l, dict)}
        _old_dir = next(iter(_old_dirs)) if len(_old_dirs) == 1 else _pdir(leg.get('semantics'), leg.get('outcome'))
        _my_dir = next(iter(_my_dirs)) if len(_my_dirs) == 1 else 'unknown'
        if old['canonical_market'] == row['canonical_market'] and _same:
            other += amount
        elif _same and ({_my_dir, _old_dir} != {'home', 'away', 'draw'} or 'unknown' in (_my_dir, _old_dir)):
            # Ten istý zápas naprieč trhmi: konzervatívne započítať expozíciu aj pri
            # neznámom/opačnom smere (opačný blokuje policy_check inde; unknown = overlap).
            other += amount
    return other


def _min_leg_cents(a, minor_to_cents):
    rules = a.get('rules') if isinstance(a.get('rules'), dict) else {}
    limits = a.get('limits') if isinstance(a.get('limits'), dict) else {}
    step = rules.get('step')
    smin = rules.get('stake_min') if rules.get('stake_min') is not None else limits.get('stake_min')
    if isinstance(step, int) and not isinstance(step, bool) and step > 0 \
            and isinstance(smin, int) and not isinstance(smin, bool) and smin >= 0:
        minor = max(step, -(-smin // step) * step) if smin > 0 else step
    elif isinstance(smin, int) and not isinstance(smin, bool) and smin > 0:
        minor = smin
    else:
        minor = 1
    cents = minor_to_cents(minor, a.get('scale', 2))
    return max(1, cents if cents is not None else 1)


def risk(db, now, op, proof, data):
    row, ids = proof['row'], data['accounts']
    require(len(ids) == len(set(ids)) == len(row['legs']))
    by_id = {a['id']: a for a in accounts(db, now, exclude_op=op)}
    selected, failures = [], []
    capital = 0
    for a in by_id.values():
        # Vyčerpaný limit na ďalší tiket neruší už overený kapitál.
        if all(r['field'] == a['binding'] for r in a['reasons']):
            capital += a['cash'] + a['open_cost']
    for i, aid in enumerate(ids):
        a = by_id.get(aid)
        if not a or BOOKS.get(a['book']) != row['legs'][i]['bookmaker']:
            block('bookmaker')
        if i in proof['accepted']:
            # Už zaúčtované C → O; nejde o žiadosť o ďalší vklad z tohto účtu.
            a['reasons'] = [r for r in a['reasons'] if r['field'] != a['binding']]
            a.update(eligible=not a['reasons'], max_minor=data['stakes_minor'][i])
        failures.extend(a['reasons'])
        selected.append(a)
    if failures:
        block('account', 'infeasible', failures)
    from .bettracker_policy import policy_check, _minor_to_cents
    # Bez ručných súm vyžadujeme EUR účty a overíme aspoň minimálne vklady;
    # skutočné sumy každého variantu následne overí filter_variants() v _quote().
    _raw = data.get('stakes_minor')
    if _raw is not None:
        _cents = None
        if isinstance(_raw, (list, tuple)) and len(_raw) == len(ids) and all(
                isinstance(s, int) and not isinstance(s, bool) for s in _raw):
            _cents = []
            for _i, _aid in enumerate(ids):
                _acc = by_id.get(_aid)
                if _acc is None or _acc.get('currency') != 'EUR':
                    _cents = None
                    break
                _cents.append(_minor_to_cents(_raw[_i], _acc.get('scale', 2)))
    elif all((by_id.get(_aid) or {}).get('currency') == 'EUR' for _aid in ids):
        _cents = [_min_leg_cents(by_id[_aid], _minor_to_cents) for _aid in ids]
    else:
        _cents = None
    _blocks, _warnings = policy_check(db, row, now, stakes_cents=_cents, exclude_op=op,
                                      accepted_legs=proof.get('accepted'), ages=proof.get('ages'))
    if _blocks:
        block('policy', 'infeasible', _blocks)
    other = _overlap(db, op, row)
    bp = min(a['rules']['op_bankroll_bp'] for a in selected)
    cap = min(data['budget_minor'], capital * bp // 10000 - other)
    if cap <= 0:
        block('bankroll', 'infeasible')
    rules = dict(accounts=ids, revisions=[a['rev'] for a in selected], budget_minor=data['budget_minor'],
                 bankroll_minor=capital, op_bankroll_bp=bp, overlap_minor=other, cap_minor=cap,
                 binding='budget' if cap == data['budget_minor'] else 'bankroll',
                 limits=[a['limits'] for a in selected], policy_warnings=_warnings)
    return selected, rules, history(db, selected, row, now)


def _audit(proof):
    return {k: proof[k] for k in ('digest', 'generation', 'broker', 'deadline_us', 'ages')}


def _scenarios(v):
    return dict(worst_minor=v['worst_minor'], best_minor=max(v['payouts_minor'])-v['total_minor'],
                payouts_minor=v['payouts_minor'], partial=v['orders'][0])


def _quote(tx, proof, selected, rules, stats):
    result = proof['allocation']
    if result['expired']:
        block('deadline_us', 'expired')
    if result['search_limit']:
        block('budget_minor', 'search_limit')
    if not result['variants']:
        block('allocation', 'infeasible', result['reasons'])
    # Filter variantov podľa SKUTOČNÝCH stakes_minor (nie budget): napr. stake=25 EUR
    # a leg_limit=15 EUR -> split 13/12 prejde, 20/5 blokuje len variant s 20.
    from .bettracker_policy import filter_variants
    _acc_cents = [(a.get('currency'), a.get('scale', 2)) for a in selected]
    _allowed, _rejected, _pwarns = filter_variants(tx.db, proof['row'], tx.now,
                                                   result['variants'], _acc_cents, exclude_op=tx.op,
                                                   accepted_legs=proof.get('accepted'),
                                                   ages=proof.get('ages'))
    if not _allowed:
        block('policy', 'infeasible', _rejected or [dict(field='policy_no_variant')])
    result = dict(result, variants=_allowed)
    rules['policy_warnings'] = _pwarns
    fields = ('attempts', 'verdict_samples', 'p95_verdict_us', 'preparations', 'prepared',
              'prep_p95_us', 'price_changes', 'failure_rate', 'free_limit_minor')
    rules.update(threshold_bp=result['threshold_bp'],
                 history=[{k: stats[aid][k] for k in fields} for aid in rules['accounts']])
    first = tx.db.execute('SELECT COALESCE(MAX(rev),0)+1 FROM plans WHERE op=?', (tx.op,)).fetchone()[0]
    tx.event('risk_passed', dict(rules=rules, proof=_audit(proof)), op=tx.op)
    for rev, variant in enumerate(result['variants'], first):
        sequence = variant['sequence']
        verify_fixed(proof['row'], variant['stakes_minor'], rules['threshold_bp'], accounts=selected,
                     history=stats, order=sequence, budget_minor=rules['cap_minor'])
        scenarios = _scenarios(variant)
        consent = digest(dict(op=tx.op, rev=rev, rules=rules, fingerprint=proof['fingerprint'],
            first_seen=proof['first_seen'], inspector_since=proof['inspector_since'],
            legs=proof['row']['fields'], allocation=variant, scenarios=scenarios, deadline_us=proof['deadline_us']))
        tx.db.execute('INSERT INTO plans VALUES(?,?,?,?,?,?,?,?,?)', (tx.op, rev, tx.now, proof['deadline_us'],
                      consent, _json(rules), _json(variant), _json(scenarios), _json(sequence)))
    tx.db.execute("UPDATE operations SET state='allocated' WHERE id=?", (tx.op,))
    detail = dict(first_rev=first, last_rev=rev, deadline_us=proof['deadline_us'], reasons=result['reasons'],
                  policy_warnings=rules['policy_warnings'])
    tx.event('quote', detail, op=tx.op)
    return detail


def _reserve(tx, proof, plan):
    deadline = min(plan['deadline_us'], proof['deadline_us'])
    proof['deadline_us'] = deadline
    tx.db.execute('UPDATE operations SET approved_plan=? WHERE id=?', (plan['rev'], tx.op))
    for i, leg in enumerate(proof['row']['legs']):
        tid, aid = new_id(), plan['rules']['accounts'][i]
        amount = plan['allocation']['stakes_minor'][i]
        tx.db.execute("""INSERT INTO tickets(id,op,ordinal,account,plan_rev,native,planned_minor,
            planned_odds,submission,result,version) VALUES(?,?,?,?,?,?,?,?,'planned','none',0)""",
            (tid, tx.op, i, aid, plan['rev'], _json(leg), amount, _odds(leg['price'])))
        tx.db.execute("INSERT INTO holds VALUES(?,'reserved',?,?,?)", (tid, amount, tx.now, deadline))
        seq = tx.event('reserve', dict(amount=amount, rev=plan['rev'], consent_hash=plan['consent_hash'],
                       proof=_audit(proof)), op=tx.op, ticket=tid, account=aid)
        tx.entry(seq, aid, tid, kind='reserve', held=amount)
    return dict(until_us=deadline)


def _expiry(tx, deadline):
    tx.db.execute('UPDATE holds SET deadline_us=? WHERE ticket IN (SELECT id FROM tickets WHERE op=?)',
                  (deadline, tx.op))


def prepared(tx, data):
    t = tx.get('tickets', tx.ticket)
    conflict(t['submission'] == 'preparing' and t['prepare_id'] == data['prepare_id'])
    deadline = tx.db.execute('SELECT deadline_us FROM holds WHERE ticket=?', (tx.ticket,)).fetchone()[0]
    ok = (tx.action == 'prepared' and data['observed_odds'] == t['planned_odds']
          and deadline and deadline > tx.now and not tx.get('control', 1)['stopped'])
    state = 'prepared' if ok else 'prepare_failed'
    tx.event(state, data, op=tx.op, ticket=tx.ticket, account=tx.account)
    tx.db.execute('UPDATE tickets SET prepare_id=NULL, submission=? WHERE id=?', (state, tx.ticket))
    if not ok:
        revoke(tx, tx.op, state, tx.ticket)
    return dict(prepared=bool(ok))


def _continue(tx, op, plan, proof, fixed, until, version):
    ts = op['tickets']
    accepted = [{k: ts[i][k] for k in ('id', 'account', 'accepted_us', 'accepted_minor', 'accepted_odds', 'external_id')}
                for i in proof['accepted']]
    remaining = [{k: ts[i][k] for k in ('id', 'account', 'planned_minor', 'planned_odds', 'native')}
                 for i in proof['remaining']]
    scenarios = _scenarios(fixed)
    scenarios.update(incomplete_worst_minor=op['exposure']['worst_minor'],
                     incomplete_best_minor=op['exposure']['best_minor'])
    detail = dict(version=version, until_us=until, accepted=accepted, remaining=remaining,
                  scenarios=scenarios, next_ticket=remaining[0]['id'])
    detail['continuation_hash'] = digest(dict(detail, consent_hash=plan['consent_hash'],
        sequence=plan['sequence'], revisions=plan['rules']['revisions']))
    return detail


def _step(tx, op, plan, proof, fixed, data):
    ts, deadline = op['tickets'], proof['deadline_us']
    for i, t in enumerate(ts):
        conflict(t['account'] == plan['rules']['accounts'][i] and t['planned_minor'] == fixed['stakes_minor'][i]
                 and t['planned_odds'] == _odds(proof['row']['legs'][i]['price']))
        if i in proof['accepted']:
            conflict(t['result'] == 'open' and t['submission'] == 'accepted' and not t['hold_minor'])
        else:
            conflict(t['hold_minor'] == t['planned_minor'] and t['result'] == 'none' and t['verdict_us'] is None)
            if t['deadline_us'] is not None and tx.now >= t['deadline_us']:
                block('deadline_us', 'expired')
    detail = dict(until_us=deadline, policy_warnings=(proof.get('policy_warnings') or plan['rules'].get('policy_warnings') or []))
    if tx.action == 'prepare':
        t = tx.get('tickets', tx.ticket)
        conflict(t['submission'] == 'planned' and all(x['submission'] in ('prepared', 'planned') for x in ts))
        tx.db.execute("UPDATE holds SET kind='visible' WHERE ticket=?", (tx.ticket,))
        tx.db.execute("UPDATE tickets SET submission='preparing',prepare_id=? WHERE id=?", (tx.request_id, tx.ticket))
        detail['prepare_id'] = tx.request_id
        if data['method'] == 'guest':
            detail['prefill'] = dict(key=op['key'], episode=op['inspector_since'], legs=proof['row']['fields'],
                                     index=t['ordinal'], until=deadline/1e6)
    elif tx.action == 'ready':
        checks = {x['ticket']: x for x in data['checks']}
        for t in ts:
            c = checks.get(t['id'])
            if not (c and t['submission'] == 'prepared' and c['account'] == t['account'] and
                    c['stake_minor'] == t['planned_minor'] and c['odds'] == t['planned_odds']):
                block('checks', reasons=[dict(field='checks', ticket=t['id'])])
        if len(data['checks']) != len(ts):
            block('checks')
        tx.db.execute("UPDATE tickets SET submission='awaiting_manual' WHERE op=?", (tx.op,))
        for t in ts:
            tx.touch('tickets', t['id'])
    else:
        remaining = proof['remaining']
        conflict(remaining and all(ts[i]['submission'] == 'awaiting_manual' for i in remaining))
        target = ts[remaining[0]]
        if tx.action == 'continuation':
            conflict(proof['accepted'])
            detail = _continue(tx, op, plan, proof, fixed, deadline, op['version']+1)
        else:
            conflict(tx.action == 'intent' and tx.ticket == target['id'])
            conflict(data['declared_minor'] == target['planned_minor'] and data['declared_odds'] == target['planned_odds'])
            if proof['accepted']:
                proposal = op['continuation']
                conflict(proposal and data.get('continuation_hash') == proposal['continuation_hash'])
                current = _continue(tx, op, plan, proof, fixed, proposal['until_us'], op['version'])
                conflict(current['continuation_hash'] == proposal['continuation_hash'])
                deadline = min(deadline, proposal['until_us'])
                proof['deadline_us'] = detail['until_us'] = deadline
            else:
                conflict('continuation_hash' not in data)
            tx.db.execute("""INSERT INTO attempts(id,ticket,intent_us,declared_minor,declared_odds,intent_until_us,proof_hash)
                VALUES(?,?,?,?,?,?,?)""", (new_id(), tx.ticket, tx.now, data['declared_minor'],
                                            data['declared_odds'], deadline, proof['digest']))
            tx.db.execute("UPDATE tickets SET submission='intent_recorded' WHERE id=?", (tx.ticket,))
            tx.db.execute("UPDATE holds SET kind='intent' WHERE ticket=?", (tx.ticket,))
    _expiry(tx, deadline)
    tx.event(tx.action, dict(data, **detail, proof=_audit(proof)), op=tx.op, ticket=tx.ticket)
    return detail


def guided(tx, data, proof):
    row = proof['row']
    if tx.action == 'select':
        tx.op = new_id()
        tx.db.execute("""INSERT INTO operations(id,origin,key,scanner_first_seen,inspector_since,fingerprint,state,
            version,created_us,snapshot) VALUES(?,'scanner',?,?,?,?,'selected',0,?,?)""", (tx.op, row['key'],
            row['first_seen'], row['inspector_since'], row['fingerprint'], tx.now, _json(row)))
        tx.event('select', _audit(proof), op=tx.op)
        return {}
    op = operation(tx.db, tx.op, tx.now)
    conflict(tx.action in op['allowed_actions'])
    conflict(op['fingerprint'] == proof['fingerprint'], 'opportunity_changed')
    if tx.action == 'quote':
        return _quote(tx, proof, *risk(tx.db, tx.now, tx.op, proof, data))
    plan = next((p for p in op['plans'] if p['rev'] == data.get('rev', op['approved_plan'])), None)
    conflict(plan and ('consent_hash' not in data or data['consent_hash'] == plan['consent_hash']))
    original = plan['rules']
    stakes = plan['allocation']['stakes_minor'][:]
    prices = [_odds(leg['price']) for leg in row['legs']]
    for i in proof['accepted']:
        t = op['tickets'][i]
        stakes[i], prices[i] = t['accepted_minor'], t['accepted_odds']
    selected, rules, stats = risk(tx.db, tx.now, tx.op, proof, dict(original, stakes_minor=stakes))
    proof = dict(proof, policy_warnings=rules.get('policy_warnings') or [])
    # Každý prospektívny krok (reserve/prepare/ready/intent/continuation) znovu presadí
    # skutočné plan stakes po prípadnej accepted náhrade — nikdy pri zázname acceptu.
    # risk() vyššie už bežal so stakes len ako explicitný zoznam; tu je to jediná
    # peňažná kontrola pre všetky kroky vrátane reserve (ktorý _step neprechádza).
    conflict(original['revisions'] == rules['revisions'], 'stale_version')
    if original['threshold_bp'] < Decimal(str(proof['minimum'])) * 100:
        block('threshold')
    fixed = verify_fixed(row, stakes, original['threshold_bp'], accounts=selected, history=stats,
                         order=plan['sequence'], budget_minor=rules['cap_minor'], prices=prices)
    if tx.action == 'reserve':
        return _reserve(tx, proof, plan)
    return _step(tx, op, plan, proof, fixed, data)


def failure(tx, data, exc):
    if exc.code in ('invalid_transition', 'invalid_request', 'stale_version'):
        return
    tx.event('denied', dict(action=tx.action, error=exc.code, **exc.extra), op=tx.op, ticket=tx.ticket)
    if tx.action == 'quote':
        tx.db.execute("UPDATE operations SET state='selected' WHERE id=? AND approved_plan IS NULL", (tx.op,))
    elif tx.op and tx.action in ('continuation', 'intent', 'prepare', 'ready'):
        op = operation(tx.db, tx.op, tx.now)
        waiting = [op['tickets'][i] for i in op['plans'][0]['sequence'] if op['tickets'][i]['submission'] != 'accepted']
        ticket = tx.ticket or waiting[0]['id']
        if tx.action == 'ready':
            for reason in exc.extra.get('reasons', []):
                if reason.get('field') == 'checks' and 'ticket' in reason:
                    ticket = reason['ticket']
                    break
        revoke(tx, tx.op, exc.code, ticket)
