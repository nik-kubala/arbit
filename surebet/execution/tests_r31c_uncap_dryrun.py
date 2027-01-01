"""Tests for R31c uncapped daily DRY-RUN, all-matched 2-leg eligibility, and multi-book warm pool."""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from surebet.execution import (
    ExecutionJournal,
    KillSwitch,
    PHASE_B_LIVE_EXECUTION_ENV,
    PrepareStatus,
)
from surebet.execution.pilot_audit import PilotAuditStore
from surebet.execution.pilot_contracts import (
    MockPilotAdapter,
    PILOT_BOOKMAKERS,
    PILOT_LEG1_BOOKMAKER,
    PILOT_LEG2_BOOKMAKER,
    PilotAttemptStatus,
    PilotLegInput,
    PilotOpportunity,
    PilotPrepareResult,
    PilotSessionStatus,
    PilotSubmitStatus,
    SESSION_BOOKMAKERS,
    SessionHealthResult,
    normalize_warm_pool,
)
from surebet.execution.pilot_engine import (
    PilotEngine,
    PilotGate,
    solve_dry_run_diagnostic_floor_stakes,
    solve_whole_euro_pilot_stakes,
)
from surebet.execution.pilot_exec_bridge import UnixSocketBookmakerAdapter, UnixSocketExecAuditStore
from surebet.execution.pilot_store import PilotStore
from surebet.execution.policy import BRATISLAVA_TZ
from surebet.execution import tests_pilot_warm_parallel as warm
from surebet.execution.tests_pilot_prepare_veto import _LocalClient

T0 = datetime(2026, 12, 16, 12, 0, 0, tzinfo=BRATISLAVA_TZ).timestamp()


def _tmp_root() -> tempfile.TemporaryDirectory[str]:
    base = "/private/tmp" if Path("/private/tmp").is_dir() else None
    return tempfile.TemporaryDirectory(prefix="r31c_uncap_", dir=base)


def _seed_sessions(store: PilotStore, books: tuple[str, ...] = SESSION_BOOKMAKERS, now: float = T0) -> None:
    for bk in books:
        store.update_session_state(
            bk,
            SessionHealthResult(
                bookmaker=bk,
                status=PilotSessionStatus.LOGGED_IN,
                logged_in=True,
                balance_minor=50_000,
                checked_at=now,
                detail="ok",
            ),
            now_ts=now,
        )


def _make_opp(
    *,
    opp_id: str = "opp-r31c",
    book1: str = PILOT_LEG1_BOOKMAKER,
    book2: str = PILOT_LEG2_BOOKMAKER,
    sport: str = "soccer",
    market: str = "totals_2.5",
    home: str = "Slovan Bratislava",
    away: str = "Spartak Trnava",
    leg1_home: str | None = None,
    leg1_away: str | None = None,
    leg2_home: str | None = None,
    leg2_away: str | None = None,
    outcome1: str = "over",
    outcome2: str = "under",
    price1: Any = "2.10",
    price2: Any = "2.10",
    identity_verified: bool = True,
    identity_status: str = "verified",
    identity_conflict: bool = False,
    settlement: str = "verified",
    settlement_status: str = "compatible",
    settlement_completed: str = "verified",
    settlement_tiers: dict[str, str] | None = None,
    leg1_semantics: dict[str, Any] | None = None,
    leg2_semantics: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
    now: float = T0,
    detected_at: float | None = None,
    confirmed_at: float | None = None,
) -> PilotOpportunity:
    cat = now - 2.0 if confirmed_at is None else confirmed_at
    det = now - 5.0 if detected_at is None else detected_at
    tiers = {"completed": settlement_completed, "postponement": "verified"} if settlement_tiers is None else settlement_tiers
    l1_h = home if leg1_home is None else leg1_home
    l1_a = away if leg1_away is None else leg1_away
    l2_h = home if leg2_home is None else leg2_home
    l2_a = away if leg2_away is None else leg2_away
    return PilotOpportunity(
        opportunity_id=opp_id,
        sport=sport,
        market=market,
        home=home,
        away=away,
        event_start_at=now + 3600.0,
        detected_at=det,
        identity_verified=identity_verified,
        identity_status=identity_status,
        identity_conflict=identity_conflict,
        settlement=settlement,
        settlement_status=settlement_status,
        settlement_completed=settlement_completed,
        settlement_tiers=tiers,
        extra=dict(extra or {}),
        legs=(
            PilotLegInput(
                bookmaker=book1,
                price=price1,
                outcome=outcome1,
                fixture=f"fx-{opp_id}-1",
                market_id=f"mk-{opp_id}-1",
                selection_id=f"sl-{opp_id}-1",
                confirmed_at=cat,
                observed_at=cat,
                sport=sport,
                home=l1_h,
                away=l1_a,
                event_name=f"{l1_h} - {l1_a}",
                match_url=f"https://example.invalid/{book1}/{opp_id}",
                event_start_at=now + 3600.0,
                storno_verified=(book1 == PILOT_LEG1_BOOKMAKER),
                storno_activated=(book1 == PILOT_LEG1_BOOKMAKER),
                semantics=dict(leg1_semantics or {}),
            ),
            PilotLegInput(
                bookmaker=book2,
                price=price2,
                outcome=outcome2,
                fixture=f"fx-{opp_id}-2",
                market_id=f"mk-{opp_id}-2",
                selection_id=f"sl-{opp_id}-2",
                confirmed_at=cat,
                observed_at=cat,
                sport=sport,
                home=l2_h,
                away=l2_a,
                event_name=f"{l2_h} - {l2_a}",
                match_url=f"https://example.invalid/{book2}/{opp_id}",
                event_start_at=now + 3600.0,
                storno_verified=False,
                storno_activated=False,
                semantics=dict(leg2_semantics or {}),
            ),
        ),
    )


