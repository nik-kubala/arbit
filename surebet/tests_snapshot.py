"""PREMATCH: zdieľané ceny bez zdieľaných mutácií; súčasné čítanie cez dve projekcie."""
import json
import math
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

from . import arbitrage, matcher, publication
from .incremental import ArbMemo, signature
from .ingestion import bridge, vectors
from .ingestion.tests import APPLIED, Clock, OddsStore, delta, fix, snap, winner3
from .inspector.resolve import Stream, resolve_fixture


def _boundaries(group, sources, now):
    """Tá istá cena; čas môže prekročiť ľubovoľný počet hraníc aj ísť späť."""
    memo = ArbMemo()
    a, b = [events[0].markets for events in sources]
    for left, right in ((10., 20.), (50., 70.), (None, None), (1., 10.)):
        group.markets = a.retime(None if left is None else now + left).join(
            b.retime(None if right is None else now + right), False)
        for age in (None, 0., 15., 25.):
            for dt in (0., 1., 10., 20., 50., 70., 595., 700., 10., 0.):
                for t in (now + dt, math.nextafter(now + dt, math.inf)):
                    sigs = memo.signatures([group], t, age)
                    assert sigs == [signature(group, t, age)]
                    kw = dict(now=t, max_age_sec=age)
                    assert memo.find_surebets([group], **kw) == arbitrage.find_surebets([group], **kw)
            memo.sweep()
    assert not memo.failures


def _diagnostic(now):
    from itertools import combinations
    from .inspector import arb, confidence
    from .models import Resolution
    from .publication_tests import _duo, _fixture

    left, right = _duo().values()
    m = left.markets[0]
    left = replace(left, markets=(replace(m, max_age=10.),))
    memo = ArbMemo()

    def export(fx, book):
        store = OddsStore(Clock(now), identity_index=True)
        assert store.apply(snap([fx], now, book=book)).status == APPLIED
        [ev], _ = bridge.export(store, book, False, now)
        return ev

    a, b = export(left, 'AlphaSK'), export(right, 'BetaSK')
    c = export(_fixture('GammaSK', '3', 'Alpha One', 'Alpha Two', 2.1, 1.8), 'GammaSK')
    ids = a.id, b.id, c.id
    previous = a.markets['h2h']['home'][0]
    # Duplicitná cena: Gamma nahradí Alphu až PO hraničnom čase.
    for t, rel in ((0., 'same'), (5., 'same'), (5.01, 'same'), (6., 'swapped'),
                   (6., 'same'), (31., 'same'), (0., 'same')):
        pairs = tuple(confidence.Pair(x, y, 90, rel if b.id in (x, y) else 'same', 100, 100, 0, (), ())
                      for x, y in combinations(ids, 2))
        plan = confidence.Candidates([(ids, pairs)], {})
        options = dict(now=now + t, engine=memo)
        results = list(arb.ArbSearch._diagnostic_opps([[a], [b], [c]], Resolution([]), plan, options, 'v1'))
        if rel == 'swapped' or t == 31.:
            assert not results
            continue
        [(tip, rating, native)] = results
        assert tip.klass == 'provisional' and not tip.identity_verified and not tip.event.identity_proof
        assert tip.event.registry_revision == 'v1' and rating['score'] == 90
        winner = c if t > 5. else a
        leg = next(l for l in tip.legs if l.outcome == 'home')
        assert leg.quote is native[winner.id].markets['h2h']['home'][0]
    a = export(left, 'AlphaSK')
    [(tip, _, _)] = arb.ArbSearch._diagnostic_opps([[a], [b], [c]], Resolution([]), plan, options, 'v2')
    q = next(l.quote for l in tip.legs if l.bookmaker == 'AlphaSK')
    assert q is a.markets['h2h']['home'][0] and q.continuity != previous.continuity
    assert tip.event.registry_revision == 'v2' and not memo.failures


