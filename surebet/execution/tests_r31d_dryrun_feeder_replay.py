"""R31d regression & end-to-end replay tests:

1. `matcher.cohort_compatible` (non-`fx`, non-`anchor_bridge`) parity with `resolve_verified(..., spelling=True)`:
   - Exact reproductions of Pietraszko, Verona, and Panczyk spelling-variant peer cohorts.
   - `spelling=False` remains fail-closed (shadow profile parity).
   - Adversarial fail-closed cases: unrelated names, duplicate bookmaker, duplicate event ID,
     denied pair involving outsider, kickoff mismatch, squad-class mismatch, `sig is None`
     incomplete alternate anchor (`outside` collision), and mirror extra-anchor conflict.

2. Full end-to-end replay through real `Hub` (real `OddsStore` + `Batch` + `SNAPSHOT`)
   -> `ArbSearch.run_once()` (`Lane.compute` -> `Lane.apply` -> `Lane.view` -> `_notify_pilot_dispatcher`)
   -> `PilotArbDispatcher.process_batch()` -> `PilotEngine.execute_opportunity()`
   -> `PilotGate.evaluate()` -> isolated `phaseb-exec-broker` (mocked browser manager)
   -> `pilot_attempts` SQLite table:
   - Pietraszko (`tabletennis`, 2-leg `h2h`, `FortunaSK x NikeSK`, confirmed + spelling peers)
   - Panczyk (`tabletennis`, 2-leg `h2h`, `NikeSK x FortunaSK`, both confirmed+peers & pure diagnostic)
   - Verona (`volleyball`, `pts_totals_180.5`): MonacoBetSK stays visible under STOP; NikeSK positive control
   - BK Lokomotiva Plzen (`basketball`, 3-leg `h2h_regtime`, `way=3`) rejected in BOTH DRY-RUN and LIVE.
"""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

from surebet import match_profiles, matcher
from surebet.execution.journal import ExecutionJournal
from surebet.execution.pilot_contracts import (
    PilotAttemptStatus,
    PilotSessionStatus,
    SessionHealthResult,
)
from surebet.execution.pilot_engine import PilotEngine, PilotGate
from surebet.execution.pilot_exec_bridge import (
    PilotArbDispatcher,
    UnixSocketBookmakerAdapter,
    UnixSocketExecAuditStore,
    UnixSocketExecClient,
    arb_opp_to_pilot_opportunity,
)
from surebet.execution.pilot_store import PilotStore
from surebet.execution.tests_pilot_r21_3 import (
    EXEC_BROKER,
    _ExecBrokerThread,
    _FakeBrowserManager,
)
from surebet.ingestion import bridge, contract, refresh
from surebet.ingestion.contract import (
    NOT_APPLICABLE,
    OPEN,
    REGULATION,
    SNAPSHOT,
    TOTALS,
    WINNER,
    Batch,
    Fixture,
    Health,
    Market,
    Selection,
    Semantics,
)
from surebet.ingestion.store import APPLIED
from surebet.inspector import arb as arb_mod
from surebet.inspector.hub import Endpoint, Hub
from surebet.match_store import EvidenceSnapshot

SOURCE = "prematch"
NOW = time.time()
START = NOW + 7200.0


def _mk_native(
    book: str,
    fid: str,
    sport: str,
    home: str,
    away: str,
    comp: str,
    ref_ns: str | None,
    sr: str | None,
    *,
    start: float = START,
    extra_refs: tuple = (),
):
    fx = Fixture(
        id=fid,
        name=f"{home} - {away}",
        sport_raw=sport,
        confirmed_at=NOW - 2.0,
        max_age=300.0,
        markets=(),
        sport=sport,
        competition=comp,
        home=home,
        away=away,
        start=start,
        live=False,
        status=OPEN,
        refs={ref_ns: sr} if (ref_ns and sr) else {},
        identity_extra_refs=extra_refs,
    )
    return bridge.native_event(fx, book, SOURCE)


def _mk_fx_with_market(
    book: str,
    fid: str,
    sport: str,
    home: str,
    away: str,
    comp: str,
    ref_ns: str,
    sr: str,
    *,
    mid: str,
    mname: str,
    selections: tuple[Selection, ...],
    semantics: Semantics,
    url: str | None = None,
    start: float = START,
    confirmed_at: float | None = None,
    extra: dict | None = None,
) -> Fixture:
    return Fixture(
        id=fid,
        name=f"{home} - {away}",
        sport_raw=sport,
        confirmed_at=NOW - 2.0 if confirmed_at is None else confirmed_at,
        max_age=300.0,
        markets=(
            Market(
                id=mid,
                name=mname,
                selections=selections,
                status=OPEN,
                confirmed_at=NOW - 2.0 if confirmed_at is None else confirmed_at,
                max_age=300.0,
                semantics=semantics,
            ),
        ),
        sport=sport,
        competition=comp,
        home=home,
        away=away,
        start=start,
        live=False,
        status=OPEN,
        refs={ref_ns: sr},
        url=url,
        extra=extra or {},
    )


def _make_hub(tmpdir: Path, fixtures_by_book: dict[str, list[Fixture]]) -> Hub:
    ep = Endpoint(
        "http://127.0.0.1:0",
        "r31d-test",
        listed={(book, SOURCE) for book in fixtures_by_book},
    )
    hub = Hub(
        [ep],
        {},
        clock=lambda: NOW,
        history_dir=str(tmpdir / "hist"),
    )
    for book, fixtures in fixtures_by_book.items():
        ln = hub.lane(book, create=True)
        with hub._lock:
            hub._owner[(book, SOURCE)] = ep
        res = ln.store.apply(
            Batch(
                book,
                SOURCE,
                "r31d-test",
                0,
                SNAPSHOT,
                NOW - 1.0,
                Health(True, "connected", ttl=600),
                fixtures=tuple(fixtures),
            )
        )
        assert res.status == APPLIED, (book, res)
    return hub


def _make_arb_search(hub: Hub, tmpdir: Path, dispatcher: PilotArbDispatcher) -> arb_mod.ArbSearch:
    profiles = match_profiles.ProfileStore(tmpdir / "profiles.json", lambda: NOW)
    search = arb_mod.ArbSearch(
        hub,
        clock=lambda: NOW,
        interval=60.0,
        profiles=profiles,
        history=None,
        revalidator=arb_mod.ArbRevalidator(hub, clock=lambda: NOW, auto_enabled=True),
    )
    search.running = True
    search.pilot_dispatcher = dispatcher
    return search


def _offline_refresh(hub):
    def respond(book, source, req):
        fx = hub.current_fixture(book, source, req.fixture_id, NOW, market_id=req.market_ids[0])[0]
        markets, matched, offered = refresh.extract_market_confirmations(
            fx, market_ids=req.market_ids, selection_ids=req.selection_ids)
        return refresh.RefreshResult(req.request_id, req.candidate_id, book, req.fixture_id,
                                     refresh.STATUS_REFRESHED, markets=markets,
                                     matched_requested_markets=matched, matched_requested_selections=offered)
    return respond


