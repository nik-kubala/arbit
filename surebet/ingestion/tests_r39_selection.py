"""Offline native receipt deltas: market age and exact selection age are independent."""
import json
import unittest
from dataclasses import asdict, dataclass, fields, make_dataclass, replace
from importlib.util import module_from_spec
from unittest.mock import patch

from . import contract as c, vectors, wire, refresh, store as storage
from .adapter import restamp_identical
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


@dataclass(frozen=True, slots=True)
class FutureMarket(c.Market):
    future_tag: str = ''


def store_with_market(cls):
    """Run the store's import-time checks against a different contract without reloading the shared store."""
    variant = module_from_spec(storage.__spec__)
    with patch.object(c, 'Market', cls):
        storage.__spec__.loader.exec_module(variant)
    return variant


class Receipts(unittest.TestCase):
    def setUp(self):
        self.clock = Clock(1010.)
        self.bb = BatchBuilder('TipsportSK', 'prematch', self.clock)
        self.gw = OddsStore(self.clock)
        self.a = self.bb.build([item(fixture(1000., 1000., 1004.))], OK)
        self.b = self.bb.build([item(fixture(1000., 1002., 1004.))], OK)
        self.gw.apply(self.a)

    def test_receipt_index_reuses_rows_and_rejects_nonadjacent_duplicates(self):
        row, = self.b.selection_confirmed
        other = ('f', 'other', *row[2:])
        sibling = ('second', *row[1:])
        last = ('f', 'm', 'last', *row[3:])
        rows = (row, other, sibling, last)
        wire_batch = replace(self.b, selection_confirmed=rows)
        self.assertEqual(c.from_json(c.to_json(wire_batch)).selection_confirmed, rows)
        receipts = c._ReceiptIndex()
        self.assertEqual(c._batch_problems(replace(self.b, selection_confirmed=rows), receipts), [])
        index = receipts.current(1010., 1010.)
        self.assertIs(index['f']['m'][row[2]], row)
        self.assertIs(index['f']['m']['last'], last)
        self.assertIs(index['second']['m'][row[2]], sibling)
        self.assertIs(index['f']['other'][row[2]], other)
        for duplicate in (row, row[:3] + (9., None, 2000.)):
            bad = replace(self.b, selection_confirmed=(*rows, duplicate))
            self.assertTrue(c.batch_problems(bad))
            with self.assertRaises(c.ContractError):
                c.from_json(c.to_json(bad))
            self.assertEqual(self.gw.apply(bad).status, 'rejected')
            self.assertEqual(stamps(self.gw), (1000., 1000., 1004.))

    def test_validate_sparse_wire_receipts_and_reject_late_duplicate(self):
        row, = self.b.selection_confirmed
        rows = tuple((str(i), *row[1:]) for i in range(5000))
        payload = c.to_json(replace(self.b, selection_confirmed=rows))
        self.assertEqual(c.from_json(payload).selection_confirmed, rows)
        payload['selection_confirmed'].append(list(rows[0]))
        with self.assertRaises(c.ContractError):
            c.from_json(payload)

    def test_future_receipt_does_not_reorder_valid_fixtures(self):
        first, = self.a.fixtures
        second = replace(first, id='second')
        row, = self.b.selection_confirmed
        for limit in ('batch', 'clock'):
            with self.subTest(limit=limit):
                store = OddsStore(self.clock)
                store.apply(replace(self.a, fixtures=(first, second)))
                snap = store.changes(self.a.bookmaker, self.a.source)
                future = ('f', 'm', first.markets[0].selections[0].id, 2.1, 'home', 1009.)
                self.clock.t = 1008. if limit == 'clock' else 1010.
                b = replace(self.b, at=1008. if limit == 'batch' else 1010.,
                            selection_confirmed=(future, ('second', *row[1:]), row))
                self.assertEqual(store.apply(b).status, 'applied')
                out = store.changes(b.bookmaker, b.source, snap.epoch, snap.seq, market_level=True)
                self.assertEqual(out.selection_confirmed, (row, ('second', *row[1:])))
                fx = store.entry_fixture(b.bookmaker, b.source, 'f')
                self.assertEqual(tuple(s.extra['confirmed_at'] for s in fx.markets[0].selections),
                                 (1000., 1002., 1004.))

    def test_wire_receipts_keep_tracked_revision_on_exact_retransmission(self):
        delta, _, store = self.local_delta()
        a, b, d = delta.selection_confirmed
        rows = (a, b, (*d[:5], 1008))
        batch = c.from_json(c.to_json(replace(delta, selection_confirmed=rows)))
        self.assertEqual(store.apply(batch).status, 'applied')
        f, = store.changes(delta.bookmaker, delta.source).fixtures
        first, second, third = f.markets[0].selections
        tracked = store.track_content(delta.bookmaker, delta.source, f.id)
        retransmit = replace(delta, after=delta.seq, seq=delta.seq + 1, selection_confirmed=(),
                             confirmed=(), market_confirmed=(), fixtures=(f,))
        self.assertEqual(store.apply(c.from_json(c.to_json(retransmit))).status, 'applied')
        self.assertEqual(store.track_content(delta.bookmaker, delta.source, f.id), tracked)
        self.assertIsNot(first.extra, second.extra)
        self.assertIs(type(first.extra), dict)
        self.assertIs(type(first.extra['confirmed_at']), float)
        self.assertIs(type(third.extra['confirmed_at']), int)
        self.assertEqual(stamps(store), (1008., 1008., 1008))
        self.assertEqual(c.selection_min_multiple(first), 1)
        self.assertEqual(c.selection_min_multiple(replace(first, extra={'min_multiple': 3})), 3)

    def test_receipt_positions_are_compact_and_preserve_interleaved_relay(self):
        f, = self.a.fixtures
        m, = f.markets
        n = replace(m, id='n')
        store = OddsStore(self.clock)
        self.assertEqual(store.apply(replace(self.a, fixtures=(replace(f, markets=(m, n)),))).status,
                         'applied')
        b, src = self.a.bookmaker, self.a.source
        start = store.changes(b, src)
        def line(market, idx, at):
            s = market.selections[idx]
            return f.id, market.id, s.id, s.price, s.role, at
        a, other = line(m, 2, 1005.), line(n, 0, 1005.)
        self.assertEqual(store.apply(replace(self.b, selection_confirmed=(other, a))).status, 'applied')
        mid = store.changes(b, src, start.epoch, start.seq, market_level=True)
        self.assertEqual(mid.selection_confirmed, (a, other))
        updated, new, last = line(m, 2, 1007.), line(m, 0, 1007.), line(n, 2, 1007.)
        third = replace(self.b, seq=self.b.seq+1, after=self.b.seq, selection_confirmed=(last, new, updated))
        self.assertEqual(store.apply(third).status, 'applied')
        self.assertEqual(store.changes(b, src, start.epoch, start.seq, market_level=True).selection_confirmed,
                         (updated, other, new, last))
        self.assertEqual(store.changes(b, src, mid.epoch, mid.seq, market_level=True).selection_confirmed,
                         (updated, new, last))
        self.assertTrue(all(type(k) is int for k in store._sources[b, src].entries[f.id].receipts))

    def test_receipt_metadata_fallback_and_invalid_timestamps(self):
        f, = self.a.fixtures
        m, = f.markets
        left, middle, right = m.selections
        for extra, expected in (
                ({'confirmed_at': 1000., 'other': 1}, {'confirmed_at': 1002., 'other': 1}),
                ({'cdp': {'confirmed_at': 1000.}}, {'cdp': {'confirmed_at': 1002.}}),
                ({'cdp': {'confirmed_at': 1000., 'legacy': True}}, None),
                ({'confirmed_at': 1001., 'cdp': {'confirmed_at': 1000.}}, None),
                ({'confirmed_at': float('nan')}, None), ({'confirmed_at': -1.}, None)):
            store = OddsStore(self.clock)
            sel = replace(middle, extra=extra)
            fx = replace(f, markets=(replace(m, selections=(left, sel, right)),))
            self.assertEqual(store.apply(replace(self.a, fixtures=(fx,))).status, 'applied')
            self.assertEqual(store.apply(self.b).status, 'applied')
            updated = store.entry_fixture(self.b.bookmaker, self.b.source, 'f').markets[0].selections[1]
            if expected is None:
                self.assertIs(updated, sel)
            else:
                self.assertEqual(updated.extra, expected)

    def local_delta(self):
        old = self.a.fixtures[0].markets[0]
        fresh = restamp_identical(old, 1008., share=True)
        self.bb.reset()
        self.bb.build([item(self.a.fixtures[0])], OK)
        delta = self.bb.build([item(replace(self.a.fixtures[0], markets=(
            replace(old, selections=fresh, confirmed_at=1008.),)))], OK)
        store = OddsStore(self.clock)
        store.apply(replace(self.a, seq=delta.after))
        return delta, fresh, store

    def test_shared_local_receipts_are_not_wire_or_generation_state(self):
        delta, fresh, store = self.local_delta()
        plain = replace(delta)
        self.assertFalse(hasattr(plain, '_local_selections'))
        self.assertNotIn('_local_selections', asdict(delta))
        self.assertEqual(asdict(delta), asdict(plain))
        for encode in (c.iter_json, lambda b: c.iter_json(b, framed=True), lambda b: vectors.encode(b, {})):
            self.assertEqual(b''.join(encode(delta)), b''.join(encode(plain)))
        self.assertFalse(hasattr(c.from_json(c.to_json(delta)), '_local_selections'))
        self.assertEqual(len(delta.selection_confirmed), 3)
        self.assertEqual(store.apply(delta).status, 'applied')
        fx, = store.changes(delta.bookmaker, delta.source).fixtures
        self.assertIs(fx.markets[0].selections, fresh)
        with self.assertRaises(TypeError):
            fresh[0].extra['confirmed_at'] = 9999.
        self.assertEqual(asdict(fresh[0])['extra'], {'confirmed_at': 1008.})
        self.assertEqual(stamps(store), (1008.,) * 3)
        self.assertEqual(store.apply(delta).status, 'duplicate')
        self.assertFalse(hasattr(store.changes(delta.bookmaker, delta.source), '_local_selections'))

    def test_repeated_detail_preserves_market_fields_without_per_market_reflection(self):
        from ..bookmakers.synottip.tests_wave2b_source import CaptureSource, T0, _full_detail_item

        clock = Clock(T0)
        source = CaptureSource(clock=clock)
        store = OddsStore(clock)
        self.assertIsNone(source.accept(_full_detail_item(T0)))
        first, = source.collect()
        self.assertEqual(store.apply(first).status, 'applied')
        original, = first.fixtures
        before = b''.join(c.iter_json(first))
        clock.t += 1.
        self.assertIsNone(source.accept(_full_detail_item(clock.t)))
        delta, = source.collect()
        self.assertEqual((len(delta.market_confirmed), len(delta.selection_confirmed)), (194, 754))
        validated = {}
        with patch.object(storage, 'replace', wraps=replace) as copies:
            self.assertEqual(store.apply(delta, validated=validated).status, 'applied')
        updated, = store.changes(first.bookmaker, first.source).fixtures
        self.assertEqual(b''.join(c.iter_json(first)), before)
        for old, checked, new in zip(original.markets, validated[original.id].markets, updated.markets, strict=True):
            self.assertIs(checked.selections, old.selections)
            self.assertIs(new.selections, delta._local_selections[original.id, old.id])
            self.assertEqual(new.confirmed_at, clock.t)
            for field in fields(c.Market):
                if field.name not in ('selections', 'confirmed_at'):
                    self.assertIs(getattr(new, field.name), getattr(old, field.name), field.name)
        # Count actual generic copies, independent of CPU speed or load on the test host.
        self.assertEqual(sum(type(call.args[0]) is c.Market for call in copies.call_args_list), 0)

    def test_clone_preserves_distinct_nondefault_fields_and_subclass(self):
        original = self.a.fixtures[0].markets[0]
        m = replace(original, type_id='1x2', status=c.SUSPENDED, note='detail', observed_at=999.,
                    source_ts=998., transport='rest', max_age=73., extra={'scope': 'full'})
        extended = FutureMarket(**{f.name: getattr(m, f.name) for f in fields(m)}, future_tag='preserve')
        selections, at = m.selections[::-1], 1006.
        for old in (m, extended):
            with self.subTest(cls=type(old)):
                new = storage._clone_market(old, selections, at)
                self.assertIs(type(new), type(old))
                expected = replace(old, selections=selections, confirmed_at=at)
                for f in fields(old):
                    self.assertIs(getattr(new, f.name), getattr(expected, f.name), f.name)

    def test_changed_field_names_or_order_disable_positional_copy(self):
        names = [f.name for f in fields(c.Market)]
        for layout, keyword_only in (([names[1], names[0], *names[2:]], False),
                                     (['label' if n == 'name' else n for n in names], False),
                                     (names, True)):
            with self.subTest(layout=layout, keyword_only=keyword_only):
                cls = make_dataclass('ChangedMarket', layout, frozen=True, slots=True, kw_only=keyword_only)
                variant = store_with_market(cls)
                old = cls(**{name: name for name in layout})
                new = variant._clone_market(old, (), 1006.)
                self.assertEqual(new, replace(old, selections=(), confirmed_at=1006.))

    def test_both_confirmations_preserve_future_fields_and_selection_ownership(self):
        # Exercise the additional field both as a subclass and as the new exact contract type.
        future_store = store_with_market(FutureMarket)
        fx, = self.a.fixtures
        m, = fx.markets
        extended = FutureMarket(**{f.name: getattr(m, f.name) for f in fields(m)}, future_tag='detail')
        for module, old, generic in ((storage, m, 0), (storage, extended, 2), (future_store, extended, 2)):
            for share in (False, True):
                with self.subTest(cls=type(old), exact=type(old) is module.Market, share=share):
                    store = module.OddsStore(self.clock)
                    bb = BatchBuilder(self.a.bookmaker, self.a.source, self.clock)
                    first = bb.build([item(replace(fx, markets=(old,)))], OK)
                    self.assertEqual(store.apply(first).status, 'applied')
                    fresh = restamp_identical(old, 1008., share=share)
                    moved = replace(old, selections=fresh, confirmed_at=1006.)
                    delta = bb.build([item(replace(fx, markets=(moved,)))], OK)
                    validated = {}
                    with patch.object(module, 'replace', wraps=replace) as copies:
                        self.assertEqual(store.apply(delta, validated=validated).status, 'applied')
                    checked, = validated[fx.id].markets
                    result = store.entry_fixture(first.bookmaker, first.source, fx.id)
                    updated, = result.markets
                    for market in (checked, updated):
                        self.assertIs(type(market), type(old))
                        if type(old) is FutureMarket:
                            self.assertEqual(market.future_tag, 'detail')
                        self.assertEqual(market.confirmed_at, 1006.)
                    self.assertIs(checked.selections, old.selections)
                    self.assertEqual(result.confirmed_at, 1004.)
                    self.assertEqual(stamps(store), (1008.,) * 3)
                    self.assertEqual(updated.selections is fresh, share)
                    self.assertEqual(sum(type(call.args[0]) is type(old) for call in copies.call_args_list), generic)

    def test_selection_receipt_preserves_market_subclass_and_untouched_siblings(self):
        fx, = self.a.fixtures
        m, = fx.markets
        extended = FutureMarket(**{f.name: getattr(m, f.name) for f in fields(m)}, future_tag='detail')
        store = OddsStore(self.clock)
        self.assertEqual(store.apply(replace(self.a, fixtures=(replace(fx, markets=(extended,)),))).status, 'applied')
        self.assertEqual(store.apply(self.b).status, 'applied')
        updated, = store.changes(self.a.bookmaker, self.a.source).fixtures[0].markets
        self.assertIs(type(updated), FutureMarket)
        self.assertEqual(updated.future_tag, 'detail')
        self.assertEqual(stamps(store), (1000., 1002., 1004.))
        self.assertIs(updated.selections[0], extended.selections[0])
        self.assertIs(updated.selections[2], extended.selections[2])
        self.assertEqual(extended.selections[1].extra, {'confirmed_at': 1000.})

    def test_wrong_local_hint_cannot_override_validated_receipts(self):
        for change in (dict(price=9.), dict(role='away'), dict(id='sibling'), dict(name='other'),
                       dict(status=c.CLOSED), dict(extra={'confirmed_at': 1008.}),
                       dict(extra={'confirmed_at': 1008., 'state': 9})):
            delta, fresh, store = self.local_delta()
            bad = (replace(fresh[0], **change), *fresh[1:])
            delta._local_selections['f', 'm'] = bad
            store.apply(delta)
            fx, = store.changes(delta.bookmaker, delta.source).fixtures
            self.assertIsNot(fx.markets[0].selections, bad)
            self.assertEqual(fx.markets[0].selections, fresh)
            self.assertEqual(fx.markets[0].selections[0].extra, {'confirmed_at': 1008.})
        for at in (998., 1007., 1011.):
            delta, fresh, store = self.local_delta()
            bad = restamp_identical(self.a.fixtures[0].markets[0], at, share=True)
            delta._local_selections['f', 'm'] = bad
            store.apply(delta)
            self.assertEqual(stamps(store), (1008.,) * 3)
        for i, bad in ((2, 'missing'), (3, 5.), (4, 'wrong-role'), (5, 999.), (5, 1011.)):
            delta, fresh, store = self.local_delta()
            row = delta.selection_confirmed[0]
            modified = row[:i] + (bad,) + row[i+1:]
            broken = replace(delta, selection_confirmed=(modified, *delta.selection_confirmed[1:]))
            object.__setattr__(broken, '_local_selections', delta._local_selections)
            store.apply(broken)
            self.assertEqual(stamps(store), (1000., 1008., 1008.))
        delta, fresh, store = self.local_delta()
        # A compact delta that only covered one sibling must never import the others.
        partial = replace(delta, selection_confirmed=delta.selection_confirmed[1:2])
        object.__setattr__(partial, '_local_selections', delta._local_selections)
        store.apply(partial)
        self.assertEqual(stamps(store), (1000., 1008., 1004.))
        self.assertEqual(store.apply(replace(delta, epoch='other')).status, 'gap')
        self.assertEqual(stamps(store), (1000., 1008., 1004.))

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
