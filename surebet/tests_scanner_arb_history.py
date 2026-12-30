"""Detekcia v Scanneri prežije odmietnutie, opakovanie skenu aj nový proces."""
import tempfile
import sqlite3
from contextlib import closing
from dataclasses import replace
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
    test_founder_flip_spool()
    test_founder_flip_markets_and_opposites()
    test_founder_flip_legacy_archive()
    test_founder_flip_requires_evidence()
    test_founder_flip_pending()
    test_founder_flip_revalidation_order()
    test_founder_flip_pending_both_frames()
    test_founder_flip_pending_parallel_runs()
    test_founder_flip_pending_opposites()
    test_founder_flip_pending_batch()
    test_founder_flip_pending_repeated_key()
    test_founder_flip_pending_limit()
    test_founder_flip_pending_snapshot()
    test_founder_flip_detected_on_disk()
    test_founder_flip_invalid_outcomes()
    test_founder_flip_search_markets()


def _founders():
    from . import publication_tests as pt
    return [pt._case(pt._duo(extra_founder=flip)) for flip in (False, True)]


def test_founder_flip_spool():
    """Jeden čas pre matcher, bránu, skeny a FIFO, vrátane pre-gate identity_verified=False."""
    from functools import partial
    from unittest import TestCase
    from unittest.mock import patch
    from . import publication, publication_tests as pt, scanner_arb_history as sah
    from .ingestion.refresh import STATUS_REFRESHED
    from .inspector import analytics_overview, arb_analytics, archive_browse, telegram_digest
    from .inspector.arb_history import ArbHistory, _decode, group_key

    a, b = _founders()
    assert a[3].home == b[3].away and a[3].id != b[3].id
    assert group_key(sah._row(a[4])) != group_key(sah._row(b[4]))
    first = pt.NOW + 1
    for scans in ((a, b), (a, b, a), (b, a, b)):
        at = first
        expected = group_key(sah._row(scans[0][4]))
        with tempfile.TemporaryDirectory() as d, _capture_logs(), patch.object(
                sah, "ArbHistory", partial(ArbHistory, clock=lambda: at)):
            path = Path(d) / 'history.db'
            sink = sah.HistorySink(path, Path(d) / 'spool.db', 'flip')
            r = sah.ScannerHistory(sink)
            assert r.can_admit_scan()
            with closing(sqlite3.connect(path)) as con, TestCase().assertLogs('surebet.inspector', 'ERROR'):
                con.execute('BEGIN IMMEDIATE')
                for i, (_, evidence, _, _, tip) in enumerate(scans):
                    at = first + i * 5
                    sb = replace(tip, identity_verified=False)
                    r.detected(False, [sb], [], at)
                    assert publication.validate(sb, evidence, at) is None
                    outcomes = {(l.bookmaker, l.quote.ref, l.quote.trace): dict(
                        started_at=at - .5, completed_at=at, status=STATUS_REFRESHED,
                        updated=l.updated, price=l.price) for l in sb.legs}
                    r.decided(False, [sb], [], at, outcomes=outcomes)
                assert con.execute('SELECT count(*) FROM episodes').fetchone() == (0,)
                batches = sink.queue.execute('SELECT batch FROM pending ORDER BY rowid').fetchall()
                assert len(batches) >= len(scans)
                con.rollback()
                assert r.drain() and sink.close()
                assert con.execute('SELECT batch_id FROM history_replays ORDER BY rowid').fetchall() == batches
                rows = con.execute('SELECT key,group_key,since,last,state,end_cause,publication_verified '
                                   'FROM episodes').fetchall()
                assert rows == [(expected, expected, first, at, 'active', None, 1)], rows
                assert con.execute('SELECT key,since,last,state FROM opps').fetchall() == [
                    (expected, first, at, 'active')]
                for key, gk, blob in con.execute('SELECT key,group_key,data FROM transitions'):
                    rec = _decode(blob)
                    assert key == gk == rec['key'] == group_key(rec) == expected
                    assert rec['event']['home'] == scans[0][3].home
                    if rec.get('revalidation'):
                        assert [(l['selection_id'], l['outcome']) for l in rec['revalidation']['post_refresh_legs']] == [
                            (l['selection_id'], l['outcome']) for l in rec['legs']]
                assert len(con.execute(archive_browse._GROUPS).fetchall()) == 1
            stats = arb_analytics.analytics(path)
            assert stats['episodes_total'] == stats['roi']['n'] == stats['pairs'][0]['episodes'] == 1
            assert stats['end_causes'] == {}
            assert analytics_overview._opportunities(path, first - 1, at + 1)['count'] == 1
            digest = telegram_digest.collect_window_opportunities(path, window_start=first - 1, window_end=at + 1)
            assert digest['detected'] == digest['unique'] == 1


