#!/usr/bin/env python3
"""100%-offline differential parity verifier for R34b-R35 formal models:

  - Suite R35-1 (`r35_synottip_leg2_only_capability`):
      `ExecutionStateMachine.lean` Section 8 — 6-SK capability contract,
      `SYNOTtip` leg-2-only / cancellable-leg-1 planning, `PilotGate`,
      `PilotLedgerBridge`, `PilotStore.claim_submit`, and `PilotEngine`
      pre-submit / post-Leg-1 storno barriers.
  - Suite R35-2 (`r35_pilot_ledger_exposure_crash`):
      `LedgerInvariants.lean` Section 6 — settlement matrix & exact PnL,
      per-book (all 6 SK) & `GLOBAL` exposure caps, crash/restart boundaries,
      `AMBIGUOUS_SUBMIT` (incl. unbounded overfill), `PARTIAL_ACCEPT`, and
      bounded cancel recovery / direct fail-closed `HALT`.
  - Suite R35-3 (`r35_live_isolation_unverified_toggle`):
      `ExecutionStateMachine.lean` Section 9 — exhaustive gate-local `mode x env x
      allow_unverified_pilot x identity x settlement` matrix, real OFF/HALTED
      entry-gate counterexamples, `dry_run_all_matched` checks, and
      `PilotEngine` zero-adapter-call isolation,
      mid-flight `_policy_blocks` barrier, and `PilotArbDispatcher.process_batch`.
  - Suite R35-4 (`r35_ownership_verified_betslip_clear`):
      `ExecutionStateMachine.lean` Section 10 & Section 8 — real `ExecBrokerHandler` +
      real `FortunaSKAdapter`/`NikeSKAdapter` offline ownership-verified clear
      matrix, repeated `prepare_leg` replacement, a Lean-faithful durable-mark
      predicate with explicit Lean/broker parity counterexamples, real
      current-prepared versus another-attempt DRY `_heal_dry_slip` checks, and mandatory
      strict checks verifying that `UPSTREAM-P1-5-DIRECT-CLEAR` and
      `UPSTREAM-R34B-CONDITIONAL-WINDOW-NONE` remain permanently fixed.

Callable integration entry points (zero top-level `surebet.execution` imports so
`.git`-free archives without `surebet/execution/` can call spec-only checks):
  - `run_execution_r35_suites(stats, *, strict_upstream=False, findings=None)`
  - `run_ledger_r35_suites(stats)`
  - `run_spec_only_r35_suites(stats)`

Standalone CLI:
  python3 formal/verify/verify_pilot_r35.py [--strict-upstream] [--spec-only]
"""
from __future__ import annotations

import argparse
import ast
import inspect
import itertools
import json
import math
import os
import sqlite3
import sys
import tempfile
import time
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any
from unittest.mock import Mock, patch

REPO_ROOT = Path(__file__).resolve().parents[2]

# ---------------------------------------------------------------------------
# Pure formal reference models (zero surebet.* imports!)
# ---------------------------------------------------------------------------

SK_BOOKS: tuple[str, ...] = (
    "FortunaSK",
    "NikeSK",
    "Tipos",
    "TipsportSK",
    "MonacoBetSK",
    "Synottip",
)

# Exact mirror of ExecutionStateMachine.lean `skLiveCapability` & `skBookRank`.
@dataclass(frozen=True)
class LeanSkCap:
    online_cancel_supported: bool
    cancel_window_sec: int | None
    cancel_conditional: bool
    live_adapter_unlocked: bool
    max_leg_order_role: str
    rank: int


LEAN_SK_CAPS: dict[str, LeanSkCap] = {
    "FortunaSK": LeanSkCap(True, 600, False, True, "EITHER", 1),
    "NikeSK": LeanSkCap(True, 300, False, True, "EITHER", 2),
    "Tipos": LeanSkCap(True, 60, False, True, "EITHER", 3),
    "TipsportSK": LeanSkCap(True, None, True, True, "EITHER", 4),
    "MonacoBetSK": LeanSkCap(True, None, True, True, "EITHER", 4),
    "Synottip": LeanSkCap(False, None, False, True, "LEG2_ONLY", 5),
}

LEAN_ENV_TRUTHY: frozenset[str] = frozenset({"1", "true", "yes", "on"})
LEAN_MODES: tuple[str, ...] = ("OFF", "DRY_RUN", "LIVE", "HALTED")
LEAN_ENV_VALUES: tuple[str, ...] = ("0", "1", "true", "false", "", "maybe")
LEAN_ID_VERDICTS: tuple[str, ...] = (
    "verified",
    "unverified",
    "diagnostic",
    "provisional",
    "conflict",
    "mismatch",
    "expired",
)
LEAN_SET_VERDICTS: tuple[str, ...] = ("verified", "unverified", "incompatible")
LEAN_HARD_ID_BLOCKS: frozenset[str] = frozenset({"conflict", "mismatch", "expired"})
LEAN_UNVERIFIED_ID_STATES: frozenset[str] = frozenset({"unverified", "diagnostic", "provisional"})


@dataclass(frozen=True)
class LeanLegCandidate:
    bookmaker: str
    is_live: bool
    storno_verified: bool
    storno_activated: bool | None
    event_start_ts: float | None
    ticket_deadline_ts: float | None


def _is_finite_num(val: Any) -> bool:
    return (
        not isinstance(val, bool)
        and isinstance(val, (int, float))
        and math.isfinite(float(val))
    )


def lean_leg_cancel_protection_valid(c: LeanLegCandidate, now_ts: float) -> bool:
    cap = LEAN_SK_CAPS.get(c.bookmaker)
    if cap is None or not _is_finite_num(now_ts):
        return False
    if not cap.online_cancel_supported or c.is_live is not False:
        return False
    if c.storno_verified is not True or c.storno_activated is not True:
        return False
    now = float(now_ts)
    if c.event_start_ts is not None:
        if not _is_finite_num(c.event_start_ts) or now >= float(c.event_start_ts):
            return False
    if c.ticket_deadline_ts is not None:
        if not _is_finite_num(c.ticket_deadline_ts):
            return False
        deadline = float(c.ticket_deadline_ts)
    elif cap.cancel_window_sec is not None:
        deadline = now + float(cap.cancel_window_sec)
    else:
        # Conditional online storno minimum window (TipsportSK / MonacoBetSK) = 30s
        deadline = now + 30.0
    if c.event_start_ts is not None:
        deadline = min(deadline, float(c.event_start_ts))
    return deadline > now


def lean_plan_live_legs(
    a: LeanLegCandidate, b: LeanLegCandidate, now_ts: float
) -> tuple[str, str] | None:
    if not _is_finite_num(now_ts):
        return None
    if a.is_live is not False or b.is_live is not False:
        return None
    if a.bookmaker not in LEAN_SK_CAPS or b.bookmaker not in LEAN_SK_CAPS:
        return None
    if a.bookmaker == b.bookmaker:
        return None
    now = float(now_ts)
    for leg in (a, b):
        if leg.event_start_ts is not None:
            if not _is_finite_num(leg.event_start_ts) or float(leg.event_start_ts) <= now:
                return None

    def _sort_key(item: tuple[int, LeanLegCandidate]) -> tuple[int, int, str, int]:
        idx, leg = item
        cap = LEAN_SK_CAPS[leg.bookmaker]
        verified_online = (
            cap.online_cancel_supported
            and leg.storno_verified is True
            and leg.storno_activated is True
            and leg.is_live is False
        )
        if not leg.storno_verified or leg.is_live:
            eff_rank = 99
        elif cap.online_cancel_supported and not leg.storno_activated:
            eff_rank = 50
        else:
            eff_rank = cap.rank
        prio = 0 if verified_online else 1
        sort_rank = cap.rank if (prio == 1 and eff_rank == 50) else eff_rank
        return (prio, sort_rank, leg.bookmaker, idx)

    ordered = [leg for _, leg in sorted(enumerate((a, b)), key=_sort_key)]
    for i, leg in enumerate(ordered):
        if lean_leg_cancel_protection_valid(leg, now):
            return (leg.bookmaker, ordered[1 - i].bookmaker)
    return None


def lean_env_live_allowed(env_val: Any) -> bool:
    if not isinstance(env_val, str):
        return False
    return env_val.strip().lower() in LEAN_ENV_TRUTHY


def lean_effective_dry_run(mode: str, env_val: str) -> bool:
    return (mode == "DRY_RUN") and (not lean_env_live_allowed(env_val))


def lean_pilot_gate_accepts(
    mode: str,
    env_val: str,
    allow_unverified_pilot: bool,
    id_verdict: str,
    set_verdict: str,
    *,
    dry_run_all_matched: bool = False,
) -> tuple[bool, bool]:
    """Return `(allowed, unverified_pilot_override)` matching `ExecutionStateMachine.lean` Section 9."""
    eff_dry = lean_effective_dry_run(mode, env_val)
    if mode in ("OFF", "HALTED"):
        return (False, False)
    if dry_run_all_matched and not eff_dry:
        raise ValueError("dry_run_all_matched requires eff_dry")
    if id_verdict in LEAN_HARD_ID_BLOCKS:
        return (False, False)
    override = False
    if id_verdict in LEAN_UNVERIFIED_ID_STATES:
        if eff_dry and (allow_unverified_pilot or dry_run_all_matched):
            override = True
        else:
            return (False, False)
    elif id_verdict != "verified":
        return (False, False)

    if set_verdict == "incompatible":
        if dry_run_all_matched:
            return (True, override)
        return (False, False)
    if set_verdict == "unverified":
        if eff_dry and (allow_unverified_pilot or dry_run_all_matched):
            override = True
        else:
            return (False, False)
    elif set_verdict != "verified":
        return (False, False)
    return (True, override and eff_dry)


def lean_ticket_worst_case_exposure(
    submit_outcome: str,
    settlement: str,
    planned_cents: int,
    accepted_cents: int,
    observed_cents: int,
) -> int:
    """Exact mirror of `LedgerInvariants.lean` Section 6 `ticketWorstCaseExposure`."""
    if submit_outcome in ("pending", "ambiguousSubmit"):
        return max(planned_cents, observed_cents)
    if submit_outcome == "rejected":
        return 0
    if submit_outcome in ("accepted", "partialAccept"):
        if settlement in ("openTicket", "postponed"):
            return accepted_cents
        if settlement in ("won", "lost", "void", "push", "refund", "stornoConfirmed"):
            return 0
    raise ValueError(f"Invalid ticket state: {submit_outcome}/{settlement}")


def lean_clear_betslip_step(
    mode: str,
    legs: tuple[tuple[str, str], ...],
    *,
    proof_kind: str,
    proof_key: str | None = None,
    from_other_attempt: bool = False,
    session_healthy: bool = True,
    cdp_alive: bool = True,
    safe_remove_control: bool = True,
) -> tuple[tuple[tuple[str, str], ...], bool, str]:
    """Lean-faithful mirror of Section 10 `clearBetslipStep`.

    Lean's `durableDryMark` requires `fromOtherAttempt`; production
    broker semantics are modeled separately and compared explicitly below.
    Returns `(remaining_legs, cleared_ok, lifecycle)`.
    """
    if not cdp_alive:
        return (legs, False, "retiredQuarantined")
    if len(legs) == 0:
        return ((), True, "active")
    if len(legs) == 1 and legs[0][0] == "owned" and session_healthy and safe_remove_control:
        owner_key = legs[0][1]
        if proof_kind == "preparedLeg" and proof_key == owner_key:
            return ((), True, "active")
        if (
            proof_kind == "durableDryMark"
            and mode == "DRY_RUN"
            and proof_key == owner_key
            and from_other_attempt is True
        ):
            return ((), True, "active")
    return (legs, False, "retiredQuarantined")


def broker_durable_dry_mark_authorizes(mode: str, from_other_attempt: bool) -> bool:
    """Production durable-mark authorization after key/session/control checks pass."""
    return mode == "DRY_RUN" and from_other_attempt is True


# ---------------------------------------------------------------------------
# Helpers: stats compatibility, realpath temp dirs, lazy repo path
# ---------------------------------------------------------------------------

def _real_tmpdir(prefix: str = "verify_pilot_r35_") -> tempfile.TemporaryDirectory[str]:
    base = os.path.realpath("/private/tmp") if Path("/private/tmp").is_dir() else os.path.realpath(tempfile.gettempdir())
    td = tempfile.TemporaryDirectory(prefix=prefix, dir=base)
    return td


def _real_path(td: tempfile.TemporaryDirectory[str]) -> Path:
    return Path(os.path.realpath(td.name))


def _ensure_repo_on_path() -> None:
    repo_str = str(REPO_ROOT)
    if repo_str not in sys.path:
        sys.path.insert(0, repo_str)


class _StatsAdapter:
    """Works transparently with both `verify_execution_state_machine.VerifierStats`
    and `verify_ledger_invariants.VerifierStats` (and standalone runs)."""

    def __init__(self, stats: Any | None = None, *, strict_upstream: bool = False) -> None:
        self.raw = stats
        self.strict_upstream = strict_upstream
        self._has_check = callable(getattr(stats, "check", None))
        self._record_params = (
            len(inspect.signature(stats.record_suite).parameters)
            if stats is not None and callable(getattr(stats, "record_suite", None))
            else 5
        )
        self.assertions = 0
        self.sequences = 0
        self.transitions = 0
        self.suites: dict[str, dict[str, Any]] = {}
        self.divergences: list[dict[str, Any]] = []
        self.tracked_upstream_findings: list[dict[str, Any]] = []

    def div_count(self) -> int:
        if self.raw is not None and hasattr(self.raw, "divergences"):
            return len(self.raw.divergences)
        return len(self.divergences)

    def check(self, cond: bool, suite: str, case: str, detail: str) -> None:
        self.assertions += 1
        if self._has_check:
            self.raw.check(bool(cond), suite, case, detail)
            return
        if not cond:
            entry = {"suite": suite, "case": case, "detail": detail}
            if self.raw is not None and hasattr(self.raw, "divergences"):
                self.raw.divergences.append(entry)
            else:
                self.divergences.append(entry)

    def record_upstream(
        self,
        *,
        finding_id: str,
        file_line: str,
        summary: str,
        counterexample: str,
        reproduced: bool,
        suite: str,
    ) -> None:
        entry = {
            "id": finding_id,
            "file_line": file_line,
            "status": "REPRODUCED" if reproduced else "FIXED",
            "summary": summary,
            "counterexample": counterexample,
        }
        self.tracked_upstream_findings.append(entry)
        if self.raw is not None and hasattr(self.raw, "tracked_upstream_findings"):
            self.raw.tracked_upstream_findings.append(entry)
        if reproduced and self.strict_upstream:
            self.check(False, suite, finding_id, f"[strict-upstream] {file_line}: {summary} | {counterexample}")

    def record_suite(
        self,
        name: str,
        sequences: int,
        transitions: int,
        assertions: int,
        div_before: int,
    ) -> None:
        self.sequences += sequences
        self.transitions += transitions
        suite_divs = self.div_count() - div_before
        self.suites[name] = {
            "sequences": sequences,
            "transitions": transitions,
            "assertions": assertions,
            "divergences": suite_divs,
            "status": "PASS" if suite_divs == 0 else "FAIL",
        }
        if self.raw is None:
            return
        if self._record_params >= 5:
            self.raw.record_suite(name, sequences, transitions, assertions, div_before)
        else:
            # verify_ledger_invariants.VerifierStats.record_suite(name, seq, trans, assert)
            self.raw.record_suite(name, sequences, transitions, assertions)
            if suite_divs > 0 and name in getattr(self.raw, "suites", {}):
                self.raw.suites[name]["divergences"] = suite_divs
                self.raw.suites[name]["status"] = "FAIL"


class _StandaloneStats:
    def __init__(self) -> None:
        self.sequences = 0
        self.transitions = 0
        self.assertions = 0
        self.suites: dict[str, dict[str, Any]] = {}
        self.divergences: list[dict[str, Any]] = []
        self.tracked_upstream_findings: list[dict[str, Any]] = []

    def check(self, cond: bool, suite: str, case: str, detail: str) -> None:
        self.assertions += 1
        if not cond:
            self.divergences.append({"suite": suite, "case": case, "detail": detail})

    def record_suite(
        self, name: str, sequences: int, transitions: int, assertions: int, div_before: int
    ) -> None:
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


# ---------------------------------------------------------------------------
# Pure Lean-spec self-checks (ZERO surebet.* imports!)
# ---------------------------------------------------------------------------

