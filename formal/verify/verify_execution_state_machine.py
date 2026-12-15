#!/usr/bin/env python3
"""Adversarial state-machine, storno-ordering, dual-proof, no-retry, and crash-journal
verifier for the Phase B 16-State Execution State Machine (Domain 5 / R19).

Directly imports and adversarially tests the REAL Phase B Python/SQLite implementation
in `surebet/execution/` (loaded cleanly via `git archive 31c16774 surebet/execution`
into an auto-cleaned `tempfile.TemporaryDirectory` when not yet merged on the current
branch, with direct `surebet.execution` import fallback when merged).

Strictly offline & local. Zero network calls, zero repo dirt, zero production paths touched.
"""
from __future__ import annotations

import copy
import io
import json
import random
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
PHASE_B_COMMIT = "31c16774"

# Exact mirror of formal/lean/ExecutionStateMachine.lean (`stateRank`, `allowedTransition`)
LEAN_16_STATES: tuple[str, ...] = (
    "PLANNED",
    "LEG1_SUBMITTING",
    "LEG1_CONFIRMED",
    "LEG1_CAPPED",
    "LEG1_REJECTED",
    "LEG1_UNCERTAIN",
    "LEG2_RECALC",
    "LEG2_SUBMITTING",
    "LEG2_UNCERTAIN",
    "LEG2_REJECTED_STORNO_NEEDED",
    "HEDGED",
    "STORNO_SUBMITTING",
    "STORNO_CONFIRMED",
    "STORNO_UNCERTAIN",
    "ABORTED",
    "MANUAL_INTERVENTION_REQUIRED",
)

LEAN_TERMINAL_STATES: frozenset[str] = frozenset(
    {"HEDGED", "STORNO_CONFIRMED", "ABORTED", "MANUAL_INTERVENTION_REQUIRED"}
)

LEAN_UNCERTAIN_STATES: frozenset[str] = frozenset(
    {"LEG1_UNCERTAIN", "LEG2_UNCERTAIN", "STORNO_UNCERTAIN"}
)

LEAN_SUBMITTING_TO_UNCERTAIN: dict[str, str] = {
    "LEG1_SUBMITTING": "LEG1_UNCERTAIN",
    "LEG2_SUBMITTING": "LEG2_UNCERTAIN",
    "STORNO_SUBMITTING": "STORNO_UNCERTAIN",
}

LEAN_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "PLANNED": frozenset({"LEG1_SUBMITTING", "ABORTED"}),
    "LEG1_SUBMITTING": frozenset({"LEG1_CONFIRMED", "LEG1_CAPPED", "LEG1_REJECTED", "LEG1_UNCERTAIN"}),
    "LEG1_CONFIRMED": frozenset({"LEG2_RECALC", "LEG2_REJECTED_STORNO_NEEDED", "MANUAL_INTERVENTION_REQUIRED"}),
    "LEG1_CAPPED": frozenset({"LEG2_RECALC", "LEG2_REJECTED_STORNO_NEEDED", "MANUAL_INTERVENTION_REQUIRED"}),
    "LEG1_REJECTED": frozenset({"ABORTED"}),
    "LEG1_UNCERTAIN": frozenset({"LEG1_CONFIRMED", "LEG1_CAPPED", "LEG1_REJECTED", "MANUAL_INTERVENTION_REQUIRED"}),
    "LEG2_RECALC": frozenset({"LEG2_SUBMITTING", "LEG2_REJECTED_STORNO_NEEDED", "MANUAL_INTERVENTION_REQUIRED"}),
    "LEG2_SUBMITTING": frozenset({"HEDGED", "LEG2_UNCERTAIN", "LEG2_REJECTED_STORNO_NEEDED", "MANUAL_INTERVENTION_REQUIRED"}),
    "LEG2_UNCERTAIN": frozenset({"HEDGED", "LEG2_REJECTED_STORNO_NEEDED", "MANUAL_INTERVENTION_REQUIRED"}),
    "LEG2_REJECTED_STORNO_NEEDED": frozenset({"STORNO_SUBMITTING", "MANUAL_INTERVENTION_REQUIRED"}),
    "STORNO_SUBMITTING": frozenset({"STORNO_CONFIRMED", "STORNO_UNCERTAIN", "MANUAL_INTERVENTION_REQUIRED"}),
    "STORNO_UNCERTAIN": frozenset({"STORNO_CONFIRMED", "MANUAL_INTERVENTION_REQUIRED"}),
    "HEDGED": frozenset(),
    "STORNO_CONFIRMED": frozenset(),
    "ABORTED": frozenset(),
    "MANUAL_INTERVENTION_REQUIRED": frozenset(),
}

LEAN_STATE_RANK: dict[str, int] = {
    "PLANNED": 10,
    "LEG1_SUBMITTING": 9,
    "LEG1_UNCERTAIN": 8,
    "LEG1_CONFIRMED": 7,
    "LEG1_CAPPED": 7,
    "LEG2_RECALC": 6,
    "LEG2_SUBMITTING": 5,
    "LEG2_UNCERTAIN": 4,
    "LEG2_REJECTED_STORNO_NEEDED": 3,
    "STORNO_SUBMITTING": 2,
    "STORNO_UNCERTAIN": 1,
    "LEG1_REJECTED": 1,
    "HEDGED": 0,
    "STORNO_CONFIRMED": 0,
    "ABORTED": 0,
    "MANUAL_INTERVENTION_REQUIRED": 0,
}

# 2026-12-15 12:00:00 Europe/Bratislava (UTC+1 -> 11:00:00 UTC)
T0: float = 1797332400.0


def _tmp_dir() -> tempfile.TemporaryDirectory[str]:
    base = "/private/tmp" if Path("/private/tmp").is_dir() else None
    return tempfile.TemporaryDirectory(prefix="verify_exec_sm_", dir=base)


def _load_execution_module() -> tuple[Any, str, tempfile.TemporaryDirectory[str] | None]:
    """Load `surebet.execution` directly if merged, else cleanly via `git archive 31c16774`."""
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    try:
        import surebet.execution as ex  # type: ignore[import-not-found]
        return ex, "direct_import", None
    except ModuleNotFoundError:
        pass

    tmp = _tmp_dir()
    raw = subprocess.check_output(
        ["git", "archive", PHASE_B_COMMIT, "surebet/execution"],
        cwd=str(REPO_ROOT),
    )
    with tarfile.open(fileobj=io.BytesIO(raw)) as tf:
        tf.extractall(tmp.name)
    (Path(tmp.name) / "surebet" / "__init__.py").write_text("", encoding="utf-8")

    if "surebet" in sys.modules and hasattr(sys.modules["surebet"], "__path__"):
        sys.modules["surebet"].__path__.append(str(Path(tmp.name) / "surebet"))
    else:
        sys.path.insert(0, tmp.name)

    import surebet.execution as ex  # type: ignore[import-not-found]
    return ex, f"git_archive:{PHASE_B_COMMIT}", tmp


class _InjectedCrash(BaseException):
    """Deterministic crash exception raised inside journal crash_hook."""

    def __init__(self, stage: str) -> None:
        self.stage = stage
        super().__init__(f"injected_crash:{stage}")


class VerifierStats:
    def __init__(self) -> None:
        self.sequences = 0
        self.transitions = 0
        self.assertions = 0
        self.suites: dict[str, dict[str, Any]] = {}
        self.divergences: list[dict[str, Any]] = []

    def diverge(self, suite: str, case: str, detail: str) -> None:
        self.divergences.append({"suite": suite, "case": case, "detail": detail})

    def check(self, cond: bool, suite: str, case: str, detail: str) -> None:
        self.assertions += 1
        if not cond:
            self.diverge(suite, case, detail)

    def record_suite(self, name: str, sequences: int, transitions: int, assertions: int, div_before: int) -> None:
        self.sequences += sequences
        self.transitions += transitions
        suite_divs = len(self.divergences) - div_before
        self.suites[name] = {
            "sequences": sequences,
            "transitions": transitions,
            "assertions": assertions,
            "divergences": suite_divs,
            "status": "PASS" if suite_divs == 0 else "FAIL",
        }


def _db_fingerprint(journal: Any) -> tuple[Any, ...]:
    conn = journal.connection
    return (
        tuple(tuple(r) for r in conn.execute("SELECT * FROM executions ORDER BY execution_id").fetchall()),
        tuple(tuple(r) for r in conn.execute("SELECT * FROM journal_entries ORDER BY seq").fetchall()),
        tuple(tuple(r) for r in conn.execute("SELECT * FROM intents ORDER BY created_seq").fetchall()),
    )


def _make_policy(ex: Any, **overrides: Any) -> Any:
    defaults = dict(
        daily_ticket_limit=None,
        daily_turnover_cap_cents=0,
        per_arb_cap_cents=5_000,
        per_leg_cap_cents=3_000,
        active_hours_start="00:00",
        active_hours_end="23:59",
        spacing_sec=0,
        two_leg_only=True,
        require_verified_completed_settlement=True,
        require_online_cancellable_leg1=True,
        enforce_storno_window_before_leg2=True,
        storno_safety_margin_sec=0.0,
    )
    defaults.update(overrides)
    return ex.ExecutionPolicy(**defaults)


def _make_arb_legs(
    ex: Any,
    *,
    book1: str = "FortunaSK",
    book2: str = "Synottip",
    price1: str = "2.10",
    price2: str = "2.10",
    now_ts: float = T0,
    event_start_at: float | None = None,
    l1_kwargs: dict[str, Any] | None = None,
    l2_kwargs: dict[str, Any] | None = None,
) -> tuple[Any, Any]:
    ev_start = (now_ts + 7200.0) if event_start_at is None else event_start_at
    k1 = dict(
        bookmaker=book1,
        price=price1,
        outcome="home",
        fixture="fx-1",
        market_id="m-1",
        selection_id="s-1",
        confirmed_at=now_ts - 2.0,
        status="open",
        currency="EUR",
        event_start_at=ev_start,
    )
    k2 = dict(
        bookmaker=book2,
        price=price2,
        outcome="away",
        fixture="fx-2",
        market_id="m-2",
        selection_id="s-2",
        confirmed_at=now_ts - 2.0,
        status="open",
        currency="EUR",
        event_start_at=ev_start,
    )
    if l1_kwargs:
        k1.update(l1_kwargs)
    if l2_kwargs:
        k2.update(l2_kwargs)
    return ex.LegQuote(**k1), ex.LegQuote(**k2)


def _fresh_leg2_quote(ex: Any, sm: Any, now_ts: float, *, price: str = "2.10", status: str = "open") -> Any:
    l2 = sm.leg2
    return ex.LegQuote(
        bookmaker=l2.bookmaker,
        price=price,
        outcome=l2.outcome,
        fixture=l2.fixture,
        market_id=l2.market_id,
        selection_id=l2.selection_id,
        confirmed_at=now_ts - 1.0,
        status=status,
        currency="EUR",
        event_start_at=l2.event_start_at,
    )


def _valid_cancel_proof(ex: Any, sm: Any, ts: float, *, ref: str = "CREF-001", ev_type: str = "provider_cancellation_receipt") -> Any:
    return ex.CancellationProof(
        ticket_id=sm.runtime["leg1_ticket_id"],
        bookmaker=sm.runtime["leg1_bookmaker"],
        cancellation_ref=ref,
        cancelled_at=ts,
        evidence_type=ev_type,
    )


def _valid_ledger_refund(ex: Any, sm: Any, ts: float, *, entry_id: str = "LED-001", source: str = "ledger_payment") -> Any:
    return ex.LedgerRefundConfirmation(
        ticket_id=sm.runtime["leg1_ticket_id"],
        bookmaker=sm.runtime["leg1_bookmaker"],
        ledger_entry_id=entry_id,
        refunded_cents=int(sm.runtime["leg1_accepted_cents"]),
        confirmed_at=ts,
        currency="EUR",
        source=source,
    )


def _reach_state(ex: Any, journal: Any, exec_id: str, target_state: str, *, now_ts: float = T0) -> tuple[Any, dict[str, str]]:
    """Drive a genuine ExecutionStateMachine from PLANNED into any of the 16 states.

    Returns `(sm, recorded_cmd_ids)` where `recorded_cmd_ids` tracks original pre-submit cmd_ids.
    """
    legs = _make_arb_legs(ex, book1="Synottip", book2="FortunaSK", now_ts=now_ts)  # reversed input order!
    pol = _make_policy(ex)
    cmd_ids: dict[str, str] = {}
    cmd_ids["plan"] = f"{exec_id}:plan"
    sm = ex.ExecutionStateMachine.plan(
        journal,
        cmd_ids["plan"],
        exec_id,
        legs=legs,
        policy=pol,
        now_ts=now_ts,
        anchor_euros=10,
    )
    if target_state == "PLANNED":
        return sm, cmd_ids

    if target_state == "ABORTED":
        sm.abort(f"{exec_id}:abort", now_ts + 1.0, reason="direct_abort")
        return sm, cmd_ids

    # PLANNED -> LEG1_SUBMITTING
    cmd_ids["begin_leg1"] = f"{exec_id}:begin_leg1"
    sm.begin_leg1_submit(cmd_ids["begin_leg1"], now_ts + 1.0)
    if target_state == "LEG1_SUBMITTING":
        return sm, cmd_ids

    if target_state == "LEG1_REJECTED":
        sm.reject_leg1(f"{exec_id}:rej1", now_ts + 2.0, reason="rejected", auto_abort=False)
        return sm, cmd_ids

    if target_state == "LEG1_UNCERTAIN":
        sm.mark_leg1_uncertain(f"{exec_id}:unc1", now_ts + 2.0, reason="timeout")
        return sm, cmd_ids

    planned1 = int(sm.runtime["planned_leg1_cents"])
    if target_state == "LEG1_CAPPED":
        sm.cap_leg1(
            f"{exec_id}:cap1",
            now_ts + 2.0,
            ticket_id=f"T1-{exec_id}",
            accepted_cents=max(100, planned1 - 300),
            accepted_odds="2.10",
            accepted_at=now_ts + 2.0,
        )
        return sm, cmd_ids

    # LEG1_SUBMITTING -> LEG1_CONFIRMED
    sm.confirm_leg1(
        f"{exec_id}:conf1",
        now_ts + 2.0,
        ticket_id=f"T1-{exec_id}",
        accepted_cents=planned1,
        accepted_odds="2.10",
        accepted_at=now_ts + 2.0,
    )
    if target_state == "LEG1_CONFIRMED":
        return sm, cmd_ids

    if target_state == "MANUAL_INTERVENTION_REQUIRED":
        sm.escalate_to_manual(f"{exec_id}:man", now_ts + 3.0, reason="escalated")
        return sm, cmd_ids

    # LEG1_CONFIRMED -> LEG2_RECALC
    q2 = _fresh_leg2_quote(ex, sm, now_ts + 3.0)
    sm.enter_leg2_recalc(f"{exec_id}:recalc", now_ts + 3.0, leg2_quote=q2)
    if target_state == "LEG2_RECALC":
        return sm, cmd_ids

    # LEG2_RECALC -> LEG2_SUBMITTING
    cmd_ids["begin_leg2"] = f"{exec_id}:begin_leg2"
    sm.evaluate_and_begin_leg2_submit(cmd_ids["begin_leg2"], now_ts + 4.0, leg2_quote=q2)
    if target_state == "LEG2_SUBMITTING":
        return sm, cmd_ids

    if target_state == "HEDGED":
        s2 = int(sm.runtime["leg2_recalc_cents"])
        sm.confirm_leg2(
            f"{exec_id}:conf2",
            now_ts + 5.0,
            ticket_id=f"T2-{exec_id}",
            accepted_cents=s2,
            accepted_odds="2.10",
            accepted_at=now_ts + 5.0,
        )
        return sm, cmd_ids

    if target_state == "LEG2_UNCERTAIN":
        sm.mark_leg2_uncertain(f"{exec_id}:unc2", now_ts + 5.0, reason="timeout")
        return sm, cmd_ids

    # LEG2_SUBMITTING -> LEG2_REJECTED_STORNO_NEEDED
    sm.reject_leg2(f"{exec_id}:rej2", now_ts + 5.0, reason="rejected")
    if target_state == "LEG2_REJECTED_STORNO_NEEDED":
        return sm, cmd_ids

    # LEG2_REJECTED_STORNO_NEEDED -> STORNO_SUBMITTING
    cmd_ids["begin_storno"] = f"{exec_id}:begin_storno"
    sm.begin_storno(cmd_ids["begin_storno"], now_ts + 6.0)
    if target_state == "STORNO_SUBMITTING":
        return sm, cmd_ids

    if target_state == "STORNO_UNCERTAIN":
        sm.mark_storno_uncertain(f"{exec_id}:unc_st", now_ts + 7.0, reason="timeout")
        return sm, cmd_ids

    if target_state == "STORNO_CONFIRMED":
        cp = _valid_cancel_proof(ex, sm, now_ts + 7.0)
        lr = _valid_ledger_refund(ex, sm, now_ts + 7.0)
        sm.confirm_storno(f"{exec_id}:conf_st", now_ts + 7.0, cancellation_proof=cp, ledger_refund=lr)
        return sm, cmd_ids

    raise ValueError(f"Unknown target state: {target_state}")


