"""Focused regression, equivalence & concurrency tests for R19 inspector loop optimizations.

Covers:
  - P0 #1: Inspector Gen-2 GC suppression guard (`Hub.maybe_full_gc`)
  - P0 #2: `EvidenceRecord.version` cache, stamp lifetime, memoized `witness_events`,
           `Check.stamps` stream-signature skip, and incremental `CandidateMemo` differential parity
  - P0 #4: `ReviewQueue.submit_many` WAL atomicity + C10 `decision_revision` invariant,
           plus single-flight non-blocking background `ops` review sync in `ArbSearch`
  - P1 #6: Lightweight `compare.summarize()` (Shadow B off) + versioned `Snapshot.candidates` index
  - P2 #8: Parallel per-bookmaker leg revalidation (distinct-book speedup, same-book serialization,
           `>=20%` ROI post-detection `started_at` cutoff, dedup preservation, `hub.snapshot` reuse)
"""
from __future__ import annotations

import dataclasses
import gc
import hashlib
import json
import tempfile
import threading
import time
import weakref
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from .. import config
from ..ingestion import contract, refresh as refresh_mod
from ..ingestion.contract import Batch, DELTA, Health, Market, OPEN, SNAPSHOT, Selection
from ..ingestion.store import APPLIED, OddsStore, candidate_index_keys, identity_index_keys
from ..match_store import EvidenceRecord, EvidenceSnapshot, MatchStore
from ..matcher import resolve_verified
from ..models import Event, Quote, Resolution, SnapshotMarkets
from ..review_queue import ReviewQueue, sync_ops_review_evidence
from . import arb as arb_mod, compare, confidence
from .arb import ArbSearch, Check, Input
from .hub import Endpoint, Hub, Snapshot
from .revalidator import ArbRevalidator
from .tracker import GONE_SEC

BASE_T = 1_760_000_000.0
START_T = BASE_T + 7200.0


def _mk_fx(
    fid: str,
    home: str,
    away: str,
    *,
    sport: str = "soccer",
    league: str = "Premier League",
    start: float = START_T,
    confirmed_at: float = BASE_T,
    price_h: float = 2.10,
    price_a: float = 2.10,
    refs: dict | None = None,
    extra: dict | None = None,
    live: bool = False,
    score: str | None = None,
    identity_extra_headers: tuple = (),
    identity_extra_refs: tuple = (),
) -> contract.Fixture:
    mk = Market(
        f"m-{fid}",
        "Winner",
        (
            Selection(f"s1-{fid}", "home", price_h, role="home"),
            Selection(f"s2-{fid}", "away", price_a, role="away"),
        ),
        semantics=contract.Semantics(contract.WINNER, 2),
        confirmed_at=confirmed_at,
        observed_at=confirmed_at,
    )
    return contract.Fixture(
        fid,
        f"{home} - {away}",
        sport,
        confirmed_at,
        3600.0,
        (mk,),
        sport=sport,
        competition=league,
        home=home,
        away=away,
        start=start,
        live=live,
        score=score,
        refs=dict(refs or {}),
        extra=dict(extra or {}),
        identity_extra_headers=identity_extra_headers,
        identity_extra_refs=identity_extra_refs,
    )


def _ev_from_fx(book: str, source: str, fx: contract.Fixture) -> Event:
    start_dt = datetime.fromtimestamp(fx.start, timezone.utc) if fx.start is not None else None
    return Event(
        f"{book}:{fx.id}",
        fx.sport or "",
        fx.competition or "",
        fx.home or "",
        fx.away or "",
        start_dt,
        markets={"h2h": {"home": [Quote(book, 2.1, updated=fx.confirmed_at, ref=fx.id)]}},
        live=fx.live,
        score=fx.score,
        refs=dict(fx.refs),
        start_real=fx.start is not None,
        native_start=fx.start,
        identity_source=(book, source),
        identity_conflict=fx.identity_conflict,
        participant_ids=fx.participant_ids,
        identity_extra_refs=fx.identity_extra_refs,
        identity_extra_headers=fx.identity_extra_headers,
    )


# ------------------------------------------------------------------ 1. EvidenceRecord.version cache


def test_evidence_record_version_cache_and_immutability() -> None:
    rec = EvidenceRecord(
        kind="participant", bookmaker="FortunaSK", source="prematch", sport="soccer",
        native="slovan", canonical="slovan_bratislava", confidence=1.0,
        provenance="manual", author="tester", verified_at=1700000000.0,
        valid_until=None, revoked_at=None, active=True, lineage="lin1",
    )
    raw = json.dumps([
        rec.kind, rec.bookmaker, rec.source, rec.sport, rec.native,
        rec.canonical, rec.confidence, rec.provenance, rec.author,
        rec.verified_at, rec.valid_until, rec.revoked_at, rec.active, rec.lineage,
    ], ensure_ascii=False, separators=(",", ":"))
    expected = hashlib.sha1(raw.encode()).hexdigest()

    v1 = rec.version
    v2 = rec.version
    assert v1 == expected and v2 is v1, (v1, expected)

    # Dataclass surface unchanged (non-field slot must not leak into fields/asdict/astuple/eq/hash)
    fnames = [f.name for f in dataclasses.fields(EvidenceRecord)]
    assert "_version_cache" not in fnames, fnames
    assert "_version_cache" not in dataclasses.asdict(rec)
    assert len(dataclasses.astuple(rec)) == len(fnames)

    rec_same = EvidenceRecord(**dataclasses.asdict(rec))
    assert rec == rec_same and hash(rec) == hash(rec_same) and rec.version == rec_same.version

    # dataclasses.replace produces fresh instance with recomputed version
    rec_revoked = dataclasses.replace(rec, active=False, revoked_at=1700000500.0)
    assert rec_revoked.version != rec.version
    raw_rev = json.dumps([
        rec_revoked.kind, rec_revoked.bookmaker, rec_revoked.source, rec_revoked.sport,
        rec_revoked.native, rec_revoked.canonical, rec_revoked.confidence,
        rec_revoked.provenance, rec_revoked.author, rec_revoked.verified_at,
        rec_revoked.valid_until, rec_revoked.revoked_at, rec_revoked.active, rec_revoked.lineage,
    ], ensure_ascii=False, separators=(",", ":"))
    assert rec_revoked.version == hashlib.sha1(raw_rev.encode()).hexdigest()

    # Frozen immutability preserved
    try:
        rec.canonical = "other"  # type: ignore[misc]
        raise AssertionError("EvidenceRecord must remain frozen")
    except dataclasses.FrozenInstanceError:
        pass


# ------------------------------------------------------------------ 2. Incremental CandidateMemo parity


def _assert_candidates_equal(inc: confidence.Candidates, full: confidence.Candidates, label: str) -> None:
    assert inc.groups == full.groups, f"[{label}] groups differ: {inc.groups} vs {full.groups}"
    assert inc.counts == full.counts, f"[{label}] counts differ: {inc.counts} vs {full.counts}"
    assert inc.outcomes == full.outcomes, f"[{label}] outcomes differ: {inc.outcomes} vs {full.outcomes}"
    assert inc.alternatives == full.alternatives, f"[{label}] alternatives differ: {inc.alternatives} vs {full.alternatives}"
    inc_h0 = {k: v for k, v in inc.headers.items() if k[1] == 0}
    full_h0 = {k: v for k, v in full.headers.items() if k[1] == 0}
    assert inc_h0 == full_h0, f"[{label}] primary headers differ"