def test_founder_flip_markets_and_opposites():
    """Tie isté hrubé natívne ID: dva opačné tipy sa nesmú zameniť ani pri súčasnom prehodení."""
    from .inspector.arb_history import ArbHistory, _decode
    from .scanner_arb_history import ScannerHistory
    a, b = (case[4] for case in _founders())
    # Zápis: trh a výsledky AlphaSK/BetaSK v poradí A, potom tá istá stávka v poradí B.
    cases = [
        ('h2h', 'home', 'away', 'h2h', 'away', 'home'),
        ('dc', '1X', 'X2', 'dc', 'X2', '1X'),
        ('margin', '1:', ':0', 'margin', ':-1', '0:'),
        ('home_totals_2.5', 'over', 'under', 'away_totals_2.5', 'over', 'under'),
        ('home_oddeven', 'odd', 'even', 'away_oddeven', 'odd', 'even'),
        ('home_range', '2:', ':1', 'away_range', '2:', ':1'),
        ('games_ah_0.0', 'home', 'away', 'games_ah_0.0', 'away', 'home'),
        ('ah_+1.5', 'home', 'away', 'ah_-1.5', 'away', 'home'),
        ('eh_-1.0', 'home', 'away', 'eh_+1.0', 'away', 'home'),
        ('ah_+2.5~ah_-1.5', 'home', 'away', 'ah_+1.5~ah_-2.5', 'away', 'home'),
        ('ah_+1.5=home~margin=:-2', 'home', ':-2', 'margin=2:~ah_-1.5=away', 'away', '2:'),
        ('x:h2h&totals_2.5', 'home+over', 'away+under', 'x:h2h&totals_2.5', 'away+over', 'home+under'),
        ('crossot_home', 'home', 'X2', 'crossot_away', 'away', '1X'),
        ('dnb_home', 'home', 'X2', 'dnb_away', 'away', '1X'),
    ]

    def tip(event, market, alpha, beta, profit):
        return replace(a, event=event, market=market, profit_pct=profit,
                       legs=[replace(l, outcome=o) for l, o in zip(a.legs, (alpha, beta), strict=True)])

    with tempfile.TemporaryDirectory() as d, closing(ArbHistory(str(Path(d)/'h.db'), producer='scanner')) as h:
        for i, (m, x, y, n, u, v) in enumerate(cases):
            r = ScannerHistory(h, run=str(i))
            r.detected(False, [tip(a.event, m, x, y, 5), tip(a.event, n, u, v, 7)], [], 100.)
            r.detected(False, [tip(b.event, n, u, v, 6), tip(b.event, m, x, y, 8)], [], 105.)
            rows = h._con.execute('SELECT since,last,first_profit,profit,latest_data FROM episodes '
                                  'WHERE run=? ORDER BY first_profit', (str(i),)).fetchall()
            assert [row[:4] for row in rows] == [(100., 105., 5., 6.), (100., 105., 7., 8.)], m
            assert [_decode(row[4])['market'] for row in rows] == [m, n]
            assert [tuple(l['outcome'] for l in _decode(row[4])['legs']) for row in rows] == [(x, y), (u, v)]

        # Rovnaký pôvodný kľúč pri zmene poradia teraz označuje opačné priradenie.
        r = ScannerHistory(h, 'replacement')
        r.detected(False, [a], [], 100.)
        r.detected(False, [replace(a, event=b.event)], [], 105.)
        rows = h._con.execute("SELECT since,state,end_cause FROM episodes WHERE run='replacement' "
                              "ORDER BY since").fetchall()
        assert rows == [(100., 'invalid', 'scan_combination_absent'), (105., 'active', None)]


