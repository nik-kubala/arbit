"""Regression and equivalence tests for ingest/tracker/resolve/bridge performance optimizations.

Run:
    python3 -m unittest surebet.tests_ingest_bridge_perf
"""
from __future__ import annotations

import math
import tempfile
import threading
import unittest
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import MappingProxyType, SimpleNamespace

from surebet.ingestion import bridge
from surebet.ingestion.contract import (
    BTTS,
    CLOCK_AHEAD_SEC,
    CLOSED,
    COMBO,
    DELTA,
    DOUBLE_CHANCE,
    HANDICAP,
    MATCH,
    OPEN,
    RANGE,
    REGULATION,
    SNAPSHOT,
    SUSPENDED,
    TOTALS,
    WINNER,
    Batch,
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
    market_min_multiple,
    market_problems,
    selection_min_multiple,
    to_json,
    valid_price,
)
from surebet.ingestion.store import APPLIED, OddsStore
from surebet.inspector import resolve as res_mod
from surebet.inspector.history import History
from surebet.inspector.resolve import Stream, resolve, resolve_fixture
from surebet.inspector.tracker import Tracker

NOW = 1_800_000_000.0


class _CustomMapping(Mapping):
    def __init__(self, data: dict):
        self._d = dict(data)

    def __getitem__(self, key):
        return self._d[key]

    def __iter__(self):
        return iter(self._d)

    def __len__(self):
        return len(self._d)


class _Clock:
    def __init__(self, t: float = NOW):
        self.t = t

    def __call__(self) -> float:
        return self.t


def _sel(sid: str, price: float | None, role: str | None = None, status: str = OPEN, extra=None) -> Selection:
    return Selection(sid, sid, price, status=status, role=role, extra={} if extra is None else extra)


def _w3(mid: str, p1: float, px: float, p2: float, *, confirmed_at: float | None = NOW,
        max_age: float | None = 60.0, status: str = OPEN, extra=None, observed_at: float = NOW) -> Market:
    return Market(
        id=mid,
        name="1X2",
        type_id="1x2",
        status=status,
        semantics=Semantics(WINNER, 3, MATCH, REGULATION),
        selections=(
            _sel(f"{mid}-1", p1, "home"),
            _sel(f"{mid}-x", px, "draw"),
            _sel(f"{mid}-2", p2, "away"),
        ),
        observed_at=observed_at,
        confirmed_at=confirmed_at,
        max_age=max_age,
        extra={} if extra is None else extra,
    )


def _tot(mid: str, line: float, po: float, pu: float, *, confirmed_at: float | None = NOW,
         max_age: float | None = 60.0, status: str = OPEN, extra=None, observed_at: float = NOW) -> Market:
    return Market(
        id=mid,
        name=f"Total {line}",
        type_id=f"tot_{line}",
        status=status,
        semantics=Semantics(TOTALS, 2, MATCH, REGULATION, "goals", line),
        selections=(
            _sel(f"{mid}-o", po, "over"),
            _sel(f"{mid}-u", pu, "under"),
        ),
        observed_at=observed_at,
        confirmed_at=confirmed_at,
        max_age=max_age,
        extra={} if extra is None else extra,
    )


def _btts(mid: str, py: float, pn: float, *, confirmed_at: float | None = NOW,
          max_age: float | None = 60.0, status: str = OPEN, extra=None, observed_at: float = NOW) -> Market:
    return Market(
        id=mid,
        name="BTTS",
        type_id="btts",
        status=status,
        semantics=Semantics(BTTS, 2, MATCH, REGULATION),
        selections=(
            _sel(f"{mid}-y", py, "yes"),
            _sel(f"{mid}-n", pn, "no"),
        ),
        observed_at=observed_at,
        confirmed_at=confirmed_at,
        max_age=max_age,
        extra={} if extra is None else extra,
    )


def _fx(fid: str, markets: tuple[Market, ...], at: float = NOW, *, home: str = "Home FC", away: str = "Away FC",
        url: str = "https://book/e1", score: str | None = None, extra=None, refs=None,
        status: str = OPEN, complete: bool = True, max_age: float = 60.0, live: bool = False) -> Fixture:
    return Fixture(
        id=fid,
        name=f"{home} - {away}",
        sport_raw="football",
        sport="soccer",
        competition="Liga",
        home=home,
        away=away,
        start=at + 3600.0,
        live=live,
        status=status,
        complete=complete,
        confirmed_at=at,
        max_age=max_age,
        observed_at=at,
        url=url,
        score=score,
        refs={"sportradar": "sr-100"} if refs is None else refs,
        extra={} if extra is None else extra,
        markets=markets,
    )


