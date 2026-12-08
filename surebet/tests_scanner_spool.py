"""Spool fronty histórie Scanneru: karanténa otrávených dávok, poradie starých/nových
dávok nad limit 8, reštarty procesov a usporiadané zatvorenie pri súbežných zápisoch."""
import atexit
import json
import logging
import os
import sqlite3
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS


def _row(key, since=1.):
    return dict(key=key, market='h2h', state='active', first_seen=since, active_since=since,
                last_seen=since + 1., profit=5., event={'home': 'A', 'away': 'B'})


def _batch(key, run='old', since=1.):
    return ('scanner', run, _row(key, since), {})


def _sb(key='k', profit=5.):
    from .models import Event
    ev = Event('f:1', 'soccer', 'L', 'A', 'B', datetime.now(timezone.utc))

    def leg(book, fixture, outcome):
        q = NS(trace=f'prematch|m|{outcome}', ref=fixture, expires=300)
        return NS(bookmaker=book, outcome=outcome, quote=q, stake=50., price=2.1, updated=100.)

    return NS(key=key, profit_pct=profit, total_stake=100., event=ev, market='h2h',
              legs=[leg('F', '1', 'home'), leg('N', '2', 'away')], identity_verified=False,
              klass='provisional', settlement='unverified')


@contextmanager
def _captured_logs():
    records = []

    class _Handler(logging.Handler):
        def emit(self, record):
            records.append(record)

    logger = logging.getLogger('surebet.scanner_arb_history')
    handler = _Handler()
    logger.addHandler(handler)
    try:
        yield records
    finally:
        logger.removeHandler(handler)


def _seed(sink, batch, payload):
    sink._queue().execute("INSERT INTO pending(batch,payload) VALUES (?,?)", (batch, payload))


def _pending_batches(sink):
    return sink._queue().execute("SELECT batch,payload FROM pending ORDER BY rowid").fetchall()


def _quarantine_rows(sink):
    return sink._queue().execute(
        "SELECT batch,payload,reason FROM quarantine ORDER BY quarantined_at,batch").fetchall()


def _episodes(db):
    with sqlite3.connect(db) as con:
        return con.execute("SELECT key,state,producer FROM episodes ORDER BY key").fetchall()


def test_poison_quarantined_and_replay_continues():
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'new')
        poisons = {
            'bad-json': 'not-json{{',
            'bad-list': '[]',
            'bad-obj': '{}',
            'bad-short': '[["scanner","new"]]',
            'bad-nokey': json.dumps([['scanner', 'new', {'profit': 1}, {}]]),
            'bad-scalar': '"hello"',
        }
        for batch, payload in poisons.items():
            _seed(sink, batch, payload)
        _seed(sink, 'good-old', json.dumps([_batch('good', run='old')]))
        with _captured_logs() as records:
            sink.write([_batch('cur', run='new', since=10.)])
        assert _pending_batches(sink) == [], _pending_batches(sink)
        quarantined = _quarantine_rows(sink)
        assert {b: p for b, p, _ in quarantined} == poisons, quarantined
        assert all(reason for _, _, reason in quarantined), quarantined
        critical = [r.getMessage() for r in records
                    if r.levelno == logging.CRITICAL and 'HISTÓRIA NEZAPÍSANÁ' in r.getMessage()]
        assert len(critical) == len(poisons), [r.getMessage() for r in records]
        # Dobrá dávka za otrávenými sa prehrala v poradí pred novou dávkou.
        assert _episodes(db) == [('cur', 'active', 'scanner'), ('good', 'interrupted', 'scanner')], _episodes(db)
        sink.close()


def test_transient_sqlite_failure_not_quarantined():
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'r')
        sink.write([])
        poison = '[{"scanner": broken]'
        _seed(sink, 'poison', poison)
        _seed(sink, 'held', json.dumps([_batch('held', run='r')]))
        con = sink.db._con
        con.execute('PRAGMA query_only=ON')
        sink.write([])  # otrávená dávka ide do karantény, platná pri zamknutej DB zostáva vo fronte
        assert [b for b, _ in _pending_batches(sink)] == ['held']
        assert [(b, p) for b, p, _ in _quarantine_rows(sink)] == [('poison', poison)]
        con.execute('PRAGMA query_only=OFF')
        sink.write([])
        assert _pending_batches(sink) == []
        assert [(b, p) for b, p, _ in _quarantine_rows(sink)] == [('poison', poison)]
        assert _episodes(db) == [('held', 'active', 'scanner')], _episodes(db)
        sink.write([])  # opakovaný zápis nič nedvojí
        assert _episodes(db) == [('held', 'active', 'scanner')]
        sink.close()