def _scanner_diagnostics():
    """Celý PREMATCH výstup vrátane poradia, s rovnakými objektmi v oboch rozdeleniach."""
    from datetime import datetime, timezone
    from unittest.mock import patch
    from . import main
    from .models import Event, SnapshotMarkets, Quote
    from .providers.bet365_pulsescore import LEAGUE_OF_FI

    now = 1700000000.

    def event(book, data, compact=True):
        meta = (book, '', book, 'prematch', None) if compact else None
        rows = {key: tuple((role, p, i % 2, key, str(i)) if compact else
                           (role, book, p, '', i % 2, book, str(i), None)
                           for i, (role, p) in enumerate(values)) for key, values in data.items()}
        m = SnapshotMarkets.native(rows, None, 1, (now + 5, now + 6), (now - 3, 0), meta)
        return Event(book, 'soccer', 'Cup', 'North', 'South', datetime.fromtimestamp(now, timezone.utc), m)

    a = event('TipsportCZ', {'h2h': [('away', 3.), ('home', 2.), ('away', 4.)],
                             'totals_2.5': [('over', 1.8)], 'empty': []})
    b = event('Bet365', {'h2h': [('home', 1.7), ('away', 2.2)], 'ah_+1.5': [('home', 2.)]}, False)
    c = event('Pinnacle', {'h2h': [('home', 2.), ('away', 3.)]})
    empty = event('Empty', {'empty': []})
    mixed = replace(a, markets={'h2h': {'home': [Quote('Other', 2.)]}})
    ab = replace(a, markets=a.markets.join(b.markets, True))
    ac = replace(a, markets=a.markets.join(c.markets, False))
    current, other = [ab, c, empty, mixed], [ac, b, empty, mixed]

    def outputs(events, alternative):
        with (patch.object(main, '_MDIFF', {'at': 0.}), patch.object(main, '_NEAR', {'at': 0.}),
              patch.object(main, 'merge_sources', return_value=alternative),
              patch.object(main.time, 'time', return_value=now), patch.dict(LEAGUE_OF_FI, {'Bet365': 'Cup'})):
            data = main._diag_run((now, [], events, False))
            data['books'] = main._book_stats(events)
            data['self'] = main._pair_stats(events, 'TipsportCZ', 'TipsportCZ')
            return data

    got = outputs(current, other)
    assert got['pairs']['soccer'] == {'events': 4, 'both': 1, 'markets': {'h2h': 1},
                                      'only_a': {'totals': 1}, 'only_b': {'ah': 1}}
    assert got['league_gaps']['gaps'] == [('Cup', 1)]
    assert got['match_diff']['other_joins'] and got['match_diff']['other_splits']
    assert got['ext_check']['Bet365']['h2h']['bad'] == 1
    assert all(ev.markets._view is None and ev.markets._mcache is None for ev in (a, b, c, ab, ac, empty))

    def plain(events):
        return [replace(e, markets=e.markets.mutable()) if type(e.markets) is SnapshotMarkets else e
                for e in events]

    assert json.dumps(got) == json.dumps(outputs(plain(current), plain(other)))
    # Zdieľané dáta po retime nie sú rovnaký kurz. Odpojený slovník však môže
    # obsahovať presne pôvodný kurz, iba z jedného trhu.
    held = a.markets['h2h']['home'][0]
    detached = replace(a, markets={'h2h': a.markets['h2h']})
    newer = replace(b, markets=b.markets.retime(now + 2))
    collision = event('Bet365', {'ah_1.5': [('away', 3.)], 'ah_+1.5': [('home', 2.)]})
    flipped = replace(a, markets=a.markets.join(collision.markets, True))
    nested = replace(c, markets=c.markets.join(ab.markets, True))
    for left, right in (([a, newer], [ab]), ([a, b], [ab, detached]), ([a, b, ab], [a, b]),
                        ([a, collision], [flipped]), ([ab, c], [nested])):
        assert outputs(left, right) == outputs(plain(left), plain(right))
    assert ab.markets['h2h']['home'][0] is held


