"""Gateway: prúd musí zachovať aj presný zápis čísel a hranicu zlyhania."""
import json
import math
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from functools import lru_cache
from types import MappingProxyType
from unittest.mock import patch

from . import contract as c, vectors, wire


_encode = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode


def _batch(*rows):
    return c.Batch("Test", "prematch", "offline", 2, c.DELTA, 105.5, c.Health(True, "ok"),
                   after=1, fixtures=rows, removed=("old",), confirmed=(("a", 101.),),
                   market_confirmed=(("b", "m", 102.),),
                   selection_confirmed=(("c", "m", "s", 1.98, "home", 103.),))


def _fixture(extra=None):
    label = 'Žilina 🎾 "x"\\\n\r\t\x00\x1f,]}:null\u2028'
    selections = (c.Selection("002", label, 1.0000000000000002, role="away",
                              extra={} if extra is None else extra),
                  c.Selection("001", "", None, c.SUSPENDED, "home", MappingProxyType({})))
    sem = c.Semantics(c.HANDICAP, 2, "half1", c.OVERTIME, "points", -0.0)
    m = c.Market("009", label, selections, "01", c.CLOSED, sem, "", 103.25,
                 101., "ws", 104., 13.75, {"partial_source": "overview"})
    return c.Fixture("0002", label, "sport", 105., 30., (m, c.Market("x", "", ())),
                     complete=False, declared_markets=4, extra={"header_only_confirm": True},
                     participant_ids=("07", "08"), refs={"test": "001"},
                     identity_extra_headers=(("sport", 901., "H", "A", "L"),),
                     identity_extra_refs=(("sport", "test", "002"),))


def _reference(batch, framed):
    header = _encode(c._batch_out(batch))
    yield (header + "\n" if framed else header[:-1] + ',"fixtures":[').encode()
    for i, f in enumerate(batch.fixtures):
        body = _encode(c._fixture_out(f, compact=framed))
        yield (body + "\n" if framed else ("," if i else "") + body).encode()
    yield b"null\n" if framed else b"]}"


