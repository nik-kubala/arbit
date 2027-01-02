"""R21 Micro-Pilot Core 2-Leg Execution Engine (FortunaSK Leg 1 x NikeSK Leg 2).

Orchestrates:
- PREMATCH: FortunaSK × NikeSK; Tipos only as a dry preparation partner.
- Exact whole-euro gate pair (DRY: net first, LIVE: ROI first). Only a full first
  fill permits repricing the second leg against the accepted amount and odds.
- ``allow_unverified_pilot`` override (DRY-RUN ONLY: permits ``unverified`` settlement and
  diagnostic identity for approved pairs while STRICTLY HARD-BLOCKING known ``INCOMPATIBLE``
  settlement, non-exhaustive 3-way markets, and mismatched/conflicting/expired event or team
  identity; in LIVE both ``require_verified_identity`` and ``require_verified_completed_settlement``
  are hard True regardless of this option, and the pre-submit barrier rejects any LIVE attempt
  carrying ``unverified_pilot_override``/``diagnostic_identity_override``; NEVER weakens
  Scanner/Inspector).
- Master safety lock (``PHASE_B_LIVE_EXECUTION=0`` env default, ``live_enabled=False`` boot
  default, explicit 2-step unlock-then-arm after halt, ``dry_run`` ``stop_before_submit=True``).
- 16-state ``ExecutionStateMachine`` + crash-safe SQLite WAL ``ExecutionJournal`` + ``PilotStore``
  (DST-safe ``Europe/Bratislava`` 3/day cap).
- Online storno on FortunaSK + strict dual-proof verification (``CancellationProof`` + independent
  ``LedgerRefundConfirmation``; balance delta alone NEVER confirms).
- Immediate circuit-breaker STOP latch on storno failure/UNCERTAIN/logout/2FA/CAPTCHA/WAF/proxy/
  submit-UNCERTAIN/unhedged-partial/unhandled exception (ZERO blind retries).
- Real-time hooks to ``PilotLedgerBridge`` (BetTracker v2), ``PilotTelegramNotifier``, and
  ``PilotAuditStore`` (forensic timeline + sanitized PNG screenshots).

Pure Python stdlib + frozen ``surebet.execution`` modules. 100% offline-testable.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
import hashlib
import inspect
import logging
import math
import re
import threading
import time
import unicodedata
from collections.abc import Callable, Collection, Mapping, Sequence
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any

from .. import arbitrage, identity, markets, settlement
from ..bookmaker_registry import account_access_stopped, account_destination_stopped
from ..settlement_tiers import settlement_tiers as eval_settlement_tiers
from .adapter import (
    CancelTicketRequest,
    DualProofCancellationEvidence,
    KillSwitch,
    LegRole,
    PrepareStatus,
    TicketStatus,
    TicketStatusRequest,
    coerce_exact_odds,
)
from .calculator import (
    CapSpec,
    actual_roi_fraction,
    actual_roi_pct,
    best_counterpart,
    implied_roi_pct,
    parse_price_fraction,
    worst_net_cents,
)
from .journal import (
    BalanceDeltaInsufficientError,
    ExecutionError,
    ExecutionJournal,
    JournalIntegrityError,
    ExecutionState,
    StornoConfirmationError,
    recover_all_inflight,
)
from .pilot_audit import AuditAttemptSession, PilotAuditStore, format_utc_iso, generate_attempt_id
from . import live_policy as live
from . import pilot_settlement
from .pilot_contracts import PILOT_POLICY_LEGACY, PILOT_POLICY_V2, PILOT_V2_LIMITS, PilotPageBalance
from .pilot_micro import MicroGrant, PilotGrant, PilotTariff, check_pilot_enable_tx
from .pilot_contracts import (
    CRITICAL_HALT_ANOMALIES,
    NON_LIVE_BOOKMAKERS,
    NullPilotLedgerBridge,
    NullPilotTelegramNotifier,
    PILOT_ACTIVE_HOURS_SKIP_LABEL_SK,
    PILOT_ACTIVE_HOURS_SKIP_REASON,
    PILOT_BOOKMAKERS,
    SESSION_BOOKMAKERS,
    is_dry_only_pair,
    pilot_pair,
    permits_leg,
    PILOT_HARD_DAILY_LIMIT,
    PILOT_HARD_MAX_STAKE_EUR,
    PILOT_KICKOFF_TOO_CLOSE_SKIP_REASON,
    PILOT_LEG1_BOOKMAKER,
    PILOT_LEG2_BOOKMAKER,
    PILOT_MIN_STAKE_EUR,
    PILOT_PRE_KICKOFF_GUARD_SEC,
    PILOT_TIMEZONE,
    PilotAdapterAnomalyError,
    PilotAnomalyCode,
    PilotAttemptResult,
    PilotAttemptStatus,
    PilotBookmakerAdapter,
    PilotCancelResult,
    PilotCancelStatus,
    PilotTicketStatusResult,
    provider_refund_evidence,
    PilotConflictError,
    PilotGateDecision,
    LIVE_CAPABILITIES,
    PilotLegInput,
    PilotMode,
    PilotOpportunity,
    PilotPreconditionError,
    PilotPrepareRequest,
    PilotPrepareResult,
    PilotSessionStatus,
    PilotSubmitRequest,
    PilotSubmitResult,
    PilotSubmitStatus,
    PilotError,
    PilotUnavailableError,
    SessionHealthResult,
    _session_verdict,
    session_observation_time,
    session_reason_code,
    _parse_eur_to_cents,
    _parse_minor_cents,
    adapt_kwarg_adapter,
    build_latency_waterfall,
    compute_desired_warm,
    format_eur_exact,
    is_pilot_env_live_allowed,
    require_finite_ts,
    sanitize_pilot_text,
    validate_pilot_bookmaker,
)
from .pilot_exec_bridge import (
    DEFER_BROKER_ERROR_CODES, PILOT_BROKER_MAX_CPU_PSI_AVG10, PilotDeferError, UnixSocketBookmakerAdapter,
    UnixSocketExecAuditStore,
)
from .pilot_store import (
    DRIVER_CONNECTION_LOST_CODE,
    DRIVER_LOST_HALT_THRESHOLD,
    PilotConfigState,
    PilotStore,
    _SyncRead,
)
from .policy import EventIdentity, ExecutionPolicy, LegQuote, bratislava_local_dt
from .state_machine import (
    ExecutionStateMachine, _conditional_deadline, _deadline_after, receipt_window_seconds, validate_refund_finality,
)
from .readers.models import refund_error_code
from .storno import canonical_bookmaker, evaluate_storno_window, select_leg_order
from .adapters.submit_trace import PressClock, PressDeadline, storno_reserve

log = logging.getLogger("surebet.execution.pilot_engine")

_CLUB_STOPWORDS: frozenset[str] = frozenset(
    {
        "fc",
        "fk",
        "sk",
        "hc",
        "bk",
        "ac",
        "sc",
        "bc",
        "nk",
        "ok",
        "vc",
        "as",
        "cf",
        "cd",
        "ud",
        "sv",
        "tsg",
        "vfb",
        "vfl",
        "rc",
        "us",
        "ca",
        "ec",
        "sd",
        "ad",
        "afc",
        "rfc",
        "kfc",
        "mfk",
        "tfk",
        "tj",
        "msk",
        "fkm",
        "hkm",
        "club",
        "clube",
        "de",
        "del",
        "la",
        "el",
        "al",
        "the",
    }
)
_EVENT_SPLIT_RE = re.compile(r"\s+(?:-|–|—|vs\.?|v\.)\s+", re.IGNORECASE)
_INCOMPATIBLE_IDENTITY_STATUSES: frozenset[str] = frozenset(
    {"conflict", "mismatch", "revoked", "blocked", "rejected", "operator_blocked", "incompatible"}
)
_UNVERIFIED_IDENTITY_STATUSES: frozenset[str] = frozenset(
    {"diagnostic", "unverified", "provisional", "unknown", ""}
)
_START_TIME_TOLERANCE_SEC: float = 900.0  # 15 minutes

# P0-1 / P0-3: Canonical outcome synonyms, swapped home/away orientation, and 2-way partition specs
_OUTCOME_SYNONYMS: dict[str, str] = {
    "1": "home",
    "home": "home",
    "w1": "home",
    "2": "away",
    "away": "away",
    "w2": "away",
    "x": "draw",
    "0": "draw",
    "draw": "draw",
    "1x": "1X",
    "10": "1X",
    "home_or_draw": "1X",
    "homeordraw": "1X",
    "x2": "X2",
    "02": "X2",
    "draw_or_away": "X2",
    "draworaway": "X2",
    "12": "12",
    "home_or_away": "12",
    "homeoraway": "12",
    "over": "over",
    "o": "over",
    "under": "under",
    "u": "under",
    "yes": "yes",
    "y": "yes",
    "ano": "yes",
    "no": "no",
    "n": "no",
    "nie": "no",
    "odd": "odd",
    "neparne": "odd",
    "even": "even",
    "parne": "even",
}
_ORIENTED_SWAP: dict[str, str] = {"home": "away", "away": "home", "1X": "X2", "X2": "1X"}
_TWO_WAY_DRAW_FREE_SPORTS: frozenset[str] = frozenset(
    {
        "tennis",
        "tabletennis",
        "table_tennis",
        "volleyball",
        "badminton",
        "beach_volleyball",
        "snooker",
        "baseball",
        "mma",
        "ufc",
        "boxing",
        "darts",
        "esports",
    }
)
_SOCCER_SPORTS: frozenset[str] = frozenset({"soccer", "football"})
_THREE_WAY_MARKET_ALIASES: frozenset[str] = frozenset(
    {"1x2", "3way", "3-way", "3_way", "match_result", "rt_h2h", "h2h_rt", "h2h_3way"}
)
_CROSS_DNB_RE = re.compile(r"^(1h_|2h_|p[1-3]_|q[1-4]_)?dnb_(home|away)$")
_CROSS_H2H_RE = re.compile(r"^(1h_|2h_|p[1-3]_|q[1-4]_)?cross_(home|away|draw)$")
_SEM_CONFLICT_KEYS: tuple[str, ...] = (
    "push",
    "push_rule",
    "void",
    "void_rule",
    "retirement",
    "retirement_rule",
    "walkover",
    "dead_heat",
    "shootout",
    "penalties",
    "extra_time",
    "abandoned",
    "settlement_rule",
)
_FRESHNESS_MAX_AGE_SEC = Decimal("30")
_FRESHNESS_HIGH_PROFIT_PCT = Fraction(10, 1)
_FRESHNESS_HIGH_PROFIT_AGE_SEC = Decimal("15")
_FRESHNESS_HIGH_ROI_RECONFIRM_PCT = Fraction(20, 1)
_FRESHNESS_HIGH_ROI_RECONFIRM_AGE_SEC = Decimal("15")
_FRESHNESS_CLOCK_AHEAD_SEC = Decimal("5")


# ---------------------------------------------------------------------------
# WholeEuroAlloc Exact Rational / Integer-Cent Optimal Solver (<= 15 EUR)
# ---------------------------------------------------------------------------

def solve_whole_euro_pilot_stakes(
    price1: Any,
    price2: Any,
    *,
    max_stake_eur: int = PILOT_HARD_MAX_STAKE_EUR,
    leg1_max_eur: int | None = None,
    leg2_max_eur: int | None = None,
) -> tuple[int, int, int, Decimal] | None:
    """Find globally optimal whole-euro stakes ``(s1_cents, s2_cents, worst_net_cents, actual_roi_pct)``.

    Guarantees:
    - Exact ``Fraction`` / integer-cent arithmetic (ZERO float drift, Lean 4 ``WholeEuroAlloc`` parity).
    - Never emits stakes for non-arbitrage ``1/p1 + 1/p2 >= 1`` or ``worst_net_cents <= 0``.
    - Hard-clamped at ``PILOT_HARD_MAX_STAKE_EUR`` (15 EUR): ``s1_cents + s2_cents <= eff_max * 100``.
    - Both legs are strictly positive whole-euro multiples of 100 cents (>= 100c each).
    """
    if isinstance(max_stake_eur, bool) or not isinstance(max_stake_eur, int):
        raise TypeError("max_stake_eur must be a strict int")
    eff_total_eur = min(max_stake_eur, PILOT_HARD_MAX_STAKE_EUR)
    if eff_total_eur < PILOT_MIN_STAKE_EUR:
        return None
    if isinstance(price1, float) or isinstance(price2, float):
        raise TypeError("Raw float odds are forbidden; pass Decimal, Fraction, int, or str")

    f1 = parse_price_fraction(price1)
    f2 = parse_price_fraction(price2)
    if f1 is None or f2 is None:
        return None
    if (Fraction(1, 1) / f1 + Fraction(1, 1) / f2) >= 1:
        return None

    max_s1_eur = eff_total_eur - 1
    if leg1_max_eur is not None:
        if isinstance(leg1_max_eur, bool) or not isinstance(leg1_max_eur, int):
            raise TypeError("leg1_max_eur must be a strict int or None")
        max_s1_eur = min(max_s1_eur, leg1_max_eur)
    if max_s1_eur < 1:
        return None

    eff_leg2_cap = eff_total_eur - 1
    if leg2_max_eur is not None:
        if isinstance(leg2_max_eur, bool) or not isinstance(leg2_max_eur, int):
            raise TypeError("leg2_max_eur must be a strict int or None")
        eff_leg2_cap = min(eff_leg2_cap, leg2_max_eur)
    if eff_leg2_cap < 1:
        return None

    cap = CapSpec(
        leg_cap_euros=eff_leg2_cap,
        total_cap_cents=eff_total_eur * 100,
        total_cap_euros=eff_total_eur,
    )

    best_key: tuple[int, Fraction, int, int] | None = None
    best_tuple: tuple[int, int, int, Decimal] | None = None

    for s1_e in range(1, max_s1_eur + 1):
        s1_c = s1_e * 100
        cp = best_counterpart(s1_c, f1, f2, cap)
        if cp.stake_cents < 100 or cp.stake_cents % 100 != 0:
            continue
        if s1_c + cp.stake_cents > eff_total_eur * 100:
            continue
        if cp.worst_net_cents is None or cp.worst_net_cents <= 0:
            continue
        # best_counterpart breaks equal-net ties by distance to equal payout.
        # Here a positive net z must instead prefer the smallest total (best ROI).
        # floor(s2 * f2) >= s1 + s2 + z iff s2 * (num - den) >= (s1 + z) * den.
        # Take the least whole-euro s2 meeting this target. It can only decrease,
        # so the first payout and both caps remain sufficient (WholeEuroAlloc).
        z = cp.worst_net_cents
        target = (s1_c + z) * f2.denominator
        tick = 100 * (f2.numerator - f2.denominator)
        s2_c = 100 * -(-target // tick)
        if not 100 <= s2_c <= cp.stake_cents:
            continue
        if s2_c != cp.stake_cents and worst_net_cents(s1_c, f1, s2_c, f2) != z:
            continue
        roi_frac = actual_roi_fraction(s1_c, f1, s2_c, f2)
        roi_dec = actual_roi_pct(s1_c, f1, s2_c, f2)
        if roi_frac is None or roi_dec is None:
            continue
        # Maximize worst_net_cents, then exact ROI, then minimize total stake, then minimize s1
        key = (z, roi_frac, -(s1_c + s2_c), -s1_c)
        if best_key is None or key > best_key:
            best_key = key
            best_tuple = (s1_c, s2_c, z, roi_dec)

    return best_tuple


def solve_dry_run_rehearsal_stakes(
    price1: Any,
    price2: Any,
    *,
    max_stake_eur: int = PILOT_HARD_MAX_STAKE_EUR,
) -> tuple[int, int, int, Decimal] | None:
    """Find best whole-euro rehearsal stakes when exact implied ROI > 0 but whole-euro net <= 0.

    DRY-RUN parity helper only: never called in LIVE mode. Hard-clamped at
    ``PILOT_HARD_MAX_STAKE_EUR`` (15 EUR) with integer stakes >= 1 EUR per leg.
    """
    if isinstance(max_stake_eur, bool) or not isinstance(max_stake_eur, int):
        raise TypeError("max_stake_eur must be a strict int")
    eff_total_eur = min(max_stake_eur, PILOT_HARD_MAX_STAKE_EUR)
    if eff_total_eur < PILOT_MIN_STAKE_EUR:
        return None
    if isinstance(price1, float) or isinstance(price2, float):
        raise TypeError("Raw float odds are forbidden; pass Decimal, Fraction, int, or str")

    f1 = parse_price_fraction(price1)
    f2 = parse_price_fraction(price2)
    if f1 is None or f2 is None or f1 <= 1 or f2 <= 1:
        return None
    if (Fraction(1, 1) / f1 + Fraction(1, 1) / f2) >= Fraction(1, 1):
        return None
    implied_dec = implied_roi_pct(f1, f2)
    if implied_dec is None or implied_dec <= 0:
        return None

    best_key: tuple[int, Fraction, int, int] | None = None
    best_tuple: tuple[int, int, int, Decimal] | None = None
    for s1_e in range(1, eff_total_eur):
        for s2_e in range(1, eff_total_eur - s1_e + 1):
            w_cents = worst_net_cents(s1_e * 100, f1, s2_e * 100, f2)
            if w_cents is None:
                continue
            act_roi_frac = Fraction(w_cents, (s1_e + s2_e) * 100)
            key = (w_cents, act_roi_frac, -(s1_e + s2_e), -s1_e)
            if best_key is None or key > best_key:
                best_key = key
                best_tuple = (s1_e * 100, s2_e * 100, w_cents, implied_dec)
    return best_tuple


def solve_dry_run_diagnostic_floor_stakes(
    price1: Any,
    price2: Any,
    *,
    max_stake_eur: int = PILOT_HARD_MAX_STAKE_EUR,
    target_total_eur: int = 5,
) -> tuple[int, int, int, Decimal] | None:
    """Find whole-euro diagnostic floor stakes for true implied arbs in DRY-RUN only.

    Used when exact implied ROI > 0 but no whole-euro allocation inside
    ``max_stake_eur`` yields positive net profit. NEVER called in LIVE mode.
    Hard-clamped to ``PILOT_HARD_MAX_STAKE_EUR`` with >= 1 EUR per leg.
    """
    if isinstance(max_stake_eur, bool) or not isinstance(max_stake_eur, int):
        raise TypeError("max_stake_eur must be a strict int")
    if isinstance(target_total_eur, bool) or not isinstance(target_total_eur, int):
        raise TypeError("target_total_eur must be a strict int")
    eff_total_eur = min(max_stake_eur, PILOT_HARD_MAX_STAKE_EUR)
    if eff_total_eur < PILOT_MIN_STAKE_EUR:
        return None
    if isinstance(price1, float) or isinstance(price2, float):
        raise TypeError("Raw float odds are forbidden; pass Decimal, Fraction, int, or str")

    f1 = parse_price_fraction(price1)
    f2 = parse_price_fraction(price2)
    if f1 is None or f2 is None or f1 <= 1 or f2 <= 1:
        return None
    inv1 = Fraction(1, 1) / f1
    inv2 = Fraction(1, 1) / f2
    inv_sum = inv1 + inv2
    if inv_sum >= Fraction(1, 1):
        return None
    implied_dec = implied_roi_pct(f1, f2)
    if implied_dec is None or implied_dec <= 0:
        return None

    total_eur = min(max(2, target_total_eur), eff_total_eur)
    prop_ratio = inv1 / inv_sum
    best_key: tuple[int, Fraction, int] | None = None
    best_tuple: tuple[int, int, int, Decimal] | None = None
    for s1_e in range(1, total_eur):
        s2_e = total_eur - s1_e
        w_cents = worst_net_cents(s1_e * 100, f1, s2_e * 100, f2)
        if w_cents is None:
            continue
        key = (w_cents, -abs(Fraction(s1_e, total_eur) - prop_ratio), -s1_e)
        if best_key is None or key > best_key:
            best_key = key
            best_tuple = (s1_e * 100, s2_e * 100, w_cents, implied_dec)
    return best_tuple


# ---------------------------------------------------------------------------
# Strict Event / Team Identity, Exhaustive 2-Way Partition & Settlement Checks
# ---------------------------------------------------------------------------

def _tokenize_team(text: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return ``(core_tokens, single_letter_initials)`` normalized to lowercase ASCII."""
    plain = unicodedata.normalize("NFKD", text.lower()).encode("ascii", "ignore").decode("ascii")
    raw_toks = [t for t in re.sub(r"[^a-z0-9]+", " ", plain).split() if t]
    initials = tuple(t for t in raw_toks if len(t) == 1 and t.isalpha())
    multi = [t for t in raw_toks if len(t) >= 2]
    filtered = [t for t in multi if t not in _CLUB_STOPWORDS]
    core = tuple(filtered if filtered else multi)
    return (core, initials)


def _norm_tokens(text: str) -> set[str]:
    core, _ = _tokenize_team(text)
    return set(core)


def _extract_leg_teams(leg: PilotLegInput) -> tuple[str, str] | None:
    if leg.home.strip() and leg.away.strip():
        return (leg.home.strip(), leg.away.strip())
    if leg.event_name.strip():
        parts = [p.strip() for p in _EVENT_SPLIT_RE.split(leg.event_name.strip()) if p.strip()]
        if len(parts) == 2:
            return (parts[0], parts[1])
    return None


def _is_founding_year(tok: str) -> bool:
    return len(tok) == 4 and tok.isdigit() and 1850 <= int(tok) <= 2030


def _tokens_prefix_bijection(only1: set[str], only2: set[str]) -> bool:
    """True iff ``only1`` and ``only2`` have equal size and a 1-to-1 >=3-char prefix match."""
    if not only1 or len(only1) != len(only2):
        return False
    a_list = sorted(only1)
    b_list = sorted(only2)

    def _match(idx: int, used: int) -> bool:
        if idx == len(a_list):
            return True
        a = a_list[idx]
        for j, b in enumerate(b_list):
            if used & (1 << j):
                continue
            if min(len(a), len(b)) >= 3 and (a.startswith(b) or b.startswith(a)):
                if _match(idx + 1, used | (1 << j)):
                    return True
        return False

    return _match(0, 0)


def _team_names_compatible(name1: str, name2: str, *, kind: str) -> bool:
    """Strict team/person name matcher rejecting single-token collisions & blank names."""
    if not (name1 and name1.strip() and name2 and name2.strip()):
        return False
    core1, init1 = _tokenize_team(name1)
    core2, init2 = _tokenize_team(name2)
    if not core1 or not core2:
        return False

    set1, set2 = set(core1), set(core2)
    if set1 == set2:
        if init1 and init2 and not (set(init1) & set(init2)):
            return False
        return True

    common = set1 & set2
    only1 = set1 - set2
    only2 = set2 - set1

    if kind == "person":
        if not common:
            return False
        # Allow "Novak Djokovic" vs "Djokovic N." (single-char initial matches unmatched given name)
        if only1 and not only2:
            if init2 and all(any(w.startswith(ch) for w in only1) for ch in init2):
                return True
            return False
        if only2 and not only1:
            if init1 and all(any(w.startswith(ch) for w in only2) for ch in init1):
                return True
            return False
        return _tokens_prefix_bijection(only1, only2)

    # Team / pair comparison:
    # 1. Both sides carry unmatched distinguishing tokens (e.g. Manchester United vs Manchester City,
    #    Slovan Bratislava vs Slovan Liberec, Real Madrid vs Real Sociedad) -> reject unless every
    #    unmatched token pairs 1-to-1 via >=3-char prefix abbreviation (e.g. "Brat." -> "Bratislava").
    if only1 and only2:
        return _tokens_prefix_bijection(only1, only2)

    # 2. Strict subset (e.g. "Slovan" vs "Slovan Bratislava" or "AC Milan" vs "Inter Milan"):
    #    reject unless at least 2 distinguishing tokens already match OR extra tokens are founding years.
    extra = only1 or only2
    if not common:
        return False
    if len(common) >= 2:
        return True
    if all(_is_founding_year(t) for t in extra):
        return True
    return False


def _teams_compatible_pair(
    left_a: str,
    left_b: str,
    right_a: str,
    right_b: str,
    *,
    sport: str,
    league_left: str = "",
    league_right: str = "",
) -> tuple[bool, bool, str | None]:
    """Return ``(ok, swapped, err)`` verifying two (home, away) pairs represent the same matchup."""
    if not all(isinstance(x, str) and x.strip() for x in (left_a, left_b, right_a, right_b)):
        return (False, False, "identity_missing_leg_teams")

    kind = identity.participant_kind(left_a, left_b, sport)
    if kind != identity.participant_kind(right_a, right_b, sport):
        return (False, False, "identity_participant_kind_mismatch")

    def _pair_side_ok(name1: str, name2: str) -> tuple[bool, str | None]:
        cls1 = identity.squad_class_from_text(name1).fill(identity.squad_class_from_text(league_left))
        cls2 = identity.squad_class_from_text(name2).fill(identity.squad_class_from_text(league_right))
        if not identity.squad_strict_compatible(cls1, cls2, kind=kind):
            return (False, "identity_squad_class_mismatch")
        suf1 = identity.team_suffix_marker(name1)
        suf2 = identity.team_suffix_marker(name2)
        if suf1 != suf2:
            return (False, "identity_team_suffix_mismatch")
        if not _team_names_compatible(name1, name2, kind=kind):
            return (False, "identity_team_mismatch")
        return (True, None)

    ok_s1, err_s1 = _pair_side_ok(left_a, right_a)
    ok_s2, err_s2 = _pair_side_ok(left_b, right_b)
    straight_ok = ok_s1 and ok_s2

    ok_sw1, err_sw1 = _pair_side_ok(left_a, right_b)
    ok_sw2, err_sw2 = _pair_side_ok(left_b, right_a)
    swapped_ok = ok_sw1 and ok_sw2

    if straight_ok and swapped_ok:
        return (False, False, "identity_ambiguous_orientation")
    if straight_ok:
        return (True, False, None)
    if swapped_ok:
        return (True, True, None)

    # Report the most specific mismatch reason
    for err in (err_s1, err_s2, err_sw1, err_sw2):
        if err and err != "identity_team_mismatch":
            return (False, False, err)
    return (False, False, "identity_team_mismatch")


def _canonicalize_outcome(raw: str) -> str:
    """Canonicalize outcome synonyms (e.g. ``1``->``home``, ``x2``->``X2``, ``o``->``over``)."""
    s = raw.strip()
    if not s:
        return ""
    plain = unicodedata.normalize("NFKD", s.lower()).encode("ascii", "ignore").decode("ascii")
    norm = re.sub(r"[\s\-]+", "_", plain).strip("_")
    return _OUTCOME_SYNONYMS.get(norm, norm)


def _sem_ot_flag(sem: Mapping[str, Any]) -> bool | None:
    for k in ("ot", "includes_ot", "include_ot", "overtime", "with_ot", "inc_ot"):
        if k in sem and sem[k] is not None:
            v = sem[k]
            if isinstance(v, bool):
                return v
            if isinstance(v, str):
                sv = v.strip().lower()
                if sv in ("1", "true", "yes", "ot", "overtime", "inc_ot", "including_overtime"):
                    return True
                if sv in ("0", "false", "no", "rt", "ft", "regulation", "regtime", "no_ot"):
                    return False
    scope = str(sem.get("scope") or "").strip().lower()
    if scope in ("overtime", "ot", "inc_ot", "including_overtime", "incl_ot", "full_with_ot", "match_with_ot"):
        return True
    if scope in ("regulation", "regtime", "rt", "regular_time", "90m", "60m", "no_ot", "excl_ot", "excluding_overtime"):
        return False
    period = str(sem.get("period") or "").strip().lower()
    if period in ("ot", "ft_ot", "match_ot", "with_ot", "inc_ot", "overtime"):
        return True
    if period in ("ft", "rt", "regtime", "regulation", "90m", "60m"):
        return False
    return None


def _sem_norm_scope(sem: Mapping[str, Any]) -> str | None:
    raw = sem.get("scope")
    if raw is None:
        return None
    s = str(raw).strip().lower()
    if not s:
        return None
    if s in ("overtime", "ot", "inc_ot", "including_overtime", "incl_ot"):
        return "overtime"
    if s in ("regulation", "regtime", "rt", "regular_time", "90m", "60m"):
        return "regulation"
    if s in ("na", "n/a", "not_applicable", "none"):
        return "not_applicable"
    return s


def _sem_norm_period(sem: Mapping[str, Any]) -> str | None:
    raw = sem.get("period")
    if raw is None:
        return None
    s = str(raw).strip().lower()
    if not s:
        return None
    aliases = {
        "full_time": "ft",
        "fulltime": "ft",
        "ft": "ft",
        "match": "match",
        "ot": "ot",
        "ft_ot": "ot",
        "match_ot": "ot",
        "with_ot": "ot",
        "overtime": "ot",
        "rt": "regtime",
        "regtime": "regtime",
        "regulation": "regtime",
        "1h": "half1",
        "first_half": "half1",
        "1st_half": "half1",
        "half1": "half1",
        "2h": "half2",
        "second_half": "half2",
        "2nd_half": "half2",
        "half2": "half2",
        "p1": "period1",
        "1p": "period1",
        "period1": "period1",
        "p2": "period2",
        "2p": "period2",
        "period2": "period2",
        "p3": "period3",
        "3p": "period3",
        "period3": "period3",
        "q1": "quarter1",
        "1q": "quarter1",
        "quarter1": "quarter1",
        "q2": "quarter2",
        "2q": "quarter2",
        "quarter2": "quarter2",
        "q3": "quarter3",
        "3q": "quarter3",
        "quarter3": "quarter3",
        "q4": "quarter4",
        "4q": "quarter4",
        "quarter4": "quarter4",
    }
    return aliases.get(s, s)


def _sem_norm_family(sem: Mapping[str, Any]) -> str | None:
    raw = sem.get("family") if sem.get("family") is not None else sem.get("market_family")
    if raw is None:
        return None
    s = str(raw).strip().lower()
    if not s:
        return None
    aliases = {
        "winner": "h2h",
        "1x2": "h2h",
        "moneyline": "h2h",
        "ml": "h2h",
        "h2h": "h2h",
        "double_chance": "dc",
        "dc": "dc",
        "draw_no_bet": "dnb",
        "dnb": "dnb",
        "handicap": "ah",
        "asian_handicap": "ah",
        "ah": "ah",
        "european_handicap": "eh",
        "3way_handicap": "eh",
        "eh": "eh",
        "total": "totals",
        "totals": "totals",
        "over_under": "totals",
        "ou": "totals",
        "both_teams_to_score": "btts",
        "btts": "btts",
        "odd_even": "oddeven",
        "oddeven": "oddeven",
    }
    return aliases.get(s, s)


def _sem_norm_way(sem: Mapping[str, Any]) -> int | None:
    raw = sem.get("way")
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return None


def _sem_norm_unit(sem: Mapping[str, Any]) -> str | None:
    if "unit" not in sem or sem["unit"] is None:
        return None
    s = str(sem["unit"]).strip().lower()
    if not s:
        return ""
    aliases = {
        "pts": "points",
        "point": "points",
        "points": "points",
        "goal": "goals",
        "goals": "goals",
        "corner": "corners",
        "corners": "corners",
        "set": "sets",
        "sets": "sets",
        "game": "games",
        "games": "games",
        "map": "maps",
        "maps": "maps",
        "card": "cards",
        "cards": "cards",
    }
    return aliases.get(s, s)


def _sem_norm_side(sem: Mapping[str, Any]) -> str | None:
    if "side" not in sem or sem["side"] is None:
        return None
    s = str(sem["side"]).strip().lower()
    if s in ("", "match", "total", "both"):
        return ""
    if s in ("home", "1"):
        return "home"
    if s in ("away", "2"):
        return "away"
    return s


def _sem_norm_line(sem: Mapping[str, Any]) -> Decimal | None:
    for k in ("line", "handicap", "total", "points_line", "spread"):
        if k in sem and sem[k] is not None:
            v = sem[k]
            if isinstance(v, bool):
                continue
            try:
                d = v if isinstance(v, Decimal) else Decimal(str(v).strip())
            except Exception:
                continue
            if d.is_finite():
                return d
    return None


def _is_proven_cross_market(market_raw: str) -> bool:
    m = market_raw.strip()
    if not m or m.lower().startswith("crossot_"):
        return False
    return bool(_CROSS_H2H_RE.match(m) or _CROSS_DNB_RE.match(m) or ("~" in m and "=" in m))


def _semantics_conflict(
    opp: PilotOpportunity,
    leg1: PilotLegInput,
    leg2: PilotLegInput,
    *,
    swapped: bool = False,
    allow_cross_line_diff: bool = False,
) -> bool:
    """Directly compare per-leg ``semantics`` dicts REGARDLESS of ``type_id`` (P0-2)."""
    s1 = leg1.semantics if isinstance(leg1.semantics, Mapping) else None
    s2 = leg2.semantics if isinstance(leg2.semantics, Mapping) else None
    if not s1 or not s2:
        return False

    market_raw = opp.market.strip()
    is_cross = _is_proven_cross_market(market_raw)
    mk = markets.parse(market_raw) if market_raw else markets.MarketKey("", 0)

    # 1. Explicit postponement=incompatible inside semantics
    for s in (s1, s2):
        for pk in ("postponement", "postponement_rule"):
            pv = s.get(pk)
            if isinstance(pv, str) and pv.strip().lower() == settlement.INCOMPATIBLE:
                return True

    # 2. RT vs OT / scope / period conflicts
    ot1, ot2 = _sem_ot_flag(s1), _sem_ot_flag(s2)
    if ot1 is not None and ot2 is not None and ot1 != ot2:
        return True

    sc1, sc2 = _sem_norm_scope(s1), _sem_norm_scope(s2)
    if sc1 and sc2 and sc1 != sc2:
        return True

    p1, p2 = _sem_norm_period(s1), _sem_norm_period(s2)
    if p1 and p2 and p1 != p2:
        # "match" vs "ft" is compatible only when neither leg asserts an OT conflict (already checked above)
        if {p1, p2} != {"match", "ft"}:
            return True

    # 3. Family & way conflicts (outside proven non-crossot cross-covers)
    f1, f2 = _sem_norm_family(s1), _sem_norm_family(s2)
    if f1 and f2 and f1 != f2:
        if not (is_cross and {f1, f2} in ({"h2h", "dc"}, {"dnb", "dc"})):
            return True

    w1, w2 = _sem_norm_way(s1), _sem_norm_way(s2)
    if w1 is not None and w2 is not None and w1 != w2:
        if not (is_cross and (({f1, f2} <= {"h2h", "dc", "dnb"}) or (f1 is None and f2 is None))):
            return True

    # 4. Unit conflicts
    u1, u2 = _sem_norm_unit(s1), _sem_norm_unit(s2)
    if u1 is not None and u2 is not None and u1 != u2:
        default_unit = "points" if opp.sport.strip().lower() == "basketball" else "goals"
        u1_eff = u1 or default_unit
        u2_eff = u2 or default_unit
        if u1_eff != u2_eff:
            return True

    # 5. Side conflicts (accounting for swapped home/away orientation)
    sd1, sd2 = _sem_norm_side(s1), _sem_norm_side(s2)
    if sd1 is not None and sd2 is not None:
        if not swapped and sd1 != sd2:
            return True
        if swapped:
            if (sd1 == "") != (sd2 == ""):
                return True
            if sd1 in ("home", "away") and sd1 == sd2:
                return True

    # 6. Line / handicap / total conflicts
    d1, d2 = _sem_norm_line(s1), _sem_norm_line(s2)
    if d1 is not None and d2 is not None:
        eff_fam = f1 or f2 or mk.family
        if eff_fam == "totals" or ("total" in s1 and "total" in s2):
            # Allow differing lines ONLY if market is an explicit 2-line axis `~` market
            if d1 != d2 and "~" not in market_raw:
                return True
        elif eff_fam in ("ah", "eh") or ("handicap" in s1 or "handicap" in s2 or "spread" in s1 or "spread" in s2):
            if allow_cross_line_diff and "~" in market_raw:
                pass
            else:
                # Both canonical home-relative (d1 == d2) and selection-relative (d1 == -d2) satisfy abs(d1) == abs(d2)
                if abs(d1) != abs(d2):
                    return True
                o1_c = _canonicalize_outcome(leg1.outcome)
                o2_c = _canonicalize_outcome(leg2.outcome)
                if swapped:
                    # Under BOTH home-relative and selection-relative conventions, swapped AH legs MUST have opposite signs (d1 + d2 == 0)
                    if d1 != 0 and (d1 + d2) != 0:
                        return True
                    if mk.family in ("ah", "eh") and mk.line is not None:
                        mk_d = Decimal(str(mk.line))
                        if abs(d1) != abs(mk_d) or abs(d2) != abs(mk_d):
                            return True
                        if o1_c == "home" and d1 != mk_d:
                            return True
                        if o2_c == "home" and d2 != -mk_d:
                            return True
                elif mk.family in ("ah", "eh") and mk.line is not None:
                    mk_d = Decimal(str(mk.line))
                    if abs(d1) != abs(mk_d) or abs(d2) != abs(mk_d):
                        return True
                    if o1_c == "home" and d1 != mk_d:
                        return True
                    if o2_c == "home" and d2 != mk_d:
                        return True
        else:
            if d1 != d2 and "~" not in market_raw:
                return True

    # 7. Settlement condition conflicts (push / void / retirement / shootout / dead_heat / etc.)
    for rk in _SEM_CONFLICT_KEYS:
        if rk in s1 and rk in s2 and s1[rk] is not None and s2[rk] is not None:
            v1 = str(s1[rk]).strip().lower()
            v2 = str(s2[rk]).strip().lower()
            if v1 != v2:
                return True

    return False


def _has_raw_incompatible_settlement(opp: PilotOpportunity) -> bool:
    """True iff raw opportunity/event settlement fields or ``crossot_*`` classify INCOMPATIBLE."""
    raw_vals: list[Any] = [opp.settlement, opp.settlement_status, opp.settlement_completed]
    if isinstance(opp.settlement_tiers, Mapping):
        raw_vals.append(opp.settlement_tiers.get("completed"))
        raw_vals.append(opp.settlement_tiers.get("postponement"))
    if isinstance(opp.event, Mapping):
        raw_vals.append(opp.event.get("settlement"))
        raw_vals.append(opp.event.get("settlement_status"))
        raw_vals.append(opp.event.get("settlement_completed"))
        ev_tiers = opp.event.get("settlement_tiers")
        if isinstance(ev_tiers, Mapping):
            raw_vals.append(ev_tiers.get("completed"))
            raw_vals.append(ev_tiers.get("postponement"))

    for v in raw_vals:
        if isinstance(v, str) and v.strip().lower() == settlement.INCOMPATIBLE:
            return True

    # P0-2: crossot_* (OT-inclusive single vs regulation DC) is ALWAYS hard-blocked as incompatible
    mkt_clean = opp.market.strip()
    if mkt_clean and (
        mkt_clean.lower().startswith("crossot_")
        or "crossot" in settlement.market_families(mkt_clean)
    ):
        return True
    return False


def _check_known_incompatible_settlement(
    opp: PilotOpportunity,
    leg1: PilotLegInput,
    leg2: PilotLegInput,
    *,
    swapped: bool = False,
    allow_cross_line_diff: bool = False,
) -> bool:
    """Return True iff ANY authoritative source or per-leg semantics classifies settlement as INCOMPATIBLE."""
    if _has_raw_incompatible_settlement(opp):
        return True

    mkt_clean = opp.market.strip()

    # P0-2: Direct per-leg semantics comparison REGARDLESS of type_id
    if _semantics_conflict(opp, leg1, leg2, swapped=swapped, allow_cross_line_diff=allow_cross_line_diff):
        return True

    # Cross-check repository evidence table (D5)
    if opp.sport.strip() and mkt_clean:
        try:
            fams = (
                arbitrage.book_family(canonical_bookmaker(leg1.bookmaker)),
                arbitrage.book_family(canonical_bookmaker(leg2.bookmaker)),
            )
            st, _ = settlement.settlement_status(mkt_clean, opp.sport.strip().lower(), fams)
            if st == settlement.INCOMPATIBLE:
                return True
        except Exception:
            pass

        # Cross-check R12+ settlement_tiers when full native leg proof fields are provided
        if leg1.type_id and leg2.type_id and leg1.semantics and leg2.semantics:
            try:
                tiers = eval_settlement_tiers(
                    opp.sport.strip().lower(),
                    mkt_clean,
                    [
                        {
                            "bookmaker": canonical_bookmaker(leg1.bookmaker),
                            "type_id": leg1.type_id,
                            "fixture": leg1.fixture,
                            "market_id": leg1.market_id,
                            "selection_id": leg1.selection_id,
                            "event_name": leg1.event_name or opp.resolved_match_name(),
                            "market_name": leg1.market_name,
                            "selection_name": leg1.selection_name,
                            "outcome": leg1.outcome,
                            "semantics": dict(leg1.semantics),
                        },
                        {
                            "bookmaker": canonical_bookmaker(leg2.bookmaker),
                            "type_id": leg2.type_id,
                            "fixture": leg2.fixture,
                            "market_id": leg2.market_id,
                            "selection_id": leg2.selection_id,
                            "event_name": leg2.event_name or opp.resolved_match_name(),
                            "market_name": leg2.market_name,
                            "selection_name": leg2.selection_name,
                            "outcome": leg2.outcome,
                            "semantics": dict(leg2.semantics),
                        },
                    ],
                )
                if (
                    tiers.get("completed") == settlement.INCOMPATIBLE
                    or tiers.get("postponement") == settlement.INCOMPATIBLE
                ):
                    return True
            except Exception:
                pass

    return False


def _leg_proves_two_way_ot(leg: PilotLegInput) -> bool:
    """Return True iff leg semantics explicitly prove a 2-way overtime/moneyline winner market."""
    sem = leg.semantics if isinstance(leg.semantics, Mapping) else None
    if not sem:
        return False
    way = _sem_norm_way(sem)
    ot_flag = _sem_ot_flag(sem)
    return way == 2 and ot_flag is True


def _validate_exhaustive_two_way_market(
    opp: PilotOpportunity,
    leg1: PilotLegInput,
    leg2: PilotLegInput,
    o1_canon: str,
    o2_aligned: str,
    *,
    swapped: bool,
) -> list[str]:
    """Validate that the 2 legs form an exhaustive 2-way partition (P0-1 & P0-3).

    Hard-blocks any 3-way market missing its 3rd leg (e.g. soccer/icehockey/handball/basketball
    ``h2h`` / ``h2h_regtime`` / ``1x2``), non-half push lines, standalone DC/DNB, combo markets,
    ``crossot_*``, same-side outcomes (including synonyms & swapped home/away orientation), and
    unknown markets. NEVER overridable by ``allow_unverified_pilot``.
    """
    if not o1_canon or not o2_aligned:
        return ["invalid_market_outcomes"]
    if o1_canon == o2_aligned:
        return ["same_outcome_not_hedge"]

    market_raw = opp.market.strip()
    if not market_raw:
        return ["non_exhaustive_market_partition"]
    market_low = market_raw.lower()
    sport_norm = opp.sport.strip().lower()
    out_pair = {o1_canon, o2_aligned}

    if market_low in _THREE_WAY_MARKET_ALIASES:
        return ["three_way_market_not_exhaustive"]
    if market_low.startswith("crossot_"):
        return ["non_exhaustive_market_partition"]

    # Proven 2-way cross shorthand: cross_home / cross_away / cross_draw / dnb_home / dnb_away
    m_h2h_cross = _CROSS_H2H_RE.match(market_raw)
    if m_h2h_cross:
        side = m_h2h_cross.group(2)
        expected = {"home": {"home", "X2"}, "away": {"away", "1X"}, "draw": {"draw", "12"}}[side]
        return [] if out_pair == expected else ["invalid_market_outcomes"]

    m_dnb_cross = _CROSS_DNB_RE.match(market_raw)
    if m_dnb_cross:
        side = m_dnb_cross.group(2)
        expected = {"home": {"home", "X2"}, "away": {"away", "1X"}}[side]
        return [] if out_pair == expected else ["invalid_market_outcomes"]

    # Explicit 2-part axis / cross syntax: e.g. `h2h=home~dc=X2`, `h2h_regtime=home~dc=X2`, `dnb=home~dc=X2`
    if "~" in market_raw and "=" in market_raw:
        parts = market_raw.split("~")
        if len(parts) != 2:
            return ["non_exhaustive_market_partition"]
        specs: list[tuple[str, str]] = []
        for p in parts:
            mk_s, sep, out_s = p.rpartition("=")
            if not sep or not mk_s.strip() or not out_s.strip():
                return ["non_exhaustive_market_partition"]
            specs.append((mk_s.strip(), _canonicalize_outcome(out_s)))
        mk_a = markets.parse(specs[0][0])
        mk_b = markets.parse(specs[1][0])
        if mk_a.way == 0 or mk_b.way == 0:
            return ["non_exhaustive_market_partition"]
        fams = {mk_a.family, mk_b.family}
        if fams == {"dc"} or any(s[0].lower().startswith("crossot_") for s in specs):
            return ["non_exhaustive_market_partition"]
        spec_outs = {specs[0][1], specs[1][1]}
        if fams == {"h2h", "dc"}:
            mk_h2h = mk_a if mk_a.family == "h2h" else mk_b
            mk_dc = mk_b if mk_a.family == "h2h" else mk_a
            # On OT sports (icehockey/basketball/handball), bare `h2h` is OT-inclusive -> MUST be regtime/period!
            is_ot_sport = sport_norm in ("icehockey", "hockey", "basketball", "handball")
            period_ok = (
                (mk_h2h.period == mk_dc.period and not (is_ot_sport and mk_h2h.period == "match"))
                or (is_ot_sport and mk_h2h.period == "regtime" and mk_dc.period == "match")
            )
            if not period_ok or spec_outs not in ({"home", "X2"}, {"away", "1X"}, {"draw", "12"}):
                return ["non_exhaustive_market_partition"]
            return [] if out_pair == spec_outs else ["invalid_market_outcomes"]
        if fams == {"dnb", "dc"}:
            if mk_a.period != mk_b.period or spec_outs not in ({"home", "X2"}, {"away", "1X"}):
                return ["non_exhaustive_market_partition"]
            return [] if out_pair == spec_outs else ["invalid_market_outcomes"]
        # General 2-part axis coverage via canonical arbitrage.axis_dim / leg_interval / covers
        dims = [arbitrage.axis_dim(sport_norm, s[0]) for s in specs]
        if any(d is None for d in dims) or dims[0] != dims[1]:
            return ["non_exhaustive_market_partition"]
        ivs = [arbitrage.leg_interval(s[0], s[1]) for s in specs]
        if any(iv is None for iv in ivs) or not arbitrage.covers(ivs, count=(dims[0][0] == "count")):
            return ["non_exhaustive_market_partition"]
        return [] if out_pair == spec_outs else ["invalid_market_outcomes"]

    mk = markets.parse(market_raw)
    if mk.way == 0:
        return ["non_exhaustive_market_partition"]

    if mk.family == "h2h":
        if sport_norm in _SOCCER_SPORTS or mk.period in arbitrage._LEVEL:
            return ["three_way_market_not_exhaustive"]
        if sport_norm in _TWO_WAY_DRAW_FREE_SPORTS:
            for lg in (leg1, leg2):
                if isinstance(lg.semantics, Mapping) and _sem_norm_way(lg.semantics) == 3:
                    return ["three_way_market_not_exhaustive"]
            return [] if out_pair == {"home", "away"} else ["invalid_market_outcomes"]
        # Draw-capable sports (icehockey, basketball, handball, rugby, futsal, or unknown):
        # require BOTH legs to explicitly prove 2-way OT/moneyline semantics.
        if not (_leg_proves_two_way_ot(leg1) and _leg_proves_two_way_ot(leg2)):
            return ["three_way_market_not_exhaustive"]
        return [] if out_pair == {"home", "away"} else ["invalid_market_outcomes"]

    if mk.family == "totals":
        if not markets.is_half(mk.line):
            return ["non_half_line_not_exhaustive"]
        if swapped and mk.side:
            sd1 = _sem_norm_side(leg1.semantics) if isinstance(leg1.semantics, Mapping) else None
            sd2 = _sem_norm_side(leg2.semantics) if isinstance(leg2.semantics, Mapping) else None
            if not (sd1 in ("home", "away") and sd2 in ("home", "away") and sd1 != sd2):
                return ["swapped_team_side_mismatch"]
        return [] if out_pair == {"over", "under"} else ["invalid_market_outcomes"]

    if mk.family == "ah":
        if not markets.is_half(mk.line):
            return ["non_half_line_not_exhaustive"]
        if swapped and mk.line:
            d1 = _sem_norm_line(leg1.semantics) if isinstance(leg1.semantics, Mapping) else None
            d2 = _sem_norm_line(leg2.semantics) if isinstance(leg2.semantics, Mapping) else None
            mk_d = Decimal(str(mk.line))
            o2_raw = _canonicalize_outcome(leg2.outcome)
            if (
                d1 is None
                or d2 is None
                or (d1 + d2) != 0
                or abs(d1) != abs(mk_d)
                or (o1_canon == "home" and d1 != mk_d)
                or (o2_raw == "home" and d2 != -mk_d)
            ):
                return ["swapped_handicap_sign_unverified"]
        return [] if out_pair == {"home", "away"} else ["invalid_market_outcomes"]

    if mk.family == "btts":
        return [] if out_pair == {"yes", "no"} else ["invalid_market_outcomes"]

    if mk.family == "oddeven":
        if swapped and mk.side:
            sd1 = _sem_norm_side(leg1.semantics) if isinstance(leg1.semantics, Mapping) else None
            sd2 = _sem_norm_side(leg2.semantics) if isinstance(leg2.semantics, Mapping) else None
            if not (sd1 in ("home", "away") and sd2 in ("home", "away") and sd1 != sd2):
                return ["swapped_team_side_mismatch"]
        return [] if out_pair == {"odd", "even"} else ["invalid_market_outcomes"]

    if mk.family == "eh":
        return ["three_way_market_not_exhaustive"]

    # Standalone dc, dnb, combo (x:*), range, margin, etc. are NOT exhaustive 2-leg hedges
    return ["non_exhaustive_market_partition"]


class PilotGate:
    """Stateless deterministic pre-execution gate for R21 FortunaSK x NikeSK micro-pilot."""

    @staticmethod
    def evaluate(
        opportunity: PilotOpportunity,
        *,
        allow_unverified_pilot: bool,
        max_stake_eur: int,
        now_ts: float,
        active_hours_allowed: bool | None = None,
        dry_run: bool = False,
        dry_run_telegram_parity: bool = False,
        dry_run_all_matched: bool = False,
        live_bp: int | None = None,
        net_terms: dict | None = None,
        pilot_v2: bool = False,
        tariff: PilotTariff | None = None,
        tariff_policy: dict | None = None,
    ) -> PilotGateDecision:
        if pilot_v2 and (dry_run_telegram_parity or dry_run_all_matched or net_terms is not None):
            raise ValueError("pilot_policy_mismatch")
        if dry_run_telegram_parity and not dry_run:
            raise ValueError("dry_run_telegram_parity requires dry_run=True")
        if dry_run_all_matched and not dry_run:
            raise ValueError("dry_run_all_matched requires dry_run=True")
        dry_relaxed = bool(dry_run_telegram_parity or dry_run_all_matched)
        now = require_finite_ts(now_ts, "now_ts")
        if isinstance(max_stake_eur, bool) or not isinstance(max_stake_eur, int):
            raise TypeError("max_stake_eur must be a strict int")
        if active_hours_allowed is False:
            return PilotGateDecision(
                allowed=False,
                blocks=(PILOT_ACTIVE_HOURS_SKIP_REASON,),
                warnings=(),
                unverified_pilot_override=False,
                unverified_override_reasons=(),
            )
        blocks: list[str] = []
        warnings: list[str] = []
        override_reasons: list[str] = []
        live_would_skip: list[str] = []

        if len(opportunity.legs) != 2:
            return PilotGateDecision(
                allowed=False,
                blocks=("pilot_two_leg_only",),
                warnings=(),
                unverified_pilot_override=False,
                unverified_override_reasons=(),
            )

        # Canonicalize before checking mode-specific pairs
        canon_books: list[str] = []
        for lg in opportunity.legs:
            try:
                canon_books.append(canonical_bookmaker(lg.bookmaker))
            except Exception:
                canon_books.append("")
        pair = pilot_pair(canon_books, dry_run=dry_run)
        if pair is None:
            return PilotGateDecision(
                allowed=False,
                blocks=("pilot_pair_not_allowed",),
                warnings=(),
                unverified_pilot_override=False,
                unverified_override_reasons=(),
            )

        dry_only = dry_run and not pilot_v2 and is_dry_only_pair(pair)
        # Deterministic R16 storno-first ordering (dry-only pairs without verified storno still proceed in DRY-RUN)
        try:
            if dry_run and not pilot_v2:
                ordered = select_leg_order(opportunity.legs, require_verified_leg1=not dry_only)
                leg1, leg2 = (item.leg for item in ordered)
            else:
                leg1, leg2 = plan_live_legs(opportunity.legs, now_ts=now)
        except (TypeError, ValueError):
            # Preserve the specific event/identity blocks for audit even when protection fails.
            blocks.append("leg1_storno_unavailable")
            leg1, leg2 = opportunity.legs
            if canonical_bookmaker(leg1.bookmaker) != pair[0]:
                leg1, leg2 = leg2, leg1

        if dry_run and not pilot_v2 and (canonical_bookmaker(leg1.bookmaker), canonical_bookmaker(leg2.bookmaker)) != pair:
            if dry_only:
                leg1, leg2 = leg2, leg1
            else:
                blocks.append("pilot_leg_order_mismatch")

        # PREMATCH, start time, availability, currency, exact native IDs
        if opportunity.is_live or leg1.is_live or leg2.is_live:
            blocks.append("live_not_allowed")

        for idx, lg in enumerate((leg1, leg2), start=1):
            if lg.currency != "EUR":
                blocks.append(f"leg{idx}_non_eur_currency")
            if lg.status != "open":
                blocks.append(f"leg{idx}_selection_unavailable")
            if not (lg.fixture.strip() and lg.market_id.strip() and lg.selection_id.strip() and lg.outcome.strip()):
                blocks.append(f"leg{idx}_missing_native_ids")
            if pilot_v2 and lg.observed_at is not None and (
                    type(lg.observed_at) not in (int, float) or not 0 < lg.observed_at <= now):
                blocks.append(f"leg{idx}_invalid_observed_at")
            if lg.confirmed_at is None:
                if not pilot_v2 or lg.observed_at is None:
                    blocks.append(f"leg{idx}_missing_confirmed_at")
            elif isinstance(lg.confirmed_at, bool) or not isinstance(lg.confirmed_at, (int, float)) or not math.isfinite(float(lg.confirmed_at)):
                blocks.append(f"leg{idx}_invalid_confirmed_at")
            ev_start = lg.event_start_at if lg.event_start_at is not None else opportunity.event_start_at
            if ev_start is not None:
                if isinstance(ev_start, bool) or not isinstance(ev_start, (int, float)) or not math.isfinite(float(ev_start)):
                    blocks.append("invalid_event_start")
                elif now >= float(ev_start):
                    blocks.append("event_already_started")
                elif not pilot_v2 and (float(ev_start) - now) < PILOT_PRE_KICKOFF_GUARD_SEC:
                    if PILOT_KICKOFF_TOO_CLOSE_SKIP_REASON not in blocks:
                        blocks.append(PILOT_KICKOFF_TOO_CLOSE_SKIP_REASON)
            if isinstance(lg.price, float) or parse_price_fraction(lg.price) is None:
                blocks.append(f"leg{idx}_invalid_price")

        if not dry_only and not (leg1.storno_verified and leg1.storno_activated) and "leg1_storno_unavailable" not in blocks:
            blocks.append("leg1_storno_unavailable")

        # ------------------------------------------------------------------
        # HARD-BLOCK #1: Identity conflict / mismatch / blocked / expiry / missing teams (NEVER overridable!)
        # ------------------------------------------------------------------
        id_status = (opportunity.identity_status or "").strip().lower()
        if opportunity.identity_conflict:
            blocks.append("identity_conflict")
        if (
            id_status in _INCOMPATIBLE_IDENTITY_STATUSES
            or opportunity.extra.get("identity_blocked") is True
            or opportunity.extra.get("operator_blocked") is True
            or opportunity.extra.get("identity_mismatch") is True
        ):
            blocks.append("identity_mismatch")
        if id_status == "expired":
            blocks.append("identity_expired")
        elif opportunity.identity_valid_until is not None:
            vu = opportunity.identity_valid_until
            if isinstance(vu, bool) or not isinstance(vu, (int, float)) or not math.isfinite(float(vu)):
                blocks.append("identity_expired")
            elif float(vu) <= now:
                blocks.append("identity_expired")

        # Per-leg sport / start-time / esport-game / team-identity cross-checks
        sport_norm = opportunity.sport.strip().lower()
        s1 = leg1.sport.strip().lower()
        s2 = leg2.sport.strip().lower()
        if (s1 and s2 and s1 != s2) or (sport_norm and s1 and s1 != sport_norm) or (sport_norm and s2 and s2 != sport_norm):
            blocks.append("event_sport_mismatch")

        if leg1.event_start_at is not None and leg2.event_start_at is not None:
            s1_ok = not isinstance(leg1.event_start_at, bool) and isinstance(leg1.event_start_at, (int, float)) and math.isfinite(float(leg1.event_start_at))
            s2_ok = not isinstance(leg2.event_start_at, bool) and isinstance(leg2.event_start_at, (int, float)) and math.isfinite(float(leg2.event_start_at))
            if not (s1_ok and s2_ok) or abs(float(leg1.event_start_at) - float(leg2.event_start_at)) > _START_TIME_TOLERANCE_SEC:
                blocks.append("event_start_mismatch")

        if sport_norm == "esports":
            g1 = identity.esport_game(leg1.league or opportunity.competition, dict(leg1.extra))
            g2 = identity.esport_game(leg2.league or opportunity.competition, dict(leg2.extra))
            if g1 and g2 and g1 != g2:
                blocks.append("identity_esport_game_mismatch")

        teams_swapped = False
        teams1 = _extract_leg_teams(leg1)
        teams2 = _extract_leg_teams(leg2)
        if teams1 is None or teams2 is None:
            # P0-4: Both legs MUST carry non-blank team names (home/away or parseable event_name)
            blocks.append("identity_missing_leg_teams")
        else:
            ok_teams, teams_swapped, team_err = _teams_compatible_pair(
                teams1[0],
                teams1[1],
                teams2[0],
                teams2[1],
                sport=sport_norm or "soccer",
                league_left=leg1.league or opportunity.competition,
                league_right=leg2.league or opportunity.competition,
            )
            if not ok_teams and team_err:
                if dry_relaxed and team_err == "identity_team_mismatch":
                    live_would_skip.append("identity_team_mismatch")
                else:
                    blocks.append(team_err)
            if (
                (ok_teams or (dry_relaxed and team_err == "identity_team_mismatch"))
                and opportunity.home.strip()
                and opportunity.away.strip()
            ):
                ok_hdr, first_swapped, hdr_err = _teams_compatible_pair(
                    opportunity.home.strip(),
                    opportunity.away.strip(),
                    teams1[0],
                    teams1[1],
                    sport=sport_norm or "soccer",
                    league_left=opportunity.competition,
                    league_right=leg1.league or opportunity.competition,
                )
                if pilot_v2 and ok_hdr and ok_teams:
                    # Check each native order against the canonical header,
                    # independently of which bookmaker was put first for storno.
                    ok_second, second_swapped, _ = _teams_compatible_pair(
                        opportunity.home.strip(), opportunity.away.strip(), *teams2,
                        sport=sport_norm or "soccer", league_left=opportunity.competition,
                        league_right=leg2.league or opportunity.competition)
                    if (not ok_second or (first_swapped != second_swapped) != teams_swapped
                            or leg1.native_orientation != ("swapped" if first_swapped else "same")
                            or leg2.native_orientation != ("swapped" if second_swapped else "same")):
                        blocks.append("identity_ambiguous_orientation")
                if not ok_hdr and hdr_err:
                    if dry_relaxed and hdr_err == "identity_team_mismatch":
                        live_would_skip.append("identity_team_mismatch")
                    else:
                        blocks.append(hdr_err)

        # ------------------------------------------------------------------
        # HARD-BLOCK #2: Swapped-orientation outcome check & Exhaustive 2-way partition (P0-1 & P0-3)
        # ------------------------------------------------------------------
        o1_canon = _canonicalize_outcome(leg1.outcome)
        o2_canon = _canonicalize_outcome(leg2.outcome)
        o2_aligned = _ORIENTED_SWAP.get(o2_canon, o2_canon) if teams_swapped else o2_canon
        dry_cross_line_ok = (
            dry_run_telegram_parity
            and "~" in opportunity.market
            and not _has_raw_incompatible_settlement(opportunity)
            and not _semantics_conflict(
                opportunity, leg1, leg2, swapped=teams_swapped, allow_cross_line_diff=True
            )
        )
        # Version 2 uses the scanner's partition (including cross-market hedges)
        # in pilot_settlement.risks below. It never uses the diagnostic fallback.
        mkt_blocks = () if pilot_v2 else _validate_exhaustive_two_way_market(
            opportunity,
            leg1,
            leg2,
            o1_canon,
            o2_aligned,
            swapped=teams_swapped,
        )
        if (
            ((dry_run_all_matched and "~" in opportunity.market) or dry_cross_line_ok)
            and "same_outcome_not_hedge" not in mkt_blocks
            and "three_way_market_not_exhaustive" not in mkt_blocks
        ):
            for mb in mkt_blocks:
                if mb == "non_exhaustive_market_partition":
                    live_would_skip.append(mb)
                else:
                    blocks.append(mb)
        else:
            blocks.extend(mkt_blocks)

        # ------------------------------------------------------------------
        # HARD-BLOCK #3: Known INCOMPATIBLE settlement (NEVER overridable in LIVE! P0-2)
        # ------------------------------------------------------------------
        if not pilot_v2 and _check_known_incompatible_settlement(opportunity, leg1, leg2, swapped=teams_swapped):
            if dry_run_all_matched:
                live_would_skip.append("settlement_incompatible")
                warnings.append("settlement_incompatible")
            elif (
                dry_cross_line_ok
                and not _check_known_incompatible_settlement(
                    opportunity,
                    leg1,
                    leg2,
                    swapped=teams_swapped,
                    allow_cross_line_diff=True,
                )
            ):
                live_would_skip.append("settlement_incompatible")
            else:
                blocks.append("settlement_incompatible")

        # ------------------------------------------------------------------
        # R21.4 Diagnostic / provisional identity override under allow_unverified_pilot=True
        # (ONLY when ZERO hard identity blocks triggered: no conflict, mismatch, blocked/rejected,
        # expiry, sport/start/esport mismatch, blank teams, or team/squad/suffix collision!)
        # Upstream Scanner/Inspector identity classification is NEVER mutated or falsified.
        # ------------------------------------------------------------------
        identity_valid_until_ok = (
            opportunity.identity_valid_until is None
            or (
                not isinstance(opportunity.identity_valid_until, bool)
                and isinstance(opportunity.identity_valid_until, (int, float))
                and math.isfinite(float(opportunity.identity_valid_until))
                and float(opportunity.identity_valid_until) > now
            )
        )
        identity_hard_blocked = any(
            b in blocks
            for b in (
                "identity_conflict",
                "identity_mismatch",
                "identity_expired",
                "identity_missing_leg_teams",
                "identity_team_mismatch",
                "identity_squad_class_mismatch",
                "identity_team_suffix_mismatch",
                "identity_participant_kind_mismatch",
                "identity_ambiguous_orientation",
                "identity_esport_game_mismatch",
                "event_sport_mismatch",
                "event_start_mismatch",
            )
        )
        identity_verified_clean = (
            opportunity.identity_verified is True
            and not opportunity.identity_conflict
            and id_status in ("verified", "")
            and identity_valid_until_ok
        )
        diagnostic_identity_override = False
        if pilot_v2:
            score = opportunity.extra.get("identity_score")
            if type(score) not in (int, float) or not 60 <= score <= 100:
                blocks.append("identity_score_invalid")
            if not identity_verified_clean:
                warnings.append("identity_unverified")
        elif not identity_verified_clean and not identity_hard_blocked:
            if id_status in _UNVERIFIED_IDENTITY_STATUSES:
                if allow_unverified_pilot and dry_run:
                    diagnostic_identity_override = True
                    override_reasons.append("diagnostic_identity")
                    warnings.append("diagnostic_identity_override_active")
                elif dry_relaxed:
                    live_would_skip.append("identity_unverified")
                    diagnostic_identity_override = True
                    override_reasons.append("diagnostic_identity")
                    warnings.append("diagnostic_identity_override_active")
                else:
                    blocks.append("identity_unverified")
            else:
                blocks.append("identity_mismatch")

        # ------------------------------------------------------------------
        # Unverified settlement pilot override evaluation
        # (governs settlement ONLY, and ONLY when NOT incompatible)
        # ------------------------------------------------------------------
        completed_signals: list[str] = []
        for raw_sig in (
            opportunity.settlement_completed,
            opportunity.settlement,
            opportunity.settlement_tiers.get("completed") if isinstance(opportunity.settlement_tiers, Mapping) else None,
            opportunity.event.get("settlement_completed") if isinstance(opportunity.event, Mapping) else None,
            opportunity.event.get("settlement") if isinstance(opportunity.event, Mapping) else None,
            (
                opportunity.event.get("settlement_tiers").get("completed")
                if isinstance(opportunity.event, Mapping) and isinstance(opportunity.event.get("settlement_tiers"), Mapping)
                else None
            ),
        ):
            if raw_sig is not None:
                sval = str(raw_sig).strip().lower()
                if sval:
                    completed_signals.append(sval)
        ss_norm = opportunity.settlement_status.strip().lower() if isinstance(opportunity.settlement_status, str) else None

        settlement_verified = (
            (opportunity.settlement_completed == settlement.VERIFIED if opportunity.settlement_tiers is None
             else isinstance(opportunity.settlement_tiers, Mapping)
             and opportunity.settlement_tiers.get("completed") == settlement.VERIFIED)
            and all(sig == settlement.VERIFIED for sig in completed_signals)
            and (ss_norm in (None, "verified", "compatible"))
        )

        if pilot_v2 and not settlement_verified:
            warnings.append("settlement_unverified")
        elif not settlement_verified and "settlement_incompatible" not in blocks:
            if allow_unverified_pilot and dry_run:
                override_reasons.append("settlement_unverified")
            elif dry_relaxed:
                live_would_skip.append("settlement_unverified")
                override_reasons.append("settlement_unverified")
            else:
                blocks.append("settlement_unverified")

        unverified_override = bool(override_reasons) and dry_run and (allow_unverified_pilot or dry_relaxed)
        if unverified_override:
            warnings.append("unverified_pilot_override_active")

        # ------------------------------------------------------------------
        # LIVE uses the smaller book cap; DRY retains the original 15 EUR solver.
        # ------------------------------------------------------------------
        s1_c = s2_c = 0
        w_cents: int | None = None
        roi_dec: Decimal | None = None
        eff_roi_frac: Fraction | None = None
        if not any(b.endswith("_invalid_price") for b in blocks):
            f1 = parse_price_fraction(leg1.price)
            f2 = parse_price_fraction(leg2.price)
            implied_roi_frac: Fraction | None = None
            if f1 is not None and f2 is not None:
                inv_sum = Fraction(1, 1) / f1 + Fraction(1, 1) / f2
                if inv_sum > 0:
                    implied_roi_frac = (Fraction(1, 1) / inv_sum - Fraction(1, 1)) * 100
            if pilot_v2:
                try:
                    if dry_run:
                        solved = live.allocation(leg1.price, leg2.price, min(max_stake_eur, 25),
                                                 max(live_bp or 100, 100), 24, 24)
                    elif tariff is not None and tariff_policy is not None:
                        solved = tariff.allocate(leg1.price, leg2.price, tariff_policy)
                    else:
                        blocks.append("fees_unknown")
                        solved = None
                except live.NetVeto as exc:
                    blocks.append(exc.reason_code)
                    solved = None
            elif net_terms is not None:
                try:
                    solved = live.net_allocation(leg1.price, leg2.price, max_stake_eur, live_bp, **net_terms)
                except live.NetVeto as exc:
                    blocks.append(exc.reason_code)
                    solved = None
            elif live_bp is not None:
                solved = live.allocation(leg1.price, leg2.price, max_stake_eur, live_bp)
            else:
                solved = solve_whole_euro_pilot_stakes(leg1.price, leg2.price,
                    max_stake_eur=min(int(max_stake_eur), PILOT_HARD_MAX_STAKE_EUR))
            if solved is None:
                if dry_run_all_matched:
                    rehearsal = solve_dry_run_diagnostic_floor_stakes(
                        leg1.price,
                        leg2.price,
                        max_stake_eur=min(int(max_stake_eur), PILOT_HARD_MAX_STAKE_EUR),
                        target_total_eur=5,
                    )
                elif dry_run_telegram_parity:
                    rehearsal = solve_dry_run_rehearsal_stakes(
                        leg1.price,
                        leg2.price,
                        max_stake_eur=min(int(max_stake_eur), PILOT_HARD_MAX_STAKE_EUR),
                    )
                else:
                    rehearsal = None
                if rehearsal is not None:
                    s1_c, s2_c, w_cents, roi_dec = rehearsal
                    live_would_skip.append("no_profitable_whole_euro_allocation")
                    eff_roi_frac = implied_roi_frac
                else:
                    blocks.append("post_rounding_roi_below_floor" if live_bp else "no_profitable_whole_euro_allocation")
                    eff_roi_frac = implied_roi_frac
            else:
                s1_c, s2_c, w_cents, roi_dec = solved
                act_frac = actual_roi_fraction(s1_c, f1, s2_c, f2) if (f1 is not None and f2 is not None) else None
                roi_cands = [x for x in (implied_roi_frac, act_frac) if x is not None]
                eff_roi_frac = max(roi_cands) if roi_cands else None

        # ------------------------------------------------------------------
        # Exact publication freshness policy inside PilotGate (P1-1)
        # <= 30s normal; <= 15s for ROI >= 10%; <= 15s + post-detection for ROI >= 20%
        # ------------------------------------------------------------------
        if eff_roi_frac is not None and eff_roi_frac >= _FRESHNESS_HIGH_ROI_RECONFIRM_PCT:
            d_age_limit = _FRESHNESS_HIGH_ROI_RECONFIRM_AGE_SEC
            needs_post_detect = True
        elif eff_roi_frac is not None and eff_roi_frac >= _FRESHNESS_HIGH_PROFIT_PCT:
            d_age_limit = _FRESHNESS_HIGH_PROFIT_AGE_SEC
            needs_post_detect = False
        else:
            d_age_limit = _FRESHNESS_MAX_AGE_SEC
            needs_post_detect = False

        d_now = Decimal(str(now))
        d_det: Decimal | None = None
        if opportunity.detected_at is not None and not isinstance(opportunity.detected_at, bool):
            if isinstance(opportunity.detected_at, (int, float)) and math.isfinite(float(opportunity.detected_at)):
                d_det = Decimal(str(float(opportunity.detected_at)))

        for lg in (leg1, leg2):
            if (
                lg.confirmed_at is None
                or isinstance(lg.confirmed_at, bool)
                or not isinstance(lg.confirmed_at, (int, float))
                or not math.isfinite(float(lg.confirmed_at))
            ):
                continue
            d_conf = Decimal(str(float(lg.confirmed_at)))
            d_delta = d_now - d_conf
            if d_delta < -_FRESHNESS_CLOCK_AHEAD_SEC:
                blocks.append("freshness_clock_ahead")
                continue
            d_age = d_delta if d_delta > 0 else Decimal(0)
            if pilot_v2:
                continue
            if d_age > d_age_limit:
                stale_code = (
                    "freshness_stale_high_roi"
                    if needs_post_detect
                    else ("freshness_stale_high_profit" if d_age_limit < _FRESHNESS_MAX_AGE_SEC else "freshness_stale")
                )
                blocks.append(stale_code)
            if needs_post_detect and (d_det is None or d_conf <= d_det):
                blocks.append("freshness_reconfirmation_required")

        if not dry_run or pilot_v2:
            plan = pilot_settlement.build_plan(opportunity, (leg1, leg2), (s1_c, s2_c), pilot_v2=pilot_v2)
            blocks.extend(pilot_settlement.risks(plan))
            if pilot_v2 and not blocks:
                warnings.extend(pilot_settlement.warnings(plan))
        uniq_blocks = tuple(dict.fromkeys(blocks))
        return PilotGateDecision(
            allowed=len(uniq_blocks) == 0,
            blocks=uniq_blocks,
            warnings=tuple(dict.fromkeys(warnings)),
            unverified_pilot_override=unverified_override,
            unverified_override_reasons=tuple(dict.fromkeys(override_reasons)),
            diagnostic_identity_override=diagnostic_identity_override,
            leg1=leg1,
            leg2=leg2,
            leg1_stake_cents=s1_c,
            leg2_stake_cents=s2_c,
            worst_net_cents=w_cents,
            actual_roi_pct=roi_dec,
            live_would_skip_reasons=tuple(dict.fromkeys(live_would_skip)),
        )


# ---------------------------------------------------------------------------
# Helpers for BetTracker v2 & Telegram Bridge Calls
# ---------------------------------------------------------------------------

def _sec_to_us(ts: float, *, max_ts: float | None = None) -> int:
    eff = float(ts) if max_ts is None else min(float(ts), float(max_ts))
    return max(1, int(math.floor(eff * 1_000_000)))


def plan_live_legs(legs, *, now_ts: float) -> tuple[PilotLegInput, PilotLegInput]:
    """Plan protection independently of execution permission. The pilot pair gate stays separate."""
    now = require_finite_ts(now_ts, "now_ts")
    if len(legs) != 2 or any(leg.is_live is not False for leg in legs):
        raise ValueError("invalid_live_pair")
    books = {canonical_bookmaker(leg.bookmaker) for leg in legs}
    if len(books) != 2 or not all(permits_leg(book, first=False) for book in books):
        raise ValueError("invalid_live_pair")
    for leg in legs:
        if leg.event_start_at is not None and require_finite_ts(leg.event_start_at, "event_start_at") <= now:
            raise ValueError("event_already_started")
    ordered = select_leg_order(legs, require_verified_leg1=True)
    for i, item in enumerate(ordered):
        leg = item.leg
        if (not permits_leg(item.canonical_bookmaker, first=True)
                or leg.storno_verified is not True or leg.storno_activated is not True):
            continue
        sw = evaluate_storno_window(item.canonical_bookmaker, now, now, event_start_at=leg.event_start_at,
                                    storno_activated=True, ticket_deadline_at=leg.ticket_storno_deadline_at)
        if sw.eligible and sw.remaining_sec and sw.remaining_sec > 0:
            return leg, ordered[1 - i].leg
    raise ValueError("leg1_storno_unavailable")


def _resolve_leg1_storno_deadline(
    bookmaker: str,
    accepted_at: float,
    *,
    event_start_at: float | None = None,
    ticket_deadline_at: float | None = None,
    prior_deadline_at: float | None = None,
    storno_activated: bool | None = None,
) -> float | None:
    """Compute effective Leg 1 storno deadline without TypeError on conditional (`None`) windows."""
    canon = canonical_bookmaker(bookmaker)
    cap = LIVE_CAPABILITIES.get(canon)
    if cap is None or not cap.online_cancel_supported:
        return None
    # Resolve missing ticket terms before applying a plan/preparation bound.
    if cap.cancel_conditional and ticket_deadline_at is None:
        if storno_activated is not True or not evaluate_storno_window(
                canon, accepted_at, accepted_at, event_start_at=event_start_at, storno_activated=True).eligible:
            return None
        ticket_deadline_at = _conditional_deadline(canon, accepted_at)
    fixed = _deadline_after(accepted_at, cap.cancel_window_sec) if cap.cancel_window_sec is not None else None
    if fixed is None and ticket_deadline_at is None:
        return None
    limits = (fixed, ticket_deadline_at, prior_deadline_at, event_start_at)
    return min(require_finite_ts(t, "storno_limit") for t in limits if t is not None)


def _remaining_storno_sec(
    bookmaker: str,
    accepted_at: float | None,
    now_ts: float,
    *,
    event_start_at: float | None = None,
    ticket_deadline_at: float | None = None,
    storno_activated: bool | None = None,
) -> float | None:
    if accepted_at is None:
        return None
    canon = canonical_bookmaker(bookmaker)
    cap = LIVE_CAPABILITIES.get(canon)
    if cap is None or not cap.online_cancel_supported:
        return 0.0
    if cap.cancel_conditional and ticket_deadline_at is None and storno_activated is not True:
        return 0.0
    sw = evaluate_storno_window(
        canon,
        accepted_at,
        now_ts,
        event_start_at=event_start_at,
        storno_activated=storno_activated,
        ticket_deadline_at=ticket_deadline_at,
    )
    return sw.remaining_sec if sw.eligible else 0.0


def _remaining_minutes(rem_sec: float | None) -> float | None:
    if rem_sec is None:
        return None
    return round(max(0.0, float(rem_sec)) / 60.0, 2)


def _bt_field(res: Any, key: str) -> str | None:
    if res is None:
        return None
    if isinstance(res, Mapping):
        v = res.get(key)
    else:
        v = getattr(res, key, None)
    return str(v) if v else None


def _build_leg_fill_payload(
    *,
    attempt_id: str,
    bookmaker: str,
    ticket_id: str,
    stake_cents: int,
    odds: Decimal,
    accepted_at: float,
    submitted_at: float,
    max_ts: float,
    opp: PilotOpportunity,
    leg: PilotLegInput,
    unverified_override: bool,
    override_reasons: tuple[str, ...],
    capped: bool = False,
) -> dict[str, Any]:
    acc_eff = min(float(accepted_at), float(max_ts))
    sub_eff = min(float(submitted_at), acc_eff)
    return {
        "audit_attempt_id": attempt_id,
        "bookmaker": bookmaker,
        "ticket_id": ticket_id,
        "stake_cents": stake_cents,
        "odds": odds,
        "accepted_us": _sec_to_us(acc_eff),
        "submitted_us": _sec_to_us(sub_eff),
        "sport": opp.sport or leg.sport or "other",
        "home": opp.home or leg.home or "Home",
        "away": opp.away or leg.away or "Away",
        "canonical_market": opp.market or "unknown",
        "outcome": leg.outcome,
        "description": leg.selection_name or f"{opp.resolved_match_name()} {leg.outcome}",
        "unverified_pilot_override": unverified_override,
        "unverified_override_reasons": override_reasons,
        "fixture": leg.fixture,
        "market_id": leg.market_id,
        "selection_id": leg.selection_id,
        "market_name": leg.market_name or opp.market,
        "selection_name": leg.selection_name or leg.outcome,
        "event_name": leg.event_name or opp.resolved_match_name(),
        "event_id": opp.opportunity_id,
        "competition": opp.competition or leg.league or None,
        "start": leg.event_start_at if leg.event_start_at is not None else opp.event_start_at,
        "capped": capped,
    }


def _require_access_after_claim(access_stopped: Callable[[], bool]) -> None:
    # A local veto is not a provider receipt. Once claimed, preserve the
    # unresolved intent and use the existing uncertainty/HALT path.
    if access_stopped():
        raise PilotAdapterAnomalyError(PilotAnomalyCode.UNCERTAIN, "access_stop")


def _logged_in_warm_bookmakers(status: Mapping[str, Any], session_keeper: Any = None) -> list[str]:
    """Return canonical session bookmakers marked ``logged_in is True`` in deterministic order."""
    sessions = status.get("sessions") if isinstance(status, Mapping) else None
    if not isinstance(sessions, Mapping):
        return []
    stopped = getattr(session_keeper, "access_stopped", None)
    return [
        bk
        for bk in SESSION_BOOKMAKERS
        if isinstance(sessions.get(bk), Mapping) and sessions[bk].get("logged_in") is True
        and not sessions[bk].get("auto_login_hold") and not account_access_stopped(bk, stopped)
    ]


# ---------------------------------------------------------------------------
# PilotEngine — Core Micro-Pilot Orchestrator & Service Layer for pilot-api
# ---------------------------------------------------------------------------

class PilotEngine:
    """Core R21 2-leg micro-pilot execution engine & authenticated status/config service."""

    def __init__(
        self,
        store: PilotStore,
        journal: ExecutionJournal,
        audit_store: PilotAuditStore,
        *,
        fortuna_adapter: PilotBookmakerAdapter | Any | None = None,
        nike_adapter: PilotBookmakerAdapter | Any | None = None,
        pilot_guard_factory: Callable[[str], Any] | None = None,
        ledger_bridge: Any | None = None,
        telegram_notifier: Any | None = None,
        session_keeper: Any | None = None,
        exec_client: Any | None = None,
        kill_switch: KillSwitch | None = None,
        env: Mapping[str, str] | None = None,
        clock: Callable[[], float] | None = None,
        max_storno_proof_polls: int = 2,
        check_session_before_live: bool = True,
        recover_on_init: bool = True,
    ) -> None:
        self.store = store
        self.journal = journal
        self.audit_store = audit_store
        self._env = env
        self._clock = clock or time.time
        self._pilot_guard_factory = pilot_guard_factory
        self.session_keeper = session_keeper
        discovered_ec = exec_client
        if discovered_ec is None:
            discovered_ec = getattr(fortuna_adapter, "exec_client", None) or getattr(audit_store, "_client", None)
        self._exec_client = discovered_ec
        self._preflight_alert_sent_ts: float | None = None
        self.kill_switch = kill_switch if kill_switch is not None else KillSwitch()
        self.max_storno_proof_polls = max(0, int(max_storno_proof_polls))
        # Always verify live sessions actively via check_session_health() before Leg 1 submit
        # (protects against ~22-min idle session expiry on FortunaSK & NikeSK).
        self.check_session_before_live = True if check_session_before_live else True

        self.adapters: dict[str, PilotBookmakerAdapter] = {}
        if fortuna_adapter is not None:
            self.adapters[PILOT_LEG1_BOOKMAKER] = adapt_kwarg_adapter(
                fortuna_adapter,
                bookmaker=PILOT_LEG1_BOOKMAKER,
                clock=self._clock,
                pilot_guard_factory=pilot_guard_factory,
            )
        if nike_adapter is not None:
            self.adapters[PILOT_LEG2_BOOKMAKER] = adapt_kwarg_adapter(
                nike_adapter,
                bookmaker=PILOT_LEG2_BOOKMAKER,
                clock=self._clock,
                pilot_guard_factory=pilot_guard_factory,
            )

        if exec_client is not None:
            for bm in SESSION_BOOKMAKERS:
                if bm not in self.adapters:
                    self.adapters[bm] = UnixSocketBookmakerAdapter(bm, exec_client)

        self.ledger_bridge = ledger_bridge if ledger_bridge is not None else NullPilotLedgerBridge()
        self.telegram = telegram_notifier if telegram_notifier is not None else NullPilotTelegramNotifier()

        if recover_on_init:
            self.recover_on_startup()

    def _broker_bound(self, first, second) -> bool:
        """A direct adapter or a mixed audit/submit transport cannot attest local preflight."""
        return (self._exec_client is not None and isinstance(self.audit_store, UnixSocketExecAuditStore)
                and self.audit_store._client is self._exec_client
                and all(isinstance(a, UnixSocketBookmakerAdapter) and a.exec_client is self._exec_client
                        for a in (first, second)))

    def _micro_grant(self):
        if self._exec_client is None:
            raise PilotConflictError("financial_broker_required")
        return MicroGrant.read(self._exec_client)

    def _now(self, now_ts: float | None = None) -> float:
        return require_finite_ts(self._clock() if now_ts is None else now_ts, "now_ts")

    def recover_on_startup(self, *, now_ts: float | None = None) -> dict[str, Any]:
        """Recover any crashed in-flight journal executions & PilotStore attempts fail-closed."""
        now = self._now(now_ts)
        journal_recs = recover_all_inflight(self.journal, now_ts=now)
        store_recs = self.store.recover_crashed_in_flight(now_ts=now)
        halted_any = any(r.get("halted") for r in store_recs)
        for claim in self.store.pending_submits():
            if not halted_any:
                self.store.latch_halt(
                    code=PilotAnomalyCode.CRASH_RECOVERY_UNCERTAIN, reason="unresolved_submit",
                    attempt_id=claim["attempt_id"], now_ts=now, env=self._env,
                )
                halted_any = True
            try:
                if claim.get("binding"):
                    outcome = self.ledger_bridge.recover_submit(claim, journal=self.journal)
                else:
                    outcome = self.ledger_bridge.recover_submit(claim)
                self.store.resolve_submit(claim["attempt_id"], claim["phase"], outcome)
            except Exception as exc:
                # The durable pending amount blocks all further dispatch until BT is reconciled.
                log.error("Unresolved pilot submit: %s", type(exc).__name__)
        if journal_recs and not halted_any:
            # In-flight journal submission recovered to *_UNCERTAIN -> latch halt!
            eid = journal_recs[0].execution_id
            self.store.latch_halt(
                code=PilotAnomalyCode.CRASH_RECOVERY_UNCERTAIN,
                reason=f"Recovered crashed in-flight execution {eid} to {journal_recs[0].state.value}",
                attempt_id=eid.removeprefix("pilot-"),
                now_ts=now,
                env=self._env,
            )
            halted_any = True
        if halted_any:
            self._safe_notify(
                "notify_anomaly_stop",
                PilotAnomalyCode.CRASH_RECOVERY_UNCERTAIN.value,
                "Process restarted with in-flight LIVE attempt; circuit-breaker HALT latched (0 blind retries).",
            )
        return {
            "journal_recovered": len(journal_recs),
            "store_recovered": len(store_recs),
            "halted": halted_any,
        }

    # ------------------------------------------------------------------
    # Service Methods Exposed to pilot-api (surebet/inspector/pilot_routes.py)
    # ------------------------------------------------------------------

    def get_status(self, *, now_ts: float | None = None) -> dict[str, Any]:
        """Return exact ``surebet.pilot.status.v1`` dict."""
        now = self._now(now_ts)
        audit_cnt = self.audit_store.count_attempts()
        status = self.store.build_status(now_ts=now, env=self._env, recent_audit_count=audit_cnt,
                                         access_check=getattr(self.session_keeper, "access_stopped", None))
        status['enabled_books'] = list(live.enabled(self.store.live_policy()))
        status['enable_live_blockers'].extend(self.ledger_blockers())
        status['can_enable_live'] = not status['enable_live_blockers']
        return status

    def pilot_ready_pairs(self, health):
        """Intersect the broker's ordered pairs with local policy, logins and active accounts."""
        if (not isinstance(health, Mapping) or health.get("ok") is not True
                or health.get("halted") is not False or health.get("exec_broker_live_allowed") is not True):
            return ()
        pairs = live.pilot_pairs_from_wire(health.get("pilot_live_pairs"))
        if not pairs:
            return ()
        enabled = live.enabled(self.store.live_policy())
        sessions = self.store.get_all_sessions()
        stopped = getattr(self.session_keeper, "access_stopped", None)
        now = self._now()
        usable = {b for b in enabled if (s := sessions.get(b)) is not None
                  and s.logged_in and s.status == PilotSessionStatus.LOGGED_IN
                  and not (s.needs_attention or s.login_active or s.auto_login_hold)
                  and s.checked_at is not None and 0 <= now - s.checked_at <= self.store.max_session_age_sec
                  and (s.balance_minor or 0) >= 100 and not account_access_stopped(b, stopped)}
        return tuple(pair for pair in pairs if usable.issuperset(pair)
                     and self._broker_bound(*(self.adapters.get(b) for b in pair))
                     and not self.ledger_blockers(pair=pair))

    def ledger_blockers(self, *, pair=None):
        try:
            if self.store.has_unmapped_submits():
                return ['unmapped_exposure']
            books = live.enabled(self.store.live_policy())
            if self.store.get_config().pilot_policy == PILOT_POLICY_V2:
                if pair is not None:
                    return self.ledger_bridge.live_blockers(pair, require_reconciled=False)
                blockers = self.ledger_bridge.live_blockers(books, require_reconciled=False)
                if not blockers:
                    return []
                available = [b for b in books if not self.ledger_bridge.live_blockers((b,), require_reconciled=False)]
                return [] if any(live.valid_pair((a, b), "LIVE") for a in available for b in available) else blockers
            return self.ledger_bridge.live_blockers(books)
        except Exception:
            return ['ledger_unavailable']

    def sync_warm_pool(
        self,
        *,
        blocking: bool = False,
        now_ts: float | None = None,
    ) -> dict[str, Any] | None:
        """Synchronize exec-broker warm browser pool with current pilot config/halt/active-hours/VNC state."""
        ec = self._exec_client
        if ec is None or not callable(getattr(ec, "warm_sync", None)):
            return None
        now = self._now(now_ts)
        read_at = time.monotonic()  # Before the read: the broker orders halt states by it.
        st = self.store.build_status(now_ts=now, env=self._env, recent_audit_count=0)
        desired, reason = compute_desired_warm(st)
        logged_in_bks = _logged_in_warm_bookmakers(st, self.session_keeper)
        try:
            try:
                return ec.warm_sync(
                    desired,
                    reason=reason,
                    blocking=blocking,
                    logged_in_bookmakers=logged_in_bks,
                    halted=bool(st.get("halted")) or bool(self.store.get_config().halted),
                    halted_read_at=read_at,
                )
            except TypeError:
                try:
                    return ec.warm_sync(
                        desired, reason=reason, blocking=blocking, logged_in_bookmakers=logged_in_bks
                    )
                except TypeError:
                    return ec.warm_sync(desired, reason=reason, blocking=blocking)
        except Exception as exc:
            log.debug("warm_sync failed: %s", type(exc).__name__)
            return None

    def broker_dispatch_block_reason(self) -> str | None:
        """Advisory DRY-RUN dispatch pre-check: "single_flight_busy" / "cpu_psi_guard" or None.

        Read-only probe of the exec-broker health op; the broker remains the authority and
        re-checks both guards atomically at prepare time, so a failed probe never blocks dispatch.
        """
        ec = self._exec_client
        health_fn = getattr(ec, "health", None)
        if not callable(health_fn):
            return None
        try:
            health = health_fn(timeout_sec=2.5)
        except Exception:
            return None
        if not isinstance(health, Mapping) or health.get("ok") is not True:
            return None
        if health.get("halted"):
            # Broker still locked from a previous HALT.
            if self.store.get_config().halted:
                # Store agrees: stay locked and never send halted=False.
                return "pilot_halted"
            # Operator cleared the HALT in the store but the broker has not seen it
            # yet: push the durable state once (non-blocking), then defer this batch.
            try:
                self.sync_warm_pool()
            except Exception:
                pass
            return "pilot_halted"
        # health.active_bookmaker is only the first live warm slot, so it says nothing about work in progress.
        if health.get("active_attempt_id"):
            return "single_flight_busy"
        pool = health.get("warm_pool")
        if isinstance(pool, Mapping):
            browsers = pool.get("browsers")
            if isinstance(browsers, Mapping):
                for slot in browsers.values():
                    if isinstance(slot, Mapping) and slot.get("state") == "busy":
                        return "single_flight_busy"
        psi = health.get("cpu_psi_avg10")
        if (
            isinstance(psi, (int, float))
            and not isinstance(psi, bool)
            and math.isfinite(float(psi))
            and float(psi) >= PILOT_BROKER_MAX_CPU_PSI_AVG10
        ):
            return "cpu_psi_guard"
        return None

    def _trigger_warm_sync_async(
        self,
        desired: bool,
        reason: str,
        logged_in_bookmakers: list[str] | None = None,
        halted: bool | None = None,
    ) -> None:
        ec = self._exec_client
        if ec is None or not callable(getattr(ec, "warm_sync", None)):
            return
        bks = list(logged_in_bookmakers) if logged_in_bookmakers is not None else None

        def _run() -> None:
            # Re-read the durable halt state at send time: a sync computed before a
            # HALT must never arrive afterwards and unlock the broker.
            read_at = time.monotonic()
            want, why = bool(desired), str(reason)
            try:
                send_halted = bool(halted) or bool(self.store.get_config().halted)
                if want:  # A queued warm request must not restore a revoked session.
                    current = self.store.build_status(now_ts=self._now(), env=self._env, recent_audit_count=0)
                    want, why = compute_desired_warm(current)
                    if bks is not None:
                        eligible = _logged_in_warm_bookmakers(current, self.session_keeper)
                        bks[:] = [b for b in bks if b in eligible]
            except Exception as exc:
                log.warning("warm_sync state read failed, closing the pool: %s", type(exc).__name__)
                want, why, send_halted = False, "state_unreadable", True
            halt_kw: dict[str, Any] = {}
            if send_halted or halted is not None:
                halt_kw = {"halted": send_halted, "halted_read_at": read_at}
            try:
                if bks is not None:
                    try:
                        ec.warm_sync(
                            want,
                            reason=why,
                            blocking=False,
                            logged_in_bookmakers=bks,
                            **halt_kw,
                        )
                    except TypeError:
                        try:
                            ec.warm_sync(
                                want, reason=why, blocking=False, logged_in_bookmakers=bks
                            )
                        except TypeError:
                            ec.warm_sync(want, reason=why, blocking=False)
                else:
                    try:
                        ec.warm_sync(want, reason=why, blocking=False, **halt_kw)
                    except TypeError:
                        ec.warm_sync(want, reason=why, blocking=False)
            except Exception as exc:
                log.debug("async warm_sync failed: %s", type(exc).__name__)

        threading.Thread(target=_run, name="pilot-warm-sync", daemon=True).start()

    def update_config(
        self,
        patch: Mapping[str, Any],
        *,
        authorize: Callable[[], None] | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        """Validate & apply ``POST /api/pilot/config`` with double-auth hook."""
        now = self._now(now_ts)
        audit_cnt = self.audit_store.count_attempts()
        grant = None
        enable_policy = None
        candidates = ()
        if (patch.get('mode') == 'live' or patch.get('live_enabled') is True) and is_pilot_env_live_allowed(self._env):
            blockers = self.ledger_blockers()
            if blockers:
                raise PilotPreconditionError('precondition_failed', 'Ledger nie je pripravený', reasons=blockers)
            try:
                enable_policy = self.store.get_config().pilot_policy
                if enable_policy == PILOT_POLICY_V2:
                    # The UI status can be cached. Probe again here, before taking any writer lock.
                    try:
                        candidates = self.pilot_ready_pairs(self._exec_client.health())
                    except Exception:
                        candidates = ()
                    if not candidates:
                        raise PilotPreconditionError("precondition_failed", reasons=["insufficient_live_books"])
                else:
                    grant = self._micro_grant()
            except PilotConflictError as exc:
                raise PilotPreconditionError("precondition_failed", reasons=[exc.code]) from None
        from contextlib import nullcontext
        check_enabled = bool(grant) or enable_policy == PILOT_POLICY_V2
        with (self.ledger_bridge.submission_snapshot() if check_enabled else nullcontext()) as db:
            def check_finance():
                try:
                    if enable_policy == PILOT_POLICY_V2:
                        return check_pilot_enable_tx(self.ledger_bridge, db, self.store, candidates=candidates)
                    else:
                        self.ledger_bridge.check_enable_tx(db, self.store, grant)
                except Exception as exc:
                    code = exc.code if isinstance(exc, PilotConflictError) else "account_unverified"
                    raise PilotPreconditionError("precondition_failed", reasons=[code]) from None
            status = self.store.update_config(
                patch,
                authorize=authorize,
                now_ts=now,
                env=self._env,
                recent_audit_count=audit_cnt,
                access_check=getattr(self.session_keeper, "access_stopped", None),
                check_finance=check_finance if check_enabled else None,
                expected_pilot_policy=enable_policy,
            )
        desired, reason = compute_desired_warm(status)
        logged_in_bks = _logged_in_warm_bookmakers(status, self.session_keeper)
        self._trigger_warm_sync_async(
            desired, reason, logged_in_bookmakers=logged_in_bks, halted=bool(status.get("halted"))
        )
        return status

    def emergency_stop(
        self,
        reason: str | None = None,
        *,
        authorize: Callable[[], None] | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        """Immediately latch HALT, force live/dry_run OFF, and send urgent Telegram STOP alert."""
        now = self._now(now_ts)
        clean_reason = sanitize_pilot_text((reason or "operator_emergency_stop").strip())[:256]
        # A cosmetic count (potentially remote audit I/O) must not delay
        # STOP. The store can build this response from its local ledger.
        status = self.store.latch_halt(
            code=PilotAnomalyCode.OPERATOR_EMERGENCY_STOP,
            reason=clean_reason,
            preserve_existing_if_more_severe=True,
            authorize=authorize,
            now_ts=now,
            env=self._env,
        )
        # Non-blocking async teardown AFTER durable HALT commit so STOP never blocks on socket I/O!
        self._trigger_warm_sync_async(False, "pilot_halted", halted=True)
        self._safe_notify(
            "notify_anomaly_stop",
            PilotAnomalyCode.OPERATOR_EMERGENCY_STOP.value.upper(),
            clean_reason,
        )
        return status

    def force_pilot_off(self, reason: str, *, now_ts: float | None = None) -> None:
        """Force live_enabled=False and dry_run=False (e.g. on login-start or logout)."""
        self.store.force_pilot_off(reason, now_ts=self._now(now_ts))
        self._trigger_warm_sync_async(False, reason, halted=bool(self.store.get_config().halted))

    def update_session_state(
        self,
        bookmaker: str,
        session_snapshot: SessionHealthResult | Mapping[str, Any],
        *,
        now_ts: float | None = None,
        session_action_owner: str | None = None,
        observation: _SyncRead | None = None,
    ) -> dict[str, Any]:
        """Persist session snapshot; if live mode was armed and session dropped, latch HALT + alert."""
        now = self._now(now_ts)
        sess, halted = self.store.update_session_state(
            bookmaker, session_snapshot, now_ts=now, session_action_owner=session_action_owner,
            observation=observation,
        )
        if halted:
            cfg_now = self.store.get_config()
            anom = (
                cfg_now.halted_code
                or (
                    PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA.value
                    if sess.needs_attention
                    else PilotAnomalyCode.LOGGED_OUT.value
                )
            )
            self._safe_notify(
                "notify_anomaly_stop",
                anom,
                f"Session on {sess.bookmaker} dropped to {sess.status.value}: {sess.attention_reason or sess.detail}",
                bookmaker=sess.bookmaker,
            )
        return sess.to_api_dict()

    def list_audits(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        status: str = "all",
        mode: str = "all",
        date: str | None = None,
    ) -> dict[str, Any]:
        return self.audit_store.list_attempts(limit=limit, offset=offset, status=status, mode=mode, date=date)

    def get_audit_detail(self, attempt_id: str) -> dict[str, Any]:
        return self.audit_store.read_attempt(attempt_id)

    def read_audit_screenshot(self, attempt_id: str, filename: str) -> bytes:
        return self.audit_store.read_screenshot_bytes(attempt_id, filename)

    # ------------------------------------------------------------------
    # Safe Bridge Invocations (Never crash core safety latches)
    # ------------------------------------------------------------------

    def record_skip(self, **kwargs: Any) -> dict[str, Any]:
        """Persist a bounded FortunaSK × NikeSK candidate skip diagnostic."""
        return self.store.record_skip(**kwargs)

    def _refresh_session_from_prepare_meta(self, bookmaker: str, prep: PilotPrepareResult, now: float) -> None:
        meta = prep.metadata if isinstance(prep.metadata, Mapping) else None
        raw_sh = meta.get("session_health") if meta is not None else None
        if not isinstance(raw_sh, Mapping):
            return
        if (raw_sh.get("bookmaker", bookmaker) != bookmaker
                or _session_verdict(raw_sh)[0] != PilotSessionStatus.LOGGED_IN):
            return
        observed = session_observation_time(raw_sh, now, self.store.max_session_age_sec)
        if observed is None:
            return
        try:
            self.store.update_session_state(
                bookmaker,
                {
                    "status": "logged_in",
                    "logged_in": True,
                    "healthy": True,
                    "balance_minor": raw_sh.get("balance_minor"),
                    "currency": raw_sh.get("currency"),
                    "last_checked_at": observed,
                    "detail": "prepare_leg_verified",
                },
                now_ts=now,
            )
        except Exception:
            pass

    def _safe_notify(self, method: str, *args: Any, **kwargs: Any) -> None:
        fn = getattr(self.telegram, method, None)
        if not callable(fn):
            return
        try:
            fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            log.warning("Pilot Telegram %s failed: %s", method, type(exc).__name__)

    def _risk_block(self, opportunity_id, stakes, phase, grant=None):
        try:
            exposure = self.ledger_bridge.exposure_cents(require_active=tuple(stakes),
                **({"require_opening": False} if self.store.get_config().pilot_policy == PILOT_POLICY_V2 else {}))
            return self.store.submit_block(opportunity_id, exposure, stakes, phase=phase, grant=grant)
        except Exception as exc:
            if getattr(exc, "code", None) == "unresolved_submit":
                return "unresolved_submit"
            log.error("Pilot exposure unavailable: %s", type(exc).__name__)
            return "exposure_unavailable"

    def _safe_ledger(self, method: str, payload: Any) -> Any:
        fn = getattr(self.ledger_bridge, method, None)
        if not callable(fn):
            return None
        try:
            result = fn(payload)
            if result is not None:
                if method == "record_submit_uncertain":
                    self.store.resolve_submit(payload["audit_attempt_id"], payload["phase"], "AMBIGUOUS_SUBMIT")
                elif method in ("record_leg1_placed", "record_leg1_overfill", "record_arb_complete", "record_leg2_unhedged"):
                    phase = "LEG1" if method.startswith("record_leg1_") else "LEG2"
                    outcome = "PARTIAL_ACCEPT" if payload.get("capped") else "ACCEPTED"
                    self.store.resolve_submit(payload["audit_attempt_id"], phase, outcome)
            return result
        except Exception as exc:  # noqa: BLE001
            log.error("Pilot BetTracker %s failed: %s", method, type(exc).__name__)
            return None

    def _trigger_halt(
        self,
        *,
        code: PilotAnomalyCode,
        reason: str,
        now_ts: float,
        attempt_id: str | None = None,
        bookmaker: str | None = None,
        ticket_id: str | None = None,
        secondary_bookmaker: str | None = None,
        secondary_ticket_id: str | None = None,
        session_drop_bookmaker: str | None = None,
        match: str | None = None,
        remaining_storno_sec: float | None = None,
        notify_kind: str = "anomaly",  # "anomaly" | "storno_failed"
        storno_status: str = "FAILED",
        stake_cents: int | None = None,
    ) -> None:
        if attempt_id is not None:
            self.store.latch_attempt_halt(attempt_id, code=code, reason=reason, now_ts=now_ts)
        else:
            self.store.latch_halt(code=code, reason=reason, now_ts=now_ts, env=self._env)
        if code == PilotAnomalyCode.DRIVER_CONNECTION_LOST_REPEATED:
            # Only the DRY-RUN pre-submit repeat driver-loss halt may keep the pool (read-only
            # session checks); compute_desired_warm allowlists exactly this code. Every other
            # code closes the pool unconditionally: live_enabled=0 is NOT evidence, because any
            # HALT forces it to 0, including after LIVE.
            try:
                st = self.store.build_status(now_ts=now_ts, env=self._env, recent_audit_count=0)
                desired, warm_reason = compute_desired_warm(st)
            except Exception:
                desired, warm_reason = False, f"halt:{code.value}"
            self._trigger_warm_sync_async(bool(desired), str(warm_reason), halted=True)
        else:
            self._trigger_warm_sync_async(False, f"halt:{code.value}", halted=True)
        drop_bm = session_drop_bookmaker if session_drop_bookmaker is not None else bookmaker
        if drop_bm in live.enabled(self.store.live_policy()) and code in (
            PilotAnomalyCode.LOGGED_OUT,
            PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA,
            PilotAnomalyCode.ACCESS_DENIED_WAF,
        ):
            is_att = code != PilotAnomalyCode.LOGGED_OUT
            try:
                self.store.update_session_state(
                    drop_bm,
                    SessionHealthResult(
                        bookmaker=drop_bm,
                        status=PilotSessionStatus.NEEDS_ATTENTION if is_att else PilotSessionStatus.LOGGED_OUT,
                        logged_in=False,
                        checked_at=now_ts,
                        balance_minor=None,
                        needs_attention=is_att,
                        attention_reason=code.value if is_att else None,
                        anomaly_code=code,
                        detail=reason,
                    ),
                    now_ts=now_ts,
                )
            except Exception:
                pass
        rem_min = _remaining_minutes(remaining_storno_sec)
        if notify_kind == "storno_failed" and ticket_id and attempt_id:
            self._safe_notify(
                "notify_storno_failed",
                match or "?",
                ticket_id,
                rem_min,
                attempt_id,
                reason,
                status=storno_status,
                stake_cents=stake_cents,
            )
        else:
            notify_kw: dict[str, Any] = {
                "bookmaker": bookmaker,
                "ticket_id": ticket_id,
                "match": match,
                "audit_attempt_id": attempt_id,
                "remaining_storno_minutes": rem_min,
            }
            if secondary_bookmaker is not None or secondary_ticket_id is not None:
                notify_kw["secondary_bookmaker"] = secondary_bookmaker
                notify_kw["secondary_ticket_id"] = secondary_ticket_id
            self._safe_notify(
                "notify_anomaly_stop",
                code.value.upper(),
                reason,
                **notify_kw,
            )

    def _preflight_live_sessions(
        self, now: float, pair, *, page_proof: bool = False
    ) -> tuple[bool, PilotAnomalyCode, str | None, str, dict[str, int | PilotPageBalance | None]]:
        """Actively run read-only ``check_session_health()`` on BOTH FortunaSK & NikeSK before Leg 1 submit."""
        balances: dict[str, int | PilotPageBalance | None] = dict.fromkeys(pair)
        for bm in pair:
            if account_access_stopped(bm, getattr(self.session_keeper, "access_stopped", None)):
                return (False, PilotAnomalyCode.ACCESS_DENIED_WAF, bm, "access_stop", balances)
        for bm in pair:
            adapter = self.adapters.get(bm)
            if adapter is None:
                return (False, PilotAnomalyCode.UNHANDLED_EXCEPTION, bm, "missing_adapter", balances)
            stopped = getattr(self.session_keeper, "access_stopped", None)
            if account_access_stopped(bm, stopped):
                return (False, PilotAnomalyCode.ACCESS_DENIED_WAF, bm, "access_stop", balances)
            try:
                # This check precedes attempt reservation, and can exit without any session write.
                with self.store.session_io():
                    if self.store.session_action_active():
                        raise PilotDeferError("single_flight_busy")
                    self.store.begin_sync_read(bm)
                    health = adapter.check_session_health()
            except PilotConflictError as exc:
                raise PilotDeferError("single_flight_busy") from exc
            except PilotDeferError as exc:
                code = exc.code if exc.code in DEFER_BROKER_ERROR_CODES else session_reason_code(exc.code)
                raise PilotDeferError(code, code, os_errno=exc.os_errno) from None
            except PilotAdapterAnomalyError as exc:
                code = session_reason_code(exc.detail)
                self._persist_dropped_session(bm, exc.anomaly_code, code, now)
                return (False, exc.anomaly_code, bm, code, balances)
            except Exception:
                return (
                    False,
                    PilotAnomalyCode.UNHANDLED_EXCEPTION,
                    bm,
                    "session_unconfirmed",
                    balances,
                )
            if health.checked_at is not None and health.checked_at > now + 60.0:
                return (
                    False,
                    PilotAnomalyCode.UNHANDLED_EXCEPTION,
                    bm,
                    "invalid_timestamp",
                    balances,
                )
            if health.bookmaker != bm:
                return (False, PilotAnomalyCode.UNCERTAIN, bm, "wrong_bookmaker_reply", balances)
            verdict, anomaly, reason = _session_verdict(health)
            if (verdict != PilotSessionStatus.NEEDS_ATTENTION and health.checked_at is not None
                    and not now - self.store.max_session_age_sec <= health.checked_at <= now + 60.0):
                return False, PilotAnomalyCode.UNCERTAIN, bm, "stale_session_observation", balances
            if verdict == PilotSessionStatus.NEEDS_ATTENTION:
                health = replace(health, status=verdict, logged_in=False, balance_minor=None,
                                 needs_attention=True, attention_reason=reason, anomaly_code=anomaly)
            # Stamp authoritative probe timestamp so live preflight freshness is accurate
            fresh_health = SessionHealthResult(
                bookmaker=health.bookmaker,
                status=health.status,
                logged_in=health.logged_in,
                checked_at=health.checked_at if health.checked_at is not None else now,
                balance_minor=health.balance_minor if health.logged_in else None,
                currency=health.currency,
                needs_attention=health.needs_attention,
                attention_reason=health.attention_reason,
                gate=health.gate,
                anomaly_code=health.anomaly_code,
                profile_exists=health.profile_exists,
                perms_ok=health.perms_ok,
                last_login_at=health.last_login_at,
                login_active=health.login_active,
                vnc_started_at=health.vnc_started_at,
                vnc_bind=health.vnc_bind,
                vnc_port=health.vnc_port,
                vnc_url=health.vnc_url,
                vnc_ssh_tunnel_cmd=health.vnc_ssh_tunnel_cmd,
                vnc_idle_timeout_sec=health.vnc_idle_timeout_sec,
                detail=session_reason_code(health.detail) if health.detail else "",
            )
            # Layer B pre-execution hook: if clean logged_out & auto_relogin_enabled & not in cooldown,
            # attempt strictly 1 Chrome-autofill relogin BEFORE halting live pilot.
            if (
                self.session_keeper is not None
                and not fresh_health.logged_in
                and fresh_health.status == PilotSessionStatus.LOGGED_OUT
                and fresh_health.gate.value == "none"
                and not fresh_health.needs_attention
                and not fresh_health.login_active
                and fresh_health.anomaly_code in (PilotAnomalyCode.NONE, PilotAnomalyCode.LOGGED_OUT)
            ):
                recovered, tg_sent = self.session_keeper.attempt_preexec_relogin(bm, now_ts=now)
                if recovered is not None:
                    if tg_sent:
                        self._preflight_alert_sent_ts = now
                    if (recovered.bookmaker == bm and not recovered.login_active
                            and _session_verdict(recovered)[0] == PilotSessionStatus.LOGGED_IN):
                        balances[bm] = PilotPageBalance.from_session(recovered) if page_proof else recovered.balance_minor
                        continue
                    anom = (
                        PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA
                        if any(
                            tok in str(recovered.attention_reason or "").lower()
                            for tok in ("2fa", "captcha", "otp", "sms")
                        )
                        else (
                            PilotAnomalyCode.ACCESS_DENIED_WAF
                            if any(
                                tok in str(recovered.attention_reason or "").lower()
                                for tok in ("waf", "403", "429", "cloudflare")
                            )
                            else PilotAnomalyCode.LOGGED_OUT
                        )
                    )
                    reason_tag = recovered.attention_reason or recovered.detail or recovered.status.value
                    return (False, anom, bm, session_reason_code(reason_tag), balances)

            self.store.update_session_state(bm, fresh_health, now_ts=now)
            # P1-6: strictly require clean LOGGED_IN session without attention/login_active/anomaly flags
            if (
                not fresh_health.logged_in
                or fresh_health.status != PilotSessionStatus.LOGGED_IN
                or fresh_health.needs_attention
                or fresh_health.login_active
                or fresh_health.anomaly_code != PilotAnomalyCode.NONE
            ):
                anom = (
                    fresh_health.anomaly_code
                    if fresh_health.anomaly_code != PilotAnomalyCode.NONE
                    else (
                        PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA
                        if fresh_health.needs_attention
                        else PilotAnomalyCode.LOGGED_OUT
                    )
                )
                reason_tag = (
                    "login_in_progress"
                    if fresh_health.login_active
                    else (fresh_health.attention_reason or fresh_health.detail or fresh_health.status.value)
                )
                return (False, anom, bm, session_reason_code(reason_tag), balances)
            balances[bm] = PilotPageBalance.from_session(fresh_health) if page_proof else fresh_health.balance_minor
        return (True, PilotAnomalyCode.NONE, None, "", balances)

    def _persist_dropped_session(self, bm: str, code: PilotAnomalyCode, detail: str, now: float) -> None:
        is_att = code != PilotAnomalyCode.LOGGED_OUT
        try:
            self.store.update_session_state(
                bm,
                SessionHealthResult(
                    bookmaker=bm,
                    status=PilotSessionStatus.NEEDS_ATTENTION if is_att else PilotSessionStatus.LOGGED_OUT,
                    logged_in=False,
                    checked_at=now,
                    balance_minor=None,
                    needs_attention=is_att,
                    attention_reason=code.value if is_att else None,
                    anomaly_code=code,
                    detail=detail,
                ),
                now_ts=now,
            )
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Main 2-Leg Execution Orchestration
    # ------------------------------------------------------------------

    def execute_opportunity(
        self,
        opportunity: PilotOpportunity,
        *,
        now_ts: float | None = None,
        record_active_hours_skip: bool = True,
        allow_single_dry_run_when_off: bool = False,
        expected_mode: str | None = None,
        dispatch_claim: Callable[..., bool] | None = None,
        dispatch_stopped: Callable[[], bool] | None = None,
    ) -> PilotAttemptResult:
        """Evaluate and execute one candidate opportunity in current pilot mode (DRY_RUN or LIVE)."""
        now = self._now(now_ts)
        match_name = opportunity.resolved_match_name()
        single_dry_when_off = allow_single_dry_run_when_off is True

        def _extract_roi_pct() -> float | None:
            raw_roi = opportunity.extra.get("profit") if isinstance(opportunity.extra, Mapping) else None
            if isinstance(raw_roi, (int, float)) and not isinstance(raw_roi, bool) and math.isfinite(float(raw_roi)):
                return float(raw_roi)
            return None

        def _record_outside_hours_skip(mode_str: str, detail_str: str) -> None:
            if not record_active_hours_skip:
                return
            try:
                self.store.record_skip(
                    opportunity_key=opportunity.opportunity_id,
                    match_name=match_name,
                    sport=opportunity.sport,
                    market=opportunity.market,
                    roi_pct=_extract_roi_pct(),
                    mode=mode_str,
                    reason_code=PILOT_ACTIVE_HOURS_SKIP_REASON,
                    reason_label_sk=PILOT_ACTIVE_HOURS_SKIP_LABEL_SK,
                    detail=detail_str,
                    skipped_at=now,
                )
            except Exception:
                pass

        # 0. Master kill-switch check
        ks_tripped, ks_reason = self.kill_switch.is_engaged(env=self._env)
        if ks_tripped:
            return PilotAttemptResult(
                attempt_id="",
                execution_id="",
                mode="DRY_RUN",
                status=PilotAttemptStatus.ABORTED,
                execution_state=None,
                allowed=False,
                blocks=("kill_switch_engaged",),
                reason=ks_reason,
            )

        # 1. Inspect durable config, env lock, sessions, and daily cap
        status_snap = self.get_status(now_ts=now)
        mode_enum = PilotMode(status_snap["mode"])
        if (expected_mode is not None and mode_enum in (PilotMode.DRY_RUN, PilotMode.LIVE)
                and mode_enum.value != expected_mode):
            return PilotAttemptResult(
                attempt_id="", execution_id="", mode=expected_mode.upper(),
                status=PilotAttemptStatus.ABORTED, execution_state=None, allowed=False,
                blocks=("mode_changed",), reason="Pilot mode changed during dispatch",
            )
        if mode_enum == PilotMode.HALTED:
            return PilotAttemptResult(
                attempt_id="",
                execution_id="",
                mode="LIVE" if status_snap["live_enabled"] else "DRY_RUN",
                status=PilotAttemptStatus.ABORTED,
                execution_state=None,
                allowed=False,
                blocks=("pilot_halted",),
                reason=str(status_snap.get("halted_reason") or "pilot_halted"),
            )
        if single_dry_when_off:
            if is_pilot_env_live_allowed(self._env):
                return PilotAttemptResult(
                    attempt_id="",
                    execution_id="",
                    mode="DRY_RUN",
                    status=PilotAttemptStatus.ABORTED,
                    execution_state=None,
                    allowed=False,
                    blocks=("single_dry_run_requires_hard_dry",),
                    halt_triggered=False,
                    reason="Single dry-run requires PHASE_B_LIVE_EXECUTION=0",
                )
            if status_snap["live_enabled"] or mode_enum == PilotMode.LIVE or self.store.get_config().live_enabled:
                return PilotAttemptResult(
                    attempt_id="",
                    execution_id="",
                    mode="DRY_RUN",
                    status=PilotAttemptStatus.ABORTED,
                    execution_state=None,
                    allowed=False,
                    blocks=("single_dry_run_blocked_in_live",),
                    halt_triggered=False,
                    reason="Single dry-run is blocked when live mode is enabled",
                )
            if mode_enum not in (PilotMode.OFF, PilotMode.DRY_RUN):
                return PilotAttemptResult(
                    attempt_id="",
                    execution_id="",
                    mode="DRY_RUN",
                    status=PilotAttemptStatus.ABORTED,
                    execution_state=None,
                    allowed=False,
                    blocks=("pilot_mode_off",),
                    reason=f"Single dry-run disallowed in mode {mode_enum.value}",
                )
            is_dry_run = True
            run_mode = "DRY_RUN"
        else:
            if mode_enum == PilotMode.OFF:
                return PilotAttemptResult(
                    attempt_id="",
                    execution_id="",
                    mode="DRY_RUN",
                    status=PilotAttemptStatus.ABORTED,
                    execution_state=None,
                    allowed=False,
                    blocks=("pilot_mode_off",),
                    reason="Pilot mode is off",
                )

            is_dry_run = mode_enum == PilotMode.DRY_RUN
            run_mode = "DRY_RUN" if is_dry_run else "LIVE"

        # 1.4. Durable DRY-RUN driver-loss cooldown: no new attempt row until it expires.
        if is_dry_run:
            drv_cooldown_rem = self.store.driver_connection_lost_cooldown_remaining(now_ts=now)
            if drv_cooldown_rem > 0:
                return PilotAttemptResult(
                    attempt_id="",
                    execution_id="",
                    mode=run_mode,
                    status=PilotAttemptStatus.ABORTED,
                    execution_state=None,
                    allowed=False,
                    blocks=("driver_connection_cooldown",),
                    halt_triggered=False,
                    reason=f"DRY-RUN driver cooldown {drv_cooldown_rem:.0f}s after driver_connection_lost",
                )

        # 1.5. Owner availability active-hours check at new-opportunity entry ONLY
        # (NEVER interrupts an already-started Leg 1 -> Leg 2 / storno flow).
        cfg = self.store.get_config()
        pilot_v2 = cfg.pilot_policy == PILOT_POLICY_V2
        if (cfg.pilot_policy not in (PILOT_POLICY_LEGACY, PILOT_POLICY_V2)
                or opportunity.extra.get("pilot_policy", PILOT_POLICY_LEGACY) != cfg.pilot_policy):
            return PilotAttemptResult(attempt_id="", execution_id="", mode=run_mode, allowed=False,
                status=PilotAttemptStatus.ABORTED, execution_state=None, blocks=("pilot_policy_changed",),
                reason="pilot_policy_changed")
        dry_24x7_bypass = (
            is_dry_run and not pilot_v2
            and not single_dry_when_off
            and not status_snap["master_env_live_allowed"]
            and not is_pilot_env_live_allowed(self._env)
            and not cfg.live_enabled
            and cfg.dry_run
        )
        outside_active_hours_bypassed = False
        active_hours = status_snap.get("active_hours")
        if (
            isinstance(active_hours, Mapping)
            and active_hours.get("enabled") is True
            and active_hours.get("in_window") is False
        ):
            if dry_24x7_bypass:
                outside_active_hours_bypassed = True
            else:
                win_lbl = str(active_hours.get("window_label") or "08:00 – 00:00")
                ah_detail = f"Mimo aktívnych hodín ({win_lbl} {PILOT_TIMEZONE})"
                _record_outside_hours_skip(run_mode, ah_detail)
                return PilotAttemptResult(
                    attempt_id="",
                    execution_id="",
                    mode=run_mode,
                    status=PilotAttemptStatus.ABORTED,
                    execution_state=None,
                    allowed=False,
                    blocks=(PILOT_ACTIVE_HOURS_SKIP_REASON,),
                    halt_triggered=False,
                    reason=ah_detail,
                )

        if not is_dry_run:
            # Double-verify master env lock & preconditions fail-closed
            if not is_pilot_env_live_allowed(self._env):
                return PilotAttemptResult(
                    attempt_id="",
                    execution_id="",
                    mode="LIVE",
                    status=PilotAttemptStatus.ABORTED,
                    execution_state=None,
                    allowed=False,
                    blocks=("master_env_disabled",),
                    reason="PHASE_B_LIVE_EXECUTION!=1",
                )
            # Allow live preflight probe to refresh stale cached timestamps, while still blocking hard blockers.
            hard_blockers = tuple(b for b in status_snap["enable_live_blockers"] if not b.endswith("_stale") or b.startswith("ledger_"))
            if hard_blockers:
                return PilotAttemptResult(
                    attempt_id="",
                    execution_id="",
                    mode="LIVE",
                    status=PilotAttemptStatus.ABORTED,
                    execution_state=None,
                    allowed=False,
                    blocks=hard_blockers,
                    reason=f"Live preconditions failed: {', '.join(hard_blockers)}",
                )

        # 2. Pre-execution PilotGate (allowed pair, incompatible/identity hard-blocks, mode-specific stake limits)
        policy = None if is_dry_run else self.store.live_policy()
        if policy and any(l.bookmaker not in live.enabled(policy) for l in opportunity.legs):
            return PilotAttemptResult(attempt_id='', execution_id='', mode='LIVE', status=PilotAttemptStatus.ABORTED,
                                      execution_state=None, allowed=False, blocks=('book_disabled',), reason='book_disabled')
        if not is_dry_run and any(account_access_stopped(l.bookmaker) for l in opportunity.legs):
            return PilotAttemptResult(attempt_id="", execution_id="", mode="LIVE", status=PilotAttemptStatus.ABORTED,
                                      execution_state=None, allowed=False, blocks=("access_stop",), reason="access_stop")
        bp = policy['min_roi_bp'] if policy else None
        eff_max_stake_eur = (live.cap(policy, [canonical_bookmaker(l.bookmaker) for l in opportunity.legs])
                             if policy else min(cfg.max_stake_eur, PILOT_HARD_MAX_STAKE_EUR))
        if pilot_v2:
            eff_max_stake_eur = self.store.stake_cap_eur(run_mode, tuple(l.bookmaker for l in opportunity.legs))
            bp = max(bp or 0, PILOT_V2_LIMITS.min_roi_bp)
        def micro_veto(code):
            if not pilot_v2:
                self.store.force_pilot_off(code)
            return PilotAttemptResult(attempt_id="", execution_id="", mode="LIVE", allowed=False,
                status=PilotAttemptStatus.ABORTED, execution_state=None, blocks=(code,), reason=code)

        grant_error = grant = tariff = None
        try:
            if policy and pilot_v2:
                ordered = plan_live_legs(opportunity.legs, now_ts=now)
                tariff = PilotTariff.read(self._exec_client, tuple(l.bookmaker for l in ordered), opportunity.market)
            elif policy:
                grant = self._micro_grant()
        except (ValueError, TypeError):
            return micro_veto("invalid_live_pair")
        except PilotConflictError as exc:
            # Preserve independent identity and partition refusals for diagnostics.
            grant, grant_error = None, exc.code
            if not pilot_v2:
                self.store.force_pilot_off(grant_error)
        if grant:
            eff_max_stake_eur = min(2, eff_max_stake_eur)
        eff_dry_only = (
            is_dry_run and not pilot_v2
            and not is_pilot_env_live_allowed(self._env)
            and not status_snap["master_env_live_allowed"]
            and not cfg.live_enabled
        )
        dry_run_all_matched = eff_dry_only
        dry_run_telegram_parity = eff_dry_only and bool(opportunity.extra.get("telegram_alertable"))
        gate = PilotGate.evaluate(
            opportunity,
            allow_unverified_pilot=cfg.allow_unverified_pilot,
            max_stake_eur=eff_max_stake_eur,
            dry_run=is_dry_run and (pilot_v2 or not status_snap["master_env_live_allowed"]),
            pilot_v2=pilot_v2, tariff=tariff, tariff_policy=policy,
            dry_run_telegram_parity=dry_run_telegram_parity,
            dry_run_all_matched=dry_run_all_matched,
            live_bp=bp,
            net_terms=grant.terms if grant else None,
            now_ts=now,
        )
        if outside_active_hours_bypassed:
            gate = replace(
                gate,
                live_would_skip_reasons=tuple(
                    dict.fromkeys((*gate.live_would_skip_reasons, PILOT_ACTIVE_HOURS_SKIP_REASON))
                ),
            )
        if grant_error:
            gate = replace(gate, allowed=False, blocks=(*gate.blocks, grant_error))
        if not gate.allowed:
            if grant:
                self.store.force_pilot_off("gate_refused")
            return PilotAttemptResult(
                attempt_id="",
                execution_id="",
                mode=run_mode,
                status=PilotAttemptStatus.ABORTED,
                execution_state=None,
                allowed=False,
                blocks=gate.blocks,
                unverified_pilot_override=gate.unverified_pilot_override,
                unverified_override_reasons=gate.unverified_override_reasons,
                diagnostic_identity_override=gate.diagnostic_identity_override,
                reason=",".join(gate.blocks),
                live_would_skip_reasons=gate.live_would_skip_reasons,
            )

        assert gate.leg1 is not None and gate.leg2 is not None
        leg1_in = gate.leg1
        leg2_in = gate.leg2
        book1, book2 = pair = (canonical_bookmaker(leg1_in.bookmaker), canonical_bookmaker(leg2_in.bookmaker))

        def access_stopped() -> bool:
            check = getattr(self.session_keeper, "access_stopped", None)
            return (any(account_access_stopped(b, check) for b in pair)
                    or any(account_destination_stopped(leg.match_url) for leg in (leg1_in, leg2_in)))

        if access_stopped():
            if grant:
                return micro_veto("access_stop")
            return PilotAttemptResult(
                attempt_id="", execution_id="", mode=run_mode, status=PilotAttemptStatus.ABORTED,
                execution_state=None, allowed=False, blocks=("access_stop",), reason="access_stop",
            )
        first, second = self.adapters.get(book1), self.adapters.get(book2)
        dry_only_pair = is_dry_run and not pilot_v2 and is_dry_only_pair(pair)
        if first is None or second is None or (dry_only_pair and not (
            is_dry_run and isinstance(first, UnixSocketBookmakerAdapter)
            and isinstance(second, UnixSocketBookmakerAdapter) and first.exec_client is second.exec_client
        )):
            if grant:
                return micro_veto("adapters_not_configured")
            return PilotAttemptResult(
                attempt_id="",
                execution_id="",
                mode=run_mode,
                status=PilotAttemptStatus.ABORTED,
                execution_state=None,
                allowed=False,
                blocks=("adapters_not_configured",),
                reason=f"Required adapters: {book1}, {book2}",
                live_would_skip_reasons=gate.live_would_skip_reasons,
            )

        pilot_plan = None
        # LIVE admission below requires this exact socket transport for both legs.
        press_clock = PressClock(self._now) if not is_dry_run and self._exec_client is not None else None
        if not is_dry_run or pilot_v2:
            pilot_plan = pilot_settlement.build_plan(
                opportunity, (leg1_in, leg2_in), (gate.leg1_stake_cents, gate.leg2_stake_cents), pilot_v2=pilot_v2)
            refusals = pilot_settlement.risks(pilot_plan)
            if not is_dry_run and not self._broker_bound(first, second):
                refusals += ("financial_broker_required",)
            if grant and grant.plan != pilot_plan:
                return micro_veto("approval_mismatch")
            if refusals:
                if grant:
                    self.store.force_pilot_off("admission_refused")
                return PilotAttemptResult(attempt_id="", execution_id="", mode=run_mode,
                                          status=PilotAttemptStatus.ABORTED, execution_state=None,
                                          allowed=False, blocks=refusals, reason=",".join(refusals))

        planned_storno_at = leg1_in.ticket_storno_deadline_at
        if pilot_v2 and not is_dry_run:
            if planned_storno_at is None:
                # The scanner has no ticket. Bound the PLAN from the original
                # authorization time; preparation and receipt must each supply
                # their own terms and can only shorten this local ceiling.
                try:
                    planned_storno_at = min(leg1_in.event_start_at, _deadline_after(now, receipt_window_seconds(book1)))
                except (TypeError, ValueError, ArithmeticError):
                    return micro_veto("press_deadline_missing")
            try:
                grant = PilotGrant.authorize(mode=run_mode, attempt_id=generate_attempt_id(now),
                    opportunity_id=opportunity.opportunity_id, plan=pilot_plan, tariff=tariff, policy=policy, now=now)
            except PilotConflictError as exc:
                return micro_veto(exc.code)
        # 3. Live preflight session health & known balance pre-check before reserving slot
        if grant and not self.check_session_before_live:
            return micro_veto("availability_unknown")
        if not is_dry_run and self.check_session_before_live:
            self._preflight_alert_sent_ts = None
            try:
                ok_sess, sess_anom, sess_bm, sess_msg, live_balances = self._preflight_live_sessions(
                    now, pair, **({"page_proof": True} if pilot_v2 else {}))
            except PilotDeferError as exc:
                if grant:
                    return micro_veto(exc.code)
                return PilotAttemptResult(
                    attempt_id="",
                    execution_id="",
                    mode="LIVE",
                    status=PilotAttemptStatus.ABORTED,
                    execution_state=None,
                    allowed=False,
                    blocks=(exc.code,),
                    halt_triggered=False,
                    reason=exc.detail or exc.code,
                    live_would_skip_reasons=gate.live_would_skip_reasons,
                )
            if not ok_sess:
                if self._preflight_alert_sent_ts == now:
                    # SessionKeeper already latched halt and sent 1 Slovak VNC Telegram alert (no duplicate!)
                    self.store.latch_halt(
                        code=sess_anom,
                        reason=sess_msg,
                        preserve_existing_if_more_severe=True,
                        now_ts=now,
                        env=self._env,
                    )
                else:
                    self._trigger_halt(
                        code=sess_anom,
                        reason=sess_msg,
                        now_ts=now,
                        bookmaker=sess_bm,
                        match=match_name,
                    )
                return PilotAttemptResult(
                    attempt_id="",
                    execution_id="",
                    mode="LIVE",
                    status=PilotAttemptStatus.FAILED,
                    execution_state=None,
                    allowed=False,
                    blocks=(sess_anom.value,),
                    anomaly_code=sess_anom,
                    halt_triggered=True,
                    reason=sess_msg,
                    live_would_skip_reasons=gate.live_would_skip_reasons,
                )
            # P2: pre-check known balance_minor < planned_leg_stake_cents before Leg 1 submit
            bal_l1 = live_balances.get(book1)
            bal_l2 = live_balances.get(book2)
            balances = (bal_l1, bal_l2)
            if pilot_v2:
                if any(type(v) is not PilotPageBalance for v in balances):
                    return micro_veto("availability_unknown")
                bal_l1, bal_l2 = (v.balance_minor for v in balances)
            elif grant and any(type(v) is not int or v < 100 for v in balances):
                return micro_veto("availability_unknown")
            bal_blocks: list[str] = []
            bal_msgs: list[str] = []
            if bal_l1 is not None and bal_l1 < gate.leg1_stake_cents:
                bal_blocks.append("leg1_insufficient_balance")
                bal_msgs.append(f"{book1} balance below planned Leg 1 stake")
            if bal_l2 is not None and bal_l2 < gate.leg2_stake_cents:
                bal_blocks.append("leg2_insufficient_balance")
                bal_msgs.append(f"{book2} balance below planned Leg 2 stake")
            if bal_blocks:
                return PilotAttemptResult(
                    attempt_id="",
                    execution_id="",
                    mode="LIVE",
                    status=PilotAttemptStatus.ABORTED,
                    execution_state=None,
                    allowed=False,
                    blocks=tuple(bal_blocks),
                    unverified_pilot_override=gate.unverified_pilot_override,
                    unverified_override_reasons=gate.unverified_override_reasons,
                    diagnostic_identity_override=gate.diagnostic_identity_override,
                    reason="; ".join(bal_msgs),
                    live_would_skip_reasons=gate.live_would_skip_reasons,
                )

        # Preflight may block. Reclaim against the current episode and wall clock,
        # then release all search locks before the store checks the armed mode.
        guard = None
        if pilot_v2 and not is_dry_run and self._exec_client is not None:
            from ..server import phase_b_guard
            guard = phase_b_guard.GuardLease(phase_b_guard.ACTIVE)
        if dispatch_claim is not None:
            now = self._now(now_ts)
            if not dispatch_claim(now):
                return PilotAttemptResult(
                    attempt_id="", execution_id="", mode=run_mode,
                    status=PilotAttemptStatus.ABORTED, execution_state=None, allowed=False,
                    blocks=("snapshot_superseded",), reason="Pilot dispatch no longer current",
                )

        if not is_dry_run:
            block = self._risk_block(opportunity.opportunity_id, {
                leg1_in.bookmaker: gate.leg1_stake_cents, leg2_in.bookmaker: gate.leg2_stake_cents}, 'LEG1')
            if block:
                if grant:
                    return micro_veto(block)
                return PilotAttemptResult(attempt_id='', execution_id='', mode=run_mode, allowed=False,
                    status=PilotAttemptStatus.ABORTED, execution_state=None, blocks=(block,), reason=block)

        # 4. Reserve before creating the audit directory.
        attempt_id = grant.attempt_id if grant else generate_attempt_id(now)
        execution_id = f"pilot-{attempt_id}"
        planned_audit_dir = str(self.audit_store.audit_root / attempt_id)
        try:
            if access_stopped():
                raise PilotConflictError("access_stop", "access_stop")
            admission = dict(
                attempt_id=attempt_id,
                execution_id=execution_id,
                mode=run_mode,
                started_at=now,
                match_name=match_name,
                sport=opportunity.sport,
                market=opportunity.market,
                unverified_pilot_override=gate.unverified_pilot_override,
                audit_dir=planned_audit_dir,
                require_mode_armed=True,
                enforce_active_hours=not dry_24x7_bypass,
                expected_pilot_policy=cfg.pilot_policy,
                pair=pair,
                decision=(opportunity.opportunity_id, opportunity.extra.get('active_since'), [
                    dict(bookmaker=l.bookmaker, expected_odds=str(l.price), planned_cents=cents,
                         **live.observation(l.outcome, l.confirmed_at, opportunity.extra.get("active_since")))
                    for l, cents in ((leg1_in, gate.leg1_stake_cents), (leg2_in, gate.leg2_stake_cents))]),
                position=live.match_record(opportunity) if policy else None, expected_policy=policy,
                allow_single_dry_run_when_off=single_dry_when_off,
            )
            if grant:
                grant.current(self._exec_client)
                try:
                    reservation = grant.reserve(self.ledger_bridge, self.store, balances, admission, self.journal)
                except (PilotConflictError, PilotPreconditionError):
                    raise
                except Exception as exc:
                    return micro_veto(exc.code if getattr(exc, "code", None) in (
                        "account_unverified", "availability_unknown", "exposure_unknown") else "ledger_unavailable")
            else:
                self.store.reserve_attempt(**admission)
        except (PilotConflictError, PilotPreconditionError) as exc:
            if grant and not pilot_v2:
                self.store.force_pilot_off("reservation_refused")
            if exc.code == PILOT_ACTIVE_HOURS_SKIP_REASON:
                _record_outside_hours_skip(run_mode, exc.detail or exc.code)
            # No attempt row exists on reserve rejection: return empty ids so callers
            # can distinguish "reserved" from "rejected" (same convention as gate blocks).
            return PilotAttemptResult(
                attempt_id="",
                execution_id="",
                mode=run_mode,
                status=PilotAttemptStatus.ABORTED,
                execution_state=None,
                allowed=False,
                blocks=(exc.code,),
                halt_triggered=False,
                reason=exc.detail or exc.code,
                audit_dir=None,
                live_would_skip_reasons=gate.live_would_skip_reasons,
            )
        try:
            if access_stopped():
                raise PilotDeferError("access_stop")
            audit = self.audit_store.start_attempt(
                attempt_id=attempt_id, started_at=now, dry_run=is_dry_run,
                **({"pair": pair} if pair != PILOT_BOOKMAKERS and self._exec_client is not None else {}),
                **({"pilot_plan": pilot_plan} if pilot_plan is not None and self._exec_client is not None else {}),
            )
            if getattr(audit, 'proxy_revision', None):
                try:
                    self.store.record_route(attempt_id, audit.proxy_revision)
                except Exception:
                    audit.close()
                    raise PilotDeferError('audit_init_failed', 'Chýba revízia pripojenia.') from None
        except PilotDeferError as exc:
            self.store.finalize_attempt(
                attempt_id,
                status=PilotAttemptStatus.ABORTED,
                execution_state=None,
                finished_at=now,
                counts_toward_daily_cap=False,
                anomaly_code=PilotAnomalyCode.NONE,
                halt_triggered=False,
                reason=exc.detail or exc.code,
            )
            return PilotAttemptResult(
                attempt_id=attempt_id,
                execution_id=execution_id,
                mode=run_mode,
                status=PilotAttemptStatus.ABORTED,
                execution_state=None,
                allowed=False,
                blocks=(exc.code,),
                halt_triggered=False,
                reason=exc.detail or exc.code,
                audit_dir=None,
                live_would_skip_reasons=gate.live_would_skip_reasons,
            )
        except Exception as exc:
            self.store.finalize_attempt(
                attempt_id,
                status=PilotAttemptStatus.FAILED,
                execution_state=None,
                finished_at=now,
                counts_toward_daily_cap=False,
                anomaly_code=PilotAnomalyCode.UNHANDLED_EXCEPTION,
                halt_triggered=True,
                reason=f"audit_init_failed:{type(exc).__name__}",
            )
            # finalize_attempt latched HALT atomically with releasing the
            # reservation. Do not write a second HALT over an operator STOP.
            self._safe_notify(
                "notify_anomaly_stop",
                PilotAnomalyCode.UNHANDLED_EXCEPTION.value.upper(),
                f"Audit store init failed: {type(exc).__name__}",
                audit_attempt_id=attempt_id,
                match=match_name,
            )
            raise

        # Runtime tracking for attempt.json summary & exception recovery
        cmd_seq = 0

        def next_cmd(tag: str) -> str:
            nonlocal cmd_seq
            cmd_seq += 1
            return f"{execution_id}:c{cmd_seq:04d}:{tag}"

        clock_now = reservation.reserved_at if grant else now
        claimed_phases = set()
        sm: ExecutionStateMachine | None = None
        planned_s1: int = gate.leg1_stake_cents
        planned_s2: int = gate.leg2_stake_cents
        s2_sub: int = gate.leg2_stake_cents
        leg1_submit_dispatched: bool = False
        leg_details = [live.observation(l.outcome, l.confirmed_at, opportunity.extra.get("active_since"))
                       for l in (leg1_in, leg2_in)]
        observed_s1 = observed_s2 = None
        leg1_submitted_at: float = now
        leg2_submitted_at: float = now
        leg1_ticket_id: str | None = None
        leg2_ticket_id: str | None = None
        leg1_bt_op_id: str | None = None
        leg1_bt_ticket_id: str | None = None
        leg1_acc_cents: int | None = None
        leg2_acc_cents: int | None = None
        leg1_acc_odds: Decimal | None = None
        leg2_acc_odds: Decimal | None = None
        leg1_acc_at: float | None = None
        leg1_obs_odds: Decimal | None = None
        leg2_obs_odds: Decimal | None = None
        leg1_outcome_label: str | None = None
        leg2_outcome_label: str | None = None
        leg1_storno_activated: bool | None = None
        # A local estimate limits new presses only. Carry real protection
        # through preparation, the provider receipt and cancellation.
        leg1_ticket_deadline_at: float | None = leg1_in.ticket_storno_deadline_at
        guaranteed_net_cents: int | None = gate.worst_net_cents
        storno_triggered = False
        storno_confirmed = False
        storno_status_label: str | None = None
        final_status = PilotAttemptStatus.ABORTED
        final_anomaly = PilotAnomalyCode.NONE
        halt_triggered = False
        final_reason = ""
        counts_for_daily = False

        # R24 Latency Waterfall monotonic + wall-clock tracking (safe for both live UTC & synthetic test clocks)
        attempt_start_wall = now
        attempt_start_mono = time.monotonic()

        def _wf_now() -> float:
            return round(attempt_start_wall + max(0.0, time.monotonic() - attempt_start_mono), 6)

        def _anchor_ts(raw_ts: Any, fallback: float | None = None) -> float | None:
            if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool) and math.isfinite(float(raw_ts)):
                fv = float(raw_ts)
                # Accept external timestamp if reasonably close to attempt_start_wall; else anchor monotonically
                if abs(fv - attempt_start_wall) <= 600.0:
                    return round(fv, 6)
            return fallback

        leg1_odds_obs_at: float | None = leg1_in.observed_at if leg1_in.observed_at is not None else leg1_in.confirmed_at
        leg2_odds_obs_at: float | None = leg2_in.observed_at if leg2_in.observed_at is not None else leg2_in.confirmed_at
        arb_detected_at_wf: float | None = opportunity.detected_at
        pilot_dispatched_at_wf: float | None = (
            opportunity.pilot_dispatched_at if opportunity.pilot_dispatched_at is not None else attempt_start_wall
        )
        exec_broker_received_at_wf: float | None = _anchor_ts(
            getattr(audit, "exec_broker_received_at", None), fallback=_wf_now()
        )
        parallel_prep_started_at_wf: float | None = None
        parallel_prep_wall_ms_wf: float | None = None
        barrier_passed_at_wf: float | None = None
        peak_cpu_psi_wf: float | None = None
        peak_mem_mib_wf: float | None = None
        wf_legs: dict[str, dict[str, Any]] = {
            book1: {"browser_mode": "cold_fallback", "outcome": "not_run"},
            book2: {"browser_mode": "cold_fallback", "outcome": "not_run"},
        }
        wf_live_submit: dict[str, Any] | None = None
        l1_submit_mono_t0: float | None = None
        l1_confirmed_mono: float | None = None
        l2_submit_mono_t0: float | None = None

        def _build_waterfall(finished_ts: float) -> dict[str, Any]:
            fin_wf = _anchor_ts(finished_ts, fallback=_wf_now())
            if fin_wf is None:
                fin_wf = _wf_now()
            fin_wf = max(fin_wf, _wf_now())
            return build_latency_waterfall(
                mode=run_mode,
                leg1_odds_observed_at=leg1_odds_obs_at,
                leg2_odds_observed_at=leg2_odds_obs_at,
                arb_detected_at=arb_detected_at_wf,
                pilot_dispatched_at=pilot_dispatched_at_wf,
                exec_broker_received_at=exec_broker_received_at_wf,
                parallel_prep_started_at=parallel_prep_started_at_wf,
                barrier_passed_at=barrier_passed_at_wf,
                finished_at=fin_wf,
                legs=wf_legs,
                live_submit=wf_live_submit,
                parallel_prep_wall_ms=parallel_prep_wall_ms_wf,
                peak_cpu_psi_avg10=peak_cpu_psi_wf,
                peak_mem_mib=peak_mem_mib_wf,
            )

        local_preps: dict[str, PilotPrepareResult | None] = {book1: None, book2: None}

        def _clear_both_betslips_and_park(
            *, park: bool = True, only: Collection[str] | None = None
        ) -> tuple[bool, bool | None, str | None]:
            """Clear betslips; return ``(attempted, verified, reason)``.

            ``verified`` is True only on explicit broker evidence (the targeted bookmakers in
            the broker's ``cleared`` list, none in ``failed``) or a True direct adapter
            ``clear_betslip`` bool. ``None`` marks an unsupported operation (e.g. an offline
            mock), which callers must not treat as a failure. ``only`` restricts both the
            broker request and the verification to a subset of the pair; a driver-lost slot
            is already retired by the broker and is never targeted or reported here.
            """
            targets = {book1, book2} if only is None else ({str(b) for b in only} & {book1, book2})
            if not targets:
                return (False, None, "unsupported")
            ec = self._exec_client
            if ec is not None and callable(getattr(ec, "clear_betslips_and_park", None)):
                try:
                    resp = ec.clear_betslips_and_park(
                        attempt_id=attempt_id,
                        bookmakers=sorted(targets),
                        park=park,
                    )
                except Exception:
                    return (True, False, "broker_clear_exception")
                # ``ok`` only marks a handled RPC; the cleared/failed lists are the evidence.
                if not isinstance(resp, Mapping) or not resp.get("ok"):
                    return (True, False, "broker_clear_error")
                expected = targets

                def _names(key: str) -> set[str]:
                    raw = resp.get(key)
                    if isinstance(raw, (list, tuple, set, frozenset)):
                        return {str(b) for b in raw}
                    return set()

                if expected <= _names("cleared") and not (expected & _names("failed")):
                    return (True, True, None)
                return (True, False, "broker_clear_unverified")
            attempted = 0
            verified = True
            # Legacy offline adapters lack the mode keyword; never infer DRY in a LIVE attempt.
            clear_mode = {} if is_dry_run else {"dry_run": False}
            for ad in (first, second):
                bk = getattr(ad, "bookmaker", None)
                if bk not in targets:
                    continue
                prep = local_preps.get(bk)
                inner = getattr(ad, "_inner", None)
                raw_prep: Any = None
                cache = getattr(ad, "_prepared_cache", None)
                if prep is not None and prep.prepare_token and isinstance(cache, Mapping):
                    raw_prep = cache.get(str(prep.prepare_token))

                ad_clear_prep = getattr(ad, "clear_prepared_leg", None)
                inner_clear_prep = getattr(inner, "clear_prepared_leg", None) if inner is not None else None
                clr_fn = getattr(ad, "clear_betslip", None)

                if callable(ad_clear_prep):
                    attempted += 1
                    try:
                        if not ad_clear_prep(raw_prep if raw_prep is not None else prep, audit=audit, **clear_mode):
                            verified = False
                    except Exception:
                        verified = False
                elif callable(inner_clear_prep):
                    attempted += 1
                    try:
                        if not inner_clear_prep(raw_prep, audit=audit, **clear_mode):
                            verified = False
                    except Exception:
                        verified = False
                elif callable(clr_fn):
                    attempted += 1
                    try:
                        sig = inspect.signature(clr_fn)
                        accepts_prepared = (
                            "prepared" in sig.parameters
                            or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                        )
                    except (TypeError, ValueError):
                        accepts_prepared = False
                    prep_owned = (
                        prep is not None
                        and prep.status in (PrepareStatus.READY, PrepareStatus.ODDS_SHIFTED, PrepareStatus.CAPPED)
                    )
                    if accepts_prepared:
                        proof = raw_prep if raw_prep is not None else (prep if prep_owned else None)
                        try:
                            if not clr_fn(prepared=proof, audit=audit, **clear_mode):
                                verified = False
                        except Exception:
                            verified = False
                    elif prep_owned and is_dry_run:
                        try:
                            if not clr_fn(audit=audit):
                                verified = False
                        except Exception:
                            verified = False
                    else:
                        verified = False
                        try:
                            audit.record_step(
                                bookmaker=str(bk),
                                state="CLEANUP",
                                action="clear_betslip",
                                outcome="clear_incomplete",
                                error="unverified_ownership",
                                meta={"quarantine_slot": True},
                            )
                        except Exception:
                            pass
            if attempted == 0:
                return (False, None, "unsupported")
            # Every targeted leg was prepared, so verified evidence requires all their clears.
            verified = verified and attempted == len(targets)
            return (True, verified, None if verified else "adapter_clear_failed")

        def _clear_healthy_legs_after_driver_loss(lost: set[str]) -> None:
            """Settle the healthy legs after a driver_connection_lost prepare failure.

            The broker already retired each driver-lost slot (cdp_broken) and owns that
            leg's record; it is never reported as cleared. A dry-only pair accepts the
            clear only as the FULL pair (the retired lost slot is skipped silently, in
            neither list); other pairs get a subset request for the healthy legs only.
            A healthy leg is settled when the reply lists it in cleared, or proves its
            slot retired in the SAME reply (warm_pool state off/error without an
            unconfirmed close). Anything else fails closed into the standard HALT path.
            """
            healthy = [bk for bk in (book1, book2) if bk not in lost]
            if not healthy:
                return
            ec = self._exec_client
            clear_fn = getattr(ec, "clear_betslips_and_park", None) if ec is not None else None
            if not callable(clear_fn):
                # Offline mock without a broker reply to judge; driver_connection_lost
                # itself only originates from a broker, so production always judges a reply.
                _clear_both_betslips_and_park(park=True, only=set(healthy))
                return
            books = [book1, book2] if pair != PILOT_BOOKMAKERS else sorted(healthy)
            try:
                resp = clear_fn(attempt_id=attempt_id, bookmakers=books, park=True)
            except Exception:
                raise PilotUnavailableError("betslip_clear_unverified", "broker_clear_exception")
            if not isinstance(resp, Mapping) or not resp.get("ok"):
                raise PilotUnavailableError("betslip_clear_unverified", "broker_clear_error")
            raw_cleared = resp.get("cleared")
            cleared = (
                {str(b) for b in raw_cleared}
                if isinstance(raw_cleared, (list, tuple, set, frozenset))
                else set()
            )
            pool = resp.get("warm_pool")
            pool = pool if isinstance(pool, Mapping) else {}
            raw_browsers = pool.get("browsers")
            browsers = raw_browsers if isinstance(raw_browsers, Mapping) else {}
            pool_reason = str(pool.get("reason") or "")
            for bk in healthy:
                if bk in cleared:
                    continue
                slot = browsers.get(bk)
                slot = slot if isinstance(slot, Mapping) else {}
                state = str(slot.get("state") or "")
                last_error = str(slot.get("last_error") or "")
                if state in ("off", "error") and "browser_close_unconfirmed" not in (last_error, pool_reason):
                    log.info("driver-lost cleanup: healthy leg %s slot retired (not cleared)", bk)
                    continue
                raise PilotUnavailableError(
                    "betslip_clear_unverified",
                    f"healthy leg {bk} not settled after driver_connection_lost (state={state or 'missing'})",
                )

        def _raise_prepare_failure(failures: Sequence[Exception], results: Sequence[PilotPrepareResult]) -> None:
            """Raise the most serious cause: neither a lost connection nor a deferral may hide the other leg's HALT."""
            for exc in failures:
                if isinstance(exc, PilotAdapterAnomalyError):
                    raise exc
            for res in results:
                if res.anomaly_code in CRITICAL_HALT_ANOMALIES:
                    raise PilotAdapterAnomalyError(
                        res.anomaly_code, res.reason or res.anomaly_code.value, bookmaker=res.bookmaker
                    )

            def _rank(exc: Exception) -> int:
                if isinstance(exc, PilotDeferError):
                    return 2
                return int(isinstance(exc, PilotUnavailableError) and exc.code == DRIVER_CONNECTION_LOST_CODE)

            if failures:
                raise min(failures, key=_rank)

        def _stop_before_io() -> None:
            # A local durable stop precedes optional audit/ledger I/O. The
            # later notification path may safely repeat this idempotent latch.
            self.store.latch_attempt_halt(
                attempt_id, code=final_anomaly, reason=final_reason, now_ts=clock_now,
            )

        def _write_final_summary(
            finished_ts: float,
            *,
            status_val: PilotAttemptStatus,
            anomaly_val: PilotAnomalyCode,
            reason_val: str,
            l1_tid: str | None,
            l2_tid: str | None,
            l1_acc_c: int | None,
            l2_acc_c: int | None,
            l1_acc_o: Decimal | None,
            l2_acc_o: Decimal | None,
            guar_net_c: int | None,
            st_trig: bool,
            st_conf: bool,
            latency_waterfall: Mapping[str, Any] | None = None,
            halt_trig: bool = False,
        ) -> None:
            l1_stake_c = l1_acc_c if l1_acc_c is not None else gate.leg1_stake_cents
            l2_stake_c = l2_acc_c if l2_acc_c is not None else gate.leg2_stake_cents
            tot_c = (l1_stake_c or 0) + (l2_stake_c or 0)
            net_eur_str = format_eur_exact(guar_net_c)[0] if guar_net_c is not None else None
            roi_val: float | None = None
            if grant:
                roi_val = float(Fraction(100 * guar_net_c, tot_c)) if guar_net_c is not None and tot_c else None
            elif l1_acc_c and l2_acc_c and l1_acc_o and l2_acc_o:
                r = actual_roi_pct(l1_acc_c, l1_acc_o, l2_acc_c, l2_acc_o)
                roi_val = float(r) if r is not None else None
            elif (status_val == PilotAttemptStatus.DRY_RUN_COMPLETE and leg1_obs_odds and leg2_obs_odds
                  and "no_profitable_whole_euro_allocation" not in gate.live_would_skip_reasons):
                r = actual_roi_pct(l1_stake_c, leg1_obs_odds, l2_stake_c, leg2_obs_odds)
                roi_val = float(r) if r is not None else None
            elif gate.actual_roi_pct is not None:
                roi_val = float(gate.actual_roi_pct)
            eff_wf = dict(latency_waterfall) if isinstance(latency_waterfall, Mapping) else _build_waterfall(finished_ts)
            summary = {
                "attempt_id": attempt_id,
                "execution_id": execution_id,
                "started_at": now,
                "started_at_utc": format_utc_iso(now),
                "finished_at": finished_ts,
                "finished_at_utc": format_utc_iso(finished_ts),
                "duration_ms": max(0, int(round((finished_ts - now) * 1000))),
                "date_bratislava": bratislava_local_dt(now).strftime("%Y-%m-%d"),
                "mode": run_mode,
                "status": status_val.value,
                "execution_state": sm.state.value if sm is not None else None,
                "match": match_name,
                "sport": opportunity.sport,
                "market": opportunity.market,
                "roi_pct": roi_val,
                "unverified_pilot_override": gate.unverified_pilot_override,
                "unverified_override_reasons": list(gate.unverified_override_reasons),
                "diagnostic_identity_override": gate.diagnostic_identity_override,
                "live_would_skip_reasons": list(gate.live_would_skip_reasons),
                "raw_identity_verified": opportunity.identity_verified,
                "raw_identity_status": opportunity.identity_status,
                "total_stake_eur": tot_c // 100 if tot_c % 100 == 0 else format_eur_exact(tot_c)[0],
                "total_stake_cents": tot_c,
                "guaranteed_net_profit_eur": net_eur_str,
                "guaranteed_net_profit_cents": guar_net_c,
                "leg1": {
                    "bookmaker": book1,
                    "selection": leg1_in.selection_name or leg1_in.outcome,
                    "expected_odds": str(coerce_exact_odds(leg1_in.price, "leg1.price")),
                    "observed_odds": str(l1_acc_o or leg1_obs_odds) if (l1_acc_o or leg1_obs_odds) else None,
                    "stake_eur": l1_stake_c // 100 if l1_stake_c % 100 == 0 else format_eur_exact(l1_stake_c)[0],
                    "stake_cents": l1_stake_c,
                    "ticket_id": l1_tid,
                    "outcome": leg1_outcome_label,
                },
                "leg2": {
                    "bookmaker": book2,
                    "selection": leg2_in.selection_name or leg2_in.outcome,
                    "expected_odds": str(coerce_exact_odds(leg2_in.price, "leg2.price")),
                    "observed_odds": str(l2_acc_o or leg2_obs_odds) if (l2_acc_o or leg2_obs_odds) else None,
                    "stake_eur": l2_stake_c // 100 if l2_stake_c % 100 == 0 else format_eur_exact(l2_stake_c)[0],
                    "stake_cents": l2_stake_c,
                    "ticket_id": l2_tid,
                    "outcome": leg2_outcome_label,
                },
                "storno": {
                    "triggered": st_trig,
                    "status": storno_status_label,
                    "dual_proof_confirmed": st_conf,
                    "ticket_id": l1_tid if st_trig else None,
                },
                "latency_waterfall": eff_wf,
                "halt_triggered": bool(halt_trig or self.store.get_config().halted),
                "error_code": None if anomaly_val == PilotAnomalyCode.NONE else anomaly_val.value,
                "error_message": reason_val if status_val in (PilotAttemptStatus.FAILED, PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED, PilotAttemptStatus.ABORTED) else None,
            }
            history_legs = []
            for i, (name, planned, observed) in enumerate((
                ('leg1', gate.leg1_stake_cents, observed_s1), ('leg2', gate.leg2_stake_cents, observed_s2)
            )):
                leg = summary[name]
                leg.update(leg_details[i], planned_cents=planned,
                           observed_cents=observed if observed is not None else leg_details[i].get(
                               "history_cents" if grant else "prepared_cents"))
                record = {k: leg[k] for k in ("bookmaker", "direction", "expected_odds", "observed_odds",
                          "planned_cents", "prepared_cents", "observed_cents", "outcome", "submit", "prepare",
                          "confirmed_at", "episode_since", "prepared_at", "accepted_at", "pressed_at",
                          "hedge_confirmed_at", "history_status") if k in leg}
                if i == 0:
                    record.update(storno_triggered=st_trig, storno_confirmed=st_conf)
                    if sm is not None and st_conf:
                        record.update(cancelled_at=sm.runtime["cancellation_proof"]["cancelled_at"],
                                      credit_at=sm.runtime["ledger_refund_confirmation"]["confirmed_at"])
                history_legs.append(record)
            self.store.finish_decision(attempt_id, history_legs, leg1_bt_op_id, reason_val or '')
            try:
                audit.write_summary(summary)
            finally:
                try:
                    if summary["halt_triggered"]:
                        audit.close(teardown_warm=True)
                    else:
                        audit.close()
                except TypeError:
                    audit.close()
            self.audit_store.enforce_retention(protect_attempt_ids={attempt_id})

        _write_final_summary.build_waterfall = _build_waterfall  # type: ignore[attr-defined]

        try:
            # 5. Plan in 16-state ExecutionStateMachine (with mode-specific cap)
            max_stake_cents = eff_max_stake_eur * 100
            exec_policy = ExecutionPolicy(
                daily_ticket_limit=None,  # PilotStore enforces DST-safe 3/day cap atomically
                daily_turnover_cap_cents=0,
                per_arb_cap_cents=max_stake_cents,
                per_leg_cap_cents=min(PILOT_V2_LIMITS.leg_cents, max_stake_cents) if pilot_v2 else max_stake_cents,
                active_hours_start=None,
                active_hours_end=None,
                spacing_sec=0,
                two_leg_only=True,
                # LIVE hard-requires verified identity AND settlement, independent of override reasons.
                require_verified_completed_settlement=(
                    True
                    if not is_dry_run
                    else "settlement_unverified" not in gate.unverified_override_reasons
                ),
                require_verified_postponement_settlement=not is_dry_run,
                require_verified_identity=True if not is_dry_run else not gate.diagnostic_identity_override,
                require_online_cancellable_leg1=not dry_only_pair,
                block_jurisdiction_blocked=not dry_only_pair,
                enforce_storno_window_before_leg2=not dry_only_pair,
            )

            ev_start_l1 = leg1_in.event_start_at if leg1_in.event_start_at is not None else opportunity.event_start_at
            ev_start_l2 = leg2_in.event_start_at if leg2_in.event_start_at is not None else opportunity.event_start_at
            q1 = LegQuote(
                bookmaker=book1,
                price=coerce_exact_odds(leg1_in.price, "leg1.price"),
                outcome=leg1_in.outcome,
                fixture=leg1_in.fixture,
                market_id=leg1_in.market_id,
                selection_id=leg1_in.selection_id,
                confirmed_at=leg1_in.confirmed_at,
                status=leg1_in.status,
                currency="EUR",
                semantics=live.semantics(opportunity.market, leg1_in) if policy else leg1_in.semantics,
                event_start_at=ev_start_l1,
                is_live=False,
                storno_verified=leg1_in.storno_verified if dry_only_pair else True,
                storno_activated=leg1_in.storno_activated,
                ticket_storno_deadline_at=leg1_in.ticket_storno_deadline_at,
            )
            q2 = LegQuote(
                bookmaker=book2,
                price=coerce_exact_odds(leg2_in.price, "leg2.price"),
                outcome=leg2_in.outcome,
                fixture=leg2_in.fixture,
                market_id=leg2_in.market_id,
                selection_id=leg2_in.selection_id,
                confirmed_at=leg2_in.confirmed_at,
                status=leg2_in.status,
                currency="EUR",
                semantics=live.semantics(opportunity.market, leg2_in) if policy else leg2_in.semantics,
                event_start_at=ev_start_l2,
                is_live=False,
                storno_verified=leg2_in.storno_verified,
                storno_activated=leg2_in.storno_activated,
                ticket_storno_deadline_at=leg2_in.ticket_storno_deadline_at,
            )

            ev_meta = EventIdentity(
                event_id=opportunity.opportunity_id,
                canonical_id=live.match_record(opportunity)['canonical_id'] or opportunity.opportunity_id,
                sport=opportunity.sport,
                home=opportunity.home,
                away=opportunity.away,
                start=opportunity.event_start_at,
                legs=(
                    {"bookmaker": book1, "fixture": leg1_in.fixture},
                    {"bookmaker": book2, "fixture": leg2_in.fixture},
                ),
            )
            raw_sett_completed = opportunity.settlement_completed or (
                opportunity.settlement_tiers.get("completed") if isinstance(opportunity.settlement_tiers, Mapping) else None
            ) or "unverified"
            ordered = select_leg_order((q1, q2))
            if policy and ordered[0].original_index == 1:
                raise ValueError('unsafe_leg_order')
            if grant:
                # Admission and the broker call can outlive the original scan.
                # Never backdate the journal relative to the committed slot.
                sampled = self._now()
                if sampled < max(now, reservation.reserved_at):
                    raise ExecutionError("press_clock_regressed")
                clock_now = sampled
            sm = ExecutionStateMachine.plan(
                self.journal,
                next_cmd("plan"),
                execution_id,
                legs=(q1, q2),
                policy=exec_policy,
                now_ts=clock_now,
                pilot_stakes_cents=(planned_s1, planned_s2),
                pilot_min_roi_bp=None if is_dry_run else bp,
                event=ev_meta if is_dry_run and not pilot_v2 else dict(asdict(ev_meta), pilot_plan=pilot_plan,
                    **({"net_terms": grant.terms, "reservation_binding": grant.binding} if grant else {}),
                    **({"receipt_schema": "provider_receipt/v1"} if press_clock else {})),
                detected_at=opportunity.detected_at,
                settlement_completed=raw_sett_completed,
                settlement_status=opportunity.settlement_status,
                # Never falsify upstream identity_verified in the journal snapshot;
                # diagnostic_identity_override is enforced explicitly via exec_policy.require_verified_identity.
                identity_verified=bool(opportunity.identity_verified),
                is_live=False,
            )
            # The reservation and requests stay in gate order. Refuse any discrepancy
            # with the durable plan before preparing either selection.
            for i, (item, saved) in enumerate(zip(ordered, sm.ordered_legs), 1):
                quote = item.leg
                expected = (planned_s1, planned_s2)[item.original_index]
                if (any(getattr(quote, key) != getattr(saved, key)
                        for key in ("bookmaker", "fixture", "market_id", "selection_id", "outcome"))
                        or parse_price_fraction(saved.price) != parse_price_fraction(quote.price)
                        or any(record[f"planned_leg{i}_cents"] != expected
                               or record["planned_worst_net_cents"] != gate.worst_net_cents
                               for record in (sm.snapshot, sm.runtime))):
                    raise ValueError("pilot_plan_mismatch")

            audit.record_step(
                bookmaker="engine",
                state=sm.state.value,
                action="plan_execution",
                outcome="planned",
                expected_odds=q1.price,
                stake_cents=gate.leg1_stake_cents + gate.leg2_stake_cents,
                meta={
                    "mode": run_mode,
                    "leg1_stake_cents": gate.leg1_stake_cents,
                    "leg2_stake_cents": gate.leg2_stake_cents,
                    "worst_net_cents": gate.worst_net_cents,
                    "unverified_pilot_override": gate.unverified_pilot_override,
                    "unverified_override_reasons": list(gate.unverified_override_reasons),
                    "diagnostic_identity_override": gate.diagnostic_identity_override,
                    "live_would_skip_reasons": list(gate.live_would_skip_reasons),
                    "raw_identity_verified": opportunity.identity_verified,
                    "raw_identity_status": opportunity.identity_status,
                    "raw_settlement": raw_sett_completed,
                },
                ts=clock_now,
            )

            # ------------------------------------------------------------------
            # STEP 1 (R24): Parallel Leg Preparation (both selected bookmakers)
            # + Synchronized Pre-Submit Barrier BEFORE any Submit click!
            # ------------------------------------------------------------------
            exp_odds1 = coerce_exact_odds(q1.price, "q1.price")
            exp_odds2 = coerce_exact_odds(q2.price, "q2.price")

            req_prep1 = PilotPrepareRequest(
                attempt_id=attempt_id,
                execution_id=execution_id,
                command_id=next_cmd("prep_leg1"),
                leg_role=LegRole.LEG1,
                bookmaker=book1,
                stake_cents=planned_s1,
                expected_odds=exp_odds1,
                min_acceptable_odds=exp_odds1,
                requested_at=clock_now,
                match_url=leg1_in.match_url,
                match_name=leg1_in.event_name or match_name,
                market=leg1_in.market_name or opportunity.market,
                selection=leg1_in.selection_name or leg1_in.outcome,
                outcome=leg1_in.outcome,
                fixture=leg1_in.fixture,
                market_id=leg1_in.market_id,
                selection_id=leg1_in.selection_id,
                event_start_at=ev_start_l1,
            )
            req_prep2 = PilotPrepareRequest(
                attempt_id=attempt_id,
                execution_id=execution_id,
                command_id=next_cmd("prep_leg2"),
                leg_role=LegRole.LEG2,
                bookmaker=book2,
                stake_cents=planned_s2,
                expected_odds=exp_odds2,
                min_acceptable_odds=exp_odds2,
                requested_at=clock_now,
                match_url=leg2_in.match_url,
                match_name=leg2_in.event_name or match_name,
                market=leg2_in.market_name or opportunity.market,
                selection=leg2_in.selection_name or leg2_in.outcome,
                outcome=leg2_in.outcome,
                fixture=leg2_in.fixture,
                market_id=leg2_in.market_id,
                selection_id=leg2_in.selection_id,
                event_start_at=ev_start_l2,
            )

            def _extract_leg_wf(
                prep_res: PilotPrepareResult,
                *,
                fallback_started_at: float,
                fallback_elapsed_ms: float,
                fallback_ready_at: float | None,
            ) -> dict[str, Any]:
                meta = prep_res.metadata if isinstance(prep_res.metadata, Mapping) else {}
                timings = meta.get("timings") if isinstance(meta.get("timings"), Mapping) else {}
                bmode = str(meta.get("browser_mode") or "cold_fallback").strip().lower()
                if bmode not in ("warm", "cold_fallback"):
                    bmode = "cold_fallback"
                bready = meta.get("browser_ready_ms")
                if bready is None and bmode == "warm":
                    bready = 0.0
                out_lbl = (
                    prep_res.anomaly_code.value.upper()
                    if prep_res.anomaly_code in CRITICAL_HALT_ANOMALIES
                    else prep_res.status.value
                )
                ready_at = _anchor_ts(
                    timings.get("ready_for_submit_at"),
                    fallback=fallback_ready_at if prep_res.status in (PrepareStatus.READY, PrepareStatus.ODDS_SHIFTED, PrepareStatus.CAPPED) else None,
                )
                return {
                    "browser_mode": bmode,
                    "browser_ready_ms": bready,
                    "open_match_started_at": _anchor_ts(timings.get("open_match_started_at"), fallback=fallback_started_at),
                    "open_match_done_ms": timings.get("open_match_done_ms"),
                    "check_login_ms": timings.get("check_login_ms"),
                    "select_and_odds_ms": timings.get("select_and_odds_ms"),
                    "fill_stake_ms": timings.get("fill_stake_ms"),
                    "ready_for_submit_at": ready_at,
                    "total_prep_ms": timings.get("total_prep_ms") if timings.get("total_prep_ms") is not None else round(fallback_elapsed_ms, 2),
                    "outcome": out_lbl,
                    # Each leg keeps its own cause; the attempt reports only the first one.
                    "reason": None if prep_res.status == PrepareStatus.READY else prep_res.reason,
                }

            parallel_prep_started_at_wf = _wf_now()
            prep_wall_t0 = time.monotonic()

            use_broker_parallel = (
                isinstance(first, UnixSocketBookmakerAdapter)
                and isinstance(second, UnixSocketBookmakerAdapter)
                and first.exec_client is second.exec_client
                and callable(getattr(first.exec_client, "prepare_parallel", None))
            )

            prep1: PilotPrepareResult
            prep2: PilotPrepareResult
            if access_stopped():
                raise PilotDeferError("access_stop")
            # Repeated prepares remain inside the same active attempt, during which
            # no new import grant can be issued. Revoke before either leg can read.
            for book in (book1, book2):
                self.store.begin_sync_read(book)
            if use_broker_parallel:
                assert isinstance(first, UnixSocketBookmakerAdapter)
                assert isinstance(second, UnixSocketBookmakerAdapter)
                pp_resp = first.exec_client.prepare_parallel(
                    attempt_id,
                    {
                        book1: UnixSocketBookmakerAdapter.build_prepare_payload(req_prep1),
                        book2: UnixSocketBookmakerAdapter.build_prepare_payload(req_prep2),
                    },
                )
                parallel_prep_wall_ms_wf = round(max(0.0, (time.monotonic() - prep_wall_t0) * 1000.0), 2)
                if not pp_resp.get("ok"):
                    first._raise_if_broker_error(pp_resp, defer_allowed=True)
                exec_broker_received_at_wf = _anchor_ts(
                    pp_resp.get("exec_broker_received_at"), fallback=exec_broker_received_at_wf
                )
                parallel_prep_started_at_wf = _anchor_ts(
                    pp_resp.get("parallel_prep_started_at"), fallback=parallel_prep_started_at_wf
                )
                if isinstance(pp_resp.get("parallel_prep_wall_ms"), (int, float)):
                    parallel_prep_wall_ms_wf = round(max(0.0, float(pp_resp["parallel_prep_wall_ms"])), 2)
                if isinstance(pp_resp.get("peak_cpu_psi_avg10"), (int, float)):
                    peak_cpu_psi_wf = float(pp_resp["peak_cpu_psi_avg10"])
                if isinstance(pp_resp.get("peak_mem_mib"), (int, float)):
                    peak_mem_mib_wf = float(pp_resp["peak_mem_mib"])
                pp_errors = pp_resp.get("errors") if isinstance(pp_resp.get("errors"), Mapping) else {}
                pp_results = pp_resp.get("results") if isinstance(pp_resp.get("results"), Mapping) else {}
                if pp_errors:
                    # Any deferrable broker guard (cpu_psi_guard/mem_guard/single_flight_busy) -> non-halting defer!
                    lost = {
                        bk
                        for bk in (book1, book2)
                        if isinstance(pp_errors.get(bk), Mapping)
                        and str(pp_errors[bk].get("error") or "") == DRIVER_CONNECTION_LOST_CODE
                    }
                    if lost:
                        _clear_healthy_legs_after_driver_loss(lost)
                    else:
                        _clear_both_betslips_and_park(park=True)
                    failures: list[Exception] = []
                    for _err_bk in (book1, book2):
                        if isinstance(pp_errors.get(_err_bk), Mapping):
                            try:
                                first._raise_if_broker_error(pp_errors[_err_bk], defer_allowed=True)
                            except (PilotDeferError, PilotUnavailableError) as leg_exc:
                                failures.append(leg_exc)
                    _raise_prepare_failure(failures, [
                        UnixSocketBookmakerAdapter.deserialize_prepare_result(bk, pp_results[bk], req)
                        for bk, req in ((book1, req_prep1), (book2, req_prep2))
                        if bk not in pp_errors and isinstance(pp_results.get(bk), Mapping)
                    ])
                if book1 not in pp_results or book2 not in pp_results:
                    _clear_both_betslips_and_park(park=True)
                    raise RuntimeError("prepare_parallel_incomplete_results")
                prep1 = UnixSocketBookmakerAdapter.deserialize_prepare_result(
                    book1, pp_results[book1], req_prep1
                )
                prep2 = UnixSocketBookmakerAdapter.deserialize_prepare_result(
                    book2, pp_results[book2], req_prep2
                )
                done_wall = _wf_now()
                wf_legs[book1] = _extract_leg_wf(
                    prep1,
                    fallback_started_at=parallel_prep_started_at_wf or attempt_start_wall,
                    fallback_elapsed_ms=parallel_prep_wall_ms_wf or 0.0,
                    fallback_ready_at=done_wall,
                )
                wf_legs[book2] = _extract_leg_wf(
                    prep2,
                    fallback_started_at=parallel_prep_started_at_wf or attempt_start_wall,
                    fallback_elapsed_ms=parallel_prep_wall_ms_wf or 0.0,
                    fallback_ready_at=done_wall,
                )
            else:
                def _run_local_prep(ad: PilotBookmakerAdapter, req_obj: PilotPrepareRequest) -> tuple[PilotPrepareResult | None, Exception | None, float, float, float]:
                    t_start_wall = _wf_now()
                    t0 = time.monotonic()
                    try:
                        if access_stopped():
                            raise PilotDeferError("access_stop")
                        res_obj = ad.prepare_leg(req_obj, audit=audit)
                        return res_obj, None, t_start_wall, round((time.monotonic() - t0) * 1000.0, 2), _wf_now()
                    except Exception as exc_obj:  # noqa: BLE001
                        return None, exc_obj, t_start_wall, round((time.monotonic() - t0) * 1000.0, 2), _wf_now()

                with ThreadPoolExecutor(max_workers=2, thread_name_prefix="pilot-prep") as prep_pool:
                    fut1 = prep_pool.submit(_run_local_prep, first, req_prep1)
                    fut2 = prep_pool.submit(_run_local_prep, second, req_prep2)
                    p1_res, p1_exc, p1_st, p1_ms, p1_fin = fut1.result()
                    p2_res, p2_exc, p2_st, p2_ms, p2_fin = fut2.result()
                local_preps[book1] = p1_res
                local_preps[book2] = p2_res
                parallel_prep_wall_ms_wf = round(max(0.0, (time.monotonic() - prep_wall_t0) * 1000.0), 2)

                if p1_res is not None:
                    wf_legs[book1] = _extract_leg_wf(
                        p1_res, fallback_started_at=p1_st, fallback_elapsed_ms=p1_ms, fallback_ready_at=p1_fin
                    )
                elif p1_exc is not None:
                    wf_legs[book1] = {
                        "browser_mode": "cold_fallback",
                        "open_match_started_at": p1_st,
                        "total_prep_ms": p1_ms,
                        "outcome": type(p1_exc).__name__,
                    }
                if p2_res is not None:
                    wf_legs[book2] = _extract_leg_wf(
                        p2_res, fallback_started_at=p2_st, fallback_elapsed_ms=p2_ms, fallback_ready_at=p2_fin
                    )
                elif p2_exc is not None:
                    wf_legs[book2] = {
                        "browser_mode": "cold_fallback",
                        "open_match_started_at": p2_st,
                        "total_prep_ms": p2_ms,
                        "outcome": type(p2_exc).__name__,
                    }

                if p1_exc is not None or p2_exc is not None:
                    lost = {
                        bk
                        for bk, leg_exc in ((book1, p1_exc), (book2, p2_exc))
                        if isinstance(leg_exc, PilotUnavailableError) and leg_exc.code == DRIVER_CONNECTION_LOST_CODE
                    }
                    if lost:
                        _clear_healthy_legs_after_driver_loss(lost)
                    else:
                        _clear_both_betslips_and_park(park=True)
                    _raise_prepare_failure([e for e in (p1_exc, p2_exc) if e is not None],
                                           [r for r in (p1_res, p2_res) if r is not None])
                assert p1_res is not None and p2_res is not None
                prep1, prep2 = p1_res, p2_res

            clock_now = max(clock_now, prep1.observed_at, prep2.observed_at)
            self._refresh_session_from_prepare_meta(book1, prep1, clock_now)
            self._refresh_session_from_prepare_meta(book2, prep2, clock_now)
            for detail, prep in zip(leg_details, (prep1, prep2)):
                detail.update(prepare=prep.status.value, prepared_at=prep.observed_at,
                              diagnostic=prep.metadata.get('diagnostic', {}),
                              prepared_cents=prep.metadata.get('prepared_stake_cents'),
                              error=sanitize_pilot_text(prep.reason or '') if prep.status != PrepareStatus.READY else '')
            leg1_obs_odds = prep1.live_odds
            leg2_obs_odds = prep2.live_odds
            if prep1.storno_available is not None:
                leg1_storno_activated = prep1.storno_available
            if prep1.ticket_storno_deadline_at is not None:
                leg1_ticket_deadline_at = min(t for t in (leg1_ticket_deadline_at, prep1.ticket_storno_deadline_at)
                                              if t is not None)

            # ------------------------------------------------------------------
            # SYNCHRONIZED PRE-SUBMIT BARRIER (0 submits if EITHER leg failed,
            # dropped <= 0 EUR, hit critical anomaly, or STOP/HALT fired!)
            # ------------------------------------------------------------------
            def _policy_blocks(snapshot: PilotConfigState) -> list[str]:
                # Never continue on behalf of an attempt already closed by
                # recovery. In particular, do not overwrite its terminal row.
                if snapshot.active_attempt_id != attempt_id:
                    raise PilotConflictError("attempt_not_active", "Pilot attempt is no longer active")
                reasons: list[str] = []
                if access_stopped():
                    reasons.append("access_stop")
                if not is_dry_run and snapshot.dry_run:
                    reasons.append("dry_run_enabled")
                if not is_dry_run:
                    try:
                        saved = self.journal.get_execution(execution_id).snapshot
                        self.journal.submit_plan(execution_id, saved)
                        unchanged = (saved["event"]["pilot_plan"] == pilot_plan
                                     == pilot_settlement.build_plan(opportunity, (leg1_in, leg2_in),
                                                                    (planned_s1, planned_s2), pilot_v2=pilot_v2))
                        if grant:
                            unchanged &= (saved["event"]["net_terms"] == grant.terms
                                          and saved["event"]["reservation_binding"] == grant.binding
                                          and saved["pilot_min_roi_bp"] == bp)
                    except (JournalIntegrityError, KeyError, TypeError, ValueError):
                        unchanged = False
                    if (not unchanged or pilot_settlement.risks(pilot_plan, quotes=(q1, q2))
                            or not self._broker_bound(first, second)):
                        reasons.append("settlement_scope_mismatch")
                    for adapter, prepared in ((first, prep1), (second, prep2)):
                        verified = (prepared.metadata.get("receipt_binding_verified")
                                    if isinstance(adapter, UnixSocketBookmakerAdapter)
                                    else getattr(adapter, "receipt_binding_verified", False))
                        if verified is not True:
                            reasons.append("receipt_binding_unverified")
                            break
                if policy and (self.store.live_policy() != policy or snapshot.allow_unverified_pilot):
                    reasons.append('live_policy_changed')
                if snapshot.pilot_policy != cfg.pilot_policy:
                    reasons.append("pilot_policy_changed")
                if not policy and not pilot_v2 and snapshot.max_stake_eur < eff_max_stake_eur:
                    reasons.append("stake_limit_reduced")
                if (
                    gate.unverified_pilot_override
                    and not snapshot.allow_unverified_pilot
                    and not (dry_run_telegram_parity or dry_run_all_matched)
                ):
                    reasons.append("unverified_override_revoked")
                if not is_dry_run and (gate.unverified_pilot_override or gate.diagnostic_identity_override):
                    # LIVE never executes on unverified identity/settlement, even when the
                    # option was armed at attempt start.
                    reasons.append("unverified_override_live_forbidden")
                return reasons

            # Barrier check 1: Critical halt anomalies on either leg -> 0 submits + HALT!
            if prep1.anomaly_code in CRITICAL_HALT_ANOMALIES or prep2.anomaly_code in CRITICAL_HALT_ANOMALIES:
                _clear_both_betslips_and_park(park=True)
                anom_leg_bm = book1 if prep1.anomaly_code in CRITICAL_HALT_ANOMALIES else book2
                anom_prep = prep1 if prep1.anomaly_code in CRITICAL_HALT_ANOMALIES else prep2
                final_anomaly = anom_prep.anomaly_code
                final_status = PilotAttemptStatus.FAILED
                final_reason = anom_prep.reason or f"{anom_leg_bm.lower()}_prepare_anomaly:{anom_prep.anomaly_code.value}"
                if prep1.anomaly_code in CRITICAL_HALT_ANOMALIES:
                    leg1_outcome_label = prep1.anomaly_code.value.upper()
                if prep2.anomaly_code in CRITICAL_HALT_ANOMALIES:
                    leg2_outcome_label = prep2.anomaly_code.value.upper()
                audit.record_step(
                    bookmaker="engine",
                    state=sm.state.value,
                    action="pre_submit_barrier",
                    outcome="halted",
                    error_code=final_anomaly.value,
                    error=final_reason,
                    meta={"parallel_prep_wall_ms": parallel_prep_wall_ms_wf},
                    ts=clock_now,
                )
                sm.abort(next_cmd("abort_barrier_anomaly"), clock_now, reason=final_reason)
                halt_triggered = True
                self._trigger_halt(
                    code=final_anomaly,
                    reason=final_reason,
                    now_ts=clock_now,
                    attempt_id=attempt_id,
                    bookmaker=anom_leg_bm,
                    match=match_name,
                )
                return self._finish(
                    attempt_id=attempt_id,
                    execution_id=execution_id,
                    run_mode=run_mode,
                    status=final_status,
                    sm=sm,
                    allowed=True,
                    gate=gate,
                    counts_for_daily=False,
                    finished_ts=clock_now,
                    write_summary=_write_final_summary,
                    leg1_ticket_id=None,
                    leg2_ticket_id=None,
                    leg1_acc_cents=None,
                    leg2_acc_cents=None,
                    leg1_acc_odds=None,
                    leg2_acc_odds=None,
                    guaranteed_net_cents=None,
                    storno_triggered=False,
                    storno_confirmed=False,
                    anomaly=final_anomaly,
                    halt_triggered=halt_triggered,
                    reason=final_reason,
                    audit_dir=str(audit.attempt_dir),
                )

            # Barrier check 2: Fresh STOP / HALT / KillSwitch / reservation ownership BEFORE submit!
            ks_bar, ks_bar_reason = self.kill_switch.is_engaged(env=self._env)
            env_live_bar = is_pilot_env_live_allowed(self._env)
            cfg_bar = self.store.get_config()
            bar_abort_reasons = _policy_blocks(cfg_bar)
            if not is_dry_run:
                decision_ts = max(clock_now, self._now(now_ts))
                if bratislava_local_dt(decision_ts).date() != bratislava_local_dt(now).date():
                    bar_abort_reasons.append("reservation_day_changed")
                if not env_live_bar:
                    bar_abort_reasons.append("master_env_disabled")
                if not cfg_bar.live_enabled:
                    bar_abort_reasons.append("live_disabled")
            else:
                if single_dry_when_off:
                    if env_live_bar:
                        bar_abort_reasons.append("single_dry_run_requires_hard_dry")
                    if cfg_bar.live_enabled:
                        bar_abort_reasons.append("single_dry_run_blocked_in_live")
                elif not cfg_bar.dry_run and not cfg_bar.live_enabled:
                    bar_abort_reasons.append("dry_run_disabled")
            if ks_bar:
                bar_abort_reasons.append(f"kill_switch_engaged:{ks_bar_reason}")
            if cfg_bar.halted:
                bar_abort_reasons.append("pilot_halted")

            if bar_abort_reasons:
                _clear_both_betslips_and_park(park=True)
                final_reason = ",".join(bar_abort_reasons)
                leg1_outcome_label = "PRE_SUBMIT_ABORTED"
                leg2_outcome_label = "PRE_SUBMIT_ABORTED"
                audit.record_step(
                    bookmaker="engine",
                    state=sm.state.value,
                    action="pre_submit_barrier",
                    outcome="aborted_stop",
                    error=final_reason,
                    meta={"parallel_prep_wall_ms": parallel_prep_wall_ms_wf},
                    ts=clock_now,
                )
                sm.abort(next_cmd("abort_barrier_stop"), clock_now, reason=final_reason)
                return self._finish(
                    attempt_id=attempt_id,
                    execution_id=execution_id,
                    run_mode=run_mode,
                    status=PilotAttemptStatus.ABORTED,
                    sm=sm,
                    allowed=True,
                    gate=gate,
                    counts_for_daily=False,
                    finished_ts=clock_now,
                    write_summary=_write_final_summary,
                    leg1_ticket_id=None,
                    leg2_ticket_id=None,
                    leg1_acc_cents=None,
                    leg2_acc_cents=None,
                    leg1_acc_odds=None,
                    leg2_acc_odds=None,
                    guaranteed_net_cents=None,
                    storno_triggered=False,
                    storno_confirmed=False,
                    anomaly=PilotAnomalyCode.NONE,
                    halt_triggered=False,
                    reason=final_reason,
                    audit_dir=str(audit.attempt_dir),
                )

            # Barrier check 3: Both legs open & ready (no REJECTED / UNCERTAIN / missing odds / storno off)
            barrier_fail_reason: str | None = None
            if prep1.status in (PrepareStatus.REJECTED, PrepareStatus.UNCERTAIN) or prep1.live_odds is None:
                barrier_fail_reason = prep1.reason or f"leg1_prepare_{prep1.status.value.lower()}"
                leg1_outcome_label = prep1.status.value
            elif not dry_only_pair and (
                prep1.storno_available is False or (not is_dry_run and prep1.storno_available is not True)
            ):
                barrier_fail_reason = "leg1_storno_not_activated_on_betslip"
                leg1_outcome_label = "STORNO_UNAVAILABLE"
            elif prep2.status in (PrepareStatus.REJECTED, PrepareStatus.UNCERTAIN) or prep2.live_odds is None:
                barrier_fail_reason = prep2.reason or f"leg2_prepare_{prep2.status.value.lower()}"
                leg2_outcome_label = prep2.status.value
            elif prep1.max_stake_cents is not None and prep1.max_stake_cents < planned_s1:
                barrier_fail_reason = f"leg1_prepare_capped_below_planned:{prep1.max_stake_cents}<{planned_s1}"
                leg1_outcome_label = "CAPPED_ABORT"
            elif prep2.max_stake_cents is not None and prep2.max_stake_cents < planned_s2:
                barrier_fail_reason = f"leg2_prepare_capped_below_planned:{prep2.max_stake_cents}<{planned_s2}"
                leg2_outcome_label = "CAPPED_ABORT"
            elif is_dry_run and PrepareStatus.CAPPED in (prep1.status, prep2.status):
                barrier_fail_reason = "prepare_capped"

            if barrier_fail_reason is not None:
                _clear_both_betslips_and_park(park=True)
                audit.record_step(
                    bookmaker="engine",
                    state=sm.state.value,
                    action="pre_submit_barrier",
                    outcome="aborted_leg_failed",
                    error=barrier_fail_reason,
                    meta={"parallel_prep_wall_ms": parallel_prep_wall_ms_wf},
                    ts=clock_now,
                )
                sm.abort(next_cmd("abort_barrier_leg"), clock_now, reason=barrier_fail_reason)
                return self._finish(
                    attempt_id=attempt_id,
                    execution_id=execution_id,
                    run_mode=run_mode,
                    status=PilotAttemptStatus.ABORTED,
                    sm=sm,
                    allowed=True,
                    gate=gate,
                    counts_for_daily=False,
                    finished_ts=clock_now,
                    write_summary=_write_final_summary,
                    leg1_ticket_id=None,
                    leg2_ticket_id=None,
                    leg1_acc_cents=None,
                    leg2_acc_cents=None,
                    leg1_acc_odds=None,
                    leg2_acc_odds=None,
                    guaranteed_net_cents=None,
                    storno_triggered=False,
                    storno_confirmed=False,
                    anomaly=PilotAnomalyCode.NONE,
                    halt_triggered=False,
                    reason=barrier_fail_reason,
                    audit_dir=str(audit.attempt_dir),
                )

            assert prep1.live_odds is not None and prep2.live_odds is not None
            eff_l1_odds = prep1.live_odds
            eff_l2_odds = prep2.live_odds

            # Barrier check 4: Re-verify combined odds within the active pair cap.
            l1_cap_eur = (prep1.max_stake_cents // 100) if prep1.max_stake_cents is not None else None
            l2_cap_eur = (prep2.max_stake_cents // 100) if prep2.max_stake_cents is not None else None
            if pilot_v2:
                # The grant binds the allocation. Re-solving after preparation could authorize a
                # different stake from the one visible in a betslip.
                solved_barrier = w_after_barrier = None
                if (all(cap is None or cap * 100 >= amount for cap, amount in (
                        (l1_cap_eur, planned_s1), (l2_cap_eur, planned_s2)))
                        and parse_price_fraction(eff_l1_odds) == parse_price_fraction(leg1_in.price)
                        and parse_price_fraction(eff_l2_odds) == parse_price_fraction(leg2_in.price)):
                    try:
                        w_after_barrier = (grant.check_net(eff_l1_odds, eff_l2_odds).net_cents if grant else
                                           worst_net_cents(planned_s1, eff_l1_odds, planned_s2, eff_l2_odds))
                        solved_barrier = (planned_s1, planned_s2, w_after_barrier, gate.actual_roi_pct)
                    except live.NetVeto:
                        pass
            elif grant:
                try:
                    solved_barrier = live.net_allocation(eff_l1_odds, eff_l2_odds, eff_max_stake_eur, bp,
                                                         l1_cap_eur, l2_cap_eur, **grant.terms)
                    w_after_barrier = live.check_net(planned_s1, eff_l1_odds, planned_s2, eff_l2_odds,
                                                     bp, **grant.terms).net_cents
                except live.NetVeto:
                    solved_barrier = w_after_barrier = None
            else:
                solved_barrier = live.allocation(eff_l1_odds, eff_l2_odds, eff_max_stake_eur, bp,
                    l1_cap_eur, l2_cap_eur) if policy else solve_whole_euro_pilot_stakes(
                    eff_l1_odds, eff_l2_odds, max_stake_eur=eff_max_stake_eur,
                    leg1_max_eur=l1_cap_eur, leg2_max_eur=l2_cap_eur)
                w_after_barrier = worst_net_cents(planned_s1, eff_l1_odds, planned_s2, eff_l2_odds)
            dry_rehearsal_barrier = False
            barrier_odds_ok = solved_barrier is not None and w_after_barrier is not None and w_after_barrier > 0
            if policy or pilot_v2:
                barrier_odds_ok = barrier_odds_ok and live.eligible(w_after_barrier, planned_s1 + planned_s2, bp)
            if (
                not barrier_odds_ok
                and eff_dry_only
                and "no_profitable_whole_euro_allocation" in gate.live_would_skip_reasons
            ):
                f_l1 = parse_price_fraction(eff_l1_odds)
                f_l2 = parse_price_fraction(eff_l2_odds)
                if f_l1 is not None and f_l2 is not None and f_l1 > 1 and f_l2 > 1:
                    if (Fraction(1, 1) / f_l1 + Fraction(1, 1) / f_l2) < Fraction(1, 1):
                        barrier_odds_ok = True
                        dry_rehearsal_barrier = True
            if not barrier_odds_ok:
                _clear_both_betslips_and_park(park=True)
                final_reason = (
                    "leg1_live_odds_shift_non_positive"
                    if (worst_net_cents(planned_s1, eff_l1_odds, planned_s2, exp_odds2) or 0) <= 0
                    else "barrier_combined_live_odds_non_positive"
                )
                if policy and w_after_barrier is not None and w_after_barrier > 0:
                    final_reason = 'post_rounding_roi_below_floor'
                for i, (actual, expected) in enumerate(((eff_l1_odds, exp_odds1), (eff_l2_odds, exp_odds2))):
                    leg_details[i]['error'] = 'odds_shift' if actual < expected else final_reason
                leg1_outcome_label = 'ODDS_SHIFTED_ABORT' if eff_l1_odds < exp_odds1 else 'ALLOCATION_ABORT'
                leg2_outcome_label = 'ODDS_SHIFTED_ABORT' if eff_l2_odds < exp_odds2 else 'ALLOCATION_ABORT' 
                audit.record_step(
                    bookmaker="engine",
                    state=sm.state.value,
                    action="pre_submit_barrier",
                    outcome="aborted_odds_dropped",
                    expected_odds=exp_odds1,
                    observed_odds=eff_l1_odds,
                    error=final_reason,
                    meta={
                        "leg1_live_odds": str(eff_l1_odds),
                        "leg2_live_odds": str(eff_l2_odds),
                        "worst_net_cents": w_after_barrier,
                        "parallel_prep_wall_ms": parallel_prep_wall_ms_wf,
                    },
                    ts=clock_now,
                )
                sm.abort(next_cmd("abort_barrier_odds"), clock_now, reason=final_reason)
                return self._finish(
                    attempt_id=attempt_id,
                    execution_id=execution_id,
                    run_mode=run_mode,
                    status=PilotAttemptStatus.ABORTED,
                    sm=sm,
                    allowed=True,
                    gate=gate,
                    counts_for_daily=False,
                    finished_ts=clock_now,
                    write_summary=_write_final_summary,
                    leg1_ticket_id=None,
                    leg2_ticket_id=None,
                    leg1_acc_cents=None,
                    leg2_acc_cents=None,
                    leg1_acc_odds=None,
                    leg2_acc_odds=None,
                    guaranteed_net_cents=w_after_barrier,
                    storno_triggered=False,
                    storno_confirmed=False,
                    anomaly=PilotAnomalyCode.NONE,
                    halt_triggered=False,
                    reason=final_reason,
                    audit_dir=str(audit.attempt_dir),
                )

            # Synchronized Pre-Submit Barrier PASSED!
            barrier_passed_at_wf = _wf_now()
            audit.record_step(
                bookmaker="engine",
                state=sm.state.value,
                action="pre_submit_barrier",
                outcome="passed",
                expected_odds=exp_odds1,
                observed_odds=eff_l1_odds,
                stake_cents=planned_s1 + planned_s2,
                meta={
                    "leg1_live_odds": str(eff_l1_odds),
                    "leg2_live_odds": str(eff_l2_odds),
                    "worst_net_cents": w_after_barrier,
                    "parallel_prep_wall_ms": parallel_prep_wall_ms_wf,
                    "leg1_browser_mode": wf_legs[book1].get("browser_mode"),
                    "leg2_browser_mode": wf_legs[book2].get("browser_mode"),
                    **({"dry_run_rehearsal_barrier": True} if dry_rehearsal_barrier else {}),
                },
                ts=clock_now,
            )

            # ------------------------------------------------------------------
            # DRY-RUN BRANCH (BOTH legs already prepared — 0 submit clicks!)
            # ------------------------------------------------------------------
            if is_dry_run:
                if access_stopped():
                    final_status = PilotAttemptStatus.ABORTED
                    final_reason = "access_stop"
                    sm.abort(next_cmd("abort_dry_access_stop"), clock_now, reason=final_reason)
                elif dry_only_pair or pilot_v2:
                    # No submit RPC (even simulated) on either side of any dry-only rehearsal.
                    leg1_outcome_label = leg2_outcome_label = PilotSubmitStatus.DRY_RUN_STOPPED.value
                    final_status = PilotAttemptStatus.DRY_RUN_COMPLETE
                    final_reason = "dry_run_stop_before_submit"
                    audit.record_step(bookmaker="engine", state=sm.state.value, action="dry_run_halt",
                                      outcome=final_reason, ts=clock_now)
                else:
                    sub1_dry = first.submit_leg(
                        PilotSubmitRequest(
                            attempt_id=attempt_id,
                            execution_id=execution_id,
                            intent_id=f"{execution_id}:DRY_LEG1",
                            command_id=next_cmd("dry_submit_leg1"),
                            leg_role=LegRole.LEG1,
                            bookmaker=book1,
                            stake_cents=planned_s1,
                            expected_odds=eff_l1_odds,
                            min_acceptable_odds=eff_l1_odds,
                            submitted_at=clock_now,
                            prepare_token=prep1.prepare_token,
                            armed_token=None,
                            match_url=leg1_in.match_url,
                            match_name=match_name,
                            market=leg1_in.market_name or opportunity.market,
                            selection=leg1_in.selection_name or leg1_in.outcome,
                            outcome=leg1_in.outcome,
                            fixture=leg1_in.fixture,
                            market_id=leg1_in.market_id,
                            selection_id=leg1_in.selection_id,
                        ),
                        dry_run=True,
                        audit=audit,
                    )
                    clock_now = max(clock_now, sub1_dry.observed_at)
                    leg1_outcome_label = sub1_dry.status.value
                    if sub1_dry.anomaly_code in CRITICAL_HALT_ANOMALIES or sub1_dry.status != PilotSubmitStatus.DRY_RUN_STOPPED:
                        final_anomaly = (
                            sub1_dry.anomaly_code
                            if sub1_dry.anomaly_code != PilotAnomalyCode.NONE
                            else PilotAnomalyCode.UNCERTAIN
                        )
                        final_status = PilotAttemptStatus.FAILED
                        final_reason = sub1_dry.reason or f"dry_run_leg1_unexpected:{sub1_dry.status.value}"
                        sm.abort(next_cmd("abort_dry_leg1_unexpected"), clock_now, reason=final_reason)
                        halt_triggered = True
                        self._trigger_halt(
                            code=final_anomaly,
                            reason=final_reason,
                            now_ts=clock_now,
                            attempt_id=attempt_id,
                            bookmaker=book1,
                            ticket_id=sub1_dry.ticket_id,
                            match=match_name,
                        )
                    elif access_stopped():
                        final_status = PilotAttemptStatus.ABORTED
                        final_reason = "access_stop"
                        sm.abort(next_cmd("abort_dry_access_stop"), clock_now, reason=final_reason)
                    else:
                        sub2_dry = second.submit_leg(
                            PilotSubmitRequest(
                                attempt_id=attempt_id,
                                execution_id=execution_id,
                                intent_id=f"{execution_id}:DRY_LEG2",
                                command_id=next_cmd("dry_submit_leg2"),
                                leg_role=LegRole.LEG2,
                                bookmaker=book2,
                                stake_cents=planned_s2,
                                expected_odds=eff_l2_odds,
                                min_acceptable_odds=eff_l2_odds,
                                submitted_at=clock_now,
                                prepare_token=prep2.prepare_token,
                                armed_token=None,
                                match_url=leg2_in.match_url,
                                match_name=match_name,
                                market=leg2_in.market_name or opportunity.market,
                                selection=leg2_in.selection_name or leg2_in.outcome,
                                outcome=leg2_in.outcome,
                                fixture=leg2_in.fixture,
                                market_id=leg2_in.market_id,
                                selection_id=leg2_in.selection_id,
                            ),
                            dry_run=True,
                            audit=audit,
                        )
                        clock_now = max(clock_now, sub2_dry.observed_at)
                        leg2_outcome_label = sub2_dry.status.value
                        if sub2_dry.anomaly_code in CRITICAL_HALT_ANOMALIES or sub2_dry.status != PilotSubmitStatus.DRY_RUN_STOPPED:
                            final_anomaly = (
                                sub2_dry.anomaly_code
                                if sub2_dry.anomaly_code != PilotAnomalyCode.NONE
                                else PilotAnomalyCode.UNCERTAIN
                            )
                            final_status = PilotAttemptStatus.FAILED
                            final_reason = sub2_dry.reason or f"dry_run_leg2_unexpected:{sub2_dry.status.value}"
                            sm.abort(next_cmd("abort_dry_leg2_unexpected"), clock_now, reason=final_reason)
                            halt_triggered = True
                            self._trigger_halt(
                                code=final_anomaly,
                                reason=final_reason,
                                now_ts=clock_now,
                                attempt_id=attempt_id,
                                bookmaker=book2,
                                ticket_id=sub2_dry.ticket_id,
                                match=match_name,
                            )
                        else:
                            final_status = PilotAttemptStatus.DRY_RUN_COMPLETE
                            final_reason = "dry_run_stop_before_submit"

                # Cleanup is attempted after every dry-run exit. A failed/unverified
                # cleanup must never be reported as DRY_RUN_COMPLETE, but must not
                # mask a higher-priority FAILED/HALT, trigger a financial HALT, or
                # retry/double-submit anything.
                cleanup_attempted, cleanup_verified, cleanup_reason = _clear_both_betslips_and_park(park=True)
                if final_status == PilotAttemptStatus.DRY_RUN_COMPLETE:
                    if (dry_only_pair or pilot_v2 or cleanup_attempted) and not cleanup_verified:
                        final_status = PilotAttemptStatus.ABORTED
                        final_reason = f"dry_run_cleanup_incomplete:{cleanup_reason or 'unverified'}"
                        audit.record_step(
                            bookmaker="engine",
                            state=sm.state.value,
                            action="dry_run_cleanup",
                            outcome="incomplete",
                            error_code="dry_run_cleanup_incomplete",
                            error=cleanup_reason,
                            ts=clock_now,
                        )
                    sm.abort(next_cmd("abort_dry_run"), clock_now, reason=final_reason)
                return self._finish(
                    attempt_id=attempt_id,
                    execution_id=execution_id,
                    run_mode=run_mode,
                    status=final_status,
                    sm=sm,
                    allowed=True,
                    gate=gate,
                    counts_for_daily=False,
                    finished_ts=clock_now,
                    write_summary=_write_final_summary,
                    leg1_ticket_id=None,
                    leg2_ticket_id=None,
                    leg1_acc_cents=None,
                    leg2_acc_cents=None,
                    leg1_acc_odds=None,
                    leg2_acc_odds=None,
                    guaranteed_net_cents=w_after_barrier,
                    storno_triggered=False,
                    storno_confirmed=False,
                    anomaly=final_anomaly,
                    halt_triggered=halt_triggered,
                    reason=final_reason,
                    audit_dir=str(audit.attempt_dir),
                )

            # ------------------------------------------------------------------
            fortuna, nike = first, second
            # STEP 2: LIVE Pre-Submit Safety Re-Check + STRICTLY SEQUENTIAL Submit Leg 1 (FortunaSK)
            # ------------------------------------------------------------------
            ks_now, ks_now_reason = self.kill_switch.is_engaged(env=self._env)
            env_live_now = is_pilot_env_live_allowed(self._env)
            cfg_now = self.store.get_config()
            pre_abort_reasons = _policy_blocks(cfg_now)
            price_until = None if pilot_v2 else min(float(l.confirmed_at) + (15 if gate.actual_roi_pct >= 10 else 30)
                              for l in opportunity.legs)
            first_deadline = second_deadline = None
            if press_clock:
                try:
                    reserve = storno_reserve(pilot_v2=pilot_v2)
                    window_s = receipt_window_seconds(book1)
                    bounds = dict(plan_at=planned_storno_at,
                                  preparation_at=prep1.ticket_storno_deadline_at,
                                  start1_at=ev_start_l1, start2_at=ev_start_l2,
                                  publication_at=None if pilot_v2 else opportunity.extra.get("actionable_until"),
                                  pilot_v2=pilot_v2, other_at=(grant.expires_at,) if pilot_v2 else (),
                                  price_at=price_until, identity_at=opportunity.identity_valid_until)
                    first_deadline = PressDeadline.first(**bounds, journal_max_at=clock_now)
                    if window_s <= reserve:
                        raise ValueError("press_deadline_expired")
                    # Preserve the cancellation budget through the physical press, even if
                    # the journal or proof handshake consumes the remaining preparation time.
                    first_deadline = replace(first_deadline, press_deadline_at=min(
                        first_deadline.press_deadline_at,
                        min(bounds["plan_at"], bounds["preparation_at"], ev_start_l1) - reserve))
                    press_clock.check(first_deadline.press_deadline_at, clock_now)
                except ValueError as exc:
                    pre_abort_reasons.append(str(exc))
            # The reserved slot belongs to started_at's Bratislava day.
            # Do not open a new exposure under yesterday's reservation.
            # Never interrupt an existing exposure merely due to midnight.
            if not pre_abort_reasons and not ks_now and env_live_now and not cfg_now.halted and cfg_now.live_enabled:
                block = self._risk_block(opportunity.opportunity_id, {book1: planned_s1, book2: planned_s2}, "LEG1", grant)
                if block:
                    pre_abort_reasons.append(block)
            decision_ts = clock_now = max(clock_now, self._now())
            if (prep1.storno_available is not True or prep1.status == PrepareStatus.CAPPED
                    or prep2.status == PrepareStatus.CAPPED or not _remaining_storno_sec(
                        book1,
                        decision_ts,
                        decision_ts,
                        event_start_at=ev_start_l1,
                        ticket_deadline_at=leg1_ticket_deadline_at,
                        storno_activated=prep1.storno_available,
                    )):
                pre_abort_reasons.append("leg1_unprotected_or_limit_reduced")
            if bratislava_local_dt(decision_ts).date() != bratislava_local_dt(now).date():
                pre_abort_reasons.append("reservation_day_changed")
            if ks_now or not env_live_now or cfg_now.halted or not cfg_now.live_enabled or pre_abort_reasons:
                _clear_both_betslips_and_park(park=True)
                if ks_now:
                    pre_abort_reasons.append(f"kill_switch_engaged:{ks_now_reason}")
                if not env_live_now:
                    pre_abort_reasons.append("master_env_disabled")
                if cfg_now.halted:
                    pre_abort_reasons.append("pilot_halted")
                if not cfg_now.live_enabled:
                    pre_abort_reasons.append("live_disabled")
                final_reason = ",".join(pre_abort_reasons)
                leg1_outcome_label = "PRE_SUBMIT_ABORTED"
                sm.abort(next_cmd("abort_pre_submit_recheck"), clock_now, reason=final_reason)
                return self._finish(
                    attempt_id=attempt_id,
                    execution_id=execution_id,
                    run_mode=run_mode,
                    status=PilotAttemptStatus.ABORTED,
                    sm=sm,
                    allowed=True,
                    gate=gate,
                    counts_for_daily=False,
                    finished_ts=clock_now,
                    write_summary=_write_final_summary,
                    leg1_ticket_id=None,
                    leg2_ticket_id=None,
                    leg1_acc_cents=None,
                    leg2_acc_cents=None,
                    leg1_acc_odds=None,
                    leg2_acc_odds=None,
                    guaranteed_net_cents=None,
                    storno_triggered=False,
                    storno_confirmed=False,
                    anomaly=PilotAnomalyCode.NONE,
                    halt_triggered=False,
                    reason=final_reason,
                    audit_dir=str(audit.attempt_dir),
                )

            def current_balances():
                # Both preparations are reread, including the refreshed second leg after acceptance.
                # Never place the raw page observations in a journal or audit payload.
                return (prep1.page_balance, prep2.page_balance) if pilot_v2 else balances

            def claim(phase, intent, amount):
                args = (attempt_id, opportunity.opportunity_id, phase, intent, amount, clock_now)
                if not grant:
                    return self.store.claim_submit(*args)
                grant.current(self._exec_client)
                with self.ledger_bridge.submission_snapshot() as db:
                    self.store.claim_submit(*args, grant=grant, check_finance=lambda:
                        grant.check_tx(self.ledger_bridge, db, self.store, current_balances(), policy, phase))
                    claimed_phases.add(phase)

            def within_exposure(stakes, lease):
                from contextlib import ExitStack
                with ExitStack() as preflight:
                    db = (lease if lease is not None else preflight).enter_context(self.ledger_bridge.submission_snapshot())
                    if grant:
                        with self.store._sync_transaction(guard=True):
                            grant.check_tx(self.ledger_bridge, db, self.store, current_balances(), policy,
                                "LEG1" if book1 in stakes else "LEG2", claimed=lease is not None)
                    blockers = self.ledger_blockers(pair=pair) if pilot_v2 else self.ledger_blockers()
                    if blockers:
                        return False
                    # A manual ticket can appear after state-machine admission.
                    tickets = self.ledger_bridge.open_positions(pair)
                    if book1 not in stakes and not live.open_first_leg(
                            tickets, attempt_id, leg1_bt_op_id, leg1_bt_ticket_id, book1,
                            leg1_ticket_id, leg1_acc_cents, leg1_acc_odds):
                        return False
                    prior = self.store.positions(attempt_id, tickets)
                    if live.risk_reason(live.match_record(opportunity), prior):
                        return False
                    exposure = self.ledger_bridge.exposure_cents(require_active=tuple(stakes),
                        **({"require_opening": False} if pilot_v2 else {}))
                    return not self.store.exposure_block(exposure, stakes, grant=grant)

            def positions():
                tickets = self.ledger_bridge.open_positions(pair)
                return live.exposures(self.store.positions(attempt_id, tickets), live.match_record(opportunity))

            def direct_overfill(mark, index, sub, deadline):
                proof = sub.provider_proof
                delivered = dict(ticket_id=sub.ticket_id, intent_id=proof.intent_id,
                    pressed_at=sub.pressed_at, observed_at=proof.observed_at, press_deadline=asdict(deadline))
                mark(next_cmd("overfill_delivery"), proof.observed_at, reason="external_overfill",
                     pending_delivery=delivered)
                sm.escalate_overfill(next_cmd("overfill"), clock_now, index, proof)

            def reconcile_pending(adapter, request, sub):
                """HALT is already durable. One read may prove the outcome, never resume dispatch."""
                nonlocal clock_now
                leg1 = request.leg_role is LegRole.LEG1
                mark = sm.mark_leg1_uncertain if leg1 else sm.mark_leg2_uncertain
                reconcile = sm.reconcile_leg1 if leg1 else sm.reconcile_leg2
                phase = request.leg_role.value.lower()
                pending = sub.pending_delivery if press_clock else None
                mark(next_cmd("uncertain_" + phase), clock_now, reason=final_reason, pending_delivery=pending)
                if pending and not access_stopped() and self.store.get_config().halted:
                    try:
                        queried = self._now()
                        if queried < self.journal.max_recorded_at(execution_id):
                            raise ExecutionError("press_clock_regressed")
                        res = adapter.query_ticket_status(TicketStatusRequest(
                            execution_id, request.intent_id, request.bookmaker, queried,
                            ticket_id=pending["ticket_id"], leg_role=request.leg_role,
                            expected_stake_cents=request.stake_cents), audit=audit)
                        received = self._now()
                        if (type(res) is not PilotTicketStatusResult or res.provider_proof is None
                                or res.anomaly_code != PilotAnomalyCode.NONE or res.dual_proof is not None
                                or not queried <= res.observed_at <= received
                                or res.bookmaker != request.bookmaker
                                or res.status not in (TicketStatus.CONFIRMED, TicketStatus.CAPPED, TicketStatus.REJECTED)):
                            raise ExecutionError("receipt_unbound")
                        if res.status != TicketStatus.REJECTED and (
                                res.ticket_id != pending["ticket_id"]
                                or (res.status == TicketStatus.CAPPED) != (res.accepted_cents < request.stake_cents)):
                            raise ExecutionError("receipt_terms_invalid")
                        clock_now = received
                        if grant and res.status != TicketStatus.REJECTED and res.accepted_cents > request.stake_cents:
                            proof = res.provider_proof
                            if (proof.accepted_cents != res.accepted_cents or proof.ticket_id != res.ticket_id
                                    or Decimal(proof.accepted_odds) != res.accepted_odds
                                    or proof.accepted_at != res.accepted_at):
                                raise ExecutionError("receipt_terms_invalid")
                            sm.escalate_overfill(next_cmd("history_overfill"), received, 1 if leg1 else 2, proof)
                            return res
                        if res.status != TicketStatus.REJECTED and res.accepted_odds < request.expected_odds:
                            raise ExecutionError("receipt_terms_invalid")
                        outcome = "confirmed" if not leg1 and res.status == TicketStatus.CAPPED else res.status.value.lower()
                        reconcile(next_cmd("history_" + phase), clock_now, outcome=outcome, proof=res.provider_proof,
                                  ticket_id=res.ticket_id, accepted_cents=res.accepted_cents,
                                  accepted_odds=res.accepted_odds, accepted_at=res.accepted_at)
                        return res
                    except (PilotError, ExecutionError, ValueError, TypeError, ArithmeticError):
                        # Even a failed connection to the history socket must leave the
                        # original unresolved ticket visible to BetTracker below.
                        pass
                reconcile(next_cmd("escalate_" + phase + "_unc"), clock_now, outcome="manual", reason=final_reason)

            def record_pending(res, payload):
                if not grant or res is None:
                    return self._safe_ledger("record_submit_uncertain", payload)
                phase = payload["phase"]
                leg_details[0 if phase == "LEG1" else 1].update(history_status=res.status.value,
                                                               accepted_at=res.accepted_at)
                if res.status == TicketStatus.REJECTED:
                    self.store.resolve_submit(attempt_id, phase, "REJECTED")
                    return None
                first_leg = phase == "LEG1"
                leg_details[0 if first_leg else 1].update(history_cents=res.accepted_cents,
                                                          observed_odds=str(res.accepted_odds))
                self.store.observe_submit(attempt_id, phase, res.accepted_cents)
                fill = _build_leg_fill_payload(attempt_id=attempt_id, bookmaker=res.bookmaker,
                    ticket_id=res.ticket_id, stake_cents=res.accepted_cents, odds=res.accepted_odds,
                    accepted_at=res.accepted_at, submitted_at=leg1_submitted_at if first_leg else leg2_submitted_at,
                    max_ts=self._now(), opp=opportunity, leg=leg1_in if first_leg else leg2_in,
                    unverified_override=False, override_reasons=(), capped=res.status == TicketStatus.CAPPED)
                if not first_leg:
                    return self._safe_ledger("record_leg2_unhedged", dict(fill, leg1_op_id=leg1_bt_op_id,
                        reason="history_after_halt", storno_deadline_at=leg1_ticket_deadline_at))
                if res.accepted_cents > planned_s1:
                    return self._safe_ledger("record_leg1_overfill", fill)
                debit = self._safe_ledger("record_leg1_placed", fill)
                if debit:
                    self._safe_ledger("record_needs_manual", dict(audit_attempt_id=attempt_id,
                        leg1_op_id=_bt_field(debit, "op_id"), leg1_bt_ticket_id=_bt_field(debit, "ticket_id"),
                        leg1_ticket_id=res.ticket_id, bookmaker=book1, status="NEEDS_MANUAL",
                        reason="history_after_halt", effective_us=payload["effective_us"]))
                return debit

            def dispatcher_stopped():
                try:
                    return dispatch_stopped is not None and dispatch_stopped() is not False
                except Exception:
                    return True

            def first_leg_current(at):
                # Only reachable after start_attempt accepted this reservation and both
                # slots were prepared. Never interpret a missing initial lease as STOP.
                if dispatch_claim is None or dispatcher_stopped():
                    return False
                if guard is not None and guard.identity is not None and guard.lost():
                    try:
                        guard.path.stat()
                    except FileNotFoundError:
                        return (not phase_b_guard.emergency() and time.monotonic() < guard.deadline
                                and dispatch_claim(at, guard_drain=True) is True)
                    return False  # replacement guard or ownership change
                return dispatch_claim(at) is True

            def press_current(deadline, book, phase, amount):
                """The snapshot lease is still held here. Sample both clocks after all slow checks."""
                # The entry claim includes BOTH original prices. After a fill the fresh
                # hedge, reservation and D2 govern; a dispatcher STOP still vetoes either leg.
                if phase == "LEG1" and not first_leg_current(self._now()):
                    return False
                floor = self.journal.max_recorded_at(execution_id)
                claims = self.store.pending_submits()
                if len(claims) != 1 or any(claims[0][k] != v for k, v in (
                        ("attempt_id", attempt_id), ("phase", phase), ("bookmaker", book),
                        ("opportunity_hash", hashlib.sha256(opportunity.opportunity_id.strip().encode()).hexdigest()),
                        ("intent_id", f"{execution_id}:{phase}"), ("cents", amount))):
                    return False
                cfg = self.store.get_config()
                if (not cfg.live_enabled or cfg.halted or _policy_blocks(cfg) or dispatcher_stopped()
                        or not is_pilot_env_live_allowed(self._env)
                        or self.kill_switch.is_engaged(env=self._env)[0]):
                    return False
                at = press_clock.check(deadline.press_deadline_at, floor)
                return (floor == deadline.journal_max_at and (phase == "LEG2" or
                        bratislava_local_dt(at).date() == bratislava_local_dt(now).date()))

            out_b1 = sm.begin_leg1_submit(
                next_cmd("begin_leg1"),
                clock_now,
                prepared_deadline_at=prep1.ticket_storno_deadline_at,
                detected_at=opportunity.detected_at,
                kill_switch_active=ks_now,
                open_exposures=positions(),
            )
            # Journal I/O can outlive the snapshot. No search lock across the durable submit claim.
            current = False
            if out_b1.external_submit_allowed:
                clock_now = max(clock_now, self._now())
                try:
                    if press_clock:
                        first_deadline = replace(first_deadline, journal_max_at=self.journal.max_recorded_at(execution_id))
                    validity = first_deadline.press_deadline_at if press_clock else min(
                        price_until, opportunity.extra.get("actionable_until", price_until),
                        opportunity.identity_valid_until or price_until)
                    def browser_proof(lease=None):
                        at = self._now() if press_clock else max(clock_now, self._now())
                        cfg_click = self.store.get_config()
                        return (at < validity and dispatch_claim is not None
                                and cfg_click.active_attempt_id == attempt_id and cfg_click.live_enabled
                                and not cfg_click.dry_run and not cfg_click.halted and not cfg_click.allow_unverified_pilot
                                and not _policy_blocks(cfg_click)
                                and within_exposure({book1: planned_s1, book2: planned_s2}, lease)
                                and is_pilot_env_live_allowed(self._env)
                                and not self.kill_switch.is_engaged(env=self._env)[0]
                                and (proof_at := max(at, self._now())) < validity
                                and bratislava_local_dt(proof_at).date() == bratislava_local_dt(now).date()
                                and (press_current(first_deadline, book1, "LEG1", planned_s1)
                                     if press_clock and lease is not None else
                                     first_leg_current(proof_at) and self._now() < validity
                                     and (not press_clock or press_clock.check(validity, clock_now) >= clock_now)))
                    current = browser_proof()
                except Exception:
                    log.warning("Pilot: pre-submit snapshot unavailable")
                if not current:
                    if press_clock:
                        # The journal already holds an intent. No provider refusal was observed.
                        raise ExecutionError("snapshot_superseded")
                    sm.reject_leg1(next_cmd("abort_stale_leg1"), clock_now,
                                   reason="snapshot_superseded", auto_abort=True)
            if not current:
                _clear_both_betslips_and_park(park=True)
                final_reason = ("snapshot_superseded" if out_b1.external_submit_allowed else
                                str(out_b1.details.get("blocks") or "pre_submit_blocked"))
                leg1_outcome_label = "PRE_SUBMIT_BLOCKED"
                return self._finish(
                    attempt_id=attempt_id,
                    execution_id=execution_id,
                    run_mode=run_mode,
                    status=PilotAttemptStatus.ABORTED,
                    sm=sm,
                    allowed=True,
                    gate=gate,
                    counts_for_daily=False,
                    finished_ts=clock_now,
                    write_summary=_write_final_summary,
                    leg1_ticket_id=None,
                    leg2_ticket_id=None,
                    leg1_acc_cents=None,
                    leg2_acc_cents=None,
                    leg1_acc_odds=None,
                    leg2_acc_odds=None,
                    guaranteed_net_cents=None,
                    storno_triggered=False,
                    storno_confirmed=False,
                    anomaly=PilotAnomalyCode.NONE,
                    halt_triggered=False,
                    reason=final_reason,
                    audit_dir=str(audit.attempt_dir),
                )

            leg1_submitted_at = clock_now
            intent1_id = str(out_b1.details.get("intent_id") or f"{execution_id}:LEG1")
            claim("LEG1", intent1_id, planned_s1)
            leg1_submit_dispatched = True
            l1_sub_start_wf = _wf_now()
            l1_submit_mono_t0 = time.monotonic()
            wf_live_submit = {
                "leg1_submit_started_at": l1_sub_start_wf,
                "leg1_confirmed_at": None,
                "leg1_submit_ms": None,
                "leg2_submit_started_at": None,
                "leg2_confirmed_at": None,
                "leg2_submit_ms": None,
                "leg1_to_leg2_gap_ms": None,
            }
            _require_access_after_claim(access_stopped)
            if isinstance(first, UnixSocketBookmakerAdapter):
                first.browser_proof = browser_proof
                first.press_deadline = first_deadline
                first.pilot_plan = pilot_plan
            request1 = PilotSubmitRequest(
                attempt_id=attempt_id,
                execution_id=execution_id,
                intent_id=intent1_id,
                command_id=next_cmd("submit_leg1"),
                leg_role=LegRole.LEG1,
                bookmaker=book1,
                stake_cents=planned_s1,
                expected_odds=eff_l1_odds,
                min_acceptable_odds=eff_l1_odds,
                submitted_at=leg1_submitted_at,
                prepare_token=prep1.prepare_token,
                match_url=leg1_in.match_url,
                match_name=match_name,
                market=opportunity.market,
                selection=leg1_in.selection_name or leg1_in.outcome,
                outcome=leg1_in.native_role if pilot_v2 else leg1_in.outcome,
                fixture=leg1_in.fixture,
                market_id=leg1_in.market_id,
                selection_id=leg1_in.selection_id,
            )
            sub1: PilotSubmitResult = fortuna.submit_leg(request1, dry_run=False, audit=audit)
            sub1 = sub1.bind(request1, LegRole.LEG1)
            evidence1 = dict(provider_proof=sub1.provider_proof, pressed_at=sub1.pressed_at,
                             press_deadline=first_deadline) if press_clock else {}
            if sub1.status == PilotSubmitStatus.UNCERTAIN:
                leg_details[0]["submit_identity"] = sub1.audit_identity(request1)
            leg_details[0].update(timeline=sub1.metadata.get('timeline', []), submit=sub1.status.value,
                                  pressed_at=sub1.pressed_at, accepted_at=sub1.accepted_at)
            observed_s1 = sub1.accepted_cents
            self.store.observe_submit(attempt_id, "LEG1", observed_s1, leg_details[0]['timeline'])
            if sub1.bookmaker != book1:
                raise ValueError("leg1_submit_identity_mismatch")
            l1_confirmed_mono = time.monotonic()
            wf_live_submit["leg1_submit_ms"] = round(max(0.0, (l1_confirmed_mono - l1_submit_mono_t0) * 1000.0), 2)
            if sub1.status in (PilotSubmitStatus.ACCEPTED, PilotSubmitStatus.CAPPED) and sub1.ticket_id:
                wf_live_submit["leg1_confirmed_at"] = _wf_now()
            clock_now = max(clock_now, sub1.observed_at)
            if LIVE_CAPABILITIES[book1].cancel_conditional or sub1.storno_activated is not None:
                leg1_storno_activated = leg1_storno_activated is True and sub1.storno_activated is True

            if sub1.status == PilotSubmitStatus.REJECTED:
                sm.reject_leg1(next_cmd("reject_leg1"), clock_now, reason=sub1.reason or "leg1_rejected",
                               auto_abort=True, **evidence1)
                self.store.resolve_submit(attempt_id, "LEG1", "REJECTED")
                _clear_both_betslips_and_park(park=True)
                leg1_outcome_label = "REJECTED"
                final_reason = sub1.reason or "leg1_rejected"
                if sub1.anomaly_code in CRITICAL_HALT_ANOMALIES:
                    halt_triggered = True
                    final_anomaly = sub1.anomaly_code
                    self._trigger_halt(
                        code=sub1.anomaly_code,
                        reason=final_reason,
                        now_ts=clock_now,
                        attempt_id=attempt_id,
                        bookmaker=book1,
                        match=match_name,
                    )
                    return self._finish(
                        attempt_id=attempt_id,
                        execution_id=execution_id,
                        run_mode=run_mode,
                        status=PilotAttemptStatus.FAILED,
                        sm=sm,
                        allowed=True,
                        gate=gate,
                        counts_for_daily=False,
                        finished_ts=clock_now,
                        write_summary=_write_final_summary,
                        leg1_ticket_id=None,
                        leg2_ticket_id=None,
                        leg1_acc_cents=None,
                        leg2_acc_cents=None,
                        leg1_acc_odds=None,
                        leg2_acc_odds=None,
                        guaranteed_net_cents=None,
                        storno_triggered=False,
                        storno_confirmed=False,
                        anomaly=sub1.anomaly_code,
                        halt_triggered=True,
                        reason=final_reason,
                        audit_dir=str(audit.attempt_dir),
                    )
                return self._finish(
                    attempt_id=attempt_id,
                    execution_id=execution_id,
                    run_mode=run_mode,
                    status=PilotAttemptStatus.ABORTED,
                    sm=sm,
                    allowed=True,
                    gate=gate,
                    counts_for_daily=False,
                    finished_ts=clock_now,
                    write_summary=_write_final_summary,
                    leg1_ticket_id=None,
                    leg2_ticket_id=None,
                    leg1_acc_cents=None,
                    leg2_acc_cents=None,
                    leg1_acc_odds=None,
                    leg2_acc_odds=None,
                    guaranteed_net_cents=None,
                    storno_triggered=False,
                    storno_confirmed=False,
                    anomaly=PilotAnomalyCode.NONE,
                    halt_triggered=False,
                    reason=final_reason,
                    audit_dir=str(audit.attempt_dir),
                )

            missing_l1_fields = (
                sub1.status in (PilotSubmitStatus.ACCEPTED, PilotSubmitStatus.CAPPED)
                and not (sub1.ticket_id and sub1.accepted_cents and sub1.accepted_odds and sub1.accepted_at is not None)
            )
            if sub1.status not in (PilotSubmitStatus.ACCEPTED, PilotSubmitStatus.CAPPED) or missing_l1_fields:
                # UNCERTAIN or unexpected DRY_RUN_STOPPED/anomaly/incomplete fill -> ZERO retries, IMMEDIATE STOP LATCH!
                leg1_outcome_label = "UNCERTAIN"
                final_anomaly = (
                    sub1.anomaly_code if sub1.anomaly_code != PilotAnomalyCode.NONE else PilotAnomalyCode.UNCERTAIN
                )
                final_reason = (
                    "leg1_submit_missing_fill_fields"
                    if missing_l1_fields
                    else (sub1.reason or "leg1_submit_uncertain")
                )
                _stop_before_io()
                history = reconcile_pending(fortuna, request1, sub1)
                record_pending(
                    history,
                    {
                        "audit_attempt_id": attempt_id,
                        "bookmaker": book1,
                        "phase": "LEG1",
                        "stake_cents": planned_s1,
                        "observed_cents": observed_s1,
                        "effective_us": _sec_to_us(clock_now, max_ts=self._now()),
                        "submitted_us": _sec_to_us(leg1_submitted_at, max_ts=self._now()),
                        "reason": final_reason,
                        "sport": opportunity.sport or "other",
                        "home": opportunity.home or leg1_in.home or "Home",
                        "away": opportunity.away or leg1_in.away or "Away",
                        "canonical_market": opportunity.market or "unknown",
                        "outcome": "unknown",
                        "description": "Unconfirmed selection",
                        "unverified_pilot_override": gate.unverified_pilot_override,
                        "observed_ticket_id": sub1.ticket_id,
                    },
                )
                halt_triggered = True
                self._trigger_halt(
                    code=final_anomaly,
                    reason=final_reason,
                    now_ts=clock_now,
                    attempt_id=attempt_id,
                    bookmaker=book1,
                    ticket_id=sub1.ticket_id,
                    match=match_name,
                )
                return self._finish(
                    attempt_id=attempt_id,
                    execution_id=execution_id,
                    run_mode=run_mode,
                    status=PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED,
                    sm=sm,
                    allowed=True,
                    gate=gate,
                    counts_for_daily=True,
                    finished_ts=clock_now,
                    write_summary=_write_final_summary,
                    leg1_ticket_id=sub1.ticket_id,
                    leg2_ticket_id=None,
                    leg1_acc_cents=None,
                    leg2_acc_cents=None,
                    leg1_acc_odds=None,
                    leg2_acc_odds=None,
                    guaranteed_net_cents=None,
                    storno_triggered=False,
                    storno_confirmed=False,
                    anomaly=final_anomaly,
                    halt_triggered=True,
                    reason=final_reason,
                    audit_dir=str(audit.attempt_dir),
                )

            # Leg 1 ACCEPTED or CAPPED!
            leg1_ticket_id = str(sub1.ticket_id)
            leg1_acc_cents = int(sub1.accepted_cents)
            leg1_acc_odds = sub1.accepted_odds
            leg1_acc_at = float(sub1.accepted_at)
            leg1_ticket_deadline_at = _resolve_leg1_storno_deadline(
                book1,
                float(sub1.accepted_at),
                event_start_at=ev_start_l1,
                ticket_deadline_at=sub1.ticket_storno_deadline_at,
                prior_deadline_at=leg1_ticket_deadline_at,
                storno_activated=leg1_storno_activated,
            )
            clock_now = max(clock_now, leg1_acc_at)

            # Stop before recording an anomalous fill; still preserve actual spend.
            if leg1_acc_cents > planned_s1 or leg1_acc_cents > max_stake_cents:
                leg1_outcome_label = "OVER_PLANNED_ANOMALY"
                final_anomaly = PilotAnomalyCode.UNCERTAIN
                final_reason = f"leg1_accepted_exceeds_planned:{leg1_acc_cents}>{planned_s1}"
                _stop_before_io()
                if grant:
                    direct_overfill(sm.mark_leg1_uncertain, 1, sub1, first_deadline)
                else:
                    sm.mark_leg1_uncertain(next_cmd("unc_leg1_over"), clock_now, reason=final_reason)
                    sm.reconcile_leg1(next_cmd("man_leg1_over"), clock_now, outcome="manual", reason=final_reason)
                bt1_over = self._safe_ledger(
                    "record_leg1_overfill" if grant else "record_leg1_placed",
                    _build_leg_fill_payload(
                        attempt_id=attempt_id,
                        bookmaker=book1,
                        ticket_id=leg1_ticket_id,
                        stake_cents=leg1_acc_cents,
                        odds=leg1_acc_odds,
                        accepted_at=leg1_acc_at,
                        submitted_at=leg1_submitted_at,
                        max_ts=self._now(),
                        opp=opportunity,
                        leg=leg1_in,
                        unverified_override=gate.unverified_pilot_override,
                        override_reasons=gate.unverified_override_reasons,
                        capped=False,
                    ),
                )
                leg1_bt_op_id = _bt_field(bt1_over, "op_id")
                leg1_bt_ticket_id = _bt_field(bt1_over, "ticket_id")
                rem_s_over = _remaining_storno_sec(
                    book1,
                    leg1_acc_at,
                    clock_now,
                    event_start_at=ev_start_l1,
                    ticket_deadline_at=leg1_ticket_deadline_at,
                    storno_activated=leg1_storno_activated,
                )
                if not grant and leg1_bt_op_id and leg1_bt_ticket_id:
                    self._safe_ledger(
                        "record_needs_manual",
                        {
                            "audit_attempt_id": attempt_id,
                            "leg1_op_id": leg1_bt_op_id,
                            "leg1_bt_ticket_id": leg1_bt_ticket_id,
                            "leg1_ticket_id": leg1_ticket_id,
                            "bookmaker": book1,
                            "status": "NEEDS_MANUAL",
                            "reason": final_reason,
                            "effective_us": _sec_to_us(clock_now, max_ts=self._now()),
                            "remaining_storno_sec": int(rem_s_over) if rem_s_over is not None else None,
                            "storno_deadline_at": leg1_ticket_deadline_at,
                            "unverified_pilot_override": gate.unverified_pilot_override,
                        },
                    )
                halt_triggered = True
                self._trigger_halt(
                    code=final_anomaly,
                    reason=final_reason,
                    now_ts=clock_now,
                    attempt_id=attempt_id,
                    bookmaker=book1,
                    ticket_id=leg1_ticket_id,
                    match=match_name,
                    remaining_storno_sec=rem_s_over,
                )
                return self._finish(
                    attempt_id=attempt_id,
                    execution_id=execution_id,
                    run_mode=run_mode,
                    status=PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED,
                    sm=sm,
                    allowed=True,
                    gate=gate,
                    counts_for_daily=True,
                    finished_ts=clock_now,
                    write_summary=_write_final_summary,
                    leg1_ticket_id=leg1_ticket_id,
                    leg2_ticket_id=None,
                    leg1_acc_cents=leg1_acc_cents,
                    leg2_acc_cents=None,
                    leg1_acc_odds=leg1_acc_odds,
                    leg2_acc_odds=None,
                    guaranteed_net_cents=None,
                    storno_triggered=False,
                    storno_confirmed=False,
                    anomaly=final_anomaly,
                    halt_triggered=True,
                    reason=final_reason,
                    audit_dir=str(audit.attempt_dir),
                )

            is_leg1_capped = leg1_acc_cents < planned_s1
            partial_leg1 = is_leg1_capped or sub1.status == PilotSubmitStatus.CAPPED
            leg1_outcome_label = "PARTIAL_ACCEPT" if partial_leg1 else "ACCEPTED"

            if is_leg1_capped:
                sm.cap_leg1(
                    next_cmd("cap_leg1"),
                    clock_now,
                    **evidence1,
                    ticket_id=leg1_ticket_id,
                    accepted_cents=leg1_acc_cents,
                    accepted_odds=leg1_acc_odds,
                    accepted_at=leg1_acc_at,
                    storno_activated=leg1_storno_activated,
                    ticket_storno_deadline_at=leg1_ticket_deadline_at,
                )
            else:
                sm.confirm_leg1(
                    next_cmd("confirm_leg1"),
                    clock_now,
                    **evidence1,
                    ticket_id=leg1_ticket_id,
                    accepted_cents=leg1_acc_cents,
                    accepted_odds=leg1_acc_odds,
                    accepted_at=leg1_acc_at,
                    storno_activated=leg1_storno_activated,
                    ticket_storno_deadline_at=leg1_ticket_deadline_at,
                )

            # Real-time BetTracker v2 recording + Alert #1 IMMEDIATELY after Leg 1 fill!
            bt1 = self._safe_ledger(
                "record_leg1_placed",
                _build_leg_fill_payload(
                    attempt_id=attempt_id,
                    bookmaker=book1,
                    ticket_id=leg1_ticket_id,
                    stake_cents=leg1_acc_cents,
                    odds=leg1_acc_odds,
                    accepted_at=leg1_acc_at,
                    submitted_at=leg1_submitted_at,
                    max_ts=self._now(),
                    opp=opportunity,
                    leg=leg1_in,
                    unverified_override=gate.unverified_pilot_override,
                    override_reasons=gate.unverified_override_reasons,
                    capped=partial_leg1,
                ),
            )
            leg1_bt_op_id = _bt_field(bt1, "op_id")
            leg1_bt_ticket_id = _bt_field(bt1, "ticket_id")
            self.store.update_attempt_leg1(
                attempt_id,
                execution_state=sm.state.value,
                leg1_ticket_id=leg1_ticket_id,
                leg1_bt_op_id=leg1_bt_op_id,
                leg1_bt_ticket_id=leg1_bt_ticket_id,
                leg1_stake_cents=leg1_acc_cents,
            )
            self._safe_notify(
                "notify_leg1_placed",
                match_name,
                opportunity.market,
                leg1_in.selection_name or leg1_in.outcome,
                leg1_acc_odds,
                ticket_id=leg1_ticket_id,
                stake_cents=leg1_acc_cents,
                bookmaker=book1,
                unverified_pilot_override=gate.unverified_pilot_override,
                diagnostic_identity_override=gate.diagnostic_identity_override,
                unverified_override_reasons=gate.unverified_override_reasons,
                audit_attempt_id=attempt_id,
                capped=partial_leg1,
            )

            # ------------------------------------------------------------------
            # STEP 3 (R24): Immediate Post-Leg-1 Verification on ALREADY-PREPARED Leg 2 (NikeSK)
            # Uses fast in-place recheck on already-open Nike tab when supported;
            # A partial fill is never permission to resize and submit the second leg.
            # ------------------------------------------------------------------
            # Track whether a critical NikeSK anomaly occurred (still try Fortuna storno first, THEN halt!)
            deferred_halt_anomaly: PilotAnomalyCode = PilotAnomalyCode.NONE
            deferred_halt_reason: str = ""
            deferred_halt_bm: str | None = None

            initial_limit = prep2.max_stake_cents
            req_s2 = sm.pilot_hedge_cents(eff_l2_odds, initial_limit)
            clock_now = max(clock_now, self._now())
            if not leg1_bt_op_id or not leg1_bt_ticket_id:
                raise RuntimeError("leg1_ledger_not_confirmed")
            if (partial_leg1 or leg1_acc_odds < eff_l1_odds or leg1_storno_activated is not True
                    or sub1.anomaly_code in CRITICAL_HALT_ANOMALIES
                    or not _remaining_storno_sec(
                        book1,
                        leg1_acc_at,
                        clock_now,
                        event_start_at=ev_start_l1,
                        ticket_deadline_at=leg1_ticket_deadline_at,
                        storno_activated=leg1_storno_activated,
                    )):
                if sub1.anomaly_code in CRITICAL_HALT_ANOMALIES:
                    deferred_halt_anomaly = sub1.anomaly_code
                    deferred_halt_reason = "leg1_submit_anomaly"
                    deferred_halt_bm = book1
                leg2_outcome_label = "UNSAFE_LEG1"
                sm.fail_leg2_prepare(next_cmd("unsafe_leg1"), clock_now, reason="partial_accept_or_unsafe_leg1")
            elif req_s2 < 100:
                leg2_outcome_label = "NO_WHOLE_EURO_FIT"
                sm.fail_leg2_prepare(next_cmd("fail_leg2_no_fit"), clock_now, reason="leg2_no_whole_euro_fit")
            else:
                # Immediately re-check STOP/policy BEFORE touching Leg 2 tab
                ks_post1, _ = self.kill_switch.is_engaged(env=self._env)
                cfg_post1 = self.store.get_config()
                post1_stop = (
                    bool(_policy_blocks(cfg_post1))
                    or ks_post1
                    or not is_pilot_env_live_allowed(self._env)
                    or cfg_post1.halted
                    or not cfg_post1.live_enabled
                )
                if post1_stop:
                    leg2_outcome_label = "PRE_SUBMIT_STOPPED"
                    sm.fail_leg2_prepare(
                        next_cmd("fail_leg2_post1_stop"),
                        clock_now,
                        reason="stop_or_policy_change_after_leg1_before_leg2",
                    )
                else:
                    try:
                        # A pre-fill quote cannot prove the limit after leg 1, even at the same stake.
                        recheck_fn = getattr(nike, "recheck_prepared_leg", None)
                        floor2 = max(prep2.live_odds, exp_odds2)
                        req2_recheck = PilotPrepareRequest(
                            attempt_id=attempt_id,
                            execution_id=execution_id,
                            command_id=next_cmd("recheck_leg2"),
                            leg_role=LegRole.LEG2,
                            bookmaker=book2,
                            stake_cents=req_s2,
                            expected_odds=floor2,
                            min_acceptable_odds=floor2,
                            requested_at=clock_now,
                            match_url=leg2_in.match_url,
                            match_name=match_name,
                            market=leg2_in.market_name or opportunity.market,
                            selection=leg2_in.selection_name or leg2_in.outcome,
                            outcome=leg2_in.outcome,
                            fixture=leg2_in.fixture,
                            market_id=leg2_in.market_id,
                            selection_id=leg2_in.selection_id,
                            event_start_at=ev_start_l2,
                        )
                        prep2 = recheck_fn(
                            req2_recheck, new_stake_eur=req_s2 // 100, min_acceptable_odds=floor2, audit=audit
                        ) if callable(recheck_fn) else None
                        if prep2 is None:
                            prep2 = nike.prepare_leg(req2_recheck, audit=audit)
                    except PilotAdapterAnomalyError as exc:
                        deferred_halt_anomaly = exc.anomaly_code
                        deferred_halt_reason = exc.detail
                        deferred_halt_bm = book2
                        leg2_outcome_label = exc.anomaly_code.value.upper()
                        sm.fail_leg2_prepare(next_cmd("fail_leg2_anom_exc"), clock_now, reason=exc.detail)
                    except Exception as exc:  # noqa: BLE001 — Leg 2 prepare never clicked submit; recover Leg 1 via storno first, THEN halt!
                        deferred_halt_anomaly = PilotAnomalyCode.UNHANDLED_EXCEPTION
                        deferred_halt_reason = sanitize_pilot_text(f"{type(exc).__name__}: {exc}")[:400]
                        deferred_halt_bm = book2
                        leg2_outcome_label = "PREPARE_EXCEPTION"
                        try:
                            audit.record_step(
                                bookmaker=book2,
                                leg="LEG2",
                                state=sm.state.value,
                                action="prepare_leg_exception",
                                outcome="storno_leg1_then_halt",
                                error_code=deferred_halt_anomaly.value,
                                error=deferred_halt_reason,
                                ts=clock_now,
                            )
                        except Exception as audit_exc:  # noqa: BLE001
                            log.warning("Audit record_step failed during leg2 prepare exception: %s", type(audit_exc).__name__)
                        sm.fail_leg2_prepare(next_cmd("fail_leg2_exc"), clock_now, reason=deferred_halt_reason)
                    else:
                        clock_now = max(clock_now, prep2.observed_at)
                        leg2_obs_odds = prep2.live_odds
                        if prep2.anomaly_code in CRITICAL_HALT_ANOMALIES:
                            deferred_halt_anomaly = prep2.anomaly_code
                            deferred_halt_reason = prep2.reason or prep2.anomaly_code.value
                            deferred_halt_bm = book2
                            leg2_outcome_label = prep2.anomaly_code.value.upper()
                            sm.fail_leg2_prepare(next_cmd("fail_leg2_anom"), clock_now, reason=deferred_halt_reason)
                        elif (prep2.status in (PrepareStatus.REJECTED, PrepareStatus.UNCERTAIN, PrepareStatus.CAPPED)
                              or prep2.bookmaker != book2 or prep2.observed_at < leg1_acc_at
                              or prep2.live_odds is None or prep2.live_odds < floor2
                              or (pilot_v2 and parse_price_fraction(prep2.live_odds) != parse_price_fraction(leg2_in.price))
                              or (prep2.max_stake_cents is not None and prep2.max_stake_cents < req_s2)):
                            leg2_outcome_label = prep2.status.value
                            sm.fail_leg2_prepare(
                                next_cmd("fail_leg2_prep"),
                                clock_now,
                                reason=prep2.reason or f"leg2_prepare_{prep2.status.value.lower()}",
                            )
                        else:
                            eff_rem_cents = min((c for c in (initial_limit, prep2.max_stake_cents)
                                                 if c is not None), default=None)
                            fresh_q2 = LegQuote(
                                bookmaker=book2,
                                price=prep2.live_odds,
                                outcome=leg2_in.outcome,
                                fixture=leg2_in.fixture,
                                market_id=leg2_in.market_id,
                                selection_id=leg2_in.selection_id,
                                confirmed_at=prep2.observed_at,
                                status="capped_below_1eur" if eff_rem_cents is not None and eff_rem_cents < 100 else "open",
                                currency="EUR",
                                semantics=live.semantics(opportunity.market, leg2_in) if policy else leg2_in.semantics,
                                event_start_at=ev_start_l2,
                                is_live=False,
                                storno_verified=True,
                                storno_activated=leg2_in.storno_activated,
                                ticket_storno_deadline_at=leg2_in.ticket_storno_deadline_at,
                            )
                            ks2_now, _ = self.kill_switch.is_engaged(env=self._env)
                            cfg2_now = self.store.get_config()
                            leg2_stop_active = (
                                ks2_now
                                or not is_pilot_env_live_allowed(self._env)
                                or cfg2_now.halted
                                or not cfg2_now.live_enabled
                            )
                            if leg2_stop_active:
                                leg2_outcome_label = "PRE_SUBMIT_STOPPED"
                                sm.fail_leg2_prepare(
                                    next_cmd("fail_leg2_stop_active"),
                                    clock_now,
                                    reason="stop_or_kill_switch_before_leg2_submit",
                                )
                            else:
                                sm.enter_leg2_recalc(
                                    next_cmd("enter_leg2_recalc"),
                                    clock_now,
                                    leg2_quote=fresh_q2,
                                    daily_turnover_remaining_cents=eff_rem_cents,
                                    storno_on_unavailable=True,
                                )
                            if sm.state == ExecutionState.LEG2_RECALC:
                                # P0-5: When shifted Leg 2 live odds or caps change recalculated stake != prepared stake
                                # (or initial prepare was not READY) while still profitable, re-prepare ONCE with the
                                # exact recalculated stake so the NikeSK DOM betslip NEVER submits a stale stake.
                                recalc_s2 = int(sm.runtime.get("leg2_recalc_cents") or 0)
                                recalc_w = sm.runtime.get("leg2_recalc_worst_net_cents")
                                prep_meta_cents = _parse_minor_cents(prep2.metadata.get("prepared_stake_cents"))
                                if prep_meta_cents is None and "stake_eur" in prep2.metadata:
                                    prep_meta_cents = _parse_eur_to_cents(prep2.metadata.get("stake_eur"))
                                leg_details[1]["prepared_cents"] = prep_meta_cents
                                prepared_s2_cents = prep_meta_cents if prep_meta_cents is not None else req_s2

                                need_reprepare = (
                                    recalc_w is not None
                                    and int(recalc_w) > 0
                                    and recalc_s2 >= 100
                                    and (recalc_s2 != prepared_s2_cents or prep2.status != PrepareStatus.READY)
                                )
                                if need_reprepare:
                                    ks2_re, _ = self.kill_switch.is_engaged(env=self._env)
                                    cfg2_re = self.store.get_config()
                                    if (
                                        ks2_re
                                        or not is_pilot_env_live_allowed(self._env)
                                        or cfg2_re.halted
                                        or not cfg2_re.live_enabled
                                    ):
                                        leg2_outcome_label = "PRE_SUBMIT_STOPPED"
                                        sm.fail_leg2_prepare(
                                            next_cmd("fail_leg2_reprep_stop"),
                                            clock_now,
                                            reason="stop_or_kill_switch_before_leg2_reprepare",
                                        )
                                    else:
                                        try:
                                            reprep_req = PilotPrepareRequest(
                                                attempt_id=attempt_id,
                                                execution_id=execution_id,
                                                command_id=next_cmd("reprep_leg2"),
                                                leg_role=LegRole.LEG2,
                                                bookmaker=book2,
                                                stake_cents=recalc_s2,
                                                expected_odds=prep2.live_odds,
                                                min_acceptable_odds=prep2.live_odds,
                                                requested_at=clock_now,
                                                match_url=leg2_in.match_url,
                                                match_name=match_name,
                                                market=leg2_in.market_name or opportunity.market,
                                                selection=leg2_in.selection_name or leg2_in.outcome,
                                                outcome=leg2_in.outcome,
                                                fixture=leg2_in.fixture,
                                                market_id=leg2_in.market_id,
                                                selection_id=leg2_in.selection_id,
                                                event_start_at=ev_start_l2,
                                            )
                                            prep2_re_opt: PilotPrepareResult | None = None
                                            if callable(recheck_fn):
                                                prep2_re_opt = recheck_fn(
                                                    reprep_req,
                                                    new_stake_eur=recalc_s2 // 100,
                                                    min_acceptable_odds=prep2.live_odds,
                                                    audit=audit,
                                                )
                                            prep2_re: PilotPrepareResult = (
                                                prep2_re_opt
                                                if prep2_re_opt is not None
                                                else nike.prepare_leg(reprep_req, audit=audit)
                                            )
                                        except PilotAdapterAnomalyError as exc:
                                            deferred_halt_anomaly = exc.anomaly_code
                                            deferred_halt_reason = exc.detail
                                            deferred_halt_bm = book2
                                            leg2_outcome_label = exc.anomaly_code.value.upper()
                                            sm.fail_leg2_prepare(next_cmd("fail_leg2_reprep_anom_exc"), clock_now, reason=exc.detail)
                                        except Exception as exc:  # noqa: BLE001 — never submit blindly; storno Leg 1 first then halt
                                            deferred_halt_anomaly = PilotAnomalyCode.UNHANDLED_EXCEPTION
                                            deferred_halt_reason = sanitize_pilot_text(f"{type(exc).__name__}: {exc}")[:400]
                                            deferred_halt_bm = book2
                                            leg2_outcome_label = "REPREPARE_EXCEPTION"
                                            try:
                                                audit.record_step(
                                                    bookmaker=book2,
                                                    leg="LEG2",
                                                    state=sm.state.value,
                                                    action="reprepare_leg_exception",
                                                    outcome="storno_leg1_then_halt",
                                                    error_code=deferred_halt_anomaly.value,
                                                    error=deferred_halt_reason,
                                                    ts=clock_now,
                                                )
                                            except Exception as audit_exc:  # noqa: BLE001
                                                log.warning("Audit record_step failed during leg2 reprepare exception: %s", type(audit_exc).__name__)
                                            sm.fail_leg2_prepare(next_cmd("fail_leg2_reprep_exc"), clock_now, reason=deferred_halt_reason)
                                        else:
                                            clock_now = max(clock_now, prep2_re.observed_at)
                                            if prep2_re.live_odds is not None:
                                                leg2_obs_odds = prep2_re.live_odds
                                            re_meta_cents = _parse_minor_cents(prep2_re.metadata.get("prepared_stake_cents"))
                                            if re_meta_cents is None and "stake_eur" in prep2_re.metadata:
                                                re_meta_cents = _parse_eur_to_cents(prep2_re.metadata.get("stake_eur"))
                                            re_prepared_cents = re_meta_cents if re_meta_cents is not None else recalc_s2
                                            if prep2_re.anomaly_code in CRITICAL_HALT_ANOMALIES:
                                                deferred_halt_anomaly = prep2_re.anomaly_code
                                                deferred_halt_reason = prep2_re.reason or prep2_re.anomaly_code.value
                                                deferred_halt_bm = book2
                                                leg2_outcome_label = prep2_re.anomaly_code.value.upper()
                                                sm.fail_leg2_prepare(next_cmd("fail_leg2_reprep_anom"), clock_now, reason=deferred_halt_reason)
                                            elif (prep2_re.status != PrepareStatus.READY or prep2_re.live_odds is None
                                                  or prep2_re.live_odds < prep2.live_odds or prep2_re.bookmaker != book2
                                                  or prep2_re.observed_at < prep2.observed_at
                                                  or (prep2_re.max_stake_cents is not None
                                                      and prep2_re.max_stake_cents < recalc_s2)):
                                                leg2_outcome_label = f"REPREP_{prep2_re.status.value}"
                                                sm.fail_leg2_prepare(
                                                    next_cmd("fail_leg2_reprep_not_ready"),
                                                    clock_now,
                                                    reason=prep2_re.reason or f"leg2_reprepare_{prep2_re.status.value.lower()}",
                                                )
                                            elif re_prepared_cents != recalc_s2:
                                                leg2_outcome_label = "PREPARED_STAKE_MISMATCH"
                                                sm.fail_leg2_prepare(
                                                    next_cmd("fail_leg2_reprep_stake_mismatch"),
                                                    clock_now,
                                                    reason=f"prepared_stake_mismatch:{re_prepared_cents}!={recalc_s2}",
                                                )
                                            elif prep2_re.max_stake_cents is not None and prep2_re.max_stake_cents < recalc_s2:
                                                leg2_outcome_label = "REPREP_CAPPED"
                                                sm.fail_leg2_prepare(
                                                    next_cmd("fail_leg2_reprep_cap"),
                                                    clock_now,
                                                    reason=f"leg2_reprepare_capped:{prep2_re.max_stake_cents}<{recalc_s2}",
                                                )
                                            else:
                                                re_eff_rem = min((c for c in (eff_rem_cents, prep2_re.max_stake_cents)
                                                                  if c is not None), default=None)
                                                s2_after_re = sm.pilot_hedge_cents(prep2_re.live_odds, re_eff_rem)
                                                if grant:
                                                    try:
                                                        w_after_re = live.check_net(leg1_acc_cents, leg1_acc_odds,
                                                            s2_after_re, prep2_re.live_odds, bp, **grant.terms).net_cents
                                                    except live.NetVeto:
                                                        w_after_re = None
                                                else:
                                                    w_after_re = worst_net_cents(leg1_acc_cents, leg1_acc_odds,
                                                                                s2_after_re, prep2_re.live_odds)
                                                if s2_after_re != recalc_s2 or w_after_re is None or w_after_re <= 0:
                                                    leg2_outcome_label = "REPREP_ODDS_DRIFT"
                                                    sm.fail_leg2_prepare(
                                                        next_cmd("fail_leg2_reprep_drift"),
                                                        clock_now,
                                                        reason=f"leg2_reprepare_drift:s2={s2_after_re}!=recalc={recalc_s2},w={w_after_re}",
                                                    )
                                                else:
                                                    prep2 = prep2_re
                                                    leg_details[1]["prepared_cents"] = re_meta_cents
                                                    prepared_s2_cents = re_prepared_cents
                                                    eff_rem_cents = re_eff_rem
                                                    fresh_q2 = LegQuote(
                                                        bookmaker=book2,
                                                        price=prep2_re.live_odds,
                                                        outcome=leg2_in.outcome,
                                                        fixture=leg2_in.fixture,
                                                        market_id=leg2_in.market_id,
                                                        selection_id=leg2_in.selection_id,
                                                        confirmed_at=prep2_re.observed_at,
                                                        status="open",
                                                        currency="EUR",
                                                        semantics=live.semantics(opportunity.market, leg2_in) if policy else leg2_in.semantics,
                                                        event_start_at=ev_start_l2,
                                                        is_live=False,
                                                        storno_verified=True,
                                                        storno_activated=leg2_in.storno_activated,
                                                        ticket_storno_deadline_at=leg2_in.ticket_storno_deadline_at,
                                                    )

                                # Belt-and-suspenders: verify exact planned submit stake == prepared betslip stake BEFORE entering LEG2_SUBMITTING
                                if sm.state == ExecutionState.LEG2_RECALC and recalc_w is not None and int(recalc_w) > 0:
                                    chk_s2 = sm.pilot_hedge_cents(fresh_q2.price, eff_rem_cents)
                                    if chk_s2 != prepared_s2_cents:
                                        leg2_outcome_label = "PREPARED_STAKE_MISMATCH"
                                        sm.fail_leg2_prepare(
                                            next_cmd("fail_leg2_stake_mismatch"),
                                            clock_now,
                                            reason=f"prepared_stake_mismatch:{prepared_s2_cents}!={chk_s2}",
                                        )

                            # Re-prepare can take time. Re-read STOP and the
                            # reservation immediately before the final intent.
                            if sm.state == ExecutionState.LEG2_RECALC:
                                leg_details[1]["hedge_confirmed_at"] = fresh_q2.confirmed_at
                                risk_block = self._risk_block(opportunity.opportunity_id, {book2: prepared_s2_cents}, "LEG2", grant)
                                if not risk_block and dispatcher_stopped():
                                    risk_block = "dispatcher_stopped"
                                if grant and not risk_block:
                                    # While still in RECALC, a veto permits safe cancellation.
                                    # Claim and PROOF independently repeat the checks.
                                    try:
                                        grant.current(self._exec_client)
                                        if not within_exposure({book2: prepared_s2_cents}, None):
                                            risk_block = "exposure_unknown"
                                    except Exception:
                                        risk_block = "financial_preflight_failed"
                                ks_final, _ = self.kill_switch.is_engaged(env=self._env)
                                clock_now = max(clock_now, self._now())
                                cfg_final = self.store.get_config()
                                if press_clock:
                                    try:
                                        second_deadline = PressDeadline.second(
                                            **bounds, journal_max_at=clock_now,
                                            ticket_storno_deadline_at=sub1.ticket_storno_deadline_at,
                                            accepted_at=leg1_acc_at, window_s=min(window_s, receipt_window_seconds(book1)),
                                            storno_activated=leg1_storno_activated, reserve_s=reserve,
                                            confirmed2_at=fresh_q2.confirmed_at,
                                            prior_storno_at=(leg1_ticket_deadline_at, sm.runtime["leg1_storno_deadline_at"]))
                                        press_clock.check(second_deadline.press_deadline_at, clock_now)
                                    except ValueError:
                                        risk_block = "press_deadline_expired"
                                if grant:
                                    try:
                                        live.check_net(leg1_acc_cents, leg1_acc_odds, prepared_s2_cents,
                                                       fresh_q2.price, bp, **grant.terms)
                                    except live.NetVeto as exc:
                                        risk_block = exc.reason_code
                                elif not live.eligible(worst_net_cents(leg1_acc_cents, leg1_acc_odds, prepared_s2_cents,
                                                                      fresh_q2.price), leg1_acc_cents + prepared_s2_cents, bp):
                                    risk_block = 'post_rounding_roi_below_floor'
                                if (
                                    risk_block or not _remaining_storno_sec(
                                        book1,
                                        leg1_acc_at,
                                        clock_now,
                                        event_start_at=ev_start_l1,
                                        ticket_deadline_at=leg1_ticket_deadline_at,
                                        storno_activated=leg1_storno_activated,
                                    )
                                    or _policy_blocks(cfg_final)
                                    or ks_final
                                    or not is_pilot_env_live_allowed(self._env)
                                    or cfg_final.halted
                                    or not cfg_final.live_enabled
                                ):
                                    leg2_outcome_label = "PRE_SUBMIT_STOPPED"
                                    sm.fail_leg2_prepare(
                                        next_cmd("fail_leg2_final_stop"),
                                        clock_now,
                                        reason=risk_block or "stop_or_policy_change_before_leg2_submit",
                                    )
                            if sm.state == ExecutionState.LEG2_RECALC:
                                out_b2 = sm.evaluate_and_begin_leg2_submit(
                                    next_cmd("begin_leg2"),
                                    clock_now,
                                    leg2_quote=fresh_q2,
                                    detected_at=opportunity.detected_at,
                                    open_exposures=positions(),
                                    daily_turnover_remaining_cents=eff_rem_cents,
                                    storno_activated=leg1_storno_activated,
                                    ticket_storno_deadline_at=leg1_ticket_deadline_at,
                                )
                                if out_b2.external_submit_allowed:
                                    # ----------------------------------------------------------
                                    # STEP 4: Single Submit Leg 2 (NikeSK) — ZERO BLIND RETRIES
                                    # ----------------------------------------------------------
                                    s2_sub = int(out_b2.details["stake_cents"])
                                    odds2_sub = coerce_exact_odds(out_b2.details["price"], "leg2_price")
                                    leg2_submitted_at = clock_now
                                    intent2_id = str(out_b2.details.get("intent_id") or f"{execution_id}:LEG2")
                                    if s2_sub != prepared_s2_cents:
                                        raise ValueError("leg2_stake_mismatch")
                                    claim("LEG2", intent2_id, s2_sub)
                                    l2_submit_mono_t0 = time.monotonic()
                                    if wf_live_submit is not None:
                                        wf_live_submit["leg2_submit_started_at"] = _wf_now()
                                        if l1_confirmed_mono is not None:
                                            wf_live_submit["leg1_to_leg2_gap_ms"] = round(
                                                max(0.0, (l2_submit_mono_t0 - l1_confirmed_mono) * 1000.0), 2
                                            )
                                    _require_access_after_claim(access_stopped)
                                    if isinstance(nike, UnixSocketBookmakerAdapter):
                                        second_deadline = replace(second_deadline,
                                            journal_max_at=self.journal.max_recorded_at(execution_id))
                                        def hedge_proof(lease):
                                            cfg = self.store.get_config()
                                            return (not _policy_blocks(cfg) and cfg.live_enabled and not cfg.halted
                                                    and within_exposure({book2: s2_sub}, lease)
                                                    and press_current(second_deadline, book2, "LEG2", s2_sub)
                                                    and live.fresh_hedge(leg1_acc_at, fresh_q2.confirmed_at,
                                                                         (at := self._now()), ev_start_l2, pilot_v2=pilot_v2)
                                                    and bool(_remaining_storno_sec(book1,leg1_acc_at,at,
                                                        event_start_at=ev_start_l1, ticket_deadline_at=leg1_ticket_deadline_at,
                                                        storno_activated=leg1_storno_activated))
                                                    and not self.kill_switch.is_engaged(env=self._env)[0]
                                                    and is_pilot_env_live_allowed(self._env)
                                                    and press_clock.check(second_deadline.press_deadline_at, at) >= at)
                                        nike.browser_proof = hedge_proof
                                        nike.press_deadline = second_deadline
                                        nike.pilot_plan = pilot_plan
                                    request2 = PilotSubmitRequest(
                                        attempt_id=attempt_id,
                                        execution_id=execution_id,
                                        intent_id=intent2_id,
                                        command_id=next_cmd("submit_leg2"),
                                        leg_role=LegRole.LEG2,
                                        bookmaker=book2,
                                        stake_cents=s2_sub,
                                        expected_odds=odds2_sub,
                                        min_acceptable_odds=odds2_sub,
                                        submitted_at=leg2_submitted_at,
                                        prepare_token=prep2.prepare_token,
                                        match_url=leg2_in.match_url,
                                        match_name=match_name,
                                        market=opportunity.market,
                                        selection=leg2_in.selection_name or leg2_in.outcome,
                                        outcome=leg2_in.native_role if pilot_v2 else leg2_in.outcome,
                                        fixture=leg2_in.fixture,
                                        market_id=leg2_in.market_id,
                                        selection_id=leg2_in.selection_id,
                                    )
                                    sub2: PilotSubmitResult = nike.submit_leg(request2, dry_run=False, audit=audit)
                                    sub2 = sub2.bind(request2, LegRole.LEG2)
                                    evidence2 = dict(provider_proof=sub2.provider_proof, pressed_at=sub2.pressed_at,
                                                     press_deadline=second_deadline) if press_clock else {}
                                    if sub2.status == PilotSubmitStatus.UNCERTAIN:
                                        leg_details[1]["submit_identity"] = sub2.audit_identity(request2)
                                    leg_details[1].update(timeline=sub2.metadata.get('timeline', []), submit=sub2.status.value,
                                                          pressed_at=sub2.pressed_at, accepted_at=sub2.accepted_at)
                                    observed_s2 = sub2.accepted_cents
                                    self.store.observe_submit(attempt_id, "LEG2", observed_s2, leg_details[1]['timeline'])
                                    if sub2.bookmaker != book2:
                                        raise ValueError("leg2_submit_identity_mismatch")
                                    l2_done_mono = time.monotonic()
                                    if wf_live_submit is not None:
                                        wf_live_submit["leg2_submit_ms"] = round(
                                            max(0.0, (l2_done_mono - l2_submit_mono_t0) * 1000.0), 2
                                        )
                                        if sub2.status in (PilotSubmitStatus.ACCEPTED, PilotSubmitStatus.CAPPED) and sub2.ticket_id:
                                            wf_live_submit["leg2_confirmed_at"] = _wf_now()
                                    clock_now = max(clock_now, sub2.observed_at)
                                    has_l2_fill = bool(
                                        sub2.ticket_id and sub2.accepted_cents and sub2.accepted_odds and sub2.accepted_at is not None
                                    )
                                    if sub2.status in (PilotSubmitStatus.ACCEPTED, PilotSubmitStatus.CAPPED) and has_l2_fill:
                                        leg2_ticket_id = str(sub2.ticket_id)
                                        leg2_acc_cents = int(sub2.accepted_cents)
                                        leg2_acc_odds = sub2.accepted_odds
                                        leg2_acc_at = float(sub2.accepted_at)
                                        clock_now = max(clock_now, leg2_acc_at)
                                        is_leg2_capped = (sub2.status == PilotSubmitStatus.CAPPED) or (leg2_acc_cents < s2_sub)
                                        leg2_outcome_label = "PARTIAL_ACCEPT" if is_leg2_capped else "ACCEPTED"

                                        if grant and leg2_acc_cents > s2_sub:
                                            direct_overfill(sm.mark_leg2_uncertain, 2, sub2, second_deadline)
                                            guaranteed_net_cents = None
                                        elif (is_leg2_capped or leg2_acc_cents > s2_sub or leg2_acc_odds < odds2_sub
                                                or sub2.anomaly_code in CRITICAL_HALT_ANOMALIES):
                                            sm.mark_leg2_uncertain(
                                                next_cmd("unc_leg2_over"),
                                                clock_now,
                                                reason="leg2_partial_or_unsafe_fill",
                                            )
                                            sm.reconcile_leg2(
                                                next_cmd("man_leg2_over"),
                                                clock_now,
                                                outcome="manual",
                                                reason="leg2_partial_or_unsafe_fill",
                                            )
                                            guaranteed_net_cents = None
                                        else:
                                            sm.confirm_leg2(
                                                next_cmd("confirm_leg2"),
                                                clock_now,
                                                **evidence2,
                                                ticket_id=leg2_ticket_id,
                                                accepted_cents=leg2_acc_cents,
                                                accepted_odds=leg2_acc_odds,
                                                accepted_at=leg2_acc_at,
                                            )
                                            guaranteed_net_cents = sm.runtime.get("final_worst_net_cents")
                                        if sm.state == ExecutionState.HEDGED:
                                            # COMPLETE 2-LEG ARB!
                                            counts_for_daily = True
                                            final_status = PilotAttemptStatus.HEDGED
                                            final_reason = "hedged"
                                            today_cnt = self.store.get_today_live_count(now_ts=now)
                                            payout = guaranteed_net_cents + leg1_acc_cents + leg2_acc_cents
                                            if grant:
                                                net = live.check_net(leg1_acc_cents, leg1_acc_odds, leg2_acc_cents,
                                                                     leg2_acc_odds, bp, **grant.terms)
                                                payout = net.credited_cents + net.refund_cents
                                                roi2_dec = Decimal(net.net_cents * 100) / net.total_stake_cents
                                            else:
                                                roi2_dec = actual_roi_pct(leg1_acc_cents, leg1_acc_odds,
                                                                          leg2_acc_cents, leg2_acc_odds)
                                            roi2_str = f"{roi2_dec:.2f}" if roi2_dec is not None else None
                                            leg2_fill_dict = _build_leg_fill_payload(
                                                attempt_id=attempt_id,
                                                bookmaker=book2,
                                                ticket_id=leg2_ticket_id,
                                                stake_cents=leg2_acc_cents,
                                                odds=leg2_acc_odds,
                                                accepted_at=leg2_acc_at,
                                                submitted_at=leg2_submitted_at,
                                                max_ts=self._now(),
                                                opp=opportunity,
                                                leg=leg2_in,
                                                unverified_override=gate.unverified_pilot_override,
                                                override_reasons=gate.unverified_override_reasons,
                                                capped=is_leg2_capped,
                                            )
                                            if leg1_bt_op_id and leg1_bt_ticket_id:
                                                complete = self._safe_ledger(
                                                    "record_arb_complete",
                                                    {
                                                        "audit_attempt_id": attempt_id,
                                                        "leg1_op_id": leg1_bt_op_id,
                                                        "leg1_bt_ticket_id": leg1_bt_ticket_id,
                                                        "leg1_ticket_id": leg1_ticket_id,
                                                        "leg1_stake_cents": leg1_acc_cents,
                                                        "leg1_odds": leg1_acc_odds,
                                                        "leg2_fill": leg2_fill_dict,
                                                        "guaranteed_net_profit_cents": int(guaranteed_net_cents or 0),
                                                        **({"net_terms": grant.terms, "min_roi_bp": bp} if grant else {}),
                                                        "worst_payout_cents": payout,
                                                        "roi_pct_str": roi2_str,
                                                        "unverified_pilot_override": gate.unverified_pilot_override,
                                                        "daily_count": today_cnt,
                                                        "daily_limit": min(policy['books'][b]['daily'] for b in pair),
                                                    },
                                                )
                                                if not complete:
                                                    raise RuntimeError("leg2_ledger_not_confirmed")
                                            self._safe_notify(
                                                "notify_leg2_complete",
                                                match_name,
                                                leg1_ticket_id,
                                                leg2_ticket_id,
                                                int(guaranteed_net_cents or 0),
                                                today_cnt,
                                                min(policy['books'][b]['daily'] for b in pair),
                                                leg1_stake_cents=leg1_acc_cents,
                                                leg2_stake_cents=leg2_acc_cents,
                                                leg1_odds=leg1_acc_odds,
                                                leg2_odds=leg2_acc_odds,
                                                market=opportunity.market,
                                                roi_pct_str=roi2_str,
                                                unverified_pilot_override=gate.unverified_pilot_override,
                                                diagnostic_identity_override=gate.diagnostic_identity_override,
                                                unverified_override_reasons=gate.unverified_override_reasons,
                                                audit_attempt_id=attempt_id,
                                            )
                                            return self._finish(
                                                attempt_id=attempt_id,
                                                execution_id=execution_id,
                                                run_mode=run_mode,
                                                status=final_status,
                                                sm=sm,
                                                allowed=True,
                                                gate=gate,
                                                counts_for_daily=True,
                                                finished_ts=clock_now,
                                                write_summary=_write_final_summary,
                                                leg1_ticket_id=leg1_ticket_id,
                                                leg2_ticket_id=leg2_ticket_id,
                                                leg1_acc_cents=leg1_acc_cents,
                                                leg2_acc_cents=leg2_acc_cents,
                                                leg1_acc_odds=leg1_acc_odds,
                                                leg2_acc_odds=leg2_acc_odds,
                                                guaranteed_net_cents=guaranteed_net_cents,
                                                storno_triggered=False,
                                                storno_confirmed=False,
                                                anomaly=PilotAnomalyCode.NONE,
                                                halt_triggered=False,
                                                reason=final_reason,
                                                audit_dir=str(audit.attempt_dir),
                                            )
                                        else:
                                            # Partial/unhedged Leg 2: stop first, then record actual spend.
                                            final_anomaly = PilotAnomalyCode.LEG2_UNHEDGED_PARTIAL
                                            final_reason = str(sm.runtime.get("terminal_reason") or "leg2_partial_or_negative_worst_net")
                                            _stop_before_io()
                                            rem_s = _remaining_storno_sec(
                                                book1,
                                                leg1_acc_at,
                                                clock_now,
                                                event_start_at=ev_start_l1,
                                                ticket_deadline_at=leg1_ticket_deadline_at,
                                                storno_activated=leg1_storno_activated,
                                            )
                                            bt_unhedged2: Any = None
                                            if leg1_bt_op_id:
                                                unhedged_payload = _build_leg_fill_payload(
                                                    attempt_id=attempt_id,
                                                    bookmaker=book2,
                                                    ticket_id=leg2_ticket_id,
                                                    stake_cents=leg2_acc_cents,
                                                    odds=leg2_acc_odds,
                                                    accepted_at=leg2_acc_at,
                                                    submitted_at=leg2_submitted_at,
                                                    max_ts=self._now(),
                                                    opp=opportunity,
                                                    leg=leg2_in,
                                                    unverified_override=gate.unverified_pilot_override,
                                                    override_reasons=gate.unverified_override_reasons,
                                                    capped=is_leg2_capped,
                                                )
                                                unhedged_payload["leg1_op_id"] = leg1_bt_op_id
                                                unhedged_payload["reason"] = final_reason
                                                unhedged_payload["storno_deadline_at"] = leg1_ticket_deadline_at
                                                bt_unhedged2 = self._safe_ledger("record_leg2_unhedged", unhedged_payload)
                                            if leg1_bt_op_id and leg1_bt_ticket_id:
                                                self._safe_ledger(
                                                    "record_needs_manual",
                                                    {
                                                        "audit_attempt_id": attempt_id,
                                                        "leg1_op_id": leg1_bt_op_id,
                                                        "leg1_bt_ticket_id": leg1_bt_ticket_id,
                                                        "leg1_ticket_id": leg1_ticket_id,
                                                        "bookmaker": book1,
                                                        "status": "NEEDS_MANUAL",
                                                        "reason": final_reason,
                                                        "effective_us": _sec_to_us(clock_now, max_ts=self._now()),
                                                        "remaining_storno_sec": int(rem_s) if rem_s is not None else None,
                                                        "storno_deadline_at": leg1_ticket_deadline_at,
                                                        "leg2_op_id": _bt_field(bt_unhedged2, "op_id"),
                                                        "leg2_bt_ticket_id": _bt_field(bt_unhedged2, "ticket_id"),
                                                        "unverified_pilot_override": gate.unverified_pilot_override,
                                                    },
                                                )
                                            halt_triggered = True
                                            self._trigger_halt(
                                                code=final_anomaly,
                                                reason=final_reason,
                                                now_ts=clock_now,
                                                attempt_id=attempt_id,
                                                bookmaker=book1,
                                                ticket_id=leg1_ticket_id,
                                                secondary_bookmaker=book2,
                                                secondary_ticket_id=leg2_ticket_id,
                                                match=match_name,
                                                remaining_storno_sec=rem_s,
                                            )
                                            return self._finish(
                                                attempt_id=attempt_id,
                                                execution_id=execution_id,
                                                run_mode=run_mode,
                                                status=PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED,
                                                sm=sm,
                                                allowed=True,
                                                gate=gate,
                                                counts_for_daily=True,
                                                finished_ts=clock_now,
                                                write_summary=_write_final_summary,
                                                leg1_ticket_id=leg1_ticket_id,
                                                leg2_ticket_id=leg2_ticket_id,
                                                leg1_acc_cents=leg1_acc_cents,
                                                leg2_acc_cents=leg2_acc_cents,
                                                leg1_acc_odds=leg1_acc_odds,
                                                leg2_acc_odds=leg2_acc_odds,
                                                guaranteed_net_cents=guaranteed_net_cents,
                                                storno_triggered=False,
                                                storno_confirmed=False,
                                                anomaly=final_anomaly,
                                                halt_triggered=True,
                                                reason=final_reason,
                                                audit_dir=str(audit.attempt_dir),
                                            )

                                    elif sub2.status == PilotSubmitStatus.REJECTED:
                                        sm.reject_leg2(next_cmd("reject_leg2"), clock_now,
                                                       reason=sub2.reason or "leg2_rejected", **evidence2)
                                        self.store.resolve_submit(attempt_id, "LEG2", "REJECTED")
                                        leg2_outcome_label = "REJECTED"
                                        if sub2.anomaly_code in CRITICAL_HALT_ANOMALIES:
                                            deferred_halt_anomaly = sub2.anomaly_code
                                            deferred_halt_reason = sub2.reason or sub2.anomaly_code.value
                                            deferred_halt_bm = book2
                                    else:
                                        # Leg 2 UNCERTAIN -> ZERO retries, DO NOT storno Leg 1 blindly (Leg 2 may have landed!), IMMEDIATE STOP LATCH!
                                        leg2_outcome_label = "UNCERTAIN"
                                        final_anomaly = (
                                            sub2.anomaly_code if sub2.anomaly_code != PilotAnomalyCode.NONE else PilotAnomalyCode.UNCERTAIN
                                        )
                                        final_reason = sub2.reason or "leg2_submit_uncertain"
                                        _stop_before_io()
                                        history = reconcile_pending(nike, request2, sub2)
                                        rem_s = _remaining_storno_sec(
                                            book1,
                                            leg1_acc_at,
                                            clock_now,
                                            event_start_at=ev_start_l1,
                                            ticket_deadline_at=leg1_ticket_deadline_at,
                                            storno_activated=leg1_storno_activated,
                                        )
                                        bt_unc2 = record_pending(
                                            history,
                                            {
                                                "audit_attempt_id": attempt_id,
                                                "bookmaker": book2,
                                                "phase": "LEG2",
                                                "stake_cents": s2_sub,
                                                "observed_cents": observed_s2,
                                                "effective_us": _sec_to_us(clock_now, max_ts=self._now()),
                                                "submitted_us": _sec_to_us(leg2_submitted_at, max_ts=self._now()),
                                                "reason": final_reason,
                                                "sport": opportunity.sport or "other",
                                                "home": opportunity.home or leg2_in.home or "Home",
                                                "away": opportunity.away or leg2_in.away or "Away",
                                                "canonical_market": opportunity.market or "unknown",
                                                "outcome": "unknown",
                                                "description": "Unconfirmed selection",
                                                "leg1_op_id": leg1_bt_op_id,
                                                "unverified_pilot_override": gate.unverified_pilot_override,
                                                "observed_ticket_id": sub2.ticket_id,
                                            },
                                        )
                                        if leg1_bt_op_id and leg1_bt_ticket_id:
                                            self._safe_ledger(
                                                "record_needs_manual",
                                                {
                                                    "audit_attempt_id": attempt_id,
                                                    "leg1_op_id": leg1_bt_op_id,
                                                    "leg1_bt_ticket_id": leg1_bt_ticket_id,
                                                    "leg1_ticket_id": leg1_ticket_id,
                                                    "bookmaker": book1,
                                                    "status": "NEEDS_MANUAL",
                                                    "reason": final_reason,
                                                    "effective_us": _sec_to_us(clock_now, max_ts=self._now()),
                                                    "remaining_storno_sec": int(rem_s) if rem_s is not None else None,
                                                    "storno_deadline_at": leg1_ticket_deadline_at,
                                                    "leg2_op_id": _bt_field(bt_unc2, "op_id"),
                                                    "leg2_bt_ticket_id": _bt_field(bt_unc2, "ticket_id"),
                                                    "unverified_pilot_override": gate.unverified_pilot_override,
                                                },
                                            )
                                        halt_triggered = True
                                        self._trigger_halt(
                                            code=final_anomaly,
                                            reason=final_reason,
                                            now_ts=clock_now,
                                            attempt_id=attempt_id,
                                            bookmaker=book1,
                                            ticket_id=leg1_ticket_id,
                                            secondary_bookmaker=book2,
                                            secondary_ticket_id=sub2.ticket_id,
                                            session_drop_bookmaker=book2,
                                            match=match_name,
                                            remaining_storno_sec=rem_s,
                                        )
                                        return self._finish(
                                            attempt_id=attempt_id,
                                            execution_id=execution_id,
                                            run_mode=run_mode,
                                            status=PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED,
                                            sm=sm,
                                            allowed=True,
                                            gate=gate,
                                            counts_for_daily=True,
                                            finished_ts=clock_now,
                                            write_summary=_write_final_summary,
                                            leg1_ticket_id=leg1_ticket_id,
                                            leg2_ticket_id=sub2.ticket_id,
                                            leg1_acc_cents=leg1_acc_cents,
                                            leg2_acc_cents=None,
                                            leg1_acc_odds=leg1_acc_odds,
                                            leg2_acc_odds=None,
                                            guaranteed_net_cents=None,
                                            storno_triggered=False,
                                            storno_confirmed=False,
                                            anomaly=final_anomaly,
                                            halt_triggered=True,
                                            reason=final_reason,
                                            audit_dir=str(audit.attempt_dir),
                                        )
                                else:
                                    leg2_outcome_label = "RECALC_REJECTED"

            # ------------------------------------------------------------------
            # STEP 5: Online Storno on Leg 1 (FortunaSK) + Dual-Proof Verification
            # ------------------------------------------------------------------
            if sm.state == ExecutionState.LEG2_REJECTED_STORNO_NEEDED:
                storno_triggered = True
                storno_reason_in = ",".join(sm.runtime.get("leg2_reject_reasons") or ["leg2_rejected"])
                self._safe_notify(
                    "notify_storno_starting",
                    match_name,
                    leg1_ticket_id,
                    storno_reason_in,
                    bookmaker=book1,
                    audit_attempt_id=attempt_id,
                )
                clock_now = max(clock_now, self._now())
                if not _remaining_storno_sec(
                    book1,
                    leg1_acc_at,
                    clock_now,
                    event_start_at=ev_start_l1,
                    ticket_deadline_at=leg1_ticket_deadline_at,
                    storno_activated=leg1_storno_activated,
                ):
                    leg1_storno_activated = False
                if (not permits_leg(book1, first=True)
                        or (not pilot_v2 and is_dry_only_pair(pair))):
                    leg1_storno_activated = False
                out_st = sm.begin_storno(
                    next_cmd("begin_storno"),
                    clock_now,
                    storno_activated=leg1_storno_activated,
                    ticket_deadline_at=leg1_ticket_deadline_at,
                )
                if not out_st.external_submit_allowed:
                    # Storno window expired or storno unavailable -> MANUAL + IMMEDIATE STOP LATCH!
                    final_reason = str(out_st.details.get("reason") or "storno_window_expired")
                    final_anomaly = (
                        PilotAnomalyCode.STORNO_WINDOW_EXPIRED
                        if "expired" in final_reason or "started" in final_reason
                        else PilotAnomalyCode.STORNO_FAILED
                    )
                    storno_status_label = "FAILED"
                    _stop_before_io()
                    rem_s = _remaining_storno_sec(
                        book1,
                        leg1_acc_at,
                        clock_now,
                        event_start_at=ev_start_l1,
                        ticket_deadline_at=leg1_ticket_deadline_at,
                        storno_activated=leg1_storno_activated,
                    )
                    if leg1_bt_op_id and leg1_bt_ticket_id:
                        self._safe_ledger(
                            "record_needs_manual",
                            {
                                "audit_attempt_id": attempt_id,
                                "leg1_op_id": leg1_bt_op_id,
                                "leg1_bt_ticket_id": leg1_bt_ticket_id,
                                "leg1_ticket_id": leg1_ticket_id,
                                "bookmaker": book1,
                                "status": "STORNO_FAILED",
                                "reason": final_reason,
                                "effective_us": _sec_to_us(clock_now, max_ts=self._now()),
                                "remaining_storno_sec": int(rem_s) if rem_s is not None else None,
                                "storno_deadline_at": leg1_ticket_deadline_at,
                                "unverified_pilot_override": gate.unverified_pilot_override,
                            },
                        )
                    halt_triggered = True
                    self._trigger_halt(
                        code=final_anomaly,
                        reason=final_reason,
                        now_ts=clock_now,
                        attempt_id=attempt_id,
                        bookmaker=book1,
                        ticket_id=leg1_ticket_id,
                        match=match_name,
                        remaining_storno_sec=rem_s,
                        notify_kind="storno_failed",
                        storno_status="FAILED",
                        stake_cents=leg1_acc_cents,
                    )
                    return self._finish(
                        attempt_id=attempt_id,
                        execution_id=execution_id,
                        run_mode=run_mode,
                        status=PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED,
                        sm=sm,
                        allowed=True,
                        gate=gate,
                        counts_for_daily=True,
                        finished_ts=clock_now,
                        write_summary=_write_final_summary,
                        leg1_ticket_id=leg1_ticket_id,
                        leg2_ticket_id=None,
                        leg1_acc_cents=leg1_acc_cents,
                        leg2_acc_cents=None,
                        leg1_acc_odds=leg1_acc_odds,
                        leg2_acc_odds=None,
                        guaranteed_net_cents=None,
                        storno_triggered=True,
                        storno_confirmed=False,
                        anomaly=final_anomaly,
                        halt_triggered=True,
                        reason=final_reason,
                        audit_dir=str(audit.attempt_dir),
                    )

                intent_st_id = str(out_st.details.get("intent_id") or f"{execution_id}:STORNO")
                leg1_ticket_deadline_at = out_st.details["ticket_storno_deadline_at"]
                cres: PilotCancelResult = fortuna.cancel_leg_online(
                    CancelTicketRequest(
                        execution_id=execution_id,
                        intent_id=intent_st_id,
                        command_id=next_cmd("cancel_leg1"),
                        bookmaker=book1,
                        ticket_id=leg1_ticket_id,
                        expected_refund_cents=leg1_acc_cents,
                        accepted_at=leg1_acc_at,
                        requested_at=clock_now,
                        event_start_at=ev_start_l1,
                        ticket_storno_deadline_at=leg1_ticket_deadline_at,
                    ),
                    dry_run=False,
                    audit=audit,
                )
                storno_confirmed, storno_status_label, st_anom, st_reason, clock_now = self._handle_storno_result(
                    sm=sm,
                    fortuna=fortuna,
                    cres=cres,
                    attempt_id=attempt_id,
                    execution_id=execution_id,
                    leg1_ticket_id=leg1_ticket_id,
                    leg1_acc_cents=leg1_acc_cents,
                    leg1_acc_at=leg1_acc_at,
                    next_cmd=next_cmd,
                    clock_now=clock_now,
                    audit=audit,
                )

                if storno_confirmed and sm.state == ExecutionState.STORNO_CONFIRMED:
                    cp_dict = sm.runtime["cancellation_proof"]
                    lr_dict = sm.runtime["ledger_refund_confirmation"]
                    if leg1_bt_op_id and leg1_bt_ticket_id:
                        recorded = self._safe_ledger(
                            "record_leg1_storno_confirmed",
                            {
                                "audit_attempt_id": attempt_id,
                                "leg1_op_id": leg1_bt_op_id,
                                "leg1_bt_ticket_id": leg1_bt_ticket_id,
                                "leg1_ticket_id": leg1_ticket_id,
                                "bookmaker": book1,
                                "refunded_cents": int(lr_dict["refunded_cents"]),
                                "cancelled_us": _sec_to_us(cp_dict["cancelled_at"]),
                                "refunded_us": _sec_to_us(clock_now),
                                "cancellation_ref": str(cp_dict["cancellation_ref"]),
                                "ledger_refund_ref": str(lr_dict["ledger_entry_id"]),
                                "reason": storno_reason_in,
                            },
                        )
                        if not recorded:
                            raise RuntimeError("storno_ledger_not_confirmed")
                    self._safe_notify(
                        "notify_storno_confirmed",
                        match_name,
                        leg1_ticket_id,
                        refunded_cents=int(lr_dict["refunded_cents"]),
                        cancellation_ref=str(cp_dict["cancellation_ref"]),
                        ledger_refund_ref=str(lr_dict["ledger_entry_id"]),
                        audit_attempt_id=attempt_id,
                    )
                    # If NikeSK had a critical anomaly (e.g. logout/2FA/CAPTCHA), STILL latch HALT after safe storno!
                    if deferred_halt_anomaly in CRITICAL_HALT_ANOMALIES:
                        halt_triggered = True
                        final_anomaly = deferred_halt_anomaly
                        self._trigger_halt(
                            code=deferred_halt_anomaly,
                            reason=deferred_halt_reason,
                            now_ts=clock_now,
                            attempt_id=attempt_id,
                            bookmaker=deferred_halt_bm,
                            match=match_name,
                        )
                    return self._finish(
                        attempt_id=attempt_id,
                        execution_id=execution_id,
                        run_mode=run_mode,
                        status=PilotAttemptStatus.STORNO_CONFIRMED,
                        sm=sm,
                        allowed=True,
                        gate=gate,
                        counts_for_daily=False,
                        finished_ts=clock_now,
                        write_summary=_write_final_summary,
                        leg1_ticket_id=leg1_ticket_id,
                        leg2_ticket_id=None,
                        leg1_acc_cents=leg1_acc_cents,
                        leg2_acc_cents=None,
                        leg1_acc_odds=leg1_acc_odds,
                        leg2_acc_odds=None,
                        guaranteed_net_cents=0,
                        storno_triggered=True,
                        storno_confirmed=True,
                        anomaly=final_anomaly,
                        halt_triggered=halt_triggered,
                        reason=st_reason,
                        audit_dir=str(audit.attempt_dir),
                    )
                else:
                    # Storno FAILED / UNCERTAIN / UNVERIFIED (including balance-delta-only trap) -> IMMEDIATE STOP LATCH!
                    final_anomaly = st_anom
                    final_reason = st_reason
                    _stop_before_io()
                    rem_s = _remaining_storno_sec(
                        book1,
                        leg1_acc_at,
                        clock_now,
                        event_start_at=ev_start_l1,
                        ticket_deadline_at=leg1_ticket_deadline_at,
                        storno_activated=leg1_storno_activated,
                    )
                    if leg1_bt_op_id and leg1_bt_ticket_id:
                        self._safe_ledger(
                            "record_needs_manual",
                            {
                                "audit_attempt_id": attempt_id,
                                "leg1_op_id": leg1_bt_op_id,
                                "leg1_bt_ticket_id": leg1_bt_ticket_id,
                                "leg1_ticket_id": leg1_ticket_id,
                                "bookmaker": book1,
                                "status": storno_status_label or "STORNO_FAILED",
                                "reason": final_reason,
                                "effective_us": _sec_to_us(clock_now, max_ts=self._now()),
                                "remaining_storno_sec": int(rem_s) if rem_s is not None else None,
                                "storno_deadline_at": leg1_ticket_deadline_at,
                                "unverified_pilot_override": gate.unverified_pilot_override,
                            },
                        )
                    halt_triggered = True
                    self._trigger_halt(
                        code=final_anomaly,
                        reason=final_reason,
                        now_ts=clock_now,
                        attempt_id=attempt_id,
                        bookmaker=book1,
                        ticket_id=leg1_ticket_id,
                        match=match_name,
                        remaining_storno_sec=rem_s,
                        notify_kind="storno_failed",
                        storno_status=storno_status_label or "FAILED",
                        stake_cents=leg1_acc_cents,
                    )
                    return self._finish(
                        attempt_id=attempt_id,
                        execution_id=execution_id,
                        run_mode=run_mode,
                        status=PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED,
                        sm=sm,
                        allowed=True,
                        gate=gate,
                        counts_for_daily=True,
                        finished_ts=clock_now,
                        write_summary=_write_final_summary,
                        leg1_ticket_id=leg1_ticket_id,
                        leg2_ticket_id=None,
                        leg1_acc_cents=leg1_acc_cents,
                        leg2_acc_cents=None,
                        leg1_acc_odds=leg1_acc_odds,
                        leg2_acc_odds=None,
                        guaranteed_net_cents=None,
                        storno_triggered=True,
                        storno_confirmed=False,
                        anomaly=final_anomaly,
                        halt_triggered=True,
                        reason=final_reason,
                        audit_dir=str(audit.attempt_dir),
                    )

            # Defensive fallback (should not be reached)
            final_reason = f"unexpected_state:{sm.state.value}"
            final_anomaly = PilotAnomalyCode.UNHANDLED_EXCEPTION
            halt_triggered = True
            self._trigger_halt(
                code=final_anomaly,
                reason=final_reason,
                now_ts=clock_now,
                attempt_id=attempt_id,
                match=match_name,
            )
            return self._finish(
                attempt_id=attempt_id,
                execution_id=execution_id,
                run_mode=run_mode,
                status=PilotAttemptStatus.FAILED,
                sm=sm,
                allowed=True,
                gate=gate,
                counts_for_daily=bool(leg1_ticket_id),
                finished_ts=clock_now,
                write_summary=_write_final_summary,
                leg1_ticket_id=leg1_ticket_id,
                leg2_ticket_id=leg2_ticket_id,
                leg1_acc_cents=leg1_acc_cents,
                leg2_acc_cents=leg2_acc_cents,
                leg1_acc_odds=leg1_acc_odds,
                leg2_acc_odds=leg2_acc_odds,
                guaranteed_net_cents=None,
                storno_triggered=storno_triggered,
                storno_confirmed=storno_confirmed,
                anomaly=final_anomaly,
                halt_triggered=True,
                reason=final_reason,
                audit_dir=str(audit.attempt_dir),
            )

        except Exception as exc:  # noqa: BLE001 — fail-closed immediate circuit-breaker STOP latch
            if (
                isinstance(exc, PilotConflictError)
                and exc.code == "attempt_not_active"
                and self.store.get_config().active_attempt_id != attempt_id
            ):
                # Recovery or another finalizer owns the durable result. Do
                # not dispatch, finalize again or mutate a newer reservation.
                raise
            if (
                isinstance(exc, PilotUnavailableError)
                and exc.code == DRIVER_CONNECTION_LOST_CODE
                and is_dry_run
                and not is_pilot_env_live_allowed(self._env)
                and not status_snap["master_env_live_allowed"]
                and not self.store.get_config().live_enabled
                and not self.store.get_config().halted
                and not leg1_submit_dispatched
                and leg1_ticket_id is None
                and leg2_ticket_id is None
                and (sm is None or (not sm.is_terminal and sm.state == ExecutionState.PLANNED))
            ):
                # Narrow DRY-RUN-only transient driver loss: exact broker code, LIVE fully
                # off, no submit sent, state before submit (the broker emits this code for
                # PREPARE only), pilot not already halted. The broker retires the failed
                # slot and keeps its own-leg record; below the repeat threshold the attempt
                # ends ABORTED with a durable cooldown. Any other code, any LIVE context or
                # any post-submit state still HALTs below. Fail-closed: an error inside
                # this branch falls through to the standard HALT path instead of escaping.
                try:
                    drv_reason = sanitize_pilot_text(f"driver_connection_lost: {exc.detail or exc.code}")[:400]
                    drv_count = self.store.record_driver_connection_lost(
                        attempt_id=attempt_id,
                        detail=exc.detail or exc.code,
                        now_ts=max(clock_now, self._now()),  # The cooldown starts at the loss, not at the start.
                        halt_code=PilotAnomalyCode.DRIVER_CONNECTION_LOST_REPEATED.value,
                        halt_reason=f"repeat driver_connection_lost: {exc.detail or exc.code}",
                    )
                    if drv_count < DRIVER_LOST_HALT_THRESHOLD:
                        if sm is not None and not sm.is_terminal:
                            try:
                                sm.abort(next_cmd("abort_driver_lost"), clock_now, reason=drv_reason)
                            except Exception:
                                pass
                        return self._finish(
                            attempt_id=attempt_id,
                            execution_id=execution_id,
                            run_mode=run_mode,
                            status=PilotAttemptStatus.ABORTED,
                            sm=sm,
                            allowed=False,
                            gate=gate,
                            counts_for_daily=False,
                            finished_ts=clock_now,
                            write_summary=_write_final_summary,
                            leg1_ticket_id=None,
                            leg2_ticket_id=None,
                            leg1_acc_cents=None,
                            leg2_acc_cents=None,
                            leg1_acc_odds=None,
                            leg2_acc_odds=None,
                            guaranteed_net_cents=None,
                            storno_triggered=False,
                            storno_confirmed=False,
                            anomaly=PilotAnomalyCode.NONE,
                            halt_triggered=False,
                            reason=drv_reason,
                            audit_dir=str(audit.attempt_dir),
                            extra_blocks=(exc.code,),
                        )
                    # Repeat offender inside the window: the durable HALT was latched
                    # atomically with the event under the dedicated code; run the standard
                    # halt sequence with that code so the pool decision follows its allowlist.
                    if sm is not None and not sm.is_terminal:
                        try:
                            sm.abort(next_cmd("abort_driver_lost_repeat"), clock_now, reason=drv_reason)
                        except Exception:
                            pass
                    self._trigger_halt(
                        code=PilotAnomalyCode.DRIVER_CONNECTION_LOST_REPEATED,
                        reason=drv_reason,
                        now_ts=clock_now,
                        attempt_id=attempt_id,
                        match=match_name,
                    )
                    return self._finish(
                        attempt_id=attempt_id,
                        execution_id=execution_id,
                        run_mode=run_mode,
                        status=PilotAttemptStatus.FAILED,
                        sm=sm,
                        allowed=True,
                        gate=gate,
                        counts_for_daily=False,
                        finished_ts=clock_now,
                        write_summary=_write_final_summary,
                        leg1_ticket_id=None,
                        leg2_ticket_id=None,
                        leg1_acc_cents=None,
                        leg2_acc_cents=None,
                        leg1_acc_odds=None,
                        leg2_acc_odds=None,
                        guaranteed_net_cents=None,
                        storno_triggered=False,
                        storno_confirmed=False,
                        anomaly=PilotAnomalyCode.DRIVER_CONNECTION_LOST_REPEATED,
                        halt_triggered=True,
                        reason=drv_reason,
                        audit_dir=str(audit.attempt_dir),
                        extra_blocks=(exc.code,),
                    )
                except Exception:
                    log.warning("driver-lost narrow path failed; using standard HALT path", exc_info=True)
            if isinstance(exc, PilotDeferError) and not (leg1_submit_dispatched or leg1_ticket_id is not None):
                defer_reason = exc.detail or exc.code
                if sm is not None and not sm.is_terminal:
                    try:
                        sm.abort(next_cmd("abort_on_defer"), clock_now, reason=defer_reason)
                    except Exception:
                        pass
                return self._finish(
                    attempt_id=attempt_id,
                    execution_id=execution_id,
                    run_mode=run_mode,
                    status=PilotAttemptStatus.ABORTED,
                    sm=sm,
                    allowed=False,
                    gate=gate,
                    counts_for_daily=False,
                    finished_ts=clock_now,
                    write_summary=_write_final_summary,
                    leg1_ticket_id=None,
                    leg2_ticket_id=None,
                    leg1_acc_cents=None,
                    leg2_acc_cents=None,
                    leg1_acc_odds=None,
                    leg2_acc_odds=None,
                    guaranteed_net_cents=None,
                    storno_triggered=False,
                    storno_confirmed=False,
                    anomaly=PilotAnomalyCode.NONE,
                    halt_triggered=False,
                    reason=defer_reason,
                    audit_dir=str(audit.attempt_dir),
                    extra_blocks=(exc.code,),
                )
            if isinstance(exc, PilotAdapterAnomalyError):
                final_anomaly = exc.anomaly_code
                err_bm = exc.bookmaker
                final_reason = exc.detail
            else:
                final_anomaly = PilotAnomalyCode.UNHANDLED_EXCEPTION
                err_bm = None
                final_reason = sanitize_pilot_text(f"{type(exc).__name__}: {exc}")[:400]

            _stop_before_io()
            was_leg1_submitting = sm is not None and sm.state == ExecutionState.LEG1_SUBMITTING
            was_leg2_submitting = sm is not None and sm.state == ExecutionState.LEG2_SUBMITTING

            try:
                audit.record_step(
                    bookmaker=err_bm or "engine",
                    state=sm.state.value if sm is not None else "ERROR",
                    action="unhandled_exception",
                    outcome="halted",
                    ticket_id=leg1_ticket_id,
                    error_code=final_anomaly.value,
                    error=final_reason,
                    ts=clock_now,
                )
            except Exception as audit_exc:  # noqa: BLE001 — ENOSPC/IO error must NEVER block circuit-breaker HALT!
                log.warning("Audit record_step failed in exception handler: %s", type(audit_exc).__name__)

            # Transition open state machine cleanly to MANUAL or ABORTED
            if sm is not None and not sm.is_terminal:
                try:
                    if sm.state == ExecutionState.PLANNED:
                        sm.abort(next_cmd("abort_on_exc"), clock_now, reason=final_reason)
                    elif sm.state == ExecutionState.LEG1_SUBMITTING:
                        sm.mark_leg1_uncertain(next_cmd("unc_leg1_on_exc"), clock_now, reason=final_reason)
                        sm.reconcile_leg1(next_cmd("man_leg1_on_exc"), clock_now, outcome="manual", reason=final_reason)
                    elif sm.state == ExecutionState.LEG2_SUBMITTING:
                        sm.mark_leg2_uncertain(next_cmd("unc_leg2_on_exc"), clock_now, reason=final_reason)
                        sm.reconcile_leg2(next_cmd("man_leg2_on_exc"), clock_now, outcome="manual", reason=final_reason)
                    elif sm.state == ExecutionState.STORNO_SUBMITTING:
                        sm.mark_storno_uncertain(next_cmd("unc_st_on_exc"), clock_now, reason=final_reason)
                        sm.reconcile_storno(next_cmd("man_st_on_exc"), clock_now, escalate_reason=final_reason)
                    else:
                        sm.escalate_to_manual(next_cmd("esc_man_on_exc"), clock_now, reason=final_reason)
                except Exception:
                    pass

            rem_s = _remaining_storno_sec(
                book1,
                leg1_acc_at,
                clock_now,
                event_start_at=leg1_in.event_start_at if leg1_in.event_start_at is not None else opportunity.event_start_at,
                ticket_deadline_at=leg1_ticket_deadline_at,
                storno_activated=leg1_storno_activated,
            )
            bt_unc_leg2: Any = None
            if (was_leg1_submitting and not is_dry_run and leg1_bt_op_id is None
                    and (not grant or "LEG1" in claimed_phases)):
                self._safe_ledger(
                    "record_submit_uncertain",
                    {
                        "audit_attempt_id": attempt_id,
                        "bookmaker": book1,
                        "phase": "LEG1",
                        "stake_cents": planned_s1,
                        "observed_cents": observed_s1,
                        "effective_us": _sec_to_us(clock_now, max_ts=self._now()),
                        "submitted_us": _sec_to_us(leg1_submitted_at, max_ts=self._now()),
                        "reason": final_reason,
                        "sport": opportunity.sport or "other",
                        "home": opportunity.home or leg1_in.home or "Home",
                        "away": opportunity.away or leg1_in.away or "Away",
                        "canonical_market": opportunity.market or "unknown",
                        "outcome": "unknown",
                        "description": "Unconfirmed selection",
                        "unverified_pilot_override": gate.unverified_pilot_override,
                        "observed_ticket_id": leg1_ticket_id,
                    },
                )
            elif was_leg2_submitting and not is_dry_run and (not grant or "LEG2" in claimed_phases):
                bt_unc_leg2 = self._safe_ledger(
                    "record_submit_uncertain",
                    {
                        "audit_attempt_id": attempt_id,
                        "bookmaker": book2,
                        "phase": "LEG2",
                        "stake_cents": s2_sub,
                        "observed_cents": observed_s2,
                        "effective_us": _sec_to_us(clock_now, max_ts=self._now()),
                        "submitted_us": _sec_to_us(leg2_submitted_at, max_ts=self._now()),
                        "reason": final_reason,
                        "sport": opportunity.sport or "other",
                        "home": opportunity.home or leg2_in.home or "Home",
                        "away": opportunity.away or leg2_in.away or "Away",
                        "canonical_market": opportunity.market or "unknown",
                        "outcome": "unknown",
                        "description": "Unconfirmed selection",
                        "leg1_op_id": leg1_bt_op_id,
                        "unverified_pilot_override": gate.unverified_pilot_override,
                        "observed_ticket_id": leg2_ticket_id,
                    },
                )
            if leg1_bt_op_id and leg1_bt_ticket_id and leg1_ticket_id:
                self._safe_ledger(
                    "record_needs_manual",
                    {
                        "audit_attempt_id": attempt_id,
                        "leg1_op_id": leg1_bt_op_id,
                        "leg1_bt_ticket_id": leg1_bt_ticket_id,
                        "leg1_ticket_id": leg1_ticket_id,
                        "bookmaker": book1,
                        "status": "NEEDS_MANUAL",
                        "reason": final_reason,
                        "effective_us": _sec_to_us(clock_now, max_ts=self._now()),
                        "remaining_storno_sec": int(rem_s) if rem_s is not None else None,
                        "storno_deadline_at": leg1_ticket_deadline_at,
                        "leg2_op_id": _bt_field(bt_unc_leg2, "op_id"),
                        "leg2_bt_ticket_id": _bt_field(bt_unc_leg2, "ticket_id"),
                        "unverified_pilot_override": gate.unverified_pilot_override,
                    },
                )

            halt_triggered = True
            final_status = (
                PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED
                if (leg1_ticket_id is not None or (sm is not None and sm.state == ExecutionState.MANUAL_INTERVENTION_REQUIRED))
                else PilotAttemptStatus.FAILED
            )
            exc_primary_bm = (
                book1
                if leg1_ticket_id is not None and (was_leg2_submitting or err_bm == book2 or leg2_ticket_id is not None)
                else (book1 if (leg1_ticket_id is not None and err_bm is None) else err_bm)
            )
            exc_secondary_bm = (
                book2
                if leg1_ticket_id is not None and (was_leg2_submitting or err_bm == book2 or leg2_ticket_id is not None)
                else None
            )
            self._trigger_halt(
                code=final_anomaly,
                reason=final_reason,
                now_ts=clock_now,
                attempt_id=attempt_id,
                bookmaker=exc_primary_bm,
                ticket_id=leg1_ticket_id,
                secondary_bookmaker=exc_secondary_bm,
                secondary_ticket_id=leg2_ticket_id if exc_secondary_bm is not None else None,
                session_drop_bookmaker=err_bm,
                match=match_name,
                remaining_storno_sec=rem_s,
                notify_kind="storno_failed" if storno_triggered and leg1_ticket_id else "anomaly",
                storno_status="FAILED",
                stake_cents=leg1_acc_cents,
            )
            return self._finish(
                attempt_id=attempt_id,
                execution_id=execution_id,
                run_mode=run_mode,
                status=final_status,
                sm=sm,
                allowed=True,
                gate=gate,
                counts_for_daily=bool((leg1_ticket_id is not None or leg1_submit_dispatched) and not is_dry_run),
                finished_ts=clock_now,
                write_summary=_write_final_summary,
                leg1_ticket_id=leg1_ticket_id,
                leg2_ticket_id=leg2_ticket_id,
                leg1_acc_cents=leg1_acc_cents,
                leg2_acc_cents=leg2_acc_cents,
                leg1_acc_odds=leg1_acc_odds,
                leg2_acc_odds=leg2_acc_odds,
                guaranteed_net_cents=None,
                storno_triggered=storno_triggered,
                storno_confirmed=False,
                anomaly=final_anomaly,
                halt_triggered=True,
                reason=final_reason,
                audit_dir=str(audit.attempt_dir),
            )
        finally:
            try:
                if self.store.get_config().halted:
                    try:
                        audit.close(teardown_warm=True)
                    except TypeError:
                        audit.close()
                else:
                    audit.close()
            except Exception:
                pass

    def _handle_storno_result(
        self,
        *,
        sm: ExecutionStateMachine,
        fortuna: PilotBookmakerAdapter,
        cres: PilotCancelResult,
        attempt_id: str,
        execution_id: str,
        leg1_ticket_id: str,
        leg1_acc_cents: int,
        leg1_acc_at: float,
        next_cmd: Callable[[str], str],
        clock_now: float,
        audit: AuditAttemptSession,
    ) -> tuple[bool, str, PilotAnomalyCode, str, float]:
        """Validate storno response + strict dual-proof confirmation (0 retries on UNCERTAIN)."""
        book1 = sm.leg1.bookmaker
        received = self._now()
        if type(cres) is not PilotCancelResult:
            raise StornoConfirmationError("schema_invalid")
        if cres.status == PilotCancelStatus.CANCELLED:
            try:
                if cres.anomaly_code != PilotAnomalyCode.NONE or not clock_now <= cres.observed_at <= received:
                    raise StornoConfirmationError("refund_time_invalid")
                provider_refund_evidence(
                    cres, bookmaker=book1, ticket_id=leg1_ticket_id, observed_at=cres.observed_at,
                    completed_at=received, expected_refund_cents=leg1_acc_cents, accepted_at=leg1_acc_at,
                )
            except (ExecutionError, TypeError, ValueError, OverflowError):
                cres = replace(cres, status=PilotCancelStatus.STORNO_UNVERIFIED,
                               evidence=DualProofCancellationEvidence(), reason="refund_conflict")
        if clock_now <= cres.observed_at <= received:
            clock_now = cres.observed_at
        if cres.status in (
            PilotCancelStatus.REJECTED_WINDOW_EXPIRED,
            PilotCancelStatus.REJECTED_UNAVAILABLE,
            PilotCancelStatus.REJECTED,
        ):
            reason = cres.reason or cres.status.value.lower()
            anom = (
                PilotAnomalyCode.STORNO_WINDOW_EXPIRED
                if cres.status == PilotCancelStatus.REJECTED_WINDOW_EXPIRED
                else PilotAnomalyCode.STORNO_FAILED
            )
            sm.escalate_to_manual(next_cmd("esc_storno_rej"), clock_now, reason=reason)
            return (False, "STORNO_FAILED", anom, reason, clock_now)

        if cres.status in (PilotCancelStatus.UNCERTAIN, PilotCancelStatus.STORNO_UNVERIFIED, PilotCancelStatus.DRY_RUN_STOPPED):
            reason = cres.reason or cres.status.value.lower()
            anom = (
                cres.anomaly_code
                if cres.anomaly_code != PilotAnomalyCode.NONE
                else (
                    PilotAnomalyCode.STORNO_UNVERIFIED
                    if cres.status == PilotCancelStatus.STORNO_UNVERIFIED
                    else PilotAnomalyCode.UNCERTAIN
                )
            )
            sm.mark_storno_uncertain(next_cmd("unc_storno"), clock_now, reason=reason)
            sm.reconcile_storno(next_cmd("esc_storno_unc"), clock_now, escalate_reason=reason)
            label = "STORNO_UNVERIFIED" if cres.status == PilotCancelStatus.STORNO_UNVERIFIED else "STORNO_UNCERTAIN"
            return (False, label, anom, reason, clock_now)

        # PilotCancelStatus.CANCELLED -> strictly require BOTH independent proofs!
        ev: DualProofCancellationEvidence = cres.evidence
        if ev.has_cancellation_proof and ev.has_ledger_refund:
            try:
                ev.validate_complete(
                    ticket_id=leg1_ticket_id,
                    bookmaker=book1,
                    expected_refund_cents=leg1_acc_cents,
                    accepted_at=leg1_acc_at,
                    received_at=received,
                )
                sm.confirm_storno(
                    next_cmd("confirm_storno"),
                    clock_now,
                    cancellation_proof=ev.cancellation_proof,
                    ledger_refund=ev.ledger_refund,
                    balance_delta=ev.balance_delta,
                )
                return (True, "CONFIRMED", PilotAnomalyCode.NONE, "storno_confirmed_dual_proof", clock_now)
            except (BalanceDeltaInsufficientError, StornoConfirmationError) as exc:
                reason = f"dual_proof_invalid:{exc}"
                sm.escalate_to_manual(next_cmd("esc_storno_bad_proof"), clock_now, reason=reason)
                return (False, "STORNO_UNVERIFIED", PilotAnomalyCode.STORNO_UNVERIFIED, reason, clock_now)

        if ev.has_cancellation_proof and not ev.has_ledger_refund:
            # Durably record CancellationProof, transition to STORNO_UNCERTAIN, and perform bounded
            # READ-ONLY ledger credit polls (NEVER re-calling cancel_leg_online!).
            try:
                assert ev.cancellation_proof is not None
                sm.record_cancellation_proof(next_cmd("rec_cancel_proof"), clock_now, ev.cancellation_proof)
            except (BalanceDeltaInsufficientError, StornoConfirmationError) as exc:
                reason = f"invalid_cancellation_proof:{exc}"
                sm.escalate_to_manual(next_cmd("esc_bad_cancel_proof"), clock_now, reason=reason)
                return (False, "STORNO_UNVERIFIED", PilotAnomalyCode.STORNO_UNVERIFIED, reason, clock_now)

            sm.mark_storno_uncertain(next_cmd("storno_await_ledger"), clock_now, reason="awaiting_ledger_refund")
            reason = "missing_independent_ledger_refund_confirmation"
            deadline = time.monotonic() + 15.0
            for poll_idx in range(min(2, self.max_storno_proof_polls)):
                if time.monotonic() >= deadline:
                    break
                try:
                    qres = fortuna.query_ticket_status(
                        TicketStatusRequest(
                            execution_id=execution_id, intent_id=f"{execution_id}:STORNO", bookmaker=book1,
                            queried_at=clock_now, ticket_id=leg1_ticket_id, expected_stake_cents=leg1_acc_cents,
                            accepted_at=leg1_acc_at, for_cancellation=True,
                        ),
                        audit=audit,
                    )
                    completed = self._now()
                    if time.monotonic() >= deadline or completed < received or completed - received >= 15:
                        raise StornoConfirmationError("refund_time_invalid")
                    if type(qres) is not PilotTicketStatusResult:
                        raise StornoConfirmationError("schema_invalid")
                    if qres.status != TicketStatus.CANCELLED or qres.anomaly_code != PilotAnomalyCode.NONE:
                        reason = refund_error_code(qres.reason, fallback="delayed_ledger_proof_invalid")
                        break
                    if not clock_now <= qres.observed_at <= completed:
                        raise StornoConfirmationError("refund_time_invalid")
                    dp = provider_refund_evidence(
                        qres, bookmaker=book1, ticket_id=leg1_ticket_id, observed_at=qres.observed_at,
                        completed_at=completed, expected_refund_cents=leg1_acc_cents, accepted_at=leg1_acc_at,
                    )
                    if dp is None or (dp.cancellation_proof is not None and dp.cancellation_proof != ev.cancellation_proof):
                        raise StornoConfirmationError("refund_conflict")
                    clock_now = qres.observed_at
                    if not dp.has_ledger_refund:
                        continue
                    validate_refund_finality(
                        ev.cancellation_proof, dp.ledger_refund, bookmaker=book1, ticket_id=leg1_ticket_id,
                        observed_at=clock_now, received_at=completed, expected_refund_cents=leg1_acc_cents,
                        accepted_at=leg1_acc_at, complete=True,
                    )
                except Exception as exc:
                    reason = refund_error_code(exc, fallback="delayed_ledger_proof_invalid")
                    break
                sm.reconcile_storno(
                    next_cmd(f"reconcile_storno_{poll_idx}"), clock_now,
                    cancellation_proof=dp.cancellation_proof, ledger_refund=dp.ledger_refund,
                    balance_delta=dp.balance_delta,
                )
                return (True, "CONFIRMED", PilotAnomalyCode.NONE, "storno_reconciled_dual_proof", clock_now)
            sm.reconcile_storno(next_cmd("esc_no_ledger_proof"), clock_now, escalate_reason=reason)
            return (False, "STORNO_UNVERIFIED", PilotAnomalyCode.STORNO_UNVERIFIED, reason, clock_now)

        # Balance-delta-only OR ledger-only without ticket proof OR empty evidence -> REJECT & HALT!
        reason = (
            "balance_delta_only_insufficient"
            if ev.has_balance_delta_only
            else "missing_explicit_ticket_cancellation_proof"
        )
        sm.escalate_to_manual(next_cmd("esc_storno_no_dual"), clock_now, reason=reason)
        return (False, "STORNO_UNVERIFIED", PilotAnomalyCode.STORNO_UNVERIFIED, reason, clock_now)

    def _finish(
        self,
        *,
        attempt_id: str,
        execution_id: str,
        run_mode: str,
        status: PilotAttemptStatus,
        sm: ExecutionStateMachine | None,
        allowed: bool,
        gate: PilotGateDecision,
        counts_for_daily: bool,
        finished_ts: float,
        write_summary: Callable[..., None],
        leg1_ticket_id: str | None,
        leg2_ticket_id: str | None,
        leg1_acc_cents: int | None,
        leg2_acc_cents: int | None,
        leg1_acc_odds: Decimal | None,
        leg2_acc_odds: Decimal | None,
        guaranteed_net_cents: int | None,
        storno_triggered: bool,
        storno_confirmed: bool,
        anomaly: PilotAnomalyCode,
        halt_triggered: bool,
        reason: str,
        audit_dir: str,
        extra_blocks: tuple[str, ...] = (),
    ) -> PilotAttemptResult:
        tot_cents: int | None = None
        if leg1_acc_cents is not None and leg2_acc_cents is not None:
            tot_cents = leg1_acc_cents + leg2_acc_cents
        elif leg1_acc_cents is not None:
            tot_cents = leg1_acc_cents
        wf_builder = getattr(write_summary, "build_waterfall", None)
        wf_payload = wf_builder(finished_ts) if callable(wf_builder) else None
        meta_out: dict[str, Any] = {
            "unverified_pilot_override": gate.unverified_pilot_override,
            "unverified_override_reasons": list(gate.unverified_override_reasons),
            "diagnostic_identity_override": gate.diagnostic_identity_override,
            "live_would_skip_reasons": list(gate.live_would_skip_reasons),
            "storno_triggered": storno_triggered,
            "storno_confirmed": storno_confirmed,
        }
        if wf_payload is not None:
            meta_out["latency_waterfall"] = wf_payload
        self.store.finalize_attempt(
            attempt_id,
            status=status,
            execution_state=sm.state.value if sm is not None else None,
            finished_at=finished_ts,
            counts_toward_daily_cap=counts_for_daily,
            leg1_ticket_id=leg1_ticket_id,
            leg2_ticket_id=leg2_ticket_id,
            leg1_stake_cents=leg1_acc_cents,
            leg2_stake_cents=leg2_acc_cents,
            total_stake_cents=tot_cents,
            guaranteed_net_cents=guaranteed_net_cents,
            anomaly_code=anomaly,
            halt_triggered=halt_triggered,
            reason=reason,
            meta=meta_out,
        )
        try:
            write_summary(
                finished_ts,
                status_val=status,
                anomaly_val=anomaly,
                reason_val=reason,
                l1_tid=leg1_ticket_id,
                l2_tid=leg2_ticket_id,
                l1_acc_c=leg1_acc_cents,
                l2_acc_c=leg2_acc_cents,
                l1_acc_o=leg1_acc_odds,
                l2_acc_o=leg2_acc_odds,
                guar_net_c=guaranteed_net_cents,
                st_trig=storno_triggered,
                st_conf=storno_confirmed,
                latency_waterfall=wf_payload,
                halt_trig=halt_triggered,
            )
        except Exception as audit_exc:  # noqa: BLE001 — disk-full/IO error must NEVER leave attempt unfinalized!
            log.warning("Audit write_summary failed during _finish: %s", type(audit_exc).__name__)
        return PilotAttemptResult(
            attempt_id=attempt_id,
            execution_id=execution_id,
            mode=run_mode,
            status=status,
            execution_state=sm.state if sm is not None else None,
            allowed=allowed,
            blocks=tuple(dict.fromkeys((*gate.blocks, *extra_blocks))),
            unverified_pilot_override=gate.unverified_pilot_override,
            unverified_override_reasons=gate.unverified_override_reasons,
            diagnostic_identity_override=gate.diagnostic_identity_override,
            leg1_ticket_id=leg1_ticket_id,
            leg2_ticket_id=leg2_ticket_id,
            leg1_accepted_cents=leg1_acc_cents,
            leg2_accepted_cents=leg2_acc_cents,
            leg1_accepted_odds=leg1_acc_odds,
            leg2_accepted_odds=leg2_acc_odds,
            guaranteed_net_cents=guaranteed_net_cents,
            storno_triggered=storno_triggered,
            storno_confirmed=storno_confirmed,
            anomaly_code=anomaly,
            halt_triggered=halt_triggered,
            reason=reason,
            audit_dir=audit_dir,
            latency_waterfall=wf_payload,
            live_would_skip_reasons=gate.live_would_skip_reasons,
        )


__all__ = [
    "PilotEngine",
    "PilotGate",
    "solve_dry_run_diagnostic_floor_stakes",
    "solve_dry_run_rehearsal_stakes",
    "solve_whole_euro_pilot_stakes",
]