# --------------------------------------------------------------------------- #
# Suite 1: Exact 16-State Fidelity, Exhaustive Matrix, Deadlock-Freedom & DAG #
# --------------------------------------------------------------------------- #

def suite_1_exhaustive_state_event_matrix(ex: Any, stats: VerifierStats) -> None:
    suite = "suite_1_exhaustive_state_event_matrix"
    div_before = len(stats.divergences)
    a0 = stats.assertions
    n_seqs = 0
    n_trans = 0

    # 1A. Exact static schema parity with ExecutionStateMachine.lean
    py_states = tuple(s.value for s in ex.ExecutionState)
    stats.check(py_states == LEAN_16_STATES, suite, "16_states_exact", f"py={py_states} != lean={LEAN_16_STATES}")
    py_term = frozenset(s.value for s in ex.TERMINAL_STATES)
    stats.check(py_term == LEAN_TERMINAL_STATES, suite, "4_terminal_exact", f"py={py_term}")
    py_unc = frozenset(s.value for s in ex.UNCERTAIN_STATES)
    stats.check(py_unc == LEAN_UNCERTAIN_STATES, suite, "3_uncertain_exact", f"py={py_unc}")
    py_trans = {k.value: frozenset(v.value for v in vs) for k, vs in ex.ALLOWED_TRANSITIONS.items()}
    stats.check(py_trans == LEAN_ALLOWED_TRANSITIONS, suite, "34_edges_exact", f"diff in ALLOWED_TRANSITIONS")
    stats.check(sum(len(v) for v in py_trans.values()) == 34, suite, "edge_count_34", "expected 34 edges")

    # Verify strict rank decrease on every Python ALLOWED_TRANSITIONS edge
    for src, dsts in py_trans.items():
        if src in LEAN_TERMINAL_STATES:
            stats.check(len(dsts) == 0, suite, f"terminal_no_out:{src}", f"terminal {src} has out {dsts}")
        else:
            stats.check(len(dsts) > 0, suite, f"nonterminal_has_out:{src}", f"non-terminal {src} has 0 out")
        for dst in dsts:
            stats.check(
                LEAN_STATE_RANK[dst] < LEAN_STATE_RANK[src],
                suite,
                f"rank_dec:{src}->{dst}",
                f"rank did not decrease: {LEAN_STATE_RANK[src]} -> {LEAN_STATE_RANK[dst]}",
            )

    # 1B. Exhaustive 16 states x 28 concrete ExecutionStateMachine method invocations
    def _build_actions(sm: Any, state_name: str, ts: float) -> list[tuple[str, Any, str | None, type | tuple[type, ...] | None]]:
        """Return list of (action_name, thunk, expected_to_state_or_None, expected_exc_type)."""
        p1 = int(sm.runtime["planned_leg1_cents"])
        q2_ok = _fresh_leg2_quote(ex, sm, ts, price="2.10", status="open")
        q2_bad = _fresh_leg2_quote(ex, sm, ts, price="1.05", status="open")
        q2_susp = _fresh_leg2_quote(ex, sm, ts, price="2.10", status="suspended")
        s2_planned = int(sm.runtime.get("leg2_recalc_cents") or sm.runtime["planned_leg2_cents"])
        proof1_acc = ex.ProviderOutcomeProof(
            bookmaker=sm.runtime["leg1_bookmaker"],
            proof_ref="P1-ACC",
            observed_at=ts,
            ticket_id="T1-REC",
            evidence_type="provider_ticket_query",
        )
        proof1_rej = ex.ProviderOutcomeProof(
            bookmaker=sm.runtime["leg1_bookmaker"],
            proof_ref="P1-REJ",
            observed_at=ts,
            ticket_id=None,
            evidence_type="provider_rejection_receipt",
        )
        proof2_acc = ex.ProviderOutcomeProof(
            bookmaker=sm.runtime["leg2_bookmaker"],
            proof_ref="P2-ACC",
            observed_at=ts,
            ticket_id="T2-REC",
            evidence_type="provider_ticket_query",
        )
        proof2_rej = ex.ProviderOutcomeProof(
            bookmaker=sm.runtime["leg2_bookmaker"],
            proof_ref="P2-REJ",
            observed_at=ts,
            ticket_id=None,
            evidence_type="provider_rejection_receipt",
        )
        tid1 = sm.runtime.get("leg1_ticket_id") or "T1-DUMMY"
        acc1 = int(sm.runtime.get("leg1_accepted_cents") or p1)
        cp_ok = ex.CancellationProof(
            ticket_id=tid1,
            bookmaker=sm.runtime["leg1_bookmaker"],
            cancellation_ref="CP-MAT-1",
            cancelled_at=ts,
            evidence_type="provider_cancellation_receipt",
        )
        lr_ok = ex.LedgerRefundConfirmation(
            ticket_id=tid1,
            bookmaker=sm.runtime["leg1_bookmaker"],
            ledger_entry_id="LR-MAT-1",
            refunded_cents=acc1,
            confirmed_at=ts,
            currency="EUR",
            source="ledger_payment",
        )

        unc_err = ex.UncertainOutcomeRetryForbiddenError
        inv_err = ex.InvalidStateTransitionError
        sub_err = unc_err if state_name in LEAN_UNCERTAIN_STATES else inv_err
        esc_allowed = {
            "LEG1_CONFIRMED", "LEG1_CAPPED", "LEG1_UNCERTAIN",
            "LEG2_RECALC", "LEG2_SUBMITTING", "LEG2_UNCERTAIN",
            "LEG2_REJECTED_STORNO_NEEDED", "STORNO_SUBMITTING", "STORNO_UNCERTAIN",
        }

        return [
            ("abort", lambda c: sm.abort(c, ts, reason="m"),
             "ABORTED" if state_name in {"PLANNED", "LEG1_REJECTED"} else None, inv_err),
            ("begin_leg1_ok", lambda c: sm.begin_leg1_submit(c, ts),
             "LEG1_SUBMITTING" if state_name == "PLANNED" else None, sub_err),
            ("begin_leg1_blocked", lambda c: sm.begin_leg1_submit(c, ts, kill_switch_active=True),
             "ABORTED" if state_name == "PLANNED" else None, sub_err),
            ("retry_leg1", lambda c: sm.retry_leg1(), None, sub_err),
            ("retry_leg2", lambda c: sm.retry_leg2(), None, sub_err),
            ("retry_storno", lambda c: sm.retry_storno(), None, sub_err),
            ("confirm_leg1", lambda c: sm.confirm_leg1(c, ts, ticket_id="T1-M", accepted_cents=p1, accepted_odds="2.10", accepted_at=ts),
             "LEG1_CONFIRMED" if state_name == "LEG1_SUBMITTING" else None, inv_err),
            ("cap_leg1", lambda c: sm.cap_leg1(c, ts, ticket_id="T1-M", accepted_cents=max(100, p1 - 200), accepted_odds="2.10", accepted_at=ts),
             "LEG1_CAPPED" if state_name == "LEG1_SUBMITTING" else None, inv_err),
            ("reject_leg1", lambda c: sm.reject_leg1(c, ts, reason="r", auto_abort=False),
             "LEG1_REJECTED" if state_name == "LEG1_SUBMITTING" else None, inv_err),
            ("mark_leg1_uncertain", lambda c: sm.mark_leg1_uncertain(c, ts, reason="u"),
             "LEG1_UNCERTAIN" if state_name == "LEG1_SUBMITTING" else None, inv_err),
            ("reconcile_leg1_confirmed", lambda c: sm.reconcile_leg1(c, ts, outcome="confirmed", proof=proof1_acc, accepted_cents=p1, accepted_odds="2.10", accepted_at=ts),
             "LEG1_CONFIRMED" if state_name == "LEG1_UNCERTAIN" else None, inv_err),
            ("reconcile_leg1_capped", lambda c: sm.reconcile_leg1(c, ts, outcome="capped", proof=proof1_acc, accepted_cents=max(100, p1 - 200), accepted_odds="2.10", accepted_at=ts),
             "LEG1_CAPPED" if state_name == "LEG1_UNCERTAIN" else None, inv_err),
            ("reconcile_leg1_rejected", lambda c: sm.reconcile_leg1(c, ts, outcome="rejected", proof=proof1_rej, reason="rej"),
             "LEG1_REJECTED" if state_name == "LEG1_UNCERTAIN" else None, inv_err),
            ("reconcile_leg1_manual", lambda c: sm.reconcile_leg1(c, ts, outcome="manual", reason="esc"),
             "MANUAL_INTERVENTION_REQUIRED" if state_name == "LEG1_UNCERTAIN" else None, inv_err),
            ("fail_leg2_prepare", lambda c: sm.fail_leg2_prepare(c, ts, reason="prep_fail"),
             "LEG2_REJECTED_STORNO_NEEDED" if state_name in {"LEG1_CONFIRMED", "LEG1_CAPPED", "LEG2_RECALC"} else None, inv_err),
            ("enter_leg2_recalc_ok", lambda c: sm.enter_leg2_recalc(c, ts, leg2_quote=q2_ok),
             "LEG2_RECALC" if state_name in {"LEG1_CONFIRMED", "LEG1_CAPPED"} else None, inv_err),
            ("enter_leg2_recalc_unavail", lambda c: sm.enter_leg2_recalc(c, ts, leg2_quote=q2_susp, storno_on_unavailable=True),
             "LEG2_REJECTED_STORNO_NEEDED" if state_name in {"LEG1_CONFIRMED", "LEG1_CAPPED"} else None, inv_err),
            ("begin_leg2_ok", lambda c: sm.evaluate_and_begin_leg2_submit(c, ts, leg2_quote=q2_ok),
             "LEG2_SUBMITTING" if state_name == "LEG2_RECALC" else None, sub_err),
            ("begin_leg2_bad_odds", lambda c: sm.evaluate_and_begin_leg2_submit(c, ts, leg2_quote=q2_bad),
             "LEG2_REJECTED_STORNO_NEEDED" if state_name == "LEG2_RECALC" else None, sub_err),
            ("confirm_leg2_hedged", lambda c: sm.confirm_leg2(c, ts, ticket_id="T2-M", accepted_cents=s2_planned, accepted_odds="2.10", accepted_at=ts),
             "HEDGED" if state_name == "LEG2_SUBMITTING" else None, inv_err),
            ("confirm_leg2_partial_manual", lambda c: sm.confirm_leg2(c, ts, ticket_id="T2-M", accepted_cents=max(100, s2_planned - 100), accepted_odds="2.10", accepted_at=ts),
             "MANUAL_INTERVENTION_REQUIRED" if state_name == "LEG2_SUBMITTING" else None, inv_err),
            ("reject_leg2", lambda c: sm.reject_leg2(c, ts, reason="rej2"),
             "LEG2_REJECTED_STORNO_NEEDED" if state_name == "LEG2_SUBMITTING" else None, inv_err),
            ("mark_leg2_uncertain", lambda c: sm.mark_leg2_uncertain(c, ts, reason="u2"),
             "LEG2_UNCERTAIN" if state_name == "LEG2_SUBMITTING" else None, inv_err),
            ("reconcile_leg2_hedged", lambda c: sm.reconcile_leg2(c, ts, outcome="confirmed", proof=proof2_acc, accepted_cents=s2_planned, accepted_odds="2.10", accepted_at=ts),
             "HEDGED" if state_name == "LEG2_UNCERTAIN" else None, inv_err),
            ("reconcile_leg2_rejected", lambda c: sm.reconcile_leg2(c, ts, outcome="rejected", proof=proof2_rej, reason="rej2"),
             "LEG2_REJECTED_STORNO_NEEDED" if state_name == "LEG2_UNCERTAIN" else None, inv_err),
            ("reconcile_leg2_manual", lambda c: sm.reconcile_leg2(c, ts, outcome="manual", reason="esc2"),
             "MANUAL_INTERVENTION_REQUIRED" if state_name == "LEG2_UNCERTAIN" else None, inv_err),
            ("begin_storno_ok", lambda c: sm.begin_storno(c, ts),
             "STORNO_SUBMITTING" if state_name == "LEG2_REJECTED_STORNO_NEEDED" else None, sub_err),
            ("begin_storno_expired", lambda c: sm.begin_storno(c, ts, ticket_deadline_at=ts - 1.0),
             "MANUAL_INTERVENTION_REQUIRED" if state_name == "LEG2_REJECTED_STORNO_NEEDED" else None, sub_err),
            ("record_cancel_proof", lambda c: sm.record_cancellation_proof(c, ts, cp_ok),
             state_name if state_name in {"STORNO_SUBMITTING", "STORNO_UNCERTAIN"} else None, inv_err),
            ("record_ledger_refund", lambda c: sm.record_ledger_refund_confirmation(c, ts, lr_ok),
             state_name if state_name in {"STORNO_SUBMITTING", "STORNO_UNCERTAIN"} else None, inv_err),
            ("confirm_storno_dual", lambda c: sm.confirm_storno(c, ts, cancellation_proof=cp_ok, ledger_refund=lr_ok),
             "STORNO_CONFIRMED" if state_name == "STORNO_SUBMITTING" else None, inv_err),
            ("mark_storno_uncertain", lambda c: sm.mark_storno_uncertain(c, ts, reason="us"),
             "STORNO_UNCERTAIN" if state_name == "STORNO_SUBMITTING" else None, inv_err),
            ("reconcile_storno_confirm", lambda c: sm.reconcile_storno(c, ts, cancellation_proof=cp_ok, ledger_refund=lr_ok),
             "STORNO_CONFIRMED" if state_name == "STORNO_UNCERTAIN" else None, inv_err),
            ("reconcile_storno_manual", lambda c: sm.reconcile_storno(c, ts, escalate_reason="esc_s"),
             "MANUAL_INTERVENTION_REQUIRED" if state_name == "STORNO_UNCERTAIN" else None, inv_err),
            ("escalate_to_manual", lambda c: sm.escalate_to_manual(c, ts, reason="esc"),
             "MANUAL_INTERVENTION_REQUIRED" if state_name in esc_allowed else None, inv_err),
        ]

    with _tmp_dir() as tmp:
        db_path = Path(tmp) / "matrix.db"
        with ex.ExecutionJournal(db_path) as journal:
            cell_idx = 0
            for st in LEAN_16_STATES:
                # Build fresh probe to enumerate actions
                probe_id = f"mat-probe-{st}"
                sm_probe, _ = _reach_state(ex, journal, probe_id, st, now_ts=T0)
                journal.verify_execution_integrity(probe_id)
                actions_meta = _build_actions(sm_probe, st, T0 + 10.0)
                for act_idx, (act_name, _, exp_to, exp_exc) in enumerate(actions_meta):
                    cell_idx += 1
                    n_seqs += 1
                    eid = f"mat-{cell_idx:04d}-{st}-{act_idx}"
                    sm, _ = _reach_state(ex, journal, eid, st, now_ts=T0)
                    ts = T0 + 10.0
                    _, fn, _, _ = _build_actions(sm, st, ts)[act_idx]
                    snap_before = _db_fingerprint(journal)
                    cmd = f"{eid}:act:{act_name}"
                    if exp_to is not None:
                        out = fn(cmd)
                        n_trans += 1
                        stats.check(
                            out.state.value == exp_to and sm.state.value == exp_to,
                            suite,
                            f"{st}:{act_name}",
                            f"expected {exp_to}, got out={out.state.value} sm={sm.state.value}",
                        )
                        is_self_proof = (st == exp_to and act_name in {"record_cancel_proof", "record_ledger_refund"})
                        stats.check(
                            is_self_proof or (exp_to in LEAN_ALLOWED_TRANSITIONS[st]),
                            suite,
                            f"{st}:{act_name}:allowed",
                            f"{st}->{exp_to} not in ALLOWED_TRANSITIONS",
                        )
                        journal.verify_execution_integrity(eid)
                        stats.check(True, suite, f"{st}:{act_name}:integrity", "ok")
                    else:
                        raised: Exception | None = None
                        try:
                            fn(cmd)
                        except Exception as exc:
                            raised = exc
                        n_trans += 1
                        stats.check(
                            raised is not None and isinstance(raised, exp_exc),
                            suite,
                            f"{st}:{act_name}:reject",
                            f"expected {exp_exc}, got {type(raised).__name__ if raised else 'NO_ERROR'}: {raised}",
                        )
                        stats.check(
                            _db_fingerprint(journal) == snap_before,
                            suite,
                            f"{st}:{act_name}:no_mutation",
                            "rejected action mutated SQLite journal",
                        )

            # 1C. Constructive <= 2-step terminal reachability from every non-terminal state
            for st in LEAN_16_STATES:
                n_seqs += 1
                eid = f"reach-{st}"
                sm, _ = _reach_state(ex, journal, eid, st, now_ts=T0)
                steps = 0
                t_cur = T0 + 10.0
                if st in {"PLANNED", "LEG1_REJECTED"}:
                    sm.abort(f"{eid}:term1", t_cur, reason="reach")
                    steps = 1
                elif st == "LEG1_SUBMITTING":
                    sm.mark_leg1_uncertain(f"{eid}:term1", t_cur, reason="reach")
                    sm.escalate_to_manual(f"{eid}:term2", t_cur + 1.0, reason="reach")
                    steps = 2
                elif st not in LEAN_TERMINAL_STATES:
                    sm.escalate_to_manual(f"{eid}:term1", t_cur, reason="reach")
                    steps = 1
                n_trans += steps
                stats.check(
                    sm.is_terminal and steps <= 2,
                    suite,
                    f"reach_terminal:{st}",
                    f"state={sm.state.value} steps={steps}",
                )
                journal.verify_execution_integrity(eid)
                stats.check(True, suite, f"reach_terminal_integrity:{st}", "ok")

            # 1D. Sharp 10-step worst-case path witness matching Lean `longest_path_exact_ten_steps`
            n_seqs += 1
            eid = "longest-10-step"
            sm, _ = _reach_state(ex, journal, eid, "PLANNED", now_ts=T0)
            p1 = int(sm.runtime["planned_leg1_cents"])
            sm.begin_leg1_submit(f"{eid}:s1", T0 + 1.0)
            sm.mark_leg1_uncertain(f"{eid}:s2", T0 + 2.0, reason="u1")
            p1_prf = ex.ProviderOutcomeProof(sm.runtime["leg1_bookmaker"], "P1-10", T0 + 3.0, ticket_id="T1-10")
            sm.reconcile_leg1(f"{eid}:s3", T0 + 3.0, outcome="confirmed", proof=p1_prf, accepted_cents=p1, accepted_odds="2.10", accepted_at=T0 + 3.0)
            q2 = _fresh_leg2_quote(ex, sm, T0 + 4.0)
            sm.enter_leg2_recalc(f"{eid}:s4", T0 + 4.0, leg2_quote=q2)
            sm.evaluate_and_begin_leg2_submit(f"{eid}:s5", T0 + 5.0, leg2_quote=q2)
            sm.mark_leg2_uncertain(f"{eid}:s6", T0 + 6.0, reason="u2")
            p2_rej = ex.ProviderOutcomeProof(sm.runtime["leg2_bookmaker"], "P2-10", T0 + 7.0, ticket_id=None, evidence_type="provider_rejection_receipt")
            sm.reconcile_leg2(f"{eid}:s7", T0 + 7.0, outcome="rejected", proof=p2_rej, reason="rej2")
            sm.begin_storno(f"{eid}:s8", T0 + 8.0)
            sm.mark_storno_uncertain(f"{eid}:s9", T0 + 9.0, reason="us")
            sm.reconcile_storno(
                f"{eid}:s10",
                T0 + 10.0,
                cancellation_proof=_valid_cancel_proof(ex, sm, T0 + 10.0, ref="CR-10"),
                ledger_refund=_valid_ledger_refund(ex, sm, T0 + 10.0, entry_id="LR-10"),
            )
            n_trans += 10
            entries = journal.list_entries(eid)
            visited = [e.to_state.value for e in entries]
            expected_10 = [
                "PLANNED", "LEG1_SUBMITTING", "LEG1_UNCERTAIN", "LEG1_CONFIRMED",
                "LEG2_RECALC", "LEG2_SUBMITTING", "LEG2_UNCERTAIN",
                "LEG2_REJECTED_STORNO_NEEDED", "STORNO_SUBMITTING", "STORNO_UNCERTAIN",
                "STORNO_CONFIRMED",
            ]
            stats.check(visited == expected_10 and len(entries) == 11, suite, "longest_10_step", f"visited={visited}")
            journal.verify_execution_integrity(eid)
            stats.check(True, suite, "longest_10_step_integrity", "ok")

    stats.record_suite(suite, n_seqs, n_trans, stats.assertions - a0, div_before)


