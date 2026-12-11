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
            # Nepotvrdený kandidát ostáva aktívny (čaká na overenie) až do skenu 104, ktorý ho nenašiel.
            assert con.execute("select last,ended from episodes where since=100").fetchone() == (104., 104.)
            kinds = [k for (k,) in con.execute("select transitions.kind from transitions join episodes on episodes.id=episode_id where episodes.since=100 order by transitions.id")]
            assert kinds[0] == 'appeared' and kinds[-1] == 'invalidated' and kinds.count('invalidated') == 1, kinds
            assert previous["end_kind"] == "ended"
            assert con.execute("select best from episodes where since=200").fetchone() == (5.,)
        assert len(eps)==2 and len({e[0] for e in eps})==1 and [e[1:] for e in eps]==[(100.,'invalid'),(200.,'invalid')], eps
        counts=[]
        for _ in range(2):
            ArbHistory(str(db), producer='scanner').close()
            with sqlite3.connect(db) as con:
                counts.append(con.execute('select count(*), sum(seen_count) from episodes').fetchone())
        assert counts[0]==counts[1] and counts[0][0]==2
    test_queue_restart()
    test_storage_errors()
    test_closed_immutable_and_rediscovery()
    test_pending_preserves_identity()
    test_final_provisional_preserves_identity()
    test_detected_dedup_identity_settlement()
    test_fallback_keys_and_defaults()
    test_run_inheritance_and_wrapper_failsafe()
    test_graceful_shutdown_interrupts_only_own_run()


def _arc_sb(ev, *, key='k', profit=5., verified=False, settlement='unverified', price=2.1, trace=True):
    def _leg(book, fixture, outcome):
        q = NS(trace=f'prematch|m|{outcome}' if trace else '', ref=fixture, expires=300)
        return NS(bookmaker=book, outcome=outcome, quote=q, stake=50., price=price, updated=100.)
    return NS(key=key, profit_pct=profit, total_stake=100., event=ev, market='h2h',
              legs=[_leg('F', '1', 'home'), _leg('N', '2', 'away')],
              identity_verified=verified, klass='provisional', settlement=settlement)


def test_closed_immutable_and_rediscovery():
    import sqlite3
    from .scanner_arb_history import ScannerHistory
    from .inspector.arb_history import ArbHistory, _decode
    from .models import Event
    ev = Event('f:1', 'soccer', 'L', 'A', 'B', datetime.now(timezone.utc))
    sb = _arc_sb(ev)
    with tempfile.TemporaryDirectory() as d:
        db = str(Path(d)/'h.db'); h = ArbHistory(db, producer='scanner'); r = ScannerHistory(h)
        r.detected(False, [], [sb], 100.); r.decided(False, [], [], 101.)          # brána nepotvrdila: čaká, nie koniec
        r.detected(False, [], [], 102.)                  # sken ho už nenašiel -> ep1 skutočne ukončená
        sb.profit_pct = 7.
        r.detected(False, [], [sb], 103.)                # nesmie prepísať ep1; nový výskyt
        r.decided(False, [], [], 104.)                   # opäť nepotvrdené -> ep2 ostáva aktívna (čaká)
        r.detected(False, [], [sb], 200.)                # stále nájdený, crash pred bránou
        h.close()
        with sqlite3.connect(db) as con:
            rows = con.execute('select since,last,ended,profit,best,state from episodes order by since').fetchall()
            assert rows == [(100., 102., 102., 5., 5., 'invalid'),
                            (103., 104., None, 7., 7., 'active')], rows
            kinds = [k for (k,) in con.execute('select kind from transitions join episodes on episodes.id=episode_id where episodes.since=100 order by transitions.id')]
            assert kinds[0] == 'appeared' and kinds[-1] == 'invalidated' and 'invalidated' not in kinds[:-1], kinds
            snap = _decode(con.execute('select latest_data from episodes where since=100').fetchone()[0])
            assert snap['profit'] == 5. and snap['publication_verified'] is False and snap['end_kind'] == 'ended'
        # Reštart so scanner recovery: iba otvorený druhý výskyt sa preruší.
        h2 = ArbHistory(db, producer='scanner')
        with sqlite3.connect(db) as con:
            assert con.execute("select since,state from episodes order by since").fetchall() == [
                (100., 'invalid'), (103., 'interrupted')]
        h2.close()


