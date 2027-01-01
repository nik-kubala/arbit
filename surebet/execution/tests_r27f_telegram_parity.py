"""Offline tests for R27f Telegram-parity DRY-RUN rehearsal & LIVE isolation invariants."""
from __future__ import annotations

import json
import sqlite3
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
    PILOT_LEG1_BOOKMAKER,
    PILOT_LEG2_BOOKMAKER,
    PilotAttemptResult,
    PilotAttemptStatus,
    PilotLegInput,
    PilotOpportunity,
    PilotPrepareResult,
    PilotSessionStatus,
    PilotSubmitStatus,
    SessionHealthResult,
)
from surebet.execution.pilot_engine import (
    PilotEngine,
    PilotGate,
    solve_dry_run_rehearsal_stakes,
    solve_whole_euro_pilot_stakes,
)
from surebet.execution.pilot_exec_bridge import (
    PilotArbDispatcher,
    arb_opp_to_pilot_opportunity,
)
from surebet.execution.pilot_store import PilotStore
from surebet.execution.policy import BRATISLAVA_TZ

T0 = datetime(2026, 12, 16, 12, 0, 0, tzinfo=BRATISLAVA_TZ).timestamp()


def _tmp_root() -> tempfile.TemporaryDirectory[str]:
    base = "/private/tmp" if Path("/private/tmp").is_dir() else None
    return tempfile.TemporaryDirectory(prefix="r27f_tg_parity_", dir=base)


def _lane_view_opp(
    now: float = T0,
    *,
    book1: str = PILOT_LEG1_BOOKMAKER,
    book2: str = PILOT_LEG2_BOOKMAKER,
    fixture1: str = "fx-101",
    fixture2: str = "fx-202",
    price1: float = 1.95,
    price2: float = 2.15,
    home1: str = "CSM Oradea",
    away1: str = "CSM Ploiesti",
    home2: str = "Oradea",
    away2: str = "CSM Ploiesti",
    market: str = "ah_+5.5",
    sport: str = "basketball",
    live: bool = False,
    state: str = "active",
    reval_status: str = "estimated",
    quotes_fresh: bool = True,
    completed_at: float | None = None,
    leg_confirmed_at: float | None = None,
    settlement: str = "unverified",
    settlement_status: str = "unknown",
    settlement_tiers: dict[str, str] | None = None,
    identity_verified: bool = False,
    identity_provisional: bool = True,
    klass: str = "provisional",
    identity_conflict: bool = False,
    identity_valid_until: float | None = None,
    start_offset: float = 3600.0,
    group_key: str = "grp-oradea-ploiesti",
    profit: float = 2.24,
) -> dict[str, Any]:
    cat = now - 2.0 if leg_confirmed_at is None else leg_confirmed_at
    comp = now - 1.5 if completed_at is None else completed_at
    req_at = now - 3.0
    ep = now - 20.0
    tiers = (
        {"completed": "unverified", "postponement": "unverified"}
        if settlement_tiers is None
        else settlement_tiers
    )
    alloc_obj = {
        "valid": True,
        "preliminary": reval_status == "estimated",
        "guarantee_safe": reval_status == "confirmed",
        "payout_basis": "matrix" if reval_status == "estimated" else "guaranteed",
        "states": [{"label": "s1", "net": 1.0}],
        "profit_pct": profit,
        "total_stake": 15.0,
        "legs": [
            {
                "bookmaker": book1,
                "fixture": fixture1,
                "market_id": "m1",
                "selection_id": "s1",
                "price": price1,
                "stake": 7.86,
            },
            {
                "bookmaker": book2,
                "fixture": fixture2,
                "market_id": "m2",
                "selection_id": "s2",
                "price": price2,
                "stake": 7.14,
            },
        ],
    }
    return {
        "key": f"arb:{fixture1}:{market}",
        "group_key": group_key,
        "live": live,
        "state": state,
        "actionable": reval_status == "confirmed",
        "actionable_until": (now + 25.0) if reval_status == "confirmed" else None,
        "manual_review_until": (now + 25.0) if reval_status == "estimated" else None,
        "active_since": ep,
        "first_seen": ep,
        "detected_at": ep,
        "profit": profit,
        "market": market,
        "label": f"{home1} - {away1}",
        "event": {
            "id": fixture1,
            "sport": sport,
            "home": home1,
            "away": away1,
            "league": "Liga Nationala",
            "start": now + start_offset,
            "live": live,
        },
        "identity_verified": identity_verified,
        "identity_provisional": identity_provisional,
        "identity_conflict": identity_conflict,
        "identity_valid_until": identity_valid_until,
        "klass": klass,
        "match_confidence": {"score": 92.0, "pairs": []} if identity_provisional else {"score": 100.0, "pairs": []},
        "settlement": settlement,
        "settlement_status": settlement_status,
        "settlement_tiers": tiers,
        "allocation": alloc_obj if reval_status == "confirmed" else None,
        "revalidation": {
            "status": reval_status,
            "guarantee_verified": reval_status == "confirmed",
            "quotes_fresh": quotes_fresh,
            "requested_at": req_at,
            "completed_at": comp,
            "episode_since": ep,
            "estimated_profit": profit if reval_status == "estimated" else None,
            "confirmed_profit": profit if reval_status == "confirmed" else None,
            "allocation": alloc_obj if reval_status == "estimated" else None,
            "legs": [
                {
                    "bookmaker": book1,
                    "fixture_id": fixture1,  # Real Lane.view() key (NOT "fixture")
                    "market_id": "m1",
                    "selection_id": "s1",
                    "price": price1,
                    "confirmed_at": cat,
                    "quote_updated_at": cat - 1.0,
                    "status": "refreshed",
                },
                {
                    "bookmaker": book2,
                    "fixture_id": fixture2,  # Real Lane.view() key (NOT "fixture")
                    "market_id": "m2",
                    "selection_id": "s2",
                    "price": price2,
                    "confirmed_at": cat,
                    "quote_updated_at": cat - 1.0,
                    "status": "refreshed",
                },
            ],
        },
        "legs": [
            {
                "bookmaker": book1,
                "fixture": fixture1,
                "market_id": "m1",
                "selection_id": "s1",
                "outcome": "home",
                "price": price1,
                "stake": 7.86 if reval_status == "confirmed" else None,
                "home": home1,
                "away": away1,
                "sport": sport,
                "match_url": f"https://www.ifortuna.sk/stavkovanie/event/{fixture1}",
            },
            {
                "bookmaker": book2,
                "fixture": fixture2,
                "market_id": "m2",
                "selection_id": "s2",
                "outcome": "away",
                "price": price2,
                "stake": 7.14 if reval_status == "confirmed" else None,
                "home": home2,
                "away": away2,
                "sport": sport,
                "match_url": f"https://www.nike.sk/tipovanie/zapas/{fixture2}",
            },
        ],
    }