# --------------------------------------------------------------------------- #
# Suite 2: Exhaustive R16 Storno Ordering Permutations & Window Gate          #
# --------------------------------------------------------------------------- #

def suite_2_storno_ordering_adversarial(ex: Any, stats: VerifierStats) -> None:
    suite = "suite_2_storno_ordering_adversarial"
    div_before = len(stats.divergences)
    a0 = stats.assertions
    n_seqs = 0
    n_trans = 0

    verified_books = ("FortunaSK", "NikeSK", "Tipos", "TipsportSK", "MonacoBetSK")
    non_verified_books = ("Synottip", "Stake", "Bet365", "Pinnacle", "etipos.sk")
    aliases = (
        ("fortuna", "FortunaSK"),
        ("Fortuna SK", "FortunaSK"),
        ("Niké", "NikeSK"),
        ("Niké SK", "NikeSK"),
        ("etipos", "Tipos"),
        ("TiposSK", "Tipos"),
        ("tipsport", "TipsportSK"),
        ("MonacoBet", "MonacoBetSK"),
        ("SYNOTtip", "Synottip"),
        ("SYNOTtip SK", "Synottip"),
        ("Stake.com", "Stake"),
        ("stake", "Stake"),
    )
    for raw, exp in aliases:
        stats.check(ex.canonical_bookmaker(raw) == exp, suite, f"alias:{raw}", f"got {ex.canonical_bookmaker(raw)} != {exp}")

    # Exact rank matrix parity
    expected_ranks = {
        "FortunaSK": (1, True, 600, None),
        "NikeSK": (2, True, 300, None),
        "Tipos": (3, True, 60, None),
        "TipsportSK": (4, True, None, 30),
        "MonacoBetSK": (4, True, None, 30),
        "Synottip": (5, False, None, None),
        "Stake": (6, False, None, None),
        "Bet365": (99, False, None, None),
    }
    for bk, (rk, ver, ws, mws) in expected_ranks.items():
        r = ex.get_storno_rule(bk)
        stats.check(
            (r.rank, r.is_verified_online_cancellable, r.window_seconds, r.min_window_seconds) == (rk, ver, ws, mws),
            suite,
            f"rule:{bk}",
            f"got {(r.rank, r.is_verified_online_cancellable, r.window_seconds, r.min_window_seconds)}",
        )

    # 2A. Exhaustive 2-leg permutations across all books x flags (both orders)
    all_books = ("FortunaSK", "NikeSK", "Tipos", "TipsportSK", "MonacoBetSK", "Synottip", "Stake", "UnknownBook", "Niké", "SYNOTtip", "Stake.com")
    flag_combos = [
        (True, True, False),
        (True, False, False),
        (False, True, False),
        (True, True, True),
        (None, True, False),
        (True, None, False),
    ]
    for b1 in all_books:
        for b2 in all_books:
            for sv1, sa1, lv1 in flag_combos:
                for sv2, sa2, lv2 in ((True, True, False), (True, False, False), (False, True, False), (True, True, True)):
                    n_seqs += 1
                    l1 = {"bookmaker": b1, "storno_verified": sv1, "storno_activated": sa1, "is_live": lv1}
                    l2 = {"bookmaker": b2, "storno_verified": sv2, "storno_activated": sa2, "is_live": lv2}
                    ordered = ex.select_leg_order([l1, l2])
                    r1 = ex.get_storno_rule(b1)
                    r2 = ex.get_storno_rule(b2)
                    v1 = r1.is_verified_online_cancellable and bool(sv1) and bool(sa1) and not lv1
                    v2 = r2.is_verified_online_cancellable and bool(sv2) and bool(sa2) and not lv2
                    if v1 or v2:
                        stats.check(
                            ordered[0].is_verified_online_cancellable is True,
                            suite,
                            f"pair_inv:{b1}/{b2}",
                            f"non-cancellable placed first: {ordered[0]}",
                        )
                    if (not v1) and v2:
                        stats.check(
                            ordered[0].original_index == 1,
                            suite,
                            f"non_canc_never_first:{b1}/{b2}",
                            f"expected index 1 first, got {ordered[0].original_index}",
                        )
                    if v1 and (not v2):
                        stats.check(
                            ordered[0].original_index == 0,
                            suite,
                            f"canc_stays_first:{b1}/{b2}",
                            f"expected index 0 first, got {ordered[0].original_index}",
                        )
                    if v1 and v2:
                        stats.check(
                            ordered[0].rule.rank <= ordered[1].rule.rank,
                            suite,
                            f"rank_monotone:{b1}/{b2}",
                            f"rank {ordered[0].rule.rank} > {ordered[1].rule.rank}",
                        )

    # 2B. 3-leg permutations: whenever any leg is verified online-cancellable, Leg 1 MUST be verified online-cancellable
    triples = [
        ("Stake", "Synottip", "TipsportSK"),
        ("Synottip", "UnknownX", "FortunaSK"),
        ("Stake", "MonacoBetSK", "Synottip"),
        ("Bet365", "Tipos", "Stake"),
        ("TipsportSK", "MonacoBetSK", "Stake"),  # MonacoBetSK < TipsportSK alphabetically!
    ]
    for a, b, c in triples:
        for perm in ((a, b, c), (a, c, b), (b, a, c), (b, c, a), (c, a, b), (c, b, a)):
            n_seqs += 1
            ordered = ex.select_leg_order([{"bookmaker": x} for x in perm], require_verified_leg1=True)
            stats.check(
                ordered[0].is_verified_online_cancellable is True,
                suite,
                f"triple:{perm}",
                f"got {ordered[0]}",
            )
            if set(perm) == {"TipsportSK", "MonacoBetSK", "Stake"}:
                stats.check(
                    ordered[0].canonical_bookmaker == "MonacoBetSK",
                    suite,
                    f"tiebreak_rank4:{perm}",
                    f"expected MonacoBetSK, got {ordered[0].canonical_bookmaker}",
                )

    # 2C. require_verified_leg1=True rejects all-non-cancellable pairs
    for b1 in non_verified_books:
        for b2 in non_verified_books:
            n_seqs += 1
            raised = False
            try:
                ex.select_leg_order([{"bookmaker": b1}, {"bookmaker": b2}], require_verified_leg1=True)
            except ValueError:
                raised = True
            stats.check(raised, suite, f"require_ver_reject:{b1}/{b2}", "expected ValueError")

    # 2D. Real ExecutionStateMachine.plan + begin_leg1_submit storno ordering integration
    with _tmp_dir() as tmp:
        with ex.ExecutionJournal(Path(tmp) / "storno.db") as journal:
            idx = 0
            for bad in ("Synottip", "Stake", "Bet365"):
                for good in verified_books:
                    for swapped in (False, True):
                        idx += 1
                        n_seqs += 1
                        b_first, b_second = (good, bad) if swapped else (bad, good)
                        legs = _make_arb_legs(ex, book1=b_first, book2=b_second, now_ts=T0)
                        eid = f"sm-ord-{idx}"
                        sm = ex.ExecutionStateMachine.plan(
                            journal, f"{eid}:plan", eid, legs=legs, policy=_make_policy(ex), now_ts=T0, anchor_euros=10
                        )
                        n_trans += 1
                        stats.check(
                            sm.runtime["leg1_bookmaker"] == good,
                            suite,
                            f"plan_order:{b_first}/{b_second}",
                            f"expected leg1={good}, got {sm.runtime['leg1_bookmaker']}",
                        )
            # All-non-cancellable pair (Synottip x Stake, Bet365 x Synottip) MUST abort on begin_leg1_submit!
            for b1, b2 in (("Synottip", "Stake"), ("Bet365", "Synottip"), ("Stake", "Bet365")):
                idx += 1
                n_seqs += 1
                eid = f"sm-noncanc-{idx}"
                legs = _make_arb_legs(ex, book1=b1, book2=b2, now_ts=T0)
                sm = ex.ExecutionStateMachine.plan(
                    journal, f"{eid}:plan", eid, legs=legs, policy=_make_policy(ex), now_ts=T0, anchor_euros=10
                )
                out = sm.begin_leg1_submit(f"{eid}:b1", T0 + 1.0)
                n_trans += 2
                stats.check(
                    out.state == ex.ExecutionState.ABORTED and not out.external_submit_allowed,
                    suite,
                    f"noncanc_abort:{b1}/{b2}",
                    f"expected ABORTED, got {out}",
                )

    # 2E. evaluate_storno_window boundary attacks
    window_cases = [
        ("FortunaSK", T0, T0 + 600.0, None, False, True, None, 0.0, True),
        ("FortunaSK", T0, T0 + 600.001, None, False, True, None, 0.0, False),
        ("FortunaSK", T0, T0 + 595.0, None, False, True, None, 5.0, True),
        ("FortunaSK", T0, T0 + 595.1, None, False, True, None, 5.0, False),
        ("FortunaSK", T0, T0 + 10.0, T0 + 10.0, False, True, None, 0.0, False),  # event already started
        ("FortunaSK", T0, T0 + 10.0, T0 + 15.0, False, True, None, 6.0, False),  # margin exceeds event start
        ("FortunaSK", T0, T0 + 10.0, None, True, True, None, 0.0, False),  # LIVE forbidden
        ("FortunaSK", T0, T0 + 10.0, None, False, False, None, 0.0, False),  # deactivated
        ("TipsportSK", T0, T0 + 30.0, None, False, True, None, 0.0, True),
        ("TipsportSK", T0, T0 + 30.1, None, False, True, None, 0.0, False),
        ("TipsportSK", T0, T0 + 5.0, None, False, False, None, 0.0, False),
        ("Synottip", T0, T0 + 1.0, None, False, True, None, 0.0, False),
        ("Stake", T0, T0 + 1.0, None, False, True, None, 0.0, False),
        ("Bet365", T0, T0 + 1.0, None, False, True, None, 0.0, False),
        ("FortunaSK", T0, T0 - 1.0, None, False, True, None, 0.0, False),  # now < accepted
        ("FortunaSK", T0, float("nan"), None, False, True, None, 0.0, False),
        ("FortunaSK", T0, float("inf"), None, False, True, None, 0.0, False),
        ("FortunaSK", T0, T0 + 1.0, None, False, True, None, -1.0, False),
    ]
    for bk, acc, now, ev_s, lv, act, td, marg, exp in window_cases:
        n_seqs += 1
        res = ex.evaluate_storno_window(
            bk, acc, now, event_start_at=ev_s, is_live=lv, storno_activated=act,
            ticket_deadline_at=td, safety_margin_sec=marg,
        )
        stats.check(res.eligible is exp, suite, f"window:{bk}:{now-acc if isinstance(now, float) and now==now else now}", f"got {res}")

    stats.record_suite(suite, n_seqs, n_trans, stats.assertions - a0, div_before)


# --------------------------------------------------------------------------- #
# Suite 3: Adversarial Dual-Proof Refund Spoofing Attacks                     #
# --------------------------------------------------------------------------- #

