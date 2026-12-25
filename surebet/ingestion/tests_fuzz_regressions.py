"""Deterministic regression tests for OddsStore, Contract, BatchBuilder, and Ingestion fuzz findings.

Run:
    python3 -m unittest surebet.ingestion.tests_fuzz_regressions
"""
from __future__ import annotations

import copy
import json
import math
import socket
import tempfile
import threading
import unittest
from concurrent.futures import Future
from dataclasses import replace
from pathlib import Path

from surebet.ingestion import bridge, coverage, freshness, overlap, publish, refresh, runtime, vectors, wire
from surebet.ingestion.adapter import BatchBuilder, BookmakerInfo, Item, Same
from surebet.ingestion.contract import (
    DELTA,
    MATCH,
    OPEN,
    RANGE,
    REGULATION,
    SNAPSHOT,
    WINNER,
    Batch,
    ContractError,
    Coverage,
    Fixture,
    Health,
    Market,
    Selection,
    Semantics,
    _finite,
    bad_markets,
    batch_problems,
    fixture_problems,
    from_json,
    market_confirmed_at,
    market_problems,
    to_json,
    valid_price,
)
from surebet.ingestion.freshness import PrematchFreshnessPolicy, UNIFIED_300S_MODE
from surebet.ingestion.overlap import parse_overlap_snapshot
from surebet.ingestion.publish import ExportFeed, HttpSink, Publisher, SinkError
from surebet.ingestion.refresh import (
    RefreshCoordinator,
    RefreshRequest,
    RefreshResult,
    STATUS_COOLDOWN,
    STATUS_ERROR,
    STATUS_REFRESHED,
)
from surebet.ingestion.store import APPLIED, GAP, REJECTED, OddsStore
from surebet.ingestion.transport import jsonpatch, rate
from surebet.ingestion.transport.pool import merge_partial_and_authoritative

BASE_NOW = 1_800_000_000.0


def _market(mid: str = "m1", p1: float = 2.1, px: float = 3.4, p2: float = 3.6, *, confirmed_at: float | None = BASE_NOW) -> Market:
    return Market(
        id=mid,
        name="1X2",
        type_id="1x2",
        semantics=Semantics(WINNER, 3, MATCH, REGULATION),
        selections=(
            Selection(f"{mid}-1", "1", p1, role="home"),
            Selection(f"{mid}-x", "X", px, role="draw"),
            Selection(f"{mid}-2", "2", p2, role="away"),
        ),
        observed_at=BASE_NOW,
        confirmed_at=confirmed_at,
        max_age=300.0,
    )


def _fx(fid: str = "fx1", at: float = BASE_NOW, markets: tuple[Market, ...] | None = None) -> Fixture:
    if markets is None:
        markets = (_market("m1", confirmed_at=at),)
    return Fixture(
        id=fid,
        name="Home - Away",
        sport_raw="football",
        sport="soccer",
        competition="Liga",
        home="Home",
        away="Away",
        start=at + 3600.0,
        confirmed_at=at,
        max_age=300.0,
        observed_at=at,
        markets=markets,
    )


