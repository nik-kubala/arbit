"""Riadený čas, dva zdroje, skutočné SQLite transakcie, nijaké externé weby."""
import json
import os
import tempfile
from copy import copy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from . import tests_betproof as feed
from .bettracker import BOOKS, Coordinator
from .bettracker_test_server import _guard
from .redesign.bettracker_schema import migrate
from .redesign.bettracker_store import Ledger, BetError
from .redesign.tests_bettracker import _expect
from .tests_bettracker_v2 import configure, request


class Flow:
    def __init__(self, path, t0=None):
        self.clock = feed.MutableClock(t0)
        self.base = Path(path).resolve()
        self.db = self.base / 'v2.db'
        self.path = self.base / 'scanner.json'
        self.backups = self.base / 'copies'
        self.backups.mkdir(mode=0o700)
        migrate(None, self.db, now=self.clock.us())
        self.selection = feed.make_selection(self.clock)
        self.first = self.clock.t - 50
        self.arb = feed.FakeArb(self.clock, *feed.make_inspector_row(self.clock, self.selection))
        self.arb.revalidator = SimpleNamespace(min_profit_pct=1.)
        self.open()
        self.accounts = [configure(self.co.store, b.lower(), self.clock.us()) for b, *_ in feed.BOOKS]
        self.op = None
        self.refresh()

    def open(self):
        self.co = Coordinator(Ledger(self.db, now=self.clock.us, backup_dir=self.backups),
                              self.arb, self.path, _guard, self.clock)
        self.co.recover(self.clock.us(), startup=True)

    def refresh(self, seconds=0, **kw):
        self.clock.advance(seconds)
        feed.refresh(self.arb, self.path, self.clock, self.selection, self.first, **kw)

    def detail(self):
        return self.co.read('operations', {'id': self.op})['items'][0]

    def cmd(self, action, i=None, **data):
        view = self.co.read('overview', {})
        expected = dict(control=view['control'], accounts={a['id']: a['version'] for a in view['accounts']})
        if self.op:
            op = self.detail()
            expected['op'] = op['version']
            if action not in ('correct', 'resolve_review', 'stop', 'resume'):
                data['op'] = self.op
            if i is not None:
                t = op['tickets'][i]
                expected['ticket'] = t['version']
                if action not in ('correct', 'resolve_review'):
                    data['ticket'] = t['id']
        return request(action, data, **expected)

    def act(self, action, i=None, **data):
        return self.co.command(self.cmd(action, i, **data))['detail']

    def reserve(self):
        self.op = self.act('select', **self.selection)['op']
        self.act('quote', accounts=self.accounts, budget_minor=10000, order=[0, 1])
        plan = self.detail()['plans'][0]
        assert plan['allocation']['stakes_minor'] == [4760, 5236], plan
        self.consent = plan['consent_hash']
        self.act('reserve', rev=plan['rev'], consent_hash=self.consent)
        assert self.detail()['state'] == 'reserved'

    def prepare_all(self):
        self.reserve()
        checks = []
        for i, t in enumerate(self.detail()['tickets']):
            self.refresh(18)
            cmd = self.cmd('prepare', i, method='guest')
            result = self.co.command(cmd)['detail']
            assert result['prefill']['index'] == i
            allowed = self.detail()['allowed_actions']
            assert 'prepared' in allowed and 'prepare' not in allowed
            assert 'prefill' not in self.co.command(cmd)['detail']
            self.act('prepared', i, prepare_id=result['prepare_id'], observed_odds=t['planned_odds'], selection_checked=True)
            checks.append(dict(ticket=t['id'], account=t['account'], stake_minor=t['planned_minor'],
                               odds=t['planned_odds'], identity_checked=True))
        return checks

    def ready(self, *, intent=True):
        checks = self.prepare_all()
        self.refresh(18)
        self.act('ready', checks=checks, consent_hash=self.consent)
        if not intent:
            return
        self.refresh(18)
        self.act('intent', 0, declared_minor=4760, declared_odds='2.2', consent_hash=self.consent)

    def evidence(self, reference):
        return dict(type='account_history', reference=reference, at_us=self.clock.us())

    def accept(self, i, amount, price):
        return self.act('accept', i, accepted_minor=amount, accepted_odds=price, accepted_us=self.clock.us(),
                        submitted_us=self.clock.us(), external_id='A'+str(i), evidence=self.evidence('R'+str(i)))


