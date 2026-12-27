"""Gateway: prúd musí zachovať aj presný zápis čísel a hranicu zlyhania."""
import json
import math
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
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
            expected = _encode(row).encode()
            self.assertEqual(c._fast_json(row), expected)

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
            self.assertIsNone(c._fast_json(c._fixture_out(_fixture(extra), compact=True)))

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
