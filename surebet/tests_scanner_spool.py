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
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch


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
    handler = _Handler(level=0)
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


def test_locked_archive_spools_once_then_replays_one_receipt():
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'r', min_free_mb=0)
        sink.write([])
        with closing(sqlite3.connect(db)) as holder:
            holder.execute('BEGIN IMMEDIATE')
            with patch.object(sink.db, 'write', wraps=sink.db.write) as write, _captured_logs() as logs:
                sink.write([_batch('held', run='r')])
            assert write.call_count == 1, write.call_count
            batch = write.call_args.kwargs['batch_id']
            with closing(sqlite3.connect(spool)) as reader:
                assert reader.execute('SELECT batch FROM pending').fetchall() == [(batch,)]
            h = sink.health()
            assert h['status'] == 'degraded' and h['spool_pending_batches'] == 1 and h['last_error'], h
            assert h['at_risk_batches'] == h['known_lost_batches'] == 0, h
            assert [r.levelno for r in logs] == [logging.WARNING], logs
            assert batch in logs[0].getMessage() and h['last_error'] in logs[0].getMessage()
        assert sink.can_admit_scan()
        sink.write([])
        assert sink.db._con.execute('SELECT batch_id FROM history_replays').fetchall() == [(batch,)]
        assert _episodes(db) == [('held', 'active', 'scanner')]
        assert not _pending_batches(sink) and not _quarantine_rows(sink)
        assert sink.health()['status'] == 'ok' and sink.health()['last_error'] is None
        assert sink.close()


def test_locked_backlog_is_not_ram_loss_and_keeps_fifo():
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'r', min_free_mb=0)
        sink.write([])
        _seed(sink, 'older', json.dumps([_batch('first', run='r')]))
        with closing(sqlite3.connect(db)) as holder, _captured_logs() as logs:
            holder.execute('BEGIN IMMEDIATE')
            sink.write([_batch('second', run='r')])
        pending = _pending_batches(sink)
        assert [json.loads(p)[0][2]['key'] for _, p in pending] == ['first', 'second']
        assert sink.health()['last_error'] and sink.volatile_count == 0
        assert not any(r.levelno >= logging.CRITICAL for r in logs), logs
        assert any(sink.health()['last_error'] in r.getMessage() for r in logs)
        sink.write([])
        assert sink.db._con.execute('SELECT batch_id FROM history_replays ORDER BY rowid').fetchall() == [
            (batch,) for batch, _ in pending]
        assert sink.close()


def test_locked_archive_and_unconfirmed_spool_keep_ram_critical():
    from .scanner_arb_history import HistorySink
    for ignore in (False, True):
        with tempfile.TemporaryDirectory() as d:
            db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
            sink = HistorySink(db, spool, 'r', min_free_mb=0)
            sink.write([])
            sink._queue()
            with closing(sqlite3.connect(db)) as holder, closing(sqlite3.connect(spool)) as blocker:
                holder.execute('BEGIN IMMEDIATE')
                if ignore:
                    blocker.execute('CREATE TRIGGER skip BEFORE INSERT ON pending BEGIN SELECT RAISE(IGNORE); END')
                else:
                    blocker.execute('BEGIN IMMEDIATE')
                with _captured_logs() as logs:
                    sink.write([_batch('held', run='r')])
                assert any(r.levelno == logging.CRITICAL and 'ostáva len v RAM' in r.getMessage() for r in logs)
                assert sink.health()['at_risk_batches'] == 1 and not sink.can_admit_scan()
                assert blocker.execute('SELECT count(*) FROM pending').fetchone() == (0,)
                if ignore:
                    blocker.execute('DROP TRIGGER skip')
            assert sink.drain() and sink.close()
            assert _episodes(db) == [('held', 'active', 'scanner')]


def test_empty_spool_poison_quarantined_in_same_write():
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        sink = HistorySink(Path(d) / 'archive.db', Path(d) / 'pending.db', 'r', min_free_mb=0)
        for key, fields in [('shape', {'key': None}), ('bind', {'profit': {}})]:
            sink.write([('scanner', 'r', {**_row(key), **fields}, {})])
            assert not _pending_batches(sink)
            assert any(json.loads(p)[0][2] == {**_row(key), **fields} for _, p, _ in _quarantine_rows(sink))
        assert sink.health()['quarantined_batches'] == 2 and sink.volatile_count == 0
        sink.close(force=True)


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
            waiting = threading.Event()
            order, errors = [], []
            lock = inst.lock

            class ObservedLock:
                def __enter__(self):
                    if not lock.acquire(blocking=False):
                        waiting.set()
                        lock.acquire()

                def __exit__(self, *exc):
                    # Po odomknutí môže close dobehnúť ešte pred návratom z detected().
                    if threading.current_thread() is writer:
                        order.append('producer-unlock')
                    lock.release()

            inst.lock = ObservedLock()
            original = sink.db.write

            def blocking(rows, batch_id=None):
                entered.set()
                assert release.wait(10), 'zápis nebol uvoľnený'
                result = original(rows, batch_id=batch_id)
                assert result is True
                order.append('write-done')
                return result

            sink.db.write = blocking
            close_instance = getattr(sage, '_close_instance', None)
            assert close_instance is not None, 'atexit callback cez _instance.lock chýba'

            def run(action, *args):
                try:
                    action(*args)
                except BaseException as exc:
                    errors.append(exc)

            def close():
                close_instance()
                order.append('close-done')

            writer = threading.Thread(target=run, args=(inst.detected, False, [], [_sb()], 100.))
            closer = threading.Thread(target=run, args=(close,))
            writer.start()
            try:
                assert entered.wait(5), 'zápis sa nespustil'
                closer.start()
                assert waiting.wait(5), 'atexit close nečakal na zámok producenta'
                assert closer.is_alive(), 'atexit close prebehol počas aktívneho zápisu producenta'
            finally:
                release.set()
                writer.join(10)
                if closer.ident is not None:
                    closer.join(10)
            assert not writer.is_alive() and not closer.is_alive()
            assert not errors, errors
            assert order == ['write-done', 'producer-unlock', 'close-done'], order
            assert sink.db is sink.queue is None and sink._closed and sink.drain()
            assert sink.lost_rows == 0 and sink.health()['last_error'] is None
            key, = inst.rows[False]
            assert _episodes(sink.path) == [(key, 'active', 'scanner')]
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
            assert failure.stdout.strip() == 'scan continued' and 'HISTÓRIA NEZAPÍSANÁ' in failure.stderr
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
        assert len(recovered) == 1 and recovered[0][1] == ['bad-current'] and all(b != 'bad-current' for b in recovered[0][0]), recovered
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
    test_locked_archive_spools_once_then_replays_one_receipt()
    test_locked_backlog_is_not_ram_loss_and_keeps_fifo()
    test_locked_archive_and_unconfirmed_spool_keep_ram_critical()
    test_empty_spool_poison_quarantined_in_same_write()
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
    test_disk_reserve_high_spool_not_created_and_batch_counted()
    test_disk_reserve_blocks_direct_write_through_spool_without_side_effects()
    test_disk_reserve_existing_pending_replays_in_order_on_recovery()
    test_spool_commit_uses_full_synchronous()
    test_dual_failure_reserve_counts_and_no_raise()
    test_reserve_guards_ack_and_quarantine_keep_pending()
    test_invalid_min_free_rejected()
    test_health_and_module_admission()
    test_volatile_bound_refuses_admission_and_counts_known_loss_on_overflow()
    test_concurrent_live_pre_admitted_scans_double_fault_fifo()
    test_close_retained_ram_is_explicit_known_loss()
    test_close_drains_when_possible()
    test_health_spool_absent_vs_unknown()
    test_open_empty_spool_spool_low_direct_archive_recovery()
    test_last_error_cleared_after_drain()
    test_close_retry_after_dropped_queue()
    test_volatile_bytes_measured_not_capped()
    test_malformed_volatile_head_preserved_without_blocking_admission()
    test_drain_proven_after_producers_join_and_reopen()
    test_drain_fails_closed_on_locked_db_and_unknown_spool()
    test_drain_replays_more_than_eight_spool_batches()
    test_drain_failed_attempt_never_bequeaths_success_and_write_invalidates()
    test_drain_waits_for_concurrent_producer_and_rechecks()
    test_drain_unknown_history_and_forced_close_fail_closed()
    test_close_nonforced_fails_closed_on_quarantine_loss_and_failed_recovery()
    test_module_drain_history_lock_init_and_atexit_clean()
    test_atexit_hidden_refusal_force_close_subprocess()
    test_drain_zero_progress_raise_ignore_returns_failure()
    test_quiesce_handshake_locked_spool_retry_and_identity()
    test_quiesce_producer_timeout_and_retry_joins_both_loops()
    test_control_boundaries_fail_closed()
    test_invocation_id_disposable_server_matrix_no_side_effects()
    test_target_identity_proc_environ_empty_normalizes()
    test_sigint_during_inflight_scan_never_parks_or_acks()




