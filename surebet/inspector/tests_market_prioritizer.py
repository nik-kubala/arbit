"""Deterministic unit tests for surebet.inspector.market_prioritizer (Idea #13).

Proves:
- Strict "Collect all, classify few" non-promotion invariant (never promotes unclassified
  markets into arbitrage calculation; arbitrage_eligible=False everywhere).
- Zero mutation of Hub, OddsStore, Snapshot, input dicts, ReviewQueue SQLite, and
  MatchStore SQLite (including zero WAL/SHM sidecar creation on read-only snapshots).
- Deterministic total-order ranking across arbitrary input permutations & exact ties.
- Accurate overlap frequency, independent bookmaker family counting, market-specific
  freshness metrics, settlement evidence gaps, event identity status (verified vs
  ambiguous vs unmatched), prefill coverage, low-N warnings, and graceful empty/partial
  snapshot handling.
"""
from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from .. import config, match_store
from ..ingestion import bridge
from ..ingestion.contract import (
    CLOSED,
    MATCH,
    OPEN,
    REGULATION,
    SNAPSHOT,
    SUSPENDED,
    WINNER,
    Batch,
    Fixture,
    Health,
    Market,
    Selection,
    Semantics,
)
from ..ingestion.store import OddsStore
from ..review_queue import ReviewQueue
from . import market_prioritizer
from .arb import ArbSearch
from .hub import Hub, Snapshot
from .market_prioritizer import (
    DEFAULT_FRESH_THRESHOLD_SEC,
    DEFAULT_SCORING_WEIGHTS,
    POLICY_ID,
    compute_priority_score,
    normalize_raw_market_family,
    prefill_support_for_bookmakers,
    prioritize_unclassified_markets,
    settlement_evidence_for_family,
)
from .overlap_export import OverlapProducer
from .revalidator import ArbRevalidator

NOW = 1_760_000_000.0
FUTURE_START = NOW + 7200.0


def _sel(sid: str, name: str, price: float | None = 1.9, *, status: str = OPEN, role: str | None = None) -> Selection:
    return Selection(id=sid, name=name, price=price, status=status, role=role)


def _raw_market(
    mid: str,
    name: str,
    *,
    type_id: str | None = None,
    confirmed_at: float | None = NOW - 10.0,
    max_age: float | None = 120.0,
    status: str = OPEN,
    note: str | None = "neoverený typ trhu",
    selections: tuple[Selection, ...] | None = None,
    extra: dict | None = None,
) -> Market:
    sels = (
        (_sel(f"{mid}_1", "Over 9.5", 1.85), _sel(f"{mid}_2", "Under 9.5", 1.95))
        if selections is None
        else selections
    )
    return Market(
        id=mid,
        name=name,
        type_id=type_id,
        status=status,
        semantics=None,
        note=note,
        confirmed_at=confirmed_at,
        max_age=max_age,
        selections=sels,
        extra=dict(extra or {}),
    )


def _classified_1x2(mid: str = "m_1x2", *, confirmed_at: float = NOW - 5.0) -> Market:
    sem = Semantics(WINNER, 3, MATCH, REGULATION)
    return Market(
        id=mid,
        name="Výsledok zápasu",
        type_id="19",
        status=OPEN,
        semantics=sem,
        confirmed_at=confirmed_at,
        max_age=120.0,
        selections=(
            _sel("s1", "1", 2.1, role="home"),
            _sel("s0", "X", 3.4, role="draw"),
            _sel("s2", "2", 3.2, role="away"),
        ),
    )


def _fixture(
    fid: str,
    *,
    sport: str | None = "soccer",
    sport_raw: str = "Futbal",
    home: str | None = "Slovan Bratislava",
    away: str | None = "Spartak Trnava",
    competition_id: str | None = None,
    start: float | None = FUTURE_START,
    confirmed_at: float = NOW - 10.0,
    max_age: float = 120.0,
    markets: tuple[Market, ...] = (),
    live: bool = False,
    status: str = OPEN,
    complete: bool = True,
    refs: dict[str, str] | None = None,
    extra: dict | None = None,
) -> Fixture:
    name = f"{home} - {away}" if home and away else f"Event {fid}"
    return Fixture(
        id=fid,
        name=name,
        sport_raw=sport_raw,
        sport=sport,
        competition="Niké Liga",
        competition_id=competition_id,
        home=home,
        away=away,
        start=start,
        live=live,
        status=status,
        complete=complete,
        confirmed_at=confirmed_at,
        max_age=max_age,
        markets=markets,
        refs=dict(refs or {}),
        extra=dict(extra or {}),
    )


def _apply_snapshot(hub: Hub, bookmaker: str, fixtures: tuple[Fixture, ...], *, source: str = "prematch", at: float = NOW) -> None:
    ln = hub.lane(bookmaker)
    assert ln is not None
    batch = Batch(
        bookmaker=bookmaker,
        source=source,
        epoch="ep-1",
        seq=1,
        kind=SNAPSHOT,
        at=at,
        health=Health(True, "connected", (), 120.0),
        fixtures=fixtures,
    )
    res = ln.store.apply(batch)
    assert res.status == "applied", res