def test_incremental_candidate_memo_differential_parity() -> None:
    """Differential test comparing incremental CandidateMemo vs fresh confidence.candidates across
    every mutation class: 1-drop, 1-add, price-only update, header rename, kickoff expiry,
    anchor conflict add/remove, ambiguous pair add/remove, verified/denied transitions,
    incomplete fixture, duplicate event ID, and witness mirror."""
    family = {"FortunaSK": "fortuna", "NikeSK": "nike", "Tipos": "tipos"}
    evidence = EvidenceSnapshot(BASE_T, True, (), frozenset())
    memo = confidence.CandidateMemo()

    def build_fixture_sets():
        a1 = _mk_fx("a1", "Arsenal London", "Chelsea London", start=START_T)
        b1 = _mk_fx("b1", "Arsenal London", "Chelsea London", start=START_T)
        a2 = _mk_fx("a2", "Liverpool FC", "Everton FC", start=START_T + 600)
        b2 = _mk_fx("b2", "Liverpool FC", "Everton FC", start=START_T + 600)
        a3 = _mk_fx("a3", "Real Madrid", "Sevilla FC", start=START_T + 1200)
        b3 = _mk_fx("b3", "Real Madrid", "Sevilla FC", start=START_T + 1200)
        c3 = _mk_fx("c3", "Real Madrid", "Sevilla FC", start=START_T + 1200)
        return {
            "FortunaSK": [a1, a2, a3],
            "NikeSK": [b1, b2, b3],
            "Tipos": [c3],
        }

    def check_step(label: str, by_book: dict[str, list[contract.Fixture]], now: float, *,
                   extra_rows: list = (), extra_sources: list = (),
                   resolved: Resolution | None = None):
        rows = [(bk, "prematch", fx) for bk in sorted(by_book) for fx in by_book[bk]] + list(extra_rows)
        sources = [[_ev_from_fx(bk, "prematch", fx) for fx in by_book[bk]] for bk in sorted(by_book)]
        if extra_sources:
            sources.extend(extra_sources)
        res = resolved if resolved is not None else Resolution([], [], [])
        sig = confidence.stamp(rows)
        inc_out = memo.get(False, sources, evidence, res, family, now, rows, sig)
        w, inc_rows = confidence.witness_events(rows)
        full_out = confidence.candidates(sources, evidence, res, family, now, witnesses=w, incomplete=inc_rows)
        _assert_candidates_equal(inc_out, full_out, label)
        return inc_out

    state = build_fixture_sets()
    out0 = check_step("initial", state, BASE_T)
    assert len(out0.groups) == 3, out0.groups

    # 1. Exact cache hit (unchanged)
    check_step("exact_hit", state, BASE_T + 1.0)

    # 2. Price-only mutation (new Fixture & Event objects, identical headers)
    state["FortunaSK"][0] = _mk_fx("a1", "Arsenal London", "Chelsea London", start=START_T, price_h=2.45)
    check_step("price_only_update", state, BASE_T + 2.0)

    # 3. 1-fixture drop (breaks 3-book clique into 2-book clique)
    dropped = state["Tipos"].pop()
    out_drop = check_step("1_fixture_drop", state, BASE_T + 3.0)
    assert len(out_drop.groups) == 3 and all(len(ids) == 2 for ids, _ in out_drop.groups), out_drop.groups

    # 4. 1-fixture re-add (restores 3-book clique)
    state["Tipos"].append(dropped)
    out_readd = check_step("1_fixture_readd", state, BASE_T + 4.0)
    assert any(len(ids) == 3 for ids, _ in out_readd.groups), out_readd.groups

    # 5. Header rename (breaks match a2-b2)
    state["NikeSK"][1] = _mk_fx("b2", "Aston Villa", "Fulham FC", start=START_T + 600)
    out_ren = check_step("header_rename", state, BASE_T + 5.0)
    assert len(out_ren.groups) == 2, out_ren.groups

    # 6. Kickoff expiry (now crosses START_T -> drops a1-b1 without fixture removal!)
    out_exp = check_step("kickoff_expiry", state, START_T + 1.0)
    assert len(out_exp.groups) == 1, out_exp.groups

    # 7. Restore clock & rename; test verified group transition & denied veto transition
    state["NikeSK"][1] = _mk_fx("b2", "Liverpool FC", "Everton FC", start=START_T + 600)
    ev_v = _ev_from_fx("FortunaSK", "prematch", state["FortunaSK"][0])
    ev_v.members = ["FortunaSK:a1", "NikeSK:b1"]
    ev_v.identity_proof = SimpleNamespace(contexts=(("competition", "c1"),))
    res_verified = Resolution(
        confirmed=[ev_v],
        provisional=[],
        decisions=[{"outcome": "distinct", "reasons": ["pair_denied"], "members": ["FortunaSK:a2", "NikeSK:b2"]}],
    )
    out_ver = check_step("verified_and_denied", state, BASE_T + 10.0, resolved=res_verified)
    assert len(out_ver.groups) == 1, out_ver.groups
    assert out_ver.counts["vetoed"] == 1, out_ver.counts

    # Clear verified & denied -> groups restore cleanly
    out_unver = check_step("clear_verified_and_denied", state, BASE_T + 11.0)
    assert len(out_unver.groups) == 3, out_unver.groups

    # 8. Instance conflict via duplicate fixture from another bookmaker + removal
    conflict_fx = _mk_fx("t_conf", "Arsenal London", "Chelsea London", start=START_T)
    state["Tipos"].append(conflict_fx)
    check_step("add_3rd_member", state, BASE_T + 12.0)
    # Add an incomplete fixture with extra header colliding on Arsenal vs Chelsea instance
    incomp_fx = contract.Fixture(
        "inc1", "Incomplete", "soccer", BASE_T, 3600.0, (),
        sport=None, home=None, away=None, start=None,
        identity_extra_headers=(("soccer", START_T, "Arsenal London", "Chelsea London", "Premier League"),),
    )
    out_inc = check_step("add_incomplete_conflict", state, BASE_T + 13.0,
                         extra_rows=[("Tipos", "prematch", incomp_fx)])
    assert out_inc.counts["conflict"] >= 1, out_inc.counts
    # Remove incomplete conflict -> group cleanly recovers!
    out_inc_rem = check_step("remove_incomplete_conflict", state, BASE_T + 14.0)
    assert out_inc_rem.counts["conflict"] == 0 and len(out_inc_rem.groups) == 3, out_inc_rem.counts

    # 9. Duplicate ev.id in sources + removal
    dup_ev = _ev_from_fx("FortunaSK", "prematch", state["FortunaSK"][0])
    check_step("duplicate_event_id", state, BASE_T + 15.0, extra_sources=[[dup_ev]])
    check_step("remove_duplicate_event_id", state, BASE_T + 16.0)

    # 10. Witness mirror with different header + removal
    mirror_fx = _mk_fx("a1", "Arsenal London", "Chelsea Reserves", start=START_T)
    check_step("witness_mirror", state, BASE_T + 17.0, extra_rows=[("FortunaSK", "prematch", mirror_fx)])
    check_step("remove_witness_mirror", state, BASE_T + 18.0)


def test_stamps_release_markets_without_another_tick() -> None:
    """A stopped search can keep its diagnostic indexes, even after a late state() read."""
    class MarketName(str):
        pass  # Fixture and Market have no weakref slot.

    def observe(live, prune_live):
        fx = _mk_fx("same", "Alpha", "Beta", live=live, score="1:0" if live else None)
        name = MarketName("Winner")
        fx = dataclasses.replace(fx, markets=(dataclasses.replace(fx.markets[0], name=name),))
        assert fx.markets[0].name is name
        rows = [("BookA", "live" if live else "prematch", fx)]
        return weakref.ref(name), confidence.stamp_index(confidence.stamp(rows, prune_live=prune_live))

    for live in (False, True):
        for prune_live in (live, None):  # Input/Check, then the read path without pruning
            market, index = observe(live, prune_live)
            gc.collect()
            assert market() is None, "stamp retained a market after the last snapshot was released"
            assert index["BookA:same"][9:11] == (live, "1:0" if live else None)


