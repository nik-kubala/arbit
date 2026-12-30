"""Filtrovanie uložených skupín ešte pred prvou stranou a stabilita pri súbežnom zápise."""
import tempfile
from contextlib import closing

from .tests_arb_history import ArbHistory, META, _Clock, _db, _rec


def run():
    from .archive_browse import ArchiveBrowse, CursorExpired
    with tempfile.TemporaryDirectory() as tmp:
        h = ArbHistory(_db(tmp), clock=_Clock())
        clock = _Clock(500.)
        browse = ArchiveBrowse(clock=clock, monotonic=clock)
        rows = []
        for i in range(45):
            r = _rec(key=f'row{i}', market=f'm{i}', since=101+i, last=150+i, profit=i % 4,
                     state='invalid' if i < 21 else 'active')
            r['event'].update(sport='soccer' if i < 21 else 'volleyball', start=1000+i)
            if i == 19:
                r['legs'][0]['bookmaker'] = 'Stake'
            rows.append(r)
        h.write([('A', 'r', r, META) for r in rows])
        query = {'sports':'soccer,tennis', 'exclude_books':'Stake', 'min_profit':'0', 'max_profit':'3',
                 'state':'ended', 'sort':'roi','limit':'7'}
        page = browse.page(h, query)
        expect = sorted((i for i in range(21) if i != 19), key=lambda i: (-(i % 4), i+1))
        seen = []
        while True:
            assert page['total'] == 20
            seen.extend(r['key'] for r in page['rows'])
            if not page['next_cursor']:
                break
            if not seen[7:]:
                h.write([('A','r',_rec(market='new',key='new',state='invalid',profit=3),META)])
            page = browse.page(h, {**query, 'cursor':page['next_cursor']})
        assert seen == [f'row{i}' for i in expect], seen
        q = {'sort':'roi','limit':'3'}
        p = browse.page(h,q); cursor = p['next_cursor']
        old = next(r for r in rows if r['key']=='row44')
        h.write([('A','r',{**old,'last_seen':300.,'profit':99.},META)])
        rest = []
        while p['next_cursor']:
            p = browse.page(h,{**q,'cursor':p['next_cursor']}); rest.extend(p['rows'])
        projected = next(r for r in rest if r['key']=='row44')
        assert projected['profit']==0 and projected['episodes'][0]['latest']['legs'][0]['stake']==50
        assert browse.page(h,q)['rows'][0]['key']=='row44'
        clock.t += 601
        try: browse.page(h, {**q,'cursor':cursor})
        except CursorExpired: pass
        else: raise AssertionError('expired cursor accepted')
        # Nová stránka po explicitnom clear nesmie z cache ukázať vymazané údaje.
        cursor = browse.page(h, q)['next_cursor']
        h.clear(['A'])
        try:
            browse.page(h, {**q, 'cursor': cursor})
        except CursorExpired:
            pass
        else:
            raise AssertionError('clear returned archived data from cache')
        h.close()
    test_representative_filters_and_sort_clocks()
    test_unknown_numbers_and_missing_archive()
    test_search_across_episodes_before_pagination()
    test_phase_end_kind_and_bookmaker()
    test_active_groups_keep_history_and_skip_closed_groups()
    test_capacity_rejects_wide_then_narrows_and_continues()


