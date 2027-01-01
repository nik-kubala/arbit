"""Tests for R32 P1-2: < 15 s prematch pre-kickoff guard across DRY-RUN and LIVE."""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from surebet.execution import ExecutionJournal, KillSwitch, PHASE_B_LIVE_EXECUTION_ENV
from surebet.execution.pilot_audit import PilotAuditStore
from surebet.execution.pilot_contracts import (
    MockPilotAdapter,
    PILOT_BOOKMAKERS,
    PILOT_KICKOFF_TOO_CLOSE_SKIP_REASON,
    PILOT_LEG1_BOOKMAKER,
    PILOT_LEG2_BOOKMAKER,
    PILOT_PRE_KICKOFF_GUARD_SEC,
    PilotLegInput,
    PilotOpportunity,
    PilotSessionStatus,
    SessionHealthResult,
)
from surebet.execution.pilot_engine import PilotEngine, PilotGate
from surebet.execution.pilot_exec_bridge import (
    PilotArbDispatcher,
    SKIP_REASON_LABELS_SK,
    classify_skip_reason,
)
from surebet.execution.pilot_store import PilotStore
from surebet.execution.policy import BRATISLAVA_TZ

T0 = datetime(2026, 12, 20, 14, 0, 0, tzinfo=BRATISLAVA_TZ).timestamp()


def _make_opp(
    *,
    opp_id: str = "opp-kickoff",
    ev_start: float = T0 + 3600.0,
    leg1_start: float | None = None,
    leg2_start: float | None = None,
) -> PilotOpportunity:
    cat = T0 - 2.0
    det = T0 - 5.0
    return PilotOpportunity(
        opportunity_id=opp_id,
        sport="soccer",
        market="totals_2.5",
        home="Slovan Bratislava",
        away="Spartak Trnava",
        event_start_at=ev_start,
        detected_at=det,
        identity_verified=True,
        identity_status="verified",
        identity_conflict=False,
        settlement="verified",
        settlement_status="compatible",
        settlement_completed="verified",
        settlement_tiers={"completed": "verified", "postponement": "verified"},
        legs=(
            PilotLegInput(
                bookmaker=PILOT_LEG1_BOOKMAKER,
                price="2.10",
                outcome="over",
                fixture=f"fx-{opp_id}-1",
                market_id=f"mk-{opp_id}-1",
                selection_id=f"sl-{opp_id}-1",
                confirmed_at=cat,
                observed_at=cat,
                sport="soccer",
                home="Slovan Bratislava",
                away="Spartak Trnava",
                event_name="Slovan Bratislava - Spartak Trnava",
                match_url=f"https://example.invalid/{PILOT_LEG1_BOOKMAKER}/{opp_id}",
                event_start_at=ev_start if leg1_start is None else leg1_start,
                storno_verified=True,
                storno_activated=True,
            ),
            PilotLegInput(
                bookmaker=PILOT_LEG2_BOOKMAKER,
                price="2.10",
                outcome="under",
                fixture=f"fx-{opp_id}-2",
                market_id=f"mk-{opp_id}-2",
                selection_id=f"sl-{opp_id}-2",
                confirmed_at=cat,
                observed_at=cat,
                sport="soccer",
                home="Slovan Bratislava",
                away="Spartak Trnava",
                event_name="Slovan Bratislava - Spartak Trnava",
                match_url=f"https://example.invalid/{PILOT_LEG2_BOOKMAKER}/{opp_id}",
                event_start_at=ev_start if leg2_start is None else leg2_start,
                storno_verified=False,
                storno_activated=False,
            ),
        ),
    )