def test_quarantine_move_is_transactional():
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'r')
        poison = 'definitely not json'
        _seed(sink, 'poison', poison)
        sink._queue().set_authorizer(lambda op, *_: sqlite3.SQLITE_DENY
                                     if op == sqlite3.SQLITE_DELETE else sqlite3.SQLITE_OK)
        sink.write([_batch('cur', run='r')])  # DELETE v karanténe zlyhá: nič sa nesmie presunúť ani stratiť
        assert [b for b, _ in _pending_batches(sink)] == ['poison', _pending_batches(sink)[1][0]]
        assert len(_pending_batches(sink)) == 2
        assert _quarantine_rows(sink) == []
        sink._queue().set_authorizer(None)
        sink.write([])
        assert _pending_batches(sink) == []
        assert [(b, p) for b, p, _ in _quarantine_rows(sink)] == [('poison', poison)]
        assert _episodes(db) == [('cur', 'active', 'scanner')], _episodes(db)
        sink.close()


def test_dual_failure_logs_critical_without_raising():
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db = Path(d) / 'archive.db'
        spool_dir = Path(d) / 'spool-as-dir'
        spool_dir.mkdir()
        sink = HistorySink(db, spool_dir, 'r')
        with _captured_logs() as records:
            sink.write([_batch('lost', run='r')])  # DB aj spool nedostupné: len CRITICAL, žiadny raise
            sink.write([_batch('lost2', run='r')])
        critical = [r.getMessage() for r in records
                    if r.levelno == logging.CRITICAL and 'HISTÓRIA NEZAPÍSANÁ' in r.getMessage()]
        assert critical, [r.getMessage() for r in records]
        sink.close()


def test_close_waits_for_inflight_write():
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'r')
        sink.write([])
        entered, release = threading.Event(), threading.Event()
        original = sink.db.write

        def blocking(rows, batch_id=None):
            entered.set()
            release.wait(10)
            return original(rows, batch_id=batch_id)

        sink.db.write = blocking
        writer = threading.Thread(target=lambda: sink.write([_batch('inflight', run='r')]))
        writer.start()
        assert entered.wait(5), 'zápis sa nespustil'
        closer = threading.Thread(target=sink.close)
        closer.start()
        time.sleep(0.3)
        assert closer.is_alive(), 'close() prebehol počas aktívneho zápisu'
        release.set()
        writer.join(10)
        closer.join(10)
        assert not writer.is_alive() and not closer.is_alive()
        assert sink.db is None and sink.queue is None and getattr(sink, '_closed', False)
        assert _episodes(db) == [('inflight', 'active', 'scanner')], _episodes(db)
        sink.write([_batch('after-close', run='r')])  # po zatvorení: tichý drop bez raise, bez zápisu
        sink.close()  # idempotentné
        assert _episodes(db) == [('inflight', 'active', 'scanner')]


def _module_instance(d):
    """Dočasné prepnutie modulovej inštancie na tmp adresár; vráti obnovovaciu funkciu."""
    import surebet.scanner_arb_history as sage
    old_env, old_cwd, old_instance = os.environ.get('SUREBET_ARB_HISTORY_DB'), os.getcwd(), sage._instance
    os.environ['SUREBET_ARB_HISTORY_DB'] = str(Path(d) / 'archive.db')
    os.chdir(d)
    sage._instance = None
    inst = sage._recorder()
    assert inst is not None

    def restore():
        cb = getattr(sage, '_close_instance', None)
        if cb is not None:
            atexit.unregister(cb)
        sage._instance = old_instance
        if old_env is None:
            os.environ.pop('SUREBET_ARB_HISTORY_DB', None)
        else:
            os.environ['SUREBET_ARB_HISTORY_DB'] = old_env
        os.chdir(old_cwd)

    return sage, inst, restore