class OddsStoreAndContractRegressionTests(unittest.TestCase):
    def test_finite_and_valid_price_huge_int_no_overflow(self):
        self.assertFalse(_finite(10**400))
        self.assertFalse(_finite(-(10**400)))
        self.assertFalse(valid_price(10**400))
        self.assertFalse(valid_price(-(10**400)))

    def test_batch_confirmed_validation_blocks_inf_nan_and_wrong_types(self):
        st = OddsStore(clock=lambda: BASE_NOW, identity_index=True)
        snap = Batch("BookA", "prematch", "ep", 1, SNAPSHOT, BASE_NOW, Health(True, "ok", (), 60.0), fixtures=(_fx("fx1", BASE_NOW),))
        self.assertEqual(st.apply(snap).status, APPLIED)

        for bad_ts in (float("inf"), float("-inf"), float("nan"), -5.0, 0.0, True, "bad", {"a": 1}, 10**400):
            b = Batch("BookA", "prematch", "ep", 2, DELTA, BASE_NOW, Health(True, "ok", (), 60.0),
                      after=1, confirmed=(("fx1", bad_ts),))  # type: ignore[arg-type]
            self.assertTrue(batch_problems(b), f"batch_problems missed confirmed={bad_ts!r}")
            st2 = OddsStore(clock=lambda: BASE_NOW)
            st2.apply(snap)
            res = st2.apply(b)
            self.assertEqual(res.status, REJECTED, bad_ts)
            stored_fx = st2.sources("BookA", BASE_NOW)[0].fixtures[0]
            self.assertEqual(stored_fx.confirmed_at, BASE_NOW)

        # Via from_json: confirmed with "inf" or True must fail validation / ContractError
        raw = to_json(Batch("BookA", "prematch", "ep", 2, DELTA, BASE_NOW, Health(True, "ok", (), 60.0),
                            after=1, confirmed=(("fx1", BASE_NOW + 1),)))
        for bad_pair in (["fx1", "inf"], ["fx1", True], [None, BASE_NOW + 1]):
            mut = copy.deepcopy(raw)
            mut["confirmed"] = [bad_pair]
            with self.assertRaises(ContractError):
                from_json(mut)

    def test_unhashable_and_malformed_types_never_crash_validation_or_store(self):
        # Unhashable Semantics.family / way, bool way
        self.assertTrue(Semantics(["winner"], 2).problems())  # type: ignore[arg-type]
        self.assertTrue(Semantics(WINNER, ["2"]).problems())  # type: ignore[arg-type]
        self.assertTrue(Semantics(RANGE, True, unit="goals").problems())  # type: ignore[arg-type]

        # Unhashable selection.id / selection.role / market.id
        bad_m = Market(
            ["m1"],  # type: ignore[arg-type]
            "Bad",
            (Selection(["s1"], "1", 2.1, role=["home"]),),  # type: ignore[arg-type]
            semantics=Semantics(WINNER, 2, MATCH, REGULATION),
        )
        self.assertTrue(market_problems(bad_m))
        self.assertTrue(bad_markets(_fx("fx1", markets=(bad_m,))))

        # Unhashable bookmaker/source/fixture.id + non-bool live + non-mapping extra
        st = OddsStore(clock=lambda: BASE_NOW, identity_index=True)
        res_env = st.apply(Batch(["BookA"], "prematch", "ep", 1, SNAPSHOT, BASE_NOW, Health(True, "ok", (), 60.0)))  # type: ignore[arg-type]
        self.assertEqual(res_env.status, REJECTED)

        bad_fx_id = replace(_fx("fx1"), id=["bad"])  # type: ignore[arg-type]
        res_id = st.apply(Batch("BookA", "prematch", "ep", 1, SNAPSHOT, BASE_NOW, Health(True, "ok", (), 60.0), fixtures=(bad_fx_id,)))
        self.assertEqual(res_id.status, APPLIED)
        self.assertEqual(st.sources("BookA", BASE_NOW)[0].fixtures, ())

        bad_live_extra = replace(_fx("fx1"), live="false", extra=[1, 2])  # type: ignore[arg-type]
        self.assertTrue(fixture_problems(bad_live_extra))

        # partial_overview + non-numeric m.observed_at must not crash market_confirmed_at
        fx_po = replace(_fx("fx1"), extra={"partial_overview": True})
        m_po = replace(_market("m1", confirmed_at=None), observed_at=[])  # type: ignore[arg-type]
        self.assertEqual(market_confirmed_at(fx_po, m_po), (None, "unconfirmed"))

        # from_json malformed health.reasons, coverage.gaps, coverage.declared, extra, deeply nested Semantics.parts
        base = to_json(Batch("BookA", "prematch", "ep", 1, SNAPSHOT, BASE_NOW, Health(True, "ok", (), 60.0),
                             fixtures=(_fx("fx1"),), coverage=Coverage({"fixtures": 1}, {}, True, ())))
        for mutate in (
            lambda d: d["health"].__setitem__("reasons", 123),
            lambda d: d["coverage"].__setitem__("gaps", None),
            lambda d: d["coverage"].__setitem__("declared", [1, 2]),
            lambda d: d["fixtures"][0].__setitem__("extra", [1, 2]),
            lambda d: d["fixtures"][0]["markets"][0].__setitem__("extra", "bad"),
            lambda d: d["fixtures"][0]["markets"][0]["selections"][0].__setitem__("extra", True),
        ):
            mut = copy.deepcopy(base)
            mutate(mut)
            with self.assertRaises(ContractError):
                from_json(mut)

        # Deeply nested Semantics.parts raises ContractError instead of RecursionError
        deep_sem: dict = {"family": "winner", "way": 2}
        for _ in range(1200):
            deep_sem = {"family": "combo", "way": 2, "parts": [deep_sem]}
        mut_deep = copy.deepcopy(base)
        mut_deep["fixtures"][0]["markets"][0]["semantics"] = deep_sem
        with self.assertRaises(ContractError):
            from_json(mut_deep)

    def test_stale_old_epoch_and_same_epoch_snapshots_after_gap_rejected(self):
        st = OddsStore(clock=lambda: BASE_NOW)
        f1 = _fx("f1", BASE_NOW)
        f2 = _fx("f2", BASE_NOW)
        self.assertEqual(st.apply(Batch("BookA", "prematch", "e1", 1, SNAPSHOT, BASE_NOW, Health(True, "ok", (), 60.0), fixtures=(f1,))).status, APPLIED)
        # Delta from new epoch e2 at seq 5 creates GAP with ahead=('e2', 5)
        self.assertEqual(st.apply(Batch("BookA", "prematch", "e2", 5, DELTA, BASE_NOW + 1, Health(True, "ok", (), 60.0), after=4, fixtures=(f2,))).status, GAP)
        # Stale snapshot from OLD epoch e1 (even with higher seq=9) MUST be rejected as GAP!
        res = st.apply(Batch("BookA", "prematch", "e1", 9, SNAPSHOT, BASE_NOW + 2, Health(True, "ok", (), 60.0), fixtures=()))
        self.assertEqual(res.status, GAP)
        self.assertEqual({f.id for f in st.sources("BookA", BASE_NOW + 2)[0].fixtures}, {"f1"})
        # New epoch e2 snapshot succeeds
        res_ok = st.apply(Batch("BookA", "prematch", "e2", 1, SNAPSHOT, BASE_NOW + 3, Health(True, "ok", (), 60.0), fixtures=(f2,)))
        self.assertEqual(res_ok.status, APPLIED)
        self.assertEqual({f.id for f in st.sources("BookA", BASE_NOW + 3)[0].fixtures}, {"f2"})

    def test_duplicate_fixture_id_in_single_batch_preserves_newer_observation(self):
        st = OddsStore(clock=lambda: BASE_NOW, identity_index=True)
        fx_new = _fx("dup1", BASE_NOW, markets=(_market("m1", 2.5, 3.2, 3.1, confirmed_at=BASE_NOW),))
        fx_old = _fx("dup1", BASE_NOW - 100.0, markets=(_market("m1", 1.8, 3.5, 4.5, confirmed_at=BASE_NOW - 100.0),))
        res = st.apply(Batch("BookA", "prematch", "e1", 1, SNAPSHOT, BASE_NOW, Health(True, "ok", (), 60.0), fixtures=(fx_new, fx_old)))
        self.assertEqual(res.status, APPLIED)
        fxs = st.sources("BookA", BASE_NOW)[0].fixtures
        self.assertEqual(len(fxs), 1)
        self.assertEqual(fxs[0].confirmed_at, BASE_NOW)
        self.assertEqual(fxs[0].markets[0].selections[0].price, 2.5)

    def test_batch_builder_out_of_order_market_times_do_not_regress(self):
        t0 = BASE_NOW
        bb = BatchBuilder("BookA", "prematch", clock=lambda: t0)
        fx0 = _fx("f1", t0)
        tok = Same(("f1",))
        bb.build([Item("f1", tok, t0, lambda: fx0, markets=(("m1", t0),))], Health(True, "ok", (), 60.0))
        b2 = bb.build([Item("f1", tok, t0 + 30.0, lambda: fx0, markets=(("m1", t0 + 30.0),))], Health(True, "ok", (), 60.0))
        self.assertEqual(b2.market_confirmed, (("f1", "m1", t0 + 30.0),))
        # Out-of-order older timestamp t0 + 5
        b3 = bb.build([Item("f1", tok, t0 + 5.0, lambda: fx0, markets=(("m1", t0 + 5.0),))], Health(True, "ok", (), 60.0))
        self.assertEqual(b3.market_confirmed, ())
        # Another still-stale timestamp t0 + 10 MUST NOT be emitted as newer than t0 + 30!
        b4 = bb.build([Item("f1", tok, t0 + 10.0, lambda: fx0, markets=(("m1", t0 + 10.0),))], Health(True, "ok", (), 60.0))
        self.assertEqual(b4.market_confirmed, ())

    def test_batch_builder_mixed_forward_and_regressed_or_partial_markets_preserve_max(self):
        t0 = BASE_NOW
        bb = BatchBuilder("BookA", "prematch", clock=lambda: t0)
        fx0 = _fx("f1", t0)
        tok = Same(("f1",))
        bb.build(
            [Item("f1", tok, t0, lambda: fx0, markets=(("m1", t0 + 30.0), ("m2", t0 + 10.0)))],
            Health(True, "ok", (), 60.0),
        )
        # m1 regresses (t0 + 5 < t0 + 30) while m2 advances (t0 + 25 > t0 + 10)
        b2 = bb.build(
            [Item("f1", tok, t0 + 25.0, lambda: fx0, markets=(("m1", t0 + 5.0), ("m2", t0 + 25.0)))],
            Health(True, "ok", (), 60.0),
        )
        self.assertEqual(b2.market_confirmed, (("f1", "m2", t0 + 25.0),))
        # m1 must still retain t0 + 30.0 so a subsequent t0 + 15.0 is NOT re-emitted
        b3 = bb.build(
            [Item("f1", tok, t0 + 25.0, lambda: fx0, markets=(("m1", t0 + 15.0), ("m2", t0 + 25.0)))],
            Health(True, "ok", (), 60.0),
        )
        self.assertEqual(b3.market_confirmed, ())
        # Partial tuple advancing only m2 must NOT drop m1's tracked max timestamp
        b4 = bb.build(
            [Item("f1", tok, t0 + 40.0, lambda: fx0, markets=(("m2", t0 + 40.0),))],
            Health(True, "ok", (), 60.0),
        )
        self.assertEqual(b4.market_confirmed, (("f1", "m2", t0 + 40.0),))
        b5 = bb.build(
            [Item("f1", tok, t0 + 40.0, lambda: fx0, markets=(("m1", t0 + 20.0), ("m2", t0 + 40.0)))],
            Health(True, "ok", (), 60.0),
        )
        self.assertEqual(b5.market_confirmed, ())
        # Pure monotonic forward update reuses caller tuple without allocation churn
        mono = (("m1", t0 + 50.0), ("m2", t0 + 50.0))
        b6 = bb.build([Item("f1", tok, t0 + 50.0, lambda: fx0, markets=mono)], Health(True, "ok", (), 60.0))
        self.assertEqual(b6.market_confirmed, (("f1", "m1", t0 + 50.0), ("f1", "m2", t0 + 50.0)))
        self.assertIs(bb._sent["f1"][2], mono)
        # NaN timestamp alongside an advancing market MUST NOT poison self._sent
        b7 = bb.build(
            [Item("f1", tok, t0 + 60.0, lambda: fx0, markets=(("m1", float("nan")), ("m2", t0 + 60.0)))],
            Health(True, "ok", (), 60.0),
        )
        self.assertEqual(b7.market_confirmed, (("f1", "m2", t0 + 60.0),))
        b8 = bb.build(
            [Item("f1", tok, t0 + 70.0, lambda: fx0, markets=(("m1", t0 + 70.0), ("m2", t0 + 60.0)))],
            Health(True, "ok", (), 60.0),
        )
        self.assertEqual(b8.market_confirmed, (("f1", "m1", t0 + 70.0),))
        # Mutable list caller MUST NOT be aliased into self._sent
        mutable = [("m1", t0 + 80.0), ("m2", t0 + 80.0)]
        b9 = bb.build([Item("f1", tok, t0 + 80.0, lambda: fx0, markets=mutable)], Health(True, "ok", (), 60.0))
        self.assertEqual(b9.market_confirmed, (("f1", "m1", t0 + 80.0), ("f1", "m2", t0 + 80.0)))
        self.assertIsInstance(bb._sent["f1"][2], tuple)
        mutable[0] = ("m1", 0.0)
        b10 = bb.build([Item("f1", tok, t0 + 80.0, lambda: fx0, markets=(("m1", t0 + 75.0), ("m2", t0 + 80.0)))], Health(True, "ok", (), 60.0))
        self.assertEqual(b10.market_confirmed, ())

    def test_merge_partial_and_authoritative_ignores_non_finite_timestamps(self):
        m1 = _market("m1", confirmed_at=100.0)
        m2 = _market("m2", confirmed_at=120.0)
        state, auth_at = merge_partial_and_authoritative({}, {"m1": m1}, request_started_at=100.0, authoritative=True)
        state, auth_at = merge_partial_and_authoritative(
            state, {"m2": m2}, request_started_at=120.0, authoritative=False, last_authoritative_started_at=auth_at
        )
        for bad_t in (float("nan"), float("inf"), float("-inf"), 10**400, True):
            for is_auth in (True, False):
                s2, a2 = merge_partial_and_authoritative(
                    state, {"m3": m1}, request_started_at=bad_t, authoritative=is_auth, last_authoritative_started_at=auth_at
                )
                self.assertEqual(set(s2.keys()), {"m1", "m2"}, (bad_t, is_auth))
                self.assertEqual(a2, 100.0, (bad_t, is_auth))

    def test_batch_non_iterable_collections_and_non_object_items_never_crash(self):
        # 1) Non-iterable Batch.fixtures / removed / confirmed / market_confirmed must not crash batch_problems/apply
        st = OddsStore(clock=lambda: BASE_NOW, identity_index=True)
        for field_name in ("fixtures", "removed", "confirmed", "market_confirmed"):
            b = replace(
                Batch("BookA", "prematch", "ep", 1, SNAPSHOT, BASE_NOW, Health(True, "ok", (), 60.0)),
                **{field_name: 123},
            )
            self.assertTrue(batch_problems(b), f"batch_problems missed non-iterable {field_name}")
            self.assertEqual(st.apply(b).status, REJECTED, field_name)
        self.assertTrue(batch_problems("not_a_batch"))  # type: ignore[arg-type]
        self.assertEqual(st.apply("not_a_batch").status, REJECTED)  # type: ignore[arg-type]

        # 2) Non-Fixture element in Batch.fixtures=(123,) and non-Market element in Fixture.markets=(123,)
        b_bad_fx = Batch("BookA", "prematch", "ep", 1, SNAPSHOT, BASE_NOW, Health(True, "ok", (), 60.0),
                         fixtures=(123,))  # type: ignore[arg-type]
        self.assertEqual(st.apply(b_bad_fx).status, APPLIED)
        self.assertEqual(st.sources("BookA", BASE_NOW)[0].fixtures, ())

        good_m = _market("m1", confirmed_at=BASE_NOW)
        fx_bad_m = replace(_fx("fx_mixed", BASE_NOW), markets=(good_m, 123))  # type: ignore[arg-type]
        b_bad_m = Batch("BookA", "prematch", "ep", 2, SNAPSHOT, BASE_NOW, Health(True, "ok", (), 60.0),
                        fixtures=(fx_bad_m,))
        self.assertEqual(st.apply(b_bad_m).status, APPLIED)
        kept_fx, = st.sources("BookA", BASE_NOW)[0].fixtures
        self.assertEqual([m.id for m in kept_fx.markets], ["m1"])
        # bad_markets on non-iterable markets must also not crash
        self.assertEqual(bad_markets(replace(_fx("fx1", BASE_NOW), markets=123)), {})  # type: ignore[arg-type]