def run_spec_only_r35_suites(stats: Any) -> dict[str, Any]:
    """Pure Lean-reference-model self-checks with ZERO `surebet.execution` imports."""
    sa = _StatsAdapter(stats)
    now = 1_800_000_000.0

    # Spec R35-1: capability & planning invariants
    suite1 = "r35_spec_synottip_leg2_only_capability"
    a0, d0 = sa.assertions, sa.div_count()
    sa.check(set(LEAN_SK_CAPS) == set(SK_BOOKS), suite1, "sk_set", "SK book set mismatch")
    sa.check("Stake" not in LEAN_SK_CAPS, suite1, "stake_excluded", "Stake must be excluded")
    for b, cap in LEAN_SK_CAPS.items():
        if cap.max_leg_order_role == "EITHER":
            sa.check(cap.online_cancel_supported, suite1, f"unlocked:{b}", "first leg must be cancellable")
        if not cap.online_cancel_supported:
            sa.check(b == "Synottip" and cap.max_leg_order_role == "LEG2_ONLY", suite1, f"non_cancel:{b}", "only Synottip non-cancellable")
    for a, b in itertools.permutations(SK_BOOKS, 2):
        for va, act_a, dl_a in itertools.product((False, True), (False, True, None), (None, now, now - 1.0, now + 30.0)):
            ca = LeanLegCandidate(a, False, va, act_a, now + 3600.0, dl_a)
            cb = LeanLegCandidate(b, False, True, True, now + 3600.0, now + 30.0)
            res = lean_plan_live_legs(ca, cb, now)
            if res is not None:
                sa.check(res[0] != "Synottip", suite1, f"{a}/{b}:syn_leg1", f"Synottip planned as leg1: {res}")
                chosen = ca if res[0] == a else cb
                sa.check(lean_leg_cancel_protection_valid(chosen, now), suite1, f"{a}/{b}:valid_leg1", f"unprotected leg1: {res}")
    sa.check(lean_plan_live_legs(
        LeanLegCandidate("FortunaSK", False, True, True, now + 3600.0, float("nan")),
        LeanLegCandidate("Synottip", False, False, False, now + 3600.0, None),
        now,
    ) is None, suite1, "nan_deadline", "NaN deadline must reject")
    sa.record_suite(suite1, 30 * 24 + 1, 0, sa.assertions - a0, d0)

    # Spec R35-2: exposure conservation & settlement invariants
    suite2 = "r35_spec_pilot_ledger_exposure_crash"
    a0, d0 = sa.assertions, sa.div_count()
    sa.check(lean_ticket_worst_case_exposure("pending", "openTicket", 700, 0, 1400) == 1400, suite2, "pending_overfill", "max(planned, observed)")
    sa.check(lean_ticket_worst_case_exposure("ambiguousSubmit", "openTicket", 700, 0, 1400) == 1400, suite2, "ambiguous_overfill", "max(planned, observed)")
    sa.check(lean_ticket_worst_case_exposure("ambiguousSubmit", "openTicket", 700, 0, 0) == 700, suite2, "ambiguous_planned", "max(planned, 0)")
    sa.check(lean_ticket_worst_case_exposure("rejected", "openTicket", 700, 0, 0) == 0, suite2, "rejected_zero", "rejected exposure 0")
    for s_out in ("accepted", "partialAccept"):
        for sett in ("openTicket", "postponed"):
            sa.check(lean_ticket_worst_case_exposure(s_out, sett, 700, 413, 413) == 413, suite2, f"{s_out}:{sett}", "open/postponed keeps accepted")
        for sett in ("won", "lost", "void", "push", "refund", "stornoConfirmed"):
            sa.check(lean_ticket_worst_case_exposure(s_out, sett, 700, 413, 413) == 0, suite2, f"{s_out}:{sett}", "settled exposure 0")
    sa.record_suite(suite2, 1, 16, sa.assertions - a0, d0)

    # Spec R35-3: live isolation matrix
    suite3 = "r35_spec_live_isolation_unverified_toggle"
    a0, d0 = sa.assertions, sa.div_count()
    combos = 0
    for mode, env_val, id_v, set_v in itertools.product(LEAN_MODES, LEAN_ENV_VALUES, LEAN_ID_VERDICTS, LEAN_SET_VERDICTS):
        combos += 1
        r0 = lean_pilot_gate_accepts(mode, env_val, False, id_v, set_v)
        r1 = lean_pilot_gate_accepts(mode, env_val, True, id_v, set_v)
        if mode == "LIVE" or lean_env_live_allowed(env_val):
            sa.check(r0 == r1, suite3, f"{mode}:{env_val}:{id_v}:{set_v}", "allow_unverified must have zero effect in LIVE/env-live")
            sa.check(r1[1] is False, suite3, f"{mode}:{env_val}:no_override", "override flag must be False in LIVE/env-live")
        if mode in ("OFF", "HALTED"):
            sa.check(r0 == (False, False) and r1 == (False, False), suite3, f"{mode}:{env_val}:{id_v}:{set_v}:entry_block", "OFF/HALTED must block before PilotGate")
        if id_v in LEAN_HARD_ID_BLOCKS:
            sa.check(r0[0] is False and r1[0] is False, suite3, f"{mode}:{env_val}:{id_v}:hard_block", "hard identity conflict must block")
    sa.record_suite(suite3, combos, 0, sa.assertions - a0, d0)

    # Spec R35-4: ownership-verified clear invariants
    suite4 = "r35_spec_ownership_verified_betslip_clear"
    a0, d0 = sa.assertions, sa.div_count()
    for mode in ("DRY_RUN", "LIVE"):
        sa.check(lean_clear_betslip_step(mode, (), proof_kind="noProof") == ((), True, "active"), suite4, f"{mode}:empty", "empty slip clean")
        sa.check(lean_clear_betslip_step(mode, (("owned", "k1"),), proof_kind="preparedLeg", proof_key="k1") == ((), True, "active"), suite4, f"{mode}:current_prepared", "current prepared proof cleared")
        sa.check(lean_clear_betslip_step(mode, (("foreign", "k2"),), proof_kind="preparedLeg", proof_key="k1") == ((("foreign", "k2"),), False, "retiredQuarantined"), suite4, f"{mode}:foreign", "foreign kept")
        sa.check(lean_clear_betslip_step(mode, (("owned", "k1"), ("foreign", "k2")), proof_kind="preparedLeg", proof_key="k1") == ((("owned", "k1"), ("foreign", "k2")), False, "retiredQuarantined"), suite4, f"{mode}:beside", "multi-leg kept")
        sa.check(lean_clear_betslip_step(mode, (("ambiguous", "k1"),), proof_kind="preparedLeg", proof_key="k1") == ((("ambiguous", "k1"),), False, "retiredQuarantined"), suite4, f"{mode}:ambig", "ambiguous kept")
        for from_other_attempt in (False, True):
            dm_ok = lean_clear_betslip_step(
                mode, (("owned", "k1"),), proof_kind="durableDryMark", proof_key="k1",
                from_other_attempt=from_other_attempt,
            )[1]
            broker_ok = broker_durable_dry_mark_authorizes(mode, from_other_attempt)
            exp_lean = exp_broker = mode == "DRY_RUN" and from_other_attempt is True
            sa.check(
                (dm_ok, broker_ok) == (exp_lean, exp_broker), suite4,
                f"{mode}:dry_mark:other={from_other_attempt}:predicates",
                f"Lean={dm_ok} exp={exp_lean}; broker={broker_ok} exp={exp_broker}",
            )
            sa.check(
                dm_ok == broker_ok, suite4,
                f"{mode}:dry_mark:other={from_other_attempt}:lean_broker_parity",
                f"Lean/broker counterexample: Lean={dm_ok}, production broker={broker_ok}; "
                "broker left_by_other rejects same-attempt marks and accepts another attempt's exact DRY mark",
            )
    sa.record_suite(suite4, 18, 0, sa.assertions - a0, d0)
    return {
        "suites": sa.suites,
        "assertions": sa.assertions,
        "tracked_upstream_findings": sa.tracked_upstream_findings,
    }


# ---------------------------------------------------------------------------
# Suite R35-1: SYNOTtip Leg-2-Only Capability & Pre-Submit Barriers
# ---------------------------------------------------------------------------

def _setup_6_sk_ledger(tmp: Path, clock_fn: Any) -> tuple[Any, Any, dict[str, str]]:
    from surebet.execution.pilot_ledger import PilotLedgerBridge
    from surebet.inspector.redesign.bettracker_schema import migrate
    from surebet.inspector.redesign.bettracker_store import Ledger
    from surebet.inspector.tests_bettracker_v2 import configure

    os.chmod(tmp, 0o700)
    db_path = tmp / "bettracker.sqlite3"
    now_us = lambda: int(clock_fn() * 1_000_000)
    migrate(None, db_path, now=now_us())
    ledger = Ledger(db_path, now=now_us)
    ids: dict[str, str] = {}
    for canon, key in (
        ("FortunaSK", "fortuna"),
        ("NikeSK", "nike"),
        ("Tipos", "tipos"),
        ("TipsportSK", "tipsport"),
        ("MonacoBetSK", "monacobet"),
        ("Synottip", "synottip"),
    ):
        ids[canon] = configure(ledger, key, now_us())
    return ledger, PilotLedgerBridge(ledger, account_ids=ids, now_us=now_us), ids