def test_stamp_headers_and_check_stamps_skip() -> None:
    """Only identical witness streams let Check reuse the Input's stamp index."""
    fx1 = _mk_fx("f1", "Alpha", "Beta", refs={"sportradar": "sr:1"})
    fx2 = _mk_fx("f2", "Gamma", "Delta", extra={"sportradar_ids": ["111", "222"]})
    rows = [("FortunaSK", "prematch", fx1), ("FortunaSK", "prematch", fx2)]
    s1 = confidence.stamp(rows)
    s2 = confidence.stamp(rows)
    assert s1 == s2 and len(s1) == 2

    # Replacing fx1 with new header produces different stamp immediately
    fx1_new = _mk_fx("f1", "Alpha Renamed", "Beta", refs={"sportradar": "sr:1"})
    s3 = confidence.stamp([("FortunaSK", "prematch", fx1_new), ("FortunaSK", "prematch", fx2)])
    assert s3 != s1

    # Check.stamps stream-signature skip when Snapshot streams are unchanged
    with tempfile.TemporaryDirectory() as td:
        ep = Endpoint("http://127.0.0.1:0", "test")
        ep.reachable = True
        ep.listed = {("FortunaSK", "prematch")}
        hub = Hub([ep], {}, clock=lambda: BASE_T, history_dir=td)
        hub._owner[("FortunaSK", "prematch")] = ep
        b = Batch("FortunaSK", "prematch", "e1", 1, SNAPSHOT, BASE_T, Health(True, "ok", (), 3600.0),
                  fixtures=(fx1, fx2))
        hub._apply(hub.lane("FortunaSK"), b, 128)
        family = {"FortunaSK": "fortuna"}
        with hub.snapshot(BASE_T) as snap1:
            ws_rows = confidence.witness_snapshot(snap1, family)
            ws_sig = confidence.witness_stream_signature(snap1, family)
        inp = Input(1, BASE_T, None, {"ok": True}, family, {}, {}, ws_rows,
                    {False: confidence.stamp(ws_rows[False])}, {}, witness_streams=ws_sig)
        with hub.snapshot(BASE_T + 1.0) as snap2:
            chk = Check(BASE_T + 1.0, None, snap2, True, family, base_inp=inp)
            with patch.object(confidence, "stamp", side_effect=AssertionError("must skip stamp on unchanged streams")):
                st_idx = chk.stamps(False)
            assert st_idx == inp.observed_index(False)

        # After stream mutates, Check.stamps MUST recompute and see the new header!
        b2 = Batch("FortunaSK", "prematch", "e1", 2, DELTA, BASE_T + 2.0, Health(True, "ok", (), 3600.0),
                   after=1, fixtures=(fx1_new,))
        hub._apply(hub.lane("FortunaSK"), b2, 128)
        with hub.snapshot(BASE_T + 2.0) as snap3:
            chk2 = Check(BASE_T + 2.0, None, snap3, True, family, base_inp=inp)
            st_idx2 = chk2.stamps(False)
            assert st_idx2["FortunaSK:f1"] != inp.observed_index(False)["FortunaSK:f1"]
            assert st_idx2["FortunaSK:f2"] == inp.observed_index(False)["FortunaSK:f2"]
        hub.close()


# ------------------------------------------------------------------ 3. ReviewQueue.submit_many + bg ops sync


def test_review_queue_submit_many_equivalence_c10_and_atomicity() -> None:
    with tempfile.TemporaryDirectory() as td:
        rq_single = ReviewQueue(str(Path(td) / "single.sqlite3"))
        rq_batch = ReviewQueue(str(Path(td) / "batch.sqlite3"))

        specs = []
        # Include duplicates in the SAME batch, >5 distinct examples, impact_score growth, and once=True
        for i in range(40):
            specs.append(dict(
                category="market_classification", entity_type="market",
                bookmaker="FortunaSK", source="prematch", sport="soccer",
                native_identifiers={"type_id": f"t{i}"}, raw_labels={"name": f"Market {i}"},
                fixture_example={"fid": f"fx{i}"}, impact_score=float(i + 1),
                dedup_key=f"mk|FortunaSK|t{i}", now=BASE_T,
            ))
        # Repeat t0 six times with different examples and higher impact_score
        for j in range(1, 7):
            specs.append(dict(
                category="market_classification", entity_type="market",
                bookmaker="FortunaSK", source="prematch", sport="soccer",
                native_identifiers={"type_id": "t0"}, raw_labels={"name": "Market 0"},
                fixture_example={"fid": f"extra_{j}"}, impact_score=float(100 + j),
                dedup_key="mk|FortunaSK|t0", now=BASE_T + j,
            ))
        # once=True idempotency
        specs.append(dict(
            category="odds_anomaly", entity_type="opportunity",
            bookmaker="NikeSK", source="inspector", sport="tennis",
            dedup_key="once_key_1", once=True, impact_score=50.0, now=BASE_T,
        ))
        specs.append(dict(
            category="odds_anomaly", entity_type="opportunity",
            bookmaker="NikeSK", source="inspector", sport="tennis",
            dedup_key="once_key_1", once=True, impact_score=99.0, now=BASE_T + 5,
        ))

        res_single = [rq_single.submit(**s) for s in specs]
        res_batch = rq_batch.submit_many(specs)
        assert res_batch == res_single, (res_batch[:3], res_single[:3])

        rows_s = rq_single.list_proposals(limit=200)
        rows_b = rq_batch.list_proposals(limit=200)
        assert rows_b == rows_s

        # C10 invariant: repeated observation incremented observation_count to 7, capped examples to 5,
        # kept impact_score=max=106.0, and NEVER bumped decision_revision!
        t0_row = next(r for r in rows_b if r["dedup_key"] == "mk|FortunaSK|t0")
        assert t0_row["observation_count"] == 7
        assert t0_row["decision_revision"] == 1
        assert len(t0_row["fixture_examples"]) == 5
        assert t0_row["impact_score"] == 106.0

        once_row = next(r for r in rows_b if r["dedup_key"] == "once_key_1")
        assert once_row["observation_count"] == 1 and once_row["decision_revision"] == 1

        # Atomicity: invalid category in middle of batch must NOT write any partial rows
        rq_atomic = ReviewQueue(str(Path(td) / "atomic.sqlite3"))
        bad_batch = [
            dict(category="market_classification", entity_type="market", bookmaker="Tipos",
                 source="prematch", dedup_key="ok1"),
            dict(category="INVALID_CATEGORY", entity_type="market", bookmaker="Tipos",
                 source="prematch", dedup_key="bad2"),
        ]
        try:
            rq_atomic.submit_many(bad_batch, now=BASE_T)
            raise AssertionError("invalid category must raise ValueError")
        except ValueError:
            pass
        assert rq_atomic.list_proposals() == []

        # sync_ops_review_evidence uses single submit_many call across multiple bookmakers
        calls = []
        orig_sm = rq_atomic.submit_many
        def spy_sm(items, *, now=None):
            calls.append(len(list(items)))
            return orig_sm(items, now=now)
        rq_atomic.submit_many = spy_sm  # type: ignore[method-assign]
        ops_snap = {
            "ops": [{
                "name": "gateway",
                "reachable": True,
                "summary": {
                    "sites": {
                        "nike": {"bookmaker": "NikeSK", "package": {"market_review": [
                            {"type_id": "m1", "name": "Special 1", "occurrences": 3},
                            {"type_id": "m2", "name": "Special 2", "occurrences": 2},
                        ]}},
                        "stake": {"bookmaker": "Stake", "package": {"market_review": [
                            {"type_id": "s1", "name": "Prop 1", "occurrences": 5},
                        ]}},
                    }
                },
            }]
        }
        n = sync_ops_review_evidence(ops_snap, rq_atomic, now=BASE_T)
        assert n == 3 and calls == [3], (n, calls)
        assert len(rq_atomic.list_proposals()) == 3


