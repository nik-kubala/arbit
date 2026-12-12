"""Filtrovanie uložených skupín ešte pred prvou stranou a stabilita pri súbežnom zápise."""
import tempfile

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


if __name__ == '__main__':
    run()