def _suite_r35_1_capability(sa: _StatsAdapter) -> None:
    from surebet.execution import live_policy, tests_pilot_engine as eng
    from surebet.execution.journal import StornoConfirmationError
    from surebet.execution.pilot_contracts import (
        LIVE_CAPABILITIES,
        PHASE_B_LIVE_EXECUTION_ENV,
        MockPilotAdapter,
        PilotAttemptStatus,
        PilotConflictError,
        PilotLegInput,
        PilotSubmitStatus,
        is_dry_only_pair,
    )
    from surebet.execution.pilot_engine import PilotGate, plan_live_legs
    from surebet.execution.pilot_ledger import (
        PilotArbComplete,
        PilotLedgerError,
        PilotLegFill,
        PilotManualRequired,
        PilotStornoConfirmed,
        PilotUncertainRecord,
    )
    from surebet.execution.pilot_store import PilotStore

    suite = "r35_synottip_leg2_only_capability"
    a0, d0 = sa.assertions, sa.div_count()
    seqs = 0
    trans = 0
    now = eng.T0

    # 1. Exact capability contract check
    sa.check(isinstance(LIVE_CAPABILITIES, MappingProxyType), suite, "cap:immutable_type", f"got {type(LIVE_CAPABILITIES)}")
    sa.check(set(LIVE_CAPABILITIES.keys()) == set(SK_BOOKS), suite, "cap:keys", f"got {tuple(LIVE_CAPABILITIES.keys())}")
    sa.check("Stake" not in LIVE_CAPABILITIES, suite, "cap:no_stake", "Stake must not appear in LIVE_CAPABILITIES")
    mut_blocked = False
    try:
        LIVE_CAPABILITIES["Stake"] = LIVE_CAPABILITIES["Tipos"]  # type: ignore[index]
    except TypeError:
        mut_blocked = True
    sa.check(mut_blocked, suite, "cap:mutation_blocked", "LIVE_CAPABILITIES must be immutable")
    for b in SK_BOOKS:
        got = LIVE_CAPABILITIES[b]
        exp = LEAN_SK_CAPS[b]
        actual_tuple = (
            got.online_cancel_supported,
            got.cancel_window_sec,
            got.cancel_conditional,
            got.live_adapter_unlocked,
            got.max_leg_order_role,
        )
        exp_tuple = (
            exp.online_cancel_supported,
            exp.cancel_window_sec,
            exp.cancel_conditional,
            exp.live_adapter_unlocked,
            exp.max_leg_order_role,
        )
        sa.check(actual_tuple == exp_tuple, suite, f"cap:{b}", f"{actual_tuple} != {exp_tuple}")
    seqs += 1

    # 2. Exhaustive 30 * 2 * 3 * 4 * 2 * 2 = 2,880 plan_live_legs matrix + NaN/Inf deadlines
    deadline_opts: tuple[tuple[str, float | None], ...] = (
        ("none", None),
        ("expired_eq", now),
        ("expired_lt", now - 1.0),
        ("future", now + 30.0),
    )
    start_opts: tuple[tuple[str, float], ...] = (
        ("started", now),
        ("future", now + 3600.0),
    )
    for a, b in itertools.permutations(SK_BOOKS, 2):
        for sv, sa_flag, (dl_lbl, dl_val), (st_lbl, st_val), live_flag in itertools.product(
            (False, True), (False, True, None), deadline_opts, start_opts, (False, True)
        ):
            seqs += 1
            la_lean = LeanLegCandidate(a, live_flag, sv, sa_flag, st_val, dl_val)
            lb_lean = LeanLegCandidate(b, False, True, True, now + 3600.0, now + 30.0)
            exp_order = lean_plan_live_legs(la_lean, lb_lean, now)
            la_py = PilotLegInput(
                bookmaker=a, price="2.10", outcome="home", fixture="fx-a",
                market_id="m1", selection_id="s1", event_start_at=st_val,
                is_live=live_flag, storno_verified=sv, storno_activated=sa_flag,
                ticket_storno_deadline_at=dl_val,
            )
            lb_py = PilotLegInput(
                bookmaker=b, price="2.10", outcome="away", fixture="fx-b",
                market_id="m1", selection_id="s2", event_start_at=now + 3600.0,
                is_live=False, storno_verified=True, storno_activated=True,
                ticket_storno_deadline_at=now + 30.0,
            )
            try:
                got_pair = plan_live_legs((la_py, lb_py), now_ts=now)
                got_order: tuple[str, str] | None = (got_pair[0].bookmaker, got_pair[1].bookmaker)
            except ValueError:
                got_order = None
            sa.check(
                got_order == exp_order,
                suite,
                f"plan:{a}/{b}:sv={sv}:sa={sa_flag}:dl={dl_lbl}:st={st_lbl}:live={live_flag}",
                f"py={got_order} lean={exp_order}",
            )
            if got_order is not None:
                sa.check(got_order[0] != "Synottip", suite, f"plan_no_syn:{a}/{b}", f"Synottip as leg1: {got_order}")

    # NaN / Inf deadlines + both legs non-finite
    for bad_dl in (float("nan"), float("inf"), float("-inf")):
        seqs += 1
        la_py = PilotLegInput(
            bookmaker="FortunaSK", price="2.10", outcome="home", fixture="fx-a",
            market_id="m1", selection_id="s1", event_start_at=now + 3600.0,
            storno_verified=True, storno_activated=True, ticket_storno_deadline_at=bad_dl,
        )
        lb_py = PilotLegInput(
            bookmaker="Synottip", price="2.10", outcome="away", fixture="fx-b",
            market_id="m1", selection_id="s2", event_start_at=now + 3600.0,
            storno_verified=False, storno_activated=False, ticket_storno_deadline_at=None,
        )
        exp_order = lean_plan_live_legs(
            LeanLegCandidate("FortunaSK", False, True, True, now + 3600.0, bad_dl),
            LeanLegCandidate("Synottip", False, False, False, now + 3600.0, None),
            now,
        )
        try:
            got_pair = plan_live_legs((la_py, lb_py), now_ts=now)
            got_order = (got_pair[0].bookmaker, got_pair[1].bookmaker)
        except ValueError:
            got_order = None
        sa.check(got_order is None and exp_order is None, suite, f"plan_bad_dl:{bad_dl}", f"py={got_order} lean={exp_order}")

    # 3. Exhaustive PilotGate.evaluate(dry_run=False) across all 30 pairs x storno states
    prot_states = ("valid", "unverified", "inactive", "expired")
    counts = {"FortunaSK": 0, "NikeSK": 0, "Tipos": 0, "denied": 0}
    for a, b in itertools.permutations(SK_BOOKS, 2):
        for sa_lbl, sb_lbl in itertools.product(prot_states, repeat=2):
            seqs += 1
            base_opp = eng._make_opp(book1=a, book2=b, now_ts=now)
            l1, l2 = base_opp.legs
            l1 = replace(
                l1,
                storno_verified=sa_lbl != "unverified",
                storno_activated=sa_lbl != "inactive",
                ticket_storno_deadline_at=now if sa_lbl == "expired" else now + 30.0,
            )
            l2 = replace(
                l2,
                storno_verified=sb_lbl != "unverified",
                storno_activated=sb_lbl != "inactive",
                ticket_storno_deadline_at=now if sb_lbl == "expired" else now + 30.0,
            )
            dec = PilotGate.evaluate(replace(base_opp, legs=(l1, l2)), allow_unverified_pilot=False, max_stake_eur=15, now_ts=now, dry_run=False)
            expected = lean_plan_live_legs(*(
                LeanLegCandidate(l.bookmaker, False, l.storno_verified, l.storno_activated,
                                 l.event_start_at, l.ticket_storno_deadline_at) for l in (l1, l2)), now)
            actual = (dec.leg1.bookmaker, dec.leg2.bookmaker) if dec.allowed else None
            sa.check(actual == expected, suite, f"gate_pair:{a}/{b}:{sa_lbl}/{sb_lbl}",
                     f"py={actual} lean={expected} blocks={dec.blocks}")
            if dec.allowed and dec.leg1 is not None:
                sa.check(dec.leg1.bookmaker != "Synottip", suite, f"gate_syn:{a}/{b}", "Synottip allowed as leg1")
            # Independent of the Lean mirror: both permutations must preserve
            # the exact selections and prefer the protected higher-ranked leg.
            if "Tipos" in (a, b) and {a, b} & {"FortunaSK", "NikeSK"}:
                preferred, fallback = ((l1, sa_lbl), (l2, sb_lbl)) if b == "Tipos" else ((l2, sb_lbl), (l1, sa_lbl))
                want = ((preferred[0], fallback[0]) if preferred[1] == "valid" else
                        (fallback[0], preferred[0]) if fallback[1] == "valid" else None)
                counts[actual[0] if actual else "denied"] += 1
                sa.check(((dec.leg1, dec.leg2) if dec.allowed else None) == want,
                         suite, f"tipos:{a}:{sa_lbl}/{b}:{sb_lbl}", "wrong protected selection")
    sa.check(counts == {"FortunaSK": 8, "NikeSK": 8, "Tipos": 12, "denied": 36},
             suite, "tipos:matrix", "incomplete planning matrix")
    sa.check("Tipos" not in live_policy.enabled(live_policy.default_policy()), suite,
             "tipos:off", "Tipos must remain disabled by default")
    for book in ("FortunaSK", "NikeSK"):
        pair = (book, "Tipos")
        sa.check(live_policy.cap(live_policy.default_policy(), pair) == 0
                 and is_dry_only_pair(pair) and is_dry_only_pair(pair[::-1]),
                 suite, f"tipos:{book}:default", "planning must not enable execution or automatic reversal")
        for enabled, hedge_enabled in itertools.product((False, True), repeat=2):
            policy = live_policy.default_policy()
            policy["books"][book]["enabled"] = enabled
            policy["books"]["Tipos"]["enabled"] = hedge_enabled
            sa.check((live_policy.cap(policy, pair) > 0) == (enabled and hedge_enabled),
                     suite, f"tipos:{book}:{enabled}:{hedge_enabled}", "account choices not independent")
    for confirmed, at, kickoff, expected in (
        (-1, 0, 60, False), (0, 0, 60, True), (1, 0, 60, False),
        (0, 14.999, 60, True), (0, 15, 60, False), (1, 10, 10, False),
    ):
        sa.check(live_policy.fresh_hedge(now, now + confirmed, now + at, now + kickoff) is expected,
                 suite, f"hedge:{confirmed}:{at}:{kickoff}", "wrong final hedge freshness")
    # 4. Real PilotLedgerBridge Synottip-as-Leg1 rejections & Leg-2 acceptance + PilotStore locked-adapter check
    with _real_tmpdir("r35_1_led_") as td:
        tmp = Path(os.path.realpath(td))
        clock = lambda: now
        ledger, bridge, _ids = _setup_6_sk_ledger(tmp, clock)
        try:
            t_us = int(now * 1_000_000)
            # record_leg1_placed rejects Synottip
            try:
                bridge.record_leg1_placed(PilotLegFill(
                    audit_attempt_id="syn-l1", bookmaker="Synottip", ticket_id="S-1",
                    stake_cents=700, odds=Decimal("2.10"), accepted_us=t_us, home="A", away="B",
                ))
                sa.check(False, suite, "ledger:leg1_synottip", "expected PilotLedgerError")
            except PilotLedgerError as exc:
                sa.check(exc.code == "invalid_leg1_bookmaker", suite, "ledger:leg1_synottip", f"got code={exc.code}")
            # record_submit_uncertain(phase='LEG1') rejects Synottip
            try:
                bridge.record_submit_uncertain(PilotUncertainRecord(
                    audit_attempt_id="syn-unc1", bookmaker="Synottip", phase="LEG1",
                    stake_cents=700, effective_us=t_us, reason="timeout", home="A", away="B",
                ))
                sa.check(False, suite, "ledger:unc1_synottip", "expected PilotLedgerError")
            except PilotLedgerError as exc:
                sa.check(exc.code == "invalid_phase_bookmaker", suite, "ledger:unc1_synottip", f"got code={exc.code}")
            # record_leg1_storno_confirmed rejects Synottip
            try:
                bridge.record_leg1_storno_confirmed(PilotStornoConfirmed(
                    audit_attempt_id="syn-st", leg1_op_id="00000000-0000-4000-8000-000000000001",
                    leg1_bt_ticket_id="00000000-0000-4000-8000-000000000002", leg1_ticket_id="S-1",
                    bookmaker="Synottip", refunded_cents=700, cancelled_us=t_us, refunded_us=t_us,
                    cancellation_ref="c1", ledger_refund_ref="r1",
                ))
                sa.check(False, suite, "ledger:storno_synottip", "expected StornoConfirmationError")
            except StornoConfirmationError:
                sa.check(True, suite, "ledger:storno_synottip", "ok")
            # record_needs_manual rejects Synottip
            try:
                bridge.record_needs_manual(PilotManualRequired(
                    audit_attempt_id="syn-man", leg1_op_id="00000000-0000-4000-8000-000000000001",
                    leg1_bt_ticket_id="00000000-0000-4000-8000-000000000002", leg1_ticket_id="S-1",
                    bookmaker="Synottip", status="NEEDS_MANUAL", reason="test", effective_us=t_us,
                ))
                sa.check(False, suite, "ledger:manual_synottip", "expected PilotLedgerError")
            except PilotLedgerError as exc:
                sa.check(exc.code == "invalid_leg1_bookmaker", suite, "ledger:manual_synottip", f"got code={exc.code}")

            # record_arb_complete allows Synottip as Leg 2 with every cancellable SK book as Leg 1
            for i, b1 in enumerate(b for b in SK_BOOKS if b != "Synottip"):
                aid = f"syn-leg2-{i}"
                r1 = bridge.record_leg1_placed(PilotLegFill(
                    audit_attempt_id=aid, bookmaker=b1, ticket_id=f"L1-{i}",
                    stake_cents=700, odds=Decimal("2.15"), accepted_us=t_us - 100 + i, home="A", away="B",
                ))
                r2 = bridge.record_arb_complete(PilotArbComplete(
                    audit_attempt_id=aid, leg1_op_id=r1.op_id, leg1_bt_ticket_id=r1.ticket_id,
                    leg1_ticket_id=f"L1-{i}", leg1_stake_cents=700, leg1_odds=Decimal("2.15"),
                    leg2_fill=PilotLegFill(
                        audit_attempt_id=aid, bookmaker="Synottip", ticket_id=f"L2-{i}",
                        stake_cents=700, odds=Decimal("2.10"), accepted_us=t_us - 100 + i, home="A", away="B",
                    ),
                    guaranteed_net_profit_cents=70,
                ))
                sa.check(r2.status == "arb_complete", suite, f"ledger:syn_leg2:{b1}", f"got {r2.status}")
                trans += 2
        finally:
            ledger.close()

    # PilotStore schema CHECK AND claim_submit reject forbidden Leg 1
    for book in ("Stake", "Synottip"):
        with _real_tmpdir("r35_1_claim_") as td:
            tmp = Path(os.path.realpath(td))
            env = {PHASE_B_LIVE_EXECUTION_ENV: "1"}
            store = PilotStore(tmp / "pilot_state.sqlite3", env=env, clock=lambda: now)
            try:
                base_vals = (
                    "att-lock", "exec-lock", "LIVE", "IN_PROGRESS", None, now, None,
                    "2026-12-16", "A - B", "soccer", "totals_2.5",
                    book, "FortunaSK",
                    None, None, None, None, None, None, None, None,
                    0, "NONE", 0, 0, "test", None, "{}",
                )
                # 1) Stock SQLite STRICT CHECK constraint refuses forbidden first legs
                ddl_blocked = False
                try:
                    with store._lock, store._conn:
                        store._conn.execute(
                            "INSERT INTO pilot_attempts VALUES(" + ",".join("?" for _ in base_vals) + ")",
                            base_vals,
                        )
                except sqlite3.IntegrityError:
                    ddl_blocked = True
                sa.check(ddl_blocked, suite, f"claim_ddl_check:{book}", "pilot_attempts CHECK must block locked LIVE leg1")

                # 2) Even if CHECK constraint is absent, claim_submit() itself rejects forbidden first legs
                with store._lock, store._conn:
                    store._conn.execute("PRAGMA foreign_keys=OFF")
                    store._conn.execute("DROP TABLE pilot_submit_intents")
                    store._conn.execute("DROP TABLE pilot_attempts")
                    store._conn.execute(
                        "CREATE TABLE pilot_attempts ("
                        "attempt_id TEXT PRIMARY KEY, execution_id TEXT NOT NULL UNIQUE, "
                        "mode TEXT NOT NULL, status TEXT NOT NULL, execution_state TEXT, "
                        "started_at REAL NOT NULL, finished_at REAL, bratislava_date TEXT NOT NULL, "
                        "match_name TEXT NOT NULL, sport TEXT NOT NULL, market TEXT NOT NULL, "
                        "leg1_bookmaker TEXT NOT NULL, leg2_bookmaker TEXT NOT NULL, "
                        "leg1_ticket_id TEXT, leg2_ticket_id TEXT, leg1_bt_op_id TEXT, leg1_bt_ticket_id TEXT, "
                        "leg1_stake_cents INTEGER, leg2_stake_cents INTEGER, total_stake_cents INTEGER, "
                        "guaranteed_net_cents INTEGER, unverified_pilot_override INTEGER NOT NULL, "
                        "anomaly_code TEXT NOT NULL, halt_triggered INTEGER NOT NULL, "
                        "counts_toward_daily_cap INTEGER NOT NULL, reason TEXT NOT NULL, "
                        "audit_dir TEXT, meta_json TEXT NOT NULL)"
                    )
                    store._conn.execute(
                        "CREATE TABLE pilot_submit_intents ("
                        "attempt_id TEXT NOT NULL, phase TEXT NOT NULL, opportunity_hash TEXT NOT NULL, "
                        "intent_id TEXT NOT NULL UNIQUE, bookmaker TEXT NOT NULL, cents INTEGER NOT NULL, "
                        "submitted_at REAL NOT NULL, observed_cents INTEGER, outcome TEXT, "
                        "PRIMARY KEY(attempt_id, phase), UNIQUE(opportunity_hash, phase))"
                    )
                    store._conn.execute("PRAGMA foreign_keys=ON")
                    store._conn.execute(
                        "UPDATE pilot_config SET dry_run=0, live_enabled=1, halted=0, max_stake_eur=15, active_attempt_id='att-lock' WHERE id=1"
                    )
                    store._conn.execute(
                        "INSERT INTO pilot_attempts VALUES(" + ",".join("?" for _ in base_vals) + ")",
                        base_vals,
                    )
                try:
                    store.claim_submit("att-lock", "opp-lock", "LEG1", "int-1", 500, now)
                    sa.check(False, suite, f"claim_locked:{book}", "expected PilotConflictError")
                except PilotConflictError as exc:
                    sa.check(exc.code == "submit_blocked" and "Locked" in str(exc), suite, f"claim_locked:{book}", f"got {exc.code}: {exc}")
                trans += 1
            finally:
                store.close()

    # 5. Real PilotEngine LIVE pre-submit & post-Leg-1 receipt barriers
    for label, prep_patch in (
        ("prep_storno_false", {"storno_available": False}),
        ("prep_storno_none", {"storno_available": None}),
        ("prep_deadline_expired", {"storno_deadline_at": now}),
    ):
        with _real_tmpdir("r35_1_pre_") as td:
            fa = MockPilotAdapter("FortunaSK", emit_screenshots=False)
            na = MockPilotAdapter("NikeSK", emit_screenshots=False)
            engine, store, journal, _, _, bt_led = eng._setup_live_engine(
                os.path.realpath(td), fortuna=fa, nike=na, with_real_ledger_and_telegram=True
            )
            try:
                orig_prep = fa.prepare_leg

                def _patched_prep(*args: Any, _orig: Any = orig_prep, _patch: dict[str, Any] = prep_patch, **kw: Any) -> Any:
                    res = _orig(*args, **kw)
                    if "storno_deadline_at" in _patch:
                        return replace(res, ticket_storno_deadline_at=_patch["storno_deadline_at"])
                    return replace(res, **_patch)

                with patch.object(fa, "prepare_leg", _patched_prep):
                    res = engine.execute_opportunity(eng._make_opp(now_ts=now), now_ts=now)
                sa.check(res.status == PilotAttemptStatus.ABORTED, suite, f"barrier:{label}:status", f"got {res.status} {res.reason}")
                sa.check(len(fa.submit_calls) + len(na.submit_calls) == 0, suite, f"barrier:{label}:zero_submits", "submits must be 0")
                trans += 1
            finally:
                for o in (store, journal, bt_led):
                    if o is not None:
                        o.close()

    for label, sub_patch in (
        ("receipt_storno_false", {"storno_activated": False}),
        ("receipt_deadline_expired", {"ticket_storno_deadline_at": now}),
    ):
        with _real_tmpdir("r35_1_post1_") as td:
            fa = MockPilotAdapter("FortunaSK", emit_screenshots=False)
            na = MockPilotAdapter("NikeSK", emit_screenshots=False)
            engine, store, journal, _, _, bt_led = eng._setup_live_engine(
                os.path.realpath(td), fortuna=fa, nike=na, with_real_ledger_and_telegram=True
            )
            try:
                orig_sub = fa.submit_leg

                def _patched_sub(*args: Any, _orig: Any = orig_sub, _patch: dict[str, Any] = sub_patch, **kw: Any) -> Any:
                    return replace(_orig(*args, **kw), **_patch)

                with patch.object(fa, "submit_leg", _patched_sub):
                    res = engine.execute_opportunity(eng._make_opp(now_ts=now), now_ts=now)
                sa.check(res.halt_triggered is True, suite, f"post1:{label}:halt", f"expected halt, got {res}")
                sa.check(len(na.submit_calls) == 0, suite, f"post1:{label}:no_leg2", "Leg 2 must not be submitted")
                sa.check(len(fa.cancel_calls) == 0, suite, f"post1:{label}:no_cancel", "0 cancels allowed when unprotected/expired")
                exp_map = engine.ledger_bridge.exposure_cents()
                sa.check(exp_map["FortunaSK"] == res.leg1_accepted_cents and exp_map["FortunaSK"] > 0, suite, f"post1:{label}:exposure", f"exp={exp_map} l1={res.leg1_accepted_cents}")
                trans += 1
            finally:
                for o in (store, journal, bt_led):
                    if o is not None:
                        o.close()

    sa.record_suite(suite, seqs, trans, sa.assertions - a0, d0)


def _suite_receipt_reload(sa: _StatsAdapter) -> None:
    """Run the actual journal gates in both R35 and the execution verifier."""
    from surebet.execution import ExecutionJournal, ExecutionStateMachine, SubmissionProof
    from surebet.execution.tests_state_machine import ReceiptProtectionTests, load_legacy_leg2

    suite = "receipt_reload"
    a0, d0 = sa.assertions, sa.div_count()
    seqs = trans = 0
    fixture = ReceiptProtectionTests()
    fixture.setUp()
    t = fixture.now
    for path in ("protected", "refused", "direct", "recovered"):
        for checked in ((True, False) if path in ("protected", "refused") else (False,)):
            seqs += 1
            case = f"{path}:{checked}"
            with _real_tmpdir("r35_reload_") as tmp:
                db = Path(tmp) / "old.db"
                with ExecutionJournal(db) as j:
                    if path in ("direct", "recovered"):
                        load_legacy_leg2(j)
                    else:
                        phase = 1 if path == "protected" else 2
                        sm = fixture._uncertain(j, phase)
                        if phase == 1:
                            fixture._accept(sm, "confirmed")
                            sm.fail_leg2_prepare("failed", t+3)
                        else:
                            proof = SubmissionProof("Tipos", "query", t+4, intent_id="pair:LEG2", fixture="f",
                                market_id="m", selection_id="away", outcome="away", evidence_type="provider_rejection_receipt")
                            sm.reconcile_leg2("query", t+4, outcome="rejected", proof=proof)
                        if not checked:
                            j.connection.execute("UPDATE executions SET runtime_json=json_remove(runtime_json,?)",
                                                 (f"$.leg{phase}_receipt_checked",))
                with ExecutionJournal(db) as j:
                    sm = ExecutionStateMachine(j, "pair")
                    if path != "direct":
                        sm, _ = ExecutionStateMachine.recover(j, "pair", now_ts=t+5)
                    if path in ("protected", "refused"):
                        out = sm.begin_storno("cancel", t+5)
                    else:
                        terms = dict(ticket_id="second", accepted_cents=1000, accepted_odds="2.10", accepted_at=t+6)
                        if path == "direct":
                            out = sm.confirm_leg2("fill", t+6, **terms)
                        else:
                            proof = SubmissionProof("Tipos", "query", t+6, intent_id="pair:LEG2",
                                fixture="f", market_id="m", selection_id="away", outcome="away", **terms)
                            out = sm.reconcile_leg2("fill", t+6, outcome="confirmed", proof=proof, **terms)
                        sa.check(sm.runtime["leg1_ticket_id"] == "foreign" and sm.runtime["leg2_ticket_id"] == "second",
                                 suite, case, "lost ticket evidence")
                    expected = "STORNO_SUBMITTING" if checked else "MANUAL_INTERVENTION_REQUIRED"
                    sa.check(out.state.value == expected and out.external_submit_allowed is checked, suite, case,
                             "unchecked reconciliation authorized continuation or hid a checked one")
                    j.verify_execution_integrity("pair")
                    trans += len(j.list_entries("pair"))
    sa.record_suite(suite, seqs, trans, sa.assertions - a0, d0)