def _event_snapshot_data(ev) -> dict:
    """Materialize an Event's quotes and header fields into a pure comparable structure."""
    mkts = {}
    for mk, outs in ev.markets.items():
        mkts[mk] = {
            role: [
                (q.bookmaker, q.price, q.link, q.updated, q.ref, q.expires, q.trace, q.continuity)
                for q in qs
            ]
            for role, qs in outs.items()
        }
    return {
        "id": ev.id,
        "sport": ev.sport,
        "league": ev.league,
        "home": ev.home,
        "away": ev.away,
        "start": ev.start,
        "native_start": ev.native_start,
        "live": ev.live,
        "score": ev.score,
        "clock": ev.clock,
        "competition_id": ev.competition_id,
        "refs": dict(ev.refs),
        "identity_source": ev.identity_source,
        "identity_conflict": ev.identity_conflict,
        "markets": mkts,
        "market_order": list(ev.markets),
    }


class ContractOptimizationTests(unittest.TestCase):
    def test_mapping_variants_and_invalid_extras(self):
        for mapping_extra in ({}, {"a": 1}, MappingProxyType({"k": "v"}), _CustomMapping({"x": 2})):
            m = _w3("m1", 2.0, 3.3, 3.8, extra=mapping_extra)
            m = replace(m, selections=tuple(replace(s, extra=mapping_extra) for s in m.selections))
            fx = _fx("f1", (m,), extra=mapping_extra, refs=mapping_extra if all(isinstance(v, str) for v in mapping_extra.values()) else {})
            self.assertEqual(market_problems(m), [])
            self.assertEqual(fixture_problems(fx), [])

        bad_m = replace(_w3("m1", 2.0, 3.3, 3.8), extra=[1, 2])  # type: ignore[arg-type]
        self.assertIn("neplatné extra trhu", market_problems(bad_m))

        bad_s = replace(_w3("m1", 2.0, 3.3, 3.8), selections=(
            Selection("s1", "1", 2.0, role="home", extra="not-a-map"),  # type: ignore[arg-type]
        ))
        self.assertIn("neplatné extra výberu", market_problems(bad_s))

        bad_fx = replace(_fx("f1", ()), extra=("bad",))  # type: ignore[arg-type]
        self.assertIn("neplatné extra zápasu", fixture_problems(bad_fx))

    def test_finite_valid_price_and_min_multiple_edge_cases(self):
        for good in (1.01, 2, 2.5, 100.0):
            self.assertTrue(valid_price(good))
        for bad in (1.0, 0.99, 0, -2.0, float("inf"), float("-inf"), float("nan"), True, False, 10**400, "2.0"):
            self.assertFalse(valid_price(bad), repr(bad))
        self.assertTrue(_finite(0.0))
        self.assertTrue(_finite(-42))
        self.assertFalse(_finite(10**400))
        self.assertFalse(_finite(True))

        for ex, expected in (
            ({}, 1),
            ({"min_multiple": None}, 1),
            ({"min_multiple": 1}, 1),
            ({"min_multiple": 1.0}, 1),
            ({"min_multiple": True}, 1),
            ({"min_multiple": 0}, 1),
            ({"min_multiple": -3}, 1),
            ({"min_multiple": "bad"}, 1),
            ({"min_multiple": 2}, 2),
            ({"min_multiple": "3"}, 3),
            (MappingProxyType({"min_multiple": 4}), 4),
            (_CustomMapping({"min_multiple": 5}), 5),
        ):
            m = _w3("m1", 2.0, 3.0, 4.0, extra=ex)
            s = _sel("s1", 2.0, "home", extra=ex)
            self.assertEqual(market_min_multiple(m), expected, repr(ex))
            self.assertEqual(selection_min_multiple(s), expected, repr(ex))

    def test_market_problems_semantics_and_roles(self):
        combo = Semantics(
            COMBO, 6,
            parts=(Semantics(WINNER, 3, MATCH, REGULATION), Semantics(BTTS, 2, MATCH, REGULATION)),
        )
        m_combo = Market("c1", "1X2+BTTS", (_sel("1", 3.2, "home+yes"), _sel("2", 4.1, "away+no")), semantics=combo)
        self.assertEqual(market_problems(m_combo), [])

        m_dup_role = Market("w", "1X2", (_sel("1", 2.0, "home"), _sel("2", 2.2, "home")),
                            semantics=Semantics(WINNER, 3, MATCH, REGULATION))
        self.assertTrue(any("nezodpovedajú" in p for p in market_problems(m_dup_role)))

        m_bad_role = Market("w", "1X2", (_sel("1", 2.0, "over"),),
                            semantics=Semantics(WINNER, 3, MATCH, REGULATION))
        self.assertTrue(any("nezodpovedajú" in p for p in market_problems(m_bad_role)))

        m_half = Market("h1", "1H", (_sel("1", 2.0, "home"), _sel("2", 3.0, "away")),
                        semantics=Semantics(WINNER, 2, "half1", REGULATION))
        self.assertEqual(market_problems(m_half), [])

        m_bad_period = Market("h2", "Bad", (_sel("1", 2.0, "home"),),
                              semantics=Semantics(WINNER, 2, "INVALID!", REGULATION))
        self.assertTrue(any("neplatné obdobie" in p for p in market_problems(m_bad_period)))

    def test_market_confirmed_at_provenance_and_strict(self):
        fx = _fx("f1", (), at=NOW)
        self.assertEqual(market_confirmed_at(fx, _w3("m", 2, 3, 4, confirmed_at=NOW + 5.0)), (NOW + 5.0, "market"))
        self.assertEqual(market_confirmed_at(fx, _w3("m", 2, 3, 4, confirmed_at=int(NOW) + 2)), (float(int(NOW) + 2), "market"))
        self.assertEqual(market_confirmed_at(fx, _w3("m", 2, 3, 4, confirmed_at=0.0)), (None, "unconfirmed"))
        self.assertEqual(market_confirmed_at(fx, _w3("m", 2, 3, 4, confirmed_at=float("nan"))), (None, "unconfirmed"))
        self.assertEqual(market_confirmed_at(fx, _w3("m", 2, 3, 4, confirmed_at=None)), (NOW, "fixture_explicit"))
        self.assertEqual(
            market_confirmed_at(fx, _w3("m", 2, 3, 4, confirmed_at=None, extra={"confirmed_by_fixture": False})),
            (None, "unconfirmed"),
        )
        fx_hdr = replace(fx, extra={"header_only_confirm": True})
        self.assertEqual(market_confirmed_at(fx_hdr, _w3("m", 2, 3, 4, confirmed_at=None)), (None, "unconfirmed"))
        fx_part = replace(fx, complete=False, extra={"partial_overview": True})
        m_old_obs = _w3("m", 2, 3, 4, confirmed_at=None, observed_at=NOW - 10.0)
        self.assertEqual(market_confirmed_at(fx_part, m_old_obs, strict=False), (None, "unconfirmed"))
        m_same_obs = _w3("m", 2, 3, 4, confirmed_at=None, observed_at=NOW)
        self.assertEqual(market_confirmed_at(fx_part, m_same_obs, strict=False), (NOW, "fixture_legacy"))
        self.assertEqual(market_confirmed_at(fx_part, m_same_obs, strict=True), (None, "unconfirmed"))

    def test_from_json_and_batch_problems_mapping_checks(self):
        fx = _fx("f1", (_w3("m1", 2.0, 3.2, 3.8),))
        b = Batch("BookA", "prematch", "e1", 1, SNAPSHOT, NOW, Health(True, "ok", (), 60.0),
                  fixtures=(fx,), coverage=Coverage({"fixtures": 1}, {"markets": 0}, True, ()))
        self.assertEqual(batch_problems(b), [])
        roundtrip = from_json(to_json(b))
        self.assertEqual(roundtrip.fixtures[0].id, "f1")