class MarketPrioritizerTests(unittest.TestCase):
    def test_empty_container_names_keep_empty_label_and_type_fallback(self) -> None:
        # Empty JSON arrays and objects can reach the prioritizer unchanged.
        def snapshot(name):
            return {"Tipos": [_fixture("f", markets=(
                _raw_market("a", name, type_id="T-17"),
                _raw_market("b", name),
            ))]}

        expected = prioritize_unclassified_markets(snapshot(""), now=NOW)
        for name in ([], {}):
            with self.subTest(name=name):
                rows = snapshot(name)
                before = copy.deepcopy(rows)
                result = prioritize_unclassified_markets(rows, now=NOW)
                self.assertEqual(rows, before)
                self.assertEqual(result, expected)
                self.assertEqual([(c["market_family_key"], c["display_label"], c["raw_labels"])
                                  for c in result["candidates"]], [
                    ("soccer:raw_type_t_17", "Soccer: Raw Type T-17", []),
                    ("soccer:raw_type_unknown", "Soccer: Raw Type unknown", []),
                ])

    def test_repeated_labels_across_events_bound_normalization_not_observations(self) -> None:
        rows = {"Tipos": [
            _fixture(
                f"f{i}", home=f"Alpha {i}", away=f"Beta {i}",
                markets=(_raw_market(f"m{i}", "Počet rohov", type_id="501", note=f"note {i}",
                                     confirmed_at=NOW - i * 10),),
            )
            for i in range(12)
        ]}
        before = copy.deepcopy(rows)
        with patch.object(market_prioritizer, "normalize_raw_market_family",
                          wraps=normalize_raw_market_family) as normalize:
            result = prioritize_unclassified_markets(rows, now=NOW)
        self.assertEqual(rows, before)
        cand, = result["candidates"]
        self.assertEqual(cand["market_family_key"], "soccer:corners_total")
        self.assertEqual(cand["observation_count"], 12)
        self.assertEqual(cand["freshness"]["fresh_count"], 4)
        self.assertEqual(cand["freshness"]["stale_count"], 8)
        self.assertEqual(len(cand["native_types"]), 12)
        self.assertEqual(normalize.call_count, 1)

    def test_reused_labels_keep_participant_boundaries_sport_and_fallback_type(self) -> None:
        # The same label is a participant on only some fixtures. Keep exact word
        # boundaries, including after accent folding and whitespace normalization.
        rows = {"Tipos": [
            _fixture("1", home="Rohy FC", markets=(
                _raw_market("a", "Róhy  FC", type_id="a"),
                _raw_market("b", "Róhy  FC", type_id="b"),
            )),
            _fixture("2", away="RÓHY FC", markets=(_raw_market("b", "Róhy  FC", type_id="b"),)),
            _fixture("3", home="Roh", markets=(_raw_market("c", "Róhy  FC", type_id="a"),)),
            _fixture("4", sport=None, sport_raw="Futsal", markets=(_raw_market("d", "Róhy  FC", type_id="a"),)),
            _fixture("5", sport=None, sport_raw="Florbal", markets=(_raw_market("e", "Róhy  FC", type_id="a"),)),
            _fixture("6", sport="icehockey", markets=(_raw_market("f", "Róhy  FC", type_id="a"),)),
        ]}
        result = prioritize_unclassified_markets(rows, now=NOW)
        self.assertEqual([c["market_family_key"] for c in result["candidates"]], [
            "soccer:raw_type_b", "icehockey:corners_total", "soccer:corners_total", "soccer:raw_type_a",
            "unmapped_florbal:corners_total", "unmapped_futsal:corners_total",
        ])
        self.assertEqual(result["candidates"][0]["display_label"], "Soccer: Róhy  FC")
        self.assertEqual(result, prioritize_unclassified_markets({"Tipos": rows["Tipos"][::-1]}, now=NOW))

    def test_raw_family_normalization_bilingual_and_no_shadowing(self) -> None:
        # Corners cluster consistently across Slovak & English labels and team names
        k1, _ = normalize_raw_market_family("soccer", "Počet rohov 9.5", "ufo:mtyp:00-corn")
        k2, _ = normalize_raw_market_family("soccer", "Rohy", "501")
        k3, _ = normalize_raw_market_family(
            "soccer", "Slovan Bratislava - Spartak Trnava: Počet rohov", "9001",
            home="Slovan Bratislava", away="Spartak Trnava",
        )
        k4, _ = normalize_raw_market_family("soccer", "Total Corners 10.5", "166")
        self.assertEqual(k1, "soccer:corners_total")
        self.assertEqual({k1, k2, k3, k4}, {"soccer:corners_total"})

        # Goalscorer must NOT be shadowed by shots ("Strelec" vs "Strely")
        ks, _ = normalize_raw_market_family("soccer", "Strelec gólu", "301")
        ksot, _ = normalize_raw_market_family("soccer", "Strely na bránu", "302")
        ksot_en, _ = normalize_raw_market_family("soccer", "Shots on Target", "303")
        ksh, _ = normalize_raw_market_family("soccer", "Počet striel 24.5", "304")
        self.assertEqual(ks, "soccer:goalscorer")
        self.assertEqual(ksot, "soccer:shots_on_target")
        self.assertEqual(ksot_en, "soccer:shots_on_target")
        self.assertEqual(ksh, "soccer:shots")

        # Period prefix + topic
        kh1, _ = normalize_raw_market_family("soccer", "1. polčas - Počet žltých kariet", "610")
        kh2, _ = normalize_raw_market_family("soccer", "1st Half Yellow Cards", "611")
        self.assertEqual(kh1, "soccer:half1_cards_total")
        self.assertEqual(kh2, "soccer:half1_cards_total")

        # Basketball overtime totals not mislabeled as goals
        kb, lbl_b = normalize_raw_market_family("basketball", "Total (Incl. Overtime)", "412")
        self.assertEqual(kb, "basketball:overtime_totals")
        self.assertNotIn("Goals", lbl_b)

        # Unknown exotic market falls back deterministically
        ke, _ = normalize_raw_market_family("soccer", "Špeciálna stávka na trénera", "999")
        self.assertTrue(ke.startswith("soccer:raw_"), ke)

    def test_strict_non_promotion_and_contract_shape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub([], {}, clock=lambda: NOW, history_dir=tmp)
            try:
                fx_f = _fixture(
                    "f1",
                    refs={"sportradar": "sr-100"},
                    markets=(
                        _classified_1x2("m1x2"),
                        _raw_market("mc1", "Počet rohov 9.5", type_id="ufo:mtyp:00-corn"),
                    ),
                )
                fx_t = _fixture(
                    "t1",
                    refs={"sportradar": "sr-100"},
                    markets=(
                        _classified_1x2("t1x2"),
                        _raw_market("tc1", "Počet rohov", type_id="501"),
                    ),
                )
                _apply_snapshot(hub, "FortunaSK", (fx_f,))
                _apply_snapshot(hub, "Tipos", (fx_t,))

                # Export before running prioritizer -> ONLY classified 1x2 enters arbitrage
                f_store = hub.lane("FortunaSK").store
                t_store = hub.lane("Tipos").store
                before_f, rep_before_f = bridge.export(f_store, "FortunaSK", False, NOW)
                before_t, rep_before_t = bridge.export(t_store, "Tipos", False, NOW)
                self.assertEqual(rep_before_f.markets_exported, 1)
                self.assertEqual(rep_before_t.markets_exported, 1)
                self.assertEqual(list(before_f[0].markets.keys()), ["h2h"])

                res = prioritize_unclassified_markets(
                    hub,
                    verified_cohorts=[("FortunaSK:f1", "Tipos:t1")],
                    now=NOW,
                    limit=50,
                    low_sample_threshold=10,
                )

                # Must be strictly valid JSON with no NaN/Infinity
                encoded = json.dumps(res, allow_nan=False)
                self.assertIsInstance(encoded, str)

                # Top-level contract assertions
                self.assertTrue(res["available"])
                self.assertEqual(res["policy"], POLICY_ID)
                self.assertFalse(res["arbitrage_eligible"])
                self.assertIn("Collect all, classify few", res["policy_note"])
                self.assertEqual(res["low_sample_threshold"], 10)
                self.assertEqual(res["scoring_weights"], DEFAULT_SCORING_WEIGHTS)
                self.assertEqual(res["summary"]["total_candidates"], 1)
                self.assertEqual(res["summary"]["multi_book_candidates"], 1)
                self.assertEqual(res["summary"]["total_unclassified_observations"], 2)
                self.assertEqual(res["summary"]["bookmakers_scanned"], ["FortunaSK", "Tipos"])

                # Classified 1x2 MUST NOT appear; only corners backlog item appears
                self.assertEqual(len(res["candidates"]), 1)
                cand = res["candidates"][0]
                self.assertEqual(cand["rank"], 1)
                self.assertEqual(cand["market_family_key"], "soccer:corners_total")
                self.assertFalse(cand["arbitrage_eligible"])
                self.assertIn("Collect all, classify few", cand["policy_note"])
                self.assertEqual(cand["overlap_events"], 1)
                self.assertEqual(cand["bookmaker_count"], 2)
                self.assertEqual(cand["bookmakers"], ["FortunaSK", "Tipos"])
                self.assertEqual(cand["observation_count"], 2)
                self.assertEqual(cand["sample_size"], 1)
                self.assertTrue(cand["low_sample_warning"])
                self.assertEqual(cand["event_identity"]["verified_events"], 1)
                self.assertEqual(cand["event_identity"]["ambiguous_events"], 0)
                self.assertEqual(cand["event_identity"]["unmatched_events"], 0)
                self.assertEqual(cand["event_identity"]["verified_ratio"], 1.0)
                self.assertNotEqual(cand["settlement_evidence"]["status"], "verified")
                self.assertEqual(
                    cand["priority_score"],
                    round(sum(cand["score_breakdown"].values()), 2),
                )

                # Export AFTER running prioritizer -> still ONLY 1x2; raw markets remain semantics=None
                after_f, rep_after_f = bridge.export(f_store, "FortunaSK", False, NOW)
                after_t, rep_after_t = bridge.export(t_store, "Tipos", False, NOW)
                self.assertEqual(rep_after_f.markets_exported, 1)
                self.assertEqual(rep_after_t.markets_exported, 1)
                self.assertEqual(list(after_f[0].markets.keys()), ["h2h"])
                self.assertEqual(list(after_t[0].markets.keys()), ["h2h"])
                self.assertIsNone(f_store.sources("FortunaSK", NOW)[0].fixtures[0].markets[1].semantics)
            finally:
                hub.close()

    def test_zero_mutation_of_hub_snapshot_dict_and_sqlite_stores(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Real ReviewQueue SQLite (WAL-mode) closed cleanly before prioritizer runs
            rq_path = Path(tmp) / "review_queue.sqlite3"
            rq = ReviewQueue(rq_path)
            rq.submit(
                category="market_classification",
                entity_type="market_type",
                bookmaker="FortunaSK",
                source="prematch",
                sport="soccer",
                native_identifiers={"type_id": "ufo:mtyp:00-corn"},
                raw_labels={"name": "Počet rohov 9.5"},
                reason="neoverený typ",
                now=NOW,
            )
            # Also add a same-type_id proposal in a DIFFERENT sport to test sport scoping
            rq.submit(
                category="market_classification",
                entity_type="market_type",
                bookmaker="Tipos",
                source="prematch",
                sport="handball",
                native_identifiers={"type_id": "501"},
                raw_labels={"name": "Počet vylúčení"},
                reason="neoverený typ",
                now=NOW,
            )
            # Verify no WAL/SHM left before read
            rq_bytes_before = rq_path.read_bytes()
            files_before_rq = sorted(os.listdir(tmp))
            self.assertEqual(files_before_rq, ["review_queue.sqlite3"])

            # 2. Real MatchStore SQLite closed cleanly before prioritizer runs
            ms_dir = Path(tmp) / "ms"
            ms_dir.mkdir()
            ms_path = ms_dir / "match_store.sqlite3"
            store = match_store.MatchStore(path=str(ms_path))
            for kind, book, native, canonical in (
                ("participant", "FortunaSK", "slovan bratislava", "team:slovan"),
                ("participant", "FortunaSK", "spartak trnava", "team:trnava"),
                ("participant", "Tipos", "slovan bratislava", "team:slovan"),
                ("participant", "Tipos", "spartak trnava", "team:trnava"),
                ("competition", "FortunaSK", "comp-1", "comp:nike-liga"),
                ("competition", "Tipos", "comp-2", "comp:nike-liga"),
            ):
                store.record_verified_binding(
                    kind, book, "prematch", "soccer", native, canonical,
                    provenance="test: explicit evidence", author="qa", confidence=1.0,
                )
            # Also deny an unrelated pair to prove denied overrides are respected read-only
            store.add_override(
                "pair", "FortunaSK:deny_f|Tipos:deny_t", "different",
                author="qa", reason="distinct match",
            )
            store.close()
            # Ensure clean quiescent snapshot without pre-existing WAL/SHM before read-only check
            ms_files_before = sorted(os.listdir(ms_dir))
            self.assertIn("match_store.sqlite3", ms_files_before)
            self.assertFalse(any(f.endswith(("-wal", "-shm")) for f in ms_files_before), ms_files_before)
            ms_bytes_before = ms_path.read_bytes()

            # 3. Hub + Snapshot + plain mapping
            hub_dir = Path(tmp) / "hub"
            hub_dir.mkdir()
            hub = Hub([], {}, clock=lambda: NOW, history_dir=str(hub_dir))
            try:
                fx_f = _fixture(
                    "f1",
                    competition_id="comp-1",
                    markets=(_raw_market("mc1", "Počet rohov 9.5", type_id="ufo:mtyp:00-corn"),),
                )
                fx_t = _fixture(
                    "t1",
                    competition_id="comp-2",
                    markets=(_raw_market("tc1", "Počet rohov", type_id="501"),),
                )
                # Denied pair carrying same market name/teams must NOT be grouped as overlap!
                fx_df = _fixture(
                    "deny_f",
                    home="Denied FC",
                    away="Other FC",
                    start=FUTURE_START + 3600,
                    markets=(_raw_market("mdf", "Počet faulov", type_id="foul1"),),
                )
                fx_dt = _fixture(
                    "deny_t",
                    home="Denied FC",
                    away="Other FC",
                    start=FUTURE_START + 3600,
                    markets=(_raw_market("mdt", "Počet faulov", type_id="foul2"),),
                )
                _apply_snapshot(hub, "FortunaSK", (fx_f, fx_df))
                _apply_snapshot(hub, "Tipos", (fx_t, fx_dt))

                # Capture Hub lane memos/static/seq before
                ln_f, ln_t = hub.lane("FortunaSK"), hub.lane("Tipos")
                state_before = (
                    dict(ln_f.memo),
                    dict(ln_f.static),
                    ln_f.tracker.seq,
                    dict(ln_t.memo),
                    dict(ln_t.static),
                    ln_t.tracker.seq,
                )

                snap = Snapshot.build(hub, NOW)
                self.assertEqual(snap._by_book, {})
                self.assertIsNone(snap._index)

                # Run against Hub, Snapshot, AND plain dict
                res_hub = prioritize_unclassified_markets(
                    hub, review_queue=rq_path, registry_path=ms_path, now=NOW,
                )
                res_snap = prioritize_unclassified_markets(
                    snap, review_queue=rq, registry_path=ms_path, now=NOW,
                )
                plain = {"FortunaSK": [fx_f], "Tipos": [fx_t]}
                plain_copy = copy.deepcopy(plain)
                res_plain = prioritize_unclassified_markets(
                    plain, review_queue=rq_path, registry_path=ms_path, now=NOW,
                )

                # Zero mutations anywhere
                self.assertEqual(
                    state_before,
                    (
                        dict(ln_f.memo),
                        dict(ln_f.static),
                        ln_f.tracker.seq,
                        dict(ln_t.memo),
                        dict(ln_t.static),
                        ln_t.tracker.seq,
                    ),
                )
                self.assertEqual(snap._by_book, {})
                self.assertIsNone(snap._index)
                self.assertEqual(plain, plain_copy)
                self.assertEqual(rq_path.read_bytes(), rq_bytes_before)
                self.assertEqual(sorted(os.listdir(tmp)), sorted(files_before_rq + ["hub", "ms"]))
                self.assertEqual(ms_path.read_bytes(), ms_bytes_before)
                self.assertEqual(sorted(os.listdir(ms_dir)), ms_files_before)

                # ReviewQueue matched FortunaSK soccer corners (1), NOT Tipos handball type 501!
                for res in (res_hub, res_snap):
                    by_k = {c["market_family_key"]: c for c in res["candidates"]}
                    cand = by_k["soccer:corners_total"]
                    self.assertEqual(cand["settlement_evidence"]["review_queue_items"], 1)
                    self.assertEqual(cand["event_identity"]["verified_events"], 1)
                    self.assertEqual(cand["overlap_events"], 1)
                    # Denied pair must NOT be grouped into a matched overlap event!
                    fouls = by_k["soccer:fouls"]
                    self.assertEqual(fouls["overlap_events"], 0)
                    self.assertEqual(fouls["event_identity"]["verified_events"], 0)
                self.assertEqual(res_plain["candidates"][0]["settlement_evidence"]["review_queue_items"], 1)
            finally:
                hub.close()

    def test_ranking_determinism_under_input_permutations(self) -> None:
        # Build 3 distinct candidate families with varied overlaps, freshness, prefill, and identity
        f_fixtures = []
        n_fixtures = []
        t_fixtures = []
        s_fixtures = []
        k_fixtures = []
        verified_cohorts = []

        # 12 verified events with FortunaSK + NikeSK + Tipos carrying Corners (fresh 5s, full prefill)
        for i in range(12):
            home, away = f"TeamA{i}", f"TeamB{i}"
            st = FUTURE_START + i * 600
            f_fixtures.append(_fixture(
                f"fc{i}", home=home, away=away, start=st, confirmed_at=NOW - 5.0,
                markets=(
                    _raw_market(f"fcm{i}_1", "Počet rohov 9.5", type_id="corn", confirmed_at=NOW - 5.0),
                    _raw_market(f"fcm{i}_2", "Počet rohov 10.5", type_id="corn", confirmed_at=NOW - 7.0),
                ),
            ))
            n_fixtures.append(_fixture(
                f"nc{i}", home=home, away=away, start=st, confirmed_at=NOW - 6.0,
                markets=(_raw_market(f"ncm{i}", "Rohy", type_id="9001", confirmed_at=NOW - 6.0),),
            ))
            t_fixtures.append(_fixture(
                f"tc{i}", home=home, away=away, start=st, confirmed_at=NOW - 8.0,
                markets=(_raw_market(f"tcm{i}", "Počet rohov", type_id="501", confirmed_at=NOW - 8.0),),
            ))
            verified_cohorts.append((f"FortunaSK:fc{i}", f"NikeSK:nc{i}", f"Tipos:tc{i}"))

        # 4 ambiguous events with Stake + Synottip carrying Yellow Cards (stale 55s, 0% prefill)
        for i in range(4):
            home, away = f"ClubX{i}", f"ClubY{i}"
            st = FUTURE_START + 20_000 + i * 600
            s_fixtures.append(_fixture(
                f"sy{i}", home=home, away=away, start=st, confirmed_at=NOW - 55.0,
                markets=(_raw_market(f"sym{i}", "Počet žltých kariet", type_id="700", confirmed_at=NOW - 55.0),),
            ))
            k_fixtures.append(_fixture(
                f"st{i}", home=home, away=away, start=st, confirmed_at=NOW - 65.0,
                markets=(_raw_market(f"stm{i}", "Total Yellow Cards", type_id="139", confirmed_at=NOW - 65.0),),
            ))

        # 2 unmatched single-book fixtures on FortunaSK carrying Offsides
        for i in range(2):
            f_fixtures.append(_fixture(
                f"fo{i}", home=f"SoloH{i}", away=f"SoloA{i}", start=FUTURE_START + 50_000 + i * 600,
                markets=(_raw_market(f"fom{i}", "Počet ofsajdov", type_id="off", confirmed_at=NOW - 4.0),),
            ))

        order_a = {
            "FortunaSK": list(f_fixtures),
            "NikeSK": list(n_fixtures),
            "Tipos": list(t_fixtures),
            "Synottip": list(s_fixtures),
            "Stake": list(k_fixtures),
        }
        order_b = {
            "Stake": list(reversed(k_fixtures)),
            "Tipos": list(reversed(t_fixtures)),
            "Synottip": list(reversed(s_fixtures)),
            "FortunaSK": list(reversed(f_fixtures)),
            "NikeSK": list(reversed(n_fixtures)),
        }

        res_a = prioritize_unclassified_markets(
            order_a, verified_cohorts=verified_cohorts, now=NOW, low_sample_threshold=10,
        )
        res_b = prioritize_unclassified_markets(
            order_b, verified_cohorts=list(reversed(verified_cohorts)), now=NOW, low_sample_threshold=10,
        )

        # Byte-for-byte identical JSON regardless of input dict/list ordering
        self.assertEqual(
            json.dumps(res_a, sort_keys=True, allow_nan=False),
            json.dumps(res_b, sort_keys=True, allow_nan=False),
        )

        keys = [c["market_family_key"] for c in res_a["candidates"]]
        self.assertEqual(keys, ["soccer:corners_total", "soccer:cards_total", "soccer:offsides"])

        # Rank 1: corners (12 overlap events >= 10 -> no low-sample warning; 48 obs = 12*(2+1+1))
        c1 = res_a["candidates"][0]
        self.assertEqual(c1["rank"], 1)
        self.assertEqual(c1["overlap_events"], 12)
        self.assertEqual(c1["observation_count"], 48)
        self.assertEqual(c1["sample_size"], 12)
        self.assertFalse(c1["low_sample_warning"])
        self.assertEqual(c1["bookmaker_count"], 3)
        self.assertEqual(c1["freshness"]["fresh_ratio"], 1.0)
        self.assertEqual(c1["prefill_support"]["coverage_ratio"], 1.0)
        self.assertEqual(c1["event_identity"]["verified_events"], 12)
        self.assertEqual(c1["event_identity"]["verified_ratio"], 1.0)
        self.assertEqual(c1["settlement_evidence"]["status"], "partial")
        self.assertEqual(c1["settlement_evidence"]["rulebook_covered_bookmakers"], ["FortunaSK", "Tipos"])
        self.assertEqual(c1["settlement_evidence"]["rulebook_missing_bookmakers"], ["NikeSK"])
        self.assertIn("risk:official_stats_source", c1["settlement_evidence"]["missing_items"])

        # Rank 2: cards (4 ambiguous overlap events < 10 -> low_sample_warning=True; stale; 0% prefill)
        c2 = res_a["candidates"][1]
        self.assertEqual(c2["rank"], 2)
        self.assertEqual(c2["overlap_events"], 4)
        self.assertEqual(c2["sample_size"], 4)
        self.assertTrue(c2["low_sample_warning"])
        self.assertEqual(c2["freshness"]["fresh_ratio"], 0.0)
        self.assertEqual(c2["freshness"]["median_age_sec"], 60.0)
        self.assertEqual(c2["prefill_support"]["coverage_ratio"], 0.0)
        self.assertEqual(c2["prefill_support"]["unsupported_bookmakers"], ["Stake", "Synottip"])
        self.assertEqual(c2["event_identity"]["verified_events"], 0)
        self.assertEqual(c2["event_identity"]["ambiguous_events"], 4)
        self.assertEqual(c2["settlement_evidence"]["status"], "missing")

        # Rank 3: offsides (single bookmaker -> 0 overlap events, 0 overlap & bookmaker_count score)
        c3 = res_a["candidates"][2]
        self.assertEqual(c3["rank"], 3)
        self.assertEqual(c3["overlap_events"], 0)
        self.assertEqual(c3["bookmaker_count"], 1)
        self.assertEqual(c3["score_breakdown"]["overlap"], 0.0)
        self.assertEqual(c3["score_breakdown"]["bookmaker_count"], 0.0)
        self.assertTrue(c3["low_sample_warning"])
        self.assertGreater(c1["priority_score"], c2["priority_score"])
        self.assertGreater(c2["priority_score"], c3["priority_score"])

    def test_freshness_edge_cases_header_only_clock_ahead_and_suspended(self) -> None:
        # 1. Header-only confirmation must NOT fabricate freshness
        fx_header_only = _fixture(
            "f_hdr",
            confirmed_at=NOW - 2.0,
            extra={"header_only_confirm": True},
            markets=(_raw_market("m_hdr", "Počet rohov", confirmed_at=None),),
        )
        # 2. Clock ahead (> +5s) must be unknown age, not fresh
        fx_ahead = _fixture(
            "f_ah",
            confirmed_at=NOW,
            markets=(_raw_market("m_ah", "Počet rohov", confirmed_at=NOW + 20.0),),
        )
        # 3. Suspended market with fresh timestamp must count as known age, NOT fresh
        fx_susp = _fixture(
            "f_su",
            markets=(_raw_market("m_su", "Počet kariet", confirmed_at=NOW - 5.0, status=SUSPENDED),),
        )
        # 4. Market with no offered selections (closed/price=None) must NOT count as fresh
        fx_unoff = _fixture(
            "f_un",
            markets=(
                _raw_market(
                    "m_un",
                    "Počet kariet",
                    confirmed_at=NOW - 4.0,
                    selections=(_sel("s1", "Over", None), _sel("s2", "Under", 1.9, status=CLOSED)),
                ),
            ),
        )
        # 5. Open offered market with age 10s <= 30s IS fresh
        fx_ok = _fixture(
            "f_ok",
            markets=(_raw_market("m_ok", "Počet kariet", confirmed_at=NOW - 10.0),),
        )

        res = prioritize_unclassified_markets(
            {"FortunaSK": [fx_header_only, fx_ahead, fx_susp, fx_unoff, fx_ok]},
            now=NOW,
            fresh_threshold_sec=DEFAULT_FRESH_THRESHOLD_SEC,
        )
        by_key = {c["market_family_key"]: c for c in res["candidates"]}

        corners_f = by_key["soccer:corners_total"]["freshness"]
        self.assertEqual(corners_f["n"], 0)
        self.assertIsNone(corners_f["fresh_ratio"])
        self.assertIsNone(corners_f["median_age_sec"])
        self.assertEqual(corners_f["unknown_age_count"], 2)
        self.assertEqual(by_key["soccer:corners_total"]["score_breakdown"]["freshness"], 0.0)

        cards_f = by_key["soccer:cards_total"]["freshness"]
        self.assertEqual(cards_f["n"], 3)
        self.assertEqual(cards_f["fresh_count"], 1)
        self.assertEqual(cards_f["stale_count"], 2)
        self.assertAlmostEqual(cards_f["fresh_ratio"], round(1 / 3, 4))
        self.assertEqual(cards_f["median_age_sec"], 5.0)

    def test_low_sample_warning_uses_overlap_events_not_alternate_lines(self) -> None:
        # Only 2 matched events, but each bookmaker offers 8 alternate corner lines (32 total observations).
        # Honest sample_size must be 2 (overlap_events), triggering low_sample_warning for threshold=10!
        f_list, t_list = [], []
        for i in range(2):
            f_mkts = tuple(
                _raw_market(f"fm_{i}_{l}", f"Počet rohov {l + 0.5}", type_id="corn", confirmed_at=NOW - 5.0)
                for l in range(6, 14)
            )
            t_mkts = tuple(
                _raw_market(f"tm_{i}_{l}", f"Počet rohov {l + 0.5}", type_id="501", confirmed_at=NOW - 6.0)
                for l in range(6, 14)
            )
            f_list.append(_fixture(f"f{i}", home=f"H{i}", away=f"A{i}", start=FUTURE_START + i * 300, markets=f_mkts))
            t_list.append(_fixture(f"t{i}", home=f"H{i}", away=f"A{i}", start=FUTURE_START + i * 300, markets=t_mkts))

        res = prioritize_unclassified_markets(
            {"FortunaSK": f_list, "Tipos": t_list},
            verified_cohorts=[("FortunaSK:f0", "Tipos:t0"), ("FortunaSK:f1", "Tipos:t1")],
            now=NOW,
            low_sample_threshold=10,
        )
        cand = res["candidates"][0]
        self.assertEqual(cand["observation_count"], 32)
        self.assertEqual(cand["overlap_events"], 2)
        self.assertEqual(cand["sample_size"], 2)
        self.assertTrue(cand["low_sample_warning"])
        self.assertIn("low sample", cand["next_step"].lower())

    def test_identical_c3_entries_cannot_distinguish_two_verified_pairings(self) -> None:
        # Same labels, kickoff and raw markets. Only the registry distinguishes
        # Fortuna + Tipos (corners) from Fortuna + Nike (cards).
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        hub = Hub([], {}, clock=lambda: NOW, history_dir=tmp)
        self.addCleanup(hub.close)
        self.addCleanup(match_store._close_evidence_reader)
        corners = _raw_market("r", "Rohy")
        cards = _raw_market("k", "Počet kariet")
        markets = {"FortunaSK": (corners, cards), "Tipos": (corners,), "NikeSK": (cards,), "MonacoBetSK": ()}
        for book, raw in markets.items():
            fx = _fixture("event", home="Alpha FC", away="Beta FC", competition_id="league",
                          markets=(_classified_1x2(), *raw))
            _apply_snapshot(hub, book, (fx,))

        entries = []
        keys = ("soccer:corners_total", "soccer:cards_total")
        for partner, expected in (("Tipos", (1, 0)), ("NikeSK", (0, 1))):
            path = str(Path(tmp) / f"{partner}.sqlite3")
            store = match_store.MatchStore(path)
            try:
                for book in markets:
                    group = "one" if book in ("FortunaSK", partner) else "two"
                    for kind, native in (("participant", "alpha fc"), ("participant", "beta fc"),
                                         ("competition", "league")):
                        store.record_verified_binding(kind, book, "prematch", "soccer", native, f"{group}:{native}",
                                                      provenance="test", author="qa", confidence=1.0)
            finally:
                store.close()
            producer = OverlapProducer(clock=lambda: NOW)
            with patch.object(config, "MATCH_STORE_FILE", path):
                arb = ArbSearch(hub, clock=lambda: NOW, overlap_producer=producer,
                                revalidator=ArbRevalidator(hub, clock=lambda: NOW, auto_enabled=False))
                self.addCleanup(arb.revalidator.close)
                arb.run_once()
            snapshot = producer.latest()
            self.assertEqual(snapshot["stats"]["verified_entries"], 4)
            entries.append(snapshot["books"])
            proven = prioritize_unclassified_markets(hub, arb=arb)
            by_key = {c["market_family_key"]: c["event_identity"] for c in proven["candidates"]}
            self.assertEqual(tuple(by_key[k]["verified_overlap_events"] for k in keys), expected)
            self.assertEqual(proven["candidates"][0]["market_family_key"], keys[expected.index(1)])
            # The split family occurs on two verified events, once on each.
            self.assertEqual(by_key[keys[expected.index(0)]]["verified_events"], 2)

            # Registry unavailable between publication and the analytics request.
            Path(path + match_store.RECOVERY_MARKER_SUFFIX).touch()
            fallback = prioritize_unclassified_markets(hub, arb=arb, low_sample_threshold=1)
            with self.subTest(partner=partner):
                for row in fallback["candidates"]:
                    self.assertEqual(row["event_identity"]["verified_overlap_events"], 0)
                    self.assertEqual(row["event_identity"]["ambiguous_overlap_events"], 1)
                    self.assertIn("Verify event identity", row["next_step"])
                self.assertEqual(fallback, prioritize_unclassified_markets(hub, low_sample_threshold=1))
        self.assertEqual(entries[0], entries[1])

    def test_c3_cannot_verify_separate_fixtures(self) -> None:
        raw = (_raw_market("m", "Rohy"),)
        denied = match_store.EvidenceSnapshot(NOW, True, (), frozenset({"FortunaSK:f|Tipos:t"}))
        for case, book_a, book_b, live, evidence, families in (
            ("denied", "FortunaSK", "Tipos", False, denied, 2),
            ("different phases", "FortunaSK", "Tipos", True, None, 2),
            ("one family", "ChanceSK", "TipsportSK", False, None, 1),
        ):
            with self.subTest(case=case):
                fixtures = {book_a: [_fixture("f", markets=raw)], book_b: [_fixture("t", live=live, markets=raw)]}
                snap = {"schema": "surebet-overlap/1", "books": {
                    book_a: {"f": {"identity_provenance": "verified_registry"}},
                    book_b: {"t": {"identity_provenance": "verified_anchor"}},
                }}
                res = prioritize_unclassified_markets(fixtures, overlap_snapshot=snap, evidence=evidence,
                                                      include_live=True, now=NOW)
                row, = res["candidates"]
                self.assertEqual(row["bookmaker_count"], families)
                self.assertEqual(row["overlap_events"], 0)
                self.assertEqual(row["event_identity"]["verified_events"], 0)
                self.assertEqual(row["event_identity"]["verified_ratio"], 0.0)
                self.assertEqual(row["event_identity"]["ambiguous_events"], 2)

    def test_only_proven_cohorts_contribute_to_verified_ratio(self) -> None:
        # Same family of markets on a proven pair, a heuristic pair and one unpaired fixture.
        f0 = _fixture("f0", home="Alpha FC", away="Beta FC", start=FUTURE_START,
                      markets=(_raw_market("mf0", "Počet rohov", type_id="c1"),))
        t0 = _fixture("t0", home="Alpha FC", away="Beta FC", start=FUTURE_START,
                      markets=(_raw_market("mt0", "Počet rohov", type_id="c2"),))
        f1 = _fixture("f1", home="Gamma FC", away="Delta FC", start=FUTURE_START + 3600,
                      markets=(_raw_market("mf1", "Počet rohov", type_id="c1"),))
        t1 = _fixture("t1", home="Gamma FC", away="Delta FC", start=FUTURE_START + 3600,
                      markets=(_raw_market("mt1", "Počet rohov", type_id="c2"),))

        overlap_snap = {
            "schema": "surebet-overlap/1",
            "books": {
                "FortunaSK": {
                    "f0": {"identity_provenance": "verified_anchor", "bookmaker_count": 2},
                    "f1": {"identity_provenance": "diagnostic_high", "bookmaker_count": 2},
                },
                "Tipos": {
                    "t0": {"identity_provenance": "verified_anchor", "bookmaker_count": 2},
                    "t1": {"identity_provenance": "diagnostic_high", "bookmaker_count": 2},
                    "solo": {"identity_provenance": "verified_registry", "bookmaker_count": 2},
                },
            },
        }
        solo = _fixture("solo", home="Other FC", markets=(_raw_market("s", "Rohy"),))
        fixtures = {"FortunaSK": [f0, f1], "Tipos": [t0, t1, solo]}
        pair = ("FortunaSK:f1", "Tipos:t1")
        res = prioritize_unclassified_markets(fixtures, overlap_snapshot=overlap_snap,
                                              verified_cohorts=[pair, pair[::-1]], now=NOW)
        row, = res["candidates"]
        self.assertEqual(row["sample_size"], 2)
        self.assertEqual(row["score_breakdown"]["identity"], 7.5)
        ei = row["event_identity"]
        self.assertEqual(ei["verified_events"], 1)
        self.assertEqual(ei["ambiguous_events"], 2)
        self.assertEqual(ei["unmatched_events"], 0)
        self.assertEqual(ei["verified_ratio"], 0.3333)
        self.assertEqual(ei["verified_overlap_events"], 1)
        self.assertEqual(ei["ambiguous_overlap_events"], 1)

    def test_prefill_and_settlement_helpers_cover_all_six_bookmakers(self) -> None:
        pf_all = prefill_support_for_bookmakers(["FortunaSK", "NikeSK", "Tipos", "TipsportSK", "Synottip", "Stake"])
        self.assertEqual(pf_all["supported_bookmakers"], ["FortunaSK", "NikeSK", "Tipos", "TipsportSK"])
        self.assertEqual(pf_all["unsupported_bookmakers"], ["Stake", "Synottip"])
        self.assertAlmostEqual(pf_all["coverage_ratio"], round(4 / 6, 4))

        pf_empty = prefill_support_for_bookmakers([])
        self.assertIsNone(pf_empty["coverage_ratio"])

        se_tennis = settlement_evidence_for_family(["tennis"], ["FortunaSK", "Stake"], "aces")
        self.assertEqual(se_tennis["status"], "partial")
        self.assertIn("rulebook_missing:Stake", se_tennis["missing_items"])
        self.assertIn("risk:retirement", se_tennis["missing_items"])
        self.assertIn("risk:official_stats_source", se_tennis["missing_items"])
        self.assertIn("risk:postponement", se_tennis["missing_items"])

        se_hockey = settlement_evidence_for_family(["icehockey"], ["Synottip", "Stake"], "period1_totals_goals")
        self.assertEqual(se_hockey["status"], "missing")
        self.assertIn("risk:regulation_vs_overtime", se_hockey["missing_items"])

    def test_same_bookmaker_family_does_not_count_as_multi_book_overlap(self) -> None:
        # FortunaSK and FortunaCZ share book_family "Fortuna" -> must NOT count as >=2 independent families
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub([], {}, clock=lambda: NOW, history_dir=tmp, families={"FortunaCZ": "Fortuna"})
            try:
                fx_sk = _fixture("sk1", markets=(_raw_market("m1", "Počet rohov"),))
                fx_cz = _fixture("cz1", markets=(_raw_market("m2", "Počet rohov"),))
                _apply_snapshot(hub, "FortunaSK", (fx_sk,))
                _apply_snapshot(hub, "FortunaCZ", (fx_cz,))
                res = prioritize_unclassified_markets(hub, now=NOW)
                cand = res["candidates"][0]
                self.assertEqual(cand["bookmaker_count"], 1)
                self.assertEqual(cand["overlap_events"], 0)
                self.assertEqual(res["summary"]["multi_book_candidates"], 0)
            finally:
                hub.close()

    def test_empty_partial_live_exclusion_and_missing_optional_stores(self) -> None:
        # 1. hub=None -> available=False cleanly
        none_res = prioritize_unclassified_markets(None, now=NOW)
        self.assertFalse(none_res["available"])
        self.assertFalse(none_res["arbitrage_eligible"])
        self.assertEqual(none_res["candidates"], [])

        # 2. Missing/corrupt review_queue and registry_path -> zero error, zero files created
        with tempfile.TemporaryDirectory() as tmp:
            missing_rq = Path(tmp) / "does_not_exist_rq.sqlite3"
            missing_ms = Path(tmp) / "does_not_exist_ms.sqlite3"
            corrupt_rq = Path(tmp) / "corrupt.sqlite3"
            corrupt_rq.write_text("not a sqlite database", encoding="utf-8")

            # Empty OddsStore
            store = OddsStore(clock=lambda: NOW)
            empty_res = prioritize_unclassified_markets(
                store, review_queue=missing_rq, registry_path=missing_ms, now=NOW,
            )
            self.assertTrue(empty_res["available"])
            self.assertEqual(empty_res["candidates"], [])
            self.assertFalse(missing_rq.exists())
            self.assertFalse(missing_ms.exists())

            # Partial fixture (missing sport/home/away/start/type_id/name/selections) + LIVE fixture excluded by default
            partial_fx = _fixture(
                "p1",
                sport=None,
                sport_raw="Futsal",
                home=None,
                away=None,
                start=None,
                complete=False,
                confirmed_at=0.0,
                max_age=0.0,
                markets=(_raw_market("mp1", "", type_id=None, confirmed_at=None, max_age=None, selections=()),),
            )
            live_fx = _fixture(
                "l1",
                live=True,
                markets=(_raw_market("ml1", "Počet rohov"),),
            )
            res_prematch = prioritize_unclassified_markets(
                {"FortunaSK": [partial_fx, live_fx]},
                review_queue=corrupt_rq,
                now=NOW,
                limit=10,
            )
            self.assertTrue(res_prematch["available"])
            self.assertEqual(len(res_prematch["candidates"]), 1)
            self.assertEqual(res_prematch["candidates"][0]["market_family_key"], "unmapped_futsal:raw_type_unknown")
            self.assertEqual(res_prematch["candidates"][0]["settlement_evidence"]["review_queue_items"], 0)
            self.assertIsNone(res_prematch["candidates"][0]["freshness"]["fresh_ratio"])

            # Include LIVE explicitly -> both appear
            res_with_live = prioritize_unclassified_markets(
                {"FortunaSK": [partial_fx, live_fx]},
                now=NOW,
                include_live=True,
            )
            self.assertEqual(len(res_with_live["candidates"]), 2)

            # limit=0 returns empty candidates while summary keeps total_candidates
            res_zero = prioritize_unclassified_markets(
                {"FortunaSK": [partial_fx]},
                now=NOW,
                limit=0,
            )
            self.assertEqual(res_zero["summary"]["total_candidates"], 1)
            self.assertEqual(res_zero["summary"]["returned_candidates"], 0)
            self.assertEqual(res_zero["candidates"], [])

    def test_score_monotonicity_and_exact_breakdown_sum(self) -> None:
        s_single, b_single = compute_priority_score(
            overlap_events=0,
            bookmaker_count=1,
            fresh_ratio=1.0,
            verified_events=10,
            ambiguous_events=0,
            unmatched_events=0,
            prefill_coverage_ratio=1.0,
        )
        s_low, b_low = compute_priority_score(
            overlap_events=1,
            bookmaker_count=2,
            fresh_ratio=0.0,
            verified_events=0,
            ambiguous_events=1,
            unmatched_events=0,
            prefill_coverage_ratio=0.0,
        )
        s_high, b_high = compute_priority_score(
            overlap_events=15,
            bookmaker_count=5,
            fresh_ratio=0.95,
            verified_events=15,
            ambiguous_events=0,
            unmatched_events=0,
            prefill_coverage_ratio=1.0,
        )
        self.assertEqual(s_single, round(sum(b_single.values()), 2))
        self.assertEqual(s_low, round(sum(b_low.values()), 2))
        self.assertEqual(s_high, round(sum(b_high.values()), 2))
        # Any overlapping >=2-bookmaker family strictly outranks a 0-overlap single-book family
        self.assertGreater(s_low, s_single)
        self.assertGreater(s_high, s_low)
        self.assertTrue(0.0 <= s_single <= 100.0)
        self.assertTrue(0.0 <= s_low <= 100.0)
        self.assertTrue(0.0 <= s_high <= 100.0)

    def test_exact_tie_break_is_lexicographic_on_market_family_key(self) -> None:
        f1 = _fixture(
            "f1",
            markets=(
                _raw_market("m1", "Počet faulov", type_id="t1", confirmed_at=NOW - 5.0),
                _raw_market("m2", "Počet ofsajdov", type_id="t2", confirmed_at=NOW - 5.0),
            ),
        )
        t1 = _fixture(
            "t1",
            markets=(
                _raw_market("m3", "Počet faulov", type_id="t3", confirmed_at=NOW - 5.0),
                _raw_market("m4", "Počet ofsajdov", type_id="t4", confirmed_at=NOW - 5.0),
            ),
        )
        res = prioritize_unclassified_markets(
            {"FortunaSK": [f1], "Tipos": [t1]},
            verified_cohorts=[("FortunaSK:f1", "Tipos:t1")],
            now=NOW,
        )
        self.assertEqual(len(res["candidates"]), 2)
        self.assertEqual(res["candidates"][0]["priority_score"], res["candidates"][1]["priority_score"])
        self.assertEqual(
            [c["market_family_key"] for c in res["candidates"]],
            ["soccer:fouls", "soccer:offsides"],
        )

    def test_arb_optional_context_never_invokes_arb_state_or_mutates(self) -> None:
        class _DummyOverlap:
            def latest(self, *, now=None):
                return {
                    "schema": "surebet-overlap/1",
                    "books": {
                        "FortunaSK": {"f1": {"identity_provenance": "verified_registry", "bookmaker_count": 2}},
                        "Tipos": {"t1": {"identity_provenance": "verified_registry", "bookmaker_count": 2}},
                    },
                }

        class _DummyArb:
            def __init__(self, rq):
                self.review_queue = rq
                self.overlap_producer = _DummyOverlap()
                self.registry_path = None
                self.state_called = False

            def state(self):
                self.state_called = True
                raise AssertionError("prioritizer must never call arb.state() or trigger /api/arb side effects")

        f1 = _fixture("f1", refs={"sportradar": "sr-777"}, markets=(_raw_market("m1", "Počet rohov", type_id="c1"),))
        t1 = _fixture("t1", refs={"sportradar": "sr-777"}, markets=(_raw_market("m2", "Počet rohov", type_id="c2"),))
        rq_list = [{
            "proposal_id": "rq_1",
            "category": "market_classification",
            "bookmaker": "FortunaSK",
            "sport": "soccer",
            "native_identifiers": {"type_id": "c1"},
            "raw_labels": {"name": "Počet rohov"},
        }]
        dummy_arb = _DummyArb(rq_list)
        res = prioritize_unclassified_markets({"FortunaSK": [f1], "Tipos": [t1]}, arb=dummy_arb, now=NOW)
        self.assertFalse(dummy_arb.state_called)
        cand = res["candidates"][0]
        self.assertEqual(cand["overlap_events"], 1)
        self.assertEqual(cand["event_identity"]["verified_events"], 0)
        self.assertEqual(cand["event_identity"]["ambiguous_overlap_events"], 1)
        self.assertEqual(cand["settlement_evidence"]["review_queue_items"], 1)

    def test_denied_override_blocks_shared_ref_heuristic_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ms_path = Path(tmp) / "ms.sqlite3"
            store = match_store.MatchStore(path=str(ms_path))
            store.add_override("pair", "FortunaSK:df1|Tipos:dt1", "different", author="qa", reason="distinct")
            store.close()

            # Different names/starts but shared sportradar ref — denied override must still block merge!
            f1 = _fixture("df1", home="Alpha A", away="Beta B", start=FUTURE_START,
                          refs={"sportradar": "sr-denied"}, markets=(_raw_market("m1", "Počet faulov"),))
            t1 = _fixture("dt1", home="Gamma C", away="Delta D", start=FUTURE_START + 60,
                          refs={"sportradar": "sr-denied"}, markets=(_raw_market("m2", "Počet faulov"),))
            res = prioritize_unclassified_markets({"FortunaSK": [f1], "Tipos": [t1]}, registry_path=ms_path, now=NOW)
            cand = res["candidates"][0]
            self.assertEqual(cand["overlap_events"], 0)
            self.assertEqual(cand["event_identity"]["unmatched_events"], 2)

    def test_readonly_0444_sqlite_snapshots_in_0555_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ro_dir = Path(tmp) / "ro_snap"
            ro_dir.mkdir()
            rq_path = ro_dir / "review_queue.sqlite3"
            rq = ReviewQueue(rq_path)
            rq.submit(
                category="market_classification",
                entity_type="market_type",
                bookmaker="FortunaSK",
                source="prematch",
                sport="soccer",
                native_identifiers={"type_id": "corn-ro"},
                raw_labels={"name": "Počet rohov"},
                reason="unverified",
                now=NOW,
            )
            ms_path = ro_dir / "match_store.sqlite3"
            ms = match_store.MatchStore(path=str(ms_path))
            for kind, book, native, canonical in (
                ("participant", "FortunaSK", "slovan bratislava", "team:slovan"),
                ("participant", "FortunaSK", "spartak trnava", "team:trnava"),
                ("participant", "Tipos", "slovan bratislava", "team:slovan"),
                ("participant", "Tipos", "spartak trnava", "team:trnava"),
                ("competition", "FortunaSK", "c1", "comp:sk"),
                ("competition", "Tipos", "c2", "comp:sk"),
            ):
                ms.record_verified_binding(
                    kind, book, "snapshot", "soccer", native, canonical,
                    provenance="test", author="qa", confidence=1.0,
                )
            ms.close()

            # Lock down permissions to 0444 files inside a 0555 directory
            for p in ro_dir.iterdir():
                os.chmod(p, 0o444)
            os.chmod(ro_dir, 0o555)
            try:
                f1 = _fixture("f1", competition_id="c1", markets=(_raw_market("m1", "Počet rohov", type_id="corn-ro"),))
                t1 = _fixture("t1", competition_id="c2", markets=(_raw_market("m2", "Počet rohov", type_id="501"),))
                res = prioritize_unclassified_markets(
                    {"FortunaSK": [f1], "Tipos": [t1]},
                    review_queue=rq_path,
                    registry_path=ms_path,
                    now=NOW,
                )
                cand = res["candidates"][0]
                self.assertEqual(cand["overlap_events"], 1)
                self.assertEqual(cand["event_identity"]["verified_events"], 1)
                self.assertEqual(cand["settlement_evidence"]["review_queue_items"], 1)
                self.assertFalse(any(p.name.endswith(("-wal", "-shm")) for p in ro_dir.iterdir()))
            finally:
                os.chmod(ro_dir, 0o700)
                for p in ro_dir.iterdir():
                    os.chmod(p, 0o600)


if __name__ == "__main__":
    unittest.main()