def suite_3_dual_proof_refund_attacks(ex: Any, stats: VerifierStats) -> None:
    suite = "suite_3_dual_proof_refund_attacks"
    div_before = len(stats.divergences)
    a0 = stats.assertions
    n_seqs = 0
    n_trans = 0

    balance_delta_spoof_labels = (
        "balance_delta",
        "BALANCE_DELTA",
        "balance-delta",
        "balance delta",
        "balance_change",
        "balance_diff",
        "wallet_delta",
        "account_balance_delta",
        "account_delta",
        "my_balance_delta_signal",
        "wallet_balance_change",
        "balance_diff_observed",
    )
    disallowed_labels = (
        "screenshot",
        "email_notice",
        "manual_note",
        "operator_attestation",
        "unknown",
        "   ",
    )

    # 3A. Constructor-level spoofing rejections on CancellationProof, LedgerRefundConfirmation, ProviderOutcomeProof
    for lbl in balance_delta_spoof_labels:
        n_seqs += 1
        for ctor_name, fn in (
            ("CancelProof", lambda: ex.CancellationProof("T1", "FortunaSK", "R1", T0, evidence_type=lbl)),
            ("LedgerRefund", lambda: ex.LedgerRefundConfirmation("T1", "FortunaSK", "L1", 1000, T0, source=lbl)),
            ("ProviderProof", lambda: ex.ProviderOutcomeProof("FortunaSK", "P1", T0, ticket_id="T1", evidence_type=lbl)),
        ):
            raised = None
            try:
                fn()
            except Exception as exc:
                raised = exc
            stats.check(
                isinstance(raised, ex.BalanceDeltaInsufficientError),
                suite,
                f"ctor_bal_spoof:{ctor_name}:{lbl}",
                f"expected BalanceDeltaInsufficientError, got {raised!r}",
            )

    for lbl in disallowed_labels + tuple(ex.ALLOWED_LEDGER_REFUND_SOURCES):
        n_seqs += 1
        raised = None
        try:
            ex.CancellationProof("T1", "FortunaSK", "R1", T0, evidence_type=lbl)
        except Exception as exc:
            raised = exc
        stats.check(isinstance(raised, ex.StornoConfirmationError), suite, f"cancel_disallowed:{lbl}", f"got {raised!r}")

    for lbl in disallowed_labels + tuple(ex.ALLOWED_CANCELLATION_EVIDENCE_TYPES):
        n_seqs += 1
        raised = None
        try:
            ex.LedgerRefundConfirmation("T1", "FortunaSK", "L1", 1000, T0, source=lbl)
        except Exception as exc:
            raised = exc
        stats.check(isinstance(raised, ex.StornoConfirmationError), suite, f"ledger_disallowed:{lbl}", f"got {raised!r}")

    # 3B. Live ExecutionStateMachine attacks in BOTH STORNO_SUBMITTING and STORNO_UNCERTAIN
    with _tmp_dir() as tmp:
        with ex.ExecutionJournal(Path(tmp) / "dual_proof.db") as journal:
            for start_state in ("STORNO_SUBMITTING", "STORNO_UNCERTAIN"):
                eid = f"dp-{start_state}"
                sm, _ = _reach_state(ex, journal, eid, start_state, now_ts=T0)
                t_now = T0 + 10.0
                tid = sm.runtime["leg1_ticket_id"]
                bm = sm.runtime["leg1_bookmaker"]
                other_bm = sm.runtime["leg2_bookmaker"]
                acc_c = int(sm.runtime["leg1_accepted_cents"])
                acc_at = float(sm.runtime["leg1_accepted_at"])
                bd = ex.BalanceDeltaObservation(bookmaker=bm, delta_cents=acc_c, observed_at=t_now, ticket_id=tid)
                cp_ok = _valid_cancel_proof(ex, sm, t_now, ref="CR-VALID-1")
                lr_ok = _valid_ledger_refund(ex, sm, t_now, entry_id="LR-VALID-1")

                def _call_confirm(cmd_id: str, **kw: Any) -> Any:
                    if start_state == "STORNO_SUBMITTING":
                        return sm.confirm_storno(cmd_id, t_now, **kw)
                    return sm.reconcile_storno(cmd_id, t_now, **kw)

                attack_vectors: list[tuple[str, dict[str, Any], type]] = [
                    ("neither_proof", {}, ex.StornoConfirmationError),
                    ("balance_delta_obj_alone", {"balance_delta": bd}, ex.BalanceDeltaInsufficientError),
                    ("balance_delta_int_alone", {"balance_delta": acc_c}, ex.BalanceDeltaInsufficientError),
                    ("balance_delta_zero_alone", {"balance_delta": 0}, ex.BalanceDeltaInsufficientError),
                    ("bd_in_cancel_arg", {"cancellation_proof": bd, "ledger_refund": lr_ok}, ex.BalanceDeltaInsufficientError),
                    ("bd_in_ledger_arg", {"cancellation_proof": cp_ok, "ledger_refund": bd}, ex.BalanceDeltaInsufficientError),
                    ("cancel_only_no_ledger", {"cancellation_proof": cp_ok}, ex.StornoConfirmationError),
                    ("cancel_plus_bd_no_ledger", {"cancellation_proof": cp_ok, "balance_delta": bd}, ex.BalanceDeltaInsufficientError),
                    ("ledger_only_no_cancel", {"ledger_refund": lr_ok}, ex.StornoConfirmationError),
                    ("ledger_plus_bd_no_cancel", {"ledger_refund": lr_ok, "balance_delta": bd}, ex.BalanceDeltaInsufficientError),
                    ("recycled_ref_exact", {
                        "cancellation_proof": _valid_cancel_proof(ex, sm, t_now, ref="SAME-REF"),
                        "ledger_refund": _valid_ledger_refund(ex, sm, t_now, entry_id="SAME-REF"),
                    }, ex.StornoConfirmationError),
                    ("recycled_ref_case_space", {
                        "cancellation_proof": _valid_cancel_proof(ex, sm, t_now, ref="  Same-Ref-9  "),
                        "ledger_refund": _valid_ledger_refund(ex, sm, t_now, entry_id="same-ref-9"),
                    }, ex.StornoConfirmationError),
                    ("recycled_ref_unicode_casefold", {
                        "cancellation_proof": _valid_cancel_proof(ex, sm, t_now, ref="REF-STRASSE"),
                        "ledger_refund": _valid_ledger_refund(ex, sm, t_now, entry_id="ref-straße"),
                    }, ex.StornoConfirmationError),
                    ("wrong_cancel_ticket", {
                        "cancellation_proof": ex.CancellationProof("WRONG-T", bm, "CR-W1", t_now),
                        "ledger_refund": lr_ok,
                    }, ex.StornoConfirmationError),
                    ("wrong_ledger_ticket", {
                        "cancellation_proof": cp_ok,
                        "ledger_refund": ex.LedgerRefundConfirmation("WRONG-T", bm, "LR-W1", acc_c, t_now),
                    }, ex.StornoConfirmationError),
                    ("wrong_cancel_bookmaker", {
                        "cancellation_proof": ex.CancellationProof(tid, other_bm, "CR-W2", t_now),
                        "ledger_refund": lr_ok,
                    }, ex.StornoConfirmationError),
                    ("wrong_ledger_bookmaker", {
                        "cancellation_proof": cp_ok,
                        "ledger_refund": ex.LedgerRefundConfirmation(tid, other_bm, "LR-W2", acc_c, t_now),
                    }, ex.StornoConfirmationError),
                    ("under_refund_1c", {
                        "cancellation_proof": cp_ok,
                        "ledger_refund": ex.LedgerRefundConfirmation(tid, bm, "LR-W3", acc_c - 1, t_now),
                    }, ex.StornoConfirmationError),
                    ("over_refund_1c", {
                        "cancellation_proof": cp_ok,
                        "ledger_refund": ex.LedgerRefundConfirmation(tid, bm, "LR-W4", acc_c + 1, t_now),
                    }, ex.StornoConfirmationError),
                    ("backdated_cancel_ts", {
                        "cancellation_proof": ex.CancellationProof(tid, bm, "CR-W5", acc_at - 0.01),
                        "ledger_refund": lr_ok,
                    }, ex.StornoConfirmationError),
                    ("backdated_ledger_ts", {
                        "cancellation_proof": cp_ok,
                        "ledger_refund": ex.LedgerRefundConfirmation(tid, bm, "LR-W5", acc_c, acc_at - 0.01),
                    }, ex.StornoConfirmationError),
                ]
                if start_state == "STORNO_UNCERTAIN":
                    attack_vectors.append(("whitespace_escalate_with_bd", {"escalate_reason": "   ", "balance_delta": bd}, ex.BalanceDeltaInsufficientError))

                for a_idx, (label, kw, exp_err) in enumerate(attack_vectors):
                    n_seqs += 1
                    snap = _db_fingerprint(journal)
                    raised = None
                    try:
                        _call_confirm(f"{eid}:atk:{a_idx}:{label}", **kw)
                    except Exception as exc:
                        raised = exc
                    n_trans += 1
                    stats.check(
                        isinstance(raised, exp_err),
                        suite,
                        f"{start_state}:{label}:exc",
                        f"expected {exp_err.__name__}, got {type(raised).__name__ if raised else 'NONE'}: {raised}",
                    )
                    stats.check(
                        sm.state.value == start_state and _db_fingerprint(journal) == snap,
                        suite,
                        f"{start_state}:{label}:no_transition",
                        f"state became {sm.state.value} or DB mutated",
                    )

                # DualProofCancellationEvidence.validate_complete parity on balance_delta / single proof
                for ev_label, ev_obj, exp_e in (
                    ("dp_bd_only", ex.DualProofCancellationEvidence(balance_delta=bd), ex.BalanceDeltaInsufficientError),
                    ("dp_cancel_bd", ex.DualProofCancellationEvidence(cancellation_proof=cp_ok, balance_delta=bd), ex.BalanceDeltaInsufficientError),
                    ("dp_ledger_bd", ex.DualProofCancellationEvidence(ledger_refund=lr_ok, balance_delta=bd), ex.BalanceDeltaInsufficientError),
                    ("dp_recycled", ex.DualProofCancellationEvidence(
                        cancellation_proof=_valid_cancel_proof(ex, sm, t_now, ref="DUP-1"),
                        ledger_refund=_valid_ledger_refund(ex, sm, t_now, entry_id="dup-1"),
                    ), ex.StornoConfirmationError),
                ):
                    n_seqs += 1
                    raised = None
                    try:
                        ev_obj.validate_complete(ticket_id=tid, bookmaker=bm, expected_refund_cents=acc_c, accepted_at=acc_at)
                    except Exception as exc:
                        raised = exc
                    stats.check(isinstance(raised, exp_e), suite, f"{start_state}:{ev_label}", f"got {raised!r}")

            # 3C. Two-step proof recording across crash (STORNO_SUBMITTING -> recover -> STORNO_UNCERTAIN)
            #     Verify single recorded proof + balance_delta STILL fails, conflicting/recycled proof fails,
            #     and independent 2nd proof cleanly completes STORNO_CONFIRMED!
            n_seqs += 1
            eid_split = "dp-split-across-crash"
            sm, _ = _reach_state(ex, journal, eid_split, "STORNO_SUBMITTING", now_ts=T0)
            t_now = T0 + 10.0
            cp_split = _valid_cancel_proof(ex, sm, t_now, ref="SPLIT-CR-1")
            bd_split = ex.BalanceDeltaObservation(sm.runtime["leg1_bookmaker"], int(sm.runtime["leg1_accepted_cents"]), t_now, sm.runtime["leg1_ticket_id"])

            # Recording BalanceDeltaObservation into record_cancellation_proof / record_ledger_refund_confirmation fails
            for rname, rfn in (
                ("rec_cp_bd", lambda: sm.record_cancellation_proof(f"{eid_split}:bad_cp", t_now, bd_split)),
                ("rec_lr_bd", lambda: sm.record_ledger_refund_confirmation(f"{eid_split}:bad_lr", t_now, bd_split)),
            ):
                raised = None
                try:
                    rfn()
                except Exception as exc:
                    raised = exc
                stats.check(isinstance(raised, ex.BalanceDeltaInsufficientError), suite, rname, f"got {raised!r}")

            out_cp = sm.record_cancellation_proof(f"{eid_split}:rec_cp", t_now, cp_split)
            n_trans += 1
            stats.check(out_cp.state == ex.ExecutionState.STORNO_SUBMITTING, suite, "split_cp_stays_submitting", f"got {out_cp.state}")

            # Recorded cancel proof + balance_delta STILL cannot confirm
            snap = _db_fingerprint(journal)
            raised = None
            try:
                sm.confirm_storno(f"{eid_split}:bd_after_cp", t_now, balance_delta=bd_split)
            except Exception as exc:
                raised = exc
            stats.check(
                isinstance(raised, ex.BalanceDeltaInsufficientError) and _db_fingerprint(journal) == snap,
                suite,
                "split_cp_plus_bd_rejected",
                f"got {raised!r}",
            )

            # Crash & recover -> STORNO_UNCERTAIN (preserving recorded cancellation_proof)
            sm, rec_info = ex.ExecutionStateMachine.recover(journal, eid_split, now_ts=t_now + 1.0)
            n_trans += 1
            stats.check(sm.state == ex.ExecutionState.STORNO_UNCERTAIN and rec_info.recovered_from_inflight, suite, "split_recovered_uncertain", f"got {sm.state}")

            # Recycled ref in 2nd proof MUST fail!
            raised = None
            try:
                sm.record_ledger_refund_confirmation(
                    f"{eid_split}:rec_dup", t_now + 2.0, _valid_ledger_refund(ex, sm, t_now + 2.0, entry_id="split-cr-1")
                )
            except Exception as exc:
                raised = exc
            stats.check(isinstance(raised, ex.StornoConfirmationError), suite, "split_recycled_ref_rejected", f"got {raised!r}")

            # Conflicting CancellationProof MUST fail!
            raised = None
            try:
                sm.reconcile_storno(
                    f"{eid_split}:conflict_cp",
                    t_now + 2.0,
                    cancellation_proof=_valid_cancel_proof(ex, sm, t_now + 2.0, ref="OTHER-CR"),
                    ledger_refund=_valid_ledger_refund(ex, sm, t_now + 2.0, entry_id="SPLIT-LR-2"),
                )
            except Exception as exc:
                raised = exc
            stats.check(isinstance(raised, ex.StornoConfirmationError), suite, "split_conflicting_cp_rejected", f"got {raised!r}")

            # Independent LedgerRefundConfirmation completes STORNO_CONFIRMED cleanly!
            lr_split = _valid_ledger_refund(ex, sm, t_now + 2.0, entry_id="SPLIT-LR-2", source="account_statement_credit")
            out_done = sm.reconcile_storno(f"{eid_split}:done", t_now + 2.0, ledger_refund=lr_split, balance_delta=bd_split)
            n_trans += 1
            stats.check(out_done.state == ex.ExecutionState.STORNO_CONFIRMED, suite, "split_dual_proof_confirmed", f"got {out_done.state}")
            journal.verify_execution_integrity(eid_split)
            stats.check(True, suite, "split_dual_proof_integrity", "ok")

            # 3D. Reverse order: record ONLY LedgerRefundConfirmation first, verify balance_delta fails, then confirm with independent CancellationProof
            n_seqs += 1
            eid_rev = "dp-ledger-first"
            sm_r, _ = _reach_state(ex, journal, eid_rev, "STORNO_SUBMITTING", now_ts=T0)
            lr_first = _valid_ledger_refund(ex, sm_r, t_now, entry_id="REV-LR-1", source="bank_or_wallet_ledger_entry")
            out_lr = sm_r.record_ledger_refund_confirmation(f"{eid_rev}:rec_lr", t_now, lr_first)
            n_trans += 1
            stats.check(out_lr.state == ex.ExecutionState.STORNO_SUBMITTING, suite, "rev_lr_stays_submitting", f"got {out_lr.state}")
            raised = None
            try:
                sm_r.confirm_storno(f"{eid_rev}:bd_only", t_now, balance_delta=bd_split)
            except Exception as exc:
                raised = exc
            stats.check(isinstance(raised, ex.BalanceDeltaInsufficientError), suite, "rev_lr_plus_bd_rejected", f"got {raised!r}")
            out_r_done = sm_r.confirm_storno(
                f"{eid_rev}:done",
                t_now,
                cancellation_proof=_valid_cancel_proof(ex, sm_r, t_now, ref="REV-CR-2", ev_type="provider_storno_receipt"),
            )
            n_trans += 1
            stats.check(out_r_done.state == ex.ExecutionState.STORNO_CONFIRMED, suite, "rev_dual_confirmed", f"got {out_r_done.state}")
            journal.verify_execution_integrity(eid_rev)
            stats.check(True, suite, "rev_dual_integrity", "ok")

            # 3E. Tampered runtime_json in STORNO_CONFIRMED is caught by verify_execution_integrity
            tamper_mutations = [
                ("missing_lr", lambda rt: rt.update(ledger_refund_confirmation=None)),
                ("missing_cp", lambda rt: rt.update(cancellation_proof=None)),
                ("recycled_ref", lambda rt: rt["ledger_refund_confirmation"].update(ledger_entry_id=rt["cancellation_proof"]["cancellation_ref"])),
                ("wrong_cents", lambda rt: rt["ledger_refund_confirmation"].update(refunded_cents=int(rt["leg1_accepted_cents"]) - 1)),
                ("wrong_currency", lambda rt: rt["ledger_refund_confirmation"].update(currency="USD")),
                ("bad_source", lambda rt: rt["ledger_refund_confirmation"].update(source="balance_delta")),
                ("bad_ev_type", lambda rt: rt["cancellation_proof"].update(evidence_type="balance_delta")),
            ]
            orig_rt_json = journal.connection.execute(
                "SELECT runtime_json FROM executions WHERE execution_id = ?", (eid_rev,)
            ).fetchone()[0]
            try:
                for tlabel, mut_fn in tamper_mutations:
                    n_seqs += 1
                    rt_copy = json.loads(orig_rt_json)
                    mut_fn(rt_copy)
                    journal.connection.execute(
                        "UPDATE executions SET runtime_json = ? WHERE execution_id = ?",
                        (json.dumps(rt_copy), eid_rev),
                    )
                    raised = None
                    try:
                        journal.verify_execution_integrity(eid_rev)
                    except Exception as exc:
                        raised = exc
                    stats.check(
                        isinstance(raised, ex.JournalIntegrityError),
                        suite,
                        f"tamper_integrity:{tlabel}",
                        f"expected JournalIntegrityError, got {raised!r}",
                    )
            finally:
                journal.connection.execute(
                    "UPDATE executions SET runtime_json = ? WHERE execution_id = ?",
                    (orig_rt_json, eid_rev),
                )

    stats.record_suite(suite, n_seqs, n_trans, stats.assertions - a0, div_before)