def test_atexit_close_waits_for_producer():
    with tempfile.TemporaryDirectory() as d:
        sage, inst, restore = _module_instance(d)
        try:
            sink = inst.history
            sink.write([])
            entered, release = threading.Event(), threading.Event()
            order = []
            original = sink.db.write

            def blocking(rows, batch_id=None):
                entered.set()
                release.wait(10)
                result = original(rows, batch_id=batch_id)
                order.append('write-done')
                return result

            sink.db.write = blocking

            def produce():
                inst.detected(False, [], [_sb()], 100.)
                order.append('producer-done')

            writer = threading.Thread(target=produce)
            writer.start()
            assert entered.wait(5), 'zápis sa nespustil'
            close_instance = getattr(sage, '_close_instance', None)
            assert close_instance is not None, 'atexit callback cez _instance.lock chýba'

            def close():
                close_instance()
                order.append('close-done')

            closer = threading.Thread(target=close)
            closer.start()
            time.sleep(0.3)
            assert closer.is_alive(), 'atexit close prebehol počas aktívneho zápisu producenta'
            release.set()
            writer.join(10)
            closer.join(10)
            assert not writer.is_alive() and not closer.is_alive()
            assert order.index('producer-done') < order.index('close-done'), order
            assert sink.db is None and getattr(sink, '_closed', False)
        finally:
            restore()


def test_wire_smoke_module_detected_decided():
    with tempfile.TemporaryDirectory() as d:
        sage, inst, restore = _module_instance(d)
        try:
            sb = _sb()
            sage.detected(False, [], [sb])
            sage.decided(False, [sb], [])
            eps = _episodes(Path(d) / 'archive.db')
            assert len(eps) == 1 and eps[0][1] == 'active' and eps[0][2] == 'scanner', eps
            sage._close_instance()
            assert getattr(inst.history, '_closed', False) and inst.history.db is None
            sage.detected(False, [], [_sb(key='after-close')])  # po zatvorení nesmie spadnúť ani zapísať
            assert len(_episodes(Path(d) / 'archive.db')) == 1
        finally:
            restore()

def test_scanner_history_through_sink_recovers_current_run():
    from .scanner_arb_history import HistorySink, ScannerHistory
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'run1')
        recorder = ScannerHistory(sink, 'run1')
        recorder.detected(False, [], [_sb()], 100.)
        sink.db._con.execute('PRAGMA query_only=ON')
        changed = _sb(profit=6.)
        recorder.detected(False, [], [changed], 101.)  # výpadok DB: dávka končí vo fronte, sken beží ďalej
        assert len(_pending_batches(sink)) == 1
        sink.db._con.execute('PRAGMA query_only=OFF')
        recorder.decided(False, [changed], [], 102.)
        assert _pending_batches(sink) == []
        eps = _episodes(db)
        assert len(eps) == 1 and eps[0][1] == 'active' and eps[0][2] == 'scanner', eps
        sink.close()


def test_more_than_eight_batches_old_before_new():
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'new')
        sink.write([])
        sink.db._con.execute('PRAGMA query_only=ON')
        for i in range(9):  # 9 dávok starého behu za výpadku zdieľanej DB
            sink.write([_batch(f'o{i}', run='old', since=100. + i)])
        assert len(_pending_batches(sink)) == 9
        sink.db._con.execute('PRAGMA query_only=OFF')
        sink.write([_batch('cur', run='new', since=500.)])  # drainne 8, nová čaká za zvyšnou starou
        keys = [json.loads(p)[0][2]['key'] for _, p in _pending_batches(sink)]
        assert keys == ['o8', 'cur'], keys
        sink.write([])
        assert _pending_batches(sink) == []
        assert sink._queue().execute('SELECT COUNT(*) FROM quarantine').fetchone() == (0,)
        states = {k: s for k, s, _ in _episodes(db)}
        assert states == {**{f'o{i}': 'active' for i in range(9)}, 'cur': 'active'}, states
        with sqlite3.connect(db) as con:
            kinds = con.execute(
                "SELECT e.key,t.kind FROM transitions t JOIN episodes e ON e.id=t.episode_id "
                "ORDER BY t.id").fetchall()
        appeared = [k for k, kind in kinds if kind == 'appeared']
        assert appeared == [f'o{i}' for i in range(9)] + ['cur'], kinds
        assert all(kind != 'interrupted' for _, kind in kinds), kinds
        sink.close()