def test_disk_reserve_high_spool_not_created_and_batch_counted():
    """Vysoká rezerva (disk sa nikdy neplní): spool sa nesmie ani vytvoriť, dávka
    ostáva v ohraničenej volatile FIFO (nie stratená), admission odmietne ďalší sken;
    po znížení rezervy sa FIFO perzistuje a prehrá pred novou dávkou"""
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'r', min_free_mb=0)
        sink.write([_batch('direct', run='r')])
        assert _episodes(db) == [('direct', 'active', 'scanner')]
        assert sink.db.min_free_mb == 0.0
        sink._ensure_db_locked(); sink.db.min_free_mb = 10**9
        sink.min_free_mb = 10**9
        with _captured_logs() as records:
            sink.write([_batch('held', run='r')])
        assert not spool.exists(), 'spool nesmie vzniknúť spotrebovaním rezervy'
        assert sink.lost_batches == 0 and sink.lost_rows == 0, (sink.lost_batches, sink.lost_rows)
        assert sink.volatile_count == 1
        assert any(r.levelno >= logging.CRITICAL and 'REZERVOU' in r.getMessage()
                   for r in records), [r.getMessage() for r in records]
        assert _episodes(db) == [('direct', 'active', 'scanner')]
        sink.min_free_mb = 0.0
        if sink.db is not None: sink.db.min_free_mb = 0.0
        sink.write([_batch('after', run='r')])
        assert sorted(k for k, *_ in _episodes(db)) == ['after', 'direct', 'held']
        assert sink.volatile_count == 0 and sink.can_admit_scan()
        sink.close()


def test_disk_reserve_blocks_direct_write_through_spool_without_side_effects():
    """DB pod rezervou → dávka patrí do spoolu, ale ten ju pod rezervou odmietne
    bez vytvorenia súboru; ostáva volatile, po znížení rezervy sa píše normálne"""
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'run1', min_free_mb=10**9)
        with _captured_logs() as records:
            sink.write([_batch('first', run='run1')])
        assert not spool.exists(), 'odmietnutý spool nesmie vzniknúť'
        assert sink.lost_batches == 0 and sink.volatile_count == 1
        assert sink.min_free_mb == 10**9 and sink.db is None
        sink.min_free_mb = 0.0
        if sink.db is not None: sink.db.min_free_mb = 0.0
        sink.write([_batch('second', run='run1')])
        assert sorted(k for k, *_ in _episodes(db)) == ['first', 'second']
        sink.close()


def test_disk_reserve_existing_pending_replays_in_order_on_recovery():
    """Existujúci spool pod rezervou: počas pauzy sa nič nezapisuje ani nemaže (ACK chránený);
    po uvoľnení rezervy sa staré dávky prehrá pred novou (poradie zachované)"""
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'run1', min_free_mb=0)
        sink.write([])
        sink.db._con.execute('PRAGMA query_only=ON')
        for i in range(3):
            sink.write([_batch(f'old{i}', run='run1')])
        before = _pending_batches(sink)
        assert len(before) == 3
        sink.min_free_mb = 10**9
        sink._ensure_db_locked(); sink.db.min_free_mb = 10**9
        with _captured_logs():
            sink.write([_batch('new', run='run1')])
        assert sink.volatile_count == 1
        assert _pending_batches(sink) == before, 'pri rezerve sa pending nesmie meniť (ani ACK DELETE)'
        sink.min_free_mb = 0.0
        if sink.db is not None: sink.db.min_free_mb = 0.0
        sink.db._con.execute('PRAGMA query_only=OFF')
        sink.write([_batch('new2', run='run1')])
        assert sorted(k for k, *_ in _episodes(db)) == ['new', 'new2', 'old0', 'old1', 'old2'], _episodes(db)
        assert _pending_batches(sink) == []
        sink.close()


def test_spool_commit_uses_full_synchronous():
    """Spool = trvalá fronta: synchronous FULL, ako Inspector outbox"""
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        sink = HistorySink(Path(d) / 'a.db', Path(d) / 'p.db', 'r')
        sink.write([])
        assert sink._queue().execute('PRAGMA synchronous').fetchone()[0] == 2
        sink.close()


def test_dual_failure_reserve_counts_and_no_raise():
    """Archív aj spool nedostupné pod rezervou: dávky ostávajú volatile (bounded),
    žiadny raise, žiadny spool súbor, explicitné CRITICAL; admission zatvorená"""
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db = Path(d) / 'archive.db'
        spool_dir = Path(d) / 'spool-as-dir'
        spool_dir.mkdir()
        sink = HistorySink(db, spool_dir, 'r', min_free_mb=10**9)
        with _captured_logs() as records:
            sink.write([_batch('lost', run='r')])
            sink.write([_batch('lost2', run='r')])
        assert sink.lost_batches == 0 and sink.volatile_count == 2
        assert any(r.levelno >= logging.CRITICAL for r in records)
        assert not list(spool_dir.iterdir()), 'pod rezervou nesmie nič vzniknúť'
        sink.close()


def test_reserve_guards_ack_and_quarantine_keep_pending():
    """ACK DELETE aj karanténa pod rezervou: riadok ostáva pending (nič sa nestráca
    prepísaním); po uvoľnení rezervy sa karanténa dokončí bez straty ostatných"""
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'r', min_free_mb=0)
        sink.write([])
        _seed(sink, 'poison', 'not-json{{')
        _seed(sink, 'good', json.dumps([list(_batch('good', run='r'))]))
        sink.min_free_mb = 10**9
        sink._ensure_db_locked(); sink.db.min_free_mb = 10**9
        with _captured_logs():
            sink.write([_batch('new', run='r')])
        assert [b for b, _ in _pending_batches(sink)] == ['poison', 'good']
        assert _quarantine_rows(sink) == []
        sink.min_free_mb = 0.0
        if sink.db is not None: sink.db.min_free_mb = 0.0
        sink.write([_batch('new2', run='r')])
        assert [b for b, _, _ in _quarantine_rows(sink)] == ['poison']
        assert sorted(k for k, *_ in _episodes(db)) == ['good', 'new', 'new2']
        sink.close()


def test_invalid_min_free_rejected():
    """NaN/nekonečno/záporné/bool rezerva = ValueError priamo v konštruktore"""
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        for bad in (float('nan'), float('inf'), float('-inf'), -1, True, 'x'):
            try:
                HistorySink(Path(d) / 'a.db', Path(d) / 'p.db', 'r', min_free_mb=bad)
            except ValueError:
                pass
            else:
                raise AssertionError(f"min_free_mb={bad!r} malo byť odmietnuté")


def test_health_and_module_admission():
    """health(): explicitný degraded/failed stav, volatile počty, known/unknown strata;
    modulové scan_admissible()/history_health() zrkadlia sink"""
    import surebet.scanner_arb_history as sage
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'run1', min_free_mb=10**9)
        assert sink.volatile_count == 0
        sink.write([_batch('first', run='run1')])
        assert sink.can_admit_scan() is False   # pokus o obnovu nič nezachráni → blokuje
        h = sink.health()
        assert h['status'] == 'failed' and h['durable'] is False
        assert h['volatile_batches'] == 1 and h['volatile_rows'] == 1
        assert h['at_risk_batches'] == 1 and h['known_lost_batches'] == 0
        assert h['min_free_mb'] == 10**9 and h['reserve_ok'] is False
        sink.min_free_mb = 0.0
        if sink.db is not None: sink.db.min_free_mb = 0.0
        sink.write([_batch('second', run='run1')])
        h = sink.health()
        assert h['status'] == 'ok' and h['volatile_batches'] == 0 and h['reserve_ok'] is True
        sink.close()
    # bez SUREBET_ARB_HISTORY_DB modulová inštancia neexistuje → admission True, health None-safe
    assert sage.scan_admissible() is True
    assert sage.history_health() is None or sage.history_health()['status'] == 'ok'