def changed_public_odds(f):
    f.ready()
    pin = f.co.read('overview', {})['last_seq']
    f.accept(0, 4760, '2.2')
    old = f.co.read('tickets', {'op': f.op, 'as_of_seq': pin})['items']
    a, b = sorted(old, key=lambda x: x['ordinal'])
    assert a['submission'] == 'intent_recorded' and a['attempts'][0]['provider_state'] is None
    assert a['attempts'][0]['submitted_us'] is None and a['accepted_us'] is None
    assert b['submission'] == 'awaiting_manual' and b['hold_minor'] == 5236
    # P2: operations čítanie s as_of_seq pinom nesmie prezradiť novšiu operáciu ani novší stav/tiket
    old_op = f.co.read('operations', {'id': f.op, 'as_of_seq': pin})
    assert old_op['as_of_seq'] == pin and len(old_op['items']) == 1
    assert old_op['items'][0]['state'] == 'submitting', old_op['items'][0]
    assert old_op['items'][0]['tickets'][0]['submission'] == 'intent_recorded', old_op['items'][0]['tickets'][0]
    assert f.co.read('operations', {'as_of_seq': 1})['items'] == []
    op = f.detail()
    assert op['state'] == 'partially_submitted', op['reviews']
    assert (op['exposure']['worst_minor'], op['exposure']['best_minor']) == (-4760, 5712)
    alerts = f.co.read('overview', {})['alerts']
    assert {(a.get('ticket'), a.get('risk_minor')) for a in alerts} >= {
        (op['tickets'][0]['id'], 4760), (op['tickets'][1]['id'], 5236)}
    f.refresh(12, prices={0: 2.14})
    result = f.act('continuation')
    assert result['scenarios']['worst_minor'] == 476
    assert f.detail()['tickets'][1]['submission'] == 'awaiting_manual'
    f.refresh(6, prices={0: 2.16})
    cmd = f.cmd('intent', 1, consent_hash=f.consent, declared_minor=5236, declared_odds='2',
                continuation_hash=result['continuation_hash'])
    f.co.command(cmd)
    assert f.co.command(cmd)['duplicate']
    f.co.close()
    f.open()
    op = f.detail()
    assert op['state'] == 'submission_unknown'
    assert op['tickets'][0]['accepted_odds'] == '2.2'
    assert op['tickets'][1]['hold_minor'] == 5236
    f.path.unlink()
    f.act('reject', 1, reason='neprijaté', effective_us=f.clock.us(), evidence=f.evidence('refused'))
    assert f.detail()['exposure']['worst_minor'] == -4760
    assert sum(a['cash'] for a in f.co.read('overview', {})['accounts']) == 15240


def blocked_continuation(f, cause):
    f.ready()
    f.accept(0, 4760, '2.2')
    f.refresh(12)
    if cause == 'truncated':
        state = json.loads(f.path.read_bytes())
        first = state['surebets'][0]
        state['surebets'].extend(dict(first, key=f'other-{i}') for i in range(199))
        state['surebets_count'] = 201
        f.path.write_text(json.dumps(state))
    elif cause == 'stale':
        f.refresh(scanner_kw={'updated_age': 31})
    elif cause == 'accepted_proof_missing':
        f.arb.proof['legs'].pop(0)
    elif cause == 'remaining_price':
        f.refresh(prices={0: 2.14, 1: 2.01})
    elif cause == 'neighbour':
        f.arb.proof['legs'][1]['selection_id'] = 'another'
    elif cause == 'broker':
        f.co.guard = lambda: (503, {})
    else:
        raise AssertionError(cause)
    try:
        f.act('continuation')
    except BetError as exc:
        assert exc.status in (409, 422, 503), (cause, exc)
    else:
        raise AssertionError(f'Povolené pokračovanie: {cause}')
    op = f.detail()
    assert 'intent' not in op['allowed_actions'] and not op.get('continuation')
    assert op['tickets'][0]['open_minor'] == 4760
    assert op['tickets'][0]['accepted_odds'] == '2.2'
    f.act('not_submitted', 1, reason='nekliknuté', effective_us=f.clock.us(), evidence=f.evidence('R1'))
    assert f.detail()['tickets'][1]['hold_minor'] == 0