def test_background_ops_review_sync_nonblocking_and_single_flight() -> None:
    """`ArbSearch` offloads 60s `sync_ops_review_evidence` off the worker thread, coalesces
    overlapping triggers without dropping updates or running concurrently, and shuts down cleanly."""
    with tempfile.TemporaryDirectory() as td:
        rq = ReviewQueue(str(Path(td) / "rq.sqlite3"))
        ep = Endpoint("http://127.0.0.1:0", "test")
        clock_val = [BASE_T + 100.0]
        hub = Hub([ep], {}, clock=lambda: clock_val[0], history_dir=td)

        entered = threading.Event()
        release = threading.Event()
        active_lock = threading.Lock()
        active_now = [0]
        max_concurrent = [0]
        invocations = [0]

        def slow_ops_view():
            with active_lock:
                active_now[0] += 1
                max_concurrent[0] = max(max_concurrent[0], active_now[0])
                invocations[0] += 1
                call_idx = invocations[0]
            try:
                if call_idx == 1:
                    entered.set()
                    release.wait(timeout=5.0)
                return {
                    "ops": [{
                        "name": "gw",
                        "reachable": True,
                        "summary": {"sites": {"nike": {"bookmaker": "NikeSK", "package": {
                            "market_review": [{"type_id": f"k{call_idx}", "name": f"M{call_idx}"}]
                        }}}},
                    }]
                }
            finally:
                with active_lock:
                    active_now[0] -= 1

        hub.ops_view = slow_ops_view  # type: ignore[method-assign]
        reval = ArbRevalidator(hub, clock=lambda: clock_val[0], auto_enabled=False)
        arb = ArbSearch(hub, clock=lambda: clock_val[0], review_queue=rq, revalidator=reval)
        try:
            # First run_once triggers ops sync (blocks 5s if synchronous!) — must return fast!
            t0 = time.perf_counter()
            arb.run_once()
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert elapsed_ms < 250.0, f"run_once blocked on slow ops sync: {elapsed_ms:.1f} ms"
            assert entered.wait(timeout=2.0), "background ops sync did not start"

            # Second trigger while first is in-flight: must NOT overlap AND must coalesce into a 2nd run
            clock_val[0] += 65.0
            arb.run_once()
            assert max_concurrent[0] == 1, f"overlapping ops syncs detected: {max_concurrent[0]}"

            release.set()
            assert arb.wait_ops_review_sync(timeout=5.0), "background ops sync did not finish"
            assert max_concurrent[0] == 1, max_concurrent[0]
            assert invocations[0] == 2, f"coalesced trigger was dropped: {invocations[0]}"
            keys = {r["native_identifiers"]["type_id"] for r in rq.list_proposals()}
            assert keys == {"k1", "k2"}, keys
        finally:
            release.set()
            assert arb.stop(join_timeout=5.0)
            reval.close(wait=False)
            hub.close()


# ------------------------------------------------------------------ 4. Lightweight compare.summarize + Snapshot.candidates


def test_lightweight_compare_summarize_parity() -> None:
    """When Shadow B is disabled, `compare.summarize(..., lightweight=True)` skips 10k+ dict
    allocations while preserving exact `LaneStats.view()` schema and counts."""
    ev_v = _ev_from_fx("FortunaSK", "prematch", _mk_fx("a1", "Team A", "Team B"))
    ev_v.members = ["FortunaSK:a1", "NikeSK:b1", "Tipos:c1"]
    ev_v.identity_proof = SimpleNamespace(contexts=(("competition", "c1"),))
    resolved = Resolution(
        confirmed=[ev_v],
        provisional=[],
        decisions=[
            {"outcome": "distinct", "reasons": ["pair_denied"], "members": ["FortunaSK:x1", "NikeSK:x2"]},
            {"outcome": "unknown", "reasons": ["unmapped"], "members": ["FortunaSK:y1"]},
        ],
    )
    p1 = confidence.Pair("FortunaSK:d1", "NikeSK:d2", 88, "same", 90, 90, 0.0, (), ())
    p2 = confidence.Pair("FortunaSK:d3", "NikeSK:d4", 60, "same", 60, 60, 0.0, (), ())
    plan = confidence.Candidates(
        groups=[(("FortunaSK:d1", "NikeSK:d2"), (p1,)), (("FortunaSK:d3", "NikeSK:d4"), (p2,))],
        counts={"pairs": 5, "rejected": 2},
    )
    comp = SimpleNamespace(
        resolved={False: resolved},
        plans={False: plan},
        sigs={
            "sig1": {"stage": "accepted", "verified": True, "score": 100, "members": ["FortunaSK:a1", "NikeSK:b1"]},
            "sig2": {"stage": "blocked:too_old", "verified": False, "score": 88, "members": ["FortunaSK:d1", "NikeSK:d2"]},
        },
        counts={"diagnostic": {"prematch": {"rejected": 2}}},
    )
    params = {"min_confidence": 75}
    s_full = compare.summarize("A", 1, params, comp, lightweight=False)
    s_lite = compare.summarize("A", 1, params, comp, lightweight=True)
    assert s_lite.lightweight is True and s_lite.pairs == {} and s_lite.decisions == {} and s_lite.plans == {}

    cmp_full = compare.Comparison(clock=lambda: BASE_T)
    cmp_lite = compare.Comparison(clock=lambda: BASE_T)
    state = {"revision": 1, "production": {"name": "A", "version": 1}, "shadow": None, "compare": {"enabled": False}}
    cmp_full.begin(state, BASE_T, ("A",))
    cmp_lite.begin(state, BASE_T, ("A",))
    inp = SimpleNamespace(seq=1, now=BASE_T)
    metrics = {"seconds": 0.5, "cpu": 0.4, "done_at": BASE_T + 0.5, "rss": 512.0, "rss_delta": 0.0}
    cmp_full.processed("A", inp, s_full, metrics, 1, comp.counts)
    cmp_lite.processed("A", inp, s_lite, metrics, 1, comp.counts)

    v_full = cmp_full.record(BASE_T + 1.0)["lanes"]["A"]
    v_lite = cmp_lite.record(BASE_T + 1.0)["lanes"]["A"]
    assert set(v_full.keys()) == set(v_lite.keys())
    assert v_lite["last"] == v_full["last"], (v_lite["last"], v_full["last"])
    assert v_lite["decisions"] == v_full["decisions"]
    assert v_lite["distinct"] == v_full["distinct"]
    assert v_lite["rejections"] == v_full["rejections"]
    assert v_full["pairs"] == {"verified": 3, "diagnostic": 1, "tracked": True}, v_full["pairs"]
    assert v_lite["pairs"] == {"verified": None, "diagnostic": None, "tracked": False}, v_lite["pairs"]
    assert v_lite["last"]["verified_pairs"] == 3 and v_lite["last"]["unverified_pairs"] == 1
    # Mixed full -> lightweight on the same lane flips tracked=False instead of reporting stale/partial counts
    cmp_full.processed("A", SimpleNamespace(seq=2, now=BASE_T + 2.0), s_lite, metrics, 1, comp.counts)
    v_mixed = cmp_full.record(BASE_T + 3.0)["lanes"]["A"]
    assert v_mixed["pairs"] == {"verified": None, "diagnostic": None, "tracked": False}, v_mixed["pairs"]


