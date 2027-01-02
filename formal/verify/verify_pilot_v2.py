#!/usr/bin/env python3
"""100%-offline differential parity verifier for Pilot v2 (`pilot_policy/v2`) formal models.

Covers the 5 supplementary Pilot v2 invariant suites without weakening any legacy model:
  - Suite V2-1 (`v2_dispatch_evidence_no_revalidation`):
      `ExecutionStateMachine.lean` Section 11a — score >= 60 admission without waiting
      for revalidation, no quote-age gate, kickoff still applies, hard conflicts vetoed,
      mixed-snapshot rejection, and advisory-only warnings.
  - Suite V2-2 (`v2_deadlines_5s_reserve_reread_no_15s`):
      `ExecutionStateMachine.lean` Section 11b — `PILOT_V2_STORNO_RESERVE_S == 5`,
      removal of optional external deadlines and 15s post-fill age window, mandatory
      fresh post-fill re-read (`accepted <= confirmed2 <= now`), kickoff still applies,
      exact planned price unchanged, reserve veto preserving cancellation budget, and
      DRY sizing veto in `ExecutionStateMachine`.
  - Suite V2-3 (`v2_caps_25_24_1pct_net_roi_and_tariff`):
      `WholeEuroAlloc.lean` Pilot v2 supplement — fixed ceilings (25 EUR total, 24 EUR
      per leg, 3 tickets/book/day, 25 EUR attempt loss, 1000 EUR daily loss, 100 bp =
      1% net ROI floor), policy only narrows, exact 1% net ROI cliffs, `PilotTariff.allocate`
      and unknown-cost veto.
  - Suite V2-4 (`v2_one_attempt_grant_dry_isolation_and_broker_preflight`):
      `ExecutionStateMachine.lean` Section 11c — `PilotGrant.authorize` rejects
      DRY/OFF/HALTED, SQLite LIVE-only & immutability triggers, `MicroGrant` /
      `BrokerPreflight` reject versioned plans, `PilotPreflight` fresh SQLite read,
      score >= 60, kickoff, live-browser net ROI, `first_filled`, `claim_current`,
      permanent gate close on refusal, HALT latch, `ExecBrokerHandler` DRY isolation,
      single-intent `PilotArmGuard`, committed owner drain and emergency stop.
  - Suite V2-5 (`v2_repeatable_proven_end_3_tickets_and_halt`):
      `LedgerInvariants.lean` Section 7 — repeatable reservations only after proven
      terminal end (`HEDGED`, `STORNO_CONFIRMED` with refund credit, `ABORTED`), `FAILED`
      disarms LIVE, unproven/uncertain ends and missing refund credit HALT and block
      the next attempt, 3 tickets per bookmaker per Bratislava day (excluding `REJECTED`),
      single active attempt, unique `opportunity_hash`, and policy narrowing only.

Public integration entry points (zero top-level `surebet.*` imports):
  - `run_spec_only_v2_suites(stats)`
  - `run_execution_v2_suites(stats)`
  - `run_ledger_v2_suites(stats)`

Standalone CLI:
  python3 formal/verify/verify_pilot_v2.py [--spec-only]
"""
from __future__ import annotations

import argparse
from contextlib import closing
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from decimal import Decimal
from fractions import Fraction
import hashlib
import importlib.machinery
import importlib.util
import inspect
import itertools
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from typing import Any
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parents[2]
PILOT_V2_STORNO_RESERVE_S = 5
PILOT_V2_TOTAL_CENTS = 2500
PILOT_V2_LEG_CENTS = 2400
PILOT_V2_DAILY_TICKETS = 3
PILOT_V2_ATTEMPT_LOSS_CENTS = 2500
PILOT_V2_DAILY_LOSS_CENTS = 100_000
PILOT_V2_MIN_ROI_BP = 100
PILOT_V2_MIN_SCORE = 60
PILOT_V2_GRANT_TTL_S = 120

_SK_BOOKS = ("FortunaSK", "NikeSK", "Tipos", "TipsportSK", "MonacoBetSK", "Synottip")
_ONLINE_CANCEL_BOOKS = frozenset({"FortunaSK", "NikeSK", "Tipos", "TipsportSK", "MonacoBetSK"})
_VALID_REVAL_STATUSES = frozenset({"detected", "refreshing", "estimated", "confirmed"})
_COUNTED_OUTCOMES = frozenset({"PENDING", "ACCEPTED", "PARTIAL_ACCEPT", "AMBIGUOUS_SUBMIT"})
_ZERO_COUNT_OUTCOMES = frozenset({"UNTOUCHED", "REJECTED"})


# ---------------------------------------------------------------------------
# Pure Lean-reference models (ZERO surebet.* imports!)
# ---------------------------------------------------------------------------

def _is_finite_num(val: Any) -> bool:
    return type(val) in (int, float) and math.isfinite(float(val))


def lean_v2_candidate_admits(c: dict[str, Any], now: float) -> bool:
    """Mirror of `ExecutionStateMachine.lean` `pilotV2CandidateAdmits`."""
    if not _is_finite_num(now):
        return False
    score = c.get("identity_score")
    if not _is_finite_num(score) or not (PILOT_V2_MIN_SCORE <= float(score) <= 100.0):
        return False
    if c.get("hard_conflict", False) is not False:
        return False
    if c.get("reval_status") not in _VALID_REVAL_STATUSES:
        return False
    start1 = c.get("start1")
    start2 = c.get("start2")
    if not (_is_finite_num(start1) and _is_finite_num(start2)):
        return False
    if not (float(now) < float(start1) and float(now) < float(start2)):
        return False
    id_until = c.get("identity_valid_until")
    if id_until is not None:
        if not _is_finite_num(id_until) or not (float(now) < float(id_until)):
            return False
    q_conf = c.get("quote_confirmed_at")
    if q_conf is not None:
        if not _is_finite_num(q_conf) or float(q_conf) > float(now):
            return False
    profit_bp = c.get("profit_bp")
    if not _is_finite_num(profit_bp) or float(profit_bp) < PILOT_V2_MIN_ROI_BP:
        return False
    leg1, leg2 = c.get("leg1_book"), c.get("leg2_book")
    if leg1 not in _SK_BOOKS or leg2 not in _SK_BOOKS or leg1 == leg2:
        return False
    if leg1 not in _ONLINE_CANCEL_BOOKS:
        return False
    return True


def _opt_min(base: float, extra: float | None) -> float:
    return base if extra is None else min(base, extra)


def lean_v2_first_press_end(
    *,
    plan_at: float,
    prep_at: float,
    start1_at: float,
    start2_at: float,
    grant_expiry: float,
    reserve_s: float = PILOT_V2_STORNO_RESERVE_S,
    publication_at: float | None = None,
    price_at: float | None = None,
    identity_at: float | None = None,
) -> float | None:
    """Mirror of `ExecutionStateMachine.lean` `pilotV2FirstPressEnd`."""
    if not all(_is_finite_num(x) and float(x) > 0 for x in (plan_at, prep_at, start1_at, start2_at, grant_expiry, reserve_s)):
        return None
    if float(reserve_s) < PILOT_V2_STORNO_RESERVE_S:
        return None
    ext = grant_expiry
    for opt in (publication_at, price_at, identity_at):
        if opt is not None:
            if not _is_finite_num(opt) or float(opt) <= 0:
                return None
            ext = min(ext, float(opt))
    return min(min(float(plan_at), float(prep_at), float(start1_at)) - float(reserve_s), float(start2_at), float(ext))


def lean_v2_second_press_end(
    *,
    plan_at: float,
    prep_at: float,
    prior_storno_at: float,
    ticket_until: float,
    accepted_at: float,
    window_s: float,
    start1_at: float,
    start2_at: float,
    grant_expiry: float,
    reserve_s: float = PILOT_V2_STORNO_RESERVE_S,
    confirmed2_at: float,
    publication_at: float | None = None,
    price_at: float | None = None,
    identity_at: float | None = None,
) -> float | None:
    """Mirror of `ExecutionStateMachine.lean` `pilotV2SecondPressEnd` (NO 15s cap!)."""
    req = (plan_at, prep_at, prior_storno_at, ticket_until, accepted_at, window_s,
           start1_at, start2_at, grant_expiry, reserve_s, confirmed2_at)
    if not all(_is_finite_num(x) and float(x) > 0 for x in req):
        return None
    if float(reserve_s) < PILOT_V2_STORNO_RESERVE_S or float(confirmed2_at) < float(accepted_at):
        return None
    ext = float(grant_expiry)
    for opt in (publication_at, price_at, identity_at):
        if opt is not None:
            if not _is_finite_num(opt) or float(opt) <= 0:
                return None
            ext = min(ext, float(opt))
    d1 = min(float(plan_at), float(prep_at), float(prior_storno_at),
             float(ticket_until), float(accepted_at) + float(window_s), float(start1_at))
    d2 = min(d1 - float(reserve_s), float(start2_at), ext)
    if d2 <= float(confirmed2_at):
        return None
    return d2


def lean_v2_hedge_allowed(
    *,
    same_selection: bool,
    price_unchanged: bool,
    storno_activated: bool,
    other_checks: bool,
    recorded_at: float,
    accepted_at: float,
    confirmed2_at: float,
    now: float,
    start1_at: float,
    start2_at: float,
    d1: float,
    margin_s: float = 0.0,
) -> bool:
    """Mirror of `ExecutionStateMachine.lean` `pilotV2HedgeChecks` (NO 15s cap!)."""
    if not (same_selection is True and price_unchanged is True and storno_activated is True and other_checks is True):
        return False
    nums = (recorded_at, accepted_at, confirmed2_at, now, start1_at, start2_at, d1, margin_s)
    if not all(_is_finite_num(x) for x in nums) or float(margin_s) < 0:
        return False
    return (
        0 < float(accepted_at) <= float(confirmed2_at) <= float(now)
        and float(recorded_at) <= float(now)
        and float(now) < float(start1_at)
        and float(now) < float(start2_at)
        and float(now) + max(float(margin_s), float(PILOT_V2_STORNO_RESERVE_S)) < float(d1)
    )


def lean_v2_limits_narrow(*, policy_max_eur: int, policy_daily: int, policy_min_roi_bp: int) -> dict[str, int]:
    """Mirror of `WholeEuroAlloc.lean` `pilotV2NarrowLimits`."""
    total = min(max(0, int(policy_max_eur)) * 100, PILOT_V2_TOTAL_CENTS)
    leg = 0 if total <= 100 else min(PILOT_V2_LEG_CENTS, total - 100)
    return dict(
        total_cents=total,
        leg_cents=leg,
        daily_tickets=min(PILOT_V2_DAILY_TICKETS, max(0, int(policy_daily))),
        attempt_loss_cents=PILOT_V2_ATTEMPT_LOSS_CENTS,
        daily_loss_cents=PILOT_V2_DAILY_LOSS_CENTS,
        min_roi_bp=max(int(policy_min_roi_bp), PILOT_V2_MIN_ROI_BP),
    )


def lean_v2_stakes_valid(
    lim: dict[str, int], s1: int, s2: int, costs: tuple[int, int] | None
) -> bool:
    """Mirror of `WholeEuroAlloc.lean` `pilotV2StakesValid` (in cents)."""
    if costs is None or type(costs) is not tuple or len(costs) != 2:
        return False
    c1, c2 = costs
    if any(type(v) is not int for v in (s1, s2, c1, c2)):
        return False
    if c1 < 0 or c2 < 0:
        return False
    if any(s < 100 or s % 100 != 0 or s > lim["leg_cents"] for s in (s1, s2)):
        return False
    if s1 + s2 > lim["total_cents"]:
        return False
    return s1 + s2 + c1 + c2 <= lim["attempt_loss_cents"]


def lean_v2_net_admissible(
    lim: dict[str, int], price1: str, price2: str, s1: int, s2: int, costs: tuple[int, int] | None
) -> bool:
    """Mirror of `WholeEuroAlloc.lean` `pilotV2NetAdmissible`."""
    if not lean_v2_stakes_valid(lim, s1, s2, costs):
        return False
    assert costs is not None
    fee = costs[0] + costs[1]
    p1 = Fraction(price1)
    p2 = Fraction(price2)
    total = s1 + s2
    pay1 = (s1 * p1.numerator) // p1.denominator
    pay2 = (s2 * p2.numerator) // p2.denominator
    net = min(pay1, pay2) - fee - total
    bp = max(lim["min_roi_bp"], PILOT_V2_MIN_ROI_BP)
    return net > 0 and net * 10_000 >= bp * total