def _make_pair_engine(
    root: Path,
    *,
    live_mode: bool,
    env_live: bool | None = None,
    allow_unverified_pilot: bool = False,
    prep_odds1: str = "2.10",
    prep_odds2: str = "2.10",
) -> tuple[PilotStore, PilotEngine, MockPilotAdapter, MockPilotAdapter]:
    eff_env_live = live_mode if env_live is None else env_live
    env = {PHASE_B_LIVE_EXECUTION_ENV: "1" if eff_env_live else "0"}
    store = PilotStore(root / "pilot.db", env=env, clock=lambda: T0)
    journal = ExecutionJournal(root / "journal.db")
    audit_store = PilotAuditStore(root / "audits")
    _seed_sessions(store, PILOT_BOOKMAKERS, now=T0)
    store.update_config(
        {
            "mode": "live" if live_mode else "dry_run",
            "allow_unverified_pilot": allow_unverified_pilot,
            "max_stake_eur": 15,
        },
        now_ts=T0,
    )
    f_ad = MockPilotAdapter(
        PILOT_LEG1_BOOKMAKER,
        prepare_odds=Decimal(prep_odds1),
        submit_accepted_odds=Decimal(prep_odds1),
        storno_activated=True,
    )
    n_ad = MockPilotAdapter(
        PILOT_LEG2_BOOKMAKER,
        prepare_odds=Decimal(prep_odds2),
        submit_accepted_odds=Decimal(prep_odds2),
    )
    from .tests_live_settlement import SimulatedEngine
    engine = SimulatedEngine(
        store,
        journal,
        audit_store,
        fortuna_adapter=f_ad,
        nike_adapter=n_ad,
        kill_switch=KillSwitch(sentinel_file=root / "kill.flag"),
        env=env,
        clock=lambda: T0,
    )
    return store, engine, f_ad, n_ad


def _make_broker_engine(
    root: Path,
    books: tuple[str, ...],
    *,
    live_odds: str = "2.10",
    allow_unverified_pilot: bool = False,
) -> tuple[PilotStore, ExecutionJournal, Any, dict[str, Any], _LocalClient, PilotEngine]:
    ads = {
        b: warm._FakeWarmAdapter(b, clock=lambda: T0, live_odds=Decimal(live_odds))
        for b in books
    }
    fixture = warm.TestPilotWarmParallelAndWaterfall()
    pool, handler = fixture._make_clear_pool_and_handler(root, ads)
    pool.warm_sync(True, reason="mode_dry_run", blocking=True)
    client = _LocalClient(handler)
    env = {PHASE_B_LIVE_EXECUTION_ENV: "0"}
    store = PilotStore(root / "pilot.db", env=env, clock=lambda: T0)
    journal = ExecutionJournal(root / "journal.db")
    _seed_sessions(store, books, now=T0)
    store.update_config(
        {
            "mode": "dry_run",
            "allow_unverified_pilot": allow_unverified_pilot,
            "max_stake_eur": 15,
        },
        now_ts=T0,
    )
    engine = PilotEngine(
        store,
        journal,
        UnixSocketExecAuditStore(client),
        fortuna_adapter=UnixSocketBookmakerAdapter(PILOT_LEG1_BOOKMAKER, client),
        nike_adapter=UnixSocketBookmakerAdapter(PILOT_LEG2_BOOKMAKER, client),
        exec_client=client,
        env=env,
        clock=lambda: T0,
    )
    return store, journal, handler, ads, client, engine