def test_founder_flip_legacy_archive():
    """Oba staré kľúče sú legitímne: import opps, nový výskyt v poradí B, návrat po zániku."""
    import json
    from .inspector.arb_history import ArbHistory, group_key
    from .inspector.tests_history_migration import _pre_migration_db
    from .scanner_arb_history import ScannerHistory, _row
    a, b = (case[4] for case in _founders())
    key_a = ('["h2h","prematch",[["AlphaSK","prematch","home","1","AlphaSK-m1","AlphaSK-home"],'
             '["BetaSK","prematch","away","2","BetaSK-m1","BetaSK-away"]]]')
    key_b = ('["h2h","prematch",[["AlphaSK","prematch","away","1","AlphaSK-m1","AlphaSK-home"],'
             '["BetaSK","prematch","home","2","BetaSK-m1","BetaSK-away"]]]')
    with tempfile.TemporaryDirectory() as d:
        path = str(Path(d)/'h.db')
        _pre_migration_db(path)
        with closing(sqlite3.connect(path)) as con:
            for sb, key in ((a, key_a), (b, key_b)):
                rec = dict(_row(sb), key=key, state='invalid', active_since=10., last_seen=15., invalid_at=15.)
                assert group_key(rec) == key
                con.execute("INSERT INTO opps (lane,run,key,since,last,ended,state,verified,diagnostic,profit,best,data) "
                            "VALUES ('scanner','old',?,10,15,15,'invalid',0,1,5,5,?)", (key, json.dumps(rec)))
            con.commit()
        with closing(ArbHistory(path, producer='scanner')) as h:
            def legacy(db):
                return (db.execute("SELECT * FROM opps WHERE run='old' ORDER BY key").fetchall(),
                        db.execute("SELECT * FROM episodes WHERE run='old' ORDER BY key").fetchall(),
                        db.execute("SELECT * FROM transitions WHERE episode_id IN "
                                   "(SELECT id FROM episodes WHERE run='old') ORDER BY id").fetchall())
            before = legacy(h._con)
            assert [len(rows) for rows in before] == [2, 2, 2]
            r = ScannerHistory(h, 'new')
            for at, bets in ((20, [b]), (25, [a]), (30, []), (35, [a]), (40, [b]), (45, [])):
                r.detected(False, bets, [], at)
        with closing(ArbHistory(path, producer='scanner')) as h:
            assert legacy(h._con) == before
            rows = h._con.execute("SELECT key,group_key,since,last,end_cause FROM episodes "
                                  "WHERE run='new' ORDER BY since").fetchall()
            assert rows == [(key_b, key_b, 20., 30., 'scan_combination_absent'),
                            (key_a, key_a, 35., 45., 'scan_combination_absent')], rows
            assert h._con.execute('PRAGMA integrity_check').fetchone() == ('ok',)


def test_founder_flip_requires_evidence():
    """Bez dôkazu orientácie a pri rôznych výberoch ostáva presná pôvodná identita."""
    from .inspector.arb_history import ArbHistory
    from .scanner_arb_history import ScannerHistory
    a, b = (case[4] for case in _founders())
    with tempfile.TemporaryDirectory() as d, closing(ArbHistory(str(Path(d)/'h.db'), producer='scanner')) as h:
        changed = replace(b.legs[0], quote=NS(trace='prematch|BetaSK-m1|other', ref='2', expires=300))
        for i, (original, other) in enumerate((
                (a, replace(b, event=replace(b.event, identity_proof=None))),
                (a, replace(b, event=replace(b.event, identity_proof=NS(instance='unknown')))),
                (a, replace(b, event=replace(b.event, orient={b.event.id: 'same'}))),
                (a, replace(b, legs=[replace(l, quote=None) for l in b.legs])),
                (a, replace(b, legs=[changed, b.legs[1]])),
                (replace(a, market='ah_-1.5'), replace(b, market='ah_1.5')),
                (replace(a, market='ah_1.5'), replace(b, market='ah_-1.5')),
                (replace(a, market='home_totals_2.5'), replace(b, market='away_totals_-2.5')))):
            r = ScannerHistory(h, str(i))
            r.detected(False, [original], [], 10.)
            r.detected(False, [other], [], 15.)
            assert h._con.execute('SELECT since,state FROM episodes WHERE run=? ORDER BY since',
                                  (str(i),)).fetchall() == [(10., 'invalid'), (15., 'active')]