def _suite_receipt_clock(sa: _StatsAdapter) -> None:
    """Local receipt is supplied independently, including for previously downgraded replies."""
    from surebet.execution.adapter import LegRole
    from surebet.execution.pilot_contracts import PilotSubmitRequest, PilotSubmitStatus, parse_submit_receipt
    from surebet.execution.pilot_engine import _resolve_leg1_storno_deadline

    suite = "receipt_clock"
    a0, d0 = sa.assertions, sa.div_count()
    seqs = 0
    t = 1797418800
    ids = dict(fixture="f", market_id="m", selection_id="s", outcome="home")
    for role, book in ((LegRole.LEG1, "TipsportSK"), (LegRole.LEG2, "NikeSK")):
        req = PilotSubmitRequest("a", "pair", "intent", "cmd", role, book, 500, Decimal("2.10"), t, **ids)
        fill = dict(status="ACCEPTED", bookmaker=book, observed_at=t+1, accepted_at=t, ticket_id="ticket",
                    accepted_cents=500, accepted_odds="2.10", **ids)
        for fault, change in (
            ("valid", {}), ("skew", dict(accepted_at=t-2)),
            ("old", dict(accepted_at=1)), ("old_bound", dict(accepted_at=1, intent_id="intent")),
            ("future", dict(observed_at=t+300, accepted_at=t+300)), ("ms", dict(observed_at=t*1000)),
            ("malformed", dict(accepted_at="invalid")), ("missing", dict(observed_at=None)),
            ("alias", dict(bookmaker=book+"2", status="UNCERTAIN")), ("dry", dict(dry_run=True)),
            ("bad_limit", dict(ticket_storno_deadline_at="invalid")), ("conflict", dict(
                ticket_storno_deadline_at=t+300, storno_deadline_at=t+1)),
        ):
            seqs += 1
            case = f"{role.value}:{fault}"
            result = parse_submit_receipt(fill | change, req, received=t+1)
            allowed = fault == "valid" or (role == LegRole.LEG1 and fault == "skew")
            expected = PilotSubmitStatus.ACCEPTED if allowed else PilotSubmitStatus.UNCERTAIN
            sa.check(result.status == expected, suite, case, "incorrect receipt disposition")
            sa.check((result.ticket_id, result.accepted_cents) == ("ticket", 500)
                     and result.audit_identity(req)["mismatches"] == (["bookmaker"] if fault == "alias" else []),
                     suite, case, "lost or substituted evidence")
            if not allowed:
                sa.check(result.ticket_storno_deadline_at is None and result.storno_activated is None,
                         suite, case, "protection on uncertain receipt")
            elif fault == "skew":
                limit = _resolve_leg1_storno_deadline(book, result.accepted_at, submitted_at=t,
                    ticket_deadline_at=t+600, storno_activated=True)
                sa.check(limit == t+28, suite, case, "skew extended conditional protection")
        for duration, deadline, expected in ((600, None, 30), (60, 300, 60), (60, 8, 8), (10, None, 10)):
            if role == LegRole.LEG1:
                seqs += 1
                wire = None if deadline is None else t+deadline
                result = parse_submit_receipt(dict(fill, ticket_storno_deadline_at=None, storno_deadline_at=wire,
                    storno_activated=True, storno_window_seconds=duration), req, received=t+1)
                limit = _resolve_leg1_storno_deadline(book, t, event_start_at=t+3600, storno_activated=result.storno_activated,
                    ticket_deadline_at=result.ticket_storno_deadline_at, window_seconds=result.storno_window_seconds)
                sa.check(result.ticket_storno_deadline_at == wire and limit == t+expected, suite,
                         f"{duration}:{deadline}", "duration granted or extended protection")
    sa.record_suite(suite, seqs, 0, sa.assertions - a0, d0)


def _suite_submit_receipt(sa: _StatsAdapter) -> None:
    """Compare wrong_submit_receipt_manual to actual pilot transitions and side effects."""
    from surebet.execution import tests_pilot_engine as eng
    from surebet.execution.adapters.base import AdapterSubmitStatus, SubmitLegResult
    from surebet.execution.pilot_contracts import MockPilotAdapter, PilotAttemptStatus, PilotSubmitStatus, submit_selection_matches

    suite = "native_submit_receipt"
    a0, d0 = sa.assertions, sa.div_count()
    seqs = trans = 0
    for book, status in itertools.product(("FortunaSK", "NikeSK"), ("ACCEPTED", "CAPPED", "REJECTED")):
        seqs += 1
        ids = dict(fixture="f", market_id="m", selection_id="s", outcome="home")
        terms = {} if status == "REJECTED" else dict(ticket_id="ticket", accepted_stake_cents=500,
                                                      accepted_odds=Decimal("2.10"), accepted_at=eng.T0)
        answer = SubmitLegResult(AdapterSubmitStatus(status), book + "2", False, eng.T0, **ids, **terms)
        sa.check(not submit_selection_matches(dict(bookmaker=book, **ids), answer), suite,
                 f"{book}:{status}:alias", "adapter erased the original bookmaker before binding")
    for phase, status, field in itertools.product(
        ("LEG1", "LEG2"), (PilotSubmitStatus.ACCEPTED, PilotSubmitStatus.CAPPED, PilotSubmitStatus.REJECTED),
        ("bookmaker", "fixture", "market_id", "selection_id", "outcome", "intent_id",
         "accepted_at", "observed_at", "ticket_storno_deadline_at"),
    ):
        values = (None, "other")
        if field == "bookmaker":
            values = ("NikeSK" if phase == "LEG1" else "FortunaSK",)
        elif field == "intent_id":
            values = ("other",)  # Absence on refusals is tested in direct_refusal.
        elif field in ("accepted_at", "observed_at", "ticket_storno_deadline_at"):
            if status == PilotSubmitStatus.REJECTED:
                continue
            values = {"accepted_at": (0, "after_observation"), "observed_at": (eng.T0 - 1, eng.T0 * 1000),
                      "ticket_storno_deadline_at": ((eng.T0 + 1) * 1000,)}[field]
        for value in values:
            seqs += 1
            case = f"{phase}:{status.value}:{field}:{value}"
            with _real_tmpdir("r35_receipt_") as td:
                fa = MockPilotAdapter("FortunaSK", emit_screenshots=False)
                na = MockPilotAdapter("NikeSK", emit_screenshots=False)
                engine, store, journal, audits, _, ledger = eng._setup_live_engine(
                    os.path.realpath(td), fortuna=fa, nike=na, with_real_ledger_and_telegram=True)
                try:
                    adapter = fa if phase == "LEG1" else na
                    adapter.submit_status = status
                    submit = adapter.submit_leg

                    def wrong_receipt(*args: Any, **kwargs: Any) -> Any:
                        reply = submit(*args, **kwargs)
                        if field == "observed_at" and value < eng.T0:
                            return replace(reply, observed_at=value, accepted_at=value)
                        changed = math.nextafter(reply.observed_at, math.inf) if value == "after_observation" else value
                        return replace(reply, **{field: changed})

                    with patch.object(adapter, "submit_leg", wrong_receipt):
                        result = engine.execute_opportunity(eng._make_opp(), now_ts=eng.T0)
                    entries = journal.list_entries(result.execution_id)
                    trans += len(entries)
                    sa.check(result.status == PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED and result.halt_triggered,
                             suite, case, "unbound response did not halt")
                    sa.check([e.to_state.value for e in entries[-2:]] == [
                        phase + "_UNCERTAIN", "MANUAL_INTERVENTION_REQUIRED"], suite, case, "wrong journal path")
                    summary_path = audits.audit_root / result.attempt_id / "attempt.json"
                    if not summary_path.is_file():
                        sa.check(False, suite, case, "invalid response prevented audit completion")
                        continue
                    summary = json.loads(summary_path.read_text())
                    identity = summary[phase.lower()].get("submit_identity", {})
                    if field in ("intent_id", "accepted_at", "observed_at", "ticket_storno_deadline_at"):
                        sa.check(identity.get("mismatches") == [] and "other" not in json.dumps(identity),
                                 suite, case, "wrong intent or timing misreported as a different selection")
                    else:
                        sa.check(field in identity.get("mismatches", ()) and identity["planned"][field] != identity["observed"][field]
                                 and "other" not in json.dumps(identity), suite, case, "receipt identity not separated")
                    sa.check(len(fa.submit_calls) == 1 and len(na.submit_calls) == int(phase == "LEG2")
                             and not fa.cancel_calls and not na.cancel_calls
                             and len(journal.list_intents(result.execution_id)) == (1 if phase == "LEG1" else 2),
                             suite, case, "additional submit or cancellation after ambiguous response")
                    journal.verify_execution_integrity(result.execution_id)
                finally:
                    for obj in (store, journal, ledger):
                        obj.close()
    sa.record_suite(suite, seqs, trans, sa.assertions - a0, d0)


def _suite_direct_refusal(sa: _StatsAdapter) -> None:
    """Direct refusal refinement: same selection alone does not close an intent."""
    from surebet.execution import tests_pilot_engine as eng
    from surebet.execution.pilot_contracts import MockPilotAdapter, PilotSubmitStatus

    suite = "direct_refusal"
    a0, d0 = sa.assertions, sa.div_count()
    seqs = trans = 0
    for phase, fault in itertools.product(("LEG1", "LEG2"), ("bound", "foreign", "absent", "early", "late", "terms")):
        seqs += 1
        case = f"{phase}:{fault}"
        with _real_tmpdir("r35_refusal_") as td:
            fa = MockPilotAdapter("FortunaSK", emit_screenshots=False)
            na = MockPilotAdapter("NikeSK", emit_screenshots=False)
            engine, store, journal, _, _, ledger = eng._setup_live_engine(
                os.path.realpath(td), fortuna=fa, nike=na, with_real_ledger_and_telegram=True)
            try:
                adapter = fa if phase == "LEG1" else na
                adapter.submit_status = PilotSubmitStatus.REJECTED
                submit = adapter.submit_leg

                def refuse(request: Any, **kwargs: Any) -> Any:
                    reply = submit(request, **kwargs)
                    change = {"foreign": dict(intent_id="other"), "absent": dict(intent_id=None),
                              "early": dict(observed_at=request.submitted_at - 1),
                              "late": dict(observed_at=request.submitted_at + 15),
                              "terms": dict(storno_activated=True)}
                    return replace(reply, **change.get(fault, {}))

                with patch.object(adapter, "submit_leg", refuse):
                    result = engine.execute_opportunity(eng._make_opp(), now_ts=eng.T0)
                entries = journal.list_entries(result.execution_id)
                trans += len(entries)
                states = [entry.to_state.value for entry in entries]
                bound = fault == "bound"
                if bound:
                    expected = "ABORTED" if phase == "LEG1" else "STORNO_CONFIRMED"
                    sa.check(states[-1] == expected and not result.halt_triggered, suite, case, "lost bound refusal")
                else:
                    sa.check(states[-2:] == [phase + "_UNCERTAIN", "MANUAL_INTERVENTION_REQUIRED"]
                             and result.halt_triggered, suite, case, "unbound refusal authorized a transition")
                sa.check(len(fa.submit_calls) == 1 and len(na.submit_calls) == int(phase == "LEG2")
                         and len(fa.cancel_calls) == int(bound and phase == "LEG2") and not na.cancel_calls,
                         suite, case, "unexpected external action")
                journal.verify_execution_integrity(result.execution_id)
            finally:
                for obj in (store, journal, ledger):
                    obj.close()
    sa.record_suite(suite, seqs, trans, sa.assertions - a0, d0)


def _suite_multiple_receipts(sa: _StatsAdapter) -> None:
    """Compare multiple_receipts_manual with actual post-press classification."""
    from surebet.execution.adapters.tests_adapters import FakeElement
    from surebet.execution.adapters.tests_r36_submit import leg
    from surebet.execution.adapters.base import AdapterSubmitStatus

    suite = "multiple_submit_receipts"
    a0, d0 = sa.assertions, sa.div_count()
    seqs = 0
    for role, first, second in itertools.product(("LEG1", "LEG2"), ("accepted", "rejected"), ("accepted", "rejected")):
        seqs += 1
        case = f"{role}:{first}:{second}"
        driver, state, adapter, prepared = leg("NikeSK")
        adapter.receipt_binding_verified = True  # Simulated DOM only.
        rows = [FakeElement(attrs={"data-ticket-status": status, "data-ticket-id": f"T-{idx}",
                                   "data-stake-cents": "500", "data-odds": "1.95"})
                for idx, status in enumerate((first, second))]
        state["submit_btn"].on_click = lambda _: driver.elements.update({'[data-atid="ticket-receipt"]': rows})
        result = adapter.submit_leg(prepared, dry_run=False, leg=role)
        sa.check(result.status == AdapterSubmitStatus.UNCERTAIN and result.ticket_id is None,
                 suite, case, "ambiguous receipts produced a definitive answer")
        sa.check(state["submit_btn"].click_count == 1, suite, case, "expected exactly one simulated click")
    sa.record_suite(suite, seqs, 0, sa.assertions - a0, d0)


# ---------------------------------------------------------------------------
# Suite R35-2: pilot_ledger Exposure, Settlement, Crash/Restart & Recovery
# ---------------------------------------------------------------------------

def _suite_refund_replay(sa: _StatsAdapter) -> None:
    """Interrupt each real SQLite commit boundary; replay only the accounting facts."""
    from surebet.execution.journal import StornoConfirmationError
    from surebet.execution.pilot_ledger import PilotLedgerBridge, PilotLegFill, PilotStornoConfirmed
    from surebet.execution.tests_pilot_ledger import _db_fingerprint
    from surebet.inspector.redesign import bettracker_journal
    from surebet.inspector.redesign.bettracker_store import BetError, Ledger

    class InterruptedWrite(Exception):
        pass

    suite = "refund_replay"
    a0, d0 = sa.assertions, sa.div_count()
    now = 1_800_000_000
    accepted = now * 1_000_000 - 100
    seqs = 0
    for book, stage, (stake, offset) in itertools.product(
        ("FortunaSK", "NikeSK", "Tipos"), ("decision", "credit"), ((413, 0), (700, 10), (1100, 20)),
    ):
        seqs += 1
        label = f"{book}:{stage}:{seqs}"
        with _real_tmpdir("refund_") as td:
            path = Path(td).resolve()
            ledger, bridge, ids = _setup_6_sk_ledger(path, lambda: now)
            try:
                fill = PilotLegFill(audit_attempt_id="pair", bookmaker=book, ticket_id="first",
                                    stake_cents=stake, odds=Decimal("2.10"), accepted_us=accepted, home="A", away="B")
                placed = bridge.record_leg1_placed(fill)
                proof = PilotStornoConfirmed(
                    audit_attempt_id="pair", bookmaker=book, leg1_op_id=placed.op_id,
                    leg1_bt_ticket_id=placed.ticket_id, leg1_ticket_id=fill.ticket_id, refunded_cents=stake,
                    cancellation_ref="receipt", ledger_refund_ref="credit",
                    cancelled_us=accepted + 10, refunded_us=accepted + offset,
                )
                with ledger.locked() as db:
                    before = _db_fingerprint(db)
                for field in ("cancelled_us", "refunded_us"):
                    try:
                        bridge.record_leg1_storno_confirmed(replace(proof, **{field: accepted - 1}))
                    except StornoConfirmationError:
                        with ledger.locked() as db:
                            sa.check(before == _db_fingerprint(db), suite, f"{label}:{field}", "early proof wrote data")
                    else:
                        sa.check(False, suite, f"{label}:{field}", "proof predates acceptance")

                apply = ledger.apply

                def interrupt(actor, command):
                    result = apply(actor, command)
                    if command["action"] == stage:
                        raise InterruptedWrite
                    return result

                with patch.object(ledger, "apply", interrupt):
                    try:
                        bridge.record_leg1_storno_confirmed(proof)
                    except InterruptedWrite:
                        pass
                    else:
                        raise AssertionError("missed commit boundary")
            finally:
                ledger.close()

            ledger = Ledger(path / "bettracker.sqlite3", now=lambda: now * 1_000_000)
            try:
                bridge = PilotLedgerBridge(ledger, account_ids=ids, now_us=lambda: now * 1_000_000)
                expected_open = stake if stage == "decision" else 0
                sa.check(bridge.exposure_cents()[book] == expected_open, suite, label, "incorrect restart exposure")
                first = bridge.record_leg1_storno_confirmed(proof)
                with ledger.locked() as db:
                    after = _db_fingerprint(db)
                    credit = db.execute(
                        "SELECT e.effective_us FROM payments p JOIN events e ON p.event_seq=e.seq "
                        "WHERE e.ticket=? AND p.account=? AND p.decision_seq=?",
                        (placed.ticket_id, ids[book], first.decision_seq),
                    ).fetchall()
                    audit = db.execute("SELECT COUNT(*) FROM events WHERE ticket=? AND kind='pilot_storno_confirmed'",
                                       (placed.ticket_id,)).fetchone()[0]
                    net = db.execute(
                        "SELECT SUM(cash), SUM(held), SUM(open_cost), SUM(pnl), SUM(turnover), SUM(settled_cost) "
                        "FROM entries WHERE ticket=?", (placed.ticket_id,),
                    ).fetchone()
                sa.check(len(credit) == audit == 1 and credit[0][0] == max(proof.cancelled_us, proof.refunded_us),
                         suite, label, "wrong refund timing or duplicate write")
                sa.check(tuple(net) == (0, 0, 0, 0, stake, stake) and first.state == "fully_refunded"
                         and not any(bridge.exposure_cents().values()), suite, label, "accounting mismatch")
                replay = bridge.record_leg1_storno_confirmed(proof)
                sa.check(replay.duplicate and (replay.decision_seq, replay.credit_seq, replay.meta_seq)
                         == (first.decision_seq, first.credit_seq, first.meta_seq), suite, label, "unstable replay")
                try:
                    bridge.record_leg1_storno_confirmed(replace(proof, ledger_refund_ref="conflict"))
                except BetError as exc:
                    sa.check(exc.code == "idempotency_conflict", suite, label, "wrong replay conflict")
                else:
                    sa.check(False, suite, label, "accepted changed proof")
                with ledger.locked() as db:
                    bettracker_journal.verify(db)
                    sa.check(after == _db_fingerprint(db), suite, label, "replay changed persisted facts")
            finally:
                ledger.close()
    sa.record_suite(suite, seqs, 4 * seqs, sa.assertions - a0, d0)