def test_current_run_recovery_closes_old_after_replay():
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        old = HistorySink(db, spool, 'old')
        old.write([_batch('o0', run='old', since=100.)])
        old.close()
        sink = HistorySink(db, spool, 'new')
        sink.write([_batch('cur', run='new', since=500.)])
        states = {k: s for k, s, _ in _episodes(db)}
        assert states == {'o0': 'interrupted', 'cur': 'active'}, states
        with sqlite3.connect(db) as con:
            kinds = con.execute(
                "SELECT e.key,t.kind FROM transitions t JOIN episodes e ON e.id=t.episode_id "
                "ORDER BY t.id").fetchall()
        assert kinds.index(('o0', 'appeared')) < kinds.index(('o0', 'interrupted')) < kinds.index(('cur', 'appeared')), kinds
        sink.close()


def test_process_restart_fourth_idempotent():
    import subprocess
    import sys
    from .inspector.arb_history import ArbHistory

    with tempfile.TemporaryDirectory() as d:
        db, spool = (str(Path(d) / name) for name in ('history.db', 'pending.db'))
        archive = ArbHistory(db)
        row = dict(key='n', market='h2h', state='active', first_seen=1, active_since=1, last_seen=2,
                   profit=5, event={'home': 'A', 'away': 'B'})
        code = ("from surebet.scanner_arb_history import HistorySink; "
                f"s=HistorySink({db!r},{spool!r},RUN); ")
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))

        def child(run, action):
            return subprocess.run([sys.executable, '-c', code.replace('RUN', repr(run)) + action],
                                  cwd=d, env=env, capture_output=True, text=True, check=True)

        def snapshot():
            with sqlite3.connect(db) as con:
                return tuple(con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                             for t in ('episodes', 'transitions', 'history_replays'))

        lock = sqlite3.connect(db)
        try:
            lock.execute("BEGIN IMMEDIATE")
            failure = child('first', f"s.write([('scanner','first',{row!r},{{}})]); print('scan continued')")
            assert failure.stdout.strip() == 'scan continued' and 'História čaká na obnovu' in failure.stderr
        finally:
            lock.close()
        with sqlite3.connect(spool) as q:
            assert q.execute('select count(*) from pending').fetchone() == (1,)
        # Simulácia pádu po commite cieľovej dávky, pred potvrdením vo fronte.
        child('second', "import sqlite3; s._queue().set_authorizer(lambda op,*_: sqlite3.SQLITE_DENY "
                        "if op==sqlite3.SQLITE_DELETE else sqlite3.SQLITE_OK); s.write([])")
        child('third', 's.write([])')
        with sqlite3.connect(spool) as q:
            assert q.execute('select count(*) from pending').fetchone() == (0,)
        with sqlite3.connect(db) as con:
            assert con.execute('select producer,state from episodes order by producer').fetchall() == [
                ('scanner', 'interrupted')]
            assert con.execute("select kind from transitions where producer='scanner' order by id").fetchall() == [
                ('appeared',), ('interrupted',)]
        before = snapshot()
        child('fourth', "s.write([]); s.close(); print('ok')")  # štvrtý proces: žiadna zmena
        assert snapshot() == before
        for _ in range(2):  # opakované otvorenie archívu je idempotentné
            ArbHistory(db, producer='scanner').close()
            assert snapshot() == before
        archive.close()