def _make_pilot_opp(
    *,
    opp_id: str = "r27f-1",
    sport: str = "basketball",
    market: str = "ah_+5.5",
    price1: str = "2.15",
    price2: str = "2.10",
    home: str = "CSM Oradea",
    away: str = "CSM Ploiesti",
    leg1_home: str = "CSM Oradea",
    leg1_away: str = "CSM Ploiesti",
    leg2_home: str = "CSM Oradea",
    leg2_away: str = "CSM Ploiesti",
    leg1_outcome: str = "home",
    leg2_outcome: str = "away",
    leg1_semantics: dict[str, Any] | None = None,
    leg2_semantics: dict[str, Any] | None = None,
    leg1_confirmed_at: float | None = T0 - 2.0,
    leg2_confirmed_at: float | None = T0 - 2.0,
    identity_verified: bool = True,
    identity_status: str = "verified",
    identity_conflict: bool = False,
    settlement: str | None = "verified",
    settlement_status: str | None = "compatible",
    settlement_completed: str | None = "verified",
    settlement_tiers: dict[str, Any] | None = None,
    is_live: bool = False,
    event_start_at: float | None = T0 + 3600.0,
    telegram_alertable: bool = True,
    group_key: str | None = None,
) -> PilotOpportunity:
    return PilotOpportunity(
        opportunity_id=opp_id,
        sport=sport,
        market=market,
        home=home,
        away=away,
        match_name=f"{home} - {away}",
        detected_at=T0 - 10.0,
        event_start_at=event_start_at,
        is_live=is_live,
        settlement=settlement,
        settlement_status=settlement_status,
        settlement_completed=settlement_completed,
        settlement_tiers=settlement_tiers,
        identity_verified=identity_verified,
        identity_status=identity_status,
        identity_conflict=identity_conflict,
        legs=(
            PilotLegInput(
                bookmaker=PILOT_LEG1_BOOKMAKER,
                price=price1,
                outcome=leg1_outcome,
                fixture="111",
                market_id="m1",
                selection_id="s1",
                confirmed_at=leg1_confirmed_at,
                event_start_at=event_start_at,
                home=leg1_home,
                away=leg1_away,
                sport=sport,
                semantics=leg1_semantics,
                match_url="https://www.ifortuna.sk/stavkovanie/event/111?filter=all&tab=offer",
            ),
            PilotLegInput(
                bookmaker=PILOT_LEG2_BOOKMAKER,
                price=price2,
                outcome=leg2_outcome,
                fixture="222",
                market_id="m2",
                selection_id="s2",
                confirmed_at=leg2_confirmed_at,
                event_start_at=event_start_at,
                home=leg2_home,
                away=leg2_away,
                sport=sport,
                semantics=leg2_semantics,
                match_url="https://www.nike.sk/tipovanie/zapas/222",
            ),
        ),
        extra={
            "profit": 2.24,
            "klass": "provisional" if not identity_verified else "confirmed",
            "group_key": group_key or opp_id,
            "telegram_alertable": telegram_alertable,
        },
    )


