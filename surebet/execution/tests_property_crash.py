"""Seeded randomized property and crash-recovery test suite (>= 2,400 scenarios).

Exercises every state boundary, bookmaker ordering invariant, Stake x SYNOTtip
pair risk block, active-hold daily limits (BUG-16), swapped-orientation & alias
direction symmetry (BUG-17), kill-switch fail-closed gate, DST/midnight policy
boundaries, live odds crashes, partial/capped Leg 1, Leg 2 prepare failures,
uncertain-state retry prohibition, dual-proof allowlist/independence/balance-delta
rejection, idempotency replay/conflict, and SQLite WAL before_commit / after_commit
/ mid-recovery crash-recovery across >= 2,400 deterministic scenarios.
Pure Python stdlib only, 100% offline.
"""
from __future__ import annotations

import random
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from surebet.execution.calculator import parse_price_fraction, worst_net_cents
from surebet.execution.journal import (
    BalanceDeltaInsufficientError,
    ExecutionJournal,
    ExecutionNotFoundError,
    ExecutionState,
    IdempotencyConflictError,
    InvalidStateTransitionError,
    StornoConfirmationError,
    TERMINAL_STATES,
    UncertainOutcomeRetryForbiddenError,
)
from surebet.execution.policy import (
    AcceptedTicketRecord,
    ActiveHoldRecord,
    BRATISLAVA_TZ,
    EventIdentity,
    ExecutionPolicy,
    LegQuote,
    OpenExposure,
)
from surebet.execution.state_machine import (
    ALLOWED_TRANSITIONS,
    BalanceDeltaObservation,
    CancellationProof,
    ExecutionStateMachine,
    LedgerRefundConfirmation,
    ProviderOutcomeProof,
    SubmissionProof,
)
from surebet.execution.storno import VERIFIED_ONLINE_CANCELLABLE, canonical_bookmaker

NUM_SCENARIOS = 2_400
SEED = 20261215


class _SimulatedCrash(BaseException):
    """Distinct from Exception so accidental broad catches never swallow a simulated crash."""


def _crash_at(stage_name: str):
    def _hook(stage: str) -> None:
        if stage == stage_name:
            raise _SimulatedCrash(f"simulated crash at {stage}")

    return _hook


def _submission(sm, phase, ref, observed, **fill):
    leg = sm.leg1 if phase == 1 else sm.leg2
    return SubmissionProof(leg.bookmaker, ref, observed, intent_id=f"{sm.execution_id}:LEG{phase}",
                           fixture=leg.fixture, market_id=leg.market_id, selection_id=leg.selection_id,
                           outcome=leg.outcome, evidence_type="provider_ticket_query" if fill else "provider_rejection_receipt",
                           **fill)