def test_structurally_malformed_valid_json_batches_quarantined():
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'new')
        good_row = _row('good')
        scalar_meta = [('scanner', 'old', _row('scalar-meta'), [])]
        cases = {
            'numeric-key': [['scanner', 'old', {**good_row, 'key': 123}, {}]],
            'null-key': [['scanner', 'old', {**good_row, 'key': None}, {}]],
            'dict-key': [['scanner', 'old', {**good_row, 'key': {}}, {}]],
            'list-key': [['scanner', 'old', {**good_row, 'key': []}, {}]],
            'empty-key': [['scanner', 'old', {**good_row, 'key': ''}, {}]],
            'bool-key': [['scanner', 'old', {**good_row, 'key': True}, {}]],
            'dict-lane': [[{}, 'old', good_row, {}]],
            'dict-run': [['scanner', {}, good_row, {}]],
            'null-lane': [[None, 'old', good_row, {}]],
            'null-run': [['scanner', None, good_row, {}]],
            'numeric-lane': [[7, 'old', good_row, {}]],
            'numeric-run': [['scanner', 7, good_row, {}]],
            'wrong-lane': [['A', 'old', good_row, {}]],
            'empty-lane': [['', 'old', good_row, {}]],
            'empty-run': [['scanner', '', good_row, {}]],
            'mixed-lane': [['scanner', 'old', _row('a'), {}], ['A', 'old', _row('b'), {}]],
            'mixed-run': [['scanner', 'old', _row('a'), {}], ['scanner', 'other', _row('b'), {}]],
            'mixed-current-run': [['scanner', 'old', _row('a'), {}], ['scanner', 'new', _row('b'), {}]],
            'meta-list': [['scanner', 'old', good_row, []]],
            'meta-scalar': scalar_meta,
            'meta-string': [['scanner', 'old', good_row, 'meta']],
            'profile-scalar': [['scanner', 'old', good_row, {'profile': 7}]],
            'profile-list': [['scanner', 'old', good_row, {'profile': []}]],
            'profile-name-dict': [['scanner', 'old', good_row, {'profile': {'name': {}}}]],
            'profile-version-list': [['scanner', 'old', good_row,
                                       {'profile': {'version': []}}]],
            'input-scalar': [['scanner', 'old', good_row, {'input': 7}]],
            'input-list': [['scanner', 'old', good_row, {'input': []}]],
            'config-dict': [['scanner', 'old', good_row, {'config_revision': {}}]],
            'config-list': [['scanner', 'old', good_row, {'config_revision': []}]],
            'input-seq-dict': [['scanner', 'old', good_row, {'input': {'seq': {}}}]],
            'input-digest-list': [['scanner', 'old', good_row,
                                    {'input': {'digest': []}}]],
            'rec-list': [['scanner', 'old', [], {}]],
            'rec-scalar': [['scanner', 'old', 7, {}]],
            'tuple-3': [['scanner', 'old', good_row]],
            'tuple-5': [['scanner', 'old', good_row, {}, 'extra']],
            'row-scalar': [7],
            'row-null': [None],
        }
        for batch, rows in cases.items():
            _seed(sink, batch, json.dumps(rows))
        # Dobrá dávka starého behu za všetkými chybnými a nová dávka za ňou.
        _seed(sink, 'good-old', json.dumps([_batch('good', run='old')]))
        with _captured_logs() as records:
            sink.write([_batch('cur', run='new', since=10.)])
            for _ in range(5):  # limit 8 na zápis: 37 otrávených dávok treba vyčerpať opakovaním
                sink.write([])
        assert _pending_batches(sink) == [], _pending_batches(sink)
        quarantined = _quarantine_rows(sink)
        assert {b: p for b, p, _ in quarantined} == {
            b: json.dumps(rows) for b, rows in cases.items()}, quarantined
        assert all(reason.startswith('ValueError:') for _, _, reason in quarantined), quarantined
        critical = [r.getMessage() for r in records
                    if r.levelno == logging.CRITICAL and 'HISTÓRIA NEZAPÍSANÁ' in r.getMessage()]
        assert len(critical) == len(cases), [r.getMessage() for r in records]
        assert _episodes(db) == [('cur', 'active', 'scanner'),
                                 ('good', 'interrupted', 'scanner')], _episodes(db)
        sink.close()