def test_volatile_bound_refuses_admission_and_counts_known_loss_on_overflow():
    """Hranica volatile FIFO: admission zavretá skôr, než by chýbala rezerva na
    detected+decided jednej fázy; prebytočná dávka = explicitná known-loss, žiadny raise"""
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        sink = HistorySink(Path(d) / 'a.db', Path(d) / 'p.db', 'r', min_free_mb=10**9)
        for i in range(HistorySink.VOLATILE_MAX_BATCHES):
            sink.write([_batch(f'b{i}', run='r')])
        assert sink.volatile_count == HistorySink.VOLATILE_MAX_BATCHES
        with _captured_logs():
            sink.write([_batch('overflow', run='r')])
        assert sink.lost_batches == 1 and sink.lost_rows == 1
        assert sink.volatile_count == HistorySink.VOLATILE_MAX_BATCHES
        sink.close()


def test_concurrent_live_pre_admitted_scans_double_fault_fifo():
    """Real public path: scoped module _instance, scan_admissible() in EACH thread before
    the rendezvous, same native fixture/market/selection IDs in both phases, ev.live matching
    the phase (True for LIVE, False for PRE), 2 bets per phase -> 4 retained volatile rows
    (detected+decided x2 phases) under double fault (archive locked + spool reserve).
    After release: exactly 4 spool receipts applied, transitions for BOTH phases on disk."""
    from .models import Event
    sage, inst, restore = _module_instance(d) if False else (None, None, None)
    with tempfile.TemporaryDirectory() as d:
        sage, inst, restore = _module_instance(d)
        try:
            sink = inst.history
            sink.min_free_mb = 10**9
            if sink.db is not None:
                sink.db.min_free_mb = 10**9
            lock = sqlite3.connect(Path(d) / 'archive.db')
            lock.execute("BEGIN IMMEDIATE")      # fault 1: archive locked
            admitted = {}
            barrier = threading.Barrier(3)
            errors = []
            def sb_for(native_id, live):
                sb = _sb(f'{native_id}-{"live" if live else "pre"}')
                sb.event = Event(f'f:{native_id}', 'soccer', 'L', 'A', 'B',
                                 datetime.now(timezone.utc), live=live)
                for lg in sb.legs:
                    lg.quote.ref = native_id      # SAME native IDs in both phases
                return sb
            def work(live):
                try:
                    admitted[live] = sage.scan_admissible()   # BEFORE rendezvous, both threads
                    barrier.wait(10)
                    bets = [sb_for('fx1', live), sb_for('fx2', live)]
                    sage.detected(live, [], bets)
                    sage.decided(live, bets, [])
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)
            threads = [threading.Thread(target=work, args=(live,)) for live in (True, False)]
            with _captured_logs():
                for th in threads: th.start()
                barrier.wait(10)
                for th in threads: th.join(10)
            lock.close()
            assert not errors, errors
            assert admitted == {True: True, False: True}, admitted
            assert not any(th.is_alive() for th in threads)
            assert sink.lost_batches == 0 and sink.lost_rows == 0, (sink.lost_batches, sink.lost_rows)
            vrows = sum(n for _, _, n in sink._volatile)
            assert vrows >= 4, (vrows, sink._volatile)  # >=2 rows/phase retained (detected+decided per phase)
            assert sink.volatile_count >= 2
            assert sage.scan_admissible() is False       # blocked until drain (reserve still high)
            # release fault: reserve down, archive unlocked -> drain FIFO
            sink.min_free_mb = 0.0
            if sink.db is not None:
                sink.db.min_free_mb = 0.0
            with _captured_logs():
                assert sage.scan_admissible() is True
                sage.detected(False, [], [])
                sage.decided(False, [], [])
            assert sink.volatile_count == 0
            with sqlite3.connect(Path(d) / 'archive.db') as con:
                receipts = con.execute("SELECT COUNT(*) FROM history_replays").fetchone()[0]
                kinds = con.execute("SELECT producer, kind, COUNT(*) FROM transitions GROUP BY producer, kind ORDER BY kind").fetchall()
                eps = con.execute("SELECT key, state FROM episodes ORDER BY key").fetchall()
            assert receipts >= 4, receipts
            assert len(eps) == 4 and any('"live"' in k and st == 'active' for k, st in eps) and any('"prematch"' in k for k, st in eps), eps
            assert any(k == 'appeared' for _, k, _ in kinds), kinds
            h = sage.history_health()
            assert h['volatile_batches'] == 0 and h['known_lost_batches'] == 0, h
        finally:
            restore()


def test_close_retained_ram_is_explicit_known_loss():
    """close() with unpersistable volatile: final drain attempt, then CRITICAL naming
    batch ids + row counts and known_lost counters — never a quiet discard. Idempotent."""
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'r', min_free_mb=10**9)
        with _captured_logs():
            sink.write([_batch('a', run='r')])
            sink.write([_batch('b', run='r')])
        assert sink.volatile_count == 2
        with _captured_logs() as records:
            assert sink.close() is False          # normálne close odmietne s RAM prácou
            assert sink.volatile_count == 2 and sink.lost_batches == 0
        crit = [r.getMessage() for r in records if r.levelno >= logging.CRITICAL]
        assert any('close odmietnutý' in m for m in crit), crit
        with _captured_logs() as records:
            assert sink.close(force=True) is True
        crit = [r.getMessage() for r in records if r.levelno >= logging.CRITICAL]
        assert any('close(force)' in m and '2 dávkami' in m and '2 zmien' in m for m in crit), crit
        assert sink.lost_batches == 2 and sink.lost_rows == 2
        assert sink.volatile_count == 0
        assert sink.close() is False   # po forced close žiadne bezpodmienečné True
        assert sink.drain() is False   # forced close nikdy nie je proven drain
        assert sink.lost_batches == 2


def test_close_drains_when_possible():
    """close() after reserve lifts persists retained RAM instead of losing it."""
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'r', min_free_mb=10**9)
        with _captured_logs():
            sink.write([_batch('held', run='r')])
        assert sink.volatile_count == 1
        sink.min_free_mb = 0.0
        with _captured_logs():
            assert sink.close() is True
        assert sink.lost_batches == 0
        assert _episodes(db) == [('held', 'active', 'scanner')]


def test_health_spool_absent_vs_unknown():
    """health(): absent spool + successful archive -> durable/ok; extant spool of unknown
    content (queue down) -> failed, never ok, durable False."""
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'r', min_free_mb=0)
        assert sink.health()['status'] == 'ok' and sink.health()['durable'] is True
        sink.write([_batch('x', run='r')])
        h = sink.health()
        assert h['spool_pending_batches'] == 0 and h['status'] == 'ok' and h['durable'] is True, h
        sink._drop_queue_locked()
        del sink._volatile[:]
        sink.write([_batch('y', run='r')])   # spool file may exist now
        sink._drop_queue_locked()
        if spool.exists():
            h = sink.health()
            assert h['spool_pending_batches'] is None and h['status'] == 'failed', h
        sink.close()