def lean_v2_authorize_grant(
    mode: str,
    env_live: bool,
    allow_unverified: bool,
    policy_ver: str,
    plan_schema: str,
    grant: dict[str, Any],
    now: float,
    tariff_exp: float,
) -> dict[str, Any] | None:
    """Mirror of `ExecutionStateMachine.lean` `authorizePilotV2Grant`."""
    if mode != "LIVE" or env_live is not True or allow_unverified is not False:
        return None
    if policy_ver != "pilot_policy/v2" or plan_schema != "pilot_plan/v2":
        return None
    score = grant.get("score")
    if not _is_finite_num(score) or not (PILOT_V2_MIN_SCORE <= float(score) <= 100.0):
        return None
    if grant.get("hard_conflict", False) is not False or grant.get("net_roi_ok") is not True:
        return None
    s1, s2, cost = grant.get("leg1_cents"), grant.get("leg2_cents"), grant.get("cost_cents")
    if any(type(x) is not int for x in (s1, s2, cost)) or cost < 0:
        return None
    if not (100 <= s1 <= PILOT_V2_LEG_CENTS and 100 <= s2 <= PILOT_V2_LEG_CENTS):
        return None
    if s1 + s2 + cost > PILOT_V2_ATTEMPT_LOSS_CENTS:
        return None
    issued, exp = grant.get("issued_at"), grant.get("expires_at")
    start1, start2 = grant.get("start1"), grant.get("start2")
    if not all(_is_finite_num(x) and float(x) > 0 for x in (issued, exp, start1, start2, now, tariff_exp)):
        return None
    cap_end = min(float(issued) + PILOT_V2_GRANT_TTL_S, float(tariff_exp), float(start1), float(start2))
    id_until = grant.get("identity_valid_until")
    if id_until is not None:
        if not _is_finite_num(id_until) or float(id_until) <= 0:
            return None
        cap_end = min(cap_end, float(id_until))
    if not (float(issued) <= float(now) < float(exp) <= cap_end):
        return None
    return dict(grant)


@dataclass(frozen=True)
class LeanV2BrokerGate:
    attempt_id: str
    closed: bool = False
    halted: bool = False
    guard_clear: bool = True
    first_filled: bool = False
    active_grant: dict[str, Any] | None = None


def lean_v2_guard_allows(running, emergency, start, owner, requested):
    """Effective guard permission; claim and safety are separate checks."""
    return not emergency and (running or (not start and owner is not None and owner == requested))


def lean_v2_broker_check(
    gate: LeanV2BrokerGate,
    *,
    mode: str,
    env_live: bool,
    allow_unverified: bool,
    req_attempt_id: str,
    req_binding: str,
    is_submit: bool,
    is_leg2: bool,
    claim_current: bool,
    prices_net_ok: bool,
    route_clear: bool,
    safety_clear: bool,
    now: float,
) -> tuple[LeanV2BrokerGate, bool]:
    """Mirror of `ExecutionStateMachine.lean` `pilotV2BrokerStep`."""
    deny = (replace(gate, closed=True), False)
    if (
        gate.closed
        or gate.halted
        or not gate.guard_clear
        or not safety_clear
        or mode != "LIVE"
        or env_live is not True
        or allow_unverified is not False
        or not route_clear
        or not prices_net_ok
    ):
        return deny
    g = gate.active_grant
    if g is None or g.get("attempt_id") != gate.attempt_id or req_attempt_id != g.get("attempt_id"):
        return deny
    if req_binding != g.get("binding"):
        return deny
    if not (_is_finite_num(now) and float(g["issued_at"]) <= float(now) < float(g["expires_at"])):
        return deny
    if not (float(now) < float(g["start1"]) and float(now) < float(g["start2"])):
        return deny
    id_until = g.get("identity_valid_until")
    if id_until is not None and not (float(now) < float(id_until)):
        return deny
    if is_submit and ((is_leg2 != gate.first_filled) or claim_current is not True):
        return deny
    return (gate, True)


@dataclass(frozen=True)
class LeanV2Attempt:
    aid: str
    opp_hash: str
    book1: str
    book2: str
    s1: int
    s2: int
    cost_cents: int
    status: str = "IN_PROGRESS"
    leg1_outcome: str = "UNTOUCHED"
    leg1_obs: int | None = None
    leg2_outcome: str = "UNTOUCHED"
    leg2_obs: int | None = None
    storno_refund_credited: bool = False
    crash_resolved: bool = False


@dataclass(frozen=True)
class LeanV2LedgerState:
    live_armed: bool = False
    halted: bool = False
    overfill_incident: bool = False
    unresolved_crash: bool = False
    active_aid: str | None = None
    attempts: tuple[LeanV2Attempt, ...] = ()
    daily_loss_cents: int = 0
    daily_loss_cap: int = PILOT_V2_DAILY_LOSS_CENTS
    policy_daily: int = 5


def lean_v2_open_cost(principal: int, ceiling: int, paid: int) -> int:
    """Conservation form of LedgerInvariants.pilotV2_open_cost_conservation."""
    return 0 if principal == 0 else principal + max(ceiling, paid) - paid


def lean_v2_ledger_init(*, policy_daily: int = 5, daily_loss_cap: int = PILOT_V2_DAILY_LOSS_CENTS) -> LeanV2LedgerState:
    return LeanV2LedgerState(daily_loss_cap=min(daily_loss_cap, PILOT_V2_DAILY_LOSS_CENTS), policy_daily=policy_daily)


def _v2_intent_count(outcome: str) -> int:
    return 1 if outcome in _COUNTED_OUTCOMES else 0


def lean_v2_book_tickets(attempts: tuple[LeanV2Attempt, ...], book: str) -> int:
    total = 0
    for a in attempts:
        if a.book1 == book:
            total += _v2_intent_count(a.leg1_outcome)
        if a.book2 == book:
            total += _v2_intent_count(a.leg2_outcome)
    return total


def lean_v2_attempt_proven_terminal(a: LeanV2Attempt) -> bool:
    if a.crash_resolved:
        return True
    if a.status == "HEDGED":
        return (
            a.leg1_outcome == "ACCEPTED" and a.leg1_obs == a.s1
            and a.leg2_outcome == "ACCEPTED" and a.leg2_obs == a.s2
        )
    if a.status == "STORNO_CONFIRMED":
        return (
            a.leg1_outcome in ("ACCEPTED", "PARTIAL_ACCEPT")
            and a.leg1_obs is not None and a.leg1_obs <= a.s1
            and a.leg2_outcome in _ZERO_COUNT_OUTCOMES
            and a.storno_refund_credited is True
        )
    if a.status in ("ABORTED", "FAILED"):
        return a.leg1_outcome in _ZERO_COUNT_OUTCOMES and a.leg2_outcome in _ZERO_COUNT_OUTCOMES
    return False


def _v2_all_proven(attempts: tuple[LeanV2Attempt, ...]) -> bool:
    return all(lean_v2_attempt_proven_terminal(a) for a in attempts)


def _v2_replace_attempt(attempts: tuple[LeanV2Attempt, ...], aid: str, fn: Any) -> tuple[LeanV2Attempt, ...]:
    return tuple(fn(a) if a.aid == aid else a for a in attempts)


def _v2_find_attempt(attempts: tuple[LeanV2Attempt, ...], aid: str) -> LeanV2Attempt | None:
    return next((a for a in attempts if a.aid == aid), None)


def lean_v2_ledger_step(s: LeanV2LedgerState, op: tuple[Any, ...]) -> LeanV2LedgerState:
    kind = op[0]
    cap_per_book = min(PILOT_V2_DAILY_TICKETS, s.policy_daily)
    if kind == "arm_live":
        if not s.halted and not s.overfill_incident and not s.unresolved_crash and s.active_aid is None and _v2_all_proven(s.attempts):
            return replace(s, live_armed=True)
        return s
    if kind == "reserve":
        _, aid, opp_hash, b1, b2, s1, s2, cost = op
        if (
            s.live_armed and not s.halted and not s.overfill_incident and not s.unresolved_crash
            and s.active_aid is None and _v2_all_proven(s.attempts)
            and all(a.opp_hash != opp_hash for a in s.attempts)
            and b1 != b2 and b1 in _ONLINE_CANCEL_BOOKS and b2 in _SK_BOOKS
            and 100 <= s1 <= PILOT_V2_LEG_CENTS and 100 <= s2 <= PILOT_V2_LEG_CENTS
            and s1 + s2 + cost <= PILOT_V2_ATTEMPT_LOSS_CENTS
            and lean_v2_book_tickets(s.attempts, b1) < cap_per_book
            and lean_v2_book_tickets(s.attempts, b2) < cap_per_book
            and s.daily_loss_cents + s1 + s2 + cost <= s.daily_loss_cap
        ):
            rec = LeanV2Attempt(aid, opp_hash, b1, b2, s1, s2, cost)
            return replace(s, active_aid=aid, attempts=(rec,) + s.attempts)
        return s
    if kind == "claim_leg1":
        aid = op[1]
        a = _v2_find_attempt(s.attempts, aid)
        if (s.active_aid == aid and a is not None and not s.halted and not s.overfill_incident
                and not s.unresolved_crash and a.leg1_outcome == "UNTOUCHED"
                and lean_v2_book_tickets(s.attempts, a.book1) < cap_per_book):
            return replace(s, attempts=_v2_replace_attempt(s.attempts, aid, lambda x: replace(x, leg1_outcome="PENDING")))
        return s
    if kind == "resolve_leg1":
        _, aid, outcome, obs = op
        a = _v2_find_attempt(s.attempts, aid)
        if a is not None and a.leg1_outcome == "PENDING":
            is_amb = outcome == "AMBIGUOUS_SUBMIT"
            return replace(
                s,
                halted=s.halted or is_amb,
                live_armed=False if is_amb else s.live_armed,
                attempts=_v2_replace_attempt(s.attempts, aid, lambda x: replace(x, leg1_outcome=outcome, leg1_obs=obs)),
            )
        return s
    if kind == "claim_leg2":
        aid = op[1]
        a = _v2_find_attempt(s.attempts, aid)
        if (s.active_aid == aid and a is not None and not s.halted and not s.overfill_incident
                and not s.unresolved_crash and a.leg1_outcome == "ACCEPTED" and a.leg1_obs == a.s1
                and a.leg2_outcome == "UNTOUCHED"
                and lean_v2_book_tickets(s.attempts, a.book2) < cap_per_book):
            return replace(s, attempts=_v2_replace_attempt(s.attempts, aid, lambda x: replace(x, leg2_outcome="PENDING")))
        return s
    if kind == "resolve_leg2":
        _, aid, outcome, obs = op
        a = _v2_find_attempt(s.attempts, aid)
        if a is not None and a.leg2_outcome == "PENDING":
            is_amb = outcome == "AMBIGUOUS_SUBMIT"
            return replace(
                s,
                halted=s.halted or is_amb,
                live_armed=False if is_amb else s.live_armed,
                attempts=_v2_replace_attempt(s.attempts, aid, lambda x: replace(x, leg2_outcome=outcome, leg2_obs=obs)),
            )
        return s
    if kind == "credit_storno_refund":
        aid = op[1]
        if _v2_find_attempt(s.attempts, aid) is not None:
            return replace(s, attempts=_v2_replace_attempt(s.attempts, aid, lambda x: replace(x, storno_refund_credited=True)))
        return s
    if kind == "finish":
        _, aid, status = op
        a = _v2_find_attempt(s.attempts, aid)
        if s.active_aid == aid and a is not None and status != "IN_PROGRESS":
            upd = replace(a, status=status)
            proven = lean_v2_attempt_proven_terminal(upd)
            attempts2 = _v2_replace_attempt(s.attempts, aid, lambda x: replace(x, status=status))
            return replace(
                s,
                active_aid=None,
                attempts=attempts2,
                halted=s.halted or (not proven),
                live_armed=False if (not proven or status == "FAILED") else s.live_armed,
            )
        return s
    if kind == "record_overfill":
        return replace(s, overfill_incident=True, halted=True, live_armed=False)
    if kind == "crash":
        return replace(s, unresolved_crash=True, halted=True, live_armed=False, active_aid=None)
    if kind == "resolve_crash":
        aid = op[1]
        if _v2_find_attempt(s.attempts, aid) is not None:
            return replace(
                s, unresolved_crash=False, halted=True, live_armed=False,
                attempts=_v2_replace_attempt(s.attempts, aid, lambda x: replace(x, crash_resolved=True)),
            )
        return s
    if kind == "acknowledge_halt":
        if not s.overfill_incident and not s.unresolved_crash and s.active_aid is None and _v2_all_proven(s.attempts):
            return replace(s, halted=False, live_armed=False)
        return replace(s, live_armed=False)
    raise ValueError(f"Unknown op: {kind!r}")


# ---------------------------------------------------------------------------
# Stats compatibility adapter & temp dir helpers
# ---------------------------------------------------------------------------