def _build_engine(
    tmp: Path,
    *,
    live_mode: bool = False,
    allow_unverified_pilot: bool = False,
    prep_odds1: str | None = None,
    prep_odds2: str | None = None,
) -> tuple[PilotStore, PilotEngine, MockPilotAdapter, MockPilotAdapter]:
    env = {PHASE_B_LIVE_EXECUTION_ENV: "1"} if live_mode else {}
    store = PilotStore(tmp / "pilot.sqlite3", env=env, clock=lambda: T0)
    journal = ExecutionJournal(tmp / "journal.sqlite3")
    audit = PilotAuditStore(tmp / "audit")
    ks = KillSwitch(sentinel_file=tmp / "kill.flag")
    for bm in (PILOT_LEG1_BOOKMAKER, PILOT_LEG2_BOOKMAKER):
        store.update_session_state(
            bm,
            SessionHealthResult(
                bookmaker=bm,
                status=PilotSessionStatus.LOGGED_IN,
                logged_in=True,
                checked_at=T0,
                balance_minor=50_000,
            ),
            now_ts=T0,
        )
    if live_mode:
        store.update_config(
            {
                "mode": "live",
                "max_stake_eur": 15,
                "allow_unverified_pilot": allow_unverified_pilot,
            },
            now_ts=T0,
            env=env,
        )
    else:
        store.update_config(
            {
                "mode": "dry_run",
                "max_stake_eur": 15,
                "allow_unverified_pilot": allow_unverified_pilot,
            },
            now_ts=T0,
            env=env,
        )
    f_ad = MockPilotAdapter(
        PILOT_LEG1_BOOKMAKER,
        prepare_status=PrepareStatus.READY,
        prepare_odds=Decimal(prep_odds1) if prep_odds1 is not None else None,
        submit_status=PilotSubmitStatus.ACCEPTED if live_mode else PilotSubmitStatus.DRY_RUN_STOPPED,
    )
    n_ad = MockPilotAdapter(
        PILOT_LEG2_BOOKMAKER,
        prepare_status=PrepareStatus.READY,
        prepare_odds=Decimal(prep_odds2) if prep_odds2 is not None else None,
        submit_status=PilotSubmitStatus.ACCEPTED if live_mode else PilotSubmitStatus.DRY_RUN_STOPPED,
    )
    engine = PilotEngine(
        store=store,
        journal=journal,
        audit_store=audit,
        fortuna_adapter=f_ad,
        nike_adapter=n_ad,
        kill_switch=ks,
        env=env,
        clock=lambda: T0,
    )
    return store, engine, f_ad, n_ad