def test_founder_flip_pending():
    """Inspector už pozná aktuálne B, aj keď Scanner drží epizódu od A."""
    from .inspector.arb_history import ArbHistory
    from .inspector.tests_pending_active import T, _Hub, _pending, _search
    from .scanner_arb_history import ScannerHistory, _row
    a, b = (case[4] for case in _founders())
    with tempfile.TemporaryDirectory() as d, closing(ArbHistory(str(Path(d)/'h.db'), producer='scanner')) as h:
        r = ScannerHistory(h)
        r.detected(False, [a], [], T - 10)
        r.detected(False, [b], [], T - 5)
        r.decided(False, [], [], T - 5)
        search = _search(h, _Hub(_row(b)['legs']))
        assert [p['since'] for p in _pending(search)] == [T - 10]
        assert _pending(search, [_row(b)]) == []
        r.detected(False, [a], [], T - 2)
        r.decided(False, [], [], T - 2)
        assert _pending(search, [_row(a)]) == []


def test_founder_flip_pending_both_frames():
    """Aj predchádzajúci zakladateľ môže byť ešte v dráhe A alebo len v histórii."""
    from .inspector.tests_pending_active import T, _Hub, _pending, _search, _setup
    from .scanner_arb_history import ScannerHistory, _row
    a, b = (case[4] for case in _founders())
    for first, second in ((a, b), (b, a)):
        with tempfile.TemporaryDirectory() as d:
            sca, ins = _setup(d)
            with closing(sca), closing(ins):
                r = ScannerHistory(sca)
                search = _search(ins, _Hub(_row(first)['legs']))
                r.detected(False, [first], [], T - 10)
                r.detected(False, [second], [], T - 5)
                r.decided(False, [], [], T - 4)
                assert len(_pending(search)) == 1
                assert _pending(search, [_row(second)]) == []
                assert _pending(search, [_row(first)]) == []
                old = dict(_row(first), state='invalid', active_since=T - 310, last_seen=T - 300)
                assert ins.record('inspector', 'A', 'previous', old)
                assert _pending(search) == []
                r.detected(False, [first], [], T - 1)
                r.decided(False, [first], [], T)
                ins.clear(['A'])
                assert _pending(search, [_row(second)]) == []
                assert ins.record('inspector', 'B', 'previous', dict(old, **_row(second)))
                assert _pending(search) == []


def test_founder_flip_pending_parallel_runs():
    """Dva behy s rovnakým uloženým kľúčom: vyhráva najnovšia použiteľná karta."""
    from .inspector.arb_history import ArbHistory
    from .inspector.tests_pending_active import T, _Hub, _pending, _search
    from .scanner_arb_history import ScannerHistory, _row
    a, b = (case[4] for case in _founders())
    with tempfile.TemporaryDirectory() as d, closing(ArbHistory(str(Path(d)/'h.db'), producer='scanner')) as h:
        search = _search(h, _Hub(_row(a)['legs']))
        normal, flip = ScannerHistory(h, 'normal'), ScannerHistory(h, 'flip')
        normal.detected(False, [a], [], T - 9)
        flip.detected(False, [a], [], T - 8)
        flip.detected(False, [b], [], T - 6)
        flip.decided(False, [b], [], T - 5)
        assert [p['last_seen'] for p in _pending(search)] == [T - 5]
        normal.decided(False, [a], [], T - 4)
        assert [p['last_seen'] for p in _pending(search)] == [T - 4]
        assert _pending(search, [_row(b)]) == []
        assert len(_pending(search, [_row(replace(a, event=b.event))])) == 1
        normal.detected(False, [], [], T - 3)
        ScannerHistory(h, 'other').detected(False, [b], [], T - 1)
        assert [p['last_seen'] for p in _pending(search)] == [T - 1]
        assert _pending(search, [_row(a)]) == []

        # Pri súčte za celý zápas sa kľúč nemení ani pri inom zakladateľovi.
        neutral = replace(a, market='totals_2.5', legs=[
            replace(a.legs[0], outcome='over'), replace(a.legs[1], outcome='under')])
        total = ScannerHistory(h, 'total')
        total.detected(False, [neutral], [], T - 6)
        total.decided(False, [replace(neutral, event=b.event)], [], T)
        assert [p['market'] for p in _pending(search, [_row(neutral)])] == ['h2h']