def test_active_groups_keep_history_and_skip_closed_groups():
    from .archive_browse import ArchiveBrowse
    with closing(ArbHistory(':memory:')) as db:
        rows = [
            _rec(key='old', market='A', state='invalid', since=10, last=12, profit=50),
            _rec(key='other', market='B', profit=3),
            _rec(key='tie', market='A', last=110, profit=7),
            _rec(key='current', market='A', last=110, profit=3),
            _rec(key='later', market='A', state='invalid', since=120, last=130, profit=80),
        ]
        rows[0]['event']['league'] = 'Zimný pohár'
        rows[1]['event']['sport'] = 'tennis'
        rows.extend(_rec(key=f'old{i}', market=f'm{i}', state='invalid') for i in range(128))
        assert db.write([('A', 'r', r, META) for r in rows])
        browse = ArchiveBrowse(clock=lambda: 200)

        # Relatívna práca SQLite na rovnakom archíve, bez závislosti od rýchlosti stroja.
        def measured(q):
            ticks = 0

            def progress():
                nonlocal ticks
                ticks += 1
                return 0

            db._con.set_progress_handler(progress, 100)
            try:
                return browse.page(db, q), ticks
            finally:
                db._con.set_progress_handler(None, 0)

        all_groups, all_steps = measured({'limit': '1'})
        assert all_groups['total'] == 130
        q = {'state': 'active', 'limit': '1'}
        page, active_steps = measured(q)
        assert page['total'] == 2 and page['sports'] == {'soccer': 1, 'tennis': 1}
        card, = page['rows']
        assert (card['key'], card['profit'], card['episodes_total']) == ('current', 3, 4)
        assert (card['since'], card['first_profit'], card['best_profit']) == (10, 50, 80)
        second = browse.page(db, {**q, 'cursor': page['next_cursor']})
        assert [r['key'] for r in second['rows']] == ['other'] and second['next_cursor'] is None
        assert browse.page(db, {**q, 'q': 'zimný'})['rows'] == [card]
        assert browse.page(db, {**q, 'min_profit': '5'})['total'] == 0
        assert browse.page(db, {**q, 'end_kind': 'interrupted'})['total'] == 0
        tennis = browse.page(db, {**q, 'sports': 'tennis'})
        assert tennis['rows'] == second['rows'] and tennis['sports'] == page['sports']
        # Rovnaké karty aj poradie športov ako pri filtrovaní až po výbere reprezentanta.
        reference = browse.page(db, {'end_kind': 'active'})
        assert reference['rows'] == [card, *second['rows']]
        assert list(reference['sports'].items()) == list(page['sports'].items())
        assert 0 < active_steps * 3 < all_steps, (active_steps, all_steps)


def test_search_across_episodes_before_pagination():
    from .archive_browse import ArchiveBrowse
    with tempfile.TemporaryDirectory() as tmp:
        db = ArbHistory(_db(tmp))
        old = _rec(key='first', market='A', state='invalid', since=10, last=12, profit=50)
        current = _rec(key='first', market='A', since=20, last=22, profit=3)
        second = _rec(key='second', market='B', state='invalid', since=20, last=22, profit=2)
        other = _rec(key='other', market='C', since=20, last=22, profit=99)
        old['event']['league'] = second['event']['league'] = 'Žilina 100% CUP'
        db.write([('A', 'r', r, META) for r in (old, current, second, other)])
        browser = ArchiveBrowse()
        q = {'q': ' ŽILINA 100% ', 'limit': '1'}
        first = browser.page(db, q)
        assert first['total'] == 2
        assert [(r['key'], r['state'], r['profit']) for r in first['rows']] == [('first', 'active', 3)]
        cursor = first['next_cursor']
        assert [r['key'] for r in browser.page(db, {**q, 'cursor': cursor})['rows']] == ['second']
        assert browser.page(db, {'q': 'žilina 100_'})['total'] == 0
        try:
            browser.page(db, {**q, 'cursor': cursor, 'q': 'other'})
        except ValueError as exc:
            assert str(exc) == 'cursor'
        else:
            raise AssertionError('cursor accepted with different search')
        db.close()


def test_phase_end_kind_and_bookmaker():
    from .archive_browse import ArchiveBrowse
    with tempfile.TemporaryDirectory() as tmp:
        db = ArbHistory(_db(tmp))
        rows = [
            _rec(key='expired', market='A', state='invalid', end_kind='expired'),
            _rec(key='live', market='B', state='interrupted', live=True),
            _rec(key='active', market='C'),
        ]
        db.write([('A', 'r', r, META) for r in rows])
        browser = ArchiveBrowse()
        def ids(**q):
            return [r['key'] for r in browser.page(db, q)['rows']]
        assert ids(state='ended', live='prematch', end_kind='expired', bookmaker='FortunaSK') == ['expired']
        assert ids(state='interrupted', live='live') == ['live']
        assert ids(state='invalid') == ['expired']
        assert ids(end_kind='interrupted') == ['live']
        assert ids(end_kind='active') == ['active']
        assert ids(state='ended', bookmaker='NikeSK') == []
        assert ids(state='ended', live='live', end_kind='expired') == []
        db.close()