class StoreIncrementalValidationTests(unittest.TestCase):
    def test_reused_markets_and_duplicate_id_detection(self):
        clock = _Clock(NOW)
        st = OddsStore(clock, identity_index=True)
        m1 = _w3("m1", 2.0, 3.2, 3.8, confirmed_at=NOW)
        m2 = _tot("m2", 2.5, 1.9, 1.95, confirmed_at=NOW)
        fx0 = _fx("f1", (m1, m2), NOW)
        self.assertEqual(st.apply(Batch("BookA", "prematch", "e1", 1, SNAPSHOT, NOW, Health(True, "ok", (), 60.0), fixtures=(fx0,))).status, APPLIED)

        # 1) Exact same tuple (fx.markets is old.fixture.markets)
        fx1 = replace(fx0, confirmed_at=NOW + 1.0)
        self.assertEqual(st.apply(Batch("BookA", "prematch", "e1", 2, DELTA, NOW + 1.0, Health(True, "ok", (), 60.0), after=1, fixtures=(fx1,))).status, APPLIED)
        self.assertEqual(len(st.entry_fixture("BookA", "prematch", "f1").markets), 2)

        # 2) Reused selections with updated confirmed_at + reordered markets
        m2_reconf = replace(m2, confirmed_at=NOW + 2.0, observed_at=NOW + 2.0)
        fx2 = replace(fx1, confirmed_at=NOW + 2.0, markets=(m2_reconf, m1))
        self.assertEqual(st.apply(Batch("BookA", "prematch", "e1", 3, DELTA, NOW + 2.0, Health(True, "ok", (), 60.0), after=2, fixtures=(fx2,))).status, APPLIED)
        stored2 = st.entry_fixture("BookA", "prematch", "f1")
        self.assertEqual([m.id for m in stored2.markets], ["m2", "m1"])
        self.assertEqual(stored2.markets[0].confirmed_at, NOW + 2.0)

        # 3) Reused selections with INVALID confirmed_at MUST be caught & rejected!
        m2_bad_ts = replace(m2_reconf, confirmed_at=float("nan"))
        fx3 = replace(fx2, confirmed_at=NOW + 3.0, markets=(m2_bad_ts, m1))
        self.assertEqual(st.apply(Batch("BookA", "prematch", "e1", 4, DELTA, NOW + 3.0, Health(True, "ok", (), 60.0), after=3, fixtures=(fx3,))).status, APPLIED)
        stored3 = st.entry_fixture("BookA", "prematch", "f1")
        self.assertEqual([m.id for m in stored3.markets], ["m1"])

        # 4) Duplicate market IDs even when both are exact reused object `m1`
        fx4 = replace(fx3, confirmed_at=NOW + 4.0, markets=(m1, m1))
        self.assertEqual(st.apply(Batch("BookA", "prematch", "e1", 5, DELTA, NOW + 4.0, Health(True, "ok", (), 60.0), after=4, fixtures=(fx4,))).status, APPLIED)
        stored4 = st.entry_fixture("BookA", "prematch", "f1")
        self.assertEqual(stored4.markets, ())

    def test_mutable_selections_list_not_trusted_for_skip(self):
        clock = _Clock(NOW)
        st = OddsStore(clock)
        sels = [_sel("s1", 2.0, "home"), _sel("s2", 3.2, "draw"), _sel("s3", 3.8, "away")]
        m_mut = Market("m1", "1X2", sels, semantics=Semantics(WINNER, 3, MATCH, REGULATION), confirmed_at=NOW)  # type: ignore[arg-type]
        fx0 = _fx("f1", (m_mut,), NOW)
        self.assertEqual(st.apply(Batch("BookA", "prematch", "e1", 1, SNAPSHOT, NOW, Health(True, "ok", (), 60.0), fixtures=(fx0,))).status, APPLIED)
        # Mutate the list in place with an invalid price and re-upsert exact same tuple!
        sels[0] = _sel("s1", 0.5, "home")
        self.assertEqual(st.apply(Batch("BookA", "prematch", "e1", 2, DELTA, NOW + 1.0, Health(True, "ok", (), 60.0), after=1, fixtures=(fx0,))).status, APPLIED)
        self.assertEqual(st.entry_fixture("BookA", "prematch", "f1").markets, ())