def _real_tmpdir(prefix: str = "verify_pilot_v2_") -> tempfile.TemporaryDirectory[str]:
    base = os.path.realpath("/private/tmp") if Path("/private/tmp").is_dir() else os.path.realpath(tempfile.gettempdir())
    return tempfile.TemporaryDirectory(prefix=prefix, dir=base)


def _ensure_repo_on_path() -> None:
    repo_str = str(REPO_ROOT)
    if repo_str not in sys.path:
        sys.path.insert(0, repo_str)


class _StatsAdapter:
    def __init__(self, stats: Any | None = None) -> None:
        self.raw = stats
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

    def record_suite(self, name: str, sequences: int, transitions: int, assertions: int, div_before: int) -> None:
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

    def check(self, cond: bool, suite: str, case: str, detail: str) -> None:
        self.assertions += 1
        if not cond:
            self.divergences.append({"suite": suite, "case": case, "detail": detail})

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


# ---------------------------------------------------------------------------
# Pure spec-only self-checks (ZERO surebet.* imports)
# ---------------------------------------------------------------------------

def run_spec_only_v2_suites(stats: Any) -> dict[str, Any]:
    sa = _StatsAdapter(stats)
    now = 1_800_000_000.0

    # V2-1 spec: candidate admission
    s1 = "v2_spec_dispatch_evidence_no_revalidation"
    a0, d0 = sa.assertions, sa.div_count()
    base = dict(
        identity_score=60, identity_verified=False, reval_status="detected",
        hard_conflict=False, identity_valid_until=None, start1=now + 10.0, start2=now + 10.0,
        quote_confirmed_at=None, profit_bp=100, leg1_book="FortunaSK", leg2_book="NikeSK",
    )
    for st in ("detected", "refreshing", "estimated", "confirmed"):
        for sc in (60, 75, 100):
            sa.check(lean_v2_candidate_admits({**base, "reval_status": st, "identity_score": sc}, now), s1, f"{st}:{sc}", "must admit")
    for sc in (0, 59, 59.99, 100.01):
        sa.check(not lean_v2_candidate_admits({**base, "identity_score": sc}, now), s1, f"bad_score:{sc}", "must reject bad score")
    sa.check(not lean_v2_candidate_admits({**base, "reval_status": "invalidated"}, now), s1, "invalidated", "must reject invalidated")
    sa.check(not lean_v2_candidate_admits({**base, "hard_conflict": True}, now), s1, "conflict", "must reject hard conflict")
    sa.check(not lean_v2_candidate_admits({**base, "start1": now}, now), s1, "kickoff1", "must reject started leg1")
    sa.check(not lean_v2_candidate_admits({**base, "start2": now}, now), s1, "kickoff2", "must reject started leg2")
    sa.check(lean_v2_candidate_admits({**base, "quote_confirmed_at": 1.0}, now), s1, "old_quote", "no quote age gate")
    sa.check(not lean_v2_candidate_admits({**base, "quote_confirmed_at": now + 1.0}, now), s1, "future_quote", "clock ahead veto")
    sa.check(not lean_v2_candidate_admits({**base, "leg1_book": "Synottip"}, now), s1, "syn_leg1", "Synottip leg2 only")
    sa.record_suite(s1, 21, 0, sa.assertions - a0, d0)

    # V2-2 spec: 5s reserve, no 15s cap, fresh post-fill re-read
    s2 = "v2_spec_deadlines_5s_reserve_reread_no_15s"
    a0, d0 = sa.assertions, sa.div_count()
    sa.check(lean_v2_first_press_end(plan_at=180, prep_at=170, start1_at=160, start2_at=165, grant_expiry=190, reserve_s=5) == 155, s2, "first_5s", "first deadline")
    sa.check(lean_v2_first_press_end(plan_at=180, prep_at=170, start1_at=160, start2_at=165, grant_expiry=190, reserve_s=4) is None, s2, "first_4s", "4s reserve rejected")
    sa.check(lean_v2_second_press_end(plan_at=300, prep_at=290, prior_storno_at=250, ticket_until=260, accepted_at=100, window_s=600, start1_at=300, start2_at=300, grant_expiry=300, reserve_s=5, confirmed2_at=105) == 245, s2, "second_5s", "second deadline")
    sa.check(lean_v2_hedge_allowed(same_selection=True, price_unchanged=True, storno_activated=True, other_checks=True, recorded_at=129, accepted_at=100, confirmed2_at=105, now=130, start1_at=300, start2_at=300, d1=250), s2, "no_15s", "25s post-fill allowed")
    sa.check(not lean_v2_hedge_allowed(same_selection=True, price_unchanged=True, storno_activated=True, other_checks=True, recorded_at=129, accepted_at=100, confirmed2_at=105, now=130, start1_at=300, start2_at=300, d1=135), s2, "reserve_exhausted", "5s reserve veto")
    sa.check(not lean_v2_hedge_allowed(same_selection=True, price_unchanged=True, storno_activated=True, other_checks=True, recorded_at=129, accepted_at=100, confirmed2_at=99, now=130, start1_at=300, start2_at=300, d1=250), s2, "prefill_reject", "must re-read after fill")
    sa.record_suite(s2, 6, 0, sa.assertions - a0, d0)

    # V2-3 spec: limits, 25/24, 1% net ROI
    s3 = "v2_spec_caps_25_24_1pct_net_roi"
    a0, d0 = sa.assertions, sa.div_count()
    lim = lean_v2_limits_narrow(policy_max_eur=45, policy_daily=10, policy_min_roi_bp=50)
    sa.check(lim["total_cents"] == 2500 and lim["leg_cents"] == 2400 and lim["daily_tickets"] == 3 and lim["min_roi_bp"] == 100, s3, "narrow_ceilings", f"got {lim}")
    sa.check(lean_v2_stakes_valid(lim, 2400, 100, (0, 0)), s3, "24_1_ok", "24+1 allowed")
    sa.check(not lean_v2_stakes_valid(lim, 2500, 100, (0, 0)), s3, "25_1_no", "25 leg rejected")
    sa.check(not lean_v2_stakes_valid(lim, 1300, 1300, (0, 0)), s3, "13_13_no", "26 total rejected")
    sa.check(not lean_v2_stakes_valid(lim, 1200, 1300, (1, 0)), s3, "loss_2501_no", "attempt loss > 2500 rejected")
    sa.check(not lean_v2_stakes_valid(lim, 1200, 1200, None), s3, "costs_none", "unknown costs rejected")
    sa.check(lean_v2_net_admissible(lim, "2.02", "2.02", 100, 100, (0, 0)), s3, "roi_exact_ok", "2.02/2.02 zero fee ok")
    sa.check(not lean_v2_net_admissible(lim, "2.02", "2.02", 100, 100, (1, 0)), s3, "roi_exact_fee_no", "1c fee kills 1%")
    sa.record_suite(s3, 8, 0, sa.assertions - a0, d0)

    # V2-4 spec: DRY isolation & broker gate
    s4 = "v2_spec_one_attempt_grant_dry_isolation"
    a0, d0 = sa.assertions, sa.div_count()
    grant = dict(
        attempt_id="a1", opp_hash="a" * 64, binding="b" * 64, leg1_cents=1200, leg2_cents=1300,
        cost_cents=0, issued_at=1000.0, expires_at=1120.0, start1=2000.0, start2=2000.0,
        identity_valid_until=None, score=60, hard_conflict=False, net_roi_ok=True,
    )
    sa.check(lean_v2_authorize_grant("LIVE", True, False, "pilot_policy/v2", "pilot_plan/v2", grant, 1010.0, 1200.0) is not None, s4, "live_ok", "LIVE v2 authorized")
    for mode in ("DRY_RUN", "OFF", "HALTED"):
        sa.check(lean_v2_authorize_grant(mode, True, False, "pilot_policy/v2", "pilot_plan/v2", grant, 1010.0, 1200.0) is None, s4, f"mode_no:{mode}", f"{mode} never authorized")
    sa.check(lean_v2_authorize_grant("LIVE", False, False, "pilot_policy/v2", "pilot_plan/v2", grant, 1010.0, 1200.0) is None, s4, "env_off", "env off never authorized")
    sa.check(lean_v2_authorize_grant("LIVE", True, True, "pilot_policy/v2", "pilot_plan/v2", grant, 1010.0, 1200.0) is None, s4, "unver_no", "allow_unverified forbidden")
    gate = LeanV2BrokerGate(attempt_id="a1", active_grant=grant)
    g2, ok = lean_v2_broker_check(gate, mode="LIVE", env_live=True, allow_unverified=False, req_attempt_id="a1", req_binding="b" * 64, is_submit=True, is_leg2=False, claim_current=False, prices_net_ok=True, route_clear=True, safety_clear=True, now=1010.0)
    sa.check(not ok and g2.closed, s4, "gate_close", "refusal closes gate permanently")
    for owner in (None, "a1", "other"):
        for start in (False, True):
            for emergency in (False, True):
                allowed = lean_v2_guard_allows(False, emergency, start, owner, "a1")
                _, accepted = lean_v2_broker_check(
                    replace(gate, guard_clear=allowed), mode="LIVE", env_live=True, allow_unverified=False,
                    req_attempt_id="a1", req_binding=grant["binding"], is_submit=True, is_leg2=False,
                    claim_current=True, prices_net_ok=True, route_clear=True, safety_clear=True, now=1010.0)
                sa.check(accepted == (owner == "a1" and not start and not emergency), s4,
                         f"guard:{owner}:{start}:{emergency}", "only the existing owner may finish")
    sa.record_suite(s4, 19, 13, sa.assertions - a0, d0)

    # V2-5 spec: repeatable proven end, 3 tickets/book, HALT
    s5 = "v2_spec_repeatable_proven_end_3_tickets_halt"
    a0, d0 = sa.assertions, sa.div_count()
    ls = lean_v2_ledger_step(lean_v2_ledger_init(), ("arm_live",))
    ls = lean_v2_ledger_step(ls, ("reserve", "a1", "h1", "FortunaSK", "NikeSK", 100, 100, 0))
    ls = lean_v2_ledger_step(ls, ("claim_leg1", "a1"))
    ls = lean_v2_ledger_step(ls, ("resolve_leg1", "a1", "ACCEPTED", 100))
    ls = lean_v2_ledger_step(ls, ("finish", "a1", "STORNO_CONFIRMED"))
    sa.check(ls.halted and not ls.live_armed, s5, "storno_no_credit_halts", "uncredited storno must halt")
    sa.check(len(lean_v2_ledger_step(ls, ("reserve", "a2", "h2", "FortunaSK", "NikeSK", 100, 100, 0)).attempts) == 1, s5, "halted_blocks_reserve", "halt blocks next reservation")
    sa.record_suite(s5, 1, 6, sa.assertions - a0, d0)
    return {"suites": sa.suites, "assertions": sa.assertions}


# ---------------------------------------------------------------------------
# Suite V2-1: Dispatch & Evidence Gate (No Wait for Revalidation, Score >= 60)
# ---------------------------------------------------------------------------