def run():
    _scanner_diagnostics()
    clock = Clock(1000.)
    store = OddsStore(clock, identity_index=True)
    memo = {}
    sent, received = {}, {}

    def read(b):
        header, *rows = [json.loads(chunk) for chunk in vectors.encode(b, sent)]
        b = vectors.decode(header, rows, received)
        clock.t = b.at
        assert store.apply(b).status == APPLIED
        [s] = store.sources('BookA')
        r = resolve_fixture('f', [(Stream(s, True, ()), s.fixtures[0])], memo)
        [e], _ = bridge.export(store, 'BookA', False, b.at)
        return e, r, s.fixture_revisions['f']

    m0 = winner3('w', 2., 3., 4., confirmed_at=1000., type_id='native', note='unchanged',
                 observed_at=999., source_ts=998., transport='wire', max_age=60.,
                 extra={'native': ['x', {'value': 2.5}]})
    fx = fix('f', [m0], 1000.)
    a, r, v = read(snap([fx], 1000.))
    b, s, w = read(delta(1002., 2, 1))
    assert (r.deadline, s.deadline) == (1030., 1032.) and v == w
    assert a.markets.revision == b.markets.revision
    # Vek vážime každým kurzom vrátane rovnakých časov, nie množinou `updates`.
    from unittest.mock import patch
    from .main import _book_stats
    from .models import Quote
    mixed = replace(a, markets={'h2h': {'home': [Quote('BookA', 2., updated=970.),
                                                Quote('BookB', 2.)]}})
    both = replace(a, markets=b.markets.join(a.markets, False))
    with patch('surebet.main.time.time', return_value=1010.):
        assert _book_stats([mixed, both, b]) == {
            'BookA': {'quotes': 10, 'age_med': 10, 'age_p90': 40},
            'BookB': {'quotes': 1, 'age_med': None, 'age_p90': None},
        }
    m = b.markets.join(a.markets, True)
    barrier = Barrier(8)

    def access(i):
        barrier.wait()
        return (b.markets if i % 2 else m)['h2h']['home'][0]

    with ThreadPoolExecutor(8) as pool:
        quotes = list(pool.map(access, range(8)))
    q = quotes[0]
    assert all(x is q for x in quotes) and q.expires == 1032.
    assert m['h2h']['home'][1] is a.markets['h2h']['away'][0]
    assert m['h2h']['home'][1].expires == 1030.
    try:
        q.price = 9.
    except AttributeError:
        pass
    else:
        raise AssertionError('mutated shared price')
    try:
        m['h2h']['home'] = ()
    except TypeError:
        pass
    else:
        raise AssertionError('mutated shared outcomes')
    # Dva natívne trhy, rovnaký kanonický kľúč, rôzne TTL. Prvý nesmie prežiť v pamäti.
    from .ingestion.tests import RANGE, Market, Semantics, sel
    goals = Semantics(RANGE, 1, unit="goals")
    early = Market("mg", "Multigóly", (sel("a", 9.5, "0:0"),), semantics=goals, max_age=5.)
    late = Market("ex", "Presne", (sel("b", 9., "0:0"), sel("c", 4., "1:1")), semantics=goals)
    collision = OddsStore(clock, identity_index=True)
    assert collision.apply(snap([replace(fx, markets=(early, late))], 1000.)).status == APPLIED
    [original], _ = bridge.export(collision, 'BookA', False, clock())
    assert original.markets['range']['0:0'][0].price == 9.5
    joined = replace(original, markets=original.markets.join(a.markets, False))
    cache = ArbMemo()
    for t in (1005., 1005.01, 1005., 1006.):
        assert cache.signatures([joined], t, None) == [signature(joined, t, None)]
    # Rovnaký výsledok z dvoch natívnych trhov v dvoch pohľadoch. Poradie určuje index nohy.
    for left, right in ((1005., 1006.), (1007., 1005.), (1004., 1008.)):
        left_view = original.markets.retime(left)
        right_view = original.markets.retime(right)
        paired = replace(original, markets=left_view.join(right_view, False))
        assert cache.signatures([paired], 1005., 5.) == [signature(paired, 1005., 5.)]
    assert not cache.failures
    [later], _ = bridge.export(collision, 'BookA', False, 1006.)
    assert later.markets['range']['0:0'][0].price == 9.
    c, rc, z = read(delta(1003., 3, 2, market_confirmed=(('f', 'w', 1003.),)))
    [market] = rc.fixture.markets
    expected = replace(m0, confirmed_at=1003.)
    assert market == expected and market.extra == expected.extra
    assert r.fixture.markets[0].confirmed_at == 1000.
    assert z > w and b.markets.revision != c.markets.revision
    assert c.markets['h2h']['home'][0].updated == 1003. and q.updated == 1000.
    # Obnova jedného z dvoch trhov toho istého kľúča nesmie predĺžiť život druhého.
    stagger = OddsStore(clock, identity_index=True)
    pair = (replace(early, confirmed_at=1000.), replace(late, confirmed_at=1000., max_age=7.))
    assert stagger.apply(snap([replace(fx, markets=pair)], 1000.)).status == APPLIED
    [base], _ = bridge.export(stagger, 'BookA', False, 1000.)
    assert stagger.apply(delta(1003., 2, 1, market_confirmed=(('f', 'mg', 1003.),))).status == APPLIED
    [renewed], _ = bridge.export(stagger, 'BookA', False, 1003.)
    assert renewed.markets._data is base.markets._data
    before = base.markets['range']['0:0'][0]
    after = renewed.markets['range']
    assert (before.updated, before.expires) == (1000., 1005.)
    assert (after['0:0'][0].updated, after['0:0'][0].expires) == (1003., 1008.)
    assert (after['1:1'][0].updated, after['1:1'][0].expires) == (1000., 1007.)
    _boundaries(replace(renewed), [[renewed], [b]], 1000.)
    [expired], _ = bridge.export(stagger, 'BookA', False, math.nextafter(1007., math.inf))
    assert '1:1' not in expired.markets['range']
    refreshed = replace(fx, markets=(replace(fx.markets[0], confirmed_at=1004.),))
    d, _, k = read(delta(1004., 4, 3, fixtures=[refreshed]))
    assert k > z and k[1:] == ('e1', 4)
    assert d.markets['h2h']['home'][0].updated == 1004. and q.updated == 1000.
    e, _, j = read(snap([fx], 1005., epoch='e2'))
    assert j > k and j[1:] == ('e2', 1)
    assert e.markets['h2h']['home'][0].continuity != q.continuity
    from .main import _replace_quotes
    g = matcher._copy(b, snapshot=True)
    _replace_quotes(g, None, 'BookA')
    assert not g.markets['h2h']['home'] and b.markets['h2h']['home'][0] is q
    # Hybridný tieň si skladá vlastné skupiny mimo ostrého skenu.
    from .hybrid import apply
    [shadow] = matcher.merge_sources([[b], []])
    apply([shadow], now=clock(), dry=True, requests=False)
    shadow.markets['h2h']['home'].clear()
    assert b.markets['h2h']['home'][0] is q

    from .publication_tests import _duo, _case, NOW
    from .match_store import EvidenceSnapshot
    fixtures, evidence, *_ = _case(_duo())
    sources = []
    for book, fx in fixtures.items():
        lane = OddsStore(Clock(NOW), identity_index=True)
        assert lane.apply(snap([fx], NOW, book=book)).status == APPLIED
        sources.append(bridge.export(lane, book, False, NOW)[0])
    assert all(events[0].markets.single for events in sources)
    engine = ArbMemo()
    changed = EvidenceSnapshot(NOW, True, evidence.records, evidence.denied | {'unrelated-pair'})
    assert changed.revision != evidence.revision
    for registry in (evidence, evidence, changed):
        [group] = matcher.resolve_verified(sources, evidence=registry).confirmed
        assert group.registry_revision == registry.revision
        [tip] = engine.find_surebets([group], now=NOW)
        assert publication.validate(tip, registry, NOW) is None
    assert engine.hits == 1 and engine.misses == 2
    _boundaries(group, sources, NOW)
    _diagnostic(NOW)
    print('Snapshot, heartbeat, concurrent identity, registry and publication OK')