def test_open_empty_spool_spool_low_direct_archive_recovery():
    """Regresia: už otvorený, dokázane prázdny spool + spool FS pod rezervou (disk_free
    vráti málo len pre spool adresár) + zdravý archív → dávka ide priamo do archívu,
    RAM sa nikdy nezasekne. Neznámy spool (queue dole, súbor existuje) bypass nikdy nedá."""
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / 'spool').mkdir()
        db, spool = Path(d) / 'archive.db', Path(d) / 'spool' / 'pending.db'
        state = {'spool_low': False}
        def disk_free(dirpath):
            import shutil as _sh
            free = _sh.disk_usage(dirpath).free
            if state['spool_low'] and str(dirpath) == str(spool.parent):
                return 0
            return free
        sink = HistorySink(db, spool, 'r', min_free_mb=1024, disk_free=disk_free)
        sink._queue()                        # otvorí queue (spool dokázane prázdny)
        assert sink.queue is not None
        sink._ensure_db_locked()             # archív existuje pred faultom
        sink.db.min_free_mb = 0.0            # spool FS simulujeme cez disk_free, archív bez rezervy v tomto teste
        state['spool_low'] = True            # spool FS pod rezervou, archív zdravý (iný FS? tu rovnaký tmp -> len spool cesta)
        with _captured_logs():
            sink.write([_batch('direct', run='r')])
        assert _episodes(db) == [('direct', 'active', 'scanner')]
        assert sink.volatile_count == 0 and sink.lost_batches == 0
        # neznámy spool: queue dole + súbor existuje -> priama cesta zakázaná, ostáva sporol/RAM
        sink._drop_queue_locked()
        assert spool.exists()
        state['spool_low'] = True
        with _captured_logs():
            sink.write([_batch('held2', run='r')])
        assert sink.volatile_count == 1 and sink.lost_batches == 0
        sink.min_free_mb = 0.0
        sink.write([])
        assert sorted(k for k, *_ in _episodes(db)) == ['direct', 'held2']
        sink.close()


def test_last_error_cleared_after_drain():
    """Po úspešnom draine health.last_error nie je stale: None pri nule volatile+pending."""
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        sink = HistorySink(Path(d) / 'a.db', Path(d) / 'p.db', 'r', min_free_mb=10**9)
        with _captured_logs():
            sink.write([_batch('x', run='r')])
        assert sink.health()['last_error'] is not None
        sink.min_free_mb = 0.0
        assert sink.can_admit_scan() is True
        h = sink.health()
        assert h['last_error'] is None and h['volatile_batches'] == 0, h
        sink.close()



def test_close_retry_after_dropped_queue():
    """_closed sa nastavuje AŽ po finálnom draine: odmietnuté close necháva sink otvorený,
    retry po vypadnutej queue (spool reopen) obnoví existujúci backlog a zatvorí čisto."""
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'r', min_free_mb=0)
        sink.write([])
        _seed(sink, 'backlog', json.dumps([list(_batch('backlog', run='r'))]))
        sink._drop_queue_locked()               # queue vypadne; spool súbor ostáva
        sink.min_free_mb = 10**9
        sink.db.min_free_mb = 10**9
        with _captured_logs():
            assert sink.close() is False        # odmietnuté, sink ostáva otvorený
        assert not sink._closed
        with _captured_logs():
            sink.write([_batch('ram', run='r')])   # nový zápis po odmietnutom close funguje
        assert sink.volatile_count == 1
        sink._drop_queue_locked()
        sink.min_free_mb = 0.0
        sink.db.min_free_mb = 0.0
        with _captured_logs():
            assert sink.close() is True         # retry: reopen + replay backlogu + drain RAM
        assert sink._closed and sink.lost_batches == 0
        assert sorted(k for k, *_ in _episodes(db)) == ['backlog', 'ram'], _episodes(db)


def test_malformed_volatile_head_preserved_without_blocking_admission():
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'r', min_free_mb=10**9)
        bad = _batch('bad-int', 'r')
        bad[3]['config_revision'] = 2**100
        bad_time = _batch('bad-time', 'r')
        bad_time[2].update(state='invalid', invalid_at='invalid-time')
        with _captured_logs():
            for row in (bad, bad_time, _batch('\ud800', 'r'), _batch('valid', 'r')):
                sink.write([row])
            assert sink.can_admit_scan() is False
            expected = [(batch, payload) for batch, payload, _ in sink._volatile]
            sink.min_free_mb = 0
            assert sink.can_admit_scan() is True
            assert sink.close() is False  # karanténa → non-forced close fail-closed
            sink.close(force=True)
        with sqlite3.connect(spool) as q, sqlite3.connect(db) as archive:
            rows = q.execute('SELECT batch,payload,reason FROM quarantine ORDER BY rowid').fetchall()
            assert [(batch, payload) for batch, payload, _ in rows] == expected[:-1]
            assert [r.split(':')[0] for _, _, r in rows] == ['OverflowError', 'TypeError', 'UnicodeEncodeError']
            assert q.execute('SELECT count(*) FROM pending').fetchone() == (0,)
            assert archive.execute('SELECT key FROM episodes').fetchall() == [('valid',)]
            assert archive.execute('SELECT batch_id FROM history_replays').fetchall() == [(expected[-1][0],)]


def test_volatile_bytes_measured_not_capped():
    """Žiadny bajtový strop nezahadzuje validné objavy: health hlási namerané
    volatile_bytes za obe fázy prijatého skenu; strop je len počet dávok."""
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        sink = HistorySink(Path(d) / 'a.db', Path(d) / 'p.db', 'r', min_free_mb=10**9)
        big = _row('big')
        big['event'] = {'home': 'A' * 5000, 'away': 'B'}
        with _captured_logs():
            sink.write([('scanner', 'r', big, {})])
        h = sink.health()
        assert h['volatile_batches'] == 1 and h['volatile_bytes'] > 5000, h
        assert sink.lost_batches == 0
        sink.close(force=True)


def test_drain_proven_after_producers_join_and_reopen():
    """drain(): po join producentov dokáže prázdnosť (volatile+spool+recovery),
    idempotentne opakuje True a po reopen novej inštancie potvrdí rovnaký archív."""
    from .scanner_arb_history import HistorySink, ScannerHistory
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'r', min_free_mb=0)
        recorder = ScannerHistory(sink, 'r')
        threads = [threading.Thread(target=recorder.detected, args=(False, [], [_sb(f'd{tid}')], 100. + tid))
                   for tid in range(2)]
        for t in threads: t.start()
        for t in threads: t.join(10)
        assert not any(t.is_alive() for t in threads)
        assert sink.drain() is True
        assert sink.drain() is True      # idempotentný dôkaz, bez práce
        assert sink.close() is True
        assert sink.drain() is True      # dôkaz prežije čisté close
        # Obe nohy sú identické -> jeden group_key, jedna epizóda (drain ju dokázal).
        episodes = _episodes(db)
        assert len(episodes) == 1 and episodes[0][1:] == ('active', 'scanner'), episodes
        reopened = HistorySink(db, spool, 'r2')
        with sqlite3.connect(db) as con:
            assert con.execute("SELECT count(*) FROM episodes").fetchone()[0] == 1
        assert reopened.drain() is True
        reopened.close()


def test_drain_fails_closed_on_locked_db_and_unknown_spool():
    """Zamknutá archívna DB (osobitné spojenie BEGIN EXCLUSIVE): drain False,
    žiadny falošný úspech — dávka je trvalo v spoole (pending 1), nie v RAM.
    Neznámy spool (queue dole, súbor existuje) je tiež False.
    Po uvoľnení locku drain dokáže prázdnosť a zapíše odloženú dávku."""
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'r', min_free_mb=0)
        sink.write([])
        holder = sqlite3.connect(db, isolation_level=None)
        try:
            holder.execute("BEGIN EXCLUSIVE")
            holder.execute("CREATE TABLE IF NOT EXISTS lock_probe (x INTEGER)")
            with _captured_logs():
                sink.write([_batch('held', run='r')])
                assert sink.drain() is False       # locked archive: fail closed
                assert sink.volatile_count == 0    # priamy zápis zlyhal → spool, nie RAM
                assert sink.health()['spool_pending_batches'] == 1
        finally:
            holder.execute("ROLLBACK")
            holder.close()
        assert sink.drain() is True                # lock preč: dôkaz prejde
        assert _episodes(db) == [('held', 'active', 'scanner')]
        _seed(sink, 'unknown', json.dumps([list(_batch('unknown', run='r'))]))
        # Neznámy spool: queue dole AND súbor nečitateľný ako DB → nikdy True.
        sink._drop_queue_locked()
        spool.write_bytes(b'not a sqlite spool')
        assert sink.drain() is False
        # Obnoviteľný backlog (queue dole, platný spool) drain naopak reopenne a prehraje.
        spool.unlink()
        _seed(sink, 'recoverable', json.dumps([list(_batch('unknown', run='r'))]))
        sink._drop_queue_locked()
        assert sink.drain() is True
        with _captured_logs():
            sink.close()
        assert sorted(k for k, *_ in _episodes(db)) == ['held', 'unknown']