def _raw_arb_opp(*, opp_id: str, ev_start: float) -> dict:
    cat = T0 - 2.0
    return {
        "key": opp_id,
        "sport": "soccer",
        "market": "totals_2.5",
        "home": "Slovan Bratislava",
        "away": "Spartak Trnava",
        "profit": 4.76,
        "event": {
            "id": f"ev-{opp_id}",
            "sport": "soccer",
            "home": "Slovan Bratislava",
            "away": "Spartak Trnava",
            "start": ev_start,
        },
        "detected_at": T0 - 5.0,
        "identity_verified": True,
        "identity_status": "verified",
        "settlement": "verified",
        "settlement_status": "compatible",
        "settlement_tiers": {"completed": "verified", "postponement": "verified"},
        "legs": [
            {
                "bookmaker": PILOT_LEG1_BOOKMAKER,
                "price": "2.10",
                "outcome": "over",
                "fixture_id": f"fx-{opp_id}-1",
                "market_id": f"mk-{opp_id}-1",
                "selection_id": f"sl-{opp_id}-1",
                "confirmed_at": cat,
                "observed_at": cat,
                "event_start_at": ev_start,
                "match_url": f"https://example.invalid/{PILOT_LEG1_BOOKMAKER}/{opp_id}",
                "home": "Slovan Bratislava",
                "away": "Spartak Trnava",
                "storno_verified": True,
                "storno_activated": True,
            },
            {
                "bookmaker": PILOT_LEG2_BOOKMAKER,
                "price": "2.10",
                "outcome": "under",
                "fixture_id": f"fx-{opp_id}-2",
                "market_id": f"mk-{opp_id}-2",
                "selection_id": f"sl-{opp_id}-2",
                "confirmed_at": cat,
                "observed_at": cat,
                "event_start_at": ev_start,
                "match_url": f"https://example.invalid/{PILOT_LEG2_BOOKMAKER}/{opp_id}",
                "home": "Slovan Bratislava",
                "away": "Spartak Trnava",
                "storno_verified": False,
                "storno_activated": False,
            },
        ],
    }