class TrackerDiffEquivalenceTests(unittest.TestCase):
    def test_tracker_diff_counts_and_events_exact(self):
        with tempfile.TemporaryDirectory() as tmp:
            clock = _Clock(NOW)
            hist = History(f"{tmp}/h.sqlite", clock=clock, min_free_mb=0)
            try:
                tr = Tracker(hist, clock=clock)
                st = OddsStore(clock)
                m_fixed = _w3("m1", 2.0, 3.2, 3.8, confirmed_at=NOW)
                m_fx_ts = _tot("m2", 2.5, 1.9, 1.95, confirmed_at=None)
                m_hdr_block = _btts("m3", 1.8, 2.0, confirmed_at=None, extra={"confirmed_by_fixture": False})
                fx0 = _fx("f1", (m_fixed, m_fx_ts, m_hdr_block), NOW)

                def push(b: Batch):
                    validated: dict = {}
                    res = st.apply(b, validated=validated)
                    self.assertEqual(res.status, APPLIED)
                    tr.ingest(b, res.status, validated)

                push(Batch("BookA", "prematch", "e1", 1, SNAPSHOT, NOW, Health(True, "ok", (), 60.0), fixtures=(fx0,)))

                # Delta 1: fixture confirmed_at advances (+5s), m1 unchanged object (own confirmed_at=NOW),
                # m2 unchanged object (inherits fx.confirmed_at -> ADVANCES! 2 selections confirmed+unchanged),
                # m3 unchanged object (confirmed_by_fixture=False -> NOT advancing).
                clock.t = NOW + 5.0
                fx1 = replace(fx0, confirmed_at=NOW + 5.0, markets=(m_fixed, m_fx_ts, m_hdr_block))
                push(Batch("BookA", "prematch", "e1", 2, DELTA, clock.t, Health(True, "ok", (), 60.0), after=1, fixtures=(fx1,)))
                q = tr.sources[("BookA", "prematch")].counts(False, clock.t)
                self.assertEqual(q.totals["confirmed_selections"], 2)
                self.assertEqual(q.totals["unchanged"], 2)
                self.assertEqual(q.totals["refreshed"], 0)

                # Delta 2: m1 advances its own confirmed_at (+10s) reusing same selections tuple,
                # m2 changes one selection price (1.9 -> 2.05) with fx.confirmed_at +10s.
                clock.t = NOW + 10.0
                m1_adv = replace(m_fixed, confirmed_at=NOW + 10.0)
                m2_price = replace(m_fx_ts, selections=(_sel("m2-o", 2.05, "over"), m_fx_ts.selections[1]))
                fx2 = replace(fx1, confirmed_at=NOW + 10.0, markets=(m1_adv, m2_price, m_hdr_block))
                push(Batch("BookA", "prematch", "e1", 3, DELTA, clock.t, Health(True, "ok", (), 60.0), after=2, fixtures=(fx2,)))
                # m1_adv: +3 confirmed, +3 unchanged; m2_price: +2 confirmed, +1 unchanged, +1 price
                self.assertEqual(q.totals["confirmed_selections"], 2 + 5)
                self.assertEqual(q.totals["unchanged"], 2 + 4)
                self.assertEqual(q.totals["price"], 1)

                # Delta 3: clock_ahead market timestamp (> t + CLOCK_AHEAD_SEC) MUST NOT count as advancing!
                clock.t = NOW + 15.0
                m1_ahead = replace(m1_adv, confirmed_at=clock.t + CLOCK_AHEAD_SEC + 10.0)
                fx3 = replace(fx2, confirmed_at=NOW + 10.0, markets=(m1_ahead, m2_price, m_hdr_block))
                push(Batch("BookA", "prematch", "e1", 4, DELTA, clock.t, Health(True, "ok", (), 60.0), after=3, fixtures=(fx3,)))
                self.assertEqual(q.totals["confirmed_selections"], 7)
                self.assertEqual(q.totals["unchanged"], 6)
            finally:
                hist.close()