def external_overlap(f):
    # Keep the acceptance strictly after the opening statement so quote tests native overlap.
    f.refresh(1)
    a = f.accounts[0]
    fields = f.selection['legs'][0]
    native = dict(zip(('bookmaker', 'source', 'fixture', 'market_id', 'selection_id', 'outcome'), fields))
    fact = dict(external_id='E1', accepted_minor=100, accepted_odds='2.2',
                accepted_us=f.clock.us(), evidence=f.evidence('R1'))
    detail = f.act('record_external', account=a, submission='accepted', details=fact,
                   snapshot=dict(sport='soccer', home='X', away='Y', event_id='other', canonical_market='other'),
                   native=dict(native, description='Ručný prepis'))
    f.op = f.act('select', **f.selection)['op']
    try:
        f.act('quote', accounts=f.accounts, budget_minor=10000)
    except BetError as exc:
        assert exc.extra['reasons'][0]['field'] == 'native_overlap', exc.extra
    else:
        raise AssertionError('Ten istý výber sa dostal do ďalšieho plánu.')
    f.op = detail['op']
    f.act('correct', 0, target_seq=detail['seq'], reason='preklep', evidence=f.evidence('R2'),
          replacement=dict(fact, accepted_minor=150))
    assert f.detail()['tickets'][0]['open_minor'] == 150


def correction_below_pending(f):
    f.ready()
    accepted = f.accept(0, 4760, '2.2')
    f.act('decision', 0, result='won', decided_us=f.clock.us(), cost_minor=4760, evidence=f.evidence('w'))
    try:
        f.act('correct', 0, target_seq=accepted['seq'], reason='nižší vklad', evidence=f.evidence('cmp'),
              replacement=dict(external_id='A0', accepted_minor=100, accepted_odds='2.2', accepted_us=f.clock.us()))
    except BetError as exc:
        assert exc.status in (409, 422)
    ticket = f.detail()['tickets'][0]
    assert ticket['accepted_minor'] == ticket['pending_cost_minor'] == 4760
    assert ticket['open_minor'] == 0


def stop_before_prepare(f):
    f.reserve()
    f.act('stop', reason='kontrola')
    f.clock.advance(90)
    f.co.recover(f.clock.us(), startup=True)
    op = f.detail()
    assert [t['hold_minor'] for t in op['tickets']] == [4760, 5236]
    assert op['revoked'] and 'prepare' not in op['allowed_actions']
    for i in range(2):
        f.act('not_submitted', i, reason='neodoslané', effective_us=f.clock.us(), evidence=f.evidence('check'))
    assert f.detail()['state'] == 'abandoned'


def stop_visible(f):
    f.ready(intent=False)
    f.act('stop', reason='kontrola')
    op = f.detail()
    assert {r['ticket'] for r in op['reviews']} == {t['id'] for t in op['tickets']}
    f.co.recover(f.clock.us(), startup=True)
    assert f.detail()['version'] == op['version']
    try:
        f.act('resume', reason='bez dokladu')
    except BetError as exc:
        assert exc.status == 409
    else:
        raise AssertionError('Nevyriešená obnova dovolila pokračovať.')
    for i, t in enumerate(op['tickets']):
        f.act('not_submitted', i, reason='okno zatvorené', effective_us=f.clock.us(), evidence=f.evidence('no'))
        f.act('resolve_review', i, review=t['reviews'][0]['id'], reason='porovnané', evidence=f.evidence('ok'))
    assert f.act('resume', reason='skontrolované')['stopped'] is False