# --------------------------------------------------------------------------- #
# Suite 4: Strict No-Retry & Anti-Double-Submit on *_UNCERTAIN States         #
# --------------------------------------------------------------------------- #

def suite_4_uncertain_no_retry_attacks(ex: Any, stats: VerifierStats) -> None:
    suite = "suite_4_uncertain_no_retry_attacks"
    div_before = len(stats.divergences)
    a0 = stats.assertions
    n_seqs = 0
    n_trans = 0

    with _tmp_dir() as tmp:
        with ex.ExecutionJournal(Path(tmp) / "uncertain.db") as journal:
            for unc_state, entry_mode in (
                ("LEG1_UNCERTAIN", "direct"),
                ("LEG1_UNCERTAIN", "crash_recover"),
                ("LEG2_UNCERTAIN", "direct"),
                ("LEG2_UNCERTAIN", "crash_recover"),
                ("STORNO_UNCERTAIN", "direct"),
                ("STORNO_UNCERTAIN", "crash_recover"),
            ):
                n_seqs += 1
                eid = f"unc-{unc_state}-{entry_mode}"
                if entry_mode == "direct":
                    sm, cmd_ids = _reach_state(ex, journal, eid, unc_state, now_ts=T0)
                else:
                    sub_state = {"LEG1_UNCERTAIN": "LEG1_SUBMITTING", "LEG2_UNCERTAIN": "LEG2_SUBMITTING", "STORNO_UNCERTAIN": "STORNO_SUBMITTING"}[unc_state]
                    sm, cmd_ids = _reach_state(ex, journal, eid, sub_state, now_ts=T0)
                    sm, rec = ex.ExecutionStateMachine.recover(journal, eid, now_ts=T0 + 8.0)
                    n_trans += 1
                    stats.check(rec.recovered_from_inflight and sm.state.value == unc_state, suite, f"{eid}:recovered", f"got {sm.state}")

                ts = T0 + 12.0
                snap = _db_fingerprint(journal)

                # 1. Explicit retries and fresh-cmd submit calls MUST raise UncertainOutcomeRetryForbiddenError
                forbidden_calls = [
                    ("retry_leg1", lambda: sm.retry_leg1()),
                    ("retry_leg2", lambda: sm.retry_leg2()),
                    ("retry_storno", lambda: sm.retry_storno()),
                    ("fresh_begin_leg1", lambda: sm.begin_leg1_submit(f"{eid}:new_b1", ts)),
                    ("fresh_begin_leg2", lambda: sm.evaluate_and_begin_leg2_submit(f"{eid}:new_b2", ts)),
                    ("fresh_begin_storno", lambda: sm.begin_storno(f"{eid}:new_st", ts)),
                ]
                for fname, ffn in forbidden_calls:
                    raised = None
                    try:
                        ffn()
                    except Exception as exc:
                        raised = exc
                    n_trans += 1
                    stats.check(
                        isinstance(raised, ex.UncertainOutcomeRetryForbiddenError),
                        suite,
                        f"{eid}:{fname}",
                        f"expected UncertainOutcomeRetryForbiddenError, got {raised!r}",
                    )
                    stats.check(
                        sm.state.value == unc_state and _db_fingerprint(journal) == snap,
                        suite,
                        f"{eid}:{fname}:no_db_diff",
                        "uncertain retry attempt mutated DB",
                    )

                # 2. Replaying ORIGINAL pre-submit command_id MUST return replayed=True, external_submit_allowed=False,
                #    leaving execution in *_UNCERTAIN with ZERO DB mutation!
                orig_b1 = sm.begin_leg1_submit(cmd_ids["begin_leg1"], T0 + 1.0)
                n_trans += 1
                stats.check(
                    orig_b1.replayed is True and orig_b1.external_submit_allowed is False
                    and sm.state.value == unc_state and _db_fingerprint(journal) == snap,
                    suite,
                    f"{eid}:replay_orig_leg1_safe",
                    f"out={orig_b1} state={sm.state}",
                )
                # Mutated replay of original command_id MUST raise IdempotencyConflictError!
                raised = None
                try:
                    sm.begin_leg1_submit(cmd_ids["begin_leg1"], T0 + 99.0)
                except Exception as exc:
                    raised = exc
                stats.check(
                    isinstance(raised, ex.IdempotencyConflictError) and _db_fingerprint(journal) == snap,
                    suite,
                    f"{eid}:replay_orig_leg1_conflict",
                    f"got {raised!r}",
                )

                if "begin_leg2" in cmd_ids:
                    q2_orig = _fresh_leg2_quote(ex, sm, T0 + 3.0)
                    orig_b2 = sm.evaluate_and_begin_leg2_submit(cmd_ids["begin_leg2"], T0 + 4.0, leg2_quote=q2_orig)
                    n_trans += 1
                    stats.check(
                        orig_b2.replayed is True and orig_b2.external_submit_allowed is False
                        and sm.state.value == unc_state and _db_fingerprint(journal) == snap,
                        suite,
                        f"{eid}:replay_orig_leg2_safe",
                        f"out={orig_b2} state={sm.state}",
                    )

                if "begin_storno" in cmd_ids:
                    orig_st = sm.begin_storno(cmd_ids["begin_storno"], T0 + 6.0)
                    n_trans += 1
                    stats.check(
                        orig_st.replayed is True and orig_st.external_submit_allowed is False
                        and sm.state.value == unc_state and _db_fingerprint(journal) == snap,
                        suite,
                        f"{eid}:replay_orig_storno_safe",
                        f"out={orig_st} state={sm.state}",
                    )

                # 3. Reconciling LEG1_UNCERTAIN / LEG2_UNCERTAIN without valid ProviderOutcomeProof MUST fail!
                bd_fake = ex.BalanceDeltaObservation(sm.runtime["leg1_bookmaker"], 1000, ts)
                if unc_state == "LEG1_UNCERTAIN":
                    p1 = int(sm.runtime["planned_leg1_cents"])
                    bad_recs = [
                        ("no_proof", dict(outcome="confirmed", proof=None, accepted_cents=p1, accepted_odds="2.10", accepted_at=ts), ex.ExecutionError),
                        ("bd_proof", dict(outcome="confirmed", proof=bd_fake, accepted_cents=p1, accepted_odds="2.10", accepted_at=ts), ex.BalanceDeltaInsufficientError),
                        ("wrong_book", dict(outcome="confirmed", proof=ex.ProviderOutcomeProof(sm.runtime["leg2_bookmaker"], "PX", ts, ticket_id="TX"), accepted_cents=p1, accepted_odds="2.10", accepted_at=ts), ex.ExecutionError),
                        ("missing_tid", dict(outcome="confirmed", proof=ex.ProviderOutcomeProof(sm.runtime["leg1_bookmaker"], "PX2", ts, ticket_id=None), accepted_cents=p1, accepted_odds="2.10", accepted_at=ts), ex.ExecutionError),
                        ("rej_bd_proof", dict(outcome="rejected", proof=bd_fake), ex.BalanceDeltaInsufficientError),
                    ]
                    for rlbl, rkw, rexc in bad_recs:
                        raised = None
                        try:
                            sm.reconcile_leg1(f"{eid}:badrec:{rlbl}", ts, **rkw)
                        except Exception as exc:
                            raised = exc
                        stats.check(
                            isinstance(raised, rexc) and _db_fingerprint(journal) == snap,
                            suite,
                            f"{eid}:reconcile1:{rlbl}",
                            f"expected {rexc.__name__}, got {raised!r}",
                        )
                elif unc_state == "LEG2_UNCERTAIN":
                    s2 = int(sm.runtime["leg2_recalc_cents"])
                    bad_recs2 = [
                        ("no_proof", dict(outcome="confirmed", proof=None, accepted_cents=s2, accepted_odds="2.10", accepted_at=ts), ex.ExecutionError),
                        ("bd_proof", dict(outcome="confirmed", proof=bd_fake, accepted_cents=s2, accepted_odds="2.10", accepted_at=ts), ex.BalanceDeltaInsufficientError),
                        ("wrong_book", dict(outcome="confirmed", proof=ex.ProviderOutcomeProof(sm.runtime["leg1_bookmaker"], "PX", ts, ticket_id="TX"), accepted_cents=s2, accepted_odds="2.10", accepted_at=ts), ex.ExecutionError),
                        ("missing_tid", dict(outcome="confirmed", proof=ex.ProviderOutcomeProof(sm.runtime["leg2_bookmaker"], "PX2", ts, ticket_id=None), accepted_cents=s2, accepted_odds="2.10", accepted_at=ts), ex.ExecutionError),
                    ]
                    for rlbl, rkw, rexc in bad_recs2:
                        raised = None
                        try:
                            sm.reconcile_leg2(f"{eid}:badrec2:{rlbl}", ts, **rkw)
                        except Exception as exc:
                            raised = exc
                        stats.check(
                            isinstance(raised, rexc) and _db_fingerprint(journal) == snap,
                            suite,
                            f"{eid}:reconcile2:{rlbl}",
                            f"expected {rexc.__name__}, got {raised!r}",
                        )

                # 4. DB-level UNIQUE(execution_id, phase) constraint prevents duplicate intent insertion!
                phase = {"LEG1_UNCERTAIN": "LEG1", "LEG2_UNCERTAIN": "LEG2", "STORNO_UNCERTAIN": "STORNO"}[unc_state]
                first_seq = journal.list_entries(eid)[0].seq
                dup_intent_blocked = False
                try:
                    journal.connection.execute(
                        "INSERT INTO intents(intent_id, execution_id, phase, command_id, payload_sha256, "
                        "bookmaker, stake_cents, price, status, created_seq, resolved_seq) "
                        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, NULL)",
                        (f"{eid}:dup_intent", eid, phase, f"{eid}:dup_cmd", "a" * 64, "FortunaSK", 1000, "2.10", first_seq),
                    )
                except sqlite3.IntegrityError:
                    dup_intent_blocked = True
                stats.check(dup_intent_blocked, suite, f"{eid}:unique_intent_constraint", "duplicate intent was allowed!")

    stats.record_suite(suite, n_seqs, n_trans, stats.assertions - a0, div_before)


# --------------------------------------------------------------------------- #
# Suite 5: Crash / Restart Journal Idempotency, Prefix Replay & Fuzzing       #
# --------------------------------------------------------------------------- #

