"""Offline overenie ručnej knihy cez verejné rozhrania a účtovné položky."""
import os
import sqlite3
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .redesign.bettracker_store import BetStore
from .redesign.tests_bettracker import _payload, _resolve, _ROWS


def pending_migration():
    with tempfile.TemporaryDirectory() as tmp:
        source, target = Path(tmp) / 'v1.db', Path(tmp) / 'v2.db'
        store = BetStore(str(source), now=lambda: 1700000000., resolve=_resolve)
        for book in ('fortuna', 'tipsport'):
            store.set_available(book, 100.)
        try:
            store.add_bet(_payload(key='pending-v2', stakes=(30., 31.5)))
        finally:
            _ROWS.pop(('pending-v2', 123.), None)
        from .redesign.bettracker_schema import migrate
        report = migrate(source, target, now=1700000000000000)
        assert migrate(source, target, now=1700000001000000) == report
        db = sqlite3.connect(target.as_uri() + '?mode=ro', uri=True)
        try:
            rows = db.execute('''SELECT book, sum(cash-held), sum(turnover) FROM accounts
                JOIN entries ON account=accounts.id WHERE book IN ('fortuna','tipsport')
                GROUP BY book ORDER BY book''').fetchall()
            assert rows == [('fortuna', 7000, 0), ('tipsport', 6850, 0)], rows
        finally:
            db.close()


def request(action, data, control=0, **versions):
    return dict(request_id=str(uuid.uuid4()), action=action, data=data, confirmed=True,
                expected=dict(control=control, **versions))


def writer():
    from .redesign.bettracker_store import Ledger
    from .redesign.bettracker_schema import migrate
    from .redesign.tests_bettracker import _expect
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / 'book.db'
        migrate(None, path, now=1700000000000000)
        store = Ledger(path)
        try:
            _expect(lambda: Ledger(path), 'unavailable')
            cmd = request('account', dict(book='fortuna', alias='A', currency='EUR', scale=2))
            for bad in (dict(cmd, mode='AUTO'), dict(cmd, confirmed=1),
                        dict(cmd, data=dict(cmd['data'], scale=True))):
                _expect(lambda: store.apply('owner', bad), 'invalid_request')
            _expect(lambda: store.apply('system', cmd), 'forbidden')
            with ThreadPoolExecutor(2) as pool:
                results = list(pool.map(lambda _: store.apply('owner', cmd), range(2)))
            assert sorted(r['duplicate'] for r in results) == [False, True]
            assert len({r['detail']['account'] for r in results}) == 1
            _expect(lambda: store.apply('owner', dict(cmd, data=dict(cmd['data'], alias='B'))),
                    'idempotency_conflict')
            stop = store.apply('owner', request('stop', {'reason': 'kontrola'}))
            assert stop['versions']['control'] == 1
            _expect(lambda: store.apply('owner', request('resume', {'reason': 'starý pokyn'})),
                    'stale_version')
        finally:
            store.close()
        store = Ledger(path)
        try:
            assert store.read('overview')['stopped']
            assert store.apply('owner', cmd)['duplicate']
            assert len(store.read('overview')['accounts']) == 1
        finally:
            store.close()


def configure(store, book, now_us):
    from .redesign.tests_bettracker_accounts import rules
    acc = store.apply('owner', request('account', dict(book=book, alias='A', currency='EUR', scale=2)))['detail']['account']
    evidence = dict(type='account_statement', reference='opening', at_us=now_us)
    for action, data in (
        ('policy', dict(rules=rules(op_bankroll_bp=10000, step=1, preferred_step=100))),
        ('cash', dict(kind='opening', amount_minor=10000, effective_us=now_us, evidence=evidence)),
        ('reconcile', dict(statement_minor=10000, observed_us=now_us, evidence=evidence, reason='výpis')),
        ('account_status', dict(status='active', reason='kontrola', evidence=evidence)),
    ):
        version = next(a['version'] for a in store.read('overview')['accounts'] if a['id'] == acc)
        store.apply('owner', request(action, dict(data, account=acc), accounts={acc: version}))
    return acc


if __name__ == '__main__':
    import sys
    if sys.argv[1:2] == ['--serve']:
        from .bettracker_test_server import serve
        serve(Path(sys.argv[2]))
        sys.exit()
    # Zapisovač odmieta symlinky v ceste, predvolený TMPDIR na macOS však leží pod /var -> /private/var.
    os.environ['TMPDIR'] = tempfile.tempdir = str(Path(tempfile.gettempdir()).resolve())
    pending_migration()
    writer()
    # Každá sada má vlastný __main__ a môže mať vlastnú slučku alebo potomkov.
    import subprocess
    for module in (
        'redesign.tests_bettracker_schema', 'redesign.tests_bettracker_accounts',
        'redesign.tests_bettracker_receipts', 'redesign.tests_bettracker_reports',
        'tests_bettracker_history', 'tests_bettracker_crash', 'tests_bettracker_flow',
        'tests_bettracker_three', 'tests_bettracker_http', 'tests_bettracker_race',
        'tests_allocation', 'tests_betproof',
    ):
        subprocess.run([sys.executable, '-B', '-m', f'{__package__}.{module}'], check=True)
