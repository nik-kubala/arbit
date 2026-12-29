"""PREMATCH: zmena hry medzi výpočtom a publikovaním pri rovnakých ID a cenách."""
from __future__ import annotations

import json
import time
import unittest
from contextlib import chdir
from dataclasses import replace
from datetime import datetime, timedelta
from tempfile import TemporaryDirectory
from unittest.mock import patch

from . import config, identity, main, match_profiles, match_store, matcher, publication, telegram_calc
from .bookmakers.fortuna import INFO as FORTUNA
from .bookmakers.nike import INFO as NIKE
from .bookmakers.tipos import INFO as TIPOS
from .ingestion import bridge, runtime
from .ingestion.adapter import BatchBuilder, Item
from .ingestion.contract import NOT_APPLICABLE, WINNER, Fixture, Health, Market, Selection, Semantics, from_json, to_json
from .ingestion.overlap import OverlapConsumer
from .ingestion.store import OddsStore
from .ingestion.tests import FakeAdapter, NativeFakeAdapter
from .inspector.arb import ArbSearch
from .inspector.hub import Endpoint, Hub
from .inspector.overlap_export import OverlapProducer

NOW = 1_924_992_000.0


def _fixture(info, game, *, dt=0, at=NOW, price=2.08):
    founder = info == FORTUNA
    names = ("Coral Falcons", "Silver Pines")
    market = Market("winner", "Zápas", (
        Selection("1", names[0], price if founder else 1.86, role="home", extra={"confirmed_at": at}),
        Selection("2", names[1], 1.86 if founder else price, role="away", extra={"confirmed_at": at})),
        semantics=Semantics(WINNER, 2, scope=NOT_APPLICABLE), confirmed_at=at, observed_at=at)
    return Fixture("f" if founder else "n", " - ".join(names), "native-esport", at, 300, (market,),
                   sport="esports", competition="Series", home=names[0], away=names[1],
                   start=NOW + 3600 + dt, observed_at=at, extra={"esport_game": game},
                   refs={"sportradar" if founder else "nike-betradar": "853331"})


class ProofTests(unittest.TestCase):
    def test_title_bound_to_each_member(self):
        evidence = match_store.EvidenceSnapshot(NOW, True, (), frozenset())
        a = bridge.native_event(_fixture(FORTUNA, "cs"), FORTUNA.bookmaker, "prematch")
        b = bridge.native_event(_fixture(NIKE, "cs2"), NIKE.bookmaker, "prematch")
        for dt in (0, 0.001, 60, 120, 900):
            peer = replace(b, start=b.start + timedelta(seconds=dt),
                           native_start=b.native_start + dt, home=b.away,
                           away=b.home + ("s" if dt == 0 else ""))
            group, = matcher.resolve_verified([[a], [peer]], evidence=evidence, anchor_bridge=True).confirmed
            proof = group.identity_proof
            self.assertTrue(proof.anchor_bridge)
            self.assertEqual(group.orient[peer.id], "swapped")
            for member, other in ((a, peer), (peer, a)):
                for game, league, valid in (("cs:go", "Series", True), (None, "ESL CS2", True),
                                            ("lol", "Series", False), (None, "LCK", False),
                                            (None, "BLAST SLAM", False), ("other", "CS2", False)):
                    with self.subTest(dt=dt, book=member.id, game=game, league=league):
                        changed = replace(member, esport_game=game, league=league)
                        # Delta po výpočte: dôkaz ostal pôvodný. Po obnove kurzov sa naopak
                        # vymení natívny člen dôkazu, kópia zakladateľa ostáva pôvodná.
                        refreshed = replace(group, identity_proof=replace(
                            proof, native={**proof.native, member.id: changed}))
                        self.assertEqual((matcher.cohort_compatible(group, evidence, [changed, other]),
                                          matcher.verify_event_group(refreshed, evidence)), (valid, valid))

    def test_title_drift_on_both_members_requires_a_new_proof(self):
        evidence = match_store.EvidenceSnapshot(NOW, True, (), frozenset())
        for dt in (0, 60):
            a = bridge.native_event(_fixture(FORTUNA, "cs"), FORTUNA.bookmaker, "prematch")
            b = bridge.native_event(_fixture(NIKE, "cs", dt=dt), NIKE.bookmaker, "prematch")
            group, = matcher.resolve_verified([[a], [b]], evidence=evidence, anchor_bridge=True).confirmed
            changed = [replace(ev, esport_game="lol") for ev in (a, b)]
            self.assertFalse(matcher.cohort_compatible(group, evidence, changed))
            fresh, = matcher.resolve_verified([[ev] for ev in changed], evidence=evidence, anchor_bridge=True).confirmed
            self.assertTrue(matcher.verify_event_group(fresh, evidence))
            self.assertTrue(matcher.cohort_compatible(fresh, evidence, changed))

    def test_unknown_founder_cannot_hide_conflicting_peers(self):
        evidence = match_store.EvidenceSnapshot(NOW, True, (), frozenset())
        a = bridge.native_event(_fixture(FORTUNA, "cs"), FORTUNA.bookmaker, "prematch")
        b = bridge.native_event(_fixture(NIKE, "cs2", dt=60), NIKE.bookmaker, "prematch")
        c = replace(a, id="Tipos:t", identity_source=("Tipos", "prematch"), esport_game="lol")
        group, = matcher.resolve_verified([[a], [b]], evidence=evidence, anchor_bridge=True).confirmed
        self.assertFalse(matcher.cohort_compatible(group, evidence, [a, b, c]))
        unknown = replace(a, esport_game=None)
        third = replace(c, start=c.start + timedelta(seconds=120), native_start=c.native_start + 120)
        result = matcher.resolve_verified([[unknown], [b], [third]], evidence=evidence, anchor_bridge=True)
        self.assertFalse(any(g.identity_proof for g in result.confirmed))
        self.assertTrue(result.decisions)