def test_founder_flip_pending_opposites():
    """Pri hrubom ID sú A a prehodená opačná stávka textovo totožné. Rozhoduje aj zakladateľ."""
    from .inspector.tests_pending_active import T, _Hub, _pending, _search, _setup
    from .scanner_arb_history import ScannerHistory, _row
    a, b = (case[4] for case in _founders())
    ax, bx = replace(b, event=a.event, profit_pct=7), replace(a, event=b.event, profit_pct=7)
    with tempfile.TemporaryDirectory() as d:
        sca, ins = _setup(d)
        with closing(sca), closing(ins):
            r = ScannerHistory(sca)
            r.detected(False, [a, ax], [], T - 10)
            r.detected(False, [b, bx], [], T - 5)
            r.decided(False, [b, bx], [], T - 4)
            search = _search(ins, _Hub(_row(a)['legs']))
            assert sorted(round(p['profit']) for p in _pending(search)) == [5, 7]
            for tip, remaining in ((a, 7), (b, 7), (ax, 5), (bx, 5)):
                assert [round(p['profit']) for p in _pending(search, [_row(tip)])] == [remaining]
            missing = dict(_row(a), event={'live': False})
            assert len(_pending(search, [missing])) == 2
            for key, tip, remaining in (('old', a, [7]), ('opposite', bx, [])):
                rec = dict(_row(tip), key=key, state='invalid', active_since=T - 30, last_seen=T - 5)
                assert ins.record('inspector', 'A', 'known', rec)
                assert [round(p['profit']) for p in _pending(search)] == remaining

            # Súbežný beh začal až v poradí B: jeho opačný tip má rovnaký uložený
            # kľúč ako otočený tip prvého behu. Vylúčenie sa viaže na konkrétny tip.
            ins.clear(['A'])
            r.detected(False, [b], [], T - 3)
            ScannerHistory(sca, 'parallel').detected(False, [bx], [], T - 2)
            for tip, remaining in ((a, 7), (b, 7), (bx, 5)):
                assert [round(p['profit']) for p in _pending(search, [_row(tip)])] == [remaining]
                assert ins.record('inspector', 'A', 'known', dict(_row(tip), active_since=T - 4, last_seen=T))
                assert [round(p['profit']) for p in _pending(search)] == [remaining]
                ins.clear(['A'])


def test_founder_flip_pending_batch():
    """Žiadne čítanie detailu na kartu, žiadne dekódovanie celej histórie pri kolízii."""
    from contextlib import contextmanager
    from unittest.mock import patch
    from .inspector import arb_history as ah
    from .inspector.tests_pending_active import T, _Hub, _pending, _search, _setup, _legs, _rec
    from .scanner_arb_history import ScannerHistory, _row
    a, b = (case[4] for case in _founders())
    with tempfile.TemporaryDirectory() as d:
        sca, ins = _setup(d)
        with closing(sca), closing(ins):
            r = ScannerHistory(sca)
            tips = [replace(a, market=f'ah_+{i}.5') for i in range(1, 21)]
            r.detected(False, tips, [], T - 10)
            r.decided(False, [replace(b, market=f'ah_-{i}.5') for i in range(1, 21)], [], T - 5)
            assert ins.write([('A', 'known', dict(_row(tip), key=f'k{i}', active_since=T - 12, last_seen=T - 6), {})
                              for i, tip in enumerate(tips)])
            search = _search(ins, _Hub(_row(a)['legs']))
            statements, snapshot, decode = [], ins._read_snapshot, ah._safe_decode
            ticks = reads = decodes = 0

            @contextmanager
            def trace():
                nonlocal reads, ticks
                def progress():
                    nonlocal ticks
                    ticks += 1
                    return 0
                with snapshot() as con:
                    reads += 1
                    assert con is not ins._con and con.in_transaction
                    con.set_trace_callback(statements.append)
                    con.set_progress_handler(progress, 100)
                    try:
                        yield con
                    finally:
                        con.set_progress_handler(None, 0)
                        con.set_trace_callback(None)

            def counted(blob):
                nonlocal decodes
                assert not search._lock.locked() and not ins._lock._is_owned()
                decodes += 1
                return decode(blob)

            def measure():
                nonlocal ticks, reads, decodes
                statements.clear()
                ticks = reads = decodes = 0
                ins._con.execute('ANALYZE')
                with patch.object(ins, '_read_snapshot', trace), patch.object(ah, '_safe_decode', counted):
                    assert _pending(search) == []
                assert reads == 1 and len(statements) <= 2 and decodes <= 40, (reads, len(statements), decodes)
                return ticks

            initial = measure()
            assert ins.write([('B', 'noise', _rec(key=f'n{i}', legs=_legs(i), since=T - 10, last=T - 8), {})
                              for i in range(500)] + [
                ('A', 'expired', dict(_row(tips[0]), key=f'e{i}', active_since=T - 350, last_seen=T - 301), {})
                for i in range(500)])
            assert measure() <= 3 * initial + 10
            # Opakovaný dôkaz rovnakého zakladateľa netreba čítať z každého súhrnu.
            assert ins.write([('A', 'repeat', dict(_row(tips[0]), key=f'r{i}', active_since=T - 35, last_seen=T - 3), {})
                              for i in range(500)])
            measure()
            # Pri obyčajnom kľúči bez otočenia stačí prítomnosť Inspectora, aj keď
            # sa jeho ceny v histórii líšia. Rozbaliť sa má len nový kandidát.
            assert sca.record('scanner', 'scanner', 'plain', _rec(key='plain', legs=_legs(901), since=T - 30, last=T))
            assert ins.write([('A', 'plain', _rec(key=f'p{i}', legs=_legs(901), since=T - 30, last=T - 1,
                                                  label=f'variant-{i}'), {}) for i in range(500)])
            decodes = 0
            with patch.object(ah, '_safe_decode', counted):
                assert _pending(search) == []
            assert decodes <= 41, decodes