def test_structurally_valid_meta_variants_replay():
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'new')
        rows = [
            ['scanner', 'old', _row('meta-null'), None],
            ['scanner', 'old', _row('meta-empty'), {}],
            ['scanner', 'old', _row('meta-profile'), {'profile': None}],
            ['scanner', 'old', _row('meta-input'), {'input': None}],
            ['scanner', 'old', _row('meta-full'), {
                'profile': {'name': 'n', 'version': 2, 'digest': 'd'},
                'config_revision': 3,
                'input': {'seq': 4, 'digest': 'i', 'at': 5.},
            }],
        ]
        _seed(sink, 'valid-meta', json.dumps(rows))
        sink.write([])
        assert _pending_batches(sink) == []
        assert _quarantine_rows(sink) == []
        assert {key for key, _, _ in _episodes(db)} == {
            'meta-null', 'meta-empty', 'meta-profile', 'meta-input', 'meta-full'}
        sink.close()


def test_malformed_current_run_does_not_recover_before_quarantine():
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        old = HistorySink(db, spool, 'old')
        old.write([_batch('o0', run='old', since=100.)])
        old.close()
        sink = HistorySink(db, spool, 'new')
        bad = json.dumps([['scanner', 'new', {**_row('bad'), 'key': None}, {}]])
        _seed(sink, 'bad-current', bad)
        recovered = []
        original_recover = sink._recover

        def observe_recover():
            # Stav fronty v momente PRVÉHO _recover: správne poradie = bad už v karanténe;
            # obrátené poradie (recover pred karanténou) by tu videlo pending=[bad], quarantine=[].
            recovered.append((
                [b for b, _ in _pending_batches(sink)],
                [b for b, _, _ in _quarantine_rows(sink)],
            ))
            return original_recover()

        sink._recover = observe_recover
        sink.write([_batch('cur', run='new', since=500.)])
        assert recovered == [([], ['bad-current'])], recovered
        assert [(b, p) for b, p, _ in _quarantine_rows(sink)] == [('bad-current', bad)]
        states = {k: s for k, s, _ in _episodes(db)}
        assert states == {'cur': 'active', 'o0': 'interrupted'}, states
        with sqlite3.connect(db) as con:
            kinds = con.execute(
                "SELECT e.key,t.kind FROM transitions t JOIN episodes e ON e.id=t.episode_id "
                "ORDER BY t.id").fetchall()
        assert kinds.index(('o0', 'appeared')) < kinds.index(('cur', 'appeared')), kinds
        assert kinds.index(('o0', 'interrupted')) < kinds.index(('cur', 'appeared')), kinds
        sink.close()


def test_post_close_nonempty_write_logs_critical_once_per_call():
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'r')
        sink.write([_batch('before-close', run='r')])
        sink.close()
        with _captured_logs() as records:
            sink.write([])
            sink.write([_batch('one', run='r'), _batch('two', run='r')])
            sink.write([_batch('three', run='r')])
        messages = [r.getMessage() for r in records
                    if r.levelno == logging.CRITICAL and 'zatvoreného sinku' in r.getMessage()]
        assert messages == [
            'HISTÓRIA NEZAPÍSANÁ: dávka zatvoreného sinku, 2 zmien sa zahadzuje',
            'HISTÓRIA NEZAPÍSANÁ: dávka zatvoreného sinku, 1 zmien sa zahadzuje',
        ], messages
        assert _episodes(db) == [('before-close', 'active', 'scanner')]
        sink.close()