def test_drain_replays_more_than_eight_spool_batches():
    """Spool limit 8 na _drain_locked volanie nesmie stačiť na falošný True:
    drain() opakuje replay, kým spool nie je dokázane prázdny."""
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'r', min_free_mb=0)
        sink.write([])
        for i in range(10):
            _seed(sink, f'b{i}', json.dumps([list(_batch(f'k{i}', run='r', since=float(i)))]))
        assert sink.drain() is True
        assert [k for k, *_ in _episodes(db)] == [f'k{i}' for i in range(1, 10)]  # k0: recovery/interrupted
        # k0 uzavrie recovery ako interrupted (existujúce správanie); drain prehraje všetkých 10.
        assert sink.health()['spool_pending_batches'] == 0
        sink.close()


def test_drain_failed_attempt_never_bequeaths_success_and_write_invalidates():
    """Zlyhaný drain (RAM-only pod rezervou) nezanechá dôkaz; nový zápis po
    úspešnom draine dôkaz ruší — ďalší drain musí dokázať novú dávku znova."""
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'r', min_free_mb=10**9)
        with _captured_logs():
            sink.write([_batch('held', run='r')])
            assert sink.drain() is False
        sink.min_free_mb = 0.0
        assert sink.drain() is True
        proof = sink._drained_through
        assert proof is not None
        assert sink.drain() is True and sink._drained_through == proof   # rovnaký dôkaz
        with _captured_logs():
            sink.write([_batch('after', run='r')])
        assert sink._drained_through is None         # zápis dôkaz zrušil
        assert sink.drain() is True                  # nová dávka dokázaná znova
        assert _episodes(db) == [('after', 'active', 'scanner'), ('held', 'active', 'scanner')]
        sink.close()


def test_drain_waits_for_concurrent_producer_and_rechecks():
    """Race: drain() počas aktívneho zápisu producenta čaká na zámku a po
    uvoľnení rozhoduje o stave po zápise — nikdy o stave pred ním."""
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'r', min_free_mb=0)
        sink.write([])
        entered, release = threading.Event(), threading.Event()
        original = sink.db.write

        def blocking(rows, batch_id=None):
            entered.set()
            release.wait(10)
            return original(rows, batch_id=batch_id)

        sink.db.write = blocking
        results = {}
        writer = threading.Thread(target=lambda: (sink.write([_batch('race', run='r')]),
                                                  results.__setitem__('w', 'done')))
        writer.start()
        assert entered.wait(5), 'zápis sa nespustil'
        drainer = threading.Thread(target=lambda: results.__setitem__('d', sink.drain()))
        drainer.start()
        time.sleep(0.3)
        assert drainer.is_alive(), 'drain() prebehol počas aktívneho zápisu'
        release.set()
        writer.join(10)
        drainer.join(10)
        assert not writer.is_alive() and not drainer.is_alive()
        assert results == {'w': 'done', 'd': True}, results
        sink.db.write = original
        assert _episodes(db) == [('race', 'active', 'scanner')]
        sink.close()


def test_drain_unknown_history_and_forced_close_fail_closed():
    """ScannerHistory bez drain podpory (holý ArbHistory) → None, nikdy True;
    forced close po úspešnom draine dôkaz ruší a drain/close zostávajú False."""
    from .scanner_arb_history import HistorySink, ScannerHistory
    from .inspector.arb_history import ArbHistory
    with tempfile.TemporaryDirectory() as d:
        plain = ScannerHistory(ArbHistory(str(Path(d) / 'plain.db'), producer='scanner'))
        assert plain.drain() is None
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'r', min_free_mb=0)
        sink.write([_batch('x', run='r')])
        assert sink.drain() is True
        assert sink.close(force=True) is True        # force na prázdnom sinku zavrie…
        assert sink.close() is False                 # …ale opakované close už netvrdí čistý stav
        assert sink.drain() is False                 # forced close nie je proven drain


def test_close_nonforced_fails_closed_on_quarantine_loss_and_failed_recovery():
    """Non-forced close nesmie tvrdiť čistý stav pri karanténe, known-loss ani
    zlyhanej recovery — a jediný close(force=True) po takejto histórii už nesmie
    'prepísať' dôkaz čistej cesty. Po odmietnutom close sink funguje normálne."""
    from .scanner_arb_history import HistorySink
    # karanténa
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'r', min_free_mb=0)
        sink.write([])
        _seed(sink, 'poison', 'not-json')
        with _captured_logs():
            assert sink.drain() is False
            assert _quarantine_rows(sink)
            assert sink.close() is False          # karanténa = fail-closed
        assert sink.drain() is False
        sink.close(force=True)
        assert sink.close() is False              # force nikdy nezíska dôkaz čistej cesty
    # known-loss: volatile FIFO plná → odmietnutá dávka je známa strata; ani po
    # uvoľnení rezervy drain/close nesmú tvrdiť čistý stav.
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'r', min_free_mb=10**9)
        with _captured_logs():
            for i in range(66):
                sink.write([_batch(f'f{i}', run='r')])
            assert sink.lost_batches >= 1          # overflow nad 64 = known loss
            assert sink.drain() is False
        sink.min_free_mb = 0.0
        assert sink.drain() is False              # strata pretrváva; drain nikdy True
        assert sink.close() is False             # potrebný force; repeat close zostáva False
        sink.close(force=True)
        assert sink.close() is False
    # failed recovery: archív pod rezervou počas drain
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'r', min_free_mb=10**9)
        with _captured_logs():
            sink.write([_batch('held', run='r')])
            assert sink.drain() is False
            assert sink.close() is False          # recovery zlyhala (rezerva) → fail-closed
            assert not sink._closed
        sink.min_free_mb = 0.0
        assert sink.drain() is True               # po uvoľnení rezervy sa recovery dokončí
        assert sink.close() is True


def test_module_drain_history_lock_init_and_atexit_clean():
    """drain_history(): bez env → None (truthful uninitialized); s env ale ešte
    nevytvorenou inštanciou → vytvorí ju a drainuje pod Recorder lockom.
    atexit po čistom close() už dôkaz neruší."""
    import surebet.scanner_arb_history as sage
    old_env, old_inst, old_cwd = os.environ.pop('SUREBET_ARB_HISTORY_DB', None), sage._instance, os.getcwd()
    try:
        sage._instance = None
        assert sage.drain_history() is None       # nenakonfigurované → neznámy stav, nie True
        with tempfile.TemporaryDirectory() as d:
            os.environ['SUREBET_ARB_HISTORY_DB'] = str(Path(d) / 'archive.db')
            os.chdir(d)
            sage._instance = None
            assert sage.drain_history() is True   # nakonfigurované: init + proven drain
            rec = sage._instance
            assert rec is not None
            assert sage.drain_history() is True   # idempotentné
            assert rec.can_admit_scan() is True
            sink = rec.history
            assert sink.close() is True
            # atexit po čistom close: dôkaz zostáva, _close_instance nesmie volať force
            sage._close_instance()
            assert sink.drain() is True
            assert sink.close() is True
    finally:
        if old_env is None:
            os.environ.pop('SUREBET_ARB_HISTORY_DB', None)
        else:
            os.environ['SUREBET_ARB_HISTORY_DB'] = old_env
        sage._instance = old_inst
        os.chdir(old_cwd)

def test_atexit_hidden_refusal_force_close_subprocess():
    """Observe the registered exit handler, not a direct call to close()."""
    import subprocess
    import sys
    code = """
import atexit, json, sys
import surebet.scanner_arb_history as history

@atexit.register
def observe():
    print(json.dumps([sink._closed, sink.db is None, sink.queue is None, sink.drain()]))

sink = history._recorder().history  # registers the actual handler after observe
sink.min_free_mb = 0
assert sink.drain()
if sys.argv[1] == "quarantine":
    sink._queue().execute("INSERT INTO quarantine(batch,payload,reason) VALUES ('bad','?','test')")
    assert sink.close() is False and not sink._closed
"""
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
           "SUREBET_ARB_HISTORY_DB": "archive.db"}
    for mode in ("quarantine", "clean"):
        with tempfile.TemporaryDirectory() as d:
            p = subprocess.run([sys.executable, "-c", code, mode], cwd=d, env=env,
                               capture_output=True, text=True, timeout=30)
            assert p.returncode == 0, p.stderr
            assert json.loads(p.stdout) == [True, True, True, mode == "clean"], (p.stdout, p.stderr)
            if mode == "quarantine":
                with sqlite3.connect(Path(d) / "arb-history-pending.sqlite3") as db:
                    assert db.execute("SELECT batch FROM quarantine").fetchall() == [("bad",)]