def test_founder_flip_pending_repeated_key():
    """Otočenie až za dvoma dávkami vysvetlí starý kľúč. Cudzí zakladateľ patrí opačnému tipu."""
    from unittest.mock import patch
    from .inspector import arb_history as ah
    from .inspector.tests_pending_active import T, _Hub, _legs, _pending, _rec, _search, _setup
    from .scanner_arb_history import ScannerHistory, _row
    a, b = (case[4] for case in _founders())
    bx = replace(a, event=b.event, profit_pct=7)
    with tempfile.TemporaryDirectory() as d:
        sca, ins = _setup(d)
        with closing(sca), closing(ins):
            r = ScannerHistory(sca, 'flip')
            r.detected(False, [a], [], T - 15)
            r.decided(False, [b], [], T - 10)
            key, = r.rows[False]
            def same(tip, at):
                return dict(_row(tip), key=key, state='active', active_since=T - 20, last_seen=at)
            assert sca.write([('scanner', f'run{i}', same(a, T - 5), {}) for i in range(401)])
            assert sca.record('scanner', 'scanner', 'opposite', same(bx, T - 12))
            older = _rec(key='older', legs=_legs(900), since=T - 35, last=T - 30)
            assert sca.record('scanner', 'scanner', 'other', older)
            s = _search(ins, _Hub(_row(a)['legs'] + older['legs']))
            for tip in (a, b):
                assert [round(p['profit']) for p in _pending(s, [_row(tip)])] == [7, 4]
            assert ins.write([('A', 'known', dict(_row(b), key=f'k{i}', active_since=T - 30, last_seen=T - 9), {})
                              for i in range(500)])
            # Aj 500 rovnakých nezhôd pre druhý kľúč, potom iný platný dôkaz na jeho konci.
            assert ins.write([('B', 'known', dict(_row(a), key=f'a{i}', active_since=T - 30, last_seen=T - 7), {})
                              for i in range(500)])
            ins._con.execute('ANALYZE')
            summaries, decode = 0, ah._safe_decode
            def count(data):
                nonlocal summaries
                rec = decode(data)
                if 'key' not in rec:
                    summaries += 1
                return rec
            with patch.object(ah, '_safe_decode', count):
                assert [round(p['profit']) for p in _pending(s)] == [7, 4]
            assert summaries <= 2, summaries
            assert ins.record('inspector', 'A', 'other', dict(_row(bx), active_since=T - 4, last_seen=T))
            assert [p['key'] for p in _pending(s)] == ['older']