class _Sink:
    count = 0

    def send(self, text):
        self.count += 1
        return True


class _ProfileCase(unittest.TestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(TemporaryDirectory())))
        self.now = NOW
        self.enterContext(patch.object(time, "time", lambda: self.now))
        self.enterContext(patch.multiple(config, MATCH_STORE_FILE="registry.sqlite3",
                                         MATCH_PROFILES_FILE="profiles.json", BOOKMAKERS=["fortuna", "nike"]))
        match_store.MatchStore(config.MATCH_STORE_FILE).close()
        self.profiles = match_profiles.ProfileStore(config.MATCH_PROFILES_FILE, time.time)
        self.profiles.ensure()
        self.profiles.set_shadow("Wave 1", match_profiles.preset_profile("wave1")["params"])
        self.profiles.promote("Offline")

    def _import_external(self, native, *, until=None):
        rows = [dict(kind="external", bookmaker=info.bookmaker, source="prematch", sport="esports",
                     native=key, canonical="event:unit", valid_until=expiry,
                     lineage=dict(authority="offline", source_record="doc:unit", origins=["one", "two"],
                                  subject=key, attested_by="test"))
                for info, key, expiry in ((FORTUNA, "sportradar:853331", None), (TIPOS, native, until))]
        match_store.import_verified_bindings(config.MATCH_STORE_FILE, rows, author="test", provenance="offline")
        return match_store.evidence_snapshot()