def _suite_v2_1_dispatch_evidence(sa: _StatsAdapter) -> None:
    from surebet.execution import pilot_settlement as ev
    from surebet.execution.policy import ExecutionPolicy, LegQuote, evaluate_pilot_policy
    from surebet.execution.tests_pilot_engine import T0, _make_opp
    from surebet.ingestion.contract import Semantics
    from surebet.settlement import publication_risks

    suite = "v2_dispatch_evidence_no_revalidation"
    a0, d0 = sa.assertions, sa.div_count()
    seqs = 0
    trans = 0

    def cand(**overrides):
        opp = _make_opp(
            identity_verified=False, identity_status="provisional",
            extra={"identity_score": 60}, price1="2.10",
            settlement="unverified", settlement_completed="unverified",
            settlement_status="unknown", leg1_confirmed_at=T0 - 3600, leg2_confirmed_at=T0 - 3600,
        )
        tiers = {"completed": "unverified", "postponement": "different"}
        opp = replace(
            opp,
            legs=tuple(replace(l, rules_version=None) for l in opp.legs),
            settlement_tiers=tiers, settlement_proof=None,
            settlement_risk_codes=publication_risks("unverified", tiers, ["retirement"]),
        )
        return replace(opp, **overrides)

    def quotes(opp):
        return tuple(LegQuote(**{k: getattr(l, k) for k in LegQuote.__dataclass_fields__}) for l in opp.legs)

    policy = ExecutionPolicy(
        active_hours_start=None, active_hours_end=None,
        require_verified_postponement_settlement=True,
    )

    # 1. Score matrix: 59/NaN/Inf/None/101/bool rejected; 60, 60.01, 100 accepted (with unverified identity & settlement)
    for score, exp_ok in ((None, False), (False, False), ("75", False), (59, False), (59.99, False),
                          (60, True), (60.01, True), (100, True), (100.01, False),
                          (float("nan"), False), (float("inf"), False)):
        seqs += 1
        opp = cand(extra={"identity_score": score})
        plan = ev.build_plan(opp, opp.legs, (100, 100), pilot_v2=True)
        got_ok = (plan is not None) and (ev.risks(plan, quotes=quotes(opp), stakes=(100, 100)) == ())
        sa.check(got_ok == exp_ok, suite, f"score:{score}", f"got={got_ok} exp={exp_ok}")

    # 2. Hard vetoes always block even when score == 100
    for name, chg in (
        ("identity_conflict", dict(identity_conflict=True)),
        ("settlement_conflict", dict(settlement_conflict=True)),
        ("identity_revoked", dict(identity_status="revoked")),
        ("identity_mismatch", dict(identity_status="mismatch")),
        ("settlement_incompatible", dict(settlement_status="incompatible")),
        ("is_live", dict(is_live=True)),
    ):
        seqs += 1
        opp = cand(extra={"identity_score": 100}, **chg)
        plan = ev.build_plan(opp, opp.legs, (100, 100), pilot_v2=True)
        sa.check(plan is None or bool(ev.risks(plan)), suite, f"hard_veto:{name}", f"veto bypassed for {name}")

    # 3. Quote age removed (None and very old allowed), clock ahead and kickoff still apply
    old_opp = cand(legs=tuple(replace(l, confirmed_at=None, event_start_at=T0 + 10.0) for l in cand().legs))
    old_plan = ev.build_plan(old_opp, old_opp.legs, (100, 100), pilot_v2=True)
    res_none = evaluate_pilot_policy(
        policy, quotes(old_opp), T0, event={"pilot_plan": old_plan, "sport": old_opp.sport},
        stakes_cents=(100, 100), identity_verified=False, roi_pct=20,
        settlement_completed="unverified", settlement_status="unknown",
    )
    sa.check(res_none.allowed, suite, "no_quote_age_none", f"blocks={res_none.block_codes}")
    sa.check("identity_unverified" in res_none.warning_codes and "settlement_proof_missing" in res_none.warning_codes,
             suite, "advisory_warnings", f"warnings={res_none.warning_codes}")
    res_kick = evaluate_pilot_policy(
        policy, quotes(old_opp), T0 + 10.0, event={"pilot_plan": old_plan, "sport": old_opp.sport},
        stakes_cents=(100, 100), identity_verified=False, roi_pct=20,
        settlement_completed="unverified", settlement_status="unknown",
    )
    sa.check(not res_kick.allowed and "event_already_started" in res_kick.block_codes,
             suite, "kickoff_exact_boundary", f"blocks={res_kick.block_codes}")
    res_ahead = evaluate_pilot_policy(
        policy, tuple(replace(q, confirmed_at=T0 + 10.0) for q in quotes(old_opp)), T0,
        event={"pilot_plan": old_plan, "sport": old_opp.sport},
        stakes_cents=(100, 100), identity_verified=False, roi_pct=20,
        settlement_completed="unverified", settlement_status="unknown",
    )
    sa.check(not res_ahead.allowed and "freshness_clock_ahead" in res_ahead.block_codes,
             suite, "clock_ahead_veto", f"blocks={res_ahead.block_codes}")
    # Expired identity still blocks
    id_exp_opp = cand(identity_valid_until=T0 + 5.0)
    id_exp_plan = ev.build_plan(id_exp_opp, id_exp_opp.legs, (100, 100), pilot_v2=True)
    sa.check(not evaluate_pilot_policy(
        policy, quotes(id_exp_opp), T0 + 5.0, event={"pilot_plan": id_exp_plan, "sport": id_exp_opp.sport},
        stakes_cents=(100, 100), identity_verified=False, roi_pct=20,
        settlement_completed="unverified", settlement_status="unknown",
    ).allowed, suite, "identity_expired_blocks", "expired identity must block")
    # Mixed snapshot / contradictory event fields rejected
    for name, extra_ev in (
        ("score_conflict", {"identity_score": 55}),
        ("verified_conflict", {"identity_verified": True}),
        ("legacy_reval_pilot", {"revalidation": {"pilot": True}}),
        ("market_conflict", {"market": "btts"}),
    ):
        sa.check(not evaluate_pilot_policy(
            policy, quotes(old_opp), T0, event={"pilot_plan": old_plan, "sport": old_opp.sport, **extra_ev},
            stakes_cents=(100, 100), identity_verified=False, roi_pct=20,
            settlement_completed="unverified", settlement_status="unknown",
        ).allowed, suite, f"mixed_ev:{name}", f"event conflict bypassed: {name}")
    # Legacy v1 build_plan still rejects unverified candidate
    sa.check(bool(ev.risks(ev.build_plan(cand(), cand().legs, (100, 100)))),
             suite, "legacy_still_rejects_unverified", "v1 must stay strict")
    # Exact native scope: Synottip/Stake/NikeSK cannot be leg1 in v2 plan for non-cancel/rank check
    plan_ok = ev.build_plan(cand(), cand().legs, (100, 100), pilot_v2=True)
    for bad_book in ("Stake", "Synottip"):
        bad_p = deepcopy(plan_ok)
        bad_p["legs"][0]["bookmaker"] = bad_book
        sa.check(bool(ev.risks(bad_p)), suite, f"bad_leg1:{bad_book}", f"{bad_book} allowed as leg1")
    seqs += 8

    # 4. Lane A pre-revalidation dispatcher predicate (`ArbSearch._pilot_candidate`)
    from surebet.inspector.arb import ArbSearch
    for st in ("detected", "refreshing", "estimated", "confirmed", "invalidated"):
        row_ok = st != "invalidated"
        fake_leg1 = Mock(bookmaker="FortunaSK", price="2.10", outcome="home", quote=Mock(continuity=1))
        fake_leg2 = Mock(bookmaker="NikeSK", price="2.10", outcome="away", quote=Mock(continuity=2))
        fake_sb = Mock(key="k1", market="h2h", profit_pct=1.0, legs=(fake_leg1, fake_leg2))
        row = dict(
            key="k1", market="h2h", state="active", end_cause=None, live=False,
            event={"live": False, "start": T0 + 10.0, "identity_conflict": False},
            identity_conflict=False, operator_blocked=False, identity_blocked=False,
            identity_status="provisional", identity_provisional=True, identity_verified=False,
            klass="provisional", match_confidence={"score": 60}, profit=1.0,
            settlement="unverified", settlement_status="unknown", active_since=T0 - 5.0,
            legs=[
                dict(source="s1", fixture="f1", market_id="m1", selection_id="x1",
                     bookmaker="FortunaSK", price="2.10", outcome="home",
                     observed_at=T0 - 9999.0, native_start=T0 + 10.0),
                dict(source="s2", fixture="f2", market_id="m2", selection_id="x2",
                     bookmaker="NikeSK", price="2.10", outcome="away",
                     observed_at=T0 - 9999.0, native_start=T0 + 10.0),
            ],
        )
        nf_side = [
            dict(source="s1", fixture="f1", market_id="m1", selection_id="x1"),
            dict(source="s2", fixture="f2", market_id="m2", selection_id="x2"),
        ]
        with patch("surebet.inspector.arb.native_fields", side_effect=nf_side):
            got = ArbSearch._pilot_candidate(row, (fake_sb, None, {"n": 1}), st, T0)
        sa.check(got == row_ok, suite, f"arb_candidate_status:{st}", f"got={got} exp={row_ok}")
        trans += 1

    # Hand-check parity on Semantics with missing rules_version (allowed in v2 only)
    sem_opp = cand(legs=tuple(
        replace(l, outcome=o, native_role=o, semantics=asdict(Semantics("totals", 2, unit="goals", line=2.5)))
        for l, o in zip(cand().legs, ("over", "under"))
    ))
    sa.check(ev.risks(ev.build_plan(sem_opp, sem_opp.legs, (100, 100), pilot_v2=True)) == (),
             suite, "semantics_valid", "totals 2.5 valid")
    sa.record_suite(suite, seqs, trans, sa.assertions - a0, d0)


# ---------------------------------------------------------------------------
# Suite V2-2: Deadlines, 5s Storno Reserve, No 15s Age Cap & Fresh Recheck
# ---------------------------------------------------------------------------