def test_founder_flip_pending_limit():
    """V oboch smeroch: 200 známych otočení nesmie zatieniť staršiu 201. kartu."""
    from .inspector.arb import ArbSearch
    from .inspector.tests_pending_active import T, _Hub, _legs, _pending, _rec, _search, _setup
    from .scanner_arb_history import ScannerHistory, _row
    a, b = (case[4] for case in _founders())
    for first, second in ((a, b), (b, a)):
        with tempfile.TemporaryDirectory() as d:
            sca, ins = _setup(d)
            with closing(sca), closing(ins):
                initial = [replace(first, market=f'ah_+{i}.5') for i in range(1, 201)]
                observed = [replace(second, market=f'ah_-{i}.5') for i in range(1, 201)]
                r = ScannerHistory(sca, 'flip')
                r.detected(False, initial, [], T - 10)
                r.decided(False, observed, [], T - 5)
                older = _rec(key='older', legs=_legs(900), since=T - 35, last=T - 30)
                assert sca.record('scanner', 'scanner', 'other', older)
                s = _search(ins, _Hub(_row(first)['legs'] + older['legs']))
                assert len(_pending(s)) == 200
                for tips in (observed, initial):
                    known = [dict(_row(tip), key=f'k{i}', state='invalid', active_since=T - 310, last_seen=T - 300)
                             for i, tip in enumerate(tips)]
                    assert [p['key'] for p in _pending(s, known)] == ['older']
                    s.lanes['A'].opps = {o['key']: o for o in known}
                    assert [p['key'] for p in ArbSearch.pending_view(s)['pending']] == ['older']
                    s.lanes['A'].opps.clear()
                    assert ins.write([('A' if i % 2 else 'B', 'prior', o, {}) for i, o in enumerate(known)])
                    ins._con.execute('ANALYZE')
                    assert [p['key'] for p in ArbSearch.pending_view(s)['pending']] == ['older']
                    ins.clear(['A', 'B'])


def test_founder_flip_pending_snapshot():
    """Zápis po otvorení snímky nezmení poradie známych skupín uprostred čítania."""
    from unittest.mock import patch
    from .inspector import arb_history as ah
    from .inspector.tests_pending_active import T, _Hub, _pending, _search, _setup
    from .scanner_arb_history import ScannerHistory, _row
    a, b = (case[4] for case in _founders())
    with tempfile.TemporaryDirectory() as d:
        sca, ins = _setup(d)
        with closing(sca), closing(ins):
            r = ScannerHistory(sca, 'flip')
            r.detected(False, [a], [], T - 10)
            r.decided(False, [b], [], T - 5)
            s = _search(ins, _Hub(_row(a)['legs']))
            original, commits = ah._safe_decode, []
            def commit_during_read(data):
                if not commits:
                    rec = dict(_row(b), active_since=T - 8, last_seen=T - 3)
                    commits.append(ins.record('inspector', 'A', 'other', rec))
                return original(data)
            with patch.object(ah, '_safe_decode', commit_during_read):
                assert len(_pending(s)) == 1
            assert commits == [True] and not ins._con.in_transaction
            assert _pending(s) == []


def test_founder_flip_detected_on_disk():
    """Pád pred decided: poradie už vidí aj druhé spojenie, predchádzajúca publikácia sa nepredĺži."""
    from .inspector.arb_history import ArbHistory, group_key
    from .inspector.tests_pending_active import T, _Hub, _pending, _search, _setup
    from .scanner_arb_history import ScannerHistory, _row
    a, b = (case[4] for case in _founders())
    with tempfile.TemporaryDirectory() as d:
        sca, ins = _setup(d)
        with closing(sca), closing(ins):
            r = ScannerHistory(sca, 'prior')
            r.decided(False, [a], [], T - 20)
            r.detected(False, [b], [], T - 5)
            row, = ins.active_records('scanner', 'scanner', since_last=T - 300)
            assert row['rec'].get('observed_group_key') == group_key(_row(b))
            assert row['last_seen'] == row['since'] == T - 20
            assert row['rec']['publication_verified'] is True
            assert ins._con.execute('SELECT count(*) FROM transitions').fetchone() == (1,)
            assert _pending(_search(ins, _Hub(_row(a)['legs'])), [_row(b)]) == []
            path = sca.path
        with closing(ArbHistory(path, producer='scanner', clock=lambda: T)) as h:
            ScannerHistory(h, 'restart').detected(False, [b], [], T)
            assert h._con.execute('SELECT run,state,group_key FROM episodes ORDER BY id').fetchall() == [
                ('prior', 'interrupted', group_key(_row(a))), ('restart', 'active', group_key(_row(b)))]