def missing_backup(f):
    from .redesign.bettracker_backup import create_verified_backup
    f.backups.rename(f.base / 'offline')
    f.clock.advance(86400)
    f.co.recover(f.clock.us(), startup=False)
    assert not f.co.read('overview', {})['backup_verified']
    (f.base / 'offline').rename(f.backups)
    previous = set(f.backups.iterdir())
    f.clock.advance(61)
    f.co.recover(f.clock.us(), startup=False)
    assert f.co.read('overview', {})['backup_verified']
    for suffix in ('.sha256', '.sqlite3'):
        current = set(f.backups.iterdir())
        path, = (p for p in current - previous if p.suffix == suffix)
        previous = current
        blob = path.read_bytes()
        path.write_bytes(bytes([blob[0] ^ 1]) + blob[1:])
        assert not f.co.read('overview', {})['backup_verified']
        f.clock.advance(61)
        f.co.recover(f.clock.us(), startup=False)
        # A damaged daily proof cannot trigger a replacement every minute.
        assert not f.co.read('overview', {})['backup_verified']
        assert set(f.backups.iterdir()) == current
        f.clock.advance(3600)
        create_verified_backup(f.db, f.backups, now_us=f.clock.us())
        f.co.recover(f.clock.us(), startup=False)
        assert f.co.read('overview', {})['backup_verified']


def exact_attachment(f):
    fields = f.selection['legs'][0]
    native = dict(zip(('bookmaker','source','fixture','market_id','selection_id','outcome'), fields), description='A')
    data = dict(account=f.accounts[0], snapshot=dict(sport='soccer', home='X', away='Y', canonical_market='other'),
                submission='accepted', details=dict(external_id='E1', accepted_minor=100, accepted_odds='2.2',
                accepted_us=f.clock.us(), evidence=f.evidence('R1')))
    _expect(lambda: f.act('record_external', native=dict(native, bookmaker='Stake'), **data), 'invalid_request')
    f.reserve()
    for key in ('source', 'fixture'):
        partial = {k: v for k, v in native.items() if k != key}
        _expect(lambda: f.act('record_external', 0, native=partial, **data), 'external_conflict')
    assert f.detail()['tickets'][0]['hold_minor'] == 4760


def zero_cap_bankroll(f):
    extra = configure(f.co.store, 'fortuna', f.clock.us())
    a = next(a for a in f.co.read('overview', {})['accounts'] if a['id'] == extra)
    f.act('policy', account=extra, rules=dict(a['rules'], stake_max=0))
    f.reserve()
    assert f.detail()['plans'][0]['rules']['bankroll_minor'] == 30000


def wrong_ready(f):
    checks = f.prepare_all()
    bad = [checks[0], checks[0]]
    cmd = f.cmd('ready', checks=bad, consent_hash=f.consent)
    for _ in range(2):
        _expect(lambda: f.co.command(cmd), 'not_actionable')
    op = f.detail()
    assert len(op['reviews']) == 1 and op['reviews'][0]['ticket'] == checks[1]['ticket']
    assert op['revoked'] and not {'intent', 'ready'}.intersection(op['allowed_actions'])
    assert [t['hold_minor'] for t in op['tickets']] == [4760, 5236]
    assert all(t['submission'] == 'prepared' for t in op['tickets'])


def late_preparation(f):
    f.reserve()
    grant = f.act('prepare', 0, method='guest')
    f.refresh(31)
    step = f.act('prepared', 0, prepare_id=grant['prepare_id'], observed_odds='2.2', selection_checked=True)
    assert step['prepared'] is False
    op = f.detail()
    assert op['tickets'][0]['submission'] == 'prepare_failed'
    assert op['revoked'] and 'ready' not in op['allowed_actions'] and 'prepare' not in op['allowed_actions']