def _suite_v2_2_deadlines(sa: _StatsAdapter) -> None:
    from surebet.execution import pilot_settlement as ev
    from surebet.execution.adapters.provider_receipts import ProviderReceipt, provider_proof
    from surebet.execution.adapters.submit_trace import PressDeadline, storno_reserve
    from surebet.execution.journal import ExecutionJournal, ExecutionState
    from surebet.execution.policy import ExecutionPolicy, LegQuote
    from surebet.execution.state_machine import ExecutionStateMachine
    from surebet.execution.storno import PILOT_V2_STORNO_RESERVE_S as PY_RESERVE
    from surebet.execution.tests_pilot_engine import T0, _make_opp
    from surebet.settlement import publication_risks

    suite = "v2_deadlines_5s_reserve_reread_no_15s"
    a0, d0 = sa.assertions, sa.div_count()
    seqs = 0
    trans = 0

    # 1. Exact 5s reserve constant; legacy storno_reserve() remains unset/blocked
    sa.check(PY_RESERVE == PILOT_V2_STORNO_RESERVE_S == 5, suite, "reserve_const", f"got {PY_RESERVE}")
    sa.check(storno_reserve(pilot_v2=True) == 5, suite, "storno_reserve_v2", "expected 5")
    legacy_raised = False
    try:
        storno_reserve()
    except ValueError:
        legacy_raised = True
    sa.check(legacy_raised, suite, "storno_reserve_legacy_blocked", "legacy APPROVED_STORNO_RESERVE_S must stay None")

    # 2. PressDeadline.first/second parity with Lean model (optional external limits, no 15s cap)
    bounds = dict(
        plan_at=300.0, preparation_at=290.0, start1_at=280.0, start2_at=275.0,
        publication_at=None, price_at=None, identity_at=None, journal_max_at=100.0,
    )
    legacy_first_failed = False
    try:
        PressDeadline.first(**bounds)
    except ValueError:
        legacy_first_failed = True
    sa.check(legacy_first_failed, suite, "legacy_first_requires_external", "legacy first must still reject None")
    d1_py = PressDeadline.first(**bounds, pilot_v2=True).press_deadline_at
    d1_lean = lean_v2_first_press_end(
        plan_at=300.0, prep_at=290.0, start1_at=280.0, start2_at=275.0, grant_expiry=999.0, reserve_s=5.0,
    )
    sa.check(d1_py == d1_lean == 275.0, suite, "first_deadline_parity", f"py={d1_py} lean={d1_lean}")

    sec_kwargs = dict(
        **bounds, ticket_storno_deadline_at=260.0, accepted_at=100.0, window_s=600.0,
        storno_activated=True, reserve_s=5.0, confirmed2_at=105.0, prior_storno_at=(250.0,),
    )
    d2_obj = PressDeadline.second(**sec_kwargs, pilot_v2=True)
    d2_lean = lean_v2_second_press_end(
        plan_at=300.0, prep_at=290.0, prior_storno_at=250.0, ticket_until=260.0,
        accepted_at=100.0, window_s=600.0, start1_at=280.0, start2_at=275.0,
        grant_expiry=999.0, reserve_s=5.0, confirmed2_at=105.0,
    )
    sa.check((d2_obj.d1_at, d2_obj.d2_at) == (250.0, d2_lean) and d2_obj.d2_at == 245.0,
             suite, "second_no_15s_cap", f"got={(d2_obj.d1_at, d2_obj.d2_at)} lean={d2_lean}")
    # Reserve < 5s rejected on second press
    for bad_res in (0, 4, 4.999):
        raised = False
        try:
            PressDeadline.second(**{**sec_kwargs, "reserve_s": bad_res}, pilot_v2=True)
        except ValueError:
            raised = True
        sa.check(raised, suite, f"second_reserve_lt5:{bad_res}", "reserve < 5 must fail")
    seqs += 1

    # 3. Real ExecutionStateMachine v2 lifecycle: 5s reserve, price lock, >15s re-read, DRY veto
    def make_sm(*, dry: bool = False, receipts: bool = True):
        opp = _make_opp(
            identity_verified=False, identity_status="provisional", extra={"identity_score": 60},
            price1="2.10", settlement="unverified", settlement_completed="unverified",
            settlement_status="unknown", leg1_confirmed_at=T0 - 90, leg2_confirmed_at=T0 - 90,
        )
        tiers = {"completed": "unverified", "postponement": "different"}
        opp = replace(
            opp, legs=tuple(replace(l, rules_version=None) for l in opp.legs),
            settlement_tiers=tiers, settlement_proof=None,
            settlement_risk_codes=publication_risks("unverified", tiers, ["retirement"]),
        )
        plan = ev.build_plan(opp, opp.legs, (100, 100), pilot_v2=True)
        event = {"pilot_plan": plan, "sport": opp.sport}
        if receipts:
            event["receipt_schema"] = "provider_receipt/v1"
        quotes = tuple(LegQuote(**{k: getattr(l, k) for k in LegQuote.__dataclass_fields__}) for l in opp.legs)
        pol = ExecutionPolicy(active_hours_start=None, active_hours_end=None,
                              require_verified_postponement_settlement=True)
        journal = ExecutionJournal(":memory:")
        sm = ExecutionStateMachine.plan(
            journal, "plan", "pair", legs=quotes, event=event, policy=pol, now_ts=T0,
            pilot_stakes_cents=(100, 100), pilot_min_roi_bp=None if dry else 100,
            settlement_completed="unverified", settlement_status="unknown", identity_verified=False,
        )
        return sm, journal

    # DRY / missing receipt schema / <=5s prepared reserve cannot open Leg 1 exposure
    for label, dry, rcpts, secs in (
        ("dry_sizing", True, True, 60),
        ("no_receipt_schema", False, False, 60),
        ("reserve_eq_5", False, True, 5),
        ("reserve_4", False, True, 4),
    ):
        sm, j = make_sm(dry=dry, receipts=rcpts)
        try:
            out = sm.begin_leg1_submit("begin", T0, prepared_deadline_at=T0 + secs)
            sa.check(not out.external_submit_allowed and not j.list_intents("pair"),
                     suite, f"leg1_veto:{label}", f"allowed={out.external_submit_allowed}")
            trans += 1
        finally:
            j.close()

    def filled_sm(price: str = "2.1"):
        sm, j = make_sm()
        out = sm.begin_leg1_submit("begin", T0, prepared_deadline_at=T0 + 60)
        assert out.external_submit_allowed
        rcpt = ProviderReceipt(
            bookmaker="FortunaSK", leg=1, fixture="fx-f-101", market_id="mkt-f-1",
            selection_id="sel-f-1", outcome="over", intent_id="pair:LEG1",
            status="accepted", proof_ref="test-ref", provider_at=T0 + 1, observed_at=T0 + 1,
            ticket_id="t1", accepted_cents=100, accepted_odds=price, accepted_at=T0 + 1,
            storno_activated=True, ticket_storno_deadline_at=T0 + 65,
        )
        sm.confirm_leg1(
            "fill", T0 + 1, ticket_id="t1", accepted_cents=100, accepted_odds=price, accepted_at=T0 + 1,
            storno_activated=True, provider_proof=provider_proof(rcpt), pressed_at=T0 + 0.5,
            press_deadline=PressDeadline(1, None, None, T0 + 55, T0), ticket_storno_deadline_at=T0 + 65,
        )
        return sm, j

    # Leg 2 matrix vs Lean `lean_v2_hedge_allowed`: >15s allowed, pre-fill rejected, reserve 5s boundary, price change
    for label, conf_off, now_off, l2_price in (
        ("age_25s_allowed", 2, 27, "2.10"),
        ("age_52s_allowed", 2, 54, "2.10"),   # 54 + 5 = 59 < 60 -> allowed
        ("reserve_exact_5s_veto", 2, 55, "2.10"),  # 55 + 5 == 60 -> vetoed, storno still possible
        ("prefill_rejected", 0, 3, "2.10"),
        ("future_confirmed_rejected", 4, 3, "2.10"),
        ("price_changed_rejected", 2, 5, "2.09"),
    ):
        sm, j = filled_sm()
        try:
            q = replace(sm.leg2, confirmed_at=T0 + conf_off)
            sm.enter_leg2_recalc("calc", T0 + 2, leg2_quote=q)
            out = sm.evaluate_and_begin_leg2_submit(
                "hedge", T0 + now_off, leg2_quote=replace(q, price=l2_price), storno_safety_margin_sec=0
            )
            exp = lean_v2_hedge_allowed(
                same_selection=True, price_unchanged=(l2_price == "2.10"), storno_activated=True,
                other_checks=True, recorded_at=T0 + 2, accepted_at=T0 + 1,
                confirmed2_at=T0 + conf_off, now=T0 + now_off,
                start1_at=sm.leg1.event_start_at, start2_at=sm.leg2.event_start_at,
                d1=T0 + 60, margin_s=0.0,
            )
            sa.check(out.external_submit_allowed == exp, suite, f"leg2:{label}",
                     f"py={out.external_submit_allowed} lean={exp} details={out.details}")
            if not exp:
                sa.check(sm.state == ExecutionState.LEG2_REJECTED_STORNO_NEEDED,
                         suite, f"leg2:{label}:storno_state", f"state={sm.state}")
                sa.check(sm.begin_storno("cancel", T0 + now_off + 1).external_submit_allowed,
                         suite, f"leg2:{label}:storno_open", "cancellation must stay open after veto")
            trans += 1
        finally:
            j.close()
    seqs += 1
    sa.record_suite(suite, seqs, trans, sa.assertions - a0, d0)


# ---------------------------------------------------------------------------
# Suite V2-3: 25/24 Caps, Policy Narrowing, Exact 1% Net ROI & PilotTariff
# ---------------------------------------------------------------------------

def _suite_v2_3_caps_roi(sa: _StatsAdapter) -> None:
    from surebet.execution import live_policy as live
    from surebet.execution.calculator import NetVeto
    from surebet.execution.pilot_contracts import PILOT_V2_LIMITS, PilotConflictError
    from surebet.execution.pilot_micro import PilotTariff

    suite = "v2_caps_25_24_1pct_net_roi_and_tariff"
    a0, d0 = sa.assertions, sa.div_count()
    seqs = 0
    trans = 0

    sa.check(
        (PILOT_V2_LIMITS.total_cents, PILOT_V2_LIMITS.leg_cents, PILOT_V2_LIMITS.daily_tickets,
         PILOT_V2_LIMITS.attempt_loss_cents, PILOT_V2_LIMITS.daily_loss_cents, PILOT_V2_LIMITS.min_roi_bp)
        == (2500, 2400, 3, 2500, 100_000, 100),
        suite, "hard_limits_exact", f"got={PILOT_V2_LIMITS}",
    )

    # Policy narrowing parity across exhaustive grid
    for max_eur, daily, roi_bp, book_on in itertools.product((2, 10, 25, 45), (1, 3, 5, 20), (100, 250), (True, False)):
        seqs += 1
        pol = live.default_policy()
        pol["min_roi_bp"] = roi_bp
        pol["books"]["FortunaSK"]["enabled"] = book_on
        pol["books"]["FortunaSK"]["max_eur"] = max_eur
        pol["books"]["FortunaSK"]["daily"] = daily
        got = live.pilot_limits(pol, ("FortunaSK", "NikeSK"))
        exp = lean_v2_limits_narrow(
            policy_max_eur=max_eur if book_on else 0, policy_daily=daily, policy_min_roi_bp=roi_bp,
        )
        sa.check(asdict(got) == exp, suite, f"narrow:{max_eur}:{daily}:{roi_bp}:{book_on}", f"py={got} lean={exp}")

    # Stake & cost grid vs Lean model
    lim_py = PILOT_V2_LIMITS
    lim_lean = lean_v2_limits_narrow(policy_max_eur=25, policy_daily=3, policy_min_roi_bp=100)
    for s1, s2, costs in (
        (100, 100, (0, 0)), (2400, 100, (0, 0)), (100, 2400, (0, 0)),
        (2500, 100, (0, 0)), (100, 2500, (0, 0)), (1300, 1300, (0, 0)),
        (1200, 1300, (1, 0)), (1200, 1200, (60, 40)), (150, 100, (0, 0)),
        (1200, 1200, (-1, 0)), (1200, 1200, (None, 0)),
    ):
        trans += 1
        py_ok = True
        try:
            live.check_pilot_stakes((s1, s2), costs, lim_py)
        except NetVeto:
            py_ok = False
        exp_ok = lean_v2_stakes_valid(
            lim_lean, s1, s2,
            costs if all(type(c) is int and c >= 0 for c in costs) else None,
        )
        sa.check(py_ok == exp_ok, suite, f"stakes:{s1}:{s2}:{costs}", f"py={py_ok} lean={exp_ok}")

    # Exact 1% net ROI cliffs & PilotTariff.allocate
    def make_tariff(cost_step: int = 0):
        return PilotTariff.from_wire(dict(
            schema="pilot_costs/v2", revision="a" * 40, pair=["FortunaSK", "NikeSK"],
            market_id="totals_2.5", outcomes=["leg1", "leg2"],
            costs=[[cost_step] * 24, [0] * 24], source="reviewed_tariff",
            observed_at=1000.0, expires_at=2000.0,
        ))

    pol = live.default_policy()
    for p1, p2, cost0, exp_ok in (
        ("2.02", "2.02", 0, True),
        ("2.02", "2.02", 1, False),
        ("2.11", "1.95", 0, True),
        ("2.10", "1.95", 0, False),
    ):
        trans += 1
        # Check exact pair via check_net when checking (1,1) / (12,13)
        s1, s2 = (100, 100) if p1 == "2.02" else (1200, 1300)
        lean_ok = lean_v2_net_admissible(lim_lean, p1, p2, s1, s2, (cost0, 0))
        py_ok = True
        try:
            live.check_net(s1, p1, s2, p2, 100, outcomes=["leg1", "leg2"], fees={"leg1": cost0, "leg2": 0})
        except NetVeto:
            py_ok = False
        sa.check(py_ok == lean_ok == exp_ok, suite, f"roi_cliff:{p1}:{p2}:{cost0}", f"py={py_ok} lean={lean_ok} exp={exp_ok}")

    # Tariff allocation rejects missing/short costs and caps total+costs <= 2500
    t_zero = make_tariff(0)
    alloc = t_zero.allocate(Fraction("2.11"), Fraction("1.95"), pol)
    sa.check(alloc[0] + alloc[1] <= 2500 and alloc[2] > 0 and alloc[3] >= Decimal("1.0000"),
             suite, "tariff_allocate_ok", f"alloc={alloc}")
    t_high = PilotTariff.from_wire(dict(
        schema="pilot_costs/v2", revision="a" * 40, pair=["FortunaSK", "NikeSK"],
        market_id="totals_2.5", outcomes=["leg1", "leg2"],
        costs=[[2400] * 24, [0] * 24], source="reviewed_tariff",
        observed_at=1000.0, expires_at=2000.0,
    ))
    no_alloc = False
    try:
        t_high.allocate(Fraction("3.0"), Fraction("3.0"), pol)
    except NetVeto:
        no_alloc = True
    sa.check(no_alloc, suite, "tariff_attempt_loss_blocks_all", "2400c fee must block any whole-euro pair")
    bad_tariff = False
    try:
        PilotTariff.from_wire(dict(
            schema="pilot_costs/v2", revision="a" * 40, pair=["FortunaSK", "NikeSK"],
            market_id="totals_2.5", outcomes=["leg1", "leg2"],
            costs=[[0] * 23, [0] * 24], source="reviewed_tariff",
            observed_at=1000.0, expires_at=2000.0,
        ))
    except PilotConflictError as exc:
        bad_tariff = exc.code == "fees_unknown"
    sa.check(bad_tariff, suite, "tariff_incomplete_rejected", "23-step cost row must raise fees_unknown")
    sa.record_suite(suite, seqs, trans, sa.assertions - a0, d0)


# ---------------------------------------------------------------------------
# Suite V2-4: One-Attempt Grant, DRY Isolation, Broker PilotPreflight & Guard
# ---------------------------------------------------------------------------

def _load_broker_modules() -> tuple[Any, Any]:
    broker_dir = REPO_ROOT / "deploy" / "phase-b" / "pilot-broker"
    fp_name = "_verify_v2_financial_preflight"
    if fp_name in sys.modules:
        fp = sys.modules[fp_name]
    else:
        spec = importlib.util.spec_from_file_location(fp_name, broker_dir / "financial_preflight.py")
        assert spec and spec.loader
        fp = importlib.util.module_from_spec(spec)
        sys.modules[fp_name] = fp
        spec.loader.exec_module(fp)
    br_name = "_verify_v2_phaseb_exec_broker"
    if br_name in sys.modules:
        br = sys.modules[br_name]
    else:
        loader = importlib.machinery.SourceFileLoader(br_name, str(broker_dir / "phaseb-exec-broker"))
        spec2 = importlib.util.spec_from_loader(br_name, loader)
        assert spec2 and spec2.loader
        br = importlib.util.module_from_spec(spec2)
        sys.modules[br_name] = br
        loader.exec_module(br)
    return fp, br