def test_founder_flip_invalid_outcomes():
    """Neznámy výsledok nie je symetrický len preto, že ho swap vráti nezmenený."""
    from .inspector.arb_history import ArbHistory
    from .scanner_arb_history import ScannerHistory
    a, b = (case[4] for case in _founders())
    combo = 'x:h2h&totals_2.5'
    with tempfile.TemporaryDirectory() as d, closing(ArbHistory(str(Path(d)/'h.db'), producer='scanner')) as h:
        for market, bad, old, new in (
                ('margin', '01:02', '1:', ':-1'), ('margin', 'bogus', '1:', ':-1'),
                (combo, 'home', 'home+over', 'away+over'), (combo, 'bogus+under', 'home+over', 'away+over'),
                (combo, 'draw+bogus', 'home+over', 'away+over'), (combo, 'home+over+yes', 'home+over', 'away+over')):
            r = ScannerHistory(h, bad)
            for at, event, result in ((10., a.event, old), (15., b.event, new)):
                tip = replace(a, event=event, market=market, legs=[
                    replace(a.legs[0], outcome=bad), replace(a.legs[1], outcome=result)])
                r.detected(False, [tip], [], at)
            assert h._con.execute('SELECT since,state FROM episodes WHERE run=? ORDER BY since', (bad,)).fetchall() == [
                (10., 'invalid'), (15., 'active')], bad


def test_founder_flip_search_markets():
    """Formát a poradie nôh párov aj intervalov určí samotné vyhľadávanie."""
    from .arbitrage import find_surebets
    from .inspector.arb_history import ArbHistory
    from .publication_tests import NOW
    from .scanner_arb_history import ScannerHistory
    a, b = (case[4] for case in _founders())

    def find(tip, first, second):
        markets = {}
        for leg, (key, role) in zip(tip.legs, (first, second), strict=True):
            markets.setdefault(key, {})[role] = [leg.quote]
        result, = find_surebets([replace(tip.event, markets=markets)], now=NOW)
        return result

    with tempfile.TemporaryDirectory() as d, closing(ArbHistory(str(Path(d)/'h.db'), producer='scanner')) as h:
        for x, y in (
                (find(a, ('ah_+2.5', 'home'), ('ah_-1.5', 'away')),
                 find(b, ('ah_+1.5', 'home'), ('ah_-2.5', 'away'))),
                (find(a, ('ah_+1.5', 'home'), ('margin', ':-2')),
                 find(b, ('margin', '2:'), ('ah_-1.5', 'away')))):
            assert x.market != y.market and '~' in x.market and '~' in y.market
            for first, second in ((x, y), (y, x)):
                r = ScannerHistory(h, first.market)
                for i, tip in enumerate((first, second, first)):
                    r.detected(False, [tip], [], NOW + i)
                    r.decided(False, [tip], [], NOW + i)
                assert h._con.execute('SELECT since,last,state FROM episodes WHERE run=?', (first.market,)).fetchall() == [
                    (NOW, NOW + 2, 'active')]


def test_founder_flip_revalidation_order():
    """Prehodené poradie nôh nesmie zahodiť dôkaz nezmeneného kurzu ani ho preniesť na nový."""
    from .ingestion.refresh import STATUS_REFRESHED
    from .inspector.arb_history import ArbHistory
    from .scanner_arb_history import ScannerHistory
    a, b = (case[4] for case in _founders())
    with tempfile.TemporaryDirectory() as d, closing(ArbHistory(str(Path(d)/'h.db'), producer='scanner')) as h:
        r = ScannerHistory(h)
        outcomes = {(l.bookmaker, l.quote.ref, l.quote.trace): dict(
            started_at=99., completed_at=100., status=STATUS_REFRESHED, updated=l.updated, price=l.price)
                    for l in a.legs}
        r.decided(False, [a], [], 100., outcomes=outcomes)
        r.detected(False, [b], [], 105.)
        r.decided(False, [b], [], 106., outcomes={})
        row, = r.rows[False].values()
        assert row.get('revalidation', {}).get('status') == 'confirmed'
        assert [leg['selection_id'] for leg in row['revalidation']['post_refresh_legs']] == [
            leg['selection_id'] for leg in row['legs']]
        b.legs[0].updated += 1
        r.decided(False, [b], [], 111., outcomes={})
        row, = r.rows[False].values()
        assert 'revalidation' not in row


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