class ResolveSingleStreamTests(unittest.TestCase):
    def _stream(self, sid: str, fixtures, *, available=True, deadline=None, revisions=None, priority=0) -> Stream:
        sv = SimpleNamespace(
            source=sid,
            deadline=deadline,
            fixtures=tuple(fixtures),
            fixture_revisions=revisions,
            fixture_tokens={f.id: ("s1", 1, 1) for f in fixtures} if revisions is not None else None,
        )
        return Stream(sv, available, () if available else ("down",), priority)

    def test_single_stream_matches_resolve_fixture_and_preserves_immutability(self):
        f1 = _fx("e1", (_w3("m1", 2.0, 3.2, 3.8),), NOW)
        f2 = _fx("e2", (_tot("m2", 2.5, 1.9, 1.9),), NOW, live=True)

        # 1) With fixture_revisions: older Resolution keeps original deadline!
        memo: dict = {}
        s1 = self._stream("pre", (f1, f2), deadline=NOW + 30.0, revisions={"e1": (1, "ep", 1), "e2": (1, "ep", 1)})
        r_a = resolve([s1], memo)
        # Same Stream object -> exact object reuse!
        r_a_same = resolve([s1], memo)
        self.assertIs(r_a_same["e1"], r_a["e1"])

        # Advancing deadline on new Stream -> r_a keeps old deadline, r_b gets new deadline
        s2 = self._stream("pre", (f1, f2), deadline=NOW + 35.0, revisions={"e1": (1, "ep", 1), "e2": (1, "ep", 1)})
        r_b = resolve([s2], memo)
        self.assertEqual(r_a["e1"].deadline, NOW + 30.0)
        self.assertEqual(r_b["e1"].deadline, NOW + 35.0)
        self.assertIs(r_b["e1"].fixture, f1)

        # Removing f2 prunes memo
        s3 = self._stream("pre", (f1,), deadline=NOW + 40.0, revisions={"e1": (1, "ep", 1)})
        r_c = resolve([s3], memo)
        self.assertEqual(set(r_c), {"e1"})
        self.assertEqual(set(memo), {"e1"})

        # Unavailable stream matches resolve_fixture
        s_unavail = self._stream("pre", (f1,), available=False, deadline=NOW + 40.0, revisions={"e1": (1, "ep", 1)})
        r_un = resolve([s_unavail], memo)
        r_ref = resolve_fixture("e1", [(s_unavail, f1)])
        self.assertIsNone(r_un["e1"].fixture)
        self.assertEqual(r_un["e1"].reason, r_ref.reason)
        self.assertEqual(r_un["e1"].detail, r_ref.detail)

        # 2) Without fixture_revisions: mutable compat mode (r2 is r1)
        memo_mut: dict = {}
        sm1 = self._stream("pre", (f1,), deadline=NOW + 30.0, revisions=None)
        rm1 = resolve([sm1], memo_mut)["e1"]
        sm2 = self._stream("pre", (f1,), deadline=NOW + 99.0, revisions=None)
        rm2 = resolve([sm2], memo_mut)["e1"]
        self.assertIs(rm2, rm1)
        self.assertEqual(rm2.deadline, NOW + 99.0)

        # 3) Transition 1 stream -> 2 streams -> 1 stream sharing same memo
        f1_b = replace(f1, confirmed_at=NOW + 5.0, markets=(_w3("m1", 2.1, 3.2, 3.7), _btts("m3", 1.8, 2.0)))
        sb = self._stream("pre2", (f1_b,), deadline=NOW + 50.0, revisions={"e1": (2, "ep", 2)})
        r_two = resolve([s3, sb], memo)
        self.assertEqual(len(r_two["e1"].entries), 2)
        self.assertEqual(r_two["e1"].header, "pre2")
        r_back = resolve([s3], memo)
        self.assertEqual(len(r_back["e1"].entries), 1)
        self.assertEqual(r_back["e1"].header, "pre")

        # 4) Synthetic duplicate fid in a single SourceView falls back cleanly
        s_dup = self._stream("pre", (f1, f1_b), deadline=NOW + 60.0)
        r_dup = resolve([s_dup])
        self.assertEqual(len(r_dup["e1"].entries), 2)