def test_pending_preserves_identity():
    import sqlite3
    from .scanner_arb_history import ScannerHistory
    from .inspector.arb_history import ArbHistory, _decode
    from .models import Event
    ev = Event('f:1', 'soccer', 'L', 'A', 'B', datetime.now(timezone.utc))
    sb = _arc_sb(ev, verified=True, settlement='verified')
    with tempfile.TemporaryDirectory() as d:
        db = str(Path(d)/'h.db'); h = ArbHistory(db, producer='scanner'); r = ScannerHistory(h)
        r.detected(False, [sb], [], 100.)                 # confirmed vstup, identity True
        r.decided(False, [], [], 101.)                    # brána nepotvrdila -> čaká na overenie (aktívny)
        # Nepotvrdenie mení publication verdikt, nie pozitívny dôkaz identity/settlement.
        sb.identity_verified = False
        r.decided(False, [], [sb], 102.)                  # tá istá epizóda, provisional False
        h.close()
        with sqlite3.connect(db) as con:
            assert con.execute('select since,state,last from episodes').fetchall() == [(100., 'active', 102.)]
            snaps = [_decode(row[0]) for row in con.execute(
                'select transitions.data from transitions join episodes on episodes.id=episode_id '
                'where episodes.since=100 order by transitions.id')]
            assert [(s['identity_verified'], s['identity_provisional'], s['publication_verified'], s['settlement']) for s in snaps][:2] == [
                (True, False, None, 'verified'), (True, False, False, 'verified')], snaps
            assert all(s['state'] == 'active' and not s.get('end_kind') for s in snaps), snaps
            ep = _decode(con.execute('select latest_data from episodes').fetchone()[0])
            assert (ep['identity_verified'], ep['state']) == (True, 'active')


def test_final_provisional_preserves_identity():
    # Cross-boundary (FinalEpisodes): detected s overeným priorom, potom decided
    # vracia provisional bucket s predvoleným identity_verified=False. Fallthrough
    # nesmie zrušiť pozitívny dôkaz; publication=False a pozorovaný settlement ostávajú.
    # Súčasne: final-only nový nález bez aktívneho priora identitu nevymýšľa.
    import sqlite3
    from .scanner_arb_history import ScannerHistory
    from .inspector.arb_history import ArbHistory, _decode
    from .models import Event
    ev = Event('f:1', 'soccer', 'L', 'A', 'B', datetime.now(timezone.utc))
    sb = _arc_sb(ev, verified=True, settlement='unverified')
    with tempfile.TemporaryDirectory() as d:
        db = str(Path(d)/'h.db'); h = ArbHistory(db, producer='scanner'); r = ScannerHistory(h)
        r.detected(False, [], [sb], 100.)                 # identity True (nezmenený nález)
        sb.identity_verified = False                      # default v provisional buckete
        sb.settlement = 'incompatible'                    # skutočne pozorovaný settlement
        r.decided(False, [], [sb], 101.)                  # provisional -> publication False
        other = _arc_sb(ev, key='other', verified=False); other.legs[0].quote.ref = '9'   # iný fixture = iná identita
        r.decided(False, [], [other], 102.)               # final-only bez priora: False, žiadny dôkaz navyše
        h.close()
        with sqlite3.connect(db) as con:
            snaps = [_decode(row[0]) for row in con.execute(
                'select transitions.data from transitions join episodes on episodes.id=episode_id '
                'where episodes.since=100 order by transitions.id')]
            assert [(s['identity_verified'], s['identity_provisional'], s['publication_verified'], s['settlement']) for s in snaps] == [
                (True, False, None, 'unverified'), (True, False, False, 'incompatible'), (True, False, False, 'incompatible')], snaps
            ep_other = _decode(con.execute('select latest_data from episodes where since=102').fetchone()[0])
            assert (ep_other['identity_verified'], ep_other['publication_verified']) == (False, False)