def _drain_dispatcher(dispatcher: PilotArbDispatcher, timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with dispatcher._lock:
            if not dispatcher._has_work and not dispatcher._busy:
                return
        time.sleep(0.02)
    raise AssertionError("PilotArbDispatcher did not drain within timeout")


class TestCohortCompatibleSpellingParity(unittest.TestCase):
    def setUp(self) -> None:
        self.snap = EvidenceSnapshot(NOW, True, (), frozenset())

    def test_pietraszko_verona_panczyk_spelling_peers(self) -> None:
        cases = [
            (
                "Pietraszko",
                [
                    _mk_native("FortunaSK", "ufo:mtch:1yp-1nq", "tabletennis", "Pietraszko L.", "Mleczko B.", "TT Elite Series", "sportradar", "999001"),
                    _mk_native("NikeSK", "1021224100", "tabletennis", "Pietraszko L.", "Mleczko B.", "TT Elite Series", "nike-betradar", "999001"),
                    _mk_native("Tipos", "3110745", "tabletennis", "Pietraszko, Lukasz", "Mleczko, Bartlomiej", "Medzinárodný / TT Elite Series", "sportradar", "999001"),
                    _mk_native("Synottip", "4055292", "tabletennis", "Pietraszko, Lukasz", "Mleczko, Bartlomiej", "Medzinárodné / TT Elite Series", "synottip-statistics", "999001"),
                    _mk_native("MonacoBetSK", "513834184", "tabletennis", "Pietraszko, Lukasz", "Mleczko, Bartlomiej", "TT Elita Séria", "sportradar", "999001"),
                    _mk_native("TipsportSK", "8902072", "tabletennis", "Pietraszko Lukasz", "Mleczko Bartlomiej", "TT Elite Series", None, None),
                ],
                {"FortunaSK:ufo:mtch:1yp-1nq", "NikeSK:1021224100"},
            ),
            (
                "Verona",
                [
                    _mk_native("FortunaSK", "ufo:mtch:1yp-0df", "volleyball", "Verona", "Cisterna", "1.Taliansko - muži", "sportradar", "999002"),
                    _mk_native("MonacoBetSK", "513831311", "volleyball", "Verona", "Cisterna", "1. talianska liga", "sportradar", "999002"),
                    _mk_native("NikeSK", "1017022037", "volleyball", "Verona", "Cisterna Latina", "Taliansko muži I. liga", "nike-betradar", "999002"),
                    _mk_native("Tipos", "3091722", "volleyball", "Verona", "Top Volley Cisterna", "Taliansko / SuperLega", "sportradar", "999002"),
                    _mk_native("Synottip", "4034970", "volleyball", "Verona", "Cisterna Volley", "Taliansko / SuperLega", "synottip-statistics", "999002"),
                    _mk_native("Stake", "a9404224", "volleyball", "Volley Verona", "Cisterna Volley", "Italy SuperLega", "stake-betradar", "999002"),
                ],
                {"FortunaSK:ufo:mtch:1yp-0df", "MonacoBetSK:513831311"},
            ),
            (
                "Panczyk",
                [
                    _mk_native("FortunaSK", "ufo:mtch:1yp-1oa", "tabletennis", "Panczyk A.", "Kwiatkowski K.", "TT Elite Series", "sportradar", "999003"),
                    _mk_native("NikeSK", "1021224147", "tabletennis", "Panczyk A.", "Kwiatkowski K.", "TT Elite Series", "nike-betradar", "999003"),
                    _mk_native("Tipos", "3111637", "tabletennis", "Panczyk, Adrian", "Kwiatkowski, Kacper", "Medzinárodný / TT Elite Series", "sportradar", "999003"),
                    _mk_native("Synottip", "4055368", "tabletennis", "Panczyk, Adrian", "Kwiatkowski, Kacper", "Medzinárodné / TT Elite Series", "synottip-statistics", "999003"),
                    _mk_native("MonacoBetSK", "513834303", "tabletennis", "Panczyk, Adrian", "Kwiatkowski, Kacper", "TT Elita Séria", "sportradar", "999003"),
                ],
                {"FortunaSK:ufo:mtch:1yp-1oa", "NikeSK:1021224147"},
            ),
        ]
        for label, evs, expected_pair in cases:
            with self.subTest(case=label):
                res = matcher.resolve_verified([[e] for e in evs], evidence=self.snap, spelling=True)
                target = [g for g in res.confirmed if set(g.members) == expected_pair]
                self.assertEqual(len(target), 1, f"{label}: confirmed={[g.members for g in res.confirmed]}")
                g = target[0]
                self.assertFalse(g.identity_proof.fixture_scoped)
                self.assertFalse(g.identity_proof.anchor_bridge)
                self.assertTrue(matcher.cohort_compatible(g, self.snap, evs, spelling=True))
                self.assertFalse(matcher.cohort_compatible(g, self.snap, evs, spelling=False))

    def _base_verona_pair(self):
        fort = _mk_native("FortunaSK", "ufo:mtch:1yp-0df", "volleyball", "Verona", "Cisterna", "1.Taliansko - muži", "sportradar", "999002")
        mon = _mk_native("MonacoBetSK", "513831311", "volleyball", "Verona", "Cisterna", "1. talianska liga", "sportradar", "999002")
        res = matcher.resolve_verified([[fort], [mon]], evidence=self.snap, spelling=True)
        g = next(x for x in res.confirmed if len(x.members) == 2)
        return fort, mon, g

    def test_adversarial_fail_closed_cases(self) -> None:
        fort, mon, g = self._base_verona_pair()

        # 1. Unrelated team names sharing the same Sportradar anchor
        unrelated = _mk_native("Tipos", "9001", "volleyball", "Arsenal", "Chelsea", "1. talianska liga", "sportradar", "999002")
        self.assertFalse(matcher.cohort_compatible(g, self.snap, [fort, mon, unrelated], spelling=True))

        # 2. Same bookmaker appearing twice on the same anchor (duplicate bookmaker)
        tipos_a = _mk_native("Tipos", "9002", "volleyball", "Verona", "Top Volley Cisterna", "Taliansko / SuperLega", "sportradar", "999002")
        tipos_b = _mk_native("Tipos", "9003", "volleyball", "Verona Volley", "Cisterna Volley", "Taliansko / SuperLega", "sportradar", "999002")
        self.assertFalse(matcher.cohort_compatible(g, self.snap, [fort, mon, tipos_a, tipos_b], spelling=True))

        # 3. Duplicate event ID in candidates on the same anchor
        self.assertFalse(matcher.cohort_compatible(g, self.snap, [fort, mon, tipos_a, tipos_a], spelling=True))

        # 4. Denied pair involving an anchor outsider
        denied_pair = "|".join(sorted([fort.id, tipos_a.id]))
        snap_denied = EvidenceSnapshot(NOW, True, (), frozenset({denied_pair}))
        self.assertFalse(matcher.cohort_compatible(g, snap_denied, [fort, mon, tipos_a], spelling=True))

        # 5. Different kickoff time on spelling-variant peer
        diff_start = _mk_native(
            "Tipos", "9004", "volleyball", "Verona", "Top Volley Cisterna", "Taliansko / SuperLega",
            "sportradar", "999002", start=START + 3600.0,
        )
        self.assertFalse(matcher.cohort_compatible(g, self.snap, [fort, mon, diff_start], spelling=True))

        # 6. Different squad class (women / U21) on spelling-variant peer
        women_peer = _mk_native(
            "Tipos", "9005", "volleyball", "Verona W", "Top Volley Cisterna W", "Taliansko ženy",
            "sportradar", "999002",
        )
        u21_peer = _mk_native(
            "Tipos", "9006", "volleyball", "Verona U21", "Top Volley Cisterna U21", "Taliansko U21",
            "sportradar", "999002",
        )
        self.assertFalse(matcher.cohort_compatible(g, self.snap, [fort, mon, women_peer], spelling=True))
        self.assertFalse(matcher.cohort_compatible(g, self.snap, [fort, mon, u21_peer], spelling=True))

        # 7. Incomplete alternate anchor (`native_event is None` -> `outside` collision via current_cohort)
        from surebet.ingestion.store import OddsStore
        store = OddsStore(lambda: NOW, identity_index=True)
        fort_fx = Fixture(
            id="ufo:mtch:1yp-0df", name="Verona - Cisterna", sport_raw="volleyball",
            confirmed_at=NOW - 2.0, max_age=300.0, markets=(), sport="volleyball",
            competition="1.Taliansko - muži", home="Verona", away="Cisterna", start=START,
            live=False, status=OPEN, refs={"sportradar": "999002"},
        )
        mon_fx = Fixture(
            id="513831311", name="Verona - Cisterna", sport_raw="volleyball",
            confirmed_at=NOW - 2.0, max_age=300.0, markets=(), sport="volleyball",
            competition="1. talianska liga", home="Verona", away="Cisterna", start=START,
            live=False, status=OPEN, refs={"sportradar": "999002"},
        )
        incomplete_fx = Fixture(
            id="9007", name="Verona - Cisterna", sport_raw="volleyball",
            confirmed_at=NOW - 2.0, max_age=300.0, markets=(), sport="volleyball",
            competition="Taliansko / SuperLega", home="Verona", away="Cisterna", start=None,
            live=False, status=OPEN, refs={},
            identity_extra_refs=(("volleyball", "sportradar", "999002"),),
        )
        store.apply(Batch("FortunaSK", SOURCE, "t", 0, SNAPSHOT, NOW - 1.0, Health(True, "connected", ttl=600), fixtures=(fort_fx,)))
        store.apply(Batch("MonacoBetSK", SOURCE, "t", 0, SNAPSHOT, NOW - 1.0, Health(True, "connected", ttl=600), fixtures=(mon_fx,)))
        store.apply(Batch("Tipos", SOURCE, "t", 0, SNAPSHOT, NOW - 1.0, Health(True, "connected", ttl=600), fixtures=(incomplete_fx,)))
        self.assertFalse(matcher.current_cohort(g, self.snap, NOW, store.identity_candidates, spelling=True))

        # 8. Valid mirror carrying an additional trusted external anchor shared with an unrelated outsider
        from surebet.match_store import EvidenceRecord
        ext_recs = (
            EvidenceRecord("external", "FortunaSK", SOURCE, "volleyball", "alt:888888", "event:888888", 1.0, "test", "qa", NOW - 10.0, None, None, True),
            EvidenceRecord("external", "Synottip", SOURCE, "volleyball", "alt:888888", "event:888888", 1.0, "test", "qa", NOW - 10.0, None, None, True),
        )
        snap_ext = EvidenceSnapshot(NOW, True, ext_recs, frozenset())
        fort_ext = _mk_native(
            "FortunaSK", "ufo:mtch:1yp-0df", "volleyball", "Verona", "Cisterna", "1.Taliansko - muži",
            "sportradar", "999002",
        )
        fort_ext = replace(fort_ext, refs={"sportradar": "999002", "alt": "888888"})
        mon_ext = _mk_native(
            "MonacoBetSK", "513831311", "volleyball", "Verona", "Cisterna", "1. talianska liga",
            "sportradar", "999002",
        )
        outsider_ext = _mk_native(
            "Synottip", "9010", "volleyball", "Alpha", "Beta", "Taliansko",
            "alt", "888888",
        )
        self.assertFalse(matcher.cohort_compatible(g, snap_ext, [fort_ext, mon_ext, outsider_ext], spelling=True))

        # 9. Duplicate-source mirror (same ev.id twice inside `mirrors` for the same anchor)
        dup_outsider = _mk_native("Tipos", "9011", "volleyball", "Verona", "Top Volley Cisterna", "Taliansko / SuperLega", "sportradar", "999002")
        self.assertFalse(matcher.cohort_compatible(g, self.snap, [fort, fort, mon, dup_outsider], spelling=True))

    def test_participant_mapped_pair_blocks_unrelated_and_half_mapped_outsiders(self) -> None:
        from surebet.match_store import EvidenceRecord
        recs = (
            EvidenceRecord("participant", "FortunaSK", SOURCE, "volleyball", "verona", "canon_verona", 1.0, "test", "qa", NOW - 10.0, None, None, True),
            EvidenceRecord("participant", "FortunaSK", SOURCE, "volleyball", "cisterna", "canon_cisterna", 1.0, "test", "qa", NOW - 10.0, None, None, True),
            EvidenceRecord("participant", "MonacoBetSK", SOURCE, "volleyball", "verona", "canon_verona", 1.0, "test", "qa", NOW - 10.0, None, None, True),
            EvidenceRecord("participant", "MonacoBetSK", SOURCE, "volleyball", "cisterna", "canon_cisterna", 1.0, "test", "qa", NOW - 10.0, None, None, True),
            EvidenceRecord("participant", "Tipos", SOURCE, "volleyball", "verona", "canon_verona", 1.0, "test", "qa", NOW - 10.0, None, None, True),
        )
        snap_mapped = EvidenceSnapshot(NOW, True, recs, frozenset())
        fort = _mk_native("FortunaSK", "ufo:mtch:1yp-0df", "volleyball", "Verona", "Cisterna", "1.Taliansko - muži", "sportradar", "999002")
        mon = _mk_native("MonacoBetSK", "513831311", "volleyball", "Verona", "Cisterna", "1. talianska liga", "sportradar", "999002")
        res = matcher.resolve_verified([[fort], [mon]], evidence=snap_mapped, spelling=True)
        g = next(x for x in res.confirmed if len(x.members) == 2)

        # Unmapped completely unrelated outsider sharing sportradar:999002 MUST fail closed (P1)
        unrelated = _mk_native("Tipos", "9020", "volleyball", "Arsenal", "Chelsea", "1. talianska liga", "sportradar", "999002")
        self.assertFalse(matcher.cohort_compatible(g, snap_mapped, [fort, mon, unrelated], spelling=True))

        # Half-mapped outsider (Verona mapped + Totally Different Club unmapped) MUST fail closed (P1)
        half_mapped = _mk_native("Tipos", "9021", "volleyball", "Verona", "Totally Different Club", "Taliansko / SuperLega", "sportradar", "999002")
        self.assertFalse(matcher.cohort_compatible(g, snap_mapped, [fort, mon, half_mapped], spelling=True))

        # Legitimate spelling-variant outsider sharing club tokens MUST stay allowed
        legit = _mk_native("Tipos", "9022", "volleyball", "Verona", "Top Volley Cisterna", "Taliansko / SuperLega", "sportradar", "999002")
        self.assertTrue(matcher.cohort_compatible(g, snap_mapped, [fort, mon, legit], spelling=True))
        self.assertFalse(matcher.cohort_compatible(g, snap_mapped, [fort, mon, legit], spelling=False))


class TestR31dEndToEndFeederReplay(unittest.TestCase):
    def _run_replay(
        self,
        fixtures_by_book: dict[str, list[Fixture]],
        *,
        mode: str = "DRY_RUN",
        live_odds: dict[str, str] | None = None,
        conflict: bool = False,
    ):
        """Replay the ordinary revalidator and actual paired projection into the offline broker."""
        snap = EvidenceSnapshot(NOW, True, (), frozenset())
        with tempfile.TemporaryDirectory(prefix="r31d_replay_") as td:
            td_p = Path(td)
            sock_path = Path("/tmp") / f"sb_exec_r31d_{os.getpid()}_{time.monotonic_ns()}.sock"
            audit_dir = td_p / "audit"
            lock_file = td_p / "locks" / "probe.lock"
            bm_mgr = _FakeBrowserManager(td_p)
            from surebet.execution.tests_pilot_r21_3 import _FakeAdapter

            class _CompatFakeAdapter(_FakeAdapter):
                def prepare_leg(self, *args, **kwargs):
                    kwargs.pop("fixture", None)
                    kwargs.pop("sport", None)
                    return super().prepare_leg(*args, **kwargs)

                def clear_prepared_leg(self, prepared, *, audit=None, leg=None) -> bool:
                    del prepared
                    return self.clear_betslip(audit=audit, leg=leg)

            for bk in list(bm_mgr.adapters):
                old_ad = bm_mgr.adapters[bk]
                bm_mgr.adapters[bk] = _CompatFakeAdapter(
                    bk,
                    balance_minor=old_ad.balance_minor,
                    live_odds=str(old_ad.live_odds),
                )
            for bk, odds_str in (live_odds or {}).items():
                if bk not in bm_mgr.adapters:
                    bm_mgr.adapters[bk] = _CompatFakeAdapter(bk, live_odds=odds_str)
                else:
                    bm_mgr.adapters[bk].live_odds = Decimal(odds_str)
            env = {"PHASE_B_LIVE_EXECUTION": "0" if mode == "DRY_RUN" else "1"}
            handler = EXEC_BROKER.ExecBrokerHandler(
                audit_dir=audit_dir,
                lock_file=str(lock_file),
                env=env,
                browser_manager=bm_mgr,
            )
            hub = None
            with (
                _ExecBrokerThread(sock_path, handler),
                PilotStore(td_p / "pilot_state.sqlite3", reset_live_on_boot=(mode == "DRY_RUN"), env=env) as store,
                ExecutionJournal(td_p / "pilot_journal.sqlite3") as journal,
                mock.patch.object(arb_mod, "evidence_snapshot", return_value=snap),
            ):
                client = UnixSocketExecClient(sock_path)
                audit_store = UnixSocketExecAuditStore(client, audit_root=audit_dir)
                engine = PilotEngine(
                    store=store,
                    journal=journal,
                    audit_store=audit_store,
                    fortuna_adapter=UnixSocketBookmakerAdapter("FortunaSK", client),
                    nike_adapter=UnixSocketBookmakerAdapter("NikeSK", client),
                    exec_client=client,
                    env=env,
                )
                for bk in ("FortunaSK", "NikeSK", "Tipos", "Synottip", "MonacoBetSK", "TipsportSK"):
                    store.update_session_state(
                        bk,
                        SessionHealthResult(
                            bookmaker=bk,
                            status=PilotSessionStatus.LOGGED_IN,
                            logged_in=True,
                            checked_at=NOW,
                            balance_minor=5000,
                        ),
                        now_ts=NOW,
                    )
                store.update_config(
                    {
                        "dry_run": mode == "DRY_RUN",
                        "live_enabled": mode == "LIVE",
                        "allow_unverified_pilot": False,
                        "active_hours_enabled": False,
                    },
                    now_ts=NOW,
                )
                dispatcher = PilotArbDispatcher(
                    engine,
                    attempt_cooldown_sec=0.0,
                    dry_run_attempt_cooldown_sec=0.0,
                    dry_run_opp_dedup_sec=0.0,
                    skip_dedup_sec=0.0,
                    clock=lambda: NOW,
                )
                dispatcher.start()
                try:
                    # Synthetic positive replay only. Native mapping parity is tested separately below.
                    observed = {
                        book: [replace(f, confirmed_at=NOW, markets=tuple(
                            replace(m, confirmed_at=NOW, selections=tuple(
                                replace(s, extra={**s.extra, "confirmed_at": NOW}) for s in m.selections))
                            for m in f.markets)) for f in fixtures]
                        for book, fixtures in fixtures_by_book.items()
                    }
                    hub = _make_hub(td_p, observed)
                    search = _make_arb_search(hub, td_p, dispatcher)
                    with mock.patch.object(hub, "refresh_market", side_effect=_offline_refresh(hub)):
                        try:
                            search.run_once()
                            rev = search.revalidator
                            with rev._lock:
                                self.assertTrue(rev._lock.wait_for(lambda: not rev._inflight_opps, timeout=3))
                            with mock.patch.object(dispatcher, "notify_opportunities",
                                                   wraps=dispatcher.notify_opportunities) as delivery:
                                search._notify_pilot_dispatcher()
                            rows, = delivery.call_args.args
                            if conflict:
                                self.assertTrue(rows)
                                for row in rows:
                                    self.assertEqual(row["settlement_tiers"]["postponement"], "different")
                                    self.assertEqual(row["settlement"], "unverified")
                            self.assertTrue(all(r["revalidation"].get("pilot") or len(r["legs"]) != 2 for r in rows))
                        finally:
                            search.revalidator.close()
                    _drain_dispatcher(dispatcher)
                    lane_opps = list(search.lanes["A"].view(True, history_ctx={}))
                finally:
                    dispatcher.stop()
                    if hub is not None:
                        hub.close()

                conn = sqlite3.connect(td_p / "pilot_state.sqlite3")
                try:
                    conn.row_factory = sqlite3.Row
                    attempts = [dict(r) for r in conn.execute("SELECT * FROM pilot_attempts ORDER BY started_at")]
                    skips = [dict(r) for r in conn.execute("SELECT * FROM pilot_skips ORDER BY seq")]
                finally:
                    conn.close()
                audit_files = [
                    json.loads(p.read_text(encoding="utf-8"))
                    for p in sorted(audit_dir.glob("*/attempt.json"))
                ]
                return lane_opps, attempts, skips, audit_files, bm_mgr

    def test_native_fortuna_nike_auto_manual_parity_without_selection_stamps(self):
        self._standard_publication(stamped=False)

    def test_stamped_three_second_pair_keeps_ordinary_auto_and_manual_publication(self):
        self._standard_publication(stamped=True)

    def _standard_publication(self, *, stamped):
        from surebet.bookmakers.fortuna import mapping as fortuna
        from surebet.bookmakers.fortuna.tests import FOutcome
        from surebet.bookmakers.nike import mapping as nike
        from .tests_r27f_telegram_parity import _StubEngine

        # Replay new and pre-R39 source payloads through the same ordinary confirmation path.
        def mapped(book, mid, prices, at, seq):
            selections = []
            for side, price in zip(("home", "away"), prices):
                if book == "FortunaSK":
                    sel = fortuna._selection(FOutcome(side, side, price, market_id=mid), side,
                                             at if stamped else None)
                else:
                    sel = nike._selection({"name": side, "odds": price, "enabled": True, "locked": False},
                                          side, OPEN, at if stamped else None)
                    sel = replace(sel, role=side)
                selections.append(sel)
            fx = _mk_fx_with_market(
                book, "ufo:mtch:1yp-1nq" if book == "FortunaSK" else "1021224100",
                "tabletennis", "Pietraszko L.", "Mleczko B.", "TT Elite Series",
                "sportradar" if book == "FortunaSK" else "nike-betradar", "999001",
                mid=mid, mname="Víťaz", selections=tuple(selections),
                semantics=Semantics(WINNER, 2, scope=NOT_APPLICABLE), confirmed_at=at)
            wire = contract.to_json(Batch(book, SOURCE, "r31d-test", seq, SNAPSHOT, at,
                                          Health(True, "ok", ttl=600), fixtures=(fx,)))
            decoded = contract.from_json(json.loads(json.dumps(wire)))
            for sel in decoded.fixtures[0].markets[0].selections:
                self.assertEqual(sel.extra.get("confirmed_at"), at if stamped else None)
            return decoded

        markets = {"FortunaSK": ("m1", (1.84, 1.90)), "NikeSK": ("m2", (1.50, 2.60))}
        observed = NOW - (3 if stamped else 1)
        fixtures = {b: list(mapped(b, *args, observed, 0).fixtures) for b, args in markets.items()}
        for mode in ("off", "dry_run"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as td, mock.patch.object(
                    arb_mod, "evidence_snapshot", return_value=EvidenceSnapshot(NOW, True, (), frozenset())), \
                    PilotStore(Path(td) / "pilot.sqlite3", env={"PHASE_B_LIVE_EXECUTION": "0"}) as store:
                hub = _make_hub(Path(td), fixtures)
                engine = _StubEngine(mode=mode)
                engine.store, engine._env = store, {"PHASE_B_LIVE_EXECUTION": "0"}
                store.update_config({"dry_run": mode == "dry_run", "live_enabled": False}, now_ts=NOW)
                self.assertEqual(store.effective_mode(store.get_config(), master_env_live_allowed=False).value, mode)
                disp = PilotArbDispatcher(engine, clock=lambda: NOW, require_match_urls=False)
                search = _make_arb_search(hub, Path(td), disp)
                try:
                    def manual_response(book, source, req):
                        # Separate, later offline snapshot, not an upstream observation.
                        batch = mapped(book, *markets[book], NOW, 1)
                        self.assertEqual(hub.lane(book).store.apply(batch).status, APPLIED)
                        return _offline_refresh(hub)(book, source, req)

                    with mock.patch.object(hub, "refresh_market", side_effect=TimeoutError) as calls:
                        search.run_once()
                        rev = search.revalidator
                        with rev._lock:
                            self.assertTrue(rev._lock.wait_for(lambda: not rev._inflight_opps, timeout=3))
                        lane = search.lanes["A"]
                        row, = lane.view(True, history_ctx={})
                        self.assertEqual({leg["bookmaker"] for leg in row["legs"]}, {"FortunaSK", "NikeSK"})
                        auto = row["revalidation"]
                        calls.assert_not_called()
                        calls.side_effect = manual_response
                        manual = search.revalidate_opportunity(row["key"], force=True)["revalidation"]
                        self.assertEqual(calls.call_count, 2)
                        final, = lane.view(True, history_ctx={})
                        for result, view, at in ((auto, row, observed), (manual, final, NOW)):
                            self.assertTrue(view["identity_verified"])
                            self.assertEqual(view["settlement"], "unverified")
                            self.assertEqual(result["status"], "estimated")
                            self.assertEqual(result["reason"], "fresh_estimate_not_guaranteed")
                            self.assertTrue(result["quotes_fresh"])
                            self.assertFalse(result["guarantee_verified"])
                            self.assertFalse(view["actionable"])
                            self.assertIs(view["publication_verified"], False)
                            self.assertNotIn("pilot", result)
                            self.assertEqual([l["confirmed_at"] for l in result["legs"]], [at, at])
                            self.assertEqual([l.get("pilot_confirmed_at") for l in result["legs"]],
                                             [at if stamped else None] * 2)
                        search._notify_pilot_dispatcher()
                        self.assertEqual(disp._has_work, stamped)
                        if stamped:
                            self.assertTrue(all(l["selection_stamped"] for l in disp._pending[0]["legs"]))
                        self.assertFalse(engine.executed)
                finally:
                    search.revalidator.close()
                    disp.stop()
                    hub.close()

    def test_pietraszko_confirmed_with_spelling_peers_executes_dry_run_only(self) -> None:
        fixtures = {
            "FortunaSK": [
                _mk_fx_with_market(
                    "FortunaSK", "ufo:mtch:1yp-1nq", "tabletennis",
                    "Pietraszko L.", "Mleczko B.", "TT Elite Series", "sportradar", "999001",
                    mid="ufo:mkt:1yp-1nq-004", mname="Zápas",
                    selections=(
                        Selection("ufo:opt:1yp-1nq-004-00", "1", 1.84, role="home"),
                        Selection("ufo:opt:1yp-1nq-004-01", "2", 1.90, role="away"),
                    ),
                    semantics=Semantics(WINNER, 2, scope=NOT_APPLICABLE),
                    url="https://www.ifortuna.sk/stavkovanie/stolny-tenis/tt-elite-series/pietraszko-l-mleczko-b-1yp1nq",
                    extra={"kind": "PREMATCH"},
                )
            ],
            "NikeSK": [
                _mk_fx_with_market(
                    "NikeSK", "1021224100", "tabletennis",
                    "Pietraszko L.", "Mleczko B.", "TT Elite Series", "nike-betradar", "999001",
                    mid="975489189", mname="Víťaz zápasu",
                    selections=(
                        Selection("49", "1", 1.50, role="home"),
                        Selection("50", "2", 2.60, role="away"),
                    ),
                    semantics=Semantics(WINNER, 2, scope=NOT_APPLICABLE),
                    url="https://www.nike.sk/tipovanie/zapas/1021224100",
                )
            ],
            "Tipos": [
                _mk_fx_with_market(
                    "Tipos", "3110745", "tabletennis",
                    "Pietraszko, Lukasz", "Mleczko, Bartlomiej", "Medzinárodný / TT Elite Series", "sportradar", "999001",
                    mid="tp-1", mname="Víťaz",
                    selections=(Selection("tp-h", "1", 1.70, role="home"), Selection("tp-a", "2", 2.00, role="away")),
                    semantics=Semantics(WINNER, 2, scope=NOT_APPLICABLE),
                    extra={"category_id": "xx123"},
                )
            ],
            "Synottip": [
                _mk_fx_with_market(
                    "Synottip", "4055292", "tabletennis",
                    "Pietraszko, Lukasz", "Mleczko, Bartlomiej", "Medzinárodné / TT Elite Series", "synottip-statistics", "999001",
                    mid="sy-1", mname="Víťaz",
                    selections=(Selection("sy-h", "1", 1.70, role="home"), Selection("sy-a", "2", 2.00, role="away")),
                    semantics=Semantics(WINNER, 2, scope=NOT_APPLICABLE),
                    extra={"category_id": "xx123"},
                )
            ],
            "MonacoBetSK": [
                _mk_fx_with_market(
                    "MonacoBetSK", "513834184", "tabletennis",
                    "Pietraszko, Lukasz", "Mleczko, Bartlomiej", "TT Elita Séria", "sportradar", "999001",
                    mid="mb-1", mname="Víťaz",
                    selections=(Selection("mb-h", "1", 1.70, role="home"), Selection("mb-a", "2", 2.00, role="away")),
                    semantics=Semantics(WINNER, 2, scope=NOT_APPLICABLE),
                )
            ],
        }
        lane_opps, attempts, skips, audits, bm_mgr = self._run_replay(
            fixtures, mode="DRY_RUN", live_odds={"FortunaSK": "1.84", "NikeSK": "2.60"},
        )
        active = [o for o in lane_opps if o.get("state") == "active"]
        self.assertTrue(active, f"Expected active Lane A opportunity, got opps={lane_opps} skips={skips}")
        self.assertEqual(len(attempts), 1, f"Expected 1 DRY-RUN attempt, got attempts={attempts} skips={skips}")
        att = attempts[0]
        self.assertEqual(att["mode"], "DRY_RUN")
        self.assertEqual(att["status"], PilotAttemptStatus.DRY_RUN_COMPLETE.value)
        self.assertEqual(att["market"], "h2h")
        self.assertEqual({att["leg1_bookmaker"], att["leg2_bookmaker"]}, {"FortunaSK", "NikeSK"})
        meta = json.loads(att["meta_json"] or "{}")
        self.assertIn("settlement_unverified", meta.get("live_would_skip_reasons") or ())
        self.assertTrue(all(c["dry_run"] and not c["has_guard"] for c in bm_mgr.adapters["FortunaSK"].submit_calls))
        self.assertTrue(all(c["dry_run"] and not c["has_guard"] for c in bm_mgr.adapters["NikeSK"].submit_calls))
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["mode"], "DRY_RUN")

        # LIVE mode MUST still reject it cleanly (0 attempts, 0 submits)
        _, live_attempts, live_skips, _, live_bm = self._run_replay(fixtures, mode="LIVE")
        self.assertEqual(live_attempts, [])
        self.assertTrue(live_skips)
        self.assertEqual(len(live_bm.adapters["FortunaSK"].submit_calls), 0)

    def test_panczyk_confirmed_and_diagnostic_paths(self) -> None:
        # 2a. Confirmed pair (NikeSK x FortunaSK) + spelling-variant peers (Tipos/Synottip/MonacoBetSK)
        confirmed_fx = {
            "FortunaSK": [
                _mk_fx_with_market(
                    "FortunaSK", "ufo:mtch:1yp-1oa", "tabletennis",
                    "Panczyk A.", "Kwiatkowski K.", "TT Elite Series", "sportradar", "999003",
                    mid="ufo:mkt:1yp-1oa-00l", mname="Zápas",
                    selections=(
                        Selection("ufo:opt:1yp-1oa-00l-01", "1", 1.20, role="home"),
                        Selection("ufo:opt:1yp-1oa-00l-00", "2", 4.20, role="away"),
                    ),
                    semantics=Semantics(WINNER, 2, scope=NOT_APPLICABLE),
                    url="https://www.ifortuna.sk/stavkovanie/stolny-tenis/tt-elite-series/panczyk-a-kwiatkowski-k-1yp1oa",
                    extra={"kind": "PREMATCH"},
                )
            ],
            "NikeSK": [
                _mk_fx_with_market(
                    "NikeSK", "1021224147", "tabletennis",
                    "Panczyk A.", "Kwiatkowski K.", "TT Elite Series", "nike-betradar", "999003",
                    mid="975518663", mname="Víťaz zápasu",
                    selections=(
                        Selection("49", "1", 1.39, role="home"),
                        Selection("50", "2", 2.80, role="away"),
                    ),
                    semantics=Semantics(WINNER, 2, scope=NOT_APPLICABLE),
                    url="https://www.nike.sk/tipovanie/zapas/1021224147",
                )
            ],
            "Tipos": [
                _mk_fx_with_market(
                    "Tipos", "3111637", "tabletennis",
                    "Panczyk, Adrian", "Kwiatkowski, Kacper", "Medzinárodný / TT Elite Series", "sportradar", "999003",
                    mid="tp-2", mname="Víťaz",
                    selections=(Selection("tp-h", "1", 1.28, role="home"), Selection("tp-a", "2", 3.30, role="away")),
                    semantics=Semantics(WINNER, 2, scope=NOT_APPLICABLE),
                    extra={"category_id": "xx123"},
                )
            ],
            "Synottip": [
                _mk_fx_with_market(
                    "Synottip", "4055368", "tabletennis",
                    "Panczyk, Adrian", "Kwiatkowski, Kacper", "Medzinárodné / TT Elite Series", "synottip-statistics", "999003",
                    mid="sy-2", mname="Víťaz",
                    selections=(Selection("sy-h", "1", 1.28, role="home"), Selection("sy-a", "2", 3.30, role="away")),
                    semantics=Semantics(WINNER, 2, scope=NOT_APPLICABLE),
                    extra={"category_id": "xx123"},
                )
            ],
            "MonacoBetSK": [
                _mk_fx_with_market(
                    "MonacoBetSK", "513834303", "tabletennis",
                    "Panczyk, Adrian", "Kwiatkowski, Kacper", "TT Elita Séria", "sportradar", "999003",
                    mid="mb-2", mname="Víťaz",
                    selections=(Selection("mb-h", "1", 1.28, role="home"), Selection("mb-a", "2", 3.30, role="away")),
                    semantics=Semantics(WINNER, 2, scope=NOT_APPLICABLE),
                )
            ],
        }
        lane_opps, attempts, skips, _, bm_mgr = self._run_replay(
            confirmed_fx, mode="DRY_RUN", live_odds={"FortunaSK": "4.20", "NikeSK": "1.39"},
        )
        self.assertTrue([o for o in lane_opps if o.get("state") == "active"], skips)
        self.assertEqual(len(attempts), 1, f"Panczyk confirmed attempts={attempts} skips={skips}")
        self.assertEqual(attempts[0]["status"], PilotAttemptStatus.DRY_RUN_COMPLETE.value)
        self.assertTrue(all(c["dry_run"] and not c["has_guard"] for c in bm_mgr.adapters["FortunaSK"].submit_calls))

        # 2b. Pure diagnostic path (spelling mismatch directly between FortunaSK and NikeSK legs)
        diag_fx = {
            "FortunaSK": confirmed_fx["FortunaSK"],
            "NikeSK": [
                _mk_fx_with_market(
                    "NikeSK", "1021224147", "tabletennis",
                    "A. Panczyk", "K. Kwiatkowski", "TT Elite Series", "nike-betradar", "999003",
                    mid="975518663", mname="Víťaz zápasu",
                    selections=(
                        Selection("49", "1", 1.39, role="home"),
                        Selection("50", "2", 2.80, role="away"),
                    ),
                    semantics=Semantics(WINNER, 2, scope=NOT_APPLICABLE),
                    url="https://www.nike.sk/tipovanie/zapas/1021224147",
                )
            ],
        }
        diag_opps, diag_attempts, diag_skips, _, _ = self._run_replay(
            diag_fx, mode="DRY_RUN", live_odds={"FortunaSK": "4.20", "NikeSK": "1.39"},
        )
        diag_active = [o for o in diag_opps if o.get("state") == "active"]
        self.assertTrue(diag_active, f"Expected diagnostic Lane A opportunity, got {diag_opps}")
        self.assertTrue(diag_active[0].get("identity_provisional"))
        self.assertEqual(len(diag_attempts), 1, f"Panczyk diag attempts={diag_attempts} skips={diag_skips}")
        self.assertEqual(diag_attempts[0]["status"], PilotAttemptStatus.DRY_RUN_COMPLETE.value)
        diag_meta = json.loads(diag_attempts[0]["meta_json"] or "{}")
        self.assertIn("identity_unverified", diag_meta.get("live_would_skip_reasons") or ())

        # LIVE mode MUST still reject diagnostic Panczyk
        _, live_attempts, live_skips, _, _ = self._run_replay(diag_fx, mode="LIVE")
        self.assertEqual(live_attempts, [])
        self.assertTrue(live_skips)

    def test_verona_volleyball_totals_confirmed_and_diagnostic_paths(self) -> None:
        tot_sem = Semantics(TOTALS, 2, scope=NOT_APPLICABLE, unit="points", line=180.5)
        confirmed_fx = {
            "FortunaSK": [
                _mk_fx_with_market(
                    "FortunaSK", "ufo:mtch:1yp-0df", "volleyball",
                    "Verona", "Cisterna", "1.Taliansko - muži", "sportradar", "999002",
                    mid="ufo:mkt:1yp-0df-00i", mname="Počet bodov 180.5",
                    selections=(
                        Selection("ufo:opt:1yp-0df-00i-00", "viac", 2.03, role="over"),
                        Selection("ufo:opt:1yp-0df-00i-01", "menej", 1.75, role="under"),
                    ),
                    semantics=tot_sem,
                    url="https://www.ifortuna.sk/stavkovanie/volejbal/1-taliansko-muzi/verona-cisterna-1yp0df",
                    extra={"kind": "PREMATCH"},
                )
            ],
            "MonacoBetSK": [
                _mk_fx_with_market(
                    "MonacoBetSK", "513831311", "volleyball",
                    "Verona", "Cisterna", "1. talianska liga", "sportradar", "999002",
                    mid="383:total=180.5", mname="Počet bodov 180.5",
                    selections=(
                        Selection("50884", "viac", 1.72, role="over"),
                        Selection("50885", "menej", 2.10, role="under"),
                    ),
                    semantics=tot_sem,
                    url=None,
                )
            ],
            "NikeSK": [
                _mk_fx_with_market(
                    "NikeSK", "1017022037", "volleyball",
                    "Verona", "Cisterna Latina", "Taliansko muži I. liga", "nike-betradar", "999002",
                    mid="nk-v1", mname="Počet bodov 180.5",
                    selections=(Selection("nk-o", "viac", 1.85, role="over"), Selection("nk-u", "menej", 1.85, role="under")),
                    semantics=tot_sem,
                )
            ],
            "Tipos": [
                _mk_fx_with_market(
                    "Tipos", "3091722", "volleyball",
                    "Verona", "Top Volley Cisterna", "Taliansko / SuperLega", "sportradar", "999002",
                    mid="tp-v1", mname="Počet bodov 180.5",
                    selections=(Selection("tp-o", "viac", 1.85, role="over"), Selection("tp-u", "menej", 1.85, role="under")),
                    semantics=tot_sem,
                    extra={"category_id": "xx456"},
                )
            ],
            "Synottip": [
                _mk_fx_with_market(
                    "Synottip", "4034970", "volleyball",
                    "Verona", "Cisterna Volley", "Taliansko / SuperLega", "synottip-statistics", "999002",
                    mid="sy-v1", mname="Počet bodov 180.5",
                    selections=(Selection("sy-o", "viac", 1.85, role="over"), Selection("sy-u", "menej", 1.85, role="under")),
                    semantics=tot_sem,
                    extra={"category_id": "xx456"},
                )
            ],
            "Stake": [
                _mk_fx_with_market(
                    "Stake", "a9404224-0000-0000-0000-000000000000", "volleyball",
                    "Volley Verona", "Cisterna Volley", "Italy SuperLega", "stake-betradar", "999002",
                    mid="st-v1", mname="Total Points 180.5",
                    selections=(Selection("st-o", "over", 1.85, role="over"), Selection("st-u", "under", 1.85, role="under")),
                    semantics=tot_sem,
                )
            ],
        }
        _, blocked, _, _, _ = self._run_replay(confirmed_fx, mode="LIVE", conflict=True)
        self.assertEqual(blocked, [])

        def stopped_replay(fixtures, **kwargs):
            lane, attempts, skips, audits, manager = self._run_replay(
                fixtures, live_odds={"FortunaSK": "2.03", "MonacoBetSK": "2.10"}, **kwargs)
            self.assertTrue(any(o.get("state") == "active" and o["market"] == "pts_totals_180.5"
                                and {l["bookmaker"] for l in o["legs"]} == {"FortunaSK", "MonacoBetSK"}
                                for o in lane))
            self.assertEqual({s["reason_code"] for s in skips}, {"access_stop"})
            self.assertEqual((attempts, audits), ([], []))
            for adapter in manager.adapters.values():
                self.assertEqual((adapter.prepare_calls, adapter.submit_calls), ([], []))

        def admitted_pair(fixtures):
            # Keep full positive totals and diagnostic replay coverage on an admitted pair.
            peer = replace(fixtures["MonacoBetSK"][0], id="1017022037", refs={"nike-betradar": "999002"},
                           url="https://www.nike.sk/tipovanie/zapas/1017022037")
            return {"FortunaSK": fixtures["FortunaSK"], "NikeSK": [peer]}

        stopped_replay(confirmed_fx, conflict=True)
        odds = {"FortunaSK": "2.03", "NikeSK": "2.10"}
        _, dry, _, _, _ = self._run_replay(admitted_pair(confirmed_fx), conflict=True, live_odds=odds)
        self.assertEqual([a["status"] for a in dry], [PilotAttemptStatus.DRY_RUN_COMPLETE.value])
        # Keep the independent unverified-rule replay without overriding a completed-match verdict.
        self.enterContext(mock.patch.dict("surebet.settlement_profiles.POSTPONEMENT", {}, clear=True))
        stopped_replay(confirmed_fx)
        lane_opps, attempts, skips, _, bm_mgr = self._run_replay(admitted_pair(confirmed_fx), live_odds=odds)
        self.assertTrue([o for o in lane_opps if o.get("state") == "active"], skips)
        self.assertEqual(len(attempts), 1, f"Verona confirmed attempts={attempts} skips={skips}")
        self.assertEqual(attempts[0]["status"], PilotAttemptStatus.DRY_RUN_COMPLETE.value)
        self.assertEqual(attempts[0]["market"], "pts_totals_180.5")
        self.assertEqual({attempts[0]["leg1_bookmaker"], attempts[0]["leg2_bookmaker"]}, {"FortunaSK", "NikeSK"})
        self.assertTrue(all(c["dry_run"] and not c["has_guard"] for c in bm_mgr.adapters["FortunaSK"].submit_calls))
        self.assertTrue(all(c["dry_run"] and not c["has_guard"] for c in bm_mgr.adapters["NikeSK"].submit_calls))

        # Pure diagnostic Verona (spelling mismatch directly between FortunaSK & MonacoBetSK)
        diag_fx = {
            "FortunaSK": confirmed_fx["FortunaSK"],
            "MonacoBetSK": [
                _mk_fx_with_market(
                    "MonacoBetSK", "513831311", "volleyball",
                    "Verona", "Cisterna Volley", "1. talianska liga", "sportradar", "999002",
                    mid="383:total=180.5", mname="Počet bodov 180.5",
                    selections=(
                        Selection("50884", "viac", 1.72, role="over"),
                        Selection("50885", "menej", 2.10, role="under"),
                    ),
                    semantics=tot_sem,
                    url=None,
                )
            ],
        }
        stopped_replay(diag_fx)
        diag_opps, diag_attempts, diag_skips, _, _ = self._run_replay(admitted_pair(diag_fx), live_odds=odds)
        self.assertTrue([o for o in diag_opps if o.get("state") == "active"], diag_opps)
        self.assertEqual(len(diag_attempts), 1, f"Verona diag attempts={diag_attempts} skips={diag_skips}")
        self.assertEqual(diag_attempts[0]["status"], PilotAttemptStatus.DRY_RUN_COMPLETE.value)

        # LIVE mode MUST reject FortunaSK x MonacoBetSK (both pair check and unverified settlement/identity)
        _, live_attempts, _, _, _ = self._run_replay(confirmed_fx, mode="LIVE")
        self.assertEqual(live_attempts, [])

    def test_plzen_3way_1x2_rejected_in_dry_run_and_live(self) -> None:
        # 3-way basketball h2h_regtime (way=3) must be rejected even if only 2 legs are passed to PilotGate
        sem3 = Semantics(WINNER, 3, period="match", scope=REGULATION)
        fixtures = {
            "NikeSK": [
                _mk_fx_with_market(
                    "NikeSK", "1010101", "basketball",
                    "BK Lokomotiva Plzeň", "Olomoucko", "1. Česko-muži", "nike-betradar", "999004",
                    mid="bk-1", mname="Výsledok zápasu",
                    selections=(
                        Selection("s1", "1", 2.10, role="home"),
                        Selection("s2", "X", 15.0, role="draw"),
                        Selection("s3", "2", 2.00, role="away"),
                    ),
                    semantics=sem3,
                    url="https://www.nike.sk/tipovanie/zapas/1010101",
                )
            ],
            "Synottip": [
                _mk_fx_with_market(
                    "Synottip", "2020202", "basketball",
                    "BK Lokomotiva Plzeň", "Olomoucko", "1. Česko-muži", "synottip-statistics", "999004",
                    mid="bk-2", mname="Výsledok zápasu",
                    selections=(
                        Selection("t1", "1", 1.80, role="home"),
                        Selection("t2", "X", 18.0, role="draw"),
                        Selection("t3", "2", 2.30, role="away"),
                    ),
                    semantics=sem3,
                    url="https://sport.synottip.sk/zapas/2020202",
                    extra={"category_id": "xx789"},
                )
            ],
        }
        _, attempts, _, _, bm_mgr = self._run_replay(fixtures, mode="DRY_RUN")
        self.assertEqual(attempts, [])
        self.assertEqual(len(bm_mgr.adapters["NikeSK"].submit_calls), 0)
        self.assertTrue(all(len(ad.submit_calls) == 0 for ad in bm_mgr.adapters.values()))

        _, live_replay_attempts, _, _, live_bm_mgr = self._run_replay(fixtures, mode="LIVE")
        self.assertEqual(live_replay_attempts, [])
        self.assertEqual(len(live_bm_mgr.adapters["NikeSK"].submit_calls), 0)
        self.assertTrue(all(len(ad.submit_calls) == 0 for ad in live_bm_mgr.adapters.values()))

        # Also assert 2-leg slice of a 3-way h2h_regtime market is rejected by PilotGate in BOTH modes
        raw_2leg_of_3way = {
            "key": "k_plzen_3way",
            "state": "active",
            "live": False,
            "market": "h2h_regtime",
            "profit": 1.23,
            "klass": "provisional",
            "identity_verified": False,
            "identity_provisional": True,
            "detected_at": NOW,
            "pilot_dispatched_at": NOW,
            "event": {
                "id": "NikeSK:1010101",
                "sport": "basketball",
                "league": "1.Česko-muži",
                "home": "BK Lokomotiva Plzeň",
                "away": "Olomoucko",
                "start": START,
                "live": False,
            },
            "legs": [
                {
                    "bookmaker": "NikeSK", "outcome": "home", "price": 2.10, "fixture": "1010101",
                    "market_id": "bk-1", "selection_id": "s1", "observed_at": NOW - 2.0,
                    "native_start": START, "hud_event_url": "https://www.nike.sk/tipovanie/zapas/1010101",
                    "event_name": "BK Lokomotiva Plzeň - Olomoucko",
                    "semantics": {"family": "h2h", "way": 3, "period": "regtime"},
                },
                {
                    "bookmaker": "Synottip", "outcome": "away", "price": 2.30, "fixture": "2020202",
                    "market_id": "bk-2", "selection_id": "t3", "observed_at": NOW - 2.0,
                    "native_start": START, "hud_event_url": "https://sport.synottip.sk/zapas/2020202",
                    "event_name": "BK Lokomotiva Plzeň - Olomoucko",
                    "semantics": {"family": "h2h", "way": 3, "period": "regtime"},
                },
            ],
        }
        opp = arb_opp_to_pilot_opportunity(raw_2leg_of_3way, now_ts=NOW)
        assert opp is not None
        d_dry = PilotGate.evaluate(
            opp, allow_unverified_pilot=False, max_stake_eur=15, now_ts=NOW,
            dry_run=True, dry_run_all_matched=True,
        )
        d_live = PilotGate.evaluate(
            opp, allow_unverified_pilot=False, max_stake_eur=15, now_ts=NOW,
            dry_run=False, dry_run_all_matched=False,
        )
        self.assertFalse(d_dry.allowed)
        self.assertIn("three_way_market_not_exhaustive", d_dry.blocks)
        self.assertFalse(d_live.allowed)


if __name__ == "__main__":
    unittest.main()