def midnight_continuation_policy(tmp_path):
    """P1: 2-leg mid-arb continuation cez bratislavskú polnoc s aktívnou policy nesmie revokovať nohu 1."""
    import os
    from datetime import datetime
    from unittest.mock import patch
    from zoneinfo import ZoneInfo

    tz = ZoneInfo('Europe/Bratislava')
    t_start = int(datetime(2026, 12, 14, 23, 58, 40, tzinfo=tz).timestamp())
    policy_path = Path(tmp_path) / 'stake.json'
    policy_path.write_text(json.dumps({
        'total_stake': 200,
        'execution': {
            'leg_limit': 100, 'daily_limit': 2, 'daily_cap': 100,
            'start': '23:00', 'end': '01:00', 'spacing': 0, 'two_only': True,
        },
    }))

    with patch.dict(os.environ, {'SUREBET_OWNER_STAKE_FILE': str(policy_path)}):
        f = Flow(tmp_path, t0=t_start)
        try:
            # Extra účet pre externý tiket po polnoci
            extra_acc = configure(f.co.store, 'fortuna', f.clock.us())
            # Noha 0 prijatá pred polnocou (~23:59:52)
            f.ready()
            f.accept(0, 4760, '2.2')
            # Posun cez polnoc na 2026-12-15 00:00:02 (v rámci deadline_us!) a externý tiket za 4700
            # (zostáva 1 slot v daily_limit=2 a 5300 v daily_cap=100; noha 1 = 5236!)
            t_day2 = int(datetime(2026, 12, 15, 0, 0, 2, tzinfo=tz).timestamp())
            f.clock.t = float(t_day2)
            f.refresh(0)
            ov = f.co.read('overview', {})
            ext_acc = next(a for a in ov['accounts'] if a['id'] == extra_acc)
            f.co.command(request('record_external', dict(
                account=extra_acc,
                snapshot=dict(sport='soccer', home='X', away='Y', event_id='ext-midnight', canonical_market='other'),
                native=dict(bookmaker='fortuna', source='prematch', fixture='fx-ext-mid',
                            market_id='m-ext', selection_id='s-ext', outcome='home', description='Externý tiket'),
                submission='accepted',
                details=dict(external_id='EXT-DAY2', accepted_minor=4700, accepted_odds='2',
                             accepted_us=f.clock.us(), evidence=f.evidence('R-EXT2')),
            ), control=ov['control'], accounts={extra_acc: ext_acc['version']}))
            f.refresh(2)
            cont = f.act('continuation')
            assert cont['continuation_hash']
            f.act('intent', 1, consent_hash=f.consent, declared_minor=5236, declared_odds='2',
                  continuation_hash=cont['continuation_hash'])
            f.accept(1, 5236, '2')
            op = f.detail()
            assert op['state'] == 'all_accepted', op
            assert op['revoked'] is False
        finally:
            f.co.close()