def test_detected_dedup_identity_settlement():
    import sqlite3
    from .scanner_arb_history import ScannerHistory
    from .inspector.arb_history import ArbHistory, _decode
    from .models import Event
    ev = Event('f:1', 'soccer', 'L', 'A', 'B', datetime.now(timezone.utc))
    sb = _arc_sb(ev, verified=True)
    with tempfile.TemporaryDirectory() as d:
        db = str(Path(d)/'h.db'); h = ArbHistory(db, producer='scanner'); r = ScannerHistory(h)
        r.detected(False, [sb], [], 100.)                 # identity True
        r.detected(False, [], [sb], 101.)                 # nezmenené ceny, identita True -> dedup
        sb.identity_verified = False
        r.detected(False, [], [sb], 102.)                 # pre-filter False = wildcard, dedup
        sb.settlement = 'verified'
        r.detected(False, [], [sb], 103.)                 # iba settlement zmena -> snapshot, identity dedená True
        sb.identity_verified = True
        r.detected(False, [], [sb], 104.)                 # už bez zmeny -> dedup
        r.decided(False, [sb], [], 105.)
        h.close()
        with sqlite3.connect(db) as con:
            snaps = [_decode(row[0]) for row in con.execute(
                'select transitions.data from transitions join episodes on episodes.id=episode_id '
                'where episodes.since=100 order by transitions.id')]
            assert [(s['identity_verified'], s['settlement']) for s in snaps] == [
                (True, 'unverified'), (True, 'verified'), (True, 'verified')], snaps
            assert con.execute('select seen_count from episodes where since=100').fetchone() == (3,)


def test_fallback_keys_and_defaults():
    import sqlite3
    from .scanner_arb_history import ScannerHistory, _row
    from .inspector.arb_history import ArbHistory, group_key
    from .models import Event
    ev = Event('f:1', 'soccer', 'L', 'A', 'B', None)        # LIVE bez času štartu
    empty = _arc_sb(ev, key='empty'); empty.legs = []
    assert _row(empty)['event']['start'] is None
    partial = _arc_sb(ev, key='partial', trace=False)       # nohy bez natívnych polí
    with tempfile.TemporaryDirectory() as d:
        db = str(Path(d)/'h.db'); h = ArbHistory(db, producer='scanner'); r = ScannerHistory(h)
        r.detected(False, [], [empty, partial], 100.)
        r.detected(False, [], [NS(key='empty2', profit_pct=5., total_stake=100., event=ev, market='h2h',
                                  legs=[], identity_verified=False, klass='provisional',
                                  settlement='unverified')], 101.)
        h.close()
        with sqlite3.connect(db) as con:
            keys = [row[0] for row in con.execute('select key from episodes order by since')]
            assert keys == ['empty', 'partial', 'empty2'], keys
            for k in keys:
                assert not k.startswith('["fallback"'), k
            gks = [row[0] for row in con.execute('select group_key from episodes order by since')]
            assert gks[0] == group_key(_row(empty)) and gks[1] == group_key(_row(partial)), gks


def test_run_inheritance_and_wrapper_failsafe():
    import logging
    from .scanner_arb_history import ScannerHistory, HistorySink, detected as mdetected, decided as mdecided
    from .models import Event
    ev = Event('f:1', 'soccer', 'L', 'A', 'B', datetime.now(timezone.utc))
    with tempfile.TemporaryDirectory() as d:
        sink = HistorySink(str(Path(d)/'h.db'), str(Path(d)/'p.db'), 'run-x')
        assert ScannerHistory(sink).run == 'run-x'                    # #5 inherit
        try:
            ScannerHistory(sink, run='other')
        except ValueError:
            pass
        else:
            raise AssertionError('mismatch run musí byť ValueError')
        assert ScannerHistory(sink, run='run-x').run == 'run-x'
        sink.close()
    # #4: modulové wrappery izolujú chyby vstupu aj zlyhanie recordera.
    import surebet.scanner_arb_history as mod
    class Boom:
        def detected(self, *a): raise RuntimeError('boom')
        def decided(self, *a): raise RuntimeError('boom')
    old = mod._instance; mod._instance = Boom()
    try:
        with _capture_logs() as logs:
            mdetected(False, [], []); mdecided(False, [], [])
        assert len(logs) == 2 and all('HISTÓRIA NEZAPÍSANÁ' in m for m in logs), logs
    finally:
        mod._instance = old
    bad = _arc_sb(ev); bad.event = None
    # Chyba vstupu vnútri _apply sa propaguje; izoluje ju modulový wrapper (vyššie Boom).
    from .inspector.arb_history import ArbHistory
    with tempfile.TemporaryDirectory() as d:
        h = ArbHistory(str(Path(d)/'h.db'), producer='scanner'); r = ScannerHistory(h)
        try:
            r.detected(False, [], [bad], 100.)
        except AttributeError:
            pass
        else:
            raise AssertionError('_apply smie chybu vstupu propagovať vnútri; izoluje ju wrapper')
        h.close()


