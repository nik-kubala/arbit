"""Offline test suite for `surebet.execution.pilot_ledger.PilotLedgerBridge`.

Runs against real SQLite BetTracker v2 `Ledger` databases in private temp dirs
(macOS `/private/tmp`-safe) and verifies `bettracker_journal.verify(db)` plus
exact Fraction capital/stake/hold conservation after every transition.
Zero network calls, zero production paths touched.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from ..inspector.bettracker import Coordinator
from ..inspector.redesign import bettracker_accounts as _bt_accounts
from ..inspector.redesign import bettracker_attribution as _bt_attr
from ..inspector.redesign import bettracker_journal as _bt_journal
from ..inspector.redesign import bettracker_receipts as _bt_receipts
from ..inspector.redesign.bettracker_schema import migrate
from ..inspector.redesign.bettracker_store import BetError, Ledger
from ..inspector.tests_bettracker_history import _cmd
from ..inspector.tests_bettracker_v2 import configure, request
from .journal import BalanceDeltaInsufficientError, ExecutionJournal, StornoConfirmationError
from .pilot_contracts import LIVE_CAPABILITIES, PilotConflictError, PilotPreconditionError
from .pilot_store import PilotStore
from .policy import AcceptedTicketRecord, LegQuote, OpenExposure
from .state_machine import ExecutionStateMachine
from . import live_policy as live, pilot_contracts, pilot_ledger
from .pilot_ledger import (
    PilotArbComplete,
    PilotLedgerBridge,
    PilotLedgerError,
    PilotLeg2Unhedged,
    PilotLegFill,
    PilotManualRequired,
    PilotStornoConfirmed,
    PilotUncertainRecord,
    canonical_bt_odds,
    deterministic_pilot_uuid4,
)

TZ = ZoneInfo("Europe/Bratislava")
T0_US = int(datetime(2026, 12, 16, 11, 0, 0, tzinfo=TZ).timestamp() * 1_000_000)


def _private_tmpdir() -> tempfile.TemporaryDirectory:
    base = "/private/tmp" if Path("/private/tmp").is_dir() else None
    return tempfile.TemporaryDirectory(dir=base)


def _db_fingerprint(db: sqlite3.Connection) -> tuple:
    tables = ("accounts", "operations", "tickets", "holds", "attempts", "events", "entries", "payments", "reviews", "commands")
    return tuple(
        tuple(tuple(r) for r in db.execute(f"SELECT * FROM {t}").fetchall())
        for t in tables
    )


def _assert_conservation(ledger: Ledger, acc_ids: list[str], label: str) -> None:
    """Verify full BetTracker v2 integrity + exact Fraction capital/stake/hold invariants."""
    with ledger.locked() as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", label
        assert db.execute("PRAGMA foreign_key_check").fetchall() == [], label
        _bt_journal.verify(db)
        for acc in acc_ids:
            raw = dict(db.execute(
                "SELECT COALESCE(SUM(cash),0) cash, COALESCE(SUM(held),0) held,"
                " COALESCE(SUM(open_cost),0) open_cost, COALESCE(SUM(turnover),0) turnover,"
                " COALESCE(SUM(settled_cost),0) settled_cost, COALESCE(SUM(pnl),0) pnl"
                " FROM entries WHERE account=?",
                (acc,),
            ).fetchone())
            eff = _bt_accounts._sums(db, acc)
            for col in ("cash", "held", "open_cost", "turnover", "settled_cost", "pnl"):
                assert raw[col] == eff[col], f"[{label}] raw!=eff {col}: {raw[col]} != {eff[col]}"

            cash_flows = db.execute(
                "SELECT COALESCE(SUM(x.cash),0) FROM entries x JOIN events e ON e.seq=x.seq"
                " WHERE x.account=? AND x.kind IN ('cash','adjust','legacy_opening')"
                " AND e.reverses IS NULL AND NOT EXISTS(SELECT 1 FROM events r WHERE r.reverses=e.seq)",
                (acc,),
            ).fetchone()[0]
            available = raw["cash"] - raw["held"]
            lhs = Fraction(available + raw["held"] + raw["open_cost"], 100)
            rhs = Fraction(cash_flows + raw["pnl"], 100)
            assert lhs == rhs, f"[{label}] capital conservation broken: {lhs} != {rhs}"
            assert raw["open_cost"] + raw["settled_cost"] == raw["turnover"], f"[{label}] stake conservation broken"

            holds_sum = db.execute(
                "SELECT COALESCE(SUM(h.amount),0) FROM holds h JOIN tickets t ON t.id=h.ticket WHERE t.account=?",
                (acc,),
            ).fetchone()[0]
            assert raw["held"] == holds_sum and raw["held"] >= 0, f"[{label}] hold sync broken"

            for trow in db.execute("SELECT * FROM tickets WHERE account=?", (acc,)).fetchall():
                t = dict(trow)
                ts = dict(db.execute(
                    "SELECT COALESCE(SUM(held),0) h, COALESCE(SUM(open_cost),0) o,"
                    " COALESCE(SUM(turnover),0) t, COALESCE(SUM(settled_cost),0) s"
                    " FROM entries WHERE ticket=?",
                    (t["id"],),
                ).fetchone())
                if t["submission"] == "accepted":
                    assert ts["h"] == 0, f"[{label}] accepted ticket retains hold"
                    decs = _bt_receipts.effective_decisions(db, t["id"])
                    pending = sum(d["cost_minor"] for d in decs if not d["credited"])
                    open_minor = ts["o"] - pending
                    assert open_minor >= 0 and pending >= 0 and ts["s"] >= 0
                    assert open_minor + pending + ts["s"] == t["accepted_minor"]


class _Clock:
    def __init__(self, start_us: int = T0_US) -> None:
        self.us = start_us

    def __call__(self) -> int:
        return self.us

    def advance_sec(self, seconds: int) -> int:
        self.us += int(seconds) * 1_000_000
        return self.us


class PilotLedgerBridgeTests(unittest.TestCase):
    def _restrict_first(self, *, remove=False):
        caps = dict(LIVE_CAPABILITIES)
        if remove:
            del caps["FortunaSK"]
        else:
            caps["FortunaSK"] = replace(caps["FortunaSK"], max_leg_order_role="LEG2_ONLY")
        for module in (pilot_contracts, pilot_ledger):
            change = patch.object(module, "LIVE_CAPABILITIES", caps)
            change.start()
            self.addCleanup(change.stop)

    def test_role_rejects_new_placement_uncertainty_and_hedge(self):
        first = self._leg1_fill()
        original = self.bridge.record_leg1_placed(first)
        second = self._leg2_fill()
        self._restrict_first()
        with self.ledger.locked() as db:
            before = _db_fingerprint(db)
        with self.subTest("placement"), self.assertRaises(PilotLedgerError):
            self.bridge.record_leg1_placed(self._leg1_fill(attempt_id="new", ticket_id="new-leg"))
        with self.subTest("uncertain"), self.assertRaises(PilotLedgerError):
            self.bridge.record_submit_uncertain(PilotUncertainRecord(
                audit_attempt_id="new-unknown", phase="LEG1", bookmaker=first.bookmaker,
                stake_cents=first.stake_cents, effective_us=self.clock(), reason="uncertain"))
        with self.subTest("completion"), self.assertRaises(PilotLedgerError):
            self.bridge.record_arb_complete(PilotArbComplete(
                audit_attempt_id=first.audit_attempt_id, leg1_op_id=original.op_id,
                leg1_bt_ticket_id=original.ticket_id, leg1_ticket_id=first.ticket_id,
                leg1_stake_cents=first.stake_cents, leg1_odds=first.odds,
                leg2_fill=second, guaranteed_net_profit_cents=40))
        with self.ledger.locked() as db:
            self.assertTrue(before == _db_fingerprint(db), "a denied write changed the ledger")

    def test_role_change_preserves_replay_refund_and_crash_recovery(self):
        first = self._leg1_fill()
        original = self.bridge.record_leg1_placed(first)
        self._restrict_first()
        self.assertTrue(self.bridge.record_leg1_placed(first).duplicate)
        with self.assertRaises(BetError):
            self.bridge.record_leg1_placed(replace(first, ticket_id="changed"))
        result = self.bridge.record_leg1_storno_confirmed(PilotStornoConfirmed(
            audit_attempt_id=first.audit_attempt_id, leg1_op_id=original.op_id,
            leg1_bt_ticket_id=original.ticket_id, leg1_ticket_id=first.ticket_id,
            bookmaker=first.bookmaker, refunded_cents=first.stake_cents,
            cancelled_us=self.clock.advance_sec(1), refunded_us=self.clock.advance_sec(1),
            cancellation_ref="cancel-proof", ledger_refund_ref="refund-proof"))
        self.assertEqual(result.state, "fully_refunded")
        claim = dict(attempt_id="prior-claim", phase="LEG1", bookmaker=first.bookmaker,
                     cents=first.stake_cents, submitted_at=self.clock() / 1_000_000)
        for _ in range(2):
            self.assertEqual(self.bridge.recover_submit(claim), "AMBIGUOUS_SUBMIT")
        _assert_conservation(self.ledger, self.acc_ids, "restricted_recovery")

    def test_missing_approval_blocks_new_first_leg_but_keeps_manual_recovery(self):
        first = self._leg1_fill()
        original = self.bridge.record_leg1_placed(first)
        self._restrict_first(remove=True)
        with self.assertRaises(PilotLedgerError):
            self.bridge.record_leg1_placed(self._leg1_fill(attempt_id="new", ticket_id="new-leg"))
        result = self.bridge.record_needs_manual(PilotManualRequired(
            audit_attempt_id=first.audit_attempt_id, leg1_op_id=original.op_id,
            leg1_bt_ticket_id=original.ticket_id, leg1_ticket_id=first.ticket_id,
            bookmaker=first.bookmaker, status="NEEDS_MANUAL", reason="uncertain",
            effective_us=self.clock.advance_sec(1)))
        self.assertEqual(result.state, "recovery_required")

    def setUp(self) -> None:
        self._tmp = _private_tmpdir()
        self.root = Path(self._tmp.name)
        self.root.chmod(0o700)
        self.db_path = self.root / "bt_v2.db"
        self.clock = _Clock(T0_US)
        migrate(None, self.db_path, now=self.clock())
        self.ledger = Ledger(self.db_path, now=self.clock)
        self.fortuna_acc = configure(self.ledger, "fortuna", self.clock())
        self.nike_acc = configure(self.ledger, "nike", self.clock())
        self.acc_ids = [self.fortuna_acc, self.nike_acc]
        self.bridge = PilotLedgerBridge(self.ledger)

    def tearDown(self) -> None:
        self.ledger.close()
        self._tmp.cleanup()

    def _account_row(self, acc_id: str) -> dict:
        return next(a for a in self.ledger.read("overview")["accounts"] if a["id"] == acc_id)

    def _leg1_fill(
        self,
        *,
        attempt_id: str = "20261216-110000_a1b2c3d4",
        ticket_id: str = "FT-2026-0001",
        stake_cents: int = 700,
        odds: Decimal = Decimal("2.20"),
        unverified_override: bool = True,
        capped: bool = False,
    ) -> PilotLegFill:
        t_sub = self.clock.advance_sec(1)
        t_acc = self.clock.advance_sec(1)
        return PilotLegFill(
            audit_attempt_id=attempt_id,
            bookmaker="FortunaSK",
            ticket_id=ticket_id,
            stake_cents=stake_cents,
            odds=odds,
            submitted_us=t_sub,
            accepted_us=t_acc,
            sport="soccer",
            home="Slovan Bratislava",
            away="Spartak Trnava",
            canonical_market="totals_2.5",
            outcome="over",
            description="Over 2.5 gólov",
            unverified_pilot_override=unverified_override,
            unverified_override_reasons=("settlement_unverified",) if unverified_override else (),
            fixture="ft-fx-101",
            market_id="ft-mkt-ou25",
            selection_id="ft-sel-over",
            market_name="Počet gólov 2.5",
            selection_name="Viac ako 2.5",
            event_id="ev-slovan-trnava",
            competition="Niké liga",
            start=int(T0_US // 1_000_000) + 7200,
            capped=capped,
        )

    def _leg2_fill(
        self,
        *,
        attempt_id: str = "20261216-110000_a1b2c3d4",
        ticket_id: str = "NK-2026-0001",
        stake_cents: int = 800,
        odds: Decimal = Decimal("1.98"),
        unverified_override: bool = True,
    ) -> PilotLegFill:
        t_sub = self.clock.advance_sec(1)
        t_acc = self.clock.advance_sec(1)
        return PilotLegFill(
            audit_attempt_id=attempt_id,
            bookmaker="NikeSK",
            ticket_id=ticket_id,
            stake_cents=stake_cents,
            odds=odds,
            submitted_us=t_sub,
            accepted_us=t_acc,
            sport="soccer",
            home="Slovan Bratislava",
            away="Spartak Trnava",
            canonical_market="totals_2.5",
            outcome="under",
            description="Under 2.5 gólov",
            unverified_pilot_override=unverified_override,
            fixture="nk-fx-202",
            market_id="nk-mkt-ou25",
            selection_id="nk-sel-under",
            market_name="Počet gólov 2.5",
            selection_name="Menej ako 2.5",
            event_id="ev-slovan-trnava",
            competition="Niké liga",
            start=int(T0_US // 1_000_000) + 7200,
        )

    def test_helpers_canonical_odds_and_deterministic_uuid4(self) -> None:
        self.assertEqual(canonical_bt_odds(Decimal("2.20")), "2.2")
        self.assertEqual(canonical_bt_odds(Decimal("2.00")), "2")
        self.assertEqual(canonical_bt_odds("1.950"), "1.95")
        self.assertEqual(canonical_bt_odds(3), "3")
        with self.assertRaises(TypeError):
            canonical_bt_odds(2.20)  # type: ignore[arg-type]
        with self.assertRaises(PilotLedgerError):
            canonical_bt_odds(Decimal("1.00"))
        u1 = deterministic_pilot_uuid4("att-1", "leg1_placed")
        u2 = deterministic_pilot_uuid4("att-1", "leg1_placed")
        u3 = deterministic_pilot_uuid4("att-1", "leg2_placed")
        self.assertEqual(u1, u2)
        self.assertNotEqual(u1, u3)
        self.assertEqual(u1[14], "4")

    def test_leg1_placed_and_complete_two_leg_arb(self) -> None:
        fill1 = self._leg1_fill(stake_cents=700, odds=Decimal("2.20"), unverified_override=True)
        r1 = self.bridge.record_leg1_placed(fill1)
        self.assertEqual(r1.status, "leg1_placed")
        self.assertEqual(r1.account_id, self.fortuna_acc)
        self.assertEqual(r1.external_ticket_id, "FT-2026-0001")
        self.assertEqual(r1.state, "all_accepted")
        self.assertFalse(r1.duplicate)
        _assert_conservation(self.ledger, self.acc_ids, "after_leg1")

        # Verify Fortuna balance immediately decreased by 700c and open_cost = 700c
        f_acc = self._account_row(self.fortuna_acc)
        self.assertEqual(f_acc["cash"], 9300)
        self.assertEqual(f_acc["open_cost"], 700)
        self.assertEqual(f_acc["available"], 9300)

        # Verify ticket metadata & pilot_meta audit event
        op1 = self.ledger.read("operations", {"id": r1.op_id})["items"][0]
        t1 = op1["tickets"][0]
        self.assertEqual(t1["submission"], "accepted")
        self.assertEqual(t1["result"], "open")
        self.assertEqual(t1["external_id"], "FT-2026-0001")
        self.assertEqual(t1["accepted_minor"], 700)
        self.assertEqual(t1["accepted_odds"], "2.2")
        self.assertIn("unverified_pilot_override=1", t1["native"]["conditions"])
        self.assertIn(fill1.audit_attempt_id, t1["native"]["conditions"])

        # Complete Leg 2 (NikeSK)
        fill2 = self._leg2_fill(stake_cents=800, odds=Decimal("1.98"), unverified_override=True)
        arb = PilotArbComplete(
            audit_attempt_id=fill1.audit_attempt_id,
            leg1_op_id=r1.op_id,
            leg1_bt_ticket_id=r1.ticket_id,
            leg1_ticket_id=fill1.ticket_id,
            leg1_stake_cents=700,
            leg1_odds=Decimal("2.20"),
            leg2_fill=fill2,
            guaranteed_net_profit_cents=40,
            worst_payout_cents=1540,
            roi_pct_str="2.66",
            unverified_pilot_override=True,
            daily_count=1,
            daily_limit=3,
        )
        r2 = self.bridge.record_arb_complete(arb)
        self.assertEqual(r2.status, "arb_complete")
        self.assertEqual(r2.account_id, self.nike_acc)
        self.assertEqual(r2.leg1_op_id, r1.op_id)
        self.assertEqual(r2.state, "all_accepted")
        self.assertFalse(r2.duplicate)
        _assert_conservation(self.ledger, self.acc_ids, "after_leg2_complete")

        # Verify parent link & pilot_arb_complete event
        op2 = self.ledger.read("operations", {"id": r2.op_id})["items"][0]
        self.assertEqual(op2["parent"], r1.op_id)
        self.assertEqual(op2["tickets"][0]["external_id"], "NK-2026-0001")
        self.assertEqual(op2["tickets"][0]["accepted_minor"], 800)

        with self.ledger.locked() as db:
            ev = db.execute(
                "SELECT data FROM events WHERE kind='pilot_arb_complete' AND op=?",
                (r2.op_id,),
            ).fetchone()
            self.assertIsNotNone(ev)
            data = json.loads(ev["data"])
            self.assertEqual(data["leg1_external_id"], "FT-2026-0001")
            self.assertEqual(data["leg2_external_id"], "NK-2026-0001")
            self.assertEqual(data["guaranteed_net_profit_cents"], 40)
            self.assertEqual(data["total_stake_cents"], 1500)
            self.assertTrue(data["unverified_pilot_override"])

        # Daily summary immediately reflects both accepted legs & 15.00 EUR turnover
        daily = self.ledger.read("daily")
        self.assertEqual(daily["placed_vs_limit"]["count"], 2)
        self.assertEqual(daily["placed_vs_limit"]["turnover_cents"], 1500)
        self.assertEqual(daily["totals_by_currency"][0]["turnover_minor"], 1500)

        # Idempotent replay of record_arb_complete -> duplicate=True, 0 DB diff
        with self.ledger.locked() as db:
            fp_arb = _db_fingerprint(db)
        r2_dup = self.bridge.record_arb_complete(arb)
        self.assertTrue(r2_dup.duplicate)
        self.assertEqual(r2_dup.op_id, r2.op_id)
        self.assertEqual(r2_dup.ticket_id, r2.ticket_id)
        with self.ledger.locked() as db:
            self.assertEqual(_db_fingerprint(db), fp_arb)

        # Mutated replay of record_arb_complete -> 409 idempotency_conflict, 0 DB diff
        mutated_fill2 = PilotLegFill(**{**fill2.__dict__, "stake_cents": 900})
        mutated_arb = PilotArbComplete(**{**arb.__dict__, "leg2_fill": mutated_fill2})
        with self.assertRaises(BetError) as ctx:
            self.bridge.record_arb_complete(mutated_arb)
        self.assertEqual(ctx.exception.code, "idempotency_conflict")
        with self.ledger.locked() as db:
            self.assertEqual(_db_fingerprint(db), fp_arb)

    def test_capped_fractional_cent_leg1_and_idempotent_retry_across_version_bumps(self) -> None:
        fill1 = self._leg1_fill(
            attempt_id="20261216-110500_cap001",
            ticket_id="FT-CAP-413",
            stake_cents=413,  # non-whole-euro capped fill (4.13 EUR)
            odds=Decimal("2.15"),
            unverified_override=False,
            capped=True,
        )
        r1 = self.bridge.record_leg1_placed(fill1)
        self.assertEqual(r1.status, "leg1_placed")
        self.assertFalse(r1.duplicate)

        # Bump Fortuna account version via an unrelated deposit before retrying record_leg1_placed
        self.clock.advance_sec(5)
        f_ver = self._account_row(self.fortuna_acc)["version"]
        self.ledger.apply(
            "owner",
            request(
                "cash",
                dict(
                    account=self.fortuna_acc,
                    kind="deposit",
                    amount_minor=500,
                    effective_us=self.clock(),
                    evidence=dict(type="account_statement", reference="dep-bump-1", at_us=self.clock()),
                ),
                accounts={self.fortuna_acc: f_ver},
            ),
        )
        with self.ledger.locked() as db:
            fp_before = _db_fingerprint(db)

        # Retrying exact same fill1 must succeed as duplicate=True with ZERO DB diff
        r1_dup = self.bridge.record_leg1_placed(fill1)
        self.assertTrue(r1_dup.duplicate)
        self.assertEqual(r1_dup.op_id, r1.op_id)
        self.assertEqual(r1_dup.ticket_id, r1.ticket_id)
        with self.ledger.locked() as db:
            self.assertEqual(_db_fingerprint(db), fp_before)

        # Mutated payload for same audit_attempt_id must raise 409 idempotency_conflict with ZERO DB diff
        mutated = PilotLegFill(**{**fill1.__dict__, "stake_cents": 500})
        with self.assertRaises(BetError) as ctx:
            self.bridge.record_leg1_placed(mutated)
        self.assertEqual(ctx.exception.code, "idempotency_conflict")
        with self.ledger.locked() as db:
            self.assertEqual(_db_fingerprint(db), fp_before)
        _assert_conservation(self.ledger, self.acc_ids, "after_capped_idempotency")

    def test_storno_dual_proof_confirmed_and_adversarial_rejection(self) -> None:
        fill1 = self._leg1_fill(attempt_id="20261216-111000_storno1", ticket_id="FT-ST-999", stake_cents=700)
        r1 = self.bridge.record_leg1_placed(fill1)
        t_cancel = self.clock.advance_sec(15)
        t_refund = self.clock.advance_sec(2)

        with self.ledger.locked() as db:
            fp_before = _db_fingerprint(db)

        # 1) Balance-delta-only label MUST be rejected with BalanceDeltaInsufficientError (0 DB diff)
        with self.assertRaises(BalanceDeltaInsufficientError):
            self.bridge.record_leg1_storno_confirmed(PilotStornoConfirmed(
                audit_attempt_id=fill1.audit_attempt_id,
                leg1_op_id=r1.op_id,
                leg1_bt_ticket_id=r1.ticket_id,
                leg1_ticket_id=fill1.ticket_id,
                bookmaker="FortunaSK",
                refunded_cents=700,
                cancelled_us=t_cancel,
                refunded_us=t_refund,
                cancellation_ref="FORTUNA-CANCEL-999",
                ledger_refund_ref="balance_delta",
            ))

        # 2) Duplicate cancellation_ref == ledger_refund_ref MUST be rejected
        with self.assertRaises(StornoConfirmationError):
            self.bridge.record_leg1_storno_confirmed(PilotStornoConfirmed(
                audit_attempt_id=fill1.audit_attempt_id,
                leg1_op_id=r1.op_id,
                leg1_bt_ticket_id=r1.ticket_id,
                leg1_ticket_id=fill1.ticket_id,
                bookmaker="FortunaSK",
                refunded_cents=700,
                cancelled_us=t_cancel,
                refunded_us=t_refund,
                cancellation_ref="SAME-REF-1",
                ledger_refund_ref="same-ref-1",
            ))

        # 3) Mismatched refunded_cents MUST be rejected
        with self.assertRaises(StornoConfirmationError):
            self.bridge.record_leg1_storno_confirmed(PilotStornoConfirmed(
                audit_attempt_id=fill1.audit_attempt_id,
                leg1_op_id=r1.op_id,
                leg1_bt_ticket_id=r1.ticket_id,
                leg1_ticket_id=fill1.ticket_id,
                bookmaker="FortunaSK",
                refunded_cents=699,
                cancelled_us=t_cancel,
                refunded_us=t_refund,
                cancellation_ref="FORTUNA-CANCEL-999",
                ledger_refund_ref="FORTUNA-LEDGER-REFUND-999",
            ))

        # 4) Weak attestation evidence MUST be rejected
        with self.assertRaises(PilotLedgerError):
            self.bridge.record_leg1_storno_confirmed(PilotStornoConfirmed(
                audit_attempt_id=fill1.audit_attempt_id,
                leg1_op_id=r1.op_id,
                leg1_bt_ticket_id=r1.ticket_id,
                leg1_ticket_id=fill1.ticket_id,
                bookmaker="FortunaSK",
                refunded_cents=700,
                cancelled_us=t_cancel,
                refunded_us=t_refund,
                cancellation_ref="FORTUNA-CANCEL-999",
                ledger_refund_ref="FORTUNA-LEDGER-REFUND-999",
                cancellation_evidence_type="operator_attestation",
            ))

        with self.ledger.locked() as db:
            self.assertEqual(_db_fingerprint(db), fp_before)

        # 5) Valid dual-proof storno -> cancelled + fully_refunded + cash restored + pnl == 0
        storno_req = PilotStornoConfirmed(
            audit_attempt_id=fill1.audit_attempt_id,
            leg1_op_id=r1.op_id,
            leg1_bt_ticket_id=r1.ticket_id,
            leg1_ticket_id=fill1.ticket_id,
            bookmaker="FortunaSK",
            refunded_cents=700,
            cancelled_us=t_cancel,
            refunded_us=t_refund,
            cancellation_ref="FORTUNA-CANCEL-999",
            ledger_refund_ref="FORTUNA-LEDGER-REFUND-999",
        )
        res = self.bridge.record_leg1_storno_confirmed(storno_req)
        self.assertEqual(res.status, "storno_confirmed")
        self.assertEqual(res.state, "fully_refunded")
        self.assertIsNotNone(res.decision_seq)
        self.assertIsNotNone(res.credit_seq)
        self.assertFalse(res.duplicate)
        _assert_conservation(self.ledger, self.acc_ids, "after_storno_confirmed")

        f_acc = self._account_row(self.fortuna_acc)
        self.assertEqual(f_acc["cash"], 10000)
        self.assertEqual(f_acc["open_cost"], 0)
        self.assertEqual(f_acc["available"], 10000)

        op = self.ledger.read("operations", {"id": r1.op_id})["items"][0]
        self.assertEqual(op["state"], "fully_refunded")
        self.assertEqual(op["tickets"][0]["result"], "cancelled")
        self.assertEqual(op["tickets"][0]["open_minor"], 0)
        self.assertEqual(op["tickets"][0]["pnl"], 0)

        # Idempotent replay of storno confirmation -> duplicate=True, 0 DB diff
        with self.ledger.locked() as db:
            fp_after = _db_fingerprint(db)
        res_dup = self.bridge.record_leg1_storno_confirmed(storno_req)
        self.assertTrue(res_dup.duplicate)
        self.assertEqual(res_dup.decision_seq, res.decision_seq)
        self.assertEqual(res_dup.credit_seq, res.credit_seq)
        with self.ledger.locked() as db:
            self.assertEqual(_db_fingerprint(db), fp_after)

    def test_submit_uncertain_leg1_and_leg2(self) -> None:
        # Leg 1 submit UNCERTAIN -> unknown ticket + hold + critical Action Center item
        t_eff = self.clock.advance_sec(5)
        u1 = self.bridge.record_submit_uncertain(PilotUncertainRecord(
            audit_attempt_id="20261216-112000_unc1",
            bookmaker="FortunaSK",
            phase="LEG1",
            stake_cents=700,
            effective_us=t_eff,
            submitted_us=t_eff - 500_000,
            reason="submit timeout before receipt confirmation",
            sport="tennis",
            home="Alcaraz",
            away="Sinner",
            canonical_market="h2h",
            outcome="home",
            description="Alcaraz win",
            unverified_pilot_override=True,
        ))
        self.assertEqual(u1.status, "submit_uncertain")
        self.assertEqual(u1.state, "submission_unknown")
        self.assertIsNotNone(u1.review_id)
        _assert_conservation(self.ledger, self.acc_ids, "after_leg1_uncertain")

        f_acc = self._account_row(self.fortuna_acc)
        self.assertEqual(f_acc["held"], 700)
        self.assertEqual(f_acc["available"], 9300)

        actions = self.ledger.read("actions")
        item = next(i for i in actions["items"] if i["ticket_id"] == u1.ticket_id)
        self.assertEqual(item["severity"], "critical")
        self.assertFalse(item["auto_retry_allowed"])

        # Leg 1 placed, then Leg 2 submit UNCERTAIN linked via parent=leg1_op_id
        fill1 = self._leg1_fill(attempt_id="20261216-112500_unc2", ticket_id="FT-OK-2", stake_cents=600)
        r1 = self.bridge.record_leg1_placed(fill1)
        t_eff2 = self.clock.advance_sec(3)
        u2 = self.bridge.record_submit_uncertain(PilotUncertainRecord(
            audit_attempt_id=fill1.audit_attempt_id,
            bookmaker="NikeSK",
            phase="LEG2",
            stake_cents=900,
            effective_us=t_eff2,
            reason="nike network drop mid-submit",
            sport="soccer",
            home="Slovan Bratislava",
            away="Spartak Trnava",
            canonical_market="totals_2.5",
            outcome="under",
            description="Under 2.5",
            leg1_op_id=r1.op_id,
        ))
        self.assertEqual(u2.state, "submission_unknown")
        op2 = self.ledger.read("operations", {"id": u2.op_id})["items"][0]
        self.assertEqual(op2["parent"], r1.op_id)
        self.assertEqual(self._account_row(self.nike_acc)["held"], 900)
        _assert_conservation(self.ledger, self.acc_ids, "after_leg2_uncertain")

    def test_storno_failed_needs_manual_preserves_open_exposure_and_flags_action_center(self) -> None:
        fill1 = self._leg1_fill(attempt_id="20261216-113000_fail1", ticket_id="FT-FAIL-77", stake_cents=700)
        r1 = self.bridge.record_leg1_placed(fill1)
        t_fail = self.clock.advance_sec(45)
        deadline_us = fill1.accepted_us + 600 * 1_000_000

        req = PilotManualRequired(
            audit_attempt_id=fill1.audit_attempt_id,
            leg1_op_id=r1.op_id,
            leg1_bt_ticket_id=r1.ticket_id,
            leg1_ticket_id=fill1.ticket_id,
            bookmaker="FortunaSK",
            status="STORNO_FAILED",
            reason="Fortuna storno button unavailable after odds suspension",
            effective_us=t_fail,
            remaining_storno_sec=555,
            storno_deadline_us=deadline_us,
            unverified_pilot_override=True,
        )
        mres = self.bridge.record_needs_manual(req)
        self.assertEqual(mres.status, "needs_manual")
        self.assertEqual(mres.state, "recovery_required")
        self.assertIsNotNone(mres.review_id)
        self.assertFalse(mres.duplicate)
        _assert_conservation(self.ledger, self.acc_ids, "after_storno_failed_needs_manual")

        # Open exposure on Leg 1 is strictly preserved (NOT cleared!)
        op = self.ledger.read("operations", {"id": r1.op_id})["items"][0]
        self.assertEqual(op["state"], "recovery_required")
        self.assertEqual(op["tickets"][0]["submission"], "accepted")
        self.assertEqual(op["tickets"][0]["result"], "open")
        self.assertEqual(op["tickets"][0]["open_minor"], 700)
        self.assertEqual(self._account_row(self.fortuna_acc)["open_cost"], 700)

        # Action Center immediately shows critical recovery item with due_us & auto_retry_allowed=False
        actions = self.ledger.read("actions")
        item = next(i for i in actions["items"] if i["review_id"] == mres.review_id)
        self.assertEqual(item["severity"], "critical")
        self.assertEqual(item["reason"], "recovery_required")
        self.assertEqual(item["due_us"], deadline_us)
        self.assertFalse(item["auto_retry_allowed"])

        # Attribution MUST NOT emit final P/L while recovery_required review is open
        with self.ledger.locked() as db:
            attr = _bt_attr.attribution_report(db, {"op": r1.op_id}, self.clock())
        self.assertEqual(attr["items"][0]["status"], "unsettled")
        self.assertIsNone(attr["items"][0]["final_pnl_minor"])

        # Idempotent replay of record_needs_manual -> duplicate=True, 0 DB diff
        with self.ledger.locked() as db:
            fp = _db_fingerprint(db)
        mres_dup = self.bridge.record_needs_manual(req)
        self.assertTrue(mres_dup.duplicate)
        self.assertEqual(mres_dup.review_id, mres.review_id)
        with self.ledger.locked() as db:
            self.assertEqual(_db_fingerprint(db), fp)

        # Operator can later resolve the review via standard BetTracker v2 resolve_review command
        self.clock.advance_sec(10)
        op_now = self.ledger.read("operations", {"id": r1.op_id})["items"][0]
        t_now = op_now["tickets"][0]
        f_now = self._account_row(self.fortuna_acc)
        ctl_ver = self.ledger.read("overview")["control"]
        self.ledger.apply(
            "owner",
            request(
                "resolve_review",
                dict(
                    review=mres.review_id,
                    reason="manually hedged by owner",
                    evidence=dict(type="operator_receipt", reference="manual-hedge-1", at_us=self.clock()),
                ),
                control=ctl_ver,
                op=op_now["version"],
                ticket=t_now["version"],
                accounts={self.fortuna_acc: f_now["version"]},
            ),
        )
        _assert_conservation(self.ledger, self.acc_ids, "after_manual_resolve_review")

    def test_coordinator_wrapper_and_fail_closed_validation(self) -> None:
        # Coordinator unwrap works identically
        coord = Coordinator(self.ledger, SimpleNamespace(), self.root / "scanner.json", lambda: (200, {}), lambda: self.clock() / 1e6)
        bridge_via_coord = PilotLedgerBridge(
            coord,
            account_ids={"FortunaSK": self.fortuna_acc, "NikeSK": self.nike_acc},
        )
        fill1 = self._leg1_fill(attempt_id="20261216-114000_coord1", ticket_id="FT-COORD-1", stake_cents=500)
        r1 = bridge_via_coord.record_leg1_placed(fill1)
        self.assertEqual(r1.status, "leg1_placed")
        _assert_conservation(self.ledger, self.acc_ids, "after_coordinator_write")

        # Unsupported bookmaker rejected
        with self.assertRaises(PilotLedgerError):
            self.bridge.resolve_account_id("Stake")
        # A first leg must have online cancellation.
        bad_leg1 = PilotLegFill(**{**fill1.__dict__, "bookmaker": "Synottip", "audit_attempt_id": "att-bad-bk"})
        with self.assertRaises(PilotLedgerError):
            self.bridge.record_leg1_placed(bad_leg1)
        # Sensitive token in ticket_id rejected
        bad_tid = PilotLegFill(**{**fill1.__dict__, "ticket_id": "token=secret123", "audit_attempt_id": "att-bad-tid"})
        with self.assertRaises(PilotLedgerError):
            self.bridge.record_leg1_placed(bad_tid)
        # Ambiguous multiple EUR accounts fail-closed when account_ids not passed
        self.clock.advance_sec(2)
        acc_b_id = self.ledger.apply(
            "owner",
            request(
                "account",
                dict(book="fortuna", alias="B", currency="EUR", scale=2),
                control=self.ledger.read("overview")["control"],
            ),
        )["detail"]["account"]
        ev_b = dict(type="account_statement", reference="open-b", at_us=self.clock())
        for act_name, act_data in (
            ("cash", dict(kind="opening", amount_minor=10000, effective_us=self.clock(), evidence=ev_b)),
            ("reconcile", dict(statement_minor=10000, observed_us=self.clock(), evidence=ev_b, reason="init")),
            ("account_status", dict(status="active", reason="second account", evidence=ev_b)),
        ):
            ov = self.ledger.read("overview")
            acc_b = next(a for a in ov["accounts"] if a["id"] == acc_b_id)
            self.ledger.apply(
                "owner",
                request(act_name, dict(act_data, account=acc_b_id), control=ov["control"], accounts={acc_b_id: acc_b["version"]}),
            )
        with self.assertRaises(PilotLedgerError) as ctx:
            self.bridge.resolve_account_id("FortunaSK")
        self.assertEqual(ctx.exception.code, "ambiguous_account")

    def test_dict_payload_coercion_and_mapping_result_access(self) -> None:
        t1_sec = self.clock.advance_sec(2) / 1_000_000.0
        r1 = self.bridge.record_leg1_placed({
            "attempt_id": "20261216-115000_dict1",
            "bookmaker": "FortunaSK",
            "ticket_id": "FT-DICT-1",
            "accepted_cents": 700,
            "accepted_odds": Decimal("2.10"),
            "accepted_at": t1_sec,
            "sport": "soccer",
            "home": "Team A",
            "away": "Team B",
            "market": "h2h",
            "selection": "home",
            "unverified_pilot_override": True,
        })
        self.assertEqual(r1["op_id"], r1.op_id)
        self.assertEqual(r1.get("ticket_id"), r1.ticket_id)
        self.assertEqual(r1["status"], "leg1_placed")

        t2_sec = self.clock.advance_sec(2) / 1_000_000.0
        r2 = self.bridge.record_arb_complete({
            "attempt_id": "20261216-115000_dict1",
            "leg1_op_id": r1["op_id"],
            "leg1_bt_ticket_id": r1["ticket_id"],
            "leg1_ticket_id": "FT-DICT-1",
            "leg1_stake_cents": 700,
            "leg1_odds": Decimal("2.10"),
            "leg2_fill": {
                "attempt_id": "20261216-115000_dict1",
                "bookmaker": "NikeSK",
                "ticket_id": "NK-DICT-1",
                "stake_cents": 800,
                "odds": Decimal("2.00"),
                "accepted_at": t2_sec,
                "sport": "soccer",
                "home": "Team A",
                "away": "Team B",
                "market": "h2h",
                "selection": "away",
            },
            "guaranteed_net_profit_cents": 70,
            "unverified_pilot_override": True,
        })
        self.assertEqual(r2["status"], "arb_complete")
        self.assertEqual(r2["leg1_op_id"], r1["op_id"])
        _assert_conservation(self.ledger, self.acc_ids, "after_dict_coercion")

    def test_verifier_p1_p2_adversarial_regressions(self) -> None:
        """Regression tests for verifier #18 P1-1, P1-2, P1-3, P2-1."""
        fill1 = self._leg1_fill(attempt_id="20261216-115500_adv1", ticket_id="FT-ADV-1", stake_cents=700)
        r1 = self.bridge.record_leg1_placed(fill1)
        t_cancel = self.clock.advance_sec(10)
        t_refund = self.clock.advance_sec(2)

        with self.ledger.locked() as db:
            fp_before = _db_fingerprint(db)

        # P1-1a: Storno with wrong bookmaker ("NikeSK") for FortunaSK ticket MUST raise StornoConfirmationError
        with self.assertRaises(StornoConfirmationError):
            self.bridge.record_leg1_storno_confirmed(PilotStornoConfirmed(
                audit_attempt_id=fill1.audit_attempt_id,
                leg1_op_id=r1.op_id,
                leg1_bt_ticket_id=r1.ticket_id,
                leg1_ticket_id=fill1.ticket_id,
                bookmaker="NikeSK",
                refunded_cents=700,
                cancelled_us=t_cancel,
                refunded_us=t_refund,
                cancellation_ref="FORTUNA-C-1",
                ledger_refund_ref="FORTUNA-L-1",
            ))

        # P1-1b: balance_delta in evidence_type MUST raise BalanceDeltaInsufficientError
        for kw in (
            {"cancellation_evidence_type": "balance_delta"},
            {"ledger_evidence_type": "balance_delta"},
            {"ledger_evidence_type": "wallet_delta"},
        ):
            with self.assertRaises(BalanceDeltaInsufficientError):
                self.bridge.record_leg1_storno_confirmed(PilotStornoConfirmed(
                    audit_attempt_id=fill1.audit_attempt_id,
                    leg1_op_id=r1.op_id,
                    leg1_bt_ticket_id=r1.ticket_id,
                    leg1_ticket_id=fill1.ticket_id,
                    bookmaker="FortunaSK",
                    refunded_cents=700,
                    cancelled_us=t_cancel,
                    refunded_us=t_refund,
                    cancellation_ref="FORTUNA-C-1",
                    ledger_refund_ref="FORTUNA-L-1",
                    **kw,
                ))

        # P1-2a: record_needs_manual with wrong bookmaker or wrong leg1_ticket_id MUST fail
        with self.assertRaises(PilotLedgerError):
            self.bridge.record_needs_manual(PilotManualRequired(
                audit_attempt_id=fill1.audit_attempt_id,
                leg1_op_id=r1.op_id,
                leg1_bt_ticket_id=r1.ticket_id,
                leg1_ticket_id=fill1.ticket_id,
                bookmaker="NikeSK",
                status="STORNO_FAILED",
                reason="wrong book",
                effective_us=t_cancel,
            ))
        with self.assertRaises(PilotLedgerError) as ctx_tid:
            self.bridge.record_needs_manual(PilotManualRequired(
                audit_attempt_id=fill1.audit_attempt_id,
                leg1_op_id=r1.op_id,
                leg1_bt_ticket_id=r1.ticket_id,
                leg1_ticket_id="FT-BOGUS-999",
                bookmaker="FortunaSK",
                status="STORNO_FAILED",
                reason="wrong external id",
                effective_us=t_cancel,
            ))
        self.assertEqual(ctx_tid.exception.code, "ticket_mismatch")

        # Uncertain submits must obey the same first-leg restriction.
        with self.assertRaises(PilotLedgerError) as ctx_ph:
            self.bridge.record_submit_uncertain(PilotUncertainRecord(
                audit_attempt_id="20261216-115501_badph",
                bookmaker="Synottip",
                phase="LEG1",
                stake_cents=700,
                effective_us=t_cancel,
                reason="wrong phase book",
            ))
        self.assertEqual(ctx_ph.exception.code, "invalid_phase_bookmaker")

        # P2-1b: record_arb_complete rejects leg1_stake_cents mismatch
        fill2_bad = self._leg2_fill(attempt_id=fill1.audit_attempt_id, ticket_id="NK-BAD-1", stake_cents=800)
        with self.assertRaises(PilotLedgerError) as ctx_st:
            self.bridge.record_arb_complete(PilotArbComplete(
                audit_attempt_id=fill1.audit_attempt_id,
                leg1_op_id=r1.op_id,
                leg1_bt_ticket_id=r1.ticket_id,
                leg1_ticket_id=fill1.ticket_id,
                leg1_stake_cents=600,  # ledger has 700!
                leg1_odds=Decimal("2.20"),
                leg2_fill=fill2_bad,
                guaranteed_net_profit_cents=40,
            ))
        self.assertEqual(ctx_st.exception.code, "leg1_mismatch")

        with self.ledger.locked() as db:
            self.assertEqual(_db_fingerprint(db), fp_before)

        # P1-2b: record_needs_manual MUST reject an already fully_refunded operation
        self.bridge.record_leg1_storno_confirmed(PilotStornoConfirmed(
            audit_attempt_id=fill1.audit_attempt_id,
            leg1_op_id=r1.op_id,
            leg1_bt_ticket_id=r1.ticket_id,
            leg1_ticket_id=fill1.ticket_id,
            bookmaker="FortunaSK",
            refunded_cents=700,
            cancelled_us=t_cancel,
            refunded_us=t_refund,
            cancellation_ref="FORTUNA-C-ADV1",
            ledger_refund_ref="FORTUNA-L-ADV1",
        ))
        with self.ledger.locked() as db:
            fp_refunded = _db_fingerprint(db)
        with self.assertRaises(PilotLedgerError) as ctx_res:
            self.bridge.record_needs_manual(PilotManualRequired(
                audit_attempt_id=fill1.audit_attempt_id,
                leg1_op_id=r1.op_id,
                leg1_bt_ticket_id=r1.ticket_id,
                leg1_ticket_id=fill1.ticket_id,
                bookmaker="FortunaSK",
                status="STORNO_FAILED",
                reason="late manual flag after already refunded",
                effective_us=self.clock.advance_sec(1),
            ))
        self.assertEqual(ctx_res.exception.code, "operation_already_resolved")
        with self.ledger.locked() as db:
            self.assertEqual(_db_fingerprint(db), fp_refunded)

        # P1-3: Secret redaction in _safe_bt_text for Authorization: Basic, Proxy-Authorization, multi-pair Cookie, X-API-Key
        fill_sec = self._leg1_fill(attempt_id="20261216-115600_sec1", ticket_id="FT-SEC-1", stake_cents=500)
        dirty_desc = (
            "Authorization: Basic dXNlcjpzZWNyZXRwYXNz "
            "Proxy-Authorization: Basic cHJveHl1c2VyOnByb3h5cGFzcw== "
            "Cookie: sid=abc; auth=mySecretCookieVal "
            "X-API-Key: supersecretapikey99 "
            "http://user:TopSecretPass99@10.20.30.40:8080"
        )
        fill_sec = PilotLegFill(**{**fill_sec.__dict__, "description": dirty_desc})
        r_sec = self.bridge.record_leg1_placed(fill_sec)
        op_sec = self.ledger.read("operations", {"id": r_sec.op_id})["items"][0]
        stored_desc = op_sec["tickets"][0]["native"]["description"]
        for leaked in ("dXNlcjpzZWNyZXRwYXNz", "cHJveHl1c2VyOnByb3h5cGFzcw", "mySecretCookieVal", "supersecretapikey99", "TopSecretPass99"):
            self.assertNotIn(leaked, stored_desc)
        _assert_conservation(self.ledger, self.acc_ids, "after_verifier_regressions")

    def test_record_leg2_unhedged_and_link_to_leg1_needs_manual(self) -> None:
        """P1-6 (#27): Accepted/capped unhedged NikeSK Leg 2 is recorded with real spend + recovery_required."""
        fill1 = self._leg1_fill(attempt_id="20261216-120000_unh1", ticket_id="FT-UNH-1", stake_cents=700)
        r1 = self.bridge.record_leg1_placed(fill1)
        t2_sub = self.clock.advance_sec(2)
        t2_acc = self.clock.advance_sec(1)
        deadline_us = fill1.accepted_us + 600 * 1_000_000

        # Validation: wrong bookmaker or missing parent rejected with 0 DB diff
        with self.ledger.locked() as db:
            fp0 = _db_fingerprint(db)
        with self.assertRaises(PilotLedgerError) as ctx_bk:
            self.bridge.record_leg2_unhedged(PilotLeg2Unhedged(
                audit_attempt_id=fill1.audit_attempt_id,
                leg1_op_id=r1.op_id,
                bookmaker="FortunaSK",
                ticket_id="NK-BAD-BK",
                stake_cents=350,
                odds=Decimal("1.95"),
                accepted_us=t2_acc,
            ))
        self.assertEqual(ctx_bk.exception.code, "invalid_leg2_bookmaker")
        with self.assertRaises(PilotLedgerError) as ctx_par:
            self.bridge.record_leg2_unhedged({"audit_attempt_id": "att-noparent", "ticket_id": "NK-1", "stake_cents": 300, "odds": Decimal("2.0"), "accepted_us": t2_acc})
        self.assertEqual(ctx_par.exception.code, "missing_leg1_op_id")
        with self.ledger.locked() as db:
            self.assertEqual(_db_fingerprint(db), fp0)

        # Record unhedged/capped NikeSK Leg 2 via Mapping (matching PilotEngine call shape)
        unhedged_payload = {
            "audit_attempt_id": fill1.audit_attempt_id,
            "leg1_op_id": r1.op_id,
            "bookmaker": "NikeSK",
            "ticket_id": "NK-UNH-350",
            "stake_cents": 350,
            "odds": Decimal("1.95"),
            "submitted_us": t2_sub,
            "accepted_us": t2_acc,
            "sport": "soccer",
            "home": "Slovan Bratislava",
            "away": "Spartak Trnava",
            "canonical_market": "totals_2.5",
            "outcome": "under",
            "description": "Under 2.5 gólov",
            "capped": True,
            "unverified_pilot_override": True,
            "reason": "leg2_partial_or_negative_worst_net",
            "storno_deadline_us": deadline_us,
        }
        r2 = self.bridge.record_leg2_unhedged(unhedged_payload)
        self.assertEqual(r2.status, "leg2_unhedged")
        self.assertEqual(r2.state, "recovery_required")
        self.assertEqual(r2.account_id, self.nike_acc)
        self.assertEqual(r2.external_ticket_id, "NK-UNH-350")
        self.assertEqual(r2.leg1_op_id, r1.op_id)
        self.assertIsNotNone(r2.review_id)
        self.assertFalse(r2.duplicate)
        _assert_conservation(self.ledger, self.acc_ids, "after_leg2_unhedged")

        # Real NikeSK spend MUST be deducted & open_cost tracked
        n_acc = self._account_row(self.nike_acc)
        self.assertEqual(n_acc["cash"], 9650)
        self.assertEqual(n_acc["open_cost"], 350)
        self.assertEqual(n_acc["available"], 9650)

        op2 = self.ledger.read("operations", {"id": r2.op_id})["items"][0]
        self.assertEqual(op2["parent"], r1.op_id)
        self.assertEqual(op2["state"], "recovery_required")
        self.assertEqual(op2["tickets"][0]["submission"], "accepted")
        self.assertEqual(op2["tickets"][0]["result"], "open")
        self.assertEqual(op2["tickets"][0]["accepted_minor"], 350)
        self.assertIn("leg2|unhedged|capped", op2["tickets"][0]["native"]["conditions"])

        # Now flag Leg 1 as needs_manual linking leg2_op_id & leg2_bt_ticket_id
        r1_manual = self.bridge.record_needs_manual(PilotManualRequired(
            audit_attempt_id=fill1.audit_attempt_id,
            leg1_op_id=r1.op_id,
            leg1_bt_ticket_id=r1.ticket_id,
            leg1_ticket_id=fill1.ticket_id,
            bookmaker="FortunaSK",
            status="NEEDS_MANUAL",
            reason="leg2_partial_or_negative_worst_net",
            effective_us=self.clock.advance_sec(1),
            remaining_storno_sec=590,
            storno_deadline_us=deadline_us,
            leg2_op_id=r2.op_id,
            leg2_bt_ticket_id=r2.ticket_id,
            unverified_pilot_override=True,
        ))
        self.assertEqual(r1_manual.state, "recovery_required")
        _assert_conservation(self.ledger, self.acc_ids, "after_both_legs_unhedged_manual")

        # Action Center MUST surface BOTH Leg 1 and Leg 2 as critical with auto_retry_allowed=False
        actions = self.ledger.read("actions")["items"]
        rev_ids = {i["review_id"]: i for i in actions if i.get("review_id")}
        self.assertIn(r2.review_id, rev_ids)
        self.assertIn(r1_manual.review_id, rev_ids)
        self.assertEqual(rev_ids[r2.review_id]["severity"], "critical")
        self.assertFalse(rev_ids[r2.review_id]["auto_retry_allowed"])

        # Attribution MUST block premature P/L on Leg 2
        with self.ledger.locked() as db:
            attr = _bt_attr.attribution_report(db, {"op": r2.op_id}, self.clock())
        self.assertEqual(attr["items"][0]["status"], "unsettled")
        self.assertIsNone(attr["items"][0]["final_pnl_minor"])

        # Idempotent replay of record_leg2_unhedged -> duplicate=True, 0 DB diff
        with self.ledger.locked() as db:
            fp_after = _db_fingerprint(db)
        r2_dup = self.bridge.record_leg2_unhedged(unhedged_payload)
        self.assertTrue(r2_dup.duplicate)
        self.assertEqual(r2_dup.op_id, r2.op_id)
        self.assertEqual(r2_dup.ticket_id, r2.ticket_id)
        self.assertEqual(r2_dup.review_id, r2.review_id)
        with self.ledger.locked() as db:
            self.assertEqual(_db_fingerprint(db), fp_after)

        # Mutated replay -> 409 idempotency_conflict, 0 DB diff
        with self.assertRaises(BetError) as ctx_dup:
            self.bridge.record_leg2_unhedged({**unhedged_payload, "stake_cents": 400})
        self.assertEqual(ctx_dup.exception.code, "idempotency_conflict")
        with self.ledger.locked() as db:
            self.assertEqual(_db_fingerprint(db), fp_after)

        # PilotLegFill + explicit leg1_op_id kwarg form works too
        fill1_b = self._leg1_fill(attempt_id="20261216-120500_unh2", ticket_id="FT-UNH-2", stake_cents=600)
        r1_b = self.bridge.record_leg1_placed(fill1_b)
        fill2_b = self._leg2_fill(attempt_id=fill1_b.audit_attempt_id, ticket_id="NK-UNH-2", stake_cents=400)
        r2_b = self.bridge.record_leg2_unhedged(fill2_b, leg1_op_id=r1_b.op_id, reason="capped_below_hedge")
        self.assertEqual(r2_b.status, "leg2_unhedged")
        self.assertEqual(r2_b.state, "recovery_required")
        _assert_conservation(self.ledger, self.acc_ids, "after_leg2_unhedged_fill_form")

    def test_enum_value_unwrapping_and_iso8601_timestamp_coercion(self) -> None:
        """#29 P0-4 / P1-4: Python 3.15 (str, Enum) values and ISO-8601 UTC strings coerce cleanly."""
        from enum import Enum
        from datetime import timezone as _tz

        class _PhaseEnum(str, Enum):
            LEG1 = "LEG1"

        class _StatusEnum(str, Enum):
            STORNO_FAILED = "STORNO_FAILED"

        t_us = self.clock.advance_sec(5)
        iso_utc = datetime.fromtimestamp(t_us / 1_000_000.0, tz=_tz.utc).isoformat().replace("+00:00", "Z")
        r1 = self.bridge.record_leg1_placed({
            "audit_attempt_id": "20261216-121000_iso1",
            "bookmaker": "FortunaSK",
            "ticket_id": "FT-ISO-1",
            "stake_cents": 500,
            "odds": Decimal("2.10"),
            "accepted_at": iso_utc,
            "sport": "soccer",
            "home": "H",
            "away": "A",
            "market": "h2h",
            "outcome": "home",
        })
        self.assertEqual(r1.status, "leg1_placed")

        # Naive ISO-8601 timestamp MUST fail closed
        with self.assertRaises(PilotLedgerError):
            self.bridge.record_leg1_placed({
                "audit_attempt_id": "20261216-121001_naive",
                "bookmaker": "FortunaSK",
                "ticket_id": "FT-NAIVE-1",
                "stake_cents": 500,
                "odds": Decimal("2.10"),
                "accepted_at": "2026-12-16T12:10:00",
            })

        # (str, Enum) for phase & status must NOT stringify as "EnumClass.VAL"
        u1 = self.bridge.record_submit_uncertain(PilotUncertainRecord(
            audit_attempt_id="20261216-121002_enum1",
            bookmaker="FortunaSK",
            phase=_PhaseEnum.LEG1,
            stake_cents=500,
            effective_us=self.clock.advance_sec(1),
            reason="enum phase test",
        ))
        self.assertEqual(u1.status, "submit_uncertain")

        m1 = self.bridge.record_needs_manual(PilotManualRequired(
            audit_attempt_id="20261216-121000_iso1",
            leg1_op_id=r1.op_id,
            leg1_bt_ticket_id=r1.ticket_id,
            leg1_ticket_id="FT-ISO-1",
            bookmaker="FortunaSK",
            status=_StatusEnum.STORNO_FAILED,
            reason="enum status test",
            effective_us=self.clock.advance_sec(1),
        ))
        self.assertEqual(m1.state, "recovery_required")
        with self.ledger.locked() as db:
            ev = db.execute("SELECT data FROM events WHERE kind='pilot_needs_manual' AND op=?", (r1.op_id,)).fetchone()
            self.assertEqual(json.loads(ev["data"])["pilot_status"], "STORNO_FAILED")
        _assert_conservation(self.ledger, self.acc_ids, "after_enum_iso8601")

    def test_ag_review_p1_4_and_p1_6_jwt_html_clock_skew_and_version_retry(self) -> None:
        """AG-REVIEW (#41) P1-4 (JWT + HTML data-test/data-atid redaction) & P1-6 (storno clock skew + version retry)."""
        # 1) P1-4: Raw JWT and HTML data-test / data-atid secret <input> values MUST be redacted in _safe_bt_text
        fake_jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIiwidXNlciI6ImFsaWNlIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        dirty = (
            f"jwt={fake_jwt} "
            '<input data-test="password-input" value="MyTopSecret123"> '
            '<input data-atid="login-token" value="LoginTok999"> '
            "<input value='CsrfSecret777' data-testid='csrf-field'> "
            '<input type="password" value="Hunter2Pass">'
        )
        fill_sec = self._leg1_fill(attempt_id="20261216-122000_jwt1", ticket_id="FT-JWT-1", stake_cents=500)
        fill_sec = PilotLegFill(**{**fill_sec.__dict__, "description": dirty})
        r_sec = self.bridge.record_leg1_placed(fill_sec)
        stored_desc = self.ledger.read("operations", {"id": r_sec.op_id})["items"][0]["tickets"][0]["native"]["description"]
        for leaked in (fake_jwt, "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c", "MyTopSecret123", "LoginTok999", "CsrfSecret777", "Hunter2Pass"):
            self.assertNotIn(leaked, stored_desc)

        # 2) P1-6a: Wallet clock skew (refunded_us < cancelled_us, both >= accepted_us) clamps refunded_us = cancelled_us
        t_cancel = self.clock.advance_sec(15)
        t_refund_skewed = t_cancel - 3_000_000  # 3s behind ticket clock, still >= accepted_us
        st_res = self.bridge.record_leg1_storno_confirmed(PilotStornoConfirmed(
            audit_attempt_id=fill_sec.audit_attempt_id,
            leg1_op_id=r_sec.op_id,
            leg1_bt_ticket_id=r_sec.ticket_id,
            leg1_ticket_id=fill_sec.ticket_id,
            bookmaker="FortunaSK",
            refunded_cents=500,
            cancelled_us=t_cancel,
            refunded_us=t_refund_skewed,
            cancellation_ref="FORTUNA-SKEW-C1",
            ledger_refund_ref="FORTUNA-SKEW-L1",
        ))
        self.assertEqual(st_res.status, "storno_confirmed")
        self.assertEqual(st_res.state, "fully_refunded")
        op_st = self.ledger.read("operations", {"id": r_sec.op_id})["items"][0]
        self.assertEqual(op_st["tickets"][0]["result"], "cancelled")
        self.assertEqual(op_st["tickets"][0]["open_minor"], 0)
        _assert_conservation(self.ledger, self.acc_ids, "after_storno_clock_skew_clamp")

        # Pre-acceptance refunded_us MUST STILL fail closed!
        fill_pre = self._leg1_fill(attempt_id="20261216-122100_pre1", ticket_id="FT-PRE-1", stake_cents=500)
        r_pre = self.bridge.record_leg1_placed(fill_pre)
        with self.assertRaises(StornoConfirmationError):
            self.bridge.record_leg1_storno_confirmed(PilotStornoConfirmed(
                audit_attempt_id=fill_pre.audit_attempt_id,
                leg1_op_id=r_pre.op_id,
                leg1_bt_ticket_id=r_pre.ticket_id,
                leg1_ticket_id=fill_pre.ticket_id,
                bookmaker="FortunaSK",
                refunded_cents=500,
                cancelled_us=self.clock.advance_sec(5),
                refunded_us=fill_pre.accepted_us - 1,
                cancellation_ref="FORTUNA-PRE-C1",
                ledger_refund_ref="FORTUNA-PRE-L1",
            ))

        # 3) P1-6b: Bounded retry on stale_version / version_conflict in _replay_or_apply
        real_apply = self.ledger.apply
        calls = {"n": 0}

        def _flaky_apply(actor: str, command: dict, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                # Simulate concurrent deposit bumping account version mid-flight -> real stale_version!
                f_ver = self._account_row(self.fortuna_acc)["version"]
                real_apply(
                    "owner",
                    request(
                        "cash",
                        dict(
                            account=self.fortuna_acc,
                            kind="deposit",
                            amount_minor=100,
                            effective_us=self.clock(),
                            evidence=dict(type="account_statement", reference="conc-dep-1", at_us=self.clock()),
                        ),
                        accounts={self.fortuna_acc: f_ver},
                    ),
                )
                return real_apply(actor, command, **kw)  # raises BetError('stale_version', 409)
            if calls["n"] == 2:
                raise BetError("version_conflict", 409, "synthetic version conflict")
            return real_apply(actor, command, **kw)

        fill_retry = self._leg1_fill(attempt_id="20261216-122200_ret1", ticket_id="FT-RET-1", stake_cents=500)
        orig_apply = self.ledger.apply
        self.ledger.apply = _flaky_apply  # type: ignore[method-assign]
        try:
            r_ret = self.bridge.record_leg1_placed(fill_retry)
        finally:
            self.ledger.apply = orig_apply  # type: ignore[method-assign]
        self.assertEqual(calls["n"], 3)
        self.assertEqual(r_ret.status, "leg1_placed")
        self.assertEqual(r_ret.external_ticket_id, "FT-RET-1")
        _assert_conservation(self.ledger, self.acc_ids, "after_version_conflict_retry")

        # Exhausting all 3 retries MUST raise BetError (strictly bounded, no infinite loop)
        def _always_conflict(_actor: str, _command: dict, **_kw):
            raise BetError("version_conflict", 409, "persistent conflict")

        fill_exhaust = self._leg1_fill(attempt_id="20261216-122300_exh1", ticket_id="FT-EXH-1", stake_cents=500)
        self.ledger.apply = _always_conflict  # type: ignore[method-assign]
        try:
            with self.assertRaises(BetError) as ctx_exh:
                self.bridge.record_leg1_placed(fill_exhaust)
            self.assertEqual(ctx_exh.exception.code, "version_conflict")
        finally:
            self.ledger.apply = orig_apply  # type: ignore[method-assign]
        _assert_conservation(self.ledger, self.acc_ids, "after_exhausted_version_retry")

    # -- R45 LIVE gate: account blockers & real open positions -----------------

    def _configure_all_six(self) -> tuple[str, ...]:
        for key in ("tipos", "tipsport", "synottip", "monacobet"):
            configure(self.ledger, key, self.clock())
        books = tuple(LIVE_CAPABILITIES)
        self.assertEqual(len(books), 6)
        return books

    def test_live_blockers_missing_ambiguous_and_unsupported(self) -> None:
        self.assertEqual(self.bridge.live_blockers(["Tipos"]), ["ledger_account_Tipos_missing"])
        self.assertEqual(
            self.bridge.live_blockers(["FortunaSK", "NikeSK", "Tipos", "TipsportSK", "Synottip", "MonacoBetSK"]),
            ["ledger_account_Tipos_missing", "ledger_account_TipsportSK_missing",
             "ledger_account_Synottip_missing", "ledger_account_MonacoBetSK_missing"],
        )
        self.assertEqual(self.bridge.live_blockers(["Tipos", "Tipos"]), ["ledger_account_Tipos_missing"])
        with self.assertRaises(PilotLedgerError) as err:
            self.bridge.live_blockers(["Stake"])
        self.assertEqual(err.exception.code, "unsupported_bookmaker")

        # Two open EUR accounts for one book: ambiguous resolution fails closed as missing.
        second = self.ledger.apply("owner", request(
            "account", dict(book="nike", alias="B", currency="EUR", scale=2)))["detail"]["account"]
        self.assertEqual(self.bridge.live_blockers(["NikeSK"]), ["ledger_account_NikeSK_missing"])
        # An explicit mapping resolves the ambiguity ...
        self.assertEqual(
            PilotLedgerBridge(self.ledger, account_ids={"NikeSK": self.nike_acc}).live_blockers(["NikeSK"]), [])
        # ... and a mapped account that is neither active nor reconciled blocks with exact codes.
        self.assertEqual(
            PilotLedgerBridge(self.ledger, account_ids={"NikeSK": second}).live_blockers(["NikeSK"]),
            ["ledger_account_NikeSK_not_active", "ledger_account_NikeSK_not_reconciled"],
        )

    def test_live_blockers_not_active_not_reconciled_stale_and_closed(self) -> None:
        books = ("FortunaSK",)
        self.assertEqual(self.bridge.live_blockers(books), [])

        with self.ledger.locked(write=True) as db:
            db.execute("UPDATE accounts SET status='paused' WHERE id=?", (self.fortuna_acc,))
        self.assertEqual(self.bridge.live_blockers(books), ["ledger_account_FortunaSK_not_active"])
        with self.ledger.locked(write=True) as db:
            db.execute("UPDATE accounts SET status='active' WHERE id=?", (self.fortuna_acc,))

        with self.ledger.locked(write=True) as db:
            db.execute("UPDATE accounts SET reconciled_us=NULL WHERE id=?", (self.fortuna_acc,))
        self.assertEqual(self.bridge.live_blockers(books), ["ledger_account_FortunaSK_not_reconciled"])
        with self.ledger.locked(write=True) as db:
            db.execute("UPDATE accounts SET reconciled_us=? WHERE id=?", (self.clock(), self.fortuna_acc))

        # configure() policy sets max_balance_age_s=86400; one second past it is stale.
        self.clock.advance_sec(86_401)
        self.assertEqual(self.bridge.live_blockers(books), ["ledger_account_FortunaSK_stale"])
        self.assertEqual(self.bridge.live_blockers(books, max_age_us=100_000 * 1_000_000), [])
        self.assertEqual(self.bridge.live_blockers(books, max_age_us=1), ["ledger_account_FortunaSK_stale"])
        # A future-dated reconciliation fails closed as stale.
        with self.ledger.locked(write=True) as db:
            db.execute("UPDATE accounts SET reconciled_us=? WHERE id=?",
                       (self.clock() + 3_600 * 1_000_000, self.fortuna_acc))
        self.assertEqual(self.bridge.live_blockers(books), ["ledger_account_FortunaSK_stale"])
        for bad in (0, -1, 1.5, "60"):
            with self.assertRaises(PilotLedgerError):
                self.bridge.live_blockers(books, max_age_us=bad)

        with self.ledger.locked(write=True) as db:
            db.execute("UPDATE accounts SET status='closed' WHERE id=?", (self.fortuna_acc,))
        self.assertEqual(self.bridge.live_blockers(books), ["ledger_account_FortunaSK_missing"])

    def test_live_blockers_healthy_all_six(self) -> None:
        books = self._configure_all_six()
        self.assertEqual(self.bridge.live_blockers(books), [])
        self.assertEqual(self.bridge.live_blockers(list(books) + ["FortunaSK", "nike"]), [])
        self.clock.advance_sec(3_600)
        self.assertEqual(self.bridge.live_blockers(books), [])

    def test_recover_overfill_is_never_an_ordinary_acceptance(self):
        fill = self._leg1_fill(stake_cents=101)
        first = self.bridge.record_leg1_placed(fill)
        claim = dict(attempt_id=fill.audit_attempt_id, phase="LEG1", bookmaker=fill.bookmaker,
                     intent_id="first", cents=100)
        for _ in range(2):
            incident = self.bridge.recover_submit(claim)
            self.assertEqual(getattr(incident, "schema", None), "overfill_incident/v1")
            self.assertEqual((incident.leg, incident.accepted_cents), (1, 101))
        self.assertTrue(self.bridge.record_leg1_placed(fill).duplicate)
        second = self._leg2_fill(attempt_id=fill.audit_attempt_id, stake_cents=101)
        self.bridge.record_leg2_unhedged(second, leg1_op_id=first.op_id, reason="external_overfill")
        incident = self.bridge.recover_submit(dict(claim, phase="LEG2", bookmaker=second.bookmaker,
                                                   intent_id="second", leg1_bt_op_id=first.op_id))
        self.assertEqual((incident.leg, incident.accepted_cents), (2, 101))
        self.assertEqual(sum(self.bridge.exposure_cents().values()), 202)

    def test_fee_is_bound_to_credit_and_counted_only_once(self):
        fill = self._leg1_fill(stake_cents=100)
        ticket = self.bridge.record_leg1_placed(fill)
        self.assertEqual(self.bridge.financial_risk(), (0, 100))
        proof = dict(ticket_id=ticket.ticket_id, at_us=self.clock.advance_sec(1),
                     evidence_ref="void", credit_ref="credit", gross_cents=100, fee_cents=1)
        for _ in range(2):
            self.bridge.reconcile_ticket("VOID", **proof)
            self.assertEqual(self.bridge.financial_risk(), (1, 0))
        with self.assertRaises(BetError):
            self.bridge.reconcile_ticket("VOID", **dict(proof, fee_cents=0))
        self.clock.advance_sec(26 * 3600)
        self.assertEqual(self.bridge.financial_risk(), (0, 0))

    def test_recovery_sees_overfill_confirmed_after_an_uncertain_record(self):
        record = PilotUncertainRecord("later", "FortunaSK", "LEG1", 100, self.clock(), "timeout")
        hold = self.bridge.record_submit_uncertain(record)
        now = self.clock.advance_sec(1)
        self.ledger.apply("owner", dict(
            request_id=deterministic_pilot_uuid4("later", "accept"), action="accept", confirmed=True,
            expected=self.bridge._current_expected(ticket_id=hold.ticket_id, op_id=hold.op_id,
                                                   account_id=hold.account_id),
            data=dict(op=hold.op_id, ticket=hold.ticket_id, external_id="later-accepted",
                      accepted_minor=101, accepted_odds="2.1", accepted_us=now,
                      evidence=dict(type="operator_receipt", reference="later-proof", at_us=now))))
        claim = dict(attempt_id="later", phase="LEG1", bookmaker="FortunaSK", intent_id="first", cents=100)
        for _ in range(2):
            incident = self.bridge.recover_submit(claim)
            self.assertEqual(getattr(incident, "schema", None), "overfill_incident/v1")
            self.assertEqual(incident.accepted_cents, 101)
        self.assertEqual(sum(self.bridge.exposure_cents().values()), 101)

    def test_known_upper_bound_takes_maximum_not_sum(self):
        rec = dict(audit_attempt_id="uncertain", phase="LEG1", bookmaker="FortunaSK",
                   stake_cents=100, observed_cents=101, exposure_upper_cents=102,
                   effective_us=self.clock(), home="A", away="B")
        self.bridge.record_submit_uncertain(rec)
        self.assertEqual(sum(self.bridge.exposure_cents().values()), 102)
        self.assertTrue(self.bridge.record_submit_uncertain(rec).duplicate)
        with self.assertRaises(BetError):
            self.bridge.record_submit_uncertain(dict(rec, exposure_upper_cents=101))
        with self.assertRaises(PilotLedgerError):
            self.bridge.financial_risk()

    def test_open_positions_expose_real_ids_and_no_balances(self) -> None:
        books = self._configure_all_six()
        self.assertEqual(self.bridge.open_positions(books), [])
        self.assertEqual(self.bridge.open_positions([]), [])

        fill = self._leg1_fill()
        r1 = self.bridge.record_leg1_placed(fill)
        positions = self.bridge.open_positions(books)
        self.assertEqual(len(positions), 1)
        pos = positions[0]
        self.assertEqual(pos["ticket_id"], r1.ticket_id)
        self.assertEqual(pos["op_id"], r1.op_id)
        self.assertEqual(pos["external_id"], "FT-2026-0001")
        self.assertEqual(pos["book"], "FortunaSK")
        self.assertEqual(pos["submission"], "accepted")
        self.assertEqual(pos["result"], "open")
        self.assertEqual(pos["accepted_minor"], 700)
        self.assertEqual(pos["accepted_odds"], "2.2")
        self.assertEqual(pos["accepted_us"], fill.accepted_us)
        self.assertIsNone(pos["hold_kind"])
        self.assertIsNone(pos["hold_cents"])
        self.assertEqual(pos["open_cost_cents"], 700)
        for sensitive in ("cash", "available", "balance", "alias"):
            self.assertNotIn(sensitive, pos)
        self.assertEqual(self.bridge.open_positions(["NikeSK"]), [])

        # An uncertain submit is a real open position (unknown submission + hold).
        self.bridge.record_submit_uncertain(PilotUncertainRecord(
            audit_attempt_id="pos-unc-1", bookmaker="NikeSK", phase="LEG1", stake_cents=500,
            effective_us=self.clock.advance_sec(1), reason="timeout",
        ))
        uncertain = self.bridge.open_positions(["NikeSK"])
        self.assertEqual(len(uncertain), 1)
        self.assertEqual(uncertain[0]["submission"], "unknown")
        self.assertEqual(uncertain[0]["book"], "NikeSK")
        self.assertIsNotNone(uncertain[0]["ticket_id"])
        self.assertIsNotNone(uncertain[0]["hold_kind"])
        self.assertGreater(uncertain[0]["hold_cents"], 0)

        # Settlement closes the position; only real ledger state remains.
        self.bridge.reconcile_ticket("LOSS", ticket_id=r1.ticket_id,
                                     at_us=self.clock.advance_sec(1), evidence_ref="pos-loss-1")
        remaining = self.bridge.open_positions(books)
        self.assertEqual([p["ticket_id"] for p in remaining], [uncertain[0]["ticket_id"]])
        with self.assertRaises(PilotLedgerError) as err:
            self.bridge.open_positions(["Stake"])
        self.assertEqual(err.exception.code, "unsupported_bookmaker")
        _assert_conservation(self.ledger, self.acc_ids, "after_open_positions")

    def test_exposure_and_settlement_support_all_six_books(self) -> None:
        books = self._configure_all_six()
        placed = {}
        parent = None
        for i, book in enumerate(books):
            attempt = f"six-{i}"
            if book == "Synottip":
                # Synottip is LEG2-only: record it through a complete arb with a fresh leg1 parent.
                first = replace(self._leg1_fill(attempt_id=attempt, ticket_id=f"SIX-P-{i}"), bookmaker="FortunaSK")
                parent = self.bridge.record_leg1_placed(first)
                second = replace(self._leg2_fill(attempt_id=attempt, ticket_id=f"SIX-L2-{i}"), bookmaker=book)
                arb = PilotArbComplete(attempt, parent.op_id, parent.ticket_id, first.ticket_id,
                                       700, first.odds, second, 40)
                placed[book] = self.bridge.record_arb_complete(arb)
            else:
                fill = replace(self._leg1_fill(attempt_id=attempt, ticket_id=f"SIX-{i}"), bookmaker=book)
                placed[book] = self.bridge.record_leg1_placed(fill)

        exposure = self.bridge.exposure_cents()
        self.assertEqual(set(exposure), set(books))
        expected = {book: 700 for book in books}
        expected["FortunaSK"] = 1400  # own leg1 + the Synottip arb's leg1 parent
        expected["Synottip"] = 800    # leg2 fill stake
        self.assertEqual(exposure, expected)

        # reconcile_ticket settles every one of the six books.
        for i, book in enumerate(books):
            kwargs = dict(ticket_id=placed[book].ticket_id, at_us=self.clock.advance_sec(1),
                          evidence_ref=f"six-settle-{i}")
            if book == "Synottip":
                self.bridge.reconcile_ticket("WIN", gross_cents=1584, credit_ref=f"six-credit-{i}", **kwargs)
            else:
                self.bridge.reconcile_ticket("LOSS", **kwargs)
        self.bridge.reconcile_ticket("LOSS", ticket_id=parent.ticket_id,
                                     at_us=self.clock.advance_sec(1), evidence_ref="six-settle-parent")
        self.assertEqual(self.bridge.exposure_cents(), dict.fromkeys(books, 0))
        self.assertEqual(self.bridge.open_positions(books), [])
        _assert_conservation(self.ledger, self.acc_ids, "after_six_book_settlement")


class LegacyRiskTests(unittest.TestCase):
    def _import(self, mode):
        from ..inspector.tests_bettracker_legacy_reopen import LegacyReopen

        fixture = LegacyReopen()
        self.addCleanup(fixture.doCleanups)
        fixture.start(mode)
        return fixture

    def test_original_settled_credit_and_all_other_bases(self):
        for mode in ("settled", "old", "pending", "loss", "ordinary"):
            with self.subTest(mode=mode):
                fixture = self._import(mode)
                self.assertEqual(fixture.bridge.financial_risk(), (0, 0))

    def test_opening_credit_and_reopened_payment_keep_distinct_costs_after_replay(self):
        from ..inspector.tests_bettracker_legacy_reopen import NOW, payment, _cmd_correct

        f = self._import("settled")
        pin = f.book.read("overview")["last_seq"]
        before = f.days(as_of_seq=pin)
        refund = f.reopen("void", 800)
        with self.subTest(stage="pending"):
            self.assertEqual(f.bridge.financial_risk(), (0, 800))
        f.post("credit", dict(payment(800, 800, NOW, "refund", decision_seq=refund), fee_minor=20))
        with self.subTest(stage="credited"):
            self.assertEqual(f.bridge.financial_risk(), (20, 0))
        # Replaying the acceptance gives opening and later events the same request ID.
        original, fields = f.original
        _cmd_correct(f.book, original, fields["evidence"], fields)
        f.restart()
        self.assertEqual(f.days(as_of_seq=pin), before)
        self.assertEqual(f.bridge.financial_risk(), (20, 0))

    def test_opening_fee_is_charged_once_after_correction(self):
        from ..inspector.tests_bettracker_legacy_reopen import NOW, payment, _cmd_correct

        f = self._import("old")
        with f.book.locked() as db:
            decision, = db.execute("SELECT decision_seq FROM payments WHERE event_seq=?", (f.win_credit,)).fetchone()
        credit = dict(payment(1200, 2520, NOW, "won", decision_seq=decision), fee_minor=17)
        _cmd_correct(f.book, f.win_credit, credit["evidence"], credit)
        f.restart()
        self.assertEqual(f.bridge.financial_risk(), (17, 0))

    def test_opening_credit_cannot_move_cash_again(self):
        f = self._import("settled")
        entry = _bt_journal.Transaction.entry

        def duplicate_cash(tx, *args, **fields):
            if fields.get("kind") == "credit" and fields.get("pnl", 0) > 0:
                fields["cash"] = fields["pnl"] + fields["settled_cost"]
            return entry(tx, *args, **fields)

        with patch.object(_bt_journal.Transaction, "entry", duplicate_cash):
            f.resize(2000)
        with self.assertRaises(PilotLedgerError) as denied:
            f.bridge.financial_risk()
        self.assertEqual(denied.exception.code, "invalid_ticket_split")

    def test_post_reopen_credit_must_move_cash(self):
        from ..inspector.tests_bettracker_legacy_reopen import NOW, payment

        f = self._import("loss")
        refund = f.reopen("void", 800)
        entry = _bt_journal.Transaction.entry

        def missing_cash(tx, *args, **fields):
            return entry(tx, *args, **dict(fields, cash=0))

        with patch.object(_bt_journal.Transaction, "entry", missing_cash):
            f.post("credit", payment(800, 800, NOW, "refund", decision_seq=refund))
        with self.assertRaises(PilotLedgerError) as denied:
            f.bridge.financial_risk()
        self.assertEqual(denied.exception.code, "invalid_ticket_split")


class PilotPositionTests(unittest.TestCase):
    """Actual v2 commands and offline policy evaluation. No submit transitions."""

    books = ("FortunaSK", "NikeSK")

    def setUp(self):
        root = Path(self.enterContext(_private_tmpdir()))
        self.now = T0_US // 1_000_000
        path = root / "positions.db"
        migrate(None, path, now=T0_US)
        self.ledger = self.enterContext(Ledger(path, now=lambda: T0_US))
        self.account = configure(self.ledger, "fortuna", T0_US)
        configure(self.ledger, "nike", T0_US)
        self.bridge = PilotLedgerBridge(self.ledger)
        self.store = PilotStore(root / "pilot.db", clock=lambda: self.now)
        self.addCleanup(self.store.close)
        self.store.update_config(dict(mode="off", auto_keepalive_enabled=False, auto_relogin_enabled=False))
        self.snapshot = dict(sport="tennis", home="Alpha", away="Beta", start=self.now + 3600,
                             event_id="match", canonical_market="h2h")
        semantics = dict(family="winner", way=2, live_axis="score:result")
        legs = [LegQuote(book, "2.10", side, book, "winner", side, self.now - 1,
                         semantics=semantics, event_start_at=self.snapshot["start"])
                for book, side in zip(self.books, ("away", "home"))]
        self.event = dict(self.snapshot, canonical_id="match", legs=[
            dict(bookmaker=l.bookmaker, fixture=l.fixture, outcome=l.outcome, semantics=semantics) for l in legs])
        journal = self.enterContext(ExecutionJournal(root / "journal.db"))
        self.sm = ExecutionStateMachine.plan(journal, "plan", "next", legs=legs, event=self.event,
                                             now_ts=self.now, anchor_euros=7, detected_at=self.now - 3)

    def _accept(self, name, *, manual=False):
        native = dict(bookmaker=self.books[0], fixture=self.books[0], market_id="winner",
                      selection_id="home", outcome="home", description="Alpha", source="prematch")
        accepted = T0_US - 2_000_000
        if manual:
            data = dict(account=self.account, snapshot=self.snapshot, native=native, submission="accepted",
                        details=dict(external_id=name, accepted_minor=700, accepted_odds="2.1",
                                     accepted_us=accepted, evidence=dict(type="operator_receipt", reference=name, at_us=T0_US)))
            version = next(a["version"] for a in self.ledger.read("overview")["accounts"] if a["id"] == self.account)
            detail = self.ledger.apply("owner", request("record_external", data, accounts={self.account: version}))["detail"]
            return detail["op"], detail["ticket"]
        row = self.bridge.record_leg1_placed(PilotLegFill(
            audit_attempt_id=name, ticket_id=name, stake_cents=700, odds="2.1",
            accepted_us=accepted, **self.snapshot, **native))
        return row.op_id, row.ticket_id

    def _command(self, ids, action, **data):
        op, ticket = ids
        operation = self.ledger.read("operations", {"id": op})["items"][0]
        version = next(a["version"] for a in self.ledger.read("overview")["accounts"] if a["id"] == self.account)
        if action != "correct":
            data.update(op=op, ticket=ticket)
        if action == "decision":
            data.update(decided_us=T0_US)
        if action == "credit":
            data.update(credited_us=T0_US, gross_minor=data["cost_minor"], fee_minor=0)
        data.setdefault("evidence", dict(type="account_history", at_us=T0_US,
                                         reference=f"{action}-{ticket}-{operation['version']}"))
        cmd = request(action, data, op=operation["version"], ticket=operation["tickets"][0]["version"],
                      accounts={self.account: version})
        return self.ledger.apply("owner", cmd)["detail"]

    def _evaluate(self, op, exposures):
        accepted = AcceptedTicketRecord(op, self.now - 2, 700, bookmaker=self.books[0])
        result, net = self.sm.evaluate_pre_submit(self.now, accepted_tickets=[accepted], open_exposures=exposures)
        self.assertGreater(net, 0)
        self.assertEqual(self.sm.state.value, "PLANNED")
        return result

    def test_partial_loss_and_pending_credit_occupy_different_principal(self):
        ids = self._accept("mixed")
        self._command(ids, "decision", result="lost", cost_minor=350)
        self.assertEqual(self.bridge.financial_risk(), (350, 350))
        void = self._command(ids, "decision", result="void", cost_minor=350)
        self.assertEqual(self.bridge.financial_risk(), (350, 350))
        self._command(ids, "credit", decision_seq=void["seq"], cost_minor=350)
        self.assertEqual(self.bridge.financial_risk(), (350, 0))
        with self.bridge.submission_snapshot() as db:
            db.execute("UPDATE tickets SET accepted_minor=accepted_minor+1 WHERE id=?", (ids[1],))
            with self.assertRaisesRegex(PilotLedgerError, "split"):
                self.bridge.financial_risk()
            self.assertTrue(db.in_transaction)

    def _crash_slot(self, store):
        store.reserve_attempt(attempt_id="slot", execution_id="next", mode="LIVE", started_at=self.now,
                              match_name="A - B", sport="tennis", market="h2h",
                              pair=self.books, unverified_pilot_override=False)
        store.recover_crashed_in_flight()
        barrier, = store.crash_barriers()
        return barrier

    def _assert_still_open(self, store, barrier):
        with self.assertRaises(PilotConflictError) as denied:
            self.bridge.resolve_pre_dispatch_crash(store, self.sm.journal, barrier.generation)
        self.assertEqual(denied.exception.code, "crash_barrier_open")
        self.assertIn(barrier, store.crash_barriers())
        self.assertFalse(store.get_config().live_enabled)
        self.assertFalse(store._conn.in_transaction)
        self.assertFalse(self.sm.journal.connection.in_transaction)
        self.assertFalse(store._conn.execute("SELECT 1 FROM pilot_finance_v1_resolutions").fetchone())
        self.assertFalse(store._conn.execute(
            "SELECT 1 FROM pilot_config_events WHERE event_type='crash_reconciled'").fetchone())

    def test_pre_dispatch_proof_does_not_cover_unrelated_legacy_claims(self):
        self.sm.abort("stop", self.now)
        day = self.now - 86400
        for outcome, amount in (("ACCEPTED", 100), ("PARTIAL_ACCEPT", 80), ("REJECTED", 80), ("REJECTED", None)):
            with self.subTest(outcome=outcome, observed=amount):
                path = Path(self.store.db_path).with_name(f"{outcome}-{amount}.db")
                now = day
                with PilotStore(path, clock=lambda: now) as store:
                    store.reserve_attempt(attempt_id="old", execution_id="before", mode="LIVE", started_at=day,
                                          match_name="", sport="tennis", market="h2h", pair=self.books,
                                          unverified_pilot_override=False)
                    store._conn.execute("INSERT INTO pilot_submit_intents VALUES('old','LEG1',?,'old',?,100,?,NULL,NULL)",
                                        ("a"*64, self.books[0], day))
                    if amount is not None:
                        store.observe_submit("old", "LEG1", amount)
                    store.resolve_submit("old", "LEG1", outcome)
                    store.finalize_attempt("old", status=pilot_contracts.PilotAttemptStatus.ABORTED,
                                           execution_state="ABORTED", finished_at=day, counts_toward_daily_cap=True)
                    now = self.now
                    barrier = self._crash_slot(store)
                    if amount is None:
                        result = self.bridge.resolve_pre_dispatch_crash(store, self.sm.journal, barrier.generation)
                        self.assertEqual(result.resolved_at, self.now)
                        self.assertEqual(self.bridge.one_shot_risk(store), (0, 0))
                        continue
                    self._assert_still_open(store, barrier)
                    store.update_config({"acknowledge_halt": True})
                with PilotStore(path, clock=lambda: self.now) as peer:
                    self._assert_still_open(peer, barrier)

    def test_separate_open_generation_blocks_pre_dispatch_resolution(self):
        self.store.reserve_attempt(attempt_id="other", execution_id="before", mode="LIVE", started_at=self.now,
                                   match_name="", sport="tennis", market="h2h", unverified_pilot_override=False)
        self.store.finalize_attempt("other", status=pilot_contracts.PilotAttemptStatus.ABORTED,
                                    execution_state="ABORTED", finished_at=self.now, counts_toward_daily_cap=True)
        barrier = self._crash_slot(self.store)
        self.sm.abort("stop", self.now)
        self.store._conn.execute("INSERT INTO pilot_finance_v1_crashes(reservation_id,opened_at) VALUES('other',?)",
                                 (self.now,))
        self._assert_still_open(self.store, barrier)

    def test_pre_dispatch_proof_does_not_clear_unbound_overfill_or_manual_uncertainty(self):
        self.store.reserve_attempt(attempt_id="other", execution_id="before", mode="LIVE", started_at=self.now,
                                   match_name="", sport="tennis", market="h2h", unverified_pilot_override=False)
        self.store.finalize_attempt("other", status=pilot_contracts.PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED,
                                    execution_state="LEG1_UNCERTAIN", finished_at=self.now, counts_toward_daily_cap=True)
        self.store.update_config({"acknowledge_halt": True})
        barrier = self._crash_slot(self.store)
        self.sm.abort("stop", self.now)
        with self.subTest(case="pre-intent"):
            self._assert_still_open(self.store, barrier)
        # A legacy writer recorded a fill after the store was opened.
        self.store._conn.execute("INSERT INTO pilot_submit_intents VALUES('other','LEG1',?,'old',?,100,?,101,'ACCEPTED')",
                                 ("a"*64, self.books[0], self.now))
        with PilotStore(self.store.db_path, clock=lambda: self.now) as peer:
            self.assertEqual(len(peer.overfill_incidents()), 1)
            peer.update_config({"acknowledge_halt": True})
            self._assert_still_open(peer, barrier)

    def test_pre_dispatch_proof_cannot_ignore_settled_ticket_before_metadata(self):
        barrier = self._crash_slot(self.store)
        self.sm.abort("stop", self.now)
        with patch.object(self.bridge, "_append_pilot_event", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self._accept("slot")
        with self.ledger.locked() as db:
            self.assertFalse(db.execute("SELECT 1 FROM events WHERE json_extract(data,'$.audit_attempt_id')='slot'").fetchone())
            op, ticket = db.execute("SELECT op,ticket FROM events WHERE kind='record_external'").fetchone()
        self._command((op, ticket), "decision", result="lost", cost_minor=700)
        _cmd(self.ledger, "close", {}, op=op)
        self.assertEqual(self.bridge.financial_risk(), (700, 0))
        self._assert_still_open(self.store, barrier)

    def test_verified_abort_never_replenishes_a_v1_reservation(self):
        plan = dict(revision="a"*40, pair=self.books, market_id="h2h", selection_ids=("away", "home"),
                    stakes_cents=(100, 100))
        approval = dict(plan, schema="financial_approval/v1", approval_id="synthetic", max_loss_cents=200,
                        daily_loss_cap_cents=200, issued_at=self.now-1, expires_at=self.now+60, revoked=False,
                        one_shot_token_digest="b"*64)
        with self.ledger.locked() as db:
            balances = tuple(r[0] for r in db.execute(
                "SELECT SUM(cash) FROM entries JOIN accounts ON entries.account=accounts.id GROUP BY book ORDER BY book"))
        self.bridge.reserve_one_shot(self.store, approval=approval, **plan, attempt_id="slot", execution_id="next",
                                     fees_cents=(0, 0), balances_cents=balances)
        self.store.recover_crashed_in_flight()
        self.sm.abort("stop", self.now)
        barrier, = self.store.crash_barriers()
        self.assertEqual(self.bridge.one_shot_risk(self.store), (0, 200))
        resolved = self.bridge.resolve_pre_dispatch_crash(self.store, self.sm.journal, barrier.generation)
        self.store.update_config({"acknowledge_halt": True})
        with PilotStore(self.store.db_path, clock=lambda: self.now) as peer:
            self.assertEqual(self.bridge.resolve_pre_dispatch_crash(peer, self.sm.journal, barrier.generation), resolved)
            self.assertEqual(self.bridge.one_shot_risk(peer), (0, 200))
            self.assertIn("one_shot_consumed", peer.build_status()["enable_live_blockers"])
            self.assertFalse(peer.get_config().live_enabled)

    def test_only_pre_dispatch_abort_can_close_without_provider_proofs(self):
        barrier = self._crash_slot(self.store)

        def resolve(generation=barrier.generation):
            return self.bridge.resolve_pre_dispatch_crash(self.store, self.sm.journal, generation)

        with self.assertRaises(PilotConflictError):
            resolve()
        self.sm.abort("stop", self.now)
        with self.assertRaises(PilotConflictError):
            resolve(barrier.generation + 1)
        check = self.bridge._submit_debit_tx

        def verify(db, *args, **kwargs):
            self.assertTrue(db.in_transaction)
            self.assertTrue(self.sm.journal.connection.in_transaction)
            self.assertTrue(self.store._conn.in_transaction)
            self.assertFalse(self.store._conn.execute("SELECT 1 FROM pilot_finance_v1_resolutions").fetchone())
            return check(db, *args, **kwargs)

        with patch.object(self.bridge, "_submit_debit_tx", side_effect=verify) as checked, \
                patch.object(self.store, "_append_event_tx", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                resolve()
            self.assertEqual(checked.call_count, 2)
        self.assertIsNone(self.store.crash_barriers()[0].resolved_at)
        self.assertTrue(self.store.get_config().halted)
        resolved = resolve()
        self.assertEqual(resolved.resolved_at, self.now)
        self.assertEqual(resolve(), resolved)
        self.assertEqual(self.bridge.one_shot_risk(self.store), (0, 0))
        self.assertTrue(self.store.get_config().halted)
        self.assertFalse(self.store.get_config().live_enabled)
        self._accept("other")
        with self.assertRaisesRegex(PilotConflictError, "crash_barrier_open"):
            resolve()
        self.assertEqual(self.store.crash_barriers(), (resolved,))

    def test_zero_exposure_includes_pending_credits_of_other_attempts(self):
        self.store.reserve_attempt(attempt_id="slot", execution_id="next", mode="LIVE", started_at=self.now,
                                   match_name="A - B", sport="tennis", market="h2h",
                                   pair=self.books, unverified_pilot_override=False)
        self.store.recover_crashed_in_flight()
        self.sm.abort("stop", self.now)
        ids = self._accept("other")
        self._command(ids, "decision", result="void", cost_minor=700)
        with self.assertRaises(PilotConflictError):
            self.bridge.resolve_pre_dispatch_crash(self.store, self.sm.journal, 1)
        self.assertIsNone(self.store.crash_barriers()[0].resolved_at)

    def test_partial_decision_cannot_admit_opposite_direction_without_pilot_history(self):
        for manual in (True, False):
            for result, credit in (("void", False), ("lost", False), ("void", True)):
                ids = self._accept(f"old-{manual}-{result}-{credit}", manual=manual)
                before, = self.bridge.open_positions(self.books)
                with self.assertRaises(PilotConflictError) as denied:
                    self.store.positions("next", [before])
                self.assertEqual(denied.exception.code, "unmapped_exposure")
                decision = self._command(ids, "decision", result=result, cost_minor=350)
                if credit:
                    self._command(ids, "credit", decision_seq=decision["seq"], cost_minor=350)
                with self.subTest(manual=manual, result=result, credit=credit), self.bridge.submission_snapshot() as db:
                    t = self.ledger.read("operations", {"id": ids[0]})["items"][0]["tickets"][0]
                    pending = 350 if result == "void" and not credit else 0
                    self.assertEqual((t["open_minor"], t["pending_cost_minor"]), (350, pending))
                    self.assertEqual(self.bridge.exposure_cents(require_active=self.books)[self.books[0]], 350 + pending)
                    native = t["native"]
                    control = OpenExposure(ids[0], native["bookmaker"], self.snapshot, outcome=native["outcome"],
                                           fixture=native["fixture"], open_cents=t["open_minor"])
                    self.assertEqual(self._evaluate(ids[0], [control]).block_codes, ("same_direction_opposite",))
                    self.assertTrue(self._evaluate(ids[0], []).allowed)
                    rows = self.bridge.open_positions(self.books)
                    self.assertTrue(db.in_transaction)
                    try:
                        prior = self.store.positions("next", rows)
                    except PilotConflictError as exc:
                        self.assertEqual(exc.code, "unmapped_exposure")
                    else:
                        actual = self._evaluate(ids[0], live.exposures(prior, self.event))
                        self.assertFalse(actual.allowed, "partial decision silently admitted opposite direction")
                        self.assertIn("same_direction_opposite", actual.block_codes)
                    self.assertEqual(rows, [dict(before, result=result, open_minor=350, open_cost_cents=350 + pending)])
                    self.assertFalse(live.open_first_leg(rows, before["attempt_id"], *ids, self.books[0],
                                                         before["external_id"], 700, "2.1"))
                self._command(ids, "decision", result="lost", cost_minor=350)
                self.assertEqual(self.bridge.open_positions(self.books), [])
                if result == "void" and not credit:
                    self._command(ids, "credit", decision_seq=decision["seq"], cost_minor=350)
        self.assertFalse(self.store.pending_submits())
        self.assertFalse(self.store.get_config().live_enabled)

    def test_pending_only_correction_reopen_and_mixed_result(self):
        ids = self._accept("corrected")
        full = self._command(ids, "decision", result="void", cost_minor=700)
        self.assertEqual(self.bridge.open_positions(self.books), [])
        self.assertEqual(self.bridge.exposure_cents()[self.books[0]], 700)
        self._command(ids, "correct", target_seq=full["seq"], reason="partial",
                      replacement=dict(result="void", decided_us=T0_US, cost_minor=300))
        self.assertEqual([r["open_minor"] for r in self.bridge.open_positions(self.books)], [400])
        loss = self._command(ids, "decision", result="lost", cost_minor=400)
        self.assertEqual(self.bridge.open_positions(self.books), [])
        self._command(ids, "decision", result="won", cost_minor=399,
                      reopens_seq=loss["seq"], debited_us=T0_US, debit_minor=0)
        with self.bridge.submission_snapshot() as db:
            changes = db.total_changes
            last, = self.bridge.open_positions(self.books)
            self.assertEqual((last["result"], last["open_minor"], last["open_cost_cents"]), ("mixed", 1, 700))
            self.assertEqual(db.total_changes, changes)
            self.assertTrue(db.in_transaction)
            _bt_journal.verify(db)

    def test_partial_and_unknown_survive_together_and_unverified_decision_has_no_effect(self):
        ids = self._accept("partial")
        self._command(ids, "decision", result="won", cost_minor=314)
        self._command(ids, "decision", result="lost", cost_minor=386,
                      evidence=dict(type="operator_attestation", reference="weak", at_us=T0_US))
        unknown = self.bridge.record_submit_uncertain(PilotUncertainRecord(
            "partial", self.books[0], "LEG1", 500, T0_US, "timeout"))
        rows = self.bridge.open_positions(self.books)
        self.assertCountEqual([r["ticket_id"] for r in rows], [ids[1], unknown.ticket_id])
        partial = next(r for r in rows if r["ticket_id"] == ids[1])
        self.assertEqual((partial["open_minor"], partial["open_cost_cents"]), (386, 700))
        self.assertEqual(self.bridge.exposure_cents()[self.books[0]], 1200)
        with self.assertRaises(PilotLedgerError) as denied:
            self.bridge.exposure_cents(require_active=self.books)
        self.assertEqual(denied.exception.code, "unresolved_submit")
        # A partial and a hold on the same book cannot both represent one
        # intent. Even a current-attempt exclusion must not hide this ambiguity.
        for order in (rows, rows[::-1]):
            with self.assertRaises(PilotConflictError) as conflict:
                self.store.positions("partial", order)
            self.assertEqual(conflict.exception.code, "unmapped_exposure")

    def test_inconsistent_split_fails_closed_in_callers_transaction(self):
        ids = self._accept("inconsistent")
        self._command(ids, "decision", result="lost", cost_minor=700)
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with self.bridge.submission_snapshot() as db:
                # Simulate incomplete evidence for the newly added cost, then roll back.
                db.execute("UPDATE tickets SET accepted_minor=701 WHERE id=?", (ids[1],))
                with self.assertRaises(PilotLedgerError) as denied:
                    self.bridge.open_positions(self.books)
                self.assertEqual(denied.exception.code, "invalid_ticket_split")
                with self.assertRaises((PilotLedgerError, BetError)):
                    self.bridge.financial_risk()
                self.assertTrue(db.in_transaction)
                raise RuntimeError("rollback")
        self.assertEqual(self.bridge.open_positions(self.books), [])

    def test_pilot_history_survives_closure_and_current_exclusion_is_local(self):
        ids = self._accept("prior")
        old = dict(self.event, legs=[dict(self.event["legs"][0], outcome="home")])
        # A previous reservation and accepted intent, without arming the pilot.
        def reserve(name, record):
            self.store.reserve_attempt(attempt_id=name, execution_id=name, mode="LIVE", started_at=self.now,
                                       match_name="Alpha vs Beta", sport="tennis", market="h2h",
                                       unverified_pilot_override=False, position=record)
        reserve("prior", old)
        self.store._conn.execute("INSERT INTO pilot_submit_intents VALUES('prior','LEG1',?,'prior',?,700,?,700,'ACCEPTED')",
                                 ("a" * 64, self.books[0], self.now - 2))
        self.store._conn.execute("UPDATE pilot_attempts SET status='HEDGED' WHERE attempt_id='prior'")
        self.store._conn.execute("UPDATE pilot_config SET active_attempt_id=NULL")
        decision = self._command(ids, "decision", result="void", cost_minor=350)
        with self.assertRaisesRegex(PilotPreconditionError, "same_direction_opposite"):
            reserve("next", self.event)
        rows = self.bridge.open_positions(self.books)
        self.assertFalse(self.store.positions("prior", rows))
        positions = self.store.positions("next", rows)
        exposures = live.exposures(positions, self.event)
        self.assertEqual(self._evaluate(ids[0], exposures).block_codes, ("same_direction_opposite",))
        self.assertEqual([e.open_cents for e in exposures], [350])
        other = self._accept("manual", manual=True)
        self._command(other, "decision", result="lost", cost_minor=699)
        rows = self.bridge.open_positions([*self.books, "fortuna"])
        self.assertCountEqual([r["ticket_id"] for r in rows], [ids[1], other[1]])
        for exclude in ("next", "prior"):
            with self.assertRaises(PilotConflictError) as veto:
                self.store.positions(exclude, rows)
            self.assertEqual(veto.exception.code, "unmapped_exposure")
        self._command(other, "decision", result="lost", cost_minor=1)
        self._command(ids, "decision", result="lost", cost_minor=350)
        self._command(ids, "credit", decision_seq=decision["seq"], cost_minor=350)
        op = self.ledger.read("operations", {"id": ids[0]})["items"][0]
        self.ledger.apply("owner", request("close", dict(op=ids[0]), op=op["version"]))
        self.assertEqual(self.bridge.open_positions(self.books), [])
        self.assertEqual(live.risk_reason(self.event, self.store.positions("next", [])), "same_direction_opposite")
        with self.assertRaisesRegex(PilotPreconditionError, "same_direction_opposite"):
            reserve("next", self.event)
        self.assertFalse(self.store.get_config().live_enabled)


if __name__ == "__main__":
    unittest.main()