class PropertyAndCrashSuiteTests(unittest.TestCase):
    def test_2400_randomized_property_and_crash_scenarios(self) -> None:
        rng = random.Random(SEED)
        all_books = [
            "FortunaSK",
            "Fortuna SK",
            "NikeSK",
            "Niké",
            "Tipos",
            "eTipos",
            "TipsportSK",
            "MonacoBetSK",
            "Synottip",
            "SYNOT tip",
            "Stake",
            "Stake.com",
            "UnverifiedBook",
        ]
        # Candidate base timestamps covering normal daytime, overnight, spring-forward DST, fall-back DST.
        anchor_times = [
            datetime(2026, 12, 15, 12, 0, tzinfo=BRATISLAVA_TZ).timestamp(),
            datetime(2026, 12, 14, 23, 58, tzinfo=BRATISLAVA_TZ).timestamp(),
            datetime(2026, 3, 29, 0, 58, tzinfo=timezone.utc).timestamp(),  # spring-forward night
            datetime(2026, 10, 25, 0, 30, tzinfo=timezone.utc).timestamp(),  # fall-back fold=0
            datetime(2026, 10, 25, 1, 30, tzinfo=timezone.utc).timestamp(),  # fall-back fold=1
        ]

        crash_modes = [
            "none",
            "pre_commit_plan",
            "pre_commit_leg1",
            "mid_leg1",
            "pre_commit_leg1_outcome",
            "after_leg1_accepted",
            "pre_commit_recalc",
            "after_recalc",
            "pre_commit_leg2",
            "mid_leg2",
            "pre_commit_leg2_outcome",
            "after_leg2_rejected",
            "pre_commit_storno",
            "mid_storno",
            "pre_commit_storno_confirm",
            "mid_recovery",
        ]

        states_seen: set[ExecutionState] = set()
        terminal_counts: dict[ExecutionState, int] = {s: 0 for s in TERMINAL_STATES}
        crash_reopen_count = 0
        before_commit_crashes = 0
        recovery_crashes = 0
        idempotency_checks = 0
        balance_delta_rejections = 0
        duplicate_ref_rejections = 0
        uncertain_retry_blocks = 0
        stake_synottip_blocks = 0
        jurisdiction_blocks = 0
        kill_switch_blocks = 0
        leg2_prepare_fail_paths = 0
        active_hold_evaluations = 0
        swapped_exposure_evaluations = 0

        with tempfile.TemporaryDirectory() as tmp_dir:
            # Reuse 32 WAL database files (75 scenarios each) for fast, genuine file-backed WAL close/reopen.
            db_paths = [Path(tmp_dir) / f"wal_{k:02d}.sqlite3" for k in range(32)]

            for idx in range(NUM_SCENARIOS):
                db_path = db_paths[idx % len(db_paths)]
                exec_id = f"prop-{idx:04d}"
                seq_cmd = 0

                def next_cmd(tag: str) -> str:
                    nonlocal seq_cmd
                    seq_cmd += 1
                    return f"{exec_id}:{seq_cmd}:{tag}"

                # Pick 2 distinct canonical bookmakers (sometimes explicitly exercising Stake x SYNOTtip).
                if idx % 29 == 0:
                    b1, b2 = rng.choice([("Stake", "Synottip"), ("SYNOT tip", "Stake.com"), ("Stake", "SYNOT tip")])
                else:
                    while True:
                        b1, b2 = rng.sample(all_books, 2)
                        if canonical_bookmaker(b1) != canonical_bookmaker(b2):
                            break

                is_stake_synottip = {canonical_bookmaker(b1), canonical_bookmaker(b2)} == {"Stake", "Synottip"}
                has_stake = "Stake" in {canonical_bookmaker(b1), canonical_bookmaker(b2)}
                base_now = rng.choice(anchor_times) + rng.uniform(0, 120)
                detected_at = base_now - rng.uniform(2.0, 12.0)

                # Generate odds covering negative/zero, BUG-07 near-cliff, normal (<10%), mid (10..20%), high (>=20%).
                mode_odds = idx % 7
                if mode_odds == 0:
                    p1, p2 = "1.95", "1.95"  # non-surebet
                elif mode_odds == 1:
                    p1 = f"{rng.uniform(2.50, 3.10):.2f}"
                    p2 = f"{rng.uniform(2.50, 3.10):.2f}"  # >=20% ROI
                elif mode_odds == 2:
                    p1 = f"{rng.uniform(2.22, 2.40):.2f}"
                    p2 = f"{rng.uniform(2.22, 2.40):.2f}"  # 10..20% ROI
                elif mode_odds == 3:
                    p1, p2 = "2.009999995", "2.009999995"  # BUG-07 exact 0-cent break-even cliff!
                else:
                    p1 = f"{rng.uniform(2.05, 2.18):.2f}"
                    p2 = f"{rng.uniform(2.05, 2.18):.2f}"  # 2.5..9% ROI

                if rng.random() < 0.12:
                    conf1 = base_now - rng.uniform(16.0, 35.0)
                    conf2 = base_now - rng.uniform(1.0, 10.0)
                elif rng.random() < 0.12:
                    conf1 = detected_at - 1.0  # pre-detection
                    conf2 = detected_at
                else:
                    conf1 = base_now - rng.uniform(0.5, 5.0)
                    conf2 = base_now - rng.uniform(0.5, 5.0)

                is_overnight_now = (idx % 5) in (1, 2, 3, 4)
                if is_overnight_now and rng.random() < 0.75:
                    start_hm, end_hm = "22:00", "05:00"
                elif rng.random() < 0.18:
                    start_hm, end_hm = "08:00", "22:00"
                else:
                    start_hm, end_hm = "00:00", "23:59"

                daily_limit = rng.choice([2, 3, 4, 8])
                daily_cap_cents = rng.choice([0, 2500, 3000, 6000])
                per_arb_cap_cents = rng.choice([1500, 2500, 4000])
                per_leg_cap_cents = rng.choice([800, 1500, 2500])
                spacing_sec = rng.choice([0, 300, 3600])
                settlement_completed = rng.choices(["verified", "unverified", "incompatible"], weights=[88, 6, 6])[0]
                kill_switch = rng.random() < 0.04

                ev = EventIdentity(
                    event_id=f"ev-{idx}",
                    sport="soccer",
                    home="HomeFC",
                    away="AwayFC",
                    start=int(base_now + 7200),
                )
                l_a = LegQuote(
                    bookmaker=b1,
                    price=p1,
                    outcome="home",
                    fixture=f"fx-{idx}-a",
                    market_id="winner", selection_id="home",
                    confirmed_at=conf1,
                    semantics={"family": "winner", "way": 3},
                    event_start_at=base_now + 7200.0,
                )
                l_b = LegQuote(
                    bookmaker=b2,
                    price=p2,
                    outcome="away",
                    fixture=f"fx-{idx}-b",
                    market_id="winner", selection_id="away",
                    confirmed_at=conf2,
                    semantics={"family": "winner", "way": 3},
                    event_start_at=base_now + 7200.0,
                )

                accepted_tickets: list[AcceptedTicketRecord] = []
                if rng.random() < 0.22:
                    accepted_tickets.append(
                        AcceptedTicketRecord(
                            op_id=f"ext-{idx}",
                            accepted_at=base_now - rng.uniform(60.0, 2400.0),
                            stake_cents=rng.choice([1000, 2000, 2500]),
                            currency=rng.choice(["EUR", "EUR", "USD"]),
                        )
                    )

                active_holds: list[ActiveHoldRecord] = []
                if rng.random() < 0.14:
                    active_hold_evaluations += 1
                    active_holds.append(
                        ActiveHoldRecord(
                            op_id=f"hold-{idx}",
                            stake_cents=rng.choice([500, 1200, 2500]),
                            currency=rng.choice(["EUR", "EUR", "USD"]),
                            bookmaker=b1,
                            ticket_count=rng.choice([1, 2]),
                        )
                    )

                open_exposures: list[OpenExposure] = []
                if rng.random() < 0.16:
                    use_swapped = rng.random() < 0.5
                    if use_swapped:
                        swapped_exposure_evaluations += 1
                        exp_ev = EventIdentity(
                            sport="soccer",
                            home="AwayFC",
                            away="HomeFC",
                            start=int(base_now + 7200),
                        )
                    else:
                        exp_ev = ev
                    open_exposures.append(
                        OpenExposure(
                            op_id=f"open-{idx}",
                            bookmaker=b1,
                            event=exp_ev,
                            outcome=rng.choice(["home", "away", "Over 2.5", "1X", "home_or_away"]),
                            semantics={"family": "winner", "way": 3} if rng.random() < 0.65 else None,
                        )
                    )

                pol = ExecutionPolicy(
                    daily_ticket_limit=daily_limit,
                    daily_turnover_cap_cents=daily_cap_cents,
                    per_arb_cap_cents=per_arb_cap_cents,
                    per_leg_cap_cents=per_leg_cap_cents,
                    active_hours_start=start_hm,
                    active_hours_end=end_hm,
                    spacing_sec=spacing_sec,
                    two_leg_only=True,
                )

                crash_target = crash_modes[idx % len(crash_modes)]

                journal = ExecutionJournal(db_path)
                try:
                    cmd_plan = next_cmd("plan")
                    if crash_target == "pre_commit_plan":
                        with self.assertRaises(_SimulatedCrash):
                            ExecutionStateMachine.plan(
                                journal,
                                cmd_plan,
                                exec_id,
                                legs=(l_a, l_b),
                                policy=pol,
                                now_ts=base_now,
                                event=ev,
                                detected_at=detected_at,
                                settlement_completed=settlement_completed,
                                crash_hook=_crash_at("before_commit"),
                            )
                        before_commit_crashes += 1
                        journal.close()
                        journal = ExecutionJournal(db_path)
                        crash_reopen_count += 1
                        with self.assertRaises(ExecutionNotFoundError):
                            journal.get_execution(exec_id)

                    sm = ExecutionStateMachine.plan(
                        journal,
                        cmd_plan,
                        exec_id,
                        legs=(l_a, l_b),
                        policy=pol,
                        now_ts=base_now,
                        event=ev,
                        detected_at=detected_at,
                        settlement_completed=settlement_completed,
                    )
                    states_seen.add(sm.state)

                    # Invariant: verified online-cancellable book ALWAYS selected as Leg 1 when paired with non-cancellable!
                    pair_has_verified = (
                        canonical_bookmaker(b1) in VERIFIED_ONLINE_CANCELLABLE
                        or canonical_bookmaker(b2) in VERIFIED_ONLINE_CANCELLABLE
                    )
                    if pair_has_verified:
                        self.assertIn(canonical_bookmaker(sm.leg1.bookmaker), VERIFIED_ONLINE_CANCELLABLE)

                    if idx % 11 == 0:
                        idempotency_checks += 1
                        with self.assertRaises(IdempotencyConflictError):
                            ExecutionStateMachine.plan(
                                journal,
                                cmd_plan,
                                exec_id,
                                legs=(l_a, l_b),
                                policy=pol,
                                now_ts=base_now + 1.0,
                                anchor_euros=1 if sm.runtime["planned_leg1_cents"] != 100 else 2,
                                event=ev,
                                detected_at=detected_at,
                                settlement_completed=settlement_completed,
                            )

                    if crash_target == "pre_commit_leg1":
                        cmd_pre = next_cmd("pre_crash")
                        with self.assertRaises(_SimulatedCrash):
                            sm.begin_leg1_submit(
                                cmd_pre,
                                base_now,
                                accepted_tickets=accepted_tickets,
                                active_holds=active_holds,
                                open_exposures=open_exposures,
                                kill_switch_active=kill_switch,
                                crash_hook=_crash_at("before_commit"),
                            )
                        before_commit_crashes += 1
                        journal.close()
                        journal = ExecutionJournal(db_path)
                        sm, rec = ExecutionStateMachine.recover(journal, exec_id, now_ts=base_now + 0.1)
                        crash_reopen_count += 1
                        self.assertEqual(rec.state, ExecutionState.PLANNED)
                        self.assertEqual(len(rec.intents), 0)

                    cmd_b1 = next_cmd("b1")
                    if crash_target in ("mid_leg1", "mid_recovery"):
                        try:
                            sm.begin_leg1_submit(
                                cmd_b1,
                                base_now,
                                accepted_tickets=accepted_tickets,
                                active_holds=active_holds,
                                open_exposures=open_exposures,
                                kill_switch_active=kill_switch,
                                crash_hook=_crash_at("after_commit"),
                            )
                        except _SimulatedCrash:
                            journal.close()
                            journal = ExecutionJournal(db_path)
                            crash_reopen_count += 1
                            if crash_target == "mid_recovery" and journal.get_execution(exec_id).state == ExecutionState.LEG1_SUBMITTING:
                                with self.assertRaises(_SimulatedCrash):
                                    ExecutionStateMachine.recover(
                                        journal, exec_id, now_ts=base_now + 0.4, crash_hook=_crash_at("before_commit")
                                    )
                                recovery_crashes += 1
                                before_commit_crashes += 1
                                journal.close()
                                journal = ExecutionJournal(db_path)
                                crash_reopen_count += 1
                            sm, rec1 = ExecutionStateMachine.recover(journal, exec_id, now_ts=base_now + 0.5)
                            states_seen.add(sm.state)
                            if sm.state == ExecutionState.ABORTED:
                                self.assertFalse(rec1.recovered_from_inflight)
                            else:
                                self.assertEqual(sm.state, ExecutionState.LEG1_UNCERTAIN)
                                self.assertTrue(rec1.recovered_from_inflight)
                                _, rec1_b = ExecutionStateMachine.recover(journal, exec_id, now_ts=base_now + 0.6)
                                self.assertFalse(rec1_b.recovered_from_inflight)
                                with self.assertRaises(UncertainOutcomeRetryForbiddenError):
                                    sm.begin_leg1_submit(next_cmd("retry_l1"), base_now + 0.6)
                                uncertain_retry_blocks += 1
                    else:
                        sm.begin_leg1_submit(
                            cmd_b1,
                            base_now,
                            accepted_tickets=accepted_tickets,
                            active_holds=active_holds,
                            open_exposures=open_exposures,
                            kill_switch_active=kill_switch,
                        )
                        if idx % 7 == 0:
                            idempotency_checks += 1
                            rep1 = sm.begin_leg1_submit(
                                cmd_b1,
                                base_now,
                                accepted_tickets=accepted_tickets,
                                active_holds=active_holds,
                                open_exposures=open_exposures,
                                kill_switch_active=kill_switch,
                            )
                            self.assertTrue(rep1.replayed)
                            self.assertFalse(rep1.external_submit_allowed)

                    # Hard safety assertions: Stake (SR jurisdiction-blocked), Stake x SYNOTtip, non-online Leg 1, and kill-switch NEVER submit!
                    if is_stake_synottip:
                        self.assertEqual(sm.state, ExecutionState.ABORTED)
                        self.assertIn("policy_blocked_pair", sm.runtime.get("pre_submit_blocks", []))
                        self.assertEqual(len(journal.list_intents(exec_id)), 0)
                        stake_synottip_blocks += 1
                    if has_stake:
                        self.assertEqual(sm.state, ExecutionState.ABORTED)
                        self.assertIn("jurisdiction_blocked", sm.runtime.get("pre_submit_blocks", []))
                        self.assertEqual(len(journal.list_intents(exec_id)), 0)
                        jurisdiction_blocks += 1
                    if kill_switch:
                        self.assertEqual(sm.state, ExecutionState.ABORTED)
                        self.assertIn("policy_kill_switch", sm.runtime.get("pre_submit_blocks", []))
                        self.assertEqual(len(journal.list_intents(exec_id)), 0)
                        kill_switch_blocks += 1
                    if not pair_has_verified:
                        self.assertEqual(sm.state, ExecutionState.ABORTED)

                    states_seen.add(sm.state)
                    if sm.state == ExecutionState.ABORTED:
                        self._verify_final_invariants(journal, exec_id, sm, terminal_counts)
                        continue

                    t_step = base_now + 1.0
                    planned1 = int(sm.runtime["planned_leg1_cents"])

                    if sm.state == ExecutionState.LEG1_SUBMITTING and crash_target == "pre_commit_leg1_outcome":
                        with self.assertRaises(_SimulatedCrash):
                            sm.confirm_leg1(
                                next_cmd("c1_pre"),
                                t_step,
                                ticket_id=f"T1-{idx}",
                                accepted_cents=planned1,
                                accepted_odds=sm.leg1.price,
                                accepted_at=t_step,
                                crash_hook=_crash_at("before_commit"),
                            )
                        before_commit_crashes += 1
                        journal.close()
                        journal = ExecutionJournal(db_path)
                        sm, rec_l1o = ExecutionStateMachine.recover(journal, exec_id, now_ts=t_step + 0.1)
                        crash_reopen_count += 1
                        self.assertEqual(rec_l1o.state, ExecutionState.LEG1_UNCERTAIN)
                        self.assertTrue(rec_l1o.recovered_from_inflight)

                    if sm.state == ExecutionState.LEG1_UNCERTAIN:
                        l1_rec = rng.choice(["confirmed", "capped", "rejected", "manual"])
                        if l1_rec == "capped" and planned1 < 200:
                            l1_rec = "confirmed"
                        if l1_rec == "manual":
                            sm.reconcile_leg1(next_cmd("rec1"), t_step, outcome="manual", reason="prop_manual")
                        elif l1_rec == "rejected":
                            sm.reconcile_leg1(
                                next_cmd("rec1"),
                                t_step,
                                outcome="rejected",
                                proof=_submission(sm, 1, f"PR-{idx}", t_step),
                            )
                        elif l1_rec == "capped":
                            cap_c = rng.randint(101, planned1 - 1)
                            sm.reconcile_leg1(
                                next_cmd("rec1"),
                                t_step,
                                outcome="capped",
                                proof=ProviderOutcomeProof(sm.leg1.bookmaker, f"PC-{idx}", t_step, ticket_id=f"T1-{idx}"),
                                accepted_cents=cap_c,
                                accepted_odds=sm.leg1.price,
                                accepted_at=t_step,
                            )
                        else:
                            sm.reconcile_leg1(
                                next_cmd("rec1"),
                                t_step,
                                outcome="confirmed",
                                proof=ProviderOutcomeProof(sm.leg1.bookmaker, f"PK-{idx}", t_step, ticket_id=f"T1-{idx}"),
                                accepted_cents=planned1,
                                accepted_odds=sm.leg1.price,
                                accepted_at=t_step,
                            )
                    elif sm.state == ExecutionState.LEG1_SUBMITTING:
                        l1_out = rng.choices(["confirmed", "capped", "rejected", "uncertain"], weights=[45, 30, 15, 10])[0]
                        if l1_out == "capped" and planned1 < 200:
                            l1_out = "confirmed"
                        if l1_out == "rejected":
                            sm.reject_leg1(next_cmd("rej1"), t_step, reason="prop_rej", auto_abort=(idx % 3 == 0))
                        elif l1_out == "uncertain":
                            sm.mark_leg1_uncertain(next_cmd("unc1"), t_step)
                            states_seen.add(sm.state)
                            with self.assertRaises(UncertainOutcomeRetryForbiddenError):
                                sm.retry_leg1()
                            uncertain_retry_blocks += 1
                            if rng.random() < 0.35:
                                sm.reconcile_leg1(next_cmd("rec1m"), t_step + 1, outcome="manual")
                            else:
                                sm.reconcile_leg1(
                                    next_cmd("rec1c"),
                                    t_step + 1,
                                    outcome="confirmed",
                                    proof=ProviderOutcomeProof(sm.leg1.bookmaker, f"P-{idx}", t_step + 1, ticket_id=f"T1-{idx}"),
                                    accepted_cents=planned1,
                                    accepted_odds=sm.leg1.price,
                                    accepted_at=t_step,
                                )
                        elif l1_out == "capped":
                            cap_c = rng.choice([c for c in [113, 413, 729, rng.randint(101, planned1 - 1)] if 0 < c < planned1])
                            new_l1_odds = sm.leg1.price if rng.random() < 0.7 else f"{max(1.10, float(sm.leg1.price) - 0.08):.2f}"
                            sm.cap_leg1(
                                next_cmd("cap1"),
                                t_step,
                                ticket_id=f"T1-{idx}",
                                accepted_cents=cap_c,
                                accepted_odds=new_l1_odds,
                                accepted_at=t_step,
                            )
                        else:
                            sm.confirm_leg1(
                                next_cmd("conf1"),
                                t_step,
                                ticket_id=f"T1-{idx}",
                                accepted_cents=planned1,
                                accepted_odds=sm.leg1.price,
                                accepted_at=t_step,
                            )

                    states_seen.add(sm.state)
                    if sm.state == ExecutionState.LEG1_REJECTED:
                        sm.abort(next_cmd("ab1"), t_step + 1, reason="leg1_rejected")
                        self._verify_final_invariants(journal, exec_id, sm, terminal_counts)
                        continue
                    if sm.state in TERMINAL_STATES:
                        self._verify_final_invariants(journal, exec_id, sm, terminal_counts)
                        continue

                    if crash_target == "after_leg1_accepted":
                        journal.close()
                        journal = ExecutionJournal(db_path)
                        sm, rec_acc = ExecutionStateMachine.recover(journal, exec_id, now_ts=t_step + 0.5)
                        crash_reopen_count += 1
                        self.assertFalse(rec_acc.recovered_from_inflight)

                    accepted_tix_after_l1 = list(accepted_tickets) + [
                        AcceptedTicketRecord(
                            op_id=exec_id,
                            accepted_at=float(sm.runtime["leg1_accepted_at"]),
                            stake_cents=int(sm.runtime["leg1_accepted_cents"]),
                            currency="EUR",
                            bookmaker=sm.leg1.bookmaker,
                        )
                    ]

                    dt_recalc = rng.choice([1.5, 5.0, 25.0, 75.0]) if rng.random() < 0.22 else rng.uniform(1.0, 6.0)
                    t_recalc = t_step + dt_recalc
                    t_l2_sub = t_recalc + 0.5

                    # Exercise Leg 2 prepare failure path (Finding #6)!
                    if rng.random() < 0.08:
                        leg2_prepare_fail_paths += 1
                        sm.fail_leg2_prepare(next_cmd("pf2"), t_recalc, reason="leg2_market_suspended")
                        states_seen.add(sm.state)
                    else:
                        l2_move = rng.choice(["same", "drop_crash", "jump_high_roi", "slight_move"])
                        if l2_move == "drop_crash":
                            new_l2_price = "1.45"
                        elif l2_move == "jump_high_roi":
                            new_l2_price = "3.40"
                        elif l2_move == "slight_move":
                            new_l2_price = f"{max(1.10, float(sm.leg2.price) + rng.uniform(-0.15, 0.12)):.2f}"
                        else:
                            new_l2_price = str(parse_price_fraction(sm.leg2.price))

                        l2_conf_at = (
                            t_recalc - 2.0
                            if rng.random() < 0.8
                            else min(detected_at, t_recalc - 16.0)
                        )
                        l2_quote_live = LegQuote(
                            bookmaker=sm.leg2.bookmaker,
                            price=new_l2_price if "/" not in new_l2_price else sm.leg2.price,
                            outcome=sm.leg2.outcome,
                            fixture=sm.leg2.fixture,
                            market_id=sm.leg2.market_id, selection_id=sm.leg2.selection_id,
                            confirmed_at=l2_conf_at,
                            semantics=sm.leg2.semantics,
                            event_start_at=sm.leg2.event_start_at,
                        )

                        if crash_target == "pre_commit_recalc":
                            prev_st = sm.state
                            with self.assertRaises(_SimulatedCrash):
                                sm.enter_leg2_recalc(
                                    next_cmd("recalc_pre"),
                                    t_recalc,
                                    leg2_quote=l2_quote_live,
                                    crash_hook=_crash_at("before_commit"),
                                )
                            before_commit_crashes += 1
                            journal.close()
                            journal = ExecutionJournal(db_path)
                            sm, rec_r = ExecutionStateMachine.recover(journal, exec_id, now_ts=t_recalc + 0.05)
                            crash_reopen_count += 1
                            self.assertEqual(rec_r.state, prev_st)

                        sm.enter_leg2_recalc(next_cmd("recalc"), t_recalc, leg2_quote=l2_quote_live)
                        states_seen.add(sm.state)
                        self.assertGreater(int(sm.runtime["leg1_accepted_cents"]), 0)

                        if crash_target == "after_recalc":
                            journal.close()
                            journal = ExecutionJournal(db_path)
                            sm, _ = ExecutionStateMachine.recover(journal, exec_id, now_ts=t_recalc + 0.1)
                            crash_reopen_count += 1
                            self.assertEqual(sm.state, ExecutionState.LEG2_RECALC)

                        if crash_target == "pre_commit_leg2":
                            with self.assertRaises(_SimulatedCrash):
                                sm.evaluate_and_begin_leg2_submit(
                                    next_cmd("b2_pre"),
                                    t_l2_sub,
                                    accepted_tickets=accepted_tix_after_l1,
                                    active_holds=active_holds,
                                    open_exposures=open_exposures,
                                    crash_hook=_crash_at("before_commit"),
                                )
                            before_commit_crashes += 1
                            journal.close()
                            journal = ExecutionJournal(db_path)
                            sm, _ = ExecutionStateMachine.recover(journal, exec_id, now_ts=t_l2_sub + 0.05)
                            crash_reopen_count += 1
                            self.assertEqual(sm.state, ExecutionState.LEG2_RECALC)

                        if crash_target == "mid_leg2":
                            try:
                                sm.evaluate_and_begin_leg2_submit(
                                    next_cmd("b2"),
                                    t_l2_sub,
                                    accepted_tickets=accepted_tix_after_l1,
                                    active_holds=active_holds,
                                    open_exposures=open_exposures,
                                    crash_hook=_crash_at("after_commit"),
                                )
                            except _SimulatedCrash:
                                journal.close()
                                journal = ExecutionJournal(db_path)
                                sm, rec2 = ExecutionStateMachine.recover(journal, exec_id, now_ts=t_l2_sub + 0.5)
                                crash_reopen_count += 1
                                states_seen.add(sm.state)
                                if sm.state == ExecutionState.LEG2_REJECTED_STORNO_NEEDED:
                                    self.assertFalse(rec2.recovered_from_inflight)
                                else:
                                    self.assertEqual(sm.state, ExecutionState.LEG2_UNCERTAIN)
                                    self.assertTrue(rec2.recovered_from_inflight)
                                    with self.assertRaises(UncertainOutcomeRetryForbiddenError):
                                        sm.evaluate_and_begin_leg2_submit(next_cmd("retry_l2"), t_l2_sub + 0.6)
                                    uncertain_retry_blocks += 1
                        else:
                            sm.evaluate_and_begin_leg2_submit(
                                next_cmd("b2"),
                                t_l2_sub,
                                accepted_tickets=accepted_tix_after_l1,
                                active_holds=active_holds,
                                open_exposures=open_exposures,
                            )

                        states_seen.add(sm.state)
                        if sm.state == ExecutionState.LEG2_SUBMITTING and crash_target == "pre_commit_leg2_outcome":
                            with self.assertRaises(_SimulatedCrash):
                                sm.confirm_leg2(
                                    next_cmd("c2_pre"),
                                    t_l2_sub + 0.9,
                                    ticket_id=f"T2-{idx}",
                                    accepted_cents=int(sm.runtime["leg2_recalc_cents"]),
                                    accepted_odds=l2_quote_live.price,
                                    accepted_at=t_l2_sub + 0.9,
                                    crash_hook=_crash_at("before_commit"),
                                )
                            before_commit_crashes += 1
                            journal.close()
                            journal = ExecutionJournal(db_path)
                            sm, rec_l2o = ExecutionStateMachine.recover(journal, exec_id, now_ts=t_l2_sub + 1.0)
                            crash_reopen_count += 1
                            self.assertEqual(rec_l2o.state, ExecutionState.LEG2_UNCERTAIN)
                            self.assertTrue(rec_l2o.recovered_from_inflight)

                        if sm.state == ExecutionState.LEG2_UNCERTAIN:
                            l2_rec = rng.choice(["confirmed", "rejected", "manual"])
                            if l2_rec == "manual":
                                sm.reconcile_leg2(next_cmd("rec2"), t_l2_sub + 1.2, outcome="manual")
                            elif l2_rec == "rejected":
                                sm.reconcile_leg2(
                                    next_cmd("rec2"),
                                    t_l2_sub + 1.2,
                                    outcome="rejected",
                                    proof=_submission(sm, 2, f"PR2-{idx}", t_l2_sub + 1.2),
                                )
                            else:
                                sm.reconcile_leg2(
                                    next_cmd("rec2"),
                                    t_l2_sub + 1.2,
                                    outcome="confirmed",
                                    ticket_id=f"T2-{idx}",
                                    proof=_submission(sm, 2, f"PK2-{idx}", t_l2_sub + 1.2, ticket_id=f"T2-{idx}",
                                        accepted_at=t_l2_sub + 0.8, accepted_odds=l2_quote_live.price,
                                        accepted_cents=int(sm.runtime["leg2_recalc_cents"])),
                                    accepted_cents=int(sm.runtime["leg2_recalc_cents"]),
                                    accepted_odds=l2_quote_live.price,
                                    accepted_at=t_l2_sub + 0.8,
                                )
                        elif sm.state == ExecutionState.LEG2_SUBMITTING:
                            l2_out = rng.choices(["confirmed", "rejected", "partial_bad", "uncertain"], weights=[50, 30, 8, 12])[0]
                            if l2_out == "confirmed":
                                sm.confirm_leg2(
                                    next_cmd("conf2"),
                                    t_l2_sub + 1.0,
                                    ticket_id=f"T2-{idx}",
                                    accepted_cents=int(sm.runtime["leg2_recalc_cents"]),
                                    accepted_odds=l2_quote_live.price,
                                    accepted_at=t_l2_sub + 1.0,
                                )
                            elif l2_out == "partial_bad":
                                sm.confirm_leg2(
                                    next_cmd("part2"),
                                    t_l2_sub + 1.0,
                                    ticket_id=f"T2-{idx}",
                                    accepted_cents=max(1, int(sm.runtime["leg2_recalc_cents"]) // 3),
                                    accepted_odds="1.20",
                                    accepted_at=t_l2_sub + 1.0,
                                )
                            elif l2_out == "uncertain":
                                sm.mark_leg2_uncertain(next_cmd("unc2"), t_l2_sub + 1.0)
                                states_seen.add(sm.state)
                                with self.assertRaises(UncertainOutcomeRetryForbiddenError):
                                    sm.retry_leg2()
                                uncertain_retry_blocks += 1
                                if rng.random() < 0.5:
                                    sm.reconcile_leg2(
                                        next_cmd("rec2r"),
                                        t_l2_sub + 2.0,
                                        outcome="rejected",
                                        proof=_submission(sm, 2, f"PR2b-{idx}", t_l2_sub + 2.0),
                                    )
                                else:
                                    sm.reconcile_leg2(
                                        next_cmd("rec2k"),
                                        t_l2_sub + 2.0,
                                        outcome="confirmed",
                                        ticket_id=f"T2-{idx}",
                                        proof=_submission(sm, 2, f"PK2b-{idx}", t_l2_sub + 2.0, ticket_id=f"T2-{idx}",
                                            accepted_at=t_l2_sub + 1.5, accepted_odds=l2_quote_live.price,
                                            accepted_cents=int(sm.runtime["leg2_recalc_cents"])),
                                        accepted_cents=int(sm.runtime["leg2_recalc_cents"]),
                                        accepted_odds=l2_quote_live.price,
                                        accepted_at=t_l2_sub + 1.5,
                                    )
                            else:
                                sm.reject_leg2(next_cmd("rej2"), t_l2_sub + 1.0, reason="leg2_declined")

                    states_seen.add(sm.state)
                    if sm.state in TERMINAL_STATES:
                        self._verify_final_invariants(journal, exec_id, sm, terminal_counts)
                        continue

                    self.assertEqual(sm.state, ExecutionState.LEG2_REJECTED_STORNO_NEEDED)
                    if crash_target == "after_leg2_rejected":
                        journal.close()
                        journal = ExecutionJournal(db_path)
                        sm, _ = ExecutionStateMachine.recover(journal, exec_id, now_ts=t_l2_sub + 2.5)
                        crash_reopen_count += 1
                        self.assertEqual(sm.state, ExecutionState.LEG2_REJECTED_STORNO_NEEDED)

                    t_st = t_l2_sub + 3.0 + (700.0 if rng.random() < 0.1 else 0.0)

                    if crash_target == "pre_commit_storno":
                        with self.assertRaises(_SimulatedCrash):
                            sm.begin_storno(next_cmd("st_pre"), t_st, crash_hook=_crash_at("before_commit"))
                        before_commit_crashes += 1
                        journal.close()
                        journal = ExecutionJournal(db_path)
                        sm, _ = ExecutionStateMachine.recover(journal, exec_id, now_ts=t_st + 0.05)
                        crash_reopen_count += 1
                        self.assertEqual(sm.state, ExecutionState.LEG2_REJECTED_STORNO_NEEDED)

                    if crash_target == "mid_storno":
                        try:
                            sm.begin_storno(next_cmd("st"), t_st, crash_hook=_crash_at("after_commit"))
                        except _SimulatedCrash:
                            journal.close()
                            journal = ExecutionJournal(db_path)
                            sm, rec_st = ExecutionStateMachine.recover(journal, exec_id, now_ts=t_st + 0.5)
                            crash_reopen_count += 1
                            states_seen.add(sm.state)
                            if sm.state == ExecutionState.MANUAL_INTERVENTION_REQUIRED:
                                self.assertFalse(rec_st.recovered_from_inflight)
                            else:
                                self.assertEqual(sm.state, ExecutionState.STORNO_UNCERTAIN)
                                self.assertTrue(rec_st.recovered_from_inflight)
                                with self.assertRaises(UncertainOutcomeRetryForbiddenError):
                                    sm.begin_storno(next_cmd("retry_st"), t_st + 0.6)
                                uncertain_retry_blocks += 1
                    else:
                        sm.begin_storno(next_cmd("st"), t_st)

                    states_seen.add(sm.state)
                    if sm.state == ExecutionState.MANUAL_INTERVENTION_REQUIRED:
                        self._verify_final_invariants(journal, exec_id, sm, terminal_counts)
                        continue

                    l1_tid = sm.runtime["leg1_ticket_id"]
                    l1_cents = int(sm.runtime["leg1_accepted_cents"])

                    # Always test balance-delta-only rejection & independent proof enforcement in storno phase!
                    balance_delta_rejections += 1
                    if sm.state == ExecutionState.STORNO_SUBMITTING:
                        with self.assertRaises(BalanceDeltaInsufficientError):
                            sm.confirm_storno(
                                next_cmd("bd_fail"),
                                t_st + 1.0,
                                balance_delta=BalanceDeltaObservation(sm.leg1.bookmaker, l1_cents, t_st + 1.0, ticket_id=l1_tid),
                            )
                        self.assertEqual(sm.state, ExecutionState.STORNO_SUBMITTING)

                        if idx % 4 == 0:
                            duplicate_ref_rejections += 1
                            with self.assertRaises(StornoConfirmationError):
                                sm.confirm_storno(
                                    next_cmd("dup_ref"),
                                    t_st + 1.1,
                                    cancellation_proof=CancellationProof(l1_tid, sm.leg1.bookmaker, f"DUP-{idx}", t_st + 1.1),
                                    ledger_refund=LedgerRefundConfirmation(l1_tid, sm.leg1.bookmaker, f"dup-{idx}", l1_cents, t_st + 1.1),
                                )

                        if crash_target == "pre_commit_storno_confirm":
                            cp_p = CancellationProof(l1_tid, sm.leg1.bookmaker, f"CREF-P-{idx}", t_st + 1.2)
                            lr_p = LedgerRefundConfirmation(l1_tid, sm.leg1.bookmaker, f"LREF-P-{idx}", l1_cents, t_st + 1.3)
                            with self.assertRaises(_SimulatedCrash):
                                sm.confirm_storno(
                                    next_cmd("st_pre_ok"),
                                    t_st + 1.3,
                                    cancellation_proof=cp_p,
                                    ledger_refund=lr_p,
                                    crash_hook=_crash_at("before_commit"),
                                )
                            before_commit_crashes += 1
                            journal.close()
                            journal = ExecutionJournal(db_path)
                            sm, rec_sc = ExecutionStateMachine.recover(journal, exec_id, now_ts=t_st + 1.4)
                            crash_reopen_count += 1
                            self.assertEqual(rec_sc.state, ExecutionState.STORNO_UNCERTAIN)
                            self.assertTrue(rec_sc.recovered_from_inflight)
                        else:
                            st_out = rng.choices(["confirmed", "uncertain", "manual"], weights=[60, 20, 20])[0]
                            if st_out == "manual":
                                sm.escalate_to_manual(next_cmd("st_man"), t_st + 1.5, reason="storno_failed")
                            elif st_out == "uncertain":
                                sm.mark_storno_uncertain(next_cmd("st_unc"), t_st + 1.5)
                                states_seen.add(sm.state)
                                with self.assertRaises(UncertainOutcomeRetryForbiddenError):
                                    sm.retry_storno()
                                uncertain_retry_blocks += 1
                            else:
                                cp = CancellationProof(l1_tid, sm.leg1.bookmaker, f"CREF-{idx}", t_st + 1.5)
                                lr = LedgerRefundConfirmation(l1_tid, sm.leg1.bookmaker, f"LREF-{idx}", l1_cents, t_st + 2.0)
                                if rng.random() < 0.5:
                                    sm.record_cancellation_proof(next_cmd("cp"), t_st + 1.5, cp)
                                    with self.assertRaises(StornoConfirmationError):
                                        sm.confirm_storno(next_cmd("no_lr"), t_st + 1.6)
                                    sm.confirm_storno(next_cmd("st_ok"), t_st + 2.0, ledger_refund=lr)
                                else:
                                    sm.confirm_storno(next_cmd("st_ok"), t_st + 2.0, cancellation_proof=cp, ledger_refund=lr)

                    if sm.state == ExecutionState.STORNO_UNCERTAIN:
                        with self.assertRaises(BalanceDeltaInsufficientError):
                            sm.reconcile_storno(
                                next_cmd("rec_bd_fail"),
                                t_st + 2.0,
                                balance_delta=BalanceDeltaObservation(sm.leg1.bookmaker, l1_cents, t_st + 2.0),
                            )
                        if rng.random() < 0.3:
                            sm.reconcile_storno(next_cmd("rec_st_man"), t_st + 2.5, escalate_reason="provider_storno_denied")
                        else:
                            cp = CancellationProof(l1_tid, sm.leg1.bookmaker, f"CREF-R-{idx}", t_st + 2.0)
                            lr = LedgerRefundConfirmation(l1_tid, sm.leg1.bookmaker, f"LREF-R-{idx}", l1_cents, t_st + 2.5)
                            sm.reconcile_storno(next_cmd("rec_st_ok"), t_st + 2.5, cancellation_proof=cp, ledger_refund=lr)

                    states_seen.add(sm.state)
                    self._verify_final_invariants(journal, exec_id, sm, terminal_counts)
                finally:
                    journal.close()

        # Verify broad, non-vacuous coverage across >= 2,000 scenarios, all 16 states, crash boundaries, and guards!
        self.assertGreaterEqual(NUM_SCENARIOS, 2_000)
        self.assertEqual(sum(terminal_counts.values()), NUM_SCENARIOS)
        for ts in TERMINAL_STATES:
            self.assertGreater(terminal_counts[ts], 0, f"Terminal state {ts} never reached")
        for st in ExecutionState:
            self.assertIn(st, states_seen, f"State {st} never exercised")
        self.assertGreater(crash_reopen_count, 500)
        self.assertGreater(before_commit_crashes, 200)
        self.assertGreater(recovery_crashes, 10)
        self.assertGreater(idempotency_checks, 200)
        self.assertGreater(balance_delta_rejections, 100)
        self.assertGreater(duplicate_ref_rejections, 20)
        self.assertGreater(uncertain_retry_blocks, 100)
        self.assertGreater(stake_synottip_blocks, 50)
        self.assertGreater(jurisdiction_blocks, 100)
        self.assertGreater(kill_switch_blocks, 40)
        self.assertGreater(leg2_prepare_fail_paths, 30)
        self.assertGreater(active_hold_evaluations, 100)
        self.assertGreater(swapped_exposure_evaluations, 100)

    def _verify_final_invariants(
        self,
        journal: ExecutionJournal,
        exec_id: str,
        sm: ExecutionStateMachine,
        terminal_counts: dict[ExecutionState, int],
    ) -> None:
        self.assertIn(sm.state, TERMINAL_STATES)
        terminal_counts[sm.state] += 1
        journal.verify_execution_integrity(exec_id)

        entries = journal.list_entries(exec_id)
        intents = journal.list_intents(exec_id)

        # At most 1 intent per phase (LEG1, LEG2, STORNO).
        phases = [i.phase for i in intents]
        self.assertEqual(len(phases), len(set(phases)))

        # Every recorded journal transition must respect ALLOWED_TRANSITIONS, RECOVERY, or PROOF_RECORDED self-loop.
        for e in entries[1:]:
            assert e.from_state is not None
            if e.command_kind == "RECOVERY":
                self.assertEqual(
                    (e.from_state, e.to_state),
                    (ExecutionState[f"{e.payload['phase']}_SUBMITTING"], ExecutionState[f"{e.payload['phase']}_UNCERTAIN"]),
                )
            elif e.command_kind in ("RECORD_CANCELLATION_PROOF", "RECORD_LEDGER_REFUND"):
                self.assertEqual(e.from_state, e.to_state)
            else:
                self.assertIn(e.to_state, ALLOWED_TRANSITIONS[e.from_state])

        if sm.state == ExecutionState.HEDGED:
            rt = sm.runtime
            l1c = int(rt["leg1_accepted_cents"])
            l2c = int(rt["leg2_accepted_cents"])
            self.assertGreater(l1c, 0)
            self.assertGreater(l2c, 0)
            self.assertEqual(l2c % 100, 0)
            w = worst_net_cents(l1c, rt["leg1_accepted_odds"], l2c, rt["leg2_accepted_odds"])
            self.assertIsNotNone(w)
            self.assertGreater(w, 0)
            self.assertEqual(set(phases), {"LEG1", "LEG2"})

        if sm.state == ExecutionState.STORNO_CONFIRMED:
            rt = sm.runtime
            cp = rt.get("cancellation_proof")
            lr = rt.get("ledger_refund_confirmation")
            self.assertIsNotNone(cp)
            self.assertIsNotNone(lr)
            self.assertEqual(cp["ticket_id"], rt["leg1_ticket_id"])
            self.assertEqual(lr["ticket_id"], rt["leg1_ticket_id"])
            self.assertEqual(lr["refunded_cents"], rt["leg1_accepted_cents"])
            self.assertNotEqual(cp["cancellation_ref"].casefold(), lr["ledger_entry_id"].casefold())
            self.assertEqual(set(phases), {"LEG1", "STORNO"} if "LEG2" not in phases else {"LEG1", "LEG2", "STORNO"})

        # Terminal states forbid any further transitions.
        with self.assertRaises(InvalidStateTransitionError):
            sm.abort(f"{exec_id}:illegal-after-term", sm.record.updated_at + 1.0)


if __name__ == "__main__":
    unittest.main()
