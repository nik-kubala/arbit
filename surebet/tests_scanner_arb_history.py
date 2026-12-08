"""Detekcia v Scanneri prežije odmietnutie, opakovanie skenu aj nový proces."""
import tempfile
from pathlib import Path
from datetime import datetime, timezone
from types import SimpleNamespace as NS


def run():
    from .scanner_arb_history import ScannerHistory
    from .inspector.arb_history import ArbHistory
    from .models import Event

    ev = Event('f:1', 'soccer', 'L', 'A', 'B', datetime.now(timezone.utc))
    def leg(book, fixture, outcome):
        q = NS(trace=f'prematch|m|{outcome}', ref=fixture, expires=300)
        return NS(bookmaker=book, outcome=outcome, quote=q, stake=50., price=2.1, updated=100.)
    sb = NS(key='k', profit_pct=5., total_stake=100., event=ev, market='h2h',
            legs=[leg('F','1','home'),leg('N','2','away')], identity_verified=False,
            klass='provisional', settlement='unverified')
    with tempfile.TemporaryDirectory() as d:
        db = Path(d)/'history.sqlite3'; history=ArbHistory(str(db), producer='scanner'); recorder=ScannerHistory(history)
        recorder.detected(False, [], [sb], 100.)
        recorder.decided(False, [], [], 101.)
        recorder.detected(False, [], [sb], 102.)
        recorder.decided(False, [], [], 103.)
        recorder.detected(False, [], [], 104.)
        recorder.detected(False, [], [sb], 200.)
        recorder.decided(False, [], [sb], 201.)
        sb.identity_verified = True
        recorder.decided(False, [sb], [], 202.)
        sb.identity_verified = False
        for leg_row in sb.legs:
            leg_row.updated = 203.
        recorder.detected(False, [sb], [], 203.)
        sb.identity_verified = True
        recorder.decided(False, [sb], [], 204.)
        recorder.detected(False, [], [], 205.)
        history.close()
        import sqlite3
        with sqlite3.connect(db) as con:
            eps=con.execute('select group_key,since,state from episodes order by since').fetchall()
            from .inspector.arb_history import _decode
            snapshots = [_decode(row[0]) for row in con.execute(
                "select transitions.data from transitions join episodes on episodes.id=episode_id "
                "where episodes.since=200 order by transitions.id")]
            assert [(s["identity_verified"], s["publication_verified"]) for s in snapshots] == [
                (False, None), (False, False), (True, True), (True, True)]
            assert snapshots[-1]["state"] == "invalid" and snapshots[-1]["end_kind"] == "ended"
            previous = _decode(con.execute("select latest_data from episodes where since=100").fetchone()[0])
            assert previous["publication_verified"] is False
            assert con.execute("select best from episodes where since=200").fetchone() == (5.,)
        assert len(eps)==2 and eps[0][0]==eps[1][0] and eps[0][1:]==(100.,'invalid') and eps[1][1:]==(200.,'invalid'), eps
        reopened=ArbHistory(str(db), producer='scanner'); reopened.close()
        with sqlite3.connect(db) as con:
            assert con.execute("select count(*) from episodes where state='active'").fetchone()==(0,)
    test_queue_restart()
    test_storage_errors()


def test_storage_errors():
    import sqlite3
    from .scanner_arb_history import HistorySink
    with tempfile.TemporaryDirectory() as d:
        db, spool = Path(d)/'archive.db', Path(d)/'pending.db'
        s = HistorySink(db, spool, 'r')
        s.write([])
        con = s.db._con
        con.execute('PRAGMA query_only=ON')
        row = dict(key='ro', state='active', profit=5, active_since=1, last_seen=2, legs=[])
        s.write([('scanner', 'r', row, {})])
        assert s.queue.execute('SELECT COUNT(*) FROM pending').fetchone() == (1,)
        con.execute('PRAGMA query_only=OFF')
        s.write([])
        # Skutočný SQLITE_FULL: obmedzenie dátových stránok testovacej DB.
        pages = con.execute('PRAGMA page_count').fetchone()[0]
        con.execute(f'PRAGMA max_page_count={pages}')
        import os
        big = dict(row, key='full', evidence=os.urandom(65536).hex())
        s.write([('scanner', 'r', big, {})])
        assert s.queue.execute('SELECT COUNT(*) FROM pending').fetchone() == (1,)
        con.execute('PRAGMA max_page_count=100000')
        s.write([])
        assert s.queue.execute('SELECT COUNT(*) FROM pending').fetchone() == (0,)
        with sqlite3.connect(db) as reader:
            assert reader.execute("select key from episodes order by key").fetchall() == [('full',), ('ro',)]
        s.close()


def test_queue_restart():
    import os
    import sqlite3
    import subprocess
    import sys
    from .inspector.arb_history import ArbHistory

    with tempfile.TemporaryDirectory() as d:
        db, spool = (str(Path(d)/name) for name in ('history.db', 'pending.db'))
        archive = ArbHistory(db)
        row = dict(key='n', market='h2h', state='active', first_seen=1, active_since=1, last_seen=2,
                   profit=5, event={'home': 'A', 'away': 'B'})
        archive.write([('A', 'inspector1', row, {})])
        code = ("from surebet.scanner_arb_history import HistorySink; "
                f"s=HistorySink({db!r},{spool!r},RUN); ")
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
        def child(run, action):
            return subprocess.run([sys.executable, '-c', code.replace('RUN', repr(run)) + action],
                                  cwd=d, env=env, capture_output=True, text=True, check=True)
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
                ('inspector', 'active'), ('scanner', 'interrupted')]
            assert con.execute("select kind from transitions where producer='scanner' order by id").fetchall() == [
                ('appeared',), ('interrupted',)]
        archive.close()


if __name__=='__main__':
    run()