class _capture_logs:
    def __enter__(self):
        import logging as _lg
        self.msgs = []
        class H(_lg.Handler):
            def emit(self, record): self_ref.msgs.append(record.getMessage())
        self_ref = self
        self.handler = H(level=_lg.WARNING)
        _lg.getLogger('surebet.scanner_arb_history').addHandler(self.handler)
        _lg.getLogger('surebet.scanner_arb_history').setLevel(_lg.WARNING)
        return self.msgs
    def __exit__(self, *a):
        import logging as _lg
        _lg.getLogger('surebet.scanner_arb_history').removeHandler(self.handler)
        return False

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



def test_graceful_shutdown_interrupts_only_own_run():
    """Riadny quiesce uzavrie čakajúce epizódy vlastného behu ako interrupted; novší beh
    nechá aktívny, opakovanie je no-op a bez dokázaného drainu sa nič neprepíše."""
    import sqlite3
    from .scanner_arb_history import ScannerHistory, HistorySink, _SHUTDOWN_REASON
    from .models import Event
    ev = Event('f:1', 'soccer', 'L', 'A', 'B', datetime.now(timezone.utc))
    with tempfile.TemporaryDirectory() as d:
        db = str(Path(d)/'h.db')
        def rows():
            with sqlite3.connect(db) as con:
                return {r: (s, e, why) for r, s, e, why in con.execute(
                    "select run, state, ended, reason from episodes")}
        def ntrans():
            with sqlite3.connect(db) as con:
                return con.execute("select count(*) from transitions").fetchone()[0]
        old = HistorySink(db, str(Path(d)/'a.db'), 'run-a'); ra = ScannerHistory(old)
        ra.detected(False, [], [_arc_sb(ev)], 100.)
        ra.decided(False, [], [], 101.)                       # čaká na overenie → aktívna
        assert rows()['run-a'][0] == 'active'
        # Bez predchádzajúceho úspešného drainu nesmie interrupt ani sám drainovať.
        try:
            old.interrupt_run(_SHUTDOWN_REASON)
        except RuntimeError:
            pass
        else:
            raise AssertionError('bez dokázaného drainu sa nesmie prerušiť')
        assert rows()['run-a'][0] == 'active'
        new = HistorySink(db, str(Path(d)/'b.db'), 'run-b'); rb = ScannerHistory(new)
        rb.detected(False, [], [_arc_sb(ev)], 200.)
        rb.decided(False, [], [], 201.)                       # štartová recovery run-b prerušila run-a
        assert rows()['run-a'][0] == 'interrupted'
        assert rows()['run-b'][0] == 'active'
        assert old.drain() is True and new.drain() is True
        old.interrupt_run(_SHUTDOWN_REASON)                    # starý proces končí neskôr: novší beh nedotknutý
        assert rows()['run-b'][0] == 'active'
        new.interrupt_run(_SHUTDOWN_REASON)
        assert rows()['run-b'] == ('interrupted', 201., _SHUTDOWN_REASON), rows()
        before = ntrans()
        new.interrupt_run(_SHUTDOWN_REASON)                    # idempotentné
        assert ntrans() == before and len(rows()) == 2
        old.close(); new.close()


if __name__ == '__main__':
    run()