def _suite_r35_2_ledger(sa: _StatsAdapter) -> None:
    from surebet.execution import tests_pilot_engine as eng
    from surebet.execution.journal import ExecutionJournal
    from surebet.execution.pilot_audit import PilotAuditStore
    from surebet.execution.pilot_contracts import (
        LIVE_CAPABILITIES,
        PHASE_B_LIVE_EXECUTION_ENV,
        MockPilotAdapter,
        PilotAnomalyCode,
        PilotAttemptStatus,
        PilotSubmitStatus,
    )
    from surebet.execution.pilot_engine import PilotEngine
    from surebet.execution.pilot_ledger import (
        PilotLedgerBridge,
        PilotLedgerError,
        PilotLegFill,
        deterministic_pilot_uuid4,
    )
    from surebet.execution.pilot_store import PilotStore
    from surebet.inspector.redesign import bettracker_journal as bt_journal
    from surebet.inspector.redesign.bettracker_store import BetError, Ledger

    suite = "r35_pilot_ledger_exposure_crash"
    a0, d0 = sa.assertions, sa.div_count()
    seqs = 0
    trans = 0
    now = eng.T0
    stake = 700

    # 1. Exhaustive settlement matrix
    outcomes = ("WIN", "LOSS", "VOID", "REFUND", "POSTPONED", "PUSH")
    gross_opts = (0, 500, 700, 1500)
    credit_opts = ("none", "valid", "dup_ev", "balance_delta")
    with _real_tmpdir("r35_2_settle_") as td:
        tmp = Path(os.path.realpath(td))
        clock_box = [now]
        ledger, bridge, _ids = _setup_6_sk_ledger(tmp, lambda: clock_box[0])
        try:
            idx = 0
            for outcome, gross, cred_kind in itertools.product(outcomes, gross_opts, credit_opts):
                seqs += 1
                idx += 1
                clock_box[0] += 10.0
                t_us = int(clock_box[0] * 1_000_000)
                aid = f"settle-{idx}"
                placed = bridge.record_leg1_placed(PilotLegFill(
                    audit_attempt_id=aid, bookmaker="FortunaSK", ticket_id=f"T-{idx}",
                    stake_cents=stake, odds=Decimal("2.15"), accepted_us=t_us, home="A", away="B",
                ))
                ev_ref = f"ev-{idx}"
                cred_ref = {
                    "none": None,
                    "valid": f"cr-{idx}",
                    "dup_ev": ev_ref,
                    "balance_delta": "balance_delta_wallet",
                }[cred_kind]

                if outcome == "POSTPONED":
                    expected_ok = (gross == 0 and cred_kind == "none")
                    exp_after_exposure = stake
                    exp_pnl = 0
                elif outcome == "LOSS":
                    expected_ok = (gross == 0 and cred_kind == "none")
                    exp_after_exposure = 0
                    exp_pnl = -stake
                elif outcome == "WIN":
                    expected_ok = (gross > stake and cred_kind == "valid")
                    exp_after_exposure = 0
                    exp_pnl = gross - stake
                else:  # VOID, REFUND, PUSH
                    expected_ok = (gross == stake and cred_kind == "valid")
                    exp_after_exposure = 0
                    exp_pnl = 0

                before_exp = bridge.exposure_cents()["FortunaSK"]
                settle_us = int((clock_box[0] + 1.0) * 1_000_000)
                clock_box[0] += 2.0
                try:
                    bridge.reconcile_ticket(
                        outcome,
                        ticket_id=placed.ticket_id,
                        at_us=settle_us,
                        evidence_ref=ev_ref,
                        gross_cents=gross,
                        credit_ref=cred_ref,
                    )
                    got_ok = True
                except (PilotLedgerError, BetError):
                    got_ok = False
                sa.check(got_ok == expected_ok, suite, f"settle:{outcome}:g={gross}:c={cred_kind}", f"got_ok={got_ok} exp={expected_ok}")
                with ledger.locked() as db:
                    bt_journal.verify(db)
                    pnl_row = db.execute("SELECT COALESCE(SUM(pnl),0) FROM entries WHERE ticket=?", (placed.ticket_id,)).fetchone()[0]
                    open_row = db.execute("SELECT COALESCE(SUM(open_cost+held),0) FROM entries WHERE ticket=?", (placed.ticket_id,)).fetchone()[0]
                if got_ok:
                    sa.check(open_row == exp_after_exposure, suite, f"settle_exp:{outcome}:g={gross}:c={cred_kind}", f"open={open_row} exp={exp_after_exposure}")
                    sa.check(pnl_row == exp_pnl, suite, f"settle_pnl:{outcome}:g={gross}:c={cred_kind}", f"pnl={pnl_row} exp={exp_pnl}")
                    # Idempotent replay (skip POSTPONED replay check with same ref only)
                    if outcome != "POSTPONED":
                        bridge.reconcile_ticket(
                            outcome,
                            ticket_id=placed.ticket_id,
                            at_us=settle_us,
                            evidence_ref=ev_ref,
                            gross_cents=gross,
                            credit_ref=cred_ref,
                        )
                        with ledger.locked() as db:
                            bt_journal.verify(db)
                            pnl_rep = db.execute("SELECT COALESCE(SUM(pnl),0) FROM entries WHERE ticket=?", (placed.ticket_id,)).fetchone()[0]
                        sa.check(pnl_rep == exp_pnl, suite, f"settle_replay:{outcome}:{idx}", f"pnl_rep={pnl_rep} != {exp_pnl}")
                        # Post-settlement POSTPONED MUST be rejected
                        post_rejected = False
                        try:
                            bridge.reconcile_ticket(
                                "POSTPONED",
                                ticket_id=placed.ticket_id,
                                at_us=int(clock_box[0] * 1_000_000),
                                evidence_ref=f"late-post-{idx}",
                            )
                        except (PilotLedgerError, BetError):
                            post_rejected = True
                        sa.check(post_rejected, suite, f"post_after_settle:{outcome}:{idx}", "POSTPONED after settlement must fail")
                else:
                    # Failed settlement must leave exposure untouched!
                    after_exp = bridge.exposure_cents()["FortunaSK"]
                    sa.check(after_exp == before_exp, suite, f"settle_reject_noop:{outcome}:g={gross}:c={cred_kind}", f"{after_exp} != {before_exp}")
                    sa.check(open_row == stake and pnl_row == 0, suite, f"settle_reject_ticket:{outcome}:{idx}", f"open={open_row} pnl={pnl_row}")
                trans += 1
        finally:
            ledger.close()

    # 2. Per-bookmaker (all 6 SK) & GLOBAL exposure cap enforcement (exact boundary vs +1)
    with _real_tmpdir("r35_2_caps_") as td:
        tmp = Path(os.path.realpath(td))
        fa = MockPilotAdapter("FortunaSK", emit_screenshots=False)
        na = MockPilotAdapter("NikeSK", emit_screenshots=False)
        engine, store, journal, _, _, bt_led = eng._setup_live_engine(
            str(tmp), fortuna=fa, nike=na, with_real_ledger_and_telegram=True
        )
        try:
            res = engine.execute_opportunity(eng._make_opp(opp_id="cap-seed", now_ts=now), now_ts=now)
            sa.check(res.status == PilotAttemptStatus.HEDGED, suite, "caps:seed_hedged", res.reason)
            exposure = engine.ledger_bridge.exposure_cents()
            total_exp = sum(exposure.values())
            store.update_config({'mode': 'dry_run'})
            for book in SK_BOOKS:
                store.set_exposure_limit(book, exposure[book] + 100)
                sa.check(store.submit_block("cap-new", exposure, {book: 100}) == "", suite, f"caps:{book}:exact", "cap exact must pass")
                sa.check(store.submit_block("cap-new", exposure, {book: 101}) == f"exposure_limit:{book}", suite, f"caps:{book}:plus1", "cap+1 must block")
                store.set_exposure_limit(book, 12500)
            store.set_exposure_limit("GLOBAL", total_exp + 200)
            sa.check(store.submit_block("cap-glob", exposure, {"FortunaSK": 100, "NikeSK": 100}) == "", suite, "caps:GLOBAL:exact", "GLOBAL exact must pass")
            sa.check(store.submit_block("cap-glob", exposure, {"FortunaSK": 100, "NikeSK": 101}) == "exposure_limit:GLOBAL", suite, "caps:GLOBAL:plus1", "GLOBAL+1 must block")
            # Real engine check against GLOBAL and per-book caps
            store.set_exposure_limit("GLOBAL", total_exp)
            store.update_config({'mode': 'live'})
            blocked_res = engine.execute_opportunity(eng._make_opp(opp_id="cap-eng-g", fixture_suffix='g', home='Gamma', leg1_home='Gamma', leg2_home='Gamma', now_ts=now), now_ts=now)
            sa.check("exposure_limit:GLOBAL" in blocked_res.reason, suite, "caps:engine_GLOBAL", f"got {blocked_res.reason}")
            store.update_config({'mode': 'dry_run'})
            store.set_exposure_limit("GLOBAL", 40000)
            store.set_exposure_limit("NikeSK", exposure["NikeSK"])
            store.update_config({'mode': 'live'})
            blocked_n = engine.execute_opportunity(eng._make_opp(opp_id="cap-eng-n", fixture_suffix='n', home='Nu', leg1_home='Nu', leg2_home='Nu', now_ts=now), now_ts=now)
            sa.check("exposure_limit:NikeSK" in blocked_n.reason, suite, "caps:engine_NikeSK", f"got {blocked_n.reason}")
            sa.check(len(fa.submit_calls) == 1, suite, "caps:engine_no_extra_submits", f"submits={len(fa.submit_calls)}")
            seqs += 1
            trans += 4
        finally:
            for o in (store, journal, bt_led):
                if o is not None:
                    o.close()

    # 3. Crash/restart boundaries & AMBIGUOUS_SUBMIT (incl. unbounded overfill > planned)
    def _restart_env(root: Path, fa: Any, na: Any, ts: float):
        env = {PHASE_B_LIVE_EXECUTION_ENV: "1"}
        clk = lambda: ts
        st = PilotStore(root / "pilot_state.sqlite3", env=env, clock=clk)
        jr = ExecutionJournal(root / "pilot_journal.sqlite3")
        ld = Ledger(root / "bettracker.sqlite3", now=lambda: int(clk() * 1_000_000))
        eng_obj = PilotEngine(
            st, jr, PilotAuditStore(root / "audit"),
            fortuna_adapter=fa, nike_adapter=na,
            ledger_bridge=PilotLedgerBridge(ld),
            env=env, clock=clk,
        )
        return eng_obj, st, jr, ld

    # 3a. Crash before submit, after observe (overfill 1400 > planned), after ledger commit before resolve_submit
    for phase in (1, 2):
        for kind in ("before_submit", "after_observe_overfill", "after_ledger_before_resolve"):
            with _real_tmpdir("r35_2_crash_") as td:
                tmp = Path(os.path.realpath(td))
                fa = MockPilotAdapter("FortunaSK", emit_screenshots=False)
                na = MockPilotAdapter("NikeSK", emit_screenshots=False)
                engine, store, journal, _, _, bt_led = eng._setup_live_engine(
                    str(tmp), fortuna=fa, nike=na, with_real_ledger_and_telegram=True
                )
                assert bt_led is not None
                target_ad = fa if phase == 1 else na
                orig_sub = target_ad.submit_leg
                try:
                    crashed = False
                    if kind == "before_submit":
                        with patch.object(target_ad, "submit_leg", side_effect=KeyboardInterrupt):
                            try:
                                engine.execute_opportunity(eng._make_opp(opp_id=f"c-{phase}-{kind}", now_ts=now), now_ts=now)
                            except KeyboardInterrupt:
                                crashed = True
                        expected_claim_exp = store.pending_submits()[0]["cents"]
                    elif kind == "after_observe_overfill":
                        def _unc_over(*args: Any, _o: Any = orig_sub, **kw: Any) -> Any:
                            return replace(_o(*args, **kw), status=PilotSubmitStatus.UNCERTAIN, accepted_cents=1400)
                        with patch.object(target_ad, "submit_leg", _unc_over), patch.object(
                            engine.ledger_bridge, "record_submit_uncertain", side_effect=KeyboardInterrupt
                        ):
                            try:
                                engine.execute_opportunity(eng._make_opp(opp_id=f"c-{phase}-{kind}", now_ts=now), now_ts=now)
                            except KeyboardInterrupt:
                                crashed = True
                        expected_claim_exp = max(store.pending_submits()[0]["cents"], 1400)
                        sa.check(store.pending_submits()[0]["observed_cents"] == 1400, suite, f"crash:{phase}:{kind}:obs", "observed_cents=1400")
                    else:
                        orig_res = store.resolve_submit
                        def _crash_res(*args: Any, _o: Any = orig_res, _p: int = phase, **kw: Any) -> Any:
                            if args[1] == f"LEG{_p}":
                                raise KeyboardInterrupt
                            return _o(*args, **kw)
                        with patch.object(store, "resolve_submit", _crash_res):
                            try:
                                engine.execute_opportunity(eng._make_opp(opp_id=f"c-{phase}-{kind}", now_ts=now), now_ts=now)
                            except KeyboardInterrupt:
                                crashed = True
                        expected_claim_exp = store.pending_submits()[0]["cents"]

                    sa.check(crashed, suite, f"crash:{phase}:{kind}:raised", "expected KeyboardInterrupt")
                    l1_prior = fa.submit_calls[0][0].stake_cents if (phase == 2 and fa.submit_calls) else 0
                    exp_total = l1_prior + expected_claim_exp
                    sa.check(
                        lean_ticket_worst_case_exposure("ambiguousSubmit", "openTicket", store.pending_submits()[0]["cents"], 0, store.pending_submits()[0]["observed_cents"] or 0) == expected_claim_exp,
                        suite,
                        f"crash:{phase}:{kind}:lean_exp",
                        "lean exposure parity",
                    )
                finally:
                    for o in (store, journal, bt_led):
                        o.close()

                # Restart and call recover_on_startup TWICE (idempotency!)
                engine2, store2, journal2, bt_led2 = _restart_env(tmp, fa, na, now + 1.0)
                try:
                    engine2.recover_on_startup()
                    engine2.recover_on_startup()
                    sa.check(store2.get_config().halted is True, suite, f"crash:{phase}:{kind}:halted", "must halt on restart")
                    sa.check(not store2.pending_submits(), suite, f"crash:{phase}:{kind}:no_pending", "pending_submits must be empty")
                    with bt_led2.locked() as db:
                        bt_journal.verify(db)
                    got_total = sum(engine2.ledger_bridge.exposure_cents().values())
                    sa.check(got_total == exp_total, suite, f"crash:{phase}:{kind}:total_exp", f"{got_total} != {exp_total}")
                    seqs += 1
                    trans += 2
                finally:
                    for o in (store2, journal2, bt_led2):
                        o.close()

    # 3b. TimeoutError & UNCERTAIN on Leg 1 & Leg 2 -> ack HALT + re-arm LIVE still blocks dup & fresh!
    for phase in (1, 2):
        for fail_mode in ("timeout", "uncertain"):
            for reconcile_action in ("reject", "accept"):
                if phase == 2 and reconcile_action == "accept":
                    continue  # Leg 1 accept/reject covered; check both on Leg 1, reject on Leg 2
                with _real_tmpdir("r35_2_amb_") as td:
                    tmp = Path(os.path.realpath(td))
                    cfg_f = (dict(submit_exception=TimeoutError()) if fail_mode == "timeout" else dict(submit_status=PilotSubmitStatus.UNCERTAIN))
                    fa = MockPilotAdapter("FortunaSK", emit_screenshots=False, **(cfg_f if phase == 1 else {}))
                    na = MockPilotAdapter("NikeSK", emit_screenshots=False, **(cfg_f if phase == 2 else {}))
                    engine, store, journal, _, _, bt_led = eng._setup_live_engine(
                        str(tmp), fortuna=fa, nike=na, with_real_ledger_and_telegram=True
                    )
                    try:
                        res = engine.execute_opportunity(eng._make_opp(opp_id="amb-opp", now_ts=now), now_ts=now)
                        sa.check(res.halt_triggered is True, suite, f"amb:{phase}:{fail_mode}:halt", res.reason)
                        held = sum(r.stake_cents for r, _ in fa.submit_calls + na.submit_calls)
                        sa.check(sum(engine.ledger_bridge.exposure_cents().values()) == held, suite, f"amb:{phase}:{fail_mode}:held", "exposure conserved")
                        l1_sub_n, l2_sub_n = len(fa.submit_calls), len(na.submit_calls)
                    finally:
                        for o in (store, journal, bt_led):
                            if o is not None:
                                o.close()

                    fa.submit_exception = None
                    na.submit_exception = None
                    engine2, store2, journal2, bt_led2 = _restart_env(tmp, fa, na, now + 1.0)
                    try:
                        engine2.recover_on_startup()
                        engine2.update_config({"acknowledge_halt": True}, now_ts=now + 1.0)
                        engine2.update_config({"mode": "live"}, now_ts=now + 1.0)
                        # Direct store check sees duplicate_submit; engine _risk_block checks unresolved_submit first (both fail closed with 0 retries)
                        sa.check(
                            store2.submit_block("amb-opp", engine2.ledger_bridge.exposure_cents(), {"FortunaSK": 100}) == "duplicate_submit",
                            suite, f"amb:{phase}:{fail_mode}:store_dup_blocked", "store.submit_block must return duplicate_submit",
                        )
                        dup_res = engine2.execute_opportunity(eng._make_opp(opp_id="amb-opp", now_ts=now + 1.0), now_ts=now + 1.0)
                        sa.check(
                            dup_res.status == PilotAttemptStatus.ABORTED and ("unresolved_submit" in dup_res.reason or "duplicate_submit" in dup_res.reason),
                            suite, f"amb:{phase}:{fail_mode}:dup_blocked", f"status={dup_res.status} reason={dup_res.reason}",
                        )
                        fresh_res = engine2.execute_opportunity(eng._make_opp(opp_id="fresh-opp", now_ts=now + 1.0), now_ts=now + 1.0)
                        sa.check("unresolved_submit" in fresh_res.reason, suite, f"amb:{phase}:{fail_mode}:fresh_blocked", f"got {fresh_res.reason}")
                        sa.check(len(fa.submit_calls) == l1_sub_n and len(na.submit_calls) == l2_sub_n, suite, f"amb:{phase}:{fail_mode}:zero_retry", "0 retries")

                        # Explicit BetTracker reconciliation unlocks future opportunities
                        with bt_led2.locked() as db:
                            row = db.execute("SELECT id,op,account FROM tickets WHERE submission='unknown'").fetchone()
                            assert row is not None
                        rec_us = int((now + 1.0) * 1_000_000)
                        if reconcile_action == "reject":
                            fields = dict(reason="rejected", effective_us=rec_us)
                        else:
                            fields = dict(external_id="proof-rec-1", accepted_minor=413, accepted_odds="2.1", accepted_us=rec_us)
                        bt_led2.apply("owner", dict(
                            request_id=deterministic_pilot_uuid4(f"rec-{phase}-{fail_mode}", reconcile_action),
                            action=reconcile_action,
                            confirmed=True,
                            expected=engine2.ledger_bridge._current_expected(ticket_id=row["id"], op_id=row["op"], account_id=row["account"]),
                            data=dict(op=row["op"], ticket=row["id"], evidence=dict(type="operator_receipt", reference="op-rec", at_us=rec_us), **fields),
                        ))
                        # Even after BetTracker reconciliation clears unresolved_submit, duplicate opp_id stays permanently blocked!
                        dup_after = engine2.execute_opportunity(eng._make_opp(opp_id="amb-opp", now_ts=now + 1.0), now_ts=now + 1.0)
                        sa.check(
                            dup_after.status == PilotAttemptStatus.ABORTED and "duplicate_submit" in dup_after.reason,
                            suite, f"amb:{phase}:{fail_mode}:dup_blocked_after_rec", f"status={dup_after.status} reason={dup_after.reason}",
                        )
                        sa.check(len(fa.submit_calls) == l1_sub_n and len(na.submit_calls) == l2_sub_n, suite, f"amb:{phase}:{fail_mode}:zero_retry_after_rec", "0 retries after reconciliation")
                        if reconcile_action == "reject":
                            expected_after = 0 if phase == 1 else fa.submit_calls[0][0].stake_cents
                            sa.check(sum(engine2.ledger_bridge.exposure_cents().values()) == expected_after, suite, f"amb:{phase}:{fail_mode}:after_reject", "exposure after reject")
                        else:
                            sa.check(engine2.ledger_bridge.exposure_cents()["FortunaSK"] == 413, suite, f"amb:{phase}:{fail_mode}:after_accept", "exposure=413")
                        with bt_led2.locked() as db:
                            bt_journal.verify(db)
                        seqs += 1
                        trans += 3
                    finally:
                        for o in (store2, journal2, bt_led2):
                            o.close()

    # 4. PARTIAL_ACCEPT & Leg-2 rejection recovery routes
    partial_cfg = dict(submit_status=PilotSubmitStatus.CAPPED, submit_accepted_cents=413)
    routes = (
        ("leg1_partial_storno_ok", partial_cfg, {}, 0, 1, False, PilotAttemptStatus.STORNO_CONFIRMED, 0),
        ("leg1_partial_storno_cancel_only", dict(partial_cfg, cancel_mode="cancel_only"), {}, 0, 1, True, PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED, 413),
        ("leg1_partial_storno_balance_delta", dict(partial_cfg, cancel_mode="balance_delta_only"), {}, 0, 1, True, PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED, 413),
        ("leg1_partial_storno_fail", dict(partial_cfg, cancel_mode="fail"), {}, 0, 1, True, PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED, 413),
        ("leg2_reject_storno_ok", {}, dict(submit_status=PilotSubmitStatus.REJECTED), 1, 1, False, PilotAttemptStatus.STORNO_CONFIRMED, 0),
        ("leg2_reject_storno_fail", dict(cancel_mode="fail"), dict(submit_status=PilotSubmitStatus.REJECTED), 1, 1, True, PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED, -1),
        ("leg2_reject_storno_unverified", dict(cancel_mode="cancel_only"), dict(submit_status=PilotSubmitStatus.REJECTED), 1, 1, True, PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED, -1),
        ("leg2_partial_direct_halt", {}, partial_cfg, 1, 0, True, PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED, -2),
    )
    for label, f_kw, n_kw, exp_l2, exp_cancels, exp_halt, exp_status, exp_risk in routes:
        with _real_tmpdir("r35_2_route_") as td:
            fa = MockPilotAdapter("FortunaSK", emit_screenshots=False, **f_kw)
            na = MockPilotAdapter("NikeSK", emit_screenshots=False, **n_kw)
            engine, store, journal, _, _, bt_led = eng._setup_live_engine(
                os.path.realpath(td), fortuna=fa, nike=na, with_real_ledger_and_telegram=True
            )
            try:
                res = engine.execute_opportunity(eng._make_opp(opp_id=label, now_ts=now), now_ts=now)
                sa.check(len(na.submit_calls) == exp_l2, suite, f"route:{label}:l2", f"{len(na.submit_calls)} != {exp_l2}")
                sa.check(len(fa.cancel_calls) == exp_cancels, suite, f"route:{label}:cancels", f"{len(fa.cancel_calls)} != {exp_cancels}")
                sa.check(res.halt_triggered == exp_halt, suite, f"route:{label}:halt", f"{res.halt_triggered} != {exp_halt}")
                sa.check(res.status == exp_status, suite, f"route:{label}:status", f"{res.status} != {exp_status}")
                if exp_halt:
                    sa.check(store.get_config().halted is True, suite, f"route:{label}:store_halted", "store must halt")
                if label == "leg2_partial_direct_halt":
                    sa.check(res.anomaly_code == PilotAnomalyCode.LEG2_UNHEDGED_PARTIAL, suite, f"route:{label}:anom", f"got {res.anomaly_code}")
                actual_exp = sum(engine.ledger_bridge.exposure_cents().values())
                if exp_risk == -1:
                    expected_e = int(res.leg1_accepted_cents or 0)
                elif exp_risk == -2:
                    expected_e = int(res.leg1_accepted_cents or 0) + 413
                else:
                    expected_e = exp_risk
                sa.check(actual_exp == expected_e, suite, f"route:{label}:exposure", f"{actual_exp} != {expected_e}")
                sa.check(not store.pending_submits(), suite, f"route:{label}:no_pending", "pending_submits must be empty")
                assert bt_led is not None
                with bt_led.locked() as db:
                    bt_journal.verify(db)
                seqs += 1
                trans += 1
            finally:
                for o in (store, journal, bt_led):
                    if o is not None:
                        o.close()

    # Distinguish a late refusal (both stakes at risk) from a timely refusal
    # followed by a delay before cancellation (only Leg 1 at risk).
    for late_reply in (True, False):
        with _real_tmpdir("r35_2_expst_") as td:
            clk = [now]
            fa = MockPilotAdapter("FortunaSK", emit_screenshots=False)
            na = MockPilotAdapter("NikeSK", emit_screenshots=False, submit_status=PilotSubmitStatus.REJECTED)
            engine, store, journal, _, _, bt_led = eng._setup_live_engine(
                os.path.realpath(td), fortuna=fa, nike=na, now_ref=clk, with_real_ledger_and_telegram=True
            )
            try:
                submit, resolve = na.submit_leg, store.resolve_submit

                def refuse(*args: Any, **kw: Any) -> Any:
                    if late_reply:
                        clk[0] = now + 700.0
                    return submit(*args, **kw)

                def settle(attempt, phase, outcome):
                    result = resolve(attempt, phase, outcome)
                    if phase == "LEG2" and outcome == "REJECTED":
                        clk[0] = now + 700.0
                    return result

                with patch.object(na, "submit_leg", refuse), patch.object(store, "resolve_submit", settle):
                    res = engine.execute_opportunity(eng._make_opp(opp_id="l2-rej-exp", now_ts=now), now_ts=now)
                case = "route:l2_reply_late" if late_reply else "route:l2_rej_expired"
                sa.check(res.halt_triggered is True, suite, case+":halt", res.reason)
                sa.check(len(fa.cancel_calls) == 0, suite, case+":zero_cancels", "unexpected cancel")
                exposure = engine.ledger_bridge.exposure_cents()
                sa.check(sum(exposure.values()) == (sum(r.stake_cents for r, _ in fa.submit_calls + na.submit_calls)
                         if late_reply else res.leg1_accepted_cents), suite, case+":total", "wrong total exposure")
                sa.check(exposure["FortunaSK"] == res.leg1_accepted_cents and
                         len(na.submit_calls) == 1 and exposure["NikeSK"] == (
                             na.submit_calls[0][0].stake_cents if late_reply else 0),
                         suite, case+":exposure", "incorrect exposure after expiry")
                states = [e.to_state.value for e in journal.list_entries(res.execution_id)]
                expected = "LEG2_UNCERTAIN" if late_reply else "LEG2_REJECTED_STORNO_NEEDED"
                sa.check(states[-2:] == [expected, "MANUAL_INTERVENTION_REQUIRED"], suite, case, "wrong journal path")
                seqs += 1
                trans += 1
            finally:
                for o in (store, journal, bt_led):
                    if o is not None:
                        o.close()

    sa.record_suite(suite, seqs, trans, sa.assertions - a0, d0)