class GatewayJSON(unittest.TestCase):
    @unittest.skipIf(c.orjson is None, "orjson unavailable")
    def test_accelerated_row_preserves_unicode_precision_and_omissions(self):
        for compact in False, True:
            row = c._fixture_out(_fixture({"a": [0., -0., 0.0001, 1234567890123456.]}), compact=compact)
            expected = _encode(row).encode() + (b"\n" if compact else b"")
            self.assertEqual(c._fast_json(row, framed=compact), expected)

    @unittest.skipIf(c.orjson is None, "orjson unavailable")
    def test_native_keys_are_not_trusted_as_generated_containers(self):
        extra = {"markets": [{"selections": [{"extra": {"price": 2.}}]}]}
        native = extra["markets"][0]["selections"][0]["extra"]
        row = c._fixture_out(_fixture(extra), compact=True)
        expected = _encode(row).encode() + b"\n"
        self.assertEqual(c._fast_json(row, framed=True), expected)
        self.assertIs(native, extra["markets"][0]["selections"][0]["extra"])
        for value in (1e-5, math.inf, 2**80, c.Health(True, "ok")):
            native["price"] = value
            self.assertIsNone(c._fast_json(c._fixture_out(_fixture(extra), compact=True), framed=True))

    def test_exact_chunks_and_partial_confirmations(self):
        values = [None, True, 1, 1., -0., 5e-324, 1.23e-5, 1e-6, -1e-7, 1e16,
                  1.7976931348623157e308, -(2**80), 2**80 + 17]
        f = _fixture({"native": [("x", values)]})
        g = replace(_fixture(), id="0001", markets=(), name="Ž" * 32768 + "🎾")
        for framed in False, True:
            for batch in _batch(), _batch(g, f), _batch(f, g):
                chunks = list(c.iter_json(batch, framed=framed))
                self.assertEqual(chunks, list(_reference(batch, framed)))
                if framed:
                    body = b"".join(chunks)
                    for n in 1, 7, 65536:
                        pieces = (body[i:i+n] for i in range(0, len(body), n))
                        self.assertEqual(list(wire._lines(pieces)), [r[:-1] for r in chunks])
                    restored = c.from_json(json.loads(chunks[0]), fixture_stream=map(json.loads, chunks[1:-1]))
                else:
                    restored = c.from_json(json.loads(b"".join(chunks)))
                self.assertEqual(_encode(c.to_json(restored)), _encode(c.to_json(batch)))

    def test_exact_price_and_line_at_number_boundaries(self):
        f = _fixture()
        m = f.markets[0]
        for value in (None, -0.0, 0, 5e-324, 1e-5, 1e-4, 1.0000000000000002, 1.75, 2, 2.,
                      math.nextafter(1e16, 0.), 1e16, 1e100, 2**64 - 1, 2**64):
            selection = replace(m.selections[0], price=value)
            market = replace(m, selections=(selection,), semantics=replace(m.semantics, line=value))
            batch = _batch(replace(f, markets=(market,)))
            for framed in False, True:
                self.assertEqual(list(c.iter_json(batch, framed=framed)), list(_reference(batch, framed)))

    def test_bad_values_abort_at_the_same_row(self):
        cycle = []
        cycle.append(cycle)
        for value in math.nan, math.inf, -math.inf, object(), cycle, "\udfff", c.Health(True, "ok"):
            batch = _batch(_fixture(), replace(_fixture({"nested": [value]}), id="bad"))
            for framed in False, True:
                it, ref = c.iter_json(batch, framed=framed), _reference(batch, framed)
                self.assertEqual([next(it), next(it)], [next(ref), next(ref)])
                with self.assertRaises((ValueError, TypeError)) as expected:
                    next(ref)
                with self.assertRaises(type(expected.exception)) as actual:
                    next(it)
                self.assertEqual(str(actual.exception), str(expected.exception))
                self.assertEqual(list(it), [])

    def test_stdlib_recursion_boundary(self):
        # Python 3.11 counts Python and JSON frames together.
        def result(chunks):
            try:
                return list(chunks)
            except RecursionError:
                return None

        value = 0
        limit = min(sys.getrecursionlimit(), 1000)
        for depth in range(limit + 1):
            value = [value]
            if depth >= limit - 128:
                batch = _batch(replace(_fixture(), extra={"deep": value}))
                expected = result(_reference(batch, True))
                self.assertEqual(result(c.iter_json(batch, framed=True)), expected)
                if expected is None:
                    break

    def test_deep_caller_keeps_the_stdlib_limit_and_partial_output(self):
        extra = 1
        for _ in range(8):
            extra = {"nested": extra}
        def descend(depth, chunks):
            if depth:
                return result(depth - 1, chunks)
            rows = []
            try:
                for chunk in chunks:
                    rows.append(chunk)
            except RecursionError:
                rows.append(None)
            return rows

        # Also check the first failing call: on 3.11 orjson can still succeed
        # when the standard encoder no longer has room for a selection.
        # A C wrapper such as lru_cache uses stack space invisible to a count
        # of Python frames. maxsize=0 keeps results out of the cache.
        for fx, result in ((_fixture(), descend), (replace(_fixture(), extra=extra), descend),
                           (_fixture(), lru_cache(maxsize=0)(descend))):
            batch = _batch(fx)
            for framed in False, True:
                high = min(1500, sys.getrecursionlimit())
                low = 0
                while high - low > 1:
                    depth = (low + high) // 2
                    try:
                        complete = result(depth, _reference(batch, framed))[-1] is not None
                    except RecursionError:
                        complete = False
                    if complete:
                        low = depth
                    else:
                        high = depth
                for depth in range(max(0, low - 12), high + 1):
                    expected = result(depth, _reference(batch, framed))
                    self.assertEqual(result(depth, c.iter_json(batch, framed=framed)), expected)
                    with patch.object(c, "orjson", None):
                        expected = result(depth, vectors.encode(batch, {}))
                    self.assertEqual(result(depth, vectors.encode(batch, {})), expected)

    def test_shared_extra_cannot_split_while_encoding_one_row(self):
        for count in (12, 48, 192):
            with self.subTest(count=count):
                self._check_shared_extra(count)

    def _check_shared_extra(self, count):
        shared = {"v": 0}
        fx = _fixture()
        m = fx.markets[0]
        selections = tuple(c.Selection(str(i), "s", 1.5, extra={"native": shared}) for i in range(count))
        done = threading.Event()

        def mutate():
            while not done.is_set():
                shared["v"] += 1

        old_interval = sys.getswitchinterval()
        writer = threading.Thread(target=mutate)
        writer.start()
        try:
            sys.setswitchinterval(0.00001)
            for price in (2., 1e-5, 2**64):
                tail = c.Selection("last", "", price)
                market = replace(m, selections=(*selections, tail))
                batch = _batch(replace(fx, markets=(market,)))
                for framed in False, True:
                    for _ in range(4):
                        _, row, _ = c.iter_json(batch, framed=framed)
                        sent = json.loads(row)["markets"][0]["selections"]
                        self.assertEqual(len({s["extra"]["native"]["v"] for s in sent[:-1]}), 1)
                        self.assertEqual(sent[-1]["price"], price)
            # Compact projection borrows even the outer dict. Plain JSON already
            # copies that level independently when building each selection.
            market = replace(m, selections=tuple(replace(s, extra=shared) for s in selections))
            batch = _batch(replace(fx, markets=(market,)))
            for encode in (lambda: c.iter_json(batch, framed=True), lambda: vectors.encode(batch, {})):
                for _ in range(4):
                    sent = json.loads(list(encode())[1])["markets"][0]["selections"]
                    self.assertEqual(len({s["extra"]["v"] for s in sent}), 1)
        finally:
            done.set()
            writer.join()
            sys.setswitchinterval(old_interval)

    def test_expensive_native_shapes_and_late_errors_leave_fallback_intact(self):
        extra = {"native": {"a": [1, 2]}}
        fx = _fixture(extra)
        m = fx.markets[0]
        many = tuple(c.Selection(str(i), "", 1.5, extra={"item": {"id": i}}) for i in range(200))
        for tail in (many, (c.Selection("t", "", 1e-5),), (c.Selection("t", "", 2**64),)):
            market = replace(m, selections=m.selections + tail)
            row = c._fixture_out(replace(fx, markets=(market,)), compact=True)
            self.assertIsNone(c._fast_json(row, framed=True))
            self.assertIs(row["markets"][0]["selections"][0]["extra"], extra)

    def test_late_fallback_restores_borrowed_values(self):
        labels = ["one", "two"]
        extra = {"labels": labels}
        fx = _fixture(extra)
        m = fx.markets[0]
        for price in (1e-5, 2**64, math.nan, "\udfff"):
            tail = c.Selection("last", "", price)
            market = replace(m, selections=(*m.selections, tail))
            for framed in False, True:
                row = c._fixture_out(replace(fx, markets=(market,)), compact=framed)
                first = row["markets"][0]["selections"][0]
                projected = first["extra"]
                self.assertIsNone(c._fast_json(row, framed=framed))
                self.assertIs(first["extra"], projected)
                self.assertIs(first["extra"]["labels"], labels)
                self.assertIs(extra["labels"], labels)

    def test_shared_or_wide_selection_extras_use_original_projection(self):
        fx = _fixture()
        m = fx.markets[0]
        shared = {"v": 1.5}
        for extras in ([shared, shared], [{"v": i} for i in range(48)], [{"v": i} for i in range(256)]):
            sels = tuple(c.Selection(str(i), "", 1.5, extra=e) for i, e in enumerate(extras))
            f = replace(fx, markets=(replace(m, selections=sels),))
            row = c._fixture_out(f, compact=True)
            self.assertIsNone(c._fast_json(row, framed=True))
            sent = row["markets"][0]["selections"]
            self.assertTrue(all(item["extra"] is e for item, e in zip(sent, extras, strict=True)))
            self.assertEqual(list(c.iter_json(_batch(f), framed=True)), list(_reference(_batch(f), True)))

    @unittest.skipIf(c.orjson is None, "orjson unavailable")
    def test_accelerated_output_does_not_retain_copied_selection_data(self):
        extra = {"items": [1, 2]}
        row = c._fixture_out(_fixture(extra), compact=True)
        expected = _encode(row).encode() + b"\n"
        self.assertEqual(c._fast_json(row, framed=True), expected)
        self.assertIs(row["markets"][0]["selections"][0]["extra"], extra)

    def test_many_small_markets_avoid_copying_a_whole_native_row(self):
        fx = _fixture()
        m = fx.markets[0]
        markets = tuple(replace(m, id=str(i), extra={"index": i}) for i in range(128))
        for price in (2., 1e-5, 2**64):
            last = replace(m, selections=(c.Selection("last", "", price),))
            f = replace(fx, markets=(*markets, last))
            row = c._fixture_out(f, compact=True)
            self.assertIsNone(c._fast_json(row, framed=True))
            self.assertIs(row["markets"][0]["extra"], markets[0].extra)
            self.assertEqual(list(c.iter_json(_batch(f), framed=True)), list(_reference(_batch(f), True)))

    def test_missing_combo_part_and_large_native_lists(self):
        fx = _fixture({"cells": list(range(1024))})
        m = fx.markets[0]
        for extra in ({}, fx.markets[0].selections[0].extra):
            sem = c.Semantics(c.COMBO, 2, parts=(None, m.semantics))
            market = replace(m, semantics=sem, selections=(replace(m.selections[0], extra=extra),))
            batch = _batch(replace(fx, markets=(market,)))
            for framed in False, True:
                self.assertEqual(list(c.iter_json(batch, framed=framed)), list(_reference(batch, framed)))

    def test_vector_snapshot_and_delta_keep_basis_and_reject_nonfinite_prices(self):
        a = _fixture({"x": [2., -0.]})
        b = replace(a, id="other")
        first = replace(_batch(a), kind=c.SNAPSHOT, seq=1, after=None, removed=(), confirmed=(),
                        market_confirmed=(), selection_confirmed=())
        delta = _batch(a, b)
        expected, actual = {}, {}
        for batch in first, delta:
            with patch.object(c, "orjson", None):
                rows = list(vectors.encode(batch, expected))
            self.assertEqual(list(vectors.encode(batch, actual)), rows)
            self.assertEqual(actual, expected)
        m = a.markets[0]
        bad = replace(m, selections=(replace(m.selections[0], price=math.nan),))
        it = vectors.encode(_batch(a, replace(b, markets=(bad,))), {})
        next(it)
        next(it)
        with self.assertRaises(ValueError):
            next(it)

    def test_no_read_ahead_after_write_timeout_or_close(self):
        class Output:
            headers = {"Accept": wire.STREAM_MEDIA}
            close_connection = False

            def __init__(self):
                self.wfile = self
                self.rows = []

            def send_response(self, code): pass
            def send_header(self, key, value): pass
            def end_headers(self): pass

            def write(self, row):
                self.rows.append(row)
                if len(self.rows) == 2:
                    raise TimeoutError

        # A third next() would attempt to read an invalid fixture.
        batch = _batch(_fixture(), object())
        out = Output()
        wire._write_response(out, 200, batch)
        self.assertTrue(out.close_connection)
        self.assertEqual(out.rows, list(_reference(_batch(_fixture()), True))[:-1])
        it = c.iter_json(batch)
        next(it)
        next(it)
        it.close()
        self.assertEqual(list(it), [])

    def test_independent_readers_and_mutable_extras(self):
        def check(index):
            payload = {"values": [index, {"confirmed_at": 100.}]}
            f = _fixture(payload)
            batch = _batch(f, replace(f, id="next"))
            for framed in False, True:
                expected = list(_reference(batch, framed))
                it = c.iter_json(batch, framed=framed)
                head, first = next(it), next(it)
                payload["values"][1]["confirmed_at"] += 1
                self.assertEqual([head, first], expected[:2])
                self.assertEqual(list(it), list(_reference(batch, framed))[2:])
                self.assertIs(f.markets[0].selections[0].extra, payload)

        with ThreadPoolExecutor(4) as pool:
            list(pool.map(check, range(40)))