class TestR32PreKickoffGuard(unittest.TestCase):
    def test_contracts_exports_and_slovak_label(self) -> None:
        self.assertEqual(PILOT_PRE_KICKOFF_GUARD_SEC, 15.0)
        self.assertEqual(PILOT_KICKOFF_TOO_CLOSE_SKIP_REASON, "kickoff_too_close")
        expected_label = "Príliš blízko výkopu (< 15 s do štartu zápasu)"
        self.assertEqual(SKIP_REASON_LABELS_SK["kickoff_too_close"], expected_label)
        self.assertEqual(classify_skip_reason(["kickoff_too_close"]), ("kickoff_too_close", expected_label))

    def test_14_99_blocked_in_dry_run_all_matched_and_live(self) -> None:
        opp = _make_opp(ev_start=T0 + 14.99)
        dec_live = PilotGate.evaluate(
            opp,
            allow_unverified_pilot=False,
            max_stake_eur=15,
            now_ts=T0,
            dry_run=False,
        )
        self.assertFalse(dec_live.allowed)
        self.assertEqual(dec_live.blocks.count("kickoff_too_close"), 1)
        self.assertNotIn("event_already_started", dec_live.blocks)

        dec_dry = PilotGate.evaluate(
            opp,
            allow_unverified_pilot=True,
            max_stake_eur=15,
            now_ts=T0,
            dry_run=True,
            dry_run_all_matched=True,
        )
        self.assertFalse(dec_dry.allowed)
        self.assertEqual(dec_dry.blocks.count("kickoff_too_close"), 1)
        self.assertNotIn("event_already_started", dec_dry.blocks)

        dec_parity = PilotGate.evaluate(
            opp,
            allow_unverified_pilot=True,
            max_stake_eur=15,
            now_ts=T0,
            dry_run=True,
            dry_run_telegram_parity=True,
        )
        self.assertFalse(dec_parity.allowed)
        self.assertEqual(dec_parity.blocks.count("kickoff_too_close"), 1)

    def test_15_0_allowed_and_0_or_past_still_event_already_started(self) -> None:
        from .tests_live_settlement import lab_opp, lab_rules
        self.enterContext(lab_rules())
        opp_ok = lab_opp(_make_opp(ev_start=T0 + 15.0))
        for dry_run, all_matched in ((False, False), (True, True)):
            with self.subTest(dry_run=dry_run, all_matched=all_matched):
                dec = PilotGate.evaluate(
                    opp_ok,
                    allow_unverified_pilot=False,
                    max_stake_eur=15,
                    now_ts=T0,
                    dry_run=dry_run,
                    dry_run_all_matched=all_matched,
                )
                self.assertTrue(dec.allowed, dec.blocks)
                self.assertNotIn("kickoff_too_close", dec.blocks)
                self.assertNotIn("event_already_started", dec.blocks)

        for offset in (0.0, -1.0):
            with self.subTest(offset=offset):
                opp_started = _make_opp(ev_start=T0 + offset)
                dec = PilotGate.evaluate(
                    opp_started,
                    allow_unverified_pilot=False,
                    max_stake_eur=15,
                    now_ts=T0,
                    dry_run=True,
                    dry_run_all_matched=True,
                )
                self.assertFalse(dec.allowed)
                self.assertIn("event_already_started", dec.blocks)
                self.assertNotIn("kickoff_too_close", dec.blocks)

    def test_end_to_end_skip_recorded_in_pilot_skips(self) -> None:
        base = "/private/tmp" if Path("/private/tmp").is_dir() else None
        with tempfile.TemporaryDirectory(prefix="r32_kickoff_", dir=base) as tmp:
            root = Path(tmp)
            env = {PHASE_B_LIVE_EXECUTION_ENV: "0"}
            store = PilotStore(root / "pilot.db", env=env, clock=lambda: T0)
            journal = ExecutionJournal(root / "journal.db")
            audit_store = PilotAuditStore(root / "audits")
            try:
                for bk in PILOT_BOOKMAKERS:
                    store.update_session_state(
                        bk,
                        SessionHealthResult(
                            bookmaker=bk,
                            status=PilotSessionStatus.LOGGED_IN,
                            logged_in=True,
                            balance_minor=50_000,
                            checked_at=T0,
                            detail="ok",
                        ),
                        now_ts=T0,
                    )
                store.update_config({"mode": "dry_run", "max_stake_eur": 15}, now_ts=T0)
                f_ad = MockPilotAdapter(
                    PILOT_LEG1_BOOKMAKER,
                    prepare_odds=Decimal("2.10"),
                    submit_accepted_odds=Decimal("2.10"),
                    storno_activated=True,
                )
                n_ad = MockPilotAdapter(
                    PILOT_LEG2_BOOKMAKER,
                    prepare_odds=Decimal("2.10"),
                    submit_accepted_odds=Decimal("2.10"),
                )
                engine = PilotEngine(
                    store,
                    journal,
                    audit_store,
                    fortuna_adapter=f_ad,
                    nike_adapter=n_ad,
                    kill_switch=KillSwitch(sentinel_file=root / "kill.flag"),
                    env=env,
                    clock=lambda: T0,
                )
                dispatcher = PilotArbDispatcher(
                    engine,
                    attempt_cooldown_sec=0.0,
                    skip_dedup_sec=0.0,
                    clock=lambda: T0,
                )
                from .tests_r38_receipts import synthetic_pair
                row = _raw_arb_opp(opp_id="opp-koff-1499", ev_start=T0 + 14.99)
                for leg in row["legs"]:
                    leg["fixture"] = leg["fixture_id"]
                    leg["price"] = float(leg["price"])
                res = dispatcher.process_batch(
                    [synthetic_pair(row, T0 - 1)],
                    now_ts=T0,
                )
                self.assertIsNone(res)
                skips = store.get_recent_skips()
                self.assertEqual(len(skips), 1)
                self.assertEqual(skips[0]["opportunity_key"], "opp-koff-1499")
                self.assertEqual(skips[0]["reason_code"], "kickoff_too_close")
                self.assertEqual(
                    skips[0]["reason_label_sk"],
                    "Príliš blízko výkopu (< 15 s do štartu zápasu)",
                )
                self.assertEqual(f_ad.prepare_calls, [])
                self.assertEqual(n_ad.prepare_calls, [])
            finally:
                journal.close()
                store.close()


if __name__ == "__main__":
    unittest.main()