class IngestionPipelineRegressionTests(unittest.TestCase):
    def test_wire_serve_malformed_ipv6_url_and_clock_skew_nan_and_remote_names_accept(self):
        st = OddsStore(clock=lambda: BASE_NOW)
        srv = wire.serve(st, "127.0.0.1", 0, token="tok")
        port = srv.server_address[1]
        try:
            for req in (
                b"GET http://[::1/healthz HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
                b"POST http://[::1/odds/v1/boost HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Odds-Token: tok\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
            ):
                with socket.create_connection(("127.0.0.1", port), timeout=2.0) as s:
                    s.settimeout(2.0)
                    s.sendall(req)
                    chunks = []
                    while part := s.recv(65536):
                        chunks.append(part)
                data = b"".join(chunks)
                self.assertTrue(data, "wire.serve crashed on malformed IPv6 URL")
                self.assertTrue(data.startswith(b"HTTP/1.0 400") or data.startswith(b"HTTP/1.1 400"), data[:80])
        finally:
            srv.shutdown()
            srv.server_close()

        # clock_skew must NEVER hide NaN/Inf as 0.0
        self.assertFalse(math.isfinite(wire.clock_skew(float("nan"), 1000.0, 1000.5)))
        self.assertFalse(math.isfinite(wire.clock_skew(float("inf"), 1000.0, 1000.5)))

        # RemoteAdapter._names must survive non-list / non-dict / unhashable source payloads
        info = BookmakerInfo("fake", "FakeBook", "fake", "https://fake.example", True, False)
        for payload in ("bad", None, 123, {"a": 1}, [None], [{"bookmaker": "FakeBook", "source": ["bad"]}]):
            class _FakeHTTP:
                def get(self, *a, **kw):
                    class _R:
                        def raise_for_status(self): pass
                        def json(self): return payload
                    return _R()
            ra = wire.RemoteAdapter(info, "http://127.0.0.1:1", http=_FakeHTTP(), clock=lambda: BASE_NOW)
            _b, names, err = ra._names("http://127.0.0.1:1")
            self.assertTrue(names is None or all(isinstance(n, str) and n for n in names), (payload, names, err))

        # RemoteAdapter._accept catches RecursionError
        ra = wire.RemoteAdapter(info, "http://127.0.0.1:1", clock=lambda: BASE_NOW)
        fut: Future = Future()
        fut.set_exception(RecursionError("deep"))
        errs: list[str] = []
        self.assertIsNone(ra._accept(fut, "http://127.0.0.1:1", "prematch", (), BASE_NOW, errs))
        self.assertTrue(errs)

    def test_vectors_decode_rejects_nan_inf_timestamps(self):
        base = to_json(Batch("BookA", "prematch", "ep", 1, SNAPSHOT, BASE_NOW, Health(True, "ok", (), 60.0),
                             fixtures=(_fx("fx1"),)))
        header = {k: v for k, v in base.items() if k != "fixtures"}
        for bad_ref in ([0, float("nan"), BASE_NOW, "ws"], [0, BASE_NOW, float("inf"), "ws"]):
            row = {**copy.deepcopy(base["fixtures"][0]), "markets": [bad_ref]}
            with self.assertRaises(ContractError):
                vectors.decode(header, [row], {"fx1": (_market(),)})

    def test_refresh_result_from_json_and_backward_clock_cooldown(self):
        for bad in (False, "str", [1, 2], None):
            rr = RefreshResult.from_json(bad)  # type: ignore[arg-type]
            self.assertEqual(rr.status, STATUS_ERROR)
        rr2 = RefreshResult.from_json({"status": "refreshed", "elapsed_ms": float("-inf"), "fixture_confirmed_at": []})
        self.assertEqual(rr2.elapsed_ms, 0)
        self.assertIsNone(rr2.fixture_confirmed_at)

        # Backward clock skew must NOT lock RefreshCoordinator in cooldown
        now_box = [2000.0]
        coord = RefreshCoordinator(clock=lambda: now_box[0], cooldown_sec=15.0)
        fx_old = _fx("f1", 1900.0)
        r1 = coord.execute(
            RefreshRequest("BookA", "f1", market_ids=("m1",)),
            get_current=lambda: fx_old,
            get_source_state=lambda: ("HEALTHY", True),
            perform_refresh=lambda r: (STATUS_REFRESHED, _fx("f1", now_box[0]), None),
        )
        self.assertEqual(r1.status, STATUS_REFRESHED)
        now_box[0] = 1900.0  # NTP backward step
        r2 = coord.execute(
            RefreshRequest("BookA", "f1", market_ids=("m1",)),
            get_current=lambda: _fx("f1", 1800.0),
            get_source_state=lambda: ("HEALTHY", True),
            perform_refresh=lambda r: (STATUS_REFRESHED, _fx("f1", now_box[0]), None),
        )
        self.assertNotEqual(r2.status, STATUS_COOLDOWN)

    def test_publish_sink_non_dict_error_infinite_retry_after_and_bool_seq(self):
        for payload in ([], 123, None):
            class _ErrHTTP:
                def post(self, *a, **kw):
                    class _R:
                        status_code = 500
                        headers = {"Retry-After": "9" * 400}
                        def json(self): return payload
                    return _R()
            sink = HttpSink("http://127.0.0.1:9999", "tok", http=_ErrHTTP())
            with self.assertRaises(SinkError) as cm:
                sink.send({"protocol": publish.PROTOCOL, "batches": []})
            self.assertIsNone(cm.exception.retry_after)

        # Non-ASCII unicode digits like "²" or "٣" in Retry-After must raise SinkError(retry_after=None), not ValueError
        for bad_ra in ("²", "٣", "①", "1.²"):
            class _UnicodeRaHTTP:
                def post(self, *a, **kw):
                    class _R:
                        status_code = 429
                        headers = {"Retry-After": bad_ra}
                        def json(self): return {"error": "rate_limited"}
                    return _R()
            sink_u = HttpSink("http://127.0.0.1:9999", "tok", http=_UnicodeRaHTTP())
            with self.assertRaises(SinkError) as cm:
                sink_u.send({"protocol": publish.PROTOCOL, "batches": []})
            self.assertIsNone(cm.exception.retry_after, bad_ra)

        sink2 = HttpSink("http://127.0.0.1:9999", "tok")
        pub = Publisher(ExportFeed("http://127.0.0.1:9998"), sink2, clock=lambda: BASE_NOW)
        pub._adopt([])  # type: ignore[arg-type]
        pub._adopt({
            "results": [None, "bad", {"bookmaker": "BookA", "source": "pre"}],
            "cursors": [None, {"bookmaker": "BookA", "source": "pre", "epoch": "e1", "seq": True}],
        })
        self.assertIsNone(pub.streams[("BookA", "pre")].cursor)

    def test_freshness_policy_rejects_bool_str_and_huge_int(self):
        pol = PrematchFreshnessPolicy(mode=UNIFIED_300S_MODE)
        for bad_age in (True, False, "5.0", 10**400, float("nan"), float("inf"), None):
            ok, why = pol.check_publish_freshness(bad_age, trusted_confirmation=True)  # type: ignore[arg-type]
            self.assertFalse(ok, (bad_age, why))
            self.assertTrue(pol.requires_fresh_confirmation(bad_age), bad_age)  # type: ignore[arg-type]
        self.assertEqual(pol.horizon_bucket("bad", BASE_NOW), "gt_24h")  # type: ignore[arg-type]
        self.assertEqual(pol.publish_age_limit("bad"), pol.publish_max_age_sec)  # type: ignore[arg-type]

    def test_overlap_and_transport_deep_recursion_and_huge_int(self):
        deep: object = 1
        for _ in range(1200):
            deep = [deep]
        with self.assertRaises(jsonpatch.PatchError):
            jsonpatch.apply_patch({}, [{"op": "add", "path": "/x", "value": deep}])

        ar = rate.AdaptiveRate("s", "p", 2.0, clock=lambda: BASE_NOW)
        ar.use_transport_timing()
        ar.record_transport_timing(10**400, 10**400)
        self.assertEqual(ar.timed, 0)

        bad_ov = overlap.sample_overlap_snapshot(BASE_NOW)
        bad_ov["generated_at"] = 10**400
        with self.assertRaises(ValueError):
            parse_overlap_snapshot(bad_ov)

    def test_runner_reports_concurrent_status_safety(self):
        st = OddsStore(clock=lambda: BASE_NOW)

        class _Ad:
            info = BookmakerInfo("conc", "ConcBook", "ConcBook", "https://conc.example", True, True)
            def __init__(self):
                self._bb = BatchBuilder("ConcBook", "prematch", lambda: BASE_NOW)
            def start(self): pass
            def stop(self): pass
            def collect(self):
                return [self._bb.build([Item.of(_fx("rf1", BASE_NOW))], Health(True, "ok", (), 60.0))]
            def resync(self, s): self._bb.reset()
            def ready(self, live): return True
            def status(self): return {}

        r = runtime.Runner(_Ad(), st)
        r.pump()
        errors: list[Exception] = []
        with tempfile.TemporaryDirectory() as tmp:
            status_path = Path(tmp) / "ingest_status.json"
            saved = dict(runtime._RUNNERS)
            with runtime._LOCK:
                runtime._RUNNERS["conc"] = r
            try:
                def _mutate():
                    try:
                        for i in range(150):
                            with r._reports_lock:
                                r.reports[bool(i & 1)] = bridge.Report("ConcBook", bool(i & 1), BASE_NOW)
                                if i % 2 == 0:
                                    r.reports.pop(not bool(i & 1), None)
                    except Exception as exc:
                        errors.append(exc)

                def _read():
                    try:
                        for i in range(150):
                            r.status(BASE_NOW)
                            if i % 10 == 0:
                                runtime.write_status(BASE_NOW + i * 60.0, path=status_path, force=True)
                    except Exception as exc:
                        errors.append(exc)

                t1 = threading.Thread(target=_mutate)
                t2 = threading.Thread(target=_read)
                t1.start()
                t2.start()
                t1.join(timeout=10.0)
                t2.join(timeout=10.0)
                self.assertFalse(t1.is_alive() or t2.is_alive())
                self.assertEqual(errors, [])
            finally:
                with runtime._LOCK:
                    runtime._RUNNERS.clear()
                    runtime._RUNNERS.update(saved)

    def test_vectors_encode_byte_equivalence_and_basis_isolation(self):
        import json
        import marshal
        from hashlib import blake2b
        from types import MappingProxyType
        from . import contract as c

        enc_json = json.JSONEncoder(ensure_ascii=False, separators=(",", ":")).encode

        def ref_encode(batch, basis):
            yield (enc_json(c._batch_out(batch)) + "\n").encode()
            for fid in batch.removed:
                basis.pop(fid, None)
            for fixture in batch.fixtures:
                prev = basis.get(fixture.id, {})
                head = c._fixture_out(fixture, compact=True)
                rows = head["markets"]
                index = {}
                for i, row in enumerate(rows):
                    observed = row.pop("observed_at")
                    confirmed = row.pop("confirmed_at", None)
                    transport = row.pop("transport")
                    try:
                        raw = marshal.dumps(row, 2)
                    except ValueError:
                        raw = enc_json(row).encode()
                    key = blake2b(raw, digest_size=16).digest()
                    pos = prev.get(key)
                    if pos is not None:
                        rows[i] = [pos, observed, confirmed, transport]
                    else:
                        row["observed_at"] = observed
                        if confirmed is not None:
                            row["confirmed_at"] = confirmed
                        row["transport"] = transport
                    index[key] = i
                basis[fixture.id] = index
                yield (enc_json(head) + "\n").encode()

        m_extra = {"flag": 1, "zero": 0.0}
        s_extra = {"k": "v"}
        combo = c.Semantics(
            c.COMBO, 6, "match", c.REGULATION, None, None, None,
            (c.Semantics(c.WINNER, 3), c.Semantics(c.TOTALS, 2, "match", c.REGULATION, "goals", 2.5)),
        )
        m1 = c.Market(
            "m1", "Combo",
            (c.Selection("s1", "A", 2.0, c.OPEN, "home+over", s_extra),
             c.Selection("s2", "B", 3.5, c.SUSPENDED, None, MappingProxyType({}))),
            "C1", c.OPEN, combo, None, BASE_NOW, 900.0, "rest", BASE_NOW, 60.0, m_extra,
        )
        m2 = c.Market(
            "m2", "Total",
            (c.Selection("o", "Over", 1.9, c.OPEN, "over", {}),
             c.Selection("u", "Under", 1.9, c.OPEN, "under", {})),
            "T1", c.OPEN, c.Semantics(c.TOTALS, 2, "match", c.REGULATION, "goals", 2.5),
            "note", BASE_NOW, None, "rest", None, None, MappingProxyType({"p": True}),
        )
        fx = c.Fixture("f1", "H - A", "soccer", BASE_NOW, 60.0, (m1, m2), "soccer", "L", "lid", "H", "A", BASE_NOW + 3600)
        b_snap = c.Batch("BookA", "prematch", "ep", 1, c.SNAPSHOT, BASE_NOW, c.Health(True, "ok", (), 60.0), None, (fx,))
        ref_b, new_b = {}, {}
        self.assertEqual(b"".join(ref_encode(b_snap, ref_b)), b"".join(vectors.encode(b_snap, new_b)))
        # Ensure basis stores only 16-byte digests (no Market/extra object references)
        self.assertTrue(all(type(k) is bytes and len(k) == 16 and type(v) is int for k, v in new_b["f1"].items()))

        # 100% hit delta with changed timestamps/transport (confirmed_at None vs float)
        m1_t = c.Market(**{**{f: getattr(m1, f) for f in m1.__slots__}, "observed_at": BASE_NOW + 2, "confirmed_at": BASE_NOW + 2, "transport": "ws"})
        m2_t = c.Market(**{**{f: getattr(m2, f) for f in m2.__slots__}, "observed_at": BASE_NOW + 2, "confirmed_at": None, "transport": "ws"})
        fx_t = c.Fixture(**{**{f: getattr(fx, f) for f in fx.__slots__}, "markets": (m1_t, m2_t)})
        b_hit = c.Batch("BookA", "prematch", "ep", 2, c.DELTA, BASE_NOW + 2, c.Health(True, "ok", (), 60.0), 1, (fx_t,))
        self.assertEqual(b"".join(ref_encode(b_hit, ref_b)), b"".join(vectors.encode(b_hit, new_b)))
        hit_rows = [json.loads(chunk) for chunk in list(vectors.encode(b_hit, dict(new_b)))]
        self.assertEqual(hit_rows[1]["markets"], [[0, BASE_NOW + 2, BASE_NOW + 2, "ws"], [1, BASE_NOW + 2, None, "ws"]])

        # True vs 1 vs 1.0 and -0.0 vs +0.0 and in-place extra mutation must miss (never reuse stale row!)
        m_extra["flag"] = True
        m_extra["zero"] = -0.0
        s_extra["k"] = "v2"
        b_mut = c.Batch("BookA", "prematch", "ep", 3, c.DELTA, BASE_NOW + 3, c.Health(True, "ok", (), 60.0), 2, (fx_t,))
        ref_mut = b"".join(ref_encode(b_mut, ref_b))
        new_mut = b"".join(vectors.encode(b_mut, new_b))
        self.assertEqual(ref_mut, new_mut)
        mut_rows = [json.loads(chunk) for chunk in new_mut.splitlines()]
        self.assertIsInstance(mut_rows[1]["markets"][0], dict)
        self.assertIsInstance(mut_rows[1]["markets"][1], list)

        # Removal clears basis
        b_rm = c.Batch("BookA", "prematch", "ep", 4, c.DELTA, BASE_NOW + 4, c.Health(True, "ok", (), 60.0), 3, (), ("f1",))
        self.assertEqual(b"".join(ref_encode(b_rm, ref_b)), b"".join(vectors.encode(b_rm, new_b)))
        self.assertNotIn("f1", new_b)

    def test_vectors_hit_header_preserves_legacy_ref_normalization(self):
        import json
        from dataclasses import replace
        from . import contract as c

        enc_json = json.JSONEncoder(ensure_ascii=False, separators=(",", ":")).encode

        def legacy_hit_encode(batch, basis):
            """Pôvodná hit-delta cesta: replace() znovu spustí Fixture.__post_init__."""
            yield (enc_json(c._batch_out(batch)) + "\n").encode()
            for fixture in batch.fixtures:
                head = c._fixture_out(replace(fixture, markets=()), compact=True)
                rows = []
                index = {}
                for i, market in enumerate(fixture.markets):
                    key = vectors._market_key(market)
                    pos = basis[fixture.id].get(key)
                    if pos is not None:
                        rows.append([pos, market.observed_at, market.confirmed_at, market.transport])
                    else:
                        rows.append(vectors._reorder_market_row(c._market_out(market, True)))
                    index[key] = i
                head["markets"] = rows
                basis[fixture.id] = index
                yield (enc_json(head) + "\n").encode()

        def make_fixture():
            market = c.Market(
                "m1", "1X2",
                (c.Selection("h", "Home", 2.0, c.OPEN, "home"),
                 c.Selection("a", "Away", 2.0, c.OPEN, "away")),
                semantics=c.Semantics(c.WINNER, 2), observed_at=BASE_NOW,
                confirmed_at=BASE_NOW, max_age=60.0,
            )
            return c.Fixture("f1", "H - A", "soccer", BASE_NOW, 60.0, (market,), refs={"initial": "yes"})

        def make_batch(seq, kind, fixture):
            return c.Batch("BookA", "prematch", "ep", seq, kind, BASE_NOW + seq,
                           c.Health(True, "ok", (), 60.0),
                           after=seq - 1 if kind == c.DELTA else None, fixtures=(fixture,))

        fixture = make_fixture()
        self.assertNotIn("markets", c._fixture_out(fixture, compact=True, markets=False))
        cases = {
            "valid str": {"new": "2"},
            "int value": {"new": 2},
            "invalid entries": {"": "x", "blank": " ", "bool": True, "float": 1.5, "none": None},
            "non-str keys": {5: "x", True: "y"},
        }
        for name, changes in cases.items():
            with self.subTest(name):
                fixture = make_fixture()
                basis = {}
                list(vectors.encode(make_batch(1, c.SNAPSHOT, fixture), basis))
                fixture.refs.update(changes)       # in-place zmena po konštrukcii aj prvej snímke
                delta = make_batch(2, c.DELTA, fixture)
                expected = b"".join(legacy_hit_encode(delta, dict(basis)))
                actual = b"".join(vectors.encode(delta, dict(basis)))
                self.assertEqual(actual, expected)


if __name__ == "__main__":
    unittest.main()