def test_representative_filters_and_sort_clocks():
    from .archive_browse import ArchiveBrowse
    with tempfile.TemporaryDirectory() as tmp:
        db = ArbHistory(_db(tmp))
        # A má starší ukončený výskyt s 80 %; túto hodnotu nesmie použiť ROI filter.
        old = _rec(key='A', market='A', state='invalid', since=10, last=12, profit=80)
        a = _rec(key='A', market='A', since=100, last=110, profit=2)
        b = _rec(key='B', market='B', state='invalid', since=30, last=70, profit=3)
        c = _rec(key='C', market='C', since=197, last=198, profit=None)
        for r, start in ((old, 700), (a, 420), (b, 320), (c, None)):
            r['event']['start'] = start
            db.write([('A', 'r', r, META)])
        browser = ArchiveBrowse(clock=lambda: 200)

        def ids(**filters):
            return [r['key'] for r in browser.page(db, filters)['rows']]

        assert ids(min_profit='5') == []
        assert ids(sort='start') == ['B', 'A', 'C']
        assert ids(sort='newest') == ['C', 'B', 'A']
        assert ids(sort='longest') == ['A', 'B', 'C']
        assert ids(sort='shortest') == ['C', 'B', 'A']
        assert ids(sort='roi') == ['B', 'A', 'C']
        db.close()


def test_unknown_numbers_and_missing_archive():
    from pathlib import Path
    from .archive_browse import ArchiveBrowse, CursorExpired
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(_db(tmp))
        db = ArbHistory(path)
        bad = _rec(key='bad', market='bad', profit=float('inf'))
        bad['event']['start'] = True
        good = _rec(key='good', market='good')
        good['event']['start'] = 5
        db.write([('A', 'r', r, META) for r in (bad, good)])
        browse = ArchiveBrowse()
        q = {'sort': 'start', 'limit': '1'}
        page = browse.page(db, q)
        assert page['rows'][0]['key'] == 'good'
        q['cursor'] = page['next_cursor']
        row = browse.page(db, q)['rows'][0]
        assert row['key'] == 'bad' and row['profit'] is None
        assert browse.page(db, {'min_profit': '0'})['total'] == 1
        path.parent.rename(path.parent.with_name('offline'))
        try:
            browse.page(db, q)
        except CursorExpired:
            pass
        else:
            raise AssertionError('missing archive returned cached rows')
        finally:
            path.parent.with_name('offline').rename(path.parent)
            db.close()


def test_capacity_rejects_wide_then_narrows_and_continues():
    from .archive_browse import ArchiveBrowse, BrowseCapacity
    # Strop medzi zúženou (4 167 B) a širokou (12 501 B) snímkou tohto fixture-u.
    class Small(ArchiveBrowse):
        MAX_BYTES = 8_000
    assert Small.MAX_BYTES < ArchiveBrowse.MAX_BYTES      # produkčná hranica zostáva nedotknutá
    with tempfile.TemporaryDirectory() as tmp:
        db = ArbHistory(_db(tmp), clock=_Clock())
        rows = []
        for i in range(9):
            rec = _rec(key=f'k{i}', market=f'm{i}', since=1000+i, last=1100+i, profit=float(i+1))
            rec['event'].update(sport=('soccer', 'tennis', 'hockey')[i//3], start=5000+i)
            rows.append(rec)
        assert db.write([('A', 'r', rec, META) for rec in rows])
        browse = Small(clock=lambda: 1_700_000_000.0)
        narrow = {'sports': 'tennis', 'limit': '2'}
        # Široký kurzorless výpis prekročí strop: odmietnutie, nie tichá skrátená strana.
        try:
            browse.page(db, {'limit': '2'})
        except BrowseCapacity as exc:
            assert str(exc) == 'snapshot_too_large'
        else:
            raise AssertionError('oversized snapshot was not rejected')
        # Zúženie na šport sa zmestí; kurzor patrí zúženej snímke a vráti presne zvyšok.
        first = browse.page(db, narrow)
        assert (first['total'], len(first['rows'])) == (3, 2)
        assert [r['key'] for r in first['rows']] == ['k5', 'k4']
        second = browse.page(db, {**narrow, 'cursor': first['next_cursor']})
        assert [r['key'] for r in second['rows']] == ['k3']
        assert (second['total'], second['next_cursor'], second['as_of']) == (3, None, first['as_of'])
        assert {r['sport'] for r in first['rows'] + second['rows']} == {'tennis'}
        db.close()


if __name__ == '__main__':
    run()