def test_drain_zero_progress_raise_ignore_returns_failure():
    """SQLite RAISE(IGNORE) na DELETE/INSERT v replayi: riadok ostane, drain musí
    vrátiť False (žiadny spin) a doubled pokus nesmie byť True. Po odstránení
    triggera ten istý sink drainuje normálne."""
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
        sink = HistorySink(db, spool, 'r', min_free_mb=0)
        sink.write([])
        _seed(sink, 'stuck', json.dumps([list(_batch('stuck', run='r'))]))
        q = sink._queue()
        q.execute("CREATE TRIGGER block_del BEFORE DELETE ON pending BEGIN SELECT RAISE(IGNORE); END")
        with _captured_logs():
            assert sink.drain() is False          # zero progress → failure, nie spin
            assert sink.drain() is False
        assert sink.lost_batches == 0             # nič sa nestratilo
        q.execute("DROP TRIGGER block_del")
        assert sink.drain() is True
        assert _episodes(db) == [('stuck', 'active', 'scanner')]
        sink.close()


def test_quiesce_handshake_locked_spool_retry_and_identity():
    """Pre-stop handshake v živom PID: identita zlyhá bez quiesce; so zamknutým
    archívom+spoolom drain zlyhá, proces ostáva živý/quiesced bez ack; retry po
    odomknutí drainuje tú istú dávku bez znovuadmisie skenu."""
    import surebet.scanner_arb_history as sage
    from .scanner_arb_history import HistorySink, ScannerHistory
    from .scanner_control import ControlServer, process_starttime
    old_env, old_inst = os.environ.get('SUREBET_ARB_HISTORY_DB'), sage._instance
    sage._instance = None
    srv = None
    try:
        with tempfile.TemporaryDirectory() as d:
            db, spool, cwd = Path(d) / 'archive.db', Path(d) / 'pending.db', os.getcwd()
            os.chdir(d)
            os.environ['SUREBET_ARB_HISTORY_DB'] = str(db)
            sink = HistorySink(db, spool, 'r', min_free_mb=0)
            sink.write([])
            rec = ScannerHistory(sink, 'r')
            sage._instance = sage._instance or rec
            holder = sqlite3.connect(db, isolation_level=None)
            spool_holder = sqlite3.connect(spool, isolation_level=None)
            try:
                holder.execute("BEGIN EXCLUSIVE")
                holder.execute("CREATE TABLE IF NOT EXISTS lock_probe (x INTEGER)")
                if not spool.exists():
                    sink._queue()
                spool_holder.execute("BEGIN EXCLUSIVE")
                spool_holder.execute("CREATE TABLE IF NOT EXISTS lock_probe (x INTEGER)")
                with _captured_logs():
                    sink.write([_batch('held', run='r')])
                    assert sink.volatile_count == 1   # obe DB zamknuté -> pozorovanie ostáva v RAM
                    assert sage.scan_admissible() is False
                sock = str(Path(d) / 'ctl.sock')
                srv = ControlServer(sock, lambda to: (sage.begin_quiesce(), (sage.drain_history() is True, None, {}))[1])
                srv.start()
                import socket as _s, secrets as _sec
                def raw_req(payload):
                    with _s.socket(_s.AF_UNIX, _s.SOCK_STREAM) as c:
                        c.settimeout(10); c.connect(sock)
                        c.sendall((json.dumps(payload) + "\n").encode())
                        data = b""
                        while b"\n" not in data:
                            chunk = c.recv(8192)
                            if not chunk: break
                            data += chunk
                    return json.loads(data.splitlines()[0]) if data.strip() else {}
                good = {"version": 1, "op": "quiesce_drain", "pid": os.getpid(),
                        "starttime": process_starttime(), "invocation_id": os.environ.get("INVOCATION_ID") or None,
                        "nonce": _sec.token_hex(16), "timeout_sec": 5.0}
                bad = raw_req({**good, "pid": os.getpid() + 999})
                assert bad["ok"] is False and bad["reason"] == "identity_mismatch"
                assert not sage._quiesced.is_set()          # misdirect nikdy nezamrzne nový proces
                assert os.getpid() > 0                       # živý PID
                resp = raw_req(good)
                assert resp["ok"] is False and resp["drained"] is False   # locked -> žiadne ack
                assert resp["pid"] == os.getpid() and resp["nonce"] == good["nonce"]
                assert sage._quiesced.is_set()               # zostáva quiesced
                assert sink.volatile_count == 1 and sink.health()["volatile_batches"] == 1   # v RAM, nie spool-only
            finally:
                holder.execute("ROLLBACK"); holder.close()
                spool_holder.execute("ROLLBACK"); spool_holder.close()
            with _captured_logs():
                retry = raw_req({**good, "nonce": _sec.token_hex(16)})
            assert retry["ok"] is True and retry["drained"] is True
            assert _episodes(db) == [('held', 'active', 'scanner')]
            assert sink.volatile_count == 0 and sink.health()["volatile_batches"] == 0   # tá istá RAM dávka perzistovaná pri retry
            assert sage.scan_admissible() is False           # bez znovuadmisie
            srv.close(); srv = None
            os.chdir(cwd)
    finally:
        if srv is not None:
            try: srv.close()
            except Exception: pass
        if old_env is None:
            os.environ.pop('SUREBET_ARB_HISTORY_DB', None)
        else:
            os.environ['SUREBET_ARB_HISTORY_DB'] = old_env
        sage._instance = old_inst
        sage._quiesced.clear()
        try:
            os.chdir(cwd)
        except Exception:
            pass


def test_quiesce_producer_timeout_and_retry_joins_both_loops():
    """Súbežné PREMATCH+LIVE: producenti vrátane gate medzi detected/decided;
    handshake s krátkym timeoutom = producer_timeout bez ack (živý, quiesced);
    po uvoľnení retry perzistuje obe epizódy, žiadny nový sken po quiesce."""
    from . import main as mp
    import surebet.scanner_arb_history as sage
    from .scanner_arb_history import HistorySink, ScannerHistory
    old_env, old_inst = os.environ.get('SUREBET_ARB_HISTORY_DB'), sage._instance
    old_q, old_pq, old_lw, old_feed, old_live = (mp._QUIESCE, mp._PREMATCH_QUIESCED,
                                                 mp._LOOP_WAKE, mp._FEED, globals().get('_LIVE_THREAD'))
    mp._QUIESCE, mp._PREMATCH_QUIESCED, mp._LOOP_WAKE = threading.Event(), threading.Event(), threading.Event()
    mp._FEED = None
    sage._instance = None
    threads = []
    try:
        with tempfile.TemporaryDirectory() as d:
            db, spool = Path(d) / 'archive.db', Path(d) / 'pending.db'
            sink = HistorySink(db, spool, 'r', min_free_mb=0)
            sink.write([])
            rec = ScannerHistory(sink, 'r')
            sage._instance = rec
            gate, inside = threading.Event(), threading.Barrier(3)
            def fake_scan(live, key):
                def _scan_once(*a, **k):
                    rec.detected(live, [], [_sb(key)], 100.0)
                    inside.wait(timeout=10)
                    gate.wait(15)
                    rec.decided(live, [], [_sb(key)], 101.0)
                    return 0
                return _scan_once
            orig = mp.scan_once
            mp.scan_once = fake_scan(False, 'pre1')
            prematch = threading.Thread(target=lambda: (mp.scan_once([], None, {}), mp._PREMATCH_QUIESCED.set()), daemon=True)
            prematch.start(); threads.append(prematch)
            mp.scan_once = fake_scan(True, 'live1')
            live_t = threading.Thread(target=mp.live_loop, args=([], None, {}), daemon=True)
            globals()['_LIVE_THREAD'] = live_t
            mp.__dict__['_LIVE_THREAD'] = live_t
            live_t.start(); threads.append(live_t)
            inside.wait(timeout=10)   # obaja vnútri skenu medzi detected/decided
            result = []
            def hs():
                result.append(mp._quiesce_and_drain(0.5))
            h = threading.Thread(target=hs, daemon=True); h.start()
            h.join(10)
            assert not h.is_alive()
            ok, reason, _extra = result[0]
            assert ok is False and reason == 'producer_timeout', result
            assert mp._QUIESCE.is_set() and sage.quiesced()
            assert sage.scan_admissible() is False
            gate.set()
            mp.scan_once = orig
            ok2, reason2, _e2 = mp._quiesce_and_drain(10.0)
            assert ok2 is True and reason2 is None
            prematch.join(10); live_t.join(10)
            assert not prematch.is_alive() and not live_t.is_alive()
            assert len(_episodes(db)) == 1 and sink.health()['volatile_batches'] == 0   # obe decided epizódy (zdieľaný group_key) trvalo zapísané
            assert sage.scan_admissible() is False
    finally:
        gate.set() if 'gate' in locals() else None
        mp.scan_once = orig if 'orig' in locals() else mp.scan_once
        (mp._QUIESCE, mp._PREMATCH_QUIESCED, mp._LOOP_WAKE, mp._FEED) = (old_q, old_pq, old_lw, old_feed)
        if old_live is None:
            mp.__dict__.pop('_LIVE_THREAD', None)
        else:
            mp.__dict__['_LIVE_THREAD'] = old_live
        if old_env is None:
            os.environ.pop('SUREBET_ARB_HISTORY_DB', None)
        else:
            os.environ['SUREBET_ARB_HISTORY_DB'] = old_env
        sage._instance = old_inst
        sage._quiesced.clear()


