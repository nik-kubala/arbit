#!/usr/bin/env python3
"""Adversarial state-machine, storno-ordering, dual-proof, no-retry, and crash-journal
verifier for the Phase B 16-State Execution State Machine (Domain 6 / R19).

3-tier loader for `surebet/execution/`:
  1. Direct import whenever `surebet/execution/` exists on disk (fails loudly on error).
  2. Clean `git archive 31c16774 surebet/execution` extraction into an auto-cleaned
     `tempfile.TemporaryDirectory` inside a git repository containing `31c16774`.
  3. Self-contained Lean-spec invariant verification (`source="spec_only_no_git"`) in a
     `.git`-free release tarball or shallow clone lacking `31c16774` (unless
     `--require-python` is passed, which exits non-zero with a clear diagnostic).

Strictly offline & local. Zero network calls, zero repo dirt, zero production paths touched.
"""
from __future__ import annotations

import argparse
import copy
import importlib
import importlib.util
import inspect
import io
import itertools
import json
import random
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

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
    "LEG1_REJECTED": frozenset({"ABORTED", "MANUAL_INTERVENTION_REQUIRED"}),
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


def _git_has_phase_b_commit(repo_root: Path, commit: str) -> bool:
    """Return True iff `repo_root` is inside a git work tree containing `commit:surebet/execution`."""
    try:
        wt = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        if wt.returncode != 0 or wt.stdout.strip() != "true":
            return False
        cf = subprocess.run(
            ["git", "cat-file", "-e", f"{commit}^{{commit}}"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        if cf.returncode != 0:
            return False
        tree = subprocess.run(
            ["git", "cat-file", "-e", f"{commit}:surebet/execution"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        return tree.returncode == 0
    except OSError:
        return False


def _load_execution_module(
    *,
    require_python: bool = False,
) -> tuple[Any | None, str, Callable[[], None]]:
    """3-tier loader for `surebet.execution`:
    (a) If `surebet/execution/` exists on disk (or is installed on `sys.path`) -> `direct_import`
        (always fails loudly on any import error; never silently downgrades).
    (b) Else if inside a git repository containing commit `31c16774` -> `git_archive:31c16774`
        extracted cleanly with `filter="data"` and full `sys.path`/`__path__` cleanup.
    (c) Else (`.git`-free tarball or shallow clone without `31c16774`) -> exits non-zero if
        `require_python=True`, else returns `(None, "spec_only_no_git", cleanup)`.
    """
    repo_str = str(REPO_ROOT)
    added_repo_path = False
    if repo_str not in sys.path:
        sys.path.insert(0, repo_str)
        added_repo_path = True

    def _cleanup_repo_path() -> None:
        if added_repo_path:
            while repo_str in sys.path:
                sys.path.remove(repo_str)

    # Tier (a): Direct import whenever surebet/execution/ is present on disk — fail loudly!
    exec_dir = REPO_ROOT / "surebet" / "execution"
    if exec_dir.is_dir():
        try:
            import surebet.execution as ex  # type: ignore[import-not-found]
            return ex, "direct_import", _cleanup_repo_path
        except BaseException:
            _cleanup_repo_path()
            raise

    # Also honor an installed surebet.execution package if present on sys.path (fail loudly).
    if importlib.util.find_spec("surebet") is not None and importlib.util.find_spec("surebet.execution") is not None:
        try:
            import surebet.execution as ex  # type: ignore[import-not-found]
            return ex, "direct_import", _cleanup_repo_path
        except BaseException:
            _cleanup_repo_path()
            raise

    # Tier (b): Clean git archive extraction when inside a git repo containing PHASE_B_COMMIT.
    if _git_has_phase_b_commit(REPO_ROOT, PHASE_B_COMMIT):
        tmp = _tmp_dir()
        tmp_surebet_dir = str(Path(tmp.name) / "surebet")
        appended_pkg_path = False
        inserted_tmp_sys_path = False

        def _cleanup_archive() -> None:
            if appended_pkg_path and "surebet" in sys.modules and hasattr(sys.modules["surebet"], "__path__"):
                pkg_path = sys.modules["surebet"].__path__
                while tmp_surebet_dir in pkg_path:
                    pkg_path.remove(tmp_surebet_dir)
                importlib.invalidate_caches()
            if inserted_tmp_sys_path:
                while tmp.name in sys.path:
                    sys.path.remove(tmp.name)
                importlib.invalidate_caches()
            _cleanup_repo_path()
            tmp.cleanup()

        try:
            raw = subprocess.check_output(
                ["git", "archive", PHASE_B_COMMIT, "surebet/execution"],
                cwd=str(REPO_ROOT),
            )
            with tarfile.open(fileobj=io.BytesIO(raw)) as tf:
                if "filter" in inspect.signature(tf.extractall).parameters:
                    tf.extractall(tmp.name, filter="data")
                else:
                    tf.extractall(tmp.name)
            (Path(tmp.name) / "surebet" / "__init__.py").write_text("", encoding="utf-8")

            if "surebet" in sys.modules and hasattr(sys.modules["surebet"], "__path__"):
                sys.modules["surebet"].__path__.append(tmp_surebet_dir)
                appended_pkg_path = True
            else:
                sys.path.insert(0, tmp.name)
                inserted_tmp_sys_path = True

            importlib.invalidate_caches()
            import surebet.execution as ex  # type: ignore[import-not-found]
            return ex, f"git_archive:{PHASE_B_COMMIT}", _cleanup_archive
        except BaseException:
            _cleanup_archive()
            raise

    # Tier (c): .git-free release tarball or shallow clone lacking PHASE_B_COMMIT.
    if require_python:
        _cleanup_repo_path()
        raise RuntimeError(
            f"Cannot load Python surebet.execution (--require-python set): "
            f"'{exec_dir}' does not exist on disk and git commit '{PHASE_B_COMMIT}' "
            f"is unavailable in '{REPO_ROOT}' (not a git repository, shallow clone, or git missing)."
        )
    return None, "spec_only_no_git", _cleanup_repo_path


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
        block_jurisdiction_blocked=False,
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


def _submission(ex, sm, phase, ref, observed, **fill):
    leg = sm.leg1 if phase == 1 else sm.leg2
    return ex.SubmissionProof(leg.bookmaker, ref, observed, intent_id=f"{sm.execution_id}:LEG{phase}",
                              fixture=leg.fixture, market_id=leg.market_id, selection_id=leg.selection_id,
                              outcome=leg.outcome, evidence_type="provider_ticket_query" if fill else "provider_rejection_receipt",
                              **fill)


def _reach_state(ex: Any, journal: Any, exec_id: str, target_state: str, *, now_ts: float = T0,
                 legs: tuple[Any, Any] | None = None) -> tuple[Any, dict[str, str]]:
    """Drive a genuine ExecutionStateMachine from PLANNED into any of the 16 states.

    Returns `(sm, recorded_cmd_ids)` where `recorded_cmd_ids` tracks original pre-submit cmd_ids.
    """
    if legs is None:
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
    stats.check(py_trans == LEAN_ALLOWED_TRANSITIONS, suite, "35_edges_exact", "diff in ALLOWED_TRANSITIONS")
    stats.check(sum(len(v) for v in py_trans.values()) == 35, suite, "edge_count_35", "expected 35 edges")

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
        proof1_rej = _submission(ex, sm, 1, "P1-REJ", ts)
        proof2_acc = _submission(ex, sm, 2, "P2-ACC", ts, ticket_id="T2-REC", accepted_at=ts,
                                 accepted_cents=s2_planned, accepted_odds="2.10")
        proof2_rej = _submission(ex, sm, 2, "P2-REJ", ts)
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
            ("reconcile_leg2_hedged", lambda c: sm.reconcile_leg2(c, ts, outcome="confirmed", proof=proof2_acc, ticket_id="T2-REC", accepted_cents=s2_planned, accepted_odds="2.10", accepted_at=ts),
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
            p1_prf = ex.Leg1ReceiptProof(
                sm.runtime["leg1_bookmaker"], "P1-10", T0 + 3.0, ticket_id="T1-10",
                intent_id=f"{eid}:LEG1",
                fixture="fx-2", market_id="m-2", selection_id="s-2", outcome="away",
                accepted_at=T0 + 3.0, storno_activated=True, ticket_storno_deadline_at=T0 + 60.0)
            sm.reconcile_leg1(f"{eid}:s3", T0 + 3.0, outcome="confirmed", proof=p1_prf, accepted_cents=p1, accepted_odds="2.10", accepted_at=T0 + 3.0)
            q2 = _fresh_leg2_quote(ex, sm, T0 + 4.0)
            sm.enter_leg2_recalc(f"{eid}:s4", T0 + 4.0, leg2_quote=q2)
            sm.evaluate_and_begin_leg2_submit(f"{eid}:s5", T0 + 5.0, leg2_quote=q2)
            sm.mark_leg2_uncertain(f"{eid}:s6", T0 + 6.0, reason="u2")
            p2_rej = _submission(ex, sm, 2, "P2-10", T0 + 7.0)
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
                                prf = _submission(ex, sm, 1, f"PR1-{seed}", tt)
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
                                prf = _submission(ex, sm, 2, f"PR2-{seed}", tt)
                                sm.reconcile_leg2(cid, tt, outcome="rejected", proof=prf, reason="rej2", crash_hook=hk)
                                committed_replays.append((br, lambda jj, c=cid, tt=tt, prf=prf: ex.ExecutionStateMachine(jj, eid).reconcile_leg2(c, tt, outcome="rejected", proof=prf, reason="rej2")))
                            else:
                                prf = _submission(ex, sm, 2, f"PA2-{seed}", tt, ticket_id=f"T2-{eid}",
                                                  accepted_cents=s2, accepted_odds="2.10", accepted_at=tt)
                                sm.reconcile_leg2(cid, tt, outcome="confirmed", proof=prf, ticket_id=f"T2-{eid}", accepted_cents=s2, accepted_odds="2.10", accepted_at=tt, crash_hook=hk)
                                committed_replays.append((br, lambda jj, c=cid, tt=tt, prf=prf, s2=s2: ex.ExecutionStateMachine(jj, eid).reconcile_leg2(c, tt, outcome="confirmed", proof=prf, ticket_id=f"T2-{eid}", accepted_cents=s2, accepted_odds="2.10", accepted_at=tt)))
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
        adapter.register_plan("rep-leg1-bound-rejection", ex.ExecutionFaultPlan(
            leg1=ex.LegFaultSpec(submit_outcome="uncertain", uncertain_underlying="rejected"),
        ))
        scenarios.append(_sc("rep-leg1-bound-rejection"))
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
        refusal = by_id["rep-leg1-bound-rejection"]
        stats.check(refusal.final_state == ex.ExecutionState.ABORTED
                    and ex.ExecutionState.LEG1_REJECTED in refusal.states_visited
                    and not refusal.cancel_calls_by_intent, suite, "bound_rejection", "refusal did not cleanly abort")
        for eid in ("rep-jcrash-begin_leg1", "rep-jcrash-begin_leg2", "rep-crash-before_submit_leg"):
            missing = by_id[eid]
            stats.check(missing.final_state == ex.ExecutionState.MANUAL_INTERVENTION_REQUIRED
                        and not missing.cancel_calls_by_intent, suite, eid, "absence was treated as a rejection")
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


# ---------------------------------------------------------------------------
# Self-contained Lean-spec model (`source="spec_only_no_git"`)
# Exact mirror of `formal/lean/ExecutionStateMachine.lean` for `.git`-free
# release tarballs / shallow clones when `surebet/execution/` is absent.
# ---------------------------------------------------------------------------

_SPEC_STORNO_MATRIX: dict[str, dict[str, Any]] = {
    "FortunaSK": {
        "rank": 1, "online": "verified", "window_sec": 600, "min_window_sec": None,
        "online_conditional": False, "phone_only": False, "jurisdiction_blocked": False,
    },
    "NikeSK": {
        "rank": 2, "online": "verified", "window_sec": 300, "min_window_sec": None,
        "online_conditional": False, "phone_only": False, "jurisdiction_blocked": False,
    },
    "Tipos": {
        "rank": 3, "online": "verified", "window_sec": 60, "min_window_sec": None,
        "online_conditional": False, "phone_only": False, "jurisdiction_blocked": False,
    },
    "TipsportSK": {
        "rank": 4, "online": "verified", "window_sec": None, "min_window_sec": 30,
        "online_conditional": True, "phone_only": False, "jurisdiction_blocked": False,
    },
    "MonacoBetSK": {
        "rank": 4, "online": "verified", "window_sec": None, "min_window_sec": 30,
        "online_conditional": True, "phone_only": False, "jurisdiction_blocked": False,
    },
    "Synottip": {
        "rank": 5, "online": "unavailable", "window_sec": None, "min_window_sec": None,
        "online_conditional": False, "phone_only": True, "jurisdiction_blocked": False,
    },
    "Stake": {
        "rank": 6, "online": "unavailable", "window_sec": None, "min_window_sec": None,
        "online_conditional": False, "phone_only": False, "jurisdiction_blocked": True,
    },
}

_SPEC_UNKNOWN_RULE: dict[str, Any] = {
    "rank": 99, "online": "unverified", "window_sec": None, "min_window_sec": None,
    "online_conditional": False, "phone_only": False, "jurisdiction_blocked": False,
}

_SPEC_CANCEL_EVIDENCE_ALLOWLIST: frozenset[str] = frozenset({
    "provider_cancellation_receipt",
    "provider_ticket_cancelled",
    "provider_storno_receipt",
    "provider_api_cancellation",
    "operator_verified_cancellation_receipt",
})

_SPEC_LEDGER_REFUND_ALLOWLIST: frozenset[str] = frozenset({
    "ledger_payment",
    "ledger_credit",
    "ledger_refund",
    "account_statement_credit",
    "bank_or_wallet_ledger_entry",
})

_SPEC_CAN_ESCALATE: frozenset[str] = frozenset({
    "LEG1_CONFIRMED",
    "LEG1_CAPPED",
    "LEG1_UNCERTAIN",
    "LEG2_RECALC",
    "LEG2_SUBMITTING",
    "LEG2_UNCERTAIN",
    "LEG2_REJECTED_STORNO_NEEDED",
    "STORNO_SUBMITTING",
    "STORNO_UNCERTAIN",
})


@dataclass(frozen=True)
class _SpecLeg:
    book: str
    storno_verified: bool = True
    storno_activated: bool = True
    is_live: bool = False
    original_index: int = 0


@dataclass(frozen=True)
class _SpecCancelProof:
    ticket_id: int
    book: str
    cancel_ref: int
    cancelled_at: int
    evidence_type: str


@dataclass(frozen=True)
class _SpecLedgerRefund:
    ticket_id: int
    book: str
    ledger_entry_id: int
    refunded_cents: int
    confirmed_at: int
    currency: str
    source: str


@dataclass(frozen=True)
class _SpecBalanceDelta:
    book: str
    delta_cents: int
    observed_at: int
    ticket_id: int | None = None


@dataclass(frozen=True)
class _SpecMachine:
    state: str
    leg1_book: str
    leg2_book: str
    planned_leg1_cents: int = 1_000
    leg1_ticket_id: int = 0
    leg1_accepted_cents: int = 0
    leg1_accepted_at: int = 0
    leg2_recalc_cents: int = 0
    leg1_submit_count: int = 0
    leg2_submit_count: int = 0
    storno_submit_count: int = 0
    cancel_proof: _SpecCancelProof | None = None
    ledger_refund: _SpecLedgerRefund | None = None


def _spec_storno_rule(book: str) -> dict[str, Any]:
    return _SPEC_STORNO_MATRIX.get(book, _SPEC_UNKNOWN_RULE)


def _spec_rule_verified_online(rule: dict[str, Any]) -> bool:
    return (
        rule["online"] == "verified"
        and not rule["phone_only"]
        and not rule["jurisdiction_blocked"]
        and int(rule["rank"]) <= 4
    )


def _spec_leg_verified_online(leg: _SpecLeg) -> bool:
    return (
        _spec_rule_verified_online(_spec_storno_rule(leg.book))
        and leg.storno_verified
        and leg.storno_activated
        and not leg.is_live
    )


def _spec_leg_sort_key(leg: _SpecLeg) -> tuple[int, int, str, int]:
    rule = _spec_storno_rule(leg.book)
    verified_online = _spec_leg_verified_online(leg)
    if not leg.storno_verified or leg.is_live:
        eff_rank = 99
    elif _spec_rule_verified_online(rule) and not leg.storno_activated:
        eff_rank = 50
    else:
        eff_rank = int(rule["rank"])
    priority_group = 0 if verified_online else 1
    sort_rank = int(rule["rank"]) if (priority_group == 1 and eff_rank == 50) else eff_rank
    return (priority_group, sort_rank, leg.book, leg.original_index)


def _spec_select_leg_order(legs: list[_SpecLeg]) -> list[_SpecLeg]:
    return sorted(legs, key=_spec_leg_sort_key)


def _spec_window_eligible(
    book: str,
    accepted_at: int,
    now_ts: int,
    event_start_at: int,
    *,
    is_live: bool = False,
    storno_activated: bool = True,
    ticket_deadline_at: int | None = None,
    safety_margin: int = 0,
) -> bool:
    rule = _spec_storno_rule(book)
    if is_live or not storno_activated or not _spec_rule_verified_online(rule):
        return False
    if now_ts < accepted_at or now_ts >= event_start_at or safety_margin < 0:
        return False
    if ticket_deadline_at is not None:
        deadline = ticket_deadline_at
    elif rule["window_sec"] is not None:
        deadline = accepted_at + int(rule["window_sec"])
    elif rule["min_window_sec"] is not None:
        deadline = accepted_at + int(rule["min_window_sec"])
    else:
        return False
    effective_deadline = min(deadline, event_start_at)
    return now_ts + safety_margin <= effective_deadline


def _spec_valid_cancel_proof(m: _SpecMachine, cp: _SpecCancelProof) -> bool:
    return (
        cp.ticket_id == m.leg1_ticket_id
        and cp.ticket_id > 0
        and cp.book == m.leg1_book
        and cp.cancel_ref > 0
        and cp.cancelled_at >= m.leg1_accepted_at
        and cp.evidence_type in _SPEC_CANCEL_EVIDENCE_ALLOWLIST
    )


def _spec_valid_ledger_refund(m: _SpecMachine, lr: _SpecLedgerRefund) -> bool:
    return (
        lr.ticket_id == m.leg1_ticket_id
        and lr.ticket_id > 0
        and lr.book == m.leg1_book
        and lr.ledger_entry_id > 0
        and lr.refunded_cents == m.leg1_accepted_cents
        and lr.refunded_cents > 0
        and lr.confirmed_at >= m.leg1_accepted_at
        and lr.currency == "EUR"
        and lr.source in _SPEC_LEDGER_REFUND_ALLOWLIST
    )


def _spec_resolve_dual_proofs(
    m: _SpecMachine,
    cp_opt: _SpecCancelProof | None,
    lr_opt: _SpecLedgerRefund | None,
    _bd: _SpecBalanceDelta | None,
) -> tuple[_SpecCancelProof, _SpecLedgerRefund] | None:
    if cp_opt is not None and m.cancel_proof is not None:
        resolved_cp = cp_opt if cp_opt == m.cancel_proof else None
    else:
        resolved_cp = cp_opt if cp_opt is not None else m.cancel_proof

    if lr_opt is not None and m.ledger_refund is not None:
        resolved_lr = lr_opt if lr_opt == m.ledger_refund else None
    else:
        resolved_lr = lr_opt if lr_opt is not None else m.ledger_refund

    if resolved_cp is None or resolved_lr is None:
        return None
    if (
        _spec_valid_cancel_proof(m, resolved_cp)
        and _spec_valid_ledger_refund(m, resolved_lr)
        and resolved_cp.cancel_ref != resolved_lr.ledger_entry_id
    ):
        return (resolved_cp, resolved_lr)
    return None


def _spec_exec_step(m: _SpecMachine, ev: tuple[Any, ...]) -> _SpecMachine | None:
    """Exact Python mirror of `Surebet.ExecutionStateMachine.execStep`."""
    kind = ev[0]
    st = m.state
    if kind == "abort":
        return replace(m, state="ABORTED") if st in ("PLANNED", "LEG1_REJECTED") else None
    if kind == "begin_leg1_submit":
        policy_ok, worst_net_pos = ev[1], ev[2]
        if st != "PLANNED":
            return None
        if policy_ok and worst_net_pos:
            return replace(m, state="LEG1_SUBMITTING", leg1_submit_count=m.leg1_submit_count + 1)
        return replace(m, state="ABORTED")
    if kind in ("retry_leg1", "retry_leg2", "retry_storno"):
        return None
    if kind == "confirm_leg1":
        tid, ts = ev[1], ev[2]
        if st == "LEG1_SUBMITTING" and tid > 0 and m.planned_leg1_cents > 0:
            return replace(
                m, state="LEG1_CONFIRMED", leg1_ticket_id=tid,
                leg1_accepted_cents=m.planned_leg1_cents, leg1_accepted_at=ts,
            )
        return None
    if kind == "cap_leg1":
        tid, cap_cents, ts = ev[1], ev[2], ev[3]
        if st == "LEG1_SUBMITTING" and tid > 0 and 0 < cap_cents < m.planned_leg1_cents:
            return replace(
                m, state="LEG1_CAPPED", leg1_ticket_id=tid,
                leg1_accepted_cents=cap_cents, leg1_accepted_at=ts,
            )
        return None
    if kind == "reject_leg1":
        return replace(m, state="LEG1_REJECTED") if st == "LEG1_SUBMITTING" else None
    if kind == "mark_leg1_uncertain":
        return replace(m, state="LEG1_UNCERTAIN") if st == "LEG1_SUBMITTING" else None
    if kind == "reconcile_leg1_confirmed":
        has_proof, tid, ts = ev[1], ev[2], ev[3]
        if st == "LEG1_UNCERTAIN" and has_proof and tid > 0 and m.planned_leg1_cents > 0:
            return replace(
                m, state="LEG1_CONFIRMED", leg1_ticket_id=tid,
                leg1_accepted_cents=m.planned_leg1_cents, leg1_accepted_at=ts,
            )
        return None
    if kind == "reconcile_leg1_capped":
        has_proof, tid, cap_cents, ts = ev[1], ev[2], ev[3], ev[4]
        if st == "LEG1_UNCERTAIN" and has_proof and tid > 0 and 0 < cap_cents < m.planned_leg1_cents:
            return replace(
                m, state="LEG1_CAPPED", leg1_ticket_id=tid,
                leg1_accepted_cents=cap_cents, leg1_accepted_at=ts,
            )
        return None
    if kind == "reconcile_leg1_rejected":
        has_proof = ev[1]
        return replace(m, state="LEG1_REJECTED") if (st == "LEG1_UNCERTAIN" and has_proof) else None
    if kind == "reconcile_leg1_manual":
        return replace(m, state="MANUAL_INTERVENTION_REQUIRED") if st == "LEG1_UNCERTAIN" else None
    if kind == "fail_leg2_prepare":
        return replace(m, state="LEG2_REJECTED_STORNO_NEEDED") if st in ("LEG1_CONFIRMED", "LEG1_CAPPED") else None
    if kind == "enter_leg2_recalc":
        recalc_cents, unavail_storno = ev[1], ev[2]
        if st not in ("LEG1_CONFIRMED", "LEG1_CAPPED"):
            return None
        if unavail_storno:
            return replace(m, state="LEG2_REJECTED_STORNO_NEEDED")
        if recalc_cents > 0:
            return replace(m, state="LEG2_RECALC", leg2_recalc_cents=recalc_cents)
        return None
    if kind == "begin_leg2_submit":
        gate_passed = ev[1]
        if st != "LEG2_RECALC":
            return None
        if gate_passed:
            return replace(m, state="LEG2_SUBMITTING", leg2_submit_count=m.leg2_submit_count + 1)
        return replace(m, state="LEG2_REJECTED_STORNO_NEEDED")
    if kind == "confirm_leg2":
        hedged_ok = ev[1]
        if st != "LEG2_SUBMITTING":
            return None
        return replace(m, state="HEDGED" if hedged_ok else "MANUAL_INTERVENTION_REQUIRED")
    if kind == "reject_leg2":
        return replace(m, state="LEG2_REJECTED_STORNO_NEEDED") if st == "LEG2_SUBMITTING" else None
    if kind == "mark_leg2_uncertain":
        return replace(m, state="LEG2_UNCERTAIN") if st == "LEG2_SUBMITTING" else None
    if kind == "reconcile_leg2_confirmed":
        has_proof, hedged_ok = ev[1], ev[2]
        if st == "LEG2_UNCERTAIN" and has_proof:
            return replace(m, state="HEDGED" if hedged_ok else "MANUAL_INTERVENTION_REQUIRED")
        return None
    if kind == "reconcile_leg2_rejected":
        has_proof = ev[1]
        return replace(m, state="LEG2_REJECTED_STORNO_NEEDED") if (st == "LEG2_UNCERTAIN" and has_proof) else None
    if kind == "reconcile_leg2_manual":
        return replace(m, state="MANUAL_INTERVENTION_REQUIRED") if st == "LEG2_UNCERTAIN" else None
    if kind == "begin_storno":
        window_ok = ev[1]
        if st != "LEG2_REJECTED_STORNO_NEEDED":
            return None
        if window_ok:
            return replace(m, state="STORNO_SUBMITTING", storno_submit_count=m.storno_submit_count + 1)
        return replace(m, state="MANUAL_INTERVENTION_REQUIRED")
    if kind == "record_cancel_proof":
        cp = ev[1]
        if st not in ("STORNO_SUBMITTING", "STORNO_UNCERTAIN"):
            return None
        if not _spec_valid_cancel_proof(m, cp):
            return None
        if m.cancel_proof is not None and m.cancel_proof != cp:
            return None
        return replace(m, cancel_proof=cp)
    if kind == "record_ledger_refund":
        lr = ev[1]
        if st not in ("STORNO_SUBMITTING", "STORNO_UNCERTAIN"):
            return None
        if not _spec_valid_ledger_refund(m, lr):
            return None
        if m.ledger_refund is not None and m.ledger_refund != lr:
            return None
        return replace(m, ledger_refund=lr)
    if kind == "confirm_storno":
        cp_opt, lr_opt, bd_opt = ev[1], ev[2], ev[3]
        if st != "STORNO_SUBMITTING":
            return None
        pair = _spec_resolve_dual_proofs(m, cp_opt, lr_opt, bd_opt)
        if pair is None:
            return None
        return replace(m, state="STORNO_CONFIRMED", cancel_proof=pair[0], ledger_refund=pair[1])
    if kind == "mark_storno_uncertain":
        return replace(m, state="STORNO_UNCERTAIN") if st == "STORNO_SUBMITTING" else None
    if kind == "reconcile_storno_confirm":
        cp_opt, lr_opt, bd_opt = ev[1], ev[2], ev[3]
        if st != "STORNO_UNCERTAIN":
            return None
        pair = _spec_resolve_dual_proofs(m, cp_opt, lr_opt, bd_opt)
        if pair is None:
            return None
        return replace(m, state="STORNO_CONFIRMED", cancel_proof=pair[0], ledger_refund=pair[1])
    if kind == "reconcile_storno_manual":
        return replace(m, state="MANUAL_INTERVENTION_REQUIRED") if st == "STORNO_UNCERTAIN" else None
    if kind == "escalate_to_manual":
        return replace(m, state="MANUAL_INTERVENTION_REQUIRED") if st in _SPEC_CAN_ESCALATE else None
    return None


def _spec_dual_proof_inv(m: _SpecMachine) -> bool:
    if m.state != "STORNO_CONFIRMED":
        return True
    return (
        m.cancel_proof is not None
        and m.ledger_refund is not None
        and _spec_valid_cancel_proof(m, m.cancel_proof)
        and _spec_valid_ledger_refund(m, m.ledger_refund)
        and m.cancel_proof.cancel_ref != m.ledger_refund.ledger_entry_id
    )


def _spec_submit_count_inv(m: _SpecMachine) -> bool:
    return m.leg1_submit_count <= 1 and m.leg2_submit_count <= 1 and m.storno_submit_count <= 1


@dataclass(frozen=True)
class _SpecJournal:
    machine: _SpecMachine
    entries: tuple[tuple[str, tuple[Any, ...]], ...] = ()


def _spec_apply_command(j: _SpecJournal, cmd_id: str, ev: tuple[Any, ...]) -> tuple[_SpecJournal, str]:
    for prev_id, prev_ev in j.entries:
        if prev_id == cmd_id:
            return (j, "replay") if prev_ev == ev else (j, "conflict")
    nxt = _spec_exec_step(j.machine, ev)
    if nxt is None:
        return j, "rejected"
    return _SpecJournal(machine=nxt, entries=j.entries + ((cmd_id, ev),)), "applied"


def _spec_recover_journal(j: _SpecJournal) -> _SpecJournal:
    target = LEAN_SUBMITTING_TO_UNCERTAIN.get(j.machine.state)
    if target is None:
        return j
    return _SpecJournal(machine=replace(j.machine, state=target), entries=j.entries)


def _run_spec_only_verification(stats: VerifierStats) -> None:
    """Comprehensive pure-spec verification of all 5 Lean invariant families when running in a
    `.git`-free release tarball / shallow clone without `surebet/execution/` on disk."""
    # --- Suite 1: Exhaustive state-event matrix, DAG acyclicity & bounded reachability ---
    suite1 = "spec_1_exhaustive_state_event_matrix"
    a0, div0 = stats.assertions, len(stats.divergences)
    s1_seqs, s1_trans = 0, 0

    stats.check(len(LEAN_16_STATES) == 16, suite1, "card_16_states", f"got {len(LEAN_16_STATES)}")
    stats.check(len(LEAN_TERMINAL_STATES) == 4, suite1, "card_4_terminals", f"got {len(LEAN_TERMINAL_STATES)}")
    stats.check(len(LEAN_UNCERTAIN_STATES) == 3, suite1, "card_3_uncertain", f"got {len(LEAN_UNCERTAIN_STATES)}")
    stats.check(len(LEAN_SUBMITTING_TO_UNCERTAIN) == 3, suite1, "card_3_submitting", f"got {len(LEAN_SUBMITTING_TO_UNCERTAIN)}")
    total_edges = sum(len(v) for v in LEAN_ALLOWED_TRANSITIONS.values())
    stats.check(total_edges == 35, suite1, "card_35_edges", f"got {total_edges}")

    # Exhaustive 16x16 transition-relation rank/acyclicity/terminal checks (256 checks)
    for src in LEAN_16_STATES:
        for dst in LEAN_16_STATES:
            allowed = dst in LEAN_ALLOWED_TRANSITIONS[src]
            if allowed:
                s1_trans += 1
                stats.check(
                    LEAN_STATE_RANK[dst] < LEAN_STATE_RANK[src] and src not in LEAN_TERMINAL_STATES and src != dst,
                    suite1, f"edge_rank:{src}->{dst}", f"ranks {LEAN_STATE_RANK[src]}->{LEAN_STATE_RANK[dst]}",
                )
            else:
                stats.check(
                    (src in LEAN_TERMINAL_STATES) or (dst not in LEAN_ALLOWED_TRANSITIONS[src]),
                    suite1, f"non_edge:{src}->{dst}", "disallowed",
                )

    # Exact sharp 10-step worst-case DAG path & DFS max path length
    longest_path = [
        "PLANNED", "LEG1_SUBMITTING", "LEG1_UNCERTAIN", "LEG1_CONFIRMED", "LEG2_RECALC",
        "LEG2_SUBMITTING", "LEG2_UNCERTAIN", "LEG2_REJECTED_STORNO_NEEDED",
        "STORNO_SUBMITTING", "STORNO_UNCERTAIN", "STORNO_CONFIRMED",
    ]
    for u, v in zip(longest_path, longest_path[1:]):
        stats.check(v in LEAN_ALLOWED_TRANSITIONS[u], suite1, f"longest_step:{u}->{v}", "missing")
    memo_depth: dict[str, int] = {}

    def _max_len(node: str) -> int:
        if node not in memo_depth:
            outs = LEAN_ALLOWED_TRANSITIONS[node]
            memo_depth[node] = 0 if not outs else 1 + max(_max_len(n) for n in outs)
        return memo_depth[node]

    for st in LEAN_16_STATES:
        d = _max_len(st)
        stats.check(d <= LEAN_STATE_RANK[st] <= 10, suite1, f"dfs_bound:{st}", f"d={d} rank={LEAN_STATE_RANK[st]}")
    stats.check(_max_len("PLANNED") == 10, suite1, "sharp_max_10", f"got {_max_len('PLANNED')}")

    # Exhaustive 16 states x 35 guarded event probes x 2 machine configurations (1,120 checks)
    valid_cp = _SpecCancelProof(101, "FortunaSK", 5001, 100, "provider_cancellation_receipt")
    valid_lr = _SpecLedgerRefund(101, "FortunaSK", 6001, 1000, 101, "EUR", "ledger_refund")
    bd_sig = _SpecBalanceDelta("FortunaSK", 1000, 101, 101)
    event_probes: list[tuple[Any, ...]] = [
        ("abort",),
        ("begin_leg1_submit", True, True),
        ("begin_leg1_submit", False, True),
        ("begin_leg1_submit", True, False),
        ("retry_leg1",),
        ("retry_leg2",),
        ("retry_storno",),
        ("confirm_leg1", 101, 100),
        ("confirm_leg1", 0, 100),
        ("cap_leg1", 101, 500, 100),
        ("cap_leg1", 101, 1000, 100),
        ("reject_leg1",),
        ("mark_leg1_uncertain",),
        ("reconcile_leg1_confirmed", True, 101, 100),
        ("reconcile_leg1_confirmed", False, 101, 100),
        ("reconcile_leg1_capped", True, 101, 500, 100),
        ("reconcile_leg1_capped", False, 101, 500, 100),
        ("reconcile_leg1_rejected", True),
        ("reconcile_leg1_rejected", False),
        ("reconcile_leg1_manual",),
        ("fail_leg2_prepare",),
        ("enter_leg2_recalc", 900, False),
        ("enter_leg2_recalc", 0, False),
        ("enter_leg2_recalc", 900, True),
        ("begin_leg2_submit", True),
        ("begin_leg2_submit", False),
        ("confirm_leg2", True),
        ("confirm_leg2", False),
        ("reject_leg2",),
        ("mark_leg2_uncertain",),
        ("reconcile_leg2_confirmed", True, True),
        ("reconcile_leg2_confirmed", False, True),
        ("reconcile_leg2_rejected", True),
        ("reconcile_leg2_rejected", False),
        ("reconcile_leg2_manual",),
        ("begin_storno", True),
        ("begin_storno", False),
        ("record_cancel_proof", valid_cp),
        ("record_ledger_refund", valid_lr),
        ("confirm_storno", valid_cp, valid_lr, None),
        ("confirm_storno", None, None, bd_sig),
        ("mark_storno_uncertain",),
        ("reconcile_storno_confirm", valid_cp, valid_lr, None),
        ("reconcile_storno_confirm", None, None, bd_sig),
        ("reconcile_storno_manual",),
        ("escalate_to_manual",),
    ]
    for cfg_idx, with_stored in enumerate((False, True)):
        for st in LEAN_16_STATES:
            s1_seqs += 1
            m0 = _SpecMachine(
                state=st,
                leg1_book="FortunaSK",
                leg2_book="Synottip",
                planned_leg1_cents=1000,
                leg1_ticket_id=101,
                leg1_accepted_cents=1000,
                leg1_accepted_at=100,
                cancel_proof=valid_cp if with_stored else None,
                ledger_refund=valid_lr if with_stored else None,
            )
            stepped_any = False
            for ev in event_probes:
                nxt = _spec_exec_step(m0, ev)
                if nxt is None:
                    stats.check(True, suite1, f"rej:{cfg_idx}:{st}:{ev[0]}", "rejected")
                    continue
                s1_trans += 1
                stepped_any = True
                if nxt.state != st:
                    stats.check(
                        nxt.state in LEAN_ALLOWED_TRANSITIONS[st]
                        and LEAN_STATE_RANK[nxt.state] < LEAN_STATE_RANK[st]
                        and st not in LEAN_TERMINAL_STATES
                        and _spec_dual_proof_inv(nxt),
                        suite1, f"step_valid:{cfg_idx}:{st}:{ev[0]}->{nxt.state}", f"invalid transition",
                    )
                else:
                    stats.check(
                        ev[0] in ("record_cancel_proof", "record_ledger_refund")
                        and st in ("STORNO_SUBMITTING", "STORNO_UNCERTAIN"),
                        suite1, f"self_step:{cfg_idx}:{st}:{ev[0]}", "unexpected self-loop",
                    )
            # Deadlock-freedom & <=2-step terminal reachability on runtime ExecMachine
            if st in LEAN_TERMINAL_STATES:
                stats.check(not stepped_any, suite1, f"term_dead:{cfg_idx}:{st}", "terminal stepped")
            else:
                stats.check(stepped_any, suite1, f"nonterm_live:{cfg_idx}:{st}", "deadlock")
                reached_term_le2 = False
                for ev1 in event_probes:
                    m1 = _spec_exec_step(m0, ev1)
                    if m1 is None:
                        continue
                    if m1.state in LEAN_TERMINAL_STATES:
                        reached_term_le2 = True
                        break
                    for ev2 in event_probes:
                        m2 = _spec_exec_step(m1, ev2)
                        if m2 is not None and m2.state in LEAN_TERMINAL_STATES:
                            reached_term_le2 = True
                            break
                    if reached_term_le2:
                        break
                stats.check(reached_term_le2, suite1, f"term_le2:{cfg_idx}:{st}", "cannot reach terminal in <=2")

    stats.record_suite(suite1, s1_seqs, s1_trans, stats.assertions - a0, div0)

    # --- Suite 2: R16 storno ordering & fail-closed window boundaries ---
    suite2 = "spec_2_storno_ordering_adversarial"
    a0, div0 = stats.assertions, len(stats.divergences)
    s2_seqs, s2_trans = 0, 0

    all_books = [
        "FortunaSK", "NikeSK", "Tipos", "MonacoBetSK", "TipsportSK",
        "Synottip", "Stake", "UnknownA", "UnknownB",
    ]
    # Exact rank chain FortunaSK < NikeSK < Tipos < MonacoBetSK < TipsportSK < Synottip < Stake < Unknown
    ordered_all = _spec_select_leg_order([_SpecLeg(b, original_index=i) for i, b in enumerate(reversed(all_books))])
    stats.check(
        [l.book for l in ordered_all] == [
            "FortunaSK", "NikeSK", "Tipos", "MonacoBetSK", "TipsportSK",
            "Synottip", "Stake", "UnknownA", "UnknownB",
        ],
        suite2, "exact_rank_chain", f"got {[l.book for l in ordered_all]}",
    )

    # All 9x9 pairs x 4 activation/live flags (324 pairs x 2 checks = 648 checks)
    for b1 in all_books:
        for b2 in all_books:
            for act1, live1 in ((True, False), (False, False), (True, True), (False, True)):
                s2_seqs += 1
                l1 = _SpecLeg(b1, storno_verified=True, storno_activated=act1, is_live=live1, original_index=0)
                l2 = _SpecLeg(b2, storno_verified=True, storno_activated=True, is_live=False, original_index=1)
                res = _spec_select_leg_order([l1, l2])
                any_ver = _spec_leg_verified_online(l1) or _spec_leg_verified_online(l2)
                stats.check(
                    (not any_ver) or _spec_leg_verified_online(res[0]),
                    suite2, f"pair_ver:{b1}/{b2}/{act1}/{live1}", f"first={res[0]}",
                )
                stats.check(
                    (not (_spec_leg_verified_online(l1) and _spec_leg_verified_online(l2)))
                    or (_spec_storno_rule(res[0].book)["rank"] <= _spec_storno_rule(res[1].book)["rank"]),
                    suite2, f"pair_rank:{b1}/{b2}/{act1}/{live1}", f"res={res}",
                )

    # All 4! = 24 permutations across 12 diverse 4-leg baskets (288 checks)
    baskets = [
        [_SpecLeg("Synottip", original_index=0), _SpecLeg("Stake", original_index=1),
         _SpecLeg("FortunaSK", original_index=2), _SpecLeg("UnknownX", original_index=3)],
        [_SpecLeg("TipsportSK", original_index=0), _SpecLeg("MonacoBetSK", original_index=1),
         _SpecLeg("Synottip", original_index=2), _SpecLeg("Stake", original_index=3)],
        [_SpecLeg("FortunaSK", is_live=True, original_index=0), _SpecLeg("Tipos", original_index=1),
         _SpecLeg("Stake", original_index=2), _SpecLeg("Synottip", original_index=3)],
        [_SpecLeg("NikeSK", storno_activated=False, original_index=0), _SpecLeg("TipsportSK", original_index=1),
         _SpecLeg("FortunaSK", storno_verified=False, original_index=2), _SpecLeg("Stake", original_index=3)],
        [_SpecLeg("Tipos", original_index=0), _SpecLeg("NikeSK", original_index=1),
         _SpecLeg("FortunaSK", original_index=2), _SpecLeg("MonacoBetSK", original_index=3)],
        [_SpecLeg("UnknownA", original_index=0), _SpecLeg("UnknownB", original_index=1),
         _SpecLeg("TipsportSK", storno_activated=False, original_index=2), _SpecLeg("MonacoBetSK", original_index=3)],
        [_SpecLeg("Stake", original_index=0), _SpecLeg("Synottip", original_index=1),
         _SpecLeg("Tipos", original_index=2), _SpecLeg("TipsportSK", original_index=3)],
        [_SpecLeg("FortunaSK", storno_activated=False, original_index=0), _SpecLeg("NikeSK", original_index=1),
         _SpecLeg("Tipos", is_live=True, original_index=2), _SpecLeg("UnknownC", original_index=3)],
    ]
    for b_idx, basket in enumerate(baskets):
        for p_idx, perm in enumerate(itertools.permutations(basket)):
            s2_seqs += 1
            ordered = _spec_select_leg_order(list(perm))
            has_ver = any(_spec_leg_verified_online(x) for x in perm)
            stats.check(
                (not has_ver) or _spec_leg_verified_online(ordered[0]),
                suite2, f"perm_list:{b_idx}:{p_idx}", f"first={ordered[0]}",
            )
            if has_ver:
                min_rank = min(_spec_storno_rule(x.book)["rank"] for x in perm if _spec_leg_verified_online(x))
                stats.check(
                    _spec_storno_rule(ordered[0].book)["rank"] == min_rank,
                    suite2, f"perm_min_rank:{b_idx}:{p_idx}", f"first={ordered[0]} min={min_rank}",
                )

    # Exhaustive storno window boundary matrix (9 books x 6 elapsed x 2 live x 2 activated x 2 margins = 432 checks)
    for b in all_books:
        rule = _spec_storno_rule(b)
        for elapsed in (0, 29, 30, 60, 300, 600):
            for is_live in (False, True):
                for activated in (True, False):
                    for margin in (0, 5):
                        s2_seqs += 1
                        ok = _spec_window_eligible(
                            b, 1000, 1000 + elapsed, 5000,
                            is_live=is_live, storno_activated=activated, safety_margin=margin,
                        )
                        if is_live or not activated or not _spec_rule_verified_online(rule):
                            stats.check(not ok, suite2, f"win_fail_closed:{b}:{elapsed}:{is_live}:{activated}:{margin}", f"got {ok}")
                        else:
                            win = rule["window_sec"] if rule["window_sec"] is not None else rule["min_window_sec"]
                            expected = (win - elapsed) >= margin
                            stats.check(ok == expected, suite2, f"win_exact:{b}:{elapsed}:{margin}", f"got {ok} exp {expected}")

    for book, elapsed, ticket, margin, expected in _WINDOW_BOUNDARIES:
        s2_seqs += 1
        ok = _spec_window_eligible(book, 0, elapsed, 5000, ticket_deadline_at=ticket, safety_margin=margin)
        stats.check(ok == expected, suite2, f"ticket:{book}:{elapsed}:{ticket}:{margin}", "window mismatch")
    stats.record_suite(suite2, s2_seqs, s2_trans, stats.assertions - a0, div0)

    # --- Suite 3: Dual-proof refund attacks & valid cross-product ---
    suite3 = "spec_3_dual_proof_refund_attacks"
    a0, div0 = stats.assertions, len(stats.divergences)
    s3_seqs, s3_trans = 0, 0

    for st_src, ev_kind in (("STORNO_SUBMITTING", "confirm_storno"), ("STORNO_UNCERTAIN", "reconcile_storno_confirm")):
        base_m = _SpecMachine(
            state=st_src, leg1_book="FortunaSK", leg2_book="Synottip",
            planned_leg1_cents=1000, leg1_ticket_id=77, leg1_accepted_cents=1000, leg1_accepted_at=200,
        )
        cp_ok = _SpecCancelProof(77, "FortunaSK", 9001, 205, "provider_cancellation_receipt")
        lr_ok = _SpecLedgerRefund(77, "FortunaSK", 9002, 1000, 206, "EUR", "ledger_refund")
        bd_ok = _SpecBalanceDelta("FortunaSK", 1000, 206, 77)

        # Attack batch: balance delta alone, single proof + balance delta, spoofed labels, recycled ref, field mismatches
        attacks: list[tuple[str, _SpecCancelProof | None, _SpecLedgerRefund | None, _SpecBalanceDelta | None]] = [
            ("bd_only", None, None, bd_ok),
            ("cp_only_plus_bd", cp_ok, None, bd_ok),
            ("lr_only_plus_bd", None, lr_ok, bd_ok),
            ("none_none", None, None, None),
            ("recycled_ref", cp_ok, replace(lr_ok, ledger_entry_id=cp_ok.cancel_ref), bd_ok),
            ("cp_spoof_bd_label", replace(cp_ok, evidence_type="balance_delta"), lr_ok, bd_ok),
            ("cp_unrecognized", replace(cp_ok, evidence_type="screenshot_unverified"), lr_ok, None),
            ("lr_spoof_bd_label", cp_ok, replace(lr_ok, source="balance_delta"), bd_ok),
            ("lr_unrecognized", cp_ok, replace(lr_ok, source="wallet_guess"), None),
            ("cp_wrong_ticket", replace(cp_ok, ticket_id=78), lr_ok, None),
            ("lr_wrong_ticket", cp_ok, replace(lr_ok, ticket_id=78), None),
            ("cp_wrong_book", replace(cp_ok, book="NikeSK"), lr_ok, None),
            ("lr_wrong_book", cp_ok, replace(lr_ok, book="NikeSK"), None),
            ("lr_wrong_amount", cp_ok, replace(lr_ok, refunded_cents=999), None),
            ("lr_zero_amount", cp_ok, replace(lr_ok, refunded_cents=0), None),
            ("lr_non_eur", cp_ok, replace(lr_ok, currency="USD"), None),
            ("cp_before_accept", replace(cp_ok, cancelled_at=199), lr_ok, None),
            ("lr_before_accept", cp_ok, replace(lr_ok, confirmed_at=199), None),
            ("cp_zero_ref", replace(cp_ok, cancel_ref=0), lr_ok, None),
            ("lr_zero_entry", cp_ok, replace(lr_ok, ledger_entry_id=0), None),
        ]
        for label, cpa, lra, bda in attacks:
            s3_seqs += 1
            nxt = _spec_exec_step(base_m, (ev_kind, cpa, lra, bda))
            stats.check(nxt is None, suite3, f"attack:{st_src}:{label}", f"unexpectedly accepted: {nxt}")
            # Also verify conflicting pre-stored proof rejection
            if cpa is not None and lra is not None:
                m_pre = replace(base_m, cancel_proof=replace(cp_ok, cancel_ref=9999))
                nxt_conf = _spec_exec_step(m_pre, (ev_kind, cp_ok, lr_ok, None))
                stats.check(nxt_conf is None, suite3, f"conflict_stored:{st_src}:{label}", f"got {nxt_conf}")

        # Full 5x5 valid allowlist cross-product (atomic + split record-then-confirm = 100 checks per state)
        for c_src in sorted(_SPEC_CANCEL_EVIDENCE_ALLOWLIST):
            for l_src in sorted(_SPEC_LEDGER_REFUND_ALLOWLIST):
                s3_seqs += 1
                cp_v = _SpecCancelProof(77, "FortunaSK", 3001, 210, c_src)
                lr_v = _SpecLedgerRefund(77, "FortunaSK", 4001, 1000, 211, "EUR", l_src)
                nxt_atomic = _spec_exec_step(base_m, (ev_kind, cp_v, lr_v, None))
                s3_trans += 1
                stats.check(
                    nxt_atomic is not None and nxt_atomic.state == "STORNO_CONFIRMED" and _spec_dual_proof_inv(nxt_atomic),
                    suite3, f"valid_atomic:{st_src}:{c_src}:{l_src}", f"got {nxt_atomic}",
                )
                m_c = _spec_exec_step(base_m, ("record_cancel_proof", cp_v))
                m_cl = _spec_exec_step(m_c, ("record_ledger_refund", lr_v)) if m_c is not None else None
                m_fin = _spec_exec_step(m_cl, (ev_kind, None, None, None)) if m_cl is not None else None
                s3_trans += 3
                stats.check(
                    m_c is not None and m_c.state == st_src
                    and m_cl is not None and m_cl.state == st_src
                    and m_fin is not None and m_fin.state == "STORNO_CONFIRMED"
                    and _spec_dual_proof_inv(m_fin),
                    suite3, f"valid_split:{st_src}:{c_src}:{l_src}", f"got {m_fin}",
                )

    stats.record_suite(suite3, s3_seqs, s3_trans, stats.assertions - a0, div0)

    # --- Suite 4: Strict no-retry & no-backtrack from all 3 *_UNCERTAIN states ---
    suite4 = "spec_4_uncertain_no_retry_attacks"
    a0, div0 = stats.assertions, len(stats.divergences)
    s4_seqs, s4_trans = 0, 0

    forbidden_from_uncertain = [
        ("retry_leg1",),
        ("retry_leg2",),
        ("retry_storno",),
        ("begin_leg1_submit", True, True),
        ("begin_leg1_submit", False, False),
        ("begin_leg2_submit", True),
        ("begin_leg2_submit", False),
        ("begin_storno", True),
        ("begin_storno", False),
        ("enter_leg2_recalc", 1000, False),
        ("abort",),
        ("confirm_leg1", 101, 100),
        ("cap_leg1", 101, 500, 100),
        ("reject_leg1",),
        ("confirm_leg2", True),
        ("reject_leg2",),
        ("confirm_storno", valid_cp, valid_lr, None),
    ]
    backtrack_targets = {"PLANNED", "LEG1_SUBMITTING", "LEG2_RECALC", "LEG2_SUBMITTING", "STORNO_SUBMITTING"}

    for unc in sorted(LEAN_UNCERTAIN_STATES):
        m_unc = _SpecMachine(
            state=unc, leg1_book="FortunaSK", leg2_book="Synottip",
            planned_leg1_cents=1000, leg1_ticket_id=101, leg1_accepted_cents=1000, leg1_accepted_at=100,
            leg1_submit_count=1,
            leg2_submit_count=1 if unc in ("LEG2_UNCERTAIN", "STORNO_UNCERTAIN") else 0,
            storno_submit_count=1 if unc == "STORNO_UNCERTAIN" else 0,
        )
        for ev in forbidden_from_uncertain:
            s4_seqs += 1
            nxt = _spec_exec_step(m_unc, ev)
            stats.check(nxt is None, suite4, f"forbid:{unc}:{ev[0]}", f"got {nxt}")
        # Provider-proof required on every uncertain reconcile
        for ev_no_proof in (
            ("reconcile_leg1_confirmed", False, 101, 100),
            ("reconcile_leg1_capped", False, 101, 500, 100),
            ("reconcile_leg1_rejected", False),
            ("reconcile_leg2_confirmed", False, True),
            ("reconcile_leg2_rejected", False),
            ("reconcile_storno_confirm", valid_cp, None, bd_sig),
            ("reconcile_storno_confirm", None, valid_lr, bd_sig),
        ):
            s4_seqs += 1
            stats.check(_spec_exec_step(m_unc, ev_no_proof) is None, suite4, f"proof_req:{unc}:{ev_no_proof[0]}", "accepted without proof")
        # Check every allowed outgoing state from uncertain never backtracks
        for dst in LEAN_16_STATES:
            if dst in LEAN_ALLOWED_TRANSITIONS[unc]:
                stats.check(dst not in backtrack_targets, suite4, f"no_backtrack:{unc}->{dst}", "backtracked")
        # Manual escape always available
        esc = _spec_exec_step(m_unc, ("escalate_to_manual",))
        s4_trans += 1
        stats.check(esc is not None and esc.state == "MANUAL_INTERVENTION_REQUIRED", suite4, f"manual_esc:{unc}", f"got {esc}")

    # 150 seeded full traces proving submitCountInv (<=1 submit per phase)
    rng4 = random.Random(20261215)
    for tr_idx in range(150):
        s4_seqs += 1
        m = _SpecMachine(state="PLANNED", leg1_book="FortunaSK", leg2_book="Synottip", planned_leg1_cents=1000)
        for _ in range(25):
            if m.state in LEAN_TERMINAL_STATES:
                break
            cands = [ev for ev in event_probes if _spec_exec_step(m, ev) is not None]
            ev = rng4.choice(cands)
            m = _spec_exec_step(m, ev)  # type: ignore[assignment]
            s4_trans += 1
            if not _spec_submit_count_inv(m):
                break
        stats.check(_spec_submit_count_inv(m) and _spec_dual_proof_inv(m), suite4, f"trace_submit_inv:{tr_idx}", f"m={m}")

    stats.record_suite(suite4, s4_seqs, s4_trans, stats.assertions - a0, div0)

    # --- Suite 5: Crash/restart journal idempotency & prefix replay fuzzing ---
    suite5 = "spec_5_crash_journal_idempotency_fuzz"
    a0, div0 = stats.assertions, len(stats.divergences)
    s5_seqs, s5_trans = 0, 0

    rng5 = random.Random(190016)
    for seed_idx in range(300):
        s5_seqs += 1
        j = _SpecJournal(
            machine=_SpecMachine(state="PLANNED", leg1_book="FortunaSK", leg2_book="Synottip", planned_leg1_cents=1000),
            entries=(),
        )
        step_n = 0
        while j.machine.state not in LEAN_TERMINAL_STATES and step_n < 18:
            cands = [ev for ev in event_probes if _spec_exec_step(j.machine, ev) is not None]
            ev = rng5.choice(cands)
            cmd_id = f"s{seed_idx}:c{step_n}"
            j_next, outcome = _spec_apply_command(j, cmd_id, ev)
            s5_trans += 1
            stats.check(outcome == "applied", suite5, f"apply:{cmd_id}", f"outcome={outcome}")

            # Immediate duplicate replay -> exact no-op
            j_dup, dup_out = _spec_apply_command(j_next, cmd_id, ev)
            stats.check(dup_out == "replay" and j_dup == j_next, suite5, f"dup:{cmd_id}", f"dup_out={dup_out}")

            # Conflicting payload with same cmd_id -> exact no-op
            alt_ev = ("retry_leg1",) if ev != ("retry_leg1",) else ("abort",)
            j_conf, conf_out = _spec_apply_command(j_next, cmd_id, alt_ev)
            stats.check(conf_out == "conflict" and j_conf == j_next, suite5, f"conf:{cmd_id}", f"conf_out={conf_out}")

            j = j_next
            # Inject crash + multi-pass recover + replay of committed cmd_id
            if rng5.random() < 0.45:
                r1 = _spec_recover_journal(j)
                r2 = _spec_recover_journal(r1)
                r3 = _spec_recover_journal(r2)
                s5_trans += 1
                stats.check(
                    r1 == r2 == r3 and _spec_submit_count_inv(r1.machine) and _spec_dual_proof_inv(r1.machine),
                    suite5, f"recover_idem:{cmd_id}", f"r1={r1.machine.state} r2={r2.machine.state}",
                )
                r_rep, rep_out = _spec_apply_command(r1, cmd_id, ev)
                stats.check(rep_out == "replay" and r_rep == r1, suite5, f"post_crash_replay:{cmd_id}", f"out={rep_out}")
                j = r1
            step_n += 1

        # Prefix replay of entire committed log is a pure no-op
        j_pref = j
        for prev_id, prev_ev in j.entries:
            j_pref, p_out = _spec_apply_command(j_pref, prev_id, prev_ev)
            if p_out != "replay":
                break
        stats.check(j_pref == j, suite5, f"prefix_replay_noop:{seed_idx}", "prefix replay mutated journal")

        # Terminal absorption under recover + arbitrary commands
        if j.machine.state in LEAN_TERMINAL_STATES:
            j_term = _spec_recover_journal(j)
            j_term2, _ = _spec_apply_command(j_term, f"s{seed_idx}:post_term", ("begin_leg1_submit", True, True))
            stats.check(
                j_term == j and j_term2 == j and _spec_submit_count_inv(j.machine) and _spec_dual_proof_inv(j.machine),
                suite5, f"term_absorb:{seed_idx}", f"state={j.machine.state}",
            )

    stats.record_suite(suite5, s5_seqs, s5_trans, stats.assertions - a0, div0)

    r35_path = Path(__file__).resolve().parent / "verify_pilot_r35.py"
    if r35_path.is_file():
        _load_r35_verifier().run_spec_only_r35_suites(stats)

    v2_path = Path(__file__).resolve().parent / "verify_pilot_v2.py"
    if v2_path.is_file():
        _load_v2_verifier().run_spec_only_v2_suites(stats)


def _load_r35_verifier():
    verify_dir = str(Path(__file__).resolve().parent)
    if verify_dir not in sys.path:
        sys.path.insert(0, verify_dir)
    import verify_pilot_r35

    return verify_pilot_r35


def _load_v2_verifier():
    verify_dir = str(Path(__file__).resolve().parent)
    if verify_dir not in sys.path:
        sys.path.insert(0, verify_dir)
    import verify_pilot_v2

    return verify_pilot_v2


# The raw R16 window includes its endpoint and uses a ticket in preference
# to the default. Neither fact permits an intent with expired protection.
_WINDOW_BOUNDARIES = (
    ("Tipos", 60, None, 0, True), ("Tipos", 61, None, 0, False),
    ("Tipos", 61, 90, 0, True), ("Tipos", 31, 30, 0, False),
    ("NikeSK", 55, 60, 5, True), ("NikeSK", 56, 60, 5, False),
    ("FortunaSK", 61, 60, 0, False), ("FortunaSK", 600, None, 0, True),
)


def verify_protected_hedge(ex: Any, stats: VerifierStats) -> None:
    """Direct runtime vs fallback; real journal transitions, no adapters."""
    from surebet.execution.pilot_contracts import is_dry_only_pair
    from surebet.execution.pilot_engine import plan_live_legs

    suite = "protected_hedge"
    start, divs = stats.assertions, len(stats.divergences)
    seqs = transitions = 0
    for book, elapsed, ticket, margin, expected in _WINDOW_BOUNDARIES:
        seqs += 1
        raw = ex.evaluate_storno_window(book, 0, elapsed, event_start_at=5000, storno_activated=True,
                                        ticket_deadline_at=ticket, safety_margin_sec=margin)
        spec = _spec_window_eligible(book, 0, elapsed, 5000, ticket_deadline_at=ticket, safety_margin=margin)
        stats.check(spec == raw.eligible == expected, suite, f"raw:{book}:{elapsed}:{ticket}:{margin}",
                    "raw window / fallback mismatch")

    accepted = T0 + 2
    for book, hard in (("FortunaSK", 600), ("NikeSK", 300), ("Tipos", 60)):
        # Direct journal intents probe the window in both directions. The pilot's
        # additional manual-only reversal rule is checked separately below.
        other = "Tipos" if book != "Tipos" else "NikeSK"
        cases = [
            # elapsed, plan deadline, receipt deadline, activated, hedge, cancel a second later
            (hard, None, None, True, False, False),
            (hard + 1, None, hard + 30, True, False, False),
            (3, 3, 20, True, False, False),
            (3, 20, 3, True, False, False),
            (3, None, None, False, False, False),
            (3, None, 4, True, True, False),
            (3, None, 5, True, True, True),
        ]
        for elapsed, plan, receipt, active, hedge, cancel in cases:
            seqs += 1
            eid = f"deadline-{seqs}"
            t = accepted + elapsed
            legs = _make_arb_legs(ex, book1=book, book2=other,
                                  l1_kwargs={"ticket_storno_deadline_at": accepted + plan if plan else None},
                                  l2_kwargs={"storno_verified": False})
            with _tmp_dir() as tmp:
                path = Path(tmp) / "window.db"
                with ex.ExecutionJournal(path) as journal:
                    sm, _ = _reach_state(ex, journal, eid, "LEG2_RECALC", legs=legs[::-1])
                    result = sm.evaluate_and_begin_leg2_submit(
                        "hedge", t, leg2_quote=_fresh_leg2_quote(ex, sm, t), storno_activated=active,
                        ticket_storno_deadline_at=accepted + receipt if receipt else None)
                    transitions += 5
                    stats.check(sm.leg1.bookmaker == book and result.external_submit_allowed is hedge
                                and result.state.value == ("LEG2_SUBMITTING" if hedge else "LEG2_REJECTED_STORNO_NEEDED"),
                                suite, eid, "wrong protection at hedge")
                    if result.external_submit_allowed:
                        sm.reject_leg2("reject", t, reason="synthetic")
                        transitions += 1
                with ex.ExecutionJournal(path) as journal:
                    sm = ex.ExecutionStateMachine(journal, eid)
                    # A later override after reopening cannot restore lost protection.
                    out = sm.begin_storno("cancel", t + 1, ticket_deadline_at=t + 30, storno_activated=True)
                    replay = sm.begin_storno("cancel", t + 1, ticket_deadline_at=t + 30, storno_activated=True)
                    transitions += 1
                    stats.check(out.external_submit_allowed is cancel and out.state.value == (
                        "STORNO_SUBMITTING" if cancel else "MANUAL_INTERVENTION_REQUIRED"),
                        suite, f"cancel:{eid}", "lost receipt or accepted an expired window")
                    stats.check(replay.replayed and not replay.external_submit_allowed and replay.seq == out.seq,
                                suite, f"replay:{eid}", "replay rearmed a cancellation")
                    journal.verify_execution_integrity(eid)

    with _tmp_dir() as tmp, ex.ExecutionJournal(Path(tmp) / "identity.db") as journal:
        # Expiry alone changes the time-aware plan, not the static R16 ranking.
        # The pilot refuses that mismatch; a direct plan must abort with no intent.
        for book, reverse in itertools.product(("FortunaSK", "NikeSK"), (False, True)):
            seqs += 1
            eid = f"order-{seqs}"
            preferred, tipos = _make_arb_legs(
                ex, book1=book, book2="Tipos", l1_kwargs={"ticket_storno_deadline_at": T0})
            candidate = plan_live_legs((tipos, preferred) if reverse else (preferred, tipos), now_ts=T0)
            stats.check(candidate == (tipos, preferred) and ex.select_leg_order(candidate)[0].original_index == 1,
                        suite, eid, "expired candidate must hit the pilot order mismatch guard")
            sm, _ = _reach_state(ex, journal, eid, "PLANNED", legs=candidate)
            out = sm.begin_leg1_submit(eid + ":begin", T0, active_holds=())
            transitions += 2
            stats.check(sm.leg1.bookmaker == book and out.state == ex.ExecutionState.ABORTED
                        and not journal.list_intents(eid), suite, eid, "expired direction opened exposure")
        for book, side, field in itertools.product(
            ("FortunaSK", "NikeSK"), (0, 1), ("fixture", "market_id", "selection_id", "outcome", "event_start_at"),
        ):
            seqs += 1
            eid = f"missing-{seqs}"
            legs = list(_make_arb_legs(ex, book1=book, book2="Tipos"))
            legs[side] = replace(legs[side], **{field: None if field == "event_start_at" else " "})
            sm, _ = _reach_state(ex, journal, eid, "PLANNED", legs=tuple(legs))
            out = sm.begin_leg1_submit(eid + ":begin", T0 + 1, active_holds=())
            transitions += 2
            stats.check(out.state == ex.ExecutionState.ABORTED and not journal.list_intents(eid),
                        suite, f"{eid}:{field}", "opened exposure without a complete pair")
        for book, bad in itertools.product(("FortunaSK", "NikeSK", "Tipos"), (
            {"ticket_storno_deadline_at": T0 + 1}, {"storno_activated": "false"}, {"storno_verified": "false"},
        )):
            seqs += 1
            eid = f"expired-{seqs}"
            legs = _make_arb_legs(ex, book1=book, book2="Tipos" if book != "Tipos" else "NikeSK",
                                  l1_kwargs=bad,
                                  l2_kwargs={"storno_verified": False})
            sm, _ = _reach_state(ex, journal, eid, "PLANNED", legs=legs)
            out = sm.begin_leg1_submit(eid + ":begin", T0 + 1, active_holds=())
            transitions += 2
            stats.check(out.state == ex.ExecutionState.ABORTED and not journal.list_intents(eid),
                        suite, eid, "opened exposure with expired or invalid protection")
        for book, (observed, elapsed, allowed) in itertools.product(("FortunaSK", "NikeSK"), (
            (-1, 2, False), (3, 2, False), (0, 14.999, True), (0, 15, False),
        )):
            seqs += 1
            eid = f"fresh-{seqs}"
            legs = _make_arb_legs(ex, book1=book, book2="Tipos")
            sm, _ = _reach_state(ex, journal, eid, "LEG2_RECALC", legs=legs)
            quote = replace(sm.leg2, confirmed_at=accepted + observed)
            out = sm.evaluate_and_begin_leg2_submit(eid + ":begin", accepted + elapsed, leg2_quote=quote)
            transitions += 5
            stats.check(out.external_submit_allowed is allowed and out.state.value == (
                "LEG2_SUBMITTING" if allowed else "LEG2_REJECTED_STORNO_NEEDED"),
                suite, eid, "must require a fresh post-acceptance quote")
            if out.external_submit_allowed:
                sm.reject_leg2(eid + ":reject", accepted + elapsed, reason="synthetic")
                # Apply the pilot's manual-only reversal rule while time remains.
                pair = (sm.leg1.bookmaker, sm.leg2.bookmaker)
                reversal = sm.begin_storno(eid + ":manual", accepted + elapsed,
                                           storno_activated=not is_dry_only_pair(pair))
                transitions += 2
                stats.check(reversal.state == ex.ExecutionState.MANUAL_INTERVENTION_REQUIRED
                            and not reversal.external_submit_allowed and len(journal.list_intents(eid)) == 2,
                            suite, eid, "manual-only reversal created a cancellation intent")
        for book, at_recalc, field, value in itertools.product(
            ("FortunaSK", "NikeSK"), (True, False),
            ("fixture", "market_id", "selection_id", "outcome"), ("", "other"),
        ):
            seqs += 1
            eid = f"identity-{seqs}"
            legs = _make_arb_legs(ex, book1=book, book2="Tipos")
            sm, _ = _reach_state(ex, journal, eid, "LEG1_CONFIRMED" if at_recalc else "LEG2_RECALC", legs=legs)
            quote = replace(_fresh_leg2_quote(ex, sm, T0 + 4), **{field: value})
            step = sm.enter_leg2_recalc if at_recalc else sm.evaluate_and_begin_leg2_submit
            out = step(eid + ":change", T0 + 4, leg2_quote=quote)
            transitions += 4 if at_recalc else 5
            stats.check(out.state == ex.ExecutionState.LEG2_REJECTED_STORNO_NEEDED
                        and not out.external_submit_allowed and len(journal.list_intents(eid)) == 1,
                        suite, f"{eid}:{field}", "changed or missing native identity passed")
    stats.record_suite(suite, seqs, transitions, stats.assertions - start, divs)


def verify_recovered_protection(ex: Any, stats: VerifierStats) -> None:
    """Exercise both execStep intent branches after losing the original fill transaction."""
    suite = "recovered_protection"
    start, divs = stats.assertions, len(stats.divergences)
    sequences = transitions = 0
    accepted, queried = T0 + 2, T0 + 5

    def interrupt(stage: str) -> None:
        if stage == "before_commit":
            raise _InjectedCrash(stage)

    for (book, window), capped, hedge, case in itertools.product(
        (("Tipos", 60), ("TipsportSK", 30)), (False, True), (False, True),
        ("plain", "inactive", "rollback", "prepared", "ticket", "open", "endpoint", "shorter_hint"),
    ):
        sequences += 1
        eid = f"{book}-{capped}-{hedge}-{case}"
        prepared = accepted + (6 if case == "prepared" else 120)
        reported = accepted + (6 if case == "ticket" else 120)
        now = {"rollback": queried - 1, "open": accepted + window - 1,
               "endpoint": accepted + window}.get(case, accepted + 6)
        expected = case in ("open", "shorter_hint")
        hint = accepted + 7 if case == "shorter_hint" else T0 + 240
        with _tmp_dir() as tmp:
            path = Path(tmp) / "restart.db"
            with ex.ExecutionJournal(path) as journal:
                sm, _ = _reach_state(ex, journal, eid, "PLANNED", legs=_make_arb_legs(ex, book1=book))
                sm.begin_leg1_submit("begin", T0 + 1, prepared_deadline_at=prepared)
                terms = dict(accepted_cents=sm.runtime["planned_leg1_cents"] - int(capped),
                             accepted_at=accepted, accepted_odds="2.10")
                try:
                    (sm.cap_leg1 if capped else sm.confirm_leg1)(
                        "accept", accepted, ticket_id="t", **terms, crash_hook=interrupt)
                except _InjectedCrash:
                    pass
                else:
                    stats.diverge(suite, eid, "missed fill crash")
            with ex.ExecutionJournal(path) as journal:
                sm, _ = ex.ExecutionStateMachine.recover(journal, eid, now_ts=queried)
                stats.check(sm.state == ex.ExecutionState.LEG1_UNCERTAIN, suite, eid, "lost fill not uncertain")
                proof = ex.ProviderOutcomeProof(book, "query", queried, ticket_id="t")
                if case != "plain":
                    proof = ex.Leg1ReceiptProof(
                        book, "query", queried, ticket_id="t", intent_id=eid + ":LEG1", accepted_at=accepted,
                        fixture="fx-1", market_id="m-1", selection_id="s-1", outcome="home",
                        storno_activated=case != "inactive", ticket_storno_deadline_at=reported)
                sm.reconcile_leg1("query", queried, outcome="capped" if capped else "confirmed",
                                  proof=proof, **terms, storno_activated=True, ticket_storno_deadline_at=T0 + 240)
            with ex.ExecutionJournal(path) as journal:
                sm = ex.ExecutionStateMachine(journal, eid)
                stats.check(sm.runtime["leg1_storno_activated"] is (case not in ("plain", "inactive")),
                            suite, eid, "revoked or unsupported protection restored")
                if hedge:
                    quote = _fresh_leg2_quote(ex, sm, now)
                    sm.enter_leg2_recalc("recalc", now, leg2_quote=quote)
                    out = sm.evaluate_and_begin_leg2_submit("hedge", now, leg2_quote=quote, storno_activated=True,
                                                            ticket_storno_deadline_at=hint)
                else:
                    sm.fail_leg2_prepare("reject", now)
                    out = sm.begin_storno("cancel", now, storno_activated=True, ticket_deadline_at=hint)
                    if expected:
                        stats.check(out.details.get("ticket_storno_deadline_at") == min(accepted + window, hint),
                                    suite, eid, "cancellation lost its effective deadline at dispatch")
                stats.check(out.external_submit_allowed is expected and len(journal.list_intents(eid)) == 1 + expected,
                            suite, eid, "intent disagrees with bound receipt and original window")
                transitions += len(journal.list_entries(eid))
                journal.verify_execution_integrity(eid)
    stats.record_suite(suite, sequences, transitions, stats.assertions - start, divs)


def verify_submission_proofs(ex: Any, stats: VerifierStats) -> None:
    """Exercise the structured answer predicates, including the no-ticket rejection case."""
    suite = "bound_submission_proofs"
    start, divs = stats.assertions, len(stats.divergences)
    sequences = transitions = 0
    with ex.ExecutionJournal(":memory:") as journal:
        for phase, outcome in ((1, "rejected"), (2, "rejected"), (2, "confirmed")):
            for case in ("valid", "absent", "plain", "wrong_kind", "intent", "ticket", "fixture", "market_id",
                         "selection_id", "outcome", "bookmaker", "early", "future", "accepted_at", "amount", "odds"):
                sequences += 1
                eid = f"{phase}-{outcome}-{case}"
                sm, _ = _reach_state(ex, journal, eid, f"LEG{phase}_UNCERTAIN")
                reconcile = sm.reconcile_leg1 if phase == 1 else sm.reconcile_leg2
                filled = outcome == "confirmed"
                terms = dict(ticket_id="ticket", accepted_at=T0+5, accepted_cents=sm.runtime["leg2_recalc_cents"],
                             accepted_odds="2.10") if filled else {}
                proof = _submission(ex, sm, phase, "receipt", T0+6, **terms)
                changes = {
                    "wrong_kind": {"evidence_type": "provider_rejection_receipt" if filled else "provider_receipt"},
                    "intent": {"intent_id": "unrelated"}, "ticket": {"ticket_id": "different"},
                    "bookmaker": {"bookmaker": "Tipos"}, "early": {"observed_at": T0},
                    "future": {"observed_at": T0+8}, "accepted_at": {"accepted_at": T0+3},
                    "amount": {"accepted_cents": 1}, "odds": {"accepted_odds": "1.01"},
                }
                if case == "absent":
                    proof = None
                elif case == "plain":
                    proof = ex.ProviderOutcomeProof(proof.bookmaker, "receipt", T0+6, ticket_id=proof.ticket_id)
                elif case != "valid":
                    proof = replace(proof, **changes.get(case, {case: "foreign"}))
                try:
                    reconcile("query:" + eid, T0+7, outcome=outcome, proof=proof, **terms)
                except ex.ExecutionError:
                    stats.check(sm.state.value == f"LEG{phase}_UNCERTAIN", suite, eid, "unbound response committed")
                    reconcile("manual:" + eid, T0+7, outcome="manual")
                expected = "MANUAL_INTERVENTION_REQUIRED"
                if case == "valid":
                    expected = "HEDGED" if filled else ("LEG1_REJECTED" if phase == 1 else "LEG2_REJECTED_STORNO_NEEDED")
                stats.check(sm.state.value == expected, suite, eid, "wrong financial disposition")
                stats.check(len(journal.list_intents(eid)) == phase, suite, eid, "unexpected new intent")
                journal.verify_execution_integrity(eid)
                transitions += len(journal.list_entries(eid))
    stats.record_suite(suite, sequences, transitions, stats.assertions - start, divs)


def verify_recorded_expiry(ex: Any, stats: VerifierStats) -> None:
    suite = "recorded_expiry"
    start, divs = stats.assertions, len(stats.divergences)
    sequences = transitions = 0
    with ex.ExecutionJournal(":memory:") as journal:
        eid = "planned-expiry"
        sm = ex.ExecutionStateMachine.plan(journal, "plan", eid, now_ts=T0+13, detected_at=T0-1,
            legs=_make_arb_legs(ex, l1_kwargs={"ticket_storno_deadline_at": T0+12}), anchor_euros=10)
        out = sm.begin_leg1_submit("begin", T0+4)
        stats.check(not out.external_submit_allowed and out.state == ex.ExecutionState.ABORTED
                    and not journal.list_intents(eid), suite, eid, "rollback reopened first submit")
        journal.verify_execution_integrity(eid)
        sequences += 1
        transitions += len(journal.list_entries(eid))
    for book, queried, point in itertools.product(
            ("FortunaSK", "Tipos", "TipsportSK"), (True, False), ("recalc", "refused", "earlier")):
        sequences += 1
        eid = f"{book}-{queried}-{point}"
        with _tmp_dir() as tmp:
            db = Path(tmp) / "clock.db"
            with ex.ExecutionJournal(db) as journal:
                sm, _ = _reach_state(ex, journal, eid, "LEG1_UNCERTAIN" if queried else "LEG1_SUBMITTING",
                                     legs=_make_arb_legs(ex, book1=book))
                terms = dict(accepted_at=T0+2, accepted_odds="2.10", accepted_cents=sm.runtime["planned_leg1_cents"])
                protection = dict(storno_activated=True, ticket_storno_deadline_at=T0+12)
                if queried:
                    proof = ex.Leg1ReceiptProof(book, "receipt", T0+3, ticket_id="t", intent_id=eid+":LEG1",
                        fixture="fx-1", market_id="m-1", selection_id="s-1", outcome="home", accepted_at=T0+2, **protection)
                    sm.reconcile_leg1("query", T0+3, outcome="confirmed", proof=proof, **terms)
                else:
                    sm.confirm_leg1("fill", T0+2, ticket_id="t", **terms, **protection)
                at = T0 + (12 if point == "refused" else 13)
                quote = _fresh_leg2_quote(ex, sm, at)
                sm.enter_leg2_recalc("recalc", at, leg2_quote=quote)
                if point == "refused":
                    sm.evaluate_and_begin_leg2_submit("hedge", at, leg2_quote=quote)
                    stats.check("storno_window_expired" in sm.runtime["leg2_reject_reasons"], suite, eid, "expiry missing")
                if point == "earlier":
                    sm.fail_leg2_prepare("failed", T0+3)
            if point == "recalc":
                with ex.ExecutionJournal(db) as journal:
                    sm, _ = ex.ExecutionStateMachine.recover(journal, eid, now_ts=T0+4)
                    fresh = _fresh_leg2_quote(ex, sm, T0+4)
                    out = sm.evaluate_and_begin_leg2_submit("hedge", T0+4, leg2_quote=fresh)
                    stats.check(not out.external_submit_allowed and out.state == ex.ExecutionState.LEG2_REJECTED_STORNO_NEEDED,
                                suite, eid, "clock rollback reopened hedge")
            with ex.ExecutionJournal(db) as journal:
                sm, _ = ex.ExecutionStateMachine.recover(journal, eid, now_ts=T0+4)
                out = sm.begin_storno("cancel", T0+4)
                stats.check(not out.external_submit_allowed and out.state == ex.ExecutionState.MANUAL_INTERVENTION_REQUIRED,
                            suite, eid, "clock rollback reopened protection")
                stats.check(len(journal.list_intents(eid)) == 1, suite, eid, "unexpected new intent")
                journal.verify_execution_integrity(eid)
                transitions += len(journal.list_entries(eid))
    stats.record_suite(suite, sequences, transitions, stats.assertions - start, divs)


def verify_pilot_stakes(ex: Any, stats: VerifierStats) -> None:
    """WholeEuroAlloc.pilotHedge and the pilot refinement of beginLeg2Submit."""
    from fractions import Fraction
    from surebet.execution.live_policy import fixed_hedge_cents
    from surebet.execution.tests_live_settlement import lab_plan, lab_rules, lab_semantics

    suite = "pilot_stakes"
    start, divs = stats.assertions, len(stats.divergences)
    sequences = transitions = 0
    # Independent cent-floor oracle. Check both rankings on the *same* grid,
    # including no fit, non-euro caps and the exact boundary of eligibility.
    for (first, a, b, total), right, bp in itertools.product((
        (200, "3.04", "1.69", 600), (500, "3.028", "1.572", 1500),
        (500, "3.08", "1.60", 1500), (700, "2.10", "2.40", 1400),
        (400, "6.31", "1.212", 2500), (100, "3.01", "2.009999995", 4500),
        (200, "6.13", "1.25", 1500), (700, "2.10", "1.80", 1400),
    ), (0, 99, 299, 300, 599, 600, 899, 900, 999, 1000, 4500), (100, 133, 134, 140, 141, 225)):
        eid = f"{first}:{a}/{b}:{right}:{bp}"
        cap = ex.CapSpec(right // 100, total, total // 100)
        grid = {k: min(first * Fraction(a) // 1, k * Fraction(b) // 1) - first - k
                for k in range(100, min(total - first, right) + 1, 100)}
        expected = max((k for k, net in grid.items() if 10000 * net >= bp * (first + k)),
                       key=lambda k: (Fraction(grid[k], first + k), grid[k]), default=0)
        got = fixed_hedge_cents(first, a, b, cap, bp)
        stats.check(got == expected, suite, eid, f"pilot {got} != {expected}")
        left, generic = ex.fit_fixed(0, first, (a, b), cap)
        stats.check(left == first and (grid.get(generic) == max(grid.values()) if grid else generic == 0),
                    suite, eid, "general minimax changed")

    for (a, b, limit, bp, first, planned, accepted, fresh, second), case in itertools.product((
        ("3.04", "1.69", 600, 140, 200, 300, "3.04", "1.69", 300),
        ("3.03", "1.69", 600, 140, 200, 300, "3.04", "1.692", 300),
        ("3.027", "1.572", 1500, 100, 500, 900, "3.028", "1.572", 900),
        ("2.10", "2.10", 1400, 100, 700, 700, "2.10", "2.40", 600),
    ), ("valid", "stale", "early", "lower_cap", "wrong_selection", "drift", "partial")):
        sequences += 1
        eid = f"pilot-{sequences}-{case}"
        legs = _make_arb_legs(ex, price1=a, price2=b, l1_kwargs={"outcome": "over", "semantics": lab_semantics()},
                               l2_kwargs={"outcome": "under", "semantics": lab_semantics()})
        with _tmp_dir() as tmp, lab_rules(("FortunaSK", "Synottip")):
            path = Path(tmp) / "pilot.db"
            with ex.ExecutionJournal(path) as journal:
                sm = ex.ExecutionStateMachine.plan(journal, "plan", eid, now_ts=T0, legs=legs,
                    event={"pilot_plan": lab_plan(legs, (first, planned)), "sport": "soccer"},
                    policy=_make_policy(ex, per_arb_cap_cents=limit, per_leg_cap_cents=limit),
                    pilot_stakes_cents=(first, planned), pilot_min_roi_bp=bp)
                out = sm.begin_leg1_submit("begin", T0+1)
                holds = {h.bookmaker: h.stake_cents for h in ex.active_holds_from_journal(journal)}
                stats.check(out.external_submit_allowed and holds == {legs[0].bookmaker: first, legs[1].bookmaker: planned},
                            suite, eid, "reservation differs from approved pair")
                (sm.cap_leg1 if case == "partial" else sm.confirm_leg1)(
                    "fill", T0+2, ticket_id="t", accepted_cents=first - int(case == "partial"),
                    accepted_odds=accepted, accepted_at=T0+2, storno_activated=True)
                quote = replace(_fresh_leg2_quote(ex, sm, T0+4, price=fresh), semantics=lab_semantics())
                sm.enter_leg2_recalc("recalc", T0+4, leg2_quote=quote)
                if case != "partial":
                    holds = [(h.bookmaker, h.stake_cents) for h in ex.active_holds_from_journal(journal)]
                    stats.check(holds == [(legs[1].bookmaker, second)], suite, eid, "incorrect hedge hold")
            with ex.ExecutionJournal(path) as journal:
                sm, _ = ex.ExecutionStateMachine.recover(journal, eid, now_ts=T0+4)
                if case != "partial":
                    if case == "wrong_selection":
                        quote = replace(quote, selection_id="other")
                    if case == "early":
                        quote = replace(quote, confirmed_at=T0+1)
                    if case == "drift":
                        quote = replace(quote, price="4.50")
                    at = T0 + (18 if case == "stale" else 5)
                    args = dict(leg2_quote=quote, daily_turnover_remaining_cents=second-1 if case == "lower_cap" else limit)
                    out = sm.evaluate_and_begin_leg2_submit("hedge", at, **args)
                    replay = sm.evaluate_and_begin_leg2_submit("hedge", at, **args)
                    stats.check(out.external_submit_allowed == (case == "valid") and replay.replayed
                                and not replay.external_submit_allowed, suite, eid, "unexpected hedge authorization")
                intents = [i.stake_cents for i in journal.list_intents(eid) if i.phase == "LEG2"]
                if case == "valid":
                    stats.check(intents == [second], suite, eid, "wrong final stake")
                    sm, _ = ex.ExecutionStateMachine.recover(journal, eid, now_ts=T0+6)
                    stats.check(sm.state == ex.ExecutionState.LEG2_UNCERTAIN, suite, eid, "in-flight hedge retried")
                else:
                    stats.check(not intents and sm.state == ex.ExecutionState.LEG2_REJECTED_STORNO_NEEDED,
                                suite, eid, "invalid hedge did not route to storno")
                journal.verify_execution_integrity(eid)
                transitions += len(journal.list_entries(eid))
    stats.record_suite(suite, sequences, transitions, stats.assertions - start, divs)


def verify_pilot_order(stats: VerifierStats) -> None:
    """Check the real pilot planner, independently of its capability registry."""
    from surebet.execution.pilot_contracts import PilotLegInput
    from surebet.execution.pilot_engine import plan_live_legs

    suite = "pilot_cancel_protection"
    start, divs = stats.assertions, len(stats.divergences)
    now = 1_800_000_000.0
    cancellable = ("FortunaSK", "NikeSK", "Tipos", "TipsportSK", "MonacoBetSK")
    states = ("valid", "expired", "inactive", "unverified")

    def leg(book: str, state: str) -> PilotLegInput:
        return PilotLegInput(
            bookmaker=book, price="2.10", outcome="home", fixture="event",
            market_id="match", selection_id=book, event_start_at=now + 3600,
            storno_verified=state != "unverified", storno_activated=state != "inactive",
            ticket_storno_deadline_at=now if state == "expired" else now + 30,
        )

    for a, b in itertools.permutations((*cancellable, "Synottip"), 2):
        for x, y in itertools.product(states, repeat=2):
            legs = (leg(a, x), replace(leg(b, y), outcome="away"))
            protected = [item for item, state in zip(legs, (x, y))
                         if item.bookmaker in cancellable and state == "valid"]
            try:
                order = plan_live_legs(legs, now_ts=now)
            except ValueError:
                # Rejecting an unprotected pair is mandatory; no fallback to SYNOTtip.
                valid = not protected
            else:
                valid = order in (legs, legs[::-1]) and order[0] in protected
            stats.check(valid, suite, f"{a}:{x}/{b}:{y}", "incorrect first-leg protection")
    count = stats.assertions - start
    stats.record_suite(suite, count, 0, count, divs)


def verify_physical_press(stats: VerifierStats) -> None:
    """Compare the millisecond model to the actual local trace, including time inside STOP."""
    from unittest.mock import patch
    from surebet.execution.adapters import submit_trace as trace

    suite = "physical_press"
    start, divs = stats.assertions, len(stats.divergences)
    sequences = transitions = 0
    for leg, start1, proof_ms, stop_ms, wall, fault in itertools.product(
            (1, 2), (101250, 102000), (0, 125, 500), (0, 125, 375),
            (99999, 100000, 100249, 100250, 100500), ("ok", "stop", "incident", "generation")):
        sequences += 1
        case = f"{leg}:{start1}:{proof_ms}:{stop_ms}:{wall}:{fault}"
        limits = dict(plan_at=140, preparation_at=130, start1_at=start1 / 1000, start2_at=120,
                      publication_at=118, price_at=119, identity_at=117, journal_max_at=100)
        if leg == 1:
            deadline = trace.PressDeadline.first(**limits)
            end = start1
        else:
            deadline = trace.PressDeadline.second(
                **limits, ticket_storno_deadline_at=124, accepted_at=99, window_s=30,
                confirmed2_at=100, storno_activated=True, reserve_s=1, prior_storno_at=(115,))
            end = start1 - 1000
        stats.check(deadline.press_deadline_at * 1000 == end, suite, case, "lost earlier kickoff")
        # Millisecond oracle: the broker clock may freeze, jump forward or regress.
        elapsed = proof_ms + stop_ms
        expected = (fault == "ok" and 100000 <= wall < end
                    and elapsed < 500 and 100000 + elapsed < end)
        ticks = [100000, 0]

        def proof():
            ticks[1] += proof_ms
            return True

        def stopped():
            ticks[0] = wall
            ticks[1] += stop_ms
            return fault != "ok"

        with patch.object(trace, "time") as clock:
            clock.time.side_effect = lambda: ticks[0] / 1000
            clock.monotonic.side_effect = lambda: ticks[1] / 1000
            attempt = trace.SubmitTrace(proof, deadline, stopped=stopped)
            authorized = attempt.authorize()
            sent = authorized and attempt.before_press()
            transitions += 1 + int(authorized)
            stats.check(sent is expected, suite, case, "press disagrees with final gate")
            stats.check([e["at"] for e in attempt.events if e["kind"] == "submit_press"]
                        == ([wall / 1000] if expected else []), suite, case, "incorrect press evidence")
            stats.check(not attempt.authorize() and not attempt.before_press(), suite, case, "rearmed")
            transitions += 2
    stats.record_suite(suite, sequences, transitions, stats.assertions - start, divs)


def verify_press_binding(stats: VerifierStats) -> None:
    """Journal drift at binding, additional press bounds and future confirmations."""
    from unittest.mock import patch
    from surebet.execution.adapters import submit_trace as trace

    suite = "physical_binding_journal"
    start, divs = stats.assertions, len(stats.divergences)
    sequences = transitions = 0
    limits = dict(plan_at=140, preparation_at=130, start1_at=120, start2_at=125,
                  publication_at=118, price_at=119, identity_at=117, journal_max_at=100,
                  other_at=(110, 100.25))
    after = dict(ticket_storno_deadline_at=124, accepted_at=99, window_s=30,
                 storno_activated=True, reserve_s=1, prior_storno_at=(115,))
    for leg, bound_ms, delay_ms in itertools.product((1, 2), (99750, 100000), (0, 125, 250, 375)):
        sequences += 1
        case = f"{leg}:{bound_ms}:{delay_ms}"
        with patch.object(trace, "time") as clock:
            clock.time.return_value = 100
            deadline = (trace.PressDeadline.first(**limits) if leg == 1 else
                        trace.PressDeadline.second(**limits, **after, confirmed2_at=100))
            stats.check(deadline.press_deadline_at == 100.25, suite, case, "lost extra limit")
            clock.time.return_value = bound_ms / 1000
            clock.monotonic.return_value = 0
            attempt = trace.SubmitTrace(lambda: True, deadline, stopped=lambda: False)
            stats.check((attempt.reason_code == "press_clock_regressed") == (bound_ms < 100000),
                        suite, case, "journal watermark ignored at binding")
            clock.time.return_value = 100
            clock.monotonic.return_value = delay_ms / 1000
            authorized = attempt.authorize()
            sent = authorized and attempt.before_press()
            transitions += 1 + int(authorized)
            expected = 100000 <= bound_ms and bound_ms + delay_ms < 100250
            stats.check(sent is expected and (attempt.press is not None) == expected,
                        suite, case, "catch-up restored expired authorization")
    with patch.object(trace, "time") as clock:
        clock.time.return_value = 100
        try:
            trace.PressDeadline.second(**limits, **after, confirmed2_at=100.125)
        except ValueError as exc:
            stats.check(str(exc) == "press_clock_regressed", suite, "future", "wrong denial")
        else:
            stats.diverge(suite, "future", "future quote was accepted")
    stats.record_suite(suite, sequences + 1, transitions, stats.assertions - start, divs)


def verify_press_receipts(stats: VerifierStats) -> None:
    """PressReceipt refinement only; the L2/L8 parser and transport are separate obligations."""
    from surebet.execution.pilot_contracts import submit_selection_matches

    suite = "physical_fill_binding"
    start, divs = stats.assertions, len(stats.divergences)
    sequences = 0
    for reverse, leg, delta, fault in itertools.product(
            (False, True), (1, 2), (-1, 0, 1),
            ("ok", "generic", "intent", "foreign", "amount", "odds", "multiple", "no_press", "late",
             "inactive", "expired")):
        sequences += 1
        pair = [dict(bookmaker="FortunaSK", fixture="a", market_id="m", selection_id="x",
                     outcome="home", intent_id="left", approved=700),
                dict(bookmaker="NikeSK", fixture="b", market_id="s", selection_id="y",
                     outcome="away", intent_id="right", approved=800)]
        if reverse:
            pair.reverse()
        plan = pair[leg - 1]
        terms = ("ticket", 101, plan["approved"] + delta, "2.10")
        observed = {**plan, "terms": terms, "provider_at": 102, "observed_at": 103,
                    "activated": fault != "inactive", "ticket_until": 103 if fault == "expired" else 110}
        if fault == "foreign":
            observed.update(pair[2 - leg])
        elif fault == "intent":
            observed["intent_id"] = None
        elif fault == "amount":
            observed["terms"] = (*terms[:2], 1, terms[3])
        elif fault == "odds":
            observed["terms"] = (*terms[:3], "1.01")
        elif fault == "late":
            observed["provider_at"] = 104
        elif fault == "generic":
            observed["terms"] = None
        rows = [observed] * (2 if fault == "multiple" else 1)
        presses = [] if fault == "no_press" else [100]
        bound = (len(rows) == len(presses) == 1 and submit_selection_matches(plan, rows[0])
                 and rows[0]["intent_id"] == plan["intent_id"] and rows[0]["terms"] == terms
                 and presses[0] <= terms[1] <= rows[0]["provider_at"] <= rows[0]["observed_at"] <= 103)
        fill = (terms[2], terms[2] > plan["approved"]) if bound else None
        expected = (terms[2], delta > 0) if fault in ("ok", "inactive", "expired") else None
        stats.check(fill == expected, suite, str(sequences), "misbound or clipped fill")
        protected = (leg == 1 and bound and fill[0] == plan["approved"]
                     and observed["activated"] and 103 < observed["ticket_until"])
        stats.check(protected == (leg == 1 and delta == 0 and fault == "ok"),
                    suite, str(sequences), "unsupported protection eligibility")
    stats.record_suite(suite, sequences, 0, stats.assertions - start, divs)


def verify_external_escalation(stats: VerifierStats) -> None:
    """Replay the actual socket and journal on the externalEscalation traces."""
    from surebet.execution.tests_broker_financial import BrokerFinancial
    from surebet.execution.journal import ExecutionJournal, recover_execution
    suite = "micro_external_escalation"
    start, divs = stats.assertions, len(stats.divergences)
    sequences = transitions = 0
    for leg, prefix in itertools.product((1, 2), ("", "history_", "history_low_")):
        case = BrokerFinancial()
        name = prefix + f"over{leg}"
        try:
            case.setUp()
            result, journal, _ = case._socket_attempt(name)
            rows = journal.list_entries(result.execution_id)
            last = rows[-1]
            stats.check(rows[-2].command_kind == f"LEG{leg}_UNCERTAIN"
                        and last.command_kind == f"RECONCILE_LEG{leg}", suite, name, "wrong phase")
            stats.check(last.payload["outcome"] == "external_overfill"
                        and last.payload["accepted_cents"] == last.payload["proof"]["accepted_cents"] == 101,
                        suite, name, "lost external amount")
            with ExecutionJournal(case.journal_path) as reopened:
                recovered = recover_execution(reopened, result.execution_id, now_ts=case.now + 60)
                stats.check(recovered.state.value == "MANUAL_INTERVENTION_REQUIRED"
                            and recovered.record.runtime.get(f"leg{leg}_accepted_at") is None,
                            suite, name, "excess authorized protection")
                stats.check(len(reopened.list_entries(result.execution_id)) == len(rows)
                            and len(case.presses) == leg and not result.storno_triggered,
                            suite, name, "repeated action")
            sequences += 1
            transitions += len(rows)
        finally:
            case.doCleanups()
    stats.record_suite(suite, sequences, transitions, stats.assertions - start, divs)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Adversarial verifier for the Phase B 16-State Execution State Machine (Domain 6 / R19)."
    )
    parser.add_argument(
        "--require-python",
        action="store_true",
        help="Fail non-zero if real Python surebet.execution cannot be loaded (disables spec_only_no_git fallback).",
    )
    args = parser.parse_args(argv)

    t0 = time.monotonic()
    try:
        ex, source_label, cleanup_loader = _load_execution_module(require_python=args.require_python)
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    try:
        stats = VerifierStats()
        if ex is None:
            _run_spec_only_verification(stats)
        else:
            for fn in (
                suite_1_exhaustive_state_event_matrix,
                suite_2_storno_ordering_adversarial,
                suite_3_dual_proof_refund_attacks,
                suite_4_uncertain_no_retry_attacks,
                suite_5_crash_journal_idempotency_fuzz,
                suite_6_replay_driver_end_to_end,
            ):
                fn(ex, stats)
            if source_label == "direct_import":
                verify_protected_hedge(ex, stats)
                verify_recovered_protection(ex, stats)
                verify_submission_proofs(ex, stats)
                verify_recorded_expiry(ex, stats)
                verify_pilot_stakes(ex, stats)
                verify_pilot_order(stats)
                verify_physical_press(stats)
                verify_press_binding(stats)
                verify_press_receipts(stats)
                verify_external_escalation(stats)
                r35_path = Path(__file__).resolve().parent / "verify_pilot_r35.py"
                if r35_path.is_file():
                    _load_r35_verifier().run_execution_r35_suites(stats)
                v2_path = Path(__file__).resolve().parent / "verify_pilot_v2.py"
                if v2_path.is_file():
                    _load_v2_verifier().run_execution_v2_suites(stats)

        elapsed = round(time.monotonic() - t0, 3)
        summary = {
            "domain": "Domain 6 — Phase B 16-State Execution State Machine",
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
        cleanup_loader()


if __name__ == "__main__":
    raise SystemExit(main())