# ---------------------------------------------------------------------------
# Suite R35-3: Strict LIVE Isolation from allow_unverified_pilot
# ---------------------------------------------------------------------------

def _opp_for_verdicts(eng: Any, id_v: str, set_v: str, now: float) -> Any:
    id_kw: dict[str, Any] = {
        "verified": dict(identity_verified=True, identity_status="verified", identity_conflict=False, identity_valid_until=now + 3600.0),
        "unverified": dict(identity_verified=False, identity_status="unverified", identity_conflict=False, identity_valid_until=now + 3600.0),
        "diagnostic": dict(identity_verified=False, identity_status="diagnostic", identity_conflict=False, identity_valid_until=now + 3600.0),
        "provisional": dict(identity_verified=False, identity_status="provisional", identity_conflict=False, identity_valid_until=now + 3600.0),
        "conflict": dict(identity_verified=True, identity_status="verified", identity_conflict=True, identity_valid_until=now + 3600.0),
        "mismatch": dict(identity_verified=False, identity_status="mismatch", identity_conflict=False, identity_valid_until=now + 3600.0),
        "expired": dict(identity_verified=True, identity_status="verified", identity_conflict=False, identity_valid_until=now - 1.0),
    }[id_v]
    set_kw: dict[str, Any] = {
        "verified": dict(settlement="verified", settlement_completed="verified", settlement_status="compatible"),
        "unverified": dict(settlement="unverified", settlement_completed="unverified", settlement_status="unknown"),
        "incompatible": dict(settlement="incompatible", settlement_completed="incompatible", settlement_status="incompatible"),
    }[set_v]
    return eng._make_opp(opp_id=f"iso-{id_v}-{set_v}", now_ts=now, **id_kw, **set_kw)


def _suite_r35_3_isolation(sa: _StatsAdapter) -> None:
    from surebet.execution import tests_pilot_engine as eng
    from surebet.execution.pilot_contracts import (
        PHASE_B_LIVE_EXECUTION_ENV,
        MockPilotAdapter,
        PilotAttemptStatus,
        is_pilot_env_live_allowed,
    )
    from surebet.execution.pilot_engine import PilotGate
    from surebet.execution.pilot_exec_bridge import PilotArbDispatcher

    suite = "r35_live_isolation_unverified_toggle"
    a0, d0 = sa.assertions, sa.div_count()
    seqs = 0
    trans = 0
    now = eng.T0

    # 1. Exhaustive gate-local 4 * 6 * 2 * 7 * 3 = 1,008 matrix vs Lean pilotGateAccepts
    for mode, env_val, allow_unv, id_v, set_v in itertools.product(
        LEAN_MODES, LEAN_ENV_VALUES, (False, True), LEAN_ID_VERDICTS, LEAN_SET_VERDICTS
    ):
        seqs += 1
        env_live = is_pilot_env_live_allowed({PHASE_B_LIVE_EXECUTION_ENV: env_val})
        sa.check(env_live == lean_env_live_allowed(env_val), suite, f"env:{env_val}", f"py={env_live}")
        eff_dry = (mode == "DRY_RUN") and not env_live
        opp = _opp_for_verdicts(eng, id_v, set_v, now)
        dec = PilotGate.evaluate(opp, allow_unverified_pilot=allow_unv, max_stake_eur=15, now_ts=now, dry_run=eff_dry)
        exp_allowed, exp_override = lean_pilot_gate_accepts(mode, env_val, allow_unv, id_v, set_v)
        # execute_opportunity rejects OFF/HALTED before PilotGate; the real
        # entry-gate counterexamples below pin that production boundary.
        entry_allowed = mode not in ("OFF", "HALTED")
        py_allowed = dec.allowed and entry_allowed
        sa.check(
            py_allowed == exp_allowed,
            suite,
            f"gate:{mode}:{env_val}:unv={allow_unv}:id={id_v}:set={set_v}:allowed",
            f"gate={dec.allowed} entry={entry_allowed} py={py_allowed} override={dec.unverified_pilot_override} blocks={dec.blocks} lean=({exp_allowed}, {exp_override})",
        )
        if not eff_dry:
            sa.check(
                dec.unverified_pilot_override is False,
                suite,
                f"gate:{mode}:{env_val}:unv={allow_unv}:id={id_v}:set={set_v}:live_no_override",
                f"override must be False when eff_dry=False, got {dec.unverified_pilot_override}",
            )
        elif dec.allowed:
            sa.check(
                dec.unverified_pilot_override == exp_override,
                suite,
                f"gate:{mode}:{env_val}:unv={allow_unv}:id={id_v}:set={set_v}:dry_override",
                f"py={dec.unverified_pilot_override} lean={exp_override}",
            )

    # 1a. Real production counterexamples: PilotGate alone is not execution permission.
    seqs += 2
    with _real_tmpdir("r35_3_entry_") as td:
        fa = MockPilotAdapter("FortunaSK", emit_screenshots=False)
        na = MockPilotAdapter("NikeSK", emit_screenshots=False)
        engine, store, journal, _, _, bt_led = eng._setup_live_engine(
            os.path.realpath(td), fortuna=fa, nike=na,
            env={PHASE_B_LIVE_EXECUTION_ENV: "0"}, allow_unverified=True, arm_live=False,
        )
        try:
            opp = _opp_for_verdicts(eng, "verified", "verified", now)
            direct = PilotGate.evaluate(
                opp, allow_unverified_pilot=True, max_stake_eur=15, now_ts=now, dry_run=False,
            )
            sa.check(direct.allowed is True, suite, "entry:counterexample_premise", "verified gate-local counterexample must pass PilotGate")

            engine.update_config({"mode": "off", "allow_unverified_pilot": True}, now_ts=now)
            off = engine.execute_opportunity(opp, now_ts=now, allow_single_dry_run_when_off=False)
            sa.check(
                off.allowed is False and off.status == PilotAttemptStatus.ABORTED and "pilot_mode_off" in off.blocks,
                suite, "entry:OFF", f"allowed={off.allowed} status={off.status} blocks={off.blocks}",
            )
            sa.check(fa.prepare_calls + na.prepare_calls + fa.submit_calls + na.submit_calls == [], suite, "entry:OFF:no_adapters", "OFF must not reach adapters")

            store.latch_halt(
                code="test_stop", reason="r35 entry counterexample", now_ts=now,
                env={PHASE_B_LIVE_EXECUTION_ENV: "0"},
            )
            halted = engine.execute_opportunity(opp, now_ts=now, allow_single_dry_run_when_off=False)
            sa.check(
                halted.allowed is False and halted.status == PilotAttemptStatus.ABORTED and "pilot_halted" in halted.blocks,
                suite, "entry:HALTED", f"allowed={halted.allowed} status={halted.status} blocks={halted.blocks}",
            )
            sa.check(fa.prepare_calls + na.prepare_calls + fa.submit_calls + na.submit_calls == [], suite, "entry:HALTED:no_adapters", "HALTED must not reach adapters")
            trans += 2
        finally:
            for o in (store, journal, bt_led):
                if o is not None:
                    o.close()

    # 2. dry_run_all_matched invariants + dry_run=False rejection
    for id_v, set_v in itertools.product(LEAN_ID_VERDICTS, LEAN_SET_VERDICTS):
        seqs += 1
        opp = _opp_for_verdicts(eng, id_v, set_v, now)
        dec = PilotGate.evaluate(opp, allow_unverified_pilot=False, max_stake_eur=15, now_ts=now, dry_run=True, dry_run_all_matched=True)
        exp_allowed, exp_override = lean_pilot_gate_accepts("DRY_RUN", "0", False, id_v, set_v, dry_run_all_matched=True)
        sa.check(
            dec.allowed == exp_allowed,
            suite,
            f"dry_all:id={id_v}:set={set_v}:allowed",
            f"py=({dec.allowed}, {dec.unverified_pilot_override}, blocks={dec.blocks}) lean=({exp_allowed}, {exp_override})",
        )
        if dec.allowed:
            # PilotGate also sets override_reasons=['settlement_unverified'] when dry_run_all_matched waives settlement_incompatible.
            exp_dry_all_ov = exp_override or (set_v == "incompatible")
            sa.check(
                dec.unverified_pilot_override == exp_dry_all_ov,
                suite,
                f"dry_all:id={id_v}:set={set_v}:override",
                f"py={dec.unverified_pilot_override} exp={exp_dry_all_ov}",
            )
        if set_v == "incompatible" and dec.allowed:
            sa.check("settlement_incompatible" in dec.live_would_skip_reasons, suite, f"dry_all_incompat:{id_v}", "must flag live_would_skip_reasons")
    bad_all = False
    try:
        PilotGate.evaluate(_opp_for_verdicts(eng, "verified", "verified", now), allow_unverified_pilot=False, max_stake_eur=15, now_ts=now, dry_run=False, dry_run_all_matched=True)
    except ValueError:
        bad_all = True
    sa.check(bad_all, suite, "dry_all_requires_dry_run", "dry_run_all_matched with dry_run=False must raise ValueError")

    # 3. Real PilotEngine.execute_opportunity isolation (LIVE and DRY_RUN+env=1)
    for engine_mode, env_val in (("live", "1"), ("dry_run", "1")):
        for id_v, set_v in (
            ("diagnostic", "verified"),
            ("unverified", "verified"),
            ("provisional", "verified"),
            ("verified", "unverified"),
            ("verified", "incompatible"),
            ("diagnostic", "unverified"),
        ):
            with _real_tmpdir("r35_3_eng_") as td:
                fa = MockPilotAdapter("FortunaSK", emit_screenshots=False)
                na = MockPilotAdapter("NikeSK", emit_screenshots=False)
                engine, store, journal, _, _, bt_led = eng._setup_live_engine(
                    os.path.realpath(td), fortuna=fa, nike=na,
                    env={PHASE_B_LIVE_EXECUTION_ENV: env_val},
                    allow_unverified=True,
                    arm_live=True,
                )
                try:
                    if engine_mode == "dry_run":
                        engine.update_config({"mode": "dry_run"}, now_ts=now)
                    res = engine.execute_opportunity(_opp_for_verdicts(eng, id_v, set_v, now), now_ts=now)
                    sa.check(res.allowed is False, suite, f"eng:{engine_mode}:{id_v}:{set_v}:blocked", f"allowed={res.allowed} status={res.status}")
                    sa.check(fa.prepare_calls + na.prepare_calls == [], suite, f"eng:{engine_mode}:{id_v}:{set_v}:no_prep", "0 prepare calls")
                    sa.check(fa.submit_calls + na.submit_calls == [], suite, f"eng:{engine_mode}:{id_v}:{set_v}:no_sub", "0 submit calls")
                    sa.check(store.get_config().halted is False, suite, f"eng:{engine_mode}:{id_v}:{set_v}:no_halt", "must not halt on gate block")
                    trans += 1
                finally:
                    for o in (store, journal, bt_led):
                        if o is not None:
                            o.close()

    # 4. Mid-flight _policy_blocks barrier (inject unverified_pilot_override=True in LIVE)
    with _real_tmpdir("r35_3_bar_") as td:
        fa = MockPilotAdapter("FortunaSK", emit_screenshots=False)
        na = MockPilotAdapter("NikeSK", emit_screenshots=False)
        engine, store, journal, _, _, bt_led = eng._setup_live_engine(
            os.path.realpath(td), fortuna=fa, nike=na, allow_unverified=True, arm_live=True
        )
        try:
            orig_eval = PilotGate.evaluate
            def _inject_override(*args: Any, **kw: Any) -> Any:
                return replace(orig_eval(*args, **kw), unverified_pilot_override=True)
            with patch.object(PilotGate, "evaluate", _inject_override):
                res = engine.execute_opportunity(eng._make_opp(now_ts=now), now_ts=now)
            sa.check(res.status == PilotAttemptStatus.ABORTED, suite, "barrier:status", f"got {res.status}")
            sa.check("unverified_override_live_forbidden" in res.reason, suite, "barrier:reason", f"got {res.reason}")
            sa.check(fa.submit_calls + na.submit_calls == [], suite, "barrier:no_sub", "0 submits")
            trans += 1
        finally:
            for o in (store, journal, bt_led):
                if o is not None:
                    o.close()

    # 5. PilotArbDispatcher.process_batch with unverified candidate in LIVE + allow_unverified_pilot=True
    with _real_tmpdir("r35_3_disp_") as td:
        fa = MockPilotAdapter("FortunaSK", emit_screenshots=False)
        na = MockPilotAdapter("NikeSK", emit_screenshots=False)
        engine, store, journal, _, _, bt_led = eng._setup_live_engine(
            os.path.realpath(td), fortuna=fa, nike=na, allow_unverified=True, arm_live=True
        )
        try:
            disp = PilotArbDispatcher(engine, attempt_cooldown_sec=0.0, require_match_urls=True, clock=lambda: now)
            raw_unv = {
                "id": "disp-unv-1",
                "state": "active",
                "sport": "soccer",
                "market": "totals_2.5",
                "home": "Slovan Bratislava",
                "away": "Spartak Trnava",
                "profit": 3.5,
                "start": now + 7200.0,
                "detected_at": now - 2.0,
                "identity_verified": False,
                "identity_status": "diagnostic",
                "identity_conflict": False,
                "settlement": "unverified",
                "settlement_status": "unknown",
                "settlement_completed": "unverified",
                "legs": [
                    {
                        "bookmaker": "FortunaSK", "price": "2.15", "outcome": "over",
                        "fixture": "fx-f-1", "market_id": "mkt-f-1", "selection_id": "sel-f-1",
                        "confirmed_at": now - 1.0, "home": "Slovan Bratislava", "away": "Spartak Trnava",
                        "match_url": "https://www.ifortuna.sk/stavkovanie/futbal/slovan-spartak",
                    },
                    {
                        "bookmaker": "NikeSK", "price": "2.10", "outcome": "under",
                        "fixture": "fx-n-2", "market_id": "mkt-n-2", "selection_id": "sel-n-2",
                        "confirmed_at": now - 1.0, "home": "Slovan Bratislava", "away": "Spartak Trnava",
                        "match_url": "https://www.nike.sk/tipovanie/futbal/slovan-spartak",
                    },
                ],
            }
            out = disp.process_batch([raw_unv], now_ts=now)
            sa.check(out is None or out.allowed is False, suite, "disp:blocked", f"got {out}")
            sa.check(fa.prepare_calls + na.prepare_calls == [], suite, "disp:no_prep", "0 prepare calls")
            sa.check(fa.submit_calls + na.submit_calls == [], suite, "disp:no_sub", "0 submit calls")
            trans += 1
        finally:
            for o in (store, journal, bt_led):
                if o is not None:
                    o.close()

    sa.record_suite(suite, seqs, trans, sa.assertions - a0, d0)