def suite_5_crash_journal_idempotency_fuzz(ex: Any, stats: VerifierStats) -> None:
    suite = "suite_5_crash_journal_idempotency_fuzz"
    div_before = len(stats.divergences)
    a0 = stats.assertions
    n_seqs = 0
    n_trans = 0

    def _hook(target_stage: str):
        def _cb(stage: str) -> None:
            if stage == target_stage:
                raise _InjectedCrash(stage)
        return _cb

    # 5A. Repeated recover_execution idempotency across ALL 16 states + append-only SQL triggers
    with _tmp_dir() as tmp:
        db_path = Path(tmp) / "recover_all16.db"
        with ex.ExecutionJournal(db_path) as journal:
            stats.check(journal.journal_mode.lower() == "wal", suite, "wal_mode", f"got {journal.journal_mode}")
            for st in LEAN_16_STATES:
                n_seqs += 1
                eid = f"rec16-{st}"
                sm, _ = _reach_state(ex, journal, eid, st, now_ts=T0)
                snap_pre = _db_fingerprint(journal)
                r1 = ex.recover_execution(journal, eid, now_ts=T0 + 20.0)
                snap_after1 = _db_fingerprint(journal)
                r2 = ex.recover_execution(journal, eid, now_ts=T0 + 21.0)
                r3 = ex.recover_execution(journal, eid, now_ts=T0 + 22.0)
                n_trans += 3

                if st in LEAN_SUBMITTING_TO_UNCERTAIN:
                    exp_unc = LEAN_SUBMITTING_TO_UNCERTAIN[st]
                    stats.check(
                        r1.recovered_from_inflight is True and r1.state.value == exp_unc,
                        suite, f"rec1:{st}", f"expected {exp_unc}, got {r1.state}",
                    )
                else:
                    stats.check(
                        r1.recovered_from_inflight is False and r1.state.value == st and snap_after1 == snap_pre,
                        suite, f"rec1_noop:{st}", f"non-submitting state mutated on recover: {r1.state}",
                    )
                # 2nd and 3rd recoveries MUST be strict no-ops with identical DB fingerprint!
                stats.check(
                    r2.recovered_from_inflight is False and r3.recovered_from_inflight is False
                    and r2.state == r1.state and r3.state == r1.state
                    and _db_fingerprint(journal) == snap_after1,
                    suite, f"rec_idemp:{st}", f"repeated recover mutated state/DB for {st}",
                )
                if st in LEAN_TERMINAL_STATES:
                    stats.check(r1.state.value == st, suite, f"rec_term_preserved:{st}", f"exited terminal {st}")

            # SQLite append-only triggers reject UPDATE/DELETE on journal_entries and DELETE on intents/executions
            trig_tests = [
                ("journal_no_update", "UPDATE journal_entries SET event_type = 'TAMPERED' WHERE seq = 1"),
                ("journal_no_delete", "DELETE FROM journal_entries WHERE seq = 1"),
                ("intents_no_delete", "DELETE FROM intents"),
                ("executions_no_delete", "DELETE FROM executions"),
            ]
            for tname, sql in trig_tests:
                n_seqs += 1
                blocked = False
                try:
                    journal.connection.execute(sql)
                except sqlite3.IntegrityError:
                    blocked = True
                stats.check(blocked, suite, f"trigger:{tname}", f"SQL trigger failed to block: {sql}")

    # 5B. Deterministic before_commit & after_commit crashes on EVERY key transition + disk reopen + replay
    crash_points = (
        "plan",
        "begin_leg1",
        "confirm_leg1",
        "enter_leg2_recalc",
        "begin_leg2",
        "confirm_leg2",
        "reject_leg1_auto_abort",
        "reject_leg2",
        "begin_storno",
        "record_cp",
        "confirm_storno",
        "recover_leg1",
    )
    for point in crash_points:
        for stage in ("before_commit", "after_commit"):
            n_seqs += 1
            with _tmp_dir() as tmp:
                db_path = Path(tmp) / f"crash_{point}_{stage}.db"
                eid = f"cr-{point}-{stage}"

                def _run_step_with_crash(j: Any) -> None:
                    nonlocal n_trans
                    h = _hook(stage)
                    legs = _make_arb_legs(ex, book1="Synottip", book2="FortunaSK", now_ts=T0)
                    pol = _make_policy(ex)
                    sm = ex.ExecutionStateMachine.plan(
                        j, f"{eid}:plan", eid, legs=legs, policy=pol, now_ts=T0, anchor_euros=10,
                        crash_hook=h if point == "plan" else None,
                    )
                    if point == "plan":
                        return
                    sm.begin_leg1_submit(f"{eid}:b1", T0 + 1.0, crash_hook=h if point == "begin_leg1" else None)
                    if point == "begin_leg1":
                        return
                    if point == "recover_leg1":
                        ex.recover_execution(j, eid, now_ts=T0 + 2.0, crash_hook=h)
                        return
                    if point == "reject_leg1_auto_abort":
                        sm.reject_leg1(f"{eid}:r1aa", T0 + 2.0, reason="rej", auto_abort=True, crash_hook=h)
                        return
                    p1 = int(sm.runtime["planned_leg1_cents"])
                    sm.confirm_leg1(
                        f"{eid}:c1", T0 + 2.0, ticket_id=f"T1-{eid}", accepted_cents=p1,
                        accepted_odds="2.10", accepted_at=T0 + 2.0,
                        crash_hook=h if point == "confirm_leg1" else None,
                    )
                    if point == "confirm_leg1":
                        return
                    q2 = _fresh_leg2_quote(ex, sm, T0 + 3.0)
                    sm.enter_leg2_recalc(f"{eid}:recalc", T0 + 3.0, leg2_quote=q2, crash_hook=h if point == "enter_leg2_recalc" else None)
                    if point == "enter_leg2_recalc":
                        return
                    sm.evaluate_and_begin_leg2_submit(f"{eid}:b2", T0 + 4.0, leg2_quote=q2, crash_hook=h if point == "begin_leg2" else None)
                    if point == "begin_leg2":
                        return
                    if point == "confirm_leg2":
                        s2 = int(sm.runtime["leg2_recalc_cents"])
                        sm.confirm_leg2(
                            f"{eid}:c2", T0 + 5.0, ticket_id=f"T2-{eid}", accepted_cents=s2,
                            accepted_odds="2.10", accepted_at=T0 + 5.0, crash_hook=h,
                        )
                        return
                    sm.reject_leg2(f"{eid}:r2", T0 + 5.0, reason="rej2", crash_hook=h if point == "reject_leg2" else None)
                    if point == "reject_leg2":
                        return
                    sm.begin_storno(f"{eid}:bs", T0 + 6.0, crash_hook=h if point == "begin_storno" else None)
                    if point == "begin_storno":
                        return
                    cp = _valid_cancel_proof(ex, sm, T0 + 7.0, ref=f"CR-{eid}")
                    lr = _valid_ledger_refund(ex, sm, T0 + 7.0, entry_id=f"LR-{eid}")
                    if point == "record_cp":
                        sm.record_cancellation_proof(f"{eid}:rcp", T0 + 7.0, cp, crash_hook=h)
                        return
                    sm.confirm_storno(f"{eid}:cs", T0 + 7.0, cancellation_proof=cp, ledger_refund=lr, crash_hook=h)

                crashed = False
                j1 = ex.ExecutionJournal(db_path)
                try:
                    _run_step_with_crash(j1)
                except _InjectedCrash:
                    crashed = True
                finally:
                    j1.close()
                stats.check(crashed, suite, f"crash_fired:{point}:{stage}", "crash hook did not fire")

                # Reopen SQLite WAL journal from disk after simulated hard crash
                with ex.ExecutionJournal(db_path) as j2:
                    if point == "plan" and stage == "before_commit":
                        not_found = False
                        try:
                            j2.get_execution(eid)
                        except ex.ExecutionNotFoundError:
                            not_found = True
                        stats.check(not_found, suite, "plan_before_commit_rolled_back", "uncommitted plan persisted!")
                        # Retry plan cleanly
                        legs = _make_arb_legs(ex, book1="Synottip", book2="FortunaSK", now_ts=T0)
                        sm2 = ex.ExecutionStateMachine.plan(j2, f"{eid}:plan", eid, legs=legs, policy=_make_policy(ex), now_ts=T0, anchor_euros=10)
                        stats.check(sm2.state == ex.ExecutionState.PLANNED, suite, "plan_retry_ok", f"got {sm2.state}")
                        j2.verify_execution_integrity(eid)
                        n_trans += 2
                        continue

                    sm2, rec = ex.ExecutionStateMachine.recover(j2, eid, now_ts=T0 + 20.0)
                    j2.verify_execution_integrity(eid)
                    snap_rec = _db_fingerprint(j2)
                    n_trans += 1

                    # Re-running recovery is ALWAYS a no-op
                    _, rec2 = ex.ExecutionStateMachine.recover(j2, eid, now_ts=T0 + 21.0)
                    stats.check(
                        rec2.recovered_from_inflight is False and _db_fingerprint(j2) == snap_rec,
                        suite, f"re_recover_noop:{point}:{stage}", "second recover mutated DB",
                    )

                    # Replay crashed command:
                    #   - before_commit -> cleanly commits (or completes auto_abort)
                    #   - after_commit  -> replayed=True, external_submit_allowed=False, ZERO DB mutation!
                    if point == "plan" and stage == "after_commit":
                        legs = _make_arb_legs(ex, book1="Synottip", book2="FortunaSK", now_ts=T0)
                        sm_rep = ex.ExecutionStateMachine.plan(j2, f"{eid}:plan", eid, legs=legs, policy=_make_policy(ex), now_ts=T0, anchor_euros=10)
                        stats.check(sm_rep.state == ex.ExecutionState.PLANNED and _db_fingerprint(j2) == snap_rec, suite, "plan_after_replay", "DB mutated")
                    elif point == "begin_leg1":
                        out = sm2.begin_leg1_submit(f"{eid}:b1", T0 + 1.0)
                        if stage == "before_commit":
                            stats.check(out.state == ex.ExecutionState.LEG1_SUBMITTING and not out.replayed and out.external_submit_allowed, suite, "b1_before_retry", f"got {out}")
                        else:
                            stats.check(rec.recovered_from_inflight and sm2.state == ex.ExecutionState.LEG1_UNCERTAIN and out.replayed and not out.external_submit_allowed and _db_fingerprint(j2) == snap_rec, suite, "b1_after_replay_no_double", f"got {out} st={sm2.state}")
                    elif point == "begin_leg2":
                        q2 = _fresh_leg2_quote(ex, sm2, T0 + 3.0)
                        out = sm2.evaluate_and_begin_leg2_submit(f"{eid}:b2", T0 + 4.0, leg2_quote=q2)
                        if stage == "before_commit":
                            stats.check(out.state == ex.ExecutionState.LEG2_SUBMITTING and not out.replayed and out.external_submit_allowed, suite, "b2_before_retry", f"got {out}")
                        else:
                            stats.check(rec.recovered_from_inflight and sm2.state == ex.ExecutionState.LEG2_UNCERTAIN and out.replayed and not out.external_submit_allowed and _db_fingerprint(j2) == snap_rec, suite, "b2_after_replay_no_double", f"got {out} st={sm2.state}")
                    elif point == "begin_storno":
                        out = sm2.begin_storno(f"{eid}:bs", T0 + 6.0)
                        if stage == "before_commit":
                            stats.check(out.state == ex.ExecutionState.STORNO_SUBMITTING and not out.replayed and out.external_submit_allowed, suite, "bs_before_retry", f"got {out}")
                        else:
                            stats.check(rec.recovered_from_inflight and sm2.state == ex.ExecutionState.STORNO_UNCERTAIN and out.replayed and not out.external_submit_allowed and _db_fingerprint(j2) == snap_rec, suite, "bs_after_replay_no_double", f"got {out} st={sm2.state}")
                    elif point == "reject_leg1_auto_abort":
                        out = sm2.reject_leg1(f"{eid}:r1aa", T0 + 2.0, reason="rej", auto_abort=True)
                        stats.check(out.state == ex.ExecutionState.ABORTED and sm2.state == ex.ExecutionState.ABORTED, suite, f"r1aa_replay:{stage}", f"got {out}")
                        if stage == "after_commit":
                            stats.check(out.replayed is True and _db_fingerprint(j2) == snap_rec, suite, "r1aa_after_noop", "DB mutated")
                    elif point == "confirm_leg1":
                        p1 = int(sm2.runtime["planned_leg1_cents"])
                        if stage == "before_commit":
                            # Crashed before confirm_leg1 committed while in LEG1_SUBMITTING -> recover moved it to LEG1_UNCERTAIN!
                            stats.check(sm2.state == ex.ExecutionState.LEG1_UNCERTAIN, suite, "c1_before_to_uncertain", f"got {sm2.state}")
                        else:
                            out = sm2.confirm_leg1(f"{eid}:c1", T0 + 2.0, ticket_id=f"T1-{eid}", accepted_cents=p1, accepted_odds="2.10", accepted_at=T0 + 2.0)
                            stats.check(out.replayed and sm2.state == ex.ExecutionState.LEG1_CONFIRMED and _db_fingerprint(j2) == snap_rec, suite, "c1_after_replay", f"got {out}")
                    elif point == "confirm_leg2":
                        s2 = int(sm2.runtime["leg2_recalc_cents"])
                        if stage == "before_commit":
                            stats.check(sm2.state == ex.ExecutionState.LEG2_UNCERTAIN, suite, "c2_before_to_uncertain", f"got {sm2.state}")
                        else:
                            out = sm2.confirm_leg2(f"{eid}:c2", T0 + 5.0, ticket_id=f"T2-{eid}", accepted_cents=s2, accepted_odds="2.10", accepted_at=T0 + 5.0)
                            stats.check(out.replayed and sm2.state == ex.ExecutionState.HEDGED and _db_fingerprint(j2) == snap_rec, suite, "c2_after_replay", f"got {out}")
                    elif point == "confirm_storno":
                        cp = _valid_cancel_proof(ex, sm2, T0 + 7.0, ref=f"CR-{eid}")
                        lr = _valid_ledger_refund(ex, sm2, T0 + 7.0, entry_id=f"LR-{eid}")
                        if stage == "before_commit":
                            stats.check(sm2.state == ex.ExecutionState.STORNO_UNCERTAIN, suite, "cs_before_to_uncertain", f"got {sm2.state}")
                        else:
                            out = sm2.confirm_storno(f"{eid}:cs", T0 + 7.0, cancellation_proof=cp, ledger_refund=lr)
                            stats.check(out.replayed and sm2.state == ex.ExecutionState.STORNO_CONFIRMED and _db_fingerprint(j2) == snap_rec, suite, "cs_after_replay", f"got {out}")
                    elif point == "recover_leg1":
                        stats.check(sm2.state == ex.ExecutionState.LEG1_UNCERTAIN, suite, f"rec_leg1_crash:{stage}", f"got {sm2.state}")
                    j2.verify_execution_integrity(eid)
                    stats.check(True, suite, f"post_crash_integrity:{point}:{stage}", "ok")
                    n_trans += 1

    # 5C. Randomized Crash + Duplicate/Prefix Command Replay Fuzzing (80 lifecycles)
    rng = random.Random(20261215)
    with _tmp_dir() as tmp:
        db_path = Path(tmp) / "fuzz_crash.db"
        for seed in range(80):
            n_seqs += 1
            eid = f"fuzz-{seed:03d}"
            t = T0 + seed * 100.0
            committed_replays: list[tuple[str, Any]] = []  # (label, zero-arg replay closure)
            submit_grants: dict[str, int] = {"LEG1": 0, "LEG2": 0, "STORNO": 0}
            cmd_i = 0

            def next_cid(tag: str) -> str:
                nonlocal cmd_i
                cmd_i += 1
                return f"{eid}:c{cmd_i:03d}:{tag}"

            b1, b2 = rng.choice([
                ("Synottip", "FortunaSK"),
                ("Stake", "NikeSK"),
                ("FortunaSK", "Tipos"),
                ("TipsportSK", "Synottip"),
                ("MonacoBetSK", "TipsportSK"),
            ])
            legs = _make_arb_legs(ex, book1=b1, book2=b2, now_ts=t)
            pol = _make_policy(ex)
            plan_cid = next_cid("plan")

            j = ex.ExecutionJournal(db_path)
            try:
                sm = ex.ExecutionStateMachine.plan(j, plan_cid, eid, legs=legs, policy=pol, now_ts=t, anchor_euros=10)
                committed_replays.append(("plan", lambda jj, c=plan_cid, ls=legs, p=pol, tt=t: ex.ExecutionStateMachine.plan(jj, c, eid, legs=ls, policy=p, now_ts=tt, anchor_euros=10)))
                n_trans += 1

                for step_i in range(30):
                    t += 0.5
                    # With 30% probability, replay 1-3 random previously committed commands in arbitrary order!
                    if committed_replays and rng.random() < 0.30:
                        snap = _db_fingerprint(j)
                        for _ in range(rng.randint(1, 3)):
                            rlbl, rfn = rng.choice(committed_replays)
                            res_rep = rfn(j)
                            n_trans += 1
                            if isinstance(res_rep, ex.TransitionOutcome):
                                stats.check(
                                    res_rep.replayed is True and res_rep.external_submit_allowed is False,
                                    suite, f"fuzz:{seed}:rep:{rlbl}", f"got {res_rep}",
                                )
                        stats.check(_db_fingerprint(j) == snap, suite, f"fuzz:{seed}:rep_noop:{step_i}", "replay mutated DB")
                        sm.refresh()

                    # With 20% probability, simulate crash + WAL reopen + repeated recover_execution!
                    if rng.random() < 0.20:
                        j.close()
                        j = ex.ExecutionJournal(db_path)
                        sm, r1 = ex.ExecutionStateMachine.recover(j, eid, now_ts=t)
                        snap_r = _db_fingerprint(j)
                        sm, r2 = ex.ExecutionStateMachine.recover(j, eid, now_ts=t + 0.1)
                        n_trans += 2
                        stats.check(
                            r2.recovered_from_inflight is False and _db_fingerprint(j) == snap_r,
                            suite, f"fuzz:{seed}:rec_idemp:{step_i}", "second recover mutated DB",
                        )

                    st = sm.state.value
                    if st in LEAN_TERMINAL_STATES:
                        # Hammer terminal state with recoveries + all committed replays + fresh abort/escalate
                        snap_t = _db_fingerprint(j)
                        for rlbl, rfn in committed_replays:
                            rfn(j)
                        ex.recover_execution(j, eid, now_ts=t + 1.0)
                        for bad_fn in (
                            lambda: sm.abort(next_cid("post_term_abort"), t + 2.0),
                            lambda: sm.escalate_to_manual(next_cid("post_term_esc"), t + 2.0),
                            lambda: sm.begin_leg1_submit(next_cid("post_term_b1"), t + 2.0),
                        ):
                            try:
                                bad_fn()
                                stats.diverge(suite, f"fuzz:{seed}:post_term_exit", f"exited terminal {st}!")
                            except ex.ExecutionError:
                                pass
                        stats.check(
                            sm.refresh().state.value == st and _db_fingerprint(j) == snap_t,
                            suite, f"fuzz:{seed}:terminal_absorbing", f"terminal {st} mutated",
                        )
                        break

                    # Advance via a valid random transition for the current state
                    inject_before = rng.random() < 0.15
                    hk = _hook("before_commit") if inject_before else None
                    snap_pre = _db_fingerprint(j)
                    try:
                        if st == "PLANNED":
                            if rng.random() < 0.12:
                                cid = next_cid("abort")
                                tt = t
                                out = sm.abort(cid, tt, reason="fuzz_abort", crash_hook=hk)
                                committed_replays.append(("abort", lambda jj, c=cid, tt=tt: ex.ExecutionStateMachine(jj, eid).abort(c, tt, reason="fuzz_abort")))
                            else:
                                cid = next_cid("b1")
                                tt = t
                                out = sm.begin_leg1_submit(cid, tt, crash_hook=hk)
                                if out.external_submit_allowed:
                                    submit_grants["LEG1"] += 1
                                committed_replays.append(("b1", lambda jj, c=cid, tt=tt: ex.ExecutionStateMachine(jj, eid).begin_leg1_submit(c, tt)))
                        elif st == "LEG1_SUBMITTING":
                            p1 = int(sm.runtime["planned_leg1_cents"])
                            br = rng.choice(["confirm", "cap", "reject", "uncertain"])
                            cid = next_cid(f"l1_{br}")
                            tt = t
                            if br == "confirm":
                                sm.confirm_leg1(cid, tt, ticket_id=f"T1-{eid}", accepted_cents=p1, accepted_odds="2.10", accepted_at=tt, crash_hook=hk)
                                committed_replays.append((br, lambda jj, c=cid, tt=tt, p1=p1: ex.ExecutionStateMachine(jj, eid).confirm_leg1(c, tt, ticket_id=f"T1-{eid}", accepted_cents=p1, accepted_odds="2.10", accepted_at=tt)))
                            elif br == "cap":
                                ac = max(100, p1 - 300)
                                sm.cap_leg1(cid, tt, ticket_id=f"T1-{eid}", accepted_cents=ac, accepted_odds="2.10", accepted_at=tt, crash_hook=hk)
                                committed_replays.append((br, lambda jj, c=cid, tt=tt, ac=ac: ex.ExecutionStateMachine(jj, eid).cap_leg1(c, tt, ticket_id=f"T1-{eid}", accepted_cents=ac, accepted_odds="2.10", accepted_at=tt)))
                            elif br == "reject":
                                sm.reject_leg1(cid, tt, reason="rej", auto_abort=False, crash_hook=hk)
                                committed_replays.append((br, lambda jj, c=cid, tt=tt: ex.ExecutionStateMachine(jj, eid).reject_leg1(c, tt, reason="rej", auto_abort=False)))
                            else:
                                sm.mark_leg1_uncertain(cid, tt, reason="u1", crash_hook=hk)
                                committed_replays.append((br, lambda jj, c=cid, tt=tt: ex.ExecutionStateMachine(jj, eid).mark_leg1_uncertain(c, tt, reason="u1")))
                        elif st == "LEG1_REJECTED":
                            cid = next_cid("abort_r1")
                            tt = t
                            sm.abort(cid, tt, reason="r1", crash_hook=hk)
                            committed_replays.append(("abort_r1", lambda jj, c=cid, tt=tt: ex.ExecutionStateMachine(jj, eid).abort(c, tt, reason="r1")))
                        elif st == "LEG1_UNCERTAIN":
                            p1 = int(sm.runtime["planned_leg1_cents"])
                            br = rng.choice(["confirmed", "capped", "rejected", "manual"])
                            cid = next_cid(f"rec1_{br}")
                            tt = t
                            if br == "manual":
                                sm.reconcile_leg1(cid, tt, outcome="manual", reason="esc1", crash_hook=hk)
                                committed_replays.append((br, lambda jj, c=cid, tt=tt: ex.ExecutionStateMachine(jj, eid).reconcile_leg1(c, tt, outcome="manual", reason="esc1")))
                            elif br == "rejected":
                                prf = ex.ProviderOutcomeProof(sm.runtime["leg1_bookmaker"], f"PR1-{seed}", tt, ticket_id=None, evidence_type="provider_rejection_receipt")
                                sm.reconcile_leg1(cid, tt, outcome="rejected", proof=prf, reason="rej", crash_hook=hk)
                                committed_replays.append((br, lambda jj, c=cid, tt=tt, prf=prf: ex.ExecutionStateMachine(jj, eid).reconcile_leg1(c, tt, outcome="rejected", proof=prf, reason="rej")))
                            elif br == "confirmed":
                                prf = ex.ProviderOutcomeProof(sm.runtime["leg1_bookmaker"], f"PA1-{seed}", tt, ticket_id=f"T1-{eid}")
                                sm.reconcile_leg1(cid, tt, outcome="confirmed", proof=prf, accepted_cents=p1, accepted_odds="2.10", accepted_at=tt, crash_hook=hk)
                                committed_replays.append((br, lambda jj, c=cid, tt=tt, prf=prf, p1=p1: ex.ExecutionStateMachine(jj, eid).reconcile_leg1(c, tt, outcome="confirmed", proof=prf, accepted_cents=p1, accepted_odds="2.10", accepted_at=tt)))
                            else:
                                ac = max(100, p1 - 200)
                                prf = ex.ProviderOutcomeProof(sm.runtime["leg1_bookmaker"], f"PC1-{seed}", tt, ticket_id=f"T1-{eid}")
                                sm.reconcile_leg1(cid, tt, outcome="capped", proof=prf, accepted_cents=ac, accepted_odds="2.10", accepted_at=tt, crash_hook=hk)
                                committed_replays.append((br, lambda jj, c=cid, tt=tt, prf=prf, ac=ac: ex.ExecutionStateMachine(jj, eid).reconcile_leg1(c, tt, outcome="capped", proof=prf, accepted_cents=ac, accepted_odds="2.10", accepted_at=tt)))
                        elif st in ("LEG1_CONFIRMED", "LEG1_CAPPED"):
                            br = rng.choice(["recalc", "recalc", "fail_prep"])
                            cid = next_cid(f"l1c_{br}")
                            tt = t
                            if br == "fail_prep":
                                sm.fail_leg2_prepare(cid, tt, reason="prep", crash_hook=hk)
                                committed_replays.append((br, lambda jj, c=cid, tt=tt: ex.ExecutionStateMachine(jj, eid).fail_leg2_prepare(c, tt, reason="prep")))
                            else:
                                q2 = _fresh_leg2_quote(ex, sm, tt)
                                sm.enter_leg2_recalc(cid, tt, leg2_quote=q2, crash_hook=hk)
                                committed_replays.append((br, lambda jj, c=cid, tt=tt, q2=q2: ex.ExecutionStateMachine(jj, eid).enter_leg2_recalc(c, tt, leg2_quote=q2)))
                        elif st == "LEG2_RECALC":
                            cid = next_cid("b2")
                            tt = t
                            q2 = _fresh_leg2_quote(ex, sm, tt, price="2.10" if rng.random() < 0.8 else "1.05")
                            out = sm.evaluate_and_begin_leg2_submit(cid, tt, leg2_quote=q2, crash_hook=hk)
                            if out.external_submit_allowed:
                                submit_grants["LEG2"] += 1
                            committed_replays.append(("b2", lambda jj, c=cid, tt=tt, q2=q2: ex.ExecutionStateMachine(jj, eid).evaluate_and_begin_leg2_submit(c, tt, leg2_quote=q2)))
                        elif st == "LEG2_SUBMITTING":
                            s2 = int(sm.runtime["leg2_recalc_cents"])
                            br = rng.choice(["hedged", "reject", "uncertain", "manual_cap"])
                            cid = next_cid(f"l2_{br}")
                            tt = t
                            if br == "hedged":
                                sm.confirm_leg2(cid, tt, ticket_id=f"T2-{eid}", accepted_cents=s2, accepted_odds="2.10", accepted_at=tt, crash_hook=hk)
                                committed_replays.append((br, lambda jj, c=cid, tt=tt, s2=s2: ex.ExecutionStateMachine(jj, eid).confirm_leg2(c, tt, ticket_id=f"T2-{eid}", accepted_cents=s2, accepted_odds="2.10", accepted_at=tt)))
                            elif br == "manual_cap":
                                ac2 = max(100, s2 - 100)
                                sm.confirm_leg2(cid, tt, ticket_id=f"T2-{eid}", accepted_cents=ac2, accepted_odds="2.10", accepted_at=tt, crash_hook=hk)
                                committed_replays.append((br, lambda jj, c=cid, tt=tt, ac2=ac2: ex.ExecutionStateMachine(jj, eid).confirm_leg2(c, tt, ticket_id=f"T2-{eid}", accepted_cents=ac2, accepted_odds="2.10", accepted_at=tt)))
                            elif br == "reject":
                                sm.reject_leg2(cid, tt, reason="rej2", crash_hook=hk)
                                committed_replays.append((br, lambda jj, c=cid, tt=tt: ex.ExecutionStateMachine(jj, eid).reject_leg2(c, tt, reason="rej2")))
                            else:
                                sm.mark_leg2_uncertain(cid, tt, reason="u2", crash_hook=hk)
                                committed_replays.append((br, lambda jj, c=cid, tt=tt: ex.ExecutionStateMachine(jj, eid).mark_leg2_uncertain(c, tt, reason="u2")))
                        elif st == "LEG2_UNCERTAIN":
                            s2 = int(sm.runtime["leg2_recalc_cents"])
                            br = rng.choice(["confirmed", "rejected", "manual"])
                            cid = next_cid(f"rec2_{br}")
                            tt = t
                            if br == "manual":
                                sm.reconcile_leg2(cid, tt, outcome="manual", reason="esc2", crash_hook=hk)
                                committed_replays.append((br, lambda jj, c=cid, tt=tt: ex.ExecutionStateMachine(jj, eid).reconcile_leg2(c, tt, outcome="manual", reason="esc2")))
                            elif br == "rejected":
                                prf = ex.ProviderOutcomeProof(sm.runtime["leg2_bookmaker"], f"PR2-{seed}", tt, ticket_id=None, evidence_type="provider_rejection_receipt")
                                sm.reconcile_leg2(cid, tt, outcome="rejected", proof=prf, reason="rej2", crash_hook=hk)
                                committed_replays.append((br, lambda jj, c=cid, tt=tt, prf=prf: ex.ExecutionStateMachine(jj, eid).reconcile_leg2(c, tt, outcome="rejected", proof=prf, reason="rej2")))
                            else:
                                prf = ex.ProviderOutcomeProof(sm.runtime["leg2_bookmaker"], f"PA2-{seed}", tt, ticket_id=f"T2-{eid}")
                                sm.reconcile_leg2(cid, tt, outcome="confirmed", proof=prf, accepted_cents=s2, accepted_odds="2.10", accepted_at=tt, crash_hook=hk)
                                committed_replays.append((br, lambda jj, c=cid, tt=tt, prf=prf, s2=s2: ex.ExecutionStateMachine(jj, eid).reconcile_leg2(c, tt, outcome="confirmed", proof=prf, accepted_cents=s2, accepted_odds="2.10", accepted_at=tt)))
                        elif st == "LEG2_REJECTED_STORNO_NEEDED":
                            cid = next_cid("bs")
                            tt = t
                            out = sm.begin_storno(cid, tt, crash_hook=hk)
                            if out.external_submit_allowed:
                                submit_grants["STORNO"] += 1
                            committed_replays.append(("bs", lambda jj, c=cid, tt=tt: ex.ExecutionStateMachine(jj, eid).begin_storno(c, tt)))
                        elif st == "STORNO_SUBMITTING":
                            br = rng.choice(["confirm", "record_cp", "uncertain", "manual"])
                            cid = next_cid(f"st_{br}")
                            tt = t
                            cp = _valid_cancel_proof(ex, sm, tt, ref=f"FCR-{seed}")
                            lr = _valid_ledger_refund(ex, sm, tt, entry_id=f"FLR-{seed}")
                            if br == "record_cp" and sm.runtime.get("cancellation_proof") is None:
                                sm.record_cancellation_proof(cid, tt, cp, crash_hook=hk)
                                committed_replays.append((br, lambda jj, c=cid, tt=tt, cp=cp: ex.ExecutionStateMachine(jj, eid).record_cancellation_proof(c, tt, cp)))
                            elif br == "confirm":
                                cp_arg = None if sm.runtime.get("cancellation_proof") is not None else cp
                                sm.confirm_storno(cid, tt, cancellation_proof=cp_arg, ledger_refund=lr, crash_hook=hk)
                                committed_replays.append((br, lambda jj, c=cid, tt=tt, cpa=cp_arg, lr=lr: ex.ExecutionStateMachine(jj, eid).confirm_storno(c, tt, cancellation_proof=cpa, ledger_refund=lr)))
                            elif br == "uncertain":
                                sm.mark_storno_uncertain(cid, tt, reason="us", crash_hook=hk)
                                committed_replays.append((br, lambda jj, c=cid, tt=tt: ex.ExecutionStateMachine(jj, eid).mark_storno_uncertain(c, tt, reason="us")))
                            else:
                                sm.escalate_to_manual(cid, tt, reason="esc_st", crash_hook=hk)
                                committed_replays.append((br, lambda jj, c=cid, tt=tt: ex.ExecutionStateMachine(jj, eid).escalate_to_manual(c, tt, reason="esc_st")))
                        elif st == "STORNO_UNCERTAIN":
                            br = rng.choice(["confirm", "manual"])
                            cid = next_cid(f"recs_{br}")
                            tt = t
                            if br == "manual":
                                sm.reconcile_storno(cid, tt, escalate_reason="esc_su", crash_hook=hk)
                                committed_replays.append((br, lambda jj, c=cid, tt=tt: ex.ExecutionStateMachine(jj, eid).reconcile_storno(c, tt, escalate_reason="esc_su")))
                            else:
                                cp = _valid_cancel_proof(ex, sm, tt, ref=f"FCR-{seed}")
                                lr = _valid_ledger_refund(ex, sm, tt, entry_id=f"FLR-{seed}")
                                cp_arg = None if sm.runtime.get("cancellation_proof") is not None else cp
                                sm.reconcile_storno(cid, tt, cancellation_proof=cp_arg, ledger_refund=lr, crash_hook=hk)
                                committed_replays.append((br, lambda jj, c=cid, tt=tt, cpa=cp_arg, lr=lr: ex.ExecutionStateMachine(jj, eid).reconcile_storno(c, tt, cancellation_proof=cpa, ledger_refund=lr)))
                        n_trans += 1
                    except _InjectedCrash:
                        # Before-commit crash MUST have rolled back cleanly!
                        stats.check(_db_fingerprint(j) == snap_pre, suite, f"fuzz:{seed}:rollback:{step_i}", "before_commit crash leaked writes")
                        sm.refresh()

                    j.verify_execution_integrity(eid)
                    intents = j.list_intents(eid)
                    phases = [i.phase for i in intents]
                    stats.check(len(phases) == len(set(phases)), suite, f"fuzz:{seed}:unique_phases:{step_i}", f"dup phases {phases}")
                    stats.check(
                        all(v <= 1 for v in submit_grants.values()),
                        suite, f"fuzz:{seed}:no_double_submit_grant:{step_i}", f"grants={submit_grants}",
                    )

                stats.check(sm.is_terminal, suite, f"fuzz:{seed}:terminated", f"stuck in {sm.state}")
            finally:
                j.close()

    stats.record_suite(suite, n_seqs, n_trans, stats.assertions - a0, div_before)