def _suite_v2_4_grant_broker(sa: _StatsAdapter) -> None:
    from surebet.execution import live_policy as live, pilot_settlement
    from surebet.execution.pilot_contracts import PILOT_POLICY_V2, PilotConflictError, PilotPageBalance
    from surebet.execution.pilot_micro import MicroGrant, PilotGrant, PilotTariff
    from surebet.execution.pilot_store import PilotStore
    from surebet.execution.tests_live_settlement import lab_plan, lab_semantics
    from surebet.execution.tests_pilot_engine import _make_opp
    from surebet.execution.tests_pilot_warm_parallel import _seed_logged_in_sessions
    from surebet.inspector.redesign.bettracker_schema import migrate
    from surebet.inspector.redesign.bettracker_store import Ledger
    from surebet.inspector.tests_bettracker_v2 import configure
    from surebet.execution.pilot_ledger import PilotLedgerBridge
    from surebet.execution.journal import ExecutionJournal

    suite = "v2_one_attempt_grant_dry_isolation_and_broker_preflight"
    a0, d0 = sa.assertions, sa.div_count()
    seqs = 0
    trans = 0
    t0 = datetime(2026, 12, 16, 11, tzinfo=ZoneInfo("Europe/Bratislava")).timestamp()
    fp, br = _load_broker_modules()

    def make_plan(stakes=(1200, 1100), prices=("21/10", "23/10"), **changes):
        legacy = lab_plan(_make_opp().legs, stakes)
        legs = [
            {**{k: v for k, v in leg.items() if k not in ("period", "unit", "line")},
             "native_role": leg["outcome"], "native_orientation": "same", "semantics": dict(lab_semantics(), parts=[]),
             "event_start_at": t0 + 2 * 86400, "price": price}
            for leg, price in zip(legacy["legs"], prices)
        ]
        return {
            **legacy,
            **dict(schema="pilot_plan/v2", identity_score=60, identity_verified=True,
                   identity_status="verified", identity_valid_until=None, settlement="verified",
                   settlement_completed="verified", settlement_status="compatible", legs=legs),
            **changes,
        }

    def make_tariff(cost0=0, exp=t0 + 180):
        return PilotTariff.from_wire(dict(
            schema="pilot_costs/v2", revision="1" * 40, pair=["FortunaSK", "NikeSK"],
            market_id="totals_2.5", outcomes=["leg1", "leg2"],
            costs=[[cost0] * 24, [0] * 24], source="reviewed_tariff",
            observed_at=t0 - 10, expires_at=exp,
        ))

    def judged(plan, **kwargs):
        if "schema" in plan:
            return () if plan.get("identity_score", 0) >= 60 and not plan.get("identity_conflict") else ("identity_score_invalid",)
        return pilot_settlement.risks(plan, **kwargs)

    # 1. PilotGrant.authorize rejects DRY_RUN / OFF / HALTED; MicroGrant rejects versioned plans
    pol = live.default_policy()
    plan = make_plan()
    tariff = make_tariff()
    with patch.object(pilot_settlement, "risks", side_effect=judged):
        for mode in ("DRY_RUN", "OFF", "HALTED"):
            rejected = False
            try:
                PilotGrant.authorize(mode=mode, attempt_id="att-dry-1", opportunity_id="opp-1",
                                     plan=plan, tariff=tariff, policy=pol, now=t0)
            except PilotConflictError as exc:
                rejected = exc.code == "rehearsal_not_authorized"
            sa.check(rejected, suite, f"grant_rejects:{mode}", f"{mode} must never receive a grant")
            trans += 1
        grant = PilotGrant.authorize(mode="LIVE", attempt_id="att-live-1", opportunity_id="opp-1",
                                     plan=plan, tariff=tariff, policy=pol, now=t0)
        sa.check(grant.binding and grant.expires_at == t0 + 120, suite, "grant_ttl_120", f"exp={grant.expires_at - t0}")
        micro_rejected = False
        try:
            fake_client = Mock()
            fake_client.call.return_value = dict(
                ok=True, attempt_id="m1", approval={}, plan=plan, costs=(0, 0), outcomes=["leg1", "leg2"]
            )
            MicroGrant.read(fake_client)
        except PilotConflictError:
            micro_rejected = True
        sa.check(micro_rejected, suite, "micro_rejects_v2_plan", "v1 MicroGrant must reject pilot_plan/v2")
    seqs += 1

    # 2. SQLite immutability & LIVE-only trigger + Broker PilotPreflight permanent close + claim_current
    with _real_tmpdir("v2_4_broker_") as td:
        tmp = Path(os.path.realpath(td))
        os.chmod(tmp, 0o700)
        clock = [t0]
        now_fn = lambda: clock[0]
        now_us = lambda: int(clock[0] * 1_000_000)
        pilot_path = tmp / "pilot.sqlite3"
        bt_path = tmp / "bettracker.sqlite3"
        journal_path = tmp / "journal.sqlite3"
        env = {"PHASE_B_LIVE_EXECUTION": "1"}
        store = PilotStore(pilot_path, clock=now_fn, env=env)
        _seed_logged_in_sessions(store, t0)
        store.update_config({"pilot_policy": PILOT_POLICY_V2}, now_ts=t0)
        migrate(None, bt_path, now=now_us())
        ledger = Ledger(bt_path, now=now_us)
        ids = {c: configure(ledger, k, now_us()) for c, k in (("FortunaSK", "fortuna"), ("NikeSK", "nike"))}
        bridge = PilotLedgerBridge(ledger, account_ids=ids, now_us=now_us)
        journal = ExecutionJournal(journal_path)
        try:
            with patch.object(pilot_settlement, "risks", side_effect=judged):
                with bridge.submission_snapshot() as db:
                    store.update_config(
                        {"live_enabled": True}, now_ts=t0, expected_pilot_policy=PILOT_POLICY_V2,
                        check_finance=lambda: bridge.check_pilot_enable_tx(db, store),
                    )
                aid = grant.attempt_id
                eid = "pilot-" + aid
                decision = (
                    "opp-1", 200,
                    [{"bookmaker": l["bookmaker"], "planned_cents": l["stake_cents"]} for l in plan["legs"]],
                )
                from surebet.execution.tests_live_settlement import lab_semantics
                position_ev = dict(
                    canonical_id=aid, sport="soccer", home="Home " + aid, away="Away", start=t0 + 2 * 86400,
                    legs=[
                        dict(bookmaker=b, fixture=aid, outcome=o,
                             semantics=dict(lab_semantics(), live_axis="score:total"))
                        for b, o in zip(("FortunaSK", "NikeSK"), ("over", "under"))
                    ],
                )
                admission = dict(
                    attempt_id=aid, execution_id=eid, mode="LIVE", pair=("FortunaSK", "NikeSK"),
                    match_name="A vs B", sport="soccer", market="totals_2.5",
                    unverified_pilot_override=False, require_mode_armed=True,
                    position=position_ev, expected_policy=pol, decision=decision,
                )
                balances = (
                    PilotPageBalance("FortunaSK", 50_000, t0),
                    PilotPageBalance("NikeSK", 50_000, t0),
                )
                bridge.reserve_pilot(store, grant, balances, admission, journal)

                # SQLite immutability trigger rejects UPDATE/DELETE on pilot_finance_v2_reservations
                trig_ok = False
                live_only_ok = False
                with closing(sqlite3.connect(pilot_path)) as db:
                    try:
                        db.execute("UPDATE pilot_finance_v2_reservations SET leg1_cents=200")
                    except sqlite3.IntegrityError:
                        trig_ok = True
                    # LIVE-only trigger rejects inserting a v2 reservation for a DRY_RUN attempt
                    arow = db.execute("SELECT * FROM pilot_attempts WHERE attempt_id=?", (aid,)).fetchone()
                    acols = [d[0] for d in db.execute("SELECT * FROM pilot_attempts LIMIT 0").description]
                    adict = dict(zip(acols, arow))
                    adict["attempt_id"] = "dry-trig-1"
                    adict["execution_id"] = "exec-dry-trig-1"
                    adict["mode"] = "DRY_RUN"
                    adict["status"] = "IN_PROGRESS"
                    db.execute(
                        f"INSERT INTO pilot_attempts({','.join(acols)}) VALUES ({','.join('?' for _ in acols)})",
                        [adict[c] for c in acols],
                    )
                    rrow = db.execute("SELECT * FROM pilot_finance_v2_reservations WHERE reservation_id=?", (aid,)).fetchone()
                    rcols = [d[0] for d in db.execute("SELECT * FROM pilot_finance_v2_reservations LIMIT 0").description]
                    rdict = dict(zip(rcols, rrow))
                    rdict["reservation_id"] = "dry-trig-1"
                    rdict["binding"] = "f" * 64
                    try:
                        db.execute(
                            f"INSERT INTO pilot_finance_v2_reservations({','.join(rcols)}) VALUES ({','.join('?' for _ in rcols)})",
                            [rdict[c] for c in rcols],
                        )
                    except sqlite3.IntegrityError as exc:
                        live_only_ok = "rehearsal cannot be authorized" in str(exc)
                sa.check(trig_ok, suite, "sqlite_reservation_immutable", "UPDATE must abort")
                sa.check(live_only_ok, suite, "sqlite_reservation_live_only", "DRY_RUN reservation insert must abort")

                # Legacy BrokerPreflight rejects versioned pilot_plan/v2 plans ("schema" in plan)
                from types import SimpleNamespace
                mandate = fp.LocalMandate(
                    aid, "a" * 40,
                    fp.FinancialApproval(
                        "lab", "a" * 40, ("fortuna", "nike"), "soccer:ft:goals:totals_2.5",
                        ("sel-1", "sel-2"), (1200, 1100), 2300, 2300, t0, t0 + 120, False, "0" * 64,
                    ),
                    plan, 2300, b"x",
                )
                legacy_rejected_v2 = False
                try:
                    fp.BrokerPreflight(
                        SimpleNamespace(read=lambda: mandate, verified_route=None),
                        lambda: True,
                    ).check()
                except fp.PreflightDenied as exc:
                    legacy_rejected_v2 = exc.reason_code == "approval_mismatch"
                sa.check(legacy_rejected_v2, suite, "legacy_broker_rejects_v2_plan",
                         "legacy BrokerPreflight must reject versioned pilot_plan/v2")

                # Broker PilotPreflight: valid start, mismatch closes permanently, HALT blocks, submit checks
                costs_json = json.dumps({"schema": "pilot_cost_table/v2", "entries": [tariff.wire]}).encode()
                safety = [True]
                draining = [False]
                def fresh_gate():
                    return fp.PilotPreflight(aid, str(pilot_path), safety_clear=lambda: safety[0],
                                             route_clear=lambda *_: True, env={"PHASE_B_LIVE_EXECUTION": "1"},
                                             draining=lambda: draining[0])

                with (
                    patch.object(fp, "_read_root", return_value=costs_json),
                    patch.object(fp, "_guard_clear", return_value=True) as guard,
                    patch.object(fp, "_metrics", return_value=(16 * 1024**2, Decimal("5"))),
                    patch.object(fp, "_master_clear", return_value=False),
                    patch.object(fp.time, "time", side_effect=lambda: clock[0]),
                ):
                    gate = fresh_gate()
                    req = dict(attempt_id=aid, pair=["FortunaSK", "NikeSK"], pilot_plan=plan)
                    gate.check(req)
                    sa.check(not gate.expired(), suite, "preflight_start_ok", "valid reservation accepted")

                    # Mutated RPC plan MUST deny and permanently close gate
                    bad_req = {**req, "pilot_plan": {**plan, "identity_score": 99}}
                    refused = False
                    try:
                        gate.check(bad_req)
                    except fp.PreflightDenied:
                        refused = True
                    sa.check(refused and gate.expired(), suite, "preflight_refusal_closes_permanently", "gate must close on refusal")
                    still_closed = False
                    try:
                        gate.check(req)
                    except fp.PreflightDenied:
                        still_closed = True
                    sa.check(still_closed, suite, "preflight_stays_closed", "closed gate must refuse replay")

                    # Fresh gate: HALT closes the running attempt
                    gate2 = fresh_gate()
                    gate2.check(req)
                    guard.return_value = False
                    new_gate = fresh_gate()
                    try:
                        new_gate.check(req)
                    except fp.PreflightDenied:
                        pass
                    sa.check(new_gate.expired(), suite, "guard_admission", "lost guard must stop new admission")
                    draining[0] = True
                    gate2.check(req)
                    sa.check(not gate2.expired(), suite, "guard_finish", "the committed attempt may continue")
                    safety[0] = False
                    halt_denied = False
                    try:
                        gate2.check(req)
                    except fp.PreflightDenied:
                        halt_denied = True
                    sa.check(halt_denied and gate2.expired(), suite, "preflight_halt_closes", "HALT must close gate")

                    # Fresh gates: submit requires first_filled before Leg 2 and claim_current
                    safety[0] = True
                    guard.return_value = True
                    draining[0] = False
                    preps = {
                        leg["bookmaker"]: SimpleNamespace(
                            ready=True, status="READY", bookmaker=leg["bookmaker"],
                            market_id=leg["market_id"], selection_id=leg["selection_id"],
                            stake_eur=leg["stake_cents"] // 100, selection_open=True,
                            observed_odds=Decimal(("2.10", "2.30")[i]), observed_at=clock[0],
                            storno_deadline_at=clock[0] + 150.0, session_health=None, match_url="",
                            _leg_identity=SimpleNamespace(event_id=leg["fixture"]),
                        )
                        for i, leg in enumerate(plan["legs"])
                    }
                    submit_l2 = dict(
                        intent_id=f"pilot-{aid}:LEG2", command_id="cmd-l2", leg="LEG2",
                        stake_eur=plan["legs"][1]["stake_cents"] // 100, expected_odds=Decimal("2.30"),
                        press_deadline=clock[0] + 100.0, fixture=plan["legs"][1]["fixture"],
                        market_id=plan["legs"][1]["market_id"], selection_id=plan["legs"][1]["selection_id"],
                        outcome=plan["legs"][1]["outcome"],
                    )
                    submit_l1 = dict(
                        intent_id=f"pilot-{aid}:LEG1", command_id="cmd-l1", leg="LEG1",
                        stake_eur=plan["legs"][0]["stake_cents"] // 100, expected_odds=Decimal("2.10"),
                        press_deadline=clock[0] + 100.0, fixture=plan["legs"][0]["fixture"],
                        market_id=plan["legs"][0]["market_id"], selection_id=plan["legs"][0]["selection_id"],
                        outcome=plan["legs"][0]["outcome"],
                    )
                    gate_l2 = fresh_gate()
                    l2_before_fill_denied = False
                    try:
                        gate_l2.check(req, book="NikeSK", prepared=preps["NikeSK"], submit=submit_l2, cached=preps)
                    except fp.PreflightDenied as exc:
                        l2_before_fill_denied = exc.reason_code == "approval_mismatch"
                    sa.check(l2_before_fill_denied and gate_l2.expired(), suite,
                             "preflight_leg2_requires_first_filled", "LEG2 submit before first_filled must deny")

                    gate_noclaim = fresh_gate()
                    noclaim_denied = False
                    try:
                        gate_noclaim.check(req, book="FortunaSK", prepared=preps["FortunaSK"], submit=submit_l1, cached=preps)
                    except fp.PreflightDenied as exc:
                        noclaim_denied = exc.reason_code == "claim_invalid"
                    sa.check(noclaim_denied and gate_noclaim.expired(), suite,
                             "preflight_submit_requires_claim_current", "submit without claim row must deny claim_invalid")

                    with bridge.submission_snapshot() as db:
                        store.claim_submit(
                            attempt_id=aid, phase="LEG1", intent_id=f"pilot-{aid}:LEG1",
                            cents=plan["legs"][0]["stake_cents"], opportunity_id="opp-1",
                            submitted_at=clock[0], grant=grant,
                            check_finance=lambda: grant.check_tx(bridge, db, store, balances, pol, "LEG1"),
                        )
                    gate_claimed = fresh_gate()
                    gate_claimed.check(req, book="FortunaSK", prepared=preps["FortunaSK"], submit=submit_l1, cached=preps)
                    sa.check(not gate_claimed.expired(), suite,
                             "preflight_submit_accepts_current_claim", "submit with valid LEG1 claim accepted")

                # Without a committed plan even a matching attempt ID cannot buy a drain.
                h = br.ExecBrokerHandler(
                    audit_dir=tmp / "audit", profiles_dir=tmp / "profiles",
                    browser_manager=Mock(),
                    env={"PHASE_B_LIVE_EXECUTION": "1", "PHASE_B_PILOT_DB": str(pilot_path)},
                )
                with h._state_lock:
                    h._active_attempt_id = aid
                    h._active_audit_session = Mock()
                sa.check(h.drain_active() is True and h._halted is True,
                         suite, "broker_drain_latches_halt", "drain_active must latch HALT")
                sa.check(h._drain_allows("start_attempt", {"attempt_id": "att-new"}) is False,
                         suite, "broker_drain_blocks_new_start", "drain must block new attempts")
                for emergency in (False, True):
                    for requested in (aid, "att-new"):
                        for start in (False, True):
                            with h._state_lock:
                                h._halted = h._active_dry_run = False
                                h._live_plan = req
                                h._first_accepted = False
                                h._stopping = lambda: True
                                h._emergency = lambda: emergency
                            allowed = h._drain_allows("start_attempt" if start else "submit_leg",
                                                     {"attempt_id": requested, "bookmaker": "FortunaSK"})
                            expected = lean_v2_guard_allows(False, emergency, start, aid, requested)
                            sa.check(allowed == expected, suite, f"broker_drain:{emergency}:{requested}:{start}",
                                     "guard permission must match the committed owner")
                            trans += 1
        finally:
            journal.close()
            store.close()
    seqs += 1
    sa.record_suite(suite, seqs, trans, sa.assertions - a0, d0)


