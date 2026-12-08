"""Offline: preukázateľne prázdna fronta pri clear a trvácnosť ACK oboch producentov."""
import contextlib
import sqlite3
import tempfile
import threading
from pathlib import Path

from .arb_history import ArbHistory
from .archive_writer import ArchiveWriter
from .tests_archive_writer import META, _rec


def test_power_contract():
    with tempfile.TemporaryDirectory() as tmp:
        for producer in ('inspector', 'scanner'):
            with contextlib.closing(ArbHistory(str(Path(tmp)/'history.db'), producer=producer)) as h:
                assert h._con.execute('PRAGMA journal_mode').fetchone() == ('wal',)
                assert h._con.execute('PRAGMA synchronous').fetchone() == (2,), producer


def scenario(concurrent):
    with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
        db = stack.enter_context(contextlib.closing(ArbHistory(str(Path(tmp)/'history.db'))))
        w = stack.enter_context(contextlib.closing(ArchiveWriter(db, str(Path(tmp)/'queue.db'))))
        rows = lambda k: [('A', 'run', _rec(key=k), META)]
        assert w.write(rows('before'))
        if not concurrent:
            # SQLite itself refuses inspection of the queue, while the history DB stays writable.
            w._con.set_authorizer(lambda op, table, *args: sqlite3.SQLITE_DENY
                                  if op == sqlite3.SQLITE_READ and table == 'archive_pending' else sqlite3.SQLITE_OK)
            try:
                w.clear(['A'])
            except RuntimeError:
                pass
            else:
                raise AssertionError('clear accepted unreadable durable backlog')
            assert db._con.execute('SELECT key FROM opps').fetchall() == [('before',)]
            w._con.set_authorizer(None)
            w._con.execute("INSERT INTO archive_pending(op_id,kind,payload,created_at)"
                           " VALUES('broken','write','not-json',1)")
            w.flush()
            assert w.clear(['A']) == 1
            assert w._con.execute("SELECT payload FROM archive_quarantine").fetchall() == [('not-json',)]
            return
        # Observe the exact check/delete gap without sleeps. A competing writer tries the
        # same lock at the destructive boundary; a pre-clear submission would be erased.
        entered, tried = threading.Event(), threading.Event()
        original = db.clear
        accepted = []
        def competitor():
            assert entered.wait(5)
            if w._lock.acquire(blocking=False):
                try:
                    accepted.append(w.write(rows('concurrent')))
                finally:
                    w._lock.release()
                tried.set()
            else:
                tried.set()
                accepted.append(w.write(rows('concurrent')))
        def at_delete(lanes):
            entered.set()
            assert tried.wait(5)
            return original(lanes)
        db.clear = at_delete
        t = threading.Thread(target=competitor)
        t.start()
        try:
            n = w.clear(['A'])
        finally:
            t.join(5)
        assert not t.is_alive() and accepted == [True]
        assert (n, db._con.execute('SELECT key FROM opps').fetchall()) == (1, [('concurrent',)])


def run():
    test_power_contract()
    scenario(False)
    scenario(True)
    print('archive clear and durability: OK')


if __name__ == '__main__':
    run()