class BridgeIncrementalEquivalenceTests(unittest.TestCase):
    def _uncached_export(self, store: OddsStore, book: str, now: float):
        views = store.sources(book, now)
        rep = bridge.Report(book, False, now)
        out = []
        for fx, src, dl, tok in bridge._chosen(views, rep).values():
            if fx.live:
                continue
            rep.fixtures += 1
            ev = bridge._event(fx, src, book, now, rep, dl, token=tok, revision=None, cache=None)
            if ev is not None:
                out.append(ev)
        rep.events = len(out)
        return out, rep

    def _assert_matches_uncached(self, store: OddsStore, book: str, now: float):
        cached_evs, cached_rep = bridge.export(store, book, False, now)
        ref_evs, ref_rep = self._uncached_export(store, book, now)
        self.assertEqual(len(cached_evs), len(ref_evs))
        for c_ev, r_ev in zip(cached_evs, ref_evs):
            self.assertEqual(_event_snapshot_data(c_ev), _event_snapshot_data(r_ev))
        self.assertEqual(cached_rep.markets_exported, ref_rep.markets_exported)
        self.assertEqual(cached_rep.quotes, ref_rep.quotes)
        self.assertEqual(dict(cached_rep.market_rejections), dict(ref_rep.market_rejections))
        self.assertEqual(dict(cached_rep.fixture_rejections), dict(ref_rep.fixture_rejections))
        self.assertEqual(dict(cached_rep.role_less), dict(ref_rep.role_less))
        return cached_evs, cached_rep

    def test_retime_reconfirm_partial_patch_and_suspended_slot_map(self):
        book = "PerfTestBook"
        bridge._STATIC.pop((book, False), None)
        clock = _Clock(NOW)
        st = OddsStore(clock, identity_index=True)
        m1 = _w3("m1", 2.0, 3.2, 3.8, confirmed_at=NOW, max_age=60.0)
        m2 = _tot("m2", 2.5, 1.9, 1.95, confirmed_at=NOW, max_age=60.0)
        m3 = _tot("m3", 3.5, 2.6, 1.5, confirmed_at=NOW, max_age=60.0)
        m4_susp = _btts("m4", 1.8, 2.0, confirmed_at=NOW, max_age=60.0, status=SUSPENDED)
        fx0 = _fx("f1", (m1, m2, m3, m4_susp), NOW)
        self.assertEqual(st.apply(Batch(book, "prematch", "e1", 1, SNAPSHOT, NOW, Health(True, "ok", (), 30.0), fixtures=(fx0,))).status, APPLIED)

        [ev0], _ = self._assert_matches_uncached(st, book, NOW)

        # 1) Retime: empty delta advances SourceView.deadline (+2s); ev0 MUST keep old expires!
        clock.t = NOW + 2.0
        self.assertEqual(st.apply(Batch(book, "prematch", "e1", 2, DELTA, clock.t, Health(True, "ok", (), 30.0), after=1)).status, APPLIED)
        [ev1], _ = self._assert_matches_uncached(st, book, clock.t)
        self.assertEqual(ev0.markets["h2h"]["home"][0].expires, NOW + 30.0)
        self.assertEqual(ev1.markets["h2h"]["home"][0].expires, NOW + 32.0)
        self.assertEqual(ev0.markets.revision, ev1.markets.revision)
        # Mutable Event containers must NOT be shared between retimed Event copies!
        ev0.members.append("x")
        ev0.orient["x"] = "same"
        ev0.refs["mut"] = "1"
        self.assertEqual(ev1.members, [])
        self.assertEqual(ev1.orient, {})
        self.assertNotIn("mut", ev1.refs)

        # 2) Pure reconfirm with a suspended market present (slot_map): _data MUST be reused!
        clock.t = NOW + 4.0
        self.assertEqual(st.apply(Batch(book, "prematch", "e1", 3, DELTA, clock.t, Health(True, "ok", (), 30.0), after=2,
                                        market_confirmed=(("f1", "m1", clock.t),))).status, APPLIED)
        [ev2], _ = self._assert_matches_uncached(st, book, clock.t)
        self.assertIs(ev2.markets._data, ev1.markets._data)
        self.assertEqual(ev2.markets["h2h"]["home"][0].updated, NOW + 4.0)
        self.assertEqual(ev1.markets["h2h"]["home"][0].updated, NOW)

        # 3) Partial market update (1 of 3 open markets changes price, suspended m4 stays suspended):
        #    unchanged markets reuse exact row tuple objects, changed market gets new prices, _data is fresh!
        clock.t = NOW + 6.0
        m2_changed = _tot("m2", 2.5, 2.05, 1.82, confirmed_at=clock.t, max_age=60.0)
        fx_cur = st.entry_fixture(book, "prematch", "f1")
        fx3 = replace(fx_cur, confirmed_at=clock.t, markets=(fx_cur.markets[0], m2_changed, m3, m4_susp))
        self.assertEqual(st.apply(Batch(book, "prematch", "e1", 4, DELTA, clock.t, Health(True, "ok", (), 30.0), after=3, fixtures=(fx3,))).status, APPLIED)
        [ev3], _ = self._assert_matches_uncached(st, book, clock.t)
        self.assertIsNot(ev3.markets._data, ev2.markets._data)
        self.assertIs(ev3.markets._data["h2h"], ev2.markets._data["h2h"])
        self.assertIs(ev3.markets._data["totals_3.5"], ev2.markets._data["totals_3.5"])
        self.assertEqual(ev3.markets["totals_2.5"]["over"][0].price, 2.05)
        self.assertEqual(ev2.markets["totals_2.5"]["over"][0].price, 1.9)

        # 4) Header + URL mutation on same markets must update Event without mutating ev3!
        clock.t = NOW + 8.0
        fx4 = replace(fx3, confirmed_at=clock.t, home="Renamed FC", score="1-0", url="https://book/e1-new")
        self.assertEqual(st.apply(Batch(book, "prematch", "e1", 5, DELTA, clock.t, Health(True, "ok", (), 30.0), after=4, fixtures=(fx4,))).status, APPLIED)
        [ev4], _ = self._assert_matches_uncached(st, book, clock.t)
        self.assertEqual(ev4.home, "Renamed FC")
        self.assertEqual(ev4.score, "1-0")
        self.assertEqual(ev4.markets["h2h"]["home"][0].link, "https://book/e1-new")
        self.assertEqual(ev3.home, "Home FC")
        self.assertEqual(ev3.markets["h2h"]["home"][0].link, "https://book/e1")

        # 5) Previously suspended market reopens -> fallback recomputes cleanly!
        clock.t = NOW + 10.0
        m4_open = replace(m4_susp, status=OPEN, confirmed_at=clock.t)
        fx5 = replace(fx4, confirmed_at=clock.t, markets=(fx4.markets[0], m2_changed, m3, m4_open))
        self.assertEqual(st.apply(Batch(book, "prematch", "e1", 6, DELTA, clock.t, Health(True, "ok", (), 30.0), after=5, fixtures=(fx5,))).status, APPLIED)
        [ev5], rep5 = self._assert_matches_uncached(st, book, clock.t)
        self.assertIn("btts", ev5.markets)
        self.assertEqual(dict(rep5.market_rejections), {})

        # 6) In-place mutation of s.extra to min_multiple=2 caught on next revision!
        clock.t = NOW + 12.0
        m3.selections[0].extra["min_multiple"] = 2
        fx6 = replace(fx5, confirmed_at=clock.t)
        self.assertEqual(st.apply(Batch(book, "prematch", "e1", 7, DELTA, clock.t, Health(True, "ok", (), 30.0), after=6, fixtures=(fx6,))).status, APPLIED)
        [ev6], _ = self._assert_matches_uncached(st, book, clock.t)
        self.assertNotIn("over", ev6.markets["totals_3.5"])
        self.assertIn("under", ev6.markets["totals_3.5"])
        bridge._STATIC.pop((book, False), None)

    def test_interval_collision_markets_reconfirm_and_patch_exact(self):
        book = "PerfIntervalBook"
        bridge._STATIC.pop((book, False), None)
        clock = _Clock(NOW)
        st = OddsStore(clock, identity_index=True)
        goals = Semantics(RANGE, 1, unit="goals")
        m_a = Market("mg", "Multigols", (_sel("a", 9.5, "0:0"),), semantics=goals, confirmed_at=NOW, max_age=30.0)
        m_b = Market("ex", "Exact", (_sel("b", 9.0, "0:0"), _sel("c", 4.0, "1:1")), semantics=goals, confirmed_at=NOW, max_age=30.0)
        fx0 = _fx("fi", (m_a, m_b), NOW)
        self.assertEqual(st.apply(Batch(book, "prematch", "e1", 1, SNAPSHOT, NOW, Health(True, "ok", (), 60.0), fixtures=(fx0,))).status, APPLIED)
        [ev0], _ = self._assert_matches_uncached(st, book, NOW)

        # Reconfirm single interval market preserves _data
        clock.t = NOW + 3.0
        self.assertEqual(st.apply(Batch(book, "prematch", "e1", 2, DELTA, clock.t, Health(True, "ok", (), 60.0), after=1,
                                        market_confirmed=(("fi", "mg", clock.t),))).status, APPLIED)
        [ev1], _ = self._assert_matches_uncached(st, book, clock.t)
        self.assertIs(ev1.markets._data, ev0.markets._data)

        # Price update on interval market falls back and picks new higher price cleanly
        clock.t = NOW + 5.0
        m_b2 = Market("ex", "Exact", (_sel("b", 10.2, "0:0"), _sel("c", 4.0, "1:1")), semantics=goals, confirmed_at=clock.t, max_age=30.0)
        fx2 = replace(fx0, confirmed_at=clock.t, markets=(replace(m_a, confirmed_at=NOW + 3.0), m_b2))
        self.assertEqual(st.apply(Batch(book, "prematch", "e1", 3, DELTA, clock.t, Health(True, "ok", (), 60.0), after=2, fixtures=(fx2,))).status, APPLIED)
        [ev2], _ = self._assert_matches_uncached(st, book, clock.t)
        self.assertEqual(ev2.markets["range"]["0:0"][0].price, 10.2)
        bridge._STATIC.pop((book, False), None)

    def test_concurrent_retime_and_clone_event_thread_safe(self):
        book = "PerfConcurrentBook"
        bridge._STATIC.pop((book, False), None)
        clock = _Clock(NOW)
        st = OddsStore(clock, identity_index=True)
        fx0 = _fx("fc", (_w3("m1", 2.0, 3.2, 3.8, confirmed_at=NOW, max_age=120.0),), NOW)
        self.assertEqual(st.apply(Batch(book, "prematch", "e1", 1, SNAPSHOT, NOW, Health(True, "ok", (), 30.0), fixtures=(fx0,))).status, APPLIED)
        [ev_init], _ = bridge.export(st, book, False, NOW)
        old_exp = bridge._STATIC[(book, False)]["fc"]

        # 8 threads concurrently retiming the SAME _Export to distinct deadlines must each get
        # an immutable SnapshotMarkets with their own exact deadline and isolated Event dicts.
        n_threads = 8
        barrier = threading.Barrier(n_threads)

        def worker(idx: int):
            dl = NOW + 30.0 + idx
            barrier.wait()
            results = []
            for _ in range(25):
                mk = bridge._retime_markets(old_exp, dl)
                ev = bridge._make_event(fx0, old_exp.meta, mk, old_exp.id_src)
                ev.members.append(f"t{idx}")
                ev.refs[f"k{idx}"] = "v"
                results.append((dl, mk.deadlines, ev.markets["h2h"]["home"][0].expires, list(ev.members), dict(ev.refs)))
            return results

        with ThreadPoolExecutor(max_workers=n_threads) as pool:
            all_res = list(pool.map(worker, range(n_threads)))

        for idx, rows in enumerate(all_res):
            expected_dl = NOW + 30.0 + idx
            for dl, dls, expires, members, refs in rows:
                self.assertEqual(dl, expected_dl)
                self.assertEqual(dls, (expected_dl,))
                self.assertEqual(expires, expected_dl)
                self.assertEqual(members, [f"t{idx}"])
                self.assertEqual(refs, {"sportradar": "sr-100", f"k{idx}": "v"})
        # Initial event must remain untouched!
        self.assertEqual(ev_init.markets["h2h"]["home"][0].expires, NOW + 30.0)
        self.assertEqual(ev_init.members, [])
        bridge._STATIC.pop((book, False), None)


if __name__ == "__main__":
    unittest.main()