def test_non_scalar_rec_bind_fields_quarantined_and_healthy_replays():
    from .scanner_arb_history import HistorySink
    base = _row('base')

    def changed(**updates):
        return {**base, **updates}

    cases = {
        'profit-dict': [['scanner', 'old', changed(profit={}), {}]],
        'profit-list': [['scanner', 'old', changed(profit=[]), {}]],
        'profit-pct-dict': [['scanner', 'old', changed(profit=None, profit_pct={}), {}]],
        'invalid-at-dict': [['scanner', 'old', changed(state='invalid', invalid_at={}), {}]],
        'best-profit-list': [['scanner', 'old', changed(best_profit=[]), {}]],
        'reason-dict': [['scanner', 'old', changed(reason={}), {}]],
        'reval-status-dict': [['scanner', 'old', changed(revalidation={
            'status': {}, 'confirmed_profit': 5., 'completed_at': 10.}), {}]],
        'reval-profit-list': [['scanner', 'old', changed(revalidation={
            'status': 'ok', 'confirmed_profit': [], 'completed_at': 10.}), {}]],
        'reval-completed-dict': [['scanner', 'old', changed(revalidation={
            'status': 'ok', 'confirmed_profit': 5., 'completed_at': {}}), {}]],
        'huge-profit': [['scanner', 'old', changed(profit=10 ** 400), {}]],
        'huge-since': [['scanner', 'old', changed(active_since=10 ** 400), {}]],
        'huge-reval-profit': [['scanner', 'old', changed(revalidation={
            'status': 'ok', 'confirmed_profit': 10 ** 400, 'completed_at': 10.}), {}]],
    }
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'new')
        for batch, rows in cases.items():
            _seed(sink, batch, json.dumps(rows))
        _seed(sink, 'healthy-old', json.dumps([_batch('healthy', run='old', since=50.)]))
        healthy_revalidation = _row('healthy-revalidation', since=60.)
        healthy_revalidation.update(
            profit=6., best_profit=7., reason=None,
            revalidation={'status': 'confirmed', 'confirmed_profit': 6.5, 'completed_at': 61.})
        _seed(sink, 'healthy-revalidation',
              json.dumps([['scanner', 'old', healthy_revalidation, {}]]))
        with _captured_logs() as records:
            sink.write([_batch('cur', run='new', since=10.)])
            for _ in range(2):  # limit 8 na zápis
                sink.write([])
        assert _pending_batches(sink) == [], _pending_batches(sink)
        quarantined = _quarantine_rows(sink)
        assert {b: p for b, p, _ in quarantined} == {
            b: json.dumps(rows) for b, rows in cases.items()}, quarantined
        assert {b for b, _, _ in quarantined} == set(cases)
        critical = [r.getMessage() for r in records
                    if r.levelno == logging.CRITICAL and 'HISTÓRIA NEZAPÍSANÁ' in r.getMessage()]
        assert len(critical) == len(cases), [r.getMessage() for r in records]
        states = {k: s for k, s, _ in _episodes(db)}
        assert states == {'cur': 'active', 'healthy': 'interrupted',
                          'healthy-revalidation': 'interrupted'}, states
        sink.close()


def test_transient_operational_error_stays_pending_with_bind_poison_present():
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'r')
        sink.write([])
        bind_poison = json.dumps([['scanner', 'r', {**_row('bind-poison'), 'profit': {}}, {}]])
        held = json.dumps([_batch('held', run='r', since=20.)])
        _seed(sink, 'bind-poison', bind_poison)
        _seed(sink, 'held', held)
        sink.db._con.execute('PRAGMA query_only=ON')
        sink.write([])  # readonly DB: ani bind poison sa neodhalí, všetko zostáva v pending
        assert [b for b, _ in _pending_batches(sink)] == ['bind-poison', 'held']
        assert _quarantine_rows(sink) == []
        sink.db._con.execute('PRAGMA query_only=OFF')
        sink.write([])
        assert _pending_batches(sink) == []
        assert [(b, p) for b, p, _ in _quarantine_rows(sink)] == [('bind-poison', bind_poison)]
        assert _episodes(db) == [('held', 'active', 'scanner')], _episodes(db)
        sink.close()

def _deeply_nested_payload(depth=100_000):
    # Striedané [ { zhnité vnorené JSON: na 3.11 RecursionError od ~1000,
    # na 3.13+ od ~60–100k; 100k padá všade bez zmeny recursion limitu.
    return '[{"a":' * depth + '1' + '}]' * depth