class TestBridgeFixtureIdAndAlertable(unittest.TestCase):
    def test_fixture_id_mismatch_rejects_pair_without_cross_leg_leak(self) -> None:
        raw = _dispatch_row(now=T0, leg_confirmed_at=T0 - 4.0)
        self.assertTrue(all(l.confirmed_at == T0 - 1 for l in
                            arb_opp_to_pilot_opportunity(raw, now_ts=T0).legs))
        # Mismatch second leg's fixture_id so the pair must lose its timestamps.
        raw["revalidation"]["legs"][1]["fixture_id"] = "fx-other"
        opp = arb_opp_to_pilot_opportunity(raw, now_ts=T0)
        self.assertIsNotNone(opp)
        assert opp is not None
        self.assertIsNone(opp.legs[0].confirmed_at)
        self.assertIsNone(opp.legs[1].confirmed_at)
        self.assertEqual(opp.extra["group_key"], "grp-oradea-ploiesti")
        self.assertEqual(opp.extra["klass"], "provisional")
        self.assertEqual(opp.extra["profit"], 2.24)

    def test_lane_view_alertable_true_and_rejections_false(self) -> None:
        good = _lane_view_opp(now=T0)
        opp_good = arb_opp_to_pilot_opportunity(good, now_ts=T0)
        self.assertIsNotNone(opp_good)
        assert opp_good is not None
        self.assertTrue(opp_good.extra["telegram_alertable"])

        # Explicit False flag respected even on otherwise alertable row.
        explicit_false = _lane_view_opp(now=T0)
        explicit_false["telegram_alertable"] = False
        self.assertFalse(arb_opp_to_pilot_opportunity(explicit_false, now_ts=T0).extra["telegram_alertable"])

        # Live, started, stale, incompatible, conflict, expired, bad manual_axes -> False
        cases = [
            _lane_view_opp(now=T0, live=True),
            _lane_view_opp(now=T0, start_offset=-10.0),
            _lane_view_opp(now=T0, completed_at=T0 - 60.0, leg_confirmed_at=T0 - 60.0),
            _lane_view_opp(
                now=T0,
                settlement="incompatible",
                settlement_status="incompatible",
                settlement_tiers={"completed": "incompatible", "postponement": "unverified"},
            ),
            _lane_view_opp(now=T0, identity_conflict=True),
            _lane_view_opp(now=T0, state="expired"),
            _lane_view_opp(
                now=T0,
                settlement="weird",
                settlement_status="weird",
                settlement_tiers={"completed": "unknown", "postponement": "unknown"},
            ),
        ]
        for idx, raw in enumerate(cases):
            with self.subTest(case=idx):
                opp = arb_opp_to_pilot_opportunity(raw, now_ts=T0)
                self.assertIsNotNone(opp)
                assert opp is not None
                self.assertFalse(opp.extra["telegram_alertable"])

        # Explicit True cannot override hard blocks OR missing/stale freshness on compact dicts.
        compact_bad_cases = [
            {
                "key": "c-bad-live",
                "live": True,
                "market": "ah_+5.5",
                "telegram_alertable": True,
                "legs": good["legs"],
                "event": good["event"],
            },
            {
                "key": "c-bad-stale-spoof",
                "market": "ah_+5.5",
                "telegram_alertable": True,
                "event": {"sport": "basketball", "home": "A", "away": "B", "start": T0 + 3600.0},
                "revalidation": {
                    "status": "estimated",
                    "quotes_fresh": False,
                    "estimated_profit": 2.24,
                    "completed_at": T0 - 2.0,
                    "legs": good["revalidation"]["legs"],
                },
                "legs": good["legs"],
            },
            {
                "key": "c-bad-no-start",
                "market": "ah_+5.5",
                "event": {"sport": "basketball", "home": "A", "away": "B"},
                "revalidation": {
                    "status": "estimated",
                    "quotes_fresh": True,
                    "estimated_profit": 2.24,
                    "completed_at": T0 - 2.0,
                    "legs": good["revalidation"]["legs"],
                },
                "legs": good["legs"],
            },
            {
                "key": "c-bad-no-completed",
                "market": "ah_+5.5",
                "event": {"sport": "basketball", "home": "A", "away": "B", "start": T0 + 3600.0},
                "revalidation": {
                    "status": "estimated",
                    "quotes_fresh": True,
                    "estimated_profit": 2.24,
                    "legs": good["revalidation"]["legs"],
                },
                "legs": good["legs"],
            },
            {
                "key": "c-bad-event-incomp",
                "market": "ah_+5.5",
                "event": {"sport": "basketball", "home": "A", "away": "B", "start": T0 + 3600.0, "settlement_status": "incompatible"},
                "revalidation": {
                    "status": "estimated",
                    "quotes_fresh": True,
                    "estimated_profit": 2.24,
                    "completed_at": T0 - 2.0,
                    "legs": good["revalidation"]["legs"],
                },
                "legs": good["legs"],
            },
            {
                "key": "c-bad-stale-leg",
                "market": "ah_+5.5",
                "event": {"sport": "basketball", "home": "A", "away": "B", "start": T0 + 3600.0},
                "revalidation": {
                    "status": "estimated",
                    "quotes_fresh": True,
                    "estimated_profit": 2.24,
                    "completed_at": T0 - 2.0,
                    "legs": [{**lg, "confirmed_at": T0 - 60.0} for lg in good["revalidation"]["legs"]],
                },
                "legs": good["legs"],
            },
        ]
        for idx, cb in enumerate(compact_bad_cases):
            with self.subTest(compact_bad=cb["key"], idx=idx):
                self.assertFalse(arb_opp_to_pilot_opportunity(cb, now_ts=T0).extra["telegram_alertable"])

        # Compact dict missing Lane.view() envelope fields allows fresh revalidation fallback.
        compact_ok = {
            "key": "c-ok",
            "market": "ah_+5.5",
            "event": {"sport": "basketball", "home": "A", "away": "B", "start": T0 + 3600.0},
            "revalidation": {
                "status": "estimated",
                "quotes_fresh": True,
                "estimated_profit": 2.24,
                "completed_at": T0 - 2.0,
                "legs": good["revalidation"]["legs"],
            },
            "legs": good["legs"],
        }
        self.assertTrue(arb_opp_to_pilot_opportunity(compact_ok, now_ts=T0).extra["telegram_alertable"])