# ---------------------------------------------------------------------------
# Suite R35-4: Ownership-Verified Betslip Clearing + Tracked Upstream Probes
# ---------------------------------------------------------------------------

def _suite_r35_4_clear(sa: _StatsAdapter) -> None:
    from surebet.execution import pilot_engine as pe
    from surebet.execution import tests_pilot_engine as eng
    from surebet.execution import tests_pilot_prepare_veto as veto
    from surebet.execution import tests_pilot_warm_parallel as warm
    from surebet.execution.adapters import base as adapter_base
    from surebet.execution.adapters.base import AdapterPrepareStatus as Status
    from surebet.execution.adapters.base import _LegMark
    from surebet.execution.pilot_contracts import LIVE_CAPABILITIES, MockPilotAdapter, PilotAttemptStatus
    from surebet.execution.storno import evaluate_storno_window

    suite = "r35_ownership_verified_betslip_clear"
    a0, d0 = sa.assertions, sa.div_count()
    seqs = 0
    trans = 0
    fixture = warm.TestPilotWarmParallelAndWaterfall()

    def _open(root: Path, book: str, adapter: Any, other: Any):
        other_bk = "FortunaSK" if book == "NikeSK" else "NikeSK"
        adapters = {book: adapter, other_bk: other}
        for ad in adapters.values():
            ad.receipt_binding_verified = True  # Isolate cleanup on synthetic slips; no submit allowed.
            ad.submit_leg = Mock(side_effect=AssertionError("submit boundary reached"))
        pool, handler = fixture._make_clear_pool_and_handler(root, adapters)
        pool.warm_sync(True, reason="mode_dry_run", blocking=True)
        return pool, handler

    # 1. Exhaustive 2 * 2 * 2 * 8 = 64 matrix
    scenes = (
        "empty",
        "own",
        "own_recheck_raised",
        "foreign_before",
        "foreign_after_ready",
        "foreign_beside_own",
        "proof_lost",
        "tampered_ready_identity",
    )
    for mode, book, end, scene in itertools.product(
        ("DRY_RUN", "LIVE"),
        ("FortunaSK", "NikeSK"),
        ("clear_betslips_and_park", "finish_attempt"),
        scenes,
    ):
        seqs += 1
        with _real_tmpdir("r35_4_clr_") as td:
            root = Path(os.path.realpath(td))
            adapter, fields, foreign, legs, removed, counters = veto._slip_book(book)
            other_bk = "FortunaSK" if book == "NikeSK" else "NikeSK"
            other = warm._FakeWarmAdapter(other_bk)
            if scene == "foreign_before":
                foreign()
            pool, handler = _open(root, book, adapter, other)
            try:
                aid = f"r35_4_{mode}_{book}_{scene}"
                sa.check(handler.handle({"op": "start_attempt", "attempt_id": aid, "dry_run": True})["ok"] is True, suite, f"{aid}:start", "start_attempt failed")
                handler._active_dry_run = (mode == "DRY_RUN")
                req = {**fixture._prepare_payload(book), **fields}
                if scene == "empty":
                    # Acquire and mark touched with an empty betslip (no leg added).
                    pool.acquire_slot_adapter(book)
                    with handler._state_lock:
                        handler._touched_slots.add(book)
                else:
                    res = handler.handle({"op": "prepare_leg", "attempt_id": aid, "bookmaker": book, "request": req})["result"]
                    if scene == "foreign_before":
                        sa.check(res["status"] == Status.BETSLIP_NOT_EMPTY.value, suite, f"{aid}:prep_status", f"got {res['status']}")
                    else:
                        sa.check(res["ready"] is True, suite, f"{aid}:prep_ready", f"got {res}")
                if scene in ("foreign_after_ready", "foreign_beside_own"):
                    foreign(beside=(scene == "foreign_beside_own"))
                if scene == "own_recheck_raised":
                    with patch.object(adapter, "recheck_prepared_leg", side_effect=RuntimeError("lost")):
                        rc = handler.handle({"op": "recheck_prepared_leg", "attempt_id": aid, "bookmaker": book, "request": {"new_stake_eur": 3}})
                        sa.check(rc["ok"] is False, suite, f"{aid}:recheck_fail", "expected failure")
                if scene == "proof_lost":
                    handler._prepared_cache.clear()
                    handler._owned_cleanup_cache.clear()
                if scene == "tampered_ready_identity":
                    for cache in (handler._prepared_cache, handler._owned_cleanup_cache):
                        if book in cache:
                            cache[book] = replace(cache[book], _leg_identity=None)

                ended = handler.handle({"op": end, "attempt_id": aid, "bookmakers": [book], "park": False} if end == "clear_betslips_and_park" else {"op": end, "attempt_id": aid})
                sa.check(ended["ok"] is True, suite, f"{aid}:{end}:ok", f"got {ended}")
                own_ok = scene in ("empty", "own", "own_recheck_raised")
                exp_legs = 0 if own_ok else (2 if scene == "foreign_beside_own" else 1)
                exp_removed = 1 if scene in ("own", "own_recheck_raised") else 0
                sa.check(legs() == exp_legs, suite, f"{aid}:{end}:legs", f"legs={legs()} exp={exp_legs}")
                sa.check(len(removed) == exp_removed, suite, f"{aid}:{end}:removed", f"removed={len(removed)} exp={exp_removed}")
                sa.check(pool.has_active_slot(book) == own_ok, suite, f"{aid}:{end}:slot_active", f"active={pool.has_active_slot(book)} exp={own_ok}")
                if end == "clear_betslips_and_park":
                    exp_cl = [book] if own_ok else []
                    exp_fl = [] if own_ok else [book]
                    sa.check(ended["cleared"] == exp_cl and ended["failed"] == exp_fl, suite, f"{aid}:cleared_failed", f"cleared={ended['cleared']} failed={ended['failed']}")
                sa.check(counters["submit_clicks"] == 0, suite, f"{aid}:zero_submit_clicks", "submit_clicks must be 0")
                trans += 1
            finally:
                handler.cleanup_all()

    # 2. Repeated prepare_leg replacement safety (own vs foreign)
    for mode, book, foreign_pick in itertools.product(("DRY_RUN", "LIVE"), ("FortunaSK", "NikeSK"), (False, True)):
        seqs += 1
        with _real_tmpdir("r35_4_rep_") as td:
            root = Path(os.path.realpath(td))
            adapter, fields, foreign, legs, removed, counters = veto._slip_book(book)
            other = warm._FakeWarmAdapter("FortunaSK" if book == "NikeSK" else "NikeSK")
            pool, handler = _open(root, book, adapter, other)
            try:
                aid = f"rep_{mode}_{book}_{foreign_pick}"
                handler.handle({"op": "start_attempt", "attempt_id": aid, "dry_run": True})
                handler._active_dry_run = (mode == "DRY_RUN")
                req = {**fixture._prepare_payload(book), **fields}
                sa.check(handler.handle({"op": "prepare_leg", "attempt_id": aid, "bookmaker": book, "request": req})["result"]["ready"] is True, suite, f"{aid}:first", "first prepare failed")
                if foreign_pick:
                    foreign()
                again = handler.handle({"op": "prepare_leg", "attempt_id": aid, "bookmaker": book, "request": req})["result"]
                sa.check(again["ready"] is (not foreign_pick), suite, f"{aid}:second_ready", f"got {again}")
                sa.check((legs(), len(removed)) == (1, 0 if foreign_pick else 1), suite, f"{aid}:legs_removed", f"legs={legs()} removed={len(removed)}")
                if foreign_pick:
                    sa.check(again["status"] == Status.BETSLIP_NOT_EMPTY.value, suite, f"{aid}:status", f"got {again['status']}")
                sa.check(counters["submit_clicks"] == 0, suite, f"{aid}:submit_clicks", "must be 0")
                trans += 1
            finally:
                handler.cleanup_all()

    # 3. _heal_dry_slip safety (LIVE rejects mark; DRY_RUN heals ONLY exact matching mark from another attempt)
    heal_results: dict[str, bool] = {}
    for case in ("live_exact", "dry_exact", "dry_same_attempt", "dry_wrong_lines", "dry_wrong_key", "dry_empty_lines", "dry_none_mark", "dry_prep_has_mark"):
        seqs += 1
        with _real_tmpdir("r35_4_heal_") as td:
            root = Path(os.path.realpath(td))
            book = "FortunaSK"
            adapter, fields, _foreign, legs, removed, counters = veto._slip_book(book)
            other = warm._FakeWarmAdapter("NikeSK")
            pool, handler = _open(root, book, adapter, other)
            try:
                handler.handle({"op": "start_attempt", "attempt_id": "att-prev", "dry_run": True})
                req = {**fixture._prepare_payload(book), **fields}
                prep_prev = handler.handle({"op": "prepare_leg", "attempt_id": "att-prev", "bookmaker": book, "request": req})["result"]
                sa.check(prep_prev["ready"] is True, suite, f"heal:{case}:seed", "seed prepare failed")
                cached_prev = handler._prepared_cache[book]
                real_mark = cached_prev._leg_mark
                assert real_mark is not None

                handler._active_attempt_id = "att-curr"
                handler._active_dry_run = (case != "live_exact")
                if case == "live_exact":
                    handler._dry_slips.record(book, "att-prev", real_mark)
                elif case == "dry_exact":
                    handler._dry_slips.record(book, "att-prev", real_mark)
                elif case == "dry_same_attempt":
                    handler._dry_slips.record(book, "att-curr", real_mark)
                elif case == "dry_wrong_lines":
                    handler._dry_slips.record(book, "att-prev", _LegMark(("wrong-line",), real_mark.key))
                elif case == "dry_wrong_key":
                    handler._dry_slips.record(book, "att-prev", _LegMark(real_mark.lines, "wrong-key"))
                elif case == "dry_empty_lines":
                    handler._dry_slips.record(book, "att-prev", _LegMark((), real_mark.key))
                elif case == "dry_none_mark":
                    handler._dry_slips.forget(book)
                elif case == "dry_prep_has_mark":
                    handler._dry_slips.record(book, "att-prev", real_mark)

                fake_prep = type("P", (), {
                    "status": Status.BETSLIP_NOT_EMPTY,
                    "_leg_mark": real_mark if case == "dry_prep_has_mark" else None,
                })()
                healed = handler._heal_dry_slip(book, adapter, fake_prep, handler._active_audit_session)
                heal_results[case] = healed
                exp_healed = (case == "dry_exact")
                sa.check(healed is exp_healed, suite, f"heal:{case}:ret", f"healed={healed} exp={exp_healed}")
                sa.check((legs(), len(removed)) == ((0, 1) if exp_healed else (1, 0)), suite, f"heal:{case}:slip", f"legs={legs()} removed={len(removed)}")
                sa.check(counters["submit_clicks"] == 0, suite, f"heal:{case}:submits", "0 submit clicks")
                trans += 1
            finally:
                handler.cleanup_all()

    lean_same = lean_clear_betslip_step(
        "DRY_RUN", (("owned", "k1"),), proof_kind="durableDryMark", proof_key="k1", from_other_attempt=False,
    )[1]
    lean_other = lean_clear_betslip_step(
        "DRY_RUN", (("owned", "k1"),), proof_kind="durableDryMark", proof_key="k1", from_other_attempt=True,
    )[1]
    broker_same = heal_results["dry_same_attempt"]
    broker_other = heal_results["dry_exact"]
    sa.check(
        (lean_same, lean_other) == (broker_same, broker_other),
        suite, "heal:lean_broker_parity",
        f"Lean same/other={(lean_same, lean_other)}; real broker same/other={(broker_same, broker_other)}. "
        "Broker left_by_other rejects same-attempt marks and heals only another attempt's exact DRY mark.",
    )

    # 4. Mandatory strict checks (former UPSTREAM-P1-5-DIRECT-CLEAR & UPSTREAM-R34B-CONDITIONAL-WINDOW-NONE)
    # 4a. P1-5 direct clear_betslip() + PilotEngine fallback (exec_client=None) + durableDryMark in LIVE
    # BaseBrowserExecutionAdapter.clear_betslip via NikeSKAdapter: foreign leg stays intact (1->1, 0 clicks, False)
    seqs += 1
    with _real_tmpdir("r35_4_fix_base_foreign_") as td:
        ad_n, fields_n, foreign_n, legs_n, rem_n, cnt_n = veto._slip_book("NikeSK")
        foreign_n()
        before_n = legs_n()
        ret_n = adapter_base.BaseBrowserExecutionAdapter.clear_betslip(ad_n)
        after_n = legs_n()
        sa.check(ret_n is False, suite, "direct_clear:nike_foreign:ret", f"ret={ret_n}")
        sa.check((before_n, after_n, len(rem_n)) == (1, 1, 0), suite, "direct_clear:nike_foreign:slip", f"before={before_n} after={after_n} rem={len(rem_n)}")
        sa.check(cnt_n["submit_clicks"] == 0, suite, "direct_clear:nike_foreign:submits", "0 submit clicks")
        trans += 1

    # FortunaSKAdapter.clear_betslip: foreign leg stays intact (1->1, 0 clicks, False)
    seqs += 1
    with _real_tmpdir("r35_4_fix_fort_foreign_") as td:
        ad_f, fields_f, foreign_f, legs_f, rem_f, cnt_f = veto._slip_book("FortunaSK")
        foreign_f()
        before_f = legs_f()
        ret_f = ad_f.clear_betslip()
        after_f = legs_f()
        sa.check(ret_f is False, suite, "direct_clear:fortuna_foreign:ret", f"ret={ret_f}")
        sa.check((before_f, after_f, len(rem_f)) == (1, 1, 0), suite, "direct_clear:fortuna_foreign:slip", f"before={before_f} after={after_f} rem={len(rem_f)}")
        sa.check(cnt_f["submit_clicks"] == 0, suite, "direct_clear:fortuna_foreign:submits", "0 submit clicks")
        trans += 1

    # Owned single-leg cleanup via clear_betslip() still succeeds (1->0, True) & durableDryMark rejected in LIVE mode
    for book in ("NikeSK", "FortunaSK"):
        seqs += 1
        with _real_tmpdir("r35_4_fix_owned_") as td:
            ad_o, fields_o, _for_o, legs_o, rem_o, cnt_o = veto._slip_book(book)
            prep_o = ad_o.prepare_leg(
                fields_o["match_url"], fields_o["market"], fields_o["selection"], 5, Decimal("1.90"),
                selection_id=fields_o["selection_id"], market_id=fields_o["market_id"], event_name=fields_o["event_name"],
            )
            sa.check(prep_o.ready is True and legs_o() == 1, suite, f"direct_clear:{book}:owned_prep", f"ready={prep_o.ready} legs={legs_o()}")
            ok_o = (
                adapter_base.BaseBrowserExecutionAdapter.clear_betslip(ad_o)
                if book == "NikeSK"
                else ad_o.clear_betslip()
            )
            sa.check(ok_o is True, suite, f"direct_clear:{book}:owned_ret", f"ok={ok_o}")
            sa.check((legs_o(), len(rem_o)) == (0, 1), suite, f"direct_clear:{book}:owned_slip", f"legs={legs_o()} rem={len(rem_o)}")
            sa.check(cnt_o["submit_clicks"] == 0, suite, f"direct_clear:{book}:owned_submits", "0 submit clicks")
            trans += 1

        seqs += 1
        with _real_tmpdir("r35_4_fix_live_mark_") as td:
            ad_lm, fields_lm, _for_lm, legs_lm, rem_lm, cnt_lm = veto._slip_book(book)
            prep_lm = ad_lm.prepare_leg(
                fields_lm["match_url"], fields_lm["market"], fields_lm["selection"], 5, Decimal("1.90"),
                selection_id=fields_lm["selection_id"], market_id=fields_lm["market_id"], event_name=fields_lm["event_name"],
            )
            mark_lm = prep_lm._leg_mark
            sa.check(prep_lm.ready is True and mark_lm is not None, suite, f"direct_clear:{book}:live_mark_prep", "expected ready + mark")
            ad_lm._last_owned_prepared = None
            ret_live_flag = ad_lm.clear_betslip(mark=mark_lm, dry_run=False)
            sa.check(ret_live_flag is False and legs_lm() == 1 and len(rem_lm) == 0, suite, f"direct_clear:{book}:live_mark_dry_false", f"ret={ret_live_flag} legs={legs_lm()} rem={len(rem_lm)}")
            ad_lm._pilot_guard = adapter_base.PilotArmGuard.armed(arm_token="r35-verify", env={"PHASE_B_LIVE_EXECUTION": "1"})
            ret_armed = ad_lm.clear_betslip(mark=mark_lm)
            ret_owned_armed = ad_lm.clear_owned_leg(mark_lm)
            sa.check(ret_armed is False and ret_owned_armed is False, suite, f"direct_clear:{book}:live_mark_armed_ret", f"ret={ret_armed}/{ret_owned_armed}")
            sa.check((legs_lm(), len(rem_lm), cnt_lm["submit_clicks"]) == (1, 0, 0), suite, f"direct_clear:{book}:live_mark_armed_slip", f"legs={legs_lm()} rem={len(rem_lm)}")
            trans += 1

    # PilotEngine._clear_both_betslips_and_park direct fallback (exec_client=None): foreign intact, owned cleared
    for with_foreign in (True, False):
        seqs += 1
        with _real_tmpdir("r35_4_fix_eng_") as td:
            ad_fe, fields_fe, foreign_fe, legs_fe, rem_fe, cnt_fe = veto._slip_book("FortunaSK")
            if with_foreign:
                foreign_fe()
            na_ok = MockPilotAdapter("NikeSK", emit_screenshots=False)
            engine, store, journal, _, _, bt_led = eng._setup_live_engine(
                os.path.realpath(td), fortuna=ad_fe, nike=na_ok, env={"PHASE_B_LIVE_EXECUTION": "0"}, arm_live=False
            )
            try:
                engine.update_config({"mode": "dry_run", "active_hours_enabled": False}, now_ts=eng.T0)
                for bk in ("FortunaSK", "NikeSK"):
                    engine.store.update_session_state(
                        bk,
                        eng.SessionHealthResult(bookmaker=bk, status=eng.PilotSessionStatus.LOGGED_IN, logged_in=True, checked_at=eng.T0, balance_minor=25000),
                    )
                engine.adapters["FortunaSK"].clear_betslip = ad_fe.clear_betslip
                opp = eng._make_opp(now_ts=eng.T0)
                opp = replace(opp, legs=(
                    replace(opp.legs[0], match_url=fields_fe["match_url"], market_id=fields_fe["market_id"], selection_id=fields_fe["selection_id"], market_name="Zápas", selection_name=fields_fe["selection"]),
                    opp.legs[1],
                ))
                orig_na_prep = na_ok.prepare_leg
                def _trip_stop(*args: Any, **kw: Any) -> Any:
                    store.latch_halt(code="test_stop", reason="stop", now_ts=eng.T0)
                    return orig_na_prep(*args, **kw)
                with patch.object(na_ok, "prepare_leg", _trip_stop):
                    engine.execute_opportunity(opp, now_ts=eng.T0)
                after_fe = legs_fe()
                tag = "foreign" if with_foreign else "owned"
                exp_legs_fe = 1 if with_foreign else 0
                exp_rem_fe = 0 if with_foreign else 1
                sa.check(after_fe == exp_legs_fe, suite, f"direct_clear:engine_{tag}:legs", f"after={after_fe} exp={exp_legs_fe}")
                sa.check(len(rem_fe) == exp_rem_fe, suite, f"direct_clear:engine_{tag}:removed", f"rem={len(rem_fe)} exp={exp_rem_fe}")
                sa.check(cnt_fe["submit_clicks"] == 0, suite, f"direct_clear:engine_{tag}:submits", "0 submit clicks")
                trans += 1
            finally:
                for o in (store, journal, bt_led):
                    if o is not None:
                        o.close()

    # 4b. R34b conditional storno deadline & parameterized _remaining_storno_sec (ZERO TypeError, ZERO hardcoded PILOT_LEG1_BOOKMAKER)
    seqs += 1
    pe_path = REPO_ROOT / "surebet" / "execution" / "pilot_engine.py"
    pe_src = pe_path.read_text(encoding="utf-8")
    pe_lines = pe_src.splitlines()
    raw_add_line = next((i + 1 for i, ln in enumerate(pe_lines) if "LIVE_CAPABILITIES[book1].cancel_window_sec" in ln), None)
    sa.check(raw_add_line is None, suite, "r34b_storno:no_raw_cancel_window_add", f"found raw add at line {raw_add_line}")
    hardcoded_fortuna = False
    found_rem_fn = False
    found_dl_fn = False
    pe_tree = ast.parse(pe_src)
    for node in pe_tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "_remaining_storno_sec":
            found_rem_fn = True
            for sub in ast.walk(node):
                if isinstance(sub, ast.Name) and sub.id == "PILOT_LEG1_BOOKMAKER":
                    hardcoded_fortuna = True
        elif isinstance(node, ast.FunctionDef) and node.name == "_resolve_leg1_storno_deadline":
            found_dl_fn = True
    sa.check(found_rem_fn and found_dl_fn, suite, "r34b_storno:helpers_present", f"rem={found_rem_fn} dl={found_dl_fn}")
    sa.check(hardcoded_fortuna is False, suite, "r34b_storno:no_hardcoded_pilot_leg1", "PILOT_LEG1_BOOKMAKER found in _remaining_storno_sec")

    # Fixed-window SK books: exact remaining seconds & deadlines
    for book, exp_win in (("Tipos", 60.0), ("NikeSK", 300.0), ("FortunaSK", 600.0)):
        rem_val = pe._remaining_storno_sec(book, 1000.0, 1000.0)
        exp_eval = evaluate_storno_window(book, 1000.0, 1000.0).remaining_sec
        dl_val = pe._resolve_leg1_storno_deadline(book, 1000.0)
        sa.check(rem_val == exp_win and rem_val == exp_eval, suite, f"r34b_storno:{book}:rem", f"rem={rem_val} eval={exp_eval} exp={exp_win}")
        sa.check(dl_val == 1000.0 + exp_win, suite, f"r34b_storno:{book}:deadline", f"dl={dl_val} exp={1000.0 + exp_win}")
        sa.check(pe._resolve_leg1_storno_deadline(book, 1000.0, ticket_deadline_at=1025.0) == 1025.0, suite, f"r34b_storno:{book}:tight_dl", "tight ticket deadline must win")
        sa.check(pe._resolve_leg1_storno_deadline(book, 1000.0, event_start_at=1015.0) == 1015.0, suite, f"r34b_storno:{book}:start_clamp", "event_start_at must clamp deadline")
        for ticket, start in itertools.product((None, 0, exp_win - 1, exp_win + 1), (exp_win - 2, exp_win + 2)):
            resolved = pe._resolve_leg1_storno_deadline(
                book, 1000, event_start_at=1000 + start, storno_activated=True,
                ticket_deadline_at=None if ticket is None else 1000 + ticket,
            )
            expected = 1000 + min(exp_win, start, exp_win if ticket is None else ticket)
            remaining = pe._remaining_storno_sec(book, 1000, expected, ticket_deadline_at=resolved,
                                                event_start_at=1000 + start, storno_activated=True)
            sa.check(resolved == expected and remaining == 0, suite, f"resolve:{book}:{ticket}:{start}",
                     "wrong deadline or positive remaining time at expiry")

    # Conditional-window (None) SK books: ZERO TypeError; explicit deadline, storno_activated=True (30s), fail-closed without proof
    for cond_bk in ("TipsportSK", "MonacoBetSK"):
        sa.check(LIVE_CAPABILITIES[cond_bk].cancel_window_sec is None, suite, f"r34b_storno:{cond_bk}:cap_none", "expected cancel_window_sec=None")
        try:
            dl_none = pe._resolve_leg1_storno_deadline(cond_bk, 1000.0, storno_activated=None)
            dl_false = pe._resolve_leg1_storno_deadline(cond_bk, 1000.0, storno_activated=False)
            dl_act = pe._resolve_leg1_storno_deadline(cond_bk, 1000.0, storno_activated=True)
            dl_exp = pe._resolve_leg1_storno_deadline(cond_bk, 1000.0, ticket_deadline_at=1045.0)
            dl_clamp = pe._resolve_leg1_storno_deadline(cond_bk, 1000.0, event_start_at=1020.0, ticket_deadline_at=1045.0)
            rem_none = pe._remaining_storno_sec(cond_bk, 1000.0, 1000.0, storno_activated=None)
            rem_false = pe._remaining_storno_sec(cond_bk, 1000.0, 1000.0, storno_activated=False)
            rem_act = pe._remaining_storno_sec(cond_bk, 1000.0, 1000.0, storno_activated=True)
            rem_exp = pe._remaining_storno_sec(cond_bk, 1000.0, 1010.0, ticket_deadline_at=1045.0)
            no_type_err = True
        except TypeError as exc:
            dl_none = dl_false = dl_act = dl_exp = dl_clamp = rem_none = rem_false = rem_act = rem_exp = exc
            no_type_err = False
        sa.check(no_type_err is True, suite, f"r34b_storno:{cond_bk}:no_typeerror", f"got TypeError: {dl_none}")
        sa.check(dl_none is None and dl_false is None, suite, f"r34b_storno:{cond_bk}:dl_fail_closed", f"none={dl_none} false={dl_false}")
        sa.check(dl_act == 1030.0 and dl_exp == 1045.0 and dl_clamp == 1020.0, suite, f"r34b_storno:{cond_bk}:dl_valid", f"act={dl_act} exp={dl_exp} clamp={dl_clamp}")
        sa.check(rem_none == 0.0 and rem_false == 0.0, suite, f"r34b_storno:{cond_bk}:rem_fail_closed", f"none={rem_none} false={rem_false}")
        sa.check(rem_act == 30.0 and rem_exp == 35.0, suite, f"r34b_storno:{cond_bk}:rem_valid", f"act={rem_act} exp={rem_exp}")

    # Non-cancellable bookmaker (Synottip): fail closed (0.0 / None)
    sa.check(pe._remaining_storno_sec("Synottip", 1000.0, 1000.0, storno_activated=True, ticket_deadline_at=1500.0) == 0.0, suite, "r34b_storno:Synottip:rem", "Synottip must be 0.0")
    sa.check(pe._resolve_leg1_storno_deadline("Synottip", 1000.0, storno_activated=True, ticket_deadline_at=1500.0) is None, suite, "r34b_storno:Synottip:dl", "Synottip deadline must be None")
    trans += 1

    sa.record_suite(suite, seqs, trans, sa.assertions - a0, d0)