# ---------------------------------------------------------------------------
# Suite V2-5: Repeatable Reservations, Proven Ends, 3 Tickets/Book & HALT
# ---------------------------------------------------------------------------

def _suite_v2_5_repeatable_ledger(sa: _StatsAdapter) -> None:
    from surebet.execution import live_policy as live, pilot_settlement
    from surebet.execution.journal import ExecutionJournal
    from surebet.execution.pilot_contracts import (
        PILOT_POLICY_V2, PilotAttemptStatus, PilotConflictError, PilotPageBalance, PilotPreconditionError,
    )
    from surebet.execution.pilot_ledger import (
        PilotArbComplete, PilotLedgerBridge, PilotLedgerError, PilotLegFill, PilotStornoConfirmed, PilotUncertainRecord,
    )
    from surebet.execution.pilot_micro import PilotGrant, PilotTariff
    from surebet.execution.pilot_store import PilotStore
    from surebet.execution.tests_live_settlement import lab_plan, lab_semantics
    from surebet.execution.tests_pilot_engine import _make_opp
    from surebet.execution.tests_pilot_warm_parallel import _seed_logged_in_sessions
    from surebet.inspector.redesign.bettracker_schema import migrate
    from surebet.inspector.redesign.bettracker_store import Ledger
    from surebet.inspector.tests_bettracker_v2 import configure

    suite = "v2_repeatable_proven_end_3_tickets_and_halt"
    a0, d0 = sa.assertions, sa.div_count()
    seqs = 0
    trans = 0
    t0 = datetime(2026, 12, 16, 11, tzinfo=ZoneInfo("Europe/Bratislava")).timestamp()

    def make_plan(stakes=(100, 100), prices=("21/10", "23/10")):
        legacy = lab_plan(_make_opp().legs, stakes)
        legs = [
            {**{k: v for k, v in leg.items() if k not in ("period", "unit", "line")},
             "native_role": leg["outcome"], "native_orientation": "same", "semantics": dict(lab_semantics(), parts=[]),
             "event_start_at": t0 + 2 * 86400, "price": price}
            for leg, price in zip(legacy["legs"], prices)
        ]
        return {
            **legacy,
            **dict(schema="pilot_plan/v2", identity_score=75, identity_verified=True,
                   identity_status="verified", identity_valid_until=None, settlement="verified",
                   settlement_completed="verified", settlement_status="compatible", legs=legs),
        }

    def judged(plan, **kwargs):
        return () if "schema" in plan else pilot_settlement.risks(plan, **kwargs)

    with _real_tmpdir("v2_5_led_") as td:
        tmp = Path(os.path.realpath(td))
        os.chmod(tmp, 0o700)
        clock = [t0]
        now_fn = lambda: clock[0]
        now_us = lambda: int(clock[0] * 1_000_000)
        store = PilotStore(tmp / "pilot.sqlite3", clock=now_fn, env={"PHASE_B_LIVE_EXECUTION": "1"})
        _seed_logged_in_sessions(store, t0)
        store.update_config({"pilot_policy": PILOT_POLICY_V2}, now_ts=t0)
        bt_path = tmp / "bettracker.sqlite3"
        migrate(None, bt_path, now=now_us())
        ledger = Ledger(bt_path, now=now_us)
        ids = {c: configure(ledger, k, now_us()) for c, k in (("FortunaSK", "fortuna"), ("NikeSK", "nike"))}
        bridge = PilotLedgerBridge(ledger, account_ids=ids, now_us=now_us)
        journal = ExecutionJournal(tmp / "journal.sqlite3")
        pol = live.default_policy()
        try:
            with patch.object(pilot_settlement, "risks", side_effect=judged):
                with bridge.submission_snapshot() as db:
                    store.update_config(
                        {"live_enabled": True}, now_ts=t0, expected_pilot_policy=PILOT_POLICY_V2,
                        check_finance=lambda: bridge.check_pilot_enable_tx(db, store),
                    )
                tariff = PilotTariff.from_wire(dict(
                    schema="pilot_costs/v2", revision="2" * 40, pair=["FortunaSK", "NikeSK"],
                    market_id="totals_2.5", outcomes=["leg1", "leg2"],
                    costs=[[1] * 24, [2] * 24], source="reviewed_tariff",
                    observed_at=t0 - 10, expires_at=t0 + 600,
                ))

                def admit(aid, opp_id, stakes=(100, 100)):
                    p = make_plan(stakes=stakes)
                    g = PilotGrant.authorize(mode="LIVE", attempt_id=aid, opportunity_id=opp_id,
                                             plan=p, tariff=tariff, policy=pol, now=clock[0])
                    dec = (opp_id, 200, [{"bookmaker": l["bookmaker"], "planned_cents": l["stake_cents"]} for l in p["legs"]])
                    pos_ev = dict(
                        canonical_id=aid, sport="soccer", home="Home " + aid, away="Away", start=clock[0] + 2 * 86400,
                        legs=[
                            dict(bookmaker=b, fixture=aid, outcome=o,
                                 semantics=dict(lab_semantics(), live_axis="score:total"))
                            for b, o in zip(("FortunaSK", "NikeSK"), ("over", "under"))
                        ],
                    )
                    adm = dict(
                        attempt_id=aid, execution_id="pilot-" + aid, mode="LIVE", pair=("FortunaSK", "NikeSK"),
                        match_name="A vs B", sport="soccer", market="totals_2.5",
                        unverified_pilot_override=False, require_mode_armed=True,
                        position=pos_ev, expected_policy=pol, decision=dec,
                    )
                    bals = (PilotPageBalance("FortunaSK", 50_000, clock[0]), PilotPageBalance("NikeSK", 50_000, clock[0]))
                    bridge.reserve_pilot(store, g, bals, adm, journal)
                    return g, bals

                def claim_and_fill(g, bals, phase, outcome, obs_cents, ticket_id, opp_id, first=None):
                    idx = 0 if phase == "LEG1" else 1
                    book = g.pair[idx]
                    cents = g.stakes_cents[idx]
                    intent_id = f"pilot-{g.attempt_id}:{phase}"
                    with bridge.submission_snapshot() as db:
                        store.claim_submit(
                            attempt_id=g.attempt_id, phase=phase, intent_id=intent_id,
                            cents=cents, opportunity_id=opp_id,
                            submitted_at=clock[0],
                            grant=g,
                            check_finance=lambda: g.check_tx(bridge, db, store, bals, pol, phase),
                        )
                    res = None
                    if outcome == "ACCEPTED":
                        clock[0] += 1
                        fill = PilotLegFill(
                            audit_attempt_id=g.attempt_id, bookmaker=book, ticket_id=ticket_id,
                            stake_cents=cents, odds=("2.1" if idx == 0 else "2.3"),
                            accepted_us=now_us(), home="A", away="B",
                            outcome=("over" if idx == 0 else "under"),
                        )
                        if phase == "LEG1":
                            res = bridge.record_leg1_placed(fill)
                        else:
                            assert first is not None
                            bridge.record_arb_complete(PilotArbComplete(
                                g.attempt_id, first.op_id, first.ticket_id,
                                f"L1-{g.attempt_id}", g.stakes_cents[0], "2.1", fill, 1,
                            ))
                        store.observe_submit(g.attempt_id, phase, obs_cents)
                        store.resolve_submit(g.attempt_id, phase, outcome)
                    else:
                        store.resolve_submit(g.attempt_id, phase, outcome)
                    return res

                def finish(aid, status):
                    store.finalize_attempt(
                        aid, status=status, execution_state=status.value,
                        finished_at=clock[0], counts_toward_daily_cap=False,
                    )

                # 1. Three hedged attempts succeed without re-arming; duplicate opp_id and 4th attempt rejected
                for i in range(1, 4):
                    aid = f"rep-{i}"
                    opp_id = f"opp-{i}"
                    g, bals = admit(aid, opp_id)
                    first = claim_and_fill(g, bals, "LEG1", "ACCEPTED", 100, f"L1-{aid}", opp_id)
                    claim_and_fill(g, bals, "LEG2", "ACCEPTED", 100, f"L2-{aid}", opp_id, first=first)
                    finish(aid, PilotAttemptStatus.HEDGED)
                    exposure = lean_v2_open_cost(100, 1, 0) + lean_v2_open_cost(100, 2, 0)
                    sa.check(bridge.one_shot_risk(store) == (0, i * exposure), suite,
                             f"open_costs_after_hedge:{i}", "every open ticket retains its own fee ceiling")
                    cfg = store.get_config()
                    sa.check(cfg.live_enabled and not cfg.halted, suite, f"reopen_after_hedged:{i}", f"cfg={cfg}")
                    trans += 1

                # Duplicate opportunity_hash rejected
                dup_blocked = False
                try:
                    admit("rep-dup", "opp-1")
                except PilotConflictError:
                    dup_blocked = True
                sa.check(dup_blocked, suite, "duplicate_opp_blocked", "reused opportunity must fail")

                # 4th attempt blocked by 3-ticket per-book daily limit
                daily_blocked = False
                try:
                    admit("rep-4", "opp-4")
                except PilotConflictError as exc:
                    daily_blocked = exc.code.startswith("daily_limit_reached:")
                sa.check(daily_blocked, suite, "daily_3_tickets_blocks_4th", "4th ticket must be blocked")

                # Next Bratislava day: rejected LEG1 does not consume quota; FAILED disarms LIVE
                clock[0] += 86_400
                sa.check(bridge.one_shot_risk(store) == (0, 3 * exposure), suite,
                         "open_costs_across_midnight", "open fees survive the daily ticket reset")
                _seed_logged_in_sessions(store, clock[0])
                tariff = PilotTariff.from_wire(dict(
                    schema="pilot_costs/v2", revision="2" * 40, pair=["FortunaSK", "NikeSK"],
                    market_id="totals_2.5", outcomes=["leg1", "leg2"],
                    costs=[[0] * 24, [0] * 24], source="reviewed_tariff",
                    observed_at=clock[0] - 10, expires_at=clock[0] + 600,
                ))
                g_rej, bals_rej = admit("rej-1", "opp-rej-1")
                claim_and_fill(g_rej, bals_rej, "LEG1", "REJECTED", None, "", "opp-rej-1")
                finish("rej-1", PilotAttemptStatus.FAILED)
                sa.check(not store.get_config().live_enabled and not store.get_config().halted,
                         suite, "failed_disarms_live", "FAILED must disarm LIVE without HALT")
                sa.check(store._ticket_counts(clock[0]).get("FortunaSK", 0) == 0,
                         suite, "rejected_not_counted", "REJECTED must not consume daily quota")

                # Re-arm: STORNO_CONFIRMED without refund credit blocks next (exposure_unknown);
                # with dual-proof refund credit keeps LIVE armed and allows next reservation.
                with bridge.submission_snapshot() as db:
                    store.update_config(
                        {"live_enabled": True}, now_ts=clock[0], expected_pilot_policy=PILOT_POLICY_V2,
                        check_finance=lambda: bridge.check_pilot_enable_tx(db, store),
                    )
                g_sc, bals_sc = admit("storno-1", "opp-storno-1")
                first_sc = claim_and_fill(g_sc, bals_sc, "LEG1", "ACCEPTED", 100, "L1-storno-1", "opp-storno-1")
                finish("storno-1", PilotAttemptStatus.STORNO_CONFIRMED)
                storno_nocredit_blocked = False
                try:
                    admit("after-storno-nocredit", "opp-after-storno-nocredit")
                except (PilotConflictError, PilotLedgerError) as exc:
                    storno_nocredit_blocked = exc.code == "exposure_unknown"
                sa.check(storno_nocredit_blocked, suite, "storno_without_credit_blocked",
                         "STORNO_CONFIRMED without refund credit must block next reservation")
                clock[0] += 1
                bridge.record_leg1_storno_confirmed(PilotStornoConfirmed(
                    "storno-1", first_sc.op_id, first_sc.ticket_id, "L1-storno-1",
                    "FortunaSK", 100, now_us(), now_us(), "cancel-storno-1", "credit-storno-1",
                ))
                cfg_sc = store.get_config()
                sa.check(cfg_sc.live_enabled and not cfg_sc.halted, suite,
                         "storno_with_credit_keeps_live", f"cfg={cfg_sc}")

                # Unproven ABORTED with accepted LEG1 -> MUST HALT & block next!
                g_st, bals_st = admit("unp-1", "opp-unp-1")
                claim_and_fill(g_st, bals_st, "LEG1", "ACCEPTED", 100, "L1-unp-1", "opp-unp-1")
                finish("unp-1", PilotAttemptStatus.ABORTED)
                sa.check(store.get_config().halted and not store.get_config().live_enabled,
                         suite, "unproven_end_latches_halt", "ABORTED with accepted LEG1 must HALT")
                halt_blocked = False
                try:
                    admit("after-halt", "opp-after-halt")
                except PilotConflictError as exc:
                    halt_blocked = exc.code == "pilot_halted"
                sa.check(halt_blocked, suite, "halt_blocks_next_reservation", "HALT must block next attempt")
                seqs += 1
        finally:
            journal.close()
            store.close()

    # Isolated store/ledger check: AMBIGUOUS_SUBMIT counts toward daily tickets & blocks next (exposure_unknown)
    with _real_tmpdir("v2_5_amb_") as td_amb:
        tmp_amb = Path(os.path.realpath(td_amb))
        os.chmod(tmp_amb, 0o700)
        clock_a = [t0]
        now_a = lambda: clock_a[0]
        now_a_us = lambda: int(clock_a[0] * 1_000_000)
        store_a = PilotStore(tmp_amb / "pilot.sqlite3", clock=now_a, env={"PHASE_B_LIVE_EXECUTION": "1"})
        _seed_logged_in_sessions(store_a, t0)
        store_a.update_config({"pilot_policy": PILOT_POLICY_V2}, now_ts=t0)
        bt_amb = tmp_amb / "bettracker.sqlite3"
        migrate(None, bt_amb, now=now_a_us())
        ledger_a = Ledger(bt_amb, now=now_a_us)
        ids_a = {c: configure(ledger_a, k, now_a_us()) for c, k in (("FortunaSK", "fortuna"), ("NikeSK", "nike"))}
        bridge_a = PilotLedgerBridge(ledger_a, account_ids=ids_a, now_us=now_a_us)
        journal_a = ExecutionJournal(tmp_amb / "journal.sqlite3")
        try:
            with patch.object(pilot_settlement, "risks", side_effect=judged):
                with bridge_a.submission_snapshot() as db:
                    store_a.update_config(
                        {"live_enabled": True}, now_ts=t0, expected_pilot_policy=PILOT_POLICY_V2,
                        check_finance=lambda: bridge_a.check_pilot_enable_tx(db, store_a),
                    )
                tariff_a = PilotTariff.from_wire(dict(
                    schema="pilot_costs/v2", revision="3" * 40, pair=["FortunaSK", "NikeSK"],
                    market_id="totals_2.5", outcomes=["leg1", "leg2"],
                    costs=[[0] * 24, [0] * 24], source="reviewed_tariff",
                    observed_at=t0 - 10, expires_at=t0 + 600,
                ))
                p_amb = make_plan()
                g_amb = PilotGrant.authorize(mode="LIVE", attempt_id="amb-1", opportunity_id="opp-amb-1",
                                             plan=p_amb, tariff=tariff_a, policy=pol, now=t0)
                dec_amb = ("opp-amb-1", 200, [{"bookmaker": l["bookmaker"], "planned_cents": l["stake_cents"]} for l in p_amb["legs"]])
                pos_amb = dict(
                    canonical_id="amb-1", sport="soccer", home="Home amb-1", away="Away", start=t0 + 2 * 86400,
                    legs=[
                        dict(bookmaker=b, fixture="amb-1", outcome=o,
                             semantics=dict(lab_semantics(), live_axis="score:total"))
                        for b, o in zip(("FortunaSK", "NikeSK"), ("over", "under"))
                    ],
                )
                adm_amb = dict(
                    attempt_id="amb-1", execution_id="pilot-amb-1", mode="LIVE", pair=("FortunaSK", "NikeSK"),
                    match_name="A vs B", sport="soccer", market="totals_2.5",
                    unverified_pilot_override=False, require_mode_armed=True,
                    position=pos_amb, expected_policy=pol, decision=dec_amb,
                )
                bals_amb = (PilotPageBalance("FortunaSK", 50_000, t0), PilotPageBalance("NikeSK", 50_000, t0))
                bridge_a.reserve_pilot(store_a, g_amb, bals_amb, adm_amb, journal_a)
                with bridge_a.submission_snapshot() as db:
                    store_a.claim_submit(
                        attempt_id="amb-1", phase="LEG1", intent_id="pilot-amb-1:LEG1",
                        cents=100, opportunity_id="opp-amb-1", submitted_at=t0, grant=g_amb,
                        check_finance=lambda: g_amb.check_tx(bridge_a, db, store_a, bals_amb, pol, "LEG1"),
                    )
                bridge_a.record_submit_uncertain(PilotUncertainRecord("amb-1", "FortunaSK", "LEG1", 100, now_a_us(), "timeout"))
                store_a.resolve_submit("amb-1", "LEG1", "AMBIGUOUS_SUBMIT")
                store_a.finalize_attempt(
                    "amb-1", status=PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED,
                    execution_state=PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED.value,
                    finished_at=t0, counts_toward_daily_cap=False,
                )
                sa.check(store_a.get_config().halted, suite, "ambiguous_latches_halt", "AMBIGUOUS_SUBMIT must HALT")
                sa.check(store_a._ticket_counts(t0).get("FortunaSK", 0) == 1,
                         suite, "ambiguous_counts_daily_ticket", "AMBIGUOUS_SUBMIT must consume daily quota")
                store_a.update_config({"acknowledge_halt": True})
                blockers = set(store_a.build_status()["enable_live_blockers"])
                sa.check("exposure_unknown" in blockers, suite,
                         "ambiguous_blocks_after_ack", f"blockers={blockers}")
                amb_next_blocked = False
                try:
                    with bridge_a.submission_snapshot() as db:
                        store_a.update_config(
                            {"live_enabled": True}, now_ts=t0, expected_pilot_policy=PILOT_POLICY_V2,
                            check_finance=lambda: bridge_a.check_pilot_enable_tx(db, store_a),
                        )
                except PilotPreconditionError as exc:
                    amb_next_blocked = (
                        "exposure_unknown" in str(exc)
                        and "previous_attempt_unresolved" in str(exc)
                    )
                sa.check(amb_next_blocked, suite, "ambiguous_prevents_rearm", "AMBIGUOUS_SUBMIT must block re-arm")
                seqs += 1
        finally:
            journal_a.close()
            store_a.close()

    sa.record_suite(suite, seqs, trans, sa.assertions - a0, d0)