class TestTelegramParityDryRunAndLiveIsolation(unittest.TestCase):
    def test_parity_requires_dry_run_true(self) -> None:
        opp = _make_pilot_opp()
        with self.assertRaises(ValueError):
            PilotGate.evaluate(
                opp,
                allow_unverified_pilot=False,
                max_stake_eur=15,
                now_ts=T0,
                dry_run=False,
                dry_run_telegram_parity=True,
            )

    def test_real_blocked_alerts_pass_dry_run_and_record_skip_reasons(self) -> None:
        # 1-3: identity_team_mismatch real pairs
        team_cases = [
            ("CSM Oradea", "CSM Ploiesti", "Oradea", "CSM Ploiesti"),
            ("Achel", "Leuven", "Tectum Achel", "VC Haasrode Leuven"),
            ("Piacenza", "Pordenone", "Gas Sales Piacenza", "Tinet Prata Di Pordenone"),
        ]
        for h1, a1, h2, a2 in team_cases:
            with self.subTest(pair=(h1, h2)), _tmp_root() as td:
                store, engine, _f, _n = _build_engine(Path(td), live_mode=False, allow_unverified_pilot=False)
                opp = _make_pilot_opp(
                    opp_id=f"tm-{h1}",
                    home=h1,
                    away=a1,
                    leg1_home=h1,
                    leg1_away=a1,
                    leg2_home=h2,
                    leg2_away=a2,
                    identity_verified=False,
                    identity_status="provisional",
                    settlement="unverified",
                    settlement_status="unknown",
                    settlement_completed="unverified",
                    settlement_tiers={"completed": "unverified", "postponement": "unverified"},
                )
                gate = PilotGate.evaluate(
                    opp, allow_unverified_pilot=False, max_stake_eur=15, now_ts=T0, dry_run=True, dry_run_telegram_parity=True
                )
                self.assertTrue(gate.allowed, gate.blocks)
                self.assertEqual(
                    gate.live_would_skip_reasons,
                    ("identity_team_mismatch", "identity_unverified", "settlement_unverified"),
                )
                res = engine.execute_opportunity(opp, now_ts=T0)
                self.assertTrue(res.allowed, res.blocks)
                self.assertEqual(res.status, PilotAttemptStatus.DRY_RUN_COMPLETE)
                self.assertEqual(
                    res.live_would_skip_reasons,
                    ("identity_team_mismatch", "identity_unverified", "settlement_unverified"),
                )
                row = store.get_attempt(res.attempt_id)
                assert row is not None
                meta = json.loads(row["meta_json"])
                self.assertEqual(meta["live_would_skip_reasons"], list(res.live_would_skip_reasons))
                summary = json.loads((Path(res.audit_dir) / "attempt.json").read_text(encoding="utf-8"))
                self.assertEqual(summary["live_would_skip_reasons"], list(res.live_would_skip_reasons))
                engine.journal.close()
                store.close()

        # 4: whole-euro non-positive <= 15 EUR but implied ROI > 0 (both w_cents < 0 and w_cents == 0 at ~2.23%)
        self.assertIsNone(solve_whole_euro_pilot_stakes("1.50", "3.21", max_stake_eur=15))
        reh_zero = solve_dry_run_rehearsal_stakes("1.50", "3.21", max_stake_eur=15)
        self.assertEqual(reh_zero, (200, 100, 0, Decimal("2.2292")))
        self.assertIsNone(solve_whole_euro_pilot_stakes("1.33", "4.33", max_stake_eur=15))
        rehearsal = solve_dry_run_rehearsal_stakes("1.33", "4.33", max_stake_eur=15)
        self.assertIsNotNone(rehearsal)
        assert rehearsal is not None
        self.assertEqual(rehearsal, (1000, 300, -1, Decimal("1.7473")))
        self.assertLess(rehearsal[2], 0)
        self.assertLessEqual(rehearsal[0] + rehearsal[1], 1500)

        with _tmp_root() as td:
            store, engine, _f, _n = _build_engine(
                Path(td), live_mode=False, allow_unverified_pilot=False, prep_odds1="1.33", prep_odds2="4.33"
            )
            opp_ah = _make_pilot_opp(
                opp_id="ah-224",
                home="FC Saint-Paul en Jarez",
                away="Troyes",
                leg1_home="FC Saint-Paul en Jarez",
                leg1_away="Troyes",
                leg2_home="FC Saint-Paul en Jarez",
                leg2_away="Troyes",
                market="ah_+5.5",
                price1="1.33",
                price2="4.33",
                identity_verified=True,
                identity_status="verified",
                settlement="verified",
                settlement_status="compatible",
                settlement_completed="verified",
            )
            res = engine.execute_opportunity(opp_ah, now_ts=T0)
            self.assertTrue(res.allowed, res.blocks)
            self.assertEqual(res.status, PilotAttemptStatus.DRY_RUN_COMPLETE)
            self.assertEqual(res.live_would_skip_reasons, ("no_profitable_whole_euro_allocation",))
            row = store.get_attempt(res.attempt_id)
            assert row is not None
            self.assertEqual(
                json.loads(row["meta_json"])["live_would_skip_reasons"],
                ["no_profitable_whole_euro_allocation"],
            )
            summary = json.loads((Path(res.audit_dir) / "attempt.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["live_would_skip_reasons"], ["no_profitable_whole_euro_allocation"])
            # Confirm pre_submit_barrier recorded dry_run_rehearsal_barrier=True
            timeline = [
                json.loads(ln)
                for ln in (Path(res.audit_dir) / "timeline.jsonl").read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]
            barrier_steps = [s for s in timeline if s.get("action") == "pre_submit_barrier" and s.get("outcome") == "passed"]
            self.assertEqual(len(barrier_steps), 1)
            self.assertTrue(barrier_steps[0]["meta"].get("dry_run_rehearsal_barrier"))
            engine.journal.close()
            store.close()

        # 5: ah_+5.0~ah_+4.5 +2.60% cross-line middle hedge (raw settlement unverified/unknown)
        with _tmp_root() as td:
            store, engine, _f, _n = _build_engine(Path(td), live_mode=False, allow_unverified_pilot=False)
            opp_cross = _make_pilot_opp(
                opp_id="ah-cross",
                market="ah_+5.0~ah_+4.5",
                price1="2.05",
                price2="2.06",
                leg1_semantics={"family": "ah", "way": 2, "ot": True, "line": "5.0"},
                leg2_semantics={"family": "ah", "way": 2, "ot": True, "line": "4.5"},
                settlement="unverified",
                settlement_status="unknown",
                settlement_completed="unverified",
                settlement_tiers={"completed": "unverified", "postponement": "unverified"},
            )
            res = engine.execute_opportunity(opp_cross, now_ts=T0)
            self.assertTrue(res.allowed, res.blocks)
            self.assertEqual(res.status, PilotAttemptStatus.DRY_RUN_COMPLETE)
            self.assertIn("non_exhaustive_market_partition", res.live_would_skip_reasons)
            self.assertIn("settlement_incompatible", res.live_would_skip_reasons)
            self.assertIn("settlement_unverified", res.live_would_skip_reasons)
            row = store.get_attempt(res.attempt_id)
            assert row is not None
            self.assertEqual(json.loads(row["meta_json"])["live_would_skip_reasons"], list(res.live_would_skip_reasons))
            engine.journal.close()
            store.close()

    def test_rehearsal_barrier_aborts_when_live_implied_roi_turns_non_positive(self) -> None:
        with _tmp_root() as td:
            store, engine, _f, _n = _build_engine(
                Path(td), live_mode=False, allow_unverified_pilot=False, prep_odds1="1.30", prep_odds2="4.00"
            )
            opp_ah = _make_pilot_opp(opp_id="ah-drop", market="ah_+5.5", price1="1.33", price2="4.33")
            res = engine.execute_opportunity(opp_ah, now_ts=T0)
            self.assertTrue(res.allowed)
            self.assertEqual(res.status, PilotAttemptStatus.ABORTED)
            self.assertIn("no_profitable_whole_euro_allocation", res.live_would_skip_reasons)
            engine.journal.close()
            store.close()

    def test_first_leg_price_drop_erases_profit_at_barrier(self) -> None:
        with _tmp_root() as td:
            store, engine, _f, _n = _build_engine(
                Path(td), live_mode=False, allow_unverified_pilot=False, prep_odds1="1.30", prep_odds2="4.33"
            )
            try:
                opp = _make_pilot_opp(opp_id="first-drop", market="ah_+5.5", price1="1.33", price2="4.33")
                res = engine.execute_opportunity(opp, now_ts=T0)
                self.assertEqual(res.status, PilotAttemptStatus.ABORTED)
                self.assertEqual(res.reason, "leg1_live_odds_shift_non_positive")
            finally:
                engine.journal.close()
                store.close()

    def test_live_mode_fails_closed_with_identical_blocks(self) -> None:
        live_cases = [
            (
                _make_pilot_opp(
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
                _make_pilot_opp(
                    opp_id="live-ah-neg",
                    market="ah_+5.5",
                    price1="1.33",
                    price2="4.00",
                ),
                "post_rounding_roi_below_floor",
            ),
            (
                _make_pilot_opp(
                    opp_id="live-cross",
                    market="ah_+5.0~ah_+4.5",
                    leg1_semantics={"family": "ah", "way": 2, "ot": True, "line": "5.0"},
                    leg2_semantics={"family": "ah", "way": 2, "ot": True, "line": "4.5"},
                    settlement="unverified",
                    settlement_status="unknown",
                    settlement_completed="unverified",
                ),
                "non_exhaustive_market_partition",
            ),
        ]
        for opp, expected_block in live_cases:
            with self.subTest(opp=opp.opportunity_id), _tmp_root() as td:
                gate = PilotGate.evaluate(opp, allow_unverified_pilot=False, max_stake_eur=25, now_ts=T0, dry_run=False, live_bp=100)
                self.assertFalse(gate.allowed)
                self.assertIn(expected_block, gate.blocks)
                self.assertEqual(gate.live_would_skip_reasons, ())

                store, engine, f_ad, n_ad = _build_engine(Path(td), live_mode=True, allow_unverified_pilot=False)
                from .tests_pilot_engine import _test_ledger
                ledger, engine.ledger_bridge = _test_ledger(Path(td),lambda:T0)
                self.addCleanup(ledger.close)
                res = engine.execute_opportunity(opp, now_ts=T0)
                self.assertFalse(res.allowed)
                self.assertIn(expected_block, res.blocks)
                self.assertEqual(res.live_would_skip_reasons, ())
                self.assertEqual(len(f_ad.submit_calls), 0)
                self.assertEqual(len(n_ad.submit_calls), 0)
                engine.journal.close()
                store.close()

    def test_hard_blocks_stay_blocked_even_with_telegram_parity(self) -> None:
        hard_cases = [
            (_make_pilot_opp(identity_conflict=True), "identity_conflict"),
            (
                _make_pilot_opp(leg1_home="Slovan Bratislava", leg1_away="Spartak Trnava", leg2_home="Slovan Bratislava U21", leg2_away="Spartak Trnava"),
                "identity_squad_class_mismatch",
            ),
            (
                _make_pilot_opp(
                    home="Oradea U21",
                    away="CSM Ploiesti",
                    leg1_home="CSM Oradea",
                    leg1_away="CSM Ploiesti",
                    leg2_home="Oradea",
                    leg2_away="CSM Ploiesti",
                ),
                "identity_squad_class_mismatch",
            ),
            (_make_pilot_opp(market="ah_+5.0~ah_+4.5", leg1_outcome="home", leg2_outcome="home"), "same_outcome_not_hedge"),
            (_make_pilot_opp(sport="soccer", market="h2h"), "three_way_market_not_exhaustive"),
            (_make_pilot_opp(settlement_status="incompatible", settlement="incompatible"), "settlement_incompatible"),
            (_make_pilot_opp(market="crossot_home"), "settlement_incompatible"),
            (
                _make_pilot_opp(
                    market="ah_+5.0~ah_+4.5",
                    leg1_semantics={"family": "ah", "way": 2, "ot": True, "line": "5.0"},
                    leg2_semantics={"family": "ah", "way": 2, "ot": False, "line": "4.5"},
                    settlement="unverified",
                    settlement_status="unknown",
                    settlement_completed="unverified",
                ),
                "settlement_incompatible",
            ),
            (_make_pilot_opp(leg1_confirmed_at=T0 - 45.0), "freshness_stale"),
            (_make_pilot_opp(is_live=True), "live_not_allowed"),
            (_make_pilot_opp(event_start_at=T0 - 1.0), "event_already_started"),
        ]
        for idx, (opp, expected_block) in enumerate(hard_cases):
            with self.subTest(idx=idx, block=expected_block):
                gate = PilotGate.evaluate(
                    opp,
                    allow_unverified_pilot=False,
                    max_stake_eur=15,
                    now_ts=T0,
                    dry_run=True,
                    dry_run_telegram_parity=True,
                )
                self.assertFalse(gate.allowed, f"Expected hard block {expected_block} for case {idx}")
                self.assertIn(expected_block, gate.blocks)


class _StubEngine:
    def _micro_grant(self):
        return None  # historical dispatcher snapshots without a broker

    def __init__(self, mode: str = "dry_run") -> None:
        from .live_policy import default_policy
        from types import SimpleNamespace
        self.store = SimpleNamespace(live_policy=default_policy)
        self.mode = mode
        self.executed: list[tuple[str, float]] = []
        self.skips: list[dict[str, Any]] = []

    def get_status(self, *, now_ts: float | None = None) -> dict[str, Any]:
        del now_ts
        return {"mode": self.mode, "enabled_books":["FortunaSK","NikeSK"], "active_hours": {"enabled": False, "in_window": True}}

    def execute_opportunity(self, opp: PilotOpportunity, *, now_ts: float | None = None,
                            record_active_hours_skip: bool = True, expected_mode=None,
                            dispatch_claim=None, dispatch_stopped=None) -> PilotAttemptResult:
        assert expected_mode == self.mode
        assert dispatch_stopped() is False
        assert dispatch_claim is None or dispatch_claim(now_ts)
        self.executed.append((opp.opportunity_id, float(now_ts or 0.0)))
        return PilotAttemptResult(
            attempt_id=f"att-{len(self.executed)}",
            execution_id=f"exec-{len(self.executed)}",
            mode="LIVE" if self.mode == "live" else "DRY_RUN",
            status=PilotAttemptStatus.DRY_RUN_COMPLETE if self.mode == "dry_run" else PilotAttemptStatus.HEDGED,
            execution_state=None,
            allowed=True,
        )

    def record_skip(self, **kwargs: Any) -> dict[str, Any]:
        self.skips.append(kwargs)
        return kwargs


def _dispatch_row(**kw):
    from .tests_r38_receipts import synthetic_pair
    return synthetic_pair(_lane_view_opp(**kw), kw["now"] - 1)


class TestDispatcherCooldownAndSkipRetention(unittest.TestCase):
    def test_reserved_dry_run_defer_throttles_retries_without_300s_dedup(self) -> None:
        for reason in ("single_flight_busy", "cpu_psi_guard", "mem_guard"):
            with self.subTest(reason=reason):
                eng = _StubEngine()
                disp = PilotArbDispatcher(eng, skip_dedup_sec=0.0, dry_run_match_spacing_sec=0.0)
                opp = _dispatch_row(now=T0, fixture1="101", fixture2="201", group_key="grp-A", profit=3.0)
                from unittest.mock import patch
                deferred = PilotAttemptResult(
                    attempt_id="reserved", execution_id="exec", mode="DRY_RUN",
                    status=PilotAttemptStatus.ABORTED, execution_state=None, allowed=False, blocks=(reason,),
                )
                with patch.object(eng, "execute_opportunity", return_value=deferred):
                    self.assertIs(disp.process_batch([opp], now_ts=T0), deferred)
                self.assertIsNone(disp.process_batch([opp], now_ts=T0 + 1))
                self.assertEqual(eng.skips[-1]["reason_code"], "cooldown_active")
                self.assertIsNone(disp.process_batch([opp], now_ts=T0 + 5))
                self.assertTrue(disp.process_batch([opp], now_ts=T0 + 31).allowed)

    def test_dry_run_30s_cooldown_and_300s_opp_dedup(self) -> None:
        eng = _StubEngine(mode="dry_run")
        disp = PilotArbDispatcher(eng, skip_dedup_sec=0.0, dry_run_match_spacing_sec=0.0)
        opp_a = _dispatch_row(now=T0, fixture1="101", fixture2="201", group_key="grp-A", profit=3.0)
        opp_b = _dispatch_row(now=T0, fixture1="102", fixture2="202", group_key="grp-B", profit=2.5)

        res1 = disp.process_batch([opp_a, opp_b], now_ts=T0)
        self.assertIsNotNone(res1)
        self.assertEqual([e[0] for e in eng.executed], ["arb:101:ah_+5.5"])

        # 2s later: blocked by 30s DRY-RUN inter-attempt cooldown
        self.assertIsNone(disp.process_batch([opp_b], now_ts=T0 + 2.0))
        self.assertEqual(eng.skips[-1]["reason_code"], "cooldown_active")

        # 31s later: cooldown expired; opp_a skipped by 300s dedup -> proceeds to opp_b!
        res2 = disp.process_batch([opp_a, opp_b], now_ts=T0 + 31.0)
        self.assertIsNotNone(res2)
        self.assertEqual([e[0] for e in eng.executed], ["arb:101:ah_+5.5", "arb:102:ah_+5.5"])
        self.assertTrue(any(s["reason_code"] == "dry_run_opp_cooldown" for s in eng.skips))

        # 338s later: opp_a dedup expired -> runs again!
        res3 = disp.process_batch([opp_a], now_ts=T0 + 338.0)
        self.assertIsNotNone(res3)
        self.assertEqual(eng.executed[-1][0], "arb:101:ah_+5.5")

    def test_live_distinct_opportunities_no_dispatch_cooldown(self) -> None:
        eng = _StubEngine(mode="live")
        disp = PilotArbDispatcher(eng, skip_dedup_sec=0.0)
        def dispatch(t):
            row = _dispatch_row(now=t, fixture1="101", fixture2="201", group_key="grp-A",
                                 identity_verified=True, identity_provisional=False, klass="confirmed",
                                 settlement="verified", settlement_status="compatible",
                                 settlement_tiers={"completed": "verified", "postponement": "verified"},
                                 reval_status="confirmed")
            row["key"] = f"opp-{t}"
            row["publication_verified"] = True
            row["revalidation"]["pilot"] = True
            return disp.process_batch([row], now_ts=t, is_current=lambda key: key == row["key"])

        self.assertIsNotNone(dispatch(T0))
        self.assertIsNotNone(dispatch(T0 + 0.1))
        self.assertEqual(len(eng.executed), 2)

    def test_pilot_skips_retains_50_rows_while_default_read_is_10(self) -> None:
        with _tmp_root() as td:
            db = Path(td) / "pilot.sqlite3"
            store = PilotStore(db, clock=lambda: T0)
            for i in range(65):
                store.record_skip(
                    opportunity_key=f"opp-{i}",
                    match_name=f"Team {i} - Team {i+1}",
                    reason_code="freshness_stale",
                    reason_label_sk="Stale",
                    detail=f"d-{i}",
                    skipped_at=T0 + i,
                )
            self.assertEqual(len(store.get_recent_skips()), 10)
            store.close()
            import contextlib
            with contextlib.closing(sqlite3.connect(str(db))) as conn:
                count = conn.execute("SELECT COUNT(*) FROM pilot_skips").fetchone()[0]
            self.assertEqual(count, 50)

    def test_native_leg_event_name_passed_for_non_dry_only_pair_under_parity(self) -> None:
        # FortunaSK x NikeSK (dry_only_pair=False) with identity_team_mismatch DRY-RUN parity
        # must pass each bookmaker's own native event_name to prepare_leg (not canonical match_name).
        with _tmp_root() as td:
            store, eng, fa, na = _build_engine(Path(td), live_mode=False, allow_unverified_pilot=True)
            try:
                base = _make_pilot_opp(
                    home="Piacenza",
                    away="Pordenone",
                    leg1_home="Piacenza",
                    leg1_away="Pordenone",
                    leg2_home="Piacenza",
                    leg2_away="Tinet Prata Di Pordenone",
                    identity_verified=False,
                    identity_status="provisional",
                    settlement="unverified",
                    settlement_status="unknown",
                    settlement_completed="unverified",
                )
                l1 = base.legs[0].__class__(**{**base.legs[0].__dict__, "event_name": "Piacenza - Pordenone"})
                l2 = base.legs[1].__class__(**{**base.legs[1].__dict__, "event_name": "Piacenza – Tinet Prata Di Pordenone"})
                opp = base.__class__(**{**base.__dict__, "legs": (l1, l2)})
                res = eng.execute_opportunity(opp, now_ts=T0)
                self.assertEqual(res.status, PilotAttemptStatus.DRY_RUN_COMPLETE)
                self.assertEqual(fa.prepare_calls[0].match_name, "Piacenza - Pordenone")
                self.assertEqual(na.prepare_calls[0].match_name, "Piacenza – Tinet Prata Di Pordenone")
                self.assertIn("identity_team_mismatch", res.live_would_skip_reasons)
            finally:
                eng.journal.close()
                store.close()


if __name__ == "__main__":
    unittest.main()