class TestR31cUncapDryRunAndEligibility(unittest.TestCase):
    def test_diagnostic_floor_stakes_validation_and_math(self) -> None:
        with self.assertRaises(TypeError):
            solve_dry_run_diagnostic_floor_stakes("1.33", "4.33", max_stake_eur=True)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            solve_dry_run_diagnostic_floor_stakes("1.33", "4.33", target_total_eur=False)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            solve_dry_run_diagnostic_floor_stakes(1.33, "4.33")
        with self.assertRaises(TypeError):
            solve_dry_run_diagnostic_floor_stakes("1.33", 4.33)

        self.assertIsNone(solve_dry_run_diagnostic_floor_stakes("1.90", "1.90"))
        self.assertIsNone(solve_dry_run_diagnostic_floor_stakes("1.00", "5.00"))
        self.assertIsNone(solve_dry_run_diagnostic_floor_stakes("2.00", "2.00"))
        self.assertIsNone(solve_dry_run_diagnostic_floor_stakes("1.33", "4.33", max_stake_eur=1))

        self.assertIsNone(solve_whole_euro_pilot_stakes("1.33", "4.33", max_stake_eur=15))
        floor = solve_dry_run_diagnostic_floor_stakes("1.33", "4.33", max_stake_eur=15, target_total_eur=5)
        self.assertIsNotNone(floor)
        assert floor is not None
        s1_c, s2_c, w_cents, implied_dec = floor
        self.assertEqual((s1_c, s2_c), (400, 100))
        self.assertEqual(s1_c + s2_c, 500)
        self.assertLess(w_cents, 0)
        self.assertEqual(implied_dec, Decimal("1.7473"))

        small = solve_dry_run_diagnostic_floor_stakes("1.33", "4.33", max_stake_eur=2, target_total_eur=5)
        self.assertIsNotNone(small)
        assert small is not None
        self.assertEqual((small[0], small[1]), (100, 100))
        self.assertLessEqual(small[0] + small[1], 200)

        capped = solve_dry_run_diagnostic_floor_stakes("2.05", "2.05", max_stake_eur=50, target_total_eur=20)
        self.assertIsNotNone(capped)
        assert capped is not None
        self.assertEqual(capped[0] + capped[1], 1500)
        self.assertGreaterEqual(capped[0], 100)
        self.assertGreaterEqual(capped[1], 100)

    def test_unlimited_dry_run_after_five_live_attempts_while_live_stays_capped(self) -> None:
        from .tests_live_settlement import lab_opp, lab_semantics

        def candidate(**kwargs):
            return lab_opp(_make_opp(leg1_semantics=lab_semantics(), leg2_semantics=lab_semantics(), **kwargs))

        with _tmp_root() as td:
            root = Path(td)
            store, engine, _f, _n = _make_pair_engine(root, live_mode=True)
            from .tests_pilot_engine import _test_ledger
            ledger, engine.ledger_bridge = _test_ledger(root, lambda: T0)
            self.addCleanup(ledger.close)
            try:
                for i in range(5):
                    res = engine.execute_opportunity(candidate(opp_id=f"live-{i}", home=f"Club {i}"), now_ts=T0 + i,
                                                      dispatch_claim=lambda at: True)
                    self.assertTrue(res.allowed, res.blocks)
                    self.assertEqual(res.status, PilotAttemptStatus.HEDGED, res.reason)

                live_blocked = engine.execute_opportunity(candidate(opp_id="live-6"), now_ts=T0 + 5, dispatch_claim=lambda at: True)
                self.assertFalse(live_blocked.allowed)
                self.assertTrue(any(b.startswith("daily_limit_reached") for b in live_blocked.blocks), live_blocked.blocks)

                # Switch to DRY-RUN (with env locked to 0): 4+ dry runs must all pass even with 5 LIVE today.
                store._env = {PHASE_B_LIVE_EXECUTION_ENV: "0"}
                engine._env = {PHASE_B_LIVE_EXECUTION_ENV: "0"}
                store.update_config({"mode": "dry_run"}, now_ts=T0 + 5)
                for i in range(4):
                    res_dry = engine.execute_opportunity(_make_opp(opp_id=f"dry-{i}"), now_ts=T0 + 10 + i)
                    self.assertTrue(res_dry.allowed, res_dry.blocks)
                    self.assertEqual(res_dry.status, PilotAttemptStatus.DRY_RUN_COMPLETE, res_dry.reason)

                snap = store.build_status(now_ts=T0 + 20)
                self.assertEqual(snap["today_count"], 5)
                self.assertEqual(snap["today_dry_run_count"], 4)
                self.assertNotIn("daily_limit_reached", snap["enable_live_blockers"])
            finally:
                engine.journal.close()
                store.close()

    def test_dry_run_all_matched_across_multiple_of_21_pairs_and_persists_reasons(self) -> None:
        cases = [
            (
                ("FortunaSK", "Synottip"),
                "ah_-0.5=home~dc=X2",
                "home",
                "X2",
                "2.10",
                "2.10",
                {"family": "ah", "way": 2, "line": "-0.5"},
                {"family": "dc", "way": 2},
                "CSM Oradea",
                "CSM Ploiesti",
                "Oradea",
                "CSM Ploiesti",
                {"identity_team_mismatch", "identity_unverified", "settlement_incompatible", "settlement_unverified"},
                True,
            ),
            (
                ("TipsportSK", "NikeSK"),
                "ah_+5.5",
                "home",
                "away",
                "1.33",
                "4.33",
                {"family": "ah", "way": 2, "line": "5.5"},
                {"family": "ah", "way": 2, "line": "5.5"},
                "Slovan Bratislava",
                "Spartak Trnava",
                "Slovan Bratislava",
                "Spartak Trnava",
                {"identity_unverified", "settlement_unverified", "no_profitable_whole_euro_allocation"},
                False,
            ),
            (
                ("FortunaSK", "Tipos"),
                "totals_2.5",
                "over",
                "under",
                "2.10",
                "2.10",
                {},
                {},
                "CSM Oradea",
                "CSM Ploiesti",
                "Oradea",
                "CSM Ploiesti",
                {"identity_team_mismatch", "identity_unverified", "settlement_unverified"},
                False,
            ),
        ]
        for (
            pair,
            market,
            o1,
            o2,
            p1,
            p2,
            sem1,
            sem2,
            h1,
            a1,
            h2,
            a2,
            expected_skips,
            expect_floor_5eur,
        ) in cases:
            with self.subTest(pair=pair, market=market), _tmp_root() as td:
                root = Path(td)
                books = tuple(dict.fromkeys((*PILOT_BOOKMAKERS, *pair)))
                store, journal, handler, ads, _client, engine = _make_broker_engine(
                    root, books, live_odds="2.10", allow_unverified_pilot=False
                )
                try:
                    if expect_floor_5eur is False and p1 == "1.33":
                        for bk, val in ((pair[0], Decimal("1.33")), (pair[1], Decimal("4.33"))):
                            ads[bk].live_odds = val
                    opp = _make_opp(
                        opp_id=f"d-{pair[0]}-{pair[1]}".lower(),
                        book1=pair[0],
                        book2=pair[1],
                        sport="soccer",
                        market=market,
                        home=h1,
                        away=a1,
                        leg1_home=h1,
                        leg1_away=a1,
                        leg2_home=h2,
                        leg2_away=a2,
                        outcome1=o1,
                        outcome2=o2,
                        price1=p1,
                        price2=p2,
                        identity_verified=False,
                        identity_status="provisional",
                        settlement="incompatible" if "settlement_incompatible" in expected_skips else "unverified",
                        settlement_status="incompatible" if "settlement_incompatible" in expected_skips else "unknown",
                        settlement_completed="incompatible" if "settlement_incompatible" in expected_skips else "unverified",
                        settlement_tiers={
                            "completed": "incompatible" if "settlement_incompatible" in expected_skips else "unverified",
                            "postponement": "unverified",
                        },
                        leg1_semantics=sem1,
                        leg2_semantics=sem2,
                    )
                    res = engine.execute_opportunity(opp, now_ts=T0)
                    self.assertTrue(res.allowed, res.blocks)
                    self.assertEqual(res.status, PilotAttemptStatus.DRY_RUN_COMPLETE, res.reason)
                    for code in expected_skips:
                        self.assertIn(code, res.live_would_skip_reasons)

                    row = store.get_attempt(res.attempt_id)
                    assert row is not None
                    meta = json.loads(row["meta_json"])
                    self.assertEqual(meta["live_would_skip_reasons"], list(res.live_would_skip_reasons))
                    summary = json.loads((Path(res.audit_dir) / "attempt.json").read_text(encoding="utf-8"))
                    self.assertEqual(summary["live_would_skip_reasons"], list(res.live_would_skip_reasons))

                    # Verify 5 EUR diagnostic floor stakes were passed straight into prepare calls
                    if "no_profitable_whole_euro_allocation" in expected_skips:
                        s1 = ads[pair[0]].prepare_calls[0]["stake_eur"]
                        s2 = ads[pair[1]].prepare_calls[0]["stake_eur"]
                        self.assertEqual((s1, s2), (4, 1))
                        self.assertEqual(s1 + s2, 5)
                        self.assertEqual(summary["total_stake_cents"], 500)
                finally:
                    handler.cleanup_all()
                    journal.close()
                    store.close()

        # Explicit check that settlement_incompatible emits a warning (not block) in PilotGate
        gate_incompat = PilotGate.evaluate(
            _make_opp(
                opp_id="warn-incompat",
                book1="FortunaSK",
                book2="Synottip",
                market="ah_-0.5=home~dc=X2",
                outcome1="home",
                outcome2="X2",
                settlement="incompatible",
                settlement_status="incompatible",
                settlement_completed="incompatible",
                leg1_semantics={"family": "ah", "way": 2, "line": "-0.5"},
                leg2_semantics={"family": "dc", "way": 2},
            ),
            allow_unverified_pilot=False,
            max_stake_eur=15,
            dry_run=True,
            dry_run_all_matched=True,
            now_ts=T0,
        )
        self.assertTrue(gate_incompat.allowed, gate_incompat.blocks)
        self.assertIn("settlement_incompatible", gate_incompat.live_would_skip_reasons)
        self.assertIn("settlement_incompatible", gate_incompat.warnings)

        gate_cross_line = PilotGate.evaluate(
            _make_opp(
                opp_id="warn-cross-line",
                book1="FortunaSK",
                book2="Synottip",
                market="ah_+5.0~ah_+4.5",
                outcome1="home",
                outcome2="away",
                settlement="incompatible",
                settlement_status="incompatible",
                settlement_completed="incompatible",
                leg1_semantics={"family": "ah", "way": 2, "ot": True, "line": "5.0"},
                leg2_semantics={"family": "ah", "way": 2, "ot": True, "line": "4.5"},
            ),
            allow_unverified_pilot=False,
            max_stake_eur=15,
            dry_run=True,
            dry_run_all_matched=True,
            now_ts=T0,
        )
        self.assertTrue(gate_cross_line.allowed, gate_cross_line.blocks)
        self.assertIn("non_exhaustive_market_partition", gate_cross_line.live_would_skip_reasons)
        self.assertIn("settlement_incompatible", gate_cross_line.live_would_skip_reasons)
        self.assertIn("settlement_incompatible", gate_cross_line.warnings)

    def test_hard_blocks_remain_enforced_in_dry_run_all_matched(self) -> None:
        hard_opps = [
            (_make_opp(opp_id="bad-price", price1=None), "leg1_invalid_price"),
            (_make_opp(opp_id="soccer-h2h", sport="soccer", market="h2h", outcome1="home", outcome2="away"), "three_way_market_not_exhaustive"),
            (_make_opp(opp_id="soccer-1x2", sport="soccer", market="1x2", outcome1="home", outcome2="away"), "three_way_market_not_exhaustive"),
            (_make_opp(opp_id="same-out", outcome1="over", outcome2="over"), "same_outcome_not_hedge"),
            (_make_opp(opp_id="id-conflict", identity_conflict=True), "identity_conflict"),
        ]
        for opp, expected in hard_opps:
            with self.subTest(expected=expected):
                decision = PilotGate.evaluate(
                    opp,
                    allow_unverified_pilot=True,
                    max_stake_eur=15,
                    dry_run=True,
                    dry_run_all_matched=True,
                    now_ts=T0,
                )
                self.assertFalse(decision.allowed)
                self.assertIn(expected, decision.blocks)

        # logged_out, HALT, and VNC active remain enforced by PilotEngine/PilotStore in DRY-RUN
        with _tmp_root() as td:
            root = Path(td)
            store, journal, handler, _ads, _client, engine = _make_broker_engine(
                root, ("FortunaSK", "NikeSK", "Tipos")
            )
            try:
                # Dry-only pair logged_out fails closed with session_not_logged_in before reserve/prepare
                store.update_session_state(
                    "Tipos",
                    SessionHealthResult(
                        bookmaker="Tipos",
                        status=PilotSessionStatus.LOGGED_OUT,
                        logged_in=False,
                        checked_at=T0,
                        detail="logged_out",
                    ),
                    now_ts=T0,
                )
                res_out = engine.execute_opportunity(_make_opp(opp_id="out", book1="FortunaSK", book2="Tipos"), now_ts=T0)
                self.assertFalse(res_out.allowed)
                self.assertIn("session_not_logged_in", res_out.blocks)

                _seed_sessions(store, ("Tipos",), now=T0)
                store.latch_halt(code="manual_stop", reason="test_halt", now_ts=T0, env={PHASE_B_LIVE_EXECUTION_ENV: "0"})
                res_halt = engine.execute_opportunity(_make_opp(opp_id="halt"), now_ts=T0)
                self.assertFalse(res_halt.allowed)
                self.assertIn("pilot_halted", res_halt.blocks)
            finally:
                handler.cleanup_all()
                journal.close()
                store.close()

        with _tmp_root() as td:
            root = Path(td)
            store, journal, handler, _ads, _client, engine = _make_broker_engine(
                root, ("FortunaSK", "NikeSK", "Tipos")
            )
            try:
                store.update_session_state(
                    "Tipos",
                    SessionHealthResult(
                        bookmaker="Tipos",
                        status=PilotSessionStatus.LOGIN_IN_PROGRESS,
                        logged_in=False,
                        login_active=True,
                        checked_at=T0,
                        detail="vnc",
                    ),
                    now_ts=T0,
                )
                res_vnc = engine.execute_opportunity(_make_opp(opp_id="vnc"), now_ts=T0)
                self.assertFalse(res_vnc.allowed)
                self.assertIn("vnc_login_active", res_vnc.blocks)
            finally:
                handler.cleanup_all()
                journal.close()
                store.close()

    def test_live_mode_rejects_every_relaxed_case_and_forbids_flag(self) -> None:
        with self.assertRaisesRegex(ValueError, "dry_run_all_matched requires dry_run=True"):
            PilotGate.evaluate(
                _make_opp(opp_id="bad-flag"),
                allow_unverified_pilot=False,
                max_stake_eur=15,
                dry_run=False,
                dry_run_all_matched=True,
                now_ts=T0,
            )

        with _tmp_root() as td:
            root = Path(td)
            store, engine, _f, _n = _make_pair_engine(root, live_mode=True, allow_unverified_pilot=False)
            try:
                from .tests_pilot_engine import _test_ledger
                ledger, engine.ledger_bridge = _test_ledger(root, lambda:T0)
                self.addCleanup(ledger.close)
                live_cases = [
                    (
                        _make_opp(
                            opp_id="live-tm",
                            home="CSM Oradea",
                            away="CSM Ploiesti",
                            leg1_home="CSM Oradea",
                            leg1_away="CSM Ploiesti",
                            leg2_home="Oradea",
                            leg2_away="CSM Ploiesti",
                        ),
                        "identity_team_mismatch",
                    ),
                    (
                        _make_opp(
                            opp_id="live-incompat",
                            market="ah_-0.5=home~dc=X2",
                            outcome1="home",
                            outcome2="X2",
                            settlement="incompatible",
                            settlement_status="incompatible",
                            settlement_completed="incompatible",
                            leg1_semantics={"family": "ah", "way": 2, "line": "-0.5"},
                            leg2_semantics={"family": "dc", "way": 2},
                        ),
                        "settlement_incompatible",
                    ),
                    (
                        _make_opp(opp_id="live-floor", market="ah_+5.5", outcome1="home", outcome2="away", price1="1.33", price2="4.00"),
                        "post_rounding_roi_below_floor",
                    ),
                    (
                        _make_opp(opp_id="live-pair", book1="FortunaSK", book2="Synottip"),
                        "book_disabled",
                    ),
                ]
                for opp, expected in live_cases:
                    with self.subTest(expected=expected):
                        res = engine.execute_opportunity(opp, now_ts=T0)
                        self.assertFalse(res.allowed)
                        self.assertIn(expected, res.blocks)

                # Even with dry_run=True in config, PHASE_B_LIVE_EXECUTION=1 must disable dry_run_all_matched!
                store.update_config({"mode": "dry_run"}, now_ts=T0 + 1)
                res_env_on = engine.execute_opportunity(
                    _make_opp(opp_id="env-on-floor", market="ah_+5.5", outcome1="home", outcome2="away", price1="1.33", price2="4.33"),
                    now_ts=T0 + 1,
                )
                self.assertFalse(res_env_on.allowed)
                self.assertIn("no_profitable_whole_euro_allocation", res_env_on.blocks)
            finally:
                engine.journal.close()
                store.close()

    def test_normalize_warm_pool_backward_compat_and_multi_book(self) -> None:
        pair_only = normalize_warm_pool(
            {
                "desired_warm": True,
                "state": "ready",
                "browsers": {
                    "FortunaSK": {"state": "ready", "browser_mode": "warm", "rss_mib": 300.0},
                    "NikeSK": {"state": "ready", "browser_mode": "warm", "rss_mib": 310.0},
                },
            }
        )
        self.assertEqual(list(pair_only["browsers"].keys()), ["FortunaSK", "NikeSK"])
        self.assertEqual(pair_only["state"], "ready")
        self.assertEqual(pair_only["total_rss_mib"], 610.0)

        multi_ready = normalize_warm_pool(
            {
                "desired_warm": True,
                "browsers": {
                    "FortunaSK": {"state": "ready", "browser_mode": "warm", "rss_mib": 200.0},
                    "NikeSK": {"state": "ready", "browser_mode": "warm", "rss_mib": 200.0},
                    "Synottip": {"state": "ready", "browser_mode": "warm", "rss_mib": 150.0},
                    "MonacoBetSK": {"state": "busy", "browser_mode": "warm", "rss_mib": 160.0},
                    "Tipos": "invalid",
                    "UnknownBook": {"state": "ready", "browser_mode": "warm", "rss_mib": 999.0},
                },
            }
        )
        self.assertEqual(list(multi_ready["browsers"].keys()), ["FortunaSK", "NikeSK", "Synottip", "MonacoBetSK"])
        self.assertEqual(multi_ready["state"], "ready")
        self.assertEqual(multi_ready["total_rss_mib"], 710.0)

        multi_degraded = normalize_warm_pool(
            {
                "desired_warm": True,
                "browsers": {
                    "FortunaSK": {"state": "ready", "browser_mode": "warm"},
                    "NikeSK": {"state": "ready", "browser_mode": "warm"},
                    "Tipos": {"state": "error", "browser_mode": "off", "last_error": "timeout"},
                },
            }
        )
        self.assertEqual(multi_degraded["state"], "degraded")

        multi_tearing = normalize_warm_pool(
            {
                "desired_warm": False,
                "browsers": {
                    "FortunaSK": {"state": "off", "browser_mode": "off"},
                    "NikeSK": {"state": "off", "browser_mode": "off"},
                    "Stake": {"state": "ready", "browser_mode": "warm"},
                },
            }
        )
        self.assertEqual(multi_tearing["state"], "tearing_down")


if __name__ == "__main__":
    unittest.main()