# ---------------------------------------------------------------------------
# Public integration entry points
# ---------------------------------------------------------------------------

def run_execution_v2_suites(stats: Any) -> dict[str, Any]:
    _ensure_repo_on_path()
    sa = _StatsAdapter(stats)
    _suite_v2_1_dispatch_evidence(sa)
    _suite_v2_2_deadlines(sa)
    _suite_v2_4_grant_broker(sa)
    return dict(sa.suites)


def run_ledger_v2_suites(stats: Any) -> dict[str, Any]:
    _ensure_repo_on_path()
    sa = _StatsAdapter(stats)
    _suite_v2_3_caps_roi(sa)
    _suite_v2_5_repeatable_ledger(sa)
    return dict(sa.suites)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Differential parity verifier for Pilot v2 Lean 4 models vs Python surebet/execution."
    )
    parser.add_argument(
        "--spec-only",
        action="store_true",
        help="Run pure Lean-reference-model self-checks only (zero surebet.* imports).",
    )
    args = parser.parse_args(argv)

    t0 = time.monotonic()
    stats = _StandaloneStats()
    if args.spec_only:
        run_spec_only_v2_suites(stats)
        mode = "spec_only"
    else:
        run_execution_v2_suites(stats)
        run_ledger_v2_suites(stats)
        mode = "direct_import"

    elapsed = round(time.monotonic() - t0, 3)
    failed = bool(stats.divergences)
    summary = {
        "domain": "Pilot v2 (pilot_policy/v2) Supplementary Formal Verification",
        "source": mode,
        "status": "FAIL" if failed else "PASS",
        "total_sequences": stats.sequences,
        "total_transitions": stats.transitions,
        "total_invariant_checks": stats.assertions,
        "divergences": stats.divergences,
        "suites": stats.suites,
        "elapsed_s": elapsed,
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