class ExternalVetoTests(_ProfileCase):
    def setUp(self):
        super().setUp()
        self.store = OddsStore(time.time, identity_index=True)
        self.enterContext(patch.object(runtime, "STORE", self.store))
        self.enterContext(patch.object(main, "_MATCH_MEMO", []))
        self.third = replace(_fixture(TIPOS, "cs", dt=7200), id="third", markets=(),
                             home="Purple Springs", away="Orange Stars", refs={"sr:v1": "99"})

    def _push(self, info, *fixtures, source="prematch"):
        batch = BatchBuilder(info.bookmaker, source, time.time).build(
            [Item.of(fx) for fx in fixtures], Health(True, "ok"))
        decoded = from_json(json.loads(json.dumps(to_json(batch), allow_nan=False)))
        self.assertEqual(self.store.apply(decoded).status, "applied")
        return [(info.bookmaker, source, fx) for fx in decoded.fixtures]

    def _pair(self, evidence):
        self.rows = []
        sources = []
        for info in (FORTUNA, NIKE):
            self.rows.extend(self._push(info, _fixture(info, "cs")))
            sources.append(bridge.export(self.store, info.bookmaker, False, self.now)[0])
        group, = main._resolve(sources, False, {}, evidence).confirmed
        bet, = main.find_surebets([group], now=self.now)
        self.assertTrue(main._publication_guard(300)(bet))
        return bet

    def test_scanner_checks_every_split_and_conflicting_headers(self):
        evidence = self._import_external("sr:v1:match:99")
        bet = self._pair(evidence)
        extra = (("esports", "sr:v1", "match:99"),)
        for changes in (dict(refs={"sr": "v1:match:99"}), dict(refs={"sr:v1": "match:99"}),
                        dict(refs={"sr:v1:match": "99"}), dict(refs={"sr:v1": "match:99"}, start=None),
                        dict(refs={"sr:v1": "match:99"}, identity_conflict=True),
                        dict(refs={}, identity_extra_refs=extra),
                        dict(refs={}, identity_extra_refs=extra, sport="tennis", start=None)):
            with self.subTest(changes=changes):
                rows = self.rows + self._push(TIPOS, replace(self.third, **changes))
                self.assertEqual(bridge.export(self.store, TIPOS.bookmaker, False, self.now)[0], [])
                self.assertFalse(matcher.current_cohort(bet.event, evidence, self.now, lambda *a, **k: rows))
                self.assertFalse(main._publication_guard(300)(bet))
                self.assertFalse(bet.identity_verified)

    def test_index_is_bounded_and_collisions_are_not_authority(self):
        ns = "sr:" + "v1:" * 40 + "match"
        evidence = self._import_external(ns + ":99")
        bet = self._pair(evidence)
        # Rovnaký koniec ID ani rovnaký zápis v druhom prúde nepreukazujú zhodu.
        exact = replace(self.third, refs={ns: "99"})
        self._push(TIPOS, exact, source="parallel")
        noise = [replace(self.third, id=str(i), refs={"other:" + ns[3:]: "99"}) for i in range(128)]
        raw_collision = replace(self.third, id="raw", refs={"other": ns[3:] + ":99"})
        self._push(TIPOS, *noise, raw_collision, replace(self.third, refs={ns: "100"}))
        self.assertTrue(main._publication_guard(300)(bet))
        self.assertFalse(identity.trusted_refs((TIPOS.bookmaker, "parallel"), "esports", ns, "99", evidence))
        self._push(TIPOS, *noise, exact)
        calls = []

        def lookup(sport, live, start, refs, now, **kwargs):
            hits = self.store.identity_candidates(sport, live, start, refs, now, **kwargs)
            calls.append((len(refs), len(hits)))
            return hits

        self.assertFalse(matcher.current_cohort(bet.event, evidence, self.now, lookup))
        self.assertEqual(len(calls), 1)
        self.assertLessEqual(calls[0][0], 3)
        self.assertLessEqual(calls[0][1], 4)

    def test_inactive_item_never_supplies_an_anchor(self):
        with self.assertRaises(ValueError):
            self._import_external("fxv1|bad:99")
        self.assertFalse(match_store.evidence_snapshot().records)
        evidence = self._import_external("sr:v1:99", until=NOW + 5)
        bet = self._pair(evidence)
        self._push(TIPOS, self.third)
        self.assertFalse(main._publication_guard(300)(bet))
        self.now += 5
        self.assertTrue(main._publication_guard(300)(bet))
        self.now = NOW
        self.assertFalse(main._publication_guard(300)(bet))
        self.assertTrue(match_store.revoke_verified_binding(
            config.MATCH_STORE_FILE, "external", TIPOS.bookmaker, "prematch", "esports", "sr:v1:99", author="test"))
        self.assertTrue(main._publication_guard(300)(bet))
        snap = match_store.evidence_snapshot()
        for ns, value in (("sr", "v1:99"), ("sr:v1", "99"), ("sr:v1:99", "other")):
            self.assertFalse(identity.trusted_refs((TIPOS.bookmaker, "prematch"), "esports", ns, value, snap))