def test_lightweight_compare_summarize_excludes_verified_subset_in_3book_clique() -> None:
    """When verified 2-book group {A, B} is a subset of a 3-book diagnostic clique {A, B, C},
    lightweight summarize MUST exclude (A, B) from unverified_pairs identically to full summarize."""
    ev_v = _ev_from_fx("FortunaSK", "prematch", _mk_fx("a1", "Team A", "Team B"))
    ev_v.members = ["FortunaSK:a1", "NikeSK:b1"]
    ev_v.identity_proof = SimpleNamespace(contexts=(("competition", "c1"),))
    resolved = Resolution(confirmed=[ev_v], provisional=[], decisions=[])

    p_ab = confidence.Pair("FortunaSK:a1", "NikeSK:b1", 95, "same", 98, 98, 0.0, (), ())
    p_ac = confidence.Pair("FortunaSK:a1", "Tipos:c1", 88, "same", 90, 90, 0.0, (), ())
    p_bc = confidence.Pair("NikeSK:b1", "Tipos:c1", 86, "same", 88, 88, 0.0, (), ())
    plan = confidence.Candidates(
        groups=[(("FortunaSK:a1", "NikeSK:b1", "Tipos:c1"), (p_ab, p_ac, p_bc))],
        counts={"pairs": 3},
    )
    comp = SimpleNamespace(resolved={False: resolved}, plans={False: plan}, sigs={}, counts={})
    params = {"min_confidence": 75}

    s_full = compare.summarize("A", 1, params, comp, lightweight=False)
    s_lite = compare.summarize("A", 1, params, comp, lightweight=True)
    full_ver = sum(1 for c, _ in s_full.pairs.values() if c == "verified")
    full_unver = sum(1 for c, _ in s_full.pairs.values() if c == "diagnostic")
    assert full_ver == 1 and full_unver == 2, (full_ver, full_unver)
    assert s_lite.verified_pairs_count == full_ver == 1
    assert s_lite.unverified_pairs_count == full_unver == 2


def test_row_memo_prunes_disconnected_scopes_and_empty_live_phase() -> None:
    """Witness pruning only affects the requested phase, including when LIVE drops to zero."""
    f_pre_a = _mk_fx("pa1", "Alpha", "Beta", live=False)
    f_pre_b = _mk_fx("pb1", "Alpha", "Beta", live=False)
    f_live_a = _mk_fx("la1", "Gamma", "Delta", live=True, score="1:0")

    pre_both = [("FortunaSK", "prematch", f_pre_a), ("NikeSK", "prematch", f_pre_b)]
    live_one = [("FortunaSK", "live", f_live_a)]

    confidence.witness_events(pre_both, prune_live=False)
    confidence.witness_events(live_one, prune_live=True)

    assert ("FortunaSK", "prematch", False) in confidence._WITNESS_CUR
    assert ("NikeSK", "prematch", False) in confidence._WITNESS_CUR
    assert ("FortunaSK", "live", True) in confidence._WITNESS_CUR

    # NikeSK disconnects from prematch; live untouched.
    pre_only_a = [("FortunaSK", "prematch", f_pre_a)]
    confidence.witness_events(pre_only_a, prune_live=False)
    assert ("NikeSK", "prematch", False) not in confidence._WITNESS_CUR
    assert ("FortunaSK", "prematch", False) in confidence._WITNESS_CUR
    assert ("FortunaSK", "live", True) in confidence._WITNESS_CUR

    # LIVE drops to 0 fixtures overnight -> empty rows with prune_live=True must clear all LIVE scopes!
    assert confidence.stamp((), prune_live=True) == frozenset()
    assert ("FortunaSK", "live", True) in confidence._WITNESS_CUR
    assert confidence.witness_events((), prune_live=True) == ([], [])
    assert not any(scope[2] is True for scope in confidence._WITNESS_CUR)
    assert ("FortunaSK", "prematch", False) in confidence._WITNESS_CUR

    # prune_row_caches(False) clears prematch scopes cleanly
    confidence.prune_row_caches(False)
    assert not any(scope[2] is False for scope in confidence._WITNESS_CUR)


def test_versioned_snapshot_candidates_index() -> None:
    """`Snapshot.candidates` caches incremental inverted index on `Lane`, returns identical hits
    across adds/price updates/header renames/drops, and skips `identity_index_keys` on price-only updates."""
    def brute_candidates(snap: Snapshot, sport, live, start, refs, native_ids, names=()):
        idx = {}
        for book in snap.views:
            for st in snap.streams(book):
                pair = book, st.id
                if not st.available or not (pair in snap.avail or len(snap.owners.get(pair, ())) == 1):
                    continue
                for fx in st.view.fixtures:
                    for key in identity_index_keys(book, fx):
                        idx.setdefault(key, {})[(book, st.id, fx.id)] = fx
        out = {}
        for key in candidate_index_keys(sport, live, start, refs, native_ids, names):
            for ident, fx in idx.get(key, {}).items():
                out[ident] = fx
        return out

    with tempfile.TemporaryDirectory() as td:
        ep = Endpoint("http://127.0.0.1:0", "test")
        ep.reachable = True
        ep.listed = {("FortunaSK", "prematch"), ("NikeSK", "prematch")}
        hub = Hub([ep], {}, clock=lambda: BASE_T, history_dir=td)
        hub._owner[("FortunaSK", "prematch")] = ep
        hub._owner[("NikeSK", "prematch")] = ep

        f1 = _mk_fx("f1", "Slovan", "Trnava", refs={"sportradar": "sr:100"}, extra={"sportradar_ids": ["200"]})
        f2 = _mk_fx("f2", "Zilina", "Kosice", start=START_T + 3600)
        n1 = _mk_fx("n1", "Slovan", "Trnava", refs={"nike-betradar": "100"})
        hub._apply(hub.lane("FortunaSK"), Batch("FortunaSK", "prematch", "e1", 1, SNAPSHOT, BASE_T,
                                                Health(True, "ok", (), 3600.0), fixtures=(f1, f2)), 128)
        hub._apply(hub.lane("NikeSK"), Batch("NikeSK", "prematch", "e1", 1, SNAPSHOT, BASE_T,
                                             Health(True, "ok", (), 3600.0), fixtures=(n1,)), 128)

        def assert_match(now_t: float):
            with hub.snapshot(now_t) as snap:
                for q in [
                    ("soccer", False, START_T, ("sr:100", "200"), (("FortunaSK", "f1"),), ()),
                    ("soccer", False, START_T, (), (), (("participant", "slovan"),)),
                    ("soccer", False, START_T + 3600, (), (), ()),
                ]:
                    got = {(b, s, fx.id): fx for b, s, fx in snap.candidates(*q)}
                    exp = brute_candidates(snap, *q)
                    assert got == exp, (q, got.keys(), exp.keys())

        assert_match(BASE_T)

        # A new snapshot of unchanged store data must not scan the headers again.
        with patch("surebet.inspector.hub._ident_header_sig", side_effect=AssertionError("unchanged header")):
            assert_match(BASE_T + 0.5)

        # A partial snapshot may keep the full view's revisions while changing its contents.
        with hub.snapshot(BASE_T) as whole:
            view, = whole.views["FortunaSK"]
            moved = dataclasses.replace(f2, start=START_T + 7200)
            for revisions in (view.fixture_revisions, None):
                subset = dataclasses.replace(view, fixtures=(moved,), fixture_revisions=revisions)
                partial = Snapshot(BASE_T, {"FortunaSK": (subset,)}, whole.owners, whole.avail, whole.lanes)
                assert not list(partial.candidates("soccer", False, START_T, (), ()))
                hit, = partial.candidates("soccer", False, moved.start, (), ())
                assert hit[2] is moved
                assert_match(BASE_T)

        # Price-only update on f1: MUST NOT re-invoke identity_index_keys!
        f1_price = _mk_fx("f1", "Slovan", "Trnava", price_h=2.75, refs={"sportradar": "sr:100"},
                          extra={"sportradar_ids": ["200"]})
        hub._apply(hub.lane("FortunaSK"), Batch("FortunaSK", "prematch", "e1", 2, DELTA, BASE_T + 1.0,
                                                Health(True, "ok", (), 3600.0), after=1, fixtures=(f1_price,)), 64)
        with patch("surebet.inspector.hub.identity_index_keys", side_effect=AssertionError("must not reindex on price-only update")):
            with hub.snapshot(BASE_T + 1.0) as snap:
                got = {(b, s, fx.id): fx for b, s, fx in snap.candidates("soccer", False, START_T, ("200",), (), ())}
                assert got[("FortunaSK", "prematch", "f1")] is f1_price

        # Header rename + fixture drop -> index updates cleanly
        f1_renamed = _mk_fx("f1", "Slovan B", "Trnava", refs={"sportradar": "sr:999"})
        hub._apply(hub.lane("FortunaSK"), Batch("FortunaSK", "prematch", "e1", 3, DELTA, BASE_T + 2.0,
                                                Health(True, "ok", (), 3600.0), after=2,
                                                fixtures=(f1_renamed,), removed=("f2",)), 64)
        assert_match(BASE_T + 2.0)
        hub.close()


