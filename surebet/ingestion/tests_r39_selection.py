"""Offline native receipt deltas: market age and exact selection age are independent."""
import json
import unittest
from dataclasses import replace

from . import contract as c, vectors, wire, refresh
from .tests import BatchBuilder, Clock, Item, OddsStore, OK, fix, market_times, winner3


def fixture(*times):
    m = winner3('m', 2.1, 3.4, 3.6, confirmed_at=min(times))
    sels = tuple(replace(s, extra={'confirmed_at': at}) for s, at in zip(m.selections, times))
    return fix('f', [replace(m, selections=sels)], max(times), start=4600.)


def item(fx):
    return Item('f', 'same', fx.confirmed_at, lambda: fx, market_times(fx), fx)


def stamps(store):
    f, = store.changes('TipsportSK', 'prematch').fixtures
    return tuple(s.extra['confirmed_at'] for s in f.markets[0].selections)


class Receipts(unittest.TestCase):
    def setUp(self):
        self.clock = Clock(1010.)
        self.bb = BatchBuilder('TipsportSK', 'prematch', self.clock)
        self.gw = OddsStore(self.clock)
        self.a = self.bb.build([item(fixture(1000., 1000., 1004.))], OK)
        self.b = self.bb.build([item(fixture(1000., 1002., 1004.))], OK)
        self.gw.apply(self.a)

    def test_partial_and_coalesced_relay(self):
        consumer = OddsStore(self.clock)
        first = self.gw.changes('TipsportSK', 'prematch')
        consumer.apply(first)
        self.assertFalse(self.b.market_confirmed or self.b.confirmed or self.b.fixtures)
        self.assertEqual(len(self.b.selection_confirmed), 1)
        enc, dec = {}, {}
        for b in (self.a, self.b):
            header, *rows = (json.loads(line) for line in vectors.encode(b, enc))
            restored = vectors.decode(header, rows, dec)
            self.assertEqual(restored.selection_confirmed, b.selection_confirmed)
            self.assertEqual(wire._with_health(restored, OK).selection_confirmed, b.selection_confirmed)
        self.assertEqual(self.gw.apply(restored).status, 'applied')
        self.assertEqual(stamps(self.gw), (1000., 1002., 1004.))
        third = self.bb.build([item(fixture(1005., 1002., 1004.))], OK)
        self.gw.apply(third)
        _, payload = wire.respond(self.gw, wire.PREFIX+'changes', dict(bookmaker='TipsportSK', source='prematch',
            epoch=first.epoch, after=str(first.seq), mc='1'))
        delta = c.from_json(json.loads(json.dumps(payload)))
        self.assertFalse(delta.fixtures)
        self.assertEqual(consumer.apply(delta).status, 'applied')
        self.assertEqual(stamps(consumer), (1005., 1002., 1004.))
        f, = consumer.changes('TipsportSK', 'prematch').fixtures
        self.assertEqual(f.markets[0].confirmed_at, 1002.)
        markets, _, _ = refresh.extract_market_confirmations(f)
        self.assertEqual(list(markets['m']['selection_confirmed_at'].values()), [1005.,1002.,1004.])
        old = OddsStore(self.clock)
        old.apply(first)
        payload.pop('selection_confirmed')
        old.apply(c.from_json(payload))
        self.assertEqual(stamps(old), (1000.,1000.,1004.))

    def test_no_unbound_stamps(self):
        row, = self.b.selection_confirmed
        for i, bad in enumerate(('unknown','wrong-market','sibling',8.,'wrong-role',998.)):
            store = OddsStore(self.clock)
            store.apply(self.a)
            invalid = row[:i] + (bad,) + row[i+1:]
            store.apply(replace(self.b, selection_confirmed=(invalid,)))
            self.assertEqual(stamps(store), (1000.,1000.,1004.))
        for rows in ((row, row), (row[:-1]+(True,),), (row[:3]+(False,)+row[4:],)):
            self.assertTrue(c.batch_problems(replace(self.b, selection_confirmed=rows)))
        self.assertEqual(self.gw.apply(replace(self.b, epoch='other')).status, 'gap')
        self.assertEqual(stamps(self.gw), (1000.,1000.,1004.))
        self.bb.reset()
        stale = self.bb.build([item(fixture(1004.,1004.,1004.))], OK)
        self.assertEqual(self.gw.apply(stale).status, 'gap')
        self.bb = BatchBuilder('TipsportSK', 'prematch', self.clock)
        self.assertEqual(self.gw.apply(self.bb.build([item(fixture(1004.,1004.,1004.))], OK)).status, 'applied')
        self.assertEqual(stamps(self.gw), (1004.,)*3)
        self.gw.apply(self.bb.build([], OK))
        self.gw.apply(self.bb.build([item(fixture(1001.,1001.,1001.))], OK))
        self.assertEqual(stamps(self.gw), (1001.,)*3)