def quote_daily_cap_exhaustion_without_stakes(tmp_path):
    """P2: quote bez stakes_minor pri vyčerpanom daily_cap musí vrátiť policy_daily_cap, nie allocation."""
    import os
    from datetime import datetime
    from unittest.mock import patch
    from zoneinfo import ZoneInfo

    tz = ZoneInfo('Europe/Bratislava')
    t0 = int(datetime(2026, 12, 15, 10, 0, 0, tzinfo=tz).timestamp())
    policy_path = Path(tmp_path) / 'stake.json'
    policy_path.write_text(json.dumps({
        'total_stake': 200,
        'execution': {
            'leg_limit': 100, 'daily_limit': 10, 'daily_cap': 100,
            'start': '00:00', 'end': '23:59', 'spacing': 0, 'two_only': True,
        },
    }))

    with patch.dict(os.environ, {'SUREBET_OWNER_STAKE_FILE': str(policy_path)}):
        f = Flow(tmp_path, t0=t0)
        try:
            extra_acc = configure(f.co.store, 'fortuna', f.clock.us())
            # 1) Úplne vyčerpaný daily_cap (100 EUR = 10000 centov, _rem == 0)
            ov = f.co.read('overview', {})
            ext_acc = next(a for a in ov['accounts'] if a['id'] == extra_acc)
            f.co.command(request('record_external', dict(
                account=extra_acc,
                snapshot=dict(sport='soccer', home='X', away='Y', event_id='ext-cap-1', canonical_market='other'),
                native=dict(bookmaker='fortuna', source='prematch', fixture='fx-cap-1',
                            market_id='m-cap', selection_id='s-cap', outcome='home', description='Cap 1'),
                submission='accepted',
                details=dict(external_id='EXT-CAP-1', accepted_minor=10000, accepted_odds='2',
                             accepted_us=f.clock.us(), evidence=f.evidence('R-CAP1')),
            ), control=ov['control'], accounts={extra_acc: ext_acc['version']}))
            f.refresh(1)
            f.op = f.act('select', **f.selection)['op']
            try:
                f.act('quote', accounts=f.accounts, budget_minor=10000)
                raise AssertionError('quote bez stakes_minor mal zlyhať na policy_daily_cap')
            except BetError as exc:
                fields = [r.get('field') for r in exc.extra.get('reasons', [])]
                assert fields == ['policy_daily_cap'], exc.extra
        finally:
            f.co.close()

    # 2) Zostatok pod sum(stake_min) (_rem = 50 < 200) -> tiež policy_daily_cap
    sub2 = Path(tmp_path) / 'case2'
    sub2.mkdir(mode=0o700)
    with patch.dict(os.environ, {'SUREBET_OWNER_STAKE_FILE': str(policy_path)}):
        f2 = Flow(sub2, t0=t0)
        try:
            extra_acc = configure(f2.co.store, 'fortuna', f2.clock.us())
            ov = f2.co.read('overview', {})
            ext_acc = next(a for a in ov['accounts'] if a['id'] == extra_acc)
            f2.co.command(request('record_external', dict(
                account=extra_acc,
                snapshot=dict(sport='soccer', home='X', away='Y', event_id='ext-cap-2', canonical_market='other'),
                native=dict(bookmaker='fortuna', source='prematch', fixture='fx-cap-2',
                            market_id='m-cap2', selection_id='s-cap2', outcome='home', description='Cap 2'),
                submission='accepted',
                details=dict(external_id='EXT-CAP-2', accepted_minor=9950, accepted_odds='2',
                             accepted_us=f2.clock.us(), evidence=f2.evidence('R-CAP2')),
            ), control=ov['control'], accounts={extra_acc: ext_acc['version']}))
            f2.refresh(1)
            f2.op = f2.act('select', **f2.selection)['op']
            try:
                f2.act('quote', accounts=f2.accounts, budget_minor=10000)
                raise AssertionError('quote s _rem < sum(stake_min) mal zlyhať na policy_daily_cap')
            except BetError as exc:
                fields = [r.get('field') for r in exc.extra.get('reasons', [])]
                assert fields == ['policy_daily_cap'], exc.extra
        finally:
            f2.co.close()

    # 3) Zostatok 200 (>= sum(stake_min)=200), ale step=500 -> nemožný krok kvôli daily_cap -> policy_daily_cap
    sub3 = Path(tmp_path) / 'case3'
    sub3.mkdir(mode=0o700)
    with patch.dict(os.environ, {'SUREBET_OWNER_STAKE_FILE': str(policy_path)}):
        f3 = Flow(sub3, t0=t0)
        try:
            for aid in f3.accounts:
                ov = f3.co.read('overview', {})
                acc_row = next(a for a in ov['accounts'] if a['id'] == aid)
                f3.act('policy', account=aid, rules=dict(acc_row['rules'], step=500, stake_min=500))
            extra_acc = configure(f3.co.store, 'fortuna', f3.clock.us())
            ov = f3.co.read('overview', {})
            ext_acc = next(a for a in ov['accounts'] if a['id'] == extra_acc)
            f3.co.command(request('record_external', dict(
                account=extra_acc,
                snapshot=dict(sport='soccer', home='X', away='Y', event_id='ext-cap-3', canonical_market='other'),
                native=dict(bookmaker='fortuna', source='prematch', fixture='fx-cap-3',
                            market_id='m-cap3', selection_id='s-cap3', outcome='home', description='Cap 3'),
                submission='accepted',
                details=dict(external_id='EXT-CAP-3', accepted_minor=9800, accepted_odds='2',
                             accepted_us=f3.clock.us(), evidence=f3.evidence('R-CAP3')),
            ), control=ov['control'], accounts={extra_acc: ext_acc['version']}))
            f3.refresh(1)
            f3.op = f3.act('select', **f3.selection)['op']
            try:
                f3.act('quote', accounts=f3.accounts, budget_minor=10000)
                raise AssertionError('quote s _rem < aligned_min mal zlyhať na policy_daily_cap')
            except BetError as exc:
                fields = [r.get('field') for r in exc.extra.get('reasons', [])]
                assert fields == ['policy_daily_cap'], exc.extra
        finally:
            f3.co.close()