class PublicationTests(_ProfileCase):
    def _scan(self, game, *, refresh=None, receipts=True):
        """`refresh` je hra v detaile C4; odlišná `game` príde po overení ako nezávislá delta."""
        proven = receipts and refresh != "lol"
        class Date(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.fromtimestamp(time.time(), tz)

        odds = OddsStore(time.time, identity_index=True)
        left, right = NativeFakeAdapter(FORTUNA, time.time), FakeAdapter(NIKE.bookmaker, time.time)
        left.receipts = receipts
        left.put(_fixture(FORTUNA, "cs", at=NOW - 16 if refresh else NOW))
        right.put(_fixture(NIKE, "cs2", dt=60))
        runners = {FORTUNA.key: runtime.Runner(left, odds), NIKE.key: runtime.Runner(right, odds)}
        for runner in runners.values():
            self.addCleanup(runner.stop)
        self.enterContext(patch.multiple(runtime, STORE=odds, _RUNNERS=runners))
        self.enterContext(patch.multiple(main, datetime=Date, TRACKER=main.TipTracker(), _PROV_EVENTS={},
                                         _INGEST_VERIFY_COOLDOWN={}, _ANOMALY_RECHECK={}))
        self.enterContext(patch.multiple(config, MATCH_INCREMENTAL=False, ARB_INCREMENTAL=False, SILENT_BOOKS=[]))
        self.enterContext(patch.object(publication, "_SCANNER_POLICY",
                                       [publication.PrematchFreshnessPolicy(mode="unified_300s")]))
        original = main._verify_ingest
        candidates = []

        def verify(bets, recompute, proofs, outcomes):
            self.assertEqual(len(bets), 1)
            self.assertTrue(bets[0].event.identity_proof.anchor_bridge)
            if refresh:
                left.fresh["f"] = _fixture(FORTUNA, refresh)
            result = original(bets, recompute, proofs, outcomes)
            if refresh:
                self.assertEqual(left.refreshes, 1)
                self.assertEqual([o["status"] for o in outcomes.values()], ["refreshed" if proven else "error"])
                self.assertEqual(list(proofs.values()), [(NOW, 2.08)] if proven else [None])
            else:
                self.assertFalse(outcomes)
            if refresh != game:
                self.now += 1
                left.put(_fixture(FORTUNA, game, at=self.now))
                runners[FORTUNA.key].pump()
            candidates.extend(result)
            return result

        sink, sent = _Sink(), {}
        providers = [runtime.IngestProvider(r, False, clock=time.time) for r in runners.values()]
        with patch.object(main, "_verify_ingest", verify):
            count = main.scan_once(providers, sink, sent)
        self.assertEqual(sum(r.errors for r in runners.values()), 0)
        self.assertEqual(bridge.one(odds, FORTUNA.bookmaker, "f", False, self.now).esport_game,
                         "lol" if game == "lol" else "cs")
        published = json.loads(main.STATE_FILE.read_text())["surebets"]
        if not proven:
            # Detail s inou hrou alebo bez dokladu nepotvrdí pôvodného kandidáta, preto zanikne už pri overení.
            self.assertEqual((count, len(sent), len(published), sink.count, candidates), (0, 0, 0, 0, []))
            return None, runners
        self.assertEqual(len(candidates), 1)
        self.assertEqual((count, len(sent), len(published), sink.count, candidates[0].identity_verified),
                         (0, 0, 0, 0, False) if game == "lol" else (1, 1, 1, 1, True))
        return candidates[0], runners

    def test_delta_after_verification(self):
        self._scan("lol")

    def test_refreshed_founder(self):
        self._scan("lol", refresh="lol")

    def test_conflict_after_refreshed_founder(self):
        self._scan("lol", refresh="cs")

    def test_refreshed_founder_same_game(self):
        self._scan("csgo", refresh="csgo")

    def test_refreshed_founder_without_receipt(self):
        self._scan("csgo", refresh="csgo", receipts=False)

    def test_alias_then_conflict_invalidates_saved_tip(self):
        sb, runners = self._scan("cs:go")
        tip = {"parts": telegram_calc.make_parts(sb)}
        self.assertTrue(telegram_calc._current_tip(tip))
        self.now += 1
        runner = runners[NIKE.key]
        runner.adapter.put(_fixture(NIKE, "lol", dt=60, at=self.now))
        runner.pump()
        self.assertFalse(telegram_calc._current_tip(tip))


class OverlapTests(_ProfileCase):
    def setUp(self):
        super().setUp()
        self.builders = {info.key: BatchBuilder(info.bookmaker, "prematch", time.time)
                         for info in (FORTUNA, NIKE, TIPOS)}
        listed = {(b.bookmaker, b.source) for b in self.builders.values()}
        self.hub = Hub([Endpoint("offline", "fixture", listed=listed)], {}, clock=time.time)
        self.addCleanup(self.hub.close)
        self.producer = OverlapProducer(clock=time.time)
        self.search = ArbSearch(self.hub, clock=time.time, profiles=self.profiles, overlap_producer=self.producer)
        self.addCleanup(self.search.revalidator.close)
        self.addCleanup(self.search.stop)
        self.lane = self.search.lanes["A"]

    def _push(self, info, fx):
        items = [Item.of(fx)] if fx else []
        batch = self.builders[info.key].build(items, Health(True, "ok"))
        self.assertEqual(self.hub.push(info.bookmaker, "prematch", to_json(batch), arrived=self.now).status, "applied")

    def _prepare(self, dt=60, profitable=True):
        self._push(FORTUNA, _fixture(FORTUNA, "cs", price=2.08 if profitable else 1.86))
        self._push(NIKE, _fixture(NIKE, "cs2", dt=dt))
        self.inp = self.search._input()
        self.comp = self.lane.compute(self.inp)
        self.assertEqual(len(self.comp.found), int(profitable))
        self.assertEqual(len(self.comp.resolved[False].confirmed), 1)
        self.now += 1

    def _apply(self):
        check = self.search._check(self.inp)
        with self.hub.snapshot(reuse=check.snapshot):
            self.lane.apply(self.comp, self.inp, check)
        return self.producer.latest()

    def _assert_revoked(self, snapshot):
        for row in self.lane.view(True):
            self.assertNotEqual(row["state"], "active")
            self.assertFalse(row["identity_verified"] or row["publication_verified"] or row["actionable"])
        self.assertFalse(self.lane._pending_triggers)
        self.assertEqual(snapshot["stats"]["verified_entries"], 0)
        self.assertFalse(any(row["active_arb_candidate"] for book in snapshot["books"].values()
                             for row in book.values()))

    def test_founder_conflict_revokes_old_generation(self):
        self._prepare()
        self._push(FORTUNA, _fixture(FORTUNA, "Counter-Strike", at=self.now))
        initial = self._apply()
        self.assertEqual(initial["stats"]["verified_entries"], 2)
        self.assertTrue(initial["books"][FORTUNA.bookmaker]["f"]["active_arb_candidate"])
        active, = [r for r in self.lane.view(True) if r["state"] == "active"]
        self.assertTrue(active["identity_verified"])
        self.assertFalse(active["publication_verified"] or active["actionable"])
        self.inp = self.search._input()
        self.comp = self.lane.compute(self.inp)
        self.now += 1
        self._push(FORTUNA, _fixture(FORTUNA, "lol", at=self.now))
        current = self._apply()
        self._assert_revoked(current)
        self.assertGreater(current["version"], initial["version"])
        self.assertCountEqual(current["revoked_ids"], ["FortunaSK:f", "NikeSK:n"])

    def test_nonfounder_conflict(self):
        self._prepare()
        self._push(NIKE, _fixture(NIKE, "lol", dt=60, at=self.now))
        self._assert_revoked(self._apply())

    def test_external_item_without_market_revokes_lane_and_overlap(self):
        self._import_external("sr:v1:99")
        self._prepare(dt=0)
        initial = self._apply()
        self.assertEqual(initial["stats"]["verified_entries"], 2)
        self.assertTrue(initial["books"][FORTUNA.bookmaker]["f"]["active_arb_candidate"])
        self.inp = self.search._input()
        self.comp = self.lane.compute(self.inp)
        self._push(TIPOS, replace(_fixture(TIPOS, "cs", dt=7200), markets=(), refs={"sr:v1": "99"}))
        current = self._apply()
        self._assert_revoked(current)
        self.assertCountEqual(current["revoked_ids"], ["FortunaSK:f", "NikeSK:n"])

    def test_no_arb_equal_start(self):
        self._prepare(dt=0, profitable=False)
        self.assertEqual(self._apply()["stats"]["verified_entries"], 2)
        self._push(NIKE, _fixture(NIKE, "lol", at=self.now))
        self._assert_revoked(self._apply())

    def test_deleted_member(self):
        self._prepare()
        self._push(NIKE, None)
        self._assert_revoked(self._apply())

    def test_missing_registry(self):
        self._prepare(profitable=False)
        with patch.object(config, "MATCH_STORE_FILE", "absent.sqlite3"):
            self._assert_revoked(self._apply())

    def test_ambiguous_league_after_title_loss(self):
        self._prepare()
        fx = replace(_fixture(NIKE, "esports", dt=60, at=self.now), competition="BLAST SLAM", extra={})
        self._push(NIKE, fx)
        self._assert_revoked(self._apply())

    def test_lookup_error_drops_previous_priorities(self):
        self._prepare(profitable=False)
        initial = self._apply()
        self.assertEqual(initial["stats"]["verified_entries"], 2)
        with patch.object(self.hub, "identity_candidates", side_effect=ValueError("offline")):
            current = self._apply()
        self._assert_revoked(current)
        self.assertGreater(current["version"], initial["version"])

    def test_lookup_error_with_active_tip(self):
        self._prepare()
        initial = self._apply()
        self.assertTrue(initial["books"][FORTUNA.bookmaker]["f"]["active_arb_candidate"])
        self.inp = self.search._input()
        self.comp = self.lane.compute(self.inp)
        lookup = self.hub.identity_candidates

        def partial(*args, **kwargs):
            yield from lookup(*args, **kwargs)
            raise ValueError("offline")

        with patch.object(self.hub, "identity_candidates", partial):
            current = self._apply()
        self._assert_revoked(current)
        self.assertGreater(current["version"], initial["version"])
        self.assertCountEqual(current["revoked_ids"], ["FortunaSK:f", "NikeSK:n"])

    def test_changed_price_keeps_identity_only(self):
        self._prepare()
        self._push(FORTUNA, _fixture(FORTUNA, "cs", price=1.86, at=self.now))
        snap = self._apply()
        self.assertEqual(snap["stats"]["verified_entries"], 2)
        for book in snap["books"].values():
            for entry in book.values():
                self.assertFalse(entry["active_arb_candidate"])
                self.assertIsNone(entry["best_profit_pct"])

    def test_diagnostic_tip_cannot_boost_verified_pair(self):
        # Fortuna a Niké majú spoločnú kotvu, ale zisk vznikne až s neovereným Tiposom.
        self._push(FORTUNA, _fixture(FORTUNA, "cs"))
        self._push(NIKE, _fixture(NIKE, "cs2", price=1.86))
        self._push(TIPOS, replace(_fixture(TIPOS, "cs", dt=30), id="t", refs={}))
        self.inp = self.search._input()
        self.comp = self.lane.compute(self.inp)
        snap = self._apply()
        row, = [r for r in self.lane.view(True) if r["state"] == "active"]
        self.assertTrue(row["identity_provisional"])
        self.assertFalse(row["identity_verified"] or row["publication_verified"] or row["actionable"])
        self.assertCountEqual([leg["bookmaker"] for leg in row["legs"]], [FORTUNA.bookmaker, TIPOS.bookmaker])
        self.assertEqual((snap["stats"]["verified_entries"], snap["stats"]["diagnostic_entries"]), (2, 1))
        consumer = OverlapConsumer(clock=time.time)
        self.assertTrue(consumer.apply(snap))
        for info, fid in ((FORTUNA, "f"), (NIKE, "n"), (TIPOS, "t")):
            entry = consumer.entry(info.bookmaker, fid)
            self.assertFalse(entry.active_arb_candidate)
            self.assertIsNone(entry.best_profit_pct)
            if info == TIPOS:
                self.assertEqual(entry.priority_multiplier(), 1.0)
            else:
                self.assertLess(entry.priority_multiplier(), 1.0)


if __name__ == "__main__":
    unittest.main()