# ---------------------------------------------------------------------------
# Public integration entry points
# ---------------------------------------------------------------------------

def run_execution_r35_suites(
    stats: Any,
    *,
    strict_upstream: bool = False,
    findings: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Run Suites R35-1, R35-3, R35-4 against real `surebet.execution`."""
    _ensure_repo_on_path()
    sa = _StatsAdapter(stats, strict_upstream=strict_upstream)
    _suite_r35_1_capability(sa)
    _suite_receipt_reload(sa)
    _suite_receipt_clock(sa)
    _suite_submit_receipt(sa)
    _suite_direct_refusal(sa)
    _suite_multiple_receipts(sa)
    _suite_r35_3_isolation(sa)
    _suite_r35_4_clear(sa)
    if findings is not None:
        findings.extend(sa.tracked_upstream_findings)
    return list(sa.tracked_upstream_findings)


def run_ledger_r35_suites(stats: Any) -> dict[str, Any]:
    """Run Suite R35-2 against real `PilotLedgerBridge`, `PilotStore`, `PilotEngine`, and BetTracker v2."""
    _ensure_repo_on_path()
    sa = _StatsAdapter(stats)
    _suite_r35_2_ledger(sa)
    _suite_refund_replay(sa)
    return dict(sa.suites)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Differential parity verifier for R34b-R35 Lean 4 models vs Python surebet/execution."
    )
    parser.add_argument(
        "--strict-upstream",
        action="store_true",
        help="Fail non-zero if tracked upstream findings are still reproduced.",
    )
    parser.add_argument(
        "--spec-only",
        action="store_true",
        help="Run pure Lean-reference-model self-checks only (no surebet.execution imports).",
    )
    args = parser.parse_args(argv)

    t0 = time.monotonic()
    stats = _StandaloneStats()
    if args.spec_only:
        run_spec_only_r35_suites(stats)
        mode = "spec_only"
    else:
        run_execution_r35_suites(stats, strict_upstream=args.strict_upstream)
        run_ledger_r35_suites(stats)
        mode = "direct_import"

    elapsed = round(time.monotonic() - t0, 3)
    failed = bool(stats.divergences) or (args.strict_upstream and bool(stats.tracked_upstream_findings))
    summary = {
        "domain": "R34b-R35 Execution, Ledger Exposure, Live Isolation & Ownership-Verified Clear",
        "source": mode,
        "status": "FAIL" if failed else "PASS",
        "total_sequences": stats.sequences,
        "total_transitions": stats.transitions,
        "total_invariant_checks": stats.assertions,
        "divergences": stats.divergences,
        "tracked_upstream_findings": stats.tracked_upstream_findings,
        "suites": stats.suites,
        "elapsed_s": elapsed,
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