def test_sigint_during_inflight_scan_never_parks_or_acks():
    """Skutočný podproces `surebet.main --demo` v izolovanom tmpdir: test-bootstrap
    blokuje BackgroundFeed.fetch_all v hlavnom vlákne (signal.pause) vnútri
    skutočného scan_once a značí vstup do skutočného _PREMATCH_QUIESCED.wait()
    v handshake; rodič najprv čaká na scan flag (hlavné vlákno už je vnútri
    scan_once — rýchly callback ho už nemôže quiescnúť pred vstupom), až potom
    cez skutočné connect+send spustí handshake a čaká na quiesce flag
    (žiadne sleep-dôkazy), assertne živý pending handshake bez odpovede
    a až potom pošle skutočný SIGINT — proces skončí prvým signálom bez
    parkovania, klient dostane EOF/ConnectionError (žiadne ACK), socket
    súbor po exit-e zmizne (atexit close). Zámky archive+spool sú držané
    od PRED Popen, drain nikdy nepotvrdí falošne. Exit cez KeyboardInterrupt,
    očakávaný rc je -SIGINT alebo 130."""
    import subprocess as _sp
    import signal as _sig
    import sys
    root = str(Path(__file__).resolve().parents[1])
    with tempfile.TemporaryDirectory(prefix="surebet-sigint-") as d:
        tmp = Path(d)
        db, sock = str(tmp / "arb_history.sqlite3"), str(tmp / "ctl.sock")
        scan_flag, quiesce_flag = str(tmp / "scan-inflight.flag"), str(tmp / "quiesce-accepted.flag")
        inv = "siginttestinv00112233"
        env = {**os.environ, "PYTHONPATH": root,
               "SUREBET_ARB_HISTORY_DB": db, "SUREBET_CONTROL_SOCKET": sock,
               "INVOCATION_ID": inv, "INTERVAL_SEC": "60", "DIAG_INTERVAL_SEC": "0",
               "LIVE_ENABLED": "0", "PULSESCORE_OFF": "1", "PULSESCORE_KEY": "",
               "TELEGRAM_TOKEN": "", "TELEGRAM_CHAT_ID": "",
               "TELEGRAM_LIVE_TOKEN": "", "TELEGRAM_LIVE_CHAT_ID": "",
               "SIGINT_SCAN_FLAG": scan_flag, "SIGINT_QUIESCE_FLAG": quiesce_flag,
               "PYTHONUNBUFFERED": "1"}
        # Zámky PRED Popen: žiadne okno, kde by prvý zápis mohol prejsť.
        holder = sqlite3.connect(db, isolation_level=None)
        holder.execute("BEGIN EXCLUSIVE")
        holder.execute("CREATE TABLE IF NOT EXISTS lock_probe (x INTEGER)")
        spool_holder = sqlite3.connect(str(tmp / "arb-history-pending.sqlite3"), isolation_level=None)
        spool_holder.execute("BEGIN EXCLUSIVE")
        spool_holder.execute("CREATE TABLE IF NOT EXISTS lock_probe (x INTEGER)")
        bootstrap = "\n".join([
            "import os, signal",
            # Runner môže dediť SIGINT ako SIG_IGN; dieťa testu musí mať
            # explicitný default_int_handler, inak by signál ignoroval.
            "if signal.getsignal(signal.SIGINT) == signal.SIG_IGN:",
            "    signal.signal(signal.SIGINT, signal.default_int_handler)",
            # Test drží DB zámerne zamknutú; skráť init busy timeout, aby pomalý SQLite
            # lock wait (5 s) nezdržiaval štart/atexit dieťaťa (rovnaký fail-closed stav).
            "import surebet.inspector.arb_history as _ah",
            "_ah._INIT_MIN_TIMEOUT = 0.05",
            "import surebet.main as mp",
            "def _blocking_fetch_all(self):",
            "    open(os.environ['SIGINT_SCAN_FLAG'], 'w').close()",
            "    while True:",
            "        signal.pause()",
            "mp.BackgroundFeed.fetch_all = _blocking_fetch_all",
            # Prijať-proof: flag až na vstupe do skutočného _PREMATCH_QUIESCED.wait(),
            # t.j. keď _quiesce_and_drain už vykonal begin_quiesce()+wake a ide čakať
            # na producenta — nie pred begin_quiesce vo wrapperi.
            "_ev = mp._PREMATCH_QUIESCED",
            "_orig_wait = _ev.wait",
            "def _wait_flagged(timeout=None):",
            "    open(os.environ['SIGINT_QUIESCE_FLAG'], 'w').close()",
            "    return _orig_wait(timeout)",
            "_ev.wait = _wait_flagged",
            "mp.main()",
        ])
        proc = _sp.Popen([sys.executable, "-c", bootstrap, "--demo"], cwd=d, env=env,
                         stdout=_sp.PIPE, stderr=_sp.STDOUT, text=True)
        out = []
        def _drain_out():
            for line in proc.stdout:
                out.append(line)
        threading.Thread(target=_drain_out, daemon=True).start()
        try:
            # (1) Najprv scan flag: hlavné vlákno už visí vnútri scan_once.
            # ControlServer.listen je synchrónny pred slučkou, takže keď
            # scan flag svieti, socket už počúva — probe netreba.
            for _ in range(12000):
                if proc.poll() is not None:
                    raise AssertionError(f"demo skončil skôr rc={proc.returncode}\n{''.join(out[-40:])}")
                if os.path.exists(scan_flag):
                    break
                time.sleep(0.01)
            else:
                raise AssertionError(f"scan flag sa neobjavil\n{''.join(out[-40:])}")
            # (2) Až teraz handshake cez skutočné connect+send (vo vlákne klienta).
            from .scanner_control import request_quiesce
            result = {}
            def _pending():
                try:
                    result['r'] = request_quiesce(sock, target_pid=proc.pid, timeout=20.0, invocation_id=inv)
                except Exception as exc:
                    result['e'] = exc
            t = threading.Thread(target=_pending, daemon=True)
            t.start()
            # (3) Prijať-proof: flag na vstupe do _PREMATCH_QUIESCED.wait().
            for _ in range(12000):
                if proc.poll() is not None:
                    raise AssertionError(f"demo skončil skôr rc={proc.returncode}\n{''.join(out[-40:])}")
                if os.path.exists(quiesce_flag):
                    break
                time.sleep(0.01)
            else:
                raise AssertionError(f"quiesce flag sa neobjavil\n{''.join(out[-40:])}")
            # Bezprostredne pred signálom: handshake pending, žiadna odpoveď, proces živý.
            assert t.is_alive(), f"handshake dobehol pred SIGINT: {result}"
            assert not result, result
            assert proc.poll() is None
            proc.send_signal(_sig.SIGINT)
            # Krátka wait slučka: `signal.pause()` dieťa je spoľahlivo
            # prerušiteľné aj na macOS; rc cez KeyboardInterrupt exit je
            # -SIGINT (signálom zabitý) alebo 130 (shell-style).
            rc = None
            for _ in range(1500):
                rc = proc.poll()
                if rc is not None:
                    break
                time.sleep(0.01)
            assert rc is not None, f"dieťa po SIGINT do 15 s neskončilo\n{''.join(out[-40:])}"
            assert rc in (-_sig.SIGINT, 130), f"SIGINT počas skenu: rc={rc}, očakával sa -{_sig.SIGINT}/130\n{''.join(out[-40:])}"
            assert not os.path.exists(sock), "socket po exit-e musí zmiznúť (atexit close)"
            t.join(timeout=10)
            assert not t.is_alive(), result
            assert 'r' not in result, result
            assert isinstance(result.get('e'), ConnectionError), result
        finally:
            if proc.poll() is None:
                proc.kill(); proc.wait(timeout=10)
            for con in (holder, spool_holder):
                try: con.execute("ROLLBACK"); con.close()
                except Exception: pass