def _indexed_snapshot(hub):
    class MarketName(str):
        pass  # Market has no weakref slot.

    fx = _mk_fx("a", "Alpha", "Beta")
    name = MarketName("Winner")
    fx = dataclasses.replace(fx, markets=(dataclasses.replace(fx.markets[0], name=name),))
    other = _mk_fx("b", "Gamma", "Delta", start=START_T + 60)
    batch = Batch("BookA", "prematch", "e", 1, SNAPSHOT, BASE_T, Health(True, "ok", ttl=GONE_SEC + 60),
                  fixtures=(fx, other))
    assert hub._apply(hub.lane("BookA"), batch, 0).status == APPLIED
    with hub.snapshot(BASE_T) as snap:
        assert list(snap.candidates("soccer", False, START_T, (), ()))[0][2] is fx
    return weakref.ref(name), snap


def test_candidate_index_releases_superseded_markets() -> None:
    """A late read of an older snapshot must not pin its markets on the lane."""
    hub = Hub([Endpoint("offline", "test", listed={("BookA", "prematch")})], {}, clock=lambda: BASE_T)
    try:
        market, first = _indexed_snapshot(hub)
        fresh = _mk_fx("a", "Alpha", "Beta", price_h=2.75)
        # Remove and re-add "a": unchanged "b" moves to the first position.
        batch = Batch("BookA", "prematch", "e", 2, DELTA, BASE_T, Health(True, "ok", ttl=60),
                      after=1, removed=("a",), fixtures=(fresh,))
        assert hub._apply(hub.lane("BookA"), batch, 0).status == APPLIED
        with hub.snapshot(BASE_T) as second:
            assert list(second.candidates("soccer", False, START_T, (), ()))[0][2] is fresh
            assert list(second.candidates("soccer", False, START_T + 60, (), ()))[0][2].id == "b"
            assert list(first.candidates("soccer", False, START_T, (), ()))[0][2].markets[0].name is market()
        del first
        gc.collect()
        assert market() is None, "identity index kept the old market after the last reader left"
        assert list(second.candidates("soccer", False, START_T, (), ()))[0][2] is fresh
    finally:
        hub.close()


def test_candidate_index_releases_withdrawn_stream_after_tracker_expiry() -> None:
    """An empty but still usable stream may never get another nonempty index lookup."""
    book, source = "BookA", "prematch"
    hub = Hub([Endpoint("offline", "test", listed={(book, source)})], {}, clock=lambda: BASE_T)
    lane = hub.lane(book)
    try:
        market, first = _indexed_snapshot(hub)
        del first
        batch = Batch(book, source, "e", 2, DELTA, BASE_T, Health(True, "ok", ttl=GONE_SEC + 60),
                      after=1, removed=("a", "b"))
        assert hub._apply(lane, batch, 0).status == APPLIED
        lane.tracker.prune(BASE_T + GONE_SEC)
        assert market() is not None
        lane.tracker.prune(BASE_T + GONE_SEC + 1)
        assert not list(hub.identity_candidates("soccer", False, START_T, (), BASE_T + GONE_SEC + 1))
        gc.collect()
        assert market() is None, "empty stream retained a withdrawn market past tracker retention"
    finally:
        hub.close()


# ------------------------------------------------------------------ 5. Parallel per-bookmaker revalidation


class _Clock:
    def __init__(self, t: float = BASE_T):
        self.t = t

    def __call__(self) -> float:
        return self.t


class _SnapFakeHub:
    """FakeHub supporting `snapshot(now)` call counting and thread-safe fixture storage."""
    def __init__(self, clock: _Clock):
        self.clock = clock
        self._lock = threading.Lock()
        self.fixtures: dict[tuple[str, str, str], contract.Fixture] = {}
        self.on_refresh = None
        self.snapshot_enters = 0
        self._local = threading.local()

    @contextmanager
    def snapshot(self, now: float | None = None):
        if getattr(self._local, "in_snap", False):
            yield self
            return
        with self._lock:
            self.snapshot_enters += 1
        self._local.in_snap = True
        try:
            yield self
        finally:
            self._local.in_snap = False

    def current_fixture(self, bk, src, fid, now, *, market_id=None):
        with self.snapshot(now):
            with self._lock:
                fx = self.fixtures.get((bk, src, fid))
            return (fx, None, None) if fx is not None else None

    def source_state(self, bk, src, now=None):
        return {"bookmaker": bk, "source": src, "usable": True, "state": "usable"}

    def refresh_market(self, bk, src, req):
        return self.on_refresh(req)


def _reval_fx(fid: str, mid: str, sid: str, price: float, confirmed_at: float) -> contract.Fixture:
    m = Market(mid, mid, (Selection(sid, sid, price),), status=OPEN,
               confirmed_at=confirmed_at, observed_at=confirmed_at)
    return contract.Fixture(fid, f"ev {fid}", "tennis", confirmed_at, 3600.0, (m,),
                            sport="tennis", home="P1", away="P2", start=confirmed_at + 3600)