def test_deeply_nested_pending_quarantined_and_queue_continues_across_restart():
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'new')
        nested = _deeply_nested_payload()
        _seed(sink, 'nested', nested)
        _seed(sink, 'good-old', json.dumps([_batch('good', run='old', since=50.)]))
        with _captured_logs() as records:
            sink.write([_batch('cur', run='new', since=500.)])
        assert [(b, p) for b, p, _ in _quarantine_rows(sink)] == [('nested', nested)]
        reason = _quarantine_rows(sink)[0][2]
        assert reason.startswith('RecursionError:'), reason
        assert [b for b, _ in _pending_batches(sink)] == []
        critical = [r.getMessage() for r in records
                    if r.levelno == logging.CRITICAL and 'HISTÓRIA NEZAPÍSANÁ' in r.getMessage()]
        assert len(critical) == 1 and 'RecursionError' in critical[0], [r.getMessage() for r in records]
        assert _episodes(db) == [('cur', 'active', 'scanner'), ('good', 'interrupted', 'scanner')], _episodes(db)
        sink.close()
        # Reštart: otrávená dávka je už v karanténe; fronta pokračuje, nič sa nestratí ani nezdvojí.
        sink2 = HistorySink(db, spool, 'new2')
        sink2.write([_batch('after-restart', run='new2', since=900.)])
        assert _pending_batches(sink2) == []
        assert [(b, p) for b, p, _ in _quarantine_rows(sink2)] == [('nested', nested)]
        assert _episodes(db) == [('after-restart', 'active', 'scanner'),
                                 ('cur', 'interrupted', 'scanner'),
                                 ('good', 'interrupted', 'scanner')], _episodes(db)
        sink2.close()


def test_recursion_error_from_db_write_not_quarantined():
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'r')
        sink.write([])  # otvorí DB aj spool
        held_payload = json.dumps([_batch('held', run='r', since=20.)])
        _seed(sink, 'held', held_payload)
        real_write = sink.db.write

        def exploding_write(rows, batch_id=None):
            raise RecursionError('simulated stack overflow in ArbHistory.write')

        sink.db.write = exploding_write
        try:
            sink.write([])  # platná dávka, ale DB zápis padá: nesmie ísť do karantény
        except RecursionError:
            pass  # dnešné správanie: propaguje (modulové detected/decided to zachytia)
        else:
            raise AssertionError('RecursionError z DB sa potichu stratila')
        assert [(b, p) for b, p in _pending_batches(sink)] == [('held', held_payload)]
        assert _quarantine_rows(sink) == []
        sink.db.write = real_write
        sink.write([])  # po oprave DB sa tá istá dávka prehrá — žiadna strata
        assert _pending_batches(sink) == []
        assert _quarantine_rows(sink) == []
        assert _episodes(db) == [('held', 'active', 'scanner')], _episodes(db)
        sink.close()


def test_recursion_error_from_recovery_not_quarantined():
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'r')
        held_payload = json.dumps([_batch('held', run='r', since=20.)])
        _seed(sink, 'held', held_payload)

        def exploding_recover():
            raise RecursionError('simulated stack overflow in _recover')

        sink._recover = exploding_recover
        try:
            sink.write([])  # _recover padá pred DB zápisom: dávka musí zostať v pending
        except RecursionError:
            pass
        else:
            raise AssertionError('RecursionError z _recover sa potichu stratila')
        assert [(b, p) for b, p in _pending_batches(sink)] == [('held', held_payload)]
        assert _quarantine_rows(sink) == []
        del sink._recover  # obnova metódy triedy; recovered ostáva False
        sink.write([])
        assert _pending_batches(sink) == []
        assert _quarantine_rows(sink) == []
        assert _episodes(db) == [('held', 'active', 'scanner')], _episodes(db)
        sink.close()

def run():
    test_poison_quarantined_and_replay_continues()
    test_transient_sqlite_failure_not_quarantined()
    test_quarantine_move_is_transactional()
    test_dual_failure_logs_critical_without_raising()
    test_close_waits_for_inflight_write()
    test_atexit_close_waits_for_producer()
    test_wire_smoke_module_detected_decided()
    test_scanner_history_through_sink_recovers_current_run()
    test_more_than_eight_batches_old_before_new()
    test_process_restart_fourth_idempotent()
    test_current_run_recovery_closes_old_after_replay()
    test_post_close_nonempty_write_logs_critical_once_per_call()
    test_malformed_current_run_does_not_recover_before_quarantine()
    test_structurally_valid_meta_variants_replay()
    test_structurally_malformed_valid_json_batches_quarantined()
    test_transient_operational_error_stays_pending_with_bind_poison_present()
    test_non_scalar_rec_bind_fields_quarantined_and_healthy_replays()
    test_deeply_nested_pending_quarantined_and_queue_continues_across_restart()
    test_recursion_error_from_db_write_not_quarantined()
    test_recursion_error_from_recovery_not_quarantined()


if __name__ == '__main__':
    run()