def rollback_after_accept(tmp, limit, cap, spacing, expected):
    """Two scanner plans on disjoint accounts. One hold becomes a receipt during the other's proof."""
    path = Path(tmp) / 'stake.json'
    path.write_text(json.dumps(dict(total_stake=200, execution=dict(
        leg_limit=100, daily_limit=limit, daily_cap=cap, spacing=spacing,
        start='00:00', end='23:59', two_only=True))))
    with patch.dict(os.environ, SUREBET_OWNER_STAKE_FILE=str(path)):
        f = Flow(tmp, t0=1797332400)
        try:
            # Quote before the first reservation, then switch the synthetic feed back.
            other = copy(f)
            other.first += 1
            other.selection = feed.make_selection(f.clock)
            other.accounts = []
            for leg, book in zip(other.selection['legs'], ('fortuna', 'nike')):
                leg[0] = BOOKS[book]
                other.accounts.append(configure(f.co.store, book, f.clock.us()))
            other.refresh()
            other.op = other.act('select', **other.selection)['op']
            other.act('quote', accounts=other.accounts, budget_minor=10000,
                      stakes_minor=[4760, 5236], order=[0, 1])
            plan = other.detail()['plans'][0]
            cmd = other.cmd('reserve', rev=plan['rev'], consent_hash=plan['consent_hash'])

            f.refresh()
            f.reserve()
            checks = []
            for i, t in enumerate(f.detail()['tickets']):
                prepared = f.act('prepare', i, method='manual')
                f.act('prepared', i, prepare_id=prepared['prepare_id'],
                      observed_odds=t['planned_odds'], selection_checked=True)
                checks.append(dict(ticket=t['id'], account=t['account'], stake_minor=t['planned_minor'],
                                   odds=t['planned_odds'], identity_checked=True))
            f.act('ready', checks=checks, consent_hash=f.consent)
            f.act('intent', 0, declared_minor=4760, declared_odds='2.2', consent_hash=f.consent)
            other.refresh()
            prove = f.arb.revalidate_opportunity

            def accept_during_proof(key, force):
                proof = prove(key, force=force)
                effective = f.clock.us()
                f.clock.advance(1)
                recorded = f.clock.us()
                f.act('accept', 0, accepted_minor=4760, accepted_odds='2.2', accepted_us=effective,
                      submitted_us=effective, external_id='A', evidence=f.evidence('R'))
                assert [t['hold_minor'] for t in f.detail()['tickets']] == [0, 5236]
                f.clock.advance(-0.000001)
                assert effective <= f.clock.us() == recorded - 1
                # The daily report legitimately still shows its earlier snapshot.
                daily = f.co.read('daily', {})
                assert daily['as_of_seq'] < daily['last_seq'] and daily['placed_vs_limit']['count'] == 0
                return proof

            f.arb.revalidate_opportunity = accept_during_proof
            if expected:
                err = _expect(lambda: f.co.command(cmd), 'infeasible')
                assert {r['field'] for r in err.extra['reasons']} == expected
                assert not other.detail()['tickets']
                retry = _expect(lambda: f.co.command(cmd), 'infeasible')
                assert retry.extra == err.extra
            else:
                f.co.command(cmd)
                assert other.detail()['state'] == 'reserved'
                retry = f.co.command(cmd)
                assert retry['duplicate']
        finally:
            f.co.close()


def run():
    cases = ['truncated', 'stale', 'accepted_proof_missing', 'remaining_price', 'neighbour', 'broker']
    for test in (exact_attachment, external_overlap, changed_public_odds, correction_below_pending,
                 stop_before_prepare, stop_visible, missing_backup, late_preparation, wrong_ready, zero_cap_bankroll, *cases):
        with tempfile.TemporaryDirectory() as tmp:
            f = Flow(tmp)
            try:
                if isinstance(test, str):
                    blocked_continuation(f, test)
                else:
                    test(f)
            finally:
                f.co.close()
    with tempfile.TemporaryDirectory() as tmp:
        midnight_continuation_policy(tmp)
    with tempfile.TemporaryDirectory() as tmp:
        quote_daily_cap_exhaustion_without_stakes(tmp)
    for args in ((3, 200, 0, {'policy_daily_limit'}), (4, 199, 0, {'policy_daily_cap'}),
                 (3, 199, 0, {'policy_daily_limit', 'policy_daily_cap'}),
                 (4, 200, 1, {'policy_spacing'}), (4, 200, 0, set())):
        with tempfile.TemporaryDirectory() as tmp:
            rollback_after_accept(tmp, *args)


if __name__ == '__main__':
    run()