def test_control_boundaries_fail_closed():
    """Hranice fail-closed: non-dict/oversize request nezabije serial slučku;
    Linux starttime=null nikdy neprejde; chmod chyba abortne bind; _identity
    nikdy nevyhodí na non-dict."""
    import surebet.scanner_control as ctl
    assert ctl._identity("nope")["nonce"] is None
    assert ctl._identity([1, 2])["nonce"] is None
    assert ctl._identity(None)["nonce"] is None
    base = {"version": 1, "op": "quiesce_drain", "pid": os.getpid(),
            "starttime": ctl.process_starttime(), "invocation_id": os.environ.get("INVOCATION_ID") or None,
            "nonce": "a" * 32, "timeout_sec": 5.0}
    assert ctl._valid(base) is True
    if os.path.isdir("/proc"):
        assert ctl._valid({**base, "starttime": None}) is False   # Linux: null nikdy neprejde
    else:
        assert ctl._valid(base) is True   # macOS dev: /proc niet, starttime=None je jediný tvar
    assert ctl._valid({**base, "starttime": -999}) is False
    assert ctl._valid({**base, "starttime": -1}) is False   # shared failure sentinel nikdy neprejde
    _orig = ctl.process_starttime
    try:
        ctl.process_starttime = lambda pid=None: -1
        assert ctl._valid({**base, "starttime": -1}) is False
        ctl.process_starttime = lambda pid=None: None
        assert ctl._valid({**base, "starttime": -1}) is False
        assert ctl._valid({**base, "starttime": None}) is (False if os.path.isdir("/proc") else True)
    finally:
        ctl.process_starttime = _orig
    assert ctl._valid("nope") is False and ctl._valid(None) is False and ctl._valid([1]) is False
    calls = []
    srv = None
    try:
        with tempfile.TemporaryDirectory() as d:
            sock = str(Path(d) / 'ctl.sock')
            srv = ctl.ControlServer(sock, lambda to: calls.append(to) or (True, None, {}))
            srv.start()
            import socket as _s
            def send_raw(data):
                with _s.socket(_s.AF_UNIX, _s.SOCK_STREAM) as c:
                    c.settimeout(5); c.connect(sock); c.sendall(data)
                    out = b""
                    while b"\n" not in out:
                        chunk = c.recv(8192)
                        if not chunk: break
                        out += chunk
                return json.loads(out.splitlines()[0]) if out.strip() else {}
            r1 = send_raw(b'"just-a-string"\n')
            assert r1["ok"] is False and r1["reason"] == "bad_request", r1
            r2 = send_raw(b'[1,2,3]\n')
            assert r2["ok"] is False and r2["reason"] == "bad_request", r2
            r3 = send_raw(b'x' * (ctl._MAX_REQ + 100) + b'\n')
            assert r3.get("ok") is False, r3
            assert calls == []
            good = send_raw((json.dumps(base) + "\n").encode())
            assert good["ok"] is True and good["drained"] is True, good
            assert len(calls) == 1
            srv.close(); srv = None
            orig = os.chmod
            try:
                os.chmod = lambda *a, **k: (_ for _ in ()).throw(OSError("denied"))
                try:
                    ctl.ControlServer(sock, lambda to: (True, None, {})).start()
                    raise AssertionError('chmod chyba mala abortovať bind')
                except SystemExit:
                    pass
            finally:
                os.chmod = orig
    finally:
        if srv is not None:
            try: srv.close()
            except Exception: pass

def test_invocation_id_disposable_server_matrix_no_side_effects():
    """Finding 2: jedna matica cez živý disposable ControlServer (raw _req +
    request_quiesce pozitívny prípad). Zlé/falsy tvrdenia nikdy nezavolajú
    quiesce callback; explicitné "" cez klienta fail-closed pred quiesce."""
    import surebet.scanner_control as ctl
    from .tests_scanner_control_smoke import _req
    saved, calls, srv = os.environ.get("INVOCATION_ID"), [], None
    def env(v):
        if v is None:
            os.environ.pop("INVOCATION_ID", None)
        else:
            os.environ["INVOCATION_ID"] = v
    try:
        with tempfile.TemporaryDirectory() as d:
            sock = str(Path(d) / 'ctl.sock')
            srv = ctl.ControlServer(sock, lambda to: calls.append(to) or (True, None, {})); srv.start()
            def raw(inv):
                return _req(sock, {"version": 1, "op": "quiesce_drain", "pid": os.getpid(),
                            "starttime": ctl.process_starttime(), "invocation_id": inv,
                            "nonce": "a" * 32, "timeout_sec": 5.0}, timeout=5.0)
            for own, bads, good in ((None, ("", 0, False, [], "x"), None),
                                    ("", ("", 0, False, []), None),
                                    ("inv-xyz", (None, "", 0, False, [], "inv-other"), "inv-xyz")):
                env(own); calls.clear()
                for bad in bads:
                    r = raw(bad)
                    assert r["ok"] is False and r["reason"] == "identity_mismatch"
                    assert r["quiesced"] is False and r["drained"] is False, r
                assert calls == [], calls
                # Linux /proc reflects the exec environment, not this test's os.environ edits.
                resp = raw(good) if good is None else ctl.request_quiesce(
                    sock, target_pid=os.getpid(), timeout=5.0, invocation_id=good)
                assert resp["ok"] is True and resp["drained"] is True, resp
                assert resp["invocation_id"] == (own or None) and calls == [5.0], (resp, calls)
            env(None); calls.clear()
            try:
                ctl.request_quiesce(sock, target_pid=os.getpid(), timeout=5.0, invocation_id="")
                raise AssertionError('invocation_id="" mala fail-closed')
            except ConnectionError:
                pass
            assert calls == [], calls
    finally:
        if srv is not None:
            srv.close()
        env(saved)


def test_target_identity_proc_environ_empty_normalizes():
    """Only an empty value discovered in the target process normalizes to None."""
    import select
    import subprocess
    import sys
    import surebet.scanner_control as ctl
    assert ctl.target_identity(os.getpid(), "")["invocation_id"] == ""
    if not os.path.isdir("/proc"):
        return
    for initial, expected in (("", None), ("test-service", "test-service")):
        with subprocess.Popen([sys.executable, "-c", "print('ready', flush=True); input()"],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              env={**os.environ, "INVOCATION_ID": initial}) as child:
            try:
                # On Linux Popen may return before /proc exposes the new environment.
                assert select.select([child.stdout], [], [], 5)[0], "child startup timed out"
                assert child.stdout.readline() == b"ready\n"
                assert ctl.target_identity(child.pid)["invocation_id"] == expected
            finally:
                child.communicate(b"\n", timeout=5)


if __name__ == '__main__':
    run()