def test_parallel_revalidation_distinct_books_speedup_and_snapshot_reuse() -> None:
    """Distinct bookmakers refresh concurrently (barrier proves true overlap + speedup),
    while pre/post fixture reads reuse `hub.snapshot()` (only 2 snapshots per job)."""
    clock = _Clock(BASE_T)
    hub = _SnapFakeHub(clock)
    now = clock.t
    hub.fixtures[("BookA", "prematch", "f1")] = _reval_fx("f1", "m1", "s1", 2.20, now - 20)
    hub.fixtures[("BookB", "prematch", "f2")] = _reval_fx("f2", "m2", "s2", 2.20, now - 20)

    barrier = threading.Barrier(2, timeout=3.0)
    per_delay = 0.12

    def parallel_refresh(req):
        # Raises BrokenBarrierError if BookA and BookB ever ran sequentially!
        barrier.wait()
        time.sleep(per_delay)
        t = now + 0.15
        with hub._lock:
            key = (req.bookmaker, "prematch", req.fixture_id)
            m = hub.fixtures[key].markets[0]
            hub.fixtures[key] = _reval_fx(req.fixture_id, m.id, m.selections[0].id, 2.20, t)
        return refresh_mod.RefreshResult(
            req.request_id, req.candidate_id, req.bookmaker, req.fixture_id,
            refresh_mod.STATUS_REFRESHED, elapsed_ms=120,
            matched_requested_markets=True, matched_requested_selections=True,
        )

    hub.on_refresh = parallel_refresh
    opp = {
        "key": "opp-par", "live": False, "profit": 10.0, "market": "h2h",
        "settlement": "verified", "klass": "confirmed", "event": {"sport": "tennis"}, "stake": 100.0,
        "legs": [
            {"bookmaker": "BookA", "source": "prematch", "fixture": "f1", "market_id": "m1",
             "selection_id": "s1", "price": 2.20, "outcome": "home"},
            {"bookmaker": "BookB", "source": "prematch", "fixture": "f2", "market_id": "m2",
             "selection_id": "s2", "price": 2.20, "outcome": "away"},
        ],
    }

    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False, max_workers=4)
    try:
        t0 = time.perf_counter()
        res = rev.revalidate_sync(opp, None, now=now, force=True)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert res["status"] == "confirmed", res
        assert elapsed_ms < 220.0, f"expected parallel <220 ms (vs >=240 ms sequential), got {elapsed_ms:.1f} ms"
        # Snapshot reused: 1 for pre-check loop + 1 for post-check loop = 2 (NOT 4!)
        assert hub.snapshot_enters == 2, f"expected 2 hub snapshots, got {hub.snapshot_enters}"
        tm = res["timings"]
        assert tm["collector_roundtrip_ms"] < 220.0, tm
        assert tm["total_ms"] < 230.0, tm
    finally:
        rev.close(wait=False)


def test_parallel_revalidation_serializes_same_bookmaker() -> None:
    """Two legs on the SAME bookmaker MUST run sequentially (never overlap),
    while a leg on a distinct bookmaker runs concurrently alongside them."""
    clock = _Clock(BASE_T)
    hub = _SnapFakeHub(clock)
    now = clock.t
    hub.fixtures[("BookA", "prematch", "f1")] = _reval_fx("f1", "m1", "s1", 3.20, now - 20)
    hub.fixtures[("BookA", "prematch", "f2")] = _reval_fx("f2", "m2", "s2", 3.20, now - 20)
    hub.fixtures[("BookB", "prematch", "f3")] = _reval_fx("f3", "m3", "s3", 3.20, now - 20)

    lock = threading.Lock()
    active_by_book: dict[str, int] = {}
    max_by_book: dict[str, int] = {}
    book_b_overlapped_a = threading.Event()
    order_a: list[str] = []

    def handler(req):
        with lock:
            active_by_book[req.bookmaker] = active_by_book.get(req.bookmaker, 0) + 1
            max_by_book[req.bookmaker] = max(max_by_book.get(req.bookmaker, 0), active_by_book[req.bookmaker])
            if req.bookmaker == "BookA":
                order_a.append(req.fixture_id)
            if active_by_book.get("BookA", 0) > 0 and active_by_book.get("BookB", 0) > 0:
                book_b_overlapped_a.set()
        try:
            time.sleep(0.06)
            t = now + 0.1
            with hub._lock:
                key = (req.bookmaker, "prematch", req.fixture_id)
                m = hub.fixtures[key].markets[0]
                hub.fixtures[key] = _reval_fx(req.fixture_id, m.id, m.selections[0].id, 3.20, t)
            return refresh_mod.RefreshResult(
                req.request_id, req.candidate_id, req.bookmaker, req.fixture_id,
                refresh_mod.STATUS_REFRESHED, elapsed_ms=60,
                matched_requested_markets=True, matched_requested_selections=True,
            )
        finally:
            with lock:
                active_by_book[req.bookmaker] -= 1

    hub.on_refresh = handler
    opp = {
        "key": "opp-same-bk", "live": False, "profit": 6.67, "market": "h2h",
        "settlement": "verified", "klass": "confirmed", "event": {"sport": "soccer"}, "stake": 100.0,
        "legs": [
            {"bookmaker": "BookA", "source": "prematch", "fixture": "f1", "market_id": "m1",
             "selection_id": "s1", "price": 3.20, "outcome": "home"},
            {"bookmaker": "BookA", "source": "prematch", "fixture": "f2", "market_id": "m2",
             "selection_id": "s2", "price": 3.20, "outcome": "draw"},
            {"bookmaker": "BookB", "source": "prematch", "fixture": "f3", "market_id": "m3",
             "selection_id": "s3", "price": 3.20, "outcome": "away"},
        ],
    }

    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False, max_workers=4)
    try:
        res = rev.revalidate_sync(opp, None, now=now, force=True)
        assert res["status"] == "confirmed", res
        assert max_by_book["BookA"] == 1, f"BookA legs overlapped: {max_by_book}"
        assert order_a == ["f1", "f2"], f"BookA leg order broken: {order_a}"
        assert book_b_overlapped_a.is_set(), "BookB should have overlapped concurrently with BookA"
    finally:
        rev.close(wait=False)


def test_parallel_revalidation_preserves_high_roi_post_detection_cutoff() -> None:
    """`>=20%` ROI under parallel fan-out MUST still reject any leg whose `confirmed_at < started_at`
    and enqueue high-ROI review."""
    with tempfile.TemporaryDirectory() as td:
        rq = ReviewQueue(str(Path(td) / "rq.sqlite3"))
        clock = _Clock(BASE_T)
        hub = _SnapFakeHub(clock)
        now = clock.t
        # Both legs look fresh (5s old), profit ~25% (>=20%) -> requires post-detection confirmation >= now
        hub.fixtures[("BookA", "prematch", "f1")] = _reval_fx("f1", "m1", "s1", 2.50, now - 5)
        hub.fixtures[("BookB", "prematch", "f2")] = _reval_fx("f2", "m2", "s2", 2.50, now - 5)

        def handler(req):
            # BookA gets post-detection confirmation, BookB stays at now - 5 (pre-detection!)
            if req.bookmaker == "BookA":
                with hub._lock:
                    hub.fixtures[("BookA", "prematch", "f1")] = _reval_fx("f1", "m1", "s1", 2.50, now + 0.1)
            return refresh_mod.RefreshResult(
                req.request_id, req.candidate_id, req.bookmaker, req.fixture_id,
                refresh_mod.STATUS_REFRESHED, elapsed_ms=20,
                matched_requested_markets=True, matched_requested_selections=True,
            )

        hub.on_refresh = handler
        opp = {
            "key": "opp-high-roi", "live": False, "profit": 25.0, "market": "h2h",
            "settlement": "verified", "klass": "confirmed", "event": {"sport": "tennis"}, "stake": 100.0,
            "legs": [
                {"bookmaker": "BookA", "source": "prematch", "fixture": "f1", "market_id": "m1",
                 "selection_id": "s1", "price": 2.50, "outcome": "home"},
                {"bookmaker": "BookB", "source": "prematch", "fixture": "f2", "market_id": "m2",
                 "selection_id": "s2", "price": 2.50, "outcome": "away"},
            ],
        }
        rev = ArbRevalidator(hub, clock=clock, review_queue=rq, auto_enabled=False, max_workers=4)
        try:
            res = rev.revalidate_sync(opp, None, now=now, force=False)
            assert res["status"] == "invalidated", res
            assert res["reason"] == "BookB:stale_after_refresh", res
            assert res["high_roi_review_id"] is not None
            assert len(rq.list_proposals(category="odds_anomaly")) == 1
        finally:
            rev.close(wait=False)