# --------------------------------------------------------------------------- #
# Suite 6: End-to-End OfflineReplayDriver + DeterministicMockAdapter Faults   #
# --------------------------------------------------------------------------- #

def suite_6_replay_driver_end_to_end(ex: Any, stats: VerifierStats) -> None:
    suite = "suite_6_replay_driver_end_to_end"
    div_before = len(stats.divergences)
    a0 = stats.assertions
    n_seqs = 0
    n_trans = 0

    # Fail-closed live execution guard
    for bad_env in ({"PHASE_B_LIVE_EXECUTION": "1"}, {"PHASE_B_LIVE_EXECUTION": "true"}, {"PHASE_B_LIVE_EXECUTION": "yes"}):
        n_seqs += 1
        raised = None
        try:
            ex.assert_offline_only(bad_env)
        except Exception as exc:
            raised = exc
        stats.check(isinstance(raised, ex.LiveExecutionForbiddenError), suite, f"offline_guard:{bad_env}", f"got {raised!r}")

    with _tmp_dir() as tmp:
        adapter = ex.DeterministicMockAdapter()
        pol = _make_policy(ex)
        scenarios: list[Any] = []

        def _sc(eid: str, b1: str = "Synottip", b2: str = "FortunaSK", **kw: Any) -> Any:
            legs = _make_arb_legs(ex, book1=b1, book2=b2, now_ts=T0)
            return ex.ReplayScenario(execution_id=eid, legs=legs, now_ts=T0, policy=pol, anchor_euros=10, **kw)

        # 1. Clean hedge
        scenarios.append(_sc("rep-clean-hedge"))
        # 2. Leg 1 capped -> Leg 2 recalc -> HEDGED
        adapter.register_plan("rep-leg1-cap-hedge", ex.ExecutionFaultPlan(
            leg1=ex.LegFaultSpec(submit_outcome="capped", submit_cap_cents=600),
        ))
        scenarios.append(_sc("rep-leg1-cap-hedge"))
        # 3. Leg 1 rejected -> ABORTED
        adapter.register_plan("rep-leg1-reject", ex.ExecutionFaultPlan(
            leg1=ex.LegFaultSpec(submit_outcome="rejected"),
        ))
        scenarios.append(_sc("rep-leg1-reject"))
        # 4. Leg 2 rejected -> dual-proof storno -> STORNO_CONFIRMED
        adapter.register_plan("rep-leg2-rej-storno", ex.ExecutionFaultPlan(
            leg2=ex.LegFaultSpec(submit_outcome="rejected"),
        ))
        scenarios.append(_sc("rep-leg2-rej-storno"))
        # 5. Balance-delta-only trap -> MUST reject & escalate to MANUAL_INTERVENTION_REQUIRED
        adapter.register_plan("rep-bd-trap", ex.ExecutionFaultPlan(
            leg2=ex.LegFaultSpec(submit_outcome="rejected"),
            cancel=ex.CancelFaultSpec(refund_proof_mode=ex.RefundProofMode.BALANCE_DELTA_ONLY),
        ))
        scenarios.append(_sc("rep-bd-trap"))
        # 6. Single cancellation-proof-only trap (ledger never arrives) -> MANUAL
        adapter.register_plan("rep-cp-only-trap", ex.ExecutionFaultPlan(
            leg2=ex.LegFaultSpec(submit_outcome="rejected"),
            cancel=ex.CancelFaultSpec(refund_proof_mode=ex.RefundProofMode.TICKET_PROOF_WITHOUT_LEDGER),
        ))
        scenarios.append(_sc("rep-cp-only-trap"))
        # 7. Ledger-without-ticket-proof trap -> MANUAL
        adapter.register_plan("rep-lr-only-trap", ex.ExecutionFaultPlan(
            leg2=ex.LegFaultSpec(submit_outcome="rejected"),
            cancel=ex.CancelFaultSpec(refund_proof_mode=ex.RefundProofMode.LEDGER_WITHOUT_TICKET_PROOF),
        ))
        scenarios.append(_sc("rep-lr-only-trap"))
        # 8. Recycled reference trap -> MANUAL
        adapter.register_plan("rep-recycled-ref-trap", ex.ExecutionFaultPlan(
            leg2=ex.LegFaultSpec(submit_outcome="rejected"),
            cancel=ex.CancelFaultSpec(refund_proof_mode=ex.RefundProofMode.RECYCLED_PROOF_REF),
        ))
        scenarios.append(_sc("rep-recycled-ref-trap"))
        # 9. Wrong refund amount / ticket / bookmaker traps -> MANUAL
        for trap_id, trap_mode in (
            ("rep-wrong-amt-trap", ex.RefundProofMode.WRONG_REFUND_AMOUNT),
            ("rep-wrong-tid-trap", ex.RefundProofMode.MISMATCHED_TICKET_ID),
            ("rep-wrong-book-trap", ex.RefundProofMode.MISMATCHED_BOOKMAKER),
            ("rep-unc-bd-trap", ex.RefundProofMode.UNCERTAIN_THEN_BALANCE_DELTA_ONLY),
        ):
            adapter.register_plan(trap_id, ex.ExecutionFaultPlan(
                leg2=ex.LegFaultSpec(submit_outcome="rejected"),
                cancel=ex.CancelFaultSpec(
                    cancel_outcome="uncertain" if "unc" in trap_id else "cancelled",
                    refund_proof_mode=trap_mode,
                ),
            ))
            scenarios.append(_sc(trap_id))
        # 10. Split arrival (cancel proof first -> STORNO_UNCERTAIN -> ledger credit arrives -> STORNO_CONFIRMED)
        adapter.register_plan("rep-split-valid", ex.ExecutionFaultPlan(
            leg2=ex.LegFaultSpec(submit_outcome="rejected"),
            cancel=ex.CancelFaultSpec(refund_proof_mode=ex.RefundProofMode.SPLIT_ARRIVAL_VALID),
        ))
        scenarios.append(_sc("rep-split-valid"))
        # 11. Leg 1 uncertain + delayed poll -> reconciled confirmed -> HEDGED
        adapter.register_plan("rep-leg1-unc-ok", ex.ExecutionFaultPlan(
            leg1=ex.LegFaultSpec(submit_outcome="uncertain", uncertain_underlying="confirmed", delayed_accept_polls=1),
        ))
        scenarios.append(_sc("rep-leg1-unc-ok"))
        # 12. Full 10-step worst-case path (LEG1_UNCERTAIN -> LEG2_UNCERTAIN -> STORNO_UNCERTAIN -> STORNO_CONFIRMED)
        adapter.register_plan("rep-full-unc-storno", ex.ExecutionFaultPlan(
            leg1=ex.LegFaultSpec(submit_outcome="uncertain", uncertain_underlying="confirmed"),
            leg2=ex.LegFaultSpec(submit_outcome="uncertain", uncertain_underlying="rejected"),
            cancel=ex.CancelFaultSpec(cancel_outcome="uncertain", refund_proof_mode=ex.RefundProofMode.UNCERTAIN_THEN_DUAL_PROOF),
        ))
        scenarios.append(_sc("rep-full-unc-storno"))
        # 13. Mid-flight adapter crashes at submit/cancel boundaries -> crash recovery -> 0 double-submit!
        for bnd in (
            ex.AdapterBoundary.BEFORE_SUBMIT_LEG,
            ex.AdapterBoundary.AFTER_SUBMIT_LEG,
            ex.AdapterBoundary.BEFORE_CANCEL_TICKET,
            ex.AdapterBoundary.AFTER_CANCEL_TICKET,
        ):
            eid_c = f"rep-crash-{bnd.value.lower()}"
            role = ex.LegRole.LEG1 if "SUBMIT" in bnd.value else None
            adapter.register_plan(eid_c, ex.ExecutionFaultPlan(
                leg2=ex.LegFaultSpec(submit_outcome="rejected" if "CANCEL" in bnd.value else "accepted"),
                crash_rules=(ex.AdapterCrashRule(boundary=bnd, execution_id=eid_c, leg_role=role),),
            ))
            scenarios.append(_sc(eid_c))
        # 14. Mid-flight journal after_commit crash on begin_leg1 & begin_leg2 & begin_storno
        for jpt in ("begin_leg1", "begin_leg2", "begin_storno"):
            eid_j = f"rep-jcrash-{jpt}"
            if jpt == "begin_storno":
                adapter.register_plan(eid_j, ex.ExecutionFaultPlan(leg2=ex.LegFaultSpec(submit_outcome="rejected")))
            scenarios.append(_sc(eid_j, journal_crash_point=(jpt, "after_commit")))

        driver = ex.OfflineReplayDriver(adapter, config=ex.ReplayConfig(verify_invariants=True))
        db_paths = [Path(tmp) / "replay_batch.db"]
        summary, results = driver.run_batch(db_paths, scenarios)

        for res in results:
            n_seqs += 1
            n_trans += res.transitions_count
            stats.check(res.invariants_ok, suite, f"invariants:{res.execution_id}", f"violations={res.invariant_violations}")
            stats.check(res.final_state in ex.TERMINAL_STATES, suite, f"terminal:{res.execution_id}", f"state={res.final_state}")
            stats.check(res.leg1_bookmaker == "FortunaSK", suite, f"storno_first:{res.execution_id}", f"leg1={res.leg1_bookmaker}")
            stats.check(
                all(v <= 1 for v in res.submit_calls_by_intent.values())
                and all(v <= 1 for v in res.cancel_calls_by_intent.values()),
                suite, f"zero_double_call:{res.execution_id}", f"sub={res.submit_calls_by_intent} can={res.cancel_calls_by_intent}",
            )

        by_id = {r.execution_id: r for r in results}
        stats.check(by_id["rep-clean-hedge"].final_state == ex.ExecutionState.HEDGED, suite, "exp_clean_hedge", f"got {by_id['rep-clean-hedge'].final_state}")
        stats.check(by_id["rep-leg1-cap-hedge"].final_state == ex.ExecutionState.HEDGED, suite, "exp_cap_hedge", f"got {by_id['rep-leg1-cap-hedge'].final_state}")
        stats.check(by_id["rep-leg1-reject"].final_state == ex.ExecutionState.ABORTED, suite, "exp_leg1_rej", f"got {by_id['rep-leg1-reject'].final_state}")
        stats.check(by_id["rep-leg2-rej-storno"].final_state == ex.ExecutionState.STORNO_CONFIRMED, suite, "exp_storno_conf", f"got {by_id['rep-leg2-rej-storno'].final_state}")
        stats.check(
            by_id["rep-bd-trap"].final_state == ex.ExecutionState.MANUAL_INTERVENTION_REQUIRED
            and by_id["rep-bd-trap"].balance_delta_only_rejections >= 1,
            suite, "exp_bd_trap_manual", f"got {by_id['rep-bd-trap']}",
        )
        stats.check(by_id["rep-cp-only-trap"].final_state == ex.ExecutionState.MANUAL_INTERVENTION_REQUIRED, suite, "exp_cp_only_manual", f"got {by_id['rep-cp-only-trap'].final_state}")
        stats.check(by_id["rep-lr-only-trap"].final_state == ex.ExecutionState.MANUAL_INTERVENTION_REQUIRED, suite, "exp_lr_only_manual", f"got {by_id['rep-lr-only-trap'].final_state}")
        stats.check(by_id["rep-recycled-ref-trap"].final_state == ex.ExecutionState.MANUAL_INTERVENTION_REQUIRED, suite, "exp_recycled_manual", f"got {by_id['rep-recycled-ref-trap'].final_state}")
        stats.check(by_id["rep-split-valid"].final_state == ex.ExecutionState.STORNO_CONFIRMED, suite, "exp_split_valid_storno", f"got {by_id['rep-split-valid'].final_state}")
        stats.check(by_id["rep-full-unc-storno"].final_state == ex.ExecutionState.STORNO_CONFIRMED, suite, "exp_full_unc_storno", f"got {by_id['rep-full-unc-storno'].final_state}")
        stats.check(summary.total_invariant_violations == 0, suite, "batch_zero_violations", f"violations={summary.violations_by_execution}")
        stats.check(
            len(summary.states_seen) == 16,
            suite, "all_16_states_exercised", f"seen {len(summary.states_seen)}/16: missing={set(ex.ExecutionState) - summary.states_seen}",
        )

        # 15. KillSwitch fail-closed strict block & graceful new-entry-only abort
        ks = ex.KillSwitch(engaged=True)
        n_seqs += 1
        raised_ks = None
        try:
            ex.OfflineReplayDriver(adapter, kill_switch=ks).run_scenario(Path(tmp) / "ks_strict.db", _sc("ks-strict"))
        except Exception as exc:
            raised_ks = exc
        stats.check(isinstance(raised_ks, ex.KillSwitchEngagedError), suite, "kill_switch_strict", f"got {raised_ks!r}")

        n_seqs += 1
        res_ks = ex.OfflineReplayDriver(
            adapter,
            config=ex.ReplayConfig(kill_switch_blocks_new_entries_only=True, verify_invariants=True),
            kill_switch=ks,
        ).run_scenario(Path(tmp) / "ks_graceful.db", _sc("ks-graceful"))
        n_trans += res_ks.transitions_count
        stats.check(
            res_ks.final_state == ex.ExecutionState.ABORTED and not res_ks.submit_calls_by_intent and res_ks.invariants_ok,
            suite, "kill_switch_graceful_abort", f"got {res_ks}",
        )

        # 16. recover_all_inflight idempotency across mixed submitting/non-submitting/terminal executions
        n_seqs += 1
        with ex.ExecutionJournal(Path(tmp) / "recover_all_mix.db") as jmix:
            for st in ("PLANNED", "LEG1_SUBMITTING", "LEG2_SUBMITTING", "STORNO_SUBMITTING", "HEDGED", "ABORTED"):
                _reach_state(ex, jmix, f"mix-{st}", st, now_ts=T0)
            r_all_1 = ex.recover_all_inflight(jmix, now_ts=T0 + 30.0)
            r_all_2 = ex.recover_all_inflight(jmix, now_ts=T0 + 31.0)
            n_trans += len(r_all_1)
            rec_map = {r.execution_id: r.state.value for r in r_all_1}
            stats.check(
                rec_map == {
                    "mix-LEG1_SUBMITTING": "LEG1_UNCERTAIN",
                    "mix-LEG2_SUBMITTING": "LEG2_UNCERTAIN",
                    "mix-STORNO_SUBMITTING": "STORNO_UNCERTAIN",
                } and len(r_all_2) == 0,
                suite, "recover_all_inflight_idempotent", f"r1={rec_map} r2={r_all_2}",
            )

        # 17. Both proofs recorded separately -> crash -> recover -> reconcile_storno(None, None) -> STORNO_CONFIRMED
        n_seqs += 1
        with ex.ExecutionJournal(Path(tmp) / "both_recorded_crash.db") as j9:
            sm9, _ = _reach_state(ex, j9, "both-rec", "STORNO_SUBMITTING", now_ts=T0)
            cp9 = _valid_cancel_proof(ex, sm9, T0 + 8.0, ref="BOTH-CR-9")
            lr9 = _valid_ledger_refund(ex, sm9, T0 + 8.0, entry_id="BOTH-LR-9")
            sm9.record_cancellation_proof("both-rec:cp", T0 + 8.0, cp9)
            sm9.record_ledger_refund_confirmation("both-rec:lr", T0 + 8.0, lr9)
            sm9, rec9 = ex.ExecutionStateMachine.recover(j9, "both-rec", now_ts=T0 + 9.0)
            out9 = sm9.reconcile_storno("both-rec:fin", T0 + 10.0)
            n_trans += 4
            stats.check(
                rec9.recovered_from_inflight and out9.state == ex.ExecutionState.STORNO_CONFIRMED,
                suite, "both_proofs_recorded_across_crash", f"rec={rec9.state} out={out9.state}",
            )
            j9.verify_execution_integrity("both-rec")
            stats.check(True, suite, "both_proofs_recorded_integrity", "ok")

        # 18. TipsportSK conditional storno deactivated after Leg 1 -> Leg 2 blocked to STORNO_NEEDED -> MANUAL
        n_seqs += 1
        with ex.ExecutionJournal(Path(tmp) / "tipsport_cond.db") as j10:
            legs10 = _make_arb_legs(ex, book1="Synottip", book2="TipsportSK", now_ts=T0)
            sm10 = ex.ExecutionStateMachine.plan(j10, "t10:plan", "t10", legs=legs10, policy=pol, now_ts=T0, anchor_euros=10)
            stats.check(sm10.runtime["leg1_bookmaker"] == "TipsportSK", suite, "tipsport_leg1_selected", f"got {sm10.runtime['leg1_bookmaker']}")
            sm10.begin_leg1_submit("t10:b1", T0 + 1.0)
            p1 = int(sm10.runtime["planned_leg1_cents"])
            sm10.confirm_leg1("t10:c1", T0 + 2.0, ticket_id="T10", accepted_cents=p1, accepted_odds="2.10", accepted_at=T0 + 2.0)
            q2 = _fresh_leg2_quote(ex, sm10, T0 + 3.0)
            sm10.enter_leg2_recalc("t10:rec", T0 + 3.0, leg2_quote=q2)
            out_l2 = sm10.evaluate_and_begin_leg2_submit("t10:b2", T0 + 4.0, leg2_quote=q2, storno_activated=False)
            out_st = sm10.begin_storno("t10:bs", T0 + 5.0, storno_activated=False)
            n_trans += 6
            stats.check(
                out_l2.state == ex.ExecutionState.LEG2_REJECTED_STORNO_NEEDED
                and out_st.state == ex.ExecutionState.MANUAL_INTERVENTION_REQUIRED,
                suite, "tipsport_cond_deactivated_fail_closed", f"l2={out_l2.state} st={out_st.state}",
            )
            j10.verify_execution_integrity("t10")
            stats.check(True, suite, "tipsport_cond_integrity", "ok")

    stats.record_suite(suite, n_seqs, n_trans, stats.assertions - a0, div_before)


def main() -> int:
    t0 = time.monotonic()
    ex, source_label, tmp_holder = _load_execution_module()
    try:
        stats = VerifierStats()
        for fn in (
            suite_1_exhaustive_state_event_matrix,
            suite_2_storno_ordering_adversarial,
            suite_3_dual_proof_refund_attacks,
            suite_4_uncertain_no_retry_attacks,
            suite_5_crash_journal_idempotency_fuzz,
            suite_6_replay_driver_end_to_end,
        ):
            fn(ex, stats)

        elapsed = round(time.monotonic() - t0, 3)
        summary = {
            "domain": "Domain 5 — Phase B 16-State Execution State Machine",
            "source": source_label,
            "status": "PASS" if not stats.divergences else "FAIL",
            "total_sequences": stats.sequences,
            "total_transitions": stats.transitions,
            "total_invariant_checks": stats.assertions,
            "divergences": stats.divergences,
            "elapsed_s": elapsed,
            "suites": stats.suites,
        }
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0 if not stats.divergences else 1
    finally:
        if tmp_holder is not None:
            tmp_holder.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