def test_parallel_revalidation_saturated_leg_pool_pickup_timing() -> None:
    """When `_leg_pool` workers are saturated, a queued bookmaker group's `start_mono`
    MUST be stamped at worker pickup (not submit time) so `queue_wait_ms` captures leg-pool
    queue delay and `collector_roundtrip_ms` measures only leg refresh execution."""
    clock = _Clock(BASE_T)
    hub = _SnapFakeHub(clock)
    now = clock.t
    hub.fixtures[("BookA", "prematch", "f1")] = _reval_fx("f1", "m1", "s1", 2.20, now - 20)
    hub.fixtures[("BookB", "prematch", "f2")] = _reval_fx("f2", "m2", "s2", 2.20, now - 20)

    book_a_started = threading.Event()
    book_b_started = threading.Event()

    def handler(req):
        if req.bookmaker == "BookA":
            book_a_started.set()
            time.sleep(0.02)
        else:
            book_b_started.set()
            time.sleep(0.04)
        t = now + 0.30
        with hub._lock:
            key = (req.bookmaker, "prematch", req.fixture_id)
            m = hub.fixtures[key].markets[0]
            hub.fixtures[key] = _reval_fx(req.fixture_id, m.id, m.selections[0].id, 2.20, t)
        return refresh_mod.RefreshResult(
            req.request_id, req.candidate_id, req.bookmaker, req.fixture_id,
            refresh_mod.STATUS_REFRESHED, elapsed_ms=40,
            matched_requested_markets=True, matched_requested_selections=True,
        )

    hub.on_refresh = handler
    opp = {
        "key": "opp-sat-pool", "live": False, "profit": 10.0, "market": "h2h",
        "settlement": "verified", "klass": "confirmed", "event": {"sport": "tennis"}, "stake": 100.0,
        "legs": [
            {"bookmaker": "BookA", "source": "prematch", "fixture": "f1", "market_id": "m1",
             "selection_id": "s1", "price": 2.20, "outcome": "home"},
            {"bookmaker": "BookB", "source": "prematch", "fixture": "f2", "market_id": "m2",
             "selection_id": "s2", "price": 2.20, "outcome": "away"},
        ],
    }

    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False, max_workers=2)
    assert rev._leg_pool is not None
    pool_size = getattr(rev._leg_pool, "_max_workers", 6)
    barrier = threading.Barrier(pool_size + 1, timeout=5.0)
    release = threading.Event()

    def blocker():
        barrier.wait()
        release.wait(timeout=5.0)

    blocker_futs = [rev._leg_pool.submit(blocker) for _ in range(pool_size)]
    result_box: dict = {}

    def run_reval():
        try:
            result_box["res"] = rev.revalidate_sync(opp, None, now=now, force=True)
        except BaseException as exc:  # noqa: BLE001
            result_box["err"] = exc

    try:
        # Ensure every `_leg_pool` worker thread is actively occupied before submitting opp
        barrier.wait()
        th = threading.Thread(target=run_reval)
        th.start()
        # BookB is submitted to `_leg_pool` before BookA starts running inline
        assert book_a_started.wait(timeout=3.0), "inline BookA refresh did not start"
        time.sleep(0.18)
        assert not book_b_started.is_set(), "BookB should still be queued while `_leg_pool` is saturated"
        release.set()
        th.join(timeout=5.0)
        assert not th.is_alive(), "revalidation thread hung after releasing `_leg_pool`"
        assert "err" not in result_box, result_box.get("err")
        res = result_box["res"]
        assert res["status"] == "confirmed", res
        legs = {l["bookmaker"]: l for l in res["legs"]}
        leg_a, leg_b = legs["BookA"], legs["BookB"]
        # BookA ran inline immediately; BookB waited >=150 ms in `_leg_pool` then executed ~40 ms refresh
        assert leg_a["queue_wait_ms"] < 50.0, leg_a
        assert leg_b["queue_wait_ms"] >= 150.0, f"expected leg_pool queue delay in queue_wait_ms, got {leg_b}"
        assert 30.0 <= leg_b["collector_roundtrip_ms"] < leg_b["queue_wait_ms"], leg_b
        assert abs(leg_b["total_ms"] - (leg_b["queue_wait_ms"] + leg_b["collector_roundtrip_ms"])) <= 0.01, leg_b
        assert leg_b["total_ms"] >= 190.0, leg_b
        # Record collector_roundtrip_ms measures critical-path collector work (excludes leg_pool queue wait)
        assert res["timings"]["collector_roundtrip_ms"] < leg_b["queue_wait_ms"], res["timings"]
        assert res["timings"]["total_ms"] >= leg_b["total_ms"] - 5.0, res["timings"]
    finally:
        release.set()
        for f in blocker_futs:
            f.result(timeout=5.0)
        rev.close(wait=False)


# ------------------------------------------------------------------ 6. P0 #1 Gen-2 GC guard


def test_hub_maybe_full_gc_guard() -> None:
    """`Hub.maybe_full_gc()` is a no-op under default GC thresholds (bench/tests) and runs
    controlled `gc.collect()` only when gen2 >= 1_000_000 and interval has elapsed."""
    with tempfile.TemporaryDirectory() as td:
        hub = Hub([], {}, history_dir=td)
        orig_thresh = gc.get_threshold()
        try:
            # Default threshold -> no-op even with tiny interval
            gc.set_threshold(700, 10, 10)
            hub._last_full_gc = 0.0
            assert hub.maybe_full_gc(min_interval=0.001) is None

            # Suppressed gen2 -> triggers once interval elapses, then skips until next interval
            gc.set_threshold(150_000, 25, 1_000_000)
            hub._last_full_gc = 0.0
            collected = hub.maybe_full_gc(min_interval=0.001)
            assert isinstance(collected, int) and collected >= 0
            assert hub.maybe_full_gc(min_interval=3600.0) is None
        finally:
            gc.set_threshold(*orig_thresh)
            hub.close()


def run() -> None:
    test_evidence_record_version_cache_and_immutability()
    test_incremental_candidate_memo_differential_parity()
    test_stamps_release_markets_without_another_tick()
    test_stamp_headers_and_check_stamps_skip()
    test_review_queue_submit_many_equivalence_c10_and_atomicity()
    test_background_ops_review_sync_nonblocking_and_single_flight()
    test_lightweight_compare_summarize_parity()
    test_lightweight_compare_summarize_excludes_verified_subset_in_3book_clique()
    test_row_memo_prunes_disconnected_scopes_and_empty_live_phase()
    test_versioned_snapshot_candidates_index()
    test_candidate_index_releases_superseded_markets()
    test_candidate_index_releases_withdrawn_stream_after_tracker_expiry()
    test_parallel_revalidation_distinct_books_speedup_and_snapshot_reuse()
    test_parallel_revalidation_serializes_same_bookmaker()
    test_parallel_revalidation_preserves_high_roi_post_detection_cutoff()
    test_parallel_revalidation_saturated_leg_pool_pickup_timing()
    test_hub_maybe_full_gc_guard()
    print("tests_loop_perf: ALL OK (17 scenarios)")


if __name__ == "__main__":
    run()
